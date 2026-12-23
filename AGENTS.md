# Elink 项目规则

## 项目结构

沿用现有目录，不另建源码副本或平行的打包目录：

| 位置 | 用途 |
| --- | --- |
| `main.py` | 程序入口 |
| `backend/` | 设备发现、连接、媒体及远控后端 |
| `frontend/desktop/` | Windows、Linux 共用的 PySide6 桌面客户端 |
| `frontend/android/` | Android 原生客户端与 Gradle 工程，不另建 Git 仓库 |
| `frontend/mobile/`、`frontend/shared/` | 浏览器移动端及共享前端资源，与原生 Android 工程分开 |
| `protocol/` | 跨端协议说明与共用测试样例，不依赖特定平台运行时 |
| `assets/`、`licenses/` | 素材及第三方许可 |
| `tests/` | 回归测试 |
| `scripts/` | 检查、构建及打包脚本 |
| `packaging/windows/`、`packaging/linux/` | 安装器和平台打包配置 |
| `.github/workflows/` | 自动测试和正式发布流程 |
| `docs/` | 本地计划及项目文档 |
| `releases/v<version>.md` | 随源码提交的发布说明 |
| `out/` | 临时日志、诊断及预览文件 |
| `dist/Elink/` | 当前本地可运行程序 |
| `dist/<version>/` | 对应版本的正式发布文件 |

源码、打包脚本和安装器配置进入 Git；`docs/`、`out/`、`dist/`、虚拟环境及构建中间文件按现有 `.gitignore` 留在本地。Python 的 `*.egg-info` 属于生成的元数据，不作为项目源码或交付文件保留。

## 跨平台开发

- Windows、Linux 共用 Python 后端和 PySide6 桌面端；Android 使用 Kotlin 和 Jetpack Compose，按同一协议互通。目录表约定各端代码的位置，不表示对应功能已经交付，不为预留功能创建空工程。
- 优先在现有模块隔离平台差异。系统专用库、采集、输入、权限和安装逻辑仅在适用平台加载。区分本机能力、对端能力和当前会话角色：采集与编码看被控端，解码与显示看主控端。未实现或未获授权的能力不声明、不启用，观看会话不得转发输入。
- 发现、会话信令和媒体控制沿用现有消息边界。跨端字段、类型、单位、长度限制、默认值、错误和关闭行为以 `protocol/` 的约定及共用样例为准；变更时同步更新受影响的实现和测试。协议兼容性按协议标识及能力协商判断，不以产品版本相同代替协商。
- 新字段优先可选，缺失时按旧端语义处理；不兼容时明确提示并释放资源。设备发现不等于用户授权，不把设备名称或 ID 当作授权凭据。不得在日志或样例中记录真实凭据、签名密钥或个人设备信息。

## 每日计划文档

- 计划书保存在 `docs/YYYYMMDD_<序号>.md`，日期使用本地日期，同日序号递增；用户指定文件名时使用指定名称。
- 沿用 `docs/20261111_1.md` 的格式：标题、拟更新的项目结构、技术栈与使用的库、新增功能与实现方式。
- 项目结构用目录树列出准确路径，并标注新增、修改或删除及用途；技术栈用表格列出具体库、接口和用途。
- 功能按条目写明对应文件位置及如何实现；已有行为调整或删除也在此部分说明，相关验证文件列入结构和实现条目。
- 先核对相关实现再填写位置，优先复用现有代码和依赖，明确是否新增第三方依赖。
- 跨端计划在功能条目中标明平台、主控或被控方向、旧版兼容行为与验收边界。仅规划用户指定阶段，不把连接原型扩展成完整远控或正式发布。
- 只写本次约定的文件、功能和技术，不追加背景分析、时间估算、版本发布、后续建议或无关工作。
- 编写计划书只修改指定计划文档及用户要求的规则文件，不自动实施代码、打包或 Git 上传。

## 代码与验证

