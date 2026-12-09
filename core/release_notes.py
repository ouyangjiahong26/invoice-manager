"""本版更新公告：解析 CHANGELOG.md 的当前版本段（ADR-0049）。"""

import logging
import re
from functools import lru_cache
from pathlib import Path

from django.conf import settings

logger = logging.getLogger(__name__)

SECTION_LABELS = {
    "FEAT": "新增",
    "FIX": "修复",
    "CHORE": "工程",
    "DOCS": "文档",
    "PERF": "性能",
    "REFACTOR": "重构",
    "TEST": "测试",
    "SECURITY": "安全",
    "REMOVED": "移除",
    "DEPRECATED": "弃用",
}

MAX_TITLE_CHARS = 80

_HEADING_RE = re.compile(
    r"^## \[(?P<version>\d+\.\d+\.\d+)\](?: - (?P<date>\d{4}-\d{2}-\d{2}))?\s*$",
    re.M,
)
_NEXT_HEADING_RE = re.compile(r"^## \[", re.M)
_SECTION_RE = re.compile(r"^### (?P<name>\S.*?)\s*$", re.M)
_BOLD_TITLE_RE = re.compile(r"^\*\*(?P<title>.+?)\*\*")
_CODE_RE = re.compile(r"`([^`]+)`")
_LINK_RE = re.compile(r"\[([^\]]+)\]\([^)]+\)")
_ISSUE_REF_RE = re.compile(r"\s*\(#\d+\)\s*$")


def _clean_inline(text):
    """去掉会直接显示给用户的 Markdown 标记。"""
    text = _LINK_RE.sub(r"\1", text)
    text = _CODE_RE.sub(r"\1", text)
    text = text.replace("**", "")
    return re.sub(r"\s+", " ", text).strip()


def _item_title(body):
    """更新条目的标题：优先取加粗标题，没有时取冒号前的标题或第一句。"""
    body = _ISSUE_REF_RE.sub("", body.strip())
    match = _BOLD_TITLE_RE.match(body)
    if match:
        title = _clean_inline(match.group("title"))
    elif "：" in body:
        title = _clean_inline(body.split("：", 1)[0])
    else:
        title = _clean_inline(body.split("。", 1)[0])
    if len(title) > MAX_TITLE_CHARS:
        title = title[: MAX_TITLE_CHARS - 1].rstrip() + "…"
    return title


def _parse_sections(body):
    """按三级章节标题切分版本段正文，条目只保留标题。"""
    sections = []
    current = None
    for line in body.splitlines():
        section_match = _SECTION_RE.match(line)
        if section_match:
            name = section_match.group("name").strip()
            current = {"label": SECTION_LABELS.get(name.upper(), name), "items": []}
            sections.append(current)
            continue
        if not line.startswith("- "):
            continue
        if current is None:
            current = {"label": "更新", "items": []}
            sections.append(current)
        title = _item_title(line[2:])
        if title:
            current["items"].append(title)
    return [section for section in sections if section["items"]]


def _release_body(text, heading):
    """取版本标题到下一个二级标题之间的正文。"""
    next_heading = _NEXT_HEADING_RE.search(text, heading.end())
    return text[heading.end() : next_heading.start() if next_heading else len(text)]


def parse_release(text, version):
    """从 CHANGELOG 文本中取指定版本的更新要点。

    返回 `{"version", "date", "sections"}`，`sections` 按文件顺序排列，
    每节含中文章节名与条目标题。找不到版本段时返回空要点。
    """
    heading = next(
        (match for match in _HEADING_RE.finditer(text) if match.group("version") == version),
        None,
    )
    if heading is None:
        return {"version": version, "date": "", "sections": []}
    return {
        "version": heading.group("version"),
        "date": heading.group("date") or "",
        "sections": _parse_sections(_release_body(text, heading)),
    }


def parse_releases(text):
    """把整份更新日志解析成版本段列表，顺序与文件一致，即从新到旧。"""
    return [
        {
            "version": heading.group("version"),
            "date": heading.group("date") or "",
            "sections": _parse_sections(_release_body(text, heading)),
        }
        for heading in _HEADING_RE.finditer(text)
    ]


@lru_cache(maxsize=4)
def _read_release(path, version):
    try:
        text = Path(path).read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        # 失败结果一并缓存，文件缺失或编码损坏时看板每次请求不重复读盘与记堆栈
        logger.exception("读取更新日志失败：%s", path)
        return {"version": version, "date": "", "sections": []}
    return parse_release(text, version)


def current_release():
    """读取当前部署版本的更新要点。文件缺失或不可读时返回只有版本号的空要点。"""
    path = Path(settings.BASE_DIR) / "CHANGELOG.md"
    return _read_release(str(path), settings.APP_VERSION)


@lru_cache(maxsize=4)
def _read_releases(path):
    try:
        text = Path(path).read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        # 失败结果一并缓存，文件缺失或编码损坏时页面每次请求不重复读盘与记堆栈
        logger.exception("读取更新日志失败：%s", path)
        return []
    return parse_releases(text)


def all_releases():
    """读取全部版本段，从新到旧。文件缺失或不可读时返回空列表。"""
    return _read_releases(str(Path(settings.BASE_DIR) / "CHANGELOG.md"))


def releases_after(version):
    """返回比给定版本新的版本段，从新到旧。

    给定版本为空、或已不在更新日志里时只返回当前版本，避免第一次登录与
    历史被裁剪后一次列出过多版本。
    """
    releases = all_releases()
    versions = [release["version"] for release in releases]
    if not version or version not in versions:
        return releases[:1]
    return releases[: versions.index(version)]


LOGIN_VERSION_SESSION_KEY = "release-notice-baseline"


def remember_login_version(sender, request, user, **kwargs):
    """登录时把上次登录的部署版本放进会话，并记下本次登录的版本（ADR-0052）。

    看板按这个基线挑出登录以来发布的版本段。会话里没有值时，例如退出登录后
    重新登录、会话过期，或本次发布前就在线的会话，看板只展示当前版本。
    """
    from .models import LoginRelease

    state, created = LoginRelease.objects.get_or_create(
        user=user, defaults={"version": settings.APP_VERSION}
    )
    request.session[LOGIN_VERSION_SESSION_KEY] = "" if created else state.version
    if not created and state.version != settings.APP_VERSION:
        state.version = settings.APP_VERSION
        state.save(update_fields=["version", "updated_at"])
