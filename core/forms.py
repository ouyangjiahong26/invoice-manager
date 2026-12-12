from django import forms
from django.contrib.auth.models import Group, User
from django.db.models import Q

from .attachments import category_help_text, transfer_amount_error
from .models import FRICTION_CHOICES, Attachment, Feedback, Item


class ItemPanelForm(forms.ModelForm):
    """侧边栏新建/编辑表单。付款人姓名与账号全员可填，非 staff 剔除审核状态字段。"""

    version = forms.CharField(widget=forms.HiddenInput, required=False)

    class Meta:
        model = Item
        fields = [
            "title",
            "category",
            "actual_amount",
            "invoice_amount",
            "status",
            "owner",
            "payer_name",
        ]
        widgets = {
            "title": forms.TextInput(attrs={"class": "form-control"}),
            "actual_amount": forms.NumberInput(attrs={"class": "form-control", "step": "0.01"}),
            "invoice_amount": forms.NumberInput(attrs={"class": "form-control", "step": "0.01"}),
        }
        help_texts = {
            "title": "买了什么，如：夸克网盘会员、绿联USB3.0转千兆网口×2。同一种多件加 ×N，"
            "多个物品用顿号连接，条目多时概括为“等 N 件”，不超过 40 字，去掉发票上的 *品类* 前缀",
            "actual_amount": "自己实际掏的钱 = 支付合计 − 退款。有优惠/立减按实付填"
            "（发票 19.90、花呗立减后实付 19.72，此时填 19.72）",
            "invoice_amount": "发票票面价税合计。多张发票会自动加总，也可手动修改",
            "payer_name": "实际报销的人，可以没有系统账号",
        }

    def __init__(
        self,
        *args,
        staff=False,
        frozen=False,
        review_separate=False,
        groups=None,
        submitter=None,
        **kwargs,
    ):
        super().__init__(*args, **kwargs)
        self.submitter = submitter
        self.self_label = ""
        if submitter is not None:
            self.self_label = (submitter.get_full_name() or submitter.username)[:100]
        if self.instance.pk and self.instance.updated_at:
            # 编辑表单携带打开时的版本（updated_at），保存时与库中不一致则拒绝
            self.initial["version"] = self.instance.updated_at.isoformat()
        self.fields["category"].empty_label = "请选择类别"
        self.fields["category"].help_text = category_help_text()
        self.fields["payer_name"].required = False
        self.fields["owner"] = forms.ModelChoiceField(
            queryset=User.objects.filter(is_active=True),
            label="付款人账号（可选）",
            empty_label="不关联账号",
            required=False,
        )
        if self.instance.pk and self.instance.owner_id:
            # 已停用的付款人账号保留在选项里，避免只改金额时关联被静默清空
            self.fields["owner"].queryset = User.objects.filter(
                Q(is_active=True) | Q(pk=self.instance.owner_id)
            )
        if groups is not None:
            self.fields["group"] = forms.ModelChoiceField(
                queryset=Group.objects.filter(pk__in=[group.pk for group in groups]).order_by("id"),
                label="组",
                empty_label="请选择组",
                help_text="条目提交到所选未上报批次，缺省取最近创建的未上报批次。"
                "开启成员自助的组，非管理员成员只能提交到自己创建的批次",
            )
        if frozen:
            # 已上报批次内容冻结，付款人与审核状态一并不可改
            del self.fields["status"]
            del self.fields["owner"]
            del self.fields["payer_name"]
        elif not staff:
            del self.fields["status"]
        elif review_separate:
            # 侧边栏另有独立审核区，明细表单不再重复状态与审核意见
            del self.fields["status"]
        else:
            self.fields["review_comment"] = forms.CharField(
                label="审核意见",
                max_length=200,
                required=False,
                widget=forms.Textarea(attrs={"rows": 3}),
                help_text="学生可见。改状态时必填，没改状态请留空",
            )
        self.order_fields(
            [
                "group",
                "title",
                "category",
                "actual_amount",
                "invoice_amount",
                "status",
                "payer_name",
                "owner",
                "review_comment",
            ]
        )

    def clean(self):
        cleaned = super().clean()
        if "payer_name" not in self.fields:
            return cleaned
        payer_name = cleaned.get("payer_name")
        owner = cleaned.get("owner")
        old_owner = getattr(self.instance, "owner", None)
        old_label = "" if old_owner is None else (old_owner.get_full_name() or old_owner.username)
        if owner is not None:
            # 关联账号时姓名留空或未改（仍是原付款人或提交者本人）则随账号带出
            if not payer_name or payer_name in {old_label, self.self_label}:
                payer_name = (owner.get_full_name() or owner.username)[:100]
                cleaned["payer_name"] = payer_name
        elif payer_name == self.self_label or (not payer_name and not self.instance.pk):
            # 留空（新建）或仍为提交者本人姓名：按提交者本人记账
            payer_name = self.self_label
            cleaned["payer_name"] = payer_name
            cleaned["owner"] = self.submitter
        if not payer_name:
            self.add_error("payer_name", "请填写付款人姓名")
        return cleaned


