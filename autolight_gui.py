#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""autolight GUI — tkinter 图形控制面板。

复用 autolight.py 的全部逻辑（配置读写、守护进程、WMI 亮度、测光采样），
不在本模块重复实现任何业务规则（DRY）。

线程模型：
  摄像头采样约 2–3 秒、start_daemon 最多等 5 秒，均不能阻塞 UI 线程。
  所有耗时操作在后台线程执行，结果放入 queue，由 root.after 轮询取回，
  保证任何 Tkinter 控件只在主线程访问。
"""

from __future__ import annotations

import ctypes
import os
import queue
import subprocess
import sys
import threading
import time
import tkinter as tk
from pathlib import Path
from tkinter import messagebox, ttk

import autolight as al

POLL_SECONDS = 2.0
DRAIN_MS = 150

# 设置项定义：(键, 标签, 类型)。布尔项 dry_run 单独用复选框。
FIELDS = [
    ("interval_sec", "采样间隔（秒）", int),
    ("camera_id", "摄像头序号", int),
    ("warmup_frames", "预热帧数", int),
    ("sample_frames", "采样帧数", int),
    ("center_weight", "中心权重 0–1", float),
    ("env_min", "环境最暗读数", float),
    ("env_max", "环境最亮读数", float),
    ("min_brightness", "最低亮度 %", int),
    ("max_brightness", "最高亮度 %", int),
    ("gamma", "响应曲线 gamma", float),
    ("smoothing", "平滑系数 0–1", float),
    ("deadband", "死区 %", int),
]


def run_bg(func, results: queue.Queue) -> None:
    """在后台线程执行 func，异常统一回传到 UI 线程提示。"""

    def worker():
        try:
            func()
        except Exception as exc:  # 后台线程异常不经 UI 线程则无处可见
            results.put(("error", f"{exc}"))

    threading.Thread(target=worker, daemon=True).start()


class App:
    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.results: queue.Queue = queue.Queue()
        self.entries: dict[str, ttk.Entry] = {}
        self.var_dry = tk.BooleanVar()
        self._stop = threading.Event()

        root.title(f"autolight · 摄像头自动亮度 v{al.VERSION}")
        root.resizable(False, False)
        self._build()
        self._load_fields()

        threading.Thread(target=self._poll_loop, daemon=True).start()
        root.after(DRAIN_MS, self._drain)
        root.protocol("WM_DELETE_WINDOW", self._on_close)

    # ---------------------------------------------------------------- 界面

    def _build(self) -> None:
        pad = {"padx": 10, "pady": (10, 5)}
        self.var_state = tk.StringVar(value="检测中…")
        self.var_brightness = tk.StringVar(value="--")
        self.var_sample = tk.StringVar(value="--")
        self.var_detail = tk.StringVar(value="")
        self.var_error = tk.StringVar(value="")

        # 状态区
        state = ttk.LabelFrame(self.root, text=" 状态 ")
        state.pack(fill="x", **pad)
        grid = ttk.Frame(state, padding=10)
        grid.pack(fill="x")
        rows = [
            ("自动调光", self.var_state),
            ("当前亮度", self.var_brightness),
            ("最近采样", self.var_sample),
            ("读数/目标", self.var_detail),
        ]
        for row, (label, var) in enumerate(rows):
            ttk.Label(grid, text=f"{label}：", width=10).grid(
                row=row, column=0, sticky="w"
            )
            ttk.Label(grid, textvariable=var).grid(row=row, column=1, sticky="w")
        ttk.Label(grid, textvariable=self.var_error, foreground="#c0392b").grid(
            row=len(rows), column=0, columnspan=2, sticky="w"
        )

        # 控制区
        control = ttk.Frame(self.root)
        control.pack(fill="x", padx=10, pady=5)
        for text, cmd in (
            ("启动", self.on_start),
            ("停止", self.on_stop),
            ("立即调节", self.on_once),
            ("校准…", self.on_calibrate),
        ):
            ttk.Button(control, text=text, command=cmd).pack(
                side="left", expand=True, fill="x", padx=2
            )

        # 设置区
        setting = ttk.LabelFrame(self.root, text=" 设置 ")
        setting.pack(fill="x", padx=10, pady=5)
        form = ttk.Frame(setting, padding=10)
        form.pack(fill="x")
        for index, (key, label, _kind) in enumerate(FIELDS):
            row, column = divmod(index, 2)
            box = ttk.Frame(form)
            box.grid(row=row, column=column, sticky="w", padx=(0, 18), pady=2)
            ttk.Label(box, text=label, width=14).pack(side="left")
            entry = ttk.Entry(box, width=8)
            entry.pack(side="left")
            self.entries[key] = entry
        dry = ttk.Frame(form)
        dry.grid(row=6, column=0, columnspan=2, sticky="w", pady=2)
        ttk.Checkbutton(
            dry, text="dry-run（只测光，不修改亮度）", variable=self.var_dry
        ).pack(side="left")
        buttons = ttk.Frame(setting)
        buttons.pack(fill="x", pady=(0, 10))
        ttk.Button(buttons, text="保存配置", command=self.on_save).pack(
            side="left", padx=10
        )
        ttk.Button(buttons, text="恢复默认", command=self.on_reset).pack(side="left")

        # 底部
        footer = ttk.Frame(self.root, padding=(10, 8))
        footer.pack(fill="x", side="bottom")
        ttk.Label(
            footer, text=f"数据目录: {al.BASE}", foreground="#666666"
        ).pack(side="left")
        ttk.Button(
            footer, text="打开数据目录", width=14, command=self._open_data_dir
        ).pack(side="right")

    def _load_fields(self) -> None:
        cfg = al.load_config()
        for key, _label, _kind in FIELDS:
            self.entries[key].delete(0, "end")
            self.entries[key].insert(0, str(cfg[key]))
        self.var_dry.set(bool(cfg.get("dry_run")))

    # ---------------------------------------------------------------- 后台轮询

    def _poll_loop(self) -> None:
        """常驻线程：读取 pid/状态文件/当前亮度，供 UI 渲染。"""
        try:
            import pythoncom

            pythoncom.CoInitialize()  # 后台线程使用 COM 需单独初始化
        except ImportError:
            pass
        brightness = al.Brightness()
        while not self._stop.is_set():
            pid = al.read_pid()
            alive = al.pid_alive(pid)
            status = al.read_status()
            current = brightness.get()
            self.results.put(("status", (alive, pid, status, current)))
            self._stop.wait(POLL_SECONDS)

    def _drain(self) -> None:
        try:
            while True:
                kind, payload = self.results.get_nowait()
                getattr(self, f"_on_{kind}")(payload)
        except queue.Empty:
            pass
        self.root.after(DRAIN_MS, self._drain)

    def _on_status(self, payload) -> None:
        alive, pid, status, current = payload
        self.var_state.set(f"运行中 (PID {pid})" if alive else "已停止")
        self.var_brightness.set(f"{current}%" if current is not None else "不可用")
        if status.get("updated"):
            age = max(0, int(time.time() - float(status["updated"])))
            self.var_sample.set(f"{age} 秒前")
            luma, target = status.get("luma"), status.get("target")
            self.var_detail.set(
                f"{luma if luma is not None else '--'}/255 → "
                f"{target if target is not None else '--'}%"
                + (f"  ({status['note']})" if status.get("note") else "")
            )
        else:
            self.var_sample.set("无")
            self.var_detail.set("")
        self.var_error.set(status.get("error") or "")

    def _on_error(self, message: str) -> None:
        messagebox.showerror("autolight", message, parent=self.root)

    # ---------------------------------------------------------------- 动作

    def on_start(self) -> None:
        def job():
            code = al.start_daemon(al.load_config(), verbose=False)
            self.results.put(("start_result", code))

        run_bg(job, self.results)

    def _on_start_result(self, code: int) -> None:
        if code != 0:
            messagebox.showwarning(
                "启动", f"启动失败，请查看日志:\n{al.LOG_PATH}", parent=self.root
            )

    def on_stop(self) -> None:
        def job():
            al.stop_daemon(verbose=False)

        run_bg(job, self.results)

    def on_once(self) -> None:
        def job():
            code, text = al.run_once(al.load_config(), apply=True)
            self.results.put(("once_result", (code, text)))

        run_bg(job, self.results)

    def _on_once_result(self, payload) -> None:
        code, text = payload
        (messagebox.showinfo if code == 0 else messagebox.showwarning)(
            "立即调节", text, parent=self.root
        )

    def on_calibrate(self) -> None:
        CalibrateDialog(self.root)

    # ---------------------------------------------------------------- 配置

    def _read_fields(self) -> dict | None:
        """校验并返回设置区数值，非法输入弹窗提示并返回 None。"""
        cfg = al.load_config()
        for key, label, kind in FIELDS:
            raw = self.entries[key].get().strip()
            try:
                cfg[key] = kind(raw)
            except ValueError:
                messagebox.showerror(
                    "设置", f"“{label}”的值无效: {raw}", parent=self.root
                )
                return None
        cfg["dry_run"] = bool(self.var_dry.get())
        if cfg["min_brightness"] >= cfg["max_brightness"]:
            messagebox.showerror("设置", "最低亮度必须小于最高亮度", parent=self.root)
            return None
        if cfg["env_max"] - cfg["env_min"] < 10:
            messagebox.showerror("设置", "环境光上下限差值需 ≥ 10", parent=self.root)
            return None
        if not 0 < cfg["smoothing"] <= 1:
            messagebox.showerror("设置", "平滑系数需在 (0, 1] 区间", parent=self.root)
            return None
        return cfg

    def on_save(self) -> None:
        cfg = self._read_fields()
        if cfg is None:
            return
        al.save_config(cfg)
        messagebox.showinfo(
            "设置", "已保存，后台进程下一轮采样自动生效。", parent=self.root
        )

    def on_reset(self) -> None:
        if messagebox.askyesno("设置", "恢复全部默认配置？", parent=self.root):
            al.save_config(dict(al.DEFAULTS))
            self._load_fields()

    def _open_data_dir(self) -> None:
        al.ensure_base()
        os.startfile(al.BASE)  # noqa: P202  Windows 专用资源管理器打开

    def _on_close(self) -> None:
        self._stop.set()
        self.root.destroy()


class CalibrateDialog(tk.Toplevel):
    """两步校准：分别采样最暗/最亮环境，也可手动填入读数。"""

    def __init__(self, master: tk.Misc) -> None:
        super().__init__(master)
        self.title("环境光校准")
        self.resizable(False, False)
        self.results: queue.Queue = queue.Queue()
        self.var_low = tk.StringVar()
        self.var_high = tk.StringVar()
        self._sampling = False

        ttk.Label(
            self,
            text="分别在最暗、最亮两种环境下采样（每次约 4 秒）。\n"
            "采样会点亮摄像头；后台运行中会与本窗口抢占摄像头。",
            padding=12,
            justify="left",
        ).pack()
        rows = ttk.Frame(self, padding=(12, 0))
        rows.pack()
        for row, (label, var, cmd) in enumerate(
            (
                ("最暗读数", self.var_low, self._sample_low),
                ("最亮读数", self.var_high, self._sample_high),
            )
        ):
            ttk.Label(rows, text=f"{label}：", width=8).grid(row=row, column=0)
            ttk.Entry(rows, textvariable=var, width=10).grid(row=row, column=1)
            ttk.Button(rows, text="采样", command=cmd).grid(row=row, column=2, padx=6)
        buttons = ttk.Frame(self, padding=12)
        buttons.pack()
        ttk.Button(buttons, text="保存", command=self._save).pack(side="left", padx=4)
        ttk.Button(buttons, text="取消", command=self.destroy).pack(side="left", padx=4)
        self.after(DRAIN_MS, self._drain)
        self.grab_set()

    def _sample(self, which: str) -> None:
        if self._sampling:
            return
        self._sampling = True

        def job():
            value = al.sample_average(al.load_config())
            self.results.put((which, round(value, 1)))

        run_bg(job, self.results)

    def _sample_low(self) -> None:
        self._sample("low")

    def _sample_high(self) -> None:
        self._sample("high")

    def _drain(self) -> None:
        try:
            while True:
                which, value = self.results.get_nowait()
                var = self.var_low if which == "low" else self.var_high
                var.set(str(value))
                self._sampling = False
        except queue.Empty:
            pass
        if self.winfo_exists():
            self.after(DRAIN_MS, self._drain)

    def _save(self) -> None:
        try:
            low, high = float(self.var_low.get()), float(self.var_high.get())
        except ValueError:
            messagebox.showerror("校准", "请先采样或填入有效数值", parent=self)
            return
        if high - low < 15:
            messagebox.showerror(
                "校准", "两次读数差异过小（< 15），请在更极端的明暗场景下重试。", parent=self
            )
            return
        cfg = al.load_config()
        cfg["env_min"], cfg["env_max"] = round(low, 1), round(high, 1)
        al.save_config(cfg)
        messagebox.showinfo(
            "校准",
            f"校准完成：环境光映射 {cfg['env_min']} – {cfg['env_max']}。\n"
            "后台进程会在下一轮自动加载新配置。",
            parent=self,
        )
        self.destroy()


# ---------------------------------------------------------------- 启动

def _hide_console() -> None:
    """便携版由控制台子系统 exe 拉起 GUI 时，隐藏伴生的控制台窗口。

    仅隐藏、不 FreeConsole：OpenCV 在无控制台的 GUI 子系统进程
    （pythonw）下无法枚举摄像头，控制台子系统 + 隐藏窗口则不受影响。
    """
    try:
        hwnd = ctypes.windll.kernel32.GetConsoleWindow()
        if hwnd:
            ctypes.windll.user32.ShowWindow(hwnd, 0)  # SW_HIDE
    except Exception:
        pass


def run() -> int:
    try:  # 高 DPI 下文字更清晰
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        pass
    root = tk.Tk()
    try:
        ttk.Style().theme_use("vista")
    except tk.TclError:
        pass
    if getattr(sys, "frozen", False):
        _hide_console()
    App(root)
    root.mainloop()
    return 0


if __name__ == "__main__":
    sys.exit(run())
