# 部署

这篇面向组织内的服务端部署。个人在本机使用的单用户形态（下载即用的单文件可执行）见 [local-web.md](local-web.md)。

## 前提

- Python 3.12
- PostgreSQL 14 及以上。单机小规模也可以先用 SQLite，缺省即仓库内 `db.sqlite3`
- nginx 或等价反向代理
- 进程管理器（systemd、supervisor 或容器编排均可）

## 环境变量

生产必须显式提供：

- `DJANGO_SECRET_KEY`：随机长串，长度不少于 50，不要用仓库缺省值
- `DJANGO_ALLOWED_HOSTS`：逗号分隔的域名
- `DATABASE_URL`：`postgres://用户:口令@主机:5432/库名`
- `DJANGO_MEDIA_ROOT`：附件存储目录，指向持久化路径，不要用仓库内 `media-dev/`
- `DJANGO_DELETED_BATCH_SNAPSHOT_ROOT`：批次删除快照目录，放在 media 之外

按需提供：

- `OIDC_ISSUER`、`OIDC_CLIENT_ID`、`OIDC_CLIENT_SECRET`：接入统一登录。只配客户端 ID 不配签发方会在启动时抛错
- `DEEPSEEK_API_KEY`：识别、配对与 AI 助手。留空时这些功能整体关闭
- `APP_REPO_URL`：页面上的仓库入口
- `APP_BRAND_NAME`、`APP_BRAND_LOGO`、`APP_BRAND_LOGO_DARK`、`APP_FAVICON`：站点品牌
- `DJANGO_BRANDING_STATIC_DIR`：品牌素材目录，作为 collectstatic 的额外源
- `DJANGO_COOKIE_DOMAIN`、`DJANGO_DOWNLOAD_ORIGIN`：页面与下载分属不同子域时共享登录态
- `DJANGO_LOGIN_REDIRECT_HOSTS`：登录后允许回跳的站外主机

## 发布步骤

```bash
git fetch origin main
git merge --ff-only origin/main
.venv/bin/python -m pip install -r requirements.lock
set -a; . ./.env; set +a
.venv/bin/python manage.py migrate --noinput
.venv/bin/python manage.py collectstatic --noinput
sudo systemctl restart invoice-manager
```

`manage.py` 不读取 `.env`。systemd 用 `EnvironmentFile` 注入环境变量，手动执行迁移前要按上面的子 shell 自行加载。把加载与迁移放进子 shell，避免生产变量留在交互会话里被后续命令误用。

迁移前确认数据库后端是 PostgreSQL。漏掉 `.env` 时 `DATABASE_URL` 会回落到仓库内 SQLite，迁移写进 `db.sqlite3` 而生产库仍然缺列。可以在迁移前打印 `settings.DATABASES['default']['ENGINE']`，不是 PostgreSQL 就中止。

## 静态文件

nginx 只直供 `STATIC_ROOT`，静态文件由 `collectstatic` 生成。生产用 ManifestStaticFilesStorage，`{% static %}` 引用带内容哈希的文件名，可以对 `/static/` 开长缓存，升级发布后哈希名变化，缓存自动失效。

```nginx
gzip on;
gzip_comp_level 5;
gzip_min_length 512;
gzip_vary on;
gzip_types text/html text/css text/javascript application/javascript application/json image/svg+xml;
```

`/media/` 不设静态下发路由。媒体文件全部经 Django 的 `file_serve` 鉴权下发，反代不要直出媒体目录。

## 定时任务

- 批次删除的附件原文件保留 30 天，每日执行 `manage.py cleanup_deleted_batches`，先加载环境变量
- 归档批次附件清理按需执行 `manage.py cleanup_archived_attachments --days N`，缺省只出清单，确认后加 `--execute`
- 附件孤儿文件巡检可按周执行 `manage.py find_orphan_attachments`，先只读核对输出，再带 `--delete`，命令自带 10 分钟写入保护期
- `manage.py storage_report` 输出媒体与快照目录总量与剩余天数估算，低于阈值时非零码退出，适合接告警

## 宣传片

成片不入仓库的媒体目录。部署后把文件放到 `$DJANGO_MEDIA_ROOT/promo/promo.mp4`，或用 `PROMO_VIDEO_PATH` 指向别处。文件缺失时入站门禁不触发并在启动日志告警，`PROMO_GATE_ENABLED=0` 可以关闭门禁。
