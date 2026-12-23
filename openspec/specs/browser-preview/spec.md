# 浏览器联调预览

## Purpose

通过本地开发服务器调试浏览器移动界面、低频画面快照及可选的 Windows 输入操作。默认在本机回环地址提供预览。

## Requirements

### Requirement: 提供本地界面和 Windows 低频画面预览

开发服务器 MUST 默认在 `127.0.0.1:8099` 公开 `/mobile/` 联调界面。浏览器通过 WebSocket 接收控制消息及快照，Windows 采集路径 MUST 发送缩放后的 PNG 快照，默认 2 fps、宽 480 像素，附来源屏幕尺寸供浏览器换算触控坐标。

#### Scenario: Windows 浏览器连接预览服务器

- **GIVEN** Windows 正在运行开发服务器且其采集后端可用
- **WHEN** 浏览器打开 `/mobile/` 并建立 WebSocket
- **THEN** 可查看低频 PNG 快照及其画面尺寸

### Requirement: 浏览器输入注入默认关闭

开发服务器 MUST 默认禁止输入注入。Windows 调试输入需要服务启动时显式允许注入，并在联调界面启用。未同时满足开关条件时，服务 MUST 丢弃收到的输入事件。

#### Scenario: 默认启动时尝试使用预览页控制本机

- **GIVEN** 用户按默认参数启动开发服务器
- **WHEN** 浏览器请求启用注入并发送输入事件
- **THEN** 服务报告注入未获允许，本机输入保持不变

## 实现与回归追踪

- 开发服务的监听、WebSocket 握手、权限开关和 PNG 快照在 [dev_server.py](../../../frontend/dev_server.py)。浏览器手势、帧接收和坐标换算见 [main.js](../../../frontend/mobile/js/main.js) 和 [index.html](../../../frontend/mobile/index.html)。
- 浏览器传输和帧编解码见 [transport.js](../../../frontend/shared/transport.js)、[protocol.js](../../../frontend/shared/protocol.js) 和 [protocol.py](../../../backend/control_channel/protocol.py)。通用帧及 WebSocket 往返回归见 [test_protocols.py](../../../tests/test_protocols.py) 和 [test_audio_and_session.py](../../../tests/test_audio_and_session.py)。

## 已知缺口与验证边界

- 截图采集和注入后端仅实现 Windows 支持。浏览器联调通道独立于桌面 WebRTC 与 Android 原生信令，开发服务器使用独立注入开关，未接入桌面 TLS 与逐次共享审批。详见 [dev_server.py](../../../frontend/dev_server.py)、[项目说明](../../../README.md) 和 [协议 v1](../../../protocol/v1.md)。
- 通用协议回归未覆盖真实移动浏览器的手势、PWA 安装和 Windows 注入联调。
