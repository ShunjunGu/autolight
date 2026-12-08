# autolight

用笔记本摄像头测量环境光，自动调节内屏亮度（WMI 硬件背光，非滤镜）。
适用于无环境光传感器（ALS）的 Windows 笔记本，如 ASUS ROG Strix G614JV。

## 演示

[![AutoLight 30 秒演示：手挡摄像头，屏幕自动变暗](docs/demo.gif)](docs/AutoLight_30s.mp4)

摄像头测光 → WMI 硬件背光，不是软件滤镜；不联网、不存图；两步校准，便携 exe 拷走即用。

约 10 秒 GIF 节选 · [完整 30 秒视频（MP4，6.9 MB）](docs/AutoLight_30s.mp4) · [WebM 版](docs/AutoLight_30s.webm)

<details>
<summary>▶ 在页面内播放完整 30 秒视频</summary>

<video src="https://cdn.jsdelivr.net/gh/ShunjunGu/autolight@main/docs/AutoLight_30s.webm" controls muted width="100%"></video>

</details>

## 安装

要求：Windows 10/11，Python 3.10+，摄像头可用。

```bash
pip install -r requirements.txt
python autolight.py calibrate   # 先校准，再使用
```

可选：把仓库中的 `autolight.py` 路径写进 `~/.local/bin/light` 包装脚本，
即可在任何终端直接使用 `light` 命令。

## 图形界面（GUI）

```bash
python autolight.py        # 无参数即启动 GUI，等价于 light gui
```

tkinter 标准库实现，无新增运行时依赖。功能：

- 状态面板实时轮询（运行状态、当前亮度、环境读数/目标、最近错误）
- 启动 / 停止 / 立即调节 / 两步校准（采样最暗→采样最亮→保存）
- 全部配置项可视化编辑，保存后后台进程下一轮自动生效
- 摄像头采样等耗时操作在后台线程执行，界面不卡顿

## 便携版（Portable）

```bash
pip install -r requirements-dev.txt   # pyinstaller
python build_portable.py
```

产物：`dist/AutoLight/AutoLight.exe`（单文件，约 40–60 MB）。

- 双击启动 GUI（控制台窗口闪现后自动隐藏），命令行子命令同样可用：
  `AutoLight.exe status`、`AutoLight.exe start` 等
- **数据保存在 exe 旁的 `data/` 文件夹**，彻底便携、不写用户主目录；
  请放在可写目录运行，拷贝整个文件夹即可迁移配置
- 保持控制台子系统打包（非 `--windowed`）：GUI 子系统进程下 OpenCV
  无法枚举摄像头，控制台子系统 + 自动隐藏窗口则不受影响

## 隐私说明

- 摄像头画面**只在内存中计算平均灰度**，即刻丢弃，不保存任何图像或视频；
- 程序不含任何网络请求，所有数据仅保留在本机 `~/.autolight/`；
- 落盘内容仅为文本：配置、亮度数值、运行日志。

## 命令

```bash
light                        # 无参数启动图形界面
light start                 # 后台启动，默认每 20 秒采样
light start --interval 30   # 指定采样间隔（最小 3 秒）
light stop                  # 停止
light toggle                # 启动/停止切换
light status                # 查看状态（--json 输出机器可读格式）
light once                  # 立即采样并调节一次
light once --dry-run        # 只测光，不修改亮度
light calibrate             # 交互式校准最暗/最亮环境
light calibrate --luma-min 8 --luma-max 170   # 直接写入范围
light config show           # 查看配置
light config set interval_sec 30
light config reset          # 恢复默认
light tui                   # 终端控制面板
light gui                   # 图形控制面板
```

## 配置项（~/.autolight/config.json）

| 键 | 默认 | 说明 |
|---|---|---|
| interval_sec | 20 | 采样间隔（秒） |
| camera_id | 0 | 摄像头序号 |
| center_weight | 0.6 | 画面中心区域权重（其余为全图） |
| env_min / env_max | 8 / 170 | 环境光灰度范围，校准后更准确 |
| min_brightness / max_brightness | 10 / 95 | 输出亮度上下限 |
| gamma | 0.75 | 响应曲线指数，越小越早变亮 |
| smoothing | 0.35 | 每轮向目标靠拢的比例（防跳变） |
| deadband | 6 | 目标与当前亮度差小于该值时不调整 |
| dry_run | false | 调试用：只测光不写亮度 |

配置修改后，后台进程会在下一轮自动重新加载，无需重启。

## 文件位置

- 仓库根目录：`~/Documents/autolight/`（主程序 + GUI + 打包脚本）
- 配置/状态/日志/pid：源码运行在 `~/.autolight/`，便携版在 exe 旁 `data/`（运行时生成，不入库）
- 命令包装：`~/.local/bin/light`（Git Bash）、`light.cmd`（cmd/PowerShell）

## 资源占用（本机实测）

- 单次摄像头采样：约 2.7 秒（12 预热帧/5 采样帧）；缩至 6/3 帧约 2.2 秒，摄像头打开耗时占主要部分
- WMI 写亮度：约 22ms/次；读亮度约 7ms/次；仅在目标与当前亮度差 ≥ deadband 时写入
- 守护进程（20 秒间隔）：约 1.4% 单核 CPU、约 57MB 物理内存（工作集）、28–34 线程
- 摄像头占空比：20 秒间隔约 13%；45 秒间隔约 6%；60 秒间隔约 4.5%
- 磁盘：状态文件每轮覆盖（约 200B），日志约 0.26MB/月并自动轮转

建议笔记本电池模式下把 `interval_sec` 调到 45–60，可进一步降低唤醒与摄像头占用。

## 注意

- 每次采样会短暂点亮摄像头，Windows 摄像头指示灯会闪一下。
- 摄像头测的是人眼方向的反射光，强逆光或屏幕内容变化会造成读数偏差，建议先执行 `light calibrate`。
- 后台进程由 `taskkill /F` 终止，不做优雅退出；亮度保持最后设定值。
