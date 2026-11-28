#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""autolight — 摄像头测环境光，自动调节笔记本内屏亮度（WMI）。

状态文件位于 ~/.autolight/：
  config.json     用户配置
  status.json     后台最近一次采样状态
  autolight.pid   后台进程 PID
  autolight.log   运行日志

用法：
  light                         无参数启动图形界面（GUI）
  light start [--interval 秒]   后台启动
  light stop                    停止
  light toggle                  启动/停止切换
  light status [--json]         查看状态
  light once [--dry-run]        单次采样并调节
  light calibrate               交互式校准环境光范围
  light tui                     终端控制面板
  light gui                     图形控制面板（等价于无参数）
  light config show|set|reset|path
  light run                     前台运行（调试）
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path

def _resolve_base() -> Path:
    """数据目录：源码运行在 ~/.autolight；便携版（PyInstaller frozen）在 exe 旁 data/。"""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent / "data"
    return Path.home() / ".autolight"


BASE = _resolve_base()
CONFIG_PATH = BASE / "config.json"
STATUS_PATH = BASE / "status.json"
STATUS_TMP = BASE / "status.tmp"
PID_PATH = BASE / "autolight.pid"
LOG_PATH = BASE / "autolight.log"

DEFAULTS = {
    "camera_id": 0,
    "interval_sec": 20,
    "warmup_frames": 12,
    "sample_frames": 5,
    "center_weight": 0.6,
    "env_min": 8.0,
    "env_max": 170.0,
    "min_brightness": 10,
    "max_brightness": 95,
    "gamma": 0.75,
    "smoothing": 0.35,
    "deadband": 6,
    "dry_run": False,
}

VERSION = "1.1.0"


# ---------------------------------------------------------------- 基础工具

def ensure_base() -> None:
    BASE.mkdir(parents=True, exist_ok=True)


def log(message: str) -> None:
    ensure_base()
    try:
        if LOG_PATH.exists() and LOG_PATH.stat().st_size > 512 * 1024:
            LOG_PATH.replace(LOG_PATH.with_suffix(".log.1"))
    except OSError:
        pass
    line = f"{time.strftime('%Y-%m-%d %H:%M:%S')} {message}\n"
    try:
        with LOG_PATH.open("a", encoding="utf-8") as fh:
            fh.write(line)
    except OSError:
        pass


def load_config() -> dict:
    ensure_base()
    cfg = dict(DEFAULTS)
    try:
        if CONFIG_PATH.exists():
            data = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                for key in DEFAULTS:
                    if key in data:
                        cfg[key] = data[key]
    except (OSError, ValueError):
        pass
    return cfg


