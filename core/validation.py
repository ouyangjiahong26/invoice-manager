"""报销条目自动校验：返回警告字符串列表，只警告不阻断提交。

后端保存后以 messages 形式展示。金额与单号口径一律以附件为准。
"""

import contextlib
import re
from datetime import date
from decimal import Decimal

from PIL import Image, ImageStat

from django.conf import settings
from django.db.models import Q
from django.db.models.functions import Trim

from .access import can_view_item, item_content_locked
from .attachments import adjustment_totals, invoice_net
from .models import Attachment, Item

# 截图 RGB 均值低于该阈值视为疑似深色模式
DARK_MEAN_THRESHOLD = 80
# 平台单号：支付宝订单号（20 开头，28 位，银联等银行渠道可到 32 位）/ 微信交易单号
# （4 开头，28 位）/ 京东订单编号（3 开头，12 或 16 位）
ALIPAY_ORDER_NO_RE = re.compile(r"^20\d{26,30}\Z")
WECHAT_ORDER_NO_RE = re.compile(r"^4\d{27}\Z")
JD_ORDER_NO_RE = re.compile(r"^3\d{11}(?:\d{4})?\Z")
PLATFORM_ORDER_NO_RE = re.compile(
    "|".join(r.pattern for r in (ALIPAY_ORDER_NO_RE, WECHAT_ORDER_NO_RE, JD_ORDER_NO_RE))
)
IMAGE_SUFFIXES = (".jpg", ".jpeg", ".png")
AMOUNT_TOLERANCE = Decimal("0.005")
MISSING_PAYMENT_SIDE = "缺少支付记录或对公转账凭证"

# 明细文案标准：不超过 40 字，多条目用顿号连接，最多时概括为“等 N 件”，
# 去掉发票 OCR 带的 *品类* 前缀。AI 建议与导入兜底共用这一套清理。
TITLE_MAX_LENGTH = 40
TITLE_SEPARATORS_RE = re.compile(r"[、；;，,＋+|｜]+")
STAR_CATEGORY_RE = re.compile(r"\*[^*]{1,20}\*")
# 交通明细“出发地到目的地 日期”是一段，日期前的逗号、分号不是条目分隔符
DATE_SEPARATOR_RE = re.compile(r"\s*[、；;，,＋+|｜]\s*(?=\d{4}-\d{1,2}-\d{1,2})")
# 模型漂移时日期可能写成斜杠或点分，先统一为 YYYY-MM-DD，避免被 _split_slash 拆成三段
TITLE_DATE_RE = re.compile(r"(\d{4})\s*[./-]\s*(\d{1,2})\s*[./-]\s*(\d{1,2})")
# “50G/月”这类规格里的斜杠不是条目分隔符
SLASH_UNITS = set("月天日年件个张本次人台套")

# 跨条目判重的单号口径：与 pairing._duplicate_keys 的单号部分一致，单号只在同类型
# 附件之间比对（支付记录与平台订单截图同号是配对证据，不算重复），空值不参与。
DUPLICATE_NUMBER_FIELDS = {
    Attachment.KIND_INVOICE: ("invoice_no",),
    Attachment.KIND_PAYMENT: ("order_no", "merchant_no"),
    Attachment.KIND_ORDER: ("order_no", "merchant_no"),
}
NUMBER_FIELD_LABELS = {
    "order_no": "平台单号",
    "merchant_no": "商户单号",
    "invoice_no": "发票号码",
}
KIND_LABELS = dict(Attachment.KIND_CHOICES)
STATUS_LABELS = dict(Item.STATUS_CHOICES)


