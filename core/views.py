import contextlib
import json
import logging
import re
import uuid
from decimal import ROUND_HALF_UP, Decimal
from io import BytesIO
from types import SimpleNamespace
from urllib.parse import urlencode, urlsplit

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import views as auth_views
from django.contrib.auth.decorators import login_not_required, login_required
from django.contrib.auth.models import Group, User
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.files import File
from django.db import transaction
from django.db.models import Count, Q
from django.http import FileResponse, HttpResponse, Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.utils.http import content_disposition_header, url_has_allowed_host_and_scheme
from django.views.decorators.http import require_GET, require_POST
from openpyxl import Workbook
from openpyxl.styles import Font

from . import (
    advice,
    assistant,
    exporting,
    feedback,
    oidc,
    pairing,
    payment_groups,
    release_notes,
    review,
    settlement,
    splitting,
    staging,
    vision,
)
from .access import (
    MAX_BATCHES_PER_USER,
    accessible_groups,
    batch_quota_reached,
    can_access_group,
    can_assign_payer,
    can_create_batch,
    can_drop_item,
    can_edit_item,
    can_edit_item_content,
    can_export_batch,
    can_manage_settlement,
    can_review_batch,
    can_review_item,
    can_settle_item,
    can_update_settlement,
    is_proxy_uploader,
    can_view_item,
    group_is_self_service,
    group_limits_to_own_batches,
    item_content_locked,
    visible_batches,
)
from .attachments import (
    ADJUSTMENT_KINDS,
    AMOUNT_KINDS_ACTUAL,
    FILE_KINDS,
    adjustment_signed,
    amount_totals,
    attachment_groups,
    build_attachment,
    category_help_text,
    cleanup_files_on_error,
    decimal_or_none,
    ocr_value,
    plan_decimal,
)
from .audit import attachment_entries, attachment_entry, mark_attachments, mark_comment
from .forms import AttachmentForm, FeedbackForm, ItemPanelForm
from .models import Attachment, Batch, Category, Feedback, Item
from .suggest import (
    category_payloads,
    field_suggestions,
    llm_merge_groups,
    pair_summary,
    validate_attach,
)
from .validation import (
    AMOUNT_TOLERANCE,
    MISSING_PAYMENT_SIDE,
    batch_group_issues,
    batch_group_state,
    check_item,
    check_values,
    duplicate_number_hits_for,
    duplicate_number_hits_with,
    is_platform_order_no,
    missing_payment_side,
    payment_side_present,
)
from .vision import prefill as vision_prefill
from .vision import validate_upload


logger = logging.getLogger(__name__)

STATUS_FILTERS = {Item.STATUS_PENDING, Item.STATUS_APPROVED, Item.STATUS_REJECTED}
# 侧边栏建议一次最多取这些记录，摘要、日期与起终点都参与；摘要长度由 suggest.suggest_member 截到 200 字
MAX_SUGGEST_RECORDS = 20
SUGGEST_RECORD_KINDS = (
    Attachment.KIND_INVOICE,
    Attachment.KIND_PAYMENT,
    Attachment.KIND_TRANSFER,
    Attachment.KIND_PERSONAL_TRANSFER,
    Attachment.KIND_SUPPORT,
)

# 侧边栏表单可写的条目字段（version/group/review_comment 不是模型字段）
PANEL_ITEM_FIELDS = (
    "title",
    "category",
    "actual_amount",
    "invoice_amount",
    "status",
    "owner",
    "payer_name",
)
# 行内单字段保存各自负责的条目字段
FIELD_UPDATE_FIELDS = {
    "title": ["title"],
    "category": ["category", "position"],
    "actual_amount": ["actual_amount"],
    "invoice_amount": ["invoice_amount"],
    "status": ["status"],
    "owner": ["owner", "payer_name"],
    "payer": ["owner", "payer_name"],
}


class LoginView(auth_views.LoginView):
    """登录页：统一登录不可用时的应急入口，仅限 staff。

    日常登录由身份提供方的 OIDC 流程完成（core/oidc.py）。保留本页
    用于身份提供方故障时管理员自救，普通账号在此登录会被拒绝。
    """

    template_name = "core/login.html"

    @method_decorator(login_not_required)
    def dispatch(self, *args, **kwargs):
        return super().dispatch(*args, **kwargs)

    def form_valid(self, form):
        if not settings.OIDC_ALLOW_LOCAL_LOGIN and not form.get_user().is_staff:
            form.add_error(None, "统一登录已启用，普通账号请从统一登录入口登录。")
            return self.form_invalid(form)
        return super().form_valid(form)

    def get_success_url_allowed_hosts(self, request):
        return {request.get_host(), *settings.LOGIN_REDIRECT_ALLOWED_HOSTS}

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        target = urlsplit(str(context.get("next") or ""))
        if target.scheme and target.hostname and target.netloc != self.request.get_host():
            context["next_host"] = target.hostname
        return context


class LogoutView(auth_views.LogoutView):
    """退出：先清本地会话，再结束统一登录的 SSO 会话。"""

    @method_decorator(login_not_required)
    def dispatch(self, *args, **kwargs):
        return super().dispatch(*args, **kwargs)

    def get_success_url(self):
        if not settings.OIDC_CLIENT_ID:
            return super().get_success_url()
        candidate = self.request.GET.get("next") or self.request.POST.get("next")
        target = oidc.safe_next_path(self.request, candidate)
        return oidc.logout_url(self.request.build_absolute_uri(target))

    def get_success_url_allowed_hosts(self, request):
        return {request.get_host(), *settings.LOGIN_REDIRECT_ALLOWED_HOSTS}


# 上传文件字段名、POST 字段前缀、附件类型 三元组
UPLOAD_FIELDS = (
    ("invoices", "new_invoice", Attachment.KIND_INVOICE),
    ("payments", "new_payment", Attachment.KIND_PAYMENT),
    ("transfers", "new_transfer", Attachment.KIND_TRANSFER),
    ("personal_transfers", "new_personal_transfer", Attachment.KIND_PERSONAL_TRANSFER),
    ("refunds", "new_refund", Attachment.KIND_REFUND),
    ("orders", "new_order", Attachment.KIND_ORDER),
    ("supports", "new_support", Attachment.KIND_SUPPORT),
    ("items", "new_item", Attachment.KIND_ITEM),
)

# 配对会话暂存文件的下发类型：上传时已限定 jpg/jpeg/png/pdf
_STAGED_CONTENT_TYPES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".pdf": "application/pdf",
}


def _is_fetch(request):
    return request.headers.get("x-requested-with") == "fetch"


def _panel_error(request, message):
    """操作失败：fetch 返回 JSON 错误，整页访问走消息加重定向。"""
    if _is_fetch(request):
        return JsonResponse({"error": message}, status=400)
    messages.error(request, message)
    return redirect("board")


def _selectable_batches(user, group):
    """可提交的批次：未上报。自助组与限制组里非管理员限自己创建，按创建时间倒序。"""
    batches = Batch.objects.filter(group=group, submitted_at__isnull=True).select_related(
        "created_by"
    )
    if not user.is_staff and (group_is_self_service(group) or group_limits_to_own_batches(group)):
        batches = batches.filter(created_by=user)
    return batches.order_by("-created_at", "-id")


def _default_group(user, groups):
    """缺省组：优先第一个还有可提交批次的组。"""
    for group in groups:
        if _selectable_batches(user, group).exists():
            return group
    return groups[0]


BATCH_TARGET_SESSION_KEY = "batch_target"


def _remembered_batch_target(request, groups):
    """会话里上次选定的组与批次，按当前权限复核。

    只记完整目标（组与批次都有），半套选择不覆盖下次进入的默认组。
    """
    stored = request.session.get(BATCH_TARGET_SESSION_KEY)
    if not isinstance(stored, dict):
        return None, None
    group_id = _pk_value(stored.get("group"))
    batch_id = _pk_value(stored.get("batch"))
    if not group_id or not batch_id:
        return None, None
    group = next((item for item in groups if item.pk == group_id), None)
    if group is None:
        return None, None
    batch = _selectable_batches(request.user, group).filter(pk=batch_id).first()
    if batch is None:
        return None, None
    return group, batch


def _auto_batch(user, groups, group):
    """没有可用记忆时的批次自动选择。

    只有一个可访问组，或全部可访问组合计只有一个可提交批次时才自动选，
    其余情况留给用户明确选择，避免默认落到不是本意的批次。
    """
    if len(groups) > 1:
        selectable_total = sum(_selectable_batches(user, item).count() for item in groups)
        if selectable_total != 1:
            return None
    return _selectable_batches(user, group).first()


def _batch_page_target(request, groups):
    """批量页初始目标：显式 group 优先，其次会话记忆，最后缺省组。"""
    remembered_group, remembered_batch = _remembered_batch_target(request, groups)
    raw = request.GET.get("group")
    if raw not in (None, ""):
        group = Group.objects.filter(pk=_pk_value(raw)).first()
        if group is None or not can_access_group(request.user, group):
            raise PermissionDenied("无权访问该组")
        batch = (
            remembered_batch
            if remembered_batch is not None and remembered_batch.group_id == group.pk
            else None
        )
    else:
        group = remembered_group or _default_group(request.user, groups)
        batch = remembered_batch
    if group is None:
        return None, None
    if batch is None:
        batch = _auto_batch(request.user, groups, group)
    return group, batch


def _group_page_batch(request, groups, group):
    """切组后端点的批次选择：该组的会话记忆优先，否则按自动选择规则。"""
    remembered_group, remembered_batch = _remembered_batch_target(request, groups)
    if remembered_group is not None and remembered_group.pk == group.pk:
        return remembered_batch
    return _auto_batch(request.user, groups, group)


def _group_from_request(request, groups):
    """解析 GET/POST 的 group，缺省取第一个有可提交批次的组。越权抛 403。"""
    raw = request.POST.get("group") or request.GET.get("group")
    if raw in (None, ""):
        return _default_group(request.user, groups)
    group = Group.objects.filter(pk=_pk_value(raw)).first()
    if group is None or not can_access_group(request.user, group):
        raise PermissionDenied("无权访问该组")
    return group


def _submission_batch(user, group, batch_id=None):
    """解析提交目标批次。无显式批次时取最近可提交批次。

    越权批次抛 PermissionDenied，无效或已上报批次抛 ValueError。
    """
    if batch_id in (None, ""):
        return _selectable_batches(user, group).first()
    batch = Batch.objects.filter(pk=_pk_value(batch_id)).select_related("group").first()
    if batch is None:
        raise ValueError("批次无效")
    if not can_access_group(user, batch.group) or batch.group_id != group.pk:
        raise PermissionDenied("无权提交到该批次")
    if batch.submitted_at is not None:
        raise ValueError("该批次已上报，请选择其他批次")
    if not _selectable_batches(user, group).filter(pk=batch.pk).exists():
        raise PermissionDenied("无权提交到该批次")
    return batch


def _submission_batch_error(user, group):
    if user.is_staff:
        return f"组 {group.name} 没有可提交的未上报批次，请先创建批次"
    if group_is_self_service(group):
        return f"请先在组 {group.name} 创建自己的批次"
    if group_limits_to_own_batches(group):
        return (
            f"组 {group.name} 未开启成员自助，成员无法创建自己的批次。"
            "请联系管理员开启成员自助或调整组设置"
        )
    return f"组 {group.name} 没有可提交的未上报批次，请联系管理员创建批次"


def _json_payload(request):
    """请求体解析为 dict。非法 JSON 抛 ValueError，非 dict 归一为 {}（缺字段由各接口判 400）。"""
    try:
        payload = json.loads(request.body or "{}")
    except ValueError:
        raise ValueError("请求体不是合法 JSON") from None
    return payload if isinstance(payload, dict) else {}


def _pk_value(value):
    """JSON 里的主键值归一为正整数。接受正整数与数字串（前端 select 值是字符串），其余返回 None。"""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return None


def _user_label(user):
    return user.get_full_name() or user.username


def _payer_key(payer_name, owner_id):
    return f"{payer_name}|{owner_id or ''}"


def _payer_options():
    return [
        {"id": user.pk, "name": _user_label(user), "username": user.username}
        for user in User.objects.filter(is_active=True).order_by("first_name", "username")
    ]


def _first_error(form, errors):
    for error in errors:
        return error
    for field_errors in form.errors.values():
        for error in field_errors:
            return str(error)
    return "保存失败"


def _latest_review(logs):
    """最新一条带审核意见的留痕，供侧边栏头部展示。"""
    return next((log for log in logs if log.comment), None)


# 批次状态筛选令牌到状态集合的映射：默认组合不含已归档，归档批次随结清持续
# 累积，默认列表只保留进行中的批次（#24）
BATCH_STATE_DEFAULT = "unarchived"
BATCH_STATE_ALL = "all"
BATCH_STATE_SETS = {
    BATCH_STATE_DEFAULT: frozenset({Batch.STATUS_DRAFT, Batch.STATUS_SUBMITTED}),
    Batch.STATUS_DRAFT: frozenset({Batch.STATUS_DRAFT}),
    Batch.STATUS_SUBMITTED: frozenset({Batch.STATUS_SUBMITTED}),
    Batch.STATUS_ARCHIVED: frozenset({Batch.STATUS_ARCHIVED}),
    BATCH_STATE_ALL: frozenset({Batch.STATUS_DRAFT, Batch.STATUS_SUBMITTED, Batch.STATUS_ARCHIVED}),
}
# 筛选文案比状态标签更具体：已上报列同时表示"未结清"，供对账筛出等钱批次
BATCH_STATE_CHOICES = [
    (BATCH_STATE_DEFAULT, "未归档（未上报、已上报未结清）"),
    (Batch.STATUS_DRAFT, "未上报"),
    (Batch.STATUS_SUBMITTED, "已上报未结清"),
    (Batch.STATUS_ARCHIVED, "已归档"),
    (BATCH_STATE_ALL, "全部"),
]

_ITEM_FILTER_KEYS = ("status", "category", "payer", "q", "settlement")


def _resolve_batch_state(batch_state):
    """链接里的批次状态值解析为筛选令牌，缺省与无法识别都落默认组合。"""
    return batch_state if batch_state in BATCH_STATE_SETS else BATCH_STATE_DEFAULT


def _batch_state_switch_url(request, token):
    """空状态入口链接：保留条目级筛选参数，把批次状态切到目标令牌。"""
    params = {key: request.GET[key] for key in _ITEM_FILTER_KEYS if key in request.GET}
    params["batch_state"] = token
    return f"{request.path}?{urlencode(params)}"


def _batch_rank(batch):
    if batch.is_archived:
        return 2
    if batch.is_submitted:
        return 1
    return 0


def _batch_sort_key(batch):
    """未上报、已上报、已归档依次排列，同组同态按创建时间倒序。"""
    return (_batch_rank(batch), -batch.created_at.timestamp())


def _matches_query(item, query):
    """看板搜索：对页面显示的字段做不区分大小写的子串匹配。"""
    needle = query.lower()
    texts = [
        item.title,
        item.category.name,
        item.payer_name,
        item.get_status_display(),
        item.get_settlement_status_display(),
        str(item.actual_amount),
    ]
    if item.invoice_amount is not None:
        texts.append(str(item.invoice_amount))
    if item.paid_on is not None:
        texts.append(str(item.paid_on))
    for attachment in item.attachments.all():
        texts.extend([attachment.order_no, attachment.merchant_no, attachment.invoice_no])
        if attachment.kind in ADJUSTMENT_KINDS:
            texts.extend([attachment.note, attachment.get_kind_display()])
            if attachment.amount is not None:
                texts.append(str(attachment.amount))
    return any(needle in text.lower() for text in texts)


BOARD_PAGE_SIZE = 150


def _board_items(batch):
    """整批条目按导出顺序：看板序号、统计与筛选的同一数据源（#175）。"""
    return list(
        batch.items.select_related("owner", "category")
        .prefetch_related("attachments")
        .order_by(*exporting.item_order())
    )


