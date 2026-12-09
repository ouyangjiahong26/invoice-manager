"""批次删除：七道闸口、删除快照与独立留痕的唯一实现。"""

import contextlib
import glob
import json
import logging
import re
import shutil
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path

from django.conf import settings
from django.core import signing
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db.models.deletion import ProtectedError
from django.utils import timezone

from . import exporting
from .audit import attachment_entries, mark_attachments
from .models import Batch, BatchDeletion, Item

logger = logging.getLogger(__name__)

# 固定盐值用于删除确认令牌的哈希命名空间，不是凭据；S105 按变量名含 token 误报
TOKEN_SALT = "core.batch-deletion"  # noqa: S105
TOKEN_MAX_AGE = 300
SNAPSHOT_SUBDIR = "deleted-batches"


class BatchDeletionError(ValueError):
    """批次删除被拒绝，文案可直接展示给用户。"""


@dataclass(frozen=True)
class BatchSummary:
    items: list[Item]
    item_count: int
    amount_total: Decimal
    attachment_count: int
    attachment_names: list[str]
    stored_files: list[str]


@dataclass(frozen=True)
class Snapshot:
    relative: str
    absolute: Path
    missing: list[dict]
    manifest: dict


def user_label(user, max_length=150):
    """账号显示名，空账号返回空串。"""
    if user is None:
        return ""
    return (user.get_full_name() or user.username)[:max_length]


def load_items(batch):
    """按导出顺序读取批次全部条目，供确认页展示与统计。"""
    return list(
        Item.objects.filter(batch=batch)
        .select_related("category", "owner")
        .prefetch_related("attachments")
        .order_by(*exporting.item_order())
    )


def summarize(items):
    """条目数、金额合计、附件记录数与文件名清单。"""
    attachments = [attachment for item in items for attachment in item.attachments.all()]
    return BatchSummary(
        items=list(items),
        item_count=len(items),
        amount_total=sum((item.actual_amount for item in items), Decimal("0.00")),
        attachment_count=len(attachments),
        attachment_names=[attachment.display_name for attachment in attachments if attachment.file],
        stored_files=[attachment.file.name for attachment in attachments if attachment.file],
    )


def deletion_blocker(batch, items=None):
    """状态闸口：返回拒绝原因，可删返回 None。"""
    if batch.is_archived:
        return "批次已归档，不能删除"
    if batch.is_submitted:
        return "批次已上报，请先撤回上报再删除"
    if items is None:
        items = load_items(batch)
    if any(item.settlement_status != Item.SETTLEMENT_UNSETTLED for item in items):
        return "批次内已有结算记录，不能删除"
    return None


def issue_token(batch, summary):
    """确认页的一次性令牌，绑定批次与确认页展示的统计。"""
    payload = {
        "batch": batch.pk,
        "count": summary.item_count,
        "total": f"{summary.amount_total:.2f}",
        "attachments": summary.attachment_count,
    }
    return signing.dumps(payload, salt=TOKEN_SALT)


def _load_token(token, batch):
    if not token:
        raise BatchDeletionError("确认令牌缺失，请重新打开确认页")
    try:
        payload = signing.loads(token, salt=TOKEN_SALT, max_age=TOKEN_MAX_AGE)
    except signing.SignatureExpired:
        raise BatchDeletionError("确认已过期，请重新打开确认页") from None
    except signing.BadSignature:
        raise BatchDeletionError("确认令牌无效，请重新打开确认页") from None
    if not isinstance(payload, dict) or payload.get("batch") != batch.pk:
        raise BatchDeletionError("确认令牌与批次不匹配，请重新打开确认页")
    return payload


def _check_payload(payload, summary):
    if (
        payload.get("count") != summary.item_count
        or payload.get("total") != f"{summary.amount_total:.2f}"
        or payload.get("attachments") != summary.attachment_count
    ):
        raise BatchDeletionError("批次内容已变化，请重新打开确认页核对后再删除")


