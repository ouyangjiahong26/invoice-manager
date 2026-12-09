"""登录反馈弹窗的触发条件（ADR-0036）。"""

from datetime import timedelta

from django.conf import settings
from django.utils import timezone

from .models import Feedback, Item

SESSION_KEY = "feedback_prompt_pending"


def has_uploaded_items(user):
    """账号至少上传过一条条目才参与反馈，只当付款人不算。"""
    return Item.objects.filter(uploaded_by=user).exists()


def show_prompt(user):
    """条目新建后的看板渲染是否展示弹窗。

    提交后永不再弹。第一次关闭要过了冷却期，且只重弹一次。
    """
    if not has_uploaded_items(user):
        return False
    record = Feedback.objects.filter(user=user).first()
    if record is None:
        return True
    if record.submitted_at is not None or record.dismissed_count >= 2:
        return False
    if record.dismissed_at is None:
        return True
    return timezone.now() - record.dismissed_at >= timedelta(days=settings.FEEDBACK_REMIND_DAYS)