def check_item(item, duplicate_hits=None):
    """检查条目，返回警告列表。

    duplicate_hits 传入整批判重结果中本条目的命中，批量提交与批量审核
    整批只算一次判重；缺省时按单条计算，警告口径一致（#172）。
    """
    net_total = _COMPUTED
    net_actual = _COMPUTED
    net_invoice = _COMPUTED
    net_payments = _COMPUTED
    if item.split_group:
        # 拆分组共享一笔支付：净额与实付款按组汇总，发票金额仍按条目自身核对
        group_net, group_actual, group_invoice_net, group_payments = split_group_totals(item)
        if group_net is not None:
            net_total = group_net
            net_actual = group_actual
        if group_invoice_net is not None:
            net_invoice = group_invoice_net
        net_payments = group_payments
    elif item.shared_payment_group:
        # 合付组按组合计核对：同一笔支付的多份截图只计一次金额
        group_net, group_actual, group_invoice_net, group_payments = shared_payment_group_totals(
            item
        )
        if group_net is not None:
            net_total = group_net
            net_actual = group_actual
        if group_invoice_net is not None:
            net_invoice = group_invoice_net
        net_payments = group_payments
    warnings = check_values(
        list(item.attachments.all()),
        item.actual_amount,
        item.invoice_amount,
        net_total=net_total,
        net_actual=net_actual,
        net_invoice=net_invoice,
        net_payments=net_payments,
    )
    if missing_payment_side(item):
        warnings.insert(0, MISSING_PAYMENT_SIDE)
    if not item_content_locked(item):
        # 上报后明细冻结，改写提示在此不再出现；财务退回解锁后重新提示
        warnings.extend(title_warnings(item.title))
    hits = duplicate_number_hits(item) if duplicate_hits is None else duplicate_hits
    if hits:
        # 警告受众是上传者本人，可能无权看到对方条目（跨组或组开启只看自己批次时），
        # 只提示命中的附件类型与单号（本就是上传者自己的数据），不透露对方条目信息
        matched = sorted({(hit["kind"], hit["field"], hit["value"]) for hit in hits})
        warnings.append(
            "单号与系统内其他条目重复，请核对是否重复报销："
            + "；".join(f"{_hit_subject(kind, field)} {value}" for kind, field, value in matched)
        )
    return warnings


def split_group_totals(item):
    """拆分组的支付净额、实付款合计、发票净额与支付合计。组内无支付侧附件时对应值为 None。"""
    siblings = Item.objects.filter(split_group=item.split_group).prefetch_related("attachments")
    return group_totals(siblings)


def shared_payment_group_totals(item):
    """合付组的支付净额、实付款合计、发票净额与支付合计。

    组内条目各存一份同一笔支付的凭证时，金额按单号去重只计一次（ADR-0056）。
    """
    members = Item.objects.filter(shared_payment_group=item.shared_payment_group).prefetch_related(
        "attachments"
    )
    return group_totals(members, dedupe_payments=True)


def group_totals(items, *, dedupe_payments=False):
    """一组条目的支付净额、实付款合计、发票净额与支付合计。组内无支付侧附件时对应值为 None。

    dedupe_payments 为真时按单号认定同一笔支付：多个条目各挂一份同一笔支付的截图，
    金额只计一次。没有单号的付款凭证按各自的附件记录计算。
    """
    net = None
    total = Decimal("0.00")
    invoice_net_total = None
    payments_total = None
    seen_payment_numbers = set()
    for sibling in items:
        total += sibling.actual_amount
        attachments = list(sibling.attachments.all())
        discount, deduction = adjustment_totals(attachments)
        invoice_side = sibling.invoice_amount
        if invoice_side is None:
            invoice_side = sum_amounts(
                [a for a in attachments if a.kind == Attachment.KIND_INVOICE]
            )
        if invoice_side is not None:
            invoice_net_total = (invoice_net_total or Decimal("0")) + (
                invoice_side - discount + deduction
            )
        for attachment in attachments:
            if attachment.kind not in (*Attachment.PAYMENT_SIDE_KINDS, Attachment.KIND_REFUND):
                continue
            if attachment.amount is None:
                continue
            signed = attachment.amount
            if attachment.kind in Attachment.PAYMENT_SIDE_KINDS:
                numbers = payment_numbers(attachment)
                if dedupe_payments and numbers and numbers & seen_payment_numbers:
                    # 同一笔支付被组内另一条目也挂了一份，金额不重复计
                    continue
                seen_payment_numbers |= numbers
                payments_total = (payments_total or Decimal("0")) + attachment.amount
            else:
                signed = -signed
            net = (net or Decimal("0")) + signed
    return net, total, invoice_net_total, payments_total


