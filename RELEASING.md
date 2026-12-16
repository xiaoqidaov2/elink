# 桌面发布流程

## 正式发布

在 `yuyuyu501/elink` 的 `main` 分支和独立 Python 环境中进行。先核对 `pyproject.toml`、`frontend/desktop/__init__.py`、`releases/v<版本>.md`。发布说明受忽略规则影响，首次加入时使用 `git add -f releases/v<版本>.md`。按文件暂存已验收的改动，确认 `git diff --cached` 无关内容未混入。只在获准提交、推送与发布后执行：

```bash
python -m scripts.release check --version 0.7.4
python -m scripts.release publish --version 0.7.4 --platform windows linux --message "Release 0.7.4: Windows and Linux desktop packages"
```

`publish` 对暂存改动执行回归并提交，推送 main，等待同一提交的 Windows Tests 与 Desktop Release。两者成功后推送 `v<版本>`，等待标签构建，验证公开资产并下载归档。无暂存内容时继续当前提交，不创建空提交。已有同提交标签不会重复推送，不允许覆盖其他提交的标签。

`.github/workflows/windows-release.yml` 在 Windows 和 Ubuntu 24.04 各自构建并测试；Linux 在 Xvfb 下检查解压、deb 内容、实际安装和卸载。汇总任务校验两端的版本、提交、运行编号、尝试次数、大小、摘要与冻结程序自检。只有标签推送可以发布。main 和手动触发仅构建验收，产物见各平台 artifact。

## 状态和中断恢复

```bash
python -m scripts.release status --version 0.7.4
python -m scripts.release archive --version 0.7.4
```

标签前中断：检查工作区和远端 main，修复后重新执行 `publish`。CI 环境故障需在原提交上重跑整个工作流，不能仅重跑某一平台拼接不同尝试的资产。已发布版本不移动标签、不覆盖资产；已发布后下载中断只执行 `archive`。

临时文件在 `out/downloads/`，恢复时复用已验证文件并对未完成文件请求 Range。正式目录 `dist/<版本>/` 存放 Windows x64 ZIP 和 setup.exe、Linux x64 tar.gz 和 amd64 deb、`SHA256SUMS.txt`、`verification.json` 及本地生成的 `package-summary.json`。校验后更新 `dist/package-summary.json`；旧版归档不回退最新版摘要。已存在但校验不符的目录需先人工核对，不自动覆盖。

## 仅本地构建验证

仅在明确要求时使用独立测试环境。构建会重建 `dist/Elink/`，不要在已有正式同版本归档的目录执行。Python 3.12 虚拟环境中安装 `python -m pip install -e '.[dev]'`。各平台工具清单见工作流。

- Windows x64：`python -m scripts.package_windows --dist-dir dist`。需要 MSVC、Inno Setup 6 和含 libx264、SRT 的 FFmpeg 发行版。`ELINK_FFMPEG_DIR` 指向含真实 ffmpeg.exe 的目录，上级保留许可证；`ELINK_ISCC` 可指定 ISCC.exe。沿用原 AppId 和配置，当前未代码签名。
- Linux x86_64：`xvfb-run -a python -m scripts.package_linux --dist-dir dist`。需要 FFmpeg、桌面运行库、desktop-file-utils、dpkg。非 Debian 桌面可运行 `python -m scripts.package_linux --portable-only`。实机另测 Wayland 或 X11，XWayland 单列；Linux 仅观看，不提供 Windows 自动安装流程。
