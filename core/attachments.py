"""附件构造与解析的共享工具：视图与 AI 导入命令共用。"""

import contextlib
import json
from decimal import Decimal, InvalidOperation

from .models import Attachment, Category

KIND_LABELS = dict(Attachment.KIND_CHOICES)
ADJUSTMENT_KINDS = Attachment.ADJUSTMENT_KINDS
FILE_KINDS = tuple(kind for kind in KIND_LABELS if kind not in ADJUSTMENT_KINDS)
AMOUNT_KINDS_ACTUAL = (*Attachment.PAYMENT_SIDE_KINDS, Attachment.KIND_REFUND)


def transfer_amount_error(kind):
    """转账凭证缺金额的提示文案。"""
    return f"{KIND_LABELS[kind]}缺少金额"


def missing_transfer_amount_errors(entries):
    """一组附件（对象或字典，含 kind 与 amount）里缺少金额的转账凭证提示，按类型各一条。"""

    def value_of(entry, name):
        return entry.get(name) if isinstance(entry, dict) else getattr(entry, name, None)

    return [
        transfer_amount_error(kind)
        for kind in Attachment.TRANSFER_KINDS
        if any(
            value_of(entry, "kind") == kind and value_of(entry, "amount") is None
            for entry in entries
        )
    ]


def human_size(num_bytes):
    """字节数格式化成人类可读单位，存储报告与清理命令共用。"""
    value = float(num_bytes)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            return f"{value:.1f} {unit}"
        value /= 1024


@contextlib.contextmanager
def cleanup_files_on_error(attachments):
    """异常时删除 attachments 里已写入的文件，再原样抛出，回滚不留孤儿（#170）。

    与 transaction.atomic() 叠加使用，包住执行 attachment.save() 的写盘段。
    文件随模型保存落盘，事务不覆盖存储；异常路径把本次已写入的文件清掉，
    与数据库回滚保持一致。未保存的实例没有已存储文件，删除是空操作。
    """
    try:
        yield
    except Exception:
        for attachment in attachments:
            if attachment.file:
                attachment.file.delete(save=False)
        raise


def adjustment_totals(attachments):
    """调整记录的优惠合计与扣款合计。未填金额按 0 计。"""
    discount = Decimal("0.00")
    deduction = Decimal("0.00")
    for attachment in attachments:
        if attachment.kind not in ADJUSTMENT_KINDS or attachment.amount is None:
            continue
        if attachment.kind == Attachment.KIND_DISCOUNT:
            discount += attachment.amount
        else:
            deduction += attachment.amount
    return discount, deduction


def adjustment_signed(attachment):
    """单条调整对发票净额的符号：优惠为负，扣款为正。"""
    if attachment.kind not in ADJUSTMENT_KINDS or attachment.amount is None:
        return Decimal("0.00")
    if attachment.kind == Attachment.KIND_DISCOUNT:
        return -attachment.amount
    return attachment.amount


def invoice_net(invoice_amount, discount, deduction):
    """发票净额 = 发票合计 − 优惠合计 + 扣款合计。发票合计为空时返回 None。"""
    if invoice_amount is None:
        return None
    return invoice_amount - discount + deduction


def category_help_text():
    """类别下拉的参考说明：类别名加说明拼一行，多类用分号连接（表单与批量页共用）。"""
    notes = [
        f"{category.name}：{category.description}"
        for category in Category.objects.all()
        if category.description
    ]
    return "；".join(notes)


def attachment_groups(item, attachments=None):
    """编辑侧边栏与看板条目详情共用：按 kind 汇总已保存的文件类附件。调整记录另有区块。

    attachments 可传入已取出的附件列表，避免同一请求重复查询。
    """
    groups = {kind: [] for kind in FILE_KINDS}
    for attachment in item.attachments.all() if attachments is None else attachments:
        if attachment.kind in groups:
            groups[attachment.kind].append(attachment)
    return groups


