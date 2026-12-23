# Elink

Elink 是一款远程桌面与低延迟串流工具。Windows 和 Linux 客户端都可以观看或控制远程桌面。Linux 共享本机桌面为实验功能，取决于桌面环境和系统授权。

[下载 Windows、Linux 或 Android 版](https://github.com/yuyuyu501/elink/releases/latest) · [0.7.13 更新说明](releases/v0.7.13.md) · [历史版本](https://github.com/yuyuyu501/elink/releases)

[Android 原生工程](frontend/android/) 提供主控端源码。Android 12 及以上可在局域网内发现支持移动会话的 Windows 电脑。手机和电脑配置好受管证书后，可按证书权限观看或控制桌面。旧系统保留发现和连接验证。手机安装请选择正式签名的通用 APK。各端共用 [v1 互通约定](protocol/v1.md)。

## Linux 安装与远控

Ubuntu 24.04 amd64 可在下载目录执行 `sudo apt install ./Elink-0.7.13-linux-amd64.deb`，从应用菜单启动 Elink。卸载用 `sudo apt remove elink`。其他兼容的 x86_64 桌面系统可使用便携包：

```bash
tar -xzf Elink-0.7.13-linux-x64.tar.gz
./Elink/Elink
```

便携包需要兼容 Ubuntu 24.04 的运行库（glibc 2.39 或更新）、带 libx264 的系统 FFmpeg、Qt 所需的 XCB 或 Wayland 图形库和音频运行库。升级时安装新版 deb 或将便携包解压到新目录。Linux 暂不支持系统声音、跨端剪贴板、虚拟手柄或应用内自动安装更新。

在「我的设备」选择在线电脑，点击「进入桌面」请求键鼠控制，或选择「观看模式」。作为被控端时，Linux 还需要以下条件：

- **Wayland**：需要系统 Python 3、PyGObject、libportal、GStreamer、PipeWire 插件和桌面 Portal 后端。在系统窗口选择要共享的屏幕；授权仅包含画面时只能观看。重连时系统可能再次要求确认。
- **原生 X11**：需要本地图形会话、支持 `x11grab` 的 FFmpeg 和 XTest。该模式尚未完成原生 X11 实机验收。

## 跨网络连接桌面

选择在线电脑，点击「进入桌面」或「观看模式」。Android 主控选择「远程控制」或「仅观看」。首次连接和重连都不弹 Elink 确认框，不读取或更新 0.7.9 的逐设备配对记录。升级无需清空应用数据。**旧表里的允许和限制均不再生效**，请按下面的当前身份范围使用。

- **两台个人电脑**：未指定受管证书时，使用同一 Tailscale 用户拥有的两台在线电脑，通过各自的 Tailscale 地址连接。两端均需标准安装的 Tailscale 客户端和活动虚拟网卡。每次连接各自向本机服务核验双方的节点归属。仅加入同一虚拟网络、共享节点、带标签的节点或子网转发不满足条件。验证的是电脑所属账号，不是远端电脑上当前操作人的系统登录名；不要将这个模式用于多人共用的设备。
- **Android → Windows**：手机显示「在线」只表示收到了电脑公告，「验证连接」只检查信令能否往返。手机端尚未启用同一 Tailscale 账号免配证直连。远程控制和仅观看都需要管理方配置专用信任根、客户端证书和私钥访问权，电脑也须使用同一受管部署的证书。切换网络后请等电脑重新显示在线。
- **普通局域网、Radmin VPN 和其他网络**：两台电脑也可使用由同一专用信任机构签发的受管设备证书，具体部署要求见 [连接协议](protocol/v1.md)。仅网络可达不能共享桌面。
- **控制范围**：所有者设备可按本次选择访问；受管设备还受证书权限限制。选择观看、只授予观看或被控端关闭「允许远端键鼠」时，不开放输入。Wayland 的系统选屏和输入权限仍由本机桌面环境管理。

建议两端同时更新。旧端如仍要求本地配对，不能通过新端补建记录；仅支持明文共享的旧端不兼容。发现设备不代表可以访问桌面。

能发现设备但连接超时时，请检查被控端是否正在监听，以及路由和防火墙是否允许主控端访问会话端口（默认 `49321/TCP`）。Elink 不会自动修改防火墙。

## Windows 第一次连接

1. **两台电脑都安装或解压 Elink。** 安装版选择 `Elink-<版本>-windows-x64-setup.exe`。便携版选择 `Elink-<版本>-windows-x64.zip`，完整解压后运行 `Elink/Elink.exe`，不要单独复制 EXE。两种版本均内置 Python 运行时和 FFmpeg。
2. **让两台电脑处于互通的可信网络中。** 在两端启动 Elink，保持被控端运行。客户端会自动发现设备，无需先在被控端手动推流。连接条件见上方「跨网络连接桌面」。
3. **在主控端打开「我的设备」。** 点击目标电脑进入详情，选择「进入桌面」接管键鼠，或选择「观看模式」只看画面、听声音。多台电脑名称相似时，可在每台电脑左下角点击「本机」修改名称。
4. **连接后按 `F8` 打开控制中心。** 首次使用可以保留自动设置，按 `F10` 查看实际表现，再根据需要调整画面。

> 仅在可信局域网或已限制成员访问的虚拟专网中使用。不要将发现或会话端口直接暴露到公网。VPN 地址能互通并不意味着设备发现消息一定能到达。

## 画面设置

在主控端的远控窗口打开 **控制中心 → 画面设置**。例如，用电脑 A 控制电脑 B 时，桌面采集和编码在 B 上执行，解码和显示在 A 上执行。无需在两台电脑上选择相同的采集方式。

| 设置 | 在哪里生效 | 如何选择 |
| --- | --- | --- |
| 桌面采集方式 | B 采集桌面 | 自动、D3D11、DXCam、DXGI 或 Windows Graphics Capture（WGC）。菜单会显示实际使用的方式。 |
| 视频格式 | 两端协商 | H.264、H.265（HEVC）或 AV1。可用选项取决于两端能力。 |
| 视频编解码 → 编码器 | B 压缩画面 | 根据被控端的设备能力选择自动、软件或可用的硬件编码器。 |
| 视频编解码 → 解码器 | A 解码画面 | 根据主控端的设备能力选择。H.265 的软件解码统一显示为「软件 · hevc」。 |
| 显示方式 | A 显示画面 | 自动、GPU 纹理显示或 CPU 兼容显示。 |
| 分辨率、帧率、码率 | 当前视频流 | 帧率可选 30、60、90、120 FPS；码率滑块范围为 1–50 Mbps，松开滑块时提交。 |

**在线切换采集方式需要两端均为 0.7.2 或更高版本。** 选中后自动应用，无需手动断开。主控端按设备记住成功应用的偏好。切换失败时，程序会尝试在同一块屏幕上恢复原采集方式，并提示原因。连接旧版时沿用被控端原有设置。

Windows 混合显卡电脑会为所选采集方式匹配目标屏幕，可由核显采集、独显编码，无需更改系统显卡设置。跨显卡时先将画面读回内存。部分 NVIDIA 设备可将 WGC 采集的 D3D11 纹理直接交给 H.264 NVENC 编码。自动模式在必要时可以回退到同一显示器的 GDI 采集。

### 远控窗口快捷键

| 快捷键 | 操作 |
| --- | --- |
| `F8` | 打开或收起控制中心 |
| `F10` | 显示或隐藏性能叠加信息 |
| `F11` | 切换全屏 |
| `Ctrl+Alt+Shift+Z` | 释放键鼠输入 |
| `Ctrl+Alt+Shift+Q` | 断开当前连接 |

## 更新与排查

在 **设置 → 关于 → 检测更新** 中查看新版本。受支持的 Windows 打包版选择「更新」后会自动下载、校验并应用更新。更新会结束当前会话并重启 Elink，请先保存远端工作。源码运行或无法识别的程序目录不支持自动更新。

| 遇到的问题 | 先检查什么 |
| --- | --- |
| 列表里没有目标电脑 | 确认两端都在运行，在「设置 → 设备发现」查看状态。检查网络隔离、VPN 路由和防火墙是否允许 Elink 在可信网络通信。默认发现端口为 UDP 49320。 |
| 能看到设备，但无法进入桌面 | 确认对方未占用会话，检查默认会话监听端口 TCP 49321 是否可达。设备发现和会话连接按系统路由直连，不依赖系统代理。 |
| 设置了高帧率，实际帧率偏低 | 按 `F10` 查看统计。静止画面会降低采集频率；被控端资源紧张或网络积压时，会临时降低视频负载，压力缓解后逐步恢复，不改写保存的画质偏好。 |
| 更换采集方式后画面异常 | 查看采集菜单中的实际方式及失败原因，尝试切回「自动」。切换采集方式不会重置其他画质参数。 |
| 需要提交故障信息 | 在「设置 → 数据与诊断」打开日志目录或复制诊断信息。记录两端版本、故障时间以及当时的采集和编解码方式。公开日志前请隐去设备名、地址和个人路径。 |

Windows 数据目录默认为 `%LOCALAPPDATA%\Elink`，可通过 `ELINK_DATA_DIR` 指定其他目录。设置位于 `config/desktop.json`，桌面日志位于 `logs/desktop.log`。

## 从源码运行

项目支持 Python 3.11–3.13，Windows 构建工作流使用 Python 3.12。源码运行需要在 `PATH` 中提供带 `libx264` 的 FFmpeg。依赖版本以 [pyproject.toml](pyproject.toml) 为准。

在仓库根目录使用 PowerShell。首次运行时创建独立虚拟环境；已有环境可跳过创建步骤。

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".[dev]"
ffmpeg -hide_banner -encoders | findstr libx264
.\.venv\Scripts\python.exe main.py --version
.\.venv\Scripts\python.exe main.py --ui
```

源码入口不带参数时运行命令行媒体链路。打包后的 `Elink.exe` 和 `Elink` 默认打开桌面界面。

### 回归与自检

```powershell
$day = Get-Date -Format yyyyMMdd
.\.venv\Scripts\python.exe -m scripts.check
.\.venv\Scripts\python.exe main.py --self-test "out/self-tests/$day/desktop.json"
```

本地媒体闭环可单独验证采集、编码、MPEG-TS 封装、解码和 PNG 输出。它不经过网络，不能替代双机远控测试。

```powershell
$demo = "out/experiments/loopback"
New-Item -ItemType Directory -Force -Path $demo | Out-Null
.\.venv\Scripts\python.exe main.py --mode loopback --duration 3 --width 640 --height 360 `
    --out "$demo/demo.ts" --frames-dir "$demo/frames"
```

### 移动端预览

[移动端联调服务](frontend/dev_server.py) 用于预览浏览器界面，提供低频快照，不是桌面端的 WebRTC 视频流。默认仅监听本机，启动后访问 `http://127.0.0.1:8099/mobile/`。

```powershell
.\.venv\Scripts\python.exe frontend/dev_server.py --port 8099
```

## 构建与发布

正式版本由 [Desktop Release 工作流](.github/workflows/windows-release.yml) 分平台构建并验证。三端全部通过后，统一发布 Windows ZIP、EXE、Linux tar.gz、deb、Android APK、AAB、`SHA256SUMS.txt` 和 `verification.json`。

本地构建说明见 [RELEASING.md](RELEASING.md)，第三方组件说明见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。
