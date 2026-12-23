# 桌面远程输入

## Purpose

在已获实际共享控制权限的桌面会话中传递键鼠输入，并在控制焦点释放、超时或断开时清理远端按键状态。系统注入方式以被控端的平台能力和授权为准。

## Requirements

### Requirement: 按实际权限开放远程输入

主控端 MUST 仅在已获控制权限且控制通道就绪时进入键鼠接管。被控端 MUST 丢弃观看会话的输入事件。会话 MAY 从控制降为观看，观看会话 MUST NOT 原地升级。Linux 主控 MUST 发送协议兼容虚拟键码，扫描码为 0。Linux 被控端只在原生 X11 的 XTest 或获授 Wayland RemoteDesktop 输入权限时注入键鼠。

#### Scenario: 观看会话收到控制相关消息

- **GIVEN** 会话实际权限为观看
- **WHEN** 收到启用输入焦点、键鼠事件或改为控制的请求
- **THEN** 不开始输入注入，随后若要请求控制必须新建会话

#### Scenario: Linux 主控输入普通键与扩展键

- **GIVEN** Linux 桌面端已取得控制权限且键盘接管已启用
- **WHEN** 用户按键或释放键
- **THEN** 按 v1 兼容虚拟键码发送事件，扫描码为 0，目标端按其本机输入接口处理

### Requirement: 输入焦点、顺序与释放清理

键鼠事件 MUST 关联当前输入 `epoch`。只有已启用的当前焦点可接收输入。桌面 WebRTC MUST 通过有序的 `control` DataChannel 传递焦点和需排序的输入，通过无序的 `motion` DataChannel 传递常规移动。两条 DataChannel 均使用可靠传输，移动队列可以在发送前合并或丢弃过时位置。接收端 MUST 丢弃过期代际和倒序移动。被控端在焦点释放、心跳超时、授权撤销或断开时 MUST 释放代际中仍按住的按键和鼠标按钮。

#### Scenario: 释放接管时仍有键鼠处于按下状态

- **GIVEN** 主控正在接管，远端有仍按下的按键和鼠标按钮
- **WHEN** 用户释放接管或当前输入心跳超时
- **THEN** 被控端补发仍按下的释放事件，并拒绝用迟到的旧代际移动恢复输入

#### Scenario: 移动不能覆盖更新位置或越过按钮

- **GIVEN** 一系列移动与鼠标按钮事件交错到达
- **WHEN** 移动包重排或发送队列合并相邻移动
- **THEN** 旧移动不覆盖新位置，合并不跨越按钮事件或输入代际

### Requirement: Windows 剪贴板和手柄能力

已获控制权限的 Windows 会话 MAY 启用文本剪贴板和手柄转发。实际手柄注入 MUST 依赖所选后端及系统支持，后端不可用时禁止宣称已启用虚拟手柄。Linux 会话 MUST 关闭这些功能。

#### Scenario: Windows 虚拟手柄后端不可用

- **GIVEN** Windows 被控端具备已获授权的键鼠控制
- **WHEN** 选定的虚拟手柄后端初始化失败
- **THEN** 不启动该手柄注入，原有画面和键鼠能力可继续使用

## 实现与回归追踪

- 桌面接管、控制权限与平台注入由窗口及会话服务衔接。权限回归覆盖观看不能升级、Linux 角色选择和 Portal 观看无法创建注入器。详见 [stream_window.py](../../../frontend/desktop/ui/stream_window.py)、[service.py](../../../frontend/desktop/service.py)、[test_desktop_connection.py](../../../tests/test_desktop_connection.py)、[test_platform_client.py](../../../tests/test_platform_client.py) 和 [test_linux_portal.py](../../../tests/test_linux_portal.py)。
- DataChannel 路由、顺序和释放与 `InputSession` 的代际管理，在回归中覆盖复制的恢复包、重复或倒序包、心跳超时及补发释放。详见 [datachannel.py](../../../backend/control_channel/datachannel.py)、[session.py](../../../backend/input_injection/session.py)、[test_remote_input.py](../../../tests/test_remote_input.py) 和 [test_stream_latency.py](../../../tests/test_stream_latency.py)。
- Windows 注入和手柄及 Linux 的 XTest 和 Portal 路径分别见 [send_input.py](../../../backend/input_injection/windows/send_input.py)、[clipboard.py](../../../backend/clipboard.py)、[vigem.py](../../../backend/input_injection/windows/vigem.py)、[elinkpad.py](../../../backend/input_injection/windows/elinkpad.py)、[xtest_inject.py](../../../backend/input_injection/linux/xtest_inject.py) 和 [portal_input.py](../../../backend/input_injection/linux/portal_input.py)。设备不可用、释放及键码坐标转换回归见 [test_elinkpad.py](../../../tests/test_elinkpad.py) 和 [test_linux_remote.py](../../../tests/test_linux_remote.py)。

## 已知缺口与验证边界

- Linux 当前交付的输入为键鼠，Wayland 输入受当次系统授权约束。原生 X11 被控、选定 Windows 虚拟手柄驱动和真实输入设备均需要各自的实机验收。Android 原生端没有桌面输入路径。详见 [0.7.5 发布说明](../../../releases/v0.7.5.md) 和 [SessionClient.kt](../../../frontend/android/app/src/main/java/com/elink/client/SessionClient.kt)。