def payment_numbers(attachment):
    """付款凭证用于认定同一笔支付的单号集合：{(字段, 单号)}。"""
    numbers = set()
    for field in ("order_no", "merchant_no"):
        value = (getattr(attachment, field, "") or "").strip()
        if value:
            numbers.add((field, value))
    return numbers


def payment_side_present(item, *, exclude_pk=None, extra=()):
    """条目或拆分组是否还有支付侧附件。

    exclude_pk 排除即将删除或改类型的附件，extra 为尚未落库的新附件。
    """
    if any(attachment.kind in Attachment.PAYMENT_SIDE_KINDS for attachment in extra):
        return True
    if item.split_group:
        attachments = Attachment.objects.filter(
            item__split_group=item.split_group, kind__in=Attachment.PAYMENT_SIDE_KINDS
        )
        if exclude_pk is not None:
            attachments = attachments.exclude(pk=exclude_pk)
        return attachments.exists()
    return any(
        attachment.kind in Attachment.PAYMENT_SIDE_KINDS
        for attachment in item.attachments.all()
        if attachment.pk != exclude_pk
    )


def missing_payment_side(item):
    """条目或所属拆分组是否没有任何支付侧附件（支付记录或对公转账凭证）。"""
    return not payment_side_present(item)


def title_warnings(title):
    """明细文案质量警告（不阻断保存）：超长与发票品类前缀。"""
    warnings = []
    title = (title or "").strip()
    if len(title) > TITLE_MAX_LENGTH:
        warnings.append(
            f"明细超过 {TITLE_MAX_LENGTH} 字，建议分条用顿号连接，条数多时概括为“等 N 件”"
        )
    if STAR_CATEGORY_RE.search(title):
        warnings.append("明细含发票品类标记（如 *日用杂品*），请只保留商品名")
    return warnings


def _normalize_title_date(match):
    """把标题里的日期统一为 YYYY-MM-DD，非法日期保持原样。"""
    try:
        value = date(int(match.group(1)), int(match.group(2)), int(match.group(3)))
    except ValueError:
        return match.group(0)
    return value.isoformat()


def normalize_item_title(text):
    """按明细文案标准清理：去星号品类前缀、条目间统一顿号、超长按整段收拢。

    超长时保留前若干整段并追加“等 N 件”，N 为条目总数。首段单独就放不下时
    按字符截断首段并保留“等 N 件”。只有一段时直接按字符截断。空输入返回空串，
    由调用方决定兜底文案。
    """
    segments = []
    cleaned = STAR_CATEGORY_RE.sub("", text or "")
    cleaned = TITLE_DATE_RE.sub(_normalize_title_date, cleaned)
    cleaned = DATE_SEPARATOR_RE.sub(" ", cleaned)
    for part in TITLE_SEPARATORS_RE.split(cleaned):
        segments.extend(_split_slash(part.strip()))
    segments = [segment for segment in segments if segment]
    if not segments:
        return ""
    joined = "、".join(segments)
    if len(joined) <= TITLE_MAX_LENGTH:
        return joined
    if len(segments) == 1:
        return _cut_title(segments[0])
    suffix = f"等 {len(segments)} 件"
    kept = ""
    for segment in segments:
        candidate = f"{kept}、{segment}" if kept else segment
        if len(candidate) + len(suffix) > TITLE_MAX_LENGTH:
            break
        kept = candidate
    if kept:
        return kept + suffix
    # 首段单独就放不下：按字符截断首段并保留总数，至少不丢“还有几条”
    return _cut_title(segments[0], TITLE_MAX_LENGTH - len(suffix)) + suffix


