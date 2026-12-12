from django.conf import settings
from django.core.validators import MinValueValidator
from django.db import models
from django.db.models.functions import Trim
from django.db.models.signals import post_save
from django.dispatch import receiver


NON_NEGATIVE_AMOUNT = MinValueValidator(0, message="金额不能为负")


class Category(models.Model):
    name = models.CharField("类别名称", max_length=50, unique=True)
    description = models.CharField("类别说明", max_length=200, blank=True, default="")
    order = models.PositiveSmallIntegerField("排序", default=0)

    class Meta:
        ordering = ["order", "id"]
        verbose_name = "类别"
        verbose_name_plural = "类别"

    def __str__(self):
        return self.name


class GroupSettings(models.Model):
    group = models.OneToOneField(
        "auth.Group",
        on_delete=models.CASCADE,
        related_name="settings",
        verbose_name="组",
    )
    self_service = models.BooleanField(
        "成员可自建批次并审批自己的批次",
        default=False,
        help_text="开启后，组成员可以创建批次，并审批自己创建批次中的条目",
    )
    members_see_own_batches = models.BooleanField(
        "成员只能看到自己创建的批次",
        default=False,
        help_text="开启后，组内非管理员只能看到、提交自己创建的批次",
    )
    invoice_managers = models.ManyToManyField(
        settings.AUTH_USER_MODEL,
        blank=True,
        related_name="invoice_managed_groups",
        verbose_name="发票管理员",
        help_text="可以在批量上传页替本组任意付款人上传条目，必须是本组成员",
    )

    class Meta:
        verbose_name = "组设置"
        verbose_name_plural = "组设置"

    def __str__(self):
        return f"{self.group.name} 设置"


class Batch(models.Model):
    name = models.CharField("批次名称", max_length=100)
    group = models.ForeignKey(
        "auth.Group",
        on_delete=models.PROTECT,
        related_name="batches",
        verbose_name="组",
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="created_batches",
        verbose_name="创建人",
    )
    created_at = models.DateTimeField("创建时间", auto_now_add=True)
    submitted_at = models.DateTimeField("上报时间", null=True, blank=True)
    submitted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="submitted_batches",
        verbose_name="上报人",
    )
    archived_at = models.DateTimeField("归档时间", null=True, blank=True)

    STATUS_DRAFT = "draft"
    STATUS_SUBMITTED = "submitted"
    STATUS_ARCHIVED = "archived"
    STATUS_CHOICES = [
        (STATUS_DRAFT, "未上报"),
        (STATUS_SUBMITTED, "已上报"),
        (STATUS_ARCHIVED, "已归档"),
    ]

    class Meta:
        # 创建时间完全相同（时钟精度不足时可能发生）会并列，用 id 兜底保证“最新批次”确定
        ordering = ["-created_at", "-id"]
        verbose_name = "报销批次"
        verbose_name_plural = "报销批次"
        constraints = [
            models.UniqueConstraint(fields=["group", "name"], name="unique_batch_name_per_group")
        ]

    def __str__(self):
        return f"{self.group.name} · {self.name}"

    @property
    def status(self):
        if self.archived_at is not None:
            return self.STATUS_ARCHIVED
        if self.submitted_at is not None:
            return self.STATUS_SUBMITTED
        return self.STATUS_DRAFT

    @property
    def status_label(self):
        return dict(self.STATUS_CHOICES)[self.status]

    @property
    def is_submitted(self):
        return self.submitted_at is not None

    @property
    def is_archived(self):
        return self.archived_at is not None


