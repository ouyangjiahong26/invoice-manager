"""
Django settings for the 报销看板 project.

Environment-variable driven; all values have safe defaults for local dev.
"""

import os
from pathlib import Path

import dj_database_url
from django.core.exceptions import ImproperlyConfigured

BASE_DIR = Path(__file__).resolve().parent.parent

# 顶栏展示的版本号。发布提交同时更新此值与 CHANGELOG.md 的最新版本段，测试会拦住漂移。
APP_VERSION = "1.17.2"

# 看板更新公告与版本页里的代码仓库入口。留空时不渲染仓库链接（ADR-0049）。
APP_REPO_URL = os.environ.get("APP_REPO_URL", "").strip().rstrip("/")

# 站点品牌：顶栏、登录页与落地页共用。logo 与图标走 static 路径，留空时只显示文字
# 品牌名。组织自有素材放在 DJANGO_BRANDING_STATIC_DIR 指向的目录，由部署环境提供，
# 不随仓库分发。
APP_BRAND_NAME = os.environ.get("APP_BRAND_NAME", "报销管理系统").strip() or "报销管理系统"
# 缺省指向仓库自带的素材，开箱即用。换成自己的品牌时把文件放进
# DJANGO_BRANDING_STATIC_DIR 指向的目录，再用环境变量指过去。
APP_BRAND_LOGO = os.environ.get("APP_BRAND_LOGO", "core/logo.png").strip()
APP_BRAND_LOGO_DARK = os.environ.get("APP_BRAND_LOGO_DARK", "core/logo-dark.png").strip()
APP_BRAND_LOGO_ALT = os.environ.get("APP_BRAND_LOGO_ALT", "").strip()
APP_FAVICON = os.environ.get("APP_FAVICON", "core/favicon.ico").strip()
# 落地页宣传片封面，static 路径。留空时不设 poster，视频照常播放。
APP_PROMO_COVER = os.environ.get("APP_PROMO_COVER", "core/promo-cover.jpg").strip()


def _env_flag(name: str, default: bool = False) -> bool:
    value = os.environ.get(name)
    if value is None or not value.strip():
        return default
    return value.strip().lower() in ("1", "true", "yes", "on")


# 登录反馈弹窗开关。活动期在部署环境打开，结束关闭；默认关闭，避免本地与测试误弹
FEEDBACK_ENABLED = _env_flag("FEEDBACK_ENABLED")
# 点“稍后再说”后隔多少天，下一次新建条目时再弹一次（ADR-0036）
FEEDBACK_REMIND_DAYS = 7


# 生产必须在环境文件里提供 DJANGO_SECRET_KEY。缺省值只用于本地开发与测试，前缀沿
# Django startproject 的约定，让部署检查与人工审查都能一眼认出这是未配置状态。
SECRET_KEY = os.environ.get("DJANGO_SECRET_KEY", "").strip() or "django-insecure-dev-only-change-me"
DEBUG = _env_flag("DEBUG")
ALLOWED_HOSTS = [
    h.strip()
    for h in os.environ.get("DJANGO_ALLOWED_HOSTS", "127.0.0.1,localhost").split(",")
    if h.strip()
]
CSRF_TRUSTED_ORIGINS = [
    o.strip() for o in os.environ.get("DJANGO_CSRF_TRUSTED_ORIGINS", "").split(",") if o.strip()
]
# 导出下载走独立子域（如 https://download.example.com），空 = 与页面同域
DOWNLOAD_ORIGIN = os.environ.get("DJANGO_DOWNLOAD_ORIGIN", "").rstrip("/")
# 页面域与下载域共享登录态：cookie 挂父域。空 = 默认仅当前域
_cookie_domain = os.environ.get("DJANGO_COOKIE_DOMAIN", "")
SESSION_COOKIE_DOMAIN = _cookie_domain or None
CSRF_COOKIE_DOMAIN = _cookie_domain or None
# 登录后允许回跳的站外主机（逗号分隔，如 mineru.example.com）。空 = 只允许本站
LOGIN_REDIRECT_ALLOWED_HOSTS = [
    h.strip() for h in os.environ.get("DJANGO_LOGIN_REDIRECT_HOSTS", "").split(",") if h.strip()
]

