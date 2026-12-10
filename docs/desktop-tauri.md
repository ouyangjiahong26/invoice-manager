# 桌面端技术方案（Tauri 壳）

本文是 issue #2 的技术方案：用 Tauri 做桌面外壳，把现有 Django 应用作为
sidecar 进程启动，WebView 加载本地端口。方案可行，桌面端自 issue #13 起
进入发布链路，Release 附件即本方案的产物（ADR-0054）。原型验证结果与
人工实测步骤保留在本文，CI 对壳只做构建验证与 sidecar 启动冒烟。

## 选型

壳用 Tauri 2，不用 Electron：

- 打包体积：Tauri 产物复用系统 WebView（Linux 是 webkit2gtk，Windows 是
  WebView2），不内置 Chromium。Electron 每个安装包要多带 100 MB 以上的浏览器。
- 进程模型：Tauri 主进程是原生 Rust 进程，管窗口、托盘与子进程生命周期。
  业务仍在 Django，前端不重写，模板与服务端渲染原样复用。
- 与 altgo 的发布路线一致：同一套 Rust 工具链、同样的签名与自动更新流程
  可以复用，不额外维护一套前端运行时。

Electron 的优势是 WebView 行为全平台一致（内置 Chromium），本应用的业务
界面本来就是给桌面浏览器用的服务端渲染页面，一致性风险低，不值得为此
付出体积与双运行时代价。

## 总体结构

- Rust 侧只管进程生命周期、窗口、托盘与退出清理，不含业务逻辑，代码在
  desktop/tauri/（原型约 180 行）。
- 业务侧新增的只有基础设施：config/settings_local.py（本地服务设置模块）、
  config/local.py（缺省数据目录与端口选择）、core/management/commands/
  local_serve.py（初始化与服务入口）、config/health.py（健康检查端点）。
  core 业务代码与校验规则没有改动。
- sidecar 是 PyInstaller 单文件可执行（local/local.spec，入口 local/entry.py），内含
  Python 3.12、Django 与全部依赖，目标机器不需要预装 Python。

## 启动与数据目录约定

本节是桌面端与本地 Web 服务（issue #1）共用的约定，两边的实现都应遵守。

- 数据目录由环境变量 INVOICE_DATA_DIR 指定。未设置时用平台缺省值：
  Windows 是 %LOCALAPPDATA%\\invoice-manager，Linux 是
  $XDG_DATA_HOME/invoice-manager（通常 ~/.local/share/invoice-manager）。
  本地 Web 服务与桌面端共用同一目录时看到同一份数据。
- 目录内布局：invoice.sqlite3（SQLite 库）、media/（附件与导出产物）、
  static/（collectstatic 产物）、snapshots/（批次删除快照）、
  secret_key.txt（会话密钥，首次启动生成，权限 600）、
  first-run-credentials.txt（首次启动生成的本地管理员凭据）与
  .bootstrapped（初始化完成标记）。
- HTTP 只监听 127.0.0.1，端口缺省由启动方临时绑定 127.0.0.1:0 从内核
  取得空闲端口后传给服务（--port 0 表示自动选择）。取得与占用之间存在
  被抢占的窗口，本地单机场景可接受。
- /healthz/ 是免登录健康检查端点，返回 200 表示服务就绪，启动方用它
  探测。
- 服务随启动方退出：桌面端关窗口或托盘退出即停止。本地 Web 服务停止
  进程即停止，不常驻后台。
- 启动即就绪：每次启动都执行数据库迁移与静态文件收集，升级安装后的
  新迁移在下次启动生效。首次启动额外生成本地管理员账号（用户名 admin，
  随机密码写入凭据文件）并生成演示数据，完成后写 .bootstrapped 标记，
  账号与演示数据只在首启生成。演示数据用的是现有 seed_demo_data 命令，
  重复执行结果一致。
- 登录用本地口令（OIDC_ALLOW_LOCAL_LOGIN），不依赖统一登录平台。

## 五个设计问题的回答

### sidecar 的启动、健康检查、端口选择与退出清理

启动：壳进程先取空闲端口，再以 sidecar 方式拉起打包好的服务进程，参数
--port <port>。服务完成首次初始化后在回环地址监听。壳轮询 /healthz/
（HTTP/1.0 裸 TCP 请求，不引 HTTP 依赖），拿到 200 后才让主窗口可见并
导航到 http://127.0.0.1:<port>/。健康检查上限 120 秒，覆盖首次启动的
迁移与初始化耗时。超时则结束 sidecar 并退出壳。

退出清理有双重保险：壳在应用退出事件（窗口关闭、托盘退出）里显式结束
sidecar 子进程。sidecar 内部的看门狗线程监视 stdin，stdin 是管道且读到
EOF（说明父进程已消失）就退出进程。因此壳无论正常退出、崩溃还是被
SIGKILL，服务都不会残留。开发态直接在终端跑时不启用看门狗（stdin 不是
管道），行为与普通前台进程一致。