class BatchLog(models.Model):
    """批次生命周期留痕：上报、撤回上报、自动归档、解除归档、清理附件。"""

    ACTION_SUBMIT = "submit"
    ACTION_WITHDRAW = "withdraw"
    ACTION_ARCHIVE = "archive"
    ACTION_UNARCHIVE = "unarchive"
    ACTION_CLEAN = "clean"
    ACTION_CHOICES = [
        (ACTION_SUBMIT, "上报"),
        (ACTION_WITHDRAW, "撤回上报"),
        (ACTION_ARCHIVE, "自动归档"),
        (ACTION_UNARCHIVE, "解除归档"),
        (ACTION_CLEAN, "清理附件"),
    ]

    batch = models.ForeignKey(
        Batch, on_delete=models.CASCADE, related_name="logs", verbose_name="批次"
    )
    action = models.CharField("动作", max_length=10, choices=ACTION_CHOICES)
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        on_delete=models.SET_NULL,
        related_name="batch_logs",
        verbose_name="操作人",
    )
    actor_name = models.CharField("操作人姓名", max_length=100, blank=True)
    created_at = models.DateTimeField("操作时间", auto_now_add=True)

    class Meta:
        ordering = ["-created_at", "-id"]
        verbose_name = "批次留痕"
        verbose_name_plural = "批次留痕"

    def __str__(self):
        return f"{self.actor_name or '系统'} {self.get_action_display()} {self.batch_id}"


class Item(models.Model):
    STATUS_PENDING = "pending"
    STATUS_APPROVED = "approved"
    STATUS_REJECTED = "rejected"
    STATUS_CHOICES = [
        (STATUS_PENDING, "待审核"),
        (STATUS_APPROVED, "已通过"),
        (STATUS_REJECTED, "审核退回"),
    ]

    SETTLEMENT_UNSETTLED = "unsettled"
    SETTLEMENT_PAID = "paid"
    SETTLEMENT_RETURNED = "returned"
    SETTLEMENT_DROPPED = "dropped"
    SETTLEMENT_CHOICES = [
        (SETTLEMENT_UNSETTLED, "未到账"),
        (SETTLEMENT_PAID, "已到账"),
        (SETTLEMENT_RETURNED, "财务退回"),
        (SETTLEMENT_DROPPED, "不再上报"),
    ]
    SETTLED_STATUSES = (SETTLEMENT_PAID, SETTLEMENT_DROPPED)

    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="items",
        verbose_name="付款人账号",
    )
    payer_name = models.CharField("付款人姓名", max_length=100)
    uploaded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="uploaded_items",
        verbose_name="上传者",
    )
    title = models.CharField("明细", max_length=200)
    category = models.ForeignKey(
        Category,
        on_delete=models.PROTECT,
        related_name="items",
        verbose_name="类别",
    )
    actual_amount = models.DecimalField(
        "实付款", max_digits=10, decimal_places=2, validators=[NON_NEGATIVE_AMOUNT]
    )
    invoice_amount = models.DecimalField(
        "发票金额",
        max_digits=10,
        decimal_places=2,
        null=True,
        blank=True,
        validators=[NON_NEGATIVE_AMOUNT],
    )
    status = models.CharField("状态", max_length=10, choices=STATUS_CHOICES, default=STATUS_PENDING)
    batch = models.ForeignKey(
        Batch,
        on_delete=models.PROTECT,
        related_name="items",
        verbose_name="批次",
    )
    settlement_status = models.CharField(
        "结算状态",
        max_length=10,
        choices=SETTLEMENT_CHOICES,
        default=SETTLEMENT_UNSETTLED,
    )
    paid_on = models.DateField("到账日期", null=True, blank=True)
    settlement_reason = models.CharField("结算原因", max_length=200, blank=True, default="")
    position = models.PositiveIntegerField("顺序", default=0)
    split_group = models.CharField(
        "拆分标识",
        max_length=36,
        blank=True,
        default="",
        db_index=True,
        help_text="同一次拆分的条目共享该标识，金额校验按组汇总",
    )
    shared_payment_group = models.CharField(
        "合付组",
        max_length=36,
        blank=True,
        default="",
        db_index=True,
        help_text="共用同一笔付款凭证的条目共享该标识，判重与金额核对按组计算",
    )

    created_at = models.DateTimeField("提交时间", auto_now_add=True)
    updated_at = models.DateTimeField("更新时间", auto_now=True)

    class Meta:
        ordering = ["position", "id"]
        verbose_name = "报销条目"
        verbose_name_plural = "报销条目"
        indexes = [models.Index(fields=["position"], name="item_position_idx")]

    def __str__(self):
        return f"{self.payer_name} {self.title} {self.actual_amount}"

    def save(self, *args, **kwargs):
        # 兼容直接 ORM 构造与历史数据：未显式填写时从付款人账号补全
        if not self.payer_name and self.owner_id:
            self.payer_name = (self.owner.get_full_name() or self.owner.username)[:100]
        if not self.uploaded_by_id and self.owner_id and self._state.adding:
            self.uploaded_by_id = self.owner_id
        super().save(*args, **kwargs)

    @classmethod
    def next_position(cls):
        return (cls.objects.aggregate(m=models.Max("position"))["m"] or 0) + 1

    def attachment_of_kind(self, kind):
        """该条目下指定类型的第一张附件（配合 prefetch_related 零额外查询）。"""
        for attachment in self.attachments.all():
            if attachment.kind == kind:
                return attachment
        return None

    @property
    def first_invoice(self):
        return self.attachment_of_kind(Attachment.KIND_INVOICE)

    @property
    def first_payment(self):
        return self.attachment_of_kind(Attachment.KIND_PAYMENT)


