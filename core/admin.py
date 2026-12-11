from django import forms
from django.contrib import admin, messages
from django.contrib.admin.helpers import ACTION_CHECKBOX_NAME
from django.contrib.auth.admin import GroupAdmin, UserAdmin
from django.contrib.auth.models import Group, User
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.http import Http404
from django.shortcuts import redirect
from django.template.response import TemplateResponse
from django.urls import path, reverse
from django.utils.html import format_html, format_html_join

from . import batch_deletion, review, settlement
from .access import MAX_BATCHES_PER_USER, batch_quota_reached
from .audit import mark_comment
from .models import (
    FRICTION_CHOICES,
    AuditLog,
    Batch,
    BatchDeletion,
    BatchLog,
    Category,
    Feedback,
    GroupSettings,
    Item,
)


class GroupAdminForm(forms.ModelForm):
    """组页面直接维护成员，省得逐个进用户页勾选。"""

    members = forms.ModelMultipleChoiceField(
        queryset=User.objects.order_by("first_name", "username"),
        required=False,
        label="成员",
        widget=forms.SelectMultiple(attrs={"size": 12}),
    )
    self_service = forms.BooleanField(
        required=False,
        label="成员可自建批次并审批自己的批次",
        help_text="开启后，组成员可以创建批次，并审批自己创建批次中的条目",
    )
    members_see_own_batches = forms.BooleanField(
        required=False,
        label="成员只能看到自己创建的批次",
        help_text="开启后，组内非管理员只能看到、提交自己创建的批次。通常与成员自助一起开启，否则成员无法创建自己的批次",
    )
    invoice_managers = forms.ModelMultipleChoiceField(
        queryset=User.objects.order_by("first_name", "username"),
        required=False,
        label="发票管理员",
        widget=forms.SelectMultiple(attrs={"size": 12}),
        help_text="可以在批量上传页替本组任意付款人上传条目，必须是本组成员",
    )

    class Meta:
        model = Group
        fields = ("name",)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance.pk:
            self.fields["members"].initial = self.instance.user_set.all()
            settings_obj = getattr(self.instance, "settings", None)
            self.fields["self_service"].initial = bool(settings_obj and settings_obj.self_service)
            self.fields["members_see_own_batches"].initial = bool(
                settings_obj and settings_obj.members_see_own_batches
            )
            self.fields["invoice_managers"].initial = (
                settings_obj.invoice_managers.all() if settings_obj else []
            )

    def clean(self):
        cleaned = super().clean()
        members = set(cleaned.get("members") or [])
        managers = set(cleaned.get("invoice_managers") or [])
        if not managers.issubset(members):
            self.add_error("invoice_managers", "发票管理员必须是本组成员")
        return cleaned

    def _save_m2m(self):
        super()._save_m2m()
        if self.instance.pk:
            self.instance.user_set.set(self.cleaned_data["members"])
            settings_obj, _ = GroupSettings.objects.update_or_create(
                group=self.instance,
                defaults={
                    "self_service": self.cleaned_data["self_service"],
                    "members_see_own_batches": self.cleaned_data["members_see_own_batches"],
                },
            )
            settings_obj.invoice_managers.set(self.cleaned_data["invoice_managers"])


admin.site.unregister(Group)


@admin.register(Group)
class MemberGroupAdmin(GroupAdmin):
    form = GroupAdminForm
    list_display = ("name", "member_count", "batch_count")
    fields = ("name", "members", "self_service", "members_see_own_batches", "invoice_managers")
    filter_horizontal = ()
    search_fields = ("name",)
    ordering = ("id",)

    @admin.display(description="成员数")
    def member_count(self, obj):
        return obj.user_set.count()

    @admin.display(description="批次")
    def batch_count(self, obj):
        return obj.batches.count()


admin.site.unregister(User)


@admin.register(User)
class MemberUserAdmin(UserAdmin):
    list_display = ("username", "first_name", "group_names", "is_active", "is_staff")
    list_filter = ("groups", "is_active", "is_staff", "is_superuser")

    @admin.display(description="组")
    def group_names(self, obj):
        return "、".join(obj.groups.values_list("name", flat=True)) or "—"


