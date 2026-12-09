"""入站宣传片门禁：登录后的每个会话首次进入先看成片，可随时跳过（ADR-0044）。"""

import logging
import re
from pathlib import Path
from urllib.parse import urlencode, urlsplit

from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.contrib.auth.signals import user_logged_in
from django.dispatch import receiver
from django.http import Http404, HttpResponse, StreamingHttpResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_POST

logger = logging.getLogger(__name__)

PROMO_SESSION_KEY = "promo_seen"
EXEMPT_PATHS = {
    "/accounts/logout/",
    "/accounts/session-check/",
    "/favicon.ico",
    "/oidc/callback/",
    "/oidc/start/",
}
EXEMPT_PREFIXES = ("/static/", "/media/", "/welcome/", "/admin/jsi18n/")
CHUNK_SIZE = 64 * 1024
RANGE_RE = re.compile(r"^bytes=(\d*)-(\d*)$")


def _asset_version(path):
    """文件版本取修改时间与大小，文件缺失时返回固定值。"""
    try:
        stat = path.stat()
    except OSError:
        return "0-0"
    return f"{int(stat.st_mtime)}-{stat.st_size}"


def _safe_next(request, target):
    """只接受同源地址，入场页自身不作为落点。"""
    target = (target or "").strip()
    if target and urlsplit(target).path.startswith("/welcome/"):
        target = ""
    if target and url_has_allowed_host_and_scheme(
        target,
        allowed_hosts={request.get_host()},
        require_https=request.is_secure(),
    ):
        return target
    return reverse("board")


class PromoGateMiddleware:
    """登录用户在每个会话首次进入时跳到入场页，视频文件缺失时不拦截。"""

    def __init__(self, get_response):
        self.get_response = get_response
        if settings.PROMO_GATE_ENABLED and not Path(settings.PROMO_VIDEO_PATH).is_file():
            logger.warning("宣传片文件不存在，入站门禁不会触发：%s", settings.PROMO_VIDEO_PATH)

    def __call__(self, request):
        if self._gated(request):
            query = urlencode({"next": request.get_full_path()})
            return redirect(f"{reverse('welcome')}?{query}")
        return self.get_response(request)

    def _gated(self, request):
        if not settings.PROMO_GATE_ENABLED:
            return False
        if request.method != "GET":
            return False
        if not request.user.is_authenticated:
            return False
        if request.session.get(PROMO_SESSION_KEY):
            return False
        if request.path in EXEMPT_PATHS or request.path.startswith(EXEMPT_PREFIXES):
            return False
        return Path(settings.PROMO_VIDEO_PATH).is_file()


@receiver(user_logged_in, dispatch_uid="promo_gate_reset_on_login")
def _reset_promo_seen(sender, request, user, **kwargs):
    """每次登录重新计一次，沿用旧会话登录也不放过。"""
    if request is not None:
        request.session.pop(PROMO_SESSION_KEY, None)


@login_required
def welcome(request):
    next_url = _safe_next(request, request.GET.get("next"))
    if request.session.get(PROMO_SESSION_KEY):
        return redirect(next_url)
    video_path = Path(settings.PROMO_VIDEO_PATH)
    video_available = video_path.is_file()
    promo_version = ""
    if video_available:
        parts = [_asset_version(video_path)]
        if settings.APP_PROMO_COVER:
            cover_path = Path(__file__).resolve().parent / "static" / settings.APP_PROMO_COVER
            parts.append(_asset_version(cover_path))
        promo_version = "-".join(parts)
    return render(
        request,
        "core/welcome.html",
        {
            "next_url": next_url,
            "video_available": video_available,
            "promo_version": promo_version,
        },
    )


@login_required
@require_POST
def welcome_enter(request):
    request.session[PROMO_SESSION_KEY] = True
    return redirect(_safe_next(request, request.POST.get("next")))


@login_required
def welcome_video(request):
    path = Path(settings.PROMO_VIDEO_PATH)
    if not path.is_file():
        raise Http404("宣传片文件不存在")
    return _video_response(request, path)


def _video_response(request, path):
    size = path.stat().st_size
    match = RANGE_RE.match(request.headers.get("Range", "").strip())
    if not match:
        return _stream(path, 0, size, size, status=200)
    start_text, end_text = match.groups()
    if not start_text and not end_text:
        return _stream(path, 0, size, size, status=200)
    if not start_text:
        length = int(end_text)
        if length <= 0:
            return _range_not_satisfiable(size)
        start = max(size - length, 0)
        end = size - 1
    else:
        start = int(start_text)
        if start >= size:
            return _range_not_satisfiable(size)
        end = min(int(end_text), size - 1) if end_text else size - 1
        if end < start:
            return _range_not_satisfiable(size)
    return _stream(path, start, end - start + 1, size, status=206)


def _stream(path, start, length, size, status):
    def chunks():
        with path.open("rb") as handle:
            handle.seek(start)
            remaining = length
            while remaining > 0:
                chunk = handle.read(min(CHUNK_SIZE, remaining))
                if not chunk:
                    break
                remaining -= len(chunk)
                yield chunk

    response = StreamingHttpResponse(chunks(), status=status, content_type="video/mp4")
    response["Content-Length"] = str(length)
    response["Accept-Ranges"] = "bytes"
    response["Cache-Control"] = "private, max-age=3600"
    if status == 206:
        response["Content-Range"] = f"bytes {start}-{start + length - 1}/{size}"
    return response


def _range_not_satisfiable(size):
    response = HttpResponse(status=416)
    response["Content-Range"] = f"bytes */{size}"
    return response
