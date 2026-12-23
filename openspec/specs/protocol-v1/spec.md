# v1 互通约定

## Purpose

约束跨端使用的消息边界、字段、默认值和状态推进条件。完整字段表及桌面兼容规则见 [协议 v1](../../../protocol/v1.md)。

## Requirements

### Requirement: 发现数据报的格式和兼容默认值

发现数据报 MUST 为最多 2048 字节的 UTF-8 JSON 对象，`proto` 为 `elink-discovery-v1`，`kind` 为 `query` 或 `announce`。`id` MUST 是 8 至 64 位小写十六进制，`name` MUST 是 1 至 80 个 Unicode 码点，`hosting` MUST 为布尔值。`platform` 和 `version` 缺失时按空串处理，长度上限分别为 40 和 24 个 Unicode 码点。`busy`、`probe_only` 缺失时按布尔 `false` 处理，`session_port` 缺失时按整数 0 处理，有效范围为 0 至 65535。`roles` 若存在 MUST 为字符串数组，缺失时只在非零端口上推定 `host`。字段名区分大小写。实现 MUST 忽略未知可选字段，桌面端只接受布尔 `true` 作为 `desktop_tls` 能力声明。

#### Scenario: 兼容没有角色字段的旧公告

- **GIVEN** 旧公告有合法字段、非零 `session_port`，没有 `roles`
- **WHEN** 解析公告并判断角色
- **THEN** 推定 `host`，同时按默认值处理缺失的验证和忙碌标志

#### Scenario: 显式空角色和错误的字段类型

- **GIVEN** 公告提供非零 `session_port`
- **WHEN** `roles` 为显式空数组，或公告将布尔值作为端口发送
- **THEN** 前一种情况不推定 `host`，后一种情况拒绝整个公告

### Requirement: TCP 文本信令分帧

会话 MUST 使用 LF 分隔的 UTF-8 JSON 对象。每行正文 MUST 不超过 131072 字节，LF 不计入正文长度。解码器 MUST 按字节收齐整行再进行 UTF-8 解码，并验证 `proto=elink-session-v1` 和非空字符串 `kind`。超过限制、无效编码、协议不符及 EOF 前的未完行 MUST NOT 推进会话。

#### Scenario: 多字节字符被 TCP 分段

- **GIVEN** 一条合法会话消息包含中文字符，后面还有一条合法消息
- **WHEN** 该字符的 UTF-8 字节被分到两次读取，且后一段也包含下一条消息
- **THEN** 收齐后分别解析两条消息并保持原顺序

#### Scenario: 字节长度达到或超过上限

- **GIVEN** 两条消息正文分别为 131072 和 131073 字节
- **WHEN** 两条消息分别以 LF 结束并提交给解码器
- **THEN** 接受第一条合法消息并拒绝第二条

### Requirement: 只有匹配当前阶段的消息才能推进会话

初始桌面 `request` MUST 指定发送方 `id`、目标 `target`、会话 `session`、布尔 `control`、`transport=webrtc` 和 `picture`。`width`、`height` 的单位为像素，`fps` 为帧/秒，`bitrate_kbps` 为千比特/秒。`codec_selection`、`live_settings`、`capture_selection` MUST 经双方支持后启用，旧端缺失扩展时沿用既有路径。会话 MUST 丢弃不匹配当前连接的迟到回复和显式旧 `revision`，独立 probe 的每一步须核对发送方、目标和会话。桌面 `ready` 与 `rtc` 交换后由首帧推进 `active`，`ping`/`pong` 用于保活，`bye`/`bye_ack` 用于关闭。旧 `secure` 请求 MUST 以错误关闭，禁止自动改发普通请求。

#### Scenario: 忽略旧配置结果

- **GIVEN** 当前桌面会话已进入新的编解码配置尝试
- **WHEN** 收到显式携带旧 `revision` 的 `ready` 或 `active`
- **THEN** 不使用旧配置启动媒体或标记本次尝试成功

#### Scenario: Probe 必须完成匹配的关闭往返

- **GIVEN** Android 已收到正确的 `probe_ack` 并发出 `bye`
- **WHEN** 收到 `bye_ack`，但其中会话 ID 与本次不同
- **THEN** 拒绝该应答且不报告握手成功

## 实现与回归追踪

- Python 和 Kotlin 共用 [v1.json](../../../protocol/fixtures/v1.json)。长度、UTF-8、类型和扩展字段的解析分别由 [wire.py](../../../frontend/desktop/wire.py)、[Wire.kt](../../../frontend/android/app/src/main/java/com/elink/client/Wire.kt)、[test_wire_contract.py](../../../tests/test_wire_contract.py) 和 [WireTest.kt](../../../frontend/android/app/src/test/java/com/elink/client/WireTest.kt) 追踪。
- 桌面状态推进与协商在 [connection.py](../../../frontend/desktop/connection.py)，Android 验证在 [SessionClient.kt](../../../frontend/android/app/src/main/java/com/elink/client/SessionClient.kt)。对应连接回归见 [test_desktop_connection.py](../../../tests/test_desktop_connection.py) 和 [SessionClientTest.kt](../../../frontend/android/app/src/test/java/com/elink/client/SessionClientTest.kt)。

## 已知缺口与验证边界

- 普通桌面会话保留旧端兼容分支。部分后续消息沿用连接绑定，允许省略 `session` 或 `revision`；启用采集扩展的指定配置消息和 probe 有更严格的匹配条件。协议样例覆盖发现、观看请求和 probe 流程，未穷举桌面媒体、DataChannel、加密路径和新旧版本组合。详见 [协议 v1](../../../protocol/v1.md)、[connection.py](../../../frontend/desktop/connection.py) 和 [v1.json](../../../protocol/fixtures/v1.json)。