def _board_rows_and_summary(  # noqa: C901
    user, batch, items, *, can_review_current, can_assign_current, group_ids
):
    """看板行、统计卡、付款人筛选与导出序号映射；拆分组与排除结算口径与导出同源（#175）。"""
    rows, payer_filters, payer_accounts = [], [], []
    seen_payers, seen_accounts = set(), set()
    # 统计卡：条目数与审核进度按整批统计，金额合计按筛选后的行统计（ADR-0023）
    summary = {
        "total": 0,
        "pending": 0,
        "approved": 0,
        "rejected": 0,
        "exportable": 0,
        "filtered": False,
        "shown": 0,
        "actual_total": Decimal("0.00"),
        "invoice_total": Decimal("0.00"),
    }
    seq_by_pk = {}
    payer_keys_by_name = {}
    for item in items:
        key = _payer_key(item.payer_name, item.owner_id)
        payer_keys_by_name.setdefault(item.payer_name, set()).add(key)
    for item in items:
        key = _payer_key(item.payer_name, item.owner_id)
        if key not in seen_payers:
            seen_payers.add(key)
            label = item.payer_name
            if len(payer_keys_by_name[item.payer_name]) > 1:
                label += f"（{item.owner.username if item.owner else '无账号'}）"
            payer_filters.append({"key": key, "label": label})
        if item.owner_id and item.owner_id not in seen_accounts:
            seen_accounts.add(item.owner_id)
            payer_accounts.append(item.owner)
    seq = 0
    split_counts = {}
    split_payment_present = {}
    for item in items:
        if not item.split_group:
            continue
        split_counts[item.split_group] = split_counts.get(item.split_group, 0) + 1
        if any(
            attachment.kind in Attachment.PAYMENT_SIDE_KINDS
            for attachment in item.attachments.all()
        ):
            split_payment_present[item.split_group] = True
    # 拆分组按整组判断可删：组内任一条已上报或越权都不给删除入口
    split_deletable = {}
    for member in items:
        if member.split_group:
            group_ok = not batch.is_submitted and can_edit_item(user, member, group_ids)
            split_deletable[member.split_group] = (
                split_deletable.get(member.split_group, True) and group_ok
            )
    for item in items:
        counts = {
            "invoice": 0,
            "payment": 0,
            "transfer": 0,
            "personal_transfer": 0,
            "refund": 0,
            "discount": 0,
            "deduction": 0,
            "order": 0,
            "support": 0,
            "item": 0,
        }
        own_payment_side = False
        for attachment in item.attachments.all():
            if attachment.kind in counts:
                counts[attachment.kind] += 1
            if attachment.kind in Attachment.PAYMENT_SIDE_KINDS:
                own_payment_side = True
        # 与导出同一口径：approved 且未财务退回、未不再上报才连续编号
        exportable = item.status == Item.STATUS_APPROVED and item.settlement_status not in (
            Item.SETTLEMENT_RETURNED,
            Item.SETTLEMENT_DROPPED,
        )
        if exportable:
            seq += 1
            row_seq = seq
            seq_by_pk[item.pk] = row_seq
            summary["exportable"] += 1
        else:
            row_seq = None  # 待审/退回与被排除结算的行不占号，展示为 —
        can_review = not batch.is_submitted and (
            can_review_current or is_proxy_uploader(user, item, assign_payer=can_assign_current)
        )
        can_delete = (
            not batch.is_submitted
            and can_edit_item(user, item, group_ids)
            and (not item.split_group or split_deletable.get(item.split_group, False))
        )
        reviewable = can_review and item.status == Item.STATUS_PENDING
        settleable = can_update_settlement(user, item)
        rows.append(
            {
                "seq": row_seq,
                "item": item,
                "payer_key": _payer_key(item.payer_name, item.owner_id),
                "can_edit": can_edit_item_content(user, item, group_ids),
                "can_delete": can_delete,
                "can_review": can_review,
                "reviewable": reviewable,
                "settleable": settleable,
                "selectable": can_delete or reviewable or settleable,
                "can_settle": can_manage_settlement(user, item),
                "counts": counts,
                "missing_payment_side": not (
                    own_payment_side
                    or (item.split_group and split_payment_present.get(item.split_group, False))
                ),
                "split_count": max(0, split_counts.get(item.split_group, 1) - 1)
                if item.split_group
                else 0,
            }
        )
        summary["total"] += 1
        summary[item.status] = summary.get(item.status, 0) + 1
    return rows, summary, seq_by_pk, payer_filters, payer_accounts


def _filter_board_rows(rows, summary, filters):
    """按看板筛选参数过滤行并更新统计的条数与金额合计（#175）。"""
    status = filters.get("status", "")
    category_id = filters.get("category", "")
    payer_key = filters.get("payer", "")
    query = (filters.get("q") or "").strip()
    settlement_filter = filters.get("settlement", "")
    filtered = False
    if status in STATUS_FILTERS:
        rows = [row for row in rows if row["item"].status == status]
        filtered = True
    if settlement_filter in dict(Item.SETTLEMENT_CHOICES):
        rows = [row for row in rows if row["item"].settlement_status == settlement_filter]
        filtered = True
    if category_id.isdigit():
        rows = [row for row in rows if str(row["item"].category_id) == category_id]
        filtered = True
    if payer_key:
        rows = [row for row in rows if row["payer_key"] == payer_key]
        filtered = True
    if query:
        rows = [row for row in rows if _matches_query(row["item"], query)]
        filtered = True
    summary["filtered"] = filtered
    summary["shown"] = len(rows)
    summary["actual_total"] = sum((row["item"].actual_amount for row in rows), Decimal("0.00"))
    summary["invoice_total"] = sum(
        (row["item"].invoice_amount or Decimal("0.00") for row in rows), Decimal("0.00")
    )
    return rows, filtered


@login_required
def board_batch_search(request):
    """批次远程搜索：当前用户可见批次里按名称与组名匹配，返回前 20 个（#175）。"""
    query = (request.GET.get("q") or "").strip()
    groups = list(accessible_groups(request.user))
    qs = visible_batches(request.user, groups).select_related("group", "created_by")
    if query:
        qs = qs.filter(Q(name__icontains=query) | Q(group__name__icontains=query))
    batches = list(qs[:50])
    batches.sort(key=_batch_sort_key)
    results = [
        {
            "id": batch.pk,
            "name": batch.name,
            "group": batch.group.name,
            "archived": batch.is_archived,
            "submitted": batch.is_submitted,
        }
        for batch in batches[:20]
    ]
    return JsonResponse({"results": results})


@login_required
def board_payer_search(request):
    """付款人远程搜索：可见批次条目的付款人按姓名与账号匹配，返回前 20 个（#175）。"""
    query = (request.GET.get("q") or "").strip()
    needle = query.lower()
    groups = list(accessible_groups(request.user))
    batches = visible_batches(request.user, groups)
    # 过滤下推到数据库，避免把可见批次的全部条目读进内存（远程搜索每次键入都走）
    items = Item.objects.filter(batch__in=batches)
    if query:
        items = items.filter(
            Q(payer_name__icontains=query)
            | Q(owner__username__icontains=query)
            | Q(owner__first_name__icontains=query)
            | Q(owner__last_name__icontains=query)
        )
    # 先按付款人去重再截前 20：截断窗口在去重之前会让同名多账号的付款人
    # 挤掉窗口外其余匹配的付款人（#175）
    rows = list(
        items.values("payer_name", "owner_id").order_by("payer_name", "owner_id").distinct()[:20]
    )
    owner_ids = {row["owner_id"] for row in rows if row["owner_id"] is not None}
    usernames = dict(User.objects.filter(pk__in=owner_ids).values_list("id", "username"))
    results = []
    for row in rows:
        key = _payer_key(row["payer_name"], row["owner_id"])
        label = row["payer_name"]
        username = usernames.get(row["owner_id"])
        if username and needle and needle in username.lower():
            label += f"（{username}）"
        results.append({"key": key, "label": label})
    return JsonResponse({"results": results})


