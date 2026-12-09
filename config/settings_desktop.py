"""桌面端原型设置：单机 sqlite、数据目录在用户数据目录、本地口令登录。

由 desktop/entry.py 在 Django setup 之前设置 INVOICE_DATA_DIR 与
INVOICE_DESKTOP_PORT。与本地 Web 服务（issue #1）共用启动与数据目录约定，
约定的完整说明见 docs/desktop-tauri.md 的“启动与数据目录约定”一节。

模型密钥沿用 DEEPSEEK_API_KEY 环境变量：用户自备密钥时识别与配对可用，
未配置时批量提交页走“未配置识别服务”分支。这是桌面端对无模型密钥场景
的降级方式，见方案文档。
"""

import os
from pathlib import Path

from config.desktop import default_data_dir
from config.settings import *  # noqa: F403
from config.settings import SECRET_KEY

# 数据目录是桌面端全部可变状态的根：sqlite 库、媒体文件、静态文件收集产物、
# 快照与首次启动凭据都在其下。
_raw_data_dir = (os.environ.get("INVOICE_DATA_DIR") or "").strip()
DATA_DIR = Path(_raw_data_dir).expanduser().resolve() if _raw_data_dir else default_data_dir()

DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.sqlite3",
        "NAME": DATA_DIR / "invoice.sqlite3",
    }
}
MEDIA_ROOT = DATA_DIR / "media"
STATIC_ROOT = DATA_DIR / "static"
DELETED_BATCH_SNAPSHOT_ROOT = DATA_DIR / "snapshots"

# 会话签名密钥在首次启动时由 entry.py 写入数据目录并跨启动复用。文件缺失时
# （第一次启动的当前进程）回落到代码缺省值，本次运行的会话在下次启动失效。
_secret_key_file = DATA_DIR / "secret_key.txt"
if _secret_key_file.is_file():
    SECRET_KEY = _secret_key_file.read_text(encoding="utf-8").strip()

# 单机原型按非 DEBUG 提供：静态文件用普通存储，由 runserver --insecure 下发，
# 不依赖 manifest。生产化的服务方案见方案文档的升级路径一节。
DEBUG = False
STORAGES = {
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
}

# 服务只绑定回环地址，宿主列表与 CSRF 来源随启动端口生成。
ALLOWED_HOSTS = ["127.0.0.1", "localhost"]
_desktop_port = (os.environ.get("INVOICE_DESKTOP_PORT") or "").strip()
CSRF_TRUSTED_ORIGINS = (
    [f"http://127.0.0.1:{_desktop_port}", f"http://localhost:{_desktop_port}"]
    if _desktop_port.isdigit()
    else []
)

# 桌面端走本地口令登录，不依赖统一登录平台
OIDC_ALLOW_LOCAL_LOGIN = True
OIDC_CLIENT_ID = ""
OIDC_CLIENT_SECRET = ""

# 单机原型关掉与多用户部署绑定的功能：宣传片门禁、反馈弹窗与 AI 助手
PROMO_GATE_ENABLED = False
FEEDBACK_ENABLED = False
ASSISTANT_ENABLED = False
# 模型密钥沿用 config.settings 对 DEEPSEEK_API_KEY 环境变量的读取，不在此
# 覆盖：用户自备密钥时识别与配对可用，未配置时批量提交页走“未配置识别
# 服务”分支，这是桌面端的降级方式。