# 统一登录（OIDC）：Django 侧只是 OIDC 客户端，登录态由身份提供方签发。
# OIDC_CLIENT_ID 为空时退回本地登录页，便于本地开发；部署环境必须配置完整。
OIDC_ISSUER = os.environ.get("OIDC_ISSUER", "").strip().rstrip("/")
OIDC_CLIENT_ID = os.environ.get("OIDC_CLIENT_ID", "")
OIDC_CLIENT_SECRET = os.environ.get("OIDC_CLIENT_SECRET", "")
OIDC_SCOPE = os.environ.get("OIDC_SCOPE", "openid profile")
# 本地口令登录开关：默认关闭，普通账号只能走统一登录；本地开发显式打开
OIDC_ALLOW_LOCAL_LOGIN = _env_flag("OIDC_ALLOW_LOCAL_LOGIN")

# 只配了客户端 ID 却没给签发方时，授权地址会退化成相对路径，登录必然失败。
# 在启动时拦住，比上线后看到 404 再排查省事。
if OIDC_CLIENT_ID and not OIDC_ISSUER:
    raise ImproperlyConfigured("配置了 OIDC_CLIENT_ID 时必须同时提供 OIDC_ISSUER")

INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "core",
]

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.auth.middleware.LoginRequiredMiddleware",
    "core.onboarding.PromoGateMiddleware",
    "core.audit.ActorMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

ROOT_URLCONF = "config.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.debug",
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
                "core.context_processors.assistant_available",
                "core.context_processors.advice_available",
                "core.context_processors.account_url",
                "core.context_processors.brand",
                "core.context_processors.app_version",
                "core.context_processors.release_links",
                "core.context_processors.update_notice",
                "core.context_processors.feedback_prompt",
            ],
        },
    },
]

WSGI_APPLICATION = "config.wsgi.application"

DATABASES = {
    "default": dj_database_url.config(
        default=f"sqlite:///{BASE_DIR / 'db.sqlite3'}",
        conn_max_age=60,
    )
}

AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

LANGUAGE_CODE = "zh-hans"
TIME_ZONE = "Asia/Shanghai"
USE_I18N = True
USE_TZ = True

STATIC_URL = "static/"
STATIC_ROOT = BASE_DIR / "staticfiles"

# 品牌素材目录（可选）：私有部署把组织 logo 与图标放这里，collectstatic 一并收集。
# 目录不存在时不挂载，避免 staticfiles.E002 让部署失败。
_branding_static_dir = (os.environ.get("DJANGO_BRANDING_STATIC_DIR") or "").strip()
STATICFILES_DIRS = (
    [Path(_branding_static_dir)]
    if _branding_static_dir and Path(_branding_static_dir).is_dir()
    else []
)


# 生产固定用 ManifestStaticFilesStorage 生成带哈希文件名供长期缓存（#175）。
# 不按 manifest 是否存在回落：collectstatic 首次执行时 manifest 尚不存在，
# 回落会让首次收集不写 manifest，哈希文件名永远启用不了。DEBUG 下（本地
# runserver、冒烟实例、测试）用普通存储，{% static %} 不依赖 manifest。
def _staticfiles_storage():
    if DEBUG:
        return "django.contrib.staticfiles.storage.StaticFilesStorage"
    return "django.contrib.staticfiles.storage.ManifestStaticFilesStorage"


STORAGES = {
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "staticfiles": {"BACKEND": _staticfiles_storage()},
}
MEDIA_URL = "media/"
# 媒体目录默认指向仓库内 media-dev/，与生产目录 media/ 区分；生产部署必须在环境
# 文件里显式设置 DJANGO_MEDIA_ROOT 指向既有媒体目录（首尾空白忽略），见 AGENTS.md
# 部署段落。
MEDIA_ROOT = Path((os.environ.get("DJANGO_MEDIA_ROOT") or "").strip() or BASE_DIR / "media-dev")

# 批次删除与归档清理的导出快照写到 media 之外，避免快照抵消清理释放的空间（ADR-0042）。
# 缺省放仓库内 snapshots/（已 gitignore），生产可用环境变量指到独立数据目录（首尾空白忽略）。
DELETED_BATCH_SNAPSHOT_ROOT = Path(
    (os.environ.get("DJANGO_DELETED_BATCH_SNAPSHOT_ROOT") or "").strip() or BASE_DIR / "snapshots"
)

# 导出 zip 缓存（media/exports/）的总量上限：写缓存前按最旧优先清理，
# 只动 exports/ 内的缓存文件，不触碰其他媒体（#176）。
EXPORT_CACHE_MAX_BYTES = int(os.environ.get("DJANGO_EXPORT_CACHE_MAX_BYTES") or 2 * 1024**3)