class Attachment(models.Model):
    """条目下的单个票据文件：发票 / 支付记录 / 对公转账凭证 / 私对公转账凭证 / 退款记录 / 优惠 / 扣款 / 平台订单截图 / 证明材料 / 实物图，一条目可有多张。优惠与扣款合称调整记录，只解释发票与实付的差额，不要求文件。"""

    KIND_INVOICE, KIND_PAYMENT, KIND_REFUND, KIND_DISCOUNT, KIND_DEDUCTION, KIND_ORDER = (
        "invoice",
        "payment",
        "refund",
        "discount",
        "deduction",
        "order",
    )
    KIND_TRANSFER, KIND_SUPPORT, KIND_ITEM = "transfer", "support", "item"
    KIND_PERSONAL_TRANSFER = "personal_transfer"
    # 付款凭证（旧称支付侧）：计入实付款、参与金额互证与配对的三类票据
    PAYMENT_SIDE_KINDS = (KIND_PAYMENT, KIND_TRANSFER, KIND_PERSONAL_TRANSFER)
    # 转账凭证：必须有金额，不存平台单号、商户单号与发票号码
    TRANSFER_KINDS = (KIND_TRANSFER, KIND_PERSONAL_TRANSFER)
    ADJUSTMENT_KINDS = (KIND_DISCOUNT, KIND_DEDUCTION)
    KIND_CHOICES = [
        (KIND_INVOICE, "发票"),
        (KIND_PAYMENT, "支付记录"),
        (KIND_TRANSFER, "对公转账凭证"),
        (KIND_PERSONAL_TRANSFER, "私对公转账凭证"),
        (KIND_REFUND, "退款记录"),
        (KIND_DISCOUNT, "优惠"),
        (KIND_DEDUCTION, "扣款"),
        (KIND_ORDER, "平台订单截图"),
        (KIND_SUPPORT, "证明材料"),
        (KIND_ITEM, "实物图"),
    ]

    item = models.ForeignKey(
        Item, on_delete=models.CASCADE, related_name="attachments", verbose_name="所属条目"
    )
    kind = models.CharField("类型", max_length=20, choices=KIND_CHOICES)
    file = models.FileField("文件", upload_to="attachments/%Y%m/", blank=True)
    amount = models.DecimalField(
        "金额",
        max_digits=10,
        decimal_places=2,
        null=True,
        blank=True,
        validators=[NON_NEGATIVE_AMOUNT],
    )
    note = models.CharField("说明", max_length=200, blank=True, default="")
    invoice = models.ForeignKey(
        "self",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="adjustments",
        verbose_name="关联发票",
        limit_choices_to={"kind": KIND_INVOICE},
        help_text="调整记录可绑定本条目的一张发票，不绑定则属于整个条目",
    )
    order_no = models.CharField("平台单号", max_length=64, blank=True)
    merchant_no = models.CharField("商户单号", max_length=64, blank=True)
    invoice_no = models.CharField("发票号码", max_length=50, blank=True)
    ocr_data = models.JSONField("识别结果", null=True, blank=True)
    is_dark = models.BooleanField("深色检测缓存", null=True, blank=True, editable=False)
    created_at = models.DateTimeField("上传时间", auto_now_add=True)

    class Meta:
        ordering = ["kind", "id"]
        verbose_name = "附件"
        verbose_name_plural = "附件"
        indexes = [
            # 判重查询对单号做 Trim 注解比对，表达式索引与查询表达式一致（#172）
            models.Index(Trim("order_no"), name="attachment_order_no_trim"),
            models.Index(Trim("merchant_no"), name="attachment_merchant_no_trim"),
            models.Index(Trim("invoice_no"), name="attachment_invoice_no_trim"),
        ]

    def __str__(self):
        return f"{self.get_kind_display()} {self.file.name or self.note}"

    @property
    def is_pdf(self):
        return bool(self.file) and self.file.name.lower().endswith(".pdf")

    @property
    def display_name(self):
        """文件名（去掉存储路径前缀），供页面显示。"""
        if not self.file:
            return ""
        return self.file.name.rsplit("/", 1)[-1]


