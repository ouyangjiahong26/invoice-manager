"""条目操作留痕：快照常量、操作人捕获中间件、Item 信号处理器。

留痕语义单点：任何 Item 保存/删除路径（视图、admin 表单、admin list_editable、
shell）经信号统一落 AuditLog。操作人经 contextvar 从请求中间件传入。

附件不在 Item 表内，项目值先于附件保存，因此视图在改动附件前后调用
`mark_attachments(item, after, before)` 注入快照，diff 仍由信号统一计算。
"""

import contextvars

from .models import AuditLog, Item

SNAPSHOT_FIELDS = [
    "title",
    "category",
    "actual_amount",
    "invoice_amount",
    "attachments",
    "status",
    "payer_name",
    "owner",
    "uploaded_by",
    "settlement_status",
    "paid_on",
    "settlement_reason",
    "shared_payment_group",
]
FIELD_LABELS = {
    "title": "明细",
    "category": "类别",
    "actual_amount": "实付款",
    "invoice_amount": "发票金额",
    "attachments": "附件",
    "status": "状态",
    "payer_name": "付款人",
    "owner": "付款人账号",
    "uploaded_by": "上传者",
    "settlement_status": "结算状态",
    "paid_on": "到账日期",
    "settlement_reason": "结算原因",
    "shared_payment_group": "合付组",
}
ATTACHMENT_LABELS = {
    "kind": "类型",
    "amount": "金额",
    "note": "说明",
    "invoice": "关联发票",
    "order_no": "平台单号",
    "merchant_no": "商户单号",
    "invoice_no": "发票号码",
    "file": "文件",
    "items_summary": "内容摘要",
}
ATTACHMENT_FIELDS = tuple(ATTACHMENT_LABELS)

_actor_var = contextvars.ContextVar("audit_actor", default=None)


def current_actor():
    """当前请求的已登录用户。非请求路径（shell/级联）返回 None。"""
    return _actor_var.get()


class ActorMiddleware:
    """同步标准中间件：把 request.user 暂存到 contextvar，供信号读取。"""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        user = getattr(request, "user", None)
        token = _actor_var.set(user if user is not None and user.is_authenticated else None)
        try:
            return self.get_response(request)
        finally:
            _actor_var.reset(token)


def attachment_entry(attachment):
    """单个附件的快照条目。允许未保存实例（file 取上传文件名）。"""
    ocr = attachment.ocr_data if isinstance(attachment.ocr_data, dict) else {}
    return {
        "pk": attachment.pk,
        "kind": attachment.kind,
        "kind_label": attachment.get_kind_display(),
        "amount": "" if attachment.amount is None else str(attachment.amount),
        "note": attachment.note or "",
        "invoice": "" if attachment.invoice_id is None else str(attachment.invoice_id),
        "order_no": attachment.order_no or "",
        "merchant_no": attachment.merchant_no or "",
        "invoice_no": attachment.invoice_no or "",
        "file": attachment.file.name or "",
        "items_summary": ocr.get("items_summary") or "",
    }


def attachment_entries(item):
    """条目当前附件的快照列表（查库）。"""
    return [attachment_entry(a) for a in item.attachments.all()]


def mark_attachments(item, after, before):
    """视图在附件改动前后注入快照，供下一次 Item.save() 的信号计算 diff。"""
    item._audit_attachments = after
    item._audit_attachments_before = before


def mark_comment(item, comment):
    """视图在保存前注入审核意见，供下一次 Item.save() 的留痕携带。"""
    item._audit_comment = comment


def mark_shared_payment(item, text):
    """视图在保存前注入合付组的留痕文案，避免逐条保存时从库中读到半成品状态。"""
    item._audit_shared_payment_text = text


def format_attachments(value):
    """把附件快照渲染成一行文本。value 为列表（终值）或字符串（由旧值改为新值的 diff）。"""
    if isinstance(value, str):
        return value
    if not value:
        return "无"
    return "；".join(_format_entry(entry) for entry in value)


def _format_entry(entry):
    amount = f" {entry['amount']} 元" if entry["amount"] else ""
    if not entry.get("file"):
        note = entry.get("note") or ""
        return f"{entry['kind_label']}{amount}" + (f" {note}" if note else "")
    return f"{entry['kind_label']} {entry['file'].rsplit('/', 1)[-1]}{amount}"