# 入站宣传片门禁：登录后的每个会话首次进入先看 60 秒成片，可随时跳过（ADR-0044）。
# 视频默认放 MEDIA_ROOT/promo/promo.mp4，文件缺失时不拦截，避免部署遗漏把入口锁死。
PROMO_GATE_ENABLED = _env_flag("PROMO_GATE_ENABLED", default=True)
PROMO_VIDEO_PATH = Path(
    (os.environ.get("PROMO_VIDEO_PATH") or "").strip() or MEDIA_ROOT / "promo" / "promo.mp4"
)


# 批量提交单次最多 200 个文件（core.staging.MAX_SESSION_FILES）。Django 默认在解析阶段
# 拒绝超过 100 个文件的请求。设为大于 201 的值，让 201 张能进视图返回中文错误。
DATA_UPLOAD_MAX_NUMBER_FILES = 250

LOGIN_URL = "/oidc/start/"
LOGIN_REDIRECT_URL = "board"
LOGOUT_REDIRECT_URL = "login"

# nginx 等反代后还原真实协议（file_serve 超链接、CSRF 判断依赖它）
SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
X_FRAME_OPTIONS = "SAMEORIGIN"  # 侧边栏/浮层用同源 iframe 内嵌票据 PDF（DENY 会连自己一起拦）

# DeepSeek 识图预填。DEEPSEEK_API_KEY 为空时预填整体关闭
DEEPSEEK_API_KEY = os.environ.get("DEEPSEEK_API_KEY", "")
DEEPSEEK_MODEL = os.environ.get("DEEPSEEK_MODEL", "deepseek-flash")
DEEPSEEK_BASE_URL = os.environ.get("DEEPSEEK_BASE_URL", "https://api.deepseek.com")

# 模型调用的超时、重试与熔断（ADR-0050）。超时按调用形状分两类，其余参数共用
MODEL_TIMEOUT_DETECT = float(os.environ.get("MODEL_TIMEOUT_DETECT", "30"))
MODEL_TIMEOUT_ASSISTANT = float(os.environ.get("MODEL_TIMEOUT_ASSISTANT", "60"))
MODEL_MAX_ATTEMPTS = int(os.environ.get("MODEL_MAX_ATTEMPTS", "2"))
MODEL_RETRY_BACKOFF = float(os.environ.get("MODEL_RETRY_BACKOFF", "2"))
MODEL_RETRY_JITTER = float(os.environ.get("MODEL_RETRY_JITTER", "0.3"))
MODEL_RETRY_AFTER_MAX = float(os.environ.get("MODEL_RETRY_AFTER_MAX", "2"))
MODEL_BREAKER_FAILURES = int(os.environ.get("MODEL_BREAKER_FAILURES", "5"))
MODEL_BREAKER_COOLDOWN = float(os.environ.get("MODEL_BREAKER_COOLDOWN", "30"))

# AI 助手：解释报销规则与系统用法。密钥沿用上项，开关可单独关闭
ASSISTANT_ENABLED = _env_flag("ASSISTANT_ENABLED", default=True)
ASSISTANT_MODEL = os.environ.get("ASSISTANT_MODEL", "").strip()

# 期望的发票抬头/税号，为空则跳过该项校验
EXPECTED_INVOICE_TITLE = os.environ.get("EXPECTED_INVOICE_TITLE", "").strip()
EXPECTED_INVOICE_TAX_ID = os.environ.get("EXPECTED_INVOICE_TAX_ID", "").strip()

# 导出票据标注布局（单位 pt，默认对齐人工批次处理流程参数），见 core/stamping.py
EXPORT_STAMP_MARGIN = float(os.environ.get("EXPORT_STAMP_MARGIN", "12"))
EXPORT_STAMP_SEQ_SIZE = float(os.environ.get("EXPORT_STAMP_SEQ_SIZE", "22"))
EXPORT_STAMP_ORDER_SIZE = float(os.environ.get("EXPORT_STAMP_ORDER_SIZE", "8.5"))
EXPORT_STAMP_ORDER_GAP = float(os.environ.get("EXPORT_STAMP_ORDER_GAP", "13"))
EXPORT_STAMP_NAME_SIZE = float(os.environ.get("EXPORT_STAMP_NAME_SIZE", "10"))
