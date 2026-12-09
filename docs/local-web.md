# 本地单机使用

这篇讲怎么在没有 Python 环境的电脑上，把报销管理系统作为一个本地单机服务跑起来。适合个人整理自己的发票，下载一个文件就能用。组内协作、多人审核与生产部署见 [deployment.md](deployment.md)。

## 适用场景与不支持的能力

本地服务只监听本机回环地址，单用户使用：

- 支持：新建条目、批量上传、看板审核与结算、按批次导出 Excel 与票据 zip、Django 后台
- 不支持：局域网与其他设备访问、统一登录（OIDC）、AI 助手与反馈弹窗、宣传片门禁、多用户并发协作

组与多用户字段仍在数据结构里，不简化，但协作场景应走服务端部署。

## 下载与校验

到 [Releases](https://github.com/ouyangjiahong26/invoice-manager/releases/latest) 下载对应平台的文件：

- Windows：`invoice-manager-<版本>-windows-x64.exe`
- Linux x64：`invoice-manager-<版本>-linux-x64.tar.gz`
- 校验和：`SHA256SUMS`

校验（可选）：

```bash
sha256sum -c SHA256SUMS --ignore-missing   # Linux
certutil -hashfile invoice-manager-1.17.2-windows-x64.exe SHA256   # Windows
```

对比输出与 `SHA256SUMS` 里对应行是否一致。

## Windows 步骤

1. 双击 `invoice-manager-<版本>-windows-x64.exe`。
2. 首次运行可能弹出 SmartScreen 提示“Windows 已保护你的电脑”。点击“更多信息”，再点“仍要运行”。原因是程序未做代码签名，不是检测到威胁。
3. 会出现一个黑色控制台窗口，显示服务地址、数据目录与管理员账号信息。这个窗口就是服务本体，最小化即可，关闭窗口即停止服务。
4. 首次启动要初始化数据库与演示数据，等待十几秒后浏览器自动打开登录页。以后每次启动几秒内就绪。
5. 管理员账号在数据目录的 `first-run-credentials.txt` 里，用户名 `admin`，登录后请自行修改密码。

## Linux 步骤

1. 解压 `tar -xzf invoice-manager-<版本>-linux-x64.tar.gz`，得到目录 `invoice-manager-<版本>-linux-x64/`，内含可执行文件。
2. 运行 `./invoice-manager-<版本>-linux-x64/invoice-manager`。
3. Linux 产物要求 glibc 2.36 及以上（Debian 12、Ubuntu 24.04 及以上的主流发行版都满足；Ubuntu 22.04 的 glibc 是 2.35，跑不起来）。更老的发行版请按仓库源码自行运行。
4. 首次启动等待十几秒后浏览器自动打开登录页。没有桌面环境时，从控制台输出里读出服务地址，用浏览器手动打开 `http://127.0.0.1:<端口>/`。
5. 管理员账号在数据目录的 `first-run-credentials.txt` 里。

## 数据目录与备份

全部可变状态集中在一个数据目录，缺省位置：

- Windows：`%LOCALAPPDATA%\\invoice-manager`（资源管理器地址栏输入 `%LOCALAPPDATA%\\invoice-manager` 直达）
- Linux：`~/.local/share/invoice-manager`（`XDG_DATA_HOME` 生效时为其下的 `invoice-manager`）

目录内容：`invoice.sqlite3`（数据库）、`media/`（附件与导出产物）、`static/`（静态文件）、`snapshots/`（批次删除快照）、`logs/`（运行日志）、`secret_key.txt`（会话密钥）、`first-run-credentials.txt`（管理员凭据）、`server.lock`（单实例锁）与 `.bootstrapped`（初始化标记）。

备份就是停止服务后复制整个目录，恢复即原样放回。`server.lock` 不需要备份。

## 升级

下载新版本的可执行文件替换旧文件，启动时自动执行新增的数据库迁移与静态文件收集，数据目录不动。降级回旧版本不受支持，迁移后的数据库旧程序可能打不开，请先备份整个数据目录。

## 识别服务密钥

识别与配对依赖 DeepSeek 模型，密钥由用户自备。未配置密钥时系统其余功能正常，批量提交页走单条提交入口。配置方式是设环境变量 `DEEPSEEK_API_KEY` 后再启动服务（Windows 用 `set DEEPSEEK_API_KEY=你的密钥` 后在同一控制台运行，Linux 用 `DEEPSEEK_API_KEY=你的密钥 ./invoice-manager`）。AI 助手与反馈弹窗在本地服务中始终关闭。

## 演示数据与演示账号

首次启动会生成一套演示数据（演示组、四个演示账号与虚构条目），方便下载后立刻看到完整界面。演示账号 `demo_admin`、`demo_student`、`demo_student2`、`demo_invoice` 的口令是公开的 `demo-pass-2026`，本机其他系统账号也能从回环地址登录。正式使用前请在 `/admin/` 后台停用或修改这些账号。演示数据不影响你自己新建的批次与条目。

## 命令行参数

| 参数 | 作用 |
| --- | --- |
| `--port N` | 指定 HTTP 端口，缺省自动选择空闲端口 |
| `--data-dir PATH` | 指定数据目录，缺省用平台用户数据目录 |
| `--no-browser` | 启动后不自动打开浏览器 |
| `--reset-admin-password` | 重置管理员口令并重写凭据文件后退出，服务运行中会拒绝 |
| `--version` | 打印版本号后退出 |

忘记管理员密码时，先停止服务，再运行 `invoice-manager --reset-admin-password`，新口令写在凭据文件里。

## 常见问题

- **双击后窗口一闪而过**：启动失败的提示在窗口关闭前等待回车。若被杀毒软件拦截，为该文件添加信任或换一个下载来源核对校验和。
- **提示“服务已在运行”**：同一数据目录同时只允许一个服务。按提示里的地址直接使用在运行的服务；确认没有在运行时删除数据目录里的 `server.lock` 再启动。
- **提示端口被占用**：用 `--port` 换一个端口。
- **浏览器没有自动打开**：从控制台输出读出地址手动打开。
- **报错日志**：数据目录 `logs/local-server.log`，提交问题时附上它的末尾几十行。

## 为什么不做 Docker

Docker Desktop 在 Windows 上要求开启虚拟化并安装数 GB 的运行时，对没有技术背景的个人用户仍是门槛。单文件可执行下载即用，覆盖了同一需求，Docker 不作为分发方式提供。

## 与生产部署的区别

生产部署面向组织：PostgreSQL、nginx 反代、systemd 常驻、统一登录与环境变量清单，见 [deployment.md](deployment.md)。本地服务面向个人：SQLite、回环地址、随启随停、零配置。两者共用同一套应用代码与业务规则，数据不互通。
