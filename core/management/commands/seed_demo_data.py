"""生成宣传片用的虚构演示数据。

数据只落在本地库与媒体目录，使用演示组、演示账号与固定日期，重复执行结果一致。
非 DEBUG 配置下必须显式 --force，避免误写生产库。
"""

import io
import json
import shutil
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.files.base import ContentFile
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from core.models import Attachment, Batch, Category, GroupSettings, Item

DEMO_PASSWORD = "demo-pass-2026"  # noqa: S105 演示账号密码，仅用于本地演示数据
DEMO_USERNAMES = ("demo_admin", "demo_student", "demo_student2", "demo_invoice")
DEMO_GROUP_DEFAULT = "演示组"
SECOND_GROUP = "归档演示组"
CREATED_AT = timezone.make_aware(datetime(2026, 11, 20, 9, 30), timezone.get_current_timezone())
SUBMITTED_AT = timezone.make_aware(datetime(2026, 11, 12, 10, 0), timezone.get_current_timezone())
ARCHIVED_AT = timezone.make_aware(datetime(2026, 10, 25, 16, 0), timezone.get_current_timezone())


def _png(lines):
    """画一张演示票据图，白底黑字，字节确定。"""
    from PIL import Image, ImageDraw, ImageFont

    image = Image.new("RGB", (720, 460), "#ffffff")
    draw = ImageDraw.Draw(image)
    font_path = Path(settings.BASE_DIR) / "core/fonts/NotoSansSC-GBK.ttf"
    font = ImageFont.truetype(str(font_path), 30)
    small = ImageFont.truetype(str(font_path), 22)
    for index, (text, size) in enumerate(lines):
        draw.text(
            (48, 56 + index * 62), text, fill="#18181b", font=font if size == "big" else small
        )
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


