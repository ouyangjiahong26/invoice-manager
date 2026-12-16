"""批次生命周期与条目结算：状态流转的唯一实现，看板与 Django 后台共用。

批次状态由时间字段推导：未上报（无提交时间）、已上报（有提交时间未归档）、
已归档（有归档时间）。上报后条目内容冻结，结算字段仍可更新。上报集合是批次
内审核状态为 approved 的条目，最后一条到账或不再上报时自动归档（ADR-0019）。
"""

from datetime import date

from django.db import transaction
from django.utils import timezone

from .models import Attachment, Batch, BatchLog, Item
from .validation import (
    duplicate_hit_displays,
    duplicate_number_hits,
    duplicate_number_hits_for,
    missing_payment_side,
)


class BatchStateError(ValueError):
    """批次或条目状态不允许当前操作，文案可直接展示给用户。"""


def batch_counts(batch):
    """批次上报集合的进度：已通过条目数、已结清数（到账或不再上报）、待审核数。"""
    approved = batch.items.filter(status=Item.STATUS_APPROVED)
    return {
        "approved": approved.count(),
        "settled": approved.filter(settlement_status__in=Item.SETTLED_STATUSES).count(),
        "pending": batch.items.filter(status=Item.STATUS_PENDING).count(),
    }


def has_settlement_records(batch):
    """上报集合内是否已有结算动作（到账、财务退回或不再上报）。"""
    return (
        batch.items.filter(status=Item.STATUS_APPROVED)
        .exclude(settlement_status=Item.SETTLEMENT_UNSETTLED)
        .exists()
    )


def _log(batch, action, actor):
    BatchLog.objects.create(
        batch=batch,
        action=action,
        actor=actor,
        actor_name=(actor.get_full_name() or actor.username) if actor else "",
    )


def submit(batch, actor):
    """上报批次：记录时间与操作人。要求无待审核条目且至少一条已通过。"""
    with transaction.atomic():
        batch = Batch.objects.select_for_update().get(pk=batch.pk)
        if batch.is_submitted:
            raise BatchStateError("该批次已上报")
        counts = batch_counts(batch)
        if counts["pending"]:
            raise BatchStateError(f"批次内还有 {counts['pending']} 条待审核条目，请先审核后再上报")
        if not counts["approved"]:
            raise BatchStateError("批次内没有已通过条目，无法上报")
        items = _reportable_items(batch)
        missing = _missing_invoice_numbers(items)
        if missing:
            raise BatchStateError("批次内有发票缺少发票号码，无法上报：" + "；".join(missing))
        missing_payment = _missing_payment_sides(items)
        if missing_payment:
            raise BatchStateError(
                "批次内有条目缺少付款凭证，无法上报：" + "；".join(missing_payment)
            )
        duplicates = duplicate_lines(items, actor)
        if duplicates:
            raise BatchStateError("单号与系统内其他条目重复，无法上报：" + "；".join(duplicates))
        batch.submitted_at = timezone.now()
        batch.submitted_by = actor
        batch.save(update_fields=["submitted_at", "submitted_by"])
        _log(batch, BatchLog.ACTION_SUBMIT, actor)


def _reportable_items(batch):
    """参与上报与导出的条目：审核退回、财务退回与不再上报的除外。"""
    return list(
        batch.items.exclude(status=Item.STATUS_REJECTED)
        .exclude(settlement_status__in=(Item.SETTLEMENT_RETURNED, Item.SETTLEMENT_DROPPED))
        .prefetch_related("attachments")
    )


def _missing_invoice_numbers(items):
    """参与上报的发票附件缺发票号码时逐条列出，没有号码无法完成预查重。"""
    lines = []
    for item in items:
        for attachment in item.attachments.all():
            if attachment.kind != Attachment.KIND_INVOICE:
                continue
            if (attachment.invoice_no or "").strip():
                continue
            name = attachment.display_name or f"附件 #{attachment.pk}"
            lines.append(f"条目 #{item.pk}（{item.payer_name}）的{name} 缺少发票号码")
    return lines


def _missing_payment_sides(items):
    """参与上报的条目缺付款凭证附件时逐条列出，拆分组按组判定。"""
    return [f"条目 #{item.pk}（{item.payer_name}）" for item in items if missing_payment_side(item)]


def duplicate_lines(items, actor):
    """一组条目的跨条目单号重复文案，按查看人可见权限展示，逐条列出。

    审核退回、财务退回与不再上报的条目不参与：它们不进入导出，退回条目重新
    送审通过时会在审核闸口以自己的身份再判一次。上报与导出前的复查共用。
    """
    hits_by_pk = duplicate_number_hits_for(items)
    line_hits = [(item, hit) for item in items for hit in hits_by_pk[item.pk]]
    displays = duplicate_hit_displays([hit for _, hit in line_hits], actor)
    return [
        f"条目 #{item.pk}（{item.payer_name}）与{text}"
        for (item, _), text in zip(line_hits, displays, strict=True)
    ]


