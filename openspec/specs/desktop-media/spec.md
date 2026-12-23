# 桌面媒体

## Purpose

取得并传输已授权的桌面画面，通过主控端可用的解码和渲染路径显示。支持的 Windows 会话也可传输系统声音。

## Requirements

### Requirement: 按平台和已选显示器执行采集

被控端 MUST 在获准共享后按平台采集，保持会话所选显示器。Windows 自动策略可在同一显示器尝试可用后端，必要时回退 GDI。WGC 拒绝授权时 MUST 停止这一尝试，禁止通过 GDI 绕过拒绝。Linux MUST 只提供 `auto` 策略，原生 X11 使用 `x11grab`，Wayland 使用经 Portal 获授的 PipeWire 画面。支持实际后端报告的会话可将 `capture_actual` 用于展示。

#### Scenario: Windows 自动采集与同屏回退

- **GIVEN** Windows 被控端使用自动策略并已确定共享显示器
- **WHEN** 优先后端无法启动且没有发生授权拒绝
- **THEN** 尝试同一显示器上的其他可用后端，失败时报告原因

#### Scenario: WGC 授权拒绝

- **GIVEN** 启动 Windows 自动采集时尝试 WGC
- **WHEN** WGC 返回授权拒绝
- **THEN** 终止尝试并报告拒绝，不切换到 GDI

### Requirement: 按角色匹配视频编解码能力

媒体协商 MUST 从被控端可用的编码器和主控端可用的解码器选取同一视频格式。协商支持 H.264、H.265 或 AV1，实际选项由探测结果决定。当前配置尝试 MUST 使用自己的 `revision`，旧尝试的结果不能取代当前结果。未协商编解码扩展的会话 MUST 沿用 H.264 兼容路径。

#### Scenario: 两端只具备部分共同能力

- **GIVEN** 被控端可以编码 H.264 和 H.265，主控端只能解码 H.264
- **WHEN** 以自动编解码偏好连接
- **THEN** 选择两端可运行的 H.264 组合

#### Scenario: 新旧桌面端连接

- **GIVEN** 对端未声明编解码协商扩展
- **WHEN** 共享获准并开始准备媒体
- **THEN** 使用兼容的 H.264 路径

### Requirement: WebRTC 传输、首帧与解码恢复

设备列表发起的桌面会话 MUST 经 v1 交换 WebRTC 信令。主控端解码并提交本次画面的首帧后才可推进 `active`。实时接收 MUST 限制待解码队列，在可恢复的损坏或积压时等待完整恢复帧，丢弃旧的待解码内容。无法恢复的错误 MUST 保留失败信息并走会话失败流程。渲染端 MUST 能使用 CPU 兼容显示，GPU 显示不可用时保留可显示画面。

#### Scenario: 解码积压后重新出帧

- **GIVEN** WebRTC 接收仍在运行，实时视频解码队列积压
- **WHEN** 达到恢复条件且收到新的完整恢复帧
- **THEN** 丢弃旧队列，从恢复点继续解码，旧代际帧不覆盖新画面

#### Scenario: 系统声音能力受平台限制

- **GIVEN** Windows 被控端建立 WebRTC 桌面媒体会话
- **WHEN** 系统环回采集和主控端 Windows 播放均可用
- **THEN** 主控端可播放系统声音并可调音量，观看权限也可听取声音

### Requirement: 会话内画质更新与资源适配

会话 MUST 按双方实际协商的能力提供画质更新。启用在线采集切换时，被控端 MUST 保持当前共享显示器，切换失败时尝试恢复原采集方式并报告原因。主控端 MUST 在变更成功后按设备记住相关偏好。运行时因负载或网络积压进行的自动调节 MUST 保持在配置约束内，压力缓解后逐步恢复，且不得改写保存的偏好。

#### Scenario: 在线切换采集后端失败

- **GIVEN** 双端支持在线切换且当前画面正常
- **WHEN** 同一显示器上的新采集后端未能输出首帧
- **THEN** 尝试恢复原有后端和画质配置，并提示本次切换失败

### Requirement: 文件串流的帧率、像素与重开边界

文件发送端 MUST 按采集时间戳选择需要编码的帧。限帧只丢弃提前到达的画面，不能把预览保留的上一帧重复写入文件。BGRA 与 RGBA 互换时 MUST 保留透明度并排除行尾填充。重新运行同一条管线时 MUST 隔离上一轮的队列、停止信号、迟到画面和统计；上一轮仍在使用设备时不得并发重开。

#### Scenario: 60 fps 录制限制为 24 fps

