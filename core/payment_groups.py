"""合付组：多个条目共用同一笔付款凭证，判重与金额核对按组计算（ADR-0056）。

组内条目各存一份同一笔支付的凭证时，判重不把组内共享的支付单号当成重复报销，
金额按组合计且同一笔支付只计一次。成员限同一组（Django Group）、同一付款人、
未上报批次。拆分组已按组共享支付，两种组不叠加。
"""

import uuid

from django.db import transaction
from django.db.models import Q
from django.db.models.functions import Trim

from .access import can_edit_item_content
from .audit import mark_shared_payment
from .models import Attachment, Batch, Item
from .validation import payment_numbers, shared_payment_group_totals

MESSAGE_NOT_EDITABLE = "只能调整自己上传且内容未冻结的条目"
MESSAGE_SUBMITTED = "已上报或已归档批次不可调整合付组"
MESSAGE_OTHER_GROUP = "只能与同一组的条目合付"
MESSAGE_OTHER_PAYER = "只能与同一付款人的条目合付"
MESSAGE_SPLIT = "拆分组条目已共享支付，不能再加入合付组"
MESSAGE_OTHER_GROUPING = "所选条目已在其他合付组，请先移出"
MESSAGE_MULTIPLE_GROUPING = "所选条目分属多个合付组，请分次标记"
MESSAGE_NO_SHARED_PAYMENT = "与本组其他条目没有相同的支付单号，不能合付"


def members(item):
    """合付组内的全部条目，按展示顺序排列，不在合付组时只返回自己。"""
    if not item.shared_payment_group:
        return [item]
    return list(
        Item.objects.filter(shared_payment_group=item.shared_payment_group)
        .select_related("category", "batch")
        .order_by("position", "pk")
    )


def summary(item):
    """侧边栏合付组区上下文：组内条目与金额合计。"""
    _net, actual, _invoice, payments = shared_payment_group_totals(item)
    return {"items": members(item), "actual": actual, "payments": payments}


def candidates(item, viewer):
    """可加入合付组的条目：同组、同付款人、未上报批次中与本条目支付记录同号的条目。

    已在合付组的条目也列出，由 join 采用已有的组。本条目所在组的成员不重复列出。
    """
    numbers = _item_payment_numbers(item)
    if not numbers:
        return []
    order_nos = {value for field, value in numbers if field == "order_no"}
    merchant_nos = {value for field, value in numbers if field == "merchant_no"}
    match = Q()
    if order_nos:
        match |= Q(_order_no__in=order_nos)
    if merchant_nos:
        match |= Q(_merchant_no__in=merchant_nos)
    item_ids = (
        Attachment.objects.filter(kind=Attachment.KIND_PAYMENT)
        .annotate(_order_no=Trim("order_no"), _merchant_no=Trim("merchant_no"))
        .filter(match)
        .exclude(item_id=item.pk)
        .values_list("item_id", flat=True)
    )
    queryset = (
        Item.objects.filter(
            pk__in=item_ids,
            batch__group_id=item.batch.group_id,
            payer_name=item.payer_name,
            batch__submitted_at__isnull=True,
            split_group="",
        )
        .select_related("batch")
        .order_by("position", "pk")
    )
    if item.shared_payment_group:
        queryset = queryset.exclude(shared_payment_group=item.shared_payment_group)
    return [candidate for candidate in queryset if can_edit_item_content(viewer, candidate)]


def join(item, others, actor):
    """把条目与所选条目标为同一合付组。返回拒绝文案，成功返回 None。

    本条目已在合付组时并入本组。尚未分组时采用所选条目所在的组，都没有则新建组。
    """
    with transaction.atomic():
        locked = _lock([item, *others])
        subject = next((entry for entry in locked if entry.pk == item.pk), None)
        if subject is None:
            return "条目不存在"
        group = _target_group(subject, [entry for entry in locked if entry.pk != item.pk])
        if group is None:
            return MESSAGE_MULTIPLE_GROUPING
        if Item.objects.filter(
            shared_payment_group=group, batch__submitted_at__isnull=False
        ).exists():
            return MESSAGE_SUBMITTED
        error = _membership_error(locked, actor, group)
        if error:
            return error
        member_pks = set(
            Item.objects.filter(shared_payment_group=group).values_list("pk", flat=True)
        ) | {entry.pk for entry in locked}
        error = _shared_payment_error(member_pks)
        if error:
            return error
        for entry in locked:
            if entry.shared_payment_group == group:
                continue
            mark_shared_payment(entry, _group_text(member_pks, entry.pk))
            entry.shared_payment_group = group
            entry.save(update_fields=["shared_payment_group", "updated_at"])
    return None