def withdraw(batch, actor):
    """撤回上报：上报集合内没有任何结算记录时，恢复未上报与可编辑。"""
    with transaction.atomic():
        batch = Batch.objects.select_for_update().get(pk=batch.pk)
        if not batch.is_submitted:
            raise BatchStateError("该批次尚未上报")
        if batch.is_archived:
            raise BatchStateError("批次已归档，请先解除归档")
        if has_settlement_records(batch):
            raise BatchStateError("批次已有结算记录，不能撤回上报")
        batch.submitted_at = None
        batch.submitted_by = None
        batch.save(update_fields=["submitted_at", "submitted_by"])
        _log(batch, BatchLog.ACTION_WITHDRAW, actor)


def unarchive(batch, actor):
    """解除归档：纠错后再次结清会重新自动归档。"""
    with transaction.atomic():
        batch = Batch.objects.select_for_update().get(pk=batch.pk)
        if not batch.is_archived:
            raise BatchStateError("该批次尚未归档")
        batch.archived_at = None
        batch.save(update_fields=["archived_at"])
        _log(batch, BatchLog.ACTION_UNARCHIVE, actor)


def archive_if_settled(batch, actor):
    """上报集合内每条都已到账或不再上报时自动归档。返回是否本次归档。"""
    if not batch.is_submitted or batch.is_archived:
        return False
    counts = batch_counts(batch)
    if not counts["approved"] or counts["settled"] != counts["approved"]:
        return False
    batch.archived_at = timezone.now()
    batch.save(update_fields=["archived_at"])
    _log(batch, BatchLog.ACTION_ARCHIVE, actor)
    return True


def parse_paid_on(raw):
    """把页面提交的 YYYY-MM-DD 解析为日期对象。空值与非法值抛 BatchStateError。"""
    text = str(raw or "").strip()
    if not text:
        raise BatchStateError("标记已到账须填写到账日期")
    try:
        return date.fromisoformat(text)
    except ValueError:
        raise BatchStateError("到账日期格式无效") from None


def lock_item(item):
    """条目写入口共用：在事务内先锁批次行，再行锁重读条目。

    返回重读后的条目，其 batch 指向已锁批次。调用方必须处于 transaction.atomic()
    中，并在返回对象上重做权限与冻结检查后再写入，写入用 update_fields 限定本次
    改动的字段。锁序恒为批次在前、条目在后，与本模块其他函数一致。
    """
    batch = Batch.objects.select_for_update().get(pk=item.batch_id)
    item = Item.objects.select_for_update().get(pk=item.pk)
    item.batch = batch
    return item


def _check_settlement_input(status, paid_on, reason):
    """校验结算入参，返回去空格后的原因。"""
    if status not in dict(Item.SETTLEMENT_CHOICES):
        raise BatchStateError("结算状态无效")
    reason = str(reason or "").strip()
    if len(reason) > 200:
        raise BatchStateError("原因最多 200 字")
    if status == Item.SETTLEMENT_PAID and paid_on is None:
        raise BatchStateError("标记已到账须填写到账日期")
    if status in (Item.SETTLEMENT_RETURNED, Item.SETTLEMENT_DROPPED) and not reason:
        raise BatchStateError("标记财务退回或不再上报须填写原因")
    return reason


def _check_settlement_item(item, status):
    """条目当前状态是否允许写结算。"""
    if item.status != Item.STATUS_APPROVED:
        raise BatchStateError("只有已通过条目参与结算")
    if not item.batch.is_submitted:
        raise BatchStateError("批次尚未上报，无法更新结算")
    if item.batch.is_archived:
        raise BatchStateError("批次已归档，请先解除归档")


def _will_reenter_export(item, status):
    """财务退回或不再上报的条目是否将转回可导出状态。"""
    return item.settlement_status in (
        Item.SETTLEMENT_RETURNED,
        Item.SETTLEMENT_DROPPED,
    ) and status in (Item.SETTLEMENT_UNSETTLED, Item.SETTLEMENT_PAID)


def _reentry_duplicate_error(item, hits, actor):
    displays = duplicate_hit_displays(hits, actor)
    return (
        f"条目 #{item.pk}（{item.payer_name}）单号与系统内其他条目重复，"
        f"无法恢复导出：{'；'.join(displays)}"
    )


def _check_settlement_reentry(item, status, actor):
    """财务退回或不再上报的条目转回可导出状态前复查单号判重（#168）。

    退回条目不参与判重候选，转回未到账或已到账后重新进入导出集合；此时若
    系统内已有其他条目占用相同单号，同一张发票会两次进入正式导出，直接拒绝。
    """
    if not _will_reenter_export(item, status):
        return
    hits = duplicate_number_hits(item)
    if hits:
        raise BatchStateError(_reentry_duplicate_error(item, hits, actor))