class Command(BaseCommand):
    help = "生成宣传片使用的虚构演示数据，可重复执行"

    def add_arguments(self, parser):
        parser.add_argument("--reset", action="store_true", help="先删除已有演示数据")
        parser.add_argument("--force", action="store_true", help="非 DEBUG 配置下允许执行")
        parser.add_argument("--group", default=DEMO_GROUP_DEFAULT, help="演示组名称")
        parser.add_argument("--export", default="", help="导出捕获配置的路径")

    def handle(self, *args, **options):
        if not settings.DEBUG and not options["force"]:
            raise CommandError("当前不是 DEBUG 配置，确认要写演示数据时加 --force")
        group_name = options["group"].strip() or DEMO_GROUP_DEFAULT
        with transaction.atomic():
            if options["reset"]:
                self._reset()
            data = self._seed(group_name)
            self._stamp_times(data)
        export_path = (
            Path(options["export"])
            if options["export"]
            else (Path(settings.MEDIA_ROOT) / "demo" / "capture-config.json")
        )
        export_path.parent.mkdir(parents=True, exist_ok=True)
        export_path.write_text(
            json.dumps(data["config"], ensure_ascii=False, indent=2), encoding="utf-8"
        )
        self.stdout.write(
            self.style.SUCCESS(
                f"演示数据就绪：{data['config']['counts']['total']} 个条目，捕获配置 {export_path}"
            )
        )

    def _reset(self):
        demo_ids = set(
            get_user_model()
            .objects.filter(username__in=DEMO_USERNAMES)
            .values_list("id", flat=True)
        )
        staging_root = Path(settings.MEDIA_ROOT) / "tmp" / "batch"
        if staging_root.exists():
            for session in staging_root.iterdir():
                try:
                    meta = json.loads((session / "meta.json").read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    continue
                if meta.get("user_id") in demo_ids:
                    shutil.rmtree(session, ignore_errors=True)
        Item.objects.filter(batch__group__name__in=[DEMO_GROUP_DEFAULT, SECOND_GROUP]).delete()
        Batch.objects.filter(group__name__in=[DEMO_GROUP_DEFAULT, SECOND_GROUP]).delete()
        Group.objects.filter(name__in=[DEMO_GROUP_DEFAULT, SECOND_GROUP]).delete()
        get_user_model().objects.filter(username__in=DEMO_USERNAMES).delete()

    def _seed(self, group_name):
        category_comm = Category.objects.get(name="通信费")
        category_device = Category.objects.get(name="设备费")
        category_office = Category.objects.get(name="办公杂支")

        admin = self._user("demo_admin", "演示管理员", staff=True)
        student = self._user("demo_student", "林小满")
        student2 = self._user("demo_student2", "周可")
        invoice_manager = self._user("demo_invoice", "陈一", staff=True)

        group, _ = Group.objects.get_or_create(name=group_name)
        second, _ = Group.objects.get_or_create(name=SECOND_GROUP)
        for user in (admin, student, student2, invoice_manager):
            user.groups.add(group)
        student2.groups.add(second)
        group_settings, _ = GroupSettings.objects.update_or_create(
            group=group,
            defaults={"self_service": False, "members_see_own_batches": False},
        )
        group_settings.invoice_managers.add(invoice_manager)

        unreported = self._batch(group, "20261126演示", admin, CREATED_AT)
        submitted = self._batch(group, "20261110演示", admin, SUBMITTED_AT, submitted_by=admin)
        archived = self._batch(
            group,
            "20261020演示",
            admin,
            ARCHIVED_AT,
            submitted_by=admin,
            archived=True,
        )

        items = []
        items.append(
            self._item(
                unreported,
                student,
                "夸克网盘会员",
                category_comm,
                "108.00",
                "108.00",
                status=Item.STATUS_APPROVED,
            )
        )
        self._attach(
            items[-1],
            Attachment.KIND_INVOICE,
            "demo-invoice-quark.png",
            invoice_no="26117000001234567890",
            amount="108.00",
            lines=[
                ("电子发票", "big"),
                ("销售方：示例云盘服务有限公司", "small"),
                ("价税合计：¥108.00", "small"),
                ("发票号码：26117000001234567890", "small"),
            ],
        )
        self._attach(
            items[-1],
            Attachment.KIND_PAYMENT,
            "demo-payment-quark.png",
            amount="108.00",
            order_no="20261126001234567890",
            lines=[
                ("支付宝支付记录", "big"),
                ("金额：¥108.00", "small"),
                ("订单号：20261126001234567890", "small"),
                ("交易时间：2026-11-20 09:41", "small"),
            ],
        )

        items.append(
            self._item(
                unreported,
                student,
                "绿联 USB3.0 转千兆网口×2",
                category_device,
                "198.00",
                "188.00",
                status=Item.STATUS_APPROVED,
            )
        )
        self._attach(
            items[-1],
            Attachment.KIND_INVOICE,
            "demo-invoice-ugreen.png",
            invoice_no="26117000002345678901",
            amount="198.00",
            lines=[
                ("电子发票", "big"),
                ("销售方：示例数码有限公司", "small"),
                ("价税合计：¥198.00", "small"),
                ("发票号码：26117000002345678901", "small"),
            ],
        )
        self._attach(
            items[-1],
            Attachment.KIND_PAYMENT,
            "demo-payment-ugreen.png",
            amount="188.00",
            order_no="4200001234202611201234567890",
            lines=[
                ("微信支付记录", "big"),
                ("金额：¥188.00", "small"),
                ("交易单号：4200001234202611201234567890", "small"),
            ],
        )
        self._attach(
            items[-1],
            Attachment.KIND_REFUND,
            "demo-refund-ugreen.png",
            amount="10.00",
            lines=[
                ("退款记录", "big"),
                ("金额：¥10.00", "small"),
                ("原支付交易单号：4200001234202611201234567890", "small"),
            ],
        )
        self._attach(
            items[-1],
            Attachment.KIND_ITEM,
            "demo-item-ugreen.png",
            lines=[("实物图", "big"), ("网口转换器与包装盒", "small")],
        )

        items.append(
            self._item(
                unreported,
                student,
                "一号院区到长沙黄花机场 2026-11-16",
                category_comm,
                "86.00",
                "86.00",
                status=Item.STATUS_PENDING,
            )
        )
        self._attach(
            items[-1],
            Attachment.KIND_PAYMENT,
            "demo-payment-didi.png",
            amount="86.00",
            order_no="2026111622001456789012345678",
            lines=[
                ("滴滴出行行程单", "big"),
                ("金额：¥86.00", "small"),
                ("订单号：2026111622001456789012345678", "small"),
                ("出发地：一号院区", "small"),
                ("目的地：长沙黄花机场", "small"),
            ],
        )

        items.append(
            self._item(
                unreported,
                student2,
                "京东订单 移动硬盘 1TB",
                category_device,
                "469.00",
                "469.00",
                status=Item.STATUS_PENDING,
            )
        )
        self._attach(
            items[-1],
            Attachment.KIND_ORDER,
            "demo-order-jd.png",
            order_no="312345678901",
            amount="469.00",
            lines=[
                ("京东订单详情", "big"),
                ("实付：¥469.00", "small"),
                ("订单编号：312345678901", "small"),
            ],
        )
        self._attach(
            items[-1],
            Attachment.KIND_INVOICE,
            "demo-invoice-jd.png",
            invoice_no="26117000003456789012",
            amount="469.00",
            lines=[
                ("电子发票", "big"),
                ("价税合计：¥469.00", "small"),
                ("发票号码：26117000003456789012", "small"),
            ],
        )
        self._attach(
            items[-1],
            Attachment.KIND_PAYMENT,
            "demo-payment-jd.png",
            amount="469.00",
            order_no="312345678901",
            lines=[
                ("京东支付记录", "big"),
                ("金额：¥469.00", "small"),
                ("订单编号：312345678901", "small"),
            ],
        )

        items.append(
            self._item(
                unreported,
                student,
                "腾讯云充值",
                category_comm,
                "1096.50",
                "1096.50",
                status=Item.STATUS_APPROVED,
            )
        )
        self._attach(
            items[-1],
            Attachment.KIND_SUPPORT,
            "demo-support-tencent.png",
            amount="1096.50",
            lines=[("充值流水", "big"), ("腾讯云充值 ¥1096.50 入余额", "small")],
        )
        self._attach(
            items[-1],
            Attachment.KIND_INVOICE,
            "demo-invoice-tencent.png",
            invoice_no="26117000004567890123",
            amount="1096.50",
            lines=[
                ("电子发票", "big"),
                ("价税合计：¥1096.50", "small"),
                ("发票号码：26117000004567890123", "small"),
            ],
        )
        self._attach(
            items[-1],
            Attachment.KIND_PAYMENT,
            "demo-payment-tencent.png",
            amount="1096.50",
            order_no="4200001234202611210000001111",
            lines=[
                ("微信支付记录", "big"),
                ("金额：¥1096.50", "small"),
                ("交易单号：4200001234202611210000001111", "small"),
            ],
        )

        items.append(
            self._item(
                unreported,
                student,
                "接口调试会员",
                category_comm,
                "95.00",
                "100.00",
                status=Item.STATUS_APPROVED,
            )
        )
        self._attach(
            items[-1],
            Attachment.KIND_INVOICE,
            "demo-invoice-discount.png",
            invoice_no="26117000005678901234",
            amount="100.00",
            lines=[("电子发票", "big"), ("价税合计：¥100.00", "small")],
        )
        self._attach(
            items[-1],
            Attachment.KIND_PAYMENT,
            "demo-payment-discount.png",
            amount="95.00",
            lines=[("支付宝支付记录", "big"), ("金额：¥95.00", "small")],
        )
        self._attach(
            items[-1], Attachment.KIND_DISCOUNT, "", amount="5.00", note="店铺优惠券", invoice=None
        )

        items.append(
            self._item(
                unreported,
                student,
                "临时采购打印纸",
                category_office,
                "500.00",
                "100.00",
                status=Item.STATUS_PENDING,
            )
        )
        self._attach(
            items[-1],
            Attachment.KIND_INVOICE,
            "demo-invoice-paper.png",
            invoice_no="26117000006789012345",
            amount="100.00",
            lines=[("电子发票", "big"), ("价税合计：¥100.00", "small")],
        )
        self._attach(
            items[-1],
            Attachment.KIND_PAYMENT,
            "demo-payment-paper.png",
            amount="500.00",
            lines=[("微信支付记录", "big"), ("金额：¥500.00", "small")],
        )
        self._attach(
            items[-1],
            Attachment.KIND_DEDUCTION,
            "",
            amount="20.00",
            note="超量采购扣款",
            invoice=None,
        )

        split_a = self._item(
            unreported,
            student,
            "拆分组 显示器支架",
            category_device,
            "108.00",
            "108.00",
            status=Item.STATUS_APPROVED,
            split_group="demo-split",
        )
        split_b = self._item(
            unreported,
            student,
            "拆分组 桌面理线槽",
            category_device,
            "90.00",
            "90.00",
            status=Item.STATUS_APPROVED,
            split_group="demo-split",
        )
        self._attach(
            split_a,
            Attachment.KIND_INVOICE,
            "demo-invoice-split-a.png",
            invoice_no="26117000007890123456",
            amount="108.00",
            lines=[("电子发票", "big"), ("价税合计：¥108.00", "small")],
        )
        self._attach(
            split_b,
            Attachment.KIND_INVOICE,
            "demo-invoice-split-b.png",
            invoice_no="26117000008901234567",
            amount="90.00",
            lines=[("电子发票", "big"), ("价税合计：¥90.00", "small")],
        )
        self._attach(
            split_a,
            Attachment.KIND_PAYMENT,
            "demo-payment-split.png",
            amount="198.00",
            order_no="4200001234202611205555666677",
            lines=[
                ("微信支付记录", "big"),
                ("金额：¥198.00", "small"),
                ("交易单号：4200001234202611205555666677", "small"),
            ],
        )
        items.append(split_a)
        items.append(split_b)

        rejected = self._item(
            unreported,
            student2,
            "重复报销的打印耗材",
            category_office,
            "60.00",
            "60.00",
            status=Item.STATUS_REJECTED,
        )
        self._attach(
            rejected,
            Attachment.KIND_INVOICE,
            "demo-invoice-rejected.png",
            invoice_no="26117000009012345678",
            amount="60.00",
            lines=[("电子发票", "big"), ("价税合计：¥60.00", "small")],
        )
        self._attach(
            rejected,
            Attachment.KIND_PAYMENT,
            "demo-payment-rejected.png",
            amount="60.00",
            order_no="4200001234202611210000002222",
            lines=[
                ("支付宝支付记录", "big"),
                ("金额：¥60.00", "small"),
                ("交易单号：4200001234202611210000002222", "small"),
            ],
        )
        items.append(rejected)

        submitted_items = [
            self._item(
                submitted,
                student,
                "实验室交换机",
                category_device,
                "1280.00",
                "1280.00",
                status=Item.STATUS_APPROVED,
            ),
            self._item(
                submitted,
                student2,
                "会议资料印制",
                category_office,
                "320.00",
                "320.00",
                status=Item.STATUS_APPROVED,
            ),
            self._item(
                submitted,
                student,
                "云服务器续费",
                category_comm,
                "899.00",
                "899.00",
                status=Item.STATUS_APPROVED,
            ),
        ]
        for index, item in enumerate(submitted_items, start=1):
            self._attach(
                item,
                Attachment.KIND_INVOICE,
                f"demo-invoice-sub-{index}.png",
                invoice_no=f"26117000010{index:02d}34567890",
                amount=item.invoice_amount,
                lines=[("电子发票", "big"), (f"价税合计：¥{item.invoice_amount}", "small")],
            )
            self._attach(
                item,
                Attachment.KIND_PAYMENT,
                f"demo-payment-sub-{index}.png",
                amount=item.actual_amount,
                lines=[("支付记录", "big"), (f"金额：¥{item.actual_amount}", "small")],
            )

        archived_items = [
            self._item(
                archived,
                student,
                "实验耗材一批",
                category_office,
                "256.00",
                "256.00",
                status=Item.STATUS_APPROVED,
                settlement_status=Item.SETTLEMENT_PAID,
                paid_on=date(2026, 10, 28),
            ),
            self._item(
                archived,
                student2,
                "打印机硒鼓",
                category_office,
                "399.00",
                "399.00",
                status=Item.STATUS_APPROVED,
                settlement_status=Item.SETTLEMENT_PAID,
                paid_on=date(2026, 10, 28),
            ),
        ]
        for index, item in enumerate(archived_items, start=1):
            self._attach(
                item,
                Attachment.KIND_INVOICE,
                f"demo-invoice-arch-{index}.png",
                invoice_no=f"26117000020{index:02d}34567890",
                amount=item.invoice_amount,
                lines=[("电子发票", "big"), (f"价税合计：¥{item.invoice_amount}", "small")],
            )
            self._attach(
                item,
                Attachment.KIND_PAYMENT,
                f"demo-payment-arch-{index}.png",
                amount=item.actual_amount,
                lines=[("支付记录", "big"), (f"金额：¥{item.actual_amount}", "small")],
            )

        config = self._config(
            group,
            second,
            unreported,
            submitted,
            archived,
            items,
            submitted_items,
            archived_items,
            split_a,
        )
        return {"config": config, "items": items + submitted_items + archived_items}

    def _user(self, username, first_name, staff=False):
        user, _ = get_user_model().objects.get_or_create(
            username=username, defaults={"first_name": first_name, "is_staff": staff}
        )
        user.first_name = first_name
        user.is_staff = staff
        user.set_password(DEMO_PASSWORD)
        user.save()
        return user

    def _batch(self, group, name, created_by, created_at, submitted_by=None, archived=False):
        batch, _ = Batch.objects.get_or_create(
            group=group, name=name, defaults={"created_by": created_by}
        )
        batch.created_by = created_by
        if submitted_by:
            batch.submitted_at = created_at
            batch.submitted_by = submitted_by
        if archived:
            batch.archived_at = created_at
        batch.save()
        return batch

    def _item(self, batch, owner, title, category, actual, invoice, **kwargs):
        item, _ = Item.objects.get_or_create(
            batch=batch,
            title=title,
            defaults={
                "owner": owner,
                "uploaded_by": owner,
                "payer_name": owner.first_name,
                "category": category,
                "actual_amount": Decimal(actual),
                "invoice_amount": Decimal(invoice),
                **kwargs,
            },
        )
        for key, value in {
            "owner": owner,
            "uploaded_by": owner,
            "payer_name": owner.first_name,
            "category": category,
            "actual_amount": Decimal(actual),
            "invoice_amount": Decimal(invoice),
            **kwargs,
        }.items():
            setattr(item, key, value)
        item.save()
        return item

    def _attach(self, item, kind, filename, lines=None, **fields):
        if kind in Attachment.ADJUSTMENT_KINDS:
            lookup = {"item": item, "kind": kind, "note": fields.get("note", "")}
            existing = Attachment.objects.filter(**lookup).first()
            if existing:
                for key, value in fields.items():
                    setattr(existing, key, value)
                existing.save()
                return existing
            return Attachment.objects.create(item=item, kind=kind, **fields)
        existing = self._existing(item, kind, filename)
        if existing:
            for key, value in fields.items():
                setattr(existing, key, value)
            existing.save()
            return existing
        attachment = Attachment(item=item, kind=kind, **fields)
        attachment.file.save(filename, ContentFile(_png(lines or [])), save=True)
        return attachment

    @staticmethod
    def _existing(item, kind, filename):
        stem = Path(filename).stem
        for attachment in Attachment.objects.filter(item=item, kind=kind):
            saved = Path(attachment.file.name).stem
            if saved == stem or saved.startswith(stem + "_"):
                return attachment
        return None

    def _config(
        self,
        group,
        second,
        unreported,
        submitted,
        archived,
        items,
        submitted_items,
        archived_items,
        split_a,
    ):
        panel_item = split_a
        review_item = next(item for item in items if item.status == Item.STATUS_PENDING)
        names = ["演示管理员", "林小满", "周可", "陈一"]
        accounts = list(DEMO_USERNAMES)
        return {
            "users": {
                "admin": {
                    "username": "demo_admin",
                    "password": DEMO_PASSWORD,
                    "name": "演示管理员",
                },
                "student": {
                    "username": "demo_student",
                    "password": DEMO_PASSWORD,
                    "name": "林小满",
                },
                "student2": {
                    "username": "demo_student2",
                    "password": DEMO_PASSWORD,
                    "name": "周可",
                },
                "invoice_manager": {
                    "username": "demo_invoice",
                    "password": DEMO_PASSWORD,
                    "name": "陈一",
                },
            },
            "groups": [
                {"id": group.pk, "name": group.name},
                {"id": second.pk, "name": second.name},
            ],
            "batches": {
                "unreported": {"id": unreported.pk, "name": unreported.name},
                "submitted": {"id": submitted.pk, "name": submitted.name},
                "archived": {"id": archived.pk, "name": archived.name},
            },
            "items": {
                "panel": panel_item.pk,
                "review": review_item.pk,
                "settlement": archived_items[0].pk,
            },
            "filters": {"q": "网盘", "category": "通信费", "payer": "林小满"},
            "allowlist": {"names": names, "accounts": accounts},
            "counts": {
                "unreported": len(items),
                "submitted": len(submitted_items),
                "archived": len(archived_items),
                "total": len(items) + len(submitted_items) + len(archived_items),
            },
        }

    def _stamp_times(self, data):
        """把创建与更新时间固定到演示日期，保证截图与文案稳定。"""
        Item.objects.filter(pk__in=[item.pk for item in data["items"]]).update(
            created_at=CREATED_AT, updated_at=CREATED_AT
        )
        batch_filter = {"group__name__in": [DEMO_GROUP_DEFAULT, SECOND_GROUP]}
        Batch.objects.filter(**batch_filter).update(created_at=CREATED_AT)
        Batch.objects.filter(name="20261110演示", **batch_filter).update(created_at=SUBMITTED_AT)
        Batch.objects.filter(name="20261020演示", **batch_filter).update(created_at=ARCHIVED_AT)
