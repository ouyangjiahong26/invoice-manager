"""配对会话暂存：批量页上传的文件落 MEDIA_ROOT/tmp/batch/<session_id>/（ADR-0008）。

会话目录含 meta.json（{"user_id": ..., "hashes": {file_id: sha256},
"names": {file_id: 盘上文件名}}）、state.json（页面配对状态快照，见
save_state）与 "<file_id>__<安全化文件名>"。
生命周期：提交成功立即 cleanup。每次 create_session 顺手清扫 mtime 超 TTL 的残留目录。
同一批材料分多次选择时追加到同一会话，file_id 才始终能被提交与重读解析。
页面配对状态随变更保存（save_state），页面加载按 active_session 恢复，保存同样推 mtime 续期。
本模块只管文件落盘与归属校验，不做上传格式校验（views 层复用 vision.validate_upload）。
"""

import contextlib
import hashlib
import json
import os
import re
import shutil
import time
import uuid
from pathlib import Path

from django.conf import settings

from . import filelocks

SESSION_TTL_SECONDS = 30 * 60
MAX_SESSION_FILES = 200  # 单次选择的上限；分多次选择会追加到同一会话

_SAFE_NAME = re.compile(r"[^\w.\-\u4e00-\u9fff]+")


def _root():
    return Path(settings.MEDIA_ROOT) / "tmp" / "batch"


def _safe_name(name):
    cleaned = _SAFE_NAME.sub("_", Path(name or "").name).strip("._") or "file"
    if len(cleaned) > 80:
        # 超长截断时保留扩展名：丢了后缀会让识别按文件名错走图片路径
        # （腾讯云发票文件名超 80 字符，实测截掉 .pdf 后 PDF 被当图发给识别服务拒收）
        stem, dot, suffix = cleaned.rpartition(".")
        if dot and 0 < len(suffix) <= 10 and suffix.isalnum():
            cleaned = (cleaned[: 79 - len(suffix)].rstrip("._") or "file") + "." + suffix
        else:
            cleaned = cleaned[:80]
    return cleaned


def sweep():
    """清扫 mtime 超 TTL 的残留会话目录。"""
    root = _root()
    if not root.exists():
        return
    now = time.time()
    for entry in root.iterdir():
        try:
            if now - entry.stat().st_mtime > SESSION_TTL_SECONDS:
                shutil.rmtree(entry, ignore_errors=True)
        except OSError:
            continue


def create_session(user_id, uploads, session_id=None):
    """持久化一批上传文件，返回 (session_id, [{"id", "name", "hash"}, ...])。

    session_id 为空时新建会话；否则校验归属后追加到该会话。继续追加视为活跃，
    先把 mtime 推到当前再清扫，避免本轮清扫删掉正在使用的会话。
    hash 为文件字节的 sha256，落会话元数据供配对接口按 file_id 回取。
    """
    new_session = not session_id
    if session_id:
        session = session_dir(session_id, user_id)
        os.utime(session)
    else:
        session_id = uuid.uuid4().hex
        session = _root() / session_id
        session.mkdir(parents=True)
    sweep()
    files = []
    for upload in uploads:
        file_id = uuid.uuid4().hex
        name = _safe_name(upload.name)
        upload.seek(0)
        data = upload.read()
        (session / f"{file_id}__{name}").write_bytes(data)
        files.append({"id": file_id, "name": name, "hash": hashlib.sha256(data).hexdigest()})
    updates = {
        "hashes": {entry["id"]: entry["hash"] for entry in files},
        # file_id 到盘上文件名的映射：file_path 不再遍历目录（#173）
        "names": {entry["id"]: f"{entry['id']}__{entry['name']}" for entry in files},
    }
    if new_session:
        updates["user_id"] = user_id
    with _meta_lock(session):
        _write_meta(session, updates, merge=not new_session)
    return session_id, files


@contextlib.contextmanager
def _meta_lock(session):
    """会话 meta.json 的读改写锁。

    追加上传与删除都会改 hashes 映射，锁住读改写避免后写覆盖先写。
    锁文件单独存放，meta.json 本身用原子替换，锁住被替换的旧文件无效。
    """
    with (session / "meta.lock").open("a") as handle:
        filelocks.lock_ex(handle.fileno())
        try:
            yield
        finally:
            filelocks.unlock(handle.fileno())