def _attachment_diff(old_entries, new_entries):
    """“新增/删除/修改”逐条列出。无变化返回空串。"""
    old_by_pk = {entry["pk"]: entry for entry in old_entries if entry.get("pk")}
    saved_new = {entry["pk"]: entry for entry in new_entries if entry.get("pk")}
    unsaved_new = [entry for entry in new_entries if not entry.get("pk")]
    parts = [f"新增 {_format_entry(entry)}" for entry in unsaved_new]
    parts += [
        f"新增 {_format_entry(entry)}" for pk, entry in saved_new.items() if pk not in old_by_pk
    ]
    parts += [
        f"删除 {_format_entry(entry)}" for pk, entry in old_by_pk.items() if pk not in saved_new
    ]
    for pk, entry in saved_new.items():
        old_entry = old_by_pk.get(pk)
        if old_entry is None:
            continue
        changed = [
            f"{ATTACHMENT_LABELS[field]} 由 {old_entry[field] or '空'} 改为 {entry[field] or '空'}"
            for field in ATTACHMENT_FIELDS
            if old_entry[field] != entry[field]
        ]
        if changed:
            parts.append(f"修改 {_format_entry(entry)}：" + "、".join(changed))
    return "；".join(parts)


def _snapshot(item):
    """逐跟踪字段取值。attachments 取自注入值或库中附件。"""
    data = {}
    for field in SNAPSHOT_FIELDS:
        if field == "attachments":
            injected = getattr(item, "_audit_attachments", None)
            data[field] = attachment_entries(item) if injected is None else injected
            continue
        value = getattr(item, field)
        if field == "category":
            value = value.name
        if field in ("owner", "uploaded_by"):
            value = "" if value is None else value.get_full_name() or value.username
        if field == "shared_payment_group":
            injected_text = getattr(item, "_audit_shared_payment_text", None)
            value = (
                injected_text if injected_text is not None else _shared_payment_text(item, value)
            )
        data[field] = "" if value is None else str(value)
    return data


def _shared_payment_text(item, group):
    """合付组的留痕文案：列出同组其他条目，不把内部标识写给读者。"""
    if not group:
        return ""
    others = (
        Item.objects.filter(shared_payment_group=group)
        .exclude(pk=item.pk)
        .order_by("pk")
        .values_list("pk", flat=True)
    )
    pks = list(others)
    if not pks:
        return ""
    return "与条目 " + "、".join(f"#{pk}" for pk in pks) + " 共用一笔支付"


def _log(item_pk, action, snapshot, item=None, comment=""):
    actor = current_actor()
    AuditLog.objects.create(
        item=item,
        item_pk=item_pk,
        action=action,
        actor=actor,
        actor_name=(actor.get_full_name() or actor.username) if actor else "",
        snapshot=snapshot,
        comment=comment,
    )


def _pre_save_item(sender, instance, **kwargs):
    old = None
    if instance.pk is not None:
        old = (
            Item.objects.select_related("category", "owner", "uploaded_by")
            .filter(pk=instance.pk)
            .first()
        )
    if old is None:
        instance._audit_old = None
        return
    snapshot = _snapshot(old)
    before = getattr(instance, "_audit_attachments_before", None)
    if before is not None:
        snapshot["attachments"] = before
    instance._audit_old = snapshot


def _post_save_item(sender, instance, created, **kwargs):
    current = _snapshot(instance)
    comment = getattr(instance, "_audit_comment", "")
    instance.__dict__.pop("_audit_comment", None)
    instance.__dict__.pop("_audit_shared_payment_text", None)
    if created:
        _log(instance.pk, AuditLog.ACTION_CREATE, current, item=instance, comment=comment)
        return
    old = getattr(instance, "_audit_old", None)
    if old is None:
        return
    diff = {}
    update_fields = kwargs.get("update_fields")
    for field in SNAPSHOT_FIELDS:
        if field == "attachments":
            text = _attachment_diff(old[field], current[field])
            if text:
                diff[field] = text
        elif update_fields is not None and field not in update_fields:
            # 按字段写回时，内存里未写入的字段可能与库中最新值不同，不参与比对
            continue
        elif old[field] != current[field]:
            diff[field] = [old[field], current[field]]
    if diff:
        _log(instance.pk, AuditLog.ACTION_UPDATE, diff, item=instance, comment=comment)


def _post_delete_item(sender, instance, **kwargs):
    # item 行已在库中删除，item_id 必须为 NULL，留痕仅按 item_pk 检索。
    _log(instance.pk, AuditLog.ACTION_DELETE, _snapshot(instance))
