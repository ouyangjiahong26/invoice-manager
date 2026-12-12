"""LLM 配对与字段建议的共享工具：批量配对视图与 AI 导入命令共用。"""

from . import vision
from .attachments import KIND_LABELS
from .models import Attachment, Category
from .validation import normalize_item_title

# 人工配对页把平台订单截图与证明材料只作归属证据，不进入模型的成组候选；实物图不参与配对。
_LLM_EXCLUDED_KINDS = (Attachment.KIND_ORDER, Attachment.KIND_SUPPORT, Attachment.KIND_ITEM)
# 导入命令没有人工点选建议的环节，保留证明材料进模型成组的旧通道，否则模型配不上的材料无处挂组。
_IMPORT_EXCLUDED_KINDS = (Attachment.KIND_ORDER, Attachment.KIND_ITEM)


def _has_payment_side(kinds):
    return any(kind in Attachment.PAYMENT_SIDE_KINDS for kind in kinds)


def _is_pair_group(kinds):
    """发票加付款凭证（支付记录或转账凭证）的组才是可提交的配对组。"""
    return Attachment.KIND_INVOICE in kinds and _has_payment_side(kinds)


def category_payloads():
    """模板下拉与 LLM 建议共用的类别摘要。"""
    return [
        {"id": category.pk, "name": category.name, "description": category.description}
        for category in Category.objects.all()
    ]


