"""批次导出与删除快照共用的 Excel 汇总与附件 zip 构建。"""

import contextlib
import fcntl
import hashlib
import json
import os
import re
import tempfile
import time
import zipfile
from dataclasses import dataclass
from io import BytesIO
from itertools import groupby
from pathlib import Path

from django.conf import settings
from django.db.models import F
from django.utils import timezone
from openpyxl import Workbook
from openpyxl.styles import Font

from . import stamping
from .attachments import ADJUSTMENT_KINDS, KIND_LABELS
from .models import Attachment, Item
from .validation import IMAGE_SUFFIXES

AMOUNT_FORMAT = "0.00_ "


@dataclass(frozen=True)
class ZipResult:
    """zip 字节与磁盘缺失的附件。调用方负责记录缺失项。"""

    data: bytes
    missing: list[tuple[Item, Attachment]]


def item_order():
    """类别内先按付款人姓名排序，再按付款人账号、持久化顺序；看板与导出共用。"""
    return (
        "category__order",
        "category__id",
        "payer_name",
        F("owner_id").asc(nulls_last=True),
        "position",
        "id",
    )


def group_by_category(items):
    """把已按 item_order 排好的条目按类别归组，返回 [(category, items)]。"""
    return [
        (category, list(group))
        for category, group in groupby(items, key=lambda item: item.category)
    ]


def group_payments(item):
    """拆分组内的全部支付侧附件，供共享支付侧的条目导出与标注。"""
    if not item.split_group:
        return []
    return list(
        Attachment.objects.filter(
            item__split_group=item.split_group, kind__in=Attachment.PAYMENT_SIDE_KINDS
        ).order_by("id")
    )


def split_payments(item):
    """条目自己的支付侧附件；拆分组另一条目持有时取组内支付侧附件（共享）。"""
    payments = [a for a in item.attachments.all() if a.kind in Attachment.PAYMENT_SIDE_KINDS]
    if payments or not item.split_group:
        return payments
    return group_payments(item)


def adjustment_text(item):
    """Excel 调整列：逐条列出类型、金额与说明，与退款分开显示。"""
    parts = []
    for attachment in item.attachments.all():
        if attachment.kind not in ADJUSTMENT_KINDS:
            continue
        amount = "—" if attachment.amount is None else f"{attachment.amount:.2f}"
        text = f"{attachment.get_kind_display()} {amount}"
        if attachment.note:
            text += f"（{attachment.note}）"
        parts.append(text)
    return "；".join(parts)


def zip_name(value):
    """zip 条目名只允许普通文件名，替换路径分隔符与控制字符。"""
    cleaned = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", str(value))
    return cleaned.strip(" .") or "_"


def sheet_title(name, stamp):
    """sheet 标签：批次名去掉 openpyxl 禁用字符（\\ * ? : / [ ] 会抛 ValueError），
    按时间戳长度截断批次名，总长不超过标签上限 31 字符。"""
    name = name or "导出"
    cleaned = re.sub(r"[\\*?:/\[\]]", " ", name)
    available = max(31 - len(stamp) - 1, 1)
    return f"{cleaned[:available]}_{stamp}"[:31]


def _append_item_row(ws, seq, item, category, *, attachment_url, attachment_label):
    """写单个条目行，返回行号。用户文本强制文本单元格，防 = 开头被 Excel 当公式执行。"""
    ws.append(
        [
            seq,
            item.title,
            category.name,
            float(item.actual_amount),
            item.payer_name,
            attachment_label,
            attachment_label,
            adjustment_text(item),
        ]
    )
    row = ws.max_row
    amount_cell = ws.cell(row=row, column=4)
    amount_cell.number_format = AMOUNT_FORMAT
    for col in (2, 3, 5, 8):
        ws.cell(row=row, column=col).data_type = "s"
    if attachment_url is not None:
        payments = split_payments(item)
        if payments:
            url = attachment_url(payments[0])
            if url:
                ws.cell(row=row, column=6).hyperlink = url
        if item.first_invoice is not None:
            url = attachment_url(item.first_invoice)
            if url:
                ws.cell(row=row, column=7).hyperlink = url
    return row


def build_excel(groups, *, sheet_name, attachment_url=None, attachment_label="已整理"):
    """按 [(category, items)] 生成 Excel 汇总表字节。

    attachment_url 为空时不写附件超链接，删除快照用这个模式。
    """
    wb = Workbook()
    ws = wb.active
    ws.title = sheet_name
    header = ["序号", "明细", "类别", "实付款", "付款人", "支付记录", "票据", "调整"]
    ws.append(header)
    for cell in ws[1]:
        cell.font = Font(bold=True)

    seq = 0
    subtotal_rows = []
    for category, items in groups:
        start = None
        for item in items:
            seq += 1
            row = _append_item_row(
                ws,
                seq,
                item,
                category,
                attachment_url=attachment_url,
                attachment_label=attachment_label,
            )
            if start is None:
                start = row
        ws.append(["小记", None, None, f"=SUM(D{start}:D{ws.max_row})", None, None, None])
        subtotal_row = ws.max_row
        ws.cell(row=subtotal_row, column=4).number_format = AMOUNT_FORMAT
        subtotal_rows.append(subtotal_row)

    if subtotal_rows:
        ws.append(
            ["合计", None, None, "=" + "+".join(f"D{r}" for r in subtotal_rows), None, None, None]
        )
        ws.cell(row=ws.max_row, column=4).number_format = AMOUNT_FORMAT

    widths = {"A": 6, "B": 40, "C": 12, "D": 10, "E": 10, "F": 10, "G": 10, "H": 32}
    for column, width in widths.items():
        ws.column_dimensions[column].width = width

    buffer = BytesIO()
    wb.save(buffer)
    return buffer.getvalue()


