# 会话连接与共享授权

## Purpose

建立可关闭的桌面会话，在被控端取得本次共享授权，并允许 Android 单独验证信令往返。会话按双方能力区分观看和控制权限。

## Requirements

### Requirement: 桌面会话须经被控端授权

桌面主控 MUST 以公告来源地址及会话端口建立直连 TCP，默认端口 49321。被控端 MUST 在收到有效 `request` 并取得本机许可后才开始协商或启动媒体，默认拒绝，且同一确认只能用于当前连接一次。拒绝、超时、撤销或断开 MUST 结束当前授权流程并释放相关资源。忙碌的被控端 MUST 拒绝新请求并维持原会话。

#### Scenario: 被控端拒绝或未确认共享

- **GIVEN** 主控选择在线且空闲的被控端并请求共享
- **WHEN** 被控端拒绝、用户取消或审批达到 25 秒期限
- **THEN** 会话关闭且不启动媒体，迟到的审批不能用于下一条连接

#### Scenario: 会话已经占用被控端

- **GIVEN** 被控端已有一条正在建立或运行的会话
- **WHEN** 另一客户端连接监听端口
- **THEN** 拒绝新连接并保持原会话

### Requirement: 桌面 TLS 与记住授权

主控发现 `desktop_tls=true` 时 MUST 在同一会话端口尝试双向 TLS 1.3，并在 TLS 内交换 v1 消息。首次加密连接 MUST 提供两端一致的连接核对码和本机确认。核对码来自 `EXPORTER-Elink-desktop-v1` 导出的 4 字节值，显示为大写十六进制。被控端 MUST 只在主动勾选记住、收到本次首帧 `active` 后保存来访证书 SHA-256 指纹和实际权限，主控收到匹配的 `remembered` 后保存对方指纹。已记住的授权 MUST 按连接方向分别存储并校验证书，只有匹配且权限覆盖当前请求才可跳过 Elink 审批。已知指纹不匹配或 TLS 失败 MUST 关闭，已记住的主控 MUST NOT 明文重连该被控端。合法旧端的普通连接必须逐次审批，且不能记住。

#### Scenario: 已记住的观看授权与再次请求控制

- **GIVEN** 被控端已记住此主控的观看权限且来访证书匹配
- **WHEN** 同一主控以新会话请求控制
- **THEN** 进入被控端本机确认，不能沿用原权限取得控制

#### Scenario: 对方身份变化或缺少加密能力

- **GIVEN** 主控已保存该被控端指纹
- **WHEN** 对方呈现不同证书或新公告不再声明 `desktop_tls=true`
- **THEN** 关闭连接，不自动走旧端的明文路径

#### Scenario: 清除已记住的授权

- **GIVEN** 被控端使用已记住的授权自动进入共享流程
- **WHEN** 被控端在设置中清除已记住的授权
- **THEN** 删除记忆记录并结束该自动授权会话，后续连接重新确认

### Requirement: 按实际权限开始会话

观看请求 MUST 保持观看。控制请求在实际权限不足时 MUST 先通过 `mode` 降为观看，再启动媒体。Wayland 主机 MUST 另经系统 Portal 申请共享，且在收到获授画面的首帧后才开始媒体协商。Elink 审批、Portal 和这一首帧合用 25 秒窗口。已记住的 Elink 授权 MUST NOT 替代系统授权。

#### Scenario: Wayland 系统只允许共享画面

- **GIVEN** 主控请求控制，Wayland 被控端获得屏幕共享授权
- **WHEN** Portal 返回首帧但未授予输入权限
- **THEN** 被控端发送 `mode`（`control=false`）并继续观看会话

### Requirement: Android 独立信令验证

Android 原生端 MUST 仅在用户选择在线、空闲且显式声明 `probe_only=true` 的 Windows host 时发起验证。验证 MUST 按 `probe`、`probe_ack`、`bye`、`bye_ack` 完成，分别核对对端 ID、本机目标 ID 和本次会话 ID。被控端 MUST 在验证中保持媒体和输入未启动，等待关闭最多 5 秒，完成关闭往返或超时后立即释放连接。客户端 MUST 只在收到匹配的 `bye_ack` 后报告成功。用户重试时，客户端须另建套接字和会话 ID。

#### Scenario: Android 从首选设备验证连接

- **GIVEN** 用户选择了公告显式支持验证的空闲 Windows host
- **WHEN** 收到包含 `host` 角色的匹配 `probe_ack`，随后收到匹配的 `bye_ack`
- **THEN** Android 显示信令握手成功，被控端回到空闲且未打开媒体或输入

#### Scenario: 验证期间收到旧会话消息

- **GIVEN** Android 正在验证本次连接
- **WHEN** 对端回复旧会话 ID、拒绝、超时或提前断开
- **THEN** Android 不报告成功，不自动发送桌面共享请求

## 实现与回归追踪

- 桌面连接、审批、首帧、普通会话与 probe 的独立分支在 [connection.py](../../../frontend/desktop/connection.py)。加密握手、核对码和来访/出访权限持久化在 [access.py](../../../frontend/desktop/access.py)。回归覆盖 TLS 记忆、撤销、防降级、过期确认与空闲监听。详见 [test_desktop_connection.py](../../../tests/test_desktop_connection.py) 和 [test_platform_client.py](../../../tests/test_platform_client.py)。
- Wayland 会话授权及首帧条件由 [portal.py](../../../backend/media/video/capture/linux/portal.py) 和 [portal_worker.py](../../../backend/media/video/capture/linux/portal_worker.py) 实现。模拟授权覆盖见 [test_linux_portal.py](../../../tests/test_linux_portal.py)。
- Android 的设备按钮和成功状态、目标约束及往返验证分别追踪到 [MainActivity.kt](../../../frontend/android/app/src/main/java/com/elink/client/MainActivity.kt)、[Wire.kt](../../../frontend/android/app/src/main/java/com/elink/client/Wire.kt)、[SessionClient.kt](../../../frontend/android/app/src/main/java/com/elink/client/SessionClient.kt) 和 [SessionClientTest.kt](../../../frontend/android/app/src/test/java/com/elink/client/SessionClientTest.kt)。

## 已知缺口与验证边界

- 旧端普通会话无桌面 TLS 保护，使用范围为可信网络。Wayland 重新选择屏幕及系统确认取决于 Portal，已有记忆授权也无法保证无人值守。详见 [协议 v1](../../../protocol/v1.md) 和 [0.7.5 发布说明](../../../releases/v0.7.5.md)。
- Android 验证仅覆盖明文 probe；Android JVM 测试的环回连接未验证 Android 真机与 Windows 的互通，也未覆盖媒体和输入。
