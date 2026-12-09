"""测试专用设置。CI 与本地跑测试时加 `--settings=config.settings_test`。"""

import os
from urllib.parse import unquote, urlsplit

from config.settings import *  # noqa: F403
from config.settings import BASE_DIR

# 测试用例批量创建账号，PBKDF2 的 150 万次迭代占据大部分测试耗时。MD5 只作用于
# 测试数据库，生产设置不设该开关，仍用 Django 默认的 PBKDF2。
PASSWORD_HASHERS = ["django.contrib.auth.hashers.MD5PasswordHasher"]

# 测试运行器强制 DEBUG=False，ManifestStaticFilesStorage 会因未 collectstatic
# 缺 manifest 而抛错；测试不验证哈希文件名，回落普通存储。
STORAGES = {
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
}

# 固定测试会读取缺省值的环境敏感配置。本地 shell 可能导出开发或生产变量（direnv、
# .bashrc 等），不固定的话测试结果随运行环境变化。用例里的 override_settings 不受影响。
LOGIN_REDIRECT_ALLOWED_HOSTS = []
OIDC_ALLOW_LOCAL_LOGIN = False
OIDC_CLIENT_ID = ""
OIDC_CLIENT_SECRET = ""
DEEPSEEK_API_KEY = ""
ASSISTANT_ENABLED = False
FEEDBACK_ENABLED = False
PROMO_GATE_ENABLED = False
APP_REPO_URL = "https://github.com/example/invoice-manager"
EXPECTED_INVOICE_TITLE = ""
EXPECTED_INVOICE_TAX_ID = ""

# 部署检查基线。CI 的 check 作业运行 `check --deploy --fail-level WARNING`，警告即失败，
# 下列编号是当前接受的生产配置现状，沉默后新引入的部署警告仍然拦截。收紧生产配置另立
# issue，这里只固化现状。
SILENCED_SYSTEM_CHECKS = [
    # HTTPS 强制跳转与 HSTS 由 nginx 承担，Django 层不重复设置
    "security.W004",
    "security.W008",
    # CI 读不到生产 DJANGO_SECRET_KEY，只能落在代码缺省值
    "security.W009",
    # 会话与 CSRF cookie 未加 Secure，待单独收紧
    "security.W012",
    "security.W016",
    # 侧边栏与浮层用同源 iframe 内嵌票据 PDF，有意选 SAMEORIGIN
    "security.W019",
]

# 测试数据库缺省为项目内 sqlite。只认专用变量 TEST_DATABASE_URL：DATABASE_URL
# 是生产部署变量（.env 指向生产库），测试设置不能误吃（#171）。指向 postgres://
# 时整套测试切到该 PostgreSQL 实例（CI 的 postgres 测试作业与本地行锁并发
# 验证用），URL 手工解析，不加新依赖。
_database_url = (os.environ.get("TEST_DATABASE_URL") or "").strip()
if _database_url:
    _parsed = urlsplit(_database_url)
    if _parsed.scheme not in ("postgres", "postgresql"):
        raise ValueError(f"测试数据库只支持 postgres://，收到 {_parsed.scheme!r}")
    if not _parsed.path.lstrip("/"):
        raise ValueError("TEST_DATABASE_URL 缺少数据库名")
    DATABASES = {
        "default": {
            "ENGINE": "django.db.backends.postgresql",
            "NAME": unquote(_parsed.path.lstrip("/")),
            "USER": unquote(_parsed.username or ""),
            "PASSWORD": unquote(_parsed.password or ""),
            "HOST": _parsed.hostname or "",
            "PORT": str(_parsed.port or 5432),
            "CONN_MAX_AGE": 0,
        }
    }
else:
    DATABASES = {
        "default": {
            "ENGINE": "django.db.backends.sqlite3",
            "NAME": str(BASE_DIR / "db.sqlite3"),
        }
    }
