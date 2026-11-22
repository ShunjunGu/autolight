#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""打包 autolight 便携版（PyInstaller onefile）。

用法：
  pip install -r requirements-dev.txt
  python build_portable.py

产物：dist/AutoLight/AutoLight.exe + 使用说明.txt

要点：
  - 单文件 exe 同时包含 GUI 与全部 CLI 子命令；
    双击启动 GUI，命令行照常使用（AutoLight.exe status …）。
  - 保持控制台子系统（不加 --windowed）：pythonw/GUI 子系统下
    OpenCV 无法枚举摄像头，GUI 启动后会自行隐藏控制台窗口。
  - 数据目录为 exe 旁的 data/（由 autolight._resolve_base 决定），
    彻底便携，不写入 %USERPROFILE%；请放在可写目录运行。
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DIST_DIR = ROOT / "dist" / "AutoLight"

# conda/x-cmd 风格发行版的依赖 DLL 位于 <prefix>/Library/bin，
# PyInstaller 无法从 .pyd 的依赖里解析到，需显式打包：
#   tk86t/tcl86t → tkinter（GUI 必需）
#   ffi          → _ctypes（msvcrt/DPI 探测必需）
#   liblzma/LIBBZ2 → 标准库压缩模块（保险起见一并打包）
MISSING_DLLS = ["tk86t.dll", "tcl86t.dll", "ffi.dll", "liblzma.dll", "LIBBZ2.dll"]


def find_extra_binaries() -> list[str]:
    """按候选目录搜索缺失 DLL，返回 --add-binary 参数列表。"""
    prefixes = {
        Path(sys.executable).resolve(),
        Path(sys.executable).resolve().parent,
        Path(getattr(sys, "base_exec_prefix", sys.exec_prefix)).resolve(),
    }
    search_dirs = []
    for prefix in prefixes:
        search_dirs += [prefix / "Library" / "bin", prefix / "DLLs", prefix]
    args = []
    seen = set()
    for name in MISSING_DLLS:
        for directory in search_dirs:
            path = directory / name
            if path.is_file() and name not in seen:
                seen.add(name)
                args += ["--add-binary", f"{path};."]
                break
        else:
            print(f"警告: 未找到 {name}（若源码运行正常则可忽略）")
    return args

README = """AutoLight 便携版 — 摄像头测环境光，自动调节内屏亮度

使用方法
  1. 双击 AutoLight.exe 打开图形界面（会闪一下控制台窗口，随即自动隐藏）。
  2. 点击「校准…」分别采样最暗/最亮环境，完成后点「启动」。

命令行同样可用：
  AutoLight.exe status        查看状态
  AutoLight.exe start         后台启动自动调光
  AutoLight.exe stop          停止
  AutoLight.exe once          立即采样调节一次
  AutoLight.exe calibrate     交互式校准（终端）
  AutoLight.exe --help        全部命令

数据位置
  配置/状态/日志都在 exe 旁的 data/ 文件夹内，删掉该文件夹即恢复默认；
  拷贝整个 AutoLight 文件夹即可迁移，不写用户主目录。

隐私
  摄像头画面只在内存中计算平均灰度，即刻丢弃，不保存任何图像；
  程序不含任何网络请求。

注意
  - 请放在可写目录运行（不要放 Program Files）。
  - 每次采样会短暂点亮摄像头指示灯。
  - 杀毒软件误报 PyInstaller 单文件时，请加入信任或改用源码运行。
"""


def main() -> int:
    try:
        import PyInstaller  # noqa: F401
    except ImportError:
        print("未安装 PyInstaller，请先执行: pip install -r requirements-dev.txt")
        return 1

    cmd = [
        sys.executable,
        "-m",
        "PyInstaller",
        "--noconfirm",
        "--clean",
        "--onefile",
        "--name",
        "AutoLight",
        # 注意：不加 --windowed，理由见模块 docstring。
        "--distpath",
        str(ROOT / "dist"),
        "--workpath",
        str(ROOT / "build"),
        "--specpath",
        str(ROOT / "build"),
        # 函数内延迟导入（cv2/numpy/win32com/autolight_gui）静态分析可识别，
        # 显式声明以防万一：
        "--hidden-import",
        "autolight_gui",
    ]
    cmd += find_extra_binaries()
    cmd.append(str(ROOT / "autolight.py"))
    print("开始打包（首次约 1–3 分钟）…")
    result = subprocess.run(cmd, cwd=str(ROOT))
    if result.returncode != 0:
        print("PyInstaller 打包失败")
        return 1

    DIST_DIR.mkdir(parents=True, exist_ok=True)
    exe = DIST_DIR / "AutoLight.exe"
    (ROOT / "dist" / "AutoLight.exe").replace(exe)
    (DIST_DIR / "使用说明.txt").write_text(README, encoding="utf-8")
    size = exe.stat().st_size / 1024 / 1024
    print(f"完成: {exe}  ({size:.1f} MB)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