FRICTION_CHOICES = [
    ("recognition", "发票识别不准"),
    ("pairing", "配对麻烦"),
    ("table", "表格不好用"),
    ("export", "导出对不上"),
    ("other", "其他"),
]


class Feedback(models.Model):
    """登录反馈弹窗的一条账号记录：评分与按评分分流的答案，dismissed_at 为最后一次关闭时间。"""

    RATING_CHOICES = [
        (1, "很不顺手"),
        (2, "不顺手"),
        (3, "一般"),
        (4, "顺手"),
        (5, "很顺手"),
    ]

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="feedback",
        verbose_name="账号",
    )
    rating = models.PositiveSmallIntegerField("评分", choices=RATING_CHOICES, null=True, blank=True)
    friction = models.JSONField("不顺手的地方", default=list, blank=True)
    friction_note = models.TextField("补充说明", blank=True)
    suggestion = models.TextField("改进建议", blank=True)
    submitted_at = models.DateTimeField("提交时间", null=True, blank=True)
    dismissed_at = models.DateTimeField("关闭时间", null=True, blank=True)
    dismissed_count = models.PositiveSmallIntegerField("关闭次数", default=0)
    created_at = models.DateTimeField("创建时间", auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]
        verbose_name = "反馈"
        verbose_name_plural = "反馈"

    def __str__(self):
        return self.user.get_full_name() or self.user.username

    @property
    def is_closed(self):
        """提交或第二次关闭后不再弹窗；第一次关闭仍有 7 天冷却后的重弹机会。"""
        return bool(self.submitted_at or self.dismissed_count >= 2)