- **GIVEN** 从 0 开始以 60 fps 采集，时间基为 90 kHz，队列未溢出
- **WHEN** 发送端将前六帧限制到 24 fps
- **THEN** 只编码时间戳为 0、4500、7500 的三帧，记录三次限帧丢弃；不限帧或目标高于源帧率时保留全部六帧

#### Scenario: 解码失败后再次播放

- **GIVEN** 旧流解码出错，仍有排队的包或迟到的画面
- **WHEN** 旧工作线程已退出，调用方提供新流并再次启动接收管线
- **THEN** 只显示新流画面，时间戳和计数从新流开始，旧流的统计保持不变

#### Scenario: 解码回调未退出时重开

- **GIVEN** 上一轮关闭等待超时，输出线程仍停留在画面回调中
- **WHEN** 调用方尝试复用同一编解码器
- **THEN** 拒绝重开，待旧线程退出后允许再次使用；即使上一轮没有产出首帧，也不能把本轮耗时写进上一轮的统计

#### Scenario: 原始画面存在行尾填充

- **GIVEN** 输入为带行距的交错像素或原生 YUV420P、NV12 平面
- **WHEN** 写入原始视频流
- **THEN** 只输出各平面的可见字节，保留奇数尺寸的末行和末列色度，不改变原帧的时间戳；格式不匹配或像素不足时拒绝该帧

#### Scenario: 解码输出在一帧中途结束

- **GIVEN** 解码器输出定长 BGRA 帧或多声道 PCM 采样
- **WHEN** 正常读到流尾时，最后一帧像素或最后一组声道采样不完整
- **THEN** 报告截断，不补零伪造内容；声道对齐但不足整帧的尾段音频按实际样本数交付

## 实现与回归追踪

- 文件限帧、重开隔离与输出完整性见 [video_pipeline.py](../../../backend/pipeline/video_pipeline.py)、[receive_pipeline.py](../../../backend/pipeline/receive_pipeline.py)、[test_mpegts_roundtrip.py](../../../tests/test_mpegts_roundtrip.py)、[test_stream_latency.py](../../../tests/test_stream_latency.py)、[test_video_filters.py](../../../tests/test_video_filters.py)、[test_error_report.py](../../../tests/test_error_report.py) 和 [test_audio_and_session.py](../../../tests/test_audio_and_session.py)。

- Windows 同屏采集、启动回退、WGC 拒绝和探测失败的覆盖见 [dxgi_desktop_duplication.py](../../../backend/media/video/capture/windows/dxgi_desktop_duplication.py) 和 [test_stream_latency.py](../../../tests/test_stream_latency.py)。Linux 的 X11、Portal 采集和首帧条件见 [pipewire.py](../../../backend/media/video/capture/linux/pipewire.py)、[portal.py](../../../backend/media/video/capture/linux/portal.py)、[test_linux_remote.py](../../../tests/test_linux_remote.py) 和 [test_linux_portal.py](../../../tests/test_linux_portal.py)。
- 能力探测、编解码选择和在线设置分别由后端探测、桌面连接和会话服务承担。回归覆盖仅公布实测可用的实现、进程内软件编解码和恢复帧。详见 [probe.py](../../../backend/media/video/codec/probe.py)、[connection.py](../../../frontend/desktop/connection.py)、[service.py](../../../frontend/desktop/service.py) 和 [test_codec_selection.py](../../../tests/test_codec_selection.py)。
- WebRTC 运行链路和双端轨道在 [peer_connection.py](../../../backend/transport/webrtc/peer_connection.py) 与 [media_track.py](../../../backend/transport/webrtc/media_track.py)。队列恢复、渲染回退和资源适配的回归见 [test_stream_latency.py](../../../tests/test_stream_latency.py)、[test_device_ui.py](../../../tests/test_device_ui.py) 和 [test_resource_adaptation.py](../../../tests/test_resource_adaptation.py)。

## 已知缺口与验证边界

- Linux 桌面端暂未交付系统声音。Wayland 被控为实验能力，发布说明记录了 Windows 主控到 Rocky Linux Wayland 源码版的实机验证。原生 X11 被控仍缺实机验收。Android 原生端现阶段只验证信令。详见 [0.7.5 发布说明](../../../releases/v0.7.5.md) 和 [项目说明](../../../README.md)。
- WGC 的纹理直达 NVENC 依赖兼容的 NVIDIA 硬件及运行库，其他路径可能读回内存。模拟回归和本地 MPEG-TS 闭环分别覆盖错误处理和本地媒体处理，双机 WebRTC、硬件编解码及显示路径仍须分别验证。详见 [d3d11_encoder.py](../../../backend/media/video/codec/d3d11_encoder.py)、[test_mpegts_roundtrip.py](../../../tests/test_mpegts_roundtrip.py) 和 [项目说明](../../../README.md)。
