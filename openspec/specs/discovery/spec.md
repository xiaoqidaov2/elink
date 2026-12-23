# 设备发现

## Purpose

在本地互通网络列出可见设备、可用角色和可尝试的会话地址，为用户选择观看、控制或验证连接提供依据。界面还根据最新公告更新设备忙闲与在线状态。

## Requirements

### Requirement: 查询、公告与来源地址

桌面端 MUST 按 v1 发现协议发送和解析 UDP 消息。收到有效的 `query` 后，桌面端 MUST 向来源 IP 和来源 UDP 端口返回 `announce`。列表 MUST 仅采纳合法且非本机的公告，使用数据报来源 IP 与公告 `session_port` 建立连接地址。发现消息 MUST NOT 启动会话或授予共享权限。

#### Scenario: 空闲被控端回应查询

- **GIVEN** 被控端已成功监听会话端口，当前未推流且空闲
- **WHEN** 收到其他设备发来的有效查询
- **THEN** 向该查询的来源地址和端口回复公告，并声明实际会话端口和 `host` 角色

#### Scenario: 丢弃无效发现数据

- **GIVEN** 本机正在等待对端的公告
- **WHEN** 收到超长、无法解码、协议不符或来自本机标识的数据报
- **THEN** 不更新设备列表

### Requirement: 桌面设备列表与连接资格

桌面端 MUST 按设备 ID 合并来源地址，独立维护各来源的时效，并从最新有效公告一起读取端口、角色和忙碌状态。来源超过 15 秒未更新 MUST 过期。界面 MUST 禁止连接离线、忙碌、无 `host` 角色或无会话端口的设备。只有具备本机 host 能力并成功监听时，才可公告 `host` 和会话验证能力。

#### Scenario: 同一设备更新路由和角色

- **GIVEN** 同一设备 ID 已从两个网卡路径被发现
- **WHEN** 新公告提供不同的地址、端口和忙碌状态
- **THEN** 列表显示一台设备，连接状态取自本次公告，并保留仍有效的可见地址

#### Scenario: 会话关闭后刷新连接资格

- **GIVEN** 某对端的上次公告仍记录连接前的空闲状态
- **WHEN** 与该对端的桌面会话关闭
- **THEN** 旧状态不直接恢复连接资格，收到新的空闲公告后才恢复可连

### Requirement: 平台发现范围

桌面端 MUST 以 UDP 49320 为首选并保留 39220 和 43220 的兼容路径，按活动 IPv4 网卡发广播，并对已知有效的邻居或主机路由候选补充定向查询。Android 原生端 MUST 仅在 UDP 49320 广播查询，不答复查询或公告 host，按设备 ID 更新列表并在末次公告超过 15 秒后标记离线。

#### Scenario: 缺少定向候选

- **GIVEN** 当前没有可用的邻居或主机路由候选，活动网卡仍支持子网广播
- **WHEN** 桌面端执行周期发现
- **THEN** 仍在该网卡广播查询

#### Scenario: Android 上查看近期离线设备

- **GIVEN** Android 已显示一台曾回应查询的设备
- **WHEN** 超过 15 秒未收到该设备的新公告
- **THEN** 将设备标记离线，达到 60 秒缓存期限后从列表清理

## 实现与回归追踪

- UDP 端口、按网卡查询、来源合并、15 秒过期及重连刷新由桌面发现实现。回归覆盖 Linux 缺少邻居时保留广播、端口与角色的原子更新和关闭后等待新公告。详见 [discovery.py](../../../frontend/desktop/discovery.py)、[network_interfaces.py](../../../frontend/desktop/network_interfaces.py)、[network_candidates.py](../../../frontend/desktop/network_candidates.py) 和 [test_network_discovery.py](../../../tests/test_network_discovery.py)。
- 桌面角色来自平台检测，连接按钮由设备页按状态决定。详见 [platform.py](../../../backend/platform.py)、[devices_page.py](../../../frontend/desktop/ui/devices_page.py)、[test_platform_client.py](../../../tests/test_platform_client.py) 和 [test_device_ui.py](../../../tests/test_device_ui.py)。
- Android 广播和过期逻辑在发现客户端，公告解析由共享 fixture 的 Android 测试覆盖。详见 [DiscoveryClient.kt](../../../frontend/android/app/src/main/java/com/elink/client/DiscoveryClient.kt) 和 [WireTest.kt](../../../frontend/android/app/src/test/java/com/elink/client/WireTest.kt)。

## 已知缺口与验证边界

- 桌面实际发现路径为 IPv4。Android 每台设备保留最后一次公告的地址，桌面端维护同一设备的多来源记录。发布文档提醒 VPN 地址可达时，发现消息仍可能无法送达。详见 [README.md](../../../README.md)。
- 现有候选和回归用例不能给出跨子网、不同 VPN 或真实防火墙环境的可达性结论。解析样例也未覆盖 Android 真机广播和设备过期过程。