class AuditLog(models.Model):
    ACTION_CREATE = "create"
    ACTION_UPDATE = "update"
    ACTION_DELETE = "delete"
    ACTION_CHOICES = [
        (ACTION_CREATE, "创建"),
        (ACTION_UPDATE, "修改"),
        (ACTION_DELETE, "删除"),
    ]
    item = models.ForeignKey(
        Item,
        null=True,
        on_delete=models.SET_NULL,
        related_name="audit_logs",
        verbose_name="条目",
    )
    item_pk = models.PositiveIntegerField("条目编号")
    action = models.CharField("动作", max_length=10, choices=ACTION_CHOICES)
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        on_delete=models.SET_NULL,
        related_name="audit_logs",
        verbose_name="操作人",
    )
    actor_name = models.CharField("操作人姓名", max_length=100, blank=True)
    snapshot = models.JSONField("变更明细", default=dict)
    comment = models.CharField("审核意见", max_length=200, blank=True)
    created_at = models.DateTimeField("操作时间", auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]
        verbose_name = "操作留痕"
        verbose_name_plural = "操作留痕"

    def __str__(self):
        return f"{self.actor_name or '系统'} {self.get_action_display()} #{self.item_pk}"

    def detail_rows(self):
        """返回 [(字段标签, 明细文本)]。update 为“由旧值改为新值”，create/delete 为终值。
        状态值按 choices 渲染中文；有审核意见时附一行。"""
        from .audit import FIELD_LABELS, format_attachments

        choice_labels = {
            "status": dict(Item.STATUS_CHOICES),
            "settlement_status": dict(Item.SETTLEMENT_CHOICES),
        }

        def choice_text(field, value):
            return choice_labels.get(field, {}).get(value, value)

        rows = []
        for field, change in self.snapshot.items():
            label = FIELD_LABELS.get(field, field)
            if field == "attachments":
                text = format_attachments(change)
            elif isinstance(change, list):
                values = [choice_text(field, value) for value in change]
                text = "由 {} 改为 {}".format(*values)
            else:
                text = choice_text(field, change)
            rows.append((label, text))
        if self.comment:
            rows.append(("审核意见", self.comment))
        return rows


class BatchDeletion(models.Model):
    """批次删除留痕：不随批次删除，记录删除时的批次摘要、快照与原始文件清单。"""

    batch_name = models.CharField("批次名称", max_length=100)
    group_name = models.CharField("组", max_length=150)
    created_by_name = models.CharField("创建人", max_length=150, blank=True)
    item_count = models.PositiveIntegerField("条目数")
    amount_total = models.DecimalField("金额合计", max_digits=14, decimal_places=2)
    attachment_count = models.PositiveIntegerField("附件记录数")
    attachment_names = models.JSONField("附件文件名", default=list)
    missing_files = models.JSONField("缺失文件", default=list)
    stored_files = models.JSONField("原始文件路径", default=list)
    snapshot_dir = models.CharField("快照目录", max_length=255)
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        on_delete=models.SET_NULL,
        related_name="batch_deletions",
        verbose_name="操作人",
    )
    actor_name = models.CharField("操作人姓名", max_length=100, blank=True)
    created_at = models.DateTimeField("删除时间", auto_now_add=True)
    files_cleaned_at = models.DateTimeField("原文件清理时间", null=True, blank=True)

    class Meta:
        ordering = ["-created_at", "-id"]
        verbose_name = "批次删除留痕"
        verbose_name_plural = "批次删除留痕"

    def __str__(self):
        return f"{self.batch_name}（{self.item_count} 条）"


class LoginRelease(models.Model):
    """账号最近一次登录时的部署版本，看板据此列出登录以来发布的版本（ADR-0052）。"""

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="login_release",
        verbose_name="账号",
    )
    version = models.CharField("登录时版本", max_length=20)
    updated_at = models.DateTimeField("更新时间", auto_now=True)

    class Meta:
        verbose_name = "登录版本"
        verbose_name_plural = "登录版本"

    def __str__(self):
        return f"{self.user} {self.version}"


@receiver(post_save, sender="core.Attachment")
def _cache_attachment_is_dark(sender, instance, **kwargs):
    """付款凭证与退款图片落盘后计算深色缓存，校验路径只读字段不再解码图片（#172）。

    只有付款凭证与退款附件的深色会被校验读取，其余类型不计算，不给上传
    路径增加无关的解码开销；类型后改为付款凭证的与历史附件由首次校验回填。
    """
    from .validation import IMAGE_SUFFIXES, _is_dark

    if instance.is_dark is not None or not instance.file:
        return
    if not instance.file.name.lower().endswith(IMAGE_SUFFIXES):
        return
    if instance.kind not in (*Attachment.PAYMENT_SIDE_KINDS, Attachment.KIND_REFUND):
        return
    value = _is_dark(instance.file)
    type(instance).objects.filter(pk=instance.pk).update(is_dark=value)
    # 写回内存副本，同请求内紧随其后的校验直接命中缓存
    instance.is_dark = value