class ItemAdminForm(forms.ModelForm):
    """已上报批次的条目内容冻结，后台新增也不允许落进已上报批次。

    审核状态改为已通过与看板审核走同一闸口：单号判重、缺付款凭证、审核意见必填（#169）。
    闸口只在状态变为已通过时执行，已通过条目在后台改其他字段不重判。
    """

    current_user = None
    status_changed = False

    review_comment = forms.CharField(
        label="审核意见",
        max_length=200,
        required=False,
        help_text="改审核状态时必填，未改状态请留空",
    )

    class Meta:
        model = Item
        fields = "__all__"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # 表单校验会把 cleaned_data 写回实例，旧状态须提前取
        self.previous_status = self.instance.status if self.instance.pk else Item.STATUS_PENDING
        if "status" not in self.fields:
            # 已上报批次的状态只读，审核意见随看板审核走，后台不再展示
            del self.fields["review_comment"]

    def clean(self):
        cleaned = super().clean()
        batch = cleaned.get("batch")
        if batch is not None:
            # 锁批次行后复查上报状态：表单打开期间批次被上报时拒绝保存，
            # 与看板的上报检查以锁内状态为准串行化
            locked = Batch.objects.select_for_update().get(pk=batch.pk)
            if locked.is_submitted:
                raise forms.ValidationError("已上报批次不可在后台新增条目，请在看板处理")
        if "status" not in cleaned:
            return cleaned
        status = cleaned["status"]
        self.status_changed = status != self.previous_status
        comment, comment_error = review.review_comment(
            cleaned.get("review_comment"), self.status_changed
        )
        if comment_error:
            self.add_error("review_comment", comment_error)
        if self.status_changed and status == Item.STATUS_APPROVED:
            if self.instance.pk is None:
                # 后台新增带不了附件文件，直接置为已通过必缺付款凭证；先保存再在看板补附件审核
                self.add_error(
                    None,
                    "后台新增的条目还没有支付侧附件，不能直接置为已通过；"
                    "请先保存为待审核，在看板补齐支付记录或对公转账凭证后审核通过",
                )
            else:
                blocker = review.approval_blocker(self.current_user, self.instance)
                if blocker:
                    self.add_error(None, blocker)
        return cleaned