def _split_slash(part):
    """按斜杠拆条目，“50G/月”这类规格里的斜杠保留原样。"""
    pieces = re.split(r"\s*[/／]\s*", part)
    if len(pieces) == 1:
        return pieces
    result = [pieces[0]]
    for piece in pieces[1:]:
        if piece[:1] in SLASH_UNITS:
            result[-1] += "/" + piece
        else:
            result.append(piece)
    return result


def _cut_title(text, limit=TITLE_MAX_LENGTH):
    return text[:limit].rstrip("、/／+＋；;，, ")


def duplicate_number_hits(item):
    """与 item 的单号命中的其他条目及证据，证据供审核与上报闸口展示。"""
    return duplicate_number_hits_for([item]).get(item.pk, [])


def duplicate_number_hits_for(items):
    """多个条目各自与系统内其他条目的单号命中，一次查询算出。返回 {条目 id: [证据]}。

    检索全系统所有组的全部条目，不限批次，含已归档批次，跨组重复与组内重复同等
    对待。审核退回、财务退回与不再上报的条目不参与（它们不进入导出，退回条目
    重新送审通过时会再以自身身份判一次）。证据含对方条目 id、所属组 id 与组名、
    批次名、付款人、审核状态、命中的附件类型与单号，展示给谁由调用方按查看权限
    决定，见 duplicate_hit_displays。
    """
    keys_by_pk = _own_number_triples(items)
    if not any(keys_by_pk.values()):
        return {pk: [] for pk in keys_by_pk}
    values = set()
    for keys in keys_by_pk.values():
        values.update(value for _, _, value in keys)
    rows_by_item = {}
    for row in _number_rows(values):
        rows_by_item.setdefault(row["item_id"], []).append(row)
    hits_by_pk = {pk: [] for pk in keys_by_pk}
    groups_by_pk = {item.pk: item.shared_payment_group for item in items}
    for other_pk in sorted(rows_by_item):
        for subject_pk, own in keys_by_pk.items():
            if subject_pk == other_pk:
                continue
            hits_by_pk[subject_pk].extend(
                _hits_against(own, other_pk, rows_by_item[other_pk], groups_by_pk[subject_pk])
            )
    return hits_by_pk


def duplicate_number_hits_with(item, attachments):
    """把 attachments 视为条目最终附件集后与系统内其他条目的单号命中。

    attachments 是条目已落库附件加上尚未保存的新附件；item 为 None 表示
    条目还没落库（侧边栏新建）。保存前的审核闸口用它把新附件计入判重，
    口径与 duplicate_number_hits_for 一致。
    """
    keys = set()
    for attachment in attachments:
        keys |= _number_triples(attachment.kind, attachment)
    if not keys:
        return []
    values = {value for _, _, value in keys}
    rows_by_item = {}
    for row in _number_rows(values):
        if item is not None and row["item_id"] == item.pk:
            continue
        rows_by_item.setdefault(row["item_id"], []).append(row)
    hits = []
    subject_group = item.shared_payment_group if item is not None else ""
    for other_pk in sorted(rows_by_item):
        hits.extend(_hits_against(keys, other_pk, rows_by_item[other_pk], subject_group))
    return hits


def _own_number_triples(items):
    """各条目自身附件的单号三元组：{条目 id: {(类型, 字段, 单号)}}。"""
    keys_by_pk = {}
    for item in items:
        keys = set()
        for attachment in item.attachments.all():
            keys |= _number_triples(attachment.kind, attachment)
        keys_by_pk[item.pk] = keys
    return keys_by_pk


def _number_rows(values):
    """单号命中候选附件行（带所属条目与组的展示字段），数据库侧先过滤。"""
    return (
        Attachment.objects.filter(
            kind__in=DUPLICATE_NUMBER_FIELDS,
        )
        .exclude(item__settlement_status__in=(Item.SETTLEMENT_RETURNED, Item.SETTLEMENT_DROPPED))
        .exclude(item__status=Item.STATUS_REJECTED)
        .annotate(
            _order_no=Trim("order_no"),
            _merchant_no=Trim("merchant_no"),
            _invoice_no=Trim("invoice_no"),
        )
        .filter(Q(_order_no__in=values) | Q(_merchant_no__in=values) | Q(_invoice_no__in=values))
        .values(
            "item_id",
            "item__payer_name",
            "item__status",
            "item__batch__name",
            "item__batch__group_id",
            "item__batch__group__name",
            "item__shared_payment_group",
            "kind",
            "order_no",
            "merchant_no",
            "invoice_no",
        )
    )


