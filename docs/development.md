# 开发命令

环境用 uv 或 python3.12 venv，目标 Python 为 3.12。

```bash
uv venv --python 3.12                 # 或 python3.12 -m venv .venv
uv pip install -r requirements.lock   # 锁文件含直接依赖与全部传递依赖的精确版本与哈希
uv run python manage.py migrate
DEBUG=1 uv run python manage.py runserver   # http://127.0.0.1:8000/；DEBUG 下用普通静态存储，本地无需 collectstatic
uv run python manage.py makemigrations core
uv run python manage.py test --settings=config.settings_test   # 测试设置用快速密码哈希，与 CI 一致
uv run coverage run --source=core,config manage.py test --settings=config.settings_test
uv run coverage report -m      # 终端逐文件覆盖率与未覆盖行
uv run coverage html           # 浏览器打开 htmlcov/index.html
uvx pre-commit run --all-files      # ruff check、ruff format、django-upgrade，规则见 ruff.toml
uv run python manage.py import_batch <目录> [--batch 名称] [--group 组名] [--dry-run]   # AI 导入历史批次目录（纯 AI，需 DEEPSEEK_API_KEY）
uv run python manage.py cleanup_deleted_batches [--days 30] [--dry-run]   # 清理批次删除留痕里超过保留期的附件原始文件，保留快照
uv run python manage.py find_orphan_attachments [--delete]   # 巡检附件存储孤儿文件（有文件无记录；--delete 时跳过 10 分钟内写入的文件）
uv run python manage.py storage_report [--days-threshold 90] [--growth-window 14] [--top 10]   # 附件存储监控：media 与快照目录总量、按组与批次统计、剩余天数估算，低于阈值非零码退出
uv run python manage.py cleanup_archived_attachments --days N [--execute]   # 归档批次附件清理清单（dry-run 缺省；执行前逐批把导出快照写到 media 外，失败整批跳过，清理完成记批次留痕不再重复处理）
```

## 依赖升级

改 `requirements.txt`（直接依赖清单）后执行 `uv pip compile requirements.txt -o requirements.lock --generate-hashes --python-version 3.12 --python-platform windows` 重新生成锁文件（按 Windows 解析是为了让 tzdata 这类平台条件依赖进锁，锁是各平台可安装的超集）（项目目标 Python 为 3.12，本机解释器版本不影响锁定结果），两者一起提交。

`requirements-build.txt` 承载打包工具（PyInstaller），只用于构建本地服务可执行，不进运行时锁文件。其编译产物 `requirements-build.lock` 带哈希（运行时锁带哈希会触发 pip 的 --require-hashes 模式，构建工具必须同样锁定），编译命令 `uv pip compile requirements-build.txt -o requirements-build.lock --generate-hashes --python-version 3.12 --python-platform windows`。构建机安装 `requirements.lock` 加 `requirements-build.lock`，打包链路见 `docs/desktop-tauri.md` 与 ADR-0053。

## 本地冒烟实例

`scripts/smoke-instance.sh` 起一个独立实例：sqlite 库与媒体目录落在仓库外（`SMOKE_ROOT`，默认 `/tmp/invoice-smoke`），种子数据由 `seed_demo_data` 生成，打开本地口令登录，不碰生产数据，也不碰仓库内的 `media-dev/`。

```bash
./scripts/smoke-instance.sh --reset        # 清空后重建并启动，默认 127.0.0.1:8740
SMOKE_PORT=8741 ./scripts/smoke-instance.sh
```

账号 `demo_admin`、`demo_student`、`demo_student2`、`demo_invoice`，密码 `demo-pass-2026`。识别服务默认不配置，批量提交页走「未配置识别服务」分支；要验证识别与配对时用 `SMOKE_VISION_KEY` 提供密钥，此时会真实调用 DeepSeek 并产生费用。

`scripts/smoke-drive.js` 用 Playwright 按场景驱动实例，每个场景一个独立的浏览器上下文，证据写到 `SMOKE_EVIDENCE`（默认 `/tmp/invoice-smoke/evidence`），含每个场景的截图与 `result.json`。依赖装在仓库外，不在仓库根目录生成 `node_modules/` 与 `package-lock.json`：

```bash
npm install --prefix /tmp/invoice-smoke-tools playwright-core
npx playwright install chromium      # playwright-core 不下载浏览器，要单独装
NODE_PATH=/tmp/invoice-smoke-tools/node_modules node scripts/smoke-drive.js
NODE_PATH=/tmp/invoice-smoke-tools/node_modules node scripts/smoke-drive.js --only <场景名>
```

浏览器路径默认取本机 Playwright 缓存里的 Chromium，随 revision 变化。默认路径不存在时脚本以退出码 2 报出找不到浏览器，用 `SMOKE_CHROME` 指向任意可用的 Chromium 或 Chrome。退出码 0 表示全部通过，1 表示有场景失败，2 表示参数错误或找不到浏览器。脚本只读页面与提交表单，不改代码、不合并。验证评论要写明：实例地址、PR 的 head SHA、`result.json` 的场景数与通过失败数、证据目录。`result.json` 的 `headSha` 默认取当前工作树的 `HEAD`，也可用 `SMOKE_HEAD_SHA` 覆盖。head SHA 与 PR 当前 head 不一致时，这次运行不算端到端证据，需要在最新 head 上重跑。

本地实例只在开发机上，没有公网地址，也没有域名与证书。手机与微信内置浏览器无法访问，涉及这两者的验收标准只能靠桌面 Chromium 的视口模拟与触摸事件模拟验证，不是真机证据。评论里要写明这一限制。仓库没有浏览器场景库，`scripts/smoke-drive.js` 里的场景只覆盖不依赖识别服务的页面。要验证识别与配对路径，按 PR 的验收标准在该脚本里补场景，期望结果只取验收标准。