@admin.register(Item)
class ItemAdmin(admin.ModelAdmin):
    form = ItemAdminForm
    list_display = (
        "title",
        "payer_name",
        "category",
        "group",
        "batch",
        "actual_amount",
        "invoice_amount",
        "status",
        "settlement_status",
        "paid_on",
        "created_at",
    )
    list_filter = ("status", "settlement_status", "category", "batch__group", "batch")
    search_fields = (
        "title",
        "payer_name",
        "owner__username",
        "owner__first_name",
        "uploaded_by__username",
        "uploaded_by__first_name",
        "attachments__order_no",
        "attachments__merchant_no",
        "attachments__invoice_no",
    )
    # 结算字段只能走看板的 settlement 流转（校验与自动归档），后台只读
    readonly_fields = (
        "created_at",
        "updated_at",
        "attachments_display",
        "settlement_status",
        "paid_on",
        "settlement_reason",
        "split_group",
        "shared_payment_group",
    )
    FROZEN_FIELDS = (
        "title",
        "category",
        "actual_amount",
        "invoice_amount",
        "payer_name",
        "owner",
        "uploaded_by",
        "status",
        "batch",
        "position",
    )

    def get_readonly_fields(self, request, obj=None):
        readonly = list(super().get_readonly_fields(request, obj))
        if obj is not None and obj.batch.is_submitted:
            readonly += [name for name in self.FROZEN_FIELDS if name not in readonly]
        return readonly

    def has_delete_permission(self, request, obj=None):
        # 上报后条目不可删除，Django 后台的删除链接与 delete_selected 都走这里
        if obj is not None and obj.batch.is_submitted:
            return False
        return super().has_delete_permission(request, obj)

    def get_queryset(self, request):
        return super().get_queryset(request).prefetch_related("attachments")

    @admin.display(description="附件")
    def attachments_display(self, obj):
        def row(attachment):
            if not attachment.file:
                return format_html(
                    "{} {} {}",
                    attachment.get_kind_display(),
                    attachment.amount if attachment.amount is not None else "",
                    attachment.note,
                )
            return format_html(
                '<a href="{}">{} {} {}</a>',
                reverse("file_serve", args=[attachment.pk]),
                attachment.get_kind_display(),
                attachment.amount if attachment.amount is not None else "",
                attachment.order_no or attachment.merchant_no or attachment.invoice_no or "",
            )

        rows = [row(attachment) for attachment in obj.attachments.all()]
        return format_html_join("<br>", "{}", ((item,) for item in rows)) if rows else "无"

    class AuditLogInline(admin.TabularInline):
        model = AuditLog
        extra = 0
        can_delete = False
        fields = ("created_at", "actor_name", "action", "summary")
        readonly_fields = fields

        @admin.display(description="明细")
        def summary(self, obj):
            return "；".join(f"{label}: {text}" for label, text in obj.detail_rows())

        def has_add_permission(self, request, obj=None):
            return False

    inlines = (AuditLogInline,)

    @admin.display(description="组")
    def group(self, obj):
        return obj.batch.group.name

    def get_form(self, request, obj=None, change=False, **kwargs):
        form_class = super().get_form(request, obj, change=change, **kwargs)
        form_class.current_user = request.user
        return form_class

    def save_model(self, request, obj, form, change):
        if form.status_changed:
            mark_comment(obj, form.cleaned_data.get("review_comment", ""))
        super().save_model(request, obj, form, change)

    def _bulk_status(self, request, queryset, status):
        skipped = 0
        for obj in queryset:
            if obj.batch.is_submitted:
                skipped += 1
                continue
            obj.status = status
            obj.save()
        if skipped:
            self.message_user(request, f"{skipped} 条属已上报批次，状态未改动", messages.WARNING)

    @admin.action(description="标记为已通过")
    def approve_items(self, request, queryset):
        if request.POST.get("confirm") != "yes":
            # 审核意见与置为已通过绑定：先确认填写审核意见，再逐条过闸口
            context = {
                **self.admin_site.each_context(request),
                "title": "标记为已通过",
                "opts": self.model._meta,
                "app_label": self.model._meta.app_label,
                "queryset": queryset,
                "action_checkbox_name": ACTION_CHECKBOX_NAME,
            }
            return TemplateResponse(request, "admin/core/item/approve_items.html", context)
        comment, comment_error = review.review_comment(request.POST.get("comment"), True)
        if comment_error:
            self.message_user(request, comment_error, messages.ERROR)
            return None
        approved = 0
        skipped = []
        with transaction.atomic():
            # 锁序与看板批量审核一致：批次按 id 排序加锁，再锁条目并复查
            batch_ids = sorted(queryset.values_list("batch_id", flat=True).distinct())
            for batch_id in batch_ids:
                Batch.objects.select_for_update().get(pk=batch_id)
            locked = (
                Item.objects.select_related("batch")
                .prefetch_related("attachments")
                .select_for_update()
                .filter(pk__in=queryset.values("pk"))
                .order_by("pk")
            )
            for item in locked:
                if item.batch.is_submitted:
                    skipped.append(f"《{item.title}》属已上报批次，状态未改动")
                    continue
                blocker = review.approval_blocker(request.user, item)
                if blocker:
                    skipped.append(blocker)
                    continue
                item.status = Item.STATUS_APPROVED
                mark_comment(item, comment)
                item.save(update_fields=["status", "updated_at"])
                approved += 1
        if approved:
            self.message_user(request, f"已通过 {approved} 条。", messages.SUCCESS)
        if skipped:
            self.message_user(
                request,
                f"{len(skipped)} 条未改动：{'；'.join(skipped)}",
                messages.WARNING,
            )
        return None

    @admin.action(description="标记为审核退回")
    def reject_items(self, request, queryset):
        self._bulk_status(request, queryset, Item.STATUS_REJECTED)

    @admin.action(description="标记为待审核")
    def reset_items(self, request, queryset):
        self._bulk_status(request, queryset, Item.STATUS_PENDING)

    actions = ("approve_items", "reject_items", "reset_items")