class FeedbackForm(forms.Form):
    """登录反馈弹窗：评分必选，1 到 3 分至少选一项不顺手的地方，4 到 5 分必须写改进建议。"""

    rating = forms.TypedChoiceField(
        label="总体评分",
        choices=Feedback.RATING_CHOICES,
        coerce=int,
        widget=forms.RadioSelect,
    )
    friction = forms.MultipleChoiceField(
        label="哪里不顺手",
        choices=FRICTION_CHOICES,
        required=False,
        widget=forms.CheckboxSelectMultiple,
    )
    friction_note = forms.CharField(
        label="补充说明",
        required=False,
        max_length=2000,
        widget=forms.Textarea(attrs={"rows": 3, "maxlength": 2000}),
    )
    suggestion = forms.CharField(
        label="还有哪些可以改进",
        required=False,
        max_length=2000,
        widget=forms.Textarea(attrs={"rows": 4, "maxlength": 2000}),
    )

    def clean(self):
        cleaned = super().clean()
        rating = cleaned.get("rating")
        if rating is None:
            return cleaned
        if rating <= 3:
            if not cleaned.get("friction"):
                self.add_error("friction", "至少选一项不顺手的地方。")
        elif not cleaned.get("suggestion", "").strip():
            self.add_error("suggestion", "请填写还有哪些可以改进。")
        return cleaned


class AttachmentForm(forms.ModelForm):
    items_summary = forms.CharField(
        label="内容摘要",
        required=False,
        widget=forms.TextInput(attrs={"class": "form-control"}),
    )

    class Meta:
        model = Attachment
        fields = [
            "kind",
            "amount",
            "items_summary",
            "note",
            "invoice",
            "order_no",
            "merchant_no",
            "invoice_no",
        ]
        widgets = {
            "kind": forms.Select(attrs={"class": "form-control"}),
            "amount": forms.NumberInput(attrs={"class": "form-control", "step": "0.01"}),
            "note": forms.TextInput(attrs={"class": "form-control", "maxlength": "200"}),
            "order_no": forms.TextInput(attrs={"class": "form-control"}),
            "merchant_no": forms.TextInput(attrs={"class": "form-control"}),
            "invoice_no": forms.TextInput(attrs={"class": "form-control"}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        ocr = self.instance.ocr_data if isinstance(self.instance.ocr_data, dict) else {}
        self.fields["items_summary"].initial = ocr.get("items_summary", "")
        self.fields["invoice"].queryset = Attachment.objects.filter(
            item_id=self.instance.item_id, kind=Attachment.KIND_INVOICE
        ).order_by("id")
        self.fields["note"].required = False
        self.fields["invoice"].required = False

    def clean(self):
        cleaned = super().clean()
        kind = cleaned.get("kind")
        if kind in Attachment.ADJUSTMENT_KINDS:
            if self.instance.pk and self.instance.kind not in Attachment.ADJUSTMENT_KINDS:
                self.add_error("kind", "文件类附件与调整记录不能互相转换，请删除后重新添加")
            if cleaned.get("amount") is None:
                self.add_error("amount", "请填写调整金额")
            if not (cleaned.get("note") or "").strip():
                self.add_error("note", "请填写调整说明")
        else:
            if self.instance.pk and self.instance.kind in Attachment.ADJUSTMENT_KINDS:
                self.add_error("kind", "文件类附件与调整记录不能互相转换，请删除后重新添加")
            if kind in Attachment.TRANSFER_KINDS and cleaned.get("amount") is None:
                self.add_error("amount", transfer_amount_error(kind))
            cleaned["note"] = ""
            cleaned["invoice"] = None
        return cleaned

    def save(self, commit=True):
        attachment = super().save(commit=False)
        if attachment.kind in Attachment.ADJUSTMENT_KINDS:
            attachment.file = ""
            attachment.order_no = ""
            attachment.merchant_no = ""
            attachment.invoice_no = ""
            attachment.ocr_data = None
        elif attachment.kind == Attachment.KIND_ITEM:
            # 实物图不参与金额核算与单号校验：保存时清掉这四类字段，只保留内容摘要
            attachment.amount = None
            attachment.order_no = ""
            attachment.merchant_no = ""
            attachment.invoice_no = ""
            ocr = dict(attachment.ocr_data) if isinstance(attachment.ocr_data, dict) else {}
            summary = (self.cleaned_data.get("items_summary") or "").strip()[:200]
            if summary:
                ocr["items_summary"] = summary
            else:
                ocr.pop("items_summary", None)
            attachment.ocr_data = ocr or None
        elif attachment.kind in Attachment.TRANSFER_KINDS:
            # 转账凭证没有平台单号、商户单号与发票号码
            attachment.order_no = ""
            attachment.merchant_no = ""
            attachment.invoice_no = ""
        if commit:
            attachment.save()
            if attachment.kind != Attachment.KIND_INVOICE:
                # 发票改成其他类型后不再作为调整记录的归属目标，绑定关系随之解除
                Attachment.objects.filter(invoice=attachment).update(invoice=None)
        return attachment
