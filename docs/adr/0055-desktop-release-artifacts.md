# ADR-0055：Release 附件改为桌面端应用形态

日期：2026-12-10　状态：已接受　关联：issue #13、issue #2 的桌面端实现、取代 ADR-0053 的分发形态决策

## 背景

ADR-0053 把本地单机分发定为 PyInstaller 单文件可执行，1.17.2 起作为 Release 附件发布。用户双击后出现黑色控制台窗口，浏览器自动打开登录页，与“打开一个桌面应用”的预期不符，非技术用户分不清哪个窗口才是应用本体。桌面端 Tauri 壳（issue #2）已完成两平台实测：Linux 端到端验证，Windows 产出过 NSIS 安装包并完成安装、登录、导出与退出清理，具备进入发布链路的条件。

## 决策

- Release 附件改为桌面端应用形态：Tauri 壳加 PyInstaller sidecar，带托盘，无控制台窗口，不自动打开系统浏览器。
- Windows 出两份：NSIS 安装包（setup.exe，自动处理 WebView2 引导，装完从开始菜单启动）与免安装 zip（壳 exe、sidecar exe、LICENSE、NOTICE 与使用说明）。两份都发。
- Linux 出 AppImage，下载即用。deb 与 rpm 延后另行评估。
- 控制台形态的单文件可执行与 tar.gz 停发。local/ 下的构建脚本保留，sidecar 仍是桌面端产物与 CI 冒烟的基础。
- Linux 壳构建与 sidecar 同放 python:3.12-slim-bookworm 容器，glibc 下限维持 2.36（Debian 12、Ubuntu 24.04 及以上）。容器内没有 FUSE，AppImage 打包用 APPIMAGE_EXTRACT_AND_RUN=1。
- CI 对壳只做构建验证与 sidecar 启动冒烟。窗口、托盘、安装引导等 GUI 行为沿用 docs/desktop-tauri.md 的人工实测步骤，不进 CI。
- 版本一致性校验扩展到 tauri.conf.json：发布提交同批更新 settings.APP_VERSION、CHANGELOG.md 与该文件的版本号，发布工作流校验与 AppVersionTests 同时覆盖三处。

## 备选

- 维持控制台形态：不满足目标用户的预期，本 issue 的动机即为此。
- 只发免安装 zip：省去安装器依赖，但没有开始菜单入口与 WebView2 自动引导，与“装完就能用”冲突；两份都发的增量成本低，同一构建的两种打包。
- AppImage 换 deb 与 rpm：覆盖发行版不比 AppImage 广，包源分发是另一套维护，延后。
- 壳在 GitHub 托管机构建、sidecar 在容器构建后合并打包：AppImage 的 glibc 取决于壳构建机，脱离 bookworm 口径；同容器构建保持一致。

## 影响

- standalone.yml 与 release.yml 的产物清单、SHA256SUMS 覆盖面与发布说明随之更新，ci.yml 的 build-standalone 注释同步。
- docs/local-web.md、docs/desktop-tauri.md、README.md 本地单机一节与 GLOSSARY.md 本地服务词条改为桌面端形态表述，docs/deployment.md 的入口描述同步。
- tauri.conf.json 的 bundle targets 收敛为 appimage 与 nsis，显式声明 webviewInstallMode 为下载引导，版本号纳入一致性校验。
- 免安装 zip 的使用说明由 local/usage-notes.txt 提供，打包时命名为使用说明.txt。
- 未签名产物仍会被 SmartScreen 与部分杀毒软件拦截（ADR-0053 的风险不变），代码签名与自动更新仍是后续工作。