@admin.register(AuditLog)
class AuditLogAdmin(admin.ModelAdmin):
    list_display = ("created_at", "actor_name", "action", "item_repr", "summary")
    list_filter = ("action",)
    search_fields = ("actor_name", "item__title")

    @admin.display(description="动作")
    def action(self, obj):
        return obj.get_action_display()

    @admin.display(description="条目")
    def item_repr(self, obj):
        if obj.item is not None:
            url = f"../../item/{obj.item.pk}/change/"
            return format_html('<a href="{}">#{}</a>', url, obj.item.pk)
        return f"#{obj.item_pk}（已删除）"

    @admin.display(description="明细")
    def summary(self, obj):
        text = "；".join(f"{label}: {text}" for label, text in obj.detail_rows())
        return text[:80]

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(Category)
class CategoryAdmin(admin.ModelAdmin):
    list_display = ("name", "description", "order")
    list_editable = ("order",)
    search_fields = ("name", "description")


class BatchAdminForm(forms.ModelForm):
    """后台新增批次时执行每用户建批上限校验。"""

    current_user = None

    class Meta:
        model = Batch
        fields = "__all__"

    def clean(self):
        cleaned = super().clean()
        if not self.instance._state.adding:
            return cleaned
        if "group" not in cleaned or "created_by" not in cleaned:
            return cleaned
        creator = cleaned.get("created_by") or self.current_user
        if creator is not None and batch_quota_reached(creator):
            raise forms.ValidationError(
                f"用户 {creator.get_username()} 创建的批次已达上限"
                f"（{MAX_BATCHES_PER_USER} 个），请删除旧批次后再试。"
            )
        return cleaned


class BatchLogInline(admin.TabularInline):
    model = BatchLog
    extra = 0
    can_delete = False
    fields = ("created_at", "actor_name", "action")
    readonly_fields = fields

    def has_add_permission(self, request, obj=None):
        return False


@admin.register(Batch)
class BatchAdmin(admin.ModelAdmin):
    form = BatchAdminForm
    list_display = (
        "name",
        "group",
        "created_by",
        "created_at",
        "status_label",
        "submitted_by",
        "archived_at",
        "item_count",
    )
    list_filter = ("group",)
    list_select_related = ("group", "created_by", "submitted_by")
    search_fields = ("name", "created_by__username", "created_by__first_name")
    readonly_fields = ("submitted_at", "submitted_by", "archived_at")
    inlines = (BatchLogInline,)
    change_form_template = "admin/core/batch/change_form.html"

    def get_form(self, request, obj=None, change=False, **kwargs):
        form_class = super().get_form(request, obj, change=change, **kwargs)
        form_class.current_user = request.user
        return form_class

    def save_model(self, request, obj, form, change):
        if not change and obj.created_by_id is None:
            obj.created_by = request.user
        super().save_model(request, obj, form, change)

    @admin.display(description="状态")
    def status_label(self, obj):
        return obj.status_label

    @admin.display(description="条目数")
    def item_count(self, obj):
        return obj.items.count()

    def get_urls(self):
        urls = super().get_urls()
        custom = [
            path(
                "<path:object_id>/delete-batch/",
                self.admin_site.admin_view(self.delete_batch_view),
                name="core_batch_delete_batch",
            ),
        ]
        return custom + urls

    def has_delete_permission(self, request, obj=None):
        # 删除只走自定义确认页，Django 默认删除入口与 delete_selected 一律关闭
        return False

    def get_list_display(self, request):
        display = list(super().get_list_display(request))
        if request.user.is_superuser:
            display.append("delete_batch_link")
        return display

    @admin.display(description="删除")
    def delete_batch_link(self, obj):
        return format_html(
            '<a href="{}">删除</a>',
            reverse("admin:core_batch_delete_batch", args=[obj.pk]),
        )

    def delete_batch_view(self, request, object_id, extra_context=None):
        if not request.user.is_superuser:
            raise PermissionDenied
        batch = self.get_object(request, object_id)
        if batch is None:
            raise Http404("批次不存在")
        items = batch_deletion.load_items(batch)
        summary = batch_deletion.summarize(items)
        blocker = batch_deletion.deletion_blocker(batch, items)
        error = None
        if request.method == "POST":
            if blocker:
                error = blocker
            else:
                try:
                    batch_deletion.delete_batch(
                        batch,
                        actor=request.user,
                        token=request.POST.get("token", ""),
                        confirm_name=request.POST.get("confirm_name", ""),
                        confirmed=request.POST.get("confirmed") == "yes",
                    )
                except batch_deletion.BatchDeletionError as exc:
                    error = str(exc)
                    batch = Batch.objects.filter(pk=batch.pk).first()
                    if batch is None:
                        self.message_user(request, "批次已被删除。", messages.WARNING)
                        return redirect("admin:core_batch_changelist")
                    items = batch_deletion.load_items(batch)
                    summary = batch_deletion.summarize(items)
                    blocker = batch_deletion.deletion_blocker(batch, items)
                else:
                    self.message_user(request, f"已删除批次「{batch.name}」，快照与留痕已保存。")
                    return redirect("admin:core_batch_changelist")
        token = None if blocker else batch_deletion.issue_token(batch, summary)
        context = {
            **self.admin_site.each_context(request),
            "title": f"删除批次：{batch.name}",
            "opts": self.model._meta,
            "app_label": self.model._meta.app_label,
            "batch": batch,
            "items": items,
            "summary": summary,
            "blocker": blocker,
            "error": error,
            "token": token,
            "snapshot_dir": batch_deletion.snapshot_dir_preview(batch),
            "created_by_label": batch_deletion.user_label(batch.created_by) or "—",
        }
        if extra_context:
            context.update(extra_context)
        return TemplateResponse(request, "admin/core/batch/delete_batch.html", context)

    def _run(self, request, queryset, action):
        for batch in queryset:
            try:
                action(batch, request.user)
            except settlement.BatchStateError as exc:
                self.message_user(request, f"{batch.name}：{exc}", messages.ERROR)

    @admin.action(description="标记为已上报")
    def mark_submitted(self, request, queryset):
        self._run(request, queryset, settlement.submit)

    @admin.action(description="撤回上报")
    def withdraw_submission(self, request, queryset):
        self._run(request, queryset, settlement.withdraw)

    @admin.action(description="解除归档")
    def unarchive_batches(self, request, queryset):
        self._run(request, queryset, settlement.unarchive)

    actions = ("mark_submitted", "withdraw_submission", "unarchive_batches")