- 审查先核对入口、调用方、平台条件、打包引用和回归用例。静态告警、重复片段或文件长度只作为线索；保留有依据的旧端兼容和平台回退。格式化和行为变更分别核验。
- Python 使用四空格、函数和变量 `snake_case`、类 `PascalCase`、常量 `UPPER_CASE`；跨模块接口注明参数、返回类型和可空性。注释说明单位、线程、生命周期及兼容原因。保留 Qt 覆写名称及协议、配置键。Kotlin 遵循官方约定，普通函数小驼峰，返回 `Unit` 的 Compose 组件大驼峰；浏览器端沿用模块风格。
- 使用项目 `dev` 依赖运行 `python -m ruff check <范围>` 与 `python -m ruff format --check <范围>`，范围与 `.github/workflows/test.yml` 的独立检查一致。按模块扩展，不做全仓自动修复。静态检查不替代回归和实机验收。
- 区分用户偏好、会话协商结果与运行时降档，临时值不回写长期偏好。故障用编号关联，堆栈与进程输出仅供本机排查，报告不得包含会话令牌、身份材料及设备偏好表。

- 修改现有实现，保持最小且完整的改动，不添加无关代码。
- 修改前检查当前分支和工作区，保留已有改动；Git 同步使用已确认的源码仓库和分支，不另建嵌套仓库。
- 回归检查使用 `python -m scripts.check`；界面自检使用 `python main.py --self-test <报告路径>`，报告及截图放在 `out/`。
- 本地需要运行 Python 时使用独立虚拟环境；不为打包修改系统或 Conda 的全局依赖。
- 保留现有 Windows 回归与自检。桌面共享改动还要在 Linux 环境验证适用测试、界面启动和会话行为，区分 X11、Wayland 和无显示器环境。平台专属测试须说明适用条件，不得为通过检查而停用通用测试。
- Android 工程使用仓库内 Gradle Wrapper，分别记录单元测试、调试构建、模拟器或真机验证结果。构建缓存、`local.properties`、签名材料和 APK 不进入源码提交。
- 协议变更须在各实现运行同一组样例并验证新旧端组合。联调记录写明两端平台、版本、角色和实际通过的阶段，区分发现、信令握手、媒体首帧、输入与断开恢复；无设备或未执行的项目如实标注，不用模拟结果替代实机结论。

## 正式打包与发布

### 版本与平台范围

- 三端共用产品版本，按本次明确纳入的平台验收。Android 纳入时 `versionName` 与产品版本一致，正式升级保持应用 ID 和签名连续，`versionCode` 递增。仅有原型或调试包的平台不纳入正式资产，不宣称已支持。
- 同版多端发布使用同一提交和标签，由各平台对应的 Actions 构建并验证，按平台和架构区分产物，统一汇总校验和、验证报告与构建来源，避免同名覆盖。所有纳入平台通过后再发布同一个 Release；各端按实际验收结果报告，不能以 Windows 成功代替三端成功。
- 发布与应用内升级分开验收。版本检测可以共用，安装按平台、架构及安装方式选择匹配资产并校验，遵守系统授权。未适配的平台不得执行 Windows 更新脚本。未经用户授权不提交、打标签或发布。

### Windows、Linux、Android 正式发布

统一使用 `.github/workflows/windows-release.yml`（Desktop Release）协调三端，Android 由其调用 `android-release.yml`。不得用本机打包文件替代。授权后明确暂存本次文件，运行 `python -m scripts.release publish --version <版本> --message "<提交说明>"`，保留无关工作区改动。发布说明区分各端实机验收与系统授权范围；Linux x86_64 支持观看和主控，实验性被控按原生 X11 或 Wayland 的实际能力和授权启用。

