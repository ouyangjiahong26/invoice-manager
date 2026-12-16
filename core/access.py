"""组与数据可见范围：管理员看全部组，其他用户只看自己所属组。"""

from django.contrib.auth.models import Group, User
from django.db.models import Q

from .models import Batch, Item

MAX_BATCHES_PER_USER = 100


def batch_quota_reached(user):
    """用户创建的批次是否已达上限。

    先锁定用户行再计数，调用方必须处于事务中。同一用户的并发建批请求因此
    串行执行，计数不会都停在创建之前。
    """
    User.objects.select_for_update().get(pk=user.pk)
    return Batch.objects.filter(created_by=user).count() >= MAX_BATCHES_PER_USER


def accessible_groups(user):
    """当前用户可访问的组。管理员不受组限制，其余用户看自己的组。"""
    if user.is_staff:
        return Group.objects.order_by("id")
    return user.groups.order_by("id")


def can_access_group(user, group):
    return user.is_staff or user.groups.filter(pk=group.pk).exists()


def group_is_self_service(group):
    """组是否开启成员自助：成员可建批，并审批自己创建的批次。"""
    settings_obj = getattr(group, "settings", None)
    return bool(settings_obj and settings_obj.self_service)


def group_limits_to_own_batches(group):
    """组是否限制成员只看自己创建的批次。管理员不受限。"""
    settings_obj = getattr(group, "settings", None)
    return bool(settings_obj and settings_obj.members_see_own_batches)


def can_assign_payer(user, group):
    """是否可以替他人指定付款人：管理员，或本组发票管理员。"""
    if user.is_staff:
        return True
    if not can_access_group(user, group):
        return False
    settings_obj = getattr(group, "settings", None)
    return bool(settings_obj and settings_obj.invoice_managers.filter(pk=user.pk).exists())


def visible_batches(user, groups=None):
    """当前用户可见的批次。管理员看全部组，其他用户看所属组。
    限制组里只看自己创建的批次。"""
    if groups is None:
        groups = accessible_groups(user)
    groups = list(groups)
    batches = Batch.objects.filter(group__in=groups)
    if user.is_staff:
        return batches
    limited_ids = [group.pk for group in groups if group_limits_to_own_batches(group)]
    if not limited_ids:
        return batches
    return batches.filter(Q(created_by=user) | ~Q(group_id__in=limited_ids))


def can_view_batch(user, batch):
    """批次可见：管理员、所属组用户。限制组里限创建人本人。"""
    if user.is_staff:
        return True
    if not can_access_group(user, batch.group):
        return False
    if group_limits_to_own_batches(batch.group):
        return batch.created_by_id == user.id
    return True


def can_export_batch(user, batch):
    """批次可导出：管理员，或自助组里仍在该组的批次创建人（与审核、上报同源）。"""
    return can_review_batch(user, batch)


def can_create_batch(user, group):
    if user.is_staff:
        return True
    return can_access_group(user, group) and group_is_self_service(group)


def can_review_batch(user, batch):
    """批次可审批：管理员，或自助组里仍在该组的批次创建人。"""
    if user.is_staff:
        return True
    return (
        batch.created_by_id == user.id
        and group_is_self_service(batch.group)
        and can_access_group(user, batch.group)
    )


def is_proxy_uploader(user, item, assign_payer=None):
    """当前用户是否为该条目的代传上传者（发票管理员）。

    assign_payer 传入预先算好的本组发票管理员身份时跳过逐条查询，供看板批量判断。
    """
    if assign_payer is None:
        assign_payer = can_assign_payer(user, item.batch.group)
    return item.uploaded_by_id == user.id and item.owner_id != user.id and assign_payer


def can_review_item(user, item):
    if can_review_batch(user, item.batch):
        return True
    return is_proxy_uploader(user, item) and can_view_item(user, item)


def can_view_item(user, item):
    """条目可见：管理员、条目付款人本人、与条目所属组同组的用户。
    限制组里，非付款人只能看到自己创建批次中的条目。"""
    if user.is_staff or item.owner_id == user.id:
        return True
    return can_view_batch(user, item.batch)


def can_edit_item(user, item, group_ids=None):
    """条目可改：管理员，或仍在该组的上传者。付款人对代传条目只读。

    group_ids 传入当前用户可访问的组 id 集合时跳过逐条查询，供看板批量判断。
    """
    if user.is_staff:
        return True
    if group_ids is None:
        in_group = can_access_group(user, item.batch.group)
    else:
        in_group = item.batch.group_id in group_ids
    return item.uploaded_by_id == user.id and in_group


def item_content_locked(item):
    """上报后条目内容冻结；财务退回的条目解锁内容更正，改完重新上报。"""
    return item.batch.is_submitted and item.settlement_status != Item.SETTLEMENT_RETURNED


def can_edit_item_content(user, item, group_ids=None):
    return can_edit_item(user, item, group_ids) and not item_content_locked(item)


def can_manage_settlement(user, item):
    """确认到账与标记财务退回仅管理员；批次创建者用 can_resubmit_item 重新上报。"""
    if item.batch.is_archived or not item.batch.is_submitted:
        return False
    return user.is_staff and item.status == Item.STATUS_APPROVED


def can_settle_item(user, item, status):
    """单条与批量结算共用的权限判定，状态边界与单条入口保持一致。

    确认到账与财务退回仅管理员，不再上报按条目权限，改回未到账按重新上报权限。
    """
    if status == Item.SETTLEMENT_DROPPED:
        return user.is_staff or can_drop_item(user, item)
    if status == Item.SETTLEMENT_UNSETTLED:
        return user.is_staff or (
            item.settlement_status == Item.SETTLEMENT_RETURNED and can_review_item(user, item)
        )
    return user.is_staff


def can_update_settlement(user, item):
    """条目已通过且批次已上报未归档时，当前用户是否有任一结算动作权限。"""
    if item.status != Item.STATUS_APPROVED or not item.batch.is_submitted or item.batch.is_archived:
        return False
    return any(can_settle_item(user, item, status) for status, _ in Item.SETTLEMENT_CHOICES)


def can_drop_item(user, item):
    """不再上报：管理员可标记任意已通过条目；上传者或本人上传的付款人
    仅限自己的财务退回条目。"""
    if item.batch.is_archived or not item.batch.is_submitted:
        return False
    if item.status != Item.STATUS_APPROVED:
        return False
    if user.is_staff:
        return True
    return (
        item.settlement_status == Item.SETTLEMENT_RETURNED
        and item.uploaded_by_id == user.id
        and can_access_group(user, item.batch.group)
    )