@login_required
def board(request):  # noqa: C901
    """表格主视图：按批次展示本组条目，序号与导出同口径（approved 且未被排除结算）。筛选、行内编辑、拖拽调序由前端承载。"""
    groups = list(accessible_groups(request.user))
    group_ids = {group.pk for group in groups}
    creatable_groups = [group for group in groups if can_create_batch(request.user, group)]
    all_batches = list(
        visible_batches(request.user, groups).select_related("group", "created_by", "submitted_by")
    )
    progress = {
        row["batch_id"]: row
        for row in Item.objects.filter(batch__in=all_batches, status=Item.STATUS_APPROVED)
        .values("batch_id")
        .order_by()  # Item 默认排序会把 position/id 带进 GROUP BY，必须清空
        .annotate(
            approved=Count("pk"),
            settled=Count("pk", filter=Q(settlement_status__in=Item.SETTLED_STATUSES)),
        )
    }
    for batch in all_batches:
        row = progress.get(batch.pk)
        batch.approved_count = row["approved"] if row else 0
        batch.settled_count = row["settled"] if row else 0
    all_batches.sort(key=_batch_sort_key)

    batch_state_param = request.GET.get("batch_state")
    batch_state = _resolve_batch_state(batch_state_param)
    state_set = BATCH_STATE_SETS[batch_state]
    batches = [batch for batch in all_batches if batch.status in state_set]

    current = None
    batch_id = request.GET.get("batch", "")
    if batch_id.isdigit():
        linked = next((batch for batch in all_batches if batch.pk == int(batch_id)), None)
        if linked is not None:
            # 链接兼容：不带批次状态直开默认组合外的批次时，临时把该批次的状态
            # 扩入筛选，链接参数不改写；显式传入 batch_state 时以其为准（#24）
            if not batch_state_param and linked.status not in state_set:
                state_set = state_set | {linked.status}
                batches = [batch for batch in all_batches if batch.status in state_set]
            current = next((batch for batch in batches if batch.pk == linked.pk), None)
    if current is None and batches:
        current = next((batch for batch in batches if not batch.is_archived), batches[0])
    can_review_current = (
        current is not None and can_review_batch(request.user, current) and not current.is_submitted
    )
    can_export_current = current is not None and can_export_batch(request.user, current)
    can_submit_current = (
        current is not None
        and _selectable_batches(request.user, current.group).filter(pk=current.pk).exists()
    )
    can_report_current = (
        current is not None and can_review_batch(request.user, current) and not current.is_submitted
    )
    has_settlement_records = bool(current and settlement.has_settlement_records(current))
    can_withdraw_current = (
        current is not None
        and request.user.is_staff
        and current.is_submitted
        and not current.is_archived
        and not has_settlement_records
    )
    can_unarchive_current = current is not None and request.user.is_staff and current.is_archived
    can_assign_current = current is not None and can_assign_payer(request.user, current.group)

    status = request.GET.get("status", "")
    category_id = request.GET.get("category", "")
    payer_key = request.GET.get("payer", "")
    query = request.GET.get("q", "").strip()
    settlement_filter = request.GET.get("settlement", "")
    filters = {
        "status": status,
        "category": category_id,
        "payer": payer_key,
        "q": query,
        "settlement": settlement_filter,
    }

    rows, summary, seq_by_pk, payer_filters, payer_accounts = [], {"shown": 0}, {}, [], []
    valid_payer_keys = set()
    if current is not None:
        items = _board_items(current)
        rows, summary, seq_by_pk, payer_filters, payer_accounts = _board_rows_and_summary(
            request.user,
            current,
            items,
            can_review_current=can_review_current,
            can_assign_current=can_assign_current,
            group_ids=group_ids,
        )
        valid_payer_keys = {entry["key"] for entry in payer_filters}
        if payer_key not in valid_payer_keys:
            filters["payer"] = ""  # 无效的 payer key 不视为已筛选，与既有行为一致
        rows, filtered = _filter_board_rows(rows, summary, filters)
    else:
        filtered = False

    # 大批次服务端分页：筛选、序号与导出口径不受分页影响（#175）
    total_rows = len(rows)
    page_count = max(1, -(-total_rows // BOARD_PAGE_SIZE))
    page = request.GET.get("page", "")
    page_number = int(page) if page.isdigit() and 1 <= int(page) <= page_count else 1
    rows = rows[(page_number - 1) * BOARD_PAGE_SIZE : page_number * BOARD_PAGE_SIZE]

    # 创建人仅自助组显示（区分成员各自的批次），普通组批次名保持原样
    batch_groups = []
    for group in groups:
        group_batches = [batch for batch in batches if batch.group_id == group.pk]
        if group_batches:
            batch_groups.append((group, group_batches, group_is_self_service(group)))

    return render(
        request,
        "core/board.html",
        {
            "batches": batches,
            "batch_groups": batch_groups,
            "current_batch": current,
            "groups": groups,
            "creatable_groups": creatable_groups,
            "can_review_current": can_review_current,
            "can_export_current": can_export_current,
            "can_submit_current": can_submit_current,
            "can_report_current": can_report_current,
            "can_withdraw_current": can_withdraw_current,
            "can_unarchive_current": can_unarchive_current,
            "batch_logs": list(current.logs.all()[:10]) if current is not None else [],
            "categories": Category.objects.all(),
            "payer_filters": payer_filters,
            "payer_accounts": payer_accounts,
            "rows": rows,
            "selectable_count": sum(1 for row in rows if row["selectable"]),
            "reviewable_count": sum(1 for row in rows if row["reviewable"]),
            "settleable_count": sum(1 for row in rows if row["settleable"]),
            "summary": summary,
            "seq_by_pk": seq_by_pk,
            "status": status,
            "category_id": category_id,
            "payer_key": payer_key,
            "q": query,
            "batch_state": batch_state,
            "batch_state_choices": BATCH_STATE_CHOICES,
            "batch_state_hides_all": not batches and bool(all_batches),
            "has_hidden_archived": any(batch.is_archived for batch in all_batches),
            "batch_state_archived_url": _batch_state_switch_url(request, Batch.STATUS_ARCHIVED),
            "batch_state_all_url": _batch_state_switch_url(request, BATCH_STATE_ALL),
            "settlement_filter": settlement_filter,
            "status_choices": Item.STATUS_CHOICES,
            "settlement_choices": Item.SETTLEMENT_CHOICES,
            "download_origin": settings.DOWNLOAD_ORIGIN,
            # 调序在前端按类别提交全部条目 id：分页时页面只有一部分行，
            # 由服务端提供各类别的全量顺序；注入条件与拖拽列一致，学生与
            # 已上报批次的响应不携带读不到的数据（#175）
            "category_order": {
                str(category.pk): [item.pk for item in group_items]
                for category, group_items in exporting.group_by_category(items)
            }
            if current is not None and request.user.is_staff and not current.is_submitted
            else {},
            "page_number": page_number,
            "page_count": page_count,
            "total_rows": total_rows,
            "board_page_size": BOARD_PAGE_SIZE,
            "filtered": filtered,
        },
    )


def _panel_settlement_context(request, item):
    """侧边栏结算区块的权限与选项。"""
    submitted = item.batch.is_submitted and not item.batch.is_archived
    return {
        "settlement_choices": Item.SETTLEMENT_CHOICES,
        "can_manage_settlement": can_manage_settlement(request.user, item),
        "can_resubmit_item": (
            submitted
            and item.settlement_status == Item.SETTLEMENT_RETURNED
            and (request.user.is_staff or can_review_item(request.user, item))
        ),
        "can_drop_item": can_drop_item(request.user, item),
    }


def _amount_was_derived(stored, previous):
    """条目金额是否等于变更前的附件合计。相等才允许自动回填，否则视为人工值。"""
    if stored is None:
        return True
    return abs(stored - previous) <= AMOUNT_TOLERANCE


def _backfill_item_amounts(item, attachments, *, actual=False, invoice=False):
    """按附件合计回填条目金额，返回写入的字段名。调用方决定哪些字段需要回填。"""
    if not (actual or invoice):
        return []
    invoice_total, actual_total = amount_totals(attachments)
    fields = []
    if actual and actual_total >= 0:
        # 退款多于支付时净额为负，保留原值，由 check_item 的金额不一致警告提示
        item.actual_amount = actual_total
        fields.append("actual_amount")
    if invoice:
        item.invoice_amount = invoice_total
        fields.append("invoice_amount")
    return fields


def _panel_approval_gate_error(user, item, title, attachments):
    """侧边栏新建/编辑置为已通过前的判重：未落库附件一并计入（#169）。"""
    hits = duplicate_number_hits_with(item, attachments)
    if hits:
        return f"《{title}》{review.duplicate_review_reason(hits, user)}"
    return None


@login_required
def item_create(request):  # noqa: C901
    groups = list(accessible_groups(request.user))
    if not groups:
        message = "请先在后台创建组" if request.user.is_staff else "账号尚未分配组，请联系管理员"
        return _panel_error(request, message)
    group = _group_from_request(request, groups)
    show_group = len(groups) > 1
    raw_batch = request.POST.get("batch") or request.GET.get("batch")
    try:
        batch = _submission_batch(request.user, group, raw_batch)
    except ValueError as exc:
        return _panel_error(request, str(exc))
    if batch is None:
        return _panel_error(request, _submission_batch_error(request.user, group))

    if request.method == "POST":
        form = ItemPanelForm(
            request.POST,
            request.FILES,
            staff=request.user.is_staff,
            groups=groups if show_group else None,
            submitter=request.user,
        )
        attachments, errors = _collect_new_attachments(request)
        adjustments, adjustment_errors = _collect_adjustments(request)
        errors.extend(adjustment_errors)
        if not any(attachment.kind in Attachment.PAYMENT_SIDE_KINDS for attachment in attachments):
            errors.append(MISSING_PAYMENT_SIDE)
        if form.is_valid() and not errors:
            status = form.cleaned_data.get("status", Item.STATUS_PENDING)
            comment, comment_error = review.review_comment(
                form.cleaned_data.get("review_comment"),
                status != Item.STATUS_PENDING,
            )
            gate_error = None
            if status == Item.STATUS_APPROVED:
                # 侧边栏新建直接置为已通过：与审核入口同一闸口（#169）
                gate_error = _panel_approval_gate_error(
                    request.user, None, form.cleaned_data["title"], attachments + adjustments
                )
            if comment_error:
                form.add_error("review_comment", comment_error)
            elif gate_error:
                form.add_error(None, gate_error)
            else:
                # 建条目前锁定批次行并复查未上报：与 batch_report 的上报检查串行化，
                # 并发时不会把待审条目写进刚上报的批次
                try:
                    with transaction.atomic():
                        locked = Batch.objects.select_for_update().get(pk=batch.pk)
                        if locked.is_submitted:
                            raise ValueError("该批次已上报，请选择其他批次")
                        item = form.save(commit=False)
                        item.uploaded_by = request.user
                        item.batch = locked
                        item.position = Item.next_position()
                        new_attachments = attachments + adjustments
                        mark_attachments(item, [attachment_entry(a) for a in new_attachments], [])
                        mark_comment(item, comment)
                        # 附件文件随保存落盘，事务不覆盖存储，回滚时回收（#170）
                        with cleanup_files_on_error(new_attachments):
                            item.save()
                            for attachment in new_attachments:
                                attachment.item = item
                                attachment.save()
                except ValueError as exc:
                    return _panel_error(request, str(exc))
                if settings.FEEDBACK_ENABLED:
                    request.session[feedback.SESSION_KEY] = True
                if _is_fetch(request):
                    return JsonResponse({"ok": True, "warnings": check_item(item)})
                for warning in check_item(item):
                    messages.warning(request, warning)
                messages.success(
                    request, f"已提交到组 {group.name} · {batch.name}，等待管理员审核。"
                )
                return redirect("board")
        for error in errors:
            form.add_error(None, error)
        if _is_fetch(request):
            return JsonResponse({"error": _first_error(form, errors)}, status=400)
    else:
        # 付款人默认提交者本人，表单内可见可改，管理员不会被静默记账
        initial = {"group": group, "payer_name": _user_label(request.user)}
        form = ItemPanelForm(
            staff=request.user.is_staff,
            groups=groups if show_group else None,
            submitter=request.user,
            initial=initial,
        )
    return render(
        request,
        "core/item_panel.html",
        {
            "form": form,
            "is_create": True,
            "target_batch": batch,
            "is_fetch": _is_fetch(request),
            "can_edit": not (batch and batch.is_submitted),
            "is_staff": request.user.is_staff,
            "adjustment_kinds": [
                (value, label)
                for value, label in Attachment.KIND_CHOICES
                if value in ADJUSTMENT_KINDS
            ],
            "invoices": [],
        },
    )


def _attachment_context(item):
    """侧边栏附件区上下文：文件类附件按类型分组，调整记录与可绑定发票单列。"""
    attachments = list(item.attachments.all())
    return {
        "attachment_groups": attachment_groups(item, attachments),
        "adjustments": [a for a in attachments if a.kind in ADJUSTMENT_KINDS],
        "file_attachment_count": sum(1 for a in attachments if a.kind not in ADJUSTMENT_KINDS),
        "invoices": [a for a in attachments if a.kind == Attachment.KIND_INVOICE],
        "attachment_kinds": [
            (value, label) for value, label in Attachment.KIND_CHOICES if value in FILE_KINDS
        ],
        "adjustment_kinds": [
            (value, label) for value, label in Attachment.KIND_CHOICES if value in ADJUSTMENT_KINDS
        ],
    }


def _split_context(item, can_edit):
    """侧边栏拆分入口：仅未上报批次、可编辑条目且至少两张发票时出现。"""
    if not can_edit or item.batch.is_submitted or item.shared_payment_group:
        return {"can_split": False}
    adjustments = {}
    invoices = []
    for attachment in item.attachments.all():
        if attachment.kind == Attachment.KIND_INVOICE:
            invoices.append(attachment)
        elif attachment.kind in ADJUSTMENT_KINDS and attachment.invoice_id:
            adjustments[attachment.invoice_id] = adjustments.get(
                attachment.invoice_id, Decimal("0.00")
            ) + adjustment_signed(attachment)
    for invoice in invoices:
        delta = adjustments.get(invoice.pk)
        if not delta:
            invoice.adjustment_label = ""
        elif delta < 0:
            invoice.adjustment_label = f"含优惠 {-delta}"
        else:
            invoice.adjustment_label = f"含扣款 {delta}"
    return {
        "can_split": len(invoices) >= 2,
        "split_invoices": invoices,
        "categories": Category.objects.all(),
    }


def _shared_payment_context(request, item, can_edit):
    """侧边栏合付组区：组内条目与合计、可勾选加入的候选条目。"""
    return {
        "shared_payment_group": payment_groups.summary(item) if item.shared_payment_group else None,
        "payment_group_candidates": payment_groups.candidates(item, request.user)
        if can_edit
        else [],
    }


@login_required
def item_update(request, pk):  # noqa: C901
    item = get_object_or_404(Item.objects.select_related("batch__group"), pk=pk)
    _owned_item(request, item)
    _reject_content_locked(item)
    if request.method == "POST":
        with transaction.atomic():
            # 锁批次与条目后重做检查：上报与保存交错时以锁内状态为准
            item = settlement.lock_item(item)
            _owned_item(request, item)
            _reject_content_locked(item)
            previous_status = item.status  # 表单校验会把 cleaned_data 写回实例，旧状态须提前取
            stored_amounts = {
                name: getattr(item, name) for name in ("actual_amount", "invoice_amount")
            }
            form = ItemPanelForm(
                request.POST,
                request.FILES,
                instance=item,
                staff=request.user.is_staff,
                frozen=item.batch.is_submitted,
                review_separate=request.user.is_staff and _is_fetch(request),
                submitter=request.user,
            )
            attachments, errors = _collect_new_attachments(request)
            adjustments, adjustment_errors = _collect_adjustments(request, item)
            errors.extend(adjustment_errors)
            if not payment_side_present(item, extra=attachments):
                errors.append(MISSING_PAYMENT_SIDE)
            if form.is_valid() and not errors:
                if (form.cleaned_data.get("version") or "") != item.updated_at.isoformat():
                    message = "条目已被他人修改，请关闭后重新打开编辑"
                    if _is_fetch(request):
                        return JsonResponse({"error": message}, status=409)
                    messages.error(request, message)
                    return redirect("board")
                before = attachment_entries(item)
                existing = list(item.attachments.all())
                comment, comment_error = review.review_comment(
                    form.cleaned_data.get("review_comment"),
                    form.cleaned_data.get("status", previous_status) != previous_status,
                )
                gate_error = None
                if form.cleaned_data.get("status") == Item.STATUS_APPROVED:
                    # 侧边栏整页保存同样能把条目置为已通过：与审核入口同一闸口（#169）
                    gate_error = _panel_approval_gate_error(
                        request.user, item, item.title, existing + attachments + adjustments
                    )
                if comment_error:
                    form.add_error("review_comment", comment_error)
                elif gate_error:
                    form.add_error(None, gate_error)
                else:
                    item = form.save(commit=False)
                    edited = {
                        name
                        for name in ("actual_amount", "invoice_amount")
                        if request.POST.get(f"{name}_edited") == "1"
                        or form.cleaned_data.get(name) != stored_amounts[name]
                    }
                    new_kinds = {a.kind for a in attachments if a.amount is not None}
                    previous_invoice, previous_actual = amount_totals(existing)
                    _backfill_item_amounts(
                        item,
                        existing + attachments,
                        actual="actual_amount" not in edited
                        and _amount_was_derived(stored_amounts["actual_amount"], previous_actual)
                        and bool(new_kinds.intersection(AMOUNT_KINDS_ACTUAL)),
                        invoice="invoice_amount" not in edited
                        and _amount_was_derived(stored_amounts["invoice_amount"], previous_invoice)
                        and Attachment.KIND_INVOICE in new_kinds,
                    )
                    mark_attachments(
                        item,
                        before + [attachment_entry(a) for a in attachments + adjustments],
                        before,
                    )
                    mark_comment(item, comment)
                    item.save(
                        update_fields=[name for name in PANEL_ITEM_FIELDS if name in form.fields]
                        + ["updated_at"]
                    )
                    # 附件文件随保存落盘，事务不覆盖存储，回滚时回收（#170）
                    with cleanup_files_on_error(attachments + adjustments):
                        for attachment in attachments + adjustments:
                            attachment.item = item
                            attachment.save()
                    if _is_fetch(request):
                        return JsonResponse({"ok": True, "warnings": check_item(item)})
                    for warning in check_item(item):
                        messages.warning(request, warning)
                    messages.success(request, "已更新。")
                    return redirect("board")
            for error in errors:
                form.add_error(None, error)
            if _is_fetch(request):
                return JsonResponse({"error": _first_error(form, errors)}, status=400)
    else:
        form = ItemPanelForm(
            instance=item,
            staff=request.user.is_staff,
            frozen=item.batch.is_submitted,
            submitter=request.user,
        )
    logs = list(item.audit_logs.all())
    return render(
        request,
        "core/item_panel.html",
        {
            "form": form,
            "item": item,
            "is_create": False,
            "can_edit": not item_content_locked(item),
            "is_staff": request.user.is_staff,
            "audit_logs": logs,
            "latest_review": _latest_review(logs),
            **_attachment_context(item),
            "warnings": check_item(item),
            **_panel_settlement_context(request, item),
            **_split_context(item, not item_content_locked(item)),
            **_shared_payment_context(request, item, not item_content_locked(item)),
            "split_group": splitting.summary(item) if item.split_group else None,
        },
    )


@login_required
def item_panel(request, pk):
    """条目侧边栏片段：登录即可看（含附件与留痕），编辑控件限上传者/staff。"""
    item = get_object_or_404(
        Item.objects.select_related("owner", "category", "batch__group"), pk=pk
    )
    if not can_view_item(request.user, item):
        raise PermissionDenied("无权查看该条目")
    can_edit = can_edit_item_content(request.user, item)
    can_review = can_review_item(request.user, item) and not item.batch.is_submitted
    logs = list(item.audit_logs.all())
    context = {
        "item": item,
        "is_create": False,
        "can_edit": can_edit,
        "can_review": can_review,
        "is_staff": request.user.is_staff,
        "audit_logs": logs,
        "latest_review": _latest_review(logs),
        **_attachment_context(item),
        "warnings": check_item(item),
        **_panel_settlement_context(request, item),
        **_split_context(item, can_edit),
        **_shared_payment_context(request, item, can_edit),
        "split_group": splitting.summary(item) if item.split_group else None,
    }
    if can_edit:
        context["form"] = ItemPanelForm(
            instance=item,
            staff=request.user.is_staff,
            frozen=item.batch.is_submitted,
            review_separate=can_review,
            submitter=request.user,
        )
    return render(request, "core/item_panel.html", context)


@login_required
@require_POST
def item_payment_group(request, pk):
    """合付组增删：把条目与勾选条目标为共用同一笔付款凭证（未上报批次）。"""
    item = get_object_or_404(Item.objects.select_related("batch__group"), pk=pk)
    if not can_view_item(request.user, item):
        raise PermissionDenied("无权查看该条目")
    if request.POST.get("action") == "leave":
        error = payment_groups.leave(item, request.user)
    else:
        wanted = {
            pk_value
            for pk_value in (_pk_value(value) for value in request.POST.getlist("member"))
            if pk_value is not None and pk_value != item.pk
        }
        others = list(
            Item.objects.select_related("batch__group").filter(pk__in=wanted) if wanted else []
        )
        if not others:
            error = "请勾选与本条共用同一笔付款凭证的条目"
        elif len(others) != len(wanted):
            error = "所选条目不存在"
        else:
            error = payment_groups.join(item, others, request.user)
    if error:
        return JsonResponse({"error": error}, status=400)
    item.refresh_from_db()
    return JsonResponse({"ok": True, "warnings": check_item(item)})


@login_required
@require_POST
def item_advice(request, pk):
    """按需生成校验修正建议：只读本条目白名单字段，不写数据（ADR-0033）。"""
    item = get_object_or_404(Item.objects.select_related("category", "batch__group"), pk=pk)
    if not can_view_item(request.user, item):
        raise PermissionDenied("无权查看该条目")
    if not advice.enabled():
        return JsonResponse({"error": "识别服务未配置，暂不提供建议"}, status=503)
    warnings = check_item(item)
    if not warnings:
        return JsonResponse({"error": "当前条目没有需要修正的警告"}, status=400)
    try:
        text = advice.ask(item, warnings)
    except advice.AdviceError as exc:
        return JsonResponse({"error": str(exc)}, status=502)
    return JsonResponse({"advice": text})


def _approval_gate_error(user, target):
    """置为已通过前的闸口：单号判重与缺付款凭证。返回错误响应，通过返回 None。"""
    blocker = review.approval_blocker(user, target)
    if blocker is None:
        return None
    return JsonResponse({"error": blocker}, status=400)


def _review_targets(user, item, status, raw_comment, apply_group):
    """审核当前条目或整个拆分组。返回 (错误响应, 组内警告)；任一目标不满足则整组不更新。"""
    targets = splitting.group_items(item) if apply_group else [item]
    with transaction.atomic():
        locked = {
            target.pk: settlement.lock_item(target)
            for target in sorted(targets, key=lambda x: x.pk)
        }
        for target in locked.values():
            if not can_review_item(user, target):
                return JsonResponse({"error": f"无权审核《{target.title}》"}, status=403), []
            if target.batch.is_submitted:
                return JsonResponse({"error": "已上报批次不可审核"}, status=403), []
        if status not in STATUS_FILTERS:
            return JsonResponse({"error": "状态无效"}, status=400), []
        changed = any(target.status != status for target in locked.values())
        comment, error = review.review_comment(raw_comment, changed)
        if error:
            return JsonResponse({"error": error}, status=400), []
        if status == Item.STATUS_APPROVED:
            for target in locked.values():
                error = _approval_gate_error(user, target)
                if error is not None:
                    return error, []
        warnings = []
        # 拆分组整组只算一次单号判重，逐条传入结果（#172）
        hits_by_pk = duplicate_number_hits_for(list(locked.values()))
        for target in locked.values():
            target.status = status
            mark_comment(target, comment)
            target.save(update_fields=["status", "updated_at"])
            warnings.extend(check_item(target, duplicate_hits=hits_by_pk.get(target.pk, [])))
        return None, warnings


@login_required
@require_POST
def item_review(request, pk):
    """批次创建者或管理员审核条目状态，审核意见必填；可整组应用到拆分组。"""
    item = get_object_or_404(Item.objects.select_related("batch__group"), pk=pk)
    status = request.POST.get("status")
    error, _ = _review_targets(
        request.user,
        item,
        status,
        request.POST.get("comment"),
        request.POST.get("apply_group") == "1",
    )
    if error is not None:
        return error
    return JsonResponse({"ok": True})


@login_required
@require_POST
def item_bulk_review(request):  # noqa: C901
    """批量审核通过：逐条按单条审核口径判定，不可改动的条目跳过并列出原因。"""
    try:
        payload = _json_payload(request)
    except ValueError as exc:
        return JsonResponse({"error": str(exc)}, status=400)
    ids = payload.get("ids")
    if not isinstance(ids, list) or not ids:
        return JsonResponse({"error": "请选择要审核的条目"}, status=400)
    if not all(isinstance(pk, int) and not isinstance(pk, bool) for pk in ids):
        return JsonResponse({"error": "条目编号格式不正确"}, status=400)
    ids = list(dict.fromkeys(ids))
    comment, error = review.review_comment(payload.get("comment"), True)
    if error:
        return JsonResponse({"error": error}, status=400)

    with transaction.atomic():
        # 锁序与现有批量操作一致：批次按 id 排序加锁，再锁条目并复查
        batch_ids = sorted(
            Item.objects.filter(pk__in=ids).values_list("batch_id", flat=True).distinct()
        )
        for batch_id in batch_ids:
            Batch.objects.select_for_update().get(pk=batch_id)
        locked = {
            obj.pk: obj
            for obj in Item.objects.select_related("batch")
            .prefetch_related("attachments")
            .select_for_update()
            .filter(pk__in=ids)
        }
        if any(item.batch.is_submitted for item in locked.values()):
            return JsonResponse({"error": "已上报批次不可审核"}, status=403)
        skipped = []
        eligible = []
        for pk in ids:
            item = locked.get(pk)
            if item is None:
                skipped.append({"id": pk, "title": f"条目 #{pk}", "reason": "条目不存在或已被删除"})
                continue
            if not can_review_item(request.user, item):
                # 无权查看的条目不返回标题，避免越权请求枚举条目信息
                title = item.title if can_view_item(request.user, item) else f"条目 #{pk}"
                skipped.append({"id": pk, "title": title, "reason": "无权审核"})
                continue
            if item.status != Item.STATUS_PENDING:
                skipped.append({"id": pk, "title": item.title, "reason": "当前状态不是待审核"})
                continue
            eligible.append(item)
        hits_by_pk = duplicate_number_hits_for(eligible)
        approved = []
        for item in eligible:
            hits = hits_by_pk.get(item.pk, [])
            if hits:
                skipped.append(
                    {
                        "id": item.pk,
                        "title": item.title,
                        "reason": review.duplicate_review_reason(hits, request.user),
                    }
                )
                continue
            if missing_payment_side(item):
                skipped.append(
                    {
                        "id": item.pk,
                        "title": item.title,
                        "reason": f"{MISSING_PAYMENT_SIDE}，无法通过审核",
                    }
                )
                continue
            approved.append(item)
        if not approved:
            return JsonResponse(
                {"error": "所选条目中没有可审核的待审核条目", "skipped": skipped},
                status=400,
            )
        for item in approved:
            item.status = Item.STATUS_APPROVED
            mark_comment(item, comment)
            item.save(update_fields=["status", "updated_at"])
    return JsonResponse({"ok": True, "approved": len(approved), "skipped": skipped})


@login_required
@require_POST
def item_field_update(request, pk):  # noqa: C901
    """表格行内单字段保存。条目字段限上传者/管理员，审核状态限批次创建者、发票管理员或管理员。"""
    item = get_object_or_404(Item.objects.select_related("batch__group"), pk=pk)
    try:
        payload = _json_payload(request)
    except ValueError as exc:
        return JsonResponse({"error": str(exc)}, status=400)
    field = payload.get("field")
    value = payload.get("value")

    student_fields = {"title", "category", "actual_amount", "invoice_amount"}
    if field not in student_fields | {"status", "owner", "payer"}:
        return JsonResponse({"error": "不允许修改的字段"}, status=400)
    if field == "status":
        error, warnings = _review_targets(
            request.user,
            item,
            value,
            payload.get("comment"),
            bool(payload.get("apply_group")),
        )
        if error is not None:
            return error
        data = {"ok": True, "warnings": warnings}
        data.update(_board_summary_payload(request, item, payload.get("context")))
        return JsonResponse(data)
    try:
        with transaction.atomic():
            # 锁批次与条目后重做权限与冻结检查：交错保存与上报以锁内状态为准
            item = settlement.lock_item(item)
            if field in student_fields:
                _owned_item(request, item)
                _reject_content_locked(item)
            else:
                if not request.user.is_staff:
                    raise PermissionDenied("只有管理员可以修改付款人")
                _reject_submitted(item)

            if field == "title":
                item.title = str(value or "").strip()[:200]
            elif field == "category":
                category = Category.objects.filter(pk=_pk_value(value)).first()
                if category is None:
                    return JsonResponse({"error": "类别无效"}, status=400)
                item.category = category
                item.position = Item.next_position()  # 行内改类别：落到目标类别末尾
            elif field in ("actual_amount", "invoice_amount"):
                try:
                    setattr(item, field, plan_decimal(value, "金额"))
                except ValueError as exc:
                    return JsonResponse({"error": str(exc)}, status=400)
            else:  # owner / payer
                owner = User.objects.filter(pk=_pk_value(value), is_active=True).first()
                if owner is None:
                    return JsonResponse({"error": "付款人无效"}, status=400)
                item.owner = owner
                item.payer_name = _user_label(owner)[:100]
            if field in ("actual_amount", "invoice_amount"):
                item.full_clean()
            else:
                # 行内单字段保存：历史负数金额行改其他字段不被拦下，金额经侧边栏或行内改成非负
                item.full_clean(exclude=["actual_amount", "invoice_amount"])
            item.save(update_fields=FIELD_UPDATE_FIELDS[field] + ["updated_at"])
    except ValidationError as exc:
        message = exc.message_dict and next(iter(exc.message_dict.values()))[0] or exc.messages[0]
        return JsonResponse({"error": message}, status=400)
    data = {"ok": True, "warnings": check_item(item)}
    if field in ("actual_amount", "invoice_amount"):
        # 行内回填与首次渲染同源：金额由 DecimalField 格式化成两位小数
        amount = getattr(item, field)
        data["value"] = "" if amount is None else format(amount, ".2f")
    data.update(_board_summary_payload(request, item, payload.get("context")))
    return JsonResponse(data)


def _board_summary_payload(request, item, context):
    """行内保存响应携带的统计卡与导出序号映射；前端局部更新不再重取整页（#175）。

    context 是前端传来的看板筛选参数（status/category/payer/q/settlement），
    缺省或无效时返回空 dict，前端保持既有统计不动。
    """
    if not isinstance(context, dict):
        return {}
    batch = item.batch
    items = _board_items(batch)
    group_ids = {group.pk for group in accessible_groups(request.user)}
    can_review = can_review_batch(request.user, batch) and not batch.is_submitted
    can_assign = can_assign_payer(request.user, batch.group)
    rows, summary, seq_by_pk, _payer_filters, _payer_accounts = _board_rows_and_summary(
        request.user,
        batch,
        items,
        can_review_current=can_review,
        can_assign_current=can_assign,
        group_ids=group_ids,
    )
    rows, _filtered = _filter_board_rows(
        rows,
        summary,
        {str(key): str(value) for key, value in context.items()},
    )
    summary["actual_total"] = format(summary["actual_total"], ".2f")
    summary["invoice_total"] = format(summary["invoice_total"], ".2f")
    return {
        "summary": summary,
        "seq_by_pk": {str(pk): seq for pk, seq in seq_by_pk.items()},
    }


@login_required
@require_POST
def item_reorder(request):  # noqa: C901
    """staff 拖拽调序：order 必须恰为该类别下当前批次的全部条目。"""
    if not request.user.is_staff:
        raise PermissionDenied("只有管理员可以调整顺序")
    try:
        payload = _json_payload(request)
    except ValueError as exc:
        return JsonResponse({"error": str(exc)}, status=400)
    order = payload.get("order")
    category = Category.objects.filter(pk=_pk_value(payload.get("category"))).first()
    if category is None or not isinstance(order, list) or not order:
        return JsonResponse({"error": "参数无效"}, status=400)
    pks = []
    for pk in order:
        if not isinstance(pk, int) or isinstance(pk, bool):
            return JsonResponse({"error": "order 元素必须是条目 id"}, status=400)
        pks.append(pk)
    if len(set(pks)) != len(pks):
        return JsonResponse({"error": "order 存在重复条目"}, status=400)
    head_batch = Item.objects.filter(pk__in=pks).values_list("batch_id", flat=True).first()
    if head_batch is None:
        return JsonResponse({"error": "order 含不存在的条目"}, status=400)
    with transaction.atomic():
        # 锁批次行后重读条目并复查：调序与上报交错时以锁内状态为准
        Batch.objects.select_for_update().get(pk=head_batch)
        items = {obj.pk: obj for obj in Item.objects.select_for_update().filter(pk__in=pks)}
        if len(items) != len(pks):
            return JsonResponse({"error": "order 含不存在的条目"}, status=400)
        if any(obj.batch.is_submitted for obj in items.values()):
            return JsonResponse({"error": "已上报批次不可调整顺序"}, status=403)
        if any(obj.category_id != category.pk for obj in items.values()):
            return JsonResponse({"error": "order 含跨类别的条目"}, status=400)
        batch_id = next(iter(items.values())).batch_id
        expected = set(
            Item.objects.filter(batch_id=batch_id, category=category).values_list("pk", flat=True)
        )
        if set(pks) != expected:
            return JsonResponse({"error": "order 必须覆盖该类别下的全部条目"}, status=400)
        position = Item.next_position()
        for pk in pks:
            item = items[pk]
            item.position = position
            item.save(update_fields=["position"])
            position += 1
    return JsonResponse({"ok": True})


@login_required
@require_POST
def item_delete(request, pk):
    item = get_object_or_404(Item, pk=pk)
    targets = _split_group_targets([item])
    blocker = _unit_delete_blocker(request.user, targets)
    if blocker:
        return _delete_denied(request, blocker)
    with transaction.atomic():
        # 锁批次与条目后复查，上报与删除交错时以锁内状态为准
        item = settlement.lock_item(item)
        targets = _split_group_targets([item])
        for batch_id in sorted({target.batch_id for target in targets} - {item.batch_id}):
            Batch.objects.select_for_update().get(pk=batch_id)
        locked = {
            obj.pk: obj
            for obj in Item.objects.select_related("batch")
            .select_for_update()
            .filter(pk__in=[target.pk for target in targets])
        }
        if len(locked) != len(targets):
            return _delete_denied(request, "组内条目已被删除，请刷新后重试")
        targets = [locked[target.pk] for target in targets]
        blocker = _unit_delete_blocker(request.user, targets)
        if blocker:
            return _delete_denied(request, blocker)
        for target in targets:
            _delete_item(target)
    if _is_fetch(request):
        return JsonResponse({"ok": True, "deleted": len(targets)})
    messages.success(request, f"已删除 {len(targets)} 条。")
    return redirect("board")


@login_required
@require_POST
def item_bulk_delete(request):  # noqa: C901
    """批量删除：补全拆分组后逐单元校验，任一不可删整批拒绝。"""
    try:
        payload = json.loads(request.body or "{}")
    except ValueError:
        return JsonResponse({"error": "请求格式不正确"}, status=400)
    ids = payload.get("ids") if isinstance(payload, dict) else None
    if not isinstance(ids, list) or not ids:
        return JsonResponse({"error": "请选择要删除的条目"}, status=400)
    if not all(isinstance(pk, int) and not isinstance(pk, bool) for pk in ids):
        return JsonResponse({"error": "条目编号格式不正确"}, status=400)
    ids = list(dict.fromkeys(ids))

    items = Item.objects.select_related("batch").in_bulk(ids)
    missing = [pk for pk in ids if pk not in items]
    if missing:
        return JsonResponse(
            {"error": f"有 {len(missing)} 条条目不存在或已被删除，请刷新后重试"},
            status=400,
        )
    # 选中拆分组任意一条即整组删除，先补全同组条目再统一校验
    targets = _split_group_targets(list(items.values()))
    ids = [target.pk for target in targets]
    group_ids = None
    if not request.user.is_staff:
        group_ids = set(request.user.groups.values_list("pk", flat=True))
    blockers = _unit_blockers(request.user, targets, group_ids)
    if blockers:
        detail = "；".join(f"{reason}（共 {count} 条）" for reason, count in blockers.items())
        return JsonResponse({"error": detail}, status=403)

    with transaction.atomic():
        # 涉及的批次按 id 排序加锁后重读条目并复查，锁序恒为批次在前
        locked_batch_ids = {target.batch_id for target in targets}
        for batch_id in sorted(locked_batch_ids):
            Batch.objects.select_for_update().get(pk=batch_id)
        # 批次锁内重新展开：预检查与加锁之间可能有同组条目被拆分出来
        expanded = _split_group_targets(targets)
        for batch_id in sorted({target.batch_id for target in expanded} - locked_batch_ids):
            Batch.objects.select_for_update().get(pk=batch_id)
        ids = [target.pk for target in expanded]
        locked_items = {
            obj.pk: obj
            for obj in Item.objects.select_related("batch").select_for_update().filter(pk__in=ids)
        }
        if len(locked_items) != len(ids):
            return JsonResponse({"error": "有条目已被删除，请刷新后重试"}, status=400)
        locked_targets = [locked_items[pk] for pk in ids]
        blockers = _unit_blockers(request.user, locked_targets, group_ids)
        if blockers:
            detail = "；".join(f"{reason}（共 {count} 条）" for reason, count in blockers.items())
            return JsonResponse({"error": detail}, status=403)
        for target in locked_targets:
            _delete_item(target)
    return JsonResponse({"ok": True, "deleted": len(ids)})


def _split_group_targets(items):
    """补全拆分组：选中组内任一条都按整组处理，返回按主键排序去重的条目。"""
    found = {item.pk: item for item in items}
    groups = {item.split_group for item in items if item.split_group}
    if groups:
        for member in Item.objects.select_related("batch").filter(split_group__in=groups):
            found.setdefault(member.pk, member)
    return [found[pk] for pk in sorted(found)]


def _delete_units(items):
    """按拆分组归并待删条目，组内成员共用一个校验单元。"""
    units = []
    groups = {}
    for item in items:
        if item.split_group:
            groups.setdefault(item.split_group, []).append(item)
        else:
            units.append([item])
    units.extend(groups.values())
    return units


def _item_delete_blocker(user, item, group_ids=None):
    """单条与批量删除共用：返回不可删原因，可删返回 None。"""
    if not can_edit_item(user, item, group_ids):
        return "只能删除自己的条目"
    if item.batch.is_submitted:
        return "已上报批次不可修改"
    return None


def _delete_denied(request, reason):
    """行内删除用 JSON 返回原因；整页请求仍走 403 页面。"""
    if _is_fetch(request):
        return JsonResponse({"error": reason}, status=403)
    raise PermissionDenied(reason)


def _unit_delete_blocker(user, unit, group_ids=None):
    """拆分组整组校验：组内任一条不可删即整组拒绝，并指出是哪一条。

    明细只对可见条目返回，避免越权请求枚举条目编号读出他人条目标题。
    """
    for item in unit:
        reason = _item_delete_blocker(user, item, group_ids)
        if reason:
            if len(unit) > 1 and can_view_item(user, item):
                return f"组内条目「{item.title}」不可删除：{reason}"
            return reason
    return None


def _unit_blockers(user, items, group_ids=None):
    """逐单元统计不可删原因，供批量入口整批拒绝。"""
    blockers = {}
    for unit in _delete_units(items):
        reason = _unit_delete_blocker(user, unit, group_ids)
        if reason:
            blockers[reason] = blockers.get(reason, 0) + len(unit)
    return blockers


def _reject_split_locked(item):
    """拆分只对未上报、未归档批次开放。"""
    if item.batch.is_submitted or item.batch.is_archived:
        raise PermissionDenied("已上报或已归档批次不可拆分")


def _reject_shared_payment_split(item):
    """合付组已按组共享支付，先移出再拆分，避免两种组叠加。"""
    if item.shared_payment_group:
        raise PermissionDenied("该条目在合付组中，请先移出合付组再拆分")


def _split_invoices(request, item):
    """拆分请求里选中的发票附件。返回 (附件列表, 错误文案)。"""
    pks = []
    for value in request.POST.getlist("invoices"):
        pk = _pk_value(value)
        if pk is None:
            return None, "请选择要移出的发票"
        pks.append(pk)
    pks = list(dict.fromkeys(pks))
    invoices = {
        attachment.pk: attachment
        for attachment in item.attachments.all()
        if attachment.kind == Attachment.KIND_INVOICE
    }
    if not pks:
        return None, "请选择要移出的发票"
    if any(pk not in invoices for pk in pks):
        return None, "所选附件不是本条目的发票"
    if len(pks) >= len(invoices):
        return None, "至少保留一张发票在原条目"
    return [invoices[pk] for pk in pks], None


def _split_share(total, selected_total, invoice_total):
    """按发票净额比例分摊实付款，保留两位小数，尾差落在金额较大的一侧。

    净额缺失或为 0 时无法分摊，返回 None，由调用方要求手填或退回按票面金额分摊。
    """
    if invoice_total <= 0 or selected_total <= 0:
        return None
    rest_total = invoice_total - selected_total
    if selected_total >= rest_total:
        # 新条目是金额较大的一侧：另一侧四舍五入，尾差留在新条目
        rest_share = (total * rest_total / invoice_total).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP
        )
        return (total - rest_share).quantize(Decimal("0.01"))
    share = (total * selected_total / invoice_total).quantize(
        Decimal("0.01"), rounding=ROUND_HALF_UP
    )
    return share.quantize(Decimal("0.01"))


@login_required
@require_POST
def item_split(request, pk):  # noqa: C901
    """把一张或多张发票移到新条目。两条目共享 split_group，金额按组核对（未上报批次）。"""
    item = get_object_or_404(Item.objects.select_related("batch__group"), pk=pk)
    _owned_item(request, item)
    _reject_content_locked(item)
    _reject_split_locked(item)
    _reject_shared_payment_split(item)
    with transaction.atomic():
        item = settlement.lock_item(item)
        _owned_item(request, item)
        _reject_content_locked(item)
        _reject_split_locked(item)
        _reject_shared_payment_split(item)
        if not payment_side_present(item):
            return _panel_error(request, MISSING_PAYMENT_SIDE)
        selected, error = _split_invoices(request, item)
        if error:
            return _panel_error(request, error)
        title = (request.POST.get("title") or "").strip()[:200]
        if not title:
            return _panel_error(request, "请填写新条目的明细")
        category = Category.objects.filter(pk=_pk_value(request.POST.get("category"))).first()
        if category is None:
            return _panel_error(request, "类别无效")

        invoices = [
            attachment
            for attachment in item.attachments.all()
            if attachment.kind == Attachment.KIND_INVOICE
        ]
        adjustments = [
            attachment
            for attachment in item.attachments.all()
            if attachment.kind in ADJUSTMENT_KINDS
        ]
        selected_total = sum(
            (attachment.amount or Decimal("0.00") for attachment in selected), Decimal("0.00")
        )
        invoice_total = sum(
            (attachment.amount or Decimal("0.00") for attachment in invoices), Decimal("0.00")
        )
        selected_pks = [attachment.pk for attachment in selected]
        selected_pk_set = set(selected_pks)
        # 绑定到被移出发票的调整随发票移动，未绑定的留在原条目
        moved_adjustments = [
            attachment for attachment in adjustments if attachment.invoice_id in selected_pk_set
        ]
        selected_net = selected_total + sum(
            (adjustment_signed(attachment) for attachment in moved_adjustments),
            Decimal("0.00"),
        )
        total_net = invoice_total + sum(
            (adjustment_signed(attachment) for attachment in adjustments), Decimal("0.00")
        )
        raw_amount = request.POST.get("actual_amount")
        if raw_amount in (None, ""):
            share = _split_share(item.actual_amount, selected_net, total_net)
            if share is None:
                # 调整让净额不可分时退回票面金额比例，不改变既有可提交路径
                share = _split_share(item.actual_amount, selected_total, invoice_total)
            if share is None:
                return _panel_error(request, "所选发票缺少金额，无法按比例分摊，请填写实付款")
        else:
            try:
                share = plan_decimal(raw_amount, "实付款")
            except ValueError as exc:
                return _panel_error(request, str(exc))
        if share is None or share < 0 or share > item.actual_amount:
            return _panel_error(request, "新条目实付款应介于 0 与原条目实付款之间")

        group = item.split_group or uuid.uuid4().hex
        before = attachment_entries(item)
        new_item = Item(
            owner=item.owner,
            payer_name=item.payer_name,
            uploaded_by=item.uploaded_by,
            title=title,
            category=category,
            actual_amount=share,
            invoice_amount=selected_total,
            status=Item.STATUS_PENDING,
            batch=item.batch,
            position=Item.next_position(),
            split_group=group,
        )
        # 创建留痕取注入的附件快照：附件在创建后才移动，信号默认看不到它们
        mark_attachments(
            new_item,
            [attachment_entry(a) for a in selected + moved_adjustments],
            [],
        )
        new_item.save()
        Attachment.objects.filter(pk__in=selected_pks).update(item=new_item)
        if moved_adjustments:
            Attachment.objects.filter(
                pk__in=[attachment.pk for attachment in moved_adjustments]
            ).update(item=new_item)
        item.actual_amount = (item.actual_amount - share).quantize(Decimal("0.01"))
        item.invoice_amount = (invoice_total - selected_total).quantize(Decimal("0.01"))
        item.split_group = group
        if item.status == Item.STATUS_APPROVED:
            item.status = Item.STATUS_PENDING
        mark_attachments(item, attachment_entries(item), before)
        item.save(
            update_fields=[
                "actual_amount",
                "invoice_amount",
                "status",
                "split_group",
                "updated_at",
            ]
        )
    if _is_fetch(request):
        return JsonResponse({"ok": True, "item": new_item.pk, "warnings": check_item(new_item)})
    messages.success(
        request, f"已拆分为两条目，共需实付 {item.actual_amount + share} 元，等待审核。"
    )
    return redirect(f"{reverse('board')}?batch={item.batch_id}")


def _category_blocker(user, item, group_ids=None):
    """批量改类别与行内改类别同权：上传者/管理员，且条目内容未冻结。"""
    if not can_edit_item(user, item, group_ids):
        return "只能修改自己的条目"
    if item_content_locked(item):
        return "已上报批次不可修改条目内容"
    return None


@login_required
@require_POST
def item_bulk_category(request):  # noqa: C901
    """批量改类别：全部可编辑才执行，改后落到目标类别中各自付款人的末尾。"""
    try:
        payload = _json_payload(request)
    except ValueError as exc:
        return JsonResponse({"error": str(exc)}, status=400)
    ids = payload.get("ids")
    if not isinstance(ids, list) or not ids:
        return JsonResponse({"error": "请选择要修改的条目"}, status=400)
    if not all(isinstance(pk, int) and not isinstance(pk, bool) for pk in ids):
        return JsonResponse({"error": "条目编号格式不正确"}, status=400)
    ids = list(dict.fromkeys(ids))
    category = Category.objects.filter(pk=_pk_value(payload.get("category"))).first()
    if category is None:
        return JsonResponse({"error": "类别无效"}, status=400)

    items = Item.objects.select_related("batch").in_bulk(ids)
    missing = [pk for pk in ids if pk not in items]
    if missing:
        return JsonResponse(
            {"error": f"有 {len(missing)} 条条目不存在或已被删除，请刷新后重试"}, status=400
        )
    group_ids = None
    if not request.user.is_staff:
        group_ids = set(request.user.groups.values_list("pk", flat=True))
    blockers = {}
    for pk in ids:
        blocker = _category_blocker(request.user, items[pk], group_ids)
        if blocker:
            blockers[blocker] = blockers.get(blocker, 0) + 1
    if blockers:
        detail = "；".join(f"{reason} {count} 条" for reason, count in blockers.items())
        return JsonResponse({"error": detail}, status=403)

    with transaction.atomic():
        # 与调序、删除一致的锁序：批次按 id 排序加锁，再锁条目并复查
        for batch_id in sorted({item.batch_id for item in items.values()}):
            Batch.objects.select_for_update().get(pk=batch_id)
        locked = {obj.pk: obj for obj in Item.objects.select_for_update().filter(pk__in=ids)}
        if len(locked) != len(ids):
            return JsonResponse({"error": "有条目已被删除，请刷新后重试"}, status=400)
        for pk in ids:
            blocker = _category_blocker(request.user, locked[pk], group_ids)
            if blocker:
                return JsonResponse({"error": blocker}, status=403)
        position = Item.next_position()
        for pk in ids:
            locked[pk].category = category
            locked[pk].position = position
            locked[pk].save(update_fields=["category", "position", "updated_at"])
            position += 1
    return JsonResponse({"ok": True, "updated": len(ids)})


def _delete_item(item):
    """删除条目与附件行；附件文件在事务提交后回收磁盘（#170）。"""
    entries = attachment_entries(item)
    mark_attachments(item, entries, [])
    names = [entry["file"] for entry in entries if entry["file"]]
    storage = Attachment._meta.get_field("file").storage
    transaction.on_commit(lambda: [storage.delete(name) for name in names])
    item.delete()


def _batch_quota_message(user):
    tail = "请删除旧批次后再试" if user.is_staff else "请联系管理员清理旧批次"
    return f"你创建的批次已达上限（{MAX_BATCHES_PER_USER} 个），{tail}。"


@login_required
@require_POST
def batch_add(request):
    """新建批次。表单提交跳回看板；fetch 请求返回 JSON，供批量页页内建批。"""
    name = (request.POST.get("name") or "").strip()[:100]
    group = Group.objects.filter(pk=_pk_value(request.POST.get("group"))).first()
    fetch = _is_fetch(request)

    if group is None:
        return _panel_error(request, "请选择组")
    if not can_create_batch(request.user, group):
        raise PermissionDenied("无权在该组创建批次")
    if not name:
        return _panel_error(request, "批次名称不能为空")
    if Batch.objects.filter(group=group, name=name).exists():
        return _panel_error(request, f"组 {group.name} 下批次 {name} 已存在")
    with transaction.atomic():
        if batch_quota_reached(request.user):
            return _panel_error(request, _batch_quota_message(request.user))
        batch = Batch.objects.create(name=name, group=group, created_by=request.user)
    if fetch:
        label = _batch_option_label(batch, group_is_self_service(group))
        return JsonResponse({"batch": {"id": batch.pk, "name": batch.name, "label": label}})
    messages.success(request, f"已为组 {group.name} 创建批次 {name}")
    return redirect(f"{reverse('board')}?batch={batch.pk}")


@login_required
@require_POST
def batch_report(request, pk):
    """上报批次：管理员或自助组批次创建人执行，要求无待审核条目且至少一条已通过。"""
    batch = get_object_or_404(Batch, pk=pk)
    if not can_review_batch(request.user, batch):
        raise PermissionDenied("无权上报该批次")
    try:
        settlement.submit(batch, request.user)
    except settlement.BatchStateError as exc:
        messages.error(request, str(exc))
    else:
        messages.success(request, f"已上报批次 {batch.name}，条目内容已冻结")
    return redirect(f"{reverse('board')}?batch={batch.pk}")


@login_required
@require_POST
def batch_withdraw(request, pk):
    """撤回上报：仅管理员，且上报集合内没有任何结算记录。"""
    if not request.user.is_staff:
        raise PermissionDenied("只有管理员可以撤回上报")
    batch = get_object_or_404(Batch, pk=pk)
    try:
        settlement.withdraw(batch, request.user)
    except settlement.BatchStateError as exc:
        messages.error(request, str(exc))
    else:
        messages.success(request, f"已撤回批次 {batch.name} 的上报，条目恢复可编辑")
    return redirect(f"{reverse('board')}?batch={batch.pk}")


@login_required
@require_POST
def batch_unarchive(request, pk):
    """解除归档：仅管理员，纠错后再次结清会重新自动归档。"""
    if not request.user.is_staff:
        raise PermissionDenied("只有管理员可以解除归档")
    batch = get_object_or_404(Batch, pk=pk)
    try:
        settlement.unarchive(batch, request.user)
    except settlement.BatchStateError as exc:
        messages.error(request, str(exc))
    else:
        messages.success(request, f"已解除批次 {batch.name} 的归档")
    return redirect(f"{reverse('board')}?batch={batch.pk}")


@login_required
@require_POST
def item_settlement(request, pk):
    """更新条目结算：管理员确认到账与财务退回；上传者或管理员标记不再上报。"""
    item = get_object_or_404(Item.objects.select_related("batch"), pk=pk)
    if not can_view_item(request.user, item):
        raise PermissionDenied("无权查看该条目")
    status = request.POST.get("status", "")
    apply_group = request.POST.get("apply_group") == "1"
    targets = splitting.group_items(item) if apply_group else [item]
    if not all(can_settle_item(request.user, target, status) for target in targets):
        raise PermissionDenied("无权更新该条目的结算")
    paid_on = None
    if status == Item.SETTLEMENT_PAID:
        try:
            paid_on = settlement.parse_paid_on(request.POST.get("paid_on"))
        except settlement.BatchStateError as exc:
            return JsonResponse({"error": str(exc)}, status=400)
    try:
        if apply_group:
            settlement.set_settlement_group(
                targets,
                status,
                paid_on=paid_on,
                reason=request.POST.get("reason", ""),
                actor=request.user,
            )
        else:
            settlement.set_settlement(
                item,
                status,
                paid_on=paid_on,
                reason=request.POST.get("reason", ""),
                actor=request.user,
            )
    except settlement.BatchStateError as exc:
        return JsonResponse({"error": str(exc)}, status=400)
    item.refresh_from_db()
    return JsonResponse(
        {
            "ok": True,
            "settlement_status": item.settlement_status,
            "archived": item.batch.is_archived if item.batch_id else False,
        }
    )


@login_required
@require_POST
def item_bulk_settlement(request):  # noqa: C901
    """批量更新结算：整批校验后统一写入，拆分组按整组展开，最后只归档一次。"""
    try:
        payload = _json_payload(request)
    except ValueError as exc:
        return JsonResponse({"error": str(exc)}, status=400)
    ids = payload.get("ids")
    if not isinstance(ids, list) or not ids:
        return JsonResponse({"error": "请选择要更新结算的条目"}, status=400)
    if not all(isinstance(pk, int) and not isinstance(pk, bool) for pk in ids):
        return JsonResponse({"error": "条目编号格式不正确"}, status=400)
    ids = list(dict.fromkeys(ids))
    items = Item.objects.select_related("batch").in_bulk(ids)
    missing = [pk for pk in ids if pk not in items]
    if missing:
        return JsonResponse(
            {"error": f"有 {len(missing)} 条条目不存在或已被删除，请刷新后重试"},
            status=400,
        )
    targets = _split_group_targets(list(items.values()))
    if len({target.batch_id for target in targets}) != 1:
        return JsonResponse({"error": "批量结算只能处理同一批次的条目"}, status=400)
    status = payload.get("status")
    if not isinstance(status, str):
        status = ""
    if not all(can_settle_item(request.user, target, status) for target in targets):
        return JsonResponse({"error": "无权更新该条目的结算"}, status=403)
    paid_on = None
    if status == Item.SETTLEMENT_PAID:
        try:
            paid_on = settlement.parse_paid_on(payload.get("paid_on"))
        except settlement.BatchStateError as exc:
            return JsonResponse({"error": str(exc)}, status=400)

    def authorize(item):
        if not can_settle_item(request.user, item, status):
            raise PermissionDenied("无权更新该条目的结算")

    try:
        updated, archived = settlement.set_settlement_bulk(
            targets,
            status,
            paid_on=paid_on,
            reason=payload.get("reason", ""),
            actor=request.user,
            authorize=authorize,
        )
    except PermissionDenied as exc:
        return JsonResponse({"error": str(exc)}, status=403)
    except settlement.BatchStateError as exc:
        return JsonResponse({"error": str(exc)}, status=400)
    return JsonResponse({"ok": True, "updated": updated, "archived": archived})


@login_required
def file_serve(request, pk):
    attachment = get_object_or_404(Attachment.objects.select_related("item__batch"), pk=pk)
    if not can_view_item(request.user, attachment.item):
        raise PermissionDenied("无权查看该附件")
    if not attachment.file:
        raise Http404("该记录没有文件")
    if not attachment.file.storage.exists(attachment.file.name):
        logger.warning(
            "附件文件缺失：attachment=%s item=%s path=%s",
            attachment.pk,
            attachment.item_id,
            attachment.file.name,
        )
        raise Http404("附件文件不存在")
    return FileResponse(attachment.file.open("rb"), as_attachment=False)


@login_required
@require_POST
def attachment_update(request, pk):
    attachment = _owned_attachment(request, pk)
    item = attachment.item
    form = AttachmentForm(request.POST, instance=attachment)
    if form.is_valid():
        with transaction.atomic():
            # 锁批次与条目后重做检查，附件快照取自锁内对象
            item = settlement.lock_item(item)
            _owned_item(request, item)
            _reject_content_locked(item)
            if form.cleaned_data["kind"] not in Attachment.PAYMENT_SIDE_KINDS and not (
                payment_side_present(item, exclude_pk=attachment.pk)
            ):
                message = MISSING_PAYMENT_SIDE
                if _is_fetch(request):
                    return JsonResponse({"error": message}, status=400)
                messages.error(request, message)
                return redirect("board")
            old_kind, old_amount = Attachment.objects.filter(pk=attachment.pk).values_list(
                "kind", "amount"
            ).first() or (None, None)
            before = attachment_entries(item)
            previous_invoice, previous_actual = amount_totals(item.attachments.all())
            actual_derived = _amount_was_derived(item.actual_amount, previous_actual)
            invoice_derived = _amount_was_derived(item.invoice_amount, previous_invoice)
            form.save()
            changed = old_kind is not None and (
                old_kind != attachment.kind or old_amount != attachment.amount
            )
            actual_affected = changed and (
                (old_kind in AMOUNT_KINDS_ACTUAL and old_amount is not None)
                or (attachment.kind in AMOUNT_KINDS_ACTUAL and attachment.amount is not None)
            )
            invoice_affected = changed and (
                (old_kind == Attachment.KIND_INVOICE and old_amount is not None)
                or (attachment.kind == Attachment.KIND_INVOICE and attachment.amount is not None)
            )
            fields = _backfill_item_amounts(
                item,
                item.attachments.all(),
                actual=actual_affected and actual_derived,
                invoice=invoice_affected and invoice_derived,
            )
            mark_attachments(item, attachment_entries(item), before)
            item.save(update_fields=["updated_at"] + fields)
        if _is_fetch(request):
            return JsonResponse({"ok": True})
        messages.success(request, "附件已更新。")
    else:
        error = next(iter(form.errors.values()))[0]
        if _is_fetch(request):
            return JsonResponse({"error": f"附件保存失败：{error}"}, status=400)
        messages.error(request, f"附件保存失败：{error}")
    return redirect("board")


@login_required
@require_POST
def attachment_delete(request, pk):
    attachment = _owned_attachment(request, pk)
    item = attachment.item
    with transaction.atomic():
        # 锁批次与条目后重做检查，再删除，交错上报不会留下已上报批次的删除
        item = settlement.lock_item(item)
        _owned_item(request, item)
        _reject_content_locked(item)
        if attachment.kind in Attachment.PAYMENT_SIDE_KINDS and not payment_side_present(
            item, exclude_pk=attachment.pk
        ):
            message = MISSING_PAYMENT_SIDE
            if _is_fetch(request):
                return JsonResponse({"error": message}, status=400)
            messages.error(request, message)
            return redirect("board")
        before = attachment_entries(item)
        previous_invoice, previous_actual = amount_totals(item.attachments.all())
        actual_derived = _amount_was_derived(item.actual_amount, previous_actual)
        invoice_derived = _amount_was_derived(item.invoice_amount, previous_invoice)
        # 文件在事务提交后删除：回滚不留有行无文件，提交后回收磁盘（#170）
        transaction.on_commit(lambda: attachment.file.delete(save=False))
        attachment.delete()
        fields = _backfill_item_amounts(
            item,
            item.attachments.all(),
            actual=attachment.kind in AMOUNT_KINDS_ACTUAL
            and attachment.amount is not None
            and actual_derived,
            invoice=attachment.kind == Attachment.KIND_INVOICE
            and attachment.amount is not None
            and invoice_derived,
        )
        mark_attachments(item, attachment_entries(item), before)
        item.save(update_fields=["updated_at"] + fields)
    if _is_fetch(request):
        return JsonResponse({"ok": True})
    messages.success(request, "已删除附件。")
    return redirect("board")


@require_POST
@login_required
def prefill(request):
    upload = request.FILES.get("file")
    if upload is None:
        return JsonResponse({"error": "缺少 file 字段"}, status=400)
    kind = request.POST.get("kind", "")
    if kind not in FILE_KINDS:
        allowed = "、".join(FILE_KINDS)
        return JsonResponse({"error": f"kind 必须是 {allowed}"}, status=400)
    error = validate_upload(upload)
    if error:
        return JsonResponse({"error": error}, status=400)
    return JsonResponse(vision_prefill(upload.read(), upload.name, kind))


@require_POST
@login_required
def item_suggest(request):
    """条目侧边栏建议：按已识别的发票、支付记录与证明材料返回一条明细与类别建议。

    发票仍是兜底必备：没有发票记录时不建议。支付记录与证明材料只补充金额、
    日期与起终点，供交通明细拼出路线与日期。
    """
    try:
        payload = _json_payload(request)
        records = _parse_records(payload.get("records"))
    except ValueError as exc:
        return JsonResponse({"error": str(exc)}, status=400)
    invoices = [record for record in records if record.get("kind") == Attachment.KIND_INVOICE]
    suggestion = None
    if invoices:
        context = invoices + [
            record
            for record in records
            if record.get("kind") in SUGGEST_RECORD_KINDS
            and record.get("kind") != Attachment.KIND_INVOICE
        ]
        suggestion = field_suggestions([context[:MAX_SUGGEST_RECORDS]])[0]
    return JsonResponse({"suggestion": suggestion})


@login_not_required
@require_POST
def assistant_chat(request):
    """AI 助手问答：校验输入后代理模型请求，返回回复或可展示的错误。

    未登录返回 401 JSON，让前端展示重新登录入口。返回 302 会让 fetch 拿到
    登录页 HTML，无法区分登录失效与服务异常。
    """
    if not request.user.is_authenticated:
        return JsonResponse({"error": "登录状态已失效，请重新登录"}, status=401)
    if not assistant.configured():
        return JsonResponse({"error": "AI 助手未启用"}, status=403)
    try:
        payload = _json_payload(request)
        messages = assistant.normalize_messages(payload.get("messages"))
        page = assistant.normalize_page(payload.get("page", "board"))
    except ValueError as exc:
        return JsonResponse({"error": str(exc)}, status=400)
    try:
        reply = assistant.ask(messages, request.user, page)
    except assistant.AssistantError as exc:
        return JsonResponse({"error": str(exc)}, status=502)
    return JsonResponse({"reply": reply})


def _no_batch_message(user, group):
    """批量页当前组没有可提交批次时的提示，页面初始渲染与组切换端点共用。

    分支与文案对齐 _submission_batch_error：限制组里管理员代建的批次
    成员选不到，指引是调组设置而不是建批次。
    """
    if user.is_staff:
        return "该组没有可提交的未上报批次，请先创建批次。"
    if group_is_self_service(group):
        return "你还没有自己的批次，请先创建批次。"
    if group_limits_to_own_batches(group):
        return "该组未开启成员自助，成员无法创建自己的批次。请联系管理员开启成员自助或调整组设置"
    return "该组没有可提交的未上报批次，请联系管理员创建批次。"


def _group_batch_info(user, group, batches=None, selected_batch=None):
    """组的批量页信息：批次候选、切换后的预选批次、建批开关、缺批次提示。

    batches 传入页面已查好的候选列表，避免同一次请求查两遍。
    """
    batches = list(_selectable_batches(user, group)) if batches is None else batches
    show_creator = group_is_self_service(group)
    return {
        "group": {"id": group.pk, "name": group.name},
        "batches": [
            {"id": batch.pk, "name": batch.name, "label": _batch_option_label(batch, show_creator)}
            for batch in batches
        ],
        "selected_batch": selected_batch.pk if selected_batch is not None else None,
        "show_creator": show_creator,
        "can_create": can_create_batch(user, group),
        # 提交时付款人指定对全员开放，组信息始终携带付款人选项
        "payer_options": _payer_options(),
        "empty_message": "" if batches else _no_batch_message(user, group),
    }


def _batch_option_label(batch, show_creator):
    """批次下拉的展示文案：自助组带创建人，重名时便于区分。"""
    if show_creator and batch.created_by_id:
        creator = batch.created_by.get_full_name() or batch.created_by.username
        return f"{batch.name}（{creator}）"
    return batch.name


def _snapshot_target(user, groups, state):
    """配对会话快照记住的组与批次，用于与页面默认目标比较并提示差异。

    批次按当前可见范围取，快照里的批次在限制组里可能已不可见。
    """
    if not isinstance(state, dict):
        return None
    group_id = _pk_value(state.get("groupId"))
    batch_id = _pk_value(state.get("batchId"))
    group = next((item for item in groups if item.pk == group_id), None) if group_id else None
    if group is None or not batch_id:
        return None
    batch = visible_batches(user, [group]).filter(pk=batch_id).select_related("created_by").first()
    if batch is None:
        return None
    return {
        "group_id": group.pk,
        "group_name": group.name,
        "batch_id": batch.pk,
        "batch_label": _batch_option_label(batch, group_is_self_service(group)),
    }


def _restore_payload(user, groups):
    """TTL 内最近活跃配对会话的恢复数据：文件清单、配对状态与快照目标。"""
    if not vision.configured():
        return None
    session = staging.active_session(user.id)
    if session is None:
        return None
    state = staging.read_state(session)
    return {
        "session_id": session.name,
        "files": staging.session_files(session),
        "state": state,
        "target": _snapshot_target(user, groups, state),
    }


@login_required
def batch_create(request):
    """批量配对提交页：混合上传后依次识别、配对、确认创建。"""
    groups = list(accessible_groups(request.user))
    selected, target_batch = _batch_page_target(request, groups) if groups else (None, None)
    batch_choices = list(_selectable_batches(request.user, selected)) if selected else []
    return render(
        request,
        "core/batch_form.html",
        {
            "vision_configured": vision.configured(),
            "groups": groups,
            "selected_group": selected,
            "target_batch": target_batch,
            # 建批入口的渲染条件：只要任一可访问组里可建批就渲染，切组后按组隐藏
            "can_create_anywhere": any(can_create_batch(request.user, group) for group in groups),
            "default_payer_name": _user_label(request.user),
            "show_group_selector": len(groups) > 1,
            "group_info": (
                _group_batch_info(request.user, selected, batch_choices, target_batch)
                if selected
                else None
            ),
            "restore_payload": _restore_payload(request.user, groups),
            "categories": category_payloads(),
            "category_notes": category_help_text(),
            "max_files": staging.MAX_SESSION_FILES,
        },
    )


@require_GET
@login_required
def batch_batches(request):
    """组切换后的批次候选与组级开关，批量页不重载即可换组提交。"""
    group = Group.objects.filter(pk=_pk_value(request.GET.get("group"))).first()
    if group is None or not can_access_group(request.user, group):
        raise PermissionDenied("无权访问该组")
    groups = list(accessible_groups(request.user))
    selected_batch = _group_page_batch(request, groups, group)
    return JsonResponse(_group_batch_info(request.user, group, selected_batch=selected_batch))


@require_POST
@login_required
def batch_target(request):
    """记住批量页显式选定的组与批次，下次进入沿用（issue #130）。

    只接受完整目标；未选批次时不写入，避免半套选择改写默认组。
    """
    try:
        payload = _json_payload(request)
    except ValueError as exc:
        return JsonResponse({"error": str(exc)}, status=400)
    groups = list(accessible_groups(request.user))
    group = next((item for item in groups if item.pk == _pk_value(payload.get("group"))), None)
    if group is None:
        return JsonResponse({"error": "无权访问该组"}, status=403)
    batch = (
        _selectable_batches(request.user, group).filter(pk=_pk_value(payload.get("batch"))).first()
    )
    if batch is None:
        return JsonResponse({"error": "批次无效"}, status=400)
    request.session[BATCH_TARGET_SESSION_KEY] = {"group": group.pk, "batch": batch.pk}
    return JsonResponse({"ok": True})


@require_POST
@login_required
def batch_state_save(request):
    """保存批量页配对状态到会话元数据，刷新或重新进入时恢复。"""
    if len(request.body) > 1_000_000:
        return JsonResponse({"error": "配对状态过大"}, status=400)
    try:
        payload = _json_payload(request)
    except ValueError as exc:
        return JsonResponse({"error": str(exc)}, status=400)
    state = payload.get("state")
    if not isinstance(state, dict):
        return JsonResponse({"error": "state 必须是对象"}, status=400)
    try:
        session = staging.session_dir(payload.get("session_id"), request.user.id)
    except ValueError as exc:
        return JsonResponse({"error": str(exc)}, status=400)
    staging.save_state(session, state)
    return JsonResponse({"ok": True})


@require_GET
@login_required
def batch_file(request):
    """下发配对会话暂存文件（预览用），仅限会话归属用户。"""
    try:
        session = staging.session_dir(request.GET.get("session_id"), request.user.id)
        path = staging.file_path(session, request.GET.get("file_id"))
    except ValueError as exc:
        return JsonResponse({"error": str(exc)}, status=400)
    content_type = _STAGED_CONTENT_TYPES.get(path.suffix.lower(), "application/octet-stream")
    return FileResponse(path.open("rb"), content_type=content_type)


@require_POST
@login_required
def batch_delete(request):
    """删除配对会话中的单个暂存文件（ADR-0047）。

    删除真实移除会话目录中的文件并同步哈希映射，仅限会话归属用户。
    """
    try:
        payload = _json_payload(request)
    except ValueError as exc:
        return JsonResponse({"error": str(exc)}, status=400)
    try:
        session = staging.session_dir(payload.get("session_id"), request.user.id)
        staging.delete_file(session, payload.get("file_id"))
    except ValueError as exc:
        return JsonResponse({"error": str(exc)}, status=400)
    return JsonResponse({"ok": True})


@require_POST
@login_required
def batch_stage(request):
    """批量页暂存上传：文件落配对会话目录，返回 session_id 与文件清单（ADR-0008）。

    请求带 session_id 时追加到该会话（校验归属），让分多次选择的文件共用同一会话。
    """
    uploads = [f for f in request.FILES.getlist("files") if f.name]
    if not uploads:
        return JsonResponse({"error": "缺少 files"}, status=400)
    if len(uploads) > staging.MAX_SESSION_FILES:
        return JsonResponse(
            {"error": f"一次最多上传 {staging.MAX_SESSION_FILES} 个文件"}, status=400
        )
    for upload in uploads:
        error = validate_upload(upload)
        if error:
            return JsonResponse({"error": f"{upload.name}：{error}"}, status=400)
    try:
        session_id, files = staging.create_session(
            request.user.id, uploads, (request.POST.get("session_id") or "").strip() or None
        )
    except ValueError as exc:
        return JsonResponse({"error": str(exc)}, status=400)
    return JsonResponse({"session_id": session_id, "files": files})


def _session_and_file(request, payload):
    """从请求体解析配对会话与文件路径。非法抛 ValueError（文案可直接进 400）。"""
    session = staging.session_dir(payload.get("session_id"), request.user.id)
    return session, staging.file_path(session, payload.get("file_id"))


@require_POST
@login_required
def batch_detect(request):
    """批量页逐张识别（读配对会话暂存）：判类型并提取字段，不落库。

    带 kind 时按指定类型重识别，供恢复后的文件卡片切换类型：
    卡片没有本地 File 对象，走不了单条识别的文件上传路径。
    """
    try:
        payload = _json_payload(request)
    except ValueError as exc:
        return JsonResponse({"error": str(exc)}, status=400)
    kind = payload.get("kind")
    if kind is not None and kind not in FILE_KINDS:
        return JsonResponse({"error": "kind 无效"}, status=400)
    try:
        _, path = _session_and_file(request, payload)
    except ValueError as exc:
        return JsonResponse({"error": str(exc)}, status=400)
    data = path.read_bytes()
    label = staging.file_label(path)
    if kind is None:
        return JsonResponse(vision.detect(data, label))
    return JsonResponse(vision.prefill(data, label, kind))


def _parse_records(raw_records, hashes=None):
    """解析前端提交的记录列表为配对输入。结构非法抛 ValueError（文案）。

    hashes 为会话文件的 sha256 映射，按 file_id 回填 file_hash，供判重使用。
    """
    if not isinstance(raw_records, list):
        raise ValueError("缺少 records 列表")
    hashes = hashes or {}
    records = []
    for raw in raw_records:
        if not isinstance(raw, dict):
            raise ValueError("records 元素必须是对象")
        file_id = raw.get("file_id") or ""
        records.append(
            {
                "id": raw.get("id"),
                "file_id": file_id,
                "file_hash": hashes.get(file_id, "") if isinstance(file_id, str) else "",
                "kind": raw.get("kind"),
                "kind_corrected_from": raw.get("kind_corrected_from") or "",
                "order_no_repaired": bool(raw.get("order_no_repaired")),
                "amount": decimal_or_none(raw.get("amount")),
                "order_no": raw.get("order_no") or "",
                "merchant_no": raw.get("merchant_no") or "",
                "invoice_no": raw.get("invoice_no") or "",
                "remark_order_no": raw.get("remark_order_no") or "",
                "handwritten_notes": raw.get("handwritten_notes") or "",
                "filename": raw.get("filename") or "",
                "items_summary": raw.get("items_summary") or "",
                "invoice_date": raw.get("invoice_date") or "",
                "travel_date": raw.get("travel_date") or "",
                "paid_on": raw.get("paid_on") or "",
                "departure": raw.get("departure") or "",
                "destination": raw.get("destination") or "",
            }
        )
    return records


def _json_records(records):
    """records 深拷贝为 JSON 安全结构（Decimal 金额转字符串）。file_hash 只供服务端判重，不回传。"""
    return [
        {
            key: str(value) if key == "amount" and value is not None else value
            for key, value in record.items()
            if key != "file_hash"
        }
        for record in records
    ]


def _solo_groups(unmatched, by_id):
    """未配对发票按发票号码聚成单边发票组（同号重复拍摄同组）。

    已挂到单边发票组的平台订单截图与证明材料（unmatched 条目带 attach_to）随该组一起提交，
    组补齐付款凭证附件后再提交。不再留在未配对区。返回 (solo, 剩余 unmatched)。
    """
    solos, rest = {}, []
    for entry in unmatched:
        record = by_id.get(entry["id"])
        if record is not None and record.get("kind") == Attachment.KIND_INVOICE:
            solos.setdefault(record.get("invoice_no") or f"__{entry['id']}", []).append(entry["id"])
        else:
            rest.append(entry)
    solo_lists = list(solos.values())
    index_by_id = {rid: index for index, ids in enumerate(solo_lists) for rid in ids}
    remaining = []
    for entry in rest:
        record = by_id.get(entry["id"])
        target = index_by_id.get(entry.get("attach_to"))
        if (
            record is not None
            and record.get("kind") in (Attachment.KIND_ORDER, Attachment.KIND_SUPPORT)
            and target is not None
        ):
            solo_lists[target].append(entry["id"])
        else:
            remaining.append(entry)
    return solo_lists, remaining


def _attach_pending_to_final_groups(groups, unmatched, by_id):
    """模型把挂过 attach_to 的单边发票并入组后，把订单截图与证明材料跟到含该发票的最终组。"""
    index = {rid: position for position, group in enumerate(groups) for rid in group}
    rest = []
    for entry in unmatched:
        record = by_id.get(entry["id"])
        target = index.get(entry.get("attach_to"))
        if (
            record is not None
            and record.get("kind") in (Attachment.KIND_ORDER, Attachment.KIND_SUPPORT)
            and target is not None
        ):
            groups[target].append(entry["id"])
        else:
            rest.append(entry)
    return rest


def _pair_records(records):
    """规则配对 + LLM 兜底 + 单边发票组提取。

    返回 (groups, pending, solo, unmatched, by_id, attach)。attach 为平台订单截图与证明材料的
    归属建议：订单截图的目标为响应 groups 中的发票加付款凭证组，证明材料的目标为含发票的组
    （含单边发票组），只提示，不自动挂组。
    """
    result = pairing.pair(records)
    groups, pending, unmatched = result["groups"], result["pending"], result["unmatched"]
    by_id = {record["id"]: record for record in records}
    attach = []
    if vision.configured():
        # 单边发票组候选先算出来作为证明材料建议的目标；模型归组后按最终分组再复核一次
        solo_preview, _ = _solo_groups(unmatched, by_id)
        groups, pending, unmatched, attach = llm_merge_groups(
            by_id, groups, pending, unmatched, solo_groups=solo_preview
        )
    solo, unmatched = _solo_groups(unmatched, by_id)
    unmatched = _attach_pending_to_final_groups(groups, unmatched, by_id)
    remaining = {entry["id"] for entry in unmatched}
    attach = validate_attach(attach, groups, solo, remaining, by_id)
    return groups, pending, solo, unmatched, by_id, attach


def _field_suggestions(groups, solo, by_id):
    """成组与单边发票组的明细/类别建议，与两组拼接后的顺序等长。

    模型不可用时仍按发票摘要兜底，前端只负责渲染。
    """
    combined = [[by_id[rid] for rid in group if rid in by_id] for group in groups + solo]
    return {"suggestions": field_suggestions(combined)}


@require_POST
@login_required
def batch_pair(request):
    """规则配对 + LLM 兜底 + 单边发票组提取：返回分组、待确认、单边发票组、未配对、字段建议与归属建议。

    agent_more 表示配对后智能体还有可重读的记录（未决记录或成组缺平台单号的支付），
    前端据此决定是否接着跑补配轮次。attach 为平台订单截图与证明材料的归属建议，只提示，不自动挂组。
    """
    try:
        payload = _json_payload(request)
    except ValueError as exc:
        return JsonResponse({"error": str(exc)}, status=400)
    try:
        session = staging.session_dir(payload.get("session_id"), request.user.id)
        records = _parse_records(payload.get("records"), staging.file_hashes(session))
    except ValueError as exc:
        return JsonResponse({"error": str(exc)}, status=400)
    groups, pending, solo, unmatched, by_id, attach = _pair_records(records)
    return JsonResponse(
        {
            "groups": groups,
            "pending": pending,
            "solo": solo,
            "unmatched": unmatched,
            "duplicates": pairing.duplicates(records),
            "suggestions": _field_suggestions(groups, solo, by_id),
            "agent_more": bool(
                _unresolved_ids(pending, solo, unmatched, by_id) or _order_no_fix_ids(groups, by_id)
            ),
            "attach": attach,
        }
    )


AGENT_MAX_ROUNDS = 3
AGENT_MAX_REREADS = 6
_AGENT_FIELDS = (
    "kind",
    "amount",
    "order_no",
    "merchant_no",
    "invoice_no",
    "remark_order_no",
    "handwritten_notes",
    "invoice_date",
    "travel_date",
    "paid_on",
    "departure",
    "destination",
)


def _agent_candidate(record):
    """配对智能体可重读并改判的记录：发票、支付，以及带平台单号或商户单号的证明材料。

    带单号的证明材料通常是支付记录被识别服务误判成该类型，重读允许把它改回支付记录。
    订单截图、退款、实物图不进入智能体，不占重读名额，也不会被模型改写类型后参与金额配平。
    """
    kind = record.get("kind")
    if kind in (Attachment.KIND_INVOICE, Attachment.KIND_PAYMENT):
        return True
    return kind == Attachment.KIND_SUPPORT and bool(
        record.get("order_no") or record.get("merchant_no")
    )


def _unresolved_ids(pending, solo, unmatched, by_id):
    """待确认组、单边发票组与未配对里的可重读记录 id（去重保序）。"""
    ids = [rid for group in pending + solo for rid in group]
    ids += [entry["id"] for entry in unmatched]
    seen, result = set(), []
    for rid in ids:
        if rid in seen or not _agent_candidate(by_id.get(rid, {})):
            continue
        seen.add(rid)
        result.append(rid)
    return result


def _order_no_needs_reread(record):
    """已成组支付记录的平台单号要不要靠重读补正：空号，或填了号但不符合任何平台格式。

    折行处少读一位、多读一位都会落到格式不符，与空号一样靠重读补正。
    """
    order_no = record.get("order_no") or ""
    return not order_no or not is_platform_order_no(order_no)


def _order_no_fix_ids(groups, by_id):
    """已成组但平台单号为空或格式不符的支付记录 id（保序）：单号补正重读排在未决记录之后。"""
    ids = []
    for group in groups:
        for rid in group:
            record = by_id.get(rid, {})
            if record.get("kind") == Attachment.KIND_PAYMENT and _order_no_needs_reread(record):
                ids.append(rid)
    return ids


@require_POST
@login_required
def batch_agent_round(request):  # noqa: C901
    """配对智能体一轮（ADR-0008）：定向重读未决文件与成组单号待补正的支付，合并修正字段后重跑配对。

    请求 {session_id, records}。返回 {actions, records, groups, pending, solo, unmatched,
    suggestions, attach, done}。done = 无可重读记录，或本轮重读没有任何字段改善（提前止损）。
    未决记录先占重读名额，成组缺平台单号或单号格式不符的支付记录排在后面共用同一上限。
    """
    try:
        payload = _json_payload(request)
    except ValueError as exc:
        return JsonResponse({"error": str(exc)}, status=400)
    try:
        session = staging.session_dir(payload.get("session_id"), request.user.id)
        records = _parse_records(payload.get("records"), staging.file_hashes(session))
    except ValueError as exc:
        return JsonResponse({"error": str(exc)}, status=400)

    groups, pending, solo, unmatched, by_id, attach = _pair_records(records)
    unresolved = _unresolved_ids(pending, solo, unmatched, by_id)
    order_fix = _order_no_fix_ids(groups, by_id)
    targets = (unresolved + order_fix)[:AGENT_MAX_REREADS]
    order_fix = set(order_fix)
    actions, changed = [], False
    for rid in targets:
        record = by_id[rid]
        label = record.get("filename") or rid
        try:
            path = staging.file_path(session, record.get("file_id"))
        except ValueError as exc:
            return JsonResponse({"error": str(exc)}, status=400)
        candidates = [
            pair_summary(other)
            for other in records
            if other["id"] != rid and _agent_candidate(other)
        ][:20]
        hints = {
            "本文件名": record.get("filename"),
            "已知信息": pair_summary(record),
            "其他未配对记录": candidates,
        }
        if (
            record.get("kind") == Attachment.KIND_PAYMENT
            and record.get("order_no")
            and not is_platform_order_no(record["order_no"])
        ):
            hints["重点核对"] = (
                "已知信息的平台单号位数不符（微信交易单号 28 位，支付宝订单号 28 到 32 位，"
                "京东订单编号 12 或 16 位），凭据上可能折行显示漏读，请逐位核对完整单号"
            )
        updated = vision.reread(
            path.read_bytes(), staging.file_label(path), json.dumps(hints, ensure_ascii=False)
        )
        if not updated:
            actions.append({"file": label, "text": "重读失败，保留原识别结果"})
            continue
        if (
            updated.get("kind") == Attachment.KIND_INVOICE
            and updated.get("invoice_amount") is not None
        ):
            updated["amount"] = updated["invoice_amount"]  # 发票口径金额统一存 amount
        # 重读结果是原始 JSON（金额常为 float/数字串），先归一 Decimal 再入 records，
        # 否则第二轮配对 Decimal 与 float 混算直接 500
        updated["amount"] = decimal_or_none(updated.get("amount"))
        diffs = []
        for key in _AGENT_FIELDS:
            new = updated.get(key)
            if new in (None, ""):
                continue
            if key != "amount":
                new = str(new)  # 模型可能把单号、备注返回成数字，按字符串入 records
            if new != record.get(key):
                diffs.append(f"{key}：由 {record.get(key) or '空'} 改为 {new}")
                record[key] = new
                if key == "order_no":
                    # 纠正标记跟着最终保留的单号：换成重读的号就取重读自己的标记
                    record["order_no_repaired"] = bool(updated.get("order_no_repaired"))
        if diffs:
            changed = True
            if rid in order_fix and record.get("order_no"):
                others = [diff for diff in diffs if not diff.startswith("order_no：")]
                text = "已补抄平台单号，请核对：" + record["order_no"]
                if others:
                    text += "；另修正：" + "；".join(others)
                actions.append({"file": label, "text": text})
            else:
                actions.append(
                    {"file": label, "text": f"重读修正 {len(diffs)} 处：" + "；".join(diffs)}
                )
        elif rid in order_fix:
            text = (
                "重读未补到平台单号，保持空值"
                if not record.get("order_no")
                else "重读未纠正平台单号格式，保持原值"
            )
            actions.append({"file": label, "text": text})
        else:
            actions.append({"file": label, "text": "重读无修正，字段维持原识别"})
        # 存疑按合并后的记录判定：重读没取到的字段保留记录旧值，不能照抄重读结果的标记。
        # 发票在记录里用 amount 存票面金额，判定时映射成 invoice_amount。
        review = dict(record)
        if record.get("kind") == Attachment.KIND_INVOICE:
            review["invoice_amount"] = record.get("amount")
        # 改判提示不因重读清掉：记录或本轮重读任一带来源就保留。
        # 类型已不是支付记录时清掉，提示与卡片类型保持一致，也不覆盖用户手选的类型。
        review["kind_corrected_from"] = (
            record.get("kind_corrected_from") or updated.get("kind_corrected_from") or ""
        )
        if review.get("kind") != Attachment.KIND_PAYMENT:
            review["kind_corrected_from"] = ""
        record["kind_corrected_from"] = review["kind_corrected_from"]
        reasons = vision.review_reasons(review)
        record["needs_review"] = bool(reasons)
        record["review_reason"] = "；".join(reasons)
    if changed:
        groups, pending, solo, unmatched, by_id, attach = _pair_records(records)
    still_open = _unresolved_ids(pending, solo, unmatched, by_id) + _order_no_fix_ids(groups, by_id)
    return JsonResponse(
        {
            "actions": actions,
            "records": _json_records(records),
            "groups": groups,
            "pending": pending,
            "solo": solo,
            "unmatched": unmatched,
            "duplicates": pairing.duplicates(records),
            "suggestions": _field_suggestions(groups, solo, by_id),
            "attach": attach,
            "done": not changed or not still_open,
            "max_rounds": AGENT_MAX_ROUNDS,
        }
    )


def _draft_attachment(entry):
    """批量校验用的未保存附件草稿（只带规则要看的字段）。"""
    kind = entry.get("kind") if isinstance(entry, dict) else None
    raw = entry if isinstance(entry, dict) else {}
    try:
        amount = decimal_or_none(raw.get("amount"))
    except Exception:
        amount = None
    return SimpleNamespace(
        kind=kind,
        amount=amount,
        note=raw.get("note") or "",
        invoice=None,
        order_no=raw.get("order_no") or "",
        file=None,
        ocr_data=ocr_value(raw.get("ocr")),
    )


@require_POST
@login_required
def batch_group_check(request):
    """批量预览的组校验：返回待补事项与对账结论，规则本体在 core.validation。

    请求 {group, groups: [{title, category, actual_amount, invoice_amount,
    payer_name, files: [{kind, amount, ...}]}]}，返回
    {groups: [{issues, state, sides}]}。sides 是判为不一致的侧（invoice / payment / pair），
    前端只渲染结果，不做判定。
    """
    try:
        payload = _json_payload(request)
    except ValueError as exc:
        return JsonResponse({"error": str(exc)}, status=400)
    raw_groups = payload.get("groups")
    if not isinstance(raw_groups, list):
        return JsonResponse({"error": "缺少 groups 列表"}, status=400)

    def group_review(issues, kinds_, drafts_, invoice_amount=None, actual_amount=None):
        state, sides = batch_group_state(kinds_, drafts_, invoice_amount, actual_amount)
        return {"issues": issues, "state": state, "sides": sides}

    results = []
    for group in raw_groups:
        if not isinstance(group, dict):
            results.append({"issues": ["组信息无效"], "state": "no_invoice", "sides": []})
            continue
        entries = group.get("files") if isinstance(group.get("files"), list) else []
        drafts = [_draft_attachment(entry) for entry in entries]
        kinds = [draft.kind for draft in drafts]
        try:
            actual_amount = plan_decimal(group.get("actual_amount"), "实付金额")
        except ValueError as exc:
            results.append(group_review([str(exc)], kinds, drafts))
            continue
        try:
            invoice_amount = plan_decimal(group.get("invoice_amount"), "发票金额")
        except ValueError as exc:
            results.append(group_review([str(exc)], kinds, drafts, actual_amount=actual_amount))
            continue
        results.append(
            group_review(
                batch_group_issues(
                    kinds,
                    group.get("title"),
                    _pk_value(group.get("category")),
                    actual_amount,
                    group.get("payer_name"),
                    payer_required=True,
                    drafts=drafts,
                ),
                kinds,
                drafts,
                invoice_amount,
                actual_amount,
            )
        )
    return JsonResponse({"groups": results})


@require_POST
@login_required
def item_draft_check(request):
    """条目草稿核对：返回 check_values 的警告列表，前端不再重算规则本体。

    请求 {actual_amount, invoice_amount, attachments: [{kind, amount, order_no, ocr}],
    adjustments: [{kind, amount, note}]}。
    """
    try:
        payload = _json_payload(request)
    except ValueError as exc:
        return JsonResponse({"error": str(exc)}, status=400)
    raw_attachments = payload.get("attachments")
    if not isinstance(raw_attachments, list):
        return JsonResponse({"error": "缺少 attachments 列表"}, status=400)
    raw_adjustments = payload.get("adjustments")
    if raw_adjustments is None:
        raw_adjustments = []
    if not isinstance(raw_adjustments, list):
        return JsonResponse({"error": "adjustments 必须是列表"}, status=400)
    drafts = [_draft_attachment(entry) for entry in raw_attachments]
    drafts += [
        _draft_attachment(entry)
        for entry in raw_adjustments
        if isinstance(entry, dict) and entry.get("kind") in ADJUSTMENT_KINDS
    ]
    return JsonResponse(
        {
            "warnings": check_values(
                drafts,
                decimal_or_none(payload.get("actual_amount")),
                decimal_or_none(payload.get("invoice_amount")),
            )
        }
    )


@require_POST
@login_required
def batch_submit(request):  # noqa: C901
    """按确认后的分组计划一次性创建待审核条目。文件取自配对会话暂存（ADR-0008）。

    组内必须有付款凭证附件（支付记录或转账凭证），实付款按填写值校验。单边发票组
    在预览中提示缺付款凭证，补材料后才能提交。单边支付组仍整体拒绝。任一校验失败不建
    任何条目（ADR-0048）。
    """
    try:
        payload = _json_payload(request)
    except ValueError as exc:
        return JsonResponse({"error": str(exc)}, status=400)
    raw_groups = payload.get("groups")
    if not isinstance(raw_groups, list) or not raw_groups:
        return JsonResponse({"error": "缺少分组计划"}, status=400)
    try:
        session = staging.session_dir(payload.get("session_id"), request.user.id)
    except ValueError as exc:
        return JsonResponse({"error": str(exc)}, status=400)
    groups = list(accessible_groups(request.user))
    if not groups:
        message = "请先在后台创建组" if request.user.is_staff else "账号尚未分配组，请联系管理员"
        return JsonResponse({"error": message}, status=403)
    raw_group = payload.get("group")
    if raw_group in (None, ""):
        if len(groups) != 1:
            return JsonResponse({"error": "请选择组"}, status=400)
        target_group = groups[0]
    else:
        target_group = Group.objects.filter(pk=_pk_value(raw_group)).first()
        if target_group is None or not can_access_group(request.user, target_group):
            return JsonResponse({"error": "无权提交到该组"}, status=403)
    if payload.get("batch") in (None, ""):
        return JsonResponse({"error": "请选择批次"}, status=400)
    try:
        batch = _submission_batch(request.user, target_group, payload.get("batch"))
    except ValueError as exc:
        return JsonResponse({"error": str(exc)}, status=400)
    except PermissionDenied:
        return JsonResponse({"error": "无权提交到该批次"}, status=403)

    prepared = []
    for number, group in enumerate(raw_groups, start=1):
        if not isinstance(group, dict):
            return JsonResponse({"error": f"第 {number} 组信息无效"}, status=400)
        title = str(group.get("title") or "").strip()[:200]
        # 提交时付款人指定对全员开放：选账号随账号带出姓名，留空或本人姓名按提交者记账
        payer_name = str(group.get("payer_name") or "").strip()[:100]
        payer_user = None
        payer_user_id = _pk_value(group.get("payer_user"))
        if payer_user_id:
            payer_user = User.objects.filter(pk=payer_user_id, is_active=True).first()
            if payer_user is None:
                return JsonResponse({"error": f"第 {number} 组付款人账号无效"}, status=400)
        if payer_user is not None:
            payer_name = _user_label(payer_user)[:100]
        elif payer_name == _user_label(request.user):
            payer_user = request.user
        category_id = _pk_value(group.get("category"))
        entries = group.get("files")
        if not isinstance(entries, list):
            return JsonResponse({"error": f"第 {number} 组缺少文件"}, status=400)
        try:
            actual_amount = plan_decimal(group.get("actual_amount"), "实付金额")
            invoice_amount = plan_decimal(group.get("invoice_amount"), "发票金额")
        except ValueError as exc:
            return JsonResponse({"error": f"第 {number} 组{exc}"}, status=400)
        issues = batch_group_issues(
            [entry.get("kind") if isinstance(entry, dict) else None for entry in entries],
            title,
            category_id,
            actual_amount,
            payer_name,
            payer_required=True,
        )
        if issues:
            return JsonResponse({"error": f"第 {number} 组" + "、".join(issues)}, status=400)
        category = Category.objects.filter(pk=category_id).first()
        if category is None:
            return JsonResponse({"error": f"第 {number} 组类别无效"}, status=400)
        attachments = []
        for entry in entries:
            if not isinstance(entry, dict):
                return JsonResponse({"error": f"第 {number} 组文件信息无效"}, status=400)
            kind = entry.get("kind")
            try:
                path = staging.file_path(session, entry.get("file_id"))
            except ValueError as exc:
                return JsonResponse({"error": f"第 {number} 组{exc}"}, status=400)
            name = staging.file_label(path)
            error = validate_upload(SimpleNamespace(name=name, size=path.stat().st_size))
            if error:
                return JsonResponse({"error": f"{name}：{error}"}, status=400)
            attachments.append((kind, path, name, entry))

        prepared.append(
            (title, category, actual_amount, invoice_amount, attachments, payer_name, payer_user)
        )

    written = []
    try:
        with transaction.atomic():
            # 与 item_create 一致：锁批次行并复查未上报，避免并发上报期间写入待审条目
            locked = Batch.objects.select_for_update().get(pk=batch.pk)
            if locked.is_submitted:
                return JsonResponse({"error": "该批次已上报，请选择其他批次"}, status=400)
            batch = locked
            # 整批只取一次 position 基值本地递增，导出序号口径不变（#172）
            next_position = Item.next_position()
            saved_items = []
            # 附件文件随保存落盘，事务不覆盖存储，回滚时回收整批写入（#170）
            with cleanup_files_on_error(written):
                for (
                    title,
                    category,
                    actual_amount,
                    invoice_amount,
                    attachment_specs,
                    payer_name,
                    payer_user,
                ) in prepared:
                    item = Item(
                        owner=payer_user,
                        payer_name=payer_name,
                        uploaded_by=request.user,
                        batch=batch,
                        position=next_position,
                        title=title,
                        category=category,
                        actual_amount=actual_amount,
                        invoice_amount=invoice_amount,
                        status=Item.STATUS_PENDING,
                    )
                    # build_attachment 只解析字段不读文件，先建对象供留痕与校验；
                    # 句柄收敛到单文件范围：打开、保存、立即关闭（#173）
                    attachments = []
                    for kind, _path, name, entry in attachment_specs:
                        try:
                            attachments.append(build_attachment(kind, File(None, name=name), entry))
                        except ValueError as exc:
                            # 字段错误带文件名，与准备阶段的 400 文案一致
                            raise ValueError(f"{name}：{exc}") from None
                    mark_attachments(item, [attachment_entry(a) for a in attachments], [])
                    item.save()
                    for (_kind, path, name, _entry), attachment in zip(
                        attachment_specs, attachments, strict=True
                    ):
                        handle = path.open("rb")
                        try:
                            attachment.item = item
                            attachment.file = File(handle, name=name)
                            attachment.save()
                        except Exception:
                            # 存储先落盘、INSERT 后执行：插库失败时这一份还没进
                            # written，先删掉刚写的文件再抛，回滚不留无主文件
                            with contextlib.suppress(Exception):
                                attachment.file.delete(save=False)
                            raise
                        finally:
                            handle.close()
                        written.append(attachment)
                    saved_items.append(item)
                    next_position += 1
                # 条目与附件都已落库：整批一次单号判重，逐条传入结果（#172）。
                # 判重与校验只读已落库数据，但异常时 written 的文件回收
                # 依赖这个上下文（#170），所以留在它的作用域内
                hits_by_pk = duplicate_number_hits_for(saved_items)
                for item, (title, *_rest) in zip(saved_items, prepared, strict=True):
                    for warning in check_item(item, duplicate_hits=hits_by_pk.get(item.pk, [])):
                        messages.warning(request, f"{title}：{warning}")
    except ValueError as exc:
        # 事务内构建附件的字段错误：回滚后返回与准备阶段一致的 400
        return JsonResponse({"error": str(exc)}, status=400)

    staging.cleanup(payload.get("session_id"))
    request.session[BATCH_TARGET_SESSION_KEY] = {"group": target_group.pk, "batch": batch.pk}
    if settings.FEEDBACK_ENABLED:
        request.session[feedback.SESSION_KEY] = True
    messages.success(
        request,
        f"已向组 {target_group.name} · {batch.name} 批量提交 {len(prepared)} 条，等待管理员审核。",
    )
    return redirect("board")


def _reject_submitted(item):
    """上报批次只读：结构字段（明细、金额、附件、审核状态、付款人、顺序）不可改。"""
    if item.batch.is_submitted:
        raise PermissionDenied("已上报批次不可修改")


def _reject_content_locked(item):
    """上报后条目内容冻结，财务退回的条目解锁内容更正。"""
    if item_content_locked(item):
        raise PermissionDenied("已上报批次不可修改条目内容，财务退回条目除外")


def _owned_item(request, item, message="只能修改自己的条目"):
    """条目可改检查：staff，或仍在该组的上传者，否则 403。"""
    if not can_edit_item(request.user, item):
        raise PermissionDenied(message)


def _owned_attachment(request, pk):
    attachment = get_object_or_404(Attachment, pk=pk)
    _owned_item(request, attachment.item)
    _reject_content_locked(attachment.item)
    return attachment


def _collect_new_attachments(request):
    """从 POST 的文件与同名前缀字段构造未保存的 Attachment。返回 (附件, 错误文案)。"""
    attachments, errors = [], []
    for field, prefix, kind in UPLOAD_FIELDS:
        for index, upload in enumerate(request.FILES.getlist(field)):
            error = validate_upload(upload)
            if error:
                errors.append(f"{upload.name}：{error}")
                continue
            try:
                attachments.append(_new_attachment(request, upload, prefix, index, kind))
            except ValueError as exc:
                errors.append(f"{upload.name}：{exc}")
    return attachments, errors


def _new_attachment(request, upload, prefix, index, kind):
    def value(name):
        return (request.POST.get(f"{prefix}_{index}_{name}") or "").strip()

    return build_attachment(
        kind,
        upload,
        {
            "amount": value("amount"),
            "items_summary": value("items_summary"),
            "order_no": value("order_no"),
            "merchant_no": value("merchant_no"),
            "invoice_no": value("invoice_no"),
            "ocr": value("ocr"),
        },
    )


ADJUSTMENT_ROW_RE = re.compile(r"^new_adjustment_(\d+)_kind$")


def _collect_adjustments(request, item=None):
    """从 POST 的 new_adjustment_<i>_* 构造未保存的调整记录。返回 (附件, 错误文案)。

    新建条目时 item 为空，只能记录整条目的调整；编辑时可选绑定本条目的一张发票。
    """
    indices = sorted(
        {int(match.group(1)) for key in request.POST if (match := ADJUSTMENT_ROW_RE.match(key))}
    )
    invoices = {}
    if item is not None and item.pk:
        invoices = {
            attachment.pk: attachment
            for attachment in item.attachments.all()
            if attachment.kind == Attachment.KIND_INVOICE
        }
    adjustments, errors = [], []
    for index in indices:
        prefix = f"new_adjustment_{index}"
        kind = request.POST.get(f"{prefix}_kind")
        if kind not in ADJUSTMENT_KINDS:
            errors.append("调整类型无效")
            continue
        try:
            amount = plan_decimal(request.POST.get(f"{prefix}_amount"), "调整金额")
        except ValueError as exc:
            errors.append(str(exc))
            continue
        if amount is None:
            errors.append("请填写调整金额")
            continue
        note = (request.POST.get(f"{prefix}_note") or "").strip()[:200]
        if not note:
            errors.append("请填写调整说明")
            continue
        invoice = None
        raw_invoice = (request.POST.get(f"{prefix}_invoice") or "").strip()
        if raw_invoice:
            invoice = invoices.get(_pk_value(raw_invoice) or -1)
            if invoice is None:
                errors.append("关联发票不属于当前条目")
                continue
        adjustments.append(Attachment(kind=kind, amount=amount, note=note, invoice=invoice))
    return adjustments, errors


def _export_batch(request):
    """导出目标批次：指定批次先过放行判断。非管理员缺省只从本人可导出的批次中取最近一批。"""
    batch_id = request.GET.get("batch", "")
    if batch_id.isdigit():
        batch = Batch.objects.filter(pk=batch_id).first()
    elif request.user.is_staff:
        batch = Batch.objects.first()
    else:
        batch = next(
            (
                candidate
                for candidate in Batch.objects.filter(created_by=request.user)
                if can_export_batch(request.user, candidate)
            ),
            None,
        )
    if batch is not None and not can_export_batch(request.user, batch):
        raise PermissionDenied("无权导出该批次")
    return batch


def _approved_by_category(batch):
    """当前批次 approved 条目，按类别顺序与类别内付款人、持久化顺序排序，返回 [(category, items)]。"""
    approved = (
        Item.objects.filter(status=Item.STATUS_APPROVED, batch=batch)
        .exclude(settlement_status__in=(Item.SETTLEMENT_RETURNED, Item.SETTLEMENT_DROPPED))
        .select_related("owner", "category")
        .prefetch_related("attachments")
        .order_by(*exporting.item_order())
    )
    return exporting.group_by_category(list(approved))


def _download_filename(batch, stamp, extension):
    """批次名+时间戳。content_disposition_header 按 RFC 6266 生成头，中文走
    filename*=utf-8'' 百分号编码，浏览器才能显示（直接写中文会被按 RFC 2047
    编码，浏览器不认，回退用 URL 推断出 index.zip）。"""
    name = batch.name if batch is not None else "导出"
    return content_disposition_header(True, f"{name}_{stamp}.{extension}")


def _export_duplicate_guard(request, batch):
    """导出前复查单号判重：同一张发票不能两次进入正式导出（#168）。返回拒绝文案。"""
    if batch is None:
        return None
    items = [item for _, grouped in _approved_by_category(batch) for item in grouped]
    lines = settlement.duplicate_lines(items, request.user)
    if lines:
        return "批次内单号与系统内其他条目重复，无法导出：" + "；".join(lines)
    return None


@login_required
def export_excel(request):
    batch = _export_batch(request)
    duplicate_error = _export_duplicate_guard(request, batch)
    if duplicate_error:
        messages.error(request, duplicate_error)
        return redirect("board")
    stamp = timezone.localtime().strftime("%Y%m%d-%H%M")
    data = exporting.build_excel(
        _approved_by_category(batch),
        sheet_name=exporting.sheet_title(batch.name if batch is not None else "导出", stamp),
        attachment_url=lambda attachment: request.build_absolute_uri(
            reverse("file_serve", args=[attachment.pk])
        ),
    )
    response = HttpResponse(
        data,
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )
    response["Content-Disposition"] = _download_filename(batch, stamp, "xlsx")
    return response


@login_required
def export_invoice_ledger(request):
    """发票号码台账：与导出 Excel 序号对齐，一票一行，供财务系统预查重。"""
    batch = _export_batch(request)
    duplicate_error = _export_duplicate_guard(request, batch)
    if duplicate_error:
        messages.error(request, duplicate_error)
        return redirect("board")
    stamp = timezone.localtime().strftime("%Y%m%d-%H%M")
    wb = Workbook()
    ws = wb.active
    ws.title = exporting.sheet_title(batch.name if batch is not None else "导出", stamp)
    ws.append(["单据编号", "发票号码"])
    for cell in ws[1]:
        cell.font = Font(bold=True)

    seq = 0
    for _, items in _approved_by_category(batch):
        for item in items:
            seq += 1
            for attachment in item.attachments.all():
                if attachment.kind != Attachment.KIND_INVOICE:
                    continue
                ws.append([seq, (attachment.invoice_no or "").strip()])
                # 发票号码强制文本，防 Excel 把长数字转成科学计数或丢掉前导零
                ws.cell(row=ws.max_row, column=2).data_type = "s"

    for column, width in {"A": 10, "B": 24}.items():
        ws.column_dimensions[column].width = width

    buffer = BytesIO()
    wb.save(buffer)
    response = HttpResponse(
        buffer.getvalue(),
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )
    response["Content-Disposition"] = _download_filename(batch, f"{stamp}_发票号码台账", "xlsx")
    return response


@login_required
def export_zip(request):
    batch = _export_batch(request)
    duplicate_error = _export_duplicate_guard(request, batch)
    if duplicate_error:
        messages.error(request, duplicate_error)
        return redirect("board")
    groups = _approved_by_category(batch)
    if batch is None:
        # 无可导出批次：保持原有空包直构路径，缓存键需要批次 pk
        result = exporting.build_zip(groups)
        response = HttpResponse(result.data, content_type="application/zip")
        response["Content-Disposition"] = _download_filename(
            batch, timezone.localtime().strftime("%Y%m%d-%H%M"), "zip"
        )
        return response
    key = exporting.export_cache_key(batch, groups)
    stamp = timezone.localtime().strftime("%Y%m%d-%H%M")
    try:
        with exporting.export_lock(batch):
            cached = exporting.find_cached_zip(key)
            if cached is None:
                missing, cached = exporting.build_zip_to_cache(key, groups)
                _warn_export_missing(request, missing)
            else:
                # 命中缓存也按侧记清单补发缺失警告，与构建路径同一文案
                note = exporting.read_missing_note(key)
                rows = Attachment.objects.select_related("item").filter(
                    pk__in=[attachment_id for _item_id, attachment_id in note]
                )
                for attachment in rows:
                    _warn_export_missing(request, [(attachment.item, attachment)])
    except exporting.ExportBusy:
        return HttpResponse("同一批次的导出包正在生成，请稍后再下载。", status=429)
    response = FileResponse(cached.open("rb"), content_type="application/zip")
    response["Content-Disposition"] = _download_filename(batch, stamp, "zip")
    return response


def _warn_export_missing(request, missing):
    """缺失附件的警告：日志与提示文案与既有导出行为一致。"""
    for item, attachment in missing:
        logger.warning(
            "导出跳过缺失附件：attachment=%s item=%s path=%s",
            attachment.pk,
            attachment.item_id,
            attachment.file.name,
        )
        messages.warning(
            request,
            f"附件文件缺失未导出：{item.payer_name}《{item.title}》{attachment.display_name}",
        )


@login_not_required
def session_check(request):
    """nginx auth_request 子请求（跨子域名共享 session，如 mineru.example.com）。

    已登录返回 204，并把用户名放进 X-User，供边缘 nginx 透传上游；未登录返回 401。
    由边缘 nginx 将 401 重定向到统一登录页。
    """
    if request.user.is_authenticated:
        response = HttpResponse(status=204)
        response["X-User"] = request.user.get_username()
        return response
    return HttpResponse(status=401)


def _feedback_redirect(request):
    """反馈操作后回到来源页，只接受同源地址，避免被 next 参数带去站外。"""
    target = request.POST.get("next", "")
    if target and url_has_allowed_host_and_scheme(
        target, allowed_hosts={request.get_host()}, require_https=request.is_secure()
    ):
        return redirect(target)
    return redirect("board")


@login_required
def changelog(request):
    """全部版本更新：列出 CHANGELOG.md 每个版本段的章节与条目标题（ADR-0052）。"""
    return render(request, "core/changelog.html", {"releases": release_notes.all_releases()})


@login_required
@require_POST
def feedback_submit(request):
    if not settings.FEEDBACK_ENABLED:
        raise Http404
    if not feedback.has_uploaded_items(request.user):
        raise Http404
    existing = Feedback.objects.filter(user=request.user).first()
    if existing is not None and existing.is_closed:
        return _feedback_redirect(request)
    form = FeedbackForm(request.POST)
    if form.is_valid():
        rating = form.cleaned_data["rating"]
        if rating <= 3:
            friction = form.cleaned_data["friction"]
            friction_note = form.cleaned_data["friction_note"].strip()
            suggestion = ""
        else:
            friction = []
            friction_note = ""
            suggestion = form.cleaned_data["suggestion"].strip()
        Feedback.objects.update_or_create(
            user=request.user,
            defaults={
                "rating": rating,
                "friction": friction,
                "friction_note": friction_note,
                "suggestion": suggestion,
                "submitted_at": timezone.now(),
                "dismissed_at": None,
                "dismissed_count": 0,
            },
        )
        request.session.pop(feedback.SESSION_KEY, None)
        messages.success(request, "感谢反馈，我们会认真读。")
    else:
        # 校验失败时保留一次重试机会：回到看板重新弹窗，已填内容不保留
        request.session[feedback.SESSION_KEY] = True
        messages.error(request, next(iter(form.errors.values()))[0])
    return _feedback_redirect(request)


@login_required
@require_POST
def feedback_dismiss(request):
    if not settings.FEEDBACK_ENABLED:
        raise Http404
    if not feedback.has_uploaded_items(request.user):
        raise Http404
    record, _ = Feedback.objects.get_or_create(user=request.user)
    if record.submitted_at is None and record.dismissed_count < 2:
        record.dismissed_at = timezone.now()
        record.dismissed_count += 1
        record.save(update_fields=["dismissed_at", "dismissed_count"])
    request.session.pop(feedback.SESSION_KEY, None)
    return _feedback_redirect(request)