def _write_meta(session, updates, merge=False):
    """更新会话元数据。merge 为真时保留已有键，hashes 字典按键合并。"""
    meta = session / "meta.json"
    data = {}
    if merge:
        try:
            loaded = json.loads(meta.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            loaded = {}
        if isinstance(loaded, dict):
            data = loaded
    for key, value in updates.items():
        if key in ("hashes", "names") and merge and isinstance(data.get(key), dict):
            data[key].update(value)
        else:
            data[key] = value
    # 先写临时文件再原子替换：直接截断重写时进程中断会留下半截 JSON，整个会话判为过期
    tmp = meta.with_name(meta.name + ".tmp")
    tmp.write_text(json.dumps(data), encoding="utf-8")
    os.replace(tmp, meta)


def _read_meta(session):
    """读会话元数据。损坏返回空 dict。"""
    try:
        data = json.loads((session / "meta.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def file_hashes(session):
    """会话内文件的 sha256 映射 {file_id: hash}。旧会话或元数据损坏返回空 dict。"""
    hashes = _read_meta(session).get("hashes")
    return hashes if isinstance(hashes, dict) else {}


def read_state(session):
    """会话里保存的页面配对状态（state.json）。没有或损坏返回 None。"""
    try:
        state = json.loads((session / "state.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return state if isinstance(state, dict) else None


def save_state(session, state):
    """把页面配对状态写进会话的独立文件 state.json。

    不写 meta.json：追加上传（create_session）与状态保存可能并发，
    共用 meta.json 的读改写会互相覆盖或因临时文件名冲突报错。
    临时名带随机段，多标签页并发保存也不会撞名。状态更新视为会话活跃，
    推 mtime 防止编辑中被清扫。
    """
    tmp = session / f"state.json.{uuid.uuid4().hex}.tmp"
    tmp.write_text(json.dumps(state), encoding="utf-8")
    os.replace(tmp, session / "state.json")
    os.utime(session)


def session_files(session):
    """会话内暂存文件清单 [{"id", "name"}]，按 file id 排序保证恢复顺序稳定。"""
    files = []
    for entry in session.iterdir():
        file_id, sep, name = entry.name.partition("__")
        if entry.name == "meta.json" or not sep:
            continue
        if re.fullmatch(r"[0-9a-f]{32}", file_id):
            files.append({"id": file_id, "name": name})
    files.sort(key=lambda item: item["id"])
    return files


def active_session(user_id):
    """该用户 TTL 内最近活跃的会话目录，没有返回 None。供页面加载时恢复。"""
    root = _root()
    if not root.exists():
        return None
    now = time.time()
    best = None
    best_mtime = 0.0
    for entry in root.iterdir():
        try:
            mtime = entry.stat().st_mtime
        except OSError:
            continue
        if now - mtime > SESSION_TTL_SECONDS:
            continue
        owner = _read_meta(entry).get("user_id")
        if owner != user_id:
            continue
        if mtime > best_mtime:
            best, best_mtime = entry, mtime
    return best


def session_dir(session_id, user_id):
    """返回归属校验通过的会话目录。会话不存在或不属于该用户抛 ValueError。"""
    if not isinstance(session_id, str) or not re.fullmatch(r"[0-9a-f]{32}", session_id or ""):
        raise ValueError("会话无效")
    session = _root() / session_id
    meta = session / "meta.json"
    try:
        owner = json.loads(meta.read_text(encoding="utf-8")).get("user_id")
    except (OSError, ValueError):
        raise ValueError("会话已过期，请重新上传") from None
    if owner != user_id:
        raise ValueError("会话不属于当前用户")
    return session


def file_path(session, file_id):
    """返回会话内的暂存文件路径。不存在抛 ValueError。

    meta.json 的 names 映射命中时直接拼路径，解析成本与文件数无关；
    旧会话没有映射键时回退按 "<file_id>__" 前缀扫描目录，行为不变。
    """
    if not isinstance(file_id, str) or not re.fullmatch(r"[0-9a-f]{32}", file_id or ""):
        raise ValueError("文件无效")
    # names 命中直接拼路径；未命中（旧会话没有映射，或升级前会话追加后只登记
    # 了新文件）一律回退按前缀扫描目录，行为与映射出现前一致
    names = _read_meta(session).get("names")
    name = names.get(file_id) if isinstance(names, dict) else None
    if name:
        candidate = session / name
        if candidate.exists():
            return candidate
    for entry in session.iterdir():
        if entry.name.startswith(file_id + "__"):
            return entry
    raise ValueError("文件不存在，可能已过期")


def file_label(path):
    """从暂存文件名还原原始文件名。"""
    return path.name.split("__", 1)[1] if "__" in path.name else path.name


def delete_file(session, file_id):
    """删除会话内的单个暂存文件并同步哈希映射（ADR-0047）。

    文件不存在或 file_id 非法抛 ValueError。删除视为会话活跃，推 mtime 续期。
    """
    path = file_path(session, file_id)
    try:
        path.unlink()
    except FileNotFoundError:
        raise ValueError("文件不存在，可能已过期") from None
    with _meta_lock(session):
        meta = _read_meta(session)
        hashes = meta.get("hashes")
        if isinstance(hashes, dict):
            hashes.pop(file_id, None)
        names = meta.get("names")
        if isinstance(names, dict):
            names.pop(file_id, None)
        if meta:
            _write_meta(session, meta)
    os.utime(session)


def cleanup(session_id):
    shutil.rmtree(_root() / session_id, ignore_errors=True)
