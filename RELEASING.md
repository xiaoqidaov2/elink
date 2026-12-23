# Elink 三端发布流程

## 正式发布

在 `yuyuyu501/elink` 的 `main` 分支和独立 Python 环境中进行。核对 `pyproject.toml`、`frontend/desktop/__init__.py`、`frontend/android/app/build.gradle.kts` 的 `versionName` 和 `releases/v<版本>.md`，保持 Android 应用 ID 和签名不变，递增 `versionCode`。按文件暂存已验收的改动，确认 `git diff --cached` 没有混入无关内容。只有获准提交、推送与发布后才执行 `publish`：

```powershell
$version = python main.py --version
python -m scripts.release check --version $version
python -m scripts.release publish --version $version --message "发布 Elink $version"
```

### main 构建一次

1. `publish` 对暂存改动执行回归并提交，推送 main。无暂存内容时继续当前提交，不创建空提交。`.github/workflows/test.yml`（Windows Tests）与 `.github/workflows/windows-release.yml`（Desktop Release）并行执行。
2. Desktop Release 在 Windows 构建 ZIP、安装包并执行冻结程序自检；在 Ubuntu 上验证 Linux 便携包和 deb 的解压、安装、自检、卸载；调用 `android-release.yml` 执行 Android 单测、构建并验证正式签名的 APK 与 AAB。
3. `verify` 按提交、运行编号、尝试次数、平台和版本核对原始报告、自检结果、文件大小及 SHA-256。除三个平台 artifact 外，只额外上传一份 `verified-<run_attempt>/verified.json` 汇总报告，不重复上传程序包。
4. 两个工作流都通过、四份 artifact 可用、远端 main 仍指向该提交时，`publish` 才推送同一提交的轻量标签 `v<版本>`。main 和手动触发均不发布；手动触发不能代替 main 推送的构建。

### 标签只复核并发布

- `release` 在标签推送时独立运行，不调用任何平台打包或签名任务。`resolve` 检查仓库、标签指向、版本是否已发布、同一提交的 main 推送测试及构建结果，输出构建运行编号、尝试次数和四个 artifact ID。
- 按上述 ID 下载后，`assemble` 复核批次未变、桌面自检结果、Android 签名身份、文件大小和摘要，并逐项比对原汇总报告。校验通过后才创建 GitHub Release，上传原六个程序包、`SHA256SUMS.txt` 和 `verification.json`。不覆盖已有发布。
- `verification.json` 顶层 `commit/run_id/run_attempt` 对应标签发布；`build` 和 `platforms` 中的对应字段指向 main 构建。归档核对两组来源，不依赖未过期的临时 artifact。旧版无 `build` 字段时，仍要求每个平台与标签运行同批。

## 状态和中断恢复

默认使用当前源码版本。核对历史版本时，在命令末尾指定版本号，例如 `--version 0.7.12`。

```powershell
python -m scripts.release status
python -m scripts.release archive
```

- **推送标签前中断**：核对工作区和远端 main 后重新执行 `publish`。构建失败或产物过期时，在原提交的 main 推送记录上完整重跑 Desktop Release，不能仅重跑某个平台或拼接不同尝试的产物。
- **已有标签、尚未发布**：不移动标签。下载或发布临时失败时重跑该标签的发布工作流；缺少原构建产物时先按上一步恢复整批构建。标签任务不会自动重新打包。标签指向、版本、签名、摘要或来源不一致时先排查，禁止跳过校验。
- **已发布、下载中断**：只执行 `archive`。复用 `out/downloads/` 中已校验文件，未完成文件尝试 Range 续传。已有同名正式文件校验失败时停止，不自动覆盖。

`dist/<版本>/` 存放 Windows x64 ZIP 和 setup.exe、Linux x64 tar.gz 和 amd64 deb、Android 通用 APK 和 AAB、`SHA256SUMS.txt`、`verification.json` 以及本地生成的 `package-summary.json`。摘要分别记录 `workflow_url`（发布）和 `build_workflow_url`（构建）。旧版归档不回退 `dist/package-summary.json`。

## 仅本地构建验证

仅在明确要求时使用独立测试环境。构建会重建 `dist/Elink/`，不要在已有正式同版本归档的目录执行。Python 3.12 虚拟环境中安装 `python -m pip install -e '.[dev]'`。各平台工具清单见工作流。

- Windows x64：`python -m scripts.package_windows --dist-dir dist`。需要 MSVC、Inno Setup 6 和含 libx264、SRT 的 FFmpeg 发行版。`ELINK_FFMPEG_DIR` 指向含真实 ffmpeg.exe 的目录，上级保留许可证；`ELINK_ISCC` 可指定 ISCC.exe。沿用原 AppId 和配置，当前未代码签名。
- Linux x86_64：`xvfb-run -a python -m scripts.package_linux --dist-dir dist`。需要 FFmpeg、桌面运行库、desktop-file-utils、dpkg。非 Debian 桌面可运行 `python -m scripts.package_linux --portable-only`。实机另测 Wayland 或 X11，XWayland 单列；Linux 支持观看和主控，实验性被控受桌面环境和系统授权限制，不提供 Windows 自动安装流程。