def leave(item, actor):
    """把条目移出合付组。只剩一条时一并清空，避免留下单条组成的组。"""
    if not item.shared_payment_group:
        return None
    if not can_edit_item_content(actor, item):
        return MESSAGE_NOT_EDITABLE
    if item.batch.is_submitted:
        return MESSAGE_SUBMITTED
    with transaction.atomic():
        entries = list(
            Item.objects.select_for_update()
            .select_related("batch")
            .filter(shared_payment_group=item.shared_payment_group)
            .order_by("pk")
        )
        if any(entry.batch.is_submitted or entry.batch.is_archived for entry in entries):
            return MESSAGE_SUBMITTED
        remaining = [entry for entry in entries if entry.pk != item.pk]
        cleared = (
            entries if len(remaining) < 2 else [entry for entry in entries if entry.pk == item.pk]
        )
        for entry in cleared:
            mark_shared_payment(entry, "")
            entry.shared_payment_group = ""
            entry.save(update_fields=["shared_payment_group", "updated_at"])
    return None


def _group_text(member_pks, entry_pk):
    """留痕文案：列出同组其他条目，不把内部标识写给读者。"""
    others = sorted(pk for pk in member_pks if pk != entry_pk)
    if not others:
        return ""
    return "与条目 " + "、".join(f"#{pk}" for pk in others) + " 共用一笔支付"


def _shared_payment_error(member_pks):
    """合付组成立的依据是共享支付：每个成员都要与本组其他成员至少同号一个支付单号。"""
    numbers = {pk: set() for pk in member_pks}
    for attachment in Attachment.objects.filter(
        item_id__in=member_pks, kind=Attachment.KIND_PAYMENT
    ):
        numbers[attachment.item_id] |= payment_numbers(attachment)
    for pk, own in numbers.items():
        others = set()
        for other_pk, values in numbers.items():
            if other_pk != pk:
                others |= values
        if not own & others:
            return f"条目 #{pk} {MESSAGE_NO_SHARED_PAYMENT}"
    return None


def _target_group(item, others):
    """合组时采用的目标组：本条目已在组中取本组，否则取所选条目所在的唯一组，都没有则新建。"""
    if item.shared_payment_group:
        return item.shared_payment_group
    groups = {other.shared_payment_group for other in others if other.shared_payment_group}
    if len(groups) > 1:
        return None
    return groups.pop() if groups else uuid.uuid4().hex


def _membership_error(items, actor, group):
    """合付组成员条件：同组、同付款人、未上报、非拆分组、可编辑且只在目标组或未分组。"""
    first = items[0]
    for entry in items:
        if entry.batch.is_submitted or entry.batch.is_archived:
            return MESSAGE_SUBMITTED
        if not can_edit_item_content(actor, entry):
            return f"条目 #{entry.pk} {MESSAGE_NOT_EDITABLE}"
        if entry.batch.group_id != first.batch.group_id:
            return MESSAGE_OTHER_GROUP
        if entry.payer_name != first.payer_name:
            return MESSAGE_OTHER_PAYER
        if entry.split_group:
            return MESSAGE_SPLIT
        if entry.shared_payment_group not in ("", group):
            return MESSAGE_OTHER_GROUPING
    return None


def _lock(items):
    """事务内先锁批次行再锁条目，锁序与结算写入一致。返回重读后的条目。"""
    batch_ids = {item.batch_id for item in items}
    list(Batch.objects.select_for_update().filter(pk__in=batch_ids).order_by("pk"))
    return list(
        Item.objects.select_for_update()
        .filter(pk__in=[item.pk for item in items])
        .select_related("batch__group")
        .order_by("pk")
    )


def _item_payment_numbers(item):
    numbers = set()
    for attachment in item.attachments.all():
        if attachment.kind == Attachment.KIND_PAYMENT:
            numbers |= payment_numbers(attachment)
    return numbers