def _write_settlement(item, status, paid_on, reason):
    if status == Item.SETTLEMENT_PAID:
        item.paid_on = paid_on
        item.settlement_reason = ""
    elif status in (Item.SETTLEMENT_RETURNED, Item.SETTLEMENT_DROPPED):
        item.paid_on = None
        item.settlement_reason = reason
    else:
        item.paid_on = None
        item.settlement_reason = ""
    item.settlement_status = status
    item.save(update_fields=["settlement_status", "paid_on", "settlement_reason", "updated_at"])


def set_settlement(item, status, *, paid_on=None, reason="", actor=None):
    """更新条目结算状态并落留痕。

    到账必填日期，财务退回与不再上报必填原因；其余状态清空日期与原因。
    已归档批次不可更新，须先解除归档。
    """
    reason = _check_settlement_input(status, paid_on, reason)
    with transaction.atomic():
        item = lock_item(item)
        batch = item.batch
        _check_settlement_item(item, status)
        _check_settlement_reentry(item, status, actor)
        _write_settlement(item, status, paid_on, reason)
        archive_if_settled(batch, actor)


def _settlement_batch_targets(items):
    """归一化批量结算目标，返回同一批次 id 与去重后的主键列表。"""
    unique = {item.pk: item for item in items}
    if not unique:
        raise BatchStateError("请选择要更新结算的条目")
    batch_ids = {item.batch_id for item in unique.values()}
    if len(batch_ids) != 1:
        raise BatchStateError("批量结算只能处理同一批次的条目")
    return next(iter(batch_ids)), list(unique)


def _lock_settlement_batch(batch_id, pks):
    """按批次在前、条目按主键顺序加锁，返回批次与锁内重读的条目。"""
    batch = Batch.objects.select_for_update().get(pk=batch_id)
    locked = list(Item.objects.select_for_update().filter(pk__in=pks).order_by("pk"))
    if len(locked) != len(pks):
        raise BatchStateError("有条目已被删除，请刷新后重试")
    for item in locked:
        item.batch = batch
    return batch, locked


def _check_bulk_settlement_targets(locked, status, actor, authorize):
    """逐条复查权限、状态与恢复导出的单号判重，返回本次转回可导出的条目。"""
    reentered = []
    for item in locked:
        if authorize is not None:
            authorize(item)
        _check_settlement_item(item, status)
        _check_settlement_reentry(item, status, actor)
        if _will_reenter_export(item, status):
            reentered.append(item)
    return reentered


def _recheck_reentered_duplicates(reentered, actor):
    """写入后复查转回导出条目的判重，覆盖同时恢复的条目彼此重复的情况。"""
    if not reentered:
        return
    hits_by_pk = duplicate_number_hits_for(reentered)
    for item in reentered:
        hits = hits_by_pk.get(item.pk, [])
        if hits:
            raise BatchStateError(_reentry_duplicate_error(item, hits, actor))


def set_settlement_bulk(items, status, *, paid_on=None, reason="", actor=None, authorize=None):
    """批量更新同一批次内的条目结算，全部校验通过后写入并只检查一次自动归档。

    items 由调用方按拆分组展开。authorize 在批次与条目行锁内逐条调用，用于复查权限，
    不满足时由调用方抛异常回滚整个事务。
    """
    reason = _check_settlement_input(status, paid_on, reason)
    batch_id, pks = _settlement_batch_targets(items)
    with transaction.atomic():
        batch, locked = _lock_settlement_batch(batch_id, pks)
        reentered = _check_bulk_settlement_targets(locked, status, actor, authorize)
        for item in locked:
            _write_settlement(item, status, paid_on, reason)
        # 退回条目不参与写入前的判重候选。写入后在同一事务内再查一次，
        # 让同时恢复的条目彼此判重，也复查写入期间的并发重复。
        _recheck_reentered_duplicates(reentered, actor)
        archived = archive_if_settled(batch, actor)
    return len(locked), archived


def set_settlement_group(items, status, *, paid_on=None, reason="", actor=None):
    """把同一拆分组内的条目按同一结算状态原子更新，全部写完后只自动归档一次。"""
    reason = _check_settlement_input(status, paid_on, reason)
    items = list(items)
    if not items:
        return
    if len({item.batch_id for item in items}) != 1:
        raise BatchStateError("拆分组条目不在同一批次")
    with transaction.atomic():
        locked = [lock_item(item) for item in sorted(items, key=lambda entry: entry.pk)]
        for item in locked:
            _check_settlement_item(item, status)
            _check_settlement_reentry(item, status, actor)
        for item in locked:
            _write_settlement(item, status, paid_on, reason)
        archive_if_settled(locked[0].batch, actor)