@admin.register(BatchLog)
class BatchLogAdmin(admin.ModelAdmin):
    list_display = ("created_at", "batch", "action", "actor_name")
    list_filter = ("action",)
    search_fields = ("batch__name", "actor_name")

    @admin.display(description="动作")
    def action(self, obj):
        return obj.get_action_display()

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(BatchDeletion)
class BatchDeletionAdmin(admin.ModelAdmin):
    list_display = (
        "created_at",
        "batch_name",
        "group_name",
        "item_count",
        "amount_total",
        "actor_name",
        "files_cleaned_at",
    )
    list_filter = ("files_cleaned_at",)
    search_fields = ("batch_name", "group_name", "created_by_name", "actor_name")
    readonly_fields = (
        "batch_name",
        "group_name",
        "created_by_name",
        "item_count",
        "amount_total",
        "attachment_count",
        "attachment_names",
        "missing_files",
        "stored_files",
        "snapshot_dir",
        "actor",
        "actor_name",
        "created_at",
        "files_cleaned_at",
    )
    date_hierarchy = "created_at"

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(Feedback)
class FeedbackAdmin(admin.ModelAdmin):
    list_display = (
        "user",
        "rating",
        "friction_labels",
        "suggestion_excerpt",
        "submitted_at",
        "dismissed_at",
        "dismissed_count",
    )
    list_filter = ("rating", "submitted_at", "dismissed_at")
    search_fields = ("user__username", "user__first_name", "suggestion", "friction_note")
    readonly_fields = (
        "user",
        "rating",
        "friction_labels",
        "friction_note",
        "suggestion",
        "submitted_at",
        "dismissed_at",
        "dismissed_count",
        "created_at",
    )

    @admin.display(description="不顺手的地方")
    def friction_labels(self, obj):
        labels = dict(FRICTION_CHOICES)
        return "、".join(labels.get(value, value) for value in obj.friction or [])

    @admin.display(description="改进建议")
    def suggestion_excerpt(self, obj):
        return obj.suggestion if len(obj.suggestion) <= 40 else f"{obj.suggestion[:40]}…"

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False