端口被抢占的窗口期是已知取舍：服务启动失败时壳的健康检查会超时退出，
用户重新打开即可，不引入额外的端口占用协调。

### PyInstaller 打包后 pypdfium2 与 Pillow 的二进制可用性

可用。PyInstaller 6.19 的社区钩子覆盖 pypdfium2 的原生库与 Pillow 的
图像插件，core 的模板、静态资源与内嵌中文字体由 spec 里的
collect_data_files 一并打进包。原型在打包产物内完整跑通了导出链路：
发票 PDF 盖章（pypdfium2 渲染、内嵌字体）、PNG 支付记录处理（Pillow）、
汇总表与发票号码台账（openpyxl）。Nuitka 未做对照验证，PyInstaller 已
满足需求，不再引入第二条打包链路。

### 数据目录：Tauri app data 目录还是 MEDIA_ROOT 约定

都不直接用，用 INVOICE_DATA_DIR 作为唯一入口，settings_local 在其下
推导 MEDIA_ROOT、SQLite 位置与快照目录。理由：Tauri 的 app data 目录按
应用标识符命名（~/.local/share/dev.invoicemanager.desktop 这类路径），
换壳或换成纯本地 Web 服务部署时目录跟着变。MEDIA_ROOT 只是媒体目录，
覆盖不了库文件与快照。以数据目录为根、设置层推导各子目录，两种形态
（桌面端与本地 Web 服务）共用同一套约定，备份就是复制一个目录。

### 数据库迁移在启动时自动执行还是显式执行

启动时自动执行。桌面用户没有命令行环境，显式执行等于要求用户开终端，
与“装完就能用”的目标冲突。迁移失败时启动失败，SQLite 库停留在迁移前
状态（Django 迁移按事务执行），不会写坏数据。错误信息从 sidecar 日志
可查。升级场景见下一节。

### 用户没有模型密钥时如何降级

不内置代理，走“未配置识别服务”分支。DEEPSEEK_API_KEY 未配置时，批量
提交页给出单条提交入口并隐藏上传控件（现有行为，冒烟实例同款），识别、
配对与 AI 助手入口不可用，其余功能不受影响。配置密钥的方式在设置说明
里引导，密钥由用户自备。不内置代理的理由：代理意味着服务端密钥托管、
用量计费与隐私边界，超出本地单机工具的定位。

## 打包链路

- Linux：local/build.sh 用 PyInstaller 产出单文件本地服务可执行，
  带 --sidecar 时按目标三元组命名（invoice-manager-x86_64-unknown-linux-gnu）
  放到 desktop/binaries/。desktop/tauri/ 下用 tauri build 产出 AppImage
  （发布形态，ADR-0054）；deb 与 rpm 延后另行评估。
- Windows：local/build.ps1 同样产出 invoice-manager-x86_64-pc-windows-msvc.exe，
  tauri build 的 nsis 目标产出 setup.exe；免安装 zip 由发布流水线组装
  （壳 exe、sidecar exe、LICENSE、NOTICE 与使用说明）。
- 两者都先覆盖 x86_64。arm64 待有真实设备收益再评估。
- 构建机依赖：Linux 需要 Rust stable、Node 20+、webkit2gtk-4.1 开发库
  与 pyinstaller。Windows 需要 Python 3.12 x64、Rust stable-msvc、
  Node 20+ 与 pyinstaller，NSIS 由 tauri-bundler 首次构建时自行下载。

## 升级路径

- 日常升级：覆盖安装新版本安装包。数据全部在数据目录，安装包内的程序
  更新不影响用户数据。首次启动的初始化被 .bootstrapped 标记跳过，升级
  后的首次启动只执行新增迁移。
- 自动更新：按 altgo 的路线走 tauri-plugin-updater，发布时产出签名的
  latest.json 与更新产物，客户端内置公钥校验。需要先定发布密钥管理与
  更新源（GitHub Releases 或自建静态源），原型未实现，属发布工程而非
  技术风险。
- 版本展示：壳与 sidecar 使用同一版本号（tauri.conf.json 的 version），
  应用内已有版本展示与更新提示机制可复用。

## 桌面端不提供的能力及原因

- 多用户并发协作：本地单机单实例，waitress 按本地单人配置线程。组、
  审核与多人字段仍在（数据结构不简化），但协作场景应走服务端部署。
- 统一登录（OIDC）：桌面端用本地口令登录，不接统一登录平台。平台账号
  体系与桌面单机无关。
- AI 助手与反馈弹窗：依赖服务端会话与配置，桌面端默认关闭。
- 识别与配对服务：默认未配置密钥，用户自备密钥后才可用，见降级一节。
- 常驻后台与开机自启：关窗口即退出，符合“停止进程即停止服务”的预期，
  托盘只提供快捷入口不驻留服务。
- 自动更新：原型未落地，见升级路径。
- 手机与微信入口：本地回环地址不可从其他设备访问，属服务端部署场景。