def _hits_against(own_keys, other_pk, other_rows, subject_group=""):
    """own_keys 与一个对方条目附件的单号交集证据，按 (类型, 字段, 单号) 排序。

    对方与本条目在同一合付组时，组内共享的支付记录单号不算重复，发票号码照常比对。
    """
    other_keys = set()
    for row in other_rows:
        other_keys |= _number_triples(row["kind"], row)
    head = other_rows[0]
    if subject_group and head["item__shared_payment_group"] == subject_group:
        other_keys = {
            (kind, field, value)
            for kind, field, value in other_keys
            if kind != Attachment.KIND_PAYMENT
        }
    return [
        {
            "item_id": other_pk,
            "group_id": head["item__batch__group_id"],
            "group": head["item__batch__group__name"],
            "batch": head["item__batch__name"],
            "payer": head["item__payer_name"],
            "status": STATUS_LABELS[head["item__status"]],
            "kind": kind,
            "field": field,
            "value": value,
        }
        for kind, field, value in sorted(own_keys & other_keys)
    ]


def _hit_subject(kind, field):
    """命中证据里的附件类型与字段，发票号码不重复写成“发票发票号码”。"""
    if kind == Attachment.KIND_INVOICE and field == "invoice_no":
        return NUMBER_FIELD_LABELS[field]
    return f"{KIND_LABELS[kind]}{NUMBER_FIELD_LABELS[field]}"


def duplicate_hit_text(hit):
    return (
        f"条目 #{hit['item_id']}（组 {hit['group']}、批次 {hit['batch']}、"
        f"{hit['payer']}、{hit['status']}）的{_hit_subject(hit['kind'], hit['field'])} {hit['value']}"
    )


def _visible_hit_item_ids(viewer, hits):
    """查看人可查看的对方条目 id 集合。None 表示全部可见（未传查看人或 staff）。"""
    if viewer is None or viewer.is_staff:
        return None
    item_ids = {hit["item_id"] for hit in hits}
    items = Item.objects.filter(pk__in=item_ids).select_related("batch__group")
    return {item.pk for item in items if can_view_item(viewer, item)}


def _viewer_group_ids(viewer):
    if viewer is None or viewer.is_staff:
        return None
    return set(viewer.groups.values_list("pk", flat=True))


def _hit_display(hit, visible_ids, group_ids):
    if visible_ids is None or hit["item_id"] in visible_ids:
        return duplicate_hit_text(hit)
    scope = "其他条目" if hit["group_id"] in (group_ids or set()) else "其他组"
    return f"{scope}的{_hit_subject(hit['kind'], hit['field'])} {hit['value']}"


def duplicate_hit_displays(hits, viewer=None):
    """按查看人权限展示一组命中证据，可见范围与查看人所属组只查一次。"""
    visible_ids = _visible_hit_item_ids(viewer, hits)
    group_ids = _viewer_group_ids(viewer)
    return [_hit_display(hit, visible_ids, group_ids) for hit in hits]


def duplicate_number_text(hits, viewer=None):
    return "；".join(duplicate_hit_displays(hits, viewer))


def _number_triples(kind, source):
    """单个附件的单号三元组集合：{(类型, 字段, 单号)}。空值不参与。

    source 可以是 Attachment 或带同名字段的 dict（数据库 values 行）。
    """
    triples = set()
    for field in DUPLICATE_NUMBER_FIELDS.get(kind, ()):
        number = source.get(field) if isinstance(source, dict) else getattr(source, field, "")
        number = (number or "").strip()
        if number:
            triples.add((kind, field, number))
    return triples


_COMPUTED = object()