def _safe_dirname(name, batch):
    cleaned = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", str(name or "")).strip(" .")
    return (cleaned or f"batch-{batch.pk}")[:80]


def _remove_snapshot(path):
    """删除快照目录，父目录为空时一并删除，避免失败回滚留下空壳。"""
    shutil.rmtree(path, ignore_errors=True)
    # 快照根目录与 media 根之间可能还有其他内容，父目录非空时保留
    with contextlib.suppress(OSError):
        path.parent.rmdir()


def remove_snapshot(snapshot):
    """删除一份已写出的快照目录，供清理命令在一轮删除全部失败时回退。"""
    _remove_snapshot(snapshot.absolute)


def find_snapshot(batch):
    """按批次 pk 找既有快照，供清理命令重试复用，没有找到返回 None。

    重试时复用同一份快照：已删除文件的副本只存在于这份快照里，再建一份
    只会让快照越积越多。目录名含批次 pk，不会误拿同名批次或别的批次。
    """
    safe = _safe_dirname(batch.name, batch)
    snapshot_root = Path(settings.DELETED_BATCH_SNAPSHOT_ROOT)
    root = snapshot_root / SNAPSHOT_SUBDIR
    # 批次名里的 [] 会被 glob 当字符类解析，名字段先转义再拼模式
    matches = sorted(root.glob(f"{glob.escape(safe)}-{batch.pk}-*")) if root.exists() else []
    for path in reversed(matches):
        if (path / "manifest.json").exists():
            return Snapshot(
                relative=path.relative_to(snapshot_root).as_posix(),
                absolute=path,
                missing=[],
                manifest={},
            )
    return None


def snapshot_dir_preview(batch):
    return f"{SNAPSHOT_SUBDIR}/{_safe_dirname(batch.name, batch)}-{batch.pk}-<时间>"


def _manifest(batch, summary, actor, relative, missing):
    def item_row(seq, item):
        return {
            "seq": seq,
            "id": item.pk,
            "payer_name": item.payer_name,
            "title": item.title,
            "category": item.category.name,
            "actual_amount": f"{item.actual_amount:.2f}",
            "invoice_amount": "" if item.invoice_amount is None else f"{item.invoice_amount:.2f}",
            "status": item.status,
            "status_label": item.get_status_display(),
            "settlement_status": item.settlement_status,
            "settlement_label": item.get_settlement_status_display(),
            "created_at": item.created_at.isoformat(),
            "attachments": [
                {
                    "kind": attachment.kind,
                    "kind_label": attachment.get_kind_display(),
                    "file": attachment.file.name if attachment.file else "",
                    "display_name": attachment.display_name,
                    "amount": "" if attachment.amount is None else f"{attachment.amount:.2f}",
                    "note": attachment.note,
                    "invoice_no": attachment.invoice_no,
                    "order_no": attachment.order_no,
                    "merchant_no": attachment.merchant_no,
                }
                for attachment in item.attachments.all()
            ],
        }

    return {
        "batch": {
            "id": batch.pk,
            "name": batch.name,
            "group": batch.group.name,
            "created_by": user_label(batch.created_by),
            "created_at": batch.created_at.isoformat(),
            "submitted_at": batch.submitted_at.isoformat() if batch.submitted_at else "",
            "archived_at": batch.archived_at.isoformat() if batch.archived_at else "",
        },
        "deleted_at": timezone.localtime().isoformat(),
        "deleted_by": user_label(actor),
        "item_count": summary.item_count,
        "amount_total": f"{summary.amount_total:.2f}",
        "attachment_count": summary.attachment_count,
        "snapshot_dir": relative,
        "items": [item_row(seq, item) for seq, item in enumerate(summary.items, start=1)],
        "missing_files": missing,
    }