def save_config(cfg: dict) -> None:
    ensure_base()
    CONFIG_PATH.write_text(
        json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def read_pid():
    try:
        return int(PID_PATH.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return None


def pid_alive(pid) -> bool:
    if not pid:
        return False
    try:
        result = subprocess.run(
            ["tasklist", "/FI", f"PID eq {pid}", "/NH"],
            capture_output=True,
            text=True,
            timeout=10,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return str(pid) in result.stdout
    except (OSError, subprocess.SubprocessError):
        return False


def write_status(**fields) -> None:
    ensure_base()
    data = {"pid": os.getpid(), "updated": time.time()}
    data.update(fields)
    try:
        STATUS_TMP.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        os.replace(STATUS_TMP, STATUS_PATH)
    except OSError:
        pass


def read_status() -> dict:
    try:
        data = json.loads(STATUS_PATH.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


# ------------------------------------------------------------ 亮度（WMI）

class Brightness:
    """通过 root\\wmi 读写内屏亮度，连接可复用。"""

    def __init__(self) -> None:
        self._service = None
        self._methods = None

    def _connect(self) -> None:
        import win32com.client  # pywin32

        locator = win32com.client.Dispatch("WbemScripting.SWbemLocator")
        self._service = locator.ConnectServer(".", "root\\wmi")

    def _load_methods(self) -> None:
        if self._service is None:
            self._connect()
        self._methods = list(
            self._service.ExecQuery("SELECT * FROM WmiMonitorBrightnessMethods")
        )

    def get(self):
        try:
            if self._service is None:
                self._connect()
            for item in self._service.ExecQuery(
                "SELECT CurrentBrightness FROM WmiMonitorBrightness"
            ):
                return int(item.CurrentBrightness)
        except Exception as exc:  # COM 错误类型较多，统一记录
            log(f"WMI 读取亮度失败: {exc}")
        return None

    def set(self, level):
        level = max(0, min(100, int(round(level))))
        try:
            if self._service is None:
                self._connect()
            if not self._methods:
                self._load_methods()
            if not self._methods:
                raise RuntimeError("未找到 WmiMonitorBrightnessMethods")
            for method in self._methods:
                # 直接调用 WmiSetBrightness(1, level) 会被 WMI 拒绝（无效参数），
                # 通过 InParameters + ExecMethod_ 显式传参才能成功。
                params = (
                    method.Methods_("WmiSetBrightness")
                    .InParameters.SpawnInstance_()
                )
                params.Properties_.Item("Timeout").Value = 1
                params.Properties_.Item("Brightness").Value = level
                method.ExecMethod_("WmiSetBrightness", params)
            return level
        except Exception as exc:
            log(f"WMI 设置亮度失败: {exc}")
            return None


# ---------------------------------------------------------------- 测光

def measure_luma(cfg: dict) -> float:
    """打开摄像头采样，返回亮度加权读数（0-255）。"""
    import cv2
    import numpy as np

    camera_id = int(cfg["camera_id"])
    cap = cv2.VideoCapture(camera_id, cv2.CAP_DSHOW)
    if not cap.isOpened():
        cap.release()
        cap = cv2.VideoCapture(camera_id)
    if not cap.isOpened():
        raise RuntimeError("无法打开摄像头（可能被其他程序占用）")
    try:
        frame = None
        for _ in range(max(1, int(cfg["warmup_frames"]))):
            ok, frame = cap.read()
            time.sleep(0.03)
        weight = float(cfg["center_weight"])
        values = []
        for _ in range(max(1, int(cfg["sample_frames"]))):
            ok, frame = cap.read()
            if ok and frame is not None:
                gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
                height, width = gray.shape
                center = gray[height // 4:height * 3 // 4, width // 4:width * 3 // 4]
                values.append(
                    float(center.mean()) * weight + float(gray.mean()) * (1 - weight)
                )
            time.sleep(0.02)
        if not values:
            raise RuntimeError("摄像头未返回有效画面")
        return float(np.mean(values))
    finally:
        cap.release()


def map_target(luma: float, cfg: dict) -> float:
    """环境光读数映射为目标亮度百分比。"""
    low = float(cfg["env_min"])
    high = float(cfg["env_max"])
    span = max(1.0, high - low)
    normalized = (luma - low) / span
    normalized = 0.0 if normalized < 0 else 1.0 if normalized > 1 else normalized
    normalized = normalized ** float(cfg["gamma"])
    minimum = float(cfg["min_brightness"])
    maximum = float(cfg["max_brightness"])
    return minimum + normalized * (maximum - minimum)


# ------------------------------------------------------------ 后台进程

def start_daemon(cfg: dict, verbose: bool = True) -> int:
    pid = read_pid()
    if pid and pid_alive(pid):
        if verbose:
            print(f"已在运行 (PID {pid})")
        return 1
    ensure_base()
    # pythonw.exe 无控制台时 OpenCV 无法枚举摄像头（can't capture by index），
    # 因此统一用 python.exe，并通过 CREATE_NO_WINDOW 隐藏控制台窗口。
    # 便携版（frozen）下 sys.executable 即 AutoLight.exe，自身可作为守护进程入口。
    if getattr(sys, "frozen", False):
        runner = Path(sys.executable).resolve()
        cmd = [str(runner), "_daemon"]
        workdir = str(runner.parent)
    else:
        script = Path(__file__).resolve()
        runner = Path(sys.executable)
        cmd = [str(runner), str(script), "_daemon"]
        workdir = str(script.parent)
    flags = 0
    if os.name == "nt":
        # CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP
        flags = 0x08000000 | 0x00000200
    # onefile 便携版必须清除 PyInstaller 内部环境变量（_MEIPASS* / _PYI_*）：
    # 子进程若继承，bootloader 会复用父进程的临时解包目录并跳过部分初始化，
    # 导致 pywintypes 等模块加载失败（win32com 报 not in frozen sys.path）。
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("_MEIPASS", "_PYI_"))
    }
    try:
        subprocess.Popen(
            cmd,
            cwd=workdir,
            env=env,
            creationflags=flags,
            close_fds=True,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except OSError as exc:
        if verbose:
            print(f"启动失败: {exc}")
        return 1
    deadline = time.time() + 5
    while time.time() < deadline:
        new_pid = read_pid()
        if new_pid and pid_alive(new_pid):
            if verbose:
                print(f"已启动 (PID {new_pid})，采样间隔 {cfg['interval_sec']} 秒")
            return 0
        time.sleep(0.1)
    if verbose:
        print(f"启动失败，请查看日志: {LOG_PATH}")
    return 1


def stop_daemon(verbose: bool = True) -> bool:
    pid = read_pid()
    if not pid or not pid_alive(pid):
        PID_PATH.unlink(missing_ok=True)
        if verbose:
            print("autolight 未在运行")
        return False
    try:
        subprocess.run(
            ["taskkill", "/PID", str(pid), "/F"],
            capture_output=True,
            text=True,
            timeout=10,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        if verbose:
            print(f"停止失败: {exc}")
        return False
    for _ in range(30):
        if not pid_alive(pid):
            break
        time.sleep(0.1)
    PID_PATH.unlink(missing_ok=True)
    if verbose:
        print("autolight 已停止")
    return True


def daemon_main() -> None:
    ensure_base()
    readable_cfg = load_config()
    try:
        PID_PATH.write_text(str(os.getpid()), encoding="utf-8")
        last_mtime = CONFIG_PATH.stat().st_mtime if CONFIG_PATH.exists() else 0.0
        brightness = Brightness()
        last_target = None
        log("daemon 启动")
        while True:
            try:
                if CONFIG_PATH.exists():
                    mtime = CONFIG_PATH.stat().st_mtime
                    if mtime != last_mtime:
                        readable_cfg = load_config()
                        last_mtime = mtime
                        log("配置已重新加载")
                luma = measure_luma(readable_cfg)
                target = map_target(luma, readable_cfg)
                current = brightness.get()
                if last_target is None:
                    base = current if current is not None else target
                else:
                    base = last_target
                applied = base + (target - base) * float(readable_cfg["smoothing"])
                note = "applied"
                # 死区比较“目标 vs 当前”，避免平滑中间值被误判为无需调整
                if (
                    current is not None
                    and abs(target - current) < float(readable_cfg["deadband"])
                ):
                    applied = current
                    note = "hold"
                if readable_cfg.get("dry_run"):
                    note = "dry-run"
                    applied = target
                    last_target = applied
                    write_status(
                        running=True,
                        luma=round(luma, 1),
                        target=round(target, 1),
                        applied=round(applied, 1),
                        current=current,
                        note=note,
                    )
                else:
                    written = brightness.set(applied)
                    if written is None:
                        raise RuntimeError("WMI 写入亮度失败")
                    last_target = written
                    write_status(
                        running=True,
                        luma=round(luma, 1),
                        target=round(target, 1),
                        applied=round(written, 1),
                        current=brightness.get(),
                        note=note,
                    )
                    applied = written
                log(
                    f"luma={luma:.1f} target={target:.1f} "
                    f"applied={applied} note={note}"
                )
            except Exception as exc:
                write_status(running=True, error=str(exc))
                log(f"循环异常: {exc}")
            time.sleep(max(3.0, float(readable_cfg["interval_sec"])))
    finally:
        try:
            PID_PATH.unlink()
        except OSError:
            pass
        log("daemon 退出")


# ---------------------------------------------------------------- 单次执行

def run_once(cfg: dict, apply: bool = True):
    try:
        luma = measure_luma(cfg)
    except Exception as exc:
        return 1, f"测量失败: {exc}"
    target = map_target(luma, cfg)
    brightness = Brightness()
    current = brightness.get()
    lines = [
        f"环境光读数: {luma:.1f}/255",
        f"目标亮度: {target:.0f}%  (当前 {current if current is not None else '?'}%)",
    ]
    if not apply or cfg.get("dry_run"):
        lines.append("dry-run: 未修改亮度")
        return 0, "\n".join(lines)
    written = brightness.set(target)
    if written is None:
        lines.append(f"写入亮度失败，请查看日志: {LOG_PATH}")
        return 1, "\n".join(lines)
    lines.append(f"已设置亮度: {written}%")
    return 0, "\n".join(lines)


# ---------------------------------------------------------------- 校准

def sample_average(cfg: dict, times: int = 3, gap: float = 0.5) -> float:
    values = []
    for index in range(times):
        values.append(measure_luma(cfg))
        if index < times - 1:
            time.sleep(gap)
    return sum(values) / len(values)


def cmd_calibrate(args) -> int:
    cfg = load_config()
    if args.luma_min is not None or args.luma_max is not None:
        if args.luma_min is None or args.luma_max is None:
            print("--luma-min 与 --luma-max 需同时提供")
            return 2
        low, high = float(args.luma_min), float(args.luma_max)
        if high - low < 10:
            print("环境光上下限差值需 ≥ 10")
            return 2
    else:
        print("校准：分别采样最暗与最亮两种环境，每次约 2 秒。")
        try:
            input("1/2 请将房间调到最暗（关灯、拉窗帘），然后按回车…")
            print("采样中…")
            low = sample_average(cfg)
            print(f"    最暗读数: {low:.1f}/255")
            input("2/2 请将房间调到最亮（开灯或白天），然后按回车…")
            print("采样中…")
            high = sample_average(cfg)
            print(f"    最亮读数: {high:.1f}/255")
        except (EOFError, KeyboardInterrupt):
            print("\n已取消")
            return 1
        if high - low < 15:
            print("两次读数差异过小（< 15），请在更极端的明暗场景下重试。")
            return 1
    cfg["env_min"], cfg["env_max"] = round(low, 1), round(high, 1)
    save_config(cfg)
    print(f"校准完成：环境光映射 {cfg['env_min']} – {cfg['env_max']}")
    pid = read_pid()
    if pid and pid_alive(pid):
        print("后台进程会在下一轮自动加载新配置")
    return 0


# ---------------------------------------------------------------- 状态

def status_lines(cfg: dict, pid, alive: bool, status: dict, current) -> list:
    lines = [
        "=" * 62,
        " autolight · 摄像头自动亮度",
        "=" * 62,
        f" 自动调光 : {'运行中' if alive else '已停止'}"
        + (f" (PID {pid})" if alive else ""),
        f" 当前亮度 : {current if current is not None else '不可用'}%",
        f" 采样间隔 : {cfg['interval_sec']} 秒",
        f" 亮度范围 : {cfg['min_brightness']}% – {cfg['max_brightness']}%",
        f" 环境映射 : {cfg['env_min']} – {cfg['env_max']} (灰度 0–255)",
    ]
    if status.get("updated"):
        age = max(0, int(time.time() - float(status["updated"])))
        lines.append(f" 最近采样 : {age} 秒前")
        if status.get("luma") is not None:
            lines.append(
                f" 环境读数 : {status.get('luma')}  |  目标 {status.get('target')}%"
                f"  |  实际 {status.get('current')}%"
            )
        if status.get("note"):
            lines.append(f" 上次动作 : {status.get('note')}")
        if status.get("error"):
            lines.append(f" 最近错误 : {status.get('error')}")
    else:
        lines.append(" 最近采样 : 无")
    lines.append("=" * 62)
    lines.append(f" 配置: {CONFIG_PATH}")
    lines.append(f" 日志: {LOG_PATH}")
    lines.append("=" * 62)
    return lines


def cmd_status(args) -> int:
    cfg = load_config()
    pid = read_pid()
    alive = pid_alive(pid)
    status = read_status()
    current = Brightness().get()
    if args.json:
        payload = {
            "running": alive,
            "pid": pid if alive else None,
            "current_brightness": current,
            "config": cfg,
            "status": status,
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0
    print("\n".join(status_lines(cfg, pid, alive, status, current)))
    return 0


# ---------------------------------------------------------------- 配置

def cmd_config(args) -> int:
    cfg = load_config()
    if args.action == "path":
        print(CONFIG_PATH)
        return 0
    if args.action == "show":
        print(json.dumps(cfg, ensure_ascii=False, indent=2))
        return 0
    if args.action == "reset":
        save_config(dict(DEFAULTS))
        print("已恢复默认配置")
        return 0
    key = args.key
    if key not in DEFAULTS:
        print("未知配置项。可用: " + ", ".join(DEFAULTS))
        return 2
    if args.value is None:
        print("用法: light config set <键> <值>")
        return 2
    default = DEFAULTS[key]
    raw = args.value
    try:
        if isinstance(default, bool):
            value = raw.strip().lower() in ("1", "true", "yes", "on")
        elif isinstance(default, int):
            value = int(float(raw))
        elif isinstance(default, float):
            value = float(raw)
        else:
            value = raw
    except ValueError:
        print("值格式不正确")
        return 2
    cfg[key] = value
    save_config(cfg)
    print(f"{key} = {value}")
    return 0


# ---------------------------------------------------------------- TUI

def is_windows_console() -> bool:
    if os.name != "nt":
        return False
    try:
        import ctypes

        for std_handle in (-11, -10):  # STDOUT, STDIN
            handle = ctypes.windll.kernel32.GetStdHandle(std_handle)
            mode = ctypes.c_uint32()
            if not ctypes.windll.kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
                return False
        return sys.stdin.isatty()
    except Exception:
        return False


def read_key(prompt: str) -> str:
    sys.stdout.write(prompt)
    sys.stdout.flush()
    if is_windows_console():
        import msvcrt

        while True:
            if msvcrt.kbhit():
                char = msvcrt.getwch()
                if char in ("\x00", "\xe0"):
                    msvcrt.getwch()
                    continue
                if char in ("\r", "\n"):
                    print()
                    return ""
                print(char)
                return char.lower()
            time.sleep(0.05)
    try:
        return (input().strip()[:1] or "").lower()
    except EOFError:
        return "q"


def pause(msg: str = "按回车返回…") -> None:
    print()
    if is_windows_console():
        print(msg, end="", flush=True)
        import msvcrt

        msvcrt.getwch()
        print()
    else:
        try:
            input(msg)
        except EOFError:
            pass


TUI_HELP = """
 [s] 启动   在后台启动自动调光进程（等效命令: light start）
 [x] 停止   停止后台调光进程（等效命令: light stop）
 [t] 切换   运行中则停止，已停止则启动（等效命令: light toggle）
 [o] 单次   立即采样一次并调节亮度（等效命令: light once）
 [c] 校准   交互式校准环境光最暗/最亮范围（等效命令: light calibrate）
 [e] 路径   显示配置文件与日志文件位置
 [r] 刷新   重新读取状态并刷新面板（直接按回车效果相同）
 [h] 帮助   显示本说明
 [q] 退出   退出终端面板

提示：主界面顶部为当前状态（运行、亮度、采样、映射范围）。
"""


def show_tui_help() -> None:
    print(TUI_HELP.strip())
    pause()


def cmd_tui() -> int:
    os.system("")  # 启用 Windows 控制台 ANSI
    hide_cursor, show_cursor = "\x1b[?25l", "\x1b[?25h"
    sys.stdout.write(hide_cursor)
    sys.stdout.flush()
    line_mode = not is_windows_console()
    try:
        while True:
            cfg = load_config()
            pid = read_pid()
            alive = pid_alive(pid)
            status = read_status()
            current = Brightness().get()
            sys.stdout.write("\x1b[2J\x1b[H")
            print("\n".join(status_lines(cfg, pid, alive, status, current)))
            print()
            print(" [s] 启动   [x] 停止   [t] 切换   [o] 单次调节")
            print(" [c] 校准   [e] 路径   [h] 帮助   [r] 刷新   [q] 退出")
            if line_mode:
                print(" (当前终端为行模式：输入字母后按回车)")
            char = read_key("\n 命令> " if not line_mode else "\n 命令> ")
            if char in ("q",):
                break
            if char == "s":
                start_daemon(load_config())
                pause()
            elif char == "x":
                stop_daemon()
                pause()
            elif char == "t":
                if pid and pid_alive(pid):
                    stop_daemon()
                else:
                    start_daemon(load_config())
                pause()
            elif char == "o":
                code, text = run_once(load_config(), apply=True)
                print(text)
                pause()
            elif char == "c":
                cmd_calibrate(argparse.Namespace(luma_min=None, luma_max=None))
                pause()
            elif char == "e":
                print(f"配置: {CONFIG_PATH}")
                print(f"日志: {LOG_PATH}")
                pause()
            elif char == "h":
                show_tui_help()
            elif char in ("r", ""):
                continue
            else:
                print(f"未知命令: {char}")
                pause()
    except KeyboardInterrupt:
        pass
    finally:
        sys.stdout.write(show_cursor)
        sys.stdout.flush()
    return 0


# ---------------------------------------------------------------- 入口

def launch_gui() -> int:
    """启动图形界面；frozen（便携版）下同时隐藏控制台窗口。"""
    try:
        import autolight_gui
    except Exception as exc:  # tkinter 缺失或模块异常时退回命令行
        print(f"GUI 启动失败: {exc}")
        return 1
    return autolight_gui.run()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="light", description="摄像头测光自动亮度（autolight）"
    )
    parser.add_argument("--version", action="version", version=f"autolight {VERSION}")
    sub = parser.add_subparsers(dest="cmd")

    start = sub.add_parser("start", help="后台启动自动调光")
    start.add_argument("--interval", type=int, help="采样间隔（秒，最小 3）")

    sub.add_parser("stop", help="停止后台调光")
    sub.add_parser("toggle", help="启动/停止切换")

    status = sub.add_parser("status", help="查看状态")
    status.add_argument("--json", action="store_true", help="输出 JSON")

    once = sub.add_parser("once", help="执行一次采样与调节")
    once.add_argument("--dry-run", action="store_true", help="只测光不修改亮度")

    calibrate = sub.add_parser("calibrate", help="校准环境光范围")
    calibrate.add_argument("--luma-min", type=float, help="最暗环境读数")
    calibrate.add_argument("--luma-max", type=float, help="最亮环境读数")

    config = sub.add_parser("config", help="配置管理")
    config.add_argument("action", choices=["show", "set", "reset", "path"])
    config.add_argument("key", nargs="?")
    config.add_argument("value", nargs="?")

    sub.add_parser("tui", help="终端控制面板")
    sub.add_parser("gui", help="图形控制面板")
    sub.add_parser("run", help="前台运行（调试）")
    sub.add_parser("_daemon", help=argparse.SUPPRESS)
    return parser


def main(argv=None) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

    parser = build_parser()
    args = parser.parse_args(argv)
    if not args.cmd:
        return launch_gui()

    if args.cmd == "start":
        cfg = load_config()
        if args.interval is not None:
            cfg["interval_sec"] = max(3, int(args.interval))
            save_config(cfg)
        return start_daemon(cfg)
    if args.cmd == "stop":
        return 0 if stop_daemon() else 1
    if args.cmd == "toggle":
        pid = read_pid()
        if pid and pid_alive(pid):
            stop_daemon()
            return 0
        return start_daemon(load_config())
    if args.cmd == "status":
        return cmd_status(args)
    if args.cmd == "once":
        code, text = run_once(load_config(), apply=not args.dry_run)
        print(text)
        return code
    if args.cmd == "calibrate":
        return cmd_calibrate(args)
    if args.cmd == "config":
        return cmd_config(args)
    if args.cmd == "tui":
        return cmd_tui()
    if args.cmd == "gui":
        return launch_gui()
    if args.cmd in ("run", "_daemon"):
        daemon_main()
        return 0
    parser.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main())