def check_values(
    attachments,
    actual_amount,
    invoice_amount,
    net_total=_COMPUTED,
    net_actual=_COMPUTED,
    net_invoice=_COMPUTED,
    net_payments=_COMPUTED,
):
    """警告规则本体：按附件列表与填写金额返回警告列表。

    attachments 元素需有 kind、amount、order_no、file、ocr_data 属性。未保存草稿
    传 file=None 即可，依赖文件与识别结果的检查会自动跳过。net_total 传入拆分组
    汇总的支付净额时，实付款核对改用该值，不再按本条目的附件单独计算；net_actual
    为与之对应的组内实付款合计，缺省等于 actual_amount；net_invoice 与 net_payments
    传入分组汇总的发票净额与支付合计时，发票差额规则改用这两个值。
    """
    if net_actual is _COMPUTED:
        net_actual = actual_amount
    warnings = []
    invoices = [a for a in attachments if a.kind == Attachment.KIND_INVOICE]
    payments = [a for a in attachments if a.kind in Attachment.PAYMENT_SIDE_KINDS]
    platform_payments = [a for a in attachments if a.kind == Attachment.KIND_PAYMENT]
    refunds = [a for a in attachments if a.kind == Attachment.KIND_REFUND]
    adjustments = [a for a in attachments if a.kind in Attachment.ADJUSTMENT_KINDS]
    discount_total, deduction_total = adjustment_totals(adjustments)

    invoice_total = sum_amounts(invoices)
    if net_total is _COMPUTED:
        net_total = _net_total(payments, refunds)
    if net_payments is _COMPUTED:
        net_payments = sum_amounts(payments)
    invoice_side = invoice_amount if invoice_amount is not None else invoice_total
    if net_invoice is _COMPUTED:
        net_invoice = invoice_net(invoice_side, discount_total, deduction_total)

    warnings.extend(_mismatch_warnings(invoice_amount, invoice_total, net_actual, net_total))
    warnings.extend(
        _invoice_warnings(
            net_invoice, net_actual, net_payments, invoice_side, discount_total, adjustments
        )
    )

    if any(not has_platform_order_no(a) for a in platform_payments):
        warnings.append(
            "某笔支付的平台单号格式不符（支付宝订单号/微信交易单号/京东订单编号），报销时需抄到发票上"
        )

    if any(
        _has_file(a) and a.file.name.lower().endswith(IMAGE_SUFFIXES) and _is_dark_cached(a)
        for a in payments + refunds
    ):
        warnings.append("支付或转账凭证疑似深色模式，打印效果差，请改用亮色模式重截")

    if _buyer_mismatch(invoices, settings.EXPECTED_INVOICE_TITLE, "buyer_name"):
        warnings.append("发票抬头与要求不符")
    if _buyer_mismatch(invoices, settings.EXPECTED_INVOICE_TAX_ID, "buyer_id"):
        warnings.append("发票税号与要求不符")

    return warnings


def _mismatch_warnings(invoice_amount, invoice_total, net_actual, net_total):
    """附件合计与填写金额是否一致。"""
    warnings = []
    if (
        invoice_amount is not None
        and invoice_total is not None
        and abs(invoice_total - invoice_amount) > AMOUNT_TOLERANCE
    ):
        warnings.append("发票附件金额合计与填写的发票金额不一致，请核对")
    if (
        net_actual is not None
        and net_total is not None
        and abs(net_total - net_actual) > AMOUNT_TOLERANCE
    ):
        warnings.append("支付与退款附件合计与填写的实付款不一致，请核对")
    return warnings