def build_snapshot(batch, summary, actor):
    """把批次全部条目与附件写到快照根下的 deleted-batches/，失败时清理半成品。

    快照根由 settings.DELETED_BATCH_SNAPSHOT_ROOT 配置，在 media 之外，
    避免归档清理删掉原件后快照又把同等体积写回 media（#180）。
    """
    stamp = timezone.localtime().strftime("%Y%m%d-%H%M%S-%f")
    # 目录名带批次 pk：清理命令重试时按 pk 精确复用快照，不会误拿同名批次
    relative = Path(SNAPSHOT_SUBDIR) / f"{_safe_dirname(batch.name, batch)}-{batch.pk}-{stamp}"
    root = Path(settings.DELETED_BATCH_SNAPSHOT_ROOT) / relative
    root.mkdir(parents=True, exist_ok=False)
    try:
        groups = exporting.group_by_category(summary.items)
        excel = exporting.build_excel(
            groups,
            sheet_name=exporting.sheet_title(batch.name, stamp),
            attachment_label="见快照",
        )
        zip_result = exporting.build_zip(groups)
        missing = [
            {
                "item_id": item.pk,
                "payer_name": item.payer_name,
                "title": item.title,
                "file": attachment.display_name,
                "stored": attachment.file.name,
            }
            for item, attachment in zip_result.missing
        ]
        manifest = _manifest(batch, summary, actor, relative.as_posix(), missing)
        (root / "汇总.xlsx").write_bytes(excel)
        (root / "票据.zip").write_bytes(zip_result.data)
        (root / "manifest.json").write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    except Exception:
        _remove_snapshot(root)
        raise
    return Snapshot(relative=relative.as_posix(), absolute=root, missing=missing, manifest=manifest)


def delete_batch(batch, *, actor, token, confirm_name, confirmed):
    """通过全部闸口后删除批次、条目与附件记录，保留原文件并写留痕。"""
    if not actor.is_superuser:
        raise PermissionDenied
    if str(confirm_name or "") != batch.name:
        raise BatchDeletionError("批次全名不一致，请按页面显示的完整名称输入")
    if not confirmed:
        raise BatchDeletionError("请勾选删除确认句")
    payload = _load_token(token, batch)
    with transaction.atomic():
        try:
            locked = Batch.objects.select_for_update().get(pk=batch.pk)
        except Batch.DoesNotExist:
            raise BatchDeletionError("批次已被删除，请刷新后重试") from None
        # 锁序恒为批次在前、条目在后；条目按主键排序加锁。
        # 不 select_related("owner")：owner 可空，LEFT JOIN 的可空侧带 FOR UPDATE
        # 在 PostgreSQL 直接报错（#171 暴露）；预览与 manifest 走 load_items 的独立查询
        items = list(
            Item.objects.select_for_update()
            .filter(batch=locked)
            .select_related("category")
            .prefetch_related("attachments")
            .order_by("id")
        )
        blocker = deletion_blocker(locked, items)
        if blocker:
            raise BatchDeletionError(blocker)
        summary = summarize(load_items(locked))
        _check_payload(payload, summary)
        try:
            snapshot = build_snapshot(locked, summary, actor)
        except Exception as exc:
            logger.exception("批次删除快照生成失败：batch=%s", locked.pk)
            raise BatchDeletionError("快照生成失败，未删除任何记录") from exc
        batch_name = locked.name
        group_name = locked.group.name
        created_by_name = user_label(locked.created_by)
        try:
            for item in items:
                mark_attachments(item, attachment_entries(item), [])
                item.delete()
            locked.delete()
            BatchDeletion.objects.create(
                batch_name=batch_name,
                group_name=group_name,
                created_by_name=created_by_name,
                item_count=summary.item_count,
                amount_total=summary.amount_total,
                attachment_count=summary.attachment_count,
                attachment_names=summary.attachment_names,
                missing_files=snapshot.missing,
                stored_files=summary.stored_files,
                snapshot_dir=snapshot.relative,
                actor=actor,
                actor_name=user_label(actor, 100),
            )
        except ProtectedError as exc:
            _remove_snapshot(snapshot.absolute)
            raise BatchDeletionError("批次内新增了条目，请重新打开确认页核对") from exc
        except Exception:
            _remove_snapshot(snapshot.absolute)
            raise
    return snapshot