def llm_merge_groups(  # noqa: C901
    by_id, groups, pending, unmatched, suggest_attach=True, solo_groups=()
):
    """LLM 兜底配对：把未配对与待确认记录交给模型归组，配成的移入 groups，仍配不上的留 unmatched。

    批量配对页里平台订单截图与证明材料不进入模型候选，也不接受模型把它们并入组；它们的摘要作为
    证据随请求发出，模型给出的归属建议（attach）只保留目标存在的条目：平台订单截图要求发票加
    付款凭证组，证明材料要求含发票的组，solo_groups 为单边发票组候选，同样可作为证明材料的目标。
    suggest_attach 为 False 时（导入命令）没有人工点选建议的环节，证明材料仍作为候选交给模型
    成组，沿用导入命令原有的挂组通道，此时不计算归属建议。
    实物图不参与配对，配不上时留在未配对区由用户手动加入。
    """
    excluded = _LLM_EXCLUDED_KINDS if suggest_attach else _IMPORT_EXCLUDED_KINDS
    summaries = []
    candidate_ids = set()
    for entry in unmatched:
        record = by_id.get(entry["id"])
        if record and record.get("kind") in KIND_LABELS and record.get("kind") not in excluded:
            summaries.append(pair_summary(record))
            candidate_ids.add(entry["id"])
    for group in pending:
        for rid in group:
            record = by_id.get(rid)
            if record and record.get("kind") not in excluded:
                summaries.append(pair_summary(record))
                candidate_ids.add(rid)
    kinds = {by_id[rid].get("kind") for rid in candidate_ids}
    evidence = []
    for entry in unmatched:
        record = by_id.get(entry["id"])
        if (
            record
            and record.get("kind") in excluded
            and record.get("kind")
            in (
                Attachment.KIND_ORDER,
                Attachment.KIND_SUPPORT,
            )
        ):
            evidence.append(evidence_summary(record))
    evidence_ids = {record["id"] for record in evidence}
    target_groups = []
    has_pair_target = has_invoice_target = False

    def add_target(group):
        target_groups.append(
            {
                "ids": list(group),
                "records": [group_member_summary(by_id[rid]) for rid in group if rid in by_id],
            }
        )

    for group in groups:
        group_kinds = {by_id[rid].get("kind") for rid in group if rid in by_id}
        if _is_pair_group(group_kinds):
            add_target(group)
            has_pair_target = has_invoice_target = True
    for group in solo_groups:
        group_kinds = {by_id[rid].get("kind") for rid in group if rid in by_id}
        if Attachment.KIND_INVOICE in group_kinds:
            add_target(group)
            has_invoice_target = True
    evidence_kinds = {record.get("kind") for record in evidence}
    can_suggest = (has_invoice_target and Attachment.KIND_SUPPORT in evidence_kinds) or (
        has_pair_target and Attachment.KIND_ORDER in evidence_kinds
    )
    can_pair = _is_pair_group(kinds)
    if not can_pair and not (suggest_attach and can_suggest):
        return groups, pending, unmatched, []

    consumed = set()
    llm_groups = []
    suggestion = vision.group_suggest(summaries, evidence=evidence, existing_groups=target_groups)
    for group in suggestion["groups"]:
        group = [rid for rid in group if rid in by_id and by_id[rid].get("kind") not in excluded]
        if len(group) < 2 or any(rid in consumed for rid in group):
            continue
        kinds = {by_id[rid].get("kind") for rid in group if rid in by_id}
        if not _is_pair_group(kinds):
            continue  # 缺发票或缺付款凭证的组无法提交，退回未配对/单边发票组流程
        llm_groups.append(group)
        consumed.update(group)
    final_groups = groups + llm_groups
    pair_targets, invoice_targets = {}, {}
    for group in final_groups:
        group_kinds = {by_id[rid].get("kind") for rid in group if rid in by_id}
        key = frozenset(group)
        if _is_pair_group(group_kinds):
            pair_targets[key] = group
        if Attachment.KIND_INVOICE in group_kinds:
            invoice_targets[key] = group
    for group in solo_groups:
        group_kinds = {by_id[rid].get("kind") for rid in group if rid in by_id}
        if Attachment.KIND_INVOICE in group_kinds:
            invoice_targets[frozenset(group)] = group
    attach = []
    for entry in suggestion.get("attach", []):
        rid = entry["id"]
        record = by_id.get(rid)
        if record is None or rid in consumed or rid not in evidence_ids:
            continue
        if record.get("kind") == Attachment.KIND_SUPPORT:
            target = invoice_targets.get(frozenset(entry["group"]))
        elif record.get("kind") == Attachment.KIND_ORDER:
            target = pair_targets.get(frozenset(entry["group"]))
        else:
            continue
        if target is None:
            continue  # 目标组不在了、或按类型不符合条件，丢弃建议
        attach.append({"id": rid, "group": list(target)})
    rest_pending = []
    for group in pending:
        rest = [rid for rid in group if rid not in consumed]
        if rest:
            rest_pending.append(rest)
    rest_unmatched = [entry for entry in unmatched if entry["id"] not in consumed]
    return final_groups, rest_pending, rest_unmatched, attach


def _attach_targets(group_list, by_id):
    """可接收归属建议的组：订单截图限发票加付款凭证组，证明材料限含发票的组。"""
    pair_targets, invoice_targets = [], []
    for group in group_list:
        group_kinds = {by_id[rid].get("kind") for rid in group if rid in by_id}
        if _is_pair_group(group_kinds):
            pair_targets.append(set(group))
        if Attachment.KIND_INVOICE in group_kinds:
            invoice_targets.append(set(group))
    return pair_targets, invoice_targets


def validate_attach(entries, groups, solo, unmatched_ids, by_id):
    """按最终分组复核归属建议。

    建议的附件必须仍在未配对集合里。平台订单截图的目标限发票加支付侧组，证明材料的目标限含发票的组
    （含单边发票组）。目标组的 id 列表必须是某个最终组的子集：补齐步骤会在建议之后向组追加订单
    截图与证明材料，按成员列表精确比对会丢掉仍然成立的建议。前端按同样的子集口径渲染按钮。
    """
    pair_targets, invoice_targets = _attach_targets(groups, by_id)
    invoice_targets += _attach_targets(solo, by_id)[1]
    valid = []
    for entry in entries:
        rid = entry.get("id")
        if rid not in unmatched_ids:
            continue
        record = by_id.get(rid)
        if record is None:
            continue
        key = set(entry.get("group") or [])
        if not key:
            continue
        kind = record.get("kind")
        if (kind == Attachment.KIND_SUPPORT and any(key <= g for g in invoice_targets)) or (
            kind == Attachment.KIND_ORDER and any(key <= g for g in pair_targets)
        ):
            valid.append(entry)
    return valid