## 风险清单

- PyInstaller 单文件启动要先解压到临时目录，冷启动比常规进程慢
  （原型实测首启约 4 秒，含初始化）。对桌面工具可接受，不可接受时改
  onedir 布局并调整安装包资源映射。
- 单文件可执行是杀毒软件误报高发形态，正式发布需要代码签名，Windows
  上尤其明显。
- Linux 侧 webkit2gtk 版本随发行版碎片化，deb/rpm 的依赖声明按
  altgo 的清单维护（libwebkit2gtk-4.1-0、libgtk-3-0、
  libayatana-appindicator3-1）。
- Windows 上 WebView2 Runtime 在较新系统内置，旧系统需要安装引导，
  tauri 的 nsis 打包器支持检测与下载引导，发布前需实测一次干净系统。
- 端口抢占窗口（上文已述）。服务栈已换成 waitress 加 whitenoise（ADR-0053），
  多用户并发场景仍应走服务端部署（gunicorn 或 waitress 加反代）。
- 迁移失败会阻断启动，发布前必须在干净库与升级库两条路径上各跑一遍
  迁移验证。
- 首次启动生成的演示账号使用仓库公开的固定密码（demo-pass-2026），本机其他
  系统账号可以从回环端口登录这些账号。首次启动的凭据文件、控制台输出与
  docs/local-web.md 都提示正式使用前应在管理后台停用或修改这些账号。

## 原型验证结果

Linux（Ubuntu 26.04，开发机）：

- PyInstaller 6.19 单文件 sidecar 构建成功（约 50 MB），首次启动 4 秒
  内就绪，迁移、静态文件收集、管理员生成与演示数据初始化全部自动完成。
- 打包产物内完成新建报销条目（发票 PDF 与支付 PNG 附件）与批次导出：
  汇总表含新条目，票据包 16 个条目含新条目的盖章票据。导出链路在包内
  走通，验证了 pypdfium2、Pillow、openpyxl 与内嵌字体。
- 打包产物内验证了壳的完整启动链：壳拉起 sidecar、健康检查通过后窗口
  加载登录页（统一登录），截图与导出产物见 PR 验证评论所列证据路径。
- 退出清理两条路径实测：点窗口关闭按钮（等价用户操作）后壳与 sidecar
  进程全部退出。SIGTERM 壳进程后，sidecar 的 stdin 看门狗在数秒内结束
  进程。两者都无残留。

Windows（win-ci 虚拟机，Windows Server 2025 x64，实测完成）：

- PyInstaller 单文件 sidecar（44.8 MB）与 Tauri 壳构建成功，NSIS 安装包
  invoice-manager_0.1.0_x64-setup.exe（46.9 MB）实际产出。
- 壳启动后 sidecar 9 秒内就绪，健康检查 200，WebView2 渲染登录页正常。
- 在运行实例上完成新建已通过条目（发票 PDF 与支付 PNG 附件）与批次
  导出：汇总表含新条目，票据包 16 个条目。
- 点关闭按钮退出后壳与 sidecar 无残留进程。
- 构建依赖 requirements.lock 加 requirements-build.lock（两份锁都是各平台
  可安装的超集），工具链为 Python 3.12、Rust stable-msvc 与 Node 22，出境走
  代理。NSIS 由 tauri-bundler 首次构建时自行下载。

## Windows 实测步骤

在 Windows 机器（或 win-ci 虚拟机）上：

1. 安装 Python 3.12 x64、Rust stable（x86_64-pc-windows-msvc）、Node 20+，
   出境走代理时给 pip、cargo、npm 配置代理环境变量。
2. 仓库 checkout 后创建虚拟环境并安装依赖：
   python -m venv .venv
   .venv\\Scripts\\pip install -r requirements.lock -r requirements-build.lock
   两份锁按 Windows 平台解析编译，是各平台可安装的超集。
3. 激活虚拟环境后运行 local\\build.ps1 -Sidecar，确认
   desktop\\binaries\\invoice-manager-x86_64-pc-windows-msvc.exe 生成。
4. desktop\\tauri 下运行 npx -y @tauri-apps/cli@^2 build --no-bundle，
   确认 target\\release\\invoice-manager-desktop.exe 生成。运行它，
   验证窗口出现、能登录、完成新建条目与导出。
5. 去掉 --no-bundle 再跑一次，确认 NSIS 安装包生成。安装后从开始菜单
   启动，重复第 4 步的验证。
6. 托盘退出后在任务管理器确认无 sidecar 与 python 残留进程。
7. 干净系统（或新建用户配置文件）重复第 5 步，确认 WebView2 引导与
   首次启动初始化在无开发环境的机器上可用。

## 生产化的剩余边界

桌面端已进入发布链路（ADR-0054），生产化还差：代码签名与自动更新落地、
首次启动的引导界面（现在是凭据文件加说明）、错误窗口与崩溃收集、
Windows 实机长期使用反馈。这些都不改变本方案的架构决策。
