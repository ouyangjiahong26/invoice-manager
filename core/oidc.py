"""统一登录的 OIDC 客户端。

登录态由配置的签发方（OIDC_ISSUER）签发：浏览器带 state 与 PKCE 去授权端点，回跳后
兑换令牌、拉 userinfo，按 preferred_username 映射到本地 auth_user，再建立 Django 会话。
不自动建号，不在本应用保存可登录的口令以外的新凭据。
"""

import base64
import hashlib
import json
import logging
import secrets
import urllib.error
import urllib.parse
import urllib.request

from django.conf import settings
from django.contrib.auth import login as auth_login
from django.contrib.auth.decorators import login_not_required
from django.contrib.auth.models import User
from django.http import HttpResponse, HttpResponseBadRequest, HttpResponseForbidden
from django.shortcuts import redirect, resolve_url
from django.urls import reverse
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_GET

STATE_KEY = "oidc_state"
VERIFIER_KEY = "oidc_verifier"
NEXT_KEY = "oidc_next"
HTTP_TIMEOUT = 10

logger = logging.getLogger(__name__)


def _issuer() -> str:
    return settings.OIDC_ISSUER.rstrip("/")


def authorize_url() -> str:
    return f"{_issuer()}/login/oauth/authorize"


def token_url() -> str:
    return f"{_issuer()}/api/login/oauth/access_token"


def userinfo_url() -> str:
    return f"{_issuer()}/api/userinfo"


def logout_url(redirect_uri: str) -> str:
    query = urllib.parse.urlencode(
        {
            "post_logout_redirect_uri": redirect_uri,
            "client_id": settings.OIDC_CLIENT_ID,
        }
    )
    return f"{_issuer()}/api/logout?{query}"


def safe_next_path(request, candidate):
    """只接受本站或白名单主机的回跳地址，其余回落到默认页，避免开放重定向。"""
    allowed = {request.get_host(), *settings.LOGIN_REDIRECT_ALLOWED_HOSTS}
    if candidate and url_has_allowed_host_and_scheme(
        candidate, allowed_hosts=allowed, require_https=request.is_secure()
    ):
        return candidate
    return resolve_url(settings.LOGIN_REDIRECT_URL)


def _pkce_pair():
    verifier = secrets.token_urlsafe(48)
    digest = hashlib.sha256(verifier.encode()).digest()
    challenge = base64.urlsafe_b64encode(digest).decode().rstrip("=")
    return verifier, challenge


def _post_form(url: str, data: dict) -> dict:
    body = urllib.parse.urlencode(data).encode()
    request = urllib.request.Request(url, data=body, method="POST")  # noqa: S310
    with urllib.request.urlopen(request, timeout=HTTP_TIMEOUT) as response:  # noqa: S310
        return json.loads(response.read().decode())


def _get_json(url: str, token: str) -> dict:
    request = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"})  # noqa: S310
    with urllib.request.urlopen(request, timeout=HTTP_TIMEOUT) as response:  # noqa: S310
        return json.loads(response.read().decode())


@login_not_required
@require_GET
def oidc_start(request):
    if not settings.OIDC_CLIENT_ID:
        target = request.GET.get("next") or ""
        login_url = reverse("login")
        if target:
            login_url = f"{login_url}?{urllib.parse.urlencode({'next': target})}"
        return redirect(login_url)
    verifier, challenge = _pkce_pair()
    state = secrets.token_urlsafe(32)
    request.session[STATE_KEY] = state
    request.session[VERIFIER_KEY] = verifier
    request.session[NEXT_KEY] = safe_next_path(request, request.GET.get("next"))
    query = urllib.parse.urlencode(
        {
            "client_id": settings.OIDC_CLIENT_ID,
            "response_type": "code",
            "redirect_uri": request.build_absolute_uri(reverse("oidc_callback")),
            "scope": settings.OIDC_SCOPE,
            "state": state,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        }
    )
    return redirect(f"{authorize_url()}?{query}")


@login_not_required
@require_GET
def oidc_callback(request):
    expected_state = request.session.pop(STATE_KEY, "")
    verifier = request.session.pop(VERIFIER_KEY, "")
    next_url = safe_next_path(request, request.session.pop(NEXT_KEY, ""))
    given_state = request.GET.get("state", "")
    if not expected_state or not secrets.compare_digest(
        expected_state.encode(), given_state.encode()
    ):
        return HttpResponseBadRequest("登录状态校验失败，请重新从登录入口进入。")
    code = request.GET.get("code", "")
    if not code:
        return HttpResponseBadRequest("缺少授权码。")

    try:
        token = _post_form(
            token_url(),
            {
                "grant_type": "authorization_code",
                "code": code,
                "client_id": settings.OIDC_CLIENT_ID,
                "client_secret": settings.OIDC_CLIENT_SECRET,
                "redirect_uri": request.build_absolute_uri(reverse("oidc_callback")),
                "code_verifier": verifier,
            },
        )
        claims = _get_json(userinfo_url(), token["access_token"])
    except (urllib.error.URLError, TimeoutError, KeyError, ValueError) as exc:
        logger.warning("统一登录令牌兑换或用户信息拉取失败：%s", exc, exc_info=True)
        return HttpResponse("统一登录暂时不可用，请稍后重试。", status=502)

    username = claims.get("preferred_username") or ""
    user = User.objects.filter(username=username, is_active=True).first() if username else None
    if user is None:
        return HttpResponseForbidden("统一登录已通过，但本系统没有对应账号，请联系管理员开通。")

    auth_login(request, user, backend="django.contrib.auth.backends.ModelBackend")
    return redirect(resolve_url(next_url))
