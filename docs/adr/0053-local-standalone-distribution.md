# ADR-0053：本地单机分发形态

日期：2026-12-09　状态：已接受　关联：issue #1、ADR-0052 无直接关系、issue #2 的桌面端原型

修订（2026-12-10）：分发形态一项由 ADR-0055 取代，Release 附件改为桌面端应用形态（Windows NSIS 安装包与免安装 zip、Linux AppImage），控制台形态单文件与 tar.gz 停发。本 ADR 其余决策（waitress 加 whitenoise、数据目录与初始化约定、bookworm 构建、单实例锁、启动失败处理）仍然有效。

## 背景

issue #1 要求 Windows 与 Linux 用户不装 Python 就能起本地 Web 服务。issue #2 已落一套桌面端原型：数据目录与端口约定（`INVOICE_DATA_DIR`）、首次启动初始化（迁移、collectstatic、管理员、演示数据、`.bootstrapped` 标记）、stdin 看门狗、健康检查端点与 PyInstaller 打包，服务栈是 `runserver --insecure`。

## 决策

- 分发形态是 PyInstaller 单文件可执行，作为 GitHub Release 附件发布，命名 `invoice-manager-<版本>-<平台>-<架构>`，附 SHA256SUMS。不做安装包与代码签名，签名与 Tauri 安装包（deb、rpm、AppImage、NSIS）待发布工程落定后另行评估。
- 服务栈用 waitress 加 whitenoise 替换 `runserver --insecure`：waitress 是跨平台 WSGI 服务器，whitenoise 负责静态文件下发，两者都是纯 Python 依赖，与打包兼容。这是 `docs/desktop-tauri.md` 生产化方向的第一步。
- 原型的基础设施统一改名为“本地服务”（`config/local.py`、`config/settings_local.py`、`local_serve` 命令、`local/entry.py`），Tauri 壳与独立可执行共用同一入口，桌面壳只改 sidecar 名称。
- 首次启动保留创建管理员加演示数据的原型行为。演示账号口令是公开的 `demo-pass-2026`，在凭据文件、启动输出与用户文档三处提示停用或改密。收到真实用户反馈前不收紧。
- 单实例锁：同一数据目录只允许一个服务进程，锁用 `core/filelocks` 的尝试性加锁，锁文件记录端口供“已在运行”提示使用。进程崩溃靠内核释放锁，残留文件不阻塞下次启动。
- 启动失败统一抛 `StartupError`，入口格式化输出原因、数据目录与日志路径，双击运行时等待回车。日志用 RotatingFileHandler 写进数据目录 `logs/local-server.log`。
- Linux 产物在 `python:3.12-slim-bookworm` 容器内构建，glibc 下限 2.36，支持 Debian 12 与 Ubuntu 24.04 及以上（Ubuntu 22.04 的 glibc 2.35 不满足）。Windows 产物在 GitHub 托管 Windows 构建机上产出。
- 不提供 Docker：Docker Desktop 对目标用户仍是虚拟化与数 GB 依赖的门槛，单文件可执行覆盖同一需求。
- 管理员忘记口令用 `--reset-admin-password` 重置，不要求用户装 Python。

## 备选

- gunicorn：单机 Windows 场景需要额外说明与工作进程模型，waitress 开箱即用，选 waitress。
- runserver --insecure：Django 文明确定位为开发服务器，单线程且静态文件走 Django 视图，不作为分发形态的默认。
- Docker Desktop 或 compose：见上。
- 首次启动只建管理员不种演示数据：下载后空界面增加理解成本，保留演示数据，代价是公开口令账号需要文档提示。

## 影响

- `requirements.txt` 增加 waitress 与 whitenoise，`requirements-build.txt` 承载 PyInstaller 并编译出带哈希的 `requirements-build.lock`（运行时锁带哈希触发 pip 的 --require-hashes 模式，构建工具同样锁定，不进运行时锁文件）。
- CI 增加 build-standalone 作业（PR 与 main 可见构建结果，标签推送时跳过），release 拆为 validate、build、publish 三段，publish 绑定 release 环境。
- 1.17.2 的 Release 附件首次包含两平台可执行文件。
- 未签名的 Windows 可执行会被 SmartScreen 与部分杀毒软件拦截，文档给出提示，签名列为后续工作。