def _invoice_warnings(
    net_invoice, net_actual, net_payments, invoice_side, discount_total, adjustments
):
    """发票净额与实付、支付合计的关系规则。

    支付合计已与净额相符时差额由退款解释，或者实付款已与净额相符时差额体现在
    退款后的余额，都不再要求补调整记录。
    """
    warnings = []
    if (
        net_invoice is not None
        and net_actual is not None
        and net_payments is not None
        and abs(net_invoice - net_actual) > AMOUNT_TOLERANCE
        and abs(net_invoice - net_payments) > AMOUNT_TOLERANCE
    ):
        difference = abs(net_invoice - net_actual).quantize(Decimal("0.01"))
        warnings.append(f"发票净额与实付金额的差额为 {difference} 元，如有优惠或扣款请记录调整")

    if net_invoice is not None and net_actual is not None and net_actual > net_invoice:
        warnings.append("实付金额高于发票金额，请核对")

    if invoice_side is not None and discount_total > invoice_side:
        warnings.append("优惠合计超过发票金额，请核对")
    if any(
        a.kind == Attachment.KIND_DISCOUNT
        and a.amount is not None
        and a.invoice is not None
        and a.invoice.amount is not None
        and a.amount > a.invoice.amount
        for a in adjustments
    ):
        warnings.append("优惠金额超过所绑定发票的金额，请核对")
    return warnings


def _net_total(payments, refunds):
    """支付净额：支付合计减退款合计，两侧都没有金额时返回 None。"""
    paid = sum_amounts(payments)
    refunded = sum_amounts(refunds)
    if paid is None and refunded is None:
        return None
    return (paid or Decimal("0")) - (refunded or Decimal("0"))


def _has_file(attachment):
    return getattr(attachment, "file", None) is not None


def _transfer_amount_issues(drafts):
    """对公转账凭证必须有金额，预览阶段查出缺金额的草稿。"""
    if drafts is None:
        return []
    if any(draft.kind == Attachment.KIND_TRANSFER and draft.amount is None for draft in drafts):
        return ["对公转账凭证缺少金额"]
    return []


def batch_group_issues(
    kinds,
    title,
    category_id,
    actual_amount,
    payer_name=None,
    payer_required=False,
    drafts=None,
):
    """批量提交单组的待补事项，与 batch_submit 的拒绝条件同源。空列表表示可提交。

    kinds 为组内附件类型（可含未知值），actual_amount 为解析后的实付金额（缺省 None）。
    支付记录与对公转账凭证同属支付侧，组内至少要有一种。drafts 传入附件草稿时，
    额外检查对公转账凭证是否填了金额，预览阶段即可提示。
    """
    if not kinds:
        return ["缺少文件"]
    known = {choice[0] for choice in Attachment.KIND_CHOICES}
    issues = []
    if any(kind in Attachment.ADJUSTMENT_KINDS for kind in kinds):
        issues.append("调整记录无需上传文件，请在条目侧边栏用“优惠与扣款”添加")
    if any(kind not in known for kind in kinds):
        issues.append("含未识别类型的文件，请先修正类型")
    if Attachment.KIND_INVOICE not in kinds:
        issues.append("缺少发票")
    if not any(kind in Attachment.PAYMENT_SIDE_KINDS for kind in kinds):
        issues.append(MISSING_PAYMENT_SIDE)
    issues.extend(_transfer_amount_issues(drafts))
    if not (title or "").strip():
        issues.append("缺少明细")
    if payer_required and not (payer_name or "").strip():
        issues.append("请填写付款人")
    if not category_id:
        issues.append("类别无效或未选择")
    if actual_amount is None:
        issues.append("缺少实付金额")
    return issues


