"""本地服务的设置：单机 sqlite、数据目录在用户数据目录、本地口令登录。

由 local/entry.py 在 Django setup 之前设置 INVOICE_DATA_DIR 与 INVOICE_PORT。
Tauri 桌面壳与独立可执行共用这套启动与数据目录约定，约定的完整说明见
docs/local-web.md 与 docs/desktop-tauri.md 的“启动与数据目录约定”一节。

服务栈用 waitress 加 whitenoise（ADR-0053）：waitress 是跨平台 WSGI 服务器，
whitenoise 负责静态文件下发，不依赖 Django 开发服务器与 --insecure。

模型密钥沿用 DEEPSEEK_API_KEY 环境变量：用户自备密钥时识别与配对可用，
未配置时批量提交页走“未配置识别服务”分支。这是本地服务对无模型密钥场景
的降级方式，见方案文档。
"""

import os
from pathlib import Path

from config.local import default_data_dir
from config.settings import *  # noqa: F403
from config.settings import MIDDLEWARE, SECRET_KEY

# 数据目录是本地服务全部可变状态的根：sqlite 库、媒体文件、静态文件收集产物、
# 快照、日志与首次启动凭据都在其下。备份就是停止服务后复制整个目录。
_raw_data_dir = (os.environ.get("INVOICE_DATA_DIR") or "").strip()
DATA_DIR = Path(_raw_data_dir).expanduser().resolve() if _raw_data_dir else default_data_dir()

DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.sqlite3",
        "NAME": DATA_DIR / "invoice.sqlite3",
        # 导出与保存并发时给 SQLite 锁等待留时间，避免直接报 database is locked
        "OPTIONS": {"timeout": 20},
    }
}
MEDIA_ROOT = DATA_DIR / "media"
STATIC_ROOT = DATA_DIR / "static"
DELETED_BATCH_SNAPSHOT_ROOT = DATA_DIR / "snapshots"

# 会话签名密钥在首次启动时由入口写进数据目录并跨启动复用。文件缺失时
# （第一次启动的当前进程）回落到代码缺省值，本次运行的会话在下次启动失效。
_secret_key_file = DATA_DIR / "secret_key.txt"
if _secret_key_file.is_file():
    SECRET_KEY = _secret_key_file.read_text(encoding="utf-8").strip()

# 单机形态按非 DEBUG 提供：静态文件用 whitenoise 的压缩 manifest 存储，
# collectstatic 在每次启动时执行。
DEBUG = False
STORAGES = {
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "staticfiles": {"BACKEND": "whitenoise.storage.CompressedManifestStaticFilesStorage"},
}
WHITENOISE_MAX_AGE = 60 * 60 * 24 * 365

# WhiteNoise 紧跟 SecurityMiddleware，静态文件在会话与鉴权之前下发
MIDDLEWARE = list(MIDDLEWARE)
MIDDLEWARE.insert(
    MIDDLEWARE.index("django.middleware.security.SecurityMiddleware") + 1,
    "whitenoise.middleware.WhiteNoiseMiddleware",
)

# 服务只绑定回环地址，宿主列表与 CSRF 来源随启动端口生成。
ALLOWED_HOSTS = ["127.0.0.1", "localhost"]
_local_port = (os.environ.get("INVOICE_PORT") or "").strip()
CSRF_TRUSTED_ORIGINS = (
    [f"http://127.0.0.1:{_local_port}", f"http://localhost:{_local_port}"]
    if _local_port.isdigit()
    else []
)

# 本地服务走本地口令登录，不依赖统一登录平台
OIDC_ALLOW_LOCAL_LOGIN = True
OIDC_CLIENT_ID = ""
OIDC_CLIENT_SECRET = ""

# 更新公告与全部版本页的仓库入口：本地服务缺省指向公开仓库，可用环境变量覆盖
APP_REPO_URL = (
    os.environ.get("APP_REPO_URL", "").strip().rstrip("/")
    or "https://github.com/ouyangjiahong26/invoice-manager"
)

# 单机形态关掉与多用户部署绑定的功能：宣传片门禁、反馈弹窗与 AI 助手
PROMO_GATE_ENABLED = False
FEEDBACK_ENABLED = False
ASSISTANT_ENABLED = False
# 模型密钥沿用 config.settings 对 DEEPSEEK_API_KEY 环境变量的读取，不在此
# 覆盖：用户自备密钥时识别与配对可用，未配置时批量提交页走“未配置识别
# 服务”分支，这是本地服务的降级方式。

# 日志写进数据目录的 logs/，用户可直接把日志文件作为反馈材料。目录创建
# 失败（只读盘等）时不挂文件处理器，错误由启动入口统一处理。
_logs_dir = DATA_DIR / "logs"
_logs_dir_ready = False
try:
    _logs_dir.mkdir(parents=True, exist_ok=True)
    _logs_dir_ready = True
except OSError:
    pass

_log_formatter = {"format": "{asctime} {levelname} {name} {message}", "style": "{"}
_handlers = {"console": {"class": "logging.StreamHandler", "formatter": "plain"}}
_root_handlers = ["console"]
if _logs_dir_ready:
    _handlers["file"] = {
        "class": "logging.handlers.RotatingFileHandler",
        "filename": str(_logs_dir / "local-server.log"),
        "maxBytes": 1024 * 1024,
        "backupCount": 3,
        "encoding": "utf-8",
        "formatter": "plain",
    }
    _root_handlers.append("file")

LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {"plain": _log_formatter},
    "handlers": _handlers,
    "root": {"handlers": _root_handlers, "level": "INFO"},
    "loggers": {
        # 请求错误已在视图层给出用户可见提示，日志里保留 WARNING 及以上
        "django.request": {"level": "WARNING"},
    },
}