def group_member_summary(record):
    """归属建议目标组的成员摘要：金额、单号、发票号码与商品摘要，不含文件名与手写标注。"""
    amount = record.get("amount")
    return {
        "id": record["id"],
        "kind": record.get("kind"),
        "amount": str(amount) if amount is not None else None,
        "order_no": record.get("order_no") or "",
        "merchant_no": record.get("merchant_no") or "",
        "remark_order_no": record.get("remark_order_no") or "",
        "invoice_no": record.get("invoice_no") or "",
        "items_summary": record.get("items_summary") or "",
    }


def evidence_summary(record):
    """不参与成组、只作归属证据的记录摘要（平台订单截图与证明材料）。"""
    amount = record.get("amount")
    return {
        "id": record["id"],
        "kind": record.get("kind"),
        "amount": str(amount) if amount is not None else None,
        "order_no": record.get("order_no") or "",
        "merchant_no": record.get("merchant_no") or "",
        "items_summary": record.get("items_summary") or "",
    }


def pair_summary(record):
    """LLM 配对用的记录摘要（含智能体扩展证据：发票号码、手写标注、文件名、商品摘要）。"""
    amount = record.get("amount")
    return {
        "id": record["id"],
        "kind": record.get("kind"),
        "amount": str(amount) if amount is not None else None,
        "order_no": record.get("order_no") or "",
        "merchant_no": record.get("merchant_no") or "",
        "remark_order_no": record.get("remark_order_no") or "",
        "invoice_no": record.get("invoice_no") or "",
        "handwritten_notes": record.get("handwritten_notes") or "",
        "filename": record.get("filename") or "",
        "items_summary": record.get("items_summary") or "",
    }


MAX_SUMMARY_LENGTH = 200


def suggest_member(record):
    """LLM 字段建议用的组成员摘要，含交通明细用的日期与起终点。"""
    amount = record.get("amount")
    summary = record.get("items_summary")
    return {
        "id": record["id"],
        "kind": record.get("kind"),
        "amount": str(amount) if amount is not None else None,
        "items_summary": summary[:MAX_SUMMARY_LENGTH] if isinstance(summary, str) else "",
        "invoice_date": record.get("invoice_date") or "",
        "travel_date": record.get("travel_date") or "",
        "paid_on": record.get("paid_on") or "",
        "departure": record.get("departure") or "",
        "destination": record.get("destination") or "",
    }


def field_suggestions(groups):
    """每组的明细与类别建议，与组顺序等长。

    groups 为组成员记录列表的列表。模型可用时请求一次，模型未配置、失败、
    返回空或漏掉某组时，用组内第一张有摘要的发票经 normalize_item_title
    清理后兜底，类别留空。清理规则只在服务端实现。
    """
    members = [[suggest_member(record) for record in group] for group in groups]
    requested = (
        vision.field_suggest(members, category_payloads())
        if vision.configured() and members
        else {}
    )
    raw = requested.get("suggestions") if isinstance(requested, dict) else None
    raw = raw if isinstance(raw, list) else []
    result = []
    for index, group in enumerate(groups):
        entry = raw[index] if index < len(raw) and isinstance(raw[index], dict) else None
        result.append(entry or _fallback_suggestion(group))
    return result


def _fallback_suggestion(group):
    """模型无建议时的确定性兜底：发票摘要清理后作标题，类别留空。"""
    for record in group:
        summary = record.get("items_summary")
        if record.get("kind") == Attachment.KIND_INVOICE and isinstance(summary, str) and summary:
            title = normalize_item_title(summary)
            return {"title": title, "category_id": None} if title else None
    return None
