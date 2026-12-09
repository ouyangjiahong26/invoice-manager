"""本地冒烟实例的设置：独立库、独立媒体目录、打开本地口令登录。

只用于在开发机上起一个可访问的实例，按场景驱动浏览器验证 MR。库与媒体目录都落在
仓库外（SMOKE_ROOT，默认 /tmp/invoice-smoke），不碰生产数据，也不碰仓库内的 media-dev/。

识别服务默认不配置（DEEPSEEK_API_KEY 为空），批量提交页走「未配置识别服务」分支。
要验证识别与配对时用 SMOKE_VISION_KEY 提供密钥，此时会真实调用 DeepSeek 并产生费用。
"""

import os
from pathlib import Path

from config.settings import *  # noqa: F403

# 库与媒体目录落在仓库外，避免污染仓库内的 media-dev/ 与 db.sqlite3。
# 用 /tmp 是有意的：这是开发机上的临时实例，不承载需要保留的数据。
SMOKE_ROOT = Path(os.environ.get("SMOKE_ROOT") or "/tmp/invoice-smoke").resolve()  # noqa: S108

DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.sqlite3",
        "NAME": SMOKE_ROOT / "smoke.sqlite3",
    }
}
MEDIA_ROOT = SMOKE_ROOT / "media"
# 宣传片门禁会挡住每个会话的首次进入，冒烟实例不需要
PROMO_GATE_ENABLED = False
# 冒烟实例走本地口令登录，不依赖统一登录平台
OIDC_ALLOW_LOCAL_LOGIN = True
OIDC_CLIENT_ID = ""
OIDC_CLIENT_SECRET = ""
# 反馈弹窗与 AI 助手会干扰场景，默认关闭
FEEDBACK_ENABLED = False
ASSISTANT_ENABLED = False
DEEPSEEK_API_KEY = os.environ.get("SMOKE_VISION_KEY", "")
# 本实例只监听回环地址，不对局域网暴露，ALLOWED_HOSTS 只需回环与 localhost
ALLOWED_HOSTS = ["127.0.0.1", "localhost"]
CSRF_TRUSTED_ORIGINS = [
    o.strip() for o in os.environ.get("SMOKE_CSRF_ORIGINS", "").split(",") if o.strip()
]
