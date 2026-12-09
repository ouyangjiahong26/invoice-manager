"""拆分组：同一次拆分产生的多个条目共享支付侧附件，金额按组合计核对。"""

from decimal import Decimal

from .models import Attachment, Item


def group_items(item):
    """返回拆分组内的全部条目，按 id 稳定排序；非拆分组只返回自己。"""
    if not item.split_group:
        return [item]
    return list(
        Item.objects.filter(split_group=item.split_group)
        .select_related("category", "owner")
        .prefetch_related("attachments")
        .order_by("pk")
    )


def summary(item):
    """拆分组展示用的条目与金额合计。"""
    items = group_items(item)
    actual = sum((entry.actual_amount for entry in items), Decimal("0.00"))
    invoice = sum((entry.invoice_amount or Decimal("0.00") for entry in items), Decimal("0.00"))
    net = Decimal("0.00")
    for entry in items:
        for attachment in entry.attachments.all():
            if attachment.amount is None:
                continue
            if attachment.kind in Attachment.PAYMENT_SIDE_KINDS:
                net += attachment.amount
            elif attachment.kind == Attachment.KIND_REFUND:
                net -= attachment.amount
    return {
        "items": items,
        "actual": actual,
        "invoice": invoice,
        "net": net,
    }