def batch_group_state(kinds, attachments, invoice_amount=None, actual_amount=None):
    """批量预览组的对账结论：(state key, 不一致的侧)。

    state 取 no_invoice / solo / mismatch / ok。sides 仅在 mismatch 时非空，元素取
    invoice（填写的发票金额与发票附件合计不符）、payment（填写的实付款与支付侧减退款
    合计不符）、pair（发票金额与实付款不符，支付合计已与发票金额相符时视为退款解释，
    不算不符），按此顺序排列。

    缺省的一方金额回退该侧附件合计，回退后不因缺值判不一致。前端只按 state 与 sides
    选文案，判定只在这里。
    """
    if Attachment.KIND_INVOICE not in kinds:
        return "no_invoice", []
    if not any(kind in Attachment.PAYMENT_SIDE_KINDS for kind in kinds):
        return "solo", []
    invoices = [a for a in attachments if a.kind == Attachment.KIND_INVOICE]
    payments = [a for a in attachments if a.kind in Attachment.PAYMENT_SIDE_KINDS]
    refunds = [a for a in attachments if a.kind == Attachment.KIND_REFUND]
    invoice_total = sum_amounts(invoices)
    paid = sum_amounts(payments)
    # 与 check_item 同口径：任一侧有金额就取支付合计减退款合计，只有退款时净额为负
    payment_net = _net_total(payments, refunds)
    if invoice_amount is None:
        invoice_amount = invoice_total
    if actual_amount is None:
        actual_amount = payment_net
    if invoice_amount is None or actual_amount is None:
        return "ok", []
    sides = []
    if invoice_total is not None and abs(invoice_amount - invoice_total) > AMOUNT_TOLERANCE:
        sides.append("invoice")
    if payment_net is not None and abs(actual_amount - payment_net) > AMOUNT_TOLERANCE:
        sides.append("payment")
    # 与 check_item 同口径：支付合计确实与发票金额相符时，实付差额由退款解释。支付金额缺失时不豁免
    explained_by_payment = paid is not None and abs(invoice_amount - paid) <= AMOUNT_TOLERANCE
    if abs(invoice_amount - actual_amount) > AMOUNT_TOLERANCE and not explained_by_payment:
        sides.append("pair")
    return ("mismatch" if sides else "ok"), sides


def is_platform_order_no(value):
    """值是否是平台单号（支付宝/微信/京东）。空值与格式不符都算不是。"""
    return bool(PLATFORM_ORDER_NO_RE.match(str(value or "")))


def has_platform_order_no(attachment):
    """支付记录的订单号是否是平台单号（支付宝/微信/京东）。空号与格式不符都算没有。"""
    return is_platform_order_no(attachment.order_no)


def repair_platform_order_no(value):
    """识别把平台单号零串多读一位时纠正，其余情况原样返回。

    只认“多读一个零”这一种错法：删掉零串里的一位后正好符合平台单号格式，且候选唯一
    时采用。多处零重复都能删成合法单号时判定不出哪一位是多的，保留原值交人工核对。
    """
    if not value or PLATFORM_ORDER_NO_RE.match(value):
        return value
    candidates = set()
    for index, char in enumerate(value):
        if char != "0":
            continue
        around = value[index - 1 : index] + value[index + 1 : index + 2]
        if "0" not in around:
            continue
        candidate = value[:index] + value[index + 1 :]
        if PLATFORM_ORDER_NO_RE.match(candidate):
            candidates.add(candidate)
    return candidates.pop() if len(candidates) == 1 else value


def sum_amounts(attachments):
    """附件金额合计。全部为空时返回 None（不参与核对）。"""
    amounts = [a.amount for a in attachments if a.amount is not None]
    if not amounts:
        return None
    return sum(amounts, Decimal("0"))


def _is_dark(file_field):
    try:
        with Image.open(file_field) as img:
            stat = ImageStat.Stat(img.convert("RGB"))
            mean = sum(stat.mean) / len(stat.mean)
        return mean < DARK_MEAN_THRESHOLD
    except Exception:
        return False  # 图片损坏等场景交由表单校验/上传报错处理


def _is_dark_cached(attachment):
    """读附件的深色缓存；历史附件无缓存值时首次校验计算并回填（#172）。"""
    if attachment.is_dark is not None:
        return attachment.is_dark
    value = _is_dark(attachment.file)
    with contextlib.suppress(Exception):
        attachment.__class__.objects.filter(pk=attachment.pk).update(is_dark=value)
    attachment.is_dark = value
    return value


def _buyer_mismatch(invoices, expected, key):
    """任一发票的识别值非空且与期望不符则 True。ocr_data 缺失则跳过该项。"""
    if not expected:
        return False
    for attachment in invoices:
        ocr = attachment.ocr_data or {}
        value = (ocr.get(key) or "").strip()
        if value and value != expected:
            return True
    return False