def _zip_compress(extension):
    """按附件后缀选压缩：图片本身已压缩用 STORED，PDF 只做低级别 DEFLATED，
    其余默认压缩。盖过章的附件已成 PDF，由调用方传入 pdf 后缀。"""
    suffix = extension.lower().lstrip(".")
    if f".{suffix}" in IMAGE_SUFFIXES:
        return zipfile.ZIP_STORED, None
    if suffix == "pdf":
        return zipfile.ZIP_DEFLATED, 1
    return zipfile.ZIP_DEFLATED, None


def _iter_zip_entries(groups):
    """逐附件产出 zip 写入项与缺失项，供流式与内存两条构建路径共用。

    产出 ("file", (name, data, (compress_type, compresslevel))) 与
    ("missing", (item, attachment))。命名、盖章与既有导出一致。
    """
    seen = set()
    written = set()
    exported_ids = {item.pk for _, items in groups for item in items}
    seq = 0
    for category, items in groups:
        for item in items:
            seq += 1  # 与 Excel"序号"列一致（全局连续）
            counters = {}
            payments = split_payments(item)
            first_invoice = item.first_invoice
            # 各支付记录的平台单号逐行写在第一张发票附件首页（GLOSSARY.md 票据标注）
            order_lines = stamping.order_lines(payments) if first_invoice else []
            attachments = list(item.attachments.all())
            # 拆分组持有支付记录的条目被排除导出时，支付附件挂到仍在导出的条目上
            attachments += [
                payment
                for payment in group_payments(item)
                if payment.item_id != item.pk and payment.item_id not in exported_ids
            ]
            for attachment in attachments:
                if attachment.pk in written:
                    continue
                written.add(attachment.pk)
                if not attachment.file:
                    # 调整记录没有文件，只在 Excel 调整列展示
                    continue
                if not attachment.file.storage.exists(attachment.file.name):
                    yield "missing", (item, attachment)
                    continue
                kind_label = KIND_LABELS[attachment.kind]
                counters[kind_label] = counters.get(kind_label, 0) + 1
                # FieldFile.read 在同一实例上是续读，重复构建（缓存失效后）
                # 会读到空数据，先重开文件再读，多次消费同一 groups 才一致
                with attachment.file.open("rb") as stored:
                    data = stored.read()
                extension = attachment.file.name.rsplit(".", 1)[-1]
                lines = order_lines if first_invoice and attachment.pk == first_invoice.pk else []
                stamped = stamping.stamped_pdf(
                    data,
                    attachment.file.name,
                    f"{seq:02d}",
                    lines,
                    item.payer_name,
                )
                if stamped is not None:
                    data, extension = stamped, "pdf"
                category_name = zip_name(category.name)
                payer_name = zip_name(item.payer_name)
                name = (
                    f"{category_name}_{seq:02d}_{payer_name}"
                    f"_{kind_label}_{counters[kind_label]}.{extension}"
                )
                if name in seen:
                    name = (
                        f"{category_name}_{seq:02d}_{payer_name}"
                        f"_{kind_label}_{counters[kind_label]}_{item.pk}.{extension}"
                    )
                seen.add(name)
                yield "file", (name, data, _zip_compress(extension))


def build_zip(groups):
    """按 [(category, items)] 生成附件 zip 字节，返回缺失文件的附件清单。

    删除快照用；导出视图走 build_zip_to_cache 的临时文件流式路径。
    """
    buffer = BytesIO()
    missing = []
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as zf:
        for kind, payload in _iter_zip_entries(groups):
            if kind == "missing":
                missing.append(payload)
                continue
            name, data, (compress_type, compresslevel) = payload
            zf.writestr(name, data, compress_type=compress_type, compresslevel=compresslevel)
    return ZipResult(buffer.getvalue(), missing)


EXPORT_CACHE_DIR = "exports"
STALE_PART_SECONDS = 3600


class ExportBusy(Exception):
    """同一批次已有导出在生成，调用方返回 429。"""


def _export_cache_root():
    return Path(settings.MEDIA_ROOT) / EXPORT_CACHE_DIR


