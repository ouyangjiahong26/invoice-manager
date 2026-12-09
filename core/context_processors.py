"""模板全局上下文。"""

from django.conf import settings

from . import advice, assistant, feedback, release_notes
from .models import FRICTION_CHOICES


def assistant_available(request):
    """AI 助手入口是否显示。"""
    return {"assistant_available": assistant.configured()}


def advice_available(request):
    """条目校验修正建议入口是否显示：识别服务配置后出现（ADR-0033）。"""
    return {"advice_available": advice.enabled()}


def account_url(request):
    """统一登录账户页地址。未配置 OIDC 时不渲染入口。"""
    if not settings.OIDC_CLIENT_ID:
        return {"account_url": ""}
    return {"account_url": f"{settings.OIDC_ISSUER.rstrip('/')}/account"}


def brand(request):
    """站点品牌：名称、logo 与标签页图标。素材未配置时模板只渲染文字品牌名。"""
    logo = settings.APP_BRAND_LOGO
    return {
        "brand": {
            "name": settings.APP_BRAND_NAME,
            "logo": logo,
            "logo_dark": settings.APP_BRAND_LOGO_DARK or logo,
            "logo_alt": settings.APP_BRAND_LOGO_ALT,
            "favicon": settings.APP_FAVICON,
            "promo_cover": settings.APP_PROMO_COVER,
        }
    }


def app_version(request):
    """顶栏展示的版本号，来源是发布提交维护的 settings.APP_VERSION。"""
    return {"app_version": settings.APP_VERSION}


def release_links(request):
    """更新公告与全部版本页面共用的仓库入口。"""
    repo_url = settings.APP_REPO_URL
    return {
        "app_repo_url": repo_url,
        "contributing_url": f"{repo_url}/blob/main/CONTRIBUTING.md" if repo_url else "",
    }


def update_notice(request):
    """看板顶部的更新公告，列出上次登录以来发布的版本（ADR-0049、ADR-0052）。

    只在登录后的看板渲染。会话里没有登录基线时只展示当前版本。
    """
    on_board = request.resolver_match and request.resolver_match.url_name == "board"
    if not request.user.is_authenticated or not on_board:
        return {"update_notices": []}
    baseline = request.session.get(release_notes.LOGIN_VERSION_SESSION_KEY) or ""
    return {"update_notices": release_notes.releases_after(baseline)}


def feedback_prompt(request):
    """看板是否展示反馈弹窗：开关打开、已登录、新建条目后的看板渲染，且账号符合触发条件。"""
    if not settings.FEEDBACK_ENABLED or not request.user.is_authenticated:
        return {"feedback_due": False, "feedback_friction_choices": []}
    due = False
    on_board = request.resolver_match and request.resolver_match.url_name == "board"
    # 只有新建条目成功后的看板渲染触发一次；点关闭或提交前不再重复弹
    if on_board and request.session.get(feedback.SESSION_KEY):
        request.session.pop(feedback.SESSION_KEY, None)
        due = feedback.show_prompt(request.user)
    return {
        "feedback_due": due,
        "feedback_friction_choices": FRICTION_CHOICES if due else [],
    }