1. 保持 `pyproject.toml`、`frontend/desktop/__init__.py`、`frontend/android/app/build.gradle.kts` 的 `versionName` 和 `releases/v<version>.md` 版本一致，Android `versionCode` 递增。
2. 先本地验证、提交并推送 main。同一提交的 Windows Tests、Desktop Release 三端构建与汇总全部成功，且三份平台产物和对应尝试的汇总报告可用后，才推送指向该提交的 `v<version>` 标签。不得移动已发布标签。
3. Windows 执行 `python -m scripts.package_windows --dist-dir dist`，保留回归测试、PyInstaller 构建、打包后 EXE 自检、ZIP 和安装包生成。Linux 执行 `xvfb-run -a python -m scripts.package_linux --dist-dir dist`，对迁移后的 tar.gz、解包和安装后的 deb 分别自检并验证卸载。Xvfb 不替代实机验收。
4. Android 由 Gradle Wrapper 执行单测并生成正式签名的 APK 和 AAB，核对应用 ID、版本、架构和签名。汇总任务核对三端报告及六个程序包，单独保存本次尝试的 `verified-<run_attempt>` 报告。main 和手动触发只验收，不发布；手动构建不能替代 main 推送的构建。
5. 只有标签推送可以发布。标签任务只复用同一提交、同一 main 运行编号和同一次尝试的产物，不再编译或签名。核对测试、标签、版本、平台、签名身份、文件大小、SHA-256 和原汇总报告后，一次发布六个程序包、校验清单与验证报告。产物缺失、过期或来源不符时停止，不混用批次；需要重建时完整重跑原 main 工作流，再重试未发布的标签任务。
6. `python -m scripts.release status --version <版本>` 查询状态，`python -m scripts.release archive --version <版本>` 恢复下载。核对 GitHub 摘要、校验清单、验证报告及构建和发布两组运行编号与尝试次数，再写入 `dist/<version>/`。旧版同批构建和发布的归档按原规则验证。

三端本地正式归档结构：

```text
dist/
  Elink/
  <version>/
    Elink-<version>-windows-x64.zip
    Elink-<version>-windows-x64-setup.exe
    Elink-<version>-linux-x64.tar.gz
    Elink-<version>-linux-amd64.deb
    Elink-<version>-android-universal.apk
    Elink-<version>-android-universal.aab
    SHA256SUMS.txt
    verification.json
    package-summary.json
  package-summary.json
```

`package-summary.json` 记录该次构建的版本、来源提交或工作流、产物位置和验证结果；从对应构建日志取得或依据已核对的同批产物整理，不复用旧版本摘要。根目录摘要指向最新完成的版本。

## 本地程序与目录管理

- 用户要求本地查看效果时更新 `dist/Elink/`；使用正式便携 ZIP 时完整解压程序目录，不只替换 EXE。
- 更新后运行打包程序的 `--self-test` 并检查正常启动，确认 Qt、资源和媒体链路可用后再报告完成。
- 历史版本保存在各自的 `dist/<version>/`，不覆盖或删除其他版本。
- 不创建 `dist-*`、`stage*`、`diag*` 等平行交付目录；临时工作使用 `out/`，PyInstaller 的中间文件仅使用既有 `dist/build/` 和 `dist/Elink.spec`。
- 日常清理仅限本次生成且确认不用的中间文件。集中整理历史文件须经用户授权，先核对 Git 状态、实际路径、文件引用和占用情况，跳过链接及用途不明的内容，不删除源码、运行依赖、用户数据或正式发布资产。
- 安装包继续使用现有 `packaging/windows/elink.iss` 的 AppId 和安装目录约定，保留用户配置。

## 临时文件归类与清理

- 项目根目录不存放安装缓存、测试输出或临时程序副本。新任务按下表指定输出目录，已有脚本或工作流依赖固定路径时保留其约定，迁移前先检查引用。

| `out/` 下的路径 | 用途 |
| --- | --- |
| `releases/<版本>/` | 构建日志、发布核验记录及工作流信息，不代替 `dist/` 正式归档 |
| `diagnostics/YYYYMMDD/` | 故障排查日志、复现记录及整理清单 |
| `benchmarks/YYYYMMDD/` | 性能、压力和画质测试数据 |
| `self-tests/YYYYMMDD/` | 自检报告、配套截图和测试数据 |
| `previews/YYYYMMDD/` | 界面预览及效果对比 |
| `experiments/<任务>/` | 专项实验脚本、补丁及相关资料 |
| `downloads/<任务>/`、`temp/<任务>/` | 下载分片、短期缓存及其他可再生中间文件 |

- 发布后先确认同批正式归档完整、SHA-256 匹配，再清理本次下载分片和已核实的重复文件；同名但内容不同的构建不能按副本清理。
- 替换本地程序后，须通过自检和正常启动验证，再清理已确认不再需要且可恢复的临时回退副本。保留独有的测试记录和未归档构建。
- 优先复用已有虚拟环境，不直接搬动环境目录。专项环境结束后核对依赖记录、脚本引用和运行进程，仅清理确认废弃的环境。禁止整目录清空 `out/`。

正式发布方式以本规则为准；`RELEASING.md` 中的本地打包方式只用于用户明确要求的本地构建。
