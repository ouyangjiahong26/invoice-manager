# 本地单机使用

这篇讲怎么在没有 Python 环境的电脑上，把报销管理系统作为一个桌面应用跑起来。适合个人整理自己的发票，下载安装包或免安装包，双击打开原生窗口就能用。组内协作、多人审核与生产部署见 [deployment.md](deployment.md)。

## 适用场景与不支持的能力

本地服务只监听本机回环地址，单用户使用：

- 支持：新建条目、批量上传、看板审核与结算、按批次导出 Excel 与票据 zip、Django 后台
- 不支持：局域网与其他设备访问、统一登录（OIDC）、AI 助手与反馈弹窗、宣传片门禁、多用户并发协作

组与多用户字段仍在数据结构里，不简化，但协作场景应走服务端部署。

## 下载与校验

到 [Releases](https://github.com/ouyangjiahong26/invoice-manager/releases/latest) 下载对应平台的文件：

- Windows 安装包（推荐）：`invoice-manager-<版本>-windows-x64-setup.exe`，装完从开始菜单启动
- Windows 免安装 zip：`invoice-manager-<版本>-windows-x64-desktop.zip`，解压后双击 `invoice-manager.exe`
- Linux x64：`invoice-manager-<版本>-linux-x64.AppImage`
- 校验和：`SHA256SUMS`

校验（可选）：

```bash
sha256sum -c SHA256SUMS --ignore-missing   # Linux
certutil -hashfile invoice-manager-1.17.2-windows-x64-setup.exe SHA256   # Windows
```

对比输出与 `SHA256SUMS` 里对应行是否一致。

## Windows 步骤（安装包）

1. 双击 `invoice-manager-<版本>-windows-x64-setup.exe`。首次运行可能弹出 SmartScreen 提示“Windows 已保护你的电脑”，点击“更多信息”，再点“仍要运行”。原因是程序未做代码签名，不是检测到威胁。
2. 安装器自动处理 WebView2 引导，按提示装完。
3. 从开始菜单启动 `invoice-manager`（应用窗口标题是“发票报销管理”）。首次启动要初始化数据库与演示数据，等待十几秒后应用窗口打开登录页，以后每次启动几秒内就绪。
4. 关闭窗口即退出应用；托盘图标菜单里有“显示主窗口”与“退出”。
5. 管理员账号在数据目录的 `first-run-credentials.txt` 里，用户名 `admin`，登录后请自行修改密码。

免安装 zip 的用户解压后双击 `invoice-manager.exe`，启动与登录步骤相同，zip 内附使用说明。WebView2 Runtime 在较新系统内置，缺失时用安装包版本，它会自动下载引导。

## Linux 步骤

1. 下载 `invoice-manager-<版本>-linux-x64.AppImage`，加执行权限后运行：
   `chmod +x invoice-manager-<版本>-linux-x64.AppImage && ./invoice-manager-<版本>-linux-x64.AppImage`
   桌面环境里也可以直接双击。
2. Linux 产物要求 glibc 2.36 及以上（Debian 12、Ubuntu 24.04 及以上的主流发行版都满足；Ubuntu 22.04 的 glibc 是 2.35，跑不起来）。个别发行版缺 WebKitGTK 或 GTK3 运行库、启动报缺库时，安装对应软件包（Debian 系是 `libwebkit2gtk-4.1-0` 与 `libgtk-3-0`）。更老的发行版请按仓库源码自行运行。
3. 首次启动等待十几秒后应用窗口打开登录页。关闭窗口即退出应用，托盘提供显示与退出。
4. 管理员账号在数据目录的 `first-run-credentials.txt` 里。

## 数据目录与备份

全部可变状态集中在一个数据目录，缺省位置：

- Windows：`%LOCALAPPDATA%\\invoice-manager`（资源管理器地址栏输入 `%LOCALAPPDATA%\\invoice-manager` 直达）
- Linux：`~/.local/share/invoice-manager`（`XDG_DATA_HOME` 生效时为其下的 `invoice-manager`）

目录内容：`invoice.sqlite3`（数据库）、`media/`（附件与导出产物）、`static/`（静态文件）、`snapshots/`（批次删除快照）、`logs/`（运行日志）、`secret_key.txt`（会话密钥）、`first-run-credentials.txt`（管理员凭据）、`server.lock`（单实例锁）与 `.bootstrapped`（初始化标记）。

备份就是停止服务后复制整个目录，恢复即原样放回。`server.lock` 不需要备份。

## 升级

安装包用户下载新版本覆盖安装；免安装 zip 用户用新版解压目录替换旧目录；AppImage 用户用新文件替换旧文件。启动时自动执行新增的数据库迁移与静态文件收集，数据目录不动。降级回旧版本不受支持，迁移后的数据库旧程序可能打不开，请先备份整个数据目录。

## 识别服务密钥

识别与配对依赖 DeepSeek 模型，密钥由用户自备。未配置密钥时系统其余功能正常，批量提交页走单条提交入口。配置方式是设置用户级环境变量 `DEEPSEEK_API_KEY` 后重新启动应用：Windows 在命令行执行 `setx DEEPSEEK_API_KEY "你的密钥"`，对之后新启动的进程生效；Linux 把 `export DEEPSEEK_API_KEY=你的密钥` 写进自启动环境，或从终端启动应用。AI 助手与反馈弹窗在桌面端始终关闭。

## 演示数据与演示账号

首次启动会生成一套演示数据（演示组、四个演示账号与虚构条目），方便下载后立刻看到完整界面。演示账号 `demo_admin`、`demo_student`、`demo_student2`、`demo_invoice` 的口令是公开的 `demo-pass-2026`，本机其他系统账号也能从回环地址登录。正式使用前请在 `/admin/` 后台停用或修改这些账号。演示数据不影响你自己新建的批次与条目。

## 数据目录覆盖与口令重置

数据目录缺省在平台用户数据目录，设环境变量 `INVOICE_DATA_DIR` 可指到其他位置（多份布局并存或把数据放移动盘时用），对之后启动的应用生效。

忘记管理员密码时：先退出应用，免安装 zip 用户在解压目录用命令行运行 `invoice-manager-x86_64-pc-windows-msvc.exe --reset-admin-password`；安装包用户在安装目录（开始菜单快捷方式指向的位置）找到同名 sidecar 可执行，带同样参数运行。新口令写回数据目录的凭据文件。sidecar 也支持 `--port N`、`--data-dir PATH`、`--no-browser` 与 `--version`，直接命令行运行它等于启动本地服务本体。

## 常见问题

- **窗口一直不出现，约 2 分钟后应用自动退出**：壳等 sidecar 健康检查通过才显示窗口，上限 120 秒，超时会结束进程退出。常见原因：同一数据目录已有服务在运行（同一目录只允许一个实例，确认没有在运行后删除数据目录里的 `server.lock` 再启动）；杀毒软件拦截或删除了 sidecar（把解压目录或安装目录加入白名单，或对照 `SHA256SUMS` 核对后重新获取）。
- **想看启动失败的具体原因**：在终端运行一次服务可执行（免安装 zip 里的 `invoice-manager-x86_64-pc-windows-msvc.exe`，安装包用户在安装目录里找同名文件），失败原因、数据目录与日志路径会直接打印在终端里，服务已在运行时还会给出地址。
- **被 SmartScreen 或杀毒软件拦截**：程序未做代码签名。SmartScreen 点“更多信息”再“仍要运行”；文件被杀毒软件删除时，对照 `SHA256SUMS` 核对校验和后重新获取。
- **报错日志**：运行期错误记录在数据目录 `logs/local-server.log`，提交问题时附上它的末尾几十行。启动失败的原因不写进日志，按上面两条排查。

## 为什么不做 Docker

Docker Desktop 在 Windows 上要求开启虚拟化并安装数 GB 的运行时，对没有技术背景的个人用户仍是门槛。桌面端应用下载即用，覆盖了同一需求，Docker 不作为分发方式提供。

## 与生产部署的区别

生产部署面向组织：PostgreSQL、nginx 反代、systemd 常驻、统一登录与环境变量清单，见 [deployment.md](deployment.md)。本地服务面向个人：SQLite、回环地址、随启随停、零配置。两者共用同一套应用代码与业务规则，数据不互通。
