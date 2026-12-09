"""审核置为已通过的统一闸口。

单号判重、缺付款凭证与审核意见校验原来只活在看板审核入口（item_review），
侧边栏新建/编辑与 Django 后台把条目置为已通过时都能绕过（#169）。
判定收拢在本模块，所有置为已通过的入口共用；应用状态仍由各入口按
自己的事务与响应形态完成。
"""

from .validation import (
    MISSING_PAYMENT_SIDE,
    duplicate_number_hits,
    duplicate_number_text,
    missing_payment_side,
)

COMMENT_MAX_LENGTH = 200


def review_comment(raw, changed):
    """审核意见与状态变更绑定：变更必填、未变更必须留空。返回 (审核意见, 错误)。"""
    comment = str(raw).strip() if isinstance(raw, str) else ""
    if len(comment) > COMMENT_MAX_LENGTH:
        return None, f"审核意见最多 {COMMENT_MAX_LENGTH} 字"
    if changed and not comment:
        return None, "请填写审核意见"
    if not changed and comment:
        return None, "未变更审核状态，审核意见请留空"
    return comment, None


def duplicate_review_reason(hits, viewer):
    """审核闸口的单号重复文案，单条审核与批量审核共用。"""
    return f"单号与系统内其他条目重复，无法通过审核：{duplicate_number_text(hits, viewer)}"


def approval_blocker(user, target):
    """条目置为已通过前的闸口：单号判重与缺付款凭证。返回拒绝文案，通过返回 None。"""
    hits = duplicate_number_hits(target)
    if hits:
        return f"《{target.title}》{duplicate_review_reason(hits, user)}"
    if missing_payment_side(target):
        return f"《{target.title}》{MISSING_PAYMENT_SIDE}，无法通过审核"
    return None