def amount_totals(attachments):
    """按附件类型汇总金额，返回 (发票合计, 实付净额)。

    未填金额的附件按 0 计。条目金额回填统一走这一口径。
    """
    invoice = Decimal("0.00")
    paid = Decimal("0.00")
    refunded = Decimal("0.00")
    for attachment in attachments:
        if attachment.amount is None:
            continue
        if attachment.kind == Attachment.KIND_INVOICE:
            invoice += attachment.amount
        elif attachment.kind in Attachment.PAYMENT_SIDE_KINDS:
            paid += attachment.amount
        elif attachment.kind == Attachment.KIND_REFUND:
            refunded += attachment.amount
    return invoice, paid - refunded


def build_attachment(kind, upload, fields):
    """按字段 dict 构造未保存的 Attachment。金额非法抛 ValueError。

    fields 取值兼容字符串（单条表单 POST）与 JSON 值（批量 plan）。实物图只存内容
    摘要，忽略金额与单号字段。调整记录不走文件上传，由侧边栏单独录入。
    """
    if kind in Attachment.ADJUSTMENT_KINDS:
        raise ValueError("调整记录请在条目侧边栏添加")
    attachment = Attachment(kind=kind, file=upload)

    def text(name, limit):
        raw = fields.get(name)
        return ("" if raw is None else str(raw).strip())[:limit]

    if kind == Attachment.KIND_ITEM:
        attachment.ocr_data = ocr_with_summary(
            ocr_value(fields.get("ocr")), fields.get("items_summary")
        )
        return attachment
    raw_amount = fields.get("amount")
    if raw_amount not in (None, ""):
        try:
            attachment.amount = Decimal(str(raw_amount).strip())
        except InvalidOperation:
            raise ValueError("金额格式不正确") from None
        if not attachment.amount.is_finite():
            raise ValueError("金额格式不正确")
        if attachment.amount < 0:
            raise ValueError("金额不能为负")
    if kind in Attachment.TRANSFER_KINDS and attachment.amount is None:
        raise ValueError(transfer_amount_error(kind))
    if kind in Attachment.TRANSFER_KINDS:
        # 转账凭证按付款凭证参与金额，但没有平台单号、商户单号与发票号码
        attachment.order_no = ""
        attachment.merchant_no = ""
        attachment.invoice_no = ""
    else:
        attachment.order_no = text("order_no", 64)
        attachment.merchant_no = text("merchant_no", 64)
        attachment.invoice_no = text("invoice_no", 50)
    attachment.ocr_data = ocr_value(fields.get("ocr"))
    return attachment


def ocr_with_summary(ocr, raw):
    """把内容摘要写进识别结果。空摘要保持原识别结果不变。"""
    summary = "" if raw is None else str(raw).strip()[:200]
    if not summary:
        return ocr
    data = dict(ocr or {})
    data["items_summary"] = summary
    return data


def ocr_value(raw):
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
        except ValueError:
            return None
        return parsed if isinstance(parsed, dict) else None
    return None


def decimal_or_none(raw):
    """宽松解析金额：非法或非有限值（NaN、Infinity 等）一律返回 None，等同缺金额。"""
    if raw is None or raw == "":
        return None
    try:
        value = Decimal(str(raw).strip())
    except InvalidOperation:
        return None
    return value if value.is_finite() else None


def plan_decimal(raw, label):
    """解析分组计划金额并按 DecimalField(max_digits=10, decimal_places=2) 限位。

    None/空串返回 None（可选金额用），负数与非法值抛 ValueError，文案直接拼进 400 响应。
    """
    if raw is None or raw == "":
        return None
    try:
        value = Decimal(str(raw).strip())
    except InvalidOperation:
        raise ValueError(f"{label}格式不正确") from None
    if not value.is_finite():
        raise ValueError(f"{label}格式不正确")
    if value < 0:
        raise ValueError(f"{label}不能为负")
    if value >= Decimal("100000000") or value.quantize(Decimal("0.01")) != value:
        raise ValueError(f"{label}最多两位小数、需小于一亿")
    return value