def export_cache_key(batch, groups):
    """冻结批次导出缓存键：影响 zip 内容的输入变化都使键失效。

    条目 updated_at（结算与内容变化）、条目数与附件数、调序位置（调序为并
    发隔离只写 position，不写 updated_at）、类别名与分组顺序（zip 内文件名
    取类别名）、拆分组对侧条目的版本（group_payments 会取它们的支付附件，
    那些条目不在导出列表里）与程序版本（升级改盖章或命名规则后旧缓存不命
    中）。这些输入拼成指纹做 sha256 截断：键直接用作文件名，条目一多原始
    拼接会超过文件名长度上限。可读段只留批次与内容版本戳。
    """
    items = [item for _category, group_items in groups for item in group_items]
    versions = [item.updated_at for item in items]
    split_keys = {item.split_group for item in items if item.split_group}
    if split_keys:
        versions.extend(
            Item.objects.filter(split_group__in=split_keys).values_list("updated_at", flat=True)
        )
    latest = max(versions, default=timezone.now())
    attachments = sum(len(item.attachments.all()) for item in items)
    fingerprint_input = "|".join(
        [
            *(f"{item.pk}:{item.position}" for item in items),
            *(f"{category.pk}:{zip_name(category.name)}" for category, _group_items in groups),
            settings.APP_VERSION,
            str(len(items)),
            str(attachments),
        ]
    )
    fingerprint = hashlib.sha256(fingerprint_input.encode("utf-8")).hexdigest()[:16]
    stamp = timezone.localtime(latest).strftime("%Y%m%d%H%M%S%f")
    return f"batch{batch.pk}-{stamp}-{fingerprint}"


def cached_zip_path(key):
    return _export_cache_root() / f"{key}.zip"


def find_cached_zip(key):
    """返回缓存 zip 的路径，未命中返回 None。"""
    path = cached_zip_path(key)
    return path if path.exists() else None


def read_missing_note(key):
    """读缓存侧记的缺失附件清单，返回 [(item_id, attachment_id)]。"""
    note = _export_cache_root() / f"{key}.missing.json"
    with contextlib.suppress(OSError, ValueError):
        data = json.loads(note.read_text(encoding="utf-8"))
        return [(row["item"], row["attachment"]) for row in data.get("missing", [])]
    return []


def _write_missing_note(key, missing):
    if not missing:
        return
    rows = [{"item": item.pk, "attachment": att.pk} for item, att in missing]
    note = _export_cache_root() / f"{key}.missing.json"
    note.write_text(json.dumps({"missing": rows}, ensure_ascii=False), encoding="utf-8")


def prune_export_cache(limit=None):
    """缓存总量超过上限时按最旧优先清理；只动 exports/ 内的缓存文件。"""
    limit = settings.EXPORT_CACHE_MAX_BYTES if limit is None else limit
    root = _export_cache_root()
    if not root.exists():
        return
    files = [p for p in root.iterdir() if p.is_file() and p.suffix in (".zip", ".json")]
    total = sum(p.stat().st_size for p in files)
    for path in sorted(files, key=lambda p: p.stat().st_mtime):
        if total <= limit:
            break
        total -= path.stat().st_size
        with contextlib.suppress(OSError):
            path.unlink()


def build_zip_to_cache(key, groups):
    """构建导出 zip 写入缓存，返回 (missing, path)。

    先写同目录临时文件再原子改名，写完前对并发请求不可见；zipfile 直接
    落盘，构建过程中内存只保留单个附件。缺失清单写入 .missing.json，缓存
    命中时视图据此补发与现有一致的警告。
    """
    root = _export_cache_root()
    root.mkdir(parents=True, exist_ok=True)
    prune_export_cache()
    now = time.time()
    for part in root.glob("*.part"):  # 清掉崩溃残留的半成品
        with contextlib.suppress(OSError):
            if part.stat().st_mtime < now - STALE_PART_SECONDS:
                part.unlink()
    final = cached_zip_path(key)
    fd, tmp = tempfile.mkstemp(dir=root, suffix=".part")
    os.close(fd)
    missing = []
    try:
        with zipfile.ZipFile(tmp, "w") as zf:
            for kind, payload in _iter_zip_entries(groups):
                if kind == "missing":
                    missing.append(payload)
                    continue
                name, data, (compress_type, compresslevel) = payload
                zf.writestr(name, data, compress_type=compress_type, compresslevel=compresslevel)
        _write_missing_note(key, missing)
        os.replace(tmp, final)
    except Exception:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise
    return missing, final


@contextlib.contextmanager
def export_lock(batch):
    """批次导出单飞：非阻塞 flock，占用中抛 ExportBusy。

    锁随进程句柄关闭自动释放，进程崩溃不残留；锁文件不是缓存内容，
    不参与 prune。
    """
    root = _export_cache_root()
    root.mkdir(parents=True, exist_ok=True)
    fd = os.open(root / f"batch{batch.pk}.lock", os.O_RDWR | os.O_CREAT)
    try:
        try:
            # 只有 EWOULDBLOCK 代表锁被占用；文件系统不支持 flock 或句柄
            # 错误照常抛出，不能全部伪装成“正在生成”的 429
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ExportBusy("同一批次的导出包正在生成，请稍后再下载。") from None
        yield
    finally:
        os.close(fd)
