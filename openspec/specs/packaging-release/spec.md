# 打包与发布

## Purpose

生成并核验 Windows x64、Linux x86_64 桌面程序，在同一获授权的版本发布中汇总可追溯的资产。另行约束应用内更新与本地归档。

## Requirements

### Requirement: 独立打包和验证桌面平台

Windows MUST 以 PyInstaller 生成包含实际 FFmpeg 的完整程序目录，并生成 x64 便携 ZIP 和 Inno Setup 安装程序。打包 MUST 排除系统 FFmpeg 的干扰并通过冻结程序自检。Windows 安装器 MUST 沿用现有 AppId 和安装目录约定。Linux MUST 生成 x64 便携 tar.gz 和 amd64 deb，验证解压和 deb 内容中的程序。正式工作流 MUST 额外验证 deb 实际安装后的程序及卸载结果。两端自检均须核验界面、后端导入、截图保存和完整的 12 帧媒体闭环。封装前后的压缩包内容与时间戳必须一致。

#### Scenario: 媒体只解出部分帧或界面截图无法保存

- **GIVEN** 冻结程序已启动，媒体已输出首帧
- **WHEN** 12 帧测试序列只解出 11 帧，或界面截图写入失败
- **THEN** 自检失败，打包程序不得将该产物标记为通过

#### Scenario: Windows 包只能找到系统 FFmpeg

- **GIVEN** Windows 冻结程序旁缺少内置 FFmpeg，但构建机装有系统 FFmpeg
- **WHEN** 运行打包自检
- **THEN** 打包验证失败，不凭系统 FFmpeg 给出通过报告

#### Scenario: Linux 在 Xvfb 中验证 Debian 包

- **GIVEN** Ubuntu 打包任务已经生成 amd64 deb
- **WHEN** 在系统中安装并运行冻结程序自检，然后卸载
- **THEN** 自检须通过，卸载后应用和菜单入口不再存在

### Requirement: 同一提交和运行批次发布

正式桌面发布 MUST 使项目版本、桌面版本和版本说明一致。Windows 和 Linux MUST 由 Desktop Release 工作流分别构建。汇总 MUST 核验同一版本、提交、运行编号及运行尝试，核对两端的自检、文件名、大小和 SHA-256。main 与手动运行只验收构建。用户授权后，发布命令 MUST 等待 main 上同一提交的桌面预构建及 CI 通过，标签 MUST 指向该提交。正式发布由标签推送触发，公开资产为 `Elink-<版本>-windows-x64.zip`、`Elink-<版本>-windows-x64-setup.exe`、`Elink-<版本>-linux-x64.tar.gz`、`Elink-<版本>-linux-amd64.deb`、`SHA256SUMS.txt` 和 `verification.json`。

#### Scenario: 汇总收到不同构建尝试的包

- **GIVEN** Windows 报告和 Linux 报告的版本相同，但运行尝试不同
- **WHEN** 汇总任务核验构建来源
- **THEN** 阻止生成可发布的统一资产

#### Scenario: main 通过双平台验收

- **GIVEN** main 上同一次工作流的四个程序包均通过验证
- **WHEN** 工作流在无标签推送的情况下完成
- **THEN** 提供验收产物，跳过正式发布任务

### Requirement: 核验后归档正式资产

正式归档 MUST 比对公开发布的资产集合、来源和摘要，复核本地 SHA-256、验证报告及工作流来源。归档 MUST 使用 `dist/<版本>/`，并记录对应版本与顶层摘要 `package-summary.json`。已存在且核验失败的归档 MUST 报错，保持原有文件供排查。归档旧版本不可回退顶层摘要。

#### Scenario: 重复归档时发现文件不符

- **GIVEN** 本地已有该版本目录但其中一个程序包与公开资产摘要不符
- **WHEN** 执行正式归档核验
- **THEN** 拒绝该归档并保留现有文件

### Requirement: Windows 自动更新按安装形态选择资产

应用内更新 MUST 针对已识别的 Windows 冻结安装形态选择匹配的资产。便携版使用完整的 Windows x64 ZIP，已安装版使用匹配的 Windows x64 安装程序，保留当前用户或所有用户的安装范围。确认后 MUST 校验下载大小和摘要再调用更新助手，准备阶段失败或取消时不得替换现有程序。Linux 和源码运行可检查新版本，禁止发起 Windows 安装流程。

#### Scenario: Windows 便携更新包摘要不符

- **GIVEN** 用户确认更新受支持的 Windows 便携版
- **WHEN** 下载文件与已核验的 SHA-256 不一致
- **THEN** 终止更新并清理准备目录，现有程序继续保留

## 实现与回归追踪

- 冻结构建、Windows 便携和安装器、Linux 便携和 deb 由 [build.py](../../../scripts/build.py)、[package_windows.py](../../../scripts/package_windows.py)、[elink.iss](../../../packaging/windows/elink.iss) 和 [package_linux.py](../../../scripts/package_linux.py) 实现。冻结程序自检与回归见 [diagnostics.py](../../../frontend/desktop/diagnostics.py) 和 [test_packaging.py](../../../tests/test_packaging.py)。
- 双平台构建与实际 deb 安装步骤见 [Desktop Release](../../../.github/workflows/windows-release.yml)。版本与来源核验、摘要和恢复归档由 [release.py](../../../scripts/release.py) 实现。拒绝混合批次、缺失/损坏资产以及已存在归档的回归见 [test_release.py](../../../tests/test_release.py)。
- 更新发布选择、准备和交接见 [updates.py](../../../frontend/desktop/updates.py) 和 [apply-update.ps1](../../../frontend/desktop/resources/apply-update.ps1)。摘要不符、取消、便携替换回滚及安装程序交接的覆盖见 [test_updates.py](../../../tests/test_updates.py)。

## 已知缺口与验证边界

- 当前 Windows 安装器未做代码签名，可能触发 SmartScreen。Linux 构建自检使用 Xvfb，正式交付的 Linux 观看、主控和实验性被控仍须按图形环境和系统权限区分实机结果。详见 [package_windows.py](../../../scripts/package_windows.py)、[Desktop Release](../../../.github/workflows/windows-release.yml) 和 [0.7.5 发布说明](../../../releases/v0.7.5.md)。
- Android Gradle 模块仍使用原型版本标识。其单元测试、调试构建和真机互通分别验收，当前桌面发布流程没有 Android 正式资产。详见 [build.gradle.kts](../../../frontend/android/app/build.gradle.kts)、[Desktop Release](../../../.github/workflows/windows-release.yml) 和 [项目规则](../../../AGENTS.md)。
