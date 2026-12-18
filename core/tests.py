import base64
import fcntl
import hashlib
import importlib
import uuid
import json
import os
import re
import tempfile
import threading
import time
import urllib.error
import zipfile
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from email.utils import format_datetime
from importlib import import_module
from io import BytesIO, StringIO
from pathlib import Path
from threading import Barrier, Thread
from types import SimpleNamespace
from unittest import mock
from urllib.parse import quote, unquote

from django.apps import apps as django_apps
from django.conf import settings
from django.contrib import admin
from django.contrib.auth.models import Group, Permission, User
from django.contrib.staticfiles import finders
from django.contrib.messages import get_messages
from django.contrib.messages.storage.cookie import CookieStorage
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import IntegrityError, connections, transaction
from django.db.migrations.executor import MigrationExecutor
from django.template.response import TemplateResponse
from django.test import (
    Client,
    RequestFactory,
    SimpleTestCase,
    TestCase,
    TransactionTestCase,
    override_settings,
    skipIfDBFeature,
    skipUnlessDBFeature,
)
from django.utils import timezone
from django.utils.html import escape

from openpyxl import load_workbook

import pypdfium2 as pdfium
from PIL import Image
from pypdf import PdfReader, PdfWriter
from pypdf.generic import RectangleObject
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfgen import canvas as pdf_canvas

from config import settings as config_settings

from . import (
    advice,
    assistant,
    batch_deletion,
    exporting,
    llm,
    pairing,
    release_notes,
    review,
    settlement,
    staging,
    stamping,
    vision,
    views,
)
from .access import MAX_BATCHES_PER_USER, batch_quota_reached
from .attachments import build_attachment
from .audit import ActorMiddleware
from .tests_media_isolation import MediaIsolationMixin
from .models import (
    Attachment,
    AuditLog,
    Batch,
    BatchDeletion,
    BatchLog,
    Category,
    Feedback,
    GroupSettings,
    Item,
    LoginRelease,
)
from .validation import (
    batch_group_issues,
    check_item,
    missing_payment_side,
    normalize_item_title,
    repair_platform_order_no,
)


def _response_bytes(response):
    """导出响应兼容两种形态：FileResponse 流式与无批次时的 HttpResponse。"""
    streaming = getattr(response, "streaming_content", None)
    if streaming is not None:
        return b"".join(streaming)
    return response.content


PNG_1X1 = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)

ALIPAY_ORDER_NO = "20" + "1" * 26  # 28 位，20 开头


def _png_upload(name):
    return SimpleUploadedFile(name, PNG_1X1, content_type="image/png")


def _variant_upload(name):
    """内容与 PNG_1X1 不同的合法扩展名文件，用于区分文件哈希。"""
    return SimpleUploadedFile(name, PNG_1X1 + b"\x00", content_type="image/png")


def _content_disposition(response):
    """文件名走 filename*=utf-8'' 百分号编码（RFC 6266），测试断言前先解码。"""
    value = response["Content-Disposition"]
    marker = "filename*=utf-8''"
    if marker in value:
        return unquote(value.split(marker, 1)[1])
    return value


def _item_data(**overrides):
    data = {
        "title": "硬盘",
        "category": None,  # 由 setUp 填充
        "actual_amount": "100.00",
        "invoice_amount": "100.00",
        "invoices": [_png_upload("invoice.png")],
        "payments": [_png_upload("payment.png")],
    }
    data.update(overrides)
    return data


class MediaRootSettingTests(SimpleTestCase):
    """媒体根目录缺省指向仓库内 media-dev/，DJANGO_MEDIA_ROOT 非空时以其为准。"""

    def _media_root(self, **env):
        values = dict(os.environ)
        values.pop("DJANGO_MEDIA_ROOT", None)
        values.update(env)
        with mock.patch.dict(os.environ, values, clear=True):
            return importlib.reload(config_settings).MEDIA_ROOT

    def tearDown(self):
        importlib.reload(config_settings)

    def test_default_points_to_repo_media_dev(self):
        self.assertEqual(self._media_root(), config_settings.BASE_DIR / "media-dev")

    def test_env_value_wins(self):
        self.assertEqual(
            self._media_root(DJANGO_MEDIA_ROOT="/srv/baoxiao/media"),
            Path("/srv/baoxiao/media"),
        )

    def test_empty_env_falls_back_to_default(self):
        self.assertEqual(
            self._media_root(DJANGO_MEDIA_ROOT=""),
            config_settings.BASE_DIR / "media-dev",
        )

    def test_whitespace_env_falls_back_to_default(self):
        self.assertEqual(
            self._media_root(DJANGO_MEDIA_ROOT="   "),
            config_settings.BASE_DIR / "media-dev",
        )

    def test_env_value_trimmed(self):
        self.assertEqual(
            self._media_root(DJANGO_MEDIA_ROOT=" /srv/baoxiao/media "),
            Path("/srv/baoxiao/media"),
        )


class SubmissionTestCase(MediaIsolationMixin, TestCase):
    """条目提交、附件、校验、导出的公共基建。"""

    def setUp(self):
        # 每个用例独立媒体目录：模块级共享目录在 --parallel 下被多个 worker 继承，
        # 任一用例的清理都会删掉其他 worker 正在使用的文件。独立目录也免去跨用例
        # 残留（残留会让重传同名文件获得随机后缀，破坏快照的确定性断言）。
        # 在基类 setUp 覆盖 MEDIA_ROOT，全部子类无需自建，子类自己的
        # override_settings 装饰器只覆盖列出的设置，绕不过这里（测试文件泄漏进
        # 仓库的根因）。媒体与快照目录的隔离实现见 MediaIsolationMixin（#171 起
        # TransactionTestCase 系并发用例共用同一 mixin）。
        super().setUp()
        self.category, _ = Category.objects.get_or_create(name="信息服务费", defaults={"order": 0})
        self.group, _ = Group.objects.get_or_create(name="甲组")
        self.batch = Batch.objects.create(name="2025 报销批次", group=self.group)
        self.student = User.objects.create_user("zhangsan22", password="pw", first_name="张三")
        self.student_b = User.objects.create_user("lisi23", password="pw", first_name="李四")
        self.staff = User.objects.create_user(
            "admin22", password="pw", first_name="管理员", is_staff=True
        )
        self.group.user_set.add(self.student, self.student_b, self.staff)
        self.factory = RequestFactory()
        # 禁止测试发起真实识别请求：未打桩的 core.vision._post 一律记下并在 tearDown 判失败
        self.vision_posts = []
        guard = mock.patch("core.vision._post", side_effect=self._record_vision_post)
        guard.start()
        self.addCleanup(guard.stop)

    def _record_vision_post(self, payload):
        self.vision_posts.append(payload)
        return None

    def tearDown(self):
        super().tearDown()
        self.assertEqual(
            self.vision_posts,
            [],
            "测试发起了真实识别调用，请 mock core.vision 的识别或配对入口",
        )

    def _create_item(self, user, **overrides):
        self.client.force_login(user)
        overrides.setdefault("category", self.category.pk)
        data = _item_data(**overrides)
        if user.is_staff:
            data["owner"] = user.pk  # staff 表单含付款人字段，需显式提供
            data["status"] = Item.STATUS_PENDING  # staff 表单含状态字段，需显式提供
        response = self.client.post("/items/new/", data)
        self.assertRedirects(response, "/")
        return Item.objects.latest("id")

    def _stage(self, uploads, session_id=None):
        """走 stage 端点建会话（带 session_id 则追加），返回 (session_id, [file_id])。"""
        self.client.force_login(self.student)
        data = {"files": uploads}
        if session_id:
            data["session_id"] = session_id
        response = self.client.post("/items/batch/stage/", data)
        payload = response.json()
        return payload["session_id"], [f["id"] for f in payload["files"]]

    def test_media_root_isolated_from_repo(self):
        """所有子类继承此用例：媒体目录隔离到仓库外的临时目录，测试文件不落进仓库。"""
        media_root = Path(settings.MEDIA_ROOT).resolve()
        self.assertEqual(media_root, Path(self.media_root).resolve())
        self.assertFalse(
            media_root.is_relative_to(Path(config_settings.BASE_DIR).resolve()),
            f"媒体根目录泄漏进仓库：{media_root}",
        )


class AttachmentSubmissionTests(SubmissionTestCase):
    def test_create_multi_attachment_records_amounts(self):
        response = self.client.force_login(self.student)
        data = _item_data(
            category=self.category.pk,
            actual_amount="148.40",
            invoice_amount="148.40",
            invoices=[_png_upload("a.pdf"), _png_upload("b.pdf")],
            payments=[_png_upload("p.pdf")],
        )
        data["new_invoice_0_amount"] = "67.70"
        data["new_invoice_1_amount"] = "80.70"
        data["new_payment_0_amount"] = "148.40"
        data["new_payment_0_order_no"] = ALIPAY_ORDER_NO
        data["new_invoice_0_ocr"] = '{"buyer_name": "示例大学"}'
        response = self.client.post("/items/new/", data)
        self.assertRedirects(response, "/")

        item = Item.objects.latest("id")
        self.assertEqual(item.attachments.count(), 3)
        self.assertEqual(item.attachments.filter(kind=Attachment.KIND_INVOICE).count(), 2)
        first = item.attachments.filter(kind=Attachment.KIND_INVOICE).order_by("id").first()
        self.assertEqual(str(first.amount), "67.70")
        self.assertEqual(first.ocr_data, {"buyer_name": "示例大学"})
        self.assertEqual(
            item.attachments.get(kind=Attachment.KIND_PAYMENT).order_no, ALIPAY_ORDER_NO
        )

    def test_create_support_upload(self):
        """侧边栏"证明材料"上传块：supports 文件 + new_support 前缀字段。"""
        self.client.force_login(self.student)
        data = _item_data(
            category=self.category.pk,
            actual_amount="656.13",
            invoice_amount="656.13",
            invoices=[_png_upload("inv.pdf")],
            payments=[_png_upload("pay.pdf")],
        )
        data["supports"] = [_png_upload("flow.pdf")]
        data["new_invoice_0_amount"] = "656.13"
        data["new_payment_0_amount"] = "1096.50"
        data["new_payment_0_order_no"] = ALIPAY_ORDER_NO
        data["new_support_0_amount"] = "1096.50"
        response = self.client.post("/items/new/", data)
        self.assertRedirects(response, "/")
        item = Item.objects.latest("id")
        support = item.attachments.get(kind=Attachment.KIND_SUPPORT)
        self.assertEqual(str(support.amount), "1096.50")

    def test_create_order_upload(self):
        """侧边栏“平台订单截图”上传块：orders 文件 + new_order 前缀字段。"""
        self.client.force_login(self.student)
        data = _item_data(
            category=self.category.pk,
            actual_amount="100.00",
            invoice_amount="100.00",
            invoices=[_png_upload("inv.png")],
            payments=[_png_upload("pay.png")],
        )
        data["orders"] = [_png_upload("order.png")]
        data["new_invoice_0_amount"] = "100.00"
        data["new_payment_0_amount"] = "100.00"
        data["new_payment_0_order_no"] = ALIPAY_ORDER_NO
        data["new_order_0_amount"] = "120.00"
        data["new_order_0_order_no"] = ALIPAY_ORDER_NO
        data["new_order_0_merchant_no"] = "JD-M1"
        response = self.client.post("/items/new/", data)
        self.assertRedirects(response, "/")
        item = Item.objects.latest("id")
        order = item.attachments.get(kind=Attachment.KIND_ORDER)
        self.assertEqual(str(order.amount), "120.00")
        self.assertEqual(order.order_no, ALIPAY_ORDER_NO)
        self.assertEqual(order.merchant_no, "JD-M1")
        self.assertEqual(str(item.actual_amount), "100.00")

    def test_create_rejects_invoice_without_payment_side(self):
        self.client.force_login(self.student)
        data = _item_data(category=self.category.pk, payments=[])
        data["new_invoice_0_amount"] = "100.00"
        response = self.client.post("/items/new/", data)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "缺少付款凭证")
        self.assertFalse(Item.objects.exists())

    def test_create_accepts_transfer_as_payment_side(self):
        self.client.force_login(self.student)
        data = _item_data(
            category=self.category.pk,
            payments=[],
            transfers=[_png_upload("transfer.png")],
        )
        data["new_invoice_0_amount"] = "100.00"
        data["new_transfer_0_amount"] = "100.00"
        response = self.client.post("/items/new/", data)
        self.assertRedirects(response, "/")
        item = Item.objects.latest("id")
        transfer = item.attachments.get(kind=Attachment.KIND_TRANSFER)
        self.assertEqual(str(transfer.amount), "100.00")
        self.assertEqual(str(item.actual_amount), "100.00")

    def test_create_rejects_transfer_without_amount(self):
        self.client.force_login(self.student)
        data = _item_data(
            category=self.category.pk,
            payments=[],
            transfers=[_png_upload("transfer.png")],
        )
        data["new_invoice_0_amount"] = "100.00"
        response = self.client.post("/items/new/", data)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "对公转账凭证缺少金额")
        self.assertFalse(Item.objects.exists())

    def test_attachment_update_transfer_requires_amount(self):
        item = self._create_item(self.student)
        transfer = Attachment.objects.create(
            item=item,
            kind=Attachment.KIND_TRANSFER,
            file="attachments/t.png",
            amount="100.00",
        )
        self.client.force_login(self.student)
        response = self.client.post(
            f"/items/attachments/{transfer.pk}/edit/",
            {"kind": Attachment.KIND_TRANSFER, "amount": ""},
            headers={"x-requested-with": "fetch"},
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("对公转账凭证缺少金额", response.json()["error"])

    def test_attachment_delete_rejects_last_payment_side(self):
        item = self._create_item(self.student)
        payment = item.attachments.get(kind=Attachment.KIND_PAYMENT)
        self.client.force_login(self.student)
        response = self.client.post(
            f"/items/attachments/{payment.pk}/delete/",
            headers={"x-requested-with": "fetch"},
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("缺少付款凭证", response.json()["error"])
        self.assertTrue(Attachment.objects.filter(pk=payment.pk).exists())

    def test_attachment_update_rejects_changing_last_payment_side(self):
        item = self._create_item(self.student)
        payment = item.attachments.get(kind=Attachment.KIND_PAYMENT)
        self.client.force_login(self.student)
        response = self.client.post(
            f"/items/attachments/{payment.pk}/edit/",
            {"kind": Attachment.KIND_SUPPORT, "amount": "100.00"},
            headers={"x-requested-with": "fetch"},
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("缺少付款凭证", response.json()["error"])
        payment.refresh_from_db()
        self.assertEqual(payment.kind, Attachment.KIND_PAYMENT)

    def test_create_warns_on_amount_mismatch(self):
        self.client.force_login(self.student)
        data = _item_data(
            category=self.category.pk,
            actual_amount="100.00",
            invoices=[_png_upload("a.png")],
            payments=[_png_upload("p.png")],
        )
        data["new_payment_0_amount"] = "90.00"
        data["new_payment_0_order_no"] = ALIPAY_ORDER_NO
        response = self.client.post("/items/new/", data, follow=True)
        self.assertRedirects(response, "/")
        self.assertContains(response, "支付与退款附件合计与填写的实付款不一致，请核对")

    def test_create_matching_amounts_has_no_amount_warning(self):
        self.client.force_login(self.student)
        data = _item_data(
            category=self.category.pk,
            actual_amount="179.00",
            invoice_amount="199.00",
            invoices=[_png_upload("a.png")],
            payments=[_png_upload("p.png")],
            refunds=[_png_upload("r.png")],
        )
        data["new_invoice_0_amount"] = "199.00"
        data["new_payment_0_amount"] = "199.00"
        data["new_payment_0_order_no"] = ALIPAY_ORDER_NO
        data["new_refund_0_amount"] = "20.00"
        response = self.client.post("/items/new/", data, follow=True)
        self.assertRedirects(response, "/")
        self.assertNotContains(response, "支付与退款附件合计与填写的实付款不一致")
        self.assertNotContains(response, "发票附件金额合计与填写的发票金额不一致")

    def test_non_dict_ocr_is_dropped(self):
        self.client.force_login(self.student)
        data = _item_data(category=self.category.pk)
        data["new_invoice_0_amount"] = "100.00"
        data["new_invoice_0_ocr"] = "5"
        response = self.client.post("/items/new/", data, follow=True)
        self.assertRedirects(response, "/")
        invoice = Item.objects.latest("id").attachments.get(kind=Attachment.KIND_INVOICE)
        self.assertIsNone(invoice.ocr_data)

    def test_rejects_disallowed_extension(self):
        self.client.force_login(self.student)
        data = _item_data(
            category=self.category.pk,
            invoices=[SimpleUploadedFile("evil.exe", b"x")],
            payments=[],
        )
        response = self.client.post("/items/new/", data)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "仅支持 jpg / jpeg / png / pdf 文件")
        self.assertFalse(Item.objects.exists())

    def test_create_item_attachment_keeps_summary_only(self):
        item = self._create_item(
            self.student,
            items=[_png_upload("photo.png")],
            new_item_0_items_summary="硬盘实物与包装盒",
            new_item_0_amount="999.00",
            new_item_0_order_no="not-a-number",
        )
        photo = item.attachments.get(kind=Attachment.KIND_ITEM)
        self.assertIsNone(photo.amount)
        self.assertEqual(photo.order_no, "")
        self.assertEqual(photo.ocr_data, {"items_summary": "硬盘实物与包装盒"})

    def test_attachment_update_can_switch_to_item_with_summary(self):
        item = self._create_item(self.student)
        # 保留一份付款凭证附件，切换另一份的类型时才不会被缺付款凭证闸口拒绝
        Attachment.objects.create(
            item=item,
            kind=Attachment.KIND_TRANSFER,
            file="attachments/t.png",
            amount="100.00",
        )
        attachment = item.attachments.get(kind=Attachment.KIND_PAYMENT)
        self.client.force_login(self.student)
        response = self.client.post(
            f"/items/attachments/{attachment.pk}/edit/",
            {
                "kind": Attachment.KIND_ITEM,
                "items_summary": "包装盒与快递单",
                "amount": "88.00",
                "order_no": "bad",
                "merchant_no": "M1",
                "invoice_no": "INV1",
            },
        )
        self.assertRedirects(response, "/")
        attachment.refresh_from_db()
        self.assertEqual(attachment.kind, Attachment.KIND_ITEM)
        self.assertIsNone(attachment.amount)
        self.assertEqual(attachment.order_no, "")
        self.assertEqual(attachment.merchant_no, "")
        self.assertEqual(attachment.invoice_no, "")
        self.assertEqual(attachment.ocr_data, {"items_summary": "包装盒与快递单"})

    def test_item_summary_change_is_logged(self):
        item = self._create_item(
            self.student,
            items=[_png_upload("photo.png")],
            new_item_0_items_summary="旧摘要",
        )
        attachment = item.attachments.get(kind=Attachment.KIND_ITEM)
        self.client.force_login(self.student)
        self.client.post(
            f"/items/attachments/{attachment.pk}/edit/",
            {"kind": Attachment.KIND_ITEM, "items_summary": "新摘要"},
        )
        log = AuditLog.objects.filter(item_pk=item.pk, action="update").latest("id")
        self.assertIn("内容摘要 由 旧摘要 改为 新摘要", log.snapshot["attachments"])

    def test_item_summary_truncated_to_field_limit(self):
        item = self._create_item(
            self.student,
            items=[_png_upload("photo.png")],
            new_item_0_items_summary="摘" * 250,
        )
        photo = item.attachments.get(kind=Attachment.KIND_ITEM)
        self.assertEqual(len(photo.ocr_data["items_summary"]), 200)

    def test_saved_attachment_with_long_ocr_summary_remains_editable(self):
        item = self._create_item(self.student)
        attachment = item.attachments.get(kind=Attachment.KIND_INVOICE)
        attachment.amount = Decimal("100.00")
        attachment.ocr_data = {"items_summary": "长" * 250}
        attachment.save()
        self.client.force_login(self.student)
        response = self.client.post(
            f"/items/attachments/{attachment.pk}/edit/",
            {
                "kind": Attachment.KIND_INVOICE,
                "amount": "77.00",
                "invoice_no": "INV1",
                "items_summary": "长" * 250,
            },
        )
        self.assertRedirects(response, "/")
        attachment.refresh_from_db()
        self.assertEqual(str(attachment.amount), "77.00")

    def test_attachment_delete_by_other_user_forbidden(self):
        item = self._create_item(self.student)
        attachment = item.attachments.first()
        self.client.force_login(self.student_b)
        response = self.client.post(f"/items/attachments/{attachment.pk}/delete/")
        self.assertEqual(response.status_code, 403)
        self.assertTrue(Attachment.objects.filter(pk=attachment.pk).exists())

    def test_attachment_update_edits_amount(self):
        item = self._create_item(self.student)
        attachment = item.attachments.get(kind=Attachment.KIND_PAYMENT)
        self.client.force_login(self.student)
        response = self.client.post(
            f"/items/attachments/{attachment.pk}/edit/",
            {
                "kind": Attachment.KIND_PAYMENT,
                "amount": "55.50",
                "order_no": ALIPAY_ORDER_NO,
                "merchant_no": "",
                "invoice_no": "",
            },
        )
        self.assertRedirects(response, "/")
        attachment.refresh_from_db()
        self.assertEqual(str(attachment.amount), "55.50")

    def test_attachment_update_rejects_negative_amount(self):
        item = self._create_item(self.student)
        attachment = item.attachments.get(kind=Attachment.KIND_PAYMENT)
        self.client.force_login(self.student)
        response = self.client.post(
            f"/items/attachments/{attachment.pk}/edit/",
            {
                "kind": Attachment.KIND_PAYMENT,
                "amount": "-5.00",
                "order_no": ALIPAY_ORDER_NO,
                "merchant_no": "",
                "invoice_no": "",
            },
            headers={"x-requested-with": "fetch"},
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("金额不能为负", response.json()["error"])
        attachment.refresh_from_db()
        self.assertIsNone(attachment.amount)

    def test_create_rejects_negative_attachment_amount(self):
        self.client.force_login(self.student)
        data = _item_data(category=self.category.pk)
        data["new_payment_0_amount"] = "-5.00"
        response = self.client.post("/items/new/", data, headers={"x-requested-with": "fetch"})
        self.assertEqual(response.status_code, 400)
        self.assertIn("金额不能为负", response.json()["error"])
        self.assertEqual(Item.objects.count(), 0)

    def test_attachment_update_edits_order_numbers(self):
        item = self._create_item(self.student, orders=[_png_upload("o.png")])
        order = item.attachments.get(kind=Attachment.KIND_ORDER)
        self.client.force_login(self.student)
        response = self.client.post(
            f"/items/attachments/{order.pk}/edit/",
            {
                "kind": Attachment.KIND_ORDER,
                "amount": "88.00",
                "order_no": "3123456789012",
                "merchant_no": "M-9",
                "invoice_no": "",
            },
        )
        self.assertRedirects(response, "/")
        order.refresh_from_db()
        self.assertEqual(str(order.amount), "88.00")
        self.assertEqual(order.order_no, "3123456789012")
        self.assertEqual(order.merchant_no, "M-9")

    def test_attachment_update_can_change_kind(self):
        item = self._create_item(self.student, orders=[_png_upload("o.png")])
        order = item.attachments.get(kind=Attachment.KIND_ORDER)
        self.client.force_login(self.student)
        response = self.client.post(
            f"/items/attachments/{order.pk}/edit/",
            {
                "kind": Attachment.KIND_SUPPORT,
                "amount": "",
                "order_no": "",
                "merchant_no": "",
                "invoice_no": "",
            },
        )
        self.assertRedirects(response, "/")
        order.refresh_from_db()
        self.assertEqual(order.kind, Attachment.KIND_SUPPORT)

    def test_attachment_delete_by_owner_removes_record(self):
        item = self._create_item(self.student)
        attachment = item.attachments.get(kind=Attachment.KIND_INVOICE)
        self.client.force_login(self.student)
        response = self.client.post(f"/items/attachments/{attachment.pk}/delete/")
        self.assertRedirects(response, "/")
        self.assertFalse(Attachment.objects.filter(pk=attachment.pk).exists())
        self.assertTrue(item.attachments.filter(kind=Attachment.KIND_PAYMENT).exists())

    def test_file_serve_requires_login(self):
        item = self._create_item(self.student)
        attachment = item.attachments.first()
        self.client.logout()
        response = self.client.get(f"/items/attachments/{attachment.pk}/file/")
        self.assertEqual(response.status_code, 302)

    def test_file_serve_missing_file_returns_404(self):
        """磁盘文件缺失时下载返回 404 并记日志，不再 500。"""
        item = self._create_item(self.student)
        attachment = item.attachments.get(kind=Attachment.KIND_INVOICE)
        Path(settings.MEDIA_ROOT, attachment.file.name).unlink()
        self.client.force_login(self.student)
        with self.assertLogs("core.views", level="WARNING") as logs:
            response = self.client.get(f"/items/attachments/{attachment.pk}/file/")
        self.assertEqual(response.status_code, 404)
        output = "\n".join(logs.output)
        self.assertIn(f"attachment={attachment.pk}", output)
        self.assertIn(f"item={item.pk}", output)

    def test_prefill_view_returns_vision_payload(self):
        self.client.force_login(self.student)
        payload = {
            "amount": 19.9,
            "platform": "alipay",
            "order_no": ALIPAY_ORDER_NO,
            "merchant_no": "",
            "_source": "image",
        }
        with mock.patch("core.views.vision_prefill", return_value=payload) as vision:
            response = self.client.post(
                "/items/prefill/", {"file": _png_upload("p.png"), "kind": "payment"}
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), payload)
        self.assertEqual(vision.call_args[0][2], "payment")

    def test_prefill_view_rejects_bad_kind_and_oversize(self):
        self.client.force_login(self.student)
        response = self.client.post(
            "/items/prefill/", {"file": _png_upload("p.png"), "kind": "unknown"}
        )
        self.assertEqual(response.status_code, 400)
        big = SimpleUploadedFile("big.png", b"0" * (10 * 1024 * 1024 + 1), content_type="image/png")
        response = self.client.post("/items/prefill/", {"file": big, "kind": "invoice"})
        self.assertEqual(response.status_code, 400)

    def test_export_excel_header_and_hyperlinks(self):
        item = self._create_item(self.student)
        item.status = Item.STATUS_APPROVED
        item.save()
        self.client.force_login(self.staff)
        response = self.client.get("/export/excel/", {"batch": self.batch.pk})
        sheet = load_workbook(BytesIO(response.content)).active
        self.assertRegex(sheet.title, r"^2025 报销批次_\d{8}-\d{4}$")
        self.assertEqual(
            [cell.value for cell in sheet[1]],
            ["序号", "明细", "类别", "实付款", "付款人", "支付记录", "票据", "调整"],
        )
        self.assertIn(
            f"/items/attachments/{item.first_payment.pk}/file/",
            sheet.cell(row=2, column=6).hyperlink.target,
        )

    def test_export_zip_names_include_kind_labels(self):
        item = self._create_item(self.student)
        item.status = Item.STATUS_APPROVED
        item.save()
        self.client.force_login(self.staff)
        response = self.client.get("/export/zip/", {"batch": self.batch.pk})
        names = zipfile.ZipFile(BytesIO(_response_bytes(response))).namelist()
        self.assertEqual(len(names), 2)
        self.assertTrue(any("_发票_1." in name for name in names))
        self.assertTrue(any("_支付记录_1." in name for name in names))

    def test_export_zip_replaces_path_separator_in_category(self):
        """类别名含半角斜杠时，zip 成员名不能变成嵌套目录。"""
        category = Category.objects.get(name="出版文献费/信息传播/知识产权事务费")
        item = self._create_item(self.student, category=category.pk)
        item.status = Item.STATUS_APPROVED
        item.save()
        self.client.force_login(self.staff)
        response = self.client.get("/export/zip/", {"batch": self.batch.pk})
        names = zipfile.ZipFile(BytesIO(_response_bytes(response))).namelist()
        self.assertEqual(len(names), 2)
        for name in names:
            self.assertNotIn("/", name)
            self.assertTrue(name.startswith("出版文献费_信息传播_知识产权事务费_01_张三_"), name)


class AmountBackfillTests(SubmissionTestCase):
    """侧边栏补传或改动附件后，条目金额按附件合计回填。"""

    def _panel_edit(self, item, **overrides):
        data = {
            "title": item.title,
            "payer_name": item.payer_name,
            "category": item.category_id,
            "actual_amount": str(item.actual_amount),
            "invoice_amount": "" if item.invoice_amount is None else str(item.invoice_amount),
            "version": item.updated_at.isoformat(),
        }
        data.update(overrides)
        self.client.force_login(self.student)
        return self.client.post(f"/items/{item.pk}/edit/", data)

    def _legacy_invoice_only_item(self):
        """直接建只有发票的存量条目，绕过新建时的缺付款凭证闸口。"""
        item = Item.objects.create(
            owner=self.student,
            uploaded_by=self.student,
            payer_name="张三",
            category=self.category,
            batch=self.batch,
            title="硬盘",
            actual_amount=Decimal("0.00"),
            invoice_amount=Decimal("15.00"),
            position=Item.next_position(),
        )
        Attachment.objects.create(
            item=item, kind=Attachment.KIND_INVOICE, file="attachments/i.png", amount="15.00"
        )
        return item

    def test_new_payment_backfills_actual_amount(self):
        item = self._legacy_invoice_only_item()
        response = self._panel_edit(
            item,
            payments=[_png_upload("pay15.png")],
            new_payment_0_amount="15.00",
            new_payment_0_order_no=ALIPAY_ORDER_NO,
        )
        self.assertRedirects(response, "/")
        item.refresh_from_db()
        self.assertEqual(str(item.actual_amount), "15.00")
        self.assertEqual(str(item.invoice_amount), "15.00")

    def test_save_without_attachment_change_keeps_saved_amounts(self):
        item = self._create_item(
            self.student,
            title="旧标题",
            actual_amount="13.00",
            invoice_amount="15.00",
            new_invoice_0_amount="15.00",
            new_payment_0_amount="12.34",
            new_payment_0_order_no=ALIPAY_ORDER_NO,
        )
        response = self._panel_edit(item, title="新标题")
        self.assertRedirects(response, "/")
        item.refresh_from_db()
        self.assertEqual(item.title, "新标题")
        self.assertEqual(str(item.actual_amount), "13.00")
        self.assertEqual(str(item.invoice_amount), "15.00")

    def test_panel_save_rejects_legacy_item_without_payment_side(self):
        item = self._legacy_invoice_only_item()
        response = self._panel_edit(item, title="改标题")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "缺少付款凭证")
        item.refresh_from_db()
        self.assertEqual(item.title, "硬盘")

    def test_manual_actual_amount_survives_new_attachment(self):
        item = self._legacy_invoice_only_item()
        response = self._panel_edit(
            item,
            actual_amount="5.00",
            actual_amount_edited="1",
            payments=[_png_upload("pay15.png")],
            new_payment_0_amount="15.00",
            new_payment_0_order_no=ALIPAY_ORDER_NO,
        )
        self.assertRedirects(response, "/")
        item.refresh_from_db()
        self.assertEqual(str(item.actual_amount), "5.00")

    def test_direct_manual_amount_without_marker_is_preserved(self):
        item = self._legacy_invoice_only_item()
        response = self._panel_edit(
            item,
            actual_amount="5.00",
            payments=[_png_upload("pay15.png")],
            new_payment_0_amount="15.00",
            new_payment_0_order_no=ALIPAY_ORDER_NO,
        )
        self.assertRedirects(response, "/")
        item.refresh_from_db()
        self.assertEqual(str(item.actual_amount), "5.00")

    def test_attachment_update_backfills_actual_amount(self):
        item = self._create_item(
            self.student,
            actual_amount="10.00",
            invoice_amount="10.00",
            new_invoice_0_amount="10.00",
            new_payment_0_amount="10.00",
            new_payment_0_order_no=ALIPAY_ORDER_NO,
        )
        payment = item.attachments.get(kind=Attachment.KIND_PAYMENT)
        self.client.force_login(self.student)
        response = self.client.post(
            f"/items/attachments/{payment.pk}/edit/",
            {
                "kind": Attachment.KIND_PAYMENT,
                "amount": "12.00",
                "order_no": ALIPAY_ORDER_NO,
                "merchant_no": "",
                "invoice_no": "",
            },
        )
        self.assertRedirects(response, "/")
        item.refresh_from_db()
        self.assertEqual(str(item.actual_amount), "12.00")
        self.assertEqual(str(item.invoice_amount), "10.00")

    def test_attachment_delete_backfills_actual_amount(self):
        item = self._create_item(
            self.student,
            actual_amount="15.00",
            invoice_amount="15.00",
            payments=[_png_upload("p1.png"), _png_upload("p2.png")],
            new_invoice_0_amount="15.00",
            new_payment_0_amount="10.00",
            new_payment_0_order_no=ALIPAY_ORDER_NO,
            new_payment_1_amount="5.00",
            new_payment_1_order_no=ALIPAY_ORDER_NO,
        )
        payment = item.attachments.filter(kind=Attachment.KIND_PAYMENT).order_by("id").first()
        self.client.force_login(self.student)
        response = self.client.post(f"/items/attachments/{payment.pk}/delete/")
        self.assertRedirects(response, "/")
        item.refresh_from_db()
        self.assertEqual(str(item.actual_amount), "5.00")
        self.assertEqual(str(item.invoice_amount), "15.00")

    def test_attachment_update_backfills_invoice_amount(self):
        item = self._create_item(
            self.student,
            actual_amount="10.00",
            invoice_amount="10.00",
            new_invoice_0_amount="10.00",
            new_payment_0_amount="10.00",
            new_payment_0_order_no=ALIPAY_ORDER_NO,
        )
        invoice = item.attachments.get(kind=Attachment.KIND_INVOICE)
        self.client.force_login(self.student)
        response = self.client.post(
            f"/items/attachments/{invoice.pk}/edit/",
            {
                "kind": Attachment.KIND_INVOICE,
                "amount": "20.00",
                "invoice_no": "",
            },
        )
        self.assertRedirects(response, "/")
        item.refresh_from_db()
        self.assertEqual(str(item.invoice_amount), "20.00")
        self.assertEqual(str(item.actual_amount), "10.00")

    def test_order_attachment_change_keeps_manual_actual_amount(self):
        item = self._create_item(
            self.student,
            actual_amount="13.00",
            invoice_amount="15.00",
            orders=[_png_upload("o.png")],
            new_invoice_0_amount="15.00",
            new_payment_0_amount="12.34",
            new_payment_0_order_no=ALIPAY_ORDER_NO,
            new_order_0_amount="12.34",
            new_order_0_order_no=ALIPAY_ORDER_NO,
        )
        order = item.attachments.get(kind=Attachment.KIND_ORDER)
        self.client.force_login(self.student)
        response = self.client.post(
            f"/items/attachments/{order.pk}/edit/",
            {
                "kind": Attachment.KIND_ORDER,
                "amount": "99.00",
                "order_no": ALIPAY_ORDER_NO,
                "merchant_no": "",
                "invoice_no": "",
            },
        )
        self.assertRedirects(response, "/")
        item.refresh_from_db()
        self.assertEqual(str(item.actual_amount), "13.00")
        order.refresh_from_db()
        self.assertEqual(str(order.amount), "99.00")

    def test_backfill_is_written_to_audit_log(self):
        item = self._legacy_invoice_only_item()
        self._panel_edit(
            item,
            payments=[_png_upload("pay15.png")],
            new_payment_0_amount="15.00",
            new_payment_0_order_no=ALIPAY_ORDER_NO,
        )
        log = AuditLog.objects.filter(item_pk=item.pk, action="update").latest("id")
        self.assertEqual(log.snapshot["actual_amount"], ["0.00", "15.00"])
        self.assertIn("新增 支付记录 pay15.png 15.00 元", log.snapshot["attachments"])

    def test_delete_last_payment_side_is_rejected(self):
        item = self._create_item(
            self.student,
            actual_amount="10.00",
            invoice_amount="10.00",
            new_invoice_0_amount="10.00",
            new_payment_0_amount="10.00",
            new_payment_0_order_no=ALIPAY_ORDER_NO,
        )
        payment = item.attachments.get(kind=Attachment.KIND_PAYMENT)
        self.client.force_login(self.student)
        response = self.client.post(
            f"/items/attachments/{payment.pk}/delete/",
            headers={"x-requested-with": "fetch"},
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("缺少付款凭证", response.json()["error"])
        item.refresh_from_db()
        self.assertEqual(str(item.actual_amount), "10.00")
        self.assertTrue(Attachment.objects.filter(pk=payment.pk).exists())

    def test_new_payment_without_amount_keeps_saved_actual_amount(self):
        item = self._create_item(
            self.student,
            actual_amount="13.00",
            invoice_amount="15.00",
            new_invoice_0_amount="15.00",
            new_payment_0_amount="12.34",
            new_payment_0_order_no=ALIPAY_ORDER_NO,
        )
        self._panel_edit(item, payments=[_png_upload("new-payment.png")])
        item.refresh_from_db()
        self.assertEqual(str(item.actual_amount), "13.00")

    def test_new_payment_keeps_prior_manual_actual_amount(self):
        item = self._create_item(
            self.student,
            actual_amount="13.00",
            invoice_amount="15.00",
            new_invoice_0_amount="15.00",
            new_payment_0_amount="12.34",
            new_payment_0_order_no=ALIPAY_ORDER_NO,
        )
        self._panel_edit(
            item,
            payments=[_png_upload("second-payment.png")],
            new_payment_0_amount="2.00",
            new_payment_0_order_no=ALIPAY_ORDER_NO,
        )
        item.refresh_from_db()
        self.assertEqual(str(item.actual_amount), "13.00")

    def test_attachment_update_keeps_prior_manual_actual_amount(self):
        item = self._create_item(
            self.student,
            actual_amount="13.00",
            invoice_amount="15.00",
            new_invoice_0_amount="15.00",
            new_payment_0_amount="12.34",
            new_payment_0_order_no=ALIPAY_ORDER_NO,
        )
        payment = item.attachments.get(kind=Attachment.KIND_PAYMENT)
        self.client.force_login(self.student)
        self.client.post(
            f"/items/attachments/{payment.pk}/edit/",
            {
                "kind": Attachment.KIND_PAYMENT,
                "amount": "12.50",
                "order_no": ALIPAY_ORDER_NO,
                "merchant_no": "",
                "invoice_no": "",
            },
        )
        item.refresh_from_db()
        self.assertEqual(str(item.actual_amount), "13.00")

    def test_attachment_delete_keeps_prior_manual_actual_amount(self):
        item = self._create_item(
            self.student,
            actual_amount="13.00",
            invoice_amount="15.00",
            new_invoice_0_amount="15.00",
            new_payment_0_amount="12.34",
            new_payment_0_order_no=ALIPAY_ORDER_NO,
        )
        payment = item.attachments.get(kind=Attachment.KIND_PAYMENT)
        self.client.force_login(self.student)
        self.client.post(f"/items/attachments/{payment.pk}/delete/")
        item.refresh_from_db()
        self.assertEqual(str(item.actual_amount), "13.00")

    def test_attachment_update_keeps_prior_manual_invoice_amount(self):
        item = self._create_item(
            self.student,
            actual_amount="20.00",
            invoice_amount="20.00",
            new_invoice_0_amount="15.00",
            new_payment_0_amount="20.00",
            new_payment_0_order_no=ALIPAY_ORDER_NO,
        )
        invoice = item.attachments.get(kind=Attachment.KIND_INVOICE)
        self.client.force_login(self.student)
        self.client.post(
            f"/items/attachments/{invoice.pk}/edit/",
            {
                "kind": Attachment.KIND_INVOICE,
                "amount": "16.00",
                "invoice_no": "",
            },
        )
        item.refresh_from_db()
        self.assertEqual(str(item.invoice_amount), "20.00")

    def test_refund_backfill_does_not_write_negative_actual_amount(self):
        item = self._create_item(
            self.student,
            actual_amount="0.00",
            invoice_amount="15.00",
            refunds=[_png_upload("refund.png")],
            new_invoice_0_amount="15.00",
            new_payment_0_amount="10.00",
            new_payment_0_order_no=ALIPAY_ORDER_NO,
            new_refund_0_amount="10.00",
        )
        refund = item.attachments.get(kind=Attachment.KIND_REFUND)
        self.client.force_login(self.student)
        self.client.post(
            f"/items/attachments/{refund.pk}/edit/",
            {
                "kind": Attachment.KIND_REFUND,
                "amount": "15.00",
                "order_no": "",
                "merchant_no": "",
                "invoice_no": "",
            },
        )
        item.refresh_from_db()
        self.assertEqual(str(item.actual_amount), "0.00")

    def test_invoice_backfills_when_saved_amount_empty(self):
        item = self._create_item(
            self.student,
            actual_amount="10.00",
            invoice_amount="",
            new_invoice_0_amount="15.00",
            new_payment_0_amount="10.00",
            new_payment_0_order_no=ALIPAY_ORDER_NO,
        )
        invoice = item.attachments.get(kind=Attachment.KIND_INVOICE)
        self.client.force_login(self.student)
        self.client.post(
            f"/items/attachments/{invoice.pk}/edit/",
            {"kind": Attachment.KIND_INVOICE, "amount": "20.00", "invoice_no": ""},
        )
        item.refresh_from_db()
        self.assertEqual(str(item.invoice_amount), "20.00")

    def test_new_support_attachment_keeps_saved_amounts(self):
        item = self._create_item(
            self.student,
            actual_amount="13.00",
            invoice_amount="15.00",
            new_invoice_0_amount="15.00",
            new_payment_0_amount="12.34",
            new_payment_0_order_no=ALIPAY_ORDER_NO,
        )
        self._panel_edit(
            item,
            supports=[_png_upload("flow.png")],
            new_support_0_amount="13.00",
        )
        item.refresh_from_db()
        self.assertEqual(str(item.actual_amount), "13.00")
        self.assertEqual(str(item.invoice_amount), "15.00")


class OrderLineTests(SimpleTestCase):
    """发票首页单号行前缀称谓：platform 优先、单号前缀推断、兜底。空单号跳过。"""

    @staticmethod
    def _payment(order_no, ocr_data=None):
        return SimpleNamespace(order_no=order_no, ocr_data=ocr_data)

    def test_label_prefers_platform_then_prefix_then_fallback(self):
        wechat = "4" + "1" * 27
        self.assertEqual(
            stamping.order_lines([self._payment(ALIPAY_ORDER_NO, {"platform": "wechat"})]),
            [f"交易单号: {ALIPAY_ORDER_NO}"],  # platform 优先于单号前缀
        )
        self.assertEqual(
            stamping.order_lines([self._payment(ALIPAY_ORDER_NO)]), [f"订单号: {ALIPAY_ORDER_NO}"]
        )
        self.assertEqual(stamping.order_lines([self._payment(wechat)]), [f"交易单号: {wechat}"])
        self.assertEqual(
            stamping.order_lines([self._payment("X123", {"platform": "other"})]),
            ["平台单号: X123"],
        )

    def test_label_jd_order_no(self):
        """京东订单编号判不出平台（other）时按前缀称总订单编号。"""
        jd = "34" + "1" * 14
        self.assertEqual(
            stamping.order_lines([self._payment(jd, {"platform": "other"})]),
            [f"总订单编号: {jd}"],
        )

    def test_blank_order_no_skipped(self):
        self.assertEqual(stamping.order_lines([self._payment(""), self._payment(None)]), [])


class ExportStampingTests(SubmissionTestCase):
    """导出 zip 票据标注：全部附件每页盖序号、第一张发票附件首页写单号、图片转 PDF。"""

    @staticmethod
    def _pdf_bytes(pages=1):
        buf = BytesIO()
        c = pdf_canvas.Canvas(buf)
        for _ in range(pages):
            c.showPage()
        c.save()
        return buf.getvalue()

    @staticmethod
    def _png_bytes(width=200, height=200):
        """生成空白 PNG。1x1 图转 PDF 页高不足 1 pt，标注文字会落在页外。"""
        buf = BytesIO()
        Image.new("RGB", (width, height), "white").save(buf, format="PNG")
        return buf.getvalue()

    def _item(self, **kwargs):
        data = {
            "owner": self.student,
            "title": "书",
            "category": self.category,
            "batch": self.batch,
            "actual_amount": "100.00",
            "invoice_amount": "100.00",
            "status": Item.STATUS_APPROVED,
        }
        data.update(kwargs)
        return Item.objects.create(**data)

    def _attach(self, item, kind, name, data, **kwargs):
        return Attachment.objects.create(
            item=item, kind=kind, file=SimpleUploadedFile(name, data), **kwargs
        )

    def _export(self):
        self.client.force_login(self.staff)
        response = self.client.get("/export/zip/", {"batch": self.batch.pk})
        return zipfile.ZipFile(BytesIO(_response_bytes(response)))

    @staticmethod
    def _page_texts(data):
        """每页可见文本。测试基页为空白页，文本只来自标注。"""
        doc = pdfium.PdfDocument(data)
        return [page.get_textpage().get_text_range() for page in doc]

    @staticmethod
    def _text_ops(page):
        """解析页面内容流的文本绘制 [(字体, 字号, x, y)]，按绘制顺序。

        坐标为 ctm 连乘复合后的文本位置（未旋转页面空间，左下角为原点）。
        reportlab 可能把 Tf 写在 Tm 之后，字体要到 Tj 时才确定，因此按 Tj 记录。
        """
        fonts = {key: f.get_object()["/BaseFont"] for key, f in page["/Resources"]["/Font"].items()}
        stream = page.get_contents().get_data().decode("latin-1")
        ops, font, size = [], None, 0.0
        a, b, c, d, e, f = 1.0, 0.0, 0.0, 1.0, 0.0, 0.0
        x = y = 0.0
        for m in re.finditer(
            r"/(\S+) ([\d.]+) Tf"
            r"|([-\d.]+) ([-\d.]+) ([-\d.]+) ([-\d.]+) ([-\d.]+) ([-\d.]+) cm"
            r"|1 0 0 1 ([\d.]+) ([\d.]+) Tm"
            r"|\)\s*Tj|\[[^\]]*\]\s*TJ",
            stream,
        ):
            if m.group(1):
                font, size = fonts["/" + m.group(1)], float(m.group(2))
            elif m.group(3):
                # cm 与既有 ctm 连乘（叠加层内部还有恒等 cm，不能只取最后一条）
                na, nb, nc, nd, ne, nf = (float(m.group(i)) for i in range(3, 9))
                a, b, c, d, e, f = (
                    na * a + nb * c,
                    na * b + nb * d,
                    nc * a + nd * c,
                    nc * b + nd * d,
                    ne * a + nf * c + e,
                    ne * b + nf * d + f,
                )
            elif m.group(9):
                x, y = float(m.group(9)), float(m.group(10))
            else:
                ops.append((font, size, a * x + c * y + e, b * x + d * y + f))
        return ops

    @staticmethod
    def _stamped_char(data, ch):
        """首页指定字符的首个字符框 (left, bottom, right, top)，按内容空间坐标。"""
        tp = pdfium.PdfDocument(data)[0].get_textpage()
        for i in range(tp.count_chars()):
            if tp.get_text_range(i, 1) == ch:
                return tp.get_charbox(i)
        raise AssertionError(f"char {ch!r} not found")

    def test_stamps_every_page_and_order_lines_on_first_invoice(self):
        item = self._item()
        self._attach(item, Attachment.KIND_INVOICE, "inv.pdf", self._pdf_bytes(2))
        self._attach(item, Attachment.KIND_INVOICE, "support.pdf", self._pdf_bytes(1))
        self._attach(
            item,
            Attachment.KIND_PAYMENT,
            "pay.png",
            self._png_bytes(),
            order_no=ALIPAY_ORDER_NO,
            ocr_data={"platform": "alipay"},
        )
        self._attach(item, Attachment.KIND_REFUND, "ref.pdf", self._pdf_bytes(1))
        zf = self._export()
        names = zf.namelist()
        self.assertEqual(len(names), 4)
        invoice, support = (n for n in sorted(names) if "_发票_" in n)
        payment = next(n for n in names if "_支付记录_" in n)
        refund = next(n for n in names if "_退款记录_" in n)
        self.assertTrue(payment.endswith(".pdf"))  # 图片附件导出为 PDF
        texts = self._page_texts(zf.read(invoice))
        self.assertEqual(len(texts), 2)
        self.assertIn("01", texts[0])
        self.assertIn("张三", texts[0])
        self.assertIn(f"订单号: {ALIPAY_ORDER_NO}", texts[0])
        self.assertIn("01", texts[1])
        self.assertIn("张三", texts[1])
        self.assertNotIn("订单号", texts[1])  # 单号行只写在首页
        for other in (support, payment, refund):
            texts = self._page_texts(zf.read(other))
            self.assertEqual(len(texts), 1)
            self.assertIn("01", texts[0])
            self.assertIn("张三", texts[0])
            self.assertNotIn("订单号", texts[0])

    def test_item_photo_named_and_stamped(self):
        item = self._item()
        self._attach(item, Attachment.KIND_INVOICE, "inv.pdf", self._pdf_bytes())
        self._attach(
            item,
            Attachment.KIND_ITEM,
            "photo.png",
            self._png_bytes(),
            ocr_data={"items_summary": "硬盘实物"},
        )
        zf = self._export()
        name = next(n for n in zf.namelist() if "_实物图_1." in n)
        self.assertTrue(name.endswith(".pdf"))
        texts = self._page_texts(zf.read(name))
        self.assertIn("01", texts[0])
        self.assertIn("张三", texts[0])

    def test_support_named_and_stamped(self):
        """证明材料导出：文件名类型段为“证明材料”，只盖序号与付款人姓名。"""
        item = self._item()
        self._attach(item, Attachment.KIND_INVOICE, "inv.pdf", self._pdf_bytes())
        self._attach(
            item,
            Attachment.KIND_SUPPORT,
            "trip.png",
            self._png_bytes(),
            amount="54.00",
            ocr_data={"items_summary": "高德电子行程单"},
        )
        zf = self._export()
        name = next(n for n in zf.namelist() if "_证明材料_1." in n)
        self.assertTrue(name.endswith(".pdf"))
        texts = self._page_texts(zf.read(name))
        self.assertIn("01", texts[0])
        self.assertIn("张三", texts[0])

    def test_order_screenshot_named_and_stamped(self):
        """平台订单截图导出：文件名类型段为“平台订单截图”，只盖序号与付款人姓名。"""
        item = self._item()
        self._attach(item, Attachment.KIND_INVOICE, "inv.pdf", self._pdf_bytes())
        self._attach(
            item,
            Attachment.KIND_ORDER,
            "order.png",
            self._png_bytes(),
            order_no=ALIPAY_ORDER_NO,
            merchant_no="M1",
            amount="88.00",
            ocr_data={"platform": "other"},
        )
        zf = self._export()
        name = next(n for n in zf.namelist() if "_平台订单截图_1." in n)
        self.assertTrue(name.endswith(".pdf"))
        texts = self._page_texts(zf.read(name))
        self.assertIn("01", texts[0])
        self.assertIn("张三", texts[0])
        self.assertNotIn("订单号", texts[0])  # 订单截图不写单号行
        invoice = next(n for n in zf.namelist() if "_发票_1." in n)
        texts = self._page_texts(zf.read(invoice))
        self.assertIn("01", texts[0])
        self.assertIn("张三", texts[0])

    def test_multiple_payments_all_written(self):
        item = self._item()
        self._attach(item, Attachment.KIND_INVOICE, "inv.pdf", self._pdf_bytes())
        wechat = "4" + "1" * 27
        self._attach(
            item, Attachment.KIND_PAYMENT, "p1.png", self._png_bytes(), order_no=ALIPAY_ORDER_NO
        )
        self._attach(item, Attachment.KIND_PAYMENT, "p2.png", self._png_bytes(), order_no=wechat)
        zf = self._export()
        invoice = next(n for n in zf.namelist() if "_发票_1." in n)
        texts = self._page_texts(zf.read(invoice))
        self.assertIn("01", texts[0])
        self.assertIn(f"订单号: {ALIPAY_ORDER_NO}", texts[0])
        self.assertIn(f"交易单号: {wechat}", texts[0])
        self.assertIn("张三", texts[0])

    def test_broken_file_kept_verbatim(self):
        item = self._item()
        self._attach(item, Attachment.KIND_INVOICE, "bad.pdf", b"not a pdf")
        self._attach(
            item, Attachment.KIND_PAYMENT, "p.png", self._png_bytes(), order_no=ALIPAY_ORDER_NO
        )
        zf = self._export()
        invoice = next(n for n in zf.namelist() if "_发票_1." in n)
        self.assertEqual(zf.read(invoice), b"not a pdf")  # 标注失败原样放入
        payment = next(n for n in zf.namelist() if "_支付记录_1." in n)
        texts = self._page_texts(zf.read(payment))
        self.assertIn("01", texts[0])
        self.assertIn("张三", texts[0])

    def test_item_without_invoice_stamps_payment_only(self):
        item = self._item()
        self._attach(
            item, Attachment.KIND_PAYMENT, "p.png", self._png_bytes(), order_no=ALIPAY_ORDER_NO
        )
        zf = self._export()
        payment = next(n for n in zf.namelist() if "_支付记录_1." in n)
        texts = self._page_texts(zf.read(payment))
        self.assertIn("01", texts[0])
        self.assertIn("张三", texts[0])

    def test_transparent_png_exported_as_stamped_pdf(self):
        """带透明通道的 PNG（手机截图常见）转 PDF 成功并照常标注，透明区合成白底。"""
        item = self._item()
        buf = BytesIO()
        Image.new("RGBA", (200, 200), (255, 0, 0, 0)).save(buf, format="PNG")
        self._attach(item, Attachment.KIND_INVOICE, "inv.pdf", self._pdf_bytes())
        self._attach(item, Attachment.KIND_PAYMENT, "p.png", buf.getvalue())
        zf = self._export()
        payment = next(n for n in zf.namelist() if "_支付记录_1." in n)
        texts = self._page_texts(zf.read(payment))
        self.assertIn("01", texts[0])
        self.assertIn("张三", texts[0])

    @staticmethod
    def _embedded_fonts(page):
        """页面字体资源里真正嵌入字体文件的字体名（Type0 走 DescendantFonts 的 FontDescriptor）。"""
        names = []
        for ref in (page["/Resources"].get("/Font") or {}).values():
            font = ref.get_object()
            descriptor = font.get("/FontDescriptor")
            if descriptor is None and font.get("/DescendantFonts"):
                descriptor = font["/DescendantFonts"][0].get_object().get("/FontDescriptor")
            if descriptor is None:
                continue
            descriptor = descriptor.get_object()
            if any(key in descriptor for key in ("/FontFile", "/FontFile2", "/FontFile3")):
                names.append(str(font.get("/BaseFont")))
        return names

    def test_chinese_stamps_visible_when_rendered(self):
        """中文标注用嵌入字体，pypdfium2 渲染时姓名与单号行有可见像素。

        STSong-Light 只写字体名不嵌入字体，渲染器缺 CMap 时中文不显示，
        只剩 Helvetica 画的序号。空白基页上只有标注会留下墨迹。
        """
        data = stamping.stamped_pdf(
            self._pdf_bytes(1), "inv.pdf", "01", [f"交易单号: {ALIPAY_ORDER_NO}"], "张三"
        )
        self.assertIsNotNone(data)
        # 只嵌入用到的字形，单页标注实测约 16 KB；全量嵌入会是几 MB。
        self.assertLess(len(data), 200_000)
        page = PdfReader(BytesIO(data)).pages[0]
        self.assertTrue(self._embedded_fonts(page), "中文标注字体必须嵌入字体文件")
        image = pdfium.PdfDocument(data)[0].render(scale=2).to_pil().convert("L")
        width, height = image.size

        def has_ink(box):
            return min(image.crop(box).getdata()) < 128

        self.assertTrue(has_ink((0, height - 60, 80, height)))  # 序号在左下角
        self.assertTrue(has_ink((0, height - 110, 320, height - 60)))  # 单号行
        self.assertTrue(has_ink((width - 240, height - 80, width, height)))  # 姓名在右下角

    def test_layout_matches_manual_spec(self):
        """布局对齐人工规格：序号 22 pt 距底、单号 8.5 pt 距底 34 pt、姓名 10 pt 右下角。"""
        item = self._item()
        self._attach(item, Attachment.KIND_INVOICE, "inv.pdf", self._pdf_bytes(1))
        self._attach(
            item,
            Attachment.KIND_PAYMENT,
            "p.png",
            self._png_bytes(300, 200),
            order_no=ALIPAY_ORDER_NO,
        )
        zf = self._export()
        invoice = next(n for n in zf.namelist() if "_发票_1." in n)
        data = zf.read(invoice)
        page = PdfReader(BytesIO(data)).pages[0]
        width = float(page.mediabox.width)
        seq_op, name_op, order_op = self._text_ops(page)
        self.assertEqual(seq_op, ("/Helvetica-Bold", 22.0, 12.0, 12.0))
        self.assertIn(stamping.CJK_FONT, name_op[0])
        self.assertEqual(name_op[1], 10.0)
        self.assertAlmostEqual(
            name_op[2],
            width - 12.0 - pdfmetrics.stringWidth("张三", stamping.CJK_FONT, 10.0),
            places=3,
        )
        self.assertEqual(name_op[3], 12.0)
        self.assertIn(stamping.CJK_FONT, order_op[0])
        self.assertEqual(order_op[1:], (8.5, 12.0, 34.0))
        stream = page.get_contents().get_data().decode("latin-1")
        fills = re.findall(r"([-\d.]+ [-\d.]+ [-\d.]+) rg", stream)
        self.assertTrue(fills)
        self.assertTrue(all(f == "0 0 0" for f in fills))  # 标注一律黑色
        text = pdfium.PdfDocument(data)[0].get_textpage().get_text_range()
        for needle in ("01", "张三", f"订单号: {ALIPAY_ORDER_NO}"):
            self.assertIn(needle, text)

    def test_layout_rendered_geometry_matches_spec(self):
        """合并后的渲染几何：序号在视口左下角、姓名基线同高、单号行在序号上方。"""
        item = self._item()
        self._attach(item, Attachment.KIND_INVOICE, "inv.pdf", self._pdf_bytes(1))
        self._attach(
            item,
            Attachment.KIND_PAYMENT,
            "p.png",
            self._png_bytes(300, 200),
            order_no=ALIPAY_ORDER_NO,
        )
        zf = self._export()
        invoice = next(n for n in zf.namelist() if "_发票_1." in n)
        data = zf.read(invoice)
        seq = self._stamped_char(data, "0")
        name = self._stamped_char(data, "张")
        order = self._stamped_char(data, "订")
        self.assertAlmostEqual(seq[0], 12.0, delta=1.0)  # 序号距左 12 pt
        self.assertAlmostEqual(seq[1], 12.0, delta=1.0)  # 距底 12 pt
        self.assertAlmostEqual(name[1], 12.0, delta=1.5)  # 姓名与序号同基线
        self.assertGreater(name[0], seq[2])  # 姓名在序号右侧
        self.assertAlmostEqual(order[1], 12.0 + 22.0, delta=1.5)  # 单号行距底 34 pt

    def test_cropbox_page_stamps_relative_to_visible_area(self):
        """带裁剪框的 PDF：标注相对可见区边角，不受裁剪框偏移影响。"""
        writer = PdfWriter(clone_from=BytesIO(self._pdf_bytes(1)))
        writer.pages[0].cropbox = RectangleObject((20, 30, 575, 811))
        buf = BytesIO()
        writer.write(buf)
        item = self._item()
        self._attach(item, Attachment.KIND_INVOICE, "inv.pdf", buf.getvalue())
        zf = self._export()
        invoice = next(n for n in zf.namelist() if "_发票_1." in n)
        data = zf.read(invoice)
        seq = self._stamped_char(data, "0")
        self.assertAlmostEqual(seq[0], 20.0 + 12.0, delta=1.0)  # 裁剪框左 + 12 pt
        self.assertAlmostEqual(seq[1], 30.0 + 12.0, delta=1.0)  # 裁剪框底 + 12 pt

    def test_rotated_pages_stamps_upright_in_view(self):
        """/Rotate 90/180/270 的 PDF：叠加层按旋转后的视口布局，写回内容空间后贴合可见区。

        视口坐标写回未旋转空间：90 度为 (页宽 - y, x)，180 度为
        (页宽 - x, 页高 - y)，270 度为 (y, 页高 - x)。几何按内容流的
        ctm 复合校验。
        """
        expected_at = {
            90: (lambda x, y, w, h: (w - y, x), "张三"),
            180: (lambda x, y, w, h: (w - x, h - y), "李四"),
            270: (lambda x, y, w, h: (y, h - x), "王五"),
        }
        for rotation, (to_page, payer) in expected_at.items():
            with self.subTest(rotation=rotation):
                writer = PdfWriter(clone_from=BytesIO(self._pdf_bytes(1)))
                writer.pages[0].rotation = rotation
                buf = BytesIO()
                writer.write(buf)
                item = self._item(payer_name=payer)
                self._attach(item, Attachment.KIND_INVOICE, "inv.pdf", buf.getvalue())
                zf = self._export()
                invoice = next(n for n in zf.namelist() if f"_{payer}_发票_1." in n)
                page = PdfReader(BytesIO(zf.read(invoice))).pages[0]
                width, height = float(page.mediabox.width), float(page.mediabox.height)
                seq_op, name_op = self._text_ops(page)[:2]
                self.assertEqual(seq_op[0], "/Helvetica-Bold")
                ex, ey = to_page(12.0, 12.0, width, height)
                self.assertAlmostEqual(seq_op[2], ex, places=3)  # 视口左下角
                self.assertAlmostEqual(seq_op[3], ey, places=3)
                self.assertIn(stamping.CJK_FONT, name_op[0])
                view_width = height if rotation in (90, 270) else width
                name_x = view_width - 12.0 - pdfmetrics.stringWidth(payer, stamping.CJK_FONT, 10.0)
                ex, ey = to_page(name_x, 12.0, width, height)
                self.assertAlmostEqual(name_op[2], ex, places=3)  # 视口右下角
                self.assertAlmostEqual(name_op[3], ey, places=3)

    def test_long_payer_name_truncated_within_page(self):
        """超长姓名截断并加省略号，右边界不越界，也不压到左下角序号。"""
        self.student.first_name = "王" * 80
        self.student.save()
        item = self._item()
        self._attach(item, Attachment.KIND_INVOICE, "inv.pdf", self._pdf_bytes(1))
        zf = self._export()
        invoice = next(n for n in zf.namelist() if "_发票_1." in n)
        data = zf.read(invoice)
        page = PdfReader(BytesIO(data)).pages[0]
        width = float(page.mediabox.width)
        tp = pdfium.PdfDocument(data)[0].get_textpage()
        raw = [(tp.get_text_range(i, 1), tp.get_charbox(i)) for i in range(tp.count_chars())]
        name = next(t for t in tp.get_text_range().split() if "王" in t)
        self.assertTrue(name.startswith("王"))
        self.assertTrue(name.endswith("..."))
        _, _, name_x, _ = self._text_ops(page)[1]
        self.assertLessEqual(
            name_x + pdfmetrics.stringWidth(name, stamping.CJK_FONT, 10.0),
            width - 12.0 + 0.01,
        )
        seq_right = max(b[2] for ch, b in raw if ch in "01")
        name_left = min(b[0] for ch, b in raw if ch == "王")
        self.assertLessEqual(seq_right, name_left)

    def test_image_pdf_page_size_150dpi(self):
        """图片按 150 dpi 换算页尺寸：300x200 px 的 PNG 导出为 144x96 pt 的单页。"""
        item = self._item()
        self._attach(
            item,
            Attachment.KIND_PAYMENT,
            "p.png",
            self._png_bytes(300, 200),
            order_no=ALIPAY_ORDER_NO,
        )
        zf = self._export()
        payment = next(n for n in zf.namelist() if "_支付记录_1." in n)
        page = pdfium.PdfDocument(zf.read(payment))[0]
        self.assertEqual(tuple(round(v, 2) for v in page.get_size()), (144.0, 96.0))


class NormalizeItemTitleTests(SimpleTestCase):
    """明细文案格式标准：去星号品类前缀、统一顿号、超长按整词收拢。"""

    def test_strips_star_category_prefix_per_segment(self):
        self.assertEqual(
            normalize_item_title("*日用杂品*绝缘胶带、*软饮料*宝矿力"), "绝缘胶带、宝矿力"
        )

    def test_unifies_separators_to_dunhao(self):
        self.assertEqual(
            normalize_item_title(" 世界秩序 / 美国史 + 大外交；军语概论 "),
            "世界秩序、美国史、大外交、军语概论",
        )

    def test_long_list_keeps_whole_segments_and_counts_total(self):
        raw = (
            "卫星遥感图像解译/高分辨率对地观测和商业遥感权威专著技术体系自主卫星对地观测/"
            "成像卫星学习型双层任务规划理论/对地观测卫星任务规划与调度技术/"
            "面向卫星任务调度的智能方法与技术/遥感成像卫星在轨实时处理技术"
        )
        title = normalize_item_title(raw)
        self.assertLessEqual(len(title), 40)
        self.assertTrue(title.endswith("等 6 件"))
        self.assertTrue(title.startswith("卫星遥感图像解译"))
        self.assertNotIn("/", title)
        self.assertFalse(title.endswith("、"))

    def test_single_overlong_segment_is_cut_to_limit(self):
        self.assertEqual(len(normalize_item_title("超" * 60)), 40)

    def test_overlong_first_segment_keeps_total_count(self):
        """首段单独就放不下时截断首段，但保留“等 N 件”，不静默丢掉条目。"""
        title = normalize_item_title("超" * 41 + "、胶带")
        self.assertLessEqual(len(title), 40)
        self.assertTrue(title.endswith("等 2 件"))

    def test_empty_input_stays_empty(self):
        self.assertEqual(normalize_item_title(""), "")
        self.assertEqual(normalize_item_title("  / 、 "), "")

    def test_short_title_unchanged(self):
        self.assertEqual(normalize_item_title("绿联USB3.0转千兆网口×2"), "绿联USB3.0转千兆网口×2")

    def test_keeps_slash_inside_specification(self):
        """“50G/月”这类规格里的斜杠不是条目分隔符。"""
        self.assertEqual(
            normalize_item_title("*计算机配套产品*华为随身WiFi5 【多网版】星云白；50G/月*1个月"),
            "华为随身WiFi5 【多网版】星云白、50G/月*1个月",
        )

    def test_transport_route_with_date_stays_one_segment(self):
        """交通明细“出发地到目的地 日期”不能被拆成多段用顿号连接。"""
        self.assertEqual(
            normalize_item_title("校本部到云岭机场 2026-11-16"),
            "校本部到云岭机场 2026-11-16",
        )
        self.assertEqual(
            normalize_item_title("*交通运输服务*云岭机场到北原机场，2026-11-16"),
            "云岭机场到北原机场 2026-11-16",
        )
        self.assertEqual(
            normalize_item_title("云岭南站到北原西站，2026/11/16"),
            "云岭南站到北原西站 2026-11-16",
        )
        self.assertEqual(
            normalize_item_title("云岭南站到北原西站 2026.11.16"),
            "云岭南站到北原西站 2026-11-16",
        )


class RepairPlatformOrderNoTests(SimpleTestCase):
    """识别多读一位零时的平台单号纠正：只有候选唯一才改。"""

    def test_removes_duplicated_zero_from_prefix(self):
        self.assertEqual(
            repair_platform_order_no("45000000404202611209371126968"),
            "4500000404202611209371126968",
        )
        self.assertEqual(
            repair_platform_order_no("45000000244202611105696862413"),
            "4500000244202611105696862413",
        )

    def test_valid_numbers_untouched(self):
        for value in ("", "4" + "5" * 27, "20" + "1" * 30, "3" + "1" * 11, "3" + "1" * 15):
            self.assertEqual(repair_platform_order_no(value), value)

    def test_ambiguous_candidates_leave_value(self):
        """两处零重复删掉都成合法单号时无法判定哪一位是多的，保持原值。"""
        ambiguous = "45000000" + "123" + "20261120" + "1100223344"
        self.assertEqual(len(ambiguous), 29)
        self.assertEqual(repair_platform_order_no(ambiguous), ambiguous)

    def test_number_short_of_platform_format_not_repaired(self):
        self.assertEqual(repair_platform_order_no("45000004042"), "45000004042")


@override_settings(EXPECTED_INVOICE_TITLE="", EXPECTED_INVOICE_TAX_ID="")
class CheckItemTests(SubmissionTestCase):
    def _item(self, **kwargs):
        data = {
            "owner": self.student,
            "title": "书",
            "category": self.category,
            "batch": self.batch,
            "actual_amount": "100.00",
            "invoice_amount": "100.00",
        }
        data.update(kwargs)
        item = Item.objects.create(**data)
        item.refresh_from_db()  # 从库回读，字段值与真实请求路径一致（Decimal）
        return item

    def _payment(self, item, **kwargs):
        data = {
            "item": item,
            "kind": Attachment.KIND_PAYMENT,
            "file": "attachments/p.png",
            "amount": "100.00",
            "order_no": ALIPAY_ORDER_NO,
        }
        data.update(kwargs)
        return Attachment.objects.create(**data)

    def _title_warnings(self, item):
        return [w for w in check_item(item) if "明细" in w]

    def test_overlong_title_warns(self):
        item = self._item(title="书" * 41)
        warnings = self._title_warnings(item)
        self.assertEqual(len(warnings), 1)
        self.assertIn("明细超过 40 字", warnings[0])

    def test_star_category_prefix_title_warns(self):
        item = self._item(title="*日用杂品*绝缘胶带")
        warnings = self._title_warnings(item)
        self.assertEqual(len(warnings), 1)
        self.assertIn("发票品类标记", warnings[0])

    def test_formatted_title_has_no_new_warning(self):
        item = self._item(title="绿联USB3.0转千兆网口×2")
        self._payment(item)
        self.assertEqual(self._title_warnings(item), [])
        self.assertEqual(check_item(item), [])

    def test_missing_payment_side_warns(self):
        item = self._item()
        Attachment.objects.create(
            item=item, kind=Attachment.KIND_INVOICE, file="attachments/i.png", amount="100.00"
        )
        self.assertIn("缺少付款凭证", check_item(item))

    def test_title_warning_hidden_for_frozen_item(self):
        """上报后的条目明细冻结，不再提示改写；财务退回解锁后重新提示。"""
        item = self._item(title="书" * 41)
        self.batch.submitted_at = timezone.now()
        self.batch.save()
        self.assertEqual(self._title_warnings(item), [])
        item.settlement_status = Item.SETTLEMENT_RETURNED
        item.settlement_reason = "金额有误"
        item.save()
        self.assertEqual(len(self._title_warnings(item)), 1)

    def test_missing_platform_order_no_warns(self):
        item = self._item()
        self._payment(item, order_no="")
        self.assertIn(
            "某笔支付的平台单号格式不符（支付宝订单号/微信交易单号/京东订单编号），报销时需抄到发票上",
            check_item(item),
        )

    def test_union_32_digit_order_no_passes(self):
        """银联等银行渠道单号 20 开头可到 32 位。"""
        item = self._item()
        self._payment(item, order_no="20" + "2" * 30)
        self.assertEqual(check_item(item), [])
        self._payment(item, order_no="20" + "1" * 31, amount=None)  # 33 位超出渠道上限
        self.assertIn("平台单号格式不符", check_item(item)[0])

    def test_wechat_28_digit_order_no_passes(self):
        """微信交易单号 4 开头 28 位。"""
        item = self._item()
        self._payment(item, order_no="4" + "5" * 27)
        self.assertEqual(check_item(item), [])
        self._payment(item, order_no="4" + "1" * 26)  # 27 位不足微信单号长度
        self.assertTrue(any("平台单号格式不符" in w for w in check_item(item)))

    def test_jd_order_no_passes(self):
        """京东订单编号 3 开头 12 或 16 位（生产数据实测两种长度）。"""
        item = self._item()
        self._payment(item, order_no="34" + "1" * 14)
        self.assertEqual(check_item(item), [])
        self._payment(item, order_no="34" + "1" * 10, amount=None)
        self.assertEqual(check_item(item), [])
        self._payment(item, order_no="3" + "1" * 13, amount=None)  # 14 位不是已知京东格式
        self.assertTrue(any("平台单号格式不符" in w for w in check_item(item)))

    def test_item_attachments_skip_amount_order_and_buyer_checks(self):
        item = self._item(actual_amount="100.00", invoice_amount="100.00")
        self._payment(item, amount="100.00", order_no=ALIPAY_ORDER_NO)
        Attachment.objects.create(
            item=item,
            kind=Attachment.KIND_ITEM,
            file="attachments/photo.png",
            amount="50.00",
            order_no="bad",
            invoice_no="BAD",
            ocr_data={"buyer_name": "云岭学院", "buyer_id": "WRONG", "items_summary": "硬盘实物"},
        )
        self.assertEqual(check_item(item), [])

    def test_refund_net_amount_is_clean(self):
        item = self._item(actual_amount="179.00", invoice_amount="199.00")
        self._payment(item, amount="199.00")
        Attachment.objects.create(
            item=item, kind=Attachment.KIND_REFUND, file="attachments/r.png", amount="20.00"
        )
        self.assertEqual(check_item(item), [])

    def test_attachment_totals_must_match_item_amounts(self):
        item = self._item(actual_amount="100.00", invoice_amount="100.00")
        self._payment(item, amount="90.00")
        Attachment.objects.create(
            item=item, kind=Attachment.KIND_INVOICE, file="attachments/i.png", amount="80.00"
        )
        warnings = check_item(item)
        self.assertIn("支付与退款附件合计与填写的实付款不一致，请核对", warnings)
        self.assertIn("发票附件金额合计与填写的发票金额不一致，请核对", warnings)

    def test_transfer_counts_as_payment_side(self):
        """对公转账凭证按付款凭证参与实付款核对，不触发缺付款凭证警告。"""
        item = self._item(actual_amount="100.00", invoice_amount="100.00")
        Attachment.objects.create(
            item=item, kind=Attachment.KIND_INVOICE, file="attachments/i.png", amount="100.00"
        )
        Attachment.objects.create(
            item=item, kind=Attachment.KIND_TRANSFER, file="attachments/t.png", amount="80.00"
        )
        warnings = check_item(item)
        self.assertIn("支付与退款附件合计与填写的实付款不一致，请核对", warnings)
        self.assertNotIn("缺少付款凭证", warnings)
        self.assertNotIn("平台单号格式不符", "".join(warnings))

    @override_settings(EXPECTED_INVOICE_TITLE="示例大学", EXPECTED_INVOICE_TAX_ID="12345678")
    def test_invoice_buyer_checked_against_expected(self):
        item = self._item()
        Attachment.objects.create(
            item=item,
            kind=Attachment.KIND_INVOICE,
            file="attachments/i.png",
            amount="100.00",
            ocr_data={"buyer_name": "云岭学院", "buyer_id": "12345678"},
        )
        warnings = check_item(item)
        self.assertIn("发票抬头与要求不符", warnings)
        self.assertNotIn("发票税号与要求不符", warnings)

    @override_settings(EXPECTED_INVOICE_TITLE="示例大学", EXPECTED_INVOICE_TAX_ID="12345678")
    def test_missing_ocr_data_skips_buyer_checks(self):
        item = self._item()
        Attachment.objects.create(
            item=item, kind=Attachment.KIND_INVOICE, file="attachments/i.png", amount="100.00"
        )
        self.assertNotIn("发票抬头与要求不符", check_item(item))
        self.assertNotIn("发票税号与要求不符", check_item(item))


@override_settings(EXPECTED_INVOICE_TITLE="", EXPECTED_INVOICE_TAX_ID="")
class PersonalTransferTests(SubmissionTestCase):
    """私对公转账凭证：第三类付款凭证的金额口径、闸口、命名与导出。"""

    BANK_SERIAL = "3105871234567890123"

    def _item(self, **kwargs):
        data = {
            "owner": self.student,
            "uploaded_by": self.student,
            "payer_name": "张三",
            "batch": self.batch,
            "category": self.category,
            "title": "竞赛报名费",
            "actual_amount": Decimal("800.00"),
            "invoice_amount": Decimal("800.00"),
            "position": Item.next_position(),
        }
        data.update(kwargs)
        return Item.objects.create(**data)

    def _attachment(self, item, kind, amount="800.00", order_no="", invoice_no=""):
        return Attachment.objects.create(
            item=item,
            kind=kind,
            file="attachments/a.png",
            amount=None if amount is None else Decimal(amount),
            order_no=order_no,
            invoice_no=invoice_no,
        )

    def test_personal_transfer_without_platform_number_has_no_warning(self):
        """私对公转账凭证没有平台单号，不触发平台单号格式告警。"""
        item = self._item()
        self._attachment(item, Attachment.KIND_INVOICE, "800.00", invoice_no="INV-800")
        self._attachment(item, Attachment.KIND_PERSONAL_TRANSFER, "800.00")
        self.assertEqual(check_item(item), [])

    def test_payment_with_bank_serial_still_warns(self):
        """支付记录的平台单号格式要求不变：银行流水号仍告警。"""
        item = self._item()
        self._attachment(item, Attachment.KIND_INVOICE, "800.00", invoice_no="INV-800")
        self._attachment(item, Attachment.KIND_PAYMENT, "800.00", order_no=self.BANK_SERIAL)
        self.assertIn("平台单号格式不符", "".join(check_item(item)))

    def test_missing_payment_warning_uses_umbrella_term(self):
        item = self._item()
        self._attachment(item, Attachment.KIND_INVOICE, "800.00", invoice_no="INV-800")
        self.assertIn("缺少付款凭证", check_item(item))

    def test_personal_transfer_amount_counts_toward_actual_amount(self):
        """私对公转账凭证的金额计入付款凭证合计，与对公转账凭证同口径。"""
        item = self._item(actual_amount=Decimal("700.00"))
        self._attachment(item, Attachment.KIND_INVOICE, "800.00", invoice_no="INV-800")
        self._attachment(item, Attachment.KIND_PERSONAL_TRANSFER, "700.00")
        self.assertNotIn("支付与退款附件合计与填写的实付款不一致，请核对", check_item(item))

    def test_split_group_sums_personal_transfer_amount(self):
        """拆分组汇总把私对公转账凭证计入付款凭证合计：组内实付合计相符时不告警，不符时告警。"""
        key = "split-personal-transfer"
        first = self._item(split_group=key, actual_amount=Decimal("400.00"))
        second = self._item(split_group=key, actual_amount=Decimal("300.00"))
        self._attachment(first, Attachment.KIND_INVOICE, "400.00", invoice_no="INV-401")
        self._attachment(second, Attachment.KIND_INVOICE, "400.00", invoice_no="INV-402")
        transfer = self._attachment(first, Attachment.KIND_PERSONAL_TRANSFER, "700.00")
        mismatch = "支付与退款附件合计与填写的实付款不一致，请核对"
        # 组内实付合计 700.00 与转账金额一致。金额未被计入时该侧合计为空，这条告警不参与判断，
        # 所以下方必须同时断言金额改小后告警出现，才证明读数确实来自这张转账凭证
        for item in (first, second):
            self.assertNotIn(mismatch, check_item(item))
        transfer.amount = Decimal("600.00")
        transfer.save(update_fields=["amount"])
        for item in (first, second):
            self.assertIn(mismatch, check_item(item))

    def test_shared_payment_group_sums_personal_transfer_amount(self):
        """合付组按组合计私对公转账凭证的金额，合计相符时不告警，不符时告警。"""
        group = "shared-personal-transfer"
        first = self._item(shared_payment_group=group, actual_amount=Decimal("400.00"))
        second = self._item(shared_payment_group=group, actual_amount=Decimal("400.00"))
        self._attachment(first, Attachment.KIND_INVOICE, "400.00", invoice_no="INV-411")
        self._attachment(second, Attachment.KIND_INVOICE, "400.00", invoice_no="INV-412")
        transfer = self._attachment(first, Attachment.KIND_PERSONAL_TRANSFER, "800.00")
        mismatch = "支付与退款附件合计与填写的实付款不一致，请核对"
        for item in (first, second):
            self.assertNotIn(mismatch, check_item(item))
        transfer.amount = Decimal("700.00")
        transfer.save(update_fields=["amount"])
        for item in (first, second):
            self.assertIn(mismatch, check_item(item))

    def test_review_gate_accepts_personal_transfer(self):
        item = self._item()
        self._attachment(item, Attachment.KIND_INVOICE, "800.00", invoice_no="INV-800")
        self.client.force_login(self.staff)
        response = self.client.post(
            f"/items/{item.pk}/review/", {"status": "approved", "comment": "通过"}
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("缺少付款凭证", response.json()["error"])
        self._attachment(item, Attachment.KIND_PERSONAL_TRANSFER, "800.00")
        response = self.client.post(
            f"/items/{item.pk}/review/", {"status": "approved", "comment": "通过"}
        )
        self.assertEqual(response.status_code, 200)
        item.refresh_from_db()
        self.assertEqual(item.status, Item.STATUS_APPROVED)

    def test_report_gate_accepts_personal_transfer(self):
        item = self._item(status=Item.STATUS_APPROVED)
        self._attachment(item, Attachment.KIND_INVOICE, "800.00", invoice_no="INV-800")
        self._attachment(item, Attachment.KIND_PERSONAL_TRANSFER, "800.00")
        self.client.force_login(self.staff)
        self.client.post(f"/batches/{self.batch.pk}/report/")
        self.batch.refresh_from_db()
        self.assertIsNotNone(self.batch.submitted_at)

    def test_panel_creates_personal_transfer_and_drops_numbers(self):
        self.client.force_login(self.student)
        data = _item_data(
            category=self.category.pk,
            actual_amount="800.00",
            invoice_amount="800.00",
            payments=[],
            personal_transfers=[_png_upload("personal-transfer.png")],
        )
        data["new_invoice_0_amount"] = "800.00"
        data["new_personal_transfer_0_amount"] = "800.00"
        data["new_personal_transfer_0_order_no"] = self.BANK_SERIAL
        data["new_personal_transfer_0_invoice_no"] = "INV-X"
        response = self.client.post("/items/new/", data)
        self.assertRedirects(response, "/")
        item = Item.objects.latest("id")
        attachment = item.attachments.get(kind=Attachment.KIND_PERSONAL_TRANSFER)
        self.assertEqual(str(attachment.amount), "800.00")
        self.assertEqual(attachment.order_no, "")
        self.assertEqual(attachment.merchant_no, "")
        self.assertEqual(attachment.invoice_no, "")
        self.assertEqual(str(item.actual_amount), "800.00")

    def test_panel_rejects_personal_transfer_without_amount(self):
        self.client.force_login(self.student)
        data = _item_data(
            category=self.category.pk,
            payments=[],
            personal_transfers=[_png_upload("personal-transfer.png")],
        )
        data["new_invoice_0_amount"] = "800.00"
        response = self.client.post("/items/new/", data)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "私对公转账凭证缺少金额")
        self.assertFalse(Item.objects.exists())

    def test_batch_group_check_accepts_personal_transfer(self):
        self.client.force_login(self.student)
        response = self.client.post(
            "/items/batch/check/",
            json.dumps(
                {
                    "groups": [
                        {
                            "title": "竞赛报名费",
                            "category": self.category.pk,
                            "payer_name": "张三",
                            "actual_amount": "800.00",
                            "invoice_amount": "800.00",
                            "files": [
                                {"kind": "invoice", "amount": "800.00"},
                                {"kind": "personal_transfer", "amount": "800.00"},
                            ],
                        }
                    ]
                }
            ),
            content_type="application/json",
        )
        result = response.json()["groups"][0]
        self.assertEqual(result["issues"], [])
        self.assertEqual(result["state"], "ok")

    def test_batch_group_check_flags_personal_transfer_missing_amount(self):
        self.client.force_login(self.student)
        response = self.client.post(
            "/items/batch/check/",
            json.dumps(
                {
                    "groups": [
                        {
                            "title": "私对公转账缺金额",
                            "category": self.category.pk,
                            "payer_name": "张三",
                            "actual_amount": "10.00",
                            "invoice_amount": "10.00",
                            "files": [
                                {"kind": "invoice", "amount": "10.00"},
                                {"kind": "personal_transfer"},
                            ],
                        }
                    ]
                }
            ),
            content_type="application/json",
        )
        result = response.json()["groups"][0]
        self.assertIn("私对公转账凭证缺少金额", "".join(result["issues"]))

    def test_batch_submit_creates_item_with_personal_transfer(self):
        session_id, file_ids = self._stage(
            [_png_upload("invoice.png"), _png_upload("personal-transfer.png")]
        )
        self.client.force_login(self.student)
        response = self.client.post(
            "/items/batch/submit/",
            json.dumps(
                {
                    "session_id": session_id,
                    "batch": self.batch.pk,
                    "groups": [
                        {
                            "title": "竞赛报名费",
                            "category": self.category.pk,
                            "payer_name": "张三",
                            "actual_amount": "800.00",
                            "invoice_amount": "800.00",
                            "files": [
                                {"file_id": file_ids[0], "kind": "invoice", "amount": "800.00"},
                                {
                                    "file_id": file_ids[1],
                                    "kind": "personal_transfer",
                                    "amount": "800.00",
                                    "order_no": self.BANK_SERIAL,
                                },
                            ],
                        }
                    ],
                }
            ),
            content_type="application/json",
        )
        self.assertRedirects(response, "/")
        item = Item.objects.get()
        attachment = item.attachments.get(kind=Attachment.KIND_PERSONAL_TRANSFER)
        self.assertEqual(str(attachment.amount), "800.00")
        self.assertEqual(attachment.order_no, "")
        self.assertEqual(str(item.actual_amount), "800.00")

    def test_export_zip_labels_personal_transfer(self):
        item = self._item(status=Item.STATUS_APPROVED)
        invoice = self._attachment(item, Attachment.KIND_INVOICE, "800.00", invoice_no="INV-800")
        invoice.file.save("invoice.png", ContentFile(PNG_1X1), save=True)
        transfer = self._attachment(item, Attachment.KIND_PERSONAL_TRANSFER, "800.00")
        transfer.file.save("personal-transfer.png", ContentFile(PNG_1X1), save=True)
        self.client.force_login(self.staff)
        response = self.client.get("/export/zip/", {"batch": self.batch.pk})
        names = zipfile.ZipFile(BytesIO(_response_bytes(response))).namelist()
        self.assertTrue(any("_私对公转账凭证_1." in name for name in names), names)
        self.assertFalse(any("_对公转账凭证_" in name for name in names), names)

    def test_panel_shows_personal_transfer_section(self):
        item = self._create_item(self.student)
        self.client.force_login(self.student)
        response = self.client.get(f"/items/{item.pk}/panel/")
        self.assertContains(response, 'id="panel-upload-personal_transfer"')
        self.assertContains(response, "私对公转账凭证（可多张）")


@override_settings(EXPECTED_INVOICE_TITLE="", EXPECTED_INVOICE_TAX_ID="")
class CrossItemDuplicateTests(SubmissionTestCase):
    """跨条目单号判重：口径、范围、审核与上报闸口、保存警告。"""

    def _item(self, *, batch=None, owner=None, payer="张三", status=Item.STATUS_PENDING):
        return Item.objects.create(
            owner=owner or self.student,
            uploaded_by=owner or self.student,
            payer_name=payer,
            batch=batch or self.batch,
            category=self.category,
            title="硬盘",
            actual_amount=Decimal("10"),
            position=Item.next_position(),
            status=status,
        )

    def _attachment(
        self, item, kind=Attachment.KIND_PAYMENT, order_no="", merchant_no="", invoice_no=""
    ):
        return Attachment.objects.create(
            item=item,
            kind=kind,
            order_no=order_no,
            merchant_no=merchant_no,
            invoice_no=invoice_no,
        )

    def _ensure_payment_side(self, item):
        if not item.attachments.filter(kind__in=Attachment.PAYMENT_SIDE_KINDS).exists():
            self._attachment(item, kind=Attachment.KIND_PAYMENT)
        return item

    def _approve(self, item):
        # 判重用例只关心单号，补一份无单号的付款凭证附件，避免被缺付款凭证闸口先拦下
        self._ensure_payment_side(item)
        self.client.force_login(self.staff)
        return self.client.post(
            f"/items/{item.pk}/review/", {"status": "approved", "comment": "通过"}
        )

    def _duplicate_warnings(self, item):
        return [w for w in check_item(item) if "重复" in w]

    def test_approving_duplicate_order_no_rejected_with_evidence(self):
        first = self._item(status=Item.STATUS_APPROVED)
        self._attachment(first, order_no=ALIPAY_ORDER_NO)
        second = self._item(payer="李四")
        self._attachment(second, order_no=ALIPAY_ORDER_NO)
        response = self._approve(second)
        self.assertEqual(response.status_code, 400)
        self.assertIn(
            f"条目 #{first.pk}（组 甲组、批次 2025 报销批次、张三、已通过）"
            f"的支付记录平台单号 {ALIPAY_ORDER_NO}",
            response.json()["error"],
        )
        second.refresh_from_db()
        self.assertEqual(second.status, Item.STATUS_PENDING)

    def test_inline_status_change_to_approved_blocked(self):
        first = self._item(status=Item.STATUS_APPROVED)
        self._attachment(first, order_no=ALIPAY_ORDER_NO)
        second = self._item()
        self._attachment(second, order_no=ALIPAY_ORDER_NO)
        self.client.force_login(self.staff)
        response = self.client.post(
            f"/items/{second.pk}/field/",
            json.dumps({"field": "status", "value": "approved", "comment": "通过"}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn(f"条目 #{first.pk}", response.json()["error"])
        second.refresh_from_db()
        self.assertEqual(second.status, Item.STATUS_PENDING)

    def test_staff_create_approved_duplicate_blocked(self):
        """侧边栏新建直接置为已通过也过单号判重，未落库附件一并计入（#169）。"""
        first = self._item(status=Item.STATUS_APPROVED)
        self._attachment(first, order_no=ALIPAY_ORDER_NO)
        self.client.force_login(self.staff)
        data = _item_data(
            category=self.category.pk,
            owner=self.staff.pk,
            status=Item.STATUS_APPROVED,
            review_comment="直接通过",
        )
        data["new_payment_0_order_no"] = ALIPAY_ORDER_NO
        response = self.client.post("/items/new/", data)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "无法通过审核")
        self.assertIn(f"条目 #{first.pk}", response.content.decode())
        self.assertEqual(Item.objects.count(), 1)

    def test_same_item_payment_and_order_same_number_allowed(self):
        item = self._item()
        self._attachment(item, kind=Attachment.KIND_PAYMENT, order_no=ALIPAY_ORDER_NO)
        self._attachment(item, kind=Attachment.KIND_ORDER, order_no=ALIPAY_ORDER_NO)
        response = self._approve(item)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self._duplicate_warnings(item), [])

    def test_payment_and_order_across_items_not_flagged(self):
        first = self._item(status=Item.STATUS_APPROVED)
        self._attachment(first, order_no=ALIPAY_ORDER_NO)
        second = self._item(payer="李四")
        self._attachment(second, kind=Attachment.KIND_ORDER, order_no=ALIPAY_ORDER_NO)
        response = self._approve(second)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self._duplicate_warnings(second), [])

    def test_order_attachments_same_number_flagged(self):
        first = self._item(status=Item.STATUS_APPROVED)
        self._attachment(first, kind=Attachment.KIND_ORDER, order_no=ALIPAY_ORDER_NO)
        second = self._item()
        self._attachment(second, kind=Attachment.KIND_ORDER, order_no=ALIPAY_ORDER_NO)
        response = self._approve(second)
        self.assertEqual(response.status_code, 400)
        self.assertIn("平台订单截图平台单号", response.json()["error"])

    def test_merchant_no_duplicates_flagged(self):
        first = self._item(status=Item.STATUS_APPROVED, payer="张三")
        self._attachment(first, order_no="20" + "3" * 26, merchant_no="M-1001")
        second = self._item(payer="李四")
        self._attachment(second, order_no="20" + "4" * 26, merchant_no="M-1001")
        response = self._approve(second)
        self.assertEqual(response.status_code, 400)
        self.assertIn(f"条目 #{first.pk}", response.json()["error"])
        self.assertIn("商户单号 M-1001", response.json()["error"])

    def test_dropped_other_item_not_flagged(self):
        first = self._item(status=Item.STATUS_APPROVED)
        self._attachment(first, order_no=ALIPAY_ORDER_NO)
        Item.objects.filter(pk=first.pk).update(settlement_status=Item.SETTLEMENT_DROPPED)
        second = self._item()
        self._attachment(second, order_no=ALIPAY_ORDER_NO)
        response = self._approve(second)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self._duplicate_warnings(second), [])

    def test_other_group_same_number_flagged(self):
        other_group = Group.objects.create(name="乙组")
        other_batch = Batch.objects.create(name="乙组批次", group=other_group)
        first = self._item(batch=other_batch, status=Item.STATUS_APPROVED)
        self._attachment(first, order_no=ALIPAY_ORDER_NO)
        second = self._item()
        self._attachment(second, order_no=ALIPAY_ORDER_NO)
        response = self._approve(second)
        self.assertEqual(response.status_code, 400)
        error = response.json()["error"]
        self.assertIn(f"条目 #{first.pk}", error)
        self.assertIn("组 乙组", error)
        self.assertIn("乙组批次", error)
        self.assertIn("张三", error)
        second.refresh_from_db()
        self.assertEqual(second.status, Item.STATUS_PENDING)

    def test_approving_invoice_duplicate_rejected_with_evidence(self):
        first = self._item(status=Item.STATUS_APPROVED)
        self._attachment(first, kind=Attachment.KIND_INVOICE, invoice_no="12345678")
        second = self._item(payer="李四")
        self._attachment(second, kind=Attachment.KIND_INVOICE, invoice_no=" 12345678 ")
        response = self._approve(second)
        self.assertEqual(response.status_code, 400)
        error = response.json()["error"]
        self.assertIn(f"条目 #{first.pk}", error)
        self.assertIn("组 甲组", error)
        self.assertIn("批次 2025 报销批次", error)
        self.assertIn("张三", error)
        self.assertIn("发票号码 12345678", error)
        second.refresh_from_db()
        self.assertEqual(second.status, Item.STATUS_PENDING)

    def test_invoice_duplicate_across_groups_rejected(self):
        other_group = Group.objects.create(name="乙组")
        other_batch = Batch.objects.create(name="乙组批次", group=other_group)
        first = self._item(batch=other_batch, payer="王五", status=Item.STATUS_APPROVED)
        self._attachment(first, kind=Attachment.KIND_INVOICE, invoice_no="87654321")
        second = self._item()
        self._attachment(second, kind=Attachment.KIND_INVOICE, invoice_no="87654321")
        response = self._approve(second)
        self.assertEqual(response.status_code, 400)
        error = response.json()["error"]
        self.assertIn("组 乙组", error)
        self.assertIn("王五", error)

    def test_same_item_two_invoices_same_number_not_flagged(self):
        item = self._item()
        self._attachment(item, kind=Attachment.KIND_INVOICE, invoice_no="10000001")
        self._attachment(item, kind=Attachment.KIND_INVOICE, invoice_no="10000001")
        self.assertEqual(self._duplicate_warnings(item), [])
        response = self._approve(item)
        self.assertEqual(response.status_code, 200)

    def test_candidate_invoice_no_with_spaces_still_flagged(self):
        """候选侧存量号码带首尾空白时仍要命中，数据库预筛不能按原值精确匹配。"""
        first = self._item(status=Item.STATUS_APPROVED)
        self._attachment(first, kind=Attachment.KIND_INVOICE, invoice_no=" 77778888 ")
        second = self._item(payer="李四")
        self._attachment(second, kind=Attachment.KIND_INVOICE, invoice_no="77778888")
        response = self._approve(second)
        self.assertEqual(response.status_code, 400)
        self.assertIn(f"条目 #{first.pk}", response.json()["error"])
        self.assertEqual(len(self._duplicate_warnings(second)), 1)

    def test_blank_invoice_no_not_compared(self):
        first = self._item(status=Item.STATUS_APPROVED)
        self._attachment(first, kind=Attachment.KIND_INVOICE)
        second = self._item(payer="李四")
        self._attachment(second, kind=Attachment.KIND_INVOICE, invoice_no="  ")
        response = self._approve(second)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self._duplicate_warnings(second), [])

    def test_archived_batch_invoice_duplicate_flagged(self):
        archived = Batch.objects.create(name="已归档批次", group=self.group)
        Batch.objects.filter(pk=archived.pk).update(
            submitted_at=timezone.now(), archived_at=timezone.now()
        )
        first = self._item(batch=archived, status=Item.STATUS_APPROVED)
        self._attachment(first, kind=Attachment.KIND_INVOICE, invoice_no="11223344")
        second = self._item()
        self._attachment(second, kind=Attachment.KIND_INVOICE, invoice_no="11223344")
        response = self._approve(second)
        self.assertEqual(response.status_code, 400)
        self.assertIn(f"条目 #{first.pk}", response.json()["error"])

    def test_returned_other_item_invoice_duplicate_ignored(self):
        first = self._item(status=Item.STATUS_APPROVED)
        self._attachment(first, kind=Attachment.KIND_INVOICE, invoice_no="55667788")
        Item.objects.filter(pk=first.pk).update(settlement_status=Item.SETTLEMENT_RETURNED)
        second = self._item(payer="李四")
        self._attachment(second, kind=Attachment.KIND_INVOICE, invoice_no="55667788")
        response = self._approve(second)
        self.assertEqual(response.status_code, 200)

    def test_check_item_warns_on_invoice_duplicate_without_blocking_save(self):
        first = self._item(status=Item.STATUS_APPROVED)
        self._attachment(first, kind=Attachment.KIND_INVOICE, invoice_no="99887766")
        second = self._item(payer="李四")
        self._attachment(second, kind=Attachment.KIND_INVOICE, invoice_no="99887766")
        warnings = self._duplicate_warnings(second)
        self.assertEqual(len(warnings), 1)
        self.assertIn("系统内其他条目", warnings[0])
        self.assertIn("发票号码 99887766", warnings[0])
        self.client.force_login(self.staff)
        self.client.post(
            f"/items/{second.pk}/field/",
            data=json.dumps({"field": "title", "value": "机械硬盘"}),
            content_type="application/json",
        )
        second.refresh_from_db()
        self.assertEqual(second.title, "机械硬盘")

    def test_report_blocked_when_invoice_no_missing(self):
        item = self._item(status=Item.STATUS_APPROVED, payer="李四")
        Attachment.objects.create(
            item=item, kind=Attachment.KIND_INVOICE, file="attachments/missing-number.pdf"
        )
        self.client.force_login(self.staff)
        response = self.client.post(f"/batches/{self.batch.pk}/report/", follow=True)
        self.assertContains(response, "缺少发票号码")
        self.assertContains(response, f"条目 #{item.pk}（李四）")
        self.assertContains(response, "missing-number.pdf")
        self.batch.refresh_from_db()
        self.assertIsNone(self.batch.submitted_at)

    def test_report_blocked_when_payment_side_missing(self):
        item = self._item(status=Item.STATUS_APPROVED, payer="李四")
        self._attachment(item, kind=Attachment.KIND_INVOICE, invoice_no="INV-REPORT")
        self.client.force_login(self.staff)
        response = self.client.post(f"/batches/{self.batch.pk}/report/", follow=True)
        self.assertContains(response, "缺少付款凭证")
        self.assertContains(response, f"条目 #{item.pk}（李四）")
        self.batch.refresh_from_db()
        self.assertIsNone(self.batch.submitted_at)

    def test_report_treats_whitespace_invoice_no_as_missing(self):
        item = self._item(status=Item.STATUS_APPROVED)
        self._attachment(item, kind=Attachment.KIND_INVOICE, invoice_no="   ")
        self.client.force_login(self.staff)
        response = self.client.post(f"/batches/{self.batch.pk}/report/", follow=True)
        self.assertContains(response, "缺少发票号码")
        self.batch.refresh_from_db()
        self.assertIsNone(self.batch.submitted_at)

    def test_report_ignores_missing_numbers_on_excluded_items(self):
        clean = self._item(status=Item.STATUS_APPROVED)
        self._attachment(clean, kind=Attachment.KIND_INVOICE, invoice_no="22334455")
        self._ensure_payment_side(clean)
        for payer, state in (
            ("退回", Item.SETTLEMENT_RETURNED),
            ("不再报", Item.SETTLEMENT_DROPPED),
        ):
            excluded = self._item(payer=payer, status=Item.STATUS_APPROVED)
            self._attachment(excluded, kind=Attachment.KIND_INVOICE)
            Item.objects.filter(pk=excluded.pk).update(settlement_status=state)
        rejected = self._item(payer="审核退回", status=Item.STATUS_REJECTED)
        self._attachment(rejected, kind=Attachment.KIND_INVOICE)
        self.client.force_login(self.staff)
        response = self.client.post(f"/batches/{self.batch.pk}/report/", follow=True)
        self.assertContains(response, "已上报批次")
        self.batch.refresh_from_db()
        self.assertIsNotNone(self.batch.submitted_at)

    def test_report_succeeds_after_invoice_no_filled(self):
        item = self._item(status=Item.STATUS_APPROVED)
        attachment = self._attachment(item, kind=Attachment.KIND_INVOICE)
        self._ensure_payment_side(item)
        self.client.force_login(self.staff)
        self.client.post(f"/batches/{self.batch.pk}/report/")
        self.batch.refresh_from_db()
        self.assertIsNone(self.batch.submitted_at)
        Attachment.objects.filter(pk=attachment.pk).update(invoice_no="44332211")
        response = self.client.post(f"/batches/{self.batch.pk}/report/", follow=True)
        self.assertContains(response, "已上报批次")
        self.batch.refresh_from_db()
        self.assertIsNotNone(self.batch.submitted_at)

    def test_report_invoice_duplicate_blocked(self):
        first = self._item(status=Item.STATUS_APPROVED)
        self._attachment(first, kind=Attachment.KIND_INVOICE, invoice_no="13572468")
        self._ensure_payment_side(first)
        second = self._item(payer="李四", status=Item.STATUS_APPROVED)
        self._attachment(second, kind=Attachment.KIND_INVOICE, invoice_no="13572468")
        self._ensure_payment_side(second)
        self.client.force_login(self.staff)
        response = self.client.post(f"/batches/{self.batch.pk}/report/", follow=True)
        self.assertContains(response, "无法上报")
        self.assertContains(response, "发票号码 13572468")
        self.batch.refresh_from_db()
        self.assertIsNone(self.batch.submitted_at)

    def test_report_blocks_cross_group_payment_duplicate(self):
        other_group = Group.objects.create(name="乙组")
        other_batch = Batch.objects.create(name="乙组批次", group=other_group)
        first = self._item(batch=other_batch, payer="王五", status=Item.STATUS_APPROVED)
        self._attachment(first, order_no=ALIPAY_ORDER_NO)
        second = self._item(status=Item.STATUS_APPROVED)
        self._attachment(second, order_no=ALIPAY_ORDER_NO)
        self.client.force_login(self.staff)
        response = self.client.post(f"/batches/{self.batch.pk}/report/", follow=True)
        self.assertContains(response, "无法上报")
        self.assertContains(response, "组 乙组")
        self.assertContains(response, "王五")
        self.batch.refresh_from_db()
        self.assertIsNone(self.batch.submitted_at)

    def test_report_allows_dropped_invoice_duplicate_item(self):
        first = self._item(status=Item.STATUS_APPROVED)
        self._attachment(first, kind=Attachment.KIND_INVOICE, invoice_no="31415926")
        self._ensure_payment_side(first)
        second = self._item(payer="李四", status=Item.STATUS_APPROVED)
        self._attachment(second, kind=Attachment.KIND_INVOICE, invoice_no="31415926")
        Item.objects.filter(pk=second.pk).update(settlement_status=Item.SETTLEMENT_DROPPED)
        self.client.force_login(self.staff)
        response = self.client.post(f"/batches/{self.batch.pk}/report/", follow=True)
        self.assertContains(response, "已上报批次")
        self.batch.refresh_from_db()
        self.assertIsNotNone(self.batch.submitted_at)

    def test_approval_hides_cross_group_details_from_creator(self):
        group = Group.objects.create(name="自助审批组")
        GroupSettings.objects.create(group=group, self_service=True)
        member = User.objects.create_user("member138b", password="pw", first_name="成员")
        group.user_set.add(member)
        batch = Batch.objects.create(name="成员批次", group=group, created_by=member)
        own = Item.objects.create(
            owner=member,
            uploaded_by=member,
            payer_name="成员",
            batch=batch,
            category=self.category,
            title="成员条目",
            actual_amount=Decimal("10"),
            position=Item.next_position(),
        )
        self._attachment(own, kind=Attachment.KIND_INVOICE, invoice_no="97531086")
        other_group = Group.objects.create(name="外部乙组")
        other_batch = Batch.objects.create(name="外部批次", group=other_group)
        other = Item.objects.create(
            owner=self.student,
            payer_name="外部王五",
            batch=other_batch,
            category=self.category,
            title="外部条目",
            actual_amount=Decimal("10"),
            position=Item.next_position(),
            status=Item.STATUS_APPROVED,
        )
        self._attachment(other, kind=Attachment.KIND_INVOICE, invoice_no="97531086")
        self.client.force_login(member)
        response = self.client.post(
            f"/items/{own.pk}/review/", {"status": "approved", "comment": "通过"}
        )
        self.assertEqual(response.status_code, 400)
        error = response.json()["error"]
        self.assertIn("其他组的发票号码 97531086", error)
        self.assertNotIn("外部乙组", error)
        self.assertNotIn("外部王五", error)
        own.refresh_from_db()
        self.assertEqual(own.status, Item.STATUS_PENDING)

    def test_approval_hides_same_group_details_from_limited_member(self):
        group = Group.objects.create(name="限看自己批次组")
        GroupSettings.objects.create(group=group, self_service=True, members_see_own_batches=True)
        member = User.objects.create_user("member138c", password="pw", first_name="成员")
        group.user_set.add(member, self.student)
        own_batch = Batch.objects.create(name="我的批次", group=group, created_by=member)
        own = Item.objects.create(
            owner=member,
            uploaded_by=member,
            payer_name="成员",
            batch=own_batch,
            category=self.category,
            title="成员条目",
            actual_amount=Decimal("10"),
            position=Item.next_position(),
        )
        self._attachment(own, kind=Attachment.KIND_INVOICE, invoice_no="86420975")
        other_batch = Batch.objects.create(name="他人批次", group=group, created_by=self.student)
        other = Item.objects.create(
            owner=self.student,
            payer_name="他人张三",
            batch=other_batch,
            category=self.category,
            title="他人条目",
            actual_amount=Decimal("10"),
            position=Item.next_position(),
            status=Item.STATUS_APPROVED,
        )
        self._attachment(other, kind=Attachment.KIND_INVOICE, invoice_no="86420975")
        self.client.force_login(member)
        response = self.client.post(
            f"/items/{own.pk}/review/", {"status": "approved", "comment": "通过"}
        )
        self.assertEqual(response.status_code, 400)
        error = response.json()["error"]
        self.assertIn("其他条目的发票号码 86420975", error)
        self.assertNotIn("他人批次", error)
        self.assertNotIn("他人张三", error)

    def test_invoice_duplicate_report_hides_details_from_creator(self):
        """自助组创建人无对方组查看权：上报提示只给附件类型、单号与“其他组”。"""
        group = Group.objects.create(name="自助甲组")
        GroupSettings.objects.create(group=group, self_service=True)
        member = User.objects.create_user("member138", password="pw", first_name="成员")
        group.user_set.add(member)
        batch = Batch.objects.create(name="成员批次", group=group, created_by=member)
        own = Item.objects.create(
            owner=member,
            uploaded_by=member,
            payer_name="成员",
            batch=batch,
            category=self.category,
            title="成员条目",
            actual_amount=Decimal("10"),
            position=Item.next_position(),
            status=Item.STATUS_APPROVED,
        )
        self._attachment(own, kind=Attachment.KIND_INVOICE, invoice_no="24681357")
        self._ensure_payment_side(own)
        other_group = Group.objects.create(name="外部乙组")
        other_batch = Batch.objects.create(name="外部批次", group=other_group)
        other = Item.objects.create(
            owner=self.student,
            payer_name="外部王五",
            batch=other_batch,
            category=self.category,
            title="外部条目",
            actual_amount=Decimal("10"),
            position=Item.next_position(),
            status=Item.STATUS_APPROVED,
        )
        self._attachment(other, kind=Attachment.KIND_INVOICE, invoice_no="24681357")
        self.client.force_login(member)
        response = self.client.post(f"/batches/{batch.pk}/report/", follow=True)
        self.assertContains(response, "其他组的发票号码 24681357")
        self.assertNotContains(response, "外部乙组")
        self.assertNotContains(response, "外部批次")
        self.assertNotContains(response, "外部王五")
        batch.refresh_from_db()
        self.assertIsNone(batch.submitted_at)
        self.client.force_login(self.staff)
        response = self.client.post(f"/batches/{batch.pk}/report/", follow=True)
        self.assertContains(response, "外部乙组")
        self.assertContains(response, "外部王五")
        batch.refresh_from_db()
        self.assertIsNone(batch.submitted_at)

    def test_archived_batch_still_counted(self):
        archived = Batch.objects.create(name="已归档批次", group=self.group)
        Batch.objects.filter(pk=archived.pk).update(
            submitted_at=timezone.now(), archived_at=timezone.now()
        )
        first = self._item(batch=archived, status=Item.STATUS_APPROVED)
        self._attachment(first, order_no=ALIPAY_ORDER_NO)
        second = self._item()
        self._attachment(second, order_no=ALIPAY_ORDER_NO)
        response = self._approve(second)
        self.assertEqual(response.status_code, 400)
        self.assertIn(f"条目 #{first.pk}", response.json()["error"])

    def test_blank_numbers_ignored(self):
        first = self._item(status=Item.STATUS_APPROVED)
        self._attachment(first)
        second = self._item()
        self._attachment(second)
        response = self._approve(second)
        self.assertEqual(response.status_code, 200)

    def test_two_payments_same_number_within_one_item_not_flagged(self):
        item = self._item()
        self._attachment(item, order_no=ALIPAY_ORDER_NO)
        self._attachment(item, order_no=ALIPAY_ORDER_NO)
        self.assertEqual(self._duplicate_warnings(item), [])
        response = self._approve(item)
        self.assertEqual(response.status_code, 200)

    def test_subject_two_payments_checked_on_other_side(self):
        """判重两侧对称：对方条目多张支付的单号逐一参与比对。"""
        first = self._item(status=Item.STATUS_APPROVED)
        self._attachment(first, order_no=ALIPAY_ORDER_NO)
        self._attachment(first, order_no="20" + "3" * 26)
        second = self._item(payer="李四")
        self._attachment(second, order_no="20" + "3" * 26)
        response = self._approve(second)
        self.assertEqual(response.status_code, 400)

    def test_check_item_warns_without_blocking_save(self):
        first = self._item(status=Item.STATUS_APPROVED)
        self._attachment(first, order_no=ALIPAY_ORDER_NO)
        second = self._item(payer="李四")
        self._attachment(second, order_no=ALIPAY_ORDER_NO)
        self.assertEqual(len(self._duplicate_warnings(second)), 1)
        self.assertIn(f"支付记录平台单号 {ALIPAY_ORDER_NO}", self._duplicate_warnings(second)[0])
        self.client.force_login(self.staff)
        self.client.post(
            f"/items/{second.pk}/field/",
            data=json.dumps({"field": "title", "value": "机械硬盘"}),
            content_type="application/json",
        )
        second.refresh_from_db()
        self.assertEqual(second.title, "机械硬盘")

    def test_warning_exposes_no_other_item_details(self):
        """开启只看自己批次的组里，上传者凭警告也不应得知他人条目的任何属性。"""
        first = self._item(status=Item.STATUS_APPROVED)
        self._attachment(first, order_no=ALIPAY_ORDER_NO)
        second = self._item(payer="李四")
        self._attachment(second, order_no=ALIPAY_ORDER_NO)
        warning = self._duplicate_warnings(second)[0]
        self.assertIn(ALIPAY_ORDER_NO, warning)
        self.assertNotIn(f"#{first.pk}", warning)
        self.assertNotIn(first.batch.name, warning)
        self.assertNotIn("张三", warning)
        self.assertNotIn("已通过", warning)

    def test_two_payments_different_numbers_both_checked(self):
        """同一条目两张支付各带不同单号时，两张都参与判重，不因先出现者丢值。"""
        first = self._item(status=Item.STATUS_APPROVED)
        self._attachment(first, order_no="20" + "3" * 26)
        self._attachment(first, order_no=ALIPAY_ORDER_NO)
        second = self._item(payer="李四")
        self._attachment(second, order_no=ALIPAY_ORDER_NO)
        response = self._approve(second)
        self.assertEqual(response.status_code, 400)
        self.assertIn(f"条目 #{first.pk}", response.json()["error"])

    def test_review_allows_when_other_item_rejected(self):
        """审核退回的条目不进入导出，不参与判重，重新送审时再以自身身份判。"""
        first = self._item(status=Item.STATUS_REJECTED)
        self._attachment(first, order_no=ALIPAY_ORDER_NO)
        second = self._item(payer="李四")
        self._attachment(second, order_no=ALIPAY_ORDER_NO)
        response = self._approve(second)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self._duplicate_warnings(second), [])

    def test_report_allows_rejected_duplicate_item(self):
        """批次里审核退回的重复单号条目不阻塞上报，它改好后重新送审时再拦。"""
        outside = self._item(status=Item.STATUS_APPROVED)
        self._attachment(outside, order_no=ALIPAY_ORDER_NO)
        rejected = self._item(payer="李四", status=Item.STATUS_REJECTED)
        self._attachment(rejected, order_no=ALIPAY_ORDER_NO)
        clean = self._item(payer="王五", status=Item.STATUS_APPROVED)
        self._attachment(clean, order_no="20" + "5" * 26)
        self.client.force_login(self.staff)
        response = self.client.post(f"/batches/{self.batch.pk}/report/", follow=True)
        self.assertContains(response, "已上报批次")
        self.batch.refresh_from_db()
        self.assertIsNotNone(self.batch.submitted_at)

    def test_report_blocked_with_duplicate_lines(self):
        first = self._item(status=Item.STATUS_APPROVED)
        self._attachment(first, order_no=ALIPAY_ORDER_NO)
        second = self._item(payer="李四", status=Item.STATUS_APPROVED)
        self._attachment(second, order_no=ALIPAY_ORDER_NO)
        self.client.force_login(self.staff)
        response = self.client.post(f"/batches/{self.batch.pk}/report/", follow=True)
        self.assertContains(response, "无法上报")
        self.assertContains(response, f"条目 #{second.pk}（李四）与条目 #{first.pk}")
        self.batch.refresh_from_db()
        self.assertIsNone(self.batch.submitted_at)
        self.assertFalse(self.batch.logs.exists())

    def test_report_allows_dropped_duplicate_item(self):
        first = self._item(status=Item.STATUS_APPROVED)
        self._attachment(first, order_no=ALIPAY_ORDER_NO)
        second = self._item(payer="李四", status=Item.STATUS_APPROVED)
        self._attachment(second, order_no=ALIPAY_ORDER_NO)
        Item.objects.filter(pk=second.pk).update(settlement_status=Item.SETTLEMENT_DROPPED)
        self.client.force_login(self.staff)
        response = self.client.post(f"/batches/{self.batch.pk}/report/", follow=True)
        self.assertContains(response, "已上报批次")
        self.batch.refresh_from_db()
        self.assertIsNotNone(self.batch.submitted_at)


SHARED_ORDER_NO = "4500000411202612094632228937"
SHARED_MERCHANT_NO = "M2026120929706280"


class SharedPaymentGroupTests(SubmissionTestCase):
    """合付组：多个条目共用一笔付款凭证时的判重、金额核对与成员边界（ADR-0056）。"""

    def setUp(self):
        super().setUp()
        self.tickets = [self._ticket(index) for index in range(5)]

    def _ticket(
        self,
        index,
        *,
        actual="700.00",
        payer="张三",
        batch=None,
        order_no=SHARED_ORDER_NO,
        merchant_no=SHARED_MERCHANT_NO,
    ):
        item = Item.objects.create(
            owner=self.student,
            uploaded_by=self.student,
            payer_name=payer,
            batch=batch or self.batch,
            category=self.category,
            title=f"北原西到云岭南 2026-12-0{index + 1}",
            actual_amount=Decimal(actual),
            invoice_amount=Decimal("700.00"),
            position=Item.next_position(),
        )
        Attachment.objects.create(
            item=item,
            kind=Attachment.KIND_INVOICE,
            amount=Decimal("700.00"),
            invoice_no=f"INV2026120{index}",
        )
        Attachment.objects.create(
            item=item,
            kind=Attachment.KIND_PAYMENT,
            amount=Decimal("3500.00"),
            order_no=order_no,
            merchant_no=merchant_no,
        )
        return item

    def _group(self, item, members, action="join"):
        self.client.force_login(self.staff)
        data = {"action": action, "member": [member.pk for member in members]}
        return self.client.post(f"/items/{item.pk}/payment-group/", data)

    def _approve(self, item):
        self.client.force_login(self.staff)
        return self.client.post(
            f"/items/{item.pk}/review/", {"status": "approved", "comment": "通过"}
        )

    def _repeat_warnings(self, item):
        return [warning for warning in check_item(item) if "重复" in warning]

    def test_grouping_clears_duplicate_and_amount_warnings(self):
        first = self.tickets[0]
        self.assertEqual(len(self._repeat_warnings(first)), 1)
        self.assertIn("支付与退款附件合计与填写的实付款不一致，请核对", check_item(first))
        response = self._group(first, self.tickets[1:])
        self.assertEqual(response.status_code, 200)
        for item in self.tickets:
            item.refresh_from_db()
            self.assertTrue(item.shared_payment_group)
            self.assertEqual(self._repeat_warnings(item), [])
            self.assertNotIn("支付与退款附件合计与填写的实付款不一致，请核对", check_item(item))
        for item in self.tickets:
            self.assertEqual(self._approve(item).status_code, 200)
        response = self.client.post(f"/batches/{self.batch.pk}/report/", follow=True)
        self.assertContains(response, "已上报批次")
        self.batch.refresh_from_db()
        self.assertIsNotNone(self.batch.submitted_at)

    def test_group_does_not_exempt_invoice_number(self):
        self.assertEqual(self._group(self.tickets[0], self.tickets[1:]).status_code, 200)
        self.tickets[2].attachments.filter(kind=Attachment.KIND_INVOICE).update(
            invoice_no="INV20261200"
        )
        response = self._approve(self.tickets[2])
        self.assertEqual(response.status_code, 400)
        error = response.json()["error"]
        self.assertIn("发票号码 INV20261200", error)
        self.assertNotIn("支付记录平台单号", error)
        Item.objects.filter(pk__in=[item.pk for item in self.tickets]).update(
            status=Item.STATUS_APPROVED
        )
        response = self.client.post(f"/batches/{self.batch.pk}/report/", follow=True)
        self.assertContains(response, "无法上报")
        self.assertContains(response, "发票号码 INV20261200")
        self.batch.refresh_from_db()
        self.assertIsNone(self.batch.submitted_at)

    def test_group_amount_mismatch_still_warns(self):
        self.assertEqual(self._group(self.tickets[0], self.tickets[1:]).status_code, 200)
        Item.objects.filter(pk=self.tickets[0].pk).update(actual_amount=Decimal("600.00"))
        warnings = check_item(self.tickets[0])
        self.assertIn("支付与退款附件合计与填写的实付款不一致，请核对", warnings)
        self.assertNotIn("发票净额与实付金额的差额", "".join(warnings))

    def test_item_outside_group_still_blocked(self):
        self.assertEqual(self._group(self.tickets[0], self.tickets[1:]).status_code, 200)
        outsider = self._ticket(9)
        response = self._approve(outsider)
        self.assertEqual(response.status_code, 400)
        self.assertIn(f"支付记录平台单号 {SHARED_ORDER_NO}", response.json()["error"])
        self.assertTrue(self._repeat_warnings(outsider))

    def test_join_rejects_other_group(self):
        other_group = Group.objects.create(name="乙组")
        other_batch = Batch.objects.create(name="乙组批次", group=other_group)
        outsider = self._ticket(8, batch=other_batch)
        response = self._group(self.tickets[0], [outsider])
        self.assertEqual(response.status_code, 400)
        self.assertIn("同一组", response.json()["error"])
        self.assertEqual(Item.objects.filter(shared_payment_group__gt="").count(), 0)

    def test_join_rejects_other_payer(self):
        outsider = self._ticket(8, payer="李四")
        response = self._group(self.tickets[0], [outsider])
        self.assertEqual(response.status_code, 400)
        self.assertIn("同一付款人", response.json()["error"])

    def test_join_rejects_submitted_batch(self):
        Batch.objects.filter(pk=self.batch.pk).update(submitted_at=timezone.now())
        response = self._group(self.tickets[0], self.tickets[1:])
        self.assertEqual(response.status_code, 400)
        self.assertIn("已上报", response.json()["error"])

    def test_join_rejects_item_without_shared_payment_number(self):
        other = self._ticket(7, order_no="20" + "7" * 26, merchant_no="M-OTHER")
        response = self._group(self.tickets[0], [other])
        self.assertEqual(response.status_code, 400)
        self.assertIn("没有相同的支付单号", response.json()["error"])
        self.assertFalse(Item.objects.filter(shared_payment_group__gt="").exists())

    def test_single_member_group_can_leave_from_panel(self):
        self.assertEqual(self._group(self.tickets[0], self.tickets[1:2]).status_code, 200)
        # 组员被删除后只剩一条：侧边栏仍显示合付组并给出移出入口
        Item.objects.filter(pk=self.tickets[1].pk).delete()
        self.client.force_login(self.student)
        response = self.client.get(f"/items/{self.tickets[0].pk}/panel/")
        self.assertContains(response, "合付组")
        self.assertContains(response, "移出合付组")
        self.assertEqual(self._group(self.tickets[0], [], action="leave").status_code, 200)
        self.tickets[0].refresh_from_db()
        self.assertEqual(self.tickets[0].shared_payment_group, "")

    def test_join_rejects_split_group_member(self):
        split = self.tickets[1]
        Item.objects.filter(pk=split.pk).update(split_group="split-18")
        response = self._group(self.tickets[0], [split])
        self.assertEqual(response.status_code, 400)
        self.assertIn("拆分组", response.json()["error"])

    def test_group_change_is_audited(self):
        self.assertEqual(self._group(self.tickets[0], self.tickets[1:]).status_code, 200)
        for item in self.tickets:
            log = AuditLog.objects.filter(item_pk=item.pk, action=AuditLog.ACTION_UPDATE).first()
            self.assertIsNotNone(log)
            self.assertIn("合付组", dict(log.detail_rows()))

    def test_join_adopts_existing_group(self):
        self.assertEqual(self._group(self.tickets[0], self.tickets[1:3]).status_code, 200)
        group = Item.objects.get(pk=self.tickets[0].pk).shared_payment_group
        sixth = self._ticket(5)
        self.client.force_login(self.student)
        panel = self.client.get(f"/items/{sixth.pk}/panel/")
        self.assertContains(panel, f'name="member" value="{self.tickets[0].pk}"')
        self.assertEqual(self._group(sixth, [self.tickets[0]]).status_code, 200)
        for item in [*self.tickets[:3], sixth]:
            item.refresh_from_db()
            self.assertEqual(item.shared_payment_group, group)
        self.assertEqual(Item.objects.filter(shared_payment_group=group).count(), 4)

    def test_join_rejects_members_from_two_groups(self):
        self.assertEqual(self._group(self.tickets[0], self.tickets[1:3]).status_code, 200)
        self.assertEqual(self._group(self.tickets[3], self.tickets[4:]).status_code, 200)
        sixth = self._ticket(5)
        response = self._group(sixth, [self.tickets[0], self.tickets[3]])
        self.assertEqual(response.status_code, 400)
        self.assertIn("分属多个合付组", response.json()["error"])
        sixth.refresh_from_db()
        self.assertEqual(sixth.shared_payment_group, "")

    def test_join_rejects_member_of_other_group(self):
        self.assertEqual(self._group(self.tickets[0], self.tickets[1:3]).status_code, 200)
        self.assertEqual(self._group(self.tickets[3], self.tickets[4:]).status_code, 200)
        response = self._group(self.tickets[0], [self.tickets[3]])
        self.assertEqual(response.status_code, 400)
        self.assertIn("其他合付组", response.json()["error"])

    def test_leaving_group_restores_duplicate_warning(self):
        self.assertEqual(self._group(self.tickets[0], self.tickets[1:]).status_code, 200)
        response = self._group(self.tickets[0], [], action="leave")
        self.assertEqual(response.status_code, 200)
        self.tickets[0].refresh_from_db()
        self.assertEqual(self.tickets[0].shared_payment_group, "")
        for item in self.tickets[1:]:
            item.refresh_from_db()
            self.assertTrue(item.shared_payment_group)
        self.assertEqual(len(self._repeat_warnings(self.tickets[0])), 1)

    def test_leaving_two_member_group_clears_both(self):
        self.assertEqual(self._group(self.tickets[0], self.tickets[1:2]).status_code, 200)
        response = self._group(self.tickets[0], [], action="leave")
        self.assertEqual(response.status_code, 200)
        for item in self.tickets[:2]:
            item.refresh_from_db()
            self.assertEqual(item.shared_payment_group, "")

    def test_panel_shows_members_and_totals(self):
        self.assertEqual(self._group(self.tickets[0], self.tickets[1:]).status_code, 200)
        self.client.force_login(self.staff)
        response = self.client.get(f"/items/{self.tickets[0].pk}/panel/")
        self.assertContains(response, "合付组")
        self.assertContains(response, "组内实付合计 3500.00 元")
        self.assertContains(response, "付款凭证合计 3500.00 元")

    def test_panel_offers_same_payment_candidates_only(self):
        outsider = self._ticket(7, order_no="20" + "7" * 26, merchant_no="M-OTHER")
        self.client.force_login(self.student)
        response = self.client.get(f"/items/{self.tickets[0].pk}/panel/")
        self.assertContains(response, f'name="member" value="{self.tickets[1].pk}"')
        self.assertNotContains(response, f'name="member" value="{outsider.pk}"')

    def test_split_rejected_inside_payment_group(self):
        self.assertEqual(self._group(self.tickets[0], self.tickets[1:]).status_code, 200)
        self.client.force_login(self.student)
        invoice = self.tickets[0].attachments.get(kind=Attachment.KIND_INVOICE)
        response = self.client.post(
            f"/items/{self.tickets[0].pk}/split/", {"invoices": [invoice.pk], "title": "新条目"}
        )
        self.assertEqual(response.status_code, 403)
        self.tickets[0].refresh_from_db()
        self.assertEqual(self.tickets[0].split_group, "")
        self.assertEqual(Item.objects.count(), len(self.tickets))


class AuditLogTests(SubmissionTestCase):
    def test_create_logs_full_snapshot(self):
        item = self._create_item(self.student)
        logs = AuditLog.objects.filter(action="create")
        self.assertEqual(logs.count(), 1)
        log = logs.get()
        self.assertEqual(log.actor, self.student)
        self.assertEqual(log.actor_name, "张三")
        self.assertEqual(log.item_pk, item.pk)
        self.assertEqual(log.snapshot["title"], "硬盘")
        self.assertEqual(log.snapshot["actual_amount"], "100.00")
        entries = log.snapshot["attachments"]
        self.assertEqual(len(entries), 2)
        self.assertEqual(sorted(entry["kind"] for entry in entries), ["invoice", "payment"])
        self.assertTrue(entries[0]["file"])

    def test_update_logs_field_diff_only(self):
        item = self._create_item(self.student)
        before = AuditLog.objects.count()
        data = _item_data(
            category=self.category.pk,
            payer_name="张三",
            actual_amount="200.00",
            invoices=[_png_upload("invoice2.png")],
            payments=[_png_upload("payment2.png")],
        )
        data["version"] = item.updated_at.isoformat()
        self.client.post(f"/items/{item.pk}/edit/", data)
        item.refresh_from_db()
        self.assertEqual(AuditLog.objects.count(), before + 1)
        log = AuditLog.objects.filter(action="update").latest("id")
        self.assertEqual(log.actor, self.student)
        self.assertEqual(log.snapshot["actual_amount"], ["100.00", "200.00"])
        self.assertIn("新增 发票 invoice2.png", log.snapshot["attachments"])
        self.assertIn("新增 支付记录 payment2.png", log.snapshot["attachments"])

    def test_attachment_only_change_is_logged(self):
        item = self._create_item(self.student)
        attachment = item.attachments.get(kind=Attachment.KIND_PAYMENT)
        before = AuditLog.objects.count()
        self.client.force_login(self.student)
        self.client.post(
            f"/items/attachments/{attachment.pk}/edit/",
            {
                "kind": Attachment.KIND_PAYMENT,
                "amount": "55.50",
                "order_no": ALIPAY_ORDER_NO,
                "merchant_no": "",
                "invoice_no": "",
            },
        )
        self.assertEqual(AuditLog.objects.count(), before + 1)
        log = AuditLog.objects.filter(action="update").latest("id")
        self.assertNotIn("actual_amount", log.snapshot)
        self.assertIn("金额 由 空 改为 55.50", log.snapshot["attachments"])

    def test_no_op_save_writes_nothing(self):
        item = self._create_item(self.student)
        before = AuditLog.objects.count()
        item.save()
        item.save()
        self.assertEqual(AuditLog.objects.count(), before)

    def test_owner_delete(self):
        item = self._create_item(self.student)
        response = self.client.post(f"/items/{item.pk}/delete/")
        self.assertRedirects(response, "/")
        self.assertFalse(Item.objects.filter(pk=item.pk).exists())
        log = AuditLog.objects.filter(action="delete").latest("id")
        self.assertEqual(log.actor, self.student)
        self.assertEqual(log.item_pk, item.pk)
        self.assertIsNone(log.item)
        self.assertEqual(log.snapshot["title"], "硬盘")
        self.assertEqual(log.snapshot["status"], "pending")
        self.assertEqual(len(log.snapshot["attachments"]), 2)

    def test_staff_can_delete_any_item(self):
        item = self._create_item(self.student)
        self.client.force_login(self.staff)
        response = self.client.post(f"/items/{item.pk}/delete/")
        self.assertRedirects(response, "/")
        self.assertFalse(Item.objects.filter(pk=item.pk).exists())
        log = AuditLog.objects.filter(action="delete").latest("id")
        self.assertEqual(log.actor, self.staff)

    def test_delete_other_users_item_forbidden(self):
        item = self._create_item(self.student)
        self.client.force_login(self.student_b)
        response = self.client.post(f"/items/{item.pk}/delete/")
        self.assertEqual(response.status_code, 403)
        self.assertTrue(Item.objects.filter(pk=item.pk).exists())
        self.assertFalse(AuditLog.objects.filter(action="delete").exists())

    def _request_with_messages(self, user, data=None):
        request = self.factory.post("/", data or {})
        request.user = user
        request._messages = CookieStorage(request)
        return request

    def test_admin_bulk_action_logs_per_item(self):
        item1 = self._create_item(self.student)
        item2 = Item.objects.create(
            owner=self.student,
            title="书",
            category=self.category,
            batch=self.batch,
            actual_amount="50.00",
        )
        Attachment.objects.create(item=item2, kind=Attachment.KIND_PAYMENT)
        ma = admin.site._registry[Item]
        request = self._request_with_messages(self.staff, {"confirm": "yes", "comment": "通过"})
        queryset = Item.objects.filter(pk__in=[item1.pk, item2.pk])
        ActorMiddleware(lambda r: ma.approve_items(r, queryset))(request)
        for item in (item1, item2):
            item.refresh_from_db()
            self.assertEqual(item.status, Item.STATUS_APPROVED)
        logs = AuditLog.objects.filter(action="update")
        self.assertEqual(logs.count(), 2)
        for log in logs:
            self.assertEqual(log.actor, self.staff)
            self.assertEqual(log.comment, "通过")
            self.assertEqual(log.snapshot, {"status": ["pending", "approved"]})

    def test_admin_bulk_approve_without_confirm_shows_confirmation(self):
        item = self._create_item(self.student)
        ma = admin.site._registry[Item]
        request = self._request_with_messages(self.staff)
        response = ActorMiddleware(lambda r: ma.approve_items(r, Item.objects.all()))(request)
        self.assertIsInstance(response, TemplateResponse)
        item.refresh_from_db()
        self.assertEqual(item.status, Item.STATUS_PENDING)

    def test_admin_bulk_approve_requires_comment(self):
        item = self._create_item(self.student)
        ma = admin.site._registry[Item]
        request = self._request_with_messages(self.staff, {"confirm": "yes"})
        ActorMiddleware(lambda r: ma.approve_items(r, Item.objects.all()))(request)
        item.refresh_from_db()
        self.assertEqual(item.status, Item.STATUS_PENDING)
        messages_text = [str(m) for m in request._messages]
        self.assertIn("请填写审核意见", messages_text)

    def test_admin_bulk_approve_skips_duplicates(self):
        first = self._create_item(self.student)
        first.attachments.filter(kind=Attachment.KIND_PAYMENT).update(order_no=ALIPAY_ORDER_NO)
        first.status = Item.STATUS_APPROVED
        first.save(update_fields=["status"])
        second = self._create_item(self.student_b)
        second.attachments.filter(kind=Attachment.KIND_PAYMENT).update(order_no=ALIPAY_ORDER_NO)
        third = self._create_item(self.student_b)
        ma = admin.site._registry[Item]
        request = self._request_with_messages(self.staff, {"confirm": "yes", "comment": "通过"})
        queryset = Item.objects.filter(pk__in=[second.pk, third.pk])
        ActorMiddleware(lambda r: ma.approve_items(r, queryset))(request)
        second.refresh_from_db()
        third.refresh_from_db()
        self.assertEqual(second.status, Item.STATUS_PENDING)
        self.assertEqual(third.status, Item.STATUS_APPROVED)
        reasons = [str(m) for m in request._messages]
        self.assertTrue(any("无法通过审核" in text for text in reasons))
        self.assertIn(f"条目 #{first.pk}", " ".join(reasons))

    def test_admin_bulk_approve_full_dispatch_flow(self):
        """批量通过走后台 action 分发：先出确认页，确认后逐条过闸口并写留痕。"""
        item = self._create_item(self.student)
        self._admin_root()
        first = self.client.post(
            "/admin/core/item/",
            {"action": "approve_items", "_selected_action": [item.pk], "index": "0"},
        )
        self.assertEqual(first.status_code, 200)
        self.assertContains(first, 'name="confirm" value="yes"')
        self.assertContains(first, 'name="comment"')
        self.assertContains(first, f'name="_selected_action" value="{item.pk}"')
        item.refresh_from_db()
        self.assertEqual(item.status, Item.STATUS_PENDING)
        second = self.client.post(
            "/admin/core/item/",
            {
                "action": "approve_items",
                "_selected_action": [item.pk],
                "index": "0",
                "confirm": "yes",
                "comment": "分发链路核对通过",
            },
        )
        self.assertEqual(second.status_code, 302)
        item.refresh_from_db()
        self.assertEqual(item.status, Item.STATUS_APPROVED)
        log = AuditLog.objects.filter(item=item, action="update").latest("id")
        self.assertEqual(log.comment, "分发链路核对通过")

    def test_admin_add_form_cannot_approve_without_payment_side(self):
        """后台新增条目直接置为已通过：给可操作的拒绝文案，不再抛 500（#169）。"""
        group = Group.objects.create(name="新组")
        batch = Batch.objects.create(name="新批", group=group)
        category = self.category
        self._admin_root()
        response = self.client.post(
            "/admin/core/item/add/",
            {
                "title": "后台新增即通过",
                "category": category.pk,
                "batch": batch.pk,
                "actual_amount": "1.00",
                "invoice_amount": "",
                "status": Item.STATUS_APPROVED,
                "payer_name": "张三",
                "position": "1",
                "review_comment": "想直接通过",
                "audit_logs-TOTAL_FORMS": "0",
                "audit_logs-INITIAL_FORMS": "0",
                "audit_logs-MIN_NUM_FORMS": "0",
                "audit_logs-MAX_NUM_FORMS": "1000",
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "不能直接置为已通过")
        self.assertFalse(Item.objects.filter(title="后台新增即通过").exists())

    def _admin_change_data(self, item, **overrides):
        logs = item.audit_logs.count()
        data = {
            "title": item.title,
            "category": item.category.pk,
            "batch": item.batch.pk,
            "actual_amount": str(item.actual_amount),
            "invoice_amount": str(item.invoice_amount or ""),
            "status": item.status,
            "payer_name": item.payer_name,
            "owner": item.owner.pk,
            "uploaded_by": item.uploaded_by.pk,
            "position": item.position,
            # 操作留痕 inline 的管理表单，缺了整页校验不过
            "audit_logs-TOTAL_FORMS": str(logs),
            "audit_logs-INITIAL_FORMS": str(logs),
            "audit_logs-MIN_NUM_FORMS": "0",
            "audit_logs-MAX_NUM_FORMS": "1000",
        }
        for index, log_pk in enumerate(item.audit_logs.values_list("pk", flat=True)):
            data[f"audit_logs-{index}-id"] = log_pk
        data.update(overrides)
        return data

    def _admin_root(self):
        root = User.objects.create_superuser("root", "root@example.com", "pw")
        self.client.force_login(root)
        return root

    def test_admin_change_form_approves_with_comment(self):
        item = self._create_item(self.student)
        self._admin_root()
        response = self.client.post(
            f"/admin/core/item/{item.pk}/change/",
            self._admin_change_data(
                item, status=Item.STATUS_APPROVED, review_comment="后台核对通过"
            ),
        )
        self.assertEqual(response.status_code, 302)
        item.refresh_from_db()
        self.assertEqual(item.status, Item.STATUS_APPROVED)
        log = AuditLog.objects.filter(item=item, action="update").latest("id")
        self.assertEqual(log.comment, "后台核对通过")

    def test_admin_change_form_approve_requires_comment(self):
        item = self._create_item(self.student)
        self._admin_root()
        response = self.client.post(
            f"/admin/core/item/{item.pk}/change/",
            self._admin_change_data(item, status=Item.STATUS_APPROVED),
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "请填写审核意见")
        item.refresh_from_db()
        self.assertEqual(item.status, Item.STATUS_PENDING)

    def test_admin_change_form_blocks_duplicate_approval(self):
        first = self._create_item(self.student)
        first.attachments.filter(kind=Attachment.KIND_PAYMENT).update(order_no=ALIPAY_ORDER_NO)
        first.status = Item.STATUS_APPROVED
        first.save(update_fields=["status"])
        second = self._create_item(self.student_b)
        second.attachments.filter(kind=Attachment.KIND_PAYMENT).update(order_no=ALIPAY_ORDER_NO)
        self._admin_root()
        response = self.client.post(
            f"/admin/core/item/{second.pk}/change/",
            self._admin_change_data(
                second, status=Item.STATUS_APPROVED, review_comment="后台核对通过"
            ),
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "无法通过审核")
        self.assertContains(response, f"条目 #{first.pk}")
        second.refresh_from_db()
        self.assertEqual(second.status, Item.STATUS_PENDING)

    def test_admin_change_form_approve_requires_payment_side(self):
        item = Item.objects.create(
            owner=self.student,
            uploaded_by=self.student,
            payer_name="张三",
            category=self.category,
            batch=self.batch,
            title="只有发票",
            actual_amount=Decimal("10.00"),
            position=Item.next_position(),
        )
        Attachment.objects.create(
            item=item, kind=Attachment.KIND_INVOICE, file="attachments/i.png", amount="10.00"
        )
        self._admin_root()
        response = self.client.post(
            f"/admin/core/item/{item.pk}/change/",
            self._admin_change_data(
                item, status=Item.STATUS_APPROVED, review_comment="后台核对通过"
            ),
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "缺少付款凭证")
        item.refresh_from_db()
        self.assertEqual(item.status, Item.STATUS_PENDING)

    def test_shell_path_has_no_actor(self):
        item = Item.objects.create(
            owner=self.student,
            title="无请求",
            category=self.category,
            batch=self.batch,
            actual_amount="10.00",
        )
        log = AuditLog.objects.get(action="create", item_pk=item.pk)
        self.assertIsNone(log.actor)
        self.assertEqual(log.snapshot["attachments"], [])

    def test_update_page_shows_audit_section(self):
        item = self._create_item(self.student)
        response = self.client.get(f"/items/{item.pk}/edit/")
        self.assertContains(response, "操作记录")
        self.assertContains(response, "明细：硬盘")
        self.assertContains(response, "创建")


class BulkDeleteTests(SubmissionTestCase):
    """批量删除入口：整批校验，任一失败不删除任何条目。"""

    url = "/items/bulk-delete/"

    def _bulk(self, ids):
        return self.client.post(
            self.url, data=json.dumps({"ids": ids}), content_type="application/json"
        )

    def test_deletes_all_selected_items_and_logs_each(self):
        first = self._create_item(self.student, title="硬盘")
        second = self._create_item(self.student, title="键盘")
        response = self._bulk([first.pk, second.pk])
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"ok": True, "deleted": 2})
        self.assertFalse(Item.objects.filter(pk__in=[first.pk, second.pk]).exists())
        logs = AuditLog.objects.filter(action="delete", item_pk__in=[first.pk, second.pk])
        self.assertEqual(logs.count(), 2)
        for log in logs:
            self.assertEqual(log.actor, self.student)
            self.assertEqual(len(log.snapshot["attachments"]), 2)

    def test_inaccessible_item_rejects_whole_selection(self):
        mine = self._create_item(self.student, title="我的")
        other = self._create_item(self.student_b, title="别人的")
        self.client.force_login(self.student)
        response = self._bulk([mine.pk, other.pk])
        self.assertEqual(response.status_code, 403)
        self.assertIn("只能删除自己的条目", response.json()["error"])
        self.assertEqual(Item.objects.filter(pk__in=[mine.pk, other.pk]).count(), 2)
        self.assertFalse(AuditLog.objects.filter(action="delete").exists())

    def test_submitted_batch_rejects_whole_selection(self):
        first = self._create_item(self.student, title="甲")
        second = self._create_item(self.student, title="乙")
        self.batch.submitted_at = timezone.now()
        self.batch.save(update_fields=["submitted_at"])
        response = self._bulk([first.pk, second.pk])
        self.assertEqual(response.status_code, 403)
        self.assertIn("已上报", response.json()["error"])
        self.assertEqual(Item.objects.filter(pk__in=[first.pk, second.pk]).count(), 2)
        self.assertFalse(AuditLog.objects.filter(action="delete").exists())

    def test_mixed_submitted_and_open_rejects_all(self):
        open_item = self._create_item(self.student, title="未上报")
        submitted = Batch.objects.create(
            name="已上报批次", group=self.group, submitted_at=timezone.now()
        )
        frozen = Item.objects.create(
            owner=self.student,
            title="已上报",
            category=self.category,
            batch=submitted,
            actual_amount="1.00",
            position=1,
        )
        response = self._bulk([open_item.pk, frozen.pk])
        self.assertEqual(response.status_code, 403)
        self.assertIn("已上报", response.json()["error"])
        self.assertEqual(Item.objects.filter(pk__in=[open_item.pk, frozen.pk]).count(), 2)

    def test_missing_item_rejects_whole_selection(self):
        item = self._create_item(self.student)
        response = self._bulk([item.pk, 999999])
        self.assertEqual(response.status_code, 400)
        self.assertIn("不存在", response.json()["error"])
        self.assertTrue(Item.objects.filter(pk=item.pk).exists())

    def test_empty_selection_returns_400(self):
        self.client.force_login(self.student)
        response = self._bulk([])
        self.assertEqual(response.status_code, 400)
        self.assertFalse(Item.objects.exists())
        self.assertIn("请选择", response.json()["error"])

    def test_malformed_ids_return_400(self):
        item = self._create_item(self.student)
        response = self._bulk([item.pk, "abc"])
        self.assertEqual(response.status_code, 400)
        self.assertTrue(Item.objects.filter(pk=item.pk).exists())

    def test_staff_can_delete_items_of_different_owners(self):
        first = self._create_item(self.student, title="甲的")
        second = self._create_item(self.student_b, title="乙的")
        self.client.force_login(self.staff)
        response = self._bulk([first.pk, second.pk])
        self.assertEqual(response.status_code, 200)
        self.assertFalse(Item.objects.filter(pk__in=[first.pk, second.pk]).exists())

    def test_anonymous_request_redirects_to_login(self):
        response = self._bulk([1])
        self.assertEqual(response.status_code, 302)

    def test_board_marks_only_deletable_rows_and_offers_bulk_controls(self):
        mine = self._create_item(self.student, title="我的")
        other = self._create_item(self.student_b, title="别人的")
        self.client.force_login(self.student)
        response = self.client.get("/")
        content = response.content.decode()
        rows = dict(re.findall(r'<tr data-pk="(\d+)"(.*?)</tr>', content, re.S))
        self.assertIn('class="row-select"', rows[str(mine.pk)])
        self.assertNotIn('class="row-select"', rows[str(other.pk)])
        self.assertContains(response, 'id="select-all"')
        self.assertContains(response, 'id="bulk-bar"')

    def test_submitted_batch_has_no_delete_controls(self):
        self._create_item(self.student)
        self.batch.submitted_at = timezone.now()
        self.batch.save(update_fields=["submitted_at"])
        self.client.force_login(self.staff)
        response = self.client.get("/")
        self.assertNotContains(response, 'class="row-select"')
        self.assertNotContains(response, 'id="select-all"')


class ItemDetailTests(SubmissionTestCase):
    """条目侧边栏片段：所有登录用户可见，编辑控件限本人/管理员。"""

    def test_panel_shows_missing_payment_side_warning(self):
        item = Item.objects.create(
            owner=self.student,
            uploaded_by=self.student,
            payer_name="张三",
            category=self.category,
            batch=self.batch,
            title="只有发票",
            actual_amount="10.00",
            invoice_amount="10.00",
        )
        Attachment.objects.create(
            item=item, kind=Attachment.KIND_INVOICE, file="attachments/i.png", amount="10.00"
        )
        self.client.force_login(self.staff)
        response = self.client.get(f"/items/{item.pk}/panel/")
        self.assertContains(response, "缺少付款凭证")

    def test_panel_renders_images_and_groups(self):
        item = self._create_item(self.student)
        invoice = item.attachments.get(kind=Attachment.KIND_INVOICE)
        payment = item.attachments.get(kind=Attachment.KIND_PAYMENT)
        self.client.force_login(self.student)
        response = self.client.get(f"/items/{item.pk}/panel/")
        self.assertContains(response, f'src="/items/attachments/{invoice.pk}/file/"')
        self.assertContains(response, f'src="/items/attachments/{payment.pk}/file/"')
        self.assertContains(response, "发票</h4>")
        self.assertContains(response, "支付记录</h4>")
        self.assertNotContains(response, "退款记录</h4>")

    def test_panel_upload_sections_are_flat(self):
        """八类附件入口同时可见，不靠折叠开关。"""
        item = self._create_item(self.student)
        self.client.force_login(self.student)
        response = self.client.get(f"/items/{item.pk}/panel/")
        self.assertNotContains(response, "点击展开")
        self.assertNotContains(response, "<details")
        for kind in (
            "invoice",
            "payment",
            "transfer",
            "personal_transfer",
            "refund",
            "order",
            "support",
            "item",
        ):
            self.assertContains(response, f'id="panel-upload-{kind}"')
        for label in (
            "对公转账凭证（可多张）",
            "私对公转账凭证（可多张）",
            "退款记录（可多笔）",
            "平台订单截图（可多张，京东订单详情等）",
            "证明材料（可多张，流水、回单等佐证）",
            "实物图（可多张，商品、包装、快递单照片）",
        ):
            self.assertContains(response, label)

    def test_panel_shows_refund_group_when_present(self):
        item = self._create_item(self.student, refunds=[_png_upload("r.png")])
        self.client.force_login(self.student)
        self.assertContains(self.client.get(f"/items/{item.pk}/panel/"), "退款记录</h4>")

    def test_panel_shows_order_screenshot_group(self):
        item = self._create_item(self.student, orders=[_png_upload("o.png")])
        order = item.attachments.get(kind=Attachment.KIND_ORDER)
        self.client.force_login(self.student)
        response = self.client.get(f"/items/{item.pk}/panel/")
        self.assertContains(response, "平台订单截图</h4>")
        self.assertContains(response, f'src="/items/attachments/{order.pk}/file/"')
        self.assertContains(response, 'name="order_no"')
        self.assertContains(response, '<option value="order" selected>平台订单截图</option>')

    def test_panel_summary_counts_saved_attachments(self):
        item = self._create_item(self.student)
        self.client.force_login(self.student)
        response = self.client.get(f"/items/{item.pk}/panel/")
        self.assertContains(response, "已保存 2 张附件")
        self.assertNotContains(response, "尚未上传附件")

    def test_panel_shows_item_group_upload_and_summary(self):
        item = self._create_item(
            self.student,
            items=[_png_upload("photo.png")],
            new_item_0_items_summary="硬盘实物",
        )
        photo = item.attachments.get(kind=Attachment.KIND_ITEM)
        self.client.force_login(self.student)
        response = self.client.get(f"/items/{item.pk}/panel/")
        self.assertContains(response, "实物图</h4>")
        self.assertContains(response, 'id="panel-upload-item"')
        self.assertContains(response, 'name="items"')
        self.assertContains(response, f'src="/items/attachments/{photo.pk}/file/"')
        self.assertContains(response, 'value="硬盘实物"')

    def test_panel_pdf_attachment_uses_lazy_iframe(self):
        item = self._create_item(self.student, invoices=[_png_upload("a.pdf")])
        pdf = item.attachments.get(kind=Attachment.KIND_INVOICE)
        self.client.force_login(self.student)
        response = self.client.get(f"/items/{item.pk}/panel/")
        self.assertContains(response, f'data-src="/items/attachments/{pdf.pk}/file/"')
        self.assertNotContains(response, f'<iframe src="/items/attachments/{pdf.pk}/file/"')

    def test_other_user_sees_readonly_panel(self):
        item = self._create_item(self.student)
        invoice = item.attachments.get(kind=Attachment.KIND_INVOICE)
        self.client.force_login(self.student_b)
        response = self.client.get(f"/items/{item.pk}/panel/")
        self.assertContains(response, f'src="/items/attachments/{invoice.pk}/file/"')
        self.assertContains(response, "操作记录")
        self.assertNotContains(response, 'id="panel-form"')
        self.assertNotContains(response, 'name="status"')

    def test_owner_and_staff_get_editable_panel(self):
        item = self._create_item(self.student)
        panel_url = f"/items/{item.pk}/panel/"
        self.client.force_login(self.student)
        response = self.client.get(panel_url)
        self.assertContains(response, 'id="panel-form"')
        self.assertNotContains(response, 'name="status"')
        self.assertContains(response, 'name="payer_name"')
        self.assertContains(response, 'name="owner"')
        self.assertNotContains(response, 'name="review_comment"')
        self.client.force_login(self.staff)
        response = self.client.get(panel_url)
        self.assertContains(response, 'id="panel-review-form"')
        self.assertContains(response, 'name="owner"')
        self.assertNotIn("status", response.context["form"].fields)
        self.assertNotContains(response, 'name="review_comment"')

    def test_panel_form_rejects_negative_amount(self):
        item = self._create_item(self.student)
        self.client.force_login(self.staff)
        response = self.client.post(
            f"/items/{item.pk}/edit/",
            {
                "title": item.title,
                "category": item.category.pk,
                "actual_amount": "-1.00",
                "invoice_amount": "-2.00",
                "owner": item.owner.pk,
            },
            headers={"x-requested-with": "fetch"},
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("金额不能为负", response.json()["error"])
        item.refresh_from_db()
        self.assertEqual(str(item.actual_amount), "100.00")
        self.assertEqual(str(item.invoice_amount), "100.00")

    def test_panel_shows_latest_review_comment(self):
        item = self._create_item(self.student)
        self.client.force_login(self.staff)
        response = self.client.post(
            f"/items/{item.pk}/field/",
            json.dumps({"field": "status", "value": "rejected", "comment": "抬头不对，请换开"}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200)
        self.client.force_login(self.student_b)  # 条目侧边栏共享可见
        response = self.client.get(f"/items/{item.pk}/panel/")
        self.assertContains(response, "审核意见：抬头不对，请换开")
        self.assertContains(response, "管理员 · ")
        self.assertContains(response, "由 待审核 改为 审核退回")

    def test_panel_has_no_review_block_without_comment(self):
        item = self._create_item(self.student)
        self.client.force_login(self.student)
        self.assertNotContains(self.client.get(f"/items/{item.pk}/panel/"), "审核意见：")

    def test_panel_requires_login(self):
        item = self._create_item(self.student)
        self.client.logout()
        self.assertEqual(self.client.get(f"/items/{item.pk}/panel/").status_code, 302)

    def test_board_requires_login(self):
        self.client.logout()
        self.assertEqual(self.client.get("/").status_code, 302)


class PairingTests(SimpleTestCase):
    """pair() 纯函数：配对规则 1-4 的可观察行为。"""

    @staticmethod
    def _record(rid, kind, amount=None, **extra):
        record = {
            "id": rid,
            "kind": kind,
            "amount": None if amount is None else Decimal(str(amount)),
        }
        record.update(extra)
        return record

    def test_remark_matches_payment_order_no(self):
        result = pairing.pair(
            [
                self._record(0, "invoice", "100", remark_order_no="X1"),
                self._record(1, "payment", "100", order_no="X1"),
            ]
        )
        self.assertEqual(result["groups"], [[0, 1]])
        self.assertEqual(result["pending"], [])
        self.assertEqual(result["unmatched"], [])

    def test_remark_matches_merchant_no_and_merges_duplicates(self):
        result = pairing.pair(
            [
                self._record(0, "invoice", "60", remark_order_no="M9"),
                self._record(1, "invoice", "40", remark_order_no="M9"),
                self._record(2, "payment", "60", merchant_no="M9"),
                self._record(3, "payment", "40", merchant_no="M9"),
            ]
        )
        self.assertEqual(result["groups"], [[0, 1, 2, 3]])

    def test_invoice_hitting_two_payment_groups_merges_them(self):
        result = pairing.pair(
            [
                self._record(0, "invoice", "30", remark_order_no="X1"),
                self._record(1, "payment", "10", order_no="X1"),
                self._record(2, "payment", "20", merchant_no="X1"),
            ]
        )
        self.assertEqual(result["groups"], [[0, 1, 2]])

    def test_refund_attaches_by_order_no(self):
        result = pairing.pair(
            [
                self._record(0, "invoice", "80", remark_order_no="X1"),
                self._record(1, "payment", "100", order_no="X1"),
                self._record(2, "refund", "20", order_no="X1"),
            ]
        )
        self.assertEqual(result["groups"], [[0, 1, 2]])
        self.assertEqual(result["unmatched"], [])

    def test_refund_attaches_by_amount_fallback(self):
        result = pairing.pair(
            [
                self._record(0, "invoice", "80", remark_order_no="X1"),
                self._record(1, "payment", "100", order_no="X1"),
                self._record(2, "refund", "100"),
            ]
        )
        self.assertEqual(result["groups"], [[0, 1, 2]])

    def test_refund_without_payment_is_unmatched(self):
        result = pairing.pair([self._record(0, "refund", "5", order_no="NOPE")])
        self.assertEqual(result["unmatched"], [{"id": 0, "reason": "退款记录找不到对应支付记录"}])

    def test_transfer_pairs_with_invoice_by_amount(self):
        """对公转账凭证按付款凭证参与金额配平。"""
        result = pairing.pair(
            [
                self._record(0, "invoice", "100"),
                self._record(1, "transfer", "100"),
            ]
        )
        self.assertEqual(result["groups"], [[0, 1]])
        self.assertEqual(result["unmatched"], [])

    def test_refund_attaches_to_transfer_by_amount(self):
        result = pairing.pair(
            [
                self._record(0, "invoice", "80"),
                self._record(1, "transfer", "80"),
                self._record(2, "refund", "80"),
            ]
        )
        self.assertEqual(result["groups"], [[0, 1, 2]])

    def test_support_amount_can_hit_transfer(self):
        result = pairing.pair(
            [
                self._record(0, "invoice", "80"),
                self._record(1, "transfer", "80"),
                self._record(2, "support", "80"),
            ]
        )
        self.assertEqual(result["groups"], [[0, 1, 2]])

    def test_amount_fallback_pairs_unique_candidates(self):
        result = pairing.pair(
            [
                self._record(0, "invoice", "199"),
                self._record(1, "payment", "199"),
            ]
        )
        self.assertEqual(result["groups"], [[0, 1]])

    def test_amount_fallback_multi_candidates_go_pending(self):
        result = pairing.pair(
            [
                self._record(0, "invoice", "50"),
                self._record(1, "invoice", "50"),
                self._record(2, "payment", "50"),
                self._record(3, "payment", "50"),
            ]
        )
        self.assertEqual(result["pending"], [[0, 1, 2, 3]])
        self.assertEqual(result["groups"], [])
        self.assertEqual(result["unmatched"], [])

    def test_amount_fallback_merges_combined_invoices(self):
        """合付：多张发票合计与一笔支付总额相等时并成一组（一笔支付对应多张发票）。"""
        result = pairing.pair(
            [
                self._record(0, "invoice", "161.00"),
                self._record(1, "invoice", "254.94"),
                self._record(2, "invoice", "81.16"),
                self._record(3, "payment", "497.10"),
            ]
        )
        self.assertEqual(result["groups"], [[0, 1, 2, 3]])
        self.assertEqual(result["pending"], [])
        self.assertEqual(result["unmatched"], [])

    def test_combined_invoices_with_amount_gap_left_to_llm(self):
        """合付但发票合计与支付差额超容差：规则不并组，留给 LLM 兜底与人工确认。"""
        result = pairing.pair(
            [
                self._record(0, "invoice", "161.00"),
                self._record(1, "invoice", "254.94"),
                self._record(2, "invoice", "81.16"),
                self._record(3, "payment", "496.96"),
            ]
        )
        self.assertEqual(result["groups"], [])
        self.assertEqual(result["pending"], [])
        self.assertEqual(len(result["unmatched"]), 4)

    def test_subset_ambiguity_goes_pending(self):
        """组合多候选：单张 100 与 30+70 都配得上支付 100，整体待确认。"""
        result = pairing.pair(
            [
                self._record(0, "invoice", "30"),
                self._record(1, "invoice", "70"),
                self._record(2, "invoice", "100"),
                self._record(3, "payment", "100"),
            ]
        )
        self.assertEqual(result["groups"], [])
        self.assertEqual(sorted(result["pending"]), [[0, 1, 2, 3]])
        self.assertEqual(result["unmatched"], [])

    def test_invoice_shared_by_two_payments_goes_pending(self):
        result = pairing.pair(
            [
                self._record(0, "invoice", "100"),
                self._record(1, "payment", "100"),
                self._record(2, "payment", "100"),
            ]
        )
        self.assertEqual(result["groups"], [])
        self.assertEqual(sorted(result["pending"]), [[0, 1, 2]])

    def test_float_amounts_are_normalized(self):
        """金额混入识别原始 JSON 的 float：入口归一 Decimal，不炸并正常配平。"""
        result = pairing.pair(
            [
                self._record(0, "invoice", 161.0),
                self._record(1, "invoice", 254.94),
                self._record(2, "invoice", 81.16),
                self._record(3, "payment", 497.1),
            ]
        )
        self.assertEqual(result["groups"], [[0, 1, 2, 3]])

    def test_subset_enumeration_capped(self):
        """发票侧组件超上限：退化为单张比对，不枚举组合（16 张 1 元发票对 2 元支付不并组）。"""
        records = [self._record(i, "invoice", "1") for i in range(16)]
        records.append(self._record(99, "payment", "2"))
        result = pairing.pair(records)
        self.assertEqual(result["groups"], [])
        self.assertEqual(result["pending"], [])

    def test_support_record_goes_unmatched_with_hint(self):
        result = pairing.pair(
            [
                self._record(0, "invoice", "100", remark_order_no="X1"),
                self._record(1, "payment", "100", order_no="X1"),
                self._record(2, "support", "1096.50"),
            ]
        )
        self.assertEqual(result["groups"], [[0, 1]])
        self.assertEqual(
            result["unmatched"],
            [
                {"id": 2, "reason": "证明材料金额没有唯一对应的组，请加入对应组"},
            ],
        )

    def test_support_attaches_to_unique_group_by_amount(self):
        """证明材料金额与唯一组的发票或支付金额相等时自动挂入该组。"""
        result = pairing.pair(
            [
                self._record(0, "invoice", "30", remark_order_no="X1"),
                self._record(1, "payment", "54", order_no="X1"),
                self._record(2, "support", "54.00"),
            ]
        )
        self.assertEqual(result["groups"], [[0, 1, 2]])
        self.assertEqual(result["unmatched"], [])

    def test_support_matching_two_groups_stays_unmatched(self):
        result = pairing.pair(
            [
                self._record(0, "invoice", "54", remark_order_no="X1"),
                self._record(1, "payment", "54", order_no="X1"),
                self._record(2, "invoice", "54", remark_order_no="X2"),
                self._record(3, "payment", "54", order_no="X2"),
                self._record(4, "support", "54.00"),
            ]
        )
        self.assertEqual(result["groups"], [[0, 1], [2, 3]])
        self.assertEqual(
            result["unmatched"],
            [{"id": 4, "reason": "证明材料金额没有唯一对应的组，请加入对应组"}],
        )

    def test_same_amount_supports_do_not_auto_attach_to_single_group(self):
        """同额两张证明材料只对应一个组：都不自动挂组，留在未配对区。"""
        result = pairing.pair(
            [
                self._record(0, "invoice", "30", remark_order_no="X1"),
                self._record(1, "payment", "54", order_no="X1"),
                self._record(2, "support", "54.00"),
                self._record(3, "support", "54.00"),
            ]
        )
        self.assertEqual(result["groups"], [[0, 1]])
        self.assertEqual(
            result["unmatched"],
            [
                {"id": 2, "reason": "证明材料同额多于一张，请加入对应组"},
                {"id": 3, "reason": "证明材料同额多于一张，请加入对应组"},
            ],
        )

    def test_supports_within_tolerance_count_as_same_amount(self):
        """容差内等额的证明材料同样不自动挂组。"""
        result = pairing.pair(
            [
                self._record(0, "invoice", "30", remark_order_no="X1"),
                self._record(1, "payment", "54", order_no="X1"),
                self._record(2, "support", "54.00"),
                self._record(3, "support", "54.004"),
            ]
        )
        self.assertEqual(result["groups"], [[0, 1]])
        self.assertEqual([entry["id"] for entry in result["unmatched"]], [2, 3])

    def test_numbered_support_does_not_block_amount_uniqueness(self):
        """带单号的证明材料不参与金额唯一性：另一张同额材料仍自动挂组。"""
        result = pairing.pair(
            [
                self._record(0, "invoice", "30", remark_order_no="X1"),
                self._record(1, "payment", "54", order_no="X1"),
                self._record(2, "support", "54.00", order_no="20260101"),
                self._record(3, "support", "54.00"),
            ]
        )
        self.assertEqual(result["groups"], [[0, 1, 3]])
        self.assertEqual(
            result["unmatched"],
            [{"id": 2, "reason": "证明材料带平台单号或商户单号，请核对类型或加入对应组"}],
        )

    def test_support_attaches_to_solo_invoice_with_hint(self):
        """金额命中单边发票组：带 attach_to 提示，视图随单边组一起提交。"""
        result = pairing.pair(
            [
                self._record(0, "invoice", "100"),
                self._record(1, "support", "100.00"),
            ]
        )
        self.assertEqual(result["groups"], [])
        self.assertEqual(
            result["unmatched"],
            [
                {"id": 0, "reason": "找不到对应支付记录"},
                {
                    "id": 1,
                    "reason": "证明材料金额没有唯一对应的组，请加入对应组",
                    "attach_to": 0,
                },
            ],
        )

    def test_support_with_number_is_left_for_agent_reread(self):
        """带单号的证明材料可能误判为支付记录，不按金额自动挂组，留在未配对区待重读改判。"""
        result = pairing.pair(
            [
                self._record(0, "invoice", "54", remark_order_no="X1"),
                self._record(1, "payment", "54", order_no="X1"),
                self._record(2, "support", "54.00", order_no="20260101"),
            ]
        )
        self.assertEqual(result["groups"], [[0, 1]])
        self.assertEqual(
            result["unmatched"],
            [{"id": 2, "reason": "证明材料带平台单号或商户单号，请核对类型或加入对应组"}],
        )

    def test_support_without_amount_does_not_attach(self):
        result = pairing.pair(
            [
                self._record(0, "invoice", "100", remark_order_no="X1"),
                self._record(1, "payment", "100", order_no="X1"),
                self._record(2, "support"),
            ]
        )
        self.assertEqual(result["groups"], [[0, 1]])
        self.assertEqual(
            result["unmatched"],
            [{"id": 2, "reason": "证明材料金额没有唯一对应的组，请加入对应组"}],
        )

    def test_reclassified_support_pays_invoice_by_amount(self):
        """误判成证明材料的支付记录改判 payment 后与同额发票成组（issue 复现的 6 条记录）。"""
        result = pairing.pair(
            [
                self._record("pay15", "payment", "15.00", order_no="20261", merchant_no="M15"),
                self._record("pay28", "payment", "28.76", order_no="20262", merchant_no="M28"),
                self._record("inv15", "invoice", "15.00", invoice_no="I15"),
                self._record("trip15", "support", "15.00"),
                self._record("trip28", "order", "28.76"),
                self._record("inv28", "invoice", "28.76", invoice_no="I28"),
            ]
        )
        self.assertEqual(result["groups"], [["pay15", "inv15", "trip15"], ["pay28", "inv28"]])
        self.assertEqual([entry["id"] for entry in result["unmatched"]], ["trip28"])

    def test_item_record_goes_unmatched_with_hint(self):
        result = pairing.pair(
            [
                self._record(0, "invoice", "100", remark_order_no="X1"),
                self._record(1, "payment", "100", order_no="X1"),
                self._record(2, "item", "999"),
            ]
        )
        self.assertEqual(result["groups"], [[0, 1]])
        self.assertEqual(
            result["unmatched"],
            [
                {"id": 2, "reason": "实物图不参与自动配对，请加入对应组"},
            ],
        )

    def test_order_screenshot_attaches_to_payment_group_by_number(self):
        """订单截图按订单号挂进发票+支付组，金额不参与配平。"""
        result = pairing.pair(
            [
                self._record(0, "invoice", "100", remark_order_no="X1"),
                self._record(1, "payment", "100", order_no="X1"),
                self._record(2, "order", "999", order_no="X1"),
            ]
        )
        self.assertEqual(result["groups"], [[0, 1, 2]])
        self.assertEqual(result["unmatched"], [])

    def test_order_screenshot_attaches_to_solo_invoice_with_hint(self):
        """单边发票组：订单截图带 attach_to 提示，视图随单边组一起提交。"""
        result = pairing.pair(
            [
                self._record(0, "invoice", "100", remark_order_no="X1"),
                self._record(1, "order", order_no="X1"),
            ]
        )
        self.assertEqual(result["groups"], [])
        self.assertEqual(
            result["unmatched"],
            [
                {"id": 0, "reason": "找不到对应支付记录"},
                {"id": 1, "reason": "平台订单截图不参与金额配平，请加入对应组", "attach_to": 0},
            ],
        )

    def test_order_screenshot_hitting_two_groups_stays_unmatched(self):
        result = pairing.pair(
            [
                self._record(0, "invoice", "10", remark_order_no="A"),
                self._record(1, "payment", "10", order_no="A"),
                self._record(2, "invoice", "20", remark_order_no="B"),
                self._record(3, "payment", "20", merchant_no="B"),
                self._record(4, "order", order_no="A", merchant_no="B"),
            ]
        )
        self.assertEqual(result["groups"], [[0, 1], [2, 3]])
        self.assertEqual(
            result["unmatched"],
            [
                {"id": 4, "reason": "平台订单截图单号命中多个组，请手动加入对应组"},
            ],
        )

    def test_order_screenshot_without_match_goes_unmatched(self):
        result = pairing.pair([self._record(0, "order", "88", order_no="NOPE")])
        self.assertEqual(result["groups"], [])
        self.assertEqual(
            result["unmatched"],
            [
                {"id": 0, "reason": "平台订单截图不参与金额配平，请加入对应组"},
            ],
        )

    def test_order_screenshot_amount_not_counted_in_net(self):
        """订单截图金额只作参考：组内净额仍等于支付减退款。"""
        result = pairing.pair(
            [
                self._record(0, "invoice", "100", remark_order_no="X1"),
                self._record(1, "payment", "100", order_no="X1"),
                self._record(2, "order", "500", order_no="X1"),
            ]
        )
        self.assertEqual(result["groups"], [[0, 1, 2]])

    def test_all_unmatched_carry_reasons(self):
        result = pairing.pair(
            [
                self._record(0, "invoice", "10"),
                self._record(1, "payment", "99"),
                self._record(2, "unknown"),
            ]
        )
        self.assertEqual(
            result["unmatched"],
            [
                {"id": 0, "reason": "找不到对应支付记录"},
                {"id": 1, "reason": "找不到对应发票"},
                {"id": 2, "reason": "未能识别票据类型"},
            ],
        )


class DuplicatesTests(SimpleTestCase):
    """duplicates() 纯函数：本批次内疑似重复的可观察行为。"""

    @staticmethod
    def _record(rid, kind, **extra):
        record = {"id": rid, "kind": kind}
        record.update(extra)
        return record

    def test_identical_content_hash_is_duplicate(self):
        result = pairing.duplicates(
            [
                self._record(0, "invoice", file_hash="h1"),
                self._record(1, "invoice", file_hash="h1"),
            ]
        )
        self.assertEqual(
            result,
            {
                "summary": {"groups": 1, "files": 2},
                "groups": [{"ids": [0, 1], "evidence": [{"key": "file_hash", "value": "h1"}]}],
            },
        )

    def test_same_invoice_no_is_suspected_duplicate(self):
        result = pairing.duplicates(
            [
                self._record(0, "invoice", invoice_no="INV1"),
                self._record(1, "invoice", invoice_no="INV1"),
                self._record(2, "invoice", invoice_no="INV1"),
            ]
        )
        self.assertEqual(result["summary"], {"groups": 1, "files": 3})
        self.assertEqual(
            result["groups"],
            [
                {
                    "ids": [0, 1, 2],
                    "evidence": [{"key": "invoice_no", "value": "INV1"}],
                }
            ],
        )

    def test_same_payment_order_or_merchant_no_is_suspected_duplicate(self):
        result = pairing.duplicates(
            [
                self._record(0, "payment", order_no="O1"),
                self._record(1, "payment", order_no="O1"),
                self._record(2, "payment", merchant_no="M1"),
                self._record(3, "payment", merchant_no="M1"),
            ]
        )
        self.assertEqual(result["summary"], {"groups": 2, "files": 4})
        self.assertEqual(
            result["groups"],
            [
                {"ids": [0, 1], "evidence": [{"key": "order_no", "value": "O1"}]},
                {"ids": [2, 3], "evidence": [{"key": "merchant_no", "value": "M1"}]},
            ],
        )

    def test_equal_amounts_without_matching_no_are_not_duplicates(self):
        result = pairing.duplicates(
            [
                self._record(0, "invoice", amount=100, invoice_no="INV1"),
                self._record(1, "invoice", amount=100, invoice_no="INV2"),
                self._record(2, "payment", amount=100, order_no="O1"),
                self._record(3, "payment", amount=100, order_no="O2"),
            ]
        )
        self.assertEqual(result, {"summary": {"groups": 0, "files": 0}, "groups": []})

    def test_refund_sharing_payment_order_no_is_not_duplicate(self):
        result = pairing.duplicates(
            [
                self._record(0, "payment", order_no="O1"),
                self._record(1, "refund", order_no="O1"),
            ]
        )
        self.assertEqual(result["groups"], [])

    def test_invoice_remark_matching_payment_order_is_not_duplicate(self):
        result = pairing.duplicates(
            [
                self._record(0, "invoice", remark_order_no="O1"),
                self._record(1, "payment", order_no="O1"),
            ]
        )
        self.assertEqual(result["groups"], [])

    def test_cross_kind_identical_content_is_duplicate(self):
        result = pairing.duplicates(
            [
                self._record(0, "invoice", file_hash="h1"),
                self._record(1, "payment", file_hash="h1"),
            ]
        )
        self.assertEqual(
            result["groups"],
            [
                {"ids": [0, 1], "evidence": [{"key": "file_hash", "value": "h1"}]},
            ],
        )

    def test_evidence_is_transitive_and_keeps_every_hit(self):
        result = pairing.duplicates(
            [
                self._record(0, "invoice", file_hash="h1"),
                self._record(1, "invoice", file_hash="h1", invoice_no="INV1"),
                self._record(2, "invoice", invoice_no="INV1"),
            ]
        )
        self.assertEqual(
            result["groups"],
            [
                {
                    "ids": [0, 1, 2],
                    "evidence": [
                        {"key": "file_hash", "value": "h1"},
                        {"key": "invoice_no", "value": "INV1"},
                    ],
                }
            ],
        )

    def test_same_order_screenshot_number_is_suspected_duplicate(self):
        result = pairing.duplicates(
            [
                self._record(0, "order", order_no="O1"),
                self._record(1, "order", merchant_no="M1"),
                self._record(2, "order", order_no="O1"),
                self._record(3, "order", merchant_no="M1"),
            ]
        )
        self.assertEqual(result["summary"], {"groups": 2, "files": 4})
        self.assertEqual(
            result["groups"],
            [
                {"ids": [0, 2], "evidence": [{"key": "order_no", "value": "O1"}]},
                {"ids": [1, 3], "evidence": [{"key": "merchant_no", "value": "M1"}]},
            ],
        )

    def test_order_screenshot_sharing_payment_number_is_not_duplicate(self):
        result = pairing.duplicates(
            [
                self._record(0, "payment", order_no="O1"),
                self._record(1, "order", order_no="O1"),
            ]
        )
        self.assertEqual(result["groups"], [])

    def test_blank_evidence_fields_do_not_group(self):
        result = pairing.duplicates(
            [
                self._record(0, "invoice", file_hash="", invoice_no=""),
                self._record(1, "payment", order_no="", merchant_no=""),
            ]
        )
        self.assertEqual(result, {"summary": {"groups": 0, "files": 0}, "groups": []})


@override_settings(DEEPSEEK_API_KEY="test-key")
class VisionDetectTests(SimpleTestCase):
    """detect / group_suggest / field_suggest 的解析与降级行为。"""

    @staticmethod
    def _response(content):
        return {"choices": [{"message": {"content": content}}]}

    def test_detect_returns_kind_and_fields(self):
        content = json.dumps(
            {
                "kind": "payment",
                "amount": 12.5,
                "platform": "alipay",
                "order_no": ALIPAY_ORDER_NO,
                "merchant_no": "M123",
                "invoice_amount": None,
                "invoice_no": "",
                "remark_order_no": "",
                "buyer_name": "",
                "buyer_id": "",
                "items_summary": "",
            }
        )
        with mock.patch("core.vision._post", return_value=self._response(content)) as post:
            result = vision.detect(PNG_1X1, "p.png")
        self.assertTrue(post.called)
        self.assertEqual(result["kind"], "payment")
        self.assertEqual(result["amount"], 12.5)
        self.assertEqual(result["platform"], "alipay")
        self.assertEqual(result["order_no"], ALIPAY_ORDER_NO)
        self.assertEqual(result["_source"], "image")

    def test_detect_invoice_passes_items_summary(self):
        content = json.dumps(
            {
                "kind": "invoice",
                "invoice_amount": 100,
                "invoice_no": "INV1",
                "remark_order_no": "X1",
                "buyer_name": "示例大学",
                "buyer_id": "TAX1",
                "items_summary": "*信息技术服务*云存储",
                "amount": None,
                "platform": "unknown",
                "order_no": "",
                "merchant_no": "",
            }
        )
        with mock.patch("core.vision._post", return_value=self._response(content)):
            result = vision.detect(PNG_1X1, "i.png")
        self.assertEqual(result["kind"], "invoice")
        self.assertEqual(result["invoice_amount"], 100)
        self.assertEqual(result["items_summary"], "*信息技术服务*云存储")
        self.assertEqual(result["remark_order_no"], "X1")

    def test_detect_returns_transport_dates_and_places(self):
        """交通发票返回开票日期、出行日期与起终点，日期统一为 YYYY-MM-DD。"""
        content = json.dumps(
            {
                "kind": "invoice",
                "invoice_amount": 36.0,
                "invoice_no": "INV1",
                "remark_order_no": "",
                "buyer_name": "",
                "buyer_id": "",
                "items_summary": "客运服务费（特惠快车）",
                "amount": None,
                "platform": "unknown",
                "order_no": "",
                "merchant_no": "",
                "invoice_date": "2026-11-10",
                "travel_date": "2026/11/16",
                "paid_on": "",
                "departure": "校本部",
                "destination": "云岭机场",
            }
        )
        with mock.patch("core.vision._post", return_value=self._response(content)):
            result = vision.detect(PNG_1X1, "i.png")
        self.assertEqual(result["invoice_date"], "2026-11-10")
        self.assertEqual(result["travel_date"], "2026-11-16")
        self.assertEqual(result["paid_on"], "")
        self.assertEqual(result["departure"], "校本部")
        self.assertEqual(result["destination"], "云岭机场")

    def test_detect_payment_returns_transaction_date(self):
        """支付记录返回交易日期，中文日期格式归一为 YYYY-MM-DD。"""
        content = json.dumps(
            {
                "kind": "payment",
                "amount": 36.0,
                "platform": "alipay",
                "order_no": "",
                "merchant_no": "",
                "paid_on": "2026年11月16日",
                "departure": "校本部",
                "destination": "云岭机场",
            }
        )
        with mock.patch("core.vision._post", return_value=self._response(content)):
            result = vision.detect(PNG_1X1, "p.png")
        self.assertEqual(result["paid_on"], "2026-11-16")
        self.assertEqual(result["departure"], "校本部")
        self.assertEqual(result["destination"], "云岭机场")

    def test_detect_invalid_dates_become_empty(self):
        """非法日期归一为空串，不让异常冒泡成整张票据识别失败。"""
        content = json.dumps(
            {
                "kind": "invoice",
                "invoice_amount": 36.0,
                "invoice_no": "INV1",
                "invoice_date": "2026-13-01",
                "travel_date": "2026-02-30",
                "paid_on": "not a date",
            }
        )
        with mock.patch("core.vision._post", return_value=self._response(content)):
            result = vision.detect(PNG_1X1, "i.png")
        self.assertEqual(result["invoice_date"], "")
        self.assertEqual(result["travel_date"], "")
        self.assertEqual(result["paid_on"], "")

    def test_detect_item_without_text_is_kept(self):
        content = json.dumps(
            {
                "kind": "item",
                "items_summary": "",
                "amount": None,
                "platform": "unknown",
                "order_no": "",
                "merchant_no": "",
                "invoice_amount": None,
                "invoice_no": "",
                "remark_order_no": "",
                "buyer_name": "",
                "buyer_id": "",
                "handwritten_notes": "",
            }
        )
        with mock.patch("core.vision._post", return_value=self._response(content)):
            result = vision.detect(PNG_1X1, "photo.png")
        self.assertEqual(result["kind"], "item")
        self.assertEqual(result["items_summary"], "")
        self.assertEqual(result["_source"], "image")

    def test_prefill_item_returns_only_summary(self):
        content = json.dumps({"items_summary": "商品与包装盒"})
        with mock.patch("core.vision._post", return_value=self._response(content)):
            result = vision.prefill(PNG_1X1, "photo.png", "item")
        self.assertEqual(result, {"items_summary": "商品与包装盒", "_source": "image"})

    def test_prefill_pdf_low_text_renders_page_to_image(self):
        """PDF 文本不足门槛时逐页渲染成图走视觉接口。"""
        buf = BytesIO()
        c = pdf_canvas.Canvas(buf)
        c.setFont(stamping.CJK_FONT, 10)
        c.drawString(72, 700, "短文本")
        c.showPage()
        c.save()
        content = json.dumps({"amount": 10, "order_no": "", "merchant_no": ""})
        with mock.patch("core.vision._post", return_value=self._response(content)) as post:
            result = vision.prefill(buf.getvalue(), "p.pdf", "payment")
        self.assertEqual(result["_source"], "image")
        self.assertIn("image_url", json.dumps(post.call_args[0][0]["messages"][0]["content"]))

    def test_concurrent_pdf_parsing_returns_results_without_failures(self):
        """多线程同时解析同一个 PDF 时不出现解析失败（PDFium 全局锁回归）。"""
        buf = BytesIO()
        c = pdf_canvas.Canvas(buf)
        c.setFont(stamping.CJK_FONT, 10)
        c.drawString(72, 700, "并发解析测试")
        c.showPage()
        c.save()
        pdf = buf.getvalue()
        content = json.dumps({"amount": 10, "order_no": "", "merchant_no": ""})
        start = Barrier(5)
        results = []
        errors = []

        def worker():
            try:
                start.wait(timeout=10)
                for _ in range(4):
                    results.append(vision.prefill(pdf, "p.pdf", "payment"))
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        with mock.patch("core.vision._post", return_value=self._response(content)):
            threads = [Thread(target=worker) for _ in range(5)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
        self.assertEqual(errors, [])
        self.assertEqual(len(results), 20)
        self.assertTrue(all(result.get("_source") == "image" for result in results))

    def test_concurrent_pdf_parsing_does_not_serialize_model_calls(self):
        """PDFium 锁不覆盖模型请求，多个线程能同时进入 _post。"""
        buf = BytesIO()
        c = pdf_canvas.Canvas(buf)
        c.setFont(stamping.CJK_FONT, 10)
        c.drawString(72, 700, "并发解析测试")
        c.showPage()
        c.save()
        pdf = buf.getvalue()
        response = self._response(json.dumps({"amount": 10, "order_no": "", "merchant_no": ""}))
        entered = Barrier(5)
        results = []
        errors = []

        def fake_post(payload):
            entered.wait(timeout=5)
            return response

        def worker():
            try:
                results.append(vision.prefill(pdf, "p.pdf", "payment"))
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        with mock.patch("core.vision._post", side_effect=fake_post):
            threads = [Thread(target=worker) for _ in range(5)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
        self.assertEqual(errors, [])
        self.assertEqual(len(results), 5)
        self.assertTrue(all(result.get("_source") == "image" for result in results))

    def test_detect_order_screenshot_returns_fields(self):
        content = json.dumps(
            {
                "kind": "order",
                "amount": 1096.5,
                "platform": "other",
                "order_no": "3123456789012",
                "merchant_no": "JD-M1",
                "items_summary": "京东 机械硬盘 4TB",
                "invoice_amount": None,
                "invoice_no": "",
                "remark_order_no": "",
                "buyer_name": "",
                "buyer_id": "",
            }
        )
        with mock.patch("core.vision._post", return_value=self._response(content)):
            result = vision.detect(PNG_1X1, "order.png")
        self.assertEqual(result["kind"], "order")
        self.assertEqual(result["amount"], 1096.5)
        self.assertEqual(result["order_no"], "3123456789012")
        self.assertEqual(result["merchant_no"], "JD-M1")
        self.assertEqual(result["items_summary"], "京东 机械硬盘 4TB")
        self.assertEqual(result["_source"], "image")

    def test_detect_support_with_payment_numbers_becomes_payment(self):
        """支付记录偶发判成证明材料：带金额与平台单号时按支付记录返回。"""
        content = json.dumps(
            {
                "kind": "support",
                "amount": 15.0,
                "platform": "alipay",
                "order_no": ALIPAY_ORDER_NO,
                "merchant_no": "M15",
                "items_summary": "特惠快车打车",
                "invoice_amount": None,
                "invoice_no": "",
                "remark_order_no": "",
                "buyer_name": "",
                "buyer_id": "",
                "handwritten_notes": "",
            }
        )
        with mock.patch("core.vision._post", return_value=self._response(content)):
            result = vision.detect(PNG_1X1, "pay.png")
        self.assertEqual(result["kind"], "payment")
        self.assertEqual(result["amount"], 15.0)
        self.assertEqual(result["order_no"], ALIPAY_ORDER_NO)
        self.assertEqual(result["merchant_no"], "M15")

    def test_detect_reconciled_support_reports_source_kind(self):
        """改判时响应带改判来源与可改回的提示。"""
        content = json.dumps(
            {
                "kind": "support",
                "amount": 15.0,
                "platform": "alipay",
                "order_no": ALIPAY_ORDER_NO,
                "merchant_no": "M15",
                "items_summary": "特惠快车打车",
                "invoice_amount": None,
                "invoice_no": "",
                "remark_order_no": "",
                "buyer_name": "",
                "buyer_id": "",
                "handwritten_notes": "",
            }
        )
        with mock.patch("core.vision._post", return_value=self._response(content)):
            result = vision.detect(PNG_1X1, "pay.png")
        self.assertEqual(result["kind_corrected_from"], "support")
        self.assertTrue(result["needs_review"])
        self.assertIn("可改回", result["review_reason"])

    def _detect_with(self, **fields):
        base = {
            "kind": "invoice",
            "invoice_amount": None,
            "invoice_no": "",
            "remark_order_no": "",
            "buyer_name": "",
            "buyer_id": "",
            "items_summary": "文具",
            "amount": None,
            "platform": "unknown",
            "order_no": "",
            "merchant_no": "",
            "handwritten_notes": "",
        }
        base.update(fields)
        content = json.dumps(base)
        with mock.patch("core.vision._post", return_value=self._response(content)):
            return vision.detect(PNG_1X1, "f.png")

    def test_detect_complete_invoice_is_not_flagged(self):
        result = self._detect_with(invoice_amount=100, invoice_no="INV1")
        self.assertFalse(result["needs_review"])
        self.assertNotIn("review_reason", result)

    def test_detect_invoice_missing_number_is_flagged(self):
        result = self._detect_with(invoice_amount=100)
        self.assertTrue(result["needs_review"])
        self.assertIn("发票号码", result["review_reason"])

    def test_detect_payment_missing_numbers_is_flagged(self):
        result = self._detect_with(kind="payment", amount=12.5)
        self.assertTrue(result["needs_review"])
        self.assertIn("平台单号或商户单号", result["review_reason"])

    def test_prefill_transfer_uses_transfer_prompt(self):
        content = json.dumps(
            {"amount": 100.0, "paid_on": "2026-10-01", "items_summary": "付供应商"}
        )
        with mock.patch("core.vision._post", return_value=self._response(content)) as post:
            result = vision.prefill(PNG_1X1, "t.png", "transfer")
        prompt = post.call_args[0][0]["messages"][0]["content"][-1]["text"]
        self.assertIn("对公转账凭证", prompt)
        self.assertEqual(result["amount"], 100.0)
        self.assertEqual(result["items_summary"], "付供应商")

    def test_detect_unknown_kind_is_flagged(self):
        result = self._detect_with(kind="unknown", amount=12.5)
        self.assertTrue(result["needs_review"])
        self.assertIn("未能识别票据类型", result["review_reason"])

    def test_detect_unrecognized_type_without_fields_is_flagged(self):
        result = self._detect_with(kind="unknown", items_summary="")
        self.assertEqual(result["kind"], "unknown")
        self.assertTrue(result["needs_review"])
        self.assertIn("未能识别票据类型", result["review_reason"])

    def test_detect_repairs_wechat_number_with_extra_zero(self):
        """微信交易单号零串多读一位时纠正为 28 位，并标存疑提示核对。"""
        result = self._detect_with(
            kind="payment",
            amount=138.0,
            platform="wechat",
            order_no="45000000404202611209371126968",
            merchant_no="20261120TqFxs5KRPN44",
        )
        self.assertEqual(result["order_no"], "4500000404202611209371126968")
        self.assertTrue(result["needs_review"])
        self.assertIn("已按格式纠正，请核对", result["review_reason"])
        self.assertNotIn("未识别到平台单号", result["review_reason"])

    def test_detect_keeps_ambiguous_number(self):
        """删除候选不唯一时不动原值，改按单号格式不符判存疑交人工核对。"""
        ambiguous = "45000000" + "123" + "20261120" + "1100223344"
        result = self._detect_with(
            kind="payment", amount=138.0, platform="wechat", order_no=ambiguous
        )
        self.assertEqual(result["order_no"], ambiguous)
        self.assertNotIn("order_no_repaired", result)
        self.assertTrue(result["needs_review"])
        self.assertIn("平台单号格式不符", result["review_reason"])

    def test_detect_payment_wrapped_order_no_is_flagged(self):
        """折行处少读一位的 27 位微信单号不合任何平台格式，标存疑交人工核对。"""
        result = self._detect_with(
            kind="payment",
            amount=51.5,
            platform="wechat",
            order_no="420000326720261203667052125",
            merchant_no="1012747626120309070901673",
        )
        self.assertEqual(result["order_no"], "420000326720261203667052125")
        self.assertTrue(result["needs_review"])
        self.assertIn("可能折行少读", result["review_reason"])

    def test_detect_order_non_platform_number_is_not_flagged(self):
        """平台订单截图的单号可能不在格式表里，格式不符只对支付记录判存疑。"""
        result = self._detect_with(kind="order", order_no="1234567890123456789")
        self.assertFalse(result["needs_review"])

    def test_prefill_repairs_wechat_number_with_extra_zero(self):
        content = json.dumps(
            {
                "amount": 138.0,
                "platform": "wechat",
                "order_no": "45000000404202611209371126968",
                "merchant_no": "20261120TqFxs5KRPN44",
                "paid_on": "2026-11-20",
                "departure": "",
                "destination": "",
            }
        )
        with mock.patch("core.vision._post", return_value=self._response(content)):
            result = vision.prefill(PNG_1X1, "pay.png", "payment")
        self.assertEqual(result["order_no"], "4500000404202611209371126968")
        self.assertEqual(result["merchant_no"], "20261120TqFxs5KRPN44")
        # 显式类型的回填不带类型判定，纠正过单号时单独带核对提示
        self.assertTrue(result["needs_review"])
        self.assertIn("已按格式纠正，请核对", result["review_reason"])

    def test_prefill_keeps_valid_number_without_review_flag(self):
        content = json.dumps(
            {
                "amount": 138.0,
                "platform": "wechat",
                "order_no": "4500000404202611209371126968",
                "merchant_no": "20261120TqFxs5KRPN44",
                "paid_on": "2026-11-20",
                "departure": "",
                "destination": "",
            }
        )
        with mock.patch("core.vision._post", return_value=self._response(content)):
            result = vision.prefill(PNG_1X1, "pay.png", "payment")
        self.assertEqual(result["order_no"], "4500000404202611209371126968")
        self.assertNotIn("needs_review", result)

    def test_prefill_payment_wrapped_order_no_is_flagged(self):
        """侧边栏按指定类型回填时，拆行少读一位的单号同样带核对提示。"""
        content = json.dumps(
            {
                "amount": 51.5,
                "platform": "wechat",
                "order_no": "420000326720261203667052125",
                "merchant_no": "1012747626120309070901673",
                "paid_on": "2026-12-03",
                "departure": "",
                "destination": "",
            }
        )
        with mock.patch("core.vision._post", return_value=self._response(content)):
            result = vision.prefill(PNG_1X1, "pay.png", "payment")
        self.assertEqual(result["order_no"], "420000326720261203667052125")
        self.assertTrue(result["needs_review"])
        self.assertIn("可能折行少读", result["review_reason"])

    def test_detect_order_missing_number_is_flagged(self):
        result = self._detect_with(kind="order", amount=99.0)
        self.assertTrue(result["needs_review"])
        self.assertIn("订单号或商户单号", result["review_reason"])

    def test_detect_refund_missing_amount_is_flagged(self):
        result = self._detect_with(kind="refund", order_no=ALIPAY_ORDER_NO)
        self.assertTrue(result["needs_review"])
        self.assertIn("未识别到金额", result["review_reason"])

    def test_detect_item_is_not_flagged(self):
        result = self._detect_with(kind="item", items_summary="硬盘实物")
        self.assertFalse(result["needs_review"])

    def test_detect_merged_pdf_pages_fill_amount_and_number(self):
        """多页 PDF 一页给金额、一页给单号，合并后的证明材料按支付记录改判。"""
        buf = BytesIO()
        c = pdf_canvas.Canvas(buf)
        for index in range(2):
            c.setFont(stamping.CJK_FONT, 10)
            c.drawString(72, 700, f"第 {index + 1} 页")
            c.showPage()
        c.save()
        pages = [
            {
                "kind": "support",
                "amount": 15.0,
                "order_no": "",
                "merchant_no": "",
                "items_summary": "特惠快车打车",
            },
            {
                "kind": "support",
                "amount": None,
                "order_no": ALIPAY_ORDER_NO,
                "merchant_no": "",
                "items_summary": "",
            },
        ]
        with mock.patch(
            "core.vision._post",
            side_effect=[self._response(json.dumps(page)) for page in pages],
        ):
            result = vision.detect(buf.getvalue(), "pay.pdf")
        self.assertEqual(result["kind"], "payment")
        self.assertEqual(result["kind_corrected_from"], "support")
        self.assertTrue(result["needs_review"])

    def test_detect_order_without_amount_is_not_flagged(self):
        """平台订单截图金额选填，有单号就不判存疑。"""
        result = self._detect_with(kind="order", order_no=ALIPAY_ORDER_NO)
        self.assertFalse(result["needs_review"])

    def test_detect_support_without_amount_is_not_flagged(self):
        """证明材料金额选填，没有金额也不判存疑。"""
        result = self._detect_with(kind="support", items_summary="转账回单")
        self.assertFalse(result["needs_review"])

    def test_detect_support_amount_without_number_is_not_flagged(self):
        """行程单带金额、没有平台支付单号是证明材料的常态，不按类型边界提示。"""
        result = self._detect_with(kind="support", amount=15.0, items_summary="滴滴行程单")
        self.assertEqual(result["kind"], "support")
        self.assertEqual(result["amount"], 15.0)
        self.assertFalse(result["needs_review"])
        self.assertNotIn("review_reason", result)

    def test_detect_merged_pdf_ignores_unrecognized_page_amount(self):
        """未识别页的金额不计入支付记录合计，避免重复拍摄算两次。"""
        buf = BytesIO()
        c = pdf_canvas.Canvas(buf)
        for index in range(2):
            c.setFont(stamping.CJK_FONT, 10)
            c.drawString(72, 700, f"第 {index + 1} 页")
            c.showPage()
        c.save()
        pages = [
            {"kind": "unknown", "amount": 100.0},
            {"kind": "payment", "amount": 30.0, "order_no": ALIPAY_ORDER_NO},
        ]
        with mock.patch(
            "core.vision._post",
            side_effect=[self._response(json.dumps(page)) for page in pages],
        ):
            result = vision.detect(buf.getvalue(), "bill.pdf")
        self.assertEqual(result["kind"], "payment")
        self.assertEqual(result["amount"], 30.0)

    def test_detect_merged_pdf_sums_corrected_payment_pages(self):
        """多页合并后才凑齐金额与单号时，改判为支付记录仍合计各页金额。"""
        buf = BytesIO()
        c = pdf_canvas.Canvas(buf)
        for index in range(3):
            c.setFont(stamping.CJK_FONT, 10)
            c.drawString(72, 700, f"第 {index + 1} 页")
            c.showPage()
        c.save()
        pages = [
            {"kind": "support", "amount": 100.0, "items_summary": "第一批"},
            {"kind": "support", "amount": 50.0},
            {"kind": "support", "order_no": ALIPAY_ORDER_NO},
        ]
        with mock.patch(
            "core.vision._post",
            side_effect=[self._response(json.dumps(page)) for page in pages],
        ):
            result = vision.detect(buf.getvalue(), "bill.pdf")
        self.assertEqual(result["kind"], "payment")
        self.assertEqual(result["kind_corrected_from"], "support")
        self.assertEqual(result["amount"], 150.0)

    def test_detect_merged_pdf_keeps_pages_reconciled_to_payment(self):
        """一页单独可改判为支付记录时，同账单其余证明材料页的金额仍参与合并。"""
        buf = BytesIO()
        c = pdf_canvas.Canvas(buf)
        for index in range(3):
            c.setFont(stamping.CJK_FONT, 10)
            c.drawString(72, 700, f"第 {index + 1} 页")
            c.showPage()
        c.save()
        pages = [
            {"kind": "support", "amount": 100.0},
            {"kind": "support", "amount": 50.0, "order_no": ALIPAY_ORDER_NO},
            {"kind": "support", "amount": 10.0},
        ]
        with mock.patch(
            "core.vision._post",
            side_effect=[self._response(json.dumps(page)) for page in pages],
        ):
            result = vision.detect(buf.getvalue(), "bill.pdf")
        self.assertEqual(result["kind"], "payment")
        self.assertEqual(result["amount"], 160.0)
        self.assertEqual(result["order_no"], ALIPAY_ORDER_NO)
        self.assertEqual(result["kind_corrected_from"], "support")
        self.assertIn("可改回", result["review_reason"])

    def test_detect_merged_pdf_corrects_when_amount_on_later_page(self):
        """单号在首页、金额在后页时同样改判为支付记录，合计金额不丢。"""
        buf = BytesIO()
        c = pdf_canvas.Canvas(buf)
        for index in range(2):
            c.setFont(stamping.CJK_FONT, 10)
            c.drawString(72, 700, f"第 {index + 1} 页")
            c.showPage()
        c.save()
        pages = [
            {"kind": "support", "order_no": ALIPAY_ORDER_NO},
            {"kind": "support", "amount": 100.0},
        ]
        with mock.patch(
            "core.vision._post",
            side_effect=[self._response(json.dumps(page)) for page in pages],
        ):
            result = vision.detect(buf.getvalue(), "bill.pdf")
        self.assertEqual(result["kind"], "payment")
        self.assertEqual(result["kind_corrected_from"], "support")
        self.assertEqual(result["amount"], 100.0)

    def test_detect_merged_pdf_ignores_unrecognized_page_fields(self):
        """未识别页的同名单号不覆盖已判类型页的字段。"""
        buf = BytesIO()
        c = pdf_canvas.Canvas(buf)
        for index in range(2):
            c.setFont(stamping.CJK_FONT, 10)
            c.drawString(72, 700, f"第 {index + 1} 页")
            c.showPage()
        c.save()
        pages = [
            {"kind": "unknown", "order_no": "OTHER-NO", "invoice_no": "OTHER-INV"},
            {"kind": "payment", "amount": 30.0, "order_no": ALIPAY_ORDER_NO},
        ]
        with mock.patch(
            "core.vision._post",
            side_effect=[self._response(json.dumps(page)) for page in pages],
        ):
            result = vision.detect(buf.getvalue(), "bill.pdf")
        self.assertEqual(result["kind"], "payment")
        self.assertEqual(result["order_no"], ALIPAY_ORDER_NO)
        self.assertEqual(result.get("invoice_no"), "")

    def test_detect_merged_pdf_conflicting_kinds_flags_split(self):
        """多页判出不同有效类型时不再退回首页，标未识别并提示拆页（#177）。"""
        buf = BytesIO()
        c = pdf_canvas.Canvas(buf)
        for index in range(3):
            c.setFont(stamping.CJK_FONT, 10)
            c.drawString(72, 700, f"第 {index + 1} 页")
            c.showPage()
        c.save()
        pages = [
            {"kind": "unknown"},
            {"kind": "invoice", "invoice_amount": 10.0, "invoice_no": "INV1"},
            {"kind": "payment", "amount": 10.0, "order_no": ALIPAY_ORDER_NO},
        ]
        with mock.patch(
            "core.vision._post",
            side_effect=[self._response(json.dumps(page)) for page in pages],
        ):
            result = vision.detect(buf.getvalue(), "mixed.pdf")
        self.assertEqual(result["kind"], "unknown")
        self.assertTrue(result["needs_review"])
        self.assertIn("请拆分后分别上传", result["review_reason"])

    def test_detect_merged_pdf_skips_unrecognized_first_page(self):
        """首页判不出类型时按后续页的类型合并，不被未识别页拖成未识别。"""
        buf = BytesIO()
        c = pdf_canvas.Canvas(buf)
        for index in range(2):
            c.setFont(stamping.CJK_FONT, 10)
            c.drawString(72, 700, f"第 {index + 1} 页")
            c.showPage()
        c.save()
        pages = [
            {
                "kind": "unknown",
                "amount": None,
                "order_no": "",
                "merchant_no": "",
                "invoice_amount": None,
                "invoice_no": "",
            },
            {
                "kind": "invoice",
                "invoice_amount": 88.0,
                "invoice_no": "INV1",
                "order_no": "",
                "merchant_no": "",
            },
        ]
        with mock.patch(
            "core.vision._post",
            side_effect=[self._response(json.dumps(page)) for page in pages],
        ):
            result = vision.detect(buf.getvalue(), "scan.pdf")
        self.assertEqual(result["kind"], "invoice")
        self.assertEqual(result["invoice_no"], "INV1")
        self.assertFalse(result["needs_review"])

    def test_detect_pdf_text_without_verdict_falls_back_to_image(self):
        """文本层判不出类型时仍逐页渲染成图重试，不把未识别结论当成文本识别结果。"""
        buf = BytesIO()
        c = pdf_canvas.Canvas(buf)
        c.setFont(stamping.CJK_FONT, 10)
        c.drawString(36, 60, "腾讯云发票 发票金额 99.00元 发票号码 26117000009900000001 " * 2)
        c.showPage()
        c.save()
        unknown = {"kind": "unknown", "amount": None, "invoice_amount": None}
        invoice = {
            "kind": "invoice",
            "invoice_amount": 99.0,
            "invoice_no": "26117000009900000001",
        }
        with mock.patch(
            "core.vision._post",
            side_effect=[self._response(json.dumps(unknown)), self._response(json.dumps(invoice))],
        ):
            result = vision.detect(buf.getvalue(), "invoice.pdf")
        self.assertEqual(result["_source"], "image")
        self.assertEqual(result["kind"], "invoice")
        self.assertEqual(result["invoice_no"], "26117000009900000001")

    @staticmethod
    def _two_page_pdf(first_page_text, second_page_text=""):
        buf = BytesIO()
        c = pdf_canvas.Canvas(buf)
        if first_page_text:
            c.setFont(stamping.CJK_FONT, 10)
            c.drawString(36, 700, first_page_text)
        c.showPage()
        if second_page_text:
            c.setFont(stamping.CJK_FONT, 10)
            c.drawString(36, 700, second_page_text)
        c.showPage()
        c.save()
        return buf.getvalue()

    def test_detect_mixed_pdf_routes_each_page(self):
        """文本页走文本接口、扫描页渲染成图，混合文档两页都处理（#177）。"""
        first = {"kind": "invoice", "invoice_amount": 100.0, "invoice_no": "INV1"}
        second = {"kind": "invoice", "invoice_amount": 200.0, "invoice_no": "INV2"}
        data = self._two_page_pdf(
            "发票 发票金额 100.00元 发票号码 INV1 开票日期 2026年11月20日 备注-orders " * 2,
            "第 二 页 扫 描",
        )
        with mock.patch(
            "core.vision._post",
            side_effect=[self._response(json.dumps(first)), self._response(json.dumps(second))],
        ) as post:
            result = vision.detect(data, "mixed.pdf")
        calls = post.call_args_list
        self.assertEqual(len(calls), 2)
        first_parts = calls[0][0][0]["messages"][0]["content"]
        self.assertIn("本页提取的文本内容", first_parts[0]["text"])
        self.assertNotIn("image_url", json.dumps(first_parts))
        self.assertIn("image_url", json.dumps(calls[1][0][0]["messages"][0]["content"]))
        self.assertEqual(result["kind"], "invoice")
        self.assertEqual(result["invoice_no"], "INV1")
        self.assertTrue(result["needs_review"])
        self.assertIn("多张不同发票", result["review_reason"])
        self.assertIn("INV2", result["review_reason"])

    def test_detect_invoice_pages_without_numbers_but_different_amounts_flagged(self):
        """发票页都读不到号码且金额不同时同样提示拆页（#177）。"""
        first = {"kind": "invoice", "invoice_amount": 100.0, "invoice_no": ""}
        second = {"kind": "invoice", "invoice_amount": 200.0, "invoice_no": ""}
        data = self._two_page_pdf(
            "发票 发票金额 100.00元 开票日期 2026年11月20日",
            "发票 发票金额 200.00元",
        )
        with mock.patch(
            "core.vision._post",
            side_effect=[self._response(json.dumps(first)), self._response(json.dumps(second))],
        ):
            result = vision.detect(data, "two.pdf")
        self.assertTrue(result["needs_review"])
        self.assertIn("金额不同", result["review_reason"])

    def test_merge_all_unknown_pages_not_flagged_as_split(self):
        """全部页判不出类型时按未识别返回，不误报多种票据类型拆页（#177）。"""
        pages = [
            {"kind": "unknown", "amount": None, "order_no": ""},
            {"kind": "unknown", "amount": None, "order_no": ""},
        ]
        merged = vision._merge_page_results(pages)
        self.assertEqual(merged["kind"], "unknown")
        self.assertNotIn("拆分", merged.get("review_reason") or "")

    def test_merge_single_invoice_page_with_two_amount_fields_not_flagged(self):
        """单页发票的 amount 与 invoice_amount 并存不算多张发票（#177）。"""
        pages = [
            {
                "kind": "invoice",
                "amount": 90.0,
                "invoice_amount": 100.0,
                "invoice_no": "INV1",
            }
        ]
        merged = vision._merge_page_results(pages)
        self.assertNotIn("needs_review", merged)
        self.assertNotIn("review_reason", merged)

    def test_detect_repeated_print_same_number_not_flagged(self):
        """同一张发票重复打印：号码相同则正常合并，不提示拆页。"""
        number = "26117000009900000001"
        page = {"kind": "invoice", "invoice_amount": 99.0, "invoice_no": number}
        data = self._two_page_pdf(
            f"发票 发票金额 99.00元 发票号码 {number}",
            f"发票 发票金额 99.00元 发票号码 {number}",
        )
        with mock.patch(
            "core.vision._post",
            side_effect=[self._response(json.dumps(page)), self._response(json.dumps(page))],
        ):
            result = vision.detect(data, "dup.pdf")
        self.assertEqual(result["kind"], "invoice")
        self.assertFalse(result["needs_review"])
        self.assertEqual(result["invoice_no"], number)

    def test_detect_dirty_header_opens_via_truncation(self):
        """PDFium 打不开的脏头文件在第一个 %PDF- 处截断后重试（#177）。"""
        buf = BytesIO()
        c = pdf_canvas.Canvas(buf)
        c.setFont(stamping.CJK_FONT, 10)
        c.drawString(36, 60, "发票 发票金额 99.00元 发票号码 26117000009900000001 " * 2)
        c.showPage()
        c.save()
        invoice = {"kind": "invoice", "invoice_amount": 99.0, "invoice_no": "26117000009900000001"}
        real_open = pdfium.PdfDocument
        attempts = {"count": 0}

        def flaky_open(data):
            attempts["count"] += 1
            if attempts["count"] == 1:
                raise pdfium.PdfiumError("Data format error")
            return real_open(data)

        with (
            mock.patch("core.vision.pdfium.PdfDocument", side_effect=flaky_open),
            mock.patch("core.vision._post", return_value=self._response(json.dumps(invoice))),
        ):
            result = vision.detect(b"garbage" + buf.getvalue(), "dirty.pdf")
        self.assertEqual(attempts["count"], 2)
        self.assertEqual(result["kind"], "invoice")
        self.assertEqual(result["invoice_amount"], 99.0)

    def test_detect_unopenable_pdf_reports_actionable_error(self):
        """PDFium 与 pypdf 都打不开时返回未识别记录并给可操作文案（#177）。"""
        result = vision.detect(PNG_1X1, "broken.pdf")
        self.assertEqual(result["kind"], "unknown")
        self.assertTrue(result["needs_review"])
        self.assertIn("无法解析 PDF", result["review_reason"])

    def test_detect_pypdf_fallback_recognizes_text(self):
        """PDFium 打不开但 pypdf 能提取文本时按文本识别，不静默失败（#177）。"""
        buf = BytesIO()
        c = pdf_canvas.Canvas(buf)
        c.setFont("Helvetica", 10)
        c.drawString(36, 700, "INVOICE amount 99.00 number 26117000009900000001 " * 2)
        c.showPage()
        c.save()
        invoice = {"kind": "invoice", "invoice_amount": 99.0, "invoice_no": "26117000009900000001"}
        with (
            mock.patch(
                "core.vision.pdfium.PdfDocument",
                side_effect=pdfium.PdfiumError("Data format error"),
            ),
            mock.patch("core.vision._post", return_value=self._response(json.dumps(invoice))),
        ):
            result = vision.detect(buf.getvalue(), "fallback.pdf")
        self.assertEqual(result["kind"], "invoice")
        self.assertEqual(result["_source"], "text")

    def test_detect_page_limit_reports_split_hint(self):
        """超过页数上限时明确提示拆分，不发起模型调用（#177）。"""
        buf = BytesIO()
        c = pdf_canvas.Canvas(buf)
        for _ in range(vision.PDF_MAX_PAGES + 1):
            c.setFont(stamping.CJK_FONT, 10)
            c.drawString(36, 700, "发票 发票金额 1.00元")
            c.showPage()
        c.save()
        with mock.patch("core.vision._post") as post:
            result = vision.detect(buf.getvalue(), "many.pdf")
        self.assertFalse(post.called)
        self.assertEqual(result["kind"], "unknown")
        self.assertIn("页上限", result["review_reason"])

    def test_detect_text_limit_reports_split_hint(self):
        """超过文本量上限时明确提示拆分，不再发起模型调用（#177）。"""
        over_limit = ["字"] * (vision.PDF_TEXT_MAX_CHARS + 1)
        with (
            mock.patch.object(vision, "_open_pdf", return_value=(None, ["".join(over_limit)])),
            mock.patch("core.vision._post") as post,
        ):
            result = vision.detect(b"%PDF-1.4 stub", "long.pdf")
        self.assertFalse(post.called)
        self.assertEqual(result["kind"], "unknown")
        self.assertIn("文本量", result["review_reason"])

    def test_detect_support_platform_number_without_amount_is_boundary_material(self):
        """证明材料只有平台单号、没有金额，可能是漏读金额的支付记录，判存疑。"""
        result = self._detect_with(kind="support", order_no=ALIPAY_ORDER_NO)
        self.assertEqual(result["kind"], "support")
        self.assertTrue(result["needs_review"])
        self.assertIn("类型边界", result["review_reason"])

    def test_detect_support_merchant_number_without_amount_is_boundary_material(self):
        """商户单号同样把证明材料推向支付记录边界，判存疑。"""
        result = self._detect_with(kind="support", merchant_no="M15")
        self.assertEqual(result["kind"], "support")
        self.assertTrue(result["needs_review"])
        self.assertIn("类型边界", result["review_reason"])

    def test_prefill_support_keeps_user_choice(self):
        """用户显式按证明材料重识别时不改判类型。"""
        content = json.dumps({"amount": 15.0, "items_summary": "支付记录"})
        with mock.patch("core.vision._post", return_value=self._response(content)):
            result = vision.prefill(PNG_1X1, "pay.png", "support")
        self.assertEqual(
            result,
            {
                "amount": 15.0,
                "travel_date": "",
                "departure": "",
                "destination": "",
                "items_summary": "支付记录",
                "_source": "image",
            },
        )

    def test_prefill_order_keeps_merchant_no_without_amount(self):
        content = json.dumps(
            {
                "amount": None,
                "platform": "other",
                "order_no": "",
                "merchant_no": "JD-M1",
                "items_summary": "",
            }
        )
        with mock.patch("core.vision._post", return_value=self._response(content)):
            result = vision.prefill(PNG_1X1, "order.png", "order")
        self.assertEqual(result["merchant_no"], "JD-M1")
        self.assertEqual(result["order_no"], "")
        self.assertIsNone(result["amount"])

    def test_prefill_order_with_all_blank_fields_returns_empty(self):
        content = json.dumps(
            {
                "amount": None,
                "platform": "unknown",
                "order_no": "",
                "merchant_no": "",
                "items_summary": "",
            }
        )
        with mock.patch("core.vision._post", return_value=self._response(content)):
            self.assertEqual(vision.prefill(PNG_1X1, "order.png", "order"), {})

    def test_reread_drops_unrecognized_verdict(self):
        """重读判不出类型时当作没有结果，不把已识别的类型改成未识别。"""
        content = json.dumps({"kind": "unknown", "amount": 12.5, "invoice_amount": None})
        with mock.patch("core.vision._post", return_value=self._response(content)):
            self.assertEqual(vision.reread(PNG_1X1, "pay.png", "核对单号"), {})

    def test_detect_garbage_returns_empty(self):
        with mock.patch("core.vision._post", return_value=self._response("not json")):
            self.assertEqual(vision.detect(PNG_1X1, "p.png"), {})

    def test_detect_unconfigured_returns_empty(self):
        with (
            override_settings(DEEPSEEK_API_KEY=""),
            mock.patch("core.vision._post") as post,
        ):
            self.assertEqual(vision.detect(PNG_1X1, "p.png"), {})
        self.assertFalse(post.called)

    def test_detect_routes_by_pdf_magic_without_extension(self):
        """腾讯云发票文件名超长被截断丢 .pdf 后缀、头部带脏字节：按 %PDF- 魔数走文本路径。"""
        buf = BytesIO()
        c = pdf_canvas.Canvas(buf)
        c.setFont(stamping.CJK_FONT, 10)
        c.drawString(36, 60, "腾讯云发票 发票金额 99.00元 发票号码 26117000009900000001 " * 2)
        c.showPage()
        c.save()
        data = b"0okok" + buf.getvalue()  # 复刻线上脏头
        content = json.dumps(
            {
                "kind": "invoice",
                "invoice_amount": 99.00,
                "invoice_no": "26117000009900000001",
                "remark_order_no": "",
                "buyer_name": "",
                "buyer_id": "",
                "items_summary": "腾讯云 轻量应用服务器",
                "amount": None,
                "platform": "unknown",
                "order_no": "",
                "merchant_no": "",
            }
        )
        with mock.patch("core.vision._post", return_value=self._response(content)) as post:
            result = vision.detect(data, "999999999999_QCLOUD_qcloud_invoice_6ac3259edb9a917911740")
        self.assertTrue(post.called)
        self.assertEqual(result["kind"], "invoice")
        self.assertEqual(result["invoice_amount"], 99.00)
        self.assertEqual(result["_source"], "text")
        # 头部无 %PDF- 的图片仍走图片路径
        with mock.patch("core.vision._post", return_value=self._response(content)) as post:
            vision.detect(PNG_1X1, "photo")
        self.assertIn("image_url", json.dumps(post.call_args[0][0]["messages"][0]["content"]))

    def test_group_suggest_filters_unknown_ids_and_short_groups(self):
        content = json.dumps({"groups": [[7, 8, 99], ["bad"], [9]]})
        records = [
            {
                "id": 7,
                "kind": "invoice",
                "amount": "30",
                "order_no": "",
                "merchant_no": "",
                "remark_order_no": "",
            },
            {
                "id": 8,
                "kind": "payment",
                "amount": "30",
                "order_no": "Z",
                "merchant_no": "",
                "remark_order_no": "",
            },
            {
                "id": 9,
                "kind": "refund",
                "amount": "1",
                "order_no": "",
                "merchant_no": "",
                "remark_order_no": "",
            },
        ]
        with mock.patch("core.vision._post", return_value=self._response(content)):
            self.assertEqual(vision.group_suggest(records)["groups"], [[7, 8]])
            self.assertEqual(vision.group_suggest(records)["attach"], [])

    def test_group_suggest_allows_support_records_in_groups(self):
        """导入命令把证明材料放进候选时，提示词允许它随发票与支付一起成组。"""
        content = json.dumps({"groups": [[7, 8, 9]], "attach": []})
        records = [
            {"id": 7, "kind": "invoice", "amount": "30"},
            {"id": 8, "kind": "payment", "amount": "30", "order_no": "Z"},
            {"id": 9, "kind": "support", "amount": "1096.50", "items_summary": "充值流水"},
        ]
        with mock.patch("core.vision._post", return_value=self._response(content)) as post:
            vision.group_suggest(records)
        text = post.call_args[0][0]["messages"][0]["content"][0]["text"]
        self.assertIn("records 里的证明材料（kind=support）可以随发票与付款凭证一起成组", text)
        self.assertNotIn("evidence 是平台订单截图（kind=order）与证明材料", text)

    def test_group_suggest_forbids_support_evidence_in_groups(self):
        """批量配对页把证明材料只作证据时，提示词仍禁止把它放进 groups。"""
        content = json.dumps({"groups": [[7, 8]], "attach": []})
        records = [
            {"id": 7, "kind": "invoice", "amount": "30"},
            {"id": 8, "kind": "payment", "amount": "30", "order_no": "Z"},
        ]
        evidence = [
            {"id": 9, "kind": "order", "amount": "28.76"},
            {"id": 10, "kind": "support", "amount": "30.00", "items_summary": "行程单"},
        ]
        with mock.patch("core.vision._post", return_value=self._response(content)) as post:
            vision.group_suggest(records, evidence=evidence)
        text = post.call_args[0][0]["messages"][0]["content"][0]["text"]
        self.assertIn("evidence 是平台订单截图（kind=order）与证明材料（kind=support）", text)
        self.assertNotIn("records 里的证明材料", text)

    def test_group_suggest_sends_order_evidence_and_parses_attach(self):
        """订单截图只作为证据随候选发出，模型给出的归属建议按记录 id 解析。"""
        content = json.dumps(
            {
                "groups": [[7, 8]],
                "attach": [
                    {"id": 9, "group": [7, 8]},
                    {"id": 99, "group": [7, 8]},
                    {"id": 9, "group": "bad"},
                ],
            }
        )
        records = [
            {"id": 7, "kind": "invoice", "amount": "30", "items_summary": "打车"},
            {"id": 8, "kind": "payment", "amount": "30", "order_no": "Z"},
        ]
        evidence = [
            {
                "id": 9,
                "kind": "order",
                "amount": "28.76",
                "order_no": "GAODE1",
                "merchant_no": "",
                "items_summary": "高德电子行程单 28.76 元",
            }
        ]
        existing = [
            {
                "ids": [7, 8],
                "records": [{"id": 7, "kind": "invoice"}, {"id": 8, "kind": "payment"}],
            }
        ]
        with mock.patch("core.vision._post", return_value=self._response(content)) as post:
            result = vision.group_suggest(records, evidence=evidence, existing_groups=existing)
        self.assertEqual(result["groups"], [[7, 8]])
        self.assertEqual(result["attach"], [{"id": 9, "group": [7, 8]}])
        sent = post.call_args[0][0]["messages"][0]["content"][0]["text"]
        payload = json.loads(sent.split("记录列表：\n", 1)[1])
        self.assertEqual([record["id"] for record in payload["records"]], [7, 8])
        self.assertEqual(payload["evidence"], evidence)
        self.assertEqual(payload["existing_groups"], existing)

    def test_field_suggest_drops_invalid_category(self):
        content = json.dumps(
            {
                "suggestions": [
                    {"title": "打印费", "category_id": 999},
                    {"title": "书", "category_id": 1},
                ]
            }
        )
        with mock.patch("core.vision._post", return_value=self._response(content)):
            result = vision.field_suggest(
                [[{"id": 0, "kind": "invoice", "amount": "10", "items_summary": "打印"}]],
                [{"id": 1, "name": "书籍", "description": ""}],
            )
        self.assertEqual(len(result["suggestions"]), 1)  # 超出组数的建议被截断
        self.assertEqual(result["suggestions"][0]["title"], "打印费")
        self.assertIsNone(result["suggestions"][0]["category_id"])  # 类别不在表中丢为 None

    def test_field_suggest_pads_short_response_to_group_count(self):
        content = json.dumps({"suggestions": [{"title": "打印费", "category_id": 1}]})
        groups = [
            [{"id": 0, "kind": "invoice", "amount": "10", "items_summary": "打印"}],
            [{"id": 1, "kind": "payment", "amount": "10", "items_summary": ""}],
        ]
        with mock.patch("core.vision._post", return_value=self._response(content)):
            result = vision.field_suggest(groups, [{"id": 1, "name": "书籍", "description": ""}])
        self.assertEqual(len(result["suggestions"]), len(groups))  # 模型少给时补 None 与组等长
        self.assertEqual(result["suggestions"][0], {"title": "打印费", "category_id": 1})
        self.assertIsNone(result["suggestions"][1])

    def test_field_suggest_normalizes_title(self):
        """模型返回的明细同样按格式标准清理，星号品类前缀不进条目。"""
        content = json.dumps(
            {"suggestions": [{"title": "*软饮料*宝矿力、*日用杂品*绝缘胶带", "category_id": 1}]},
            ensure_ascii=False,
        )
        with mock.patch("core.vision._post", return_value=self._response(content)):
            result = vision.field_suggest(
                [[{"id": 0, "kind": "invoice", "amount": "10", "items_summary": "宝矿力"}]],
                [{"id": 1, "name": "书籍", "description": ""}],
            )
        self.assertEqual(result["suggestions"][0]["title"], "宝矿力、绝缘胶带")


class StagingSafeNameTests(SimpleTestCase):
    def test_long_name_keeps_extension(self):
        """超长文件名截断保留扩展名：丢后缀会让识别按文件名错走图片路径。"""
        long_pdf = (
            "999999999999_QCLOUD_E02EA9TEST00000000000000_qcloud_invoice_6ac3259edb9a91791174"
            + "0123456789" * 5
            + ".pdf"
        )
        name = staging._safe_name(long_pdf)
        self.assertLessEqual(len(name), 80)
        self.assertTrue(name.endswith(".pdf"))

    def test_short_names_unchanged(self):
        self.assertEqual(staging._safe_name("发票 2026.pdf"), "发票_2026.pdf")
        self.assertEqual(staging._safe_name(""), "file")
        no_suffix = staging._safe_name("q" * 100)
        self.assertEqual(len(no_suffix), 80)
        self.assertFalse(no_suffix.endswith(".pdf"))


class BatchStageTests(SubmissionTestCase):
    @staticmethod
    def _uploads(count):
        return [_png_upload(f"票据 {i}.png") for i in range(count)]

    def test_stage_returns_session_and_persists_files(self):
        self.client.force_login(self.student)
        response = self.client.post(
            "/items/batch/stage/",
            {"files": [_png_upload("发票 1.png"), _png_upload("payment.pdf")]},
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertRegex(data["session_id"], r"^[0-9a-f]{32}$")
        self.assertEqual([f["name"] for f in data["files"]], ["发票_1.png", "payment.pdf"])
        from django.conf import settings

        session_dir = Path(settings.MEDIA_ROOT) / "tmp" / "batch" / data["session_id"]
        self.assertEqual(len(list(session_dir.iterdir())), 4)  # meta.json + meta.lock + 2 文件

    def test_stage_rejects_bad_extension_and_login(self):
        self.client.force_login(self.student)
        response = self.client.post("/items/batch/stage/", {"files": [_png_upload("a.gif")]})
        self.assertEqual(response.status_code, 400)
        self.client.logout()
        self.assertEqual(self.client.post("/items/batch/stage/", {}).status_code, 302)

    def test_stage_appends_to_existing_session(self):
        """分多次选择的文件追加到同一会话：file_id 引用不跨会话，提交才解析得到全部文件。"""
        session_id, _ = self._stage([_png_upload("发票 1.png")])
        second_id, file_ids = self._stage([_png_upload("payment.pdf")], session_id=session_id)
        self.assertEqual(second_id, session_id)
        self.assertEqual(len(file_ids), 1)
        session = Path(settings.MEDIA_ROOT) / "tmp" / "batch" / session_id
        self.assertEqual(len(list(session.iterdir())), 4)  # meta.json + meta.lock + 2 个文件

    def test_stage_rejects_missing_or_foreign_session(self):
        self.client.force_login(self.student)
        response = self.client.post(
            "/items/batch/stage/",
            {
                "files": [_png_upload("a.png")],
                "session_id": "0" * 32,
            },
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("已过期", response.json()["error"])
        session_id, _ = self._stage([_png_upload("b.png")])
        self.client.force_login(self.student_b)
        response = self.client.post(
            "/items/batch/stage/",
            {
                "files": [_png_upload("c.png")],
                "session_id": session_id,
            },
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("不属于当前用户", response.json()["error"])

    def test_stage_returns_content_hash_and_persists_it(self):
        """暂存时服务端算 sha256：相同字节同哈希，哈希随会话持久化供配对回取。"""
        self.client.force_login(self.student)
        response = self.client.post(
            "/items/batch/stage/",
            {
                "files": [_png_upload("a.png"), _png_upload("b.png"), _variant_upload("c.png")],
            },
        )
        data = response.json()
        files = data["files"]
        self.assertRegex(files[0]["hash"], r"^[0-9a-f]{64}$")
        self.assertEqual(files[0]["hash"], files[1]["hash"])
        self.assertNotEqual(files[0]["hash"], files[2]["hash"])
        session = staging.session_dir(data["session_id"], self.student.id)
        self.assertEqual(staging.file_hashes(session), {f["id"]: f["hash"] for f in files})

    def test_appending_keeps_hashes_of_earlier_files(self):
        session_id, _ = self._stage([_png_upload("a.png")])
        self.client.force_login(self.student)
        response = self.client.post(
            "/items/batch/stage/", {"files": [_variant_upload("b.png")], "session_id": session_id}
        )
        data = response.json()
        session = staging.session_dir(session_id, self.student.id)
        self.assertEqual(len(staging.file_hashes(session)), 2)
        self.assertEqual(
            staging.file_hashes(session)[data["files"][0]["id"]], data["files"][0]["hash"]
        )

    def test_file_hashes_degrades_without_metadata(self):
        """部署前创建的会话没有 hashes 键，元数据损坏也不抛错，判重降级为空映射。"""
        session_id, _ = self._stage([_png_upload("a.png")])
        session = staging.session_dir(session_id, self.student.id)
        meta = session / "meta.json"
        meta.write_text(json.dumps({"user_id": self.student.id}), encoding="utf-8")
        self.assertEqual(staging.file_hashes(session), {})
        meta.write_text("not json", encoding="utf-8")
        self.assertEqual(staging.file_hashes(session), {})

    def test_stage_accepts_two_hundred_files(self):
        """单次选择上限 200：200 张经视图暂存成功，Django 的 100 文件解析上限已放开。"""
        _, file_ids = self._stage(self._uploads(200))
        self.assertEqual(len(file_ids), 200)

    def test_stage_rejects_two_hundred_and_one_files(self):
        self.client.force_login(self.student)
        response = self.client.post("/items/batch/stage/", {"files": self._uploads(201)})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"], "一次最多上传 200 个文件")

    def test_stage_appends_full_batch_to_existing_session(self):
        """单次上限不限制会话总量：已有会话再追加 200 张仍然成功。"""
        session_id, first = self._stage(self._uploads(200))
        second_id, second = self._stage(self._uploads(200), session_id=session_id)
        self.assertEqual(second_id, session_id)
        self.assertEqual(len(first), 200)
        self.assertEqual(len(second), 200)


class StagingSweepTests(SubmissionTestCase):
    """会话目录按 mtime 超 TTL 清理，未过期会话与缺失的暂存根不影响暂存（ADR-0008）。"""

    def _session_dir(self, session_id):
        return Path(settings.MEDIA_ROOT) / "tmp" / "batch" / session_id

    def _expire(self, session_id):
        stale = time.time() - staging.SESSION_TTL_SECONDS - 60
        os.utime(self._session_dir(session_id), (stale, stale))

    def test_sweep_removes_expired_session_with_files(self):
        session_id, _ = staging.create_session(self.student.id, [_png_upload("invoice.png")])
        session = self._session_dir(session_id)
        self.assertTrue((session / "meta.json").exists())
        self._expire(session_id)
        staging.sweep()
        self.assertFalse(session.exists())

    def test_sweep_keeps_fresh_session(self):
        session_id, _ = staging.create_session(self.student.id, [_png_upload("invoice.png")])
        staging.sweep()
        self.assertTrue(self._session_dir(session_id).exists())

    def test_sweep_without_root_is_silent(self):
        root = Path(settings.MEDIA_ROOT) / "tmp" / "batch"
        self.assertFalse(root.exists())
        staging.sweep()
        self.assertFalse(root.exists())

    def test_create_session_sweeps_expired_session_and_keeps_new_one(self):
        stale_id, _ = staging.create_session(self.student.id, [_png_upload("old.png")])
        self._expire(stale_id)
        fresh_id, _ = staging.create_session(self.student.id, [_png_upload("new.png")])
        self.assertFalse(self._session_dir(stale_id).exists())
        self.assertTrue(self._session_dir(fresh_id).exists())

    def test_appending_revives_expired_session_before_sweep(self):
        """追加前先刷新 mtime：过期会话被继续选择文件时不能被本轮清扫删掉。"""
        session_id, _ = staging.create_session(self.student.id, [_png_upload("invoice.png")])
        self._expire(session_id)
        same_id, files = staging.create_session(
            self.student.id, [_png_upload("payment.png")], session_id=session_id
        )
        self.assertEqual(same_id, session_id)
        self.assertEqual(len(files), 1)
        self.assertEqual(len(staging.file_hashes(self._session_dir(session_id))), 2)


class BatchDetectTests(SubmissionTestCase):
    """逐张识别端点：请求体与会话校验的 400 分支，以及识别结果的直通返回。"""

    def _post_detect(self, payload):
        body = payload if isinstance(payload, str) else json.dumps(payload)
        return self.client.post("/items/batch/detect/", body, content_type="application/json")

    def test_invalid_json_is_rejected(self):
        self.client.force_login(self.student)
        response = self._post_detect("not json")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"], "请求体不是合法 JSON")

    def test_invalid_session_is_rejected(self):
        self.client.force_login(self.student)
        response = self._post_detect({"session_id": "nope", "file_id": "nope"})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"], "会话无效")

    def test_missing_file_is_rejected(self):
        session_id, _ = self._stage([_png_upload("invoice.png")])
        self.client.force_login(self.student)
        response = self._post_detect({"session_id": session_id, "file_id": "a" * 32})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"], "文件不存在，可能已过期")

    def test_adjustment_kind_is_rejected(self):
        session_id, file_ids = self._stage([_png_upload("invoice.png")])
        self.client.force_login(self.student)
        for kind in ("discount", "deduction"):
            response = self._post_detect(
                {"session_id": session_id, "file_id": file_ids[0], "kind": kind}
            )
            self.assertEqual(response.status_code, 400)
            self.assertEqual(response.json()["error"], "kind 无效")

    def test_returns_detection_result(self):
        session_id, file_ids = self._stage([_png_upload("invoice.png")])
        self.client.force_login(self.student)
        detected = {"kind": "invoice", "amount": 100.0, "invoice_no": "INV1"}
        with mock.patch("core.views.vision.detect", return_value=detected) as detect:
            response = self._post_detect({"session_id": session_id, "file_id": file_ids[0]})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), detected)
        self.assertEqual(detect.call_args[0], (PNG_1X1, "invoice.png"))


class BatchSubmitTests(SubmissionTestCase):
    def _post_batch(self, session_id, groups):
        for group in groups:
            if isinstance(group, dict):
                group.setdefault("payer_name", "张三")
        return self.client.post(
            "/items/batch/submit/",
            json.dumps({"session_id": session_id, "batch": self.batch.pk, "groups": groups}),
            content_type="application/json",
        )

    def test_submit_requires_batch(self):
        session_id, _ = self._stage([_png_upload("invoice.png")])
        self.client.force_login(self.student)
        response = self.client.post(
            "/items/batch/submit/",
            json.dumps({"session_id": session_id, "groups": [{"title": "明细"}]}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"], "请选择批次")
        self.assertFalse(Item.objects.exists())

    def test_submit_creates_pending_items_with_attachments(self):
        session_id, file_ids = self._stage(
            [
                _png_upload("invoice.png"),
                _png_upload("payment.png"),
                _png_upload("refund.png"),
                _png_upload("invoice2.png"),
                _png_upload("payment2.png"),
            ]
        )
        self.client.force_login(self.student)
        response = self._post_batch(
            session_id,
            [
                {
                    "title": "硬盘",
                    "category": self.category.pk,
                    "actual_amount": "80.00",
                    "invoice_amount": "100.00",
                    "files": [
                        {
                            "file_id": file_ids[0],
                            "kind": "invoice",
                            "amount": "100.00",
                            "invoice_no": "INV1",
                            "ocr": {"buyer_name": "示例大学"},
                        },
                        {
                            "file_id": file_ids[1],
                            "kind": "payment",
                            "amount": "100.00",
                            "order_no": ALIPAY_ORDER_NO,
                        },
                        {
                            "file_id": file_ids[2],
                            "kind": "refund",
                            "amount": "20.00",
                            "merchant_no": "R1",
                        },
                    ],
                },
                {
                    "title": "打印费",
                    "category": self.category.pk,
                    "actual_amount": "5.00",
                    "invoice_amount": "5.00",
                    "files": [
                        {"file_id": file_ids[3], "kind": "invoice", "amount": "5.00"},
                        {"file_id": file_ids[4], "kind": "payment", "amount": "5.00"},
                    ],
                },
            ],
        )
        self.assertRedirects(response, "/")
        self.assertEqual(Item.objects.count(), 2)
        item = Item.objects.order_by("id").first()
        self.assertEqual(item.owner, self.student)
        self.assertEqual(item.title, "硬盘")
        self.assertEqual(item.status, Item.STATUS_PENDING)
        self.assertEqual(str(item.actual_amount), "80.00")
        self.assertEqual(item.attachments.count(), 3)
        payment = item.attachments.get(kind=Attachment.KIND_PAYMENT)
        self.assertEqual(str(payment.amount), "100.00")
        self.assertEqual(payment.order_no, ALIPAY_ORDER_NO)
        invoice = item.attachments.get(kind=Attachment.KIND_INVOICE)
        self.assertEqual(invoice.ocr_data, {"buyer_name": "示例大学"})
        log = AuditLog.objects.get(action="create", item_pk=item.pk)
        self.assertEqual(len(log.snapshot["attachments"]), 3)

    def test_submit_support_file_attached_without_amount_effects(self):
        """证明材料随组提交：附件落库但不参与金额（腾讯云充值流水场景）。"""
        session_id, file_ids = self._stage(
            [
                _png_upload("invoice.png"),
                _png_upload("payment.png"),
                _png_upload("flow.png"),
            ]
        )
        self.client.force_login(self.student)
        response = self._post_batch(
            session_id,
            [
                {
                    "title": "腾讯云服务器",
                    "category": self.category.pk,
                    "actual_amount": "656.13",
                    "invoice_amount": "656.13",
                    "files": [
                        {
                            "file_id": file_ids[0],
                            "kind": "invoice",
                            "amount": "656.13",
                            "invoice_no": "INV-QC",
                        },
                        {
                            "file_id": file_ids[1],
                            "kind": "payment",
                            "amount": "1096.50",
                            "order_no": ALIPAY_ORDER_NO,
                        },
                        {
                            "file_id": file_ids[2],
                            "kind": "support",
                            "amount": "1096.50",
                            "ocr": {"items_summary": "腾讯云充值 1096.50 元入余额"},
                        },
                    ],
                },
            ],
        )
        self.assertRedirects(response, "/")
        item = Item.objects.get(title="腾讯云服务器")
        kinds = {a.kind: a.amount for a in item.attachments.all()}
        self.assertEqual(kinds["support"], Decimal("1096.50"))
        # 证明材料不参与净额核对：支付 1096.50 对实付 656.13 只有一条金额警告
        warnings = [w for w in check_item(item) if "实付款不一致" in w]
        self.assertEqual(len(warnings), 1)

    def test_submit_transfer_group_with_support_creates_item(self):
        """对公转账凭证按付款凭证提交，证明材料随组落库但不参与金额。"""
        session_id, file_ids = self._stage(
            [_png_upload("invoice.png"), _png_upload("trip.png"), _png_upload("transfer.png")]
        )
        self.client.force_login(self.student)
        response = self._post_batch(
            session_id,
            [
                {
                    "title": "高德打车",
                    "category": self.category.pk,
                    "actual_amount": "54.00",
                    "invoice_amount": "54.00",
                    "files": [
                        {
                            "file_id": file_ids[0],
                            "kind": "invoice",
                            "amount": "54.00",
                            "invoice_no": "INV-TRIP",
                        },
                        {
                            "file_id": file_ids[1],
                            "kind": "support",
                            "amount": "54.00",
                            "ocr": {"items_summary": "高德电子行程单 54.00 元"},
                        },
                        {
                            "file_id": file_ids[2],
                            "kind": "transfer",
                            "amount": "54.00",
                        },
                    ],
                },
            ],
        )
        self.assertRedirects(response, "/")
        item = Item.objects.get(title="高德打车")
        self.assertEqual(str(item.actual_amount), "54.00")
        self.assertEqual(item.attachments.count(), 3)
        transfer = item.attachments.get(kind=Attachment.KIND_TRANSFER)
        self.assertEqual(str(transfer.amount), "54.00")
        support = item.attachments.get(kind=Attachment.KIND_SUPPORT)
        self.assertEqual(str(support.amount), "54.00")
        self.assertEqual(support.ocr_data["items_summary"], "高德电子行程单 54.00 元")

    def test_submit_order_screenshot_does_not_change_amounts(self):
        """平台订单截图随组提交：落库保留订单号与金额，但实付款只统计支付记录。"""
        session_id, file_ids = self._stage(
            [
                _png_upload("invoice.png"),
                _png_upload("payment.png"),
                _png_upload("order.png"),
            ]
        )
        self.client.force_login(self.student)
        response = self._post_batch(
            session_id,
            [
                {
                    "title": "机械硬盘",
                    "category": self.category.pk,
                    "actual_amount": "100.00",
                    "invoice_amount": "100.00",
                    "files": [
                        {
                            "file_id": file_ids[0],
                            "kind": "invoice",
                            "amount": "100.00",
                            "invoice_no": "INV-1",
                        },
                        {
                            "file_id": file_ids[1],
                            "kind": "payment",
                            "amount": "100.00",
                            "order_no": ALIPAY_ORDER_NO,
                        },
                        {
                            "file_id": file_ids[2],
                            "kind": "order",
                            "amount": "120.00",
                            "order_no": ALIPAY_ORDER_NO,
                            "merchant_no": "JD-M1",
                            "ocr": {"platform": "other", "items_summary": "机械硬盘 4TB"},
                        },
                    ],
                },
            ],
        )
        self.assertRedirects(response, "/")
        item = Item.objects.get(title="机械硬盘")
        self.assertEqual(str(item.actual_amount), "100.00")
        self.assertEqual(str(item.invoice_amount), "100.00")
        order = item.attachments.get(kind=Attachment.KIND_ORDER)
        self.assertEqual(str(order.amount), "120.00")
        self.assertEqual(order.order_no, ALIPAY_ORDER_NO)
        self.assertEqual(order.merchant_no, "JD-M1")
        self.assertEqual(order.ocr_data["platform"], "other")
        self.assertEqual([w for w in check_item(item) if "不一致" in w], [])

    def test_session_cleared_after_submit(self):
        session_id, file_ids = self._stage([_png_upload("invoice.png"), _png_upload("payment.png")])
        self.client.force_login(self.student)
        response = self._post_batch(
            session_id,
            [
                {
                    "title": "打印费",
                    "category": self.category.pk,
                    "actual_amount": "5.00",
                    "invoice_amount": "5.00",
                    "files": [
                        {"file_id": file_ids[0], "kind": "invoice", "amount": "5.00"},
                        {"file_id": file_ids[1], "kind": "payment", "amount": "5.00"},
                    ],
                }
            ],
        )
        self.assertRedirects(response, "/")
        from django.conf import settings

        self.assertFalse((Path(settings.MEDIA_ROOT) / "tmp" / "batch" / session_id).exists())

    def test_session_kept_after_rejected_submit(self):
        session_id, file_ids = self._stage([_png_upload("payment.png")])
        self.client.force_login(self.student)
        response = self._post_batch(
            session_id,
            [
                {
                    "title": "只有支付",
                    "category": self.category.pk,
                    "actual_amount": "10.00",
                    "files": [{"file_id": file_ids[0], "kind": "payment", "amount": "10.00"}],
                }
            ],
        )
        self.assertEqual(response.status_code, 400)
        session = Path(settings.MEDIA_ROOT) / "tmp" / "batch" / session_id
        self.assertTrue((session / "meta.json").exists())

    def test_submit_spans_files_staged_in_multiple_rounds(self):
        """回归：分多次选择的文件同属一个会话，提交能解析全部 file_id。

        此前每次选择都新建会话，提交只带最后一个会话，先传的文件报第 N 组文件不存在。
        """
        session_id, invoice_ids = self._stage([_png_upload("invoice.png")])
        second_id, payment_ids = self._stage([_png_upload("payment.png")], session_id=session_id)
        self.assertEqual(second_id, session_id)
        self.client.force_login(self.student)
        response = self._post_batch(
            session_id,
            [
                {
                    "title": "打印费",
                    "category": self.category.pk,
                    "actual_amount": "5.00",
                    "invoice_amount": "5.00",
                    "files": [
                        {"file_id": invoice_ids[0], "kind": "invoice", "amount": "5.00"},
                        {"file_id": payment_ids[0], "kind": "payment", "amount": "5.00"},
                    ],
                }
            ],
        )
        self.assertRedirects(response, "/")
        self.assertEqual(Item.objects.latest("id").attachments.count(), 2)

    def test_solo_invoice_group_rejected_without_payment_side(self):
        """只有发票、没有付款凭证的组不能提交。"""
        session_id, file_ids = self._stage([_png_upload("invoice.png")])
        self.client.force_login(self.student)
        response = self._post_batch(
            session_id,
            [
                {
                    "title": "只有发票",
                    "category": self.category.pk,
                    "actual_amount": "0.00",
                    "invoice_amount": "10.00",
                    "files": [{"file_id": file_ids[0], "kind": "invoice", "amount": "10.00"}],
                }
            ],
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("缺少付款凭证", response.json()["error"])
        self.assertFalse(Item.objects.exists())

    def test_transfer_item_can_be_reported(self):
        session_id, file_ids = self._stage(
            [_png_upload("invoice.png"), _png_upload("transfer.png")]
        )
        self.client.force_login(self.student)
        response = self._post_batch(
            session_id,
            [
                {
                    "title": "对公转账",
                    "category": self.category.pk,
                    "actual_amount": "10.00",
                    "invoice_amount": "10.00",
                    "files": [
                        {
                            "file_id": file_ids[0],
                            "kind": "invoice",
                            "amount": "10.00",
                            "invoice_no": "INV-TRANSFER",
                        },
                        {"file_id": file_ids[1], "kind": "transfer", "amount": "10.00"},
                    ],
                }
            ],
        )
        self.assertRedirects(response, "/")
        item = Item.objects.latest("id")
        item.status = Item.STATUS_APPROVED
        item.save(update_fields=["status"])
        self.client.force_login(self.staff)
        self.client.post(f"/batches/{self.batch.pk}/report/")
        self.batch.refresh_from_db()
        self.assertIsNotNone(self.batch.submitted_at)

    def test_batch_submit_rejects_transfer_without_amount(self):
        session_id, file_ids = self._stage(
            [_png_upload("invoice.png"), _png_upload("transfer.png")]
        )
        self.client.force_login(self.student)
        response = self._post_batch(
            session_id,
            [
                {
                    "title": "对公转账缺金额",
                    "category": self.category.pk,
                    "actual_amount": "10.00",
                    "invoice_amount": "10.00",
                    "files": [
                        {"file_id": file_ids[0], "kind": "invoice", "amount": "10.00"},
                        {"file_id": file_ids[1], "kind": "transfer"},
                    ],
                }
            ],
        )
        self.assertEqual(response.status_code, 400)
        # 字段错误带文件名前缀，提交者能定位是哪张附件（#173）
        self.assertIn("transfer.png：对公转账凭证缺少金额", response.json()["error"])
        self.assertFalse(Item.objects.exists())

    def test_invoice_plus_item_group_rejected_without_payment_side(self):
        session_id, file_ids = self._stage([_png_upload("invoice.png"), _png_upload("photo.png")])
        self.client.force_login(self.student)
        response = self._post_batch(
            session_id,
            [
                {
                    "title": "硬盘与实物图",
                    "category": self.category.pk,
                    "actual_amount": "0.00",
                    "invoice_amount": "10.00",
                    "files": [
                        {"file_id": file_ids[0], "kind": "invoice", "amount": "10.00"},
                        {
                            "file_id": file_ids[1],
                            "kind": "item",
                            "amount": "99.00",
                            "items_summary": "硬盘与包装盒",
                        },
                    ],
                }
            ],
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("缺少付款凭证", response.json()["error"])
        self.assertFalse(Item.objects.exists())

    def test_payment_only_group_rejected_without_items(self):
        session_id, file_ids = self._stage([_png_upload("payment.png")])
        self.client.force_login(self.student)
        response = self._post_batch(
            session_id,
            [
                {
                    "title": "只有支付",
                    "category": self.category.pk,
                    "actual_amount": "10.00",
                    "files": [{"file_id": file_ids[0], "kind": "payment", "amount": "10.00"}],
                }
            ],
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("缺少发票", response.json()["error"])
        self.assertFalse(Item.objects.exists())

    def test_submit_rejects_foreign_session(self):
        session_id, _ = self._stage([_png_upload("invoice.png")])
        other = User.objects.create_user(username="other24", password="x")
        self.client.force_login(other)
        response = self._post_batch(
            session_id,
            [
                {
                    "title": "盗用",
                    "category": self.category.pk,
                    "actual_amount": "1.00",
                    "files": [{"file_id": "0" * 32, "kind": "invoice", "amount": "1.00"}],
                }
            ],
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("不属于当前用户", response.json()["error"])

    def test_full_refund_group_accepts_zero_actual(self):
        # 全退款组净额 0：actual_amount 为 JSON 数字 0 时不能被当缺失拒掉
        session_id, file_ids = self._stage(
            [_png_upload("invoice.png"), _png_upload("payment.png"), _png_upload("refund.png")]
        )
        self.client.force_login(self.student)
        response = self._post_batch(
            session_id,
            [
                {
                    "title": "全退款",
                    "category": self.category.pk,
                    "actual_amount": 0,
                    "invoice_amount": "20.00",
                    "files": [
                        {"file_id": file_ids[0], "kind": "invoice", "amount": "20.00"},
                        {
                            "file_id": file_ids[1],
                            "kind": "payment",
                            "amount": "20.00",
                            "order_no": ALIPAY_ORDER_NO,
                        },
                        {
                            "file_id": file_ids[2],
                            "kind": "refund",
                            "amount": "20.00",
                            "order_no": ALIPAY_ORDER_NO,
                        },
                    ],
                }
            ],
        )
        self.assertRedirects(response, "/")
        item = Item.objects.latest("id")
        self.assertEqual(str(item.actual_amount), "0.00")

    def test_solo_refund_group_rejected_without_payment_side(self):
        # 只有发票与退款、没有付款凭证附件的组不能提交
        session_id, file_ids = self._stage([_png_upload("invoice.png"), _png_upload("refund.png")])
        self.client.force_login(self.student)
        response = self._post_batch(
            session_id,
            [
                {
                    "title": "单边带退款",
                    "category": self.category.pk,
                    "actual_amount": "0.00",
                    "invoice_amount": "20.00",
                    "files": [
                        {"file_id": file_ids[0], "kind": "invoice", "amount": "20.00"},
                        {
                            "file_id": file_ids[1],
                            "kind": "refund",
                            "amount": "20.00",
                            "order_no": "R9",
                        },
                    ],
                }
            ],
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("缺少付款凭证", response.json()["error"])
        self.assertFalse(Item.objects.exists())

    def test_group_check_flags_missing_payment_side(self):
        self.client.force_login(self.student)
        response = self.client.post(
            "/items/batch/check/",
            json.dumps(
                {
                    "groups": [
                        {
                            "title": "单边带退款",
                            "category": self.category.pk,
                            "payer_name": "张三",
                            "actual_amount": "0.00",
                            "files": [
                                {"kind": "invoice", "amount": "20.00"},
                                {"kind": "refund", "amount": "20.00"},
                            ],
                        }
                    ]
                }
            ),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn("缺少付款凭证", "".join(response.json()["groups"][0]["issues"]))

    def test_amount_beyond_model_limits_rejected(self):
        session_id, file_ids = self._stage([_png_upload("invoice.png"), _png_upload("payment.png")])
        self.client.force_login(self.student)
        base = {
            "title": "越界",
            "category": self.category.pk,
            "files": [
                {"file_id": file_ids[0], "kind": "invoice", "amount": "10.00"},
                {"file_id": file_ids[1], "kind": "payment", "amount": "10.00"},
            ],
        }
        for bad in ("100000000", "1.005"):
            with self.subTest(amount=bad):
                response = self._post_batch(session_id, [{**base, "actual_amount": bad}])
                self.assertEqual(response.status_code, 400)
                self.assertIn("最多两位小数", response.json()["error"])
        self.assertFalse(Item.objects.exists())

    def test_submit_rejects_negative_amount(self):
        session_id, file_ids = self._stage([_png_upload("invoice.png"), _png_upload("payment.png")])
        self.client.force_login(self.student)
        base = {
            "title": "负数",
            "category": self.category.pk,
            "files": [
                {"file_id": file_ids[0], "kind": "invoice", "amount": "10.00"},
                {"file_id": file_ids[1], "kind": "payment", "amount": "10.00"},
            ],
        }
        for field in ("actual_amount", "invoice_amount"):
            with self.subTest(field=field):
                response = self._post_batch(session_id, [{**base, field: "-50.00"}])
                self.assertEqual(response.status_code, 400)
                self.assertIn("不能为负", response.json()["error"])
        self.assertFalse(Item.objects.exists())

    def test_invalid_json_is_rejected(self):
        self.client.force_login(self.student)
        response = self.client.post(
            "/items/batch/submit/", "not json", content_type="application/json"
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"], "请求体不是合法 JSON")

    def test_missing_groups_is_rejected(self):
        self.client.force_login(self.student)
        response = self.client.post(
            "/items/batch/submit/", json.dumps({}), content_type="application/json"
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"], "缺少分组计划")
        self.assertFalse(Item.objects.exists())

    def test_group_choice_required_when_user_in_multiple_groups(self):
        session_id, _ = self._stage([_png_upload("invoice.png")])
        extra = Group.objects.create(name="乙组")
        self.student.groups.add(extra)
        self.client.force_login(self.student)
        response = self._post_batch(session_id, [{"title": "明细"}])
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"], "请选择组")
        self.assertFalse(Item.objects.exists())

    def test_group_element_must_be_object(self):
        session_id, _ = self._stage([_png_upload("invoice.png")])
        self.client.force_login(self.student)
        response = self._post_batch(session_id, ["nope"])
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"], "第 1 组信息无效")
        self.assertFalse(Item.objects.exists())

    def test_group_missing_files_is_rejected(self):
        session_id, _ = self._stage([_png_upload("invoice.png")])
        self.client.force_login(self.student)
        response = self._post_batch(session_id, [{"title": "明细", "category": self.category.pk}])
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"], "第 1 组缺少文件")
        self.assertFalse(Item.objects.exists())

    def test_nonexistent_category_is_rejected(self):
        session_id, file_ids = self._stage([_png_upload("invoice.png"), _png_upload("payment.png")])
        self.client.force_login(self.student)
        response = self._post_batch(
            session_id,
            [
                {
                    "title": "明细",
                    "category": 999999,
                    "actual_amount": "10.00",
                    "files": [
                        {"file_id": file_ids[0], "kind": "invoice", "amount": "10.00"},
                        {"file_id": file_ids[1], "kind": "payment", "amount": "10.00"},
                    ],
                }
            ],
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"], "第 1 组类别无效")
        self.assertFalse(Item.objects.exists())

    def test_invalid_file_id_is_rejected(self):
        session_id, file_ids = self._stage([_png_upload("invoice.png"), _png_upload("payment.png")])
        self.client.force_login(self.student)
        response = self._post_batch(
            session_id,
            [
                {
                    "title": "明细",
                    "category": self.category.pk,
                    "actual_amount": "10.00",
                    "files": [
                        {"file_id": "b" * 32, "kind": "invoice", "amount": "10.00"},
                        {"file_id": file_ids[1], "kind": "payment", "amount": "10.00"},
                    ],
                }
            ],
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"], "第 1 组文件不存在，可能已过期")
        self.assertFalse(Item.objects.exists())

    def test_invalid_payer_account_is_rejected(self):
        self.client.force_login(self.staff)
        staged = self.client.post(
            "/items/batch/stage/", {"files": [_png_upload("invoice.png")]}
        ).json()
        response = self.client.post(
            "/items/batch/submit/",
            json.dumps(
                {
                    "session_id": staged["session_id"],
                    "group": self.group.pk,
                    "batch": self.batch.pk,
                    "groups": [
                        {
                            "title": "明细",
                            "category": self.category.pk,
                            "payer_name": "张三",
                            "payer_user": 999999,
                            "files": [
                                {
                                    "file_id": staged["files"][0]["id"],
                                    "kind": "invoice",
                                    "amount": "10.00",
                                }
                            ],
                        }
                    ],
                }
            ),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"], "第 1 组付款人账号无效")
        self.assertFalse(Item.objects.exists())

    def test_requires_login(self):
        response = self.client.post("/items/batch/submit/", "{}", content_type="application/json")
        self.assertEqual(response.status_code, 302)


@override_settings(DEEPSEEK_API_KEY="test-key")
class BatchPairViewTests(SubmissionTestCase):
    def _post_pair(self, session_id, records):
        return self.client.post(
            "/items/batch/pair/",
            json.dumps({"session_id": session_id, "records": records}),
            content_type="application/json",
        )

    def test_pair_reports_agent_more_for_missing_order_payment(self):
        """成组缺平台单号的支付记录要让前端继续跑智能体补号。"""
        session_id, _ = self._stage([_png_upload("a.png"), _png_upload("b.png")])
        with override_settings(DEEPSEEK_API_KEY=""):
            response = self._post_pair(
                session_id,
                [
                    {"id": 0, "kind": "invoice", "amount": "100"},
                    {"id": 1, "kind": "payment", "amount": "100"},
                ],
            )
        data = response.json()
        self.assertEqual(data["groups"], [[0, 1]])
        self.assertEqual(data["agent_more"], True)

    def test_rule_groups_returned_when_unconfigured(self):
        session_id, _ = self._stage([_png_upload("a.png"), _png_upload("b.png")])
        self.client.force_login(self.student)
        with override_settings(DEEPSEEK_API_KEY=""):
            response = self._post_pair(
                session_id,
                [
                    {
                        "id": 0,
                        "kind": "invoice",
                        "amount": "100",
                        "remark_order_no": ALIPAY_ORDER_NO,
                    },
                    {"id": 1, "kind": "payment", "amount": "100", "order_no": ALIPAY_ORDER_NO},
                ],
            )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["groups"], [[0, 1]])
        self.assertEqual(data["pending"], [])
        self.assertEqual(data["unmatched"], [])
        self.assertEqual(data["suggestions"], {"suggestions": [None]})
        self.assertEqual(data["agent_more"], False)  # 全部配好且支付有单号，不跑智能体
        self.assertEqual(data["attach"], [])

    def test_solo_invoice_gets_fallback_suggestion_without_model(self):
        """单边发票组也拿到建议：未配置模型时用清理后的发票摘要兜底。"""
        session_id, _ = self._stage([_png_upload("a.png")])
        self.client.force_login(self.student)
        with override_settings(DEEPSEEK_API_KEY=""):
            response = self._post_pair(
                session_id,
                [
                    {
                        "id": 0,
                        "kind": "invoice",
                        "amount": "100",
                        "items_summary": "*交通运输服务*客运服务费",
                    },
                ],
            )
        data = response.json()
        self.assertEqual(data["solo"], [[0]])
        self.assertEqual(
            data["suggestions"],
            {"suggestions": [{"title": "客运服务费", "category_id": None}]},
        )

    def test_suggestions_cover_groups_then_solo_in_order(self):
        """suggestions 与成组在前、单边发票组在后的顺序等长。"""
        session_id, _ = self._stage(
            [_png_upload("a.png"), _png_upload("b.png"), _png_upload("c.png")]
        )
        self.client.force_login(self.student)
        with override_settings(DEEPSEEK_API_KEY=""):
            response = self._post_pair(
                session_id,
                [
                    {
                        "id": 0,
                        "kind": "invoice",
                        "amount": "100",
                        "remark_order_no": "X1",
                        "items_summary": "*日用杂品*绝缘胶带",
                    },
                    {"id": 1, "kind": "payment", "amount": "100", "order_no": "X1"},
                    {
                        "id": 2,
                        "kind": "invoice",
                        "amount": "80",
                        "items_summary": "*软饮料*宝矿力",
                    },
                ],
            )
        data = response.json()
        self.assertEqual(data["groups"], [[0, 1]])
        self.assertEqual(data["solo"], [[2]])
        self.assertEqual(
            data["suggestions"]["suggestions"],
            [
                {"title": "绝缘胶带", "category_id": None},
                {"title": "宝矿力", "category_id": None},
            ],
        )

    def test_model_request_includes_solo_invoice_groups(self):
        """配置模型时单边发票组也进入 field_suggest 请求，缺的条目按发票摘要兜底。"""
        session_id, _ = self._stage(
            [_png_upload("a.png"), _png_upload("b.png"), _png_upload("c.png")]
        )
        self.client.force_login(self.student)
        with (
            mock.patch("core.vision.group_suggest", return_value=[]),
            mock.patch(
                "core.vision.field_suggest",
                return_value={
                    "suggestions": [{"title": "模型建议", "category_id": self.category.pk}]
                },
            ) as field_mock,
        ):
            response = self._post_pair(
                session_id,
                [
                    {
                        "id": 0,
                        "kind": "invoice",
                        "amount": "100",
                        "remark_order_no": "X1",
                        "items_summary": "打印纸",
                    },
                    {"id": 1, "kind": "payment", "amount": "100", "order_no": "X1"},
                    {
                        "id": 2,
                        "kind": "invoice",
                        "amount": "80",
                        "items_summary": "*软饮料*宝矿力",
                    },
                ],
            )
        sent_groups = field_mock.call_args[0][0]
        self.assertEqual(len(sent_groups), 2)
        self.assertIn(2, [member["id"] for member in sent_groups[1]])
        self.assertEqual(
            response.json()["suggestions"]["suggestions"],
            [
                {"title": "模型建议", "category_id": self.category.pk},
                {"title": "宝矿力", "category_id": None},
            ],
        )

    def test_transport_fields_reach_field_suggest_payload(self):
        """批量配对的记录白名单保留日期与起终点，传给字段建议。"""
        session_id, _ = self._stage([_png_upload("a.png"), _png_upload("b.png")])
        self.client.force_login(self.student)
        with (
            mock.patch("core.vision.group_suggest", return_value={"groups": [], "attach": []}),
            mock.patch("core.vision.field_suggest", return_value={}) as field_mock,
        ):
            response = self._post_pair(
                session_id,
                [
                    {
                        "id": 0,
                        "kind": "invoice",
                        "amount": "36",
                        "remark_order_no": "X1",
                        "items_summary": "客运服务费（特惠快车）",
                        "invoice_date": "2026-11-10",
                        "travel_date": "2026-11-16",
                        "departure": "校本部",
                        "destination": "云岭机场",
                    },
                    {
                        "id": 1,
                        "kind": "payment",
                        "amount": "36",
                        "order_no": "X1",
                        "items_summary": "特惠快车打车",
                        "paid_on": "2026-11-16",
                        "departure": "校本部",
                        "destination": "云岭机场",
                    },
                ],
            )
        self.assertEqual(response.status_code, 200)
        members = {member["kind"]: member for member in field_mock.call_args[0][0][0]}
        self.assertEqual(members["invoice"]["travel_date"], "2026-11-16")
        self.assertEqual(members["invoice"]["invoice_date"], "2026-11-10")
        self.assertEqual(members["invoice"]["departure"], "校本部")
        self.assertEqual(members["payment"]["paid_on"], "2026-11-16")
        self.assertEqual(members["payment"]["destination"], "云岭机场")

    def test_empty_model_response_falls_back_to_normalized_summary(self):
        """模型返回空时按发票摘要清理，超长收拢到 40 字。"""
        session_id, _ = self._stage([_png_upload("a.png")])
        self.client.force_login(self.student)
        with (
            mock.patch("core.vision.group_suggest", return_value=[]),
            mock.patch("core.vision.field_suggest", return_value={}),
        ):
            response = self._post_pair(
                session_id,
                [{"id": 0, "kind": "invoice", "amount": "100", "items_summary": "超" * 60}],
            )
        self.assertEqual(
            response.json()["suggestions"],
            {"suggestions": [{"title": "超" * 40, "category_id": None}]},
        )

    def test_fallback_uses_first_invoice_with_summary(self):
        """单边组含多张发票时，跳过无摘要的第一张，取第一张有摘要的发票。"""
        session_id, _ = self._stage([_png_upload("a.png"), _png_upload("b.png")])
        self.client.force_login(self.student)
        with override_settings(DEEPSEEK_API_KEY=""):
            response = self._post_pair(
                session_id,
                [
                    {"id": 0, "kind": "invoice", "amount": "100", "invoice_no": "INV1"},
                    {
                        "id": 1,
                        "kind": "invoice",
                        "amount": "100",
                        "invoice_no": "INV1",
                        "items_summary": "*日用杂品*绝缘胶带",
                    },
                ],
            )
        self.assertEqual(
            response.json()["suggestions"]["suggestions"],
            [{"title": "绝缘胶带", "category_id": None}],
        )

    def test_pair_group_includes_order_screenshot(self):
        session_id, _ = self._stage(
            [_png_upload("invoice.png"), _png_upload("payment.png"), _png_upload("order.png")]
        )
        self.client.force_login(self.student)
        with override_settings(DEEPSEEK_API_KEY=""):
            response = self._post_pair(
                session_id,
                [
                    {"id": 0, "kind": "invoice", "amount": "100", "remark_order_no": "X1"},
                    {"id": 1, "kind": "payment", "amount": "100", "order_no": "X1"},
                    {"id": 2, "kind": "order", "order_no": "X1"},
                ],
            )
        data = response.json()
        self.assertEqual(data["groups"], [[0, 1, 2]])
        self.assertEqual(data["unmatched"], [])

    def test_llm_merge_never_attaches_order_screenshot(self):
        """订单截图配不上单号时留在未配对区，LLM 兜底也不能把它并进组。"""
        session_id, _ = self._stage(
            [_png_upload("invoice.png"), _png_upload("payment.png"), _png_upload("order.png")]
        )
        self.client.force_login(self.student)
        with (
            override_settings(DEEPSEEK_API_KEY="test-key"),
            mock.patch(
                "core.vision.group_suggest",
                return_value={"groups": [[0, 1, 2]], "attach": []},
            ) as suggest,
            mock.patch("core.vision.field_suggest", return_value={}),
        ):
            response = self._post_pair(
                session_id,
                [
                    {"id": 0, "kind": "invoice", "amount": "90"},
                    {"id": 1, "kind": "payment", "amount": "100"},
                    {"id": 2, "kind": "order", "order_no": "NOPE"},
                ],
            )
        data = response.json()
        self.assertEqual(data["groups"], [[0, 1]])
        self.assertEqual(
            data["unmatched"],
            [
                {"id": 2, "reason": "平台订单截图不参与金额配平，请加入对应组"},
            ],
        )
        self.assertEqual(data["attach"], [])
        sent_kinds = {record["kind"] for record in suggest.call_args[0][0]}
        self.assertNotIn("order", sent_kinds)

    def test_pair_returns_order_attach_suggestion(self):
        """订单截图作为证据发给模型，建议目标仍是发票加支付的组。"""
        session_id, _ = self._stage(
            [_png_upload("invoice.png"), _png_upload("payment.png"), _png_upload("order.png")]
        )
        self.client.force_login(self.student)
        with (
            override_settings(DEEPSEEK_API_KEY="test-key"),
            mock.patch(
                "core.vision.group_suggest",
                return_value={"groups": [], "attach": [{"id": 2, "group": [0, 1]}]},
            ) as suggest,
            mock.patch("core.vision.field_suggest", return_value={}),
        ):
            response = self._post_pair(
                session_id,
                [
                    {"id": 0, "kind": "invoice", "amount": "100", "remark_order_no": "X1"},
                    {"id": 1, "kind": "payment", "amount": "100", "order_no": "X1"},
                    {"id": 2, "kind": "order", "order_no": "NOPE", "items_summary": "高德行程单"},
                ],
            )
        data = response.json()
        self.assertEqual(data["groups"], [[0, 1]])
        self.assertEqual(data["attach"], [{"id": 2, "group": [0, 1]}])
        self.assertEqual(
            data["unmatched"],
            [{"id": 2, "reason": "平台订单截图不参与金额配平，请加入对应组"}],
        )
        self.assertEqual(suggest.call_args[0][0], [])  # 候选里没有订单截图
        evidence = suggest.call_args.kwargs["evidence"]
        self.assertEqual([record["id"] for record in evidence], [2])
        self.assertEqual(evidence[0]["items_summary"], "高德行程单")
        existing = suggest.call_args.kwargs["existing_groups"]
        self.assertEqual([group["ids"] for group in existing], [[0, 1]])
        self.assertEqual([record["id"] for record in existing[0]["records"]], [0, 1])
        self.assertNotIn("filename", existing[0]["records"][0])

    def test_pair_drops_order_attach_suggestion_to_invalid_group(self):
        """目标组缺发票或支付、或不在本次分组内时丢弃建议，未配对区照旧。"""
        session_id, _ = self._stage(
            [_png_upload("invoice.png"), _png_upload("payment.png"), _png_upload("order.png")]
        )
        self.client.force_login(self.student)
        for target in ([1], [0, 1, 2], [0, 1, 99]):
            with (
                self.subTest(target=target),
                override_settings(DEEPSEEK_API_KEY="test-key"),
                mock.patch(
                    "core.vision.group_suggest",
                    return_value={"groups": [], "attach": [{"id": 2, "group": target}]},
                ),
                mock.patch("core.vision.field_suggest", return_value={}),
            ):
                response = self._post_pair(
                    session_id,
                    [
                        {"id": 0, "kind": "invoice", "amount": "100", "remark_order_no": "X1"},
                        {"id": 1, "kind": "payment", "amount": "100", "order_no": "X1"},
                        {"id": 2, "kind": "order", "order_no": "NOPE"},
                    ],
                )
            self.assertEqual(response.json()["attach"], [])

    def test_pair_drops_attach_for_order_moved_to_solo_group(self):
        """订单截图按规则挂进单边发票组后，模型对它的建议不再返回。"""
        session_id, _ = self._stage(
            [_png_upload("invoice.png"), _png_upload("payment.png"), _png_upload("order.png")]
        )
        self.client.force_login(self.student)
        with (
            override_settings(DEEPSEEK_API_KEY="test-key"),
            mock.patch(
                "core.vision.group_suggest",
                return_value={"groups": [], "attach": [{"id": 2, "group": [3, 4]}]},
            ),
            mock.patch("core.vision.field_suggest", return_value={}),
        ):
            response = self._post_pair(
                session_id,
                [
                    {"id": 0, "kind": "invoice", "amount": "80", "remark_order_no": "X1"},
                    {"id": 1, "kind": "payment", "amount": "50"},
                    {"id": 2, "kind": "order", "order_no": "X1"},
                    {"id": 3, "kind": "invoice", "amount": "100", "remark_order_no": "X2"},
                    {"id": 4, "kind": "payment", "amount": "100", "order_no": "X2"},
                ],
            )
        data = response.json()
        self.assertEqual(data["groups"], [[3, 4]])
        self.assertEqual(data["solo"], [[0, 2]])
        self.assertEqual([entry["id"] for entry in data["unmatched"]], [1])
        self.assertEqual(data["attach"], [])

    def test_pair_attaches_support_to_unique_group_by_amount(self):
        session_id, _ = self._stage(
            [_png_upload("invoice.png"), _png_upload("payment.png"), _png_upload("trip.png")]
        )
        self.client.force_login(self.student)
        with override_settings(DEEPSEEK_API_KEY=""):
            response = self._post_pair(
                session_id,
                [
                    {"id": 0, "kind": "invoice", "amount": "54", "remark_order_no": "X1"},
                    {"id": 1, "kind": "payment", "amount": "54", "order_no": "X1"},
                    {"id": 2, "kind": "support", "amount": "54.00"},
                ],
            )
        data = response.json()
        self.assertEqual(data["groups"], [[0, 1, 2]])
        self.assertEqual(data["unmatched"], [])
        self.assertEqual(data["attach"], [])

    def test_pair_solo_includes_support_attached_by_amount(self):
        session_id, _ = self._stage([_png_upload("invoice.png"), _png_upload("trip.png")])
        self.client.force_login(self.student)
        with override_settings(DEEPSEEK_API_KEY=""):
            response = self._post_pair(
                session_id,
                [
                    {"id": 0, "kind": "invoice", "amount": "100"},
                    {"id": 1, "kind": "support", "amount": "100.00"},
                ],
            )
        data = response.json()
        self.assertEqual(data["solo"], [[0, 1]])
        self.assertEqual(data["unmatched"], [])

    def test_pair_suggests_support_between_same_amount_groups(self):
        """同额证明材料对应两个同额组时不自动挂，模型建议指出其中一组，由人点选。"""
        session_id, _ = self._stage(
            [
                _png_upload("invoice1.png"),
                _png_upload("payment1.png"),
                _png_upload("invoice2.png"),
                _png_upload("payment2.png"),
                _png_upload("trip.png"),
            ]
        )
        self.client.force_login(self.student)
        with (
            override_settings(DEEPSEEK_API_KEY="test-key"),
            mock.patch(
                "core.vision.group_suggest",
                return_value={"groups": [], "attach": [{"id": 4, "group": [2, 3]}]},
            ),
            mock.patch("core.vision.field_suggest", return_value={}),
        ):
            response = self._post_pair(
                session_id,
                [
                    {"id": 0, "kind": "invoice", "amount": "54", "remark_order_no": "X1"},
                    {"id": 1, "kind": "payment", "amount": "54", "order_no": "X1"},
                    {"id": 2, "kind": "invoice", "amount": "54", "remark_order_no": "X2"},
                    {"id": 3, "kind": "payment", "amount": "54", "order_no": "X2"},
                    {"id": 4, "kind": "support", "amount": "54.00"},
                ],
            )
        data = response.json()
        self.assertEqual(data["groups"], [[0, 1], [2, 3]])
        self.assertEqual(data["attach"], [{"id": 4, "group": [2, 3]}])
        self.assertEqual(
            data["unmatched"],
            [{"id": 4, "reason": "证明材料金额没有唯一对应的组，请加入对应组"}],
        )

    def test_pair_keeps_support_when_model_pairs_solo_invoice(self):
        """规则把证明材料挂到单边发票组，模型再把该发票并入组时，证明材料跟到最终组。"""
        session_id, _ = self._stage(
            [_png_upload("invoice.png"), _png_upload("trip.png"), _png_upload("payment.png")]
        )
        self.client.force_login(self.student)
        with (
            override_settings(DEEPSEEK_API_KEY="test-key"),
            mock.patch(
                "core.vision.group_suggest",
                return_value={"groups": [[0, 2]], "attach": []},
            ),
            mock.patch("core.vision.field_suggest", return_value={}),
        ):
            response = self._post_pair(
                session_id,
                [
                    {"id": 0, "kind": "invoice", "amount": "100"},
                    {"id": 1, "kind": "support", "amount": "100.00"},
                    {"id": 2, "kind": "payment", "amount": "130"},
                ],
            )
        data = response.json()
        self.assertEqual(data["groups"], [[0, 2, 1]])
        self.assertEqual(data["solo"], [])
        self.assertEqual(data["unmatched"], [])

    def test_pair_returns_support_attach_suggestion_to_solo_group(self):
        """证明材料摘要作为证据发给模型，建议目标可以是含发票的单边发票组。"""
        session_id, _ = self._stage([_png_upload("invoice.png"), _png_upload("trip.png")])
        self.client.force_login(self.student)
        with (
            override_settings(DEEPSEEK_API_KEY="test-key"),
            mock.patch(
                "core.vision.group_suggest",
                return_value={"groups": [], "attach": [{"id": 1, "group": [0]}]},
            ) as suggest,
            mock.patch("core.vision.field_suggest", return_value={}),
        ):
            response = self._post_pair(
                session_id,
                [
                    {"id": 0, "kind": "invoice", "amount": "99", "remark_order_no": "X9"},
                    {
                        "id": 1,
                        "kind": "support",
                        "amount": "54.00",
                        "items_summary": "高德电子行程单 54.00 元",
                    },
                ],
            )
        data = response.json()
        self.assertEqual(data["groups"], [])
        self.assertEqual(data["solo"], [[0]])
        self.assertEqual(data["attach"], [{"id": 1, "group": [0]}])
        self.assertEqual(
            data["unmatched"],
            [{"id": 1, "reason": "证明材料金额没有唯一对应的组，请加入对应组"}],
        )
        sent_kinds = {record["kind"] for record in suggest.call_args[0][0]}
        self.assertNotIn("support", sent_kinds)  # 证明材料不进候选
        evidence = suggest.call_args.kwargs["evidence"]
        self.assertEqual([record["id"] for record in evidence], [1])
        self.assertEqual(evidence[0]["items_summary"], "高德电子行程单 54.00 元")
        existing = suggest.call_args.kwargs["existing_groups"]
        self.assertEqual([group["ids"] for group in existing], [[0]])

    def test_pair_drops_support_attach_to_group_without_invoice(self):
        """模型给证明材料的目标必须含发票；只有支付的组或不存在的组都丢弃。"""
        session_id, _ = self._stage([_png_upload("invoice.png"), _png_upload("trip.png")])
        self.client.force_login(self.student)
        for target in ([1], [0, 1], [0, 99]):
            with (
                self.subTest(target=target),
                override_settings(DEEPSEEK_API_KEY="test-key"),
                mock.patch(
                    "core.vision.group_suggest",
                    return_value={"groups": [], "attach": [{"id": 1, "group": target}]},
                ),
                mock.patch("core.vision.field_suggest", return_value={}),
            ):
                response = self._post_pair(
                    session_id,
                    [
                        {"id": 0, "kind": "invoice", "amount": "99"},
                        {"id": 1, "kind": "support", "amount": "54.00"},
                    ],
                )
            self.assertEqual(response.json()["attach"], [])

    def test_llm_merge_never_groups_support(self):
        """证明材料只作为证据，模型不能把它并进组；仍在未配对区给建议。"""
        session_id, _ = self._stage(
            [_png_upload("invoice.png"), _png_upload("payment.png"), _png_upload("trip.png")]
        )
        self.client.force_login(self.student)
        with (
            override_settings(DEEPSEEK_API_KEY="test-key"),
            mock.patch(
                "core.vision.group_suggest",
                return_value={"groups": [[0, 1, 2]], "attach": [{"id": 2, "group": [0, 1]}]},
            ) as suggest,
            mock.patch("core.vision.field_suggest", return_value={}),
        ):
            response = self._post_pair(
                session_id,
                [
                    {"id": 0, "kind": "invoice", "amount": "90"},
                    {"id": 1, "kind": "payment", "amount": "100"},
                    {"id": 2, "kind": "support", "amount": "54.00"},
                ],
            )
        data = response.json()
        self.assertEqual(data["groups"], [[0, 1]])
        self.assertEqual(data["attach"], [{"id": 2, "group": [0, 1]}])
        sent_kinds = {record["kind"] for record in suggest.call_args[0][0]}
        self.assertNotIn("support", sent_kinds)

    def test_pair_attaches_order_screenshot_to_solo_invoice(self):
        session_id, _ = self._stage([_png_upload("invoice.png"), _png_upload("order.png")])
        self.client.force_login(self.student)
        with override_settings(DEEPSEEK_API_KEY=""):
            response = self._post_pair(
                session_id,
                [
                    {"id": 0, "kind": "invoice", "amount": "100", "remark_order_no": "X1"},
                    {"id": 1, "kind": "order", "order_no": "X1"},
                ],
            )
        data = response.json()
        self.assertEqual(data["solo"], [[0, 1]])
        self.assertEqual(data["unmatched"], [])

    def test_pair_order_screenshot_follows_solo_invoice_merged_by_model(self):
        """单边发票被模型并入发票加支付组后，挂 attach_to 的订单截图跟入最终组。"""
        session_id, _ = self._stage(
            [_png_upload("invoice.png"), _png_upload("order.png"), _png_upload("payment.png")]
        )
        self.client.force_login(self.student)
        with (
            mock.patch(
                "core.vision.group_suggest",
                return_value={"groups": [[0, 2]], "attach": []},
            ),
            mock.patch("core.vision.field_suggest", return_value={}),
        ):
            response = self._post_pair(
                session_id,
                [
                    {"id": 0, "kind": "invoice", "amount": "100", "remark_order_no": "X1"},
                    {"id": 1, "kind": "order", "order_no": "X1"},
                    {"id": 2, "kind": "payment", "amount": "150", "order_no": "X9"},
                ],
            )
        data = response.json()
        self.assertEqual(data["groups"], [[0, 2, 1]])
        self.assertEqual(data["solo"], [])
        self.assertEqual(data["unmatched"], [])

    def test_pair_same_amount_supports_stay_unmatched_with_suggestions(self):
        """同额两张证明材料不自动挂组，仍留在未配对区并保留模型归属建议。"""
        session_id, _ = self._stage(
            [
                _png_upload("invoice.png"),
                _png_upload("payment.png"),
                _png_upload("a.png"),
                _png_upload("b.png"),
            ]
        )
        self.client.force_login(self.student)
        with (
            mock.patch(
                "core.vision.group_suggest",
                return_value={
                    "groups": [],
                    "attach": [{"id": 2, "group": [0, 1]}, {"id": 3, "group": [0, 1]}],
                },
            ),
            mock.patch("core.vision.field_suggest", return_value={}),
        ):
            response = self._post_pair(
                session_id,
                [
                    {"id": 0, "kind": "invoice", "amount": "30", "remark_order_no": "X1"},
                    {"id": 1, "kind": "payment", "amount": "54", "order_no": "X1"},
                    {"id": 2, "kind": "support", "amount": "54.00"},
                    {"id": 3, "kind": "support", "amount": "54.00"},
                ],
            )
        data = response.json()
        self.assertEqual(data["groups"], [[0, 1]])
        self.assertEqual(
            data["unmatched"],
            [
                {"id": 2, "reason": "证明材料同额多于一张，请加入对应组"},
                {"id": 3, "reason": "证明材料同额多于一张，请加入对应组"},
            ],
        )
        self.assertEqual(
            data["attach"],
            [{"id": 2, "group": [0, 1]}, {"id": 3, "group": [0, 1]}],
        )

    def test_pair_keeps_suggestion_after_order_screenshot_follows_group(self):
        """补齐步骤向最终组追加订单截图后，指向同一组的证明材料建议仍然保留。"""
        session_id, _ = self._stage(
            [
                _png_upload("invoice.png"),
                _png_upload("order.png"),
                _png_upload("payment.png"),
                _png_upload("trip.png"),
            ]
        )
        self.client.force_login(self.student)
        with (
            mock.patch(
                "core.vision.group_suggest",
                return_value={"groups": [[0, 2]], "attach": [{"id": 3, "group": [0, 2]}]},
            ),
            mock.patch("core.vision.field_suggest", return_value={}),
        ):
            response = self._post_pair(
                session_id,
                [
                    {"id": 0, "kind": "invoice", "amount": "100", "remark_order_no": "X1"},
                    {"id": 1, "kind": "order", "order_no": "X1"},
                    {"id": 2, "kind": "payment", "amount": "150", "order_no": "X9"},
                    {"id": 3, "kind": "support", "amount": "54.00"},
                ],
            )
        data = response.json()
        self.assertEqual(data["groups"], [[0, 2, 1]])
        self.assertEqual(
            data["unmatched"],
            [{"id": 3, "reason": "证明材料金额没有唯一对应的组，请加入对应组"}],
        )
        self.assertEqual(data["attach"], [{"id": 3, "group": [0, 2]}])

    def test_pair_reports_duplicate_files_by_content_hash(self):
        session_id, file_ids = self._stage(
            [_png_upload("a.png"), _png_upload("b.png"), _variant_upload("c.png")]
        )
        self.client.force_login(self.student)
        with override_settings(DEEPSEEK_API_KEY=""):
            response = self._post_pair(
                session_id,
                [
                    {"id": 0, "file_id": file_ids[0], "kind": "invoice", "amount": "10"},
                    {"id": 1, "file_id": file_ids[1], "kind": "invoice", "amount": "10"},
                    {"id": 2, "file_id": file_ids[2], "kind": "invoice", "amount": "10"},
                ],
            )
        data = response.json()
        self.assertEqual(data["duplicates"]["summary"], {"groups": 1, "files": 2})
        self.assertEqual(data["duplicates"]["groups"][0]["ids"], [0, 1])
        evidence = data["duplicates"]["groups"][0]["evidence"]
        self.assertEqual([hit["key"] for hit in evidence], ["file_hash"])
        self.assertRegex(evidence[0]["value"], r"^[0-9a-f]{64}$")

    def test_pair_reports_same_invoice_no_from_record_fields(self):
        session_id, file_ids = self._stage([_png_upload("a.png"), _variant_upload("b.png")])
        self.client.force_login(self.student)
        with override_settings(DEEPSEEK_API_KEY=""):
            response = self._post_pair(
                session_id,
                [
                    {"id": 0, "file_id": file_ids[0], "kind": "invoice", "invoice_no": "INV1"},
                    {"id": 1, "file_id": file_ids[1], "kind": "invoice", "invoice_no": "INV1"},
                ],
            )
        data = response.json()
        self.assertEqual(
            data["duplicates"]["groups"],
            [
                {
                    "ids": [0, 1],
                    "evidence": [{"key": "invoice_no", "value": "INV1"}],
                }
            ],
        )

    def test_pair_tolerates_non_string_file_id(self):
        """记录里的 file_id 非字符串时只跳过哈希回填，不能让判重 500。"""
        session_id, _ = self._stage([_png_upload("a.png")])
        self.client.force_login(self.student)
        with override_settings(DEEPSEEK_API_KEY=""):
            response = self._post_pair(
                session_id,
                [
                    {"id": 0, "file_id": [], "kind": "invoice", "invoice_no": "INV1"},
                    {"id": 1, "file_id": {"x": 1}, "kind": "invoice", "invoice_no": "INV1"},
                ],
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json()["duplicates"]["groups"],
            [
                {
                    "ids": [0, 1],
                    "evidence": [{"key": "invoice_no", "value": "INV1"}],
                }
            ],
        )

    def test_pair_without_stored_hashes_keeps_number_evidence(self):
        """会话元数据没有哈希时，判重仍按单号给出证据，不因缺哈希报错。"""
        session_id, file_ids = self._stage([_png_upload("a.png"), _variant_upload("b.png")])
        self.client.force_login(self.student)
        session = staging.session_dir(session_id, self.student.id)
        (session / "meta.json").write_text(
            json.dumps({"user_id": self.student.id}), encoding="utf-8"
        )
        with override_settings(DEEPSEEK_API_KEY=""):
            response = self._post_pair(
                session_id,
                [
                    {"id": 0, "file_id": file_ids[0], "kind": "invoice", "invoice_no": "INV1"},
                    {"id": 1, "file_id": file_ids[1], "kind": "invoice", "invoice_no": "INV1"},
                ],
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json()["duplicates"]["groups"],
            [
                {
                    "ids": [0, 1],
                    "evidence": [{"key": "invoice_no", "value": "INV1"}],
                }
            ],
        )

    def test_unmatched_invoices_extracted_to_solo_groups(self):
        session_id, _ = self._stage([_png_upload("a.png"), _png_upload("b.png")])
        self.client.force_login(self.student)
        with override_settings(DEEPSEEK_API_KEY=""):
            response = self._post_pair(
                session_id,
                [
                    {"id": 0, "kind": "invoice", "amount": "100", "invoice_no": "INV1"},
                    {"id": 1, "kind": "invoice", "amount": "100", "invoice_no": "INV1"},
                    {"id": 2, "kind": "payment", "amount": "999", "order_no": "Z9"},
                ],
            )
        data = response.json()
        self.assertEqual(data["groups"], [])
        self.assertEqual(sorted(data["solo"]), [[0, 1]])  # 同发票号码重复拍摄并为一组
        self.assertEqual([entry["id"] for entry in data["unmatched"]], [2])

    def test_llm_groups_merged_with_suggestions(self):
        session_id, _ = self._stage([_png_upload("a.png"), _png_upload("b.png")])
        self.client.force_login(self.student)
        with (
            mock.patch(
                "core.vision.group_suggest",
                return_value={"groups": [[0, 1]], "attach": []},
            ) as group_mock,
            mock.patch(
                "core.vision.field_suggest",
                return_value={
                    "suggestions": [{"title": "打印费", "category_id": self.category.pk}]
                },
            ) as field_mock,
        ):
            response = self._post_pair(
                session_id,
                [
                    {"id": 0, "kind": "invoice", "amount": "30"},
                    {"id": 1, "kind": "payment", "amount": "35", "order_no": "Z9"},
                ],
            )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["groups"], [[0, 1]])
        self.assertEqual(data["unmatched"], [])
        self.assertEqual(group_mock.call_args[0][0][0]["id"], 0)
        self.assertEqual(field_mock.call_args[0][0][0][0]["id"], 0)
        self.assertEqual(data["suggestions"]["suggestions"][0]["title"], "打印费")

    def test_item_stays_unmatched_and_skips_llm_pairing(self):
        session_id, _ = self._stage(
            [_png_upload("a.png"), _png_upload("b.png"), _png_upload("c.png")]
        )
        self.client.force_login(self.student)
        with (
            mock.patch(
                "core.vision.group_suggest",
                return_value={"groups": [[0, 1, 2]], "attach": []},
            ) as group_mock,
            mock.patch("core.vision.field_suggest", return_value={}),
        ):
            response = self._post_pair(
                session_id,
                [
                    {"id": 0, "kind": "invoice", "amount": "10"},
                    {"id": 1, "kind": "payment", "amount": "10"},
                    {"id": 2, "kind": "item"},
                ],
            )
        data = response.json()
        self.assertEqual(data["groups"], [[0, 1]])
        self.assertEqual(
            data["unmatched"],
            [
                {"id": 2, "reason": "实物图不参与自动配对，请加入对应组"},
            ],
        )
        self.assertFalse(group_mock.called)

    def test_llm_group_without_payment_dropped(self):
        """LLM 给出的纯发票组无法提交：丢弃，发票走单边发票组流程。"""
        session_id, _ = self._stage(
            [_png_upload("a.png"), _png_upload("b.png"), _png_upload("c.png")]
        )
        self.client.force_login(self.student)
        with (
            mock.patch(
                "core.vision.group_suggest", return_value={"groups": [[0, 1]], "attach": []}
            ),
            mock.patch("core.vision.field_suggest", return_value={}),
        ):
            response = self._post_pair(
                session_id,
                [
                    {"id": 0, "kind": "invoice", "amount": "30"},
                    {"id": 1, "kind": "invoice", "amount": "35"},
                    {"id": 2, "kind": "payment", "amount": "70"},
                ],
            )
        data = response.json()
        self.assertEqual(data["groups"], [])
        self.assertEqual(sorted(data["solo"]), [[0], [1]])
        self.assertEqual([entry["id"] for entry in data["unmatched"]], [2])

    def test_invalid_json_is_rejected(self):
        self.client.force_login(self.student)
        response = self.client.post(
            "/items/batch/pair/", "not json", content_type="application/json"
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"], "请求体不是合法 JSON")

    def test_invalid_session_is_rejected(self):
        self.client.force_login(self.student)
        response = self._post_pair(None, [])
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"], "会话无效")

    def test_malformed_records_is_rejected(self):
        session_id, _ = self._stage([_png_upload("a.png")])
        self.client.force_login(self.student)
        response = self.client.post(
            "/items/batch/pair/",
            json.dumps({"session_id": session_id, "records": "nope"}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"], "缺少 records 列表")

    def test_records_element_must_be_object(self):
        session_id, _ = self._stage([_png_upload("a.png")])
        self.client.force_login(self.student)
        response = self._post_pair(session_id, ["nope"])
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"], "records 元素必须是对象")

    def test_requires_login(self):
        response = self.client.post("/items/batch/pair/", "{}", content_type="application/json")
        self.assertEqual(response.status_code, 302)


class ItemSuggestionTests(SubmissionTestCase):
    """侧边栏发票建议：模型建议优先，缺省按发票摘要清理兜底，不写库。"""

    def _post_suggest(self, records):
        return self.client.post(
            "/items/suggest/",
            json.dumps({"records": records}),
            content_type="application/json",
        )

    def test_returns_model_title_and_category(self):
        self.client.force_login(self.student)
        with (
            override_settings(DEEPSEEK_API_KEY="test-key"),
            mock.patch(
                "core.vision.field_suggest",
                return_value={
                    "suggestions": [{"title": "打印费", "category_id": self.category.pk}]
                },
            ),
        ):
            response = self._post_suggest(
                [{"kind": "invoice", "amount": "10", "items_summary": "A4 纸"}]
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json()["suggestion"],
            {"title": "打印费", "category_id": self.category.pk},
        )

    def test_payload_carries_transport_dates_and_places(self):
        """侧边栏建议的模型载荷带上日期与起终点，供交通明细写成路线加日期。"""
        self.client.force_login(self.student)
        records = [
            {
                "kind": "invoice",
                "amount": "36",
                "items_summary": "客运服务费（特惠快车）",
                "invoice_date": "2026-11-10",
                "travel_date": "2026-11-16",
                "paid_on": "",
                "departure": "校本部",
                "destination": "云岭机场",
            }
        ]
        with (
            override_settings(DEEPSEEK_API_KEY="test-key"),
            mock.patch("core.vision.field_suggest", return_value={}) as field_mock,
        ):
            response = self._post_suggest(records)
        self.assertEqual(response.status_code, 200)
        sent = field_mock.call_args[0][0][0][0]
        self.assertEqual(sent["invoice_date"], "2026-11-10")
        self.assertEqual(sent["travel_date"], "2026-11-16")
        self.assertEqual(sent["departure"], "校本部")
        self.assertEqual(sent["destination"], "云岭机场")

    def test_payload_includes_payment_and_support_for_transport(self):
        """侧边栏建议带上支付记录与行程单，路线与出行日期不只靠发票。"""
        self.client.force_login(self.student)
        records = [
            {
                "kind": "invoice",
                "amount": "36",
                "items_summary": "客运服务费（特惠快车）",
                "invoice_date": "2026-11-10",
            },
            {
                "kind": "payment",
                "amount": "36",
                "items_summary": "特惠快车打车",
                "paid_on": "2026-11-16",
                "departure": "校本部",
                "destination": "云岭机场",
            },
            {
                "kind": "support",
                "amount": "36",
                "items_summary": "高德电子行程单",
                "travel_date": "2026-11-16",
                "departure": "校本部",
                "destination": "云岭机场",
            },
        ]
        with (
            override_settings(DEEPSEEK_API_KEY="test-key"),
            mock.patch("core.vision.field_suggest", return_value={}) as field_mock,
        ):
            response = self._post_suggest(records)
        self.assertEqual(response.status_code, 200)
        sent = field_mock.call_args[0][0][0]
        self.assertEqual([member["kind"] for member in sent], ["invoice", "payment", "support"])
        self.assertEqual(sent[1]["paid_on"], "2026-11-16")
        self.assertEqual(sent[1]["departure"], "校本部")
        self.assertEqual(sent[2]["travel_date"], "2026-11-16")
        self.assertEqual(sent[2]["destination"], "云岭机场")

    def test_falls_back_to_normalized_summary_without_model(self):
        self.client.force_login(self.student)
        with override_settings(DEEPSEEK_API_KEY=""):
            response = self._post_suggest(
                [
                    {
                        "kind": "invoice",
                        "amount": "10",
                        "items_summary": "*日用杂品*绝缘胶带、*软饮料*宝矿力",
                    }
                ]
            )
        self.assertEqual(
            response.json()["suggestion"],
            {"title": "绝缘胶带、宝矿力", "category_id": None},
        )

    def test_fallback_collapses_overlong_summary(self):
        self.client.force_login(self.student)
        with override_settings(DEEPSEEK_API_KEY=""):
            response = self._post_suggest(
                [{"kind": "invoice", "amount": "10", "items_summary": "超" * 60}]
            )
        self.assertEqual(
            response.json()["suggestion"],
            {"title": "超" * 40, "category_id": None},
        )

    def test_non_invoice_records_have_no_suggestion(self):
        self.client.force_login(self.student)
        with override_settings(DEEPSEEK_API_KEY=""):
            response = self._post_suggest(
                [{"kind": "payment", "amount": "10", "items_summary": "微信支付"}]
            )
        self.assertIsNone(response.json()["suggestion"])

    def test_non_string_summary_does_not_crash(self):
        self.client.force_login(self.student)
        with override_settings(DEEPSEEK_API_KEY=""):
            response = self._post_suggest(
                [{"kind": "invoice", "amount": "10", "items_summary": 123}]
            )
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.json()["suggestion"])

    def test_model_payload_caps_invoice_count_and_summary(self):
        self.client.force_login(self.student)
        records = [
            {"kind": "invoice", "amount": "1", "items_summary": "长" * 500} for _ in range(25)
        ]
        with (
            override_settings(DEEPSEEK_API_KEY="test-key"),
            mock.patch("core.vision.field_suggest", return_value={}) as field_mock,
        ):
            response = self._post_suggest(records)
        self.assertEqual(response.status_code, 200)
        sent = field_mock.call_args[0][0][0]
        self.assertEqual(len(sent), 20)
        self.assertTrue(all(len(member["items_summary"]) == 200 for member in sent))

    def test_suggestion_does_not_write(self):
        self.client.force_login(self.student)
        item_count = Item.objects.count()
        with override_settings(DEEPSEEK_API_KEY=""):
            self._post_suggest([{"kind": "invoice", "amount": "10", "items_summary": "A4 纸"}])
        self.assertEqual(Item.objects.count(), item_count)
        self.assertFalse(Item.objects.exists())

    def test_requires_login(self):
        response = self._post_suggest([{"kind": "invoice", "items_summary": "A4 纸"}])
        self.assertEqual(response.status_code, 302)

    def test_malformed_records_is_rejected(self):
        self.client.force_login(self.student)
        response = self.client.post(
            "/items/suggest/",
            json.dumps({"records": "nope"}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"], "缺少 records 列表")


@override_settings(DEEPSEEK_API_KEY="test-key")
class VisionRequestShapeTests(SimpleTestCase):
    def test_group_suggest_sends_content_as_part_list(self):
        """group_suggest/field_suggest 的 content 参数为结构化消息体。"""
        from core import vision

        response = {"choices": [{"message": {"content": '{"groups": []}'}}]}
        with mock.patch.object(vision, "_post", return_value=response) as post_mock:
            vision.group_suggest([{"id": 0, "kind": "invoice", "amount": "10"}])
        payload = post_mock.call_args[0][0]
        content = payload["messages"][0]["content"]
        self.assertIsInstance(content, list)
        self.assertEqual(content[0]["type"], "text")

    def test_field_suggest_prompt_states_title_rules(self):
        """提示词写明明细长度上限、顿号连接、数量后缀、概括与去星号前缀。"""
        from core import vision

        response = {"choices": [{"message": {"content": '{"suggestions": []}'}}]}
        with mock.patch.object(vision, "_post", return_value=response) as post_mock:
            vision.field_suggest(
                [[{"id": 0, "kind": "invoice", "amount": "10", "items_summary": "打印"}]],
                [{"id": 1, "name": "书籍", "description": ""}],
            )
        text = post_mock.call_args[0][0]["messages"][0]["content"][0]["text"]
        for phrase in ("40 字", "顿号", "×N", "等 N 件", "*品类*", "单边发票组"):
            self.assertIn(phrase, text)

    def test_detect_prompt_states_transport_fields(self):
        """识别提示词要求返回日期与起终点字段。"""
        from core import vision

        expected = {
            vision.DETECT_PROMPT: (
                "invoice_date",
                "travel_date",
                "paid_on",
                "departure",
                "destination",
            ),
            vision.INVOICE_PROMPT: ("invoice_date", "travel_date", "departure", "destination"),
            vision.PAYMENT_PROMPT: ("paid_on", "departure", "destination"),
            vision.SUPPORT_PROMPT: ("travel_date", "departure", "destination"),
        }
        for prompt, fields in expected.items():
            for field in fields:
                self.assertIn(field, prompt)

    def test_field_suggest_prompt_states_transport_title_rules(self):
        """交通类别的标题格式、日期优先级与缺端点兜底写进提示词。"""
        from core import vision

        response = {"choices": [{"message": {"content": '{"suggestions": []}'}}]}
        with mock.patch.object(vision, "_post", return_value=response) as post_mock:
            vision.field_suggest(
                [[{"id": 0, "kind": "invoice", "amount": "10", "items_summary": "打印"}]],
                [{"id": 1, "name": "书籍", "description": ""}],
            )
        text = post_mock.call_args[0][0]["messages"][0]["content"][0]["text"]
        for phrase in (
            "市内交通费",
            "高铁/飞机/火车",
            "出发地到目的地",
            "YYYY-MM-DD",
            "行程单",
            "支付交易日期",
            "发票开票日期",
            "半段",
        ):
            self.assertIn(phrase, text)

    def test_merge_page_results_keeps_first_nonempty_transport_fields(self):
        """多页合并时日期与起终点取首个非空值。"""
        from core import vision

        pages = [
            {"kind": "invoice", "invoice_amount": 160.0, "travel_date": ""},
            {
                "kind": "invoice",
                "invoice_amount": 160.0,
                "travel_date": "2026-11-16",
                "departure": "云岭南站",
                "destination": "北原西站",
                "invoice_date": "2026-11-10",
            },
        ]
        merged = vision._merge_page_results(pages)
        self.assertEqual(merged["travel_date"], "2026-11-16")
        self.assertEqual(merged["departure"], "云岭南站")
        self.assertEqual(merged["destination"], "北原西站")
        self.assertEqual(merged["invoice_date"], "2026-11-10")

    def test_merge_page_results_sums_payments_and_keeps_first_no(self):
        """多笔支付合一份 PDF：金额相加，单号取首个。类型不一致提示拆页。"""
        from core import vision

        pages = [
            {"kind": "payment", "amount": 100.0, "order_no": "A1"},
            {"kind": "payment", "amount": 50.0, "order_no": "B2"},
            {"kind": "payment", "amount": 10.0, "order_no": "C3"},
        ]
        merged = vision._merge_page_results(pages)
        self.assertEqual(merged["kind"], "payment")
        self.assertEqual(merged["amount"], 160.0)
        self.assertEqual(merged["order_no"], "A1")
        # 各页类型不一致不再静默退回首页，标未识别并提示拆页（#177）
        mixed = [{"kind": "invoice", "amount": 20.0}, {"kind": "payment", "amount": 20.0}]
        merged = vision._merge_page_results(mixed)
        self.assertEqual(merged["kind"], "unknown")
        self.assertTrue(merged["needs_review"])
        self.assertIn("请拆分后分别上传", merged["review_reason"])

    def test_merge_page_results_invoice_takes_first_amount(self):
        """发票多页（重复打印）金额不累加。"""
        from core import vision

        pages = [
            {"kind": "invoice", "invoice_amount": 160.0},
            {"kind": "invoice", "invoice_amount": 160.0},
        ]
        self.assertEqual(vision._merge_page_results(pages)["invoice_amount"], 160.0)


class ModelCallPolicyTests(SimpleTestCase):
    """模型调用的超时、重试与熔断策略（ADR-0050）。"""

    def setUp(self):
        llm.reset_breaker()
        self.addCleanup(llm.reset_breaker)
        sleep = mock.patch("core.llm.time.sleep")
        self.sleep = sleep.start()
        self.addCleanup(sleep.stop)

    def _payload(self, thinking=False):
        payload = {"model": "m", "messages": [{"role": "user", "content": "x"}]}
        if thinking:
            payload["thinking"] = {"type": "disabled"}
        return payload

    def _response(self, content="ok"):
        return BytesIO(json.dumps({"choices": [{"message": {"content": content}}]}).encode())

    def _http_error(self, code, retry_after=None, body=b"err"):
        headers = {} if retry_after is None else {"Retry-After": str(retry_after)}
        return urllib.error.HTTPError("http://example.test", code, "err", headers, BytesIO(body))

    def test_detect_call_uses_detect_timeout(self):
        """识别、配对与建议走识别类超时。"""
        with (
            mock.patch("core.llm.post", return_value={}) as post,
            override_settings(MODEL_TIMEOUT_DETECT=30, MODEL_TIMEOUT_ASSISTANT=60),
        ):
            vision._post(self._payload())
        self.assertEqual(post.call_args.kwargs["timeout"], 30)

    def test_assistant_call_uses_assistant_timeout(self):
        """助手走自己的超时。"""
        with (
            mock.patch("core.llm.post", return_value={}) as post,
            override_settings(MODEL_TIMEOUT_DETECT=30, MODEL_TIMEOUT_ASSISTANT=60),
        ):
            assistant._post(self._payload())
        self.assertEqual(post.call_args.kwargs["timeout"], 60)

    def test_retry_after_within_cap_is_waited_then_retried(self):
        """429 的 Retry-After 不超过上限时按它等待再重试。"""
        with mock.patch(
            "core.llm.urllib.request.urlopen",
            side_effect=[self._http_error(429, retry_after=1), self._response()],
        ) as urlopen:
            result = llm.post(self._payload(), timeout=30)
        self.assertEqual(result["choices"][0]["message"]["content"], "ok")
        self.assertEqual(urlopen.call_count, 2)
        self.assertEqual(self.sleep.call_args.args[0], 1.0)

    def test_retry_after_over_cap_fails_without_second_request(self):
        """Retry-After 超过上限时直接放弃，不再撞一次上游。"""
        with mock.patch(
            "core.llm.urllib.request.urlopen",
            side_effect=[self._http_error(429, retry_after=30), self._response()],
        ) as urlopen:
            self.assertIsNone(llm.post(self._payload(), timeout=30))
        self.assertEqual(urlopen.call_count, 1)
        self.sleep.assert_not_called()

    def test_retry_after_http_date_is_parsed(self):
        """Retry-After 支持 HTTP 日期写法。"""
        now = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
        header = format_datetime(now + timedelta(seconds=1))
        with (
            mock.patch("core.llm.datetime") as clock,
            mock.patch(
                "core.llm.urllib.request.urlopen",
                side_effect=[self._http_error(429, retry_after=header), self._response()],
            ) as urlopen,
        ):
            clock.now.return_value = now
            self.assertIsNotNone(llm.post(self._payload(), timeout=30))
        self.assertEqual(urlopen.call_count, 2)
        self.assertEqual(self.sleep.call_args.args[0], 1.0)

    def test_server_error_retries_once_with_backoff(self):
        """5xx 退避 2 s 加抖动后重试一次。"""
        with mock.patch(
            "core.llm.urllib.request.urlopen",
            side_effect=[self._http_error(503), self._response()],
        ) as urlopen:
            self.assertIsNotNone(llm.post(self._payload(), timeout=30))
        self.assertEqual(urlopen.call_count, 2)
        delay = self.sleep.call_args.args[0]
        self.assertGreaterEqual(delay, 2.0)
        self.assertLessEqual(delay, 2.3)

    def test_client_error_is_not_retried(self):
        """其余 4xx 不重试。"""
        with mock.patch(
            "core.llm.urllib.request.urlopen", side_effect=self._http_error(403)
        ) as urlopen:
            self.assertIsNone(llm.post(self._payload(), timeout=30))
        self.assertEqual(urlopen.call_count, 1)

    def test_read_timeout_retries_once_then_gives_up(self):
        """读超时算可恢复失败，最多 2 次尝试。"""
        with mock.patch(
            "core.llm.urllib.request.urlopen", side_effect=[TimeoutError(), TimeoutError()]
        ) as urlopen:
            self.assertIsNone(llm.post(self._payload(), timeout=30))
        self.assertEqual(urlopen.call_count, 2)
        self.assertEqual(self.sleep.call_count, 1)

    def test_thinking_parameter_is_stripped_on_400(self):
        """400 且带 thinking 时去掉参数重试。"""
        payload = self._payload(thinking=True)
        with mock.patch(
            "core.llm.urllib.request.urlopen",
            side_effect=[self._http_error(400, body=b"thinking"), self._response()],
        ) as urlopen:
            self.assertIsNotNone(llm.post(payload, timeout=30))
        first = json.loads(urlopen.call_args_list[0].args[0].data)
        second = json.loads(urlopen.call_args_list[1].args[0].data)
        self.assertIn("thinking", first)
        self.assertNotIn("thinking", second)
        self.assertIn("thinking", payload)

    def test_malformed_response_is_not_retried(self):
        """响应不是合法 JSON 时不重试。"""
        with mock.patch(
            "core.llm.urllib.request.urlopen", return_value=BytesIO(b"not json")
        ) as urlopen:
            self.assertIsNone(llm.post(self._payload(), timeout=30))
        self.assertEqual(urlopen.call_count, 1)

    def test_breaker_opens_after_five_consecutive_failures(self):
        """连续 5 次可恢复失败后熔断，后续请求不再发往上游。"""
        with mock.patch(
            "core.llm.urllib.request.urlopen", side_effect=self._http_error(503)
        ) as urlopen:
            for _ in range(5):
                self.assertIsNone(llm.post(self._payload(), timeout=30))
            calls_before = urlopen.call_count
            self.assertIsNone(llm.post(self._payload(), timeout=30))
        self.assertEqual(urlopen.call_count, calls_before)

    def test_breaker_ignores_non_retryable_errors(self):
        """不可恢复的 4xx 不计入熔断计数。"""
        with mock.patch(
            "core.llm.urllib.request.urlopen", side_effect=self._http_error(403)
        ) as urlopen:
            for _ in range(6):
                llm.post(self._payload(), timeout=30)
        self.assertEqual(urlopen.call_count, 6)

    def test_breaker_half_open_probe_closes_breaker(self):
        """冷却结束后放行一个探测，成功即关闭熔断。"""
        clock = [1000.0]
        with (
            mock.patch("core.llm.time.monotonic", side_effect=lambda: clock[0]),
            mock.patch(
                "core.llm.urllib.request.urlopen", side_effect=self._http_error(503)
            ) as failing,
        ):
            for _ in range(5):
                llm.post(self._payload(), timeout=30)
            blocked_calls = failing.call_count
            self.assertIsNone(llm.post(self._payload(), timeout=30))
            self.assertEqual(failing.call_count, blocked_calls)
            clock[0] += 31
            with mock.patch(
                "core.llm.urllib.request.urlopen", return_value=self._response()
            ) as probe:
                self.assertIsNotNone(llm.post(self._payload(), timeout=30))
                self.assertEqual(probe.call_count, 1)
            with mock.patch(
                "core.llm.urllib.request.urlopen", return_value=self._response()
            ) as again:
                self.assertIsNotNone(llm.post(self._payload(), timeout=30))
                self.assertEqual(again.call_count, 1)

    def test_breaker_opening_on_failure_stops_retry(self):
        """触发熔断的那次调用不再发第二次尝试。"""
        with (
            override_settings(MODEL_BREAKER_FAILURES=1),
            mock.patch(
                "core.llm.urllib.request.urlopen", side_effect=self._http_error(503)
            ) as urlopen,
        ):
            self.assertIsNone(llm.post(self._payload(), timeout=30))
        self.assertEqual(urlopen.call_count, 1)

    def test_breaker_half_open_probe_failure_reopens_cooldown(self):
        """探测失败后重新打开冷却，探测本身不重试，随后调用被拦截。"""
        clock = [1000.0]
        with mock.patch("core.llm.time.monotonic", side_effect=lambda: clock[0]):
            with mock.patch("core.llm.urllib.request.urlopen", side_effect=self._http_error(503)):
                for _ in range(5):
                    llm.post(self._payload(), timeout=30)
            clock[0] += 31
            with mock.patch(
                "core.llm.urllib.request.urlopen", side_effect=self._http_error(503)
            ) as probe:
                self.assertIsNone(llm.post(self._payload(), timeout=30))
                self.assertEqual(probe.call_count, 1)
            with mock.patch("core.llm.urllib.request.urlopen") as blocked:
                self.assertIsNone(llm.post(self._payload(), timeout=30))
                self.assertIsNone(assistant._post(self._payload()))
            blocked.assert_not_called()

    def test_breaker_is_shared_by_detect_and_assistant(self):
        """识别与助手共用同一个熔断。"""
        with mock.patch("core.llm.urllib.request.urlopen", side_effect=self._http_error(503)):
            for _ in range(5):
                llm.post(self._payload(), timeout=30)
        with mock.patch("core.llm.urllib.request.urlopen") as urlopen:
            self.assertIsNone(vision._post(self._payload()))
            self.assertIsNone(assistant._post(self._payload()))
        urlopen.assert_not_called()


@override_settings(DEEPSEEK_API_KEY="test-key")
class BatchAgentRoundTests(SubmissionTestCase):
    def _stage_two(self):
        self.client.force_login(self.student)
        response = self.client.post(
            "/items/batch/stage/",
            {"files": [_png_upload("发票.png"), _png_upload("支付.png")]},
        )
        data = response.json()
        return data["session_id"], data["files"][0]["id"], data["files"][1]["id"]

    def test_grouped_payment_missing_order_no_is_reread(self):
        """成组缺平台单号的支付记录进入重读，补到的单号写回并给出核对文案。"""
        session_id, invoice_id, payment_id = self._stage_two()
        payment_reread = {"kind": "payment", "amount": 100.0, "order_no": ALIPAY_ORDER_NO}
        with (
            mock.patch("core.vision.group_suggest", return_value={"groups": [], "attach": []}),
            mock.patch("core.vision.field_suggest", return_value={}),
            mock.patch("core.vision.reread", return_value=payment_reread) as reread_mock,
        ):
            response = self.client.post(
                "/items/batch/agent-round/",
                json.dumps(
                    {
                        "session_id": session_id,
                        "records": [
                            {
                                "id": 0,
                                "file_id": invoice_id,
                                "kind": "invoice",
                                "amount": "100",
                                "filename": "发票.png",
                            },
                            {
                                "id": 1,
                                "file_id": payment_id,
                                "kind": "payment",
                                "amount": "100",
                                "filename": "支付.png",
                            },
                        ],
                    }
                ),
                content_type="application/json",
            )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["groups"], [[0, 1]])  # 补号只补字段，配对结果不变
        self.assertEqual(data["records"][1]["order_no"], ALIPAY_ORDER_NO)
        self.assertEqual(reread_mock.call_count, 1)  # 已配成组，只重读缺号的支付记录
        self.assertEqual(reread_mock.call_args[0][1], "支付.png")
        self.assertTrue(
            any("已补抄平台单号，请核对" in action["text"] for action in data["actions"])
        )

    def test_grouped_payment_malformed_order_no_is_reread(self):
        """已成组支付记录的平台单号格式不符（折行少读一位）时同样重读补正。"""
        session_id, invoice_id, payment_id = self._stage_two()
        payment_reread = {"kind": "payment", "amount": 100.0, "order_no": ALIPAY_ORDER_NO}
        with (
            mock.patch("core.vision.group_suggest", return_value={"groups": [], "attach": []}),
            mock.patch("core.vision.field_suggest", return_value={}),
            mock.patch("core.vision.reread", return_value=payment_reread) as reread_mock,
        ):
            response = self.client.post(
                "/items/batch/agent-round/",
                json.dumps(
                    {
                        "session_id": session_id,
                        "records": [
                            {
                                "id": 0,
                                "file_id": invoice_id,
                                "kind": "invoice",
                                "amount": "100",
                                "filename": "发票.png",
                            },
                            {
                                "id": 1,
                                "file_id": payment_id,
                                "kind": "payment",
                                "amount": "100",
                                "order_no": "420000326720261203667052125",
                                "filename": "支付.png",
                            },
                        ],
                    }
                ),
                content_type="application/json",
            )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(reread_mock.call_count, 1)
        self.assertIn("折行", json.loads(reread_mock.call_args[0][2])["重点核对"])
        self.assertEqual(data["records"][1]["order_no"], ALIPAY_ORDER_NO)
        self.assertFalse(data["records"][1]["needs_review"])
        self.assertTrue(
            any("已补抄平台单号，请核对" in action["text"] for action in data["actions"])
        )

    def test_grouped_payment_malformed_order_no_kept_when_reread_fails(self):
        """重读没改到单号时不报错，保留原值并继续标存疑。"""
        session_id, invoice_id, payment_id = self._stage_two()
        payment_reread = {"kind": "payment", "amount": 100.0}
        with (
            mock.patch("core.vision.group_suggest", return_value={"groups": [], "attach": []}),
            mock.patch("core.vision.field_suggest", return_value={}),
            mock.patch("core.vision.reread", return_value=payment_reread),
        ):
            response = self.client.post(
                "/items/batch/agent-round/",
                json.dumps(
                    {
                        "session_id": session_id,
                        "records": [
                            {
                                "id": 0,
                                "file_id": invoice_id,
                                "kind": "invoice",
                                "amount": "100",
                                "filename": "发票.png",
                            },
                            {
                                "id": 1,
                                "file_id": payment_id,
                                "kind": "payment",
                                "amount": "100",
                                "order_no": "420000326720261203667052125",
                                "filename": "支付.png",
                            },
                        ],
                    }
                ),
                content_type="application/json",
            )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["records"][1]["order_no"], "420000326720261203667052125")
        self.assertTrue(data["records"][1]["needs_review"])
        self.assertIn("平台单号格式不符", data["records"][1]["review_reason"])
        self.assertTrue(any("保持原值" in action["text"] for action in data["actions"]))

    def test_reread_hint_skips_non_payment_records(self):
        """证明材料带非标单号是常态，重读线索不按支付记录的位数要求点明折行。"""
        session_id, invoice_id, _ = self._stage_two()
        with (
            mock.patch("core.vision.group_suggest", return_value={"groups": [], "attach": []}),
            mock.patch("core.vision.field_suggest", return_value={}),
            mock.patch("core.vision.reread", return_value={}) as reread_mock,
        ):
            response = self.client.post(
                "/items/batch/agent-round/",
                json.dumps(
                    {
                        "session_id": session_id,
                        "records": [
                            {
                                "id": 0,
                                "file_id": invoice_id,
                                "kind": "support",
                                "amount": "10",
                                "order_no": "6222021234567890",
                                "filename": "流水.png",
                            }
                        ],
                    }
                ),
                content_type="application/json",
            )
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("重点核对", json.loads(reread_mock.call_args[0][2]))

    def test_reread_updates_transport_dates_and_places(self):
        """定向重读修正的日期与起终点写回记录并回传前端。"""
        session_id, invoice_id, _ = self._stage_two()
        invoice_reread = {
            "kind": "invoice",
            "invoice_amount": 36.0,
            "travel_date": "2026-11-16",
            "departure": "云岭南站",
            "destination": "北原西站",
        }
        with (
            mock.patch("core.vision.group_suggest", return_value={"groups": [], "attach": []}),
            mock.patch("core.vision.field_suggest", return_value={}),
            mock.patch("core.vision.reread", return_value=invoice_reread),
        ):
            response = self.client.post(
                "/items/batch/agent-round/",
                json.dumps(
                    {
                        "session_id": session_id,
                        "records": [
                            {
                                "id": 0,
                                "file_id": invoice_id,
                                "kind": "invoice",
                                "amount": "36",
                                "filename": "发票.png",
                            }
                        ],
                    }
                ),
                content_type="application/json",
            )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["records"][0]["travel_date"], "2026-11-16")
        self.assertEqual(data["records"][0]["departure"], "云岭南站")
        self.assertEqual(data["records"][0]["destination"], "北原西站")
        self.assertTrue(any("重读修正" in action["text"] for action in data["actions"]))

    def test_grouped_missing_order_numeric_reread_does_not_crash(self):
        """模型把平台单号返回成数字时按字符串写回，本轮不报错。"""
        session_id, invoice_id, payment_id = self._stage_two()
        payment_reread = {"kind": "payment", "amount": 100.0, "order_no": 20261117001}
        with (
            mock.patch("core.vision.group_suggest", return_value={"groups": [], "attach": []}),
            mock.patch("core.vision.field_suggest", return_value={}),
            mock.patch("core.vision.reread", return_value=payment_reread),
        ):
            response = self.client.post(
                "/items/batch/agent-round/",
                json.dumps(
                    {
                        "session_id": session_id,
                        "records": [
                            {
                                "id": 0,
                                "file_id": invoice_id,
                                "kind": "invoice",
                                "amount": "100",
                                "filename": "发票.png",
                            },
                            {
                                "id": 1,
                                "file_id": payment_id,
                                "kind": "payment",
                                "amount": "100",
                                "filename": "支付.png",
                            },
                        ],
                    }
                ),
                content_type="application/json",
            )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["records"][1]["order_no"], "20261117001")
        self.assertTrue(
            any(
                "已补抄平台单号，请核对：20261117001" in action["text"]
                for action in data["actions"]
            )
        )

    def test_grouped_missing_order_reread_without_result_keeps_empty(self):
        """重读没补到平台单号时不报错，记录保持空值，配对结果不变。"""
        session_id, invoice_id, payment_id = self._stage_two()
        with (
            mock.patch("core.vision.group_suggest", return_value={"groups": [], "attach": []}),
            mock.patch("core.vision.field_suggest", return_value={}),
            mock.patch("core.vision.reread", return_value={"kind": "payment", "amount": 100.0}),
        ):
            response = self.client.post(
                "/items/batch/agent-round/",
                json.dumps(
                    {
                        "session_id": session_id,
                        "records": [
                            {
                                "id": 0,
                                "file_id": invoice_id,
                                "kind": "invoice",
                                "amount": "100",
                                "filename": "发票.png",
                            },
                            {
                                "id": 1,
                                "file_id": payment_id,
                                "kind": "payment",
                                "amount": "100",
                                "filename": "支付.png",
                            },
                        ],
                    }
                ),
                content_type="application/json",
            )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["groups"], [[0, 1]])
        self.assertEqual(data["records"][1]["order_no"], "")
        self.assertEqual(
            data["actions"],
            [{"file": "支付.png", "text": "重读未补到平台单号，保持空值"}],
        )
        self.assertEqual(data["done"], True)  # 无改善，不再继续轮次

    def test_grouped_missing_order_reread_after_unresolved(self):
        """成组缺号支付排在未决记录之后，不改变未成组记录的重读顺序。"""
        self.client.force_login(self.student)
        response = self.client.post(
            "/items/batch/stage/",
            {
                "files": [
                    _png_upload("发票A.png"),
                    _png_upload("支付.png"),
                    _png_upload("发票B.png"),
                ]
            },
        )
        data = response.json()
        session_id = data["session_id"]
        by_name = {item["name"]: item["id"] for item in data["files"]}
        with (
            mock.patch("core.vision.group_suggest", return_value={"groups": [], "attach": []}),
            mock.patch("core.vision.field_suggest", return_value={}),
            mock.patch("core.vision.reread", return_value={}) as reread_mock,
        ):
            response = self.client.post(
                "/items/batch/agent-round/",
                json.dumps(
                    {
                        "session_id": session_id,
                        "records": [
                            {
                                "id": 0,
                                "file_id": by_name["发票A.png"],
                                "kind": "invoice",
                                "amount": "100",
                                "filename": "发票A.png",
                            },
                            {
                                "id": 1,
                                "file_id": by_name["支付.png"],
                                "kind": "payment",
                                "amount": "100",
                                "filename": "支付.png",
                            },
                            {
                                "id": 2,
                                "file_id": by_name["发票B.png"],
                                "kind": "invoice",
                                "amount": "250",
                                "filename": "发票B.png",
                            },
                        ],
                    }
                ),
                content_type="application/json",
            )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["groups"], [[0, 1]])
        self.assertEqual(
            [call[0][1] for call in reread_mock.call_args_list], ["发票B.png", "支付.png"]
        )

    def test_solo_order_screenshot_not_reread(self):
        """单边发票组里的平台订单截图不进入智能体，不占重读名额也不被改写类型。"""
        self.client.force_login(self.student)
        response = self.client.post(
            "/items/batch/stage/",
            {"files": [_png_upload("发票.png"), _png_upload("订单.png")]},
        )
        data = response.json()
        session_id = data["session_id"]
        invoice_id, order_id = data["files"][0]["id"], data["files"][1]["id"]
        with (
            mock.patch("core.vision.reread", return_value={}) as reread_mock,
            mock.patch("core.vision.field_suggest", return_value={}),
        ):
            response = self.client.post(
                "/items/batch/agent-round/",
                json.dumps(
                    {
                        "session_id": session_id,
                        "records": [
                            {
                                "id": 0,
                                "file_id": invoice_id,
                                "kind": "invoice",
                                "amount": "100",
                                "remark_order_no": "X1",
                            },
                            {"id": 1, "file_id": order_id, "kind": "order", "order_no": "X1"},
                        ],
                    }
                ),
                content_type="application/json",
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["solo"], [[0, 1]])
        self.assertEqual(reread_mock.call_count, 1)
        self.assertEqual(reread_mock.call_args[0][1], "发票.png")

    def test_support_with_payment_numbers_is_reread_and_reclassified(self):
        """带支付单号的证明材料进入智能体：重读改判为支付后与同额发票成组。"""
        self.client.force_login(self.student)
        response = self.client.post(
            "/items/batch/stage/",
            {"files": [_png_upload("发票.png"), _png_upload("支付.png")]},
        )
        data = response.json()
        session_id = data["session_id"]
        invoice_id, payment_id = data["files"][0]["id"], data["files"][1]["id"]
        invoice_reread = {"kind": "invoice", "invoice_amount": 15.0}
        payment_reread = {
            "kind": "payment",
            "amount": 15.0,
            "platform": "alipay",
            "order_no": ALIPAY_ORDER_NO,
            "merchant_no": "M15",
        }
        with (
            mock.patch("core.vision.group_suggest", return_value={"groups": [], "attach": []}),
            mock.patch("core.vision.field_suggest", return_value={}),
            mock.patch(
                "core.vision.reread", side_effect=[invoice_reread, payment_reread]
            ) as reread_mock,
        ):
            response = self.client.post(
                "/items/batch/agent-round/",
                json.dumps(
                    {
                        "session_id": session_id,
                        "records": [
                            {
                                "id": 0,
                                "file_id": invoice_id,
                                "kind": "invoice",
                                "amount": "15",
                                "filename": "发票.png",
                            },
                            {
                                "id": 1,
                                "file_id": payment_id,
                                "kind": "support",
                                "amount": "15",
                                "order_no": ALIPAY_ORDER_NO,
                                "merchant_no": "M15",
                                "filename": "支付.png",
                            },
                        ],
                    }
                ),
                content_type="application/json",
            )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["groups"], [[0, 1]])
        self.assertEqual(data["records"][1]["kind"], "payment")
        self.assertTrue(
            any("kind：由 support 改为 payment" in action["text"] for action in data["actions"])
        )
        self.assertEqual(
            [call[0][1] for call in reread_mock.call_args_list], ["发票.png", "支付.png"]
        )

    def test_reread_corrections_merge_and_regroup(self):
        session_id, invoice_id, payment_id = self._stage_two()
        corrected = {
            "kind": "invoice",
            "invoice_amount": 100.0,
            "remark_order_no": ALIPAY_ORDER_NO,
            "handwritten_notes": "30 划掉改 100",
        }
        unchanged = {"kind": "payment", "amount": 100.0, "order_no": ALIPAY_ORDER_NO}
        with (
            mock.patch("core.vision.group_suggest", return_value={"groups": [], "attach": []}),
            mock.patch("core.vision.field_suggest", return_value={}),
            mock.patch("core.vision.reread", side_effect=[corrected, unchanged]) as reread_mock,
        ):
            response = self.client.post(
                "/items/batch/agent-round/",
                json.dumps(
                    {
                        "session_id": session_id,
                        "records": [
                            {
                                "id": 0,
                                "file_id": invoice_id,
                                "kind": "invoice",
                                "amount": "30",
                                "filename": "发票.png",
                            },
                            {
                                "id": 1,
                                "file_id": payment_id,
                                "kind": "payment",
                                "amount": "100",
                                "order_no": ALIPAY_ORDER_NO,
                                "filename": "支付.png",
                            },
                        ],
                    }
                ),
                content_type="application/json",
            )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["groups"], [[0, 1]])
        self.assertEqual(data["done"], True)
        self.assertEqual(data["records"][0]["amount"], "100.0")
        self.assertEqual(data["records"][0]["remark_order_no"], ALIPAY_ORDER_NO)
        self.assertTrue(data["actions"])
        self.assertEqual(reread_mock.call_count, 2)  # 初始两条都未决，各重读一次
        self.assertEqual(reread_mock.call_args_list[0][0][1], "发票.png")

    def test_reread_amount_correction_does_not_crash_repair(self):
        """重读修正支付金额为 float 时，第二轮配对正常运行。"""
        session_id, invoice_id, payment_id = self._stage_two()
        invoice_reread = {"kind": "invoice", "invoice_amount": 30.0}
        payment_reread = {"kind": "payment", "amount": 30.0, "order_no": ALIPAY_ORDER_NO}
        with (
            mock.patch("core.vision.group_suggest", return_value={"groups": [], "attach": []}),
            mock.patch("core.vision.field_suggest", return_value={}),
            mock.patch("core.vision.reread", side_effect=[invoice_reread, payment_reread]),
        ):
            response = self.client.post(
                "/items/batch/agent-round/",
                json.dumps(
                    {
                        "session_id": session_id,
                        "records": [
                            {
                                "id": 0,
                                "file_id": invoice_id,
                                "kind": "invoice",
                                "amount": "30",
                                "filename": "发票.png",
                            },
                            {
                                "id": 1,
                                "file_id": payment_id,
                                "kind": "payment",
                                "amount": "999",
                                "order_no": ALIPAY_ORDER_NO,
                                "filename": "支付.png",
                            },
                        ],
                    }
                ),
                content_type="application/json",
            )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["groups"], [[0, 1]])  # 修正后发票 30 = 支付 30，金额兜底成组
        self.assertEqual(data["records"][1]["amount"], "30.0")

    def test_no_improvement_ends_with_done(self):
        session_id, invoice_id, payment_id = self._stage_two()
        with (
            mock.patch("core.vision.group_suggest", return_value={"groups": [], "attach": []}),
            mock.patch("core.vision.field_suggest", return_value={}),
            mock.patch("core.vision.reread", return_value={}),
        ):
            response = self.client.post(
                "/items/batch/agent-round/",
                json.dumps(
                    {
                        "session_id": session_id,
                        "records": [
                            {
                                "id": 0,
                                "file_id": invoice_id,
                                "kind": "invoice",
                                "amount": "30",
                                "filename": "发票.png",
                            },
                            {
                                "id": 1,
                                "file_id": payment_id,
                                "kind": "payment",
                                "amount": "999",
                                "order_no": ALIPAY_ORDER_NO,
                                "filename": "支付.png",
                            },
                        ],
                    }
                ),
                content_type="application/json",
            )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["groups"], [])
        self.assertEqual(data["done"], True)  # 本轮无改善，提前止损
        self.assertIn("重读失败", data["actions"][0]["text"])

    def test_reread_review_flags_reach_records(self):
        """智能体重读的存疑标记随记录回传：补齐字段后前端据此清掉提示。"""
        session_id, invoice_id, payment_id = self._stage_two()
        invoice_reread = {
            "kind": "invoice",
            "invoice_amount": 30.0,
            "needs_review": True,
            "review_reason": "未识别到发票号码",
        }
        payment_reread = {"kind": "payment", "amount": 30.0, "order_no": ALIPAY_ORDER_NO}
        with (
            mock.patch("core.vision.group_suggest", return_value={"groups": [], "attach": []}),
            mock.patch("core.vision.field_suggest", return_value={}),
            mock.patch("core.vision.reread", side_effect=[invoice_reread, payment_reread]),
        ):
            response = self.client.post(
                "/items/batch/agent-round/",
                json.dumps(
                    {
                        "session_id": session_id,
                        "records": [
                            {
                                "id": 0,
                                "file_id": invoice_id,
                                "kind": "invoice",
                                "amount": "30",
                                "filename": "发票.png",
                            },
                            {
                                "id": 1,
                                "file_id": payment_id,
                                "kind": "payment",
                                "amount": "999",
                                "order_no": ALIPAY_ORDER_NO,
                                "filename": "支付.png",
                            },
                        ],
                    }
                ),
                content_type="application/json",
            )
        self.assertEqual(response.status_code, 200)
        records = response.json()["records"]
        self.assertTrue(records[0]["needs_review"])
        self.assertEqual(records[0]["review_reason"], "未识别到发票号码")
        self.assertFalse(records[1]["needs_review"])
        self.assertEqual(records[1]["review_reason"], "")

    def test_reread_flags_follow_merged_record(self):
        """重读没取到的字段保留记录旧值，存疑按合并后的记录判定，不误报。"""
        session_id, invoice_id, payment_id = self._stage_two()
        invoice_reread = {"kind": "invoice", "invoice_amount": 30.0, "invoice_no": ""}
        payment_reread = {"kind": "payment", "amount": 30.0, "needs_review": True}
        with (
            mock.patch("core.vision.group_suggest", return_value={"groups": [], "attach": []}),
            mock.patch("core.vision.field_suggest", return_value={}),
            mock.patch("core.vision.reread", side_effect=[invoice_reread, payment_reread]),
        ):
            response = self.client.post(
                "/items/batch/agent-round/",
                json.dumps(
                    {
                        "session_id": session_id,
                        "records": [
                            {
                                "id": 0,
                                "file_id": invoice_id,
                                "kind": "invoice",
                                "amount": "30",
                                "invoice_no": "INV1",
                                "filename": "发票.png",
                            },
                            {
                                "id": 1,
                                "file_id": payment_id,
                                "kind": "payment",
                                "amount": "999",
                                "order_no": ALIPAY_ORDER_NO,
                                "filename": "支付.png",
                            },
                        ],
                    }
                ),
                content_type="application/json",
            )
        self.assertEqual(response.status_code, 200)
        records = response.json()["records"]
        self.assertFalse(records[0]["needs_review"])  # 记录里发票号码仍是 INV1
        self.assertFalse(records[1]["needs_review"])  # 记录里平台单号仍是合法单号

    def test_reread_repair_flag_follows_replaced_order_no(self):
        """重读把 29 位单号纠正成 28 位时，纠正标记接到记录并保留核对提示。"""
        session_id, invoice_id, payment_id = self._stage_two()
        repaired = "4500000404202611209371126968"
        invoice_reread = {"kind": "invoice", "invoice_amount": 138.0}
        payment_reread = {
            "kind": "payment",
            "amount": 138.0,
            "order_no": repaired,
            "order_no_repaired": True,
        }
        with (
            mock.patch("core.vision.group_suggest", return_value={"groups": [], "attach": []}),
            mock.patch("core.vision.field_suggest", return_value={}),
            mock.patch("core.vision.reread", side_effect=[invoice_reread, payment_reread]),
        ):
            response = self.client.post(
                "/items/batch/agent-round/",
                json.dumps(
                    {
                        "session_id": session_id,
                        "records": [
                            {
                                "id": 0,
                                "file_id": invoice_id,
                                "kind": "invoice",
                                "amount": "138",
                                "filename": "发票.png",
                            },
                            {
                                "id": 1,
                                "file_id": payment_id,
                                "kind": "payment",
                                "amount": "999",
                                "order_no": "45000000404202611209371126968",
                                "filename": "支付.png",
                            },
                        ],
                    }
                ),
                content_type="application/json",
            )
        self.assertEqual(response.status_code, 200)
        records = response.json()["records"]
        self.assertEqual(records[1]["order_no"], repaired)
        self.assertTrue(records[1]["needs_review"])
        self.assertIn("已按格式纠正，请核对", records[1]["review_reason"])

    def test_reread_replacing_number_clears_repair_flag(self):
        """重读换成另一个未纠正的单号时，记录上的纠正提示跟着清掉。"""
        session_id, invoice_id, payment_id = self._stage_two()
        new_number = "4500000111202601011234567890"
        invoice_reread = {"kind": "invoice", "invoice_amount": 138.0}
        payment_reread = {"kind": "payment", "amount": 138.0, "order_no": new_number}
        with (
            mock.patch("core.vision.group_suggest", return_value={"groups": [], "attach": []}),
            mock.patch("core.vision.field_suggest", return_value={}),
            mock.patch("core.vision.reread", side_effect=[invoice_reread, payment_reread]),
        ):
            response = self.client.post(
                "/items/batch/agent-round/",
                json.dumps(
                    {
                        "session_id": session_id,
                        "records": [
                            {
                                "id": 0,
                                "file_id": invoice_id,
                                "kind": "invoice",
                                "amount": "138",
                                "filename": "发票.png",
                            },
                            {
                                "id": 1,
                                "file_id": payment_id,
                                "kind": "payment",
                                "amount": "999",
                                "order_no": "4500000404202611209371126968",
                                "order_no_repaired": True,
                                "filename": "支付.png",
                            },
                        ],
                    }
                ),
                content_type="application/json",
            )
        self.assertEqual(response.status_code, 200)
        records = response.json()["records"]
        self.assertEqual(records[1]["order_no"], new_number)
        self.assertFalse(records[1]["needs_review"])

    def test_reread_keeps_correction_flag(self):
        """重读不冲掉初始识别的改判来源，卡片提示保留到用户改类型或删除。"""
        session_id, invoice_id, payment_id = self._stage_two()
        invoice_reread = {"kind": "invoice", "invoice_amount": 30.0}
        payment_reread = {"kind": "payment", "amount": 15.0, "order_no": ALIPAY_ORDER_NO}
        with (
            mock.patch("core.vision.group_suggest", return_value={"groups": [], "attach": []}),
            mock.patch("core.vision.field_suggest", return_value={}),
            mock.patch("core.vision.reread", side_effect=[invoice_reread, payment_reread]),
        ):
            response = self.client.post(
                "/items/batch/agent-round/",
                json.dumps(
                    {
                        "session_id": session_id,
                        "records": [
                            {
                                "id": 0,
                                "file_id": invoice_id,
                                "kind": "invoice",
                                "amount": "30",
                                "filename": "发票.png",
                            },
                            {
                                "id": 1,
                                "file_id": payment_id,
                                "kind": "payment",
                                "kind_corrected_from": "support",
                                "amount": "15",
                                "order_no": ALIPAY_ORDER_NO,
                                "merchant_no": "M15",
                                "filename": "支付.png",
                            },
                        ],
                    }
                ),
                content_type="application/json",
            )
        self.assertEqual(response.status_code, 200)
        record = response.json()["records"][1]
        self.assertEqual(record["kind_corrected_from"], "support")
        self.assertTrue(record["needs_review"])
        self.assertIn("可改回", record["review_reason"])

    def test_reread_back_to_support_clears_correction_flag(self):
        """重读把支付记录改回证明材料时按重读结果保留类型，改判提示随之清掉。"""
        session_id, invoice_id, payment_id = self._stage_two()
        invoice_reread = {"kind": "invoice", "invoice_amount": 30.0}
        payment_reread = {"kind": "support", "amount": 15.0}
        with (
            mock.patch("core.vision.group_suggest", return_value={"groups": [], "attach": []}),
            mock.patch("core.vision.field_suggest", return_value={}),
            mock.patch("core.vision.reread", side_effect=[invoice_reread, payment_reread]),
        ):
            response = self.client.post(
                "/items/batch/agent-round/",
                json.dumps(
                    {
                        "session_id": session_id,
                        "records": [
                            {
                                "id": 0,
                                "file_id": invoice_id,
                                "kind": "invoice",
                                "amount": "30",
                                "filename": "发票.png",
                            },
                            {
                                "id": 1,
                                "file_id": payment_id,
                                "kind": "payment",
                                "amount": "15",
                                "order_no": ALIPAY_ORDER_NO,
                                "merchant_no": "M15",
                                "filename": "支付.png",
                            },
                        ],
                    }
                ),
                content_type="application/json",
            )
        self.assertEqual(response.status_code, 200)
        record = response.json()["records"][1]
        self.assertEqual(record["kind"], "support")
        self.assertEqual(record["kind_corrected_from"], "")
        self.assertFalse(record["needs_review"])

    def test_agent_round_returns_duplicates(self):
        session_id, invoice_id, payment_id = self._stage_two()
        with (
            mock.patch("core.vision.group_suggest", return_value={"groups": [], "attach": []}),
            mock.patch("core.vision.field_suggest", return_value={}),
            mock.patch("core.vision.reread", return_value={}),
        ):
            response = self.client.post(
                "/items/batch/agent-round/",
                json.dumps(
                    {
                        "session_id": session_id,
                        "records": [
                            {
                                "id": 0,
                                "file_id": invoice_id,
                                "kind": "payment",
                                "amount": "30",
                                "order_no": "O1",
                            },
                            {
                                "id": 1,
                                "file_id": payment_id,
                                "kind": "payment",
                                "amount": "30",
                                "order_no": "O1",
                            },
                        ],
                    }
                ),
                content_type="application/json",
            )
        data = response.json()
        self.assertEqual(data["duplicates"]["summary"], {"groups": 1, "files": 2})
        self.assertEqual(
            sorted(hit["key"] for hit in data["duplicates"]["groups"][0]["evidence"]),
            ["file_hash", "order_no"],
        )

    def test_invalid_json_is_rejected(self):
        self.client.force_login(self.student)
        response = self.client.post(
            "/items/batch/agent-round/", "not json", content_type="application/json"
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"], "请求体不是合法 JSON")

    def test_invalid_session_is_rejected(self):
        self.client.force_login(self.student)
        response = self.client.post(
            "/items/batch/agent-round/",
            json.dumps({"session_id": None, "records": []}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"], "会话无效")

    def test_missing_file_is_rejected(self):
        session_id, _, _ = self._stage_two()
        self.client.force_login(self.student)
        response = self.client.post(
            "/items/batch/agent-round/",
            json.dumps(
                {
                    "session_id": session_id,
                    "records": [
                        {
                            "id": 0,
                            "file_id": "a" * 32,
                            "kind": "invoice",
                            "amount": "10",
                            "filename": "发票.png",
                        },
                    ],
                }
            ),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"], "文件不存在，可能已过期")

    def test_records_element_must_be_object(self):
        session_id, _, _ = self._stage_two()
        self.client.force_login(self.student)
        response = self.client.post(
            "/items/batch/agent-round/",
            json.dumps({"session_id": session_id, "records": ["nope"]}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"], "records 元素必须是对象")

    def test_requires_login(self):
        response = self.client.post(
            "/items/batch/agent-round/", "{}", content_type="application/json"
        )
        self.assertEqual(response.status_code, 302)


class BoardTableTests(SubmissionTestCase):
    def test_board_marks_missing_payment_side(self):
        item = Item.objects.create(
            owner=self.student,
            uploaded_by=self.student,
            payer_name="张三",
            category=self.category,
            batch=self.batch,
            title="只有发票",
            actual_amount="10.00",
            invoice_amount="10.00",
            position=1,
        )
        Attachment.objects.create(
            item=item, kind=Attachment.KIND_INVOICE, file="attachments/i.png", amount="10.00"
        )
        self.client.force_login(self.staff)
        response = self.client.get("/", {"batch": self.batch.pk})
        self.assertContains(response, "缺凭证")

    def test_defaults_to_latest_batch_with_seq(self):
        older = Batch.objects.create(name="旧批次", group=self.group)
        Batch.objects.create(name="新批次", group=self.group)
        Item.objects.create(
            owner=self.student,
            title="旧条目",
            category=self.category,
            batch=older,
            actual_amount="1.00",
            position=1,
        )
        item = self._create_item(self.student)  # 归最新批（新批次）
        item.status = Item.STATUS_APPROVED
        item.save()
        self.client.force_login(self.student)
        response = self.client.get("/")
        self.assertContains(response, item.title)
        self.assertNotContains(response, "旧条目")
        self.assertContains(response, '<td class="num seq" data-label="序号">1</td>')

    def test_seq_matches_export_approved_only(self):
        """混合状态批次：approved 占连续序号且与导出一致，待审/退回不占号。"""
        approved = self._create_item(self.student, title="已通过")
        approved.status = Item.STATUS_APPROVED
        approved.save()
        self._create_item(self.student, title="待审核")
        rejected = self._create_item(self.student, title="已退回")
        rejected.status = Item.STATUS_REJECTED
        rejected.save()
        self.client.force_login(self.staff)
        response = self.client.get("/")
        self.assertContains(response, '<td class="num seq" data-label="序号">1</td>')
        self.assertContains(response, '<td class="num seq" data-label="序号">—</td>')
        self.assertNotContains(response, '<td class="num seq" data-label="序号">2</td>')
        # 同一批次导出：序号连续、只含 approved，与表格序号严格一致
        sheet = load_workbook(
            BytesIO(self.client.get("/export/excel/", {"batch": approved.batch.pk}).content)
        ).active
        self.assertEqual(sheet.cell(row=2, column=1).value, 1)
        self.assertEqual(sheet.cell(row=2, column=2).value, "已通过")
        self.assertNotIn("待审核", [cell.value for row in sheet.iter_rows() for cell in row])

    def test_rows_grouped_by_payer_within_category(self):
        """看板类别内按付款人姓名聚拢，序号与导出同口径。"""
        created = [
            self._create_item(self.student, title="张三一"),
            self._create_item(self.student_b, title="李四一"),
            self._create_item(self.student, title="张三二"),
        ]
        for item in created:
            item.status = Item.STATUS_APPROVED
            item.save(update_fields=["status"])
        self.client.force_login(self.staff)
        content = self.client.get("/").content.decode()
        pks = re.findall(r'data-pk="(\d+)"', content)
        self.assertEqual(pks, [str(created[0].pk), str(created[2].pk), str(created[1].pk)])
        seqs = re.findall(r'<td class="num seq" data-label="序号">([^<]+)</td>', content)
        self.assertEqual(seqs, ["1", "2", "3"])

    def test_zero_invoice_amount_renders_two_decimals(self):
        # 发票金额 0 不能被模板当空值吞掉，否则行内回填 0.00 刷新后变空白
        item = self._create_item(self.student)
        Item.objects.filter(pk=item.pk).update(invoice_amount=Decimal("0.00"))
        self.client.force_login(self.student)
        response = self.client.get("/")
        self.assertContains(response, 'data-field="invoice_amount" data-label="发票金额">0.00</td>')

    def test_attachment_count_includes_item_photos(self):
        self._create_item(self.student, items=[_png_upload("photo.png")])
        self.client.force_login(self.staff)
        self.assertContains(self.client.get("/"), "· 实物 1")

    def test_batch_switch_and_filters(self):
        other_category = Category.objects.create(name="其他类别", order=5)
        self._create_item(self.student, title="硬盘")
        item_b = self._create_item(self.staff, title="学术交流", category=other_category.pk)
        item_b.status = Item.STATUS_APPROVED
        item_b.save()
        self.client.force_login(self.student)
        self.assertContains(self.client.get("/"), "硬盘")
        self.assertContains(self.client.get("/"), "学术交流")
        response = self.client.get("/", {"status": "approved"})
        self.assertNotContains(response, "硬盘")
        self.assertContains(response, "学术交流")
        response = self.client.get("/", {"category": other_category.pk})
        self.assertNotContains(response, "硬盘")
        response = self.client.get("/", {"payer": f"管理员|{self.staff.pk}"})
        self.assertNotContains(response, "硬盘")
        response = self.client.get("/", {"q": "硬盘"})
        self.assertNotContains(response, "学术交流")

    def test_attach_count_includes_order_screenshot(self):
        self._create_item(self.student, orders=[_png_upload("o.png")])
        self.client.force_login(self.student)
        content = self.client.get("/").content.decode()
        self.assertIn("发票 1 · 支付 1 · 退款 0 · 订单 1", content)

    def test_staff_sees_admin_controls_student_does_not(self):
        self._create_item(self.student)
        self.client.force_login(self.staff)
        response = self.client.get("/")
        self.assertContains(response, "新建批次")
        self.assertContains(response, "导出 Excel")
        self.assertContains(response, "导出 zip")
        self.client.force_login(self.student)
        response = self.client.get("/")
        self.assertNotContains(response, "新建批次")
        self.assertNotContains(response, "导出 Excel")

    def test_quick_review_buttons_for_reviewers_only(self):
        self._create_item(self.student)
        self.client.force_login(self.staff)
        content = self.client.get("/").content.decode()
        self.assertIn('data-quick-status="approved"', content)
        self.assertIn('data-quick-status="rejected"', content)
        self.client.force_login(self.student)
        content = self.client.get("/").content.decode()
        self.assertNotIn("data-quick-status", content)

    def test_quick_review_buttons_hidden_for_reviewed_items(self):
        item = self._create_item(self.student)
        self.client.force_login(self.staff)
        for status in (Item.STATUS_APPROVED, Item.STATUS_REJECTED):
            with self.subTest(status=status):
                item.status = status
                item.save(update_fields=["status"])
                content = self.client.get("/").content.decode()
                self.assertNotIn("data-quick-status", content)

    def test_quick_review_buttons_hidden_after_submission(self):
        self._create_item(self.student)
        self.client.force_login(self.staff)
        self.assertIn("data-quick-status", self.client.get("/").content.decode())
        Batch.objects.filter(pk=self.batch.pk).update(submitted_at=timezone.now())
        content = self.client.get("/").content.decode()
        self.assertNotIn("data-quick-status", content)

    def test_export_buttons_follow_download_origin(self):
        """配置 DOWNLOAD_ORIGIN 后导出按钮指向下载域。未配置保持相对链接。"""
        self.client.force_login(self.staff)
        with override_settings(DOWNLOAD_ORIGIN="https://dl.example.com"):
            html = self.client.get("/").content.decode()
        self.assertIn(f'href="https://dl.example.com/export/excel/?batch={self.batch.pk}"', html)
        self.assertIn(
            f'href="https://dl.example.com/export/invoice-ledger/?batch={self.batch.pk}"', html
        )
        self.assertIn(f'href="https://dl.example.com/export/zip/?batch={self.batch.pk}"', html)
        html = self.client.get("/").content.decode()
        self.assertIn(f'href="/export/zip/?batch={self.batch.pk}"', html)
        self.assertIn(f'href="/export/invoice-ledger/?batch={self.batch.pk}"', html)

    def test_no_batches_empty_state(self):
        Batch.objects.all().delete()
        self.client.force_login(self.staff)
        self.assertContains(self.client.get("/"), "创建批次")
        self.client.force_login(self.student)
        self.assertContains(self.client.get("/"), "请联系管理员创建批次")

    def test_summary_amounts_follow_filters_while_counts_stay_batch_wide(self):
        """金额合计按筛选后的行统计，条目数与审核进度仍按整批统计。"""
        approved = self._create_item(self.student, actual_amount="100.00", invoice_amount="120.00")
        approved.status = Item.STATUS_APPROVED
        approved.save()
        self._create_item(self.student_b, title="待审条目", actual_amount="50.50")
        self.client.force_login(self.staff)

        response = self.client.get("/", {"status": "approved"})

        summary = response.context["summary"]
        self.assertTrue(summary["filtered"])
        self.assertEqual(summary["shown"], 1)
        self.assertEqual(summary["total"], 2)
        self.assertEqual(summary["approved"], 1)
        self.assertEqual(summary["pending"], 1)
        self.assertEqual(summary["actual_total"], Decimal("100.00"))
        self.assertEqual(summary["invoice_total"], Decimal("120.00"))
        # 货币符号在值节点外（局部更新只替换数值），断言分离后的结构
        self.assertContains(response, '¥<span data-summary="actual_total">100.00</span>')
        # 筛选文案拆成 data-when 双节点：值节点带 data-summary 属性
        self.assertContains(response, '金额按当前筛选 <b data-summary="shown">1</b> 条统计')
        self.assertNotContains(response, "待审条目")  # 被筛掉的是表格行与金额合计

    def test_summary_amount_follows_payer_filter(self):
        """按付款人筛选后，金额合计只算该人的条目。"""
        self._create_item(self.student, actual_amount="100.00")
        self._create_item(self.student_b, actual_amount="50.50")
        self.client.force_login(self.staff)

        response = self.client.get("/", {"payer": f"李四|{self.student_b.pk}"})

        self.assertEqual(response.context["summary"]["actual_total"], Decimal("50.50"))
        self.assertEqual(response.context["summary"]["shown"], 1)
        self.assertContains(response, '¥<span data-summary="actual_total">50.50</span>')
        self.assertContains(response, '金额按当前筛选 <b data-summary="shown">1</b> 条统计')

    def test_summary_amounts_cover_whole_batch_without_filters(self):
        """没有筛选条件时金额合计等于整批合计。"""
        self._create_item(self.student, actual_amount="100.00")
        self._create_item(self.student_b, actual_amount="50.50")
        self.client.force_login(self.staff)

        response = self.client.get("/")

        summary = response.context["summary"]
        self.assertFalse(summary["filtered"])
        self.assertEqual(summary["actual_total"], Decimal("150.50"))
        self.assertContains(response, '金额按本批 <b data-summary="total">2</b> 条统计')

    def test_search_matches_amount_text(self):
        """金额按页面显示文本匹配：搜 120 命中 120.00，不命中 99.00。"""
        self._create_item(
            self.student, title="阿尔法条目", actual_amount="120.00", invoice_amount="120.00"
        )
        self._create_item(
            self.student, title="贝塔条目", actual_amount="99.00", invoice_amount="99.00"
        )
        self.client.force_login(self.student)
        response = self.client.get("/", {"q": "120"})
        self.assertContains(response, "阿尔法条目")
        self.assertNotContains(response, "贝塔条目")

    def test_search_matches_category_and_payer(self):
        """类别名称与付款人姓名命中对应条目。"""
        other_category = Category.objects.create(name="测试类别甲", order=1)
        self._create_item(self.student, title="阿尔法条目", category=other_category.pk)
        self._create_item(self.staff, title="贝塔条目")
        self.client.force_login(self.student)
        response = self.client.get("/", {"q": "测试类别甲"})
        self.assertContains(response, "阿尔法条目")
        self.assertNotContains(response, "贝塔条目")
        response = self.client.get("/", {"q": "管理员"})
        self.assertContains(response, "贝塔条目")
        self.assertNotContains(response, "阿尔法条目")

    def test_search_matches_status_settlement_and_paid_on(self):
        """审核状态、结算状态显示文字与到账日期命中对应条目。"""
        approved = self._create_item(self.student, title="阿尔法条目")
        approved.status = Item.STATUS_APPROVED
        approved.settlement_status = Item.SETTLEMENT_PAID
        approved.paid_on = date(2026, 3, 5)
        approved.save()
        rejected = self._create_item(self.student, title="贝塔条目")
        rejected.status = Item.STATUS_REJECTED
        rejected.save()
        self.client.force_login(self.student)

        response = self.client.get("/", {"q": "已通过"})
        self.assertContains(response, "阿尔法条目")
        self.assertNotContains(response, "贝塔条目")
        response = self.client.get("/", {"q": "审核退回"})
        self.assertContains(response, "贝塔条目")
        self.assertNotContains(response, "阿尔法条目")
        response = self.client.get("/", {"q": "已到账"})
        self.assertContains(response, "阿尔法条目")
        self.assertNotContains(response, "贝塔条目")
        response = self.client.get("/", {"q": "2026-03-05"})
        self.assertContains(response, "阿尔法条目")
        self.assertNotContains(response, "贝塔条目")

    def test_search_matches_attachment_numbers(self):
        """附件平台单号、商户单号、发票号码命中对应条目。"""
        target = self._create_item(self.student, title="阿尔法条目")
        other = self._create_item(self.student, title="贝塔条目")
        Attachment.objects.create(
            item=target,
            kind=Attachment.KIND_PAYMENT,
            file="attachments/pay.png",
            order_no="20260001",
            merchant_no="M-777",
        )
        Attachment.objects.create(
            item=other,
            kind=Attachment.KIND_INVOICE,
            file="attachments/inv.png",
            invoice_no="INV-999",
        )
        self.client.force_login(self.student)
        response = self.client.get("/", {"q": "20260001"})
        self.assertContains(response, "阿尔法条目")
        self.assertNotContains(response, "贝塔条目")
        response = self.client.get("/", {"q": "M-777"})
        self.assertContains(response, "阿尔法条目")
        self.assertNotContains(response, "贝塔条目")
        response = self.client.get("/", {"q": "INV-999"})
        self.assertContains(response, "贝塔条目")
        self.assertNotContains(response, "阿尔法条目")

    def test_search_is_case_insensitive(self):
        """搜索词与字段值的大小写不影响命中。"""
        self._create_item(self.student, title="Alpha Server", actual_amount="1.00")
        self.client.force_login(self.student)
        response = self.client.get("/", {"q": "alpha server"})
        self.assertContains(response, "Alpha Server")

    def test_search_combines_with_filters_and_empty_query(self):
        """搜索与状态筛选叠加生效，空搜索与无命中保持既有行为。"""
        approved = self._create_item(self.student, title="阿尔法条目", actual_amount="120.00")
        approved.status = Item.STATUS_APPROVED
        approved.save()
        self._create_item(self.student, title="贝塔条目", actual_amount="120.00")
        self.client.force_login(self.student)

        response = self.client.get("/", {"q": "120", "status": Item.STATUS_APPROVED})
        self.assertContains(response, "阿尔法条目")
        self.assertNotContains(response, "贝塔条目")
        response = self.client.get("/", {"q": "120", "status": Item.STATUS_PENDING})
        self.assertNotContains(response, "阿尔法条目")
        self.assertContains(response, "贝塔条目")
        response = self.client.get("/", {"q": "不存在的检索词"})
        self.assertNotContains(response, "阿尔法条目")
        self.assertNotContains(response, "贝塔条目")
        response = self.client.get("/", {"q": ""})
        self.assertContains(response, "阿尔法条目")
        self.assertContains(response, "贝塔条目")

    def test_search_handles_missing_invoice_amount(self):
        """发票金额为空的条目仍可按其他字段检索，不与空值混淆。"""
        self._create_item(self.student, title="无票条目", invoice_amount="")
        self.client.force_login(self.student)
        self.assertContains(self.client.get("/", {"q": "无票"}), "无票条目")

    def test_latest_batch_wins_when_timestamps_tie(self):
        """创建时间完全相同时按 id 兜底，最新批次仍是后创建的那个。"""
        newer = Batch.objects.create(name="并列批次 B", group=self.group)
        stamp = timezone.now()
        Batch.objects.filter(pk__in=[self.batch.pk, newer.pk]).update(created_at=stamp)

        self.assertEqual(Batch.objects.first(), newer)

    def test_overlays_sit_outside_main_with_dialog_semantics(self):
        """侧边栏与两个弹窗在 main 之外，带对话框语义，提示条是可播报的实时区域。

        背景封锁按 body 直接子节点设置 inert，浮层留在 main 内会被一并封死。
        """
        self._create_item(self.student)
        self.client.force_login(self.staff)
        content = self.client.get("/").content.decode()
        # 逐条断言属性，不依赖模板里的书写顺序
        for tag_start, attrs in (
            ('<aside id="panel"', ('role="dialog"', 'aria-modal="true"')),
            ('<div id="review-modal"', ('role="dialog"', 'aria-modal="true"')),
            ('<div id="settlement-modal"', ('role="dialog"', 'aria-modal="true"')),
            ('<div id="toast"', ('role="status"', 'aria-live="polite"')),
        ):
            match = re.search(re.escape(tag_start) + r"[^>]*>", content)
            self.assertIsNotNone(match, tag_start)
            tag = match.group(0)
            for attr in attrs:
                self.assertIn(attr, tag)
        self.assertLess(content.index('<aside id="panel"'), content.index("<main"))


class GroupIsolationTests(SubmissionTestCase):
    """组隔离：学生只看本组批次与条目，管理员看全部，多组用户看两组。"""

    def setUp(self):
        super().setUp()
        self.other_group = Group.objects.create(name="乙组")
        self.other_user = User.objects.create_user("wangwu23", password="pw", first_name="王五")
        self.other_group.user_set.add(self.other_user)
        self.other_batch = Batch.objects.create(name="乙组批次", group=self.other_group)
        self.other_item = Item.objects.create(
            owner=self.other_user,
            title="他组条目",
            category=self.category,
            batch=self.other_batch,
            actual_amount="9.00",
            position=1,
        )

    def test_board_hides_other_group(self):
        self.client.force_login(self.student)
        response = self.client.get("/")
        self.assertContains(response, self.batch.name)
        self.assertNotContains(response, self.other_batch.name)
        self.assertNotContains(response, "他组条目")

    def test_staff_sees_all_groups(self):
        self.client.force_login(self.staff)
        response = self.client.get("/", {"batch": self.other_batch.pk})
        self.assertContains(response, "他组条目")
        self.assertContains(response, self.other_batch.name)
        self.assertContains(response, self.batch.name)  # 批次下拉仍列出甲组批次

    def test_multi_group_user_sees_both(self):
        self.student.groups.add(self.other_group)
        self.client.force_login(self.student)
        response = self.client.get("/")
        self.assertContains(response, self.other_batch.name)
        self.assertContains(response, self.batch.name)
        self.assertContains(response, "他组条目")  # 默认取最新批次（乙组批）

    def test_batch_page_group_selector_only_for_multi_group(self):
        self.client.force_login(self.student)
        self.assertNotContains(self.client.get("/items/batch/"), 'id="batch-group"')
        self.student.groups.add(self.other_group)
        self.assertContains(self.client.get("/items/batch/"), 'id="batch-group"')

    def test_foreign_batch_falls_back_to_own(self):
        self.client.force_login(self.student)
        response = self.client.get("/", {"batch": self.other_batch.pk})
        self.assertContains(response, self.batch.name)
        self.assertNotContains(response, self.other_batch.name)
        self.assertNotContains(response, "他组条目")

    def test_item_create_foreign_group_forbidden(self):
        self.client.force_login(self.student)
        response = self.client.get(f"/items/new/?group={self.other_group.pk}")
        self.assertEqual(response.status_code, 403)

    def test_unassigned_user_gets_messages(self):
        user = User.objects.create_user("nogroup", password="pw")
        self.client.force_login(user)
        self.assertContains(self.client.get("/"), "尚未分配组")
        self.assertContains(self.client.get("/items/batch/"), "尚未分配组")
        self.assertRedirects(self.client.get("/items/new/"), "/")
        response = self.client.get("/items/new/", headers={"x-requested-with": "fetch"})
        self.assertEqual(response.status_code, 400)
        self.assertIn("尚未分配组", response.json()["error"])

        stage = self.client.post("/items/batch/stage/", {"files": [_png_upload("x.png")]})
        payload = stage.json()
        response = self.client.post(
            "/items/batch/submit/",
            json.dumps(
                {
                    "session_id": payload["session_id"],
                    "groups": [
                        {
                            "title": "打印费",
                            "category": self.category.pk,
                            "actual_amount": "5.00",
                            "invoice_amount": "5.00",
                            "files": [
                                {
                                    "file_id": payload["files"][0]["id"],
                                    "kind": "invoice",
                                    "amount": "5.00",
                                }
                            ],
                        }
                    ],
                }
            ),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 403)
        self.assertIn("尚未分配组", response.json()["error"])

    def test_batch_name_unique_within_group(self):
        with self.assertRaises(IntegrityError), transaction.atomic():
            Batch.objects.create(name=self.batch.name, group=self.group)
        Batch.objects.create(name=self.batch.name, group=self.other_group)

    def test_default_group_prefers_open_batch(self):
        from .views import _default_group

        empty = Group.objects.create(name="空组")
        self.assertEqual(_default_group(self.student, [empty, self.group]), self.group)

    def test_removed_owner_keeps_read_but_loses_write(self):
        item = Item.objects.create(
            owner=self.student,
            title="离组条目",
            category=self.category,
            batch=self.batch,
            actual_amount="2.00",
            position=3,
        )
        attachment = Attachment.objects.create(
            item=item,
            kind=Attachment.KIND_INVOICE,
            file=SimpleUploadedFile("own.png", PNG_1X1, content_type="image/png"),
            amount=Decimal("2.00"),
        )
        self.student.groups.remove(self.group)
        self.client.force_login(self.student)
        self.assertEqual(self.client.get(f"/items/{item.pk}/panel/").status_code, 200)
        self.assertEqual(
            self.client.get(f"/items/attachments/{attachment.pk}/file/").status_code, 200
        )
        response = self.client.post(
            f"/items/{item.pk}/field/",
            json.dumps({"field": "title", "value": "改标题"}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 403)
        self.assertEqual(self.client.post(f"/items/{item.pk}/delete/").status_code, 403)
        self.assertEqual(
            self.client.post(
                f"/items/attachments/{attachment.pk}/edit/", {"amount": "3.00"}
            ).status_code,
            403,
        )
        self.assertTrue(Item.objects.filter(pk=item.pk).exists())

    def test_media_route_not_served(self):
        media_file = Path(settings.MEDIA_ROOT) / "attachments" / "leak.png"
        media_file.parent.mkdir(parents=True, exist_ok=True)
        media_file.write_bytes(PNG_1X1)
        self.client.force_login(self.student)
        self.assertEqual(self.client.get("/media/attachments/leak.png").status_code, 404)

    def test_other_group_item_panel_and_file_forbidden(self):
        attachment = Attachment.objects.create(
            item=self.other_item,
            kind=Attachment.KIND_INVOICE,
            file=SimpleUploadedFile("other.png", PNG_1X1, content_type="image/png"),
            amount=Decimal("9.00"),
        )
        self.client.force_login(self.student)
        self.assertEqual(self.client.get(f"/items/{self.other_item.pk}/panel/").status_code, 403)
        self.assertEqual(
            self.client.get(f"/items/attachments/{attachment.pk}/file/").status_code, 403
        )

        own_item = Item.objects.create(
            owner=self.student,
            title="同组条目",
            category=self.category,
            batch=self.batch,
            actual_amount="1.00",
            position=2,
        )
        own_attachment = Attachment.objects.create(
            item=own_item,
            kind=Attachment.KIND_INVOICE,
            file=SimpleUploadedFile("own.png", PNG_1X1, content_type="image/png"),
            amount=Decimal("1.00"),
        )
        self.client.force_login(self.student_b)  # 同组可读
        self.assertEqual(
            self.client.get(f"/items/attachments/{own_attachment.pk}/file/").status_code, 200
        )

    def test_item_create_stays_in_own_group(self):
        # 他组批次创建更晚，仍不能把本组学生的条目带过去
        self.client.force_login(self.student)
        response = self.client.post("/items/new/", _item_data(category=self.category.pk))
        self.assertRedirects(response, "/")
        self.assertEqual(Item.objects.latest("id").batch, self.batch)

    def test_multi_group_item_create_uses_selected_group(self):
        self.student.groups.add(self.other_group)
        self.client.force_login(self.student)
        response = self.client.post(
            "/items/new/",
            _item_data(category=self.category.pk, group=self.other_group.pk),
        )
        self.assertRedirects(response, "/")
        self.assertEqual(Item.objects.latest("id").batch, self.other_batch)

    def test_batch_submit_uses_selected_group(self):
        self.student.groups.add(self.other_group)
        session_id, file_ids = self._stage([_png_upload("invoice.png"), _png_upload("payment.png")])
        self.client.force_login(self.student)
        response = self.client.post(
            "/items/batch/submit/",
            json.dumps(
                {
                    "session_id": session_id,
                    "group": self.group.pk,
                    "batch": self.batch.pk,
                    "groups": [
                        {
                            "title": "打印费",
                            "category": self.category.pk,
                            "payer_name": "张三",
                            "actual_amount": "5.00",
                            "invoice_amount": "5.00",
                            "files": [
                                {"file_id": file_ids[0], "kind": "invoice", "amount": "5.00"},
                                {"file_id": file_ids[1], "kind": "payment", "amount": "5.00"},
                            ],
                        }
                    ],
                }
            ),
            content_type="application/json",
        )
        self.assertRedirects(response, "/")
        self.assertEqual(Item.objects.latest("id").batch, self.batch)

    def test_batch_submit_foreign_group_forbidden(self):
        session_id, file_ids = self._stage([_png_upload("invoice.png")])
        self.client.force_login(self.student)
        response = self.client.post(
            "/items/batch/submit/",
            json.dumps(
                {
                    "session_id": session_id,
                    "group": self.other_group.pk,
                    "groups": [
                        {
                            "title": "打印费",
                            "category": self.category.pk,
                            "actual_amount": "5.00",
                            "invoice_amount": "5.00",
                            "files": [
                                {"file_id": file_ids[0], "kind": "invoice", "amount": "5.00"}
                            ],
                        }
                    ],
                }
            ),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 403)
        self.assertIn("无权", response.json()["error"])


class PrivateBatchVisibilityTests(SubmissionTestCase):
    """限制组：成员只能看到、提交自己创建的批次。"""

    def setUp(self):
        super().setUp()
        self.private_group = Group.objects.create(name="其他")
        GroupSettings.objects.create(
            group=self.private_group,
            self_service=True,
            members_see_own_batches=True,
        )
        self.private_group.user_set.add(self.student, self.student_b)
        self.own_batch = Batch.objects.create(
            name="张三批次", group=self.private_group, created_by=self.student
        )
        self.other_batch = Batch.objects.create(
            name="李四批次", group=self.private_group, created_by=self.student_b
        )
        self.own_item = Item.objects.create(
            owner=self.student,
            title="自己的条目",
            category=self.category,
            batch=self.own_batch,
            actual_amount="1.00",
            position=1,
        )
        self.other_item = Item.objects.create(
            owner=self.student_b,
            title="别人的条目",
            category=self.category,
            batch=self.other_batch,
            actual_amount="2.00",
            position=1,
        )
        self.other_attachment = Attachment.objects.create(
            item=self.other_item,
            kind=Attachment.KIND_INVOICE,
            file=SimpleUploadedFile("other.png", PNG_1X1, content_type="image/png"),
            amount=Decimal("2.00"),
        )

    def test_board_lists_only_own_batches(self):
        self.client.force_login(self.student)
        response = self.client.get("/")
        self.assertContains(response, self.own_batch.name)
        self.assertContains(response, "自己的条目")
        self.assertNotContains(response, self.other_batch.name)
        self.assertNotContains(response, "别人的条目")

    def test_foreign_batch_falls_back_to_own(self):
        self.client.force_login(self.student)
        response = self.client.get("/", {"batch": self.other_batch.pk})
        self.assertContains(response, self.own_batch.name)
        self.assertNotContains(response, self.other_batch.name)
        self.assertNotContains(response, "别人的条目")

    def test_other_member_item_and_file_forbidden(self):
        self.client.force_login(self.student)
        self.assertEqual(self.client.get(f"/items/{self.other_item.pk}/panel/").status_code, 403)
        self.assertEqual(
            self.client.get(f"/items/attachments/{self.other_attachment.pk}/file/").status_code,
            403,
        )
        self.assertEqual(self.client.get(f"/items/{self.own_item.pk}/panel/").status_code, 200)

    def test_cannot_submit_to_other_members_batch(self):
        self.client.force_login(self.student)
        response = self.client.get(
            "/items/new/", {"group": self.private_group.pk}, headers={"x-requested-with": "fetch"}
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, self.own_batch.name)
        self.assertNotContains(response, self.other_batch.name)

        batch_page = self.client.get("/items/batch/", {"group": self.private_group.pk})
        self.assertContains(batch_page, self.own_batch.name)
        self.assertNotContains(batch_page, self.other_batch.name)

        response = self.client.post(
            "/items/new/",
            _item_data(
                category=self.category.pk,
                group=self.private_group.pk,
                batch=self.other_batch.pk,
            ),
        )
        self.assertEqual(response.status_code, 403)
        self.assertFalse(
            Item.objects.filter(batch=self.other_batch).exclude(pk=self.other_item.pk).exists()
        )

    def test_staff_sees_every_batch(self):
        self.client.force_login(self.staff)
        response = self.client.get("/", {"batch": self.other_batch.pk})
        self.assertContains(response, self.other_batch.name)
        self.assertContains(response, "别人的条目")

    def test_private_group_without_self_service_explains_admin_setting(self):
        settings_obj = self.private_group.settings
        settings_obj.self_service = False
        settings_obj.save()
        newbie = User.objects.create_user("newbie", password="pw")
        self.private_group.user_set.add(newbie)
        self.client.force_login(newbie)
        response = self.client.get(
            "/items/new/", {"group": self.private_group.pk}, headers={"x-requested-with": "fetch"}
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("未开启成员自助", response.json()["error"])


class PayerIdentityTests(SubmissionTestCase):
    """发票管理员代传、付款人姓名与权限。"""

    def setUp(self):
        super().setUp()
        settings_obj, _ = GroupSettings.objects.get_or_create(group=self.group)
        settings_obj.invoice_managers.add(self.student)

    def _stage_as(self, user):
        self.client.force_login(user)
        response = self.client.post(
            "/items/batch/stage/",
            {"files": [_png_upload("invoice.png"), _png_upload("payment.png")]},
        )
        data = response.json()
        return data["session_id"], [entry["id"] for entry in data["files"]]

    def _submit_batch(self, user, payer, target_group=None):
        target_group = target_group or self.group
        session_id, file_ids = self._stage_as(user)
        payload = {
            "session_id": session_id,
            "group": target_group.pk,
            "batch": self.batch.pk,
            "groups": [
                {
                    "title": "打印费",
                    "category": self.category.pk,
                    "actual_amount": "5.00",
                    "invoice_amount": "5.00",
                    "payer_name": payer.get("name", ""),
                    "payer_user": payer.get("user"),
                    "files": [
                        {"file_id": file_ids[0], "kind": "invoice", "amount": "5.00"},
                        {"file_id": file_ids[1], "kind": "payment", "amount": "5.00"},
                    ],
                }
            ],
        }
        self.client.force_login(user)
        return self.client.post(
            "/items/batch/submit/", json.dumps(payload), content_type="application/json"
        )

    def test_invoice_manager_assigns_free_text_payer(self):
        response = self._submit_batch(self.student, {"name": "外部人员"})
        self.assertEqual(response.status_code, 302)
        item = Item.objects.latest("id")
        self.assertEqual(item.payer_name, "外部人员")
        self.assertIsNone(item.owner)
        self.assertEqual(item.uploaded_by, self.student)

    def test_invoice_manager_links_account(self):
        response = self._submit_batch(self.student, {"name": "李四", "user": self.student_b.pk})
        self.assertEqual(response.status_code, 302)
        item = Item.objects.latest("id")
        self.assertEqual(item.payer_name, "李四")
        self.assertEqual(item.owner, self.student_b)
        self.assertEqual(item.uploaded_by, self.student)

    def test_invoice_manager_cannot_assign_payer_in_foreign_group(self):
        other_group = Group.objects.create(name="乙组")
        Batch.objects.create(name="乙组批次", group=other_group)
        response = self._submit_batch(self.student, {"name": "外部人员"}, target_group=other_group)
        self.assertEqual(response.status_code, 403)
        self.assertIn("无权提交到该组", response.json()["error"])
        self.assertFalse(Item.objects.exists())

    def test_staff_payer_is_required_and_accepted(self):
        response = self._submit_batch(self.staff, {"name": ""})
        self.assertEqual(response.status_code, 400)
        self.assertIn("请填写付款人", response.json()["error"])
        self.assertFalse(Item.objects.exists())

        response = self._submit_batch(self.staff, {"name": "管理员"})
        self.assertEqual(response.status_code, 302)
        item = Item.objects.latest("id")
        self.assertEqual(item.payer_name, "管理员")
        self.assertEqual(item.owner, self.staff)
        self.assertEqual(item.uploaded_by, self.staff)

    def test_self_named_payer_defaults_to_submitter(self):
        # 填本人姓名而未关联账号时按提交者本人记账
        response = self._submit_batch(self.student, {"name": "张三"})
        self.assertEqual(response.status_code, 302)
        item = Item.objects.latest("id")
        self.assertEqual(item.payer_name, "张三")
        self.assertEqual(item.owner, self.student)
        self.assertEqual(item.uploaded_by, self.student)

    def test_member_assigns_free_text_payer(self):
        response = self._submit_batch(self.student_b, {"name": "外部人员"})
        self.assertEqual(response.status_code, 302)
        item = Item.objects.latest("id")
        self.assertEqual(item.payer_name, "外部人员")
        self.assertIsNone(item.owner)
        self.assertEqual(item.uploaded_by, self.student_b)

    def test_member_links_account(self):
        response = self._submit_batch(self.student_b, {"name": "张三", "user": self.student.pk})
        self.assertEqual(response.status_code, 302)
        item = Item.objects.latest("id")
        self.assertEqual(item.payer_name, "张三")
        self.assertEqual(item.owner, self.student)
        self.assertEqual(item.uploaded_by, self.student_b)

    def test_batch_page_offers_payer_options_to_every_member(self):
        # 付款人输入与选项由组信息（group-info-data）驱动，随组切换更新
        self.client.force_login(self.student)
        self.assertContains(self.client.get("/items/batch/"), '"payer_options": [{"id":')
        self.client.force_login(self.student_b)
        self.assertContains(self.client.get("/items/batch/"), '"payer_options": [{"id":')

    def test_invoice_manager_must_provide_payer(self):
        response = self._submit_batch(self.student, {"name": ""})
        self.assertEqual(response.status_code, 400)
        self.assertIn("请填写付款人", response.json()["error"])
        self.assertFalse(Item.objects.exists())

    def test_uploader_edits_and_reviews_proxy_item(self):
        item = Item.objects.create(
            owner=self.student_b,
            payer_name="李四",
            uploaded_by=self.student,
            batch=self.batch,
            category=self.category,
            title="代传条目",
            actual_amount="5.00",
            position=1,
        )
        Attachment.objects.create(
            item=item, kind=Attachment.KIND_PAYMENT, file="attachments/p.png", amount="5.00"
        )
        self.client.force_login(self.student)
        response = self.client.post(
            f"/items/{item.pk}/field/",
            json.dumps({"field": "title", "value": "上传者修改"}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200)
        response = self.client.post(
            f"/items/{item.pk}/review/",
            {"status": Item.STATUS_APPROVED, "comment": "票据齐全"},
        )
        self.assertEqual(response.status_code, 200)

        self.client.force_login(self.student_b)
        self.assertEqual(self.client.get(f"/items/{item.pk}/panel/").status_code, 200)
        response = self.client.post(
            f"/items/{item.pk}/field/",
            json.dumps({"field": "title", "value": "付款人修改"}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 403)
        response = self.client.post(
            f"/items/{item.pk}/review/",
            {"status": Item.STATUS_REJECTED, "comment": "付款人退回"},
        )
        self.assertEqual(response.status_code, 403)

    def test_invoice_manager_cannot_review_own_item(self):
        item = Item.objects.create(
            owner=self.student,
            payer_name="张三",
            uploaded_by=self.student,
            batch=self.batch,
            category=self.category,
            title="自己报销",
            actual_amount="5.00",
            position=1,
        )
        self.client.force_login(self.student)
        response = self.client.post(
            f"/items/{item.pk}/review/",
            {"status": Item.STATUS_APPROVED, "comment": "自己通过"},
        )
        self.assertEqual(response.status_code, 403)

    def test_payer_cannot_drop_after_uploader_deleted(self):
        self.batch.submitted_at = timezone.now()
        self.batch.save(update_fields=["submitted_at"])
        item = Item.objects.create(
            owner=self.student_b,
            payer_name="李四",
            uploaded_by=self.student,
            batch=self.batch,
            category=self.category,
            title="上传者已删除",
            actual_amount="5.00",
            position=1,
            status=Item.STATUS_APPROVED,
            settlement_status=Item.SETTLEMENT_RETURNED,
            settlement_reason="发票有误",
        )
        Item.objects.filter(pk=item.pk).update(uploaded_by=None)
        self.client.force_login(self.student_b)
        response = self.client.post(
            f"/items/{item.pk}/settlement/",
            {"status": Item.SETTLEMENT_DROPPED, "reason": "不再报销"},
        )
        self.assertEqual(response.status_code, 403)

    def test_linked_account_name_wins_over_payload(self):
        response = self._submit_batch(self.student, {"name": "错误姓名", "user": self.student_b.pk})
        self.assertEqual(response.status_code, 302)
        item = Item.objects.latest("id")
        self.assertEqual(item.payer_name, "李四")
        self.assertEqual(item.owner, self.student_b)

    def test_same_payer_multiple_items_has_unqualified_filter_label(self):
        for index in range(3):
            Item.objects.create(
                owner=self.student,
                payer_name="张三",
                uploaded_by=self.student,
                batch=self.batch,
                category=self.category,
                title=f"条目{index}",
                actual_amount="1.00",
                position=index + 1,
            )
        self.client.force_login(self.staff)
        response = self.client.get("/")
        labels = [
            entry["label"]
            for entry in response.context["payer_filters"]
            if entry["key"].startswith("张三|")
        ]
        self.assertEqual(labels, ["张三"])

    def test_duplicate_payer_names_use_usernames_in_filter_labels(self):
        same_name = User.objects.create_user("same23", password="pw", first_name="张三")
        self.group.user_set.add(same_name)
        Item.objects.create(
            owner=self.student,
            payer_name="张三",
            uploaded_by=self.student,
            batch=self.batch,
            category=self.category,
            title="账号一张三",
            actual_amount="1.00",
            position=1,
        )
        Item.objects.create(
            owner=same_name,
            payer_name="张三",
            uploaded_by=same_name,
            batch=self.batch,
            category=self.category,
            title="账号二张三",
            actual_amount="2.00",
            position=2,
        )
        self.client.force_login(self.staff)
        response = self.client.get("/")
        labels = {entry["label"] for entry in response.context["payer_filters"]}
        self.assertEqual(labels, {"张三（zhangsan22）", "张三（same23）"})

    def test_accountless_payer_is_not_inline_editable(self):
        Item.objects.create(
            owner=None,
            payer_name="外部人员",
            uploaded_by=self.student,
            batch=self.batch,
            category=self.category,
            title="无账号条目",
            actual_amount="1.00",
            position=1,
        )
        self.client.force_login(self.staff)
        response = self.client.get("/")
        self.assertContains(response, "cell-payer")
        self.assertNotContains(response, "cell-payer editable")

    def test_group_check_requires_payer(self):
        for user in (self.student, self.student_b):
            self.client.force_login(user)
            response = self.client.post(
                "/items/batch/check/",
                json.dumps(
                    {
                        "group": self.group.pk,
                        "groups": [
                            {
                                "title": "打印费",
                                "category": self.category.pk,
                                "actual_amount": "5.00",
                                "payer_name": "",
                                "files": [
                                    {"kind": "invoice", "amount": "5.00"},
                                    {"kind": "payment", "amount": "5.00"},
                                ],
                            }
                        ],
                    }
                ),
                content_type="application/json",
            )
            self.assertIn("请填写付款人", response.json()["groups"][0]["issues"])

    def test_inactive_payer_account_survives_panel_edit(self):
        payer = User.objects.create_user("inactive23", password="pw", first_name="停用")
        self.group.user_set.add(payer)
        item = Item.objects.create(
            owner=payer,
            payer_name="停用",
            uploaded_by=self.student,
            batch=self.batch,
            category=self.category,
            title="停用账号条目",
            actual_amount="5.00",
            position=1,
        )
        payer.is_active = False
        payer.save(update_fields=["is_active"])
        self.client.force_login(self.staff)
        response = self.client.post(
            f"/items/{item.pk}/edit/",
            _item_data(
                category=self.category.pk,
                owner=payer.pk,
                payer_name="停用",
                status=Item.STATUS_PENDING,
                title="停用账号条目改",
                version=item.updated_at.isoformat(),
            ),
        )
        self.assertRedirects(response, "/")
        item.refresh_from_db()
        self.assertEqual(item.owner, payer)
        self.assertEqual(item.title, "停用账号条目改")
        self.assertEqual(item.payer_name, "停用")

    def test_panel_owner_change_syncs_default_payer_name(self):
        item = Item.objects.create(
            owner=self.student,
            payer_name="张三",
            uploaded_by=self.student,
            batch=self.batch,
            category=self.category,
            title="换付款人",
            actual_amount="5.00",
            position=1,
        )
        self.client.force_login(self.staff)
        response = self.client.post(
            f"/items/{item.pk}/edit/",
            _item_data(
                category=self.category.pk,
                owner=self.student_b.pk,
                payer_name="张三",
                status=Item.STATUS_PENDING,
                version=item.updated_at.isoformat(),
            ),
        )
        self.assertRedirects(response, "/")
        item.refresh_from_db()
        self.assertEqual(item.owner, self.student_b)
        self.assertEqual(item.payer_name, "李四")

    def test_member_create_honors_payer_fields(self):
        self.client.force_login(self.student_b)
        response = self.client.post(
            "/items/new/", _item_data(category=self.category.pk, payer_name="王五")
        )
        self.assertRedirects(response, "/")
        item = Item.objects.latest("id")
        self.assertEqual(item.payer_name, "王五")
        self.assertIsNone(item.owner)
        self.assertEqual(item.uploaded_by, self.student_b)

    def test_member_create_links_payer_account(self):
        # 姓名仍是提交者本人时随所选账号带出
        self.client.force_login(self.student_b)
        response = self.client.post(
            "/items/new/",
            _item_data(category=self.category.pk, payer_name="李四", owner=self.student_b.pk),
        )
        self.assertRedirects(response, "/")
        item = Item.objects.latest("id")
        self.assertEqual(item.payer_name, "李四")
        self.assertEqual(item.owner, self.student_b)
        self.assertEqual(item.uploaded_by, self.student_b)

    def test_member_create_defaults_to_self_payer(self):
        self.client.force_login(self.student_b)
        response = self.client.post("/items/new/", _item_data(category=self.category.pk))
        self.assertRedirects(response, "/")
        item = Item.objects.latest("id")
        self.assertEqual(item.payer_name, "李四")
        self.assertEqual(item.owner, self.student_b)

    def test_member_create_blank_payer_defaults_to_self(self):
        self.client.force_login(self.student_b)
        response = self.client.post(
            "/items/new/", _item_data(category=self.category.pk, payer_name="")
        )
        self.assertRedirects(response, "/")
        item = Item.objects.latest("id")
        self.assertEqual(item.payer_name, "李四")
        self.assertEqual(item.owner, self.student_b)

    def test_member_edits_payer_in_panel(self):
        item = self._create_item(self.student_b)
        self.client.force_login(self.student_b)
        response = self.client.post(
            f"/items/{item.pk}/edit/",
            _item_data(
                category=self.category.pk,
                payer_name="王五",
                version=item.updated_at.isoformat(),
            ),
        )
        self.assertRedirects(response, "/")
        item.refresh_from_db()
        self.assertEqual(item.payer_name, "王五")
        self.assertIsNone(item.owner)

    def test_member_panel_shows_payer_fields(self):
        item = self._create_item(self.student_b)
        self.client.force_login(self.student_b)
        response = self.client.get(f"/items/{item.pk}/panel/")
        self.assertContains(response, 'name="payer_name"')
        self.assertContains(response, 'name="owner"')

    def test_export_zip_sanitizes_payer_name(self):
        item = Item.objects.create(
            owner=None,
            payer_name="../外部/人员",
            uploaded_by=self.student,
            batch=self.batch,
            category=self.category,
            title="路径字符",
            actual_amount="5.00",
            position=1,
            status=Item.STATUS_APPROVED,
        )
        Attachment.objects.create(
            item=item,
            kind=Attachment.KIND_INVOICE,
            file=_png_upload("invoice.png"),
            amount=Decimal("5.00"),
        )
        self.client.force_login(self.staff)
        response = self.client.get("/export/zip/", {"batch": self.batch.pk})
        names = zipfile.ZipFile(BytesIO(_response_bytes(response))).namelist()
        self.assertTrue(names)
        for name in names:
            self.assertNotIn("/", name)
            self.assertNotIn("\\", name)

    def test_uploader_can_drop_returned_proxy_item(self):
        self.batch.submitted_at = timezone.now()
        self.batch.save(update_fields=["submitted_at"])
        item = Item.objects.create(
            owner=self.student_b,
            payer_name="李四",
            uploaded_by=self.student,
            batch=self.batch,
            category=self.category,
            title="财务退回条目",
            actual_amount="5.00",
            position=1,
            status=Item.STATUS_APPROVED,
            settlement_status=Item.SETTLEMENT_RETURNED,
            settlement_reason="发票有误",
        )
        self.client.force_login(self.student)
        response = self.client.post(
            f"/items/{item.pk}/settlement/",
            {"status": Item.SETTLEMENT_DROPPED, "reason": "不再报销"},
        )
        self.assertEqual(response.status_code, 200)
        item.refresh_from_db()
        self.assertEqual(item.settlement_status, Item.SETTLEMENT_DROPPED)

    def test_board_review_controls_follow_proxy_uploader(self):
        proxy = Item.objects.create(
            owner=self.student_b,
            payer_name="李四",
            uploaded_by=self.student,
            batch=self.batch,
            category=self.category,
            title="代传条目",
            actual_amount="5.00",
            position=1,
        )
        own = Item.objects.create(
            owner=self.student,
            payer_name="张三",
            uploaded_by=self.student,
            batch=self.batch,
            category=self.category,
            title="自己条目",
            actual_amount="6.00",
            position=2,
        )
        self.client.force_login(self.student)
        html = self.client.get("/").content.decode()
        proxy_row = re.search(rf'<tr data-pk="{proxy.pk}".*?</tr>', html, re.S).group()
        own_row = re.search(rf'<tr data-pk="{own.pk}".*?</tr>', html, re.S).group()
        self.assertIn("cell-status editable", proxy_row)
        self.assertNotIn("cell-status editable", own_row)

    def test_export_orders_accountless_payer_after_same_name_account(self):
        Item.objects.create(
            owner=self.student,
            payer_name="张三",
            uploaded_by=self.student,
            batch=self.batch,
            category=self.category,
            title="有账号同名",
            actual_amount="1.00",
            position=1,
            status=Item.STATUS_APPROVED,
        )
        Item.objects.create(
            owner=None,
            payer_name="张三",
            uploaded_by=self.student,
            batch=self.batch,
            category=self.category,
            title="无账号同名",
            actual_amount="2.00",
            position=2,
            status=Item.STATUS_APPROVED,
        )
        self.client.force_login(self.staff)
        export = self.client.get("/export/excel/", {"batch": self.batch.pk})
        ws = load_workbook(BytesIO(export.content)).active
        titles = [ws.cell(row=row, column=2).value for row in range(2, ws.max_row + 1)]
        titles = [title for title in titles if title in ("有账号同名", "无账号同名")]
        self.assertEqual(titles, ["有账号同名", "无账号同名"])

    def test_board_filter_and_export_use_payer_name(self):
        Item.objects.create(
            owner=None,
            payer_name="外部人员",
            uploaded_by=self.student,
            batch=self.batch,
            category=self.category,
            title="无账号条目",
            actual_amount="5.00",
            position=1,
            status=Item.STATUS_APPROVED,
        )
        Item.objects.create(
            owner=self.student_b,
            payer_name="李四",
            uploaded_by=self.student_b,
            batch=self.batch,
            category=self.category,
            title="有账号条目",
            actual_amount="6.00",
            position=2,
            status=Item.STATUS_APPROVED,
        )
        self.client.force_login(self.staff)
        response = self.client.get("/", {"payer": "外部人员|"})
        self.assertEqual(response.context["summary"]["actual_total"], Decimal("5.00"))
        self.assertContains(response, "无账号条目")
        self.assertContains(response, 'data-payer-name="外部人员"')
        self.assertNotContains(response, "有账号条目")

        export = self.client.get("/export/excel/", {"batch": self.batch.pk})
        ws = load_workbook(BytesIO(export.content)).active
        payer_cells = [ws.cell(row=row, column=5).value for row in range(2, ws.max_row + 1)]
        self.assertIn("外部人员", payer_cells)
        self.assertIn("李四", payer_cells)


class ItemFieldUpdateTests(SubmissionTestCase):
    def _post_field(self, item, field, value, as_user=None, comment=None):
        payload = {"field": field, "value": value}
        if comment is not None:
            payload["comment"] = comment
        self.client.force_login(as_user or self.student)
        return self.client.post(
            f"/items/{item.pk}/field/",
            json.dumps(payload),
            content_type="application/json",
        )

    def test_owner_updates_title(self):
        item = self._create_item(self.student)
        response = self._post_field(item, "title", "新明细")
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["ok"])
        item.refresh_from_db()
        self.assertEqual(item.title, "新明细")

    def test_other_student_forbidden(self):
        item = self._create_item(self.student)
        self.assertEqual(
            self._post_field(item, "title", "x", as_user=self.student_b).status_code, 403
        )

    def test_student_cannot_change_status_or_owner(self):
        item = self._create_item(self.student)
        self.assertEqual(self._post_field(item, "status", "approved").status_code, 403)
        self.assertEqual(self._post_field(item, "owner", self.student_b.pk).status_code, 403)
        item.refresh_from_db()
        self.assertEqual(item.status, Item.STATUS_PENDING)
        self.assertEqual(item.owner, self.student)

    def test_staff_changes_status_and_owner_with_audit(self):
        item = self._create_item(self.student)
        response = self._post_field(
            item, "status", "approved", as_user=self.staff, comment="已核对，实付一致"
        )
        self.assertEqual(response.status_code, 200)
        response = self._post_field(item, "owner", self.student_b.pk, as_user=self.staff)
        self.assertEqual(response.status_code, 200)
        item.refresh_from_db()
        self.assertEqual(item.status, Item.STATUS_APPROVED)
        self.assertEqual(item.owner, self.student_b)
        status_log = AuditLog.objects.get(action="update", item=item, comment="已核对，实付一致")
        self.assertEqual(status_log.snapshot, {"status": ["pending", "approved"]})
        self.assertEqual(status_log.actor, self.staff)
        owner_log = AuditLog.objects.filter(action="update").latest("id")
        self.assertEqual(
            owner_log.snapshot,
            {"payer_name": ["张三", "李四"], "owner": ["张三", "李四"]},
        )
        self.assertEqual(owner_log.comment, "")

    def test_status_change_requires_comment(self):
        item = self._create_item(self.student)
        before = AuditLog.objects.count()
        response = self._post_field(item, "status", "rejected", as_user=self.staff)
        self.assertEqual(response.status_code, 400)
        self.assertIn("审核意见", response.json()["error"])
        item.refresh_from_db()
        self.assertEqual(item.status, Item.STATUS_PENDING)
        self.assertEqual(AuditLog.objects.count(), before)

    def test_status_change_rejects_non_string_comment(self):
        item = self._create_item(self.student)
        response = self._post_field(item, "status", "approved", as_user=self.staff, comment=123)
        self.assertEqual(response.status_code, 400)

    def test_status_comment_capped_at_200(self):
        item = self._create_item(self.student)
        response = self._post_field(
            item, "status", "approved", as_user=self.staff, comment="长" * 201
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("200", response.json()["error"])

    def test_status_change_same_value_with_comment_rejected(self):
        item = self._create_item(self.student)
        response = self._post_field(
            item, "status", "pending", as_user=self.staff, comment="写错地方了"
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("留空", response.json()["error"])

    def test_status_change_stores_comment_and_chinese_display(self):
        item = self._create_item(self.student)
        response = self._post_field(
            item, "status", "rejected", as_user=self.staff, comment="发票抬头不对，请换开"
        )
        self.assertEqual(response.status_code, 200)
        item.refresh_from_db()
        self.assertEqual(item.status, Item.STATUS_REJECTED)
        log = AuditLog.objects.filter(action="update").latest("id")
        self.assertEqual(log.actor, self.staff)
        self.assertEqual(log.comment, "发票抬头不对，请换开")
        self.assertIn(("状态", "由 待审核 改为 审核退回"), log.detail_rows())
        self.assertIn(("审核意见", "发票抬头不对，请换开"), log.detail_rows())

    def test_category_change_appends_to_end(self):
        other_category = Category.objects.create(name="其他类别", order=5)
        first = self._create_item(self.student)  # position 1
        self._create_item(self.student)  # position 2
        response = self._post_field(first, "category", other_category.pk)
        self.assertEqual(response.status_code, 200)
        first.refresh_from_db()
        self.assertEqual(first.category_id, other_category.pk)
        self.assertEqual(first.position, 3)  # next_position()：落到目标类别末尾

    def test_invalid_amount_rejected(self):
        item = self._create_item(self.student)
        for bad in ("abc", "1.005", "100000000"):
            with self.subTest(amount=bad):
                response = self._post_field(item, "actual_amount", bad)
                self.assertEqual(response.status_code, 400)
        item.refresh_from_db()
        self.assertEqual(str(item.actual_amount), "100.00")

    def test_legacy_negative_row_allows_non_amount_edits(self):
        # 历史负数行：行内改非金额字段不被金额校验拦下，改金额则必须改成非负
        item = Item.objects.create(
            owner=self.student,
            payer_name="张三",
            uploaded_by=self.student,
            batch=self.batch,
            category=self.category,
            title="历史负数",
            actual_amount="-50.00",
            invoice_amount="100.00",
            position=1,
        )
        response = self._post_field(item, "title", "改名")
        self.assertEqual(response.status_code, 200)
        item.refresh_from_db()
        self.assertEqual(item.title, "改名")
        self.assertEqual(str(item.actual_amount), "-50.00")
        self.assertEqual(self._post_field(item, "actual_amount", "-10.00").status_code, 400)
        response = self._post_field(item, "actual_amount", "10.00")
        self.assertEqual(response.status_code, 200)
        item.refresh_from_db()
        self.assertEqual(str(item.actual_amount), "10.00")

    def test_negative_amount_rejected(self):
        item = self._create_item(self.student)
        for field in ("actual_amount", "invoice_amount"):
            with self.subTest(field=field):
                response = self._post_field(item, field, "-50.00")
                self.assertEqual(response.status_code, 400)
                self.assertIn("金额不能为负", response.json()["error"])
        item.refresh_from_db()
        self.assertEqual(str(item.actual_amount), "100.00")
        self.assertEqual(str(item.invoice_amount), "100.00")

    def test_zero_amount_accepted(self):
        item = self._create_item(self.student)
        response = self._post_field(item, "actual_amount", "0")
        self.assertEqual(response.status_code, 200)
        item.refresh_from_db()
        self.assertEqual(str(item.actual_amount), "0.00")

    def test_amount_save_returns_quantized_value(self):
        # 行内回填用响应里的标准值：输入 15 应回填 15.00，与刷新后的模板输出一致
        item = self._create_item(self.student, actual_amount="10.00")
        response = self._post_field(item, "actual_amount", "15")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["value"], "15.00")
        item.refresh_from_db()
        self.assertEqual(str(item.actual_amount), "15.00")

    def test_invoice_amount_save_returns_quantized_value(self):
        item = self._create_item(self.student, invoice_amount="10.00")
        response = self._post_field(item, "invoice_amount", "15.5")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["value"], "15.50")
        item.refresh_from_db()
        self.assertEqual(str(item.invoice_amount), "15.50")
        response = self._post_field(item, "invoice_amount", "")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["value"], "")
        response = self._post_field(item, "invoice_amount", "0")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["value"], "0.00")

    def test_amount_save_rejection_keeps_previous_value(self):
        item = self._create_item(self.student, actual_amount="10.00")
        response = self._post_field(item, "actual_amount", "15.555")
        self.assertEqual(response.status_code, 400)
        self.assertIn("两位小数", response.json()["error"])
        self.assertNotIn("value", response.json())
        item.refresh_from_db()
        self.assertEqual(str(item.actual_amount), "10.00")

    def test_non_amount_save_omits_value(self):
        item = self._create_item(self.student)
        response = self._post_field(item, "title", "新明细")
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("value", response.json())


class ConcurrentSaveIsolationTests(SubmissionTestCase):
    """条目写入口并发隔离：版本冲突 409、按字段写回、锁内复查冻结。

    交错场景沿 issue #97 的方法：替换一个检查函数，把另一个写请求插到
    本请求的读写之间。SQLite 没有行锁，复查语义才由测试直接观察；
    PostgreSQL 上的真实互斥见 ItemWriteLockTests。
    """

    def _post_field(self, item, field, value, as_user=None, **extra):
        self.client.force_login(as_user or self.student)
        payload = {"field": field, "value": value, **extra}
        return self.client.post(
            f"/items/{item.pk}/field/",
            json.dumps(payload),
            content_type="application/json",
        )

    def _edit_data(self, item, **overrides):
        data = _item_data(category=self.category.pk, **overrides)
        data.setdefault("payer_name", item.payer_name)
        data["version"] = item.updated_at.isoformat()
        return data

    def test_stale_panel_form_conflicts(self):
        item = self._create_item(self.student, actual_amount="356.50", invoice_amount="356.50")
        stale_version = item.updated_at.isoformat()
        self._post_field(item, "actual_amount", "357.50", as_user=self.staff)
        self._post_field(item, "status", "approved", as_user=self.staff, comment="已核对")
        self.client.force_login(self.student)
        data = _item_data(
            category=self.category.pk,
            payer_name="张三",
            title="新明细",
            actual_amount="356.50",
            invoice_amount="356.50",
        )
        data["version"] = stale_version
        response = self.client.post(
            f"/items/{item.pk}/edit/", data, headers={"x-requested-with": "fetch"}
        )
        self.assertEqual(response.status_code, 409)
        self.assertIn("他人修改", response.json()["error"])
        item.refresh_from_db()
        self.assertEqual(str(item.actual_amount), "357.50")
        self.assertEqual(item.status, Item.STATUS_APPROVED)
        self.assertEqual(item.title, "硬盘")
        # 拒绝的保存不留痕：只有管理员的金额与状态两条更新记录
        self.assertEqual(AuditLog.objects.filter(item=item, action="update").count(), 2)

    def test_panel_edit_without_version_conflicts(self):
        item = self._create_item(self.student)
        self.client.force_login(self.student)
        response = self.client.post(
            f"/items/{item.pk}/edit/",
            _item_data(category=self.category.pk, title="新明细", payer_name="张三"),
            headers={"x-requested-with": "fetch"},
        )
        self.assertEqual(response.status_code, 409)
        item.refresh_from_db()
        self.assertEqual(item.title, "硬盘")

    def test_fresh_panel_form_saves(self):
        item = self._create_item(self.student, actual_amount="10.00", invoice_amount="10.00")
        self.client.force_login(self.student)
        response = self.client.post(
            f"/items/{item.pk}/edit/",
            self._edit_data(item, title="改名", actual_amount="12.00", invoice_amount="12.00"),
            headers={"x-requested-with": "fetch"},
        )
        self.assertEqual(response.status_code, 200)
        item.refresh_from_db()
        self.assertEqual(item.title, "改名")
        self.assertEqual(str(item.actual_amount), "12.00")

    @skipIfDBFeature("has_select_for_update")
    def test_inline_field_save_keeps_concurrent_review(self):
        item = self._create_item(self.student)
        original = Item.full_clean

        def interleave(inner_self, **kwargs):
            # 请求已读出条目（内存 status=pending），此刻管理员审核通过写库
            Item.objects.filter(pk=inner_self.pk).update(status=Item.STATUS_APPROVED)
            return original(inner_self, **kwargs)

        with mock.patch("core.models.Item.full_clean", autospec=True, side_effect=interleave):
            response = self._post_field(item, "title", "新明细")
        self.assertEqual(response.status_code, 200)
        item.refresh_from_db()
        self.assertEqual(item.title, "新明细")
        self.assertEqual(item.status, Item.STATUS_APPROVED)
        log = AuditLog.objects.filter(item=item, actor=self.student, action="update").latest("id")
        self.assertEqual(list(log.snapshot), ["title"])

    @skipIfDBFeature("has_select_for_update")
    def test_inline_field_save_rejected_after_mid_request_submit(self):
        item = self._create_item(self.student)
        original = views._json_payload

        def interleave(request):
            # 请求刚到达，批次此刻被上报，冻结检查必须复查到
            Batch.objects.filter(pk=item.batch_id).update(submitted_at=timezone.now())
            return original(request)

        with mock.patch("core.views._json_payload", side_effect=interleave):
            response = self._post_field(item, "title", "新明细")
        self.assertEqual(response.status_code, 403)
        item.refresh_from_db()
        self.assertEqual(item.title, "硬盘")

    @skipIfDBFeature("has_select_for_update")
    def test_review_keeps_concurrent_content_change(self):
        item = self._create_item(self.student)
        original = review.review_comment

        def interleave(raw, changed):
            # 审核请求已读出条目，此刻学生行内改明细写库
            Item.objects.filter(pk=item.pk).update(title="并发改")
            return original(raw, changed)

        self.client.force_login(self.staff)
        with mock.patch("core.review.review_comment", side_effect=interleave):
            response = self.client.post(
                f"/items/{item.pk}/review/", {"status": "approved", "comment": "已核对"}
            )
        self.assertEqual(response.status_code, 200)
        item.refresh_from_db()
        self.assertEqual(item.status, Item.STATUS_APPROVED)
        self.assertEqual(item.title, "并发改")
        log = AuditLog.objects.filter(item=item, actor=self.staff, action="update").latest("id")
        self.assertEqual(list(log.snapshot), ["status"])

    @skipIfDBFeature("has_select_for_update")
    def test_reorder_keeps_concurrent_content_change(self):
        item_a = self._create_item(self.student, title="甲")
        item_b = self._create_item(self.student, title="乙")
        version_before = item_b.updated_at
        original = Item.next_position

        def interleave():
            # 调序请求已读出条目，此刻学生行内改明细写库
            Item.objects.filter(pk=item_b.pk).update(title="并发改")
            return original()

        self.client.force_login(self.staff)
        with mock.patch("core.models.Item.next_position", side_effect=interleave):
            response = self.client.post(
                "/items/reorder/",
                data=json.dumps({"order": [item_b.pk, item_a.pk], "category": self.category.pk}),
                content_type="application/json",
            )
        self.assertEqual(response.status_code, 200)
        item_b.refresh_from_db()
        self.assertEqual(item_b.title, "并发改")
        # 调序只写 position，不触碰内容字段，也不改变表单版本
        self.assertEqual(item_b.updated_at, version_before)
        positions = {
            obj.pk: obj.position for obj in Item.objects.filter(pk__in=[item_a.pk, item_b.pk])
        }
        self.assertLess(positions[item_b.pk], positions[item_a.pk])

    @skipIfDBFeature("has_select_for_update")
    def test_attachment_edit_rejected_after_mid_request_submit(self):
        item = self._create_item(self.student)
        attachment = item.attachments.get(kind=Attachment.KIND_PAYMENT)
        original = settlement.lock_item

        def interleave(inner_item):
            # 锁前检查已通过，此刻批次被上报，拒绝只能来自锁内复查
            Batch.objects.filter(pk=inner_item.batch_id).update(submitted_at=timezone.now())
            return original(inner_item)

        self.client.force_login(self.student)
        with mock.patch("core.settlement.lock_item", side_effect=interleave):
            response = self.client.post(
                f"/items/attachments/{attachment.pk}/edit/",
                {
                    "kind": Attachment.KIND_PAYMENT,
                    "amount": "55.50",
                    "order_no": "",
                    "merchant_no": "",
                    "invoice_no": "",
                },
            )
        self.assertEqual(response.status_code, 403)
        attachment.refresh_from_db()
        self.assertIsNone(attachment.amount)

    @skipIfDBFeature("has_select_for_update")
    def test_attachment_delete_rejected_after_mid_request_submit(self):
        item = self._create_item(self.student)
        attachment = item.attachments.get(kind=Attachment.KIND_PAYMENT)
        original = settlement.lock_item

        def interleave(inner_item):
            Batch.objects.filter(pk=inner_item.batch_id).update(submitted_at=timezone.now())
            return original(inner_item)

        self.client.force_login(self.student)
        with mock.patch("core.settlement.lock_item", side_effect=interleave):
            response = self.client.post(f"/items/attachments/{attachment.pk}/delete/")
        self.assertEqual(response.status_code, 403)
        self.assertTrue(Attachment.objects.filter(pk=attachment.pk).exists())

    @skipIfDBFeature("has_select_for_update")
    def test_delete_rejected_after_mid_request_submit(self):
        item = self._create_item(self.student)
        original = settlement.lock_item

        def interleave(inner_item):
            # 锁前检查已通过，批次此刻被上报，拒绝只能来自锁内复查
            Batch.objects.filter(pk=inner_item.batch_id).update(submitted_at=timezone.now())
            return original(inner_item)

        self.client.force_login(self.student)
        with mock.patch("core.settlement.lock_item", side_effect=interleave):
            response = self.client.post(f"/items/{item.pk}/delete/")
        self.assertEqual(response.status_code, 403)
        self.assertTrue(Item.objects.filter(pk=item.pk).exists())

    @skipIfDBFeature("has_select_for_update")
    def test_bulk_delete_rejected_after_mid_request_submit(self):
        item_a = self._create_item(self.student, title="甲")
        item_b = self._create_item(self.student, title="乙")
        original = views._item_delete_blocker
        fired = []

        def interleave(user, inner_item, group_ids=None):
            if not fired:
                fired.append(True)
                # 预检查读的是锁前旧值，此刻批次被上报，拒绝只能来自锁内复查
                Batch.objects.filter(pk=inner_item.batch_id).update(submitted_at=timezone.now())
            return original(user, inner_item, group_ids)

        self.client.force_login(self.student)
        with mock.patch("core.views._item_delete_blocker", side_effect=interleave):
            response = self.client.post(
                "/items/bulk-delete/",
                data=json.dumps({"ids": [item_a.pk, item_b.pk]}),
                content_type="application/json",
            )
        self.assertEqual(response.status_code, 403)
        self.assertEqual(Item.objects.filter(pk__in=[item_a.pk, item_b.pk]).count(), 2)

    @skipIfDBFeature("has_select_for_update")
    def test_settlement_keeps_concurrent_content_change(self):
        item = self._create_item(self.student)
        self._post_field(item, "status", "approved", as_user=self.staff, comment="通过")
        self.batch.submitted_at = timezone.now()
        self.batch.save(update_fields=["submitted_at"])
        original = settlement.parse_paid_on

        def interleave(raw):
            # 结算请求已读出条目，此刻学生行内改明细写库
            Item.objects.filter(pk=item.pk).update(title="并发改")
            return original(raw)

        self.client.force_login(self.staff)
        with mock.patch("core.settlement.parse_paid_on", side_effect=interleave):
            response = self.client.post(
                f"/items/{item.pk}/settlement/",
                {"status": "paid", "paid_on": "2026-11-13"},
            )
        self.assertEqual(response.status_code, 200)
        item.refresh_from_db()
        self.assertEqual(item.settlement_status, Item.SETTLEMENT_PAID)
        self.assertEqual(item.title, "并发改")


class ItemWriteLockTests(TransactionTestCase):
    """条目写入口在 PostgreSQL 上由批次行锁串行化：上报进行中时内容写请求等待后再复查。"""

    @skipUnlessDBFeature("has_select_for_update")
    def test_content_write_waits_for_inflight_submit(self):
        group = Group.objects.create(name="锁组")
        staff = User.objects.create_user("locker22", password="pw", is_staff=True)
        category = Category.objects.create(name="锁类别", order=0)
        batch = Batch.objects.create(name="锁批次", group=group)
        item = Item.objects.create(
            owner=staff,
            payer_name="锁定",
            uploaded_by=staff,
            batch=batch,
            category=category,
            title="原值",
            actual_amount="1.00",
            position=1,
            status=Item.STATUS_APPROVED,
        )
        batch_locked = Barrier(2)
        errors = []

        def submitter():
            try:
                with transaction.atomic():
                    Batch.objects.select_for_update().get(pk=batch.pk)
                    batch_locked.wait(timeout=10)
                    time.sleep(0.3)  # 留出窗口：未上锁的写请求会在此期间穿过
                    Batch.objects.filter(pk=batch.pk).update(submitted_at=timezone.now())
            except Exception as exc:
                errors.append(exc)
            finally:
                connections.close_all()

        def editor():
            try:
                batch_locked.wait(timeout=10)
                with transaction.atomic():
                    locked = settlement.lock_item(item)
                    if not locked.batch.is_submitted:  # 与视图的冻结复查同一判断
                        Item.objects.filter(pk=item.pk).update(title="并发改")
            except Exception as exc:
                errors.append(exc)
            finally:
                connections.close_all()

        threads = [Thread(target=submitter), Thread(target=editor)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=15)
        self.assertEqual(errors, [])
        item.refresh_from_db()
        batch.refresh_from_db()
        self.assertIsNotNone(batch.submitted_at)
        self.assertEqual(item.title, "原值")


class PostgresConcurrencyTests(MediaIsolationMixin, TransactionTestCase):
    """行锁并发用例：SQLite 跳过，CI 与本地在 PostgreSQL 16 上执行（#171）。

    锁序统一为 settlement.lock_item 的批次在前、条目在后；同步用 Barrier，
    先行者持锁留出短窗口，后行者的锁内读取必须看到先者已提交的效果。
    """

    def _item(self, *, batch=None, title="并发条目", invoice_no="", status=None):
        group = Group.objects.create(name=f"并发组-{uuid.uuid4().hex[:6]}")
        staff = User.objects.create_user(f"pg-{uuid.uuid4().hex[:8]}", password="pw", is_staff=True)
        category = Category.objects.create(name=f"并发类别-{uuid.uuid4().hex[:6]}", order=0)
        batch = batch or Batch.objects.create(name=f"并发批次-{uuid.uuid4().hex[:6]}", group=group)
        item = Item.objects.create(
            owner=staff,
            payer_name="并发",
            uploaded_by=staff,
            batch=batch,
            category=category,
            title=title,
            actual_amount="1.00",
            position=Item.next_position(),
            status=status or Item.STATUS_PENDING,
        )
        attachment = Attachment(item=item, kind=Attachment.KIND_INVOICE)
        attachment.file.save(f"{uuid.uuid4().hex}.png", ContentFile(PNG_1X1), save=True)
        if invoice_no:
            Attachment.objects.filter(pk=attachment.pk).update(invoice_no=invoice_no)
        return item

    @skipUnlessDBFeature("has_select_for_update")
    def test_same_number_concurrent_approval_is_serialized(self):
        """并发审核同一条目：行锁串行化，第二次审核读不到待审核状态（#171）。"""
        item = self._item(invoice_no="PGINV-1")
        item.refresh_from_db()
        started = Barrier(2)
        gate_results = []
        errors = []

        def reviewer(name):
            started.wait(timeout=10)  # 两线程到齐后同时进事务：后行者阻塞在行锁上
            try:
                with transaction.atomic():
                    locked = settlement.lock_item(item)
                    time.sleep(0.3)  # 先行者持锁留窗，无锁的后行者会在此穿窗读旧状态
                    if locked.status != Item.STATUS_PENDING:
                        gate_results.append(name)  # 锁内复查：已不是待审核，放弃
                        return
                    Item.objects.filter(pk=locked.pk).update(status=Item.STATUS_APPROVED)
                    gate_results.append(f"approved-{name}")
            except Exception as exc:
                errors.append(exc)
            finally:
                connections.close_all()

        threads = [
            Thread(target=reviewer, args=("first",)),
            Thread(target=reviewer, args=("second",)),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=15)
        self.assertEqual(errors, [])
        item.refresh_from_db()
        self.assertEqual(item.status, Item.STATUS_APPROVED)
        # 行锁使后到者在先到者提交后读取：恰一次 approve，另一次在锁内复查放弃
        self.assertEqual(
            gate_results.count("approved-first") + gate_results.count("approved-second"), 1
        )

    @skipUnlessDBFeature("has_select_for_update")
    def test_returned_reset_reads_committed_state(self):
        """财务退回改回未到账：后行请求在行锁后读到先行请求已提交的状态（#171）。"""
        item = self._item(status=Item.STATUS_APPROVED)
        Item.objects.filter(pk=item.pk).update(
            settlement_status=Item.SETTLEMENT_RETURNED, settlement_reason="金额不符"
        )
        item.refresh_from_db()
        started = Barrier(2)
        seen = []
        errors = []

        def reseter():
            try:
                with transaction.atomic():
                    locked = settlement.lock_item(item)
                    started.wait(timeout=10)
                    Item.objects.filter(pk=locked.pk).update(
                        settlement_status=Item.SETTLEMENT_UNSETTLED,
                        settlement_reason="",
                    )
                    time.sleep(0.3)  # 持锁窗口：无锁的后行者在此读旧状态
            except Exception as exc:
                errors.append(exc)
            finally:
                connections.close_all()

        def rechecker():
            try:
                started.wait(timeout=10)
                with transaction.atomic():
                    locked = settlement.lock_item(item)  # 阻塞到先行者提交
                    seen.append(locked.settlement_status)
            except Exception as exc:
                errors.append(exc)
            finally:
                connections.close_all()

        threads = [Thread(target=reseter), Thread(target=rechecker)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=15)
        self.assertEqual(errors, [])
        item.refresh_from_db()
        self.assertEqual(item.settlement_status, Item.SETTLEMENT_UNSETTLED)
        self.assertEqual(seen, [Item.SETTLEMENT_UNSETTLED])

    @skipUnlessDBFeature("has_select_for_update")
    def test_submit_blocks_number_edit_until_committed(self):
        """上报与改号交错：批次行锁使改号请求在上报提交后读到已上报状态（#171）。"""
        item = self._item(invoice_no="PGINV-A", status=Item.STATUS_APPROVED)
        started = Barrier(2)
        seen = []
        errors = []

        def submitter():
            try:
                with transaction.atomic():
                    Batch.objects.select_for_update().get(pk=item.batch_id)
                    started.wait(timeout=10)
                    Batch.objects.filter(pk=item.batch_id).update(submitted_at=timezone.now())
                    time.sleep(0.3)  # 持锁窗口
            except Exception as exc:
                errors.append(exc)
            finally:
                connections.close_all()

        def editor():
            try:
                started.wait(timeout=10)
                with transaction.atomic():
                    locked = settlement.lock_item(item)
                    # 改号前按视图同一口径复查：已上报批次不可改
                    seen.append(locked.batch.is_submitted)
                    if not locked.batch.is_submitted:
                        invoice = locked.attachment_of_kind(Attachment.KIND_INVOICE)
                        Attachment.objects.filter(pk=invoice.pk).update(invoice_no="PGINV-B")
            except Exception as exc:
                errors.append(exc)
            finally:
                connections.close_all()

        threads = [Thread(target=submitter), Thread(target=editor)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=15)
        self.assertEqual(errors, [])
        self.assertEqual(seen, [True])  # 上报已提交后改号请求必须看到已上报

    @skipUnlessDBFeature("has_select_for_update")
    def test_split_group_cross_batch_bulk_delete_locks_batches_in_id_order(self):
        """拆分组跨批次批量删除：两个请求都按批次 id 升序逐把加批次行锁（#171）。

        同一批次集合的 set 迭代顺序对两个线程一致，反序 id 的负载构造不出
        AB-BA 死锁，死锁失败检不出排序锁被删的回归；这里包一层
        Batch.objects.select_for_update，记录视图实际加锁的批次序列，直接
        断言升序。批次主键取 3 与 10：两键在 set 的槽位不同且迭代顺序是
        10 在前，排序锁被去掉时记录序列不再是升序，用例即失败。
        """
        group = Group.objects.create(name=f"拆分组-{uuid.uuid4().hex[:6]}")
        staff = User.objects.create_user(f"pg-{uuid.uuid4().hex[:8]}", password="pw", is_staff=True)
        category = Category.objects.create(name=f"拆分-{uuid.uuid4().hex[:6]}", order=0)
        batch_a = Batch.objects.create(pk=3, name=f"批次A-{uuid.uuid4().hex[:6]}", group=group)
        batch_b = Batch.objects.create(pk=10, name=f"批次B-{uuid.uuid4().hex[:6]}", group=group)
        split_key = uuid.uuid4().hex
        ids = []
        for batch in (batch_a, batch_b):
            item = Item.objects.create(
                owner=staff,
                payer_name="拆分",
                uploaded_by=staff,
                batch=batch,
                category=category,
                title="拆分条目",
                actual_amount="5.00",
                position=Item.next_position(),
                status=Item.STATUS_PENDING,
                split_group=split_key,
            )
            attachment = Attachment(item=item, kind=Attachment.KIND_PAYMENT)
            attachment.file.save(f"{uuid.uuid4().hex}.png", ContentFile(PNG_1X1), save=True)
            ids.append(item.pk)
        started = Barrier(2)
        errors = []
        sequences = []  # 每个线程记录视图加锁的批次 pk 序列
        recorded = threading.local()
        real_select_for_update = Batch.objects.select_for_update

        def recording_select_for_update(*args, **kwargs):
            queryset = real_select_for_update(*args, **kwargs)
            real_get = queryset.get
            batch_ids = recorded.batch_ids

            def recording_get(*get_args, **get_kwargs):
                batch_ids.append(get_kwargs["pk"])
                return real_get(*get_args, **get_kwargs)

            queryset.get = recording_get
            return queryset

        def delete_in_order(order):
            client = Client()
            client.force_login(staff)
            recorded.batch_ids = []
            try:
                started.wait(timeout=10)
                response = client.post(
                    "/items/bulk-delete/",
                    json.dumps({"ids": list(order)}),
                    content_type="application/json",
                )
                if response.status_code not in (200, 400):
                    # 400 是并发互斥的合理结果：先到者删除整组，后到者被告知已删
                    errors.append(
                        f"批量删除返回 {response.status_code}: {response.json().get('error')}"
                    )
                sequences.append(recorded.batch_ids)
            except Exception as exc:
                errors.append(exc)
            finally:
                connections.close_all()

        # 记录层挂在共用的 Batch.objects 上：主线程安装卸载，工作线程内触发
        Batch.objects.select_for_update = recording_select_for_update
        try:
            threads = [
                Thread(target=delete_in_order, args=(ids,)),
                Thread(target=delete_in_order, args=(list(reversed(ids)),)),
            ]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=15)
        finally:
            del Batch.objects.select_for_update  # 恢复 Manager 的查询集代理

        self.assertEqual(errors, [])
        # 两次请求都按升序逐把加锁（3 先于 10）；去掉排序锁时 set 迭代先出 10
        self.assertEqual(sequences, [[batch_a.pk, batch_b.pk], [batch_a.pk, batch_b.pk]])
        self.assertFalse(Item.objects.filter(pk__in=ids).exists())  # 两条目均已删除


class BoardScaleTests(SubmissionTestCase):
    """看板分页、远程搜索与行内保存的统计序号响应（#175）。"""

    def _approved(self, title, payer="张三", owner=None):
        owner = owner or self.student
        item = Item.objects.create(
            owner=owner,
            uploaded_by=owner,
            payer_name=payer,
            batch=self.batch,
            category=self.category,
            title=title,
            actual_amount=Decimal("10.00"),
            position=Item.next_position(),
            status=Item.STATUS_APPROVED,
        )
        attachment = Attachment(item=item, kind=Attachment.KIND_PAYMENT)
        attachment.file.save(f"{uuid.uuid4().hex}.png", ContentFile(PNG_1X1), save=True)
        return item

    def test_board_paginates_and_keeps_filters_on_links(self):
        """超过一页时只渲染当前页，翻页链接保留全部筛选参数（#175）。"""
        for index in range(160):
            self._approved(f"分页条目 {index}")
        self.client.force_login(self.staff)
        response = self.client.get("/", {"status": "approved"})
        self.assertEqual(response.context["page_count"], 2)
        self.assertEqual(response.context["total_rows"], 160)
        self.assertEqual(len(response.context["rows"]), 150)
        # 不手写 ? 前缀，querystring 标签自带；且保留 status 筛选
        self.assertContains(response, "page=2")
        self.assertContains(response, "status=approved")
        self.assertNotContains(response, "??page=")
        second = self.client.get("/", {"status": "approved", "page": "2"})
        self.assertEqual(len(second.context["rows"]), 10)

    def test_payer_search_without_query_returns_first_twenty(self):
        """不带 q 调付款人搜索不报错，返回前 20 个去重付款人（#175）。"""
        for index in range(25):
            self._approved(f"搜索条目 {index}", payer=f"付款人{index:02d}")
        self.client.force_login(self.staff)
        response = self.client.get("/board/search/payers/")
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(len(payload["results"]), 20)
        self.assertTrue(all("key" in row and "label" in row for row in payload["results"]))

    def test_payer_search_query_matches_name_and_username(self):
        self._approved("甲条目", payer="张三", owner=self.student)
        self._approved("乙条目", payer="李四", owner=self.student_b)
        self.client.force_login(self.staff)
        response = self.client.get("/board/search/payers/", {"q": "李四"})
        labels = [row["label"] for row in response.json()["results"]]
        self.assertEqual(len(labels), 1)
        self.assertIn("李四", labels[0])

    def test_payer_search_dedupes_before_truncating(self):
        """去重发生在截断之前：单个付款人的大量匹配行不挤掉其余付款人（#175）。

        付款人名按序相邻排列，截断窗口若先于去重，首个付款人的 250 行会
        占满窗口，返回只剩一个付款人。
        """
        for index in range(250):
            self._approved(f"大付款人条目 {index}", payer="付款1")
        for index in range(2, 7):
            self._approved(f"其它条目 {index}", payer=f"付款{index}")
        self.client.force_login(self.staff)
        response = self.client.get("/board/search/payers/", {"q": "付款"})
        results = response.json()["results"]
        labels = [row["label"] for row in results]
        self.assertEqual(len(results), 6)
        self.assertEqual(labels[0], "付款1")
        self.assertIn("付款6", labels)

    def test_category_order_only_injected_for_staff_unsubmitted(self):
        """category_order 注入条件与拖拽列一致：仅 staff 且批次未上报（#175）。"""
        self._approved("注入条目")
        self.client.force_login(self.staff)
        response = self.client.get("/")
        self.assertTrue(response.context["category_order"])
        self.client.force_login(self.student)
        self.assertEqual(self.client.get("/").context["category_order"], {})
        Batch.objects.filter(pk=self.batch.pk).update(submitted_at=timezone.now())
        self.client.force_login(self.staff)
        self.assertEqual(self.client.get("/").context["category_order"], {})

    def test_batch_search_limits_and_groups(self):
        """批次搜索按名称与组名匹配，返回带组名与前 20 个限制（#175）。"""
        self.client.force_login(self.staff)
        response = self.client.get("/board/search/batches/", {"q": "2025"})
        results = response.json()["results"]
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["group"], "甲组")
        self.assertLessEqual(len(response.json()["results"]), 20)

    def test_field_update_returns_seq_for_off_page_rows(self):
        """行内保存的 seq_by_pk 覆盖整批含分页外的行，与整页渲染同源（#175）。"""
        target = self._approved("目标条目")
        for index in range(5):
            self._approved(f"其它条目 {index}")
        self.client.force_login(self.staff)
        response = self.client.post(
            f"/items/{target.pk}/field/",
            json.dumps({"field": "title", "value": "改过标题", "context": {"status": "approved"}}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["summary"]["total"], 6)
        self.assertEqual(payload["summary"]["filtered"], True)
        self.assertEqual(len(payload["seq_by_pk"]), 6)  # 整批序号，不只当前页
        self.assertIn(str(target.pk), payload["seq_by_pk"])


class ReviewCommentTests(SubmissionTestCase):
    """审核意见的侧边栏与新建入口（看板行内入口见 ItemFieldUpdateTests）。"""

    def _panel_data(self, item, **overrides):
        data = {
            "title": item.title,
            "category": item.category.pk,
            "actual_amount": str(item.actual_amount),
            "invoice_amount": str(item.invoice_amount or ""),
            "status": item.status,
            "owner": item.owner.pk,
            "version": item.updated_at.isoformat(),
        }
        data.update(overrides)
        return data

    def test_staff_panel_shows_review_form(self):
        item = self._create_item(self.student)
        self.client.force_login(self.staff)
        response = self.client.get(f"/items/{item.pk}/panel/")
        self.assertContains(response, f"/items/{item.pk}/review/")

    def test_staff_panel_edit_form_omits_status_fields(self):
        item = self._create_item(self.student)
        self.client.force_login(self.staff)
        response = self.client.get(f"/items/{item.pk}/panel/")
        form = response.context["form"]
        self.assertNotIn("status", form.fields)
        self.assertNotIn("review_comment", form.fields)

    def test_staff_panel_form_saves_fields_without_changing_status(self):
        item = self._create_item(self.student)
        self.client.force_login(self.staff)
        response = self.client.post(
            f"/items/{item.pk}/edit/",
            {
                "title": "改过的明细",
                "category": item.category.pk,
                "actual_amount": "100.00",
                "invoice_amount": "100.00",
                "owner": item.owner.pk,
                "version": item.updated_at.isoformat(),
            },
            headers={"x-requested-with": "fetch"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["ok"])
        item.refresh_from_db()
        self.assertEqual(item.title, "改过的明细")
        self.assertEqual(item.status, Item.STATUS_PENDING)

    def test_panel_review_form_hidden_without_permission(self):
        item = self._create_item(self.student)
        self.client.force_login(self.student_b)
        response = self.client.get(f"/items/{item.pk}/panel/")
        self.assertNotContains(response, f"/items/{item.pk}/review/")

    def test_panel_status_change_requires_comment(self):
        item = self._create_item(self.student)
        before = AuditLog.objects.count()
        self.client.force_login(self.staff)
        response = self.client.post(
            f"/items/{item.pk}/edit/",
            self._panel_data(item, status=Item.STATUS_REJECTED),
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "请填写审核意见")
        item.refresh_from_db()
        self.assertEqual(item.status, Item.STATUS_PENDING)
        self.assertEqual(AuditLog.objects.count(), before)

    def test_panel_status_change_saves_comment(self):
        item = self._create_item(self.student)
        self.client.force_login(self.staff)
        response = self.client.post(
            f"/items/{item.pk}/edit/",
            self._panel_data(item, status=Item.STATUS_REJECTED, review_comment="抬头不对，请换开"),
        )
        self.assertRedirects(response, "/")
        item.refresh_from_db()
        self.assertEqual(item.status, Item.STATUS_REJECTED)
        log = AuditLog.objects.filter(action="update").latest("id")
        self.assertEqual(log.comment, "抬头不对，请换开")

    def test_panel_comment_without_status_change_rejected(self):
        item = self._create_item(self.student)
        before = AuditLog.objects.count()
        self.client.force_login(self.staff)
        response = self.client.post(
            f"/items/{item.pk}/edit/",
            self._panel_data(item, review_comment="手滑写的审核意见"),
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "审核意见请留空")
        self.assertEqual(AuditLog.objects.count(), before)

    def test_panel_status_change_to_approved_duplicate_blocked(self):
        """侧边栏整页编辑置为已通过与审核入口同一闸口（#169）。"""
        first = self._create_item(self.student)
        first.attachments.filter(kind=Attachment.KIND_PAYMENT).update(order_no=ALIPAY_ORDER_NO)
        first.status = Item.STATUS_APPROVED
        first.save(update_fields=["status"])
        second = self._create_item(self.student_b)
        second.attachments.filter(kind=Attachment.KIND_PAYMENT).update(order_no=ALIPAY_ORDER_NO)
        self.client.force_login(self.staff)
        response = self.client.post(
            f"/items/{second.pk}/edit/",
            self._panel_data(second, status=Item.STATUS_APPROVED, review_comment="通过"),
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "无法通过审核")
        second.refresh_from_db()
        self.assertEqual(second.status, Item.STATUS_PENDING)

    def test_staff_create_approved_requires_comment(self):
        self.client.force_login(self.staff)
        data = _item_data(
            category=self.category.pk, owner=self.staff.pk, status=Item.STATUS_APPROVED
        )
        response = self.client.post("/items/new/", data)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "请填写审核意见")
        self.assertFalse(Item.objects.filter(status=Item.STATUS_APPROVED).exists())

    def _orphan_item(self):
        """直接建条目，模拟缺付款凭证的存量数据。"""
        item = Item.objects.create(
            owner=self.student,
            uploaded_by=self.student,
            payer_name="张三",
            category=self.category,
            batch=self.batch,
            title="只有发票",
            actual_amount=Decimal("10.00"),
            invoice_amount=Decimal("10.00"),
        )
        Attachment.objects.create(
            item=item, kind=Attachment.KIND_INVOICE, file="attachments/i.png", amount="10.00"
        )
        return item

    def test_review_approved_rejects_missing_payment_side(self):
        item = self._orphan_item()
        self.client.force_login(self.staff)
        response = self.client.post(
            f"/items/{item.pk}/review/", {"status": "approved", "comment": "通过"}
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("缺少付款凭证", response.json()["error"])
        item.refresh_from_db()
        self.assertEqual(item.status, Item.STATUS_PENDING)

    def test_review_approved_accepts_transfer(self):
        item = self._orphan_item()
        Attachment.objects.create(
            item=item, kind=Attachment.KIND_TRANSFER, file="attachments/t.png", amount="10.00"
        )
        self.client.force_login(self.staff)
        response = self.client.post(
            f"/items/{item.pk}/review/", {"status": "approved", "comment": "通过"}
        )
        self.assertEqual(response.status_code, 200)
        item.refresh_from_db()
        self.assertEqual(item.status, Item.STATUS_APPROVED)

    def test_staff_create_approved_with_comment_logs_it(self):
        self.client.force_login(self.staff)
        data = _item_data(
            category=self.category.pk,
            owner=self.staff.pk,
            status=Item.STATUS_APPROVED,
            review_comment="存量条目，已人工核对",
        )
        response = self.client.post("/items/new/", data)
        self.assertRedirects(response, "/")
        item = Item.objects.latest("id")
        self.assertEqual(item.status, Item.STATUS_APPROVED)
        log = AuditLog.objects.get(action="create", item_pk=item.pk)
        self.assertEqual(log.comment, "存量条目，已人工核对")


class ItemReorderTests(SubmissionTestCase):
    def _reorder(self, order, category, as_user=None):
        self.client.force_login(as_user or self.staff)
        return self.client.post(
            "/items/reorder/",
            json.dumps({"category": category.pk, "order": order}),
            content_type="application/json",
        )

    def test_staff_reorder_updates_positions_and_seq(self):
        item_a = self._create_item(self.student)  # position 1
        item_b = self._create_item(self.student)  # position 2
        item_c = self._create_item(self.staff)  # position 3
        response = self._reorder([item_c.pk, item_b.pk, item_a.pk], self.category)
        self.assertEqual(response.status_code, 200)
        for item, position in ((item_c, 4), (item_b, 5), (item_a, 6)):
            item.refresh_from_db()
            self.assertEqual(item.position, position)
        self.client.force_login(self.staff)
        content = self.client.get("/").content.decode()
        pks = re.findall(r'data-pk="(\d+)"', content)
        # 跨付款人拖拽只改 position，不改变看板的付款人分组；同一付款人内按新 position 生效
        self.assertEqual(pks, [str(item_b.pk), str(item_a.pk), str(item_c.pk)])

    def test_student_forbidden(self):
        item = self._create_item(self.student)
        self.assertEqual(
            self._reorder([item.pk], self.category, as_user=self.student_b).status_code, 403
        )

    def test_order_must_cover_exactly(self):
        item_a = self._create_item(self.student)
        item_b = self._create_item(self.student)
        other_category = Category.objects.create(name="其他类别", order=5)
        other = Item.objects.create(
            owner=self.student,
            title="他类",
            category=other_category,
            batch=self.batch,
            actual_amount="1.00",
            position=10,
        )
        self.assertEqual(self._reorder([item_a.pk], self.category).status_code, 400)  # 缺行
        self.assertEqual(
            self._reorder([item_a.pk, item_b.pk, other.pk], self.category).status_code, 400
        )  # 跨类别
        self.assertEqual(
            self._reorder([item_a.pk, item_b.pk, item_b.pk], self.category).status_code, 400
        )  # 重复
        self.assertEqual(
            self._reorder([item_a.pk, 999999], self.category).status_code, 400
        )  # 不存在


class ExportBatchTests(SubmissionTestCase):
    def _approve(self, item):
        item.status = Item.STATUS_APPROVED
        item.save(update_fields=["status"])
        return item

    def test_export_blocked_on_duplicate_numbers(self):
        """导出前复查单号判重：同一发票号不能两次进入正式导出（#168）。"""
        item_a = self._approve(self._create_item(self.student))
        item_a.attachments.filter(kind=Attachment.KIND_INVOICE).update(invoice_no="12345678")
        other_batch = Batch.objects.create(name="第二批", group=self.group)
        item_b = self._approve(
            Item.objects.create(
                owner=self.student,
                title="他批条目",
                category=self.category,
                batch=other_batch,
                actual_amount="9.00",
                position=99,
            )
        )
        Attachment.objects.create(
            item=item_b, kind=Attachment.KIND_INVOICE, invoice_no="12345678", amount="9.00"
        )
        self.client.force_login(self.staff)
        response = self.client.get("/export/excel/", {"batch": self.batch.pk}, follow=True)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "无法导出")
        self.assertContains(response, f"条目 #{item_b.pk}")
        for path in ("/export/invoice-ledger/", "/export/zip/"):
            self.assertRedirects(self.client.get(path, {"batch": self.batch.pk}), "/")

    def test_export_allows_distinct_numbers(self):
        item = self._approve(self._create_item(self.student))
        item.attachments.filter(kind=Attachment.KIND_INVOICE).update(invoice_no="12345678")
        self.client.force_login(self.staff)
        response = self.client.get("/export/excel/", {"batch": self.batch.pk})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response["Content-Type"],
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )

    def test_batches_isolated_with_batch_filename(self):
        self._approve(self._create_item(self.student))
        other_batch = Batch.objects.create(name="第二批", group=self.group)
        self._approve(
            Item.objects.create(
                owner=self.student,
                title="他批条目",
                category=self.category,
                batch=other_batch,
                actual_amount="9.00",
                position=99,
            )
        )
        self.client.force_login(self.staff)
        response = self.client.get("/export/excel/", {"batch": self.batch.pk})
        self.assertRegex(_content_disposition(response), r"^2025 报销批次_\d{8}-\d{4}\.xlsx$")
        sheet = load_workbook(BytesIO(response.content)).active
        titles = [sheet.cell(row=r, column=2).value for r in range(2, sheet.max_row + 1)]
        self.assertIn("硬盘", titles)
        self.assertNotIn("他批条目", titles)
        # 缺省 batch 取最新批（第二批创建最晚）
        response = self.client.get("/export/excel/")
        sheet = load_workbook(BytesIO(response.content)).active
        titles = [sheet.cell(row=r, column=2).value for r in range(2, sheet.max_row + 1)]
        self.assertIn("他批条目", titles)
        self.assertNotIn("硬盘", titles)

    def test_zip_filename_contains_batch_name(self):
        Item.objects.create(
            owner=self.student,
            title="后提交排前",
            category=self.category,
            batch=self.batch,
            actual_amount="2.00",
            position=1,
            status=Item.STATUS_APPROVED,
        )
        Item.objects.create(
            owner=self.student,
            title="先提交排后",
            category=self.category,
            batch=self.batch,
            actual_amount="1.00",
            position=2,
            status=Item.STATUS_APPROVED,
        )
        self.client.force_login(self.staff)
        response = self.client.get("/export/zip/", {"batch": self.batch.pk})
        self.assertRegex(_content_disposition(response), r"^2025 报销批次_\d{8}-\d{4}\.zip$")

    def test_zip_names_transfer_attachment(self):
        item = self._create_item(self.student)
        Attachment.objects.create(
            item=item,
            kind=Attachment.KIND_TRANSFER,
            file=_png_upload("transfer.png"),
            amount="100.00",
        )
        self._approve(item)
        self.client.force_login(self.staff)
        response = self.client.get("/export/zip/", {"batch": self.batch.pk})
        names = zipfile.ZipFile(BytesIO(_response_bytes(response))).namelist()
        self.assertTrue(any("_对公转账凭证_1." in name for name in names), names)

    def test_zip_skips_missing_attachment_and_warns(self):
        """磁盘缺失的附件不进 zip，导出仍成功，提示列出付款人、标题与文件名。"""
        item = self._approve(self._create_item(self.student))
        invoice = item.attachments.get(kind=Attachment.KIND_INVOICE)
        Path(settings.MEDIA_ROOT, invoice.file.name).unlink()
        self.client.force_login(self.staff)
        with self.assertLogs("core.views", level="WARNING"):
            response = self.client.get("/export/zip/", {"batch": self.batch.pk})
        self.assertEqual(response.status_code, 200)
        names = zipfile.ZipFile(BytesIO(_response_bytes(response))).namelist()
        self.assertTrue(any("_支付记录_" in name for name in names))
        self.assertFalse(any("_发票_" in name for name in names))
        # 提示在导出后的下一个页面渲染，缺页必须让管理员看见
        board = self.client.get("/")
        self.assertContains(board, "附件文件缺失未导出：张三《硬盘》invoice.png")

    def test_zip_skip_notice_cookie_follows_session_domain(self):
        """导出走下载子域时提示 cookie 挂与登录态相同的域，主域看板收得到。"""
        item = self._approve(self._create_item(self.student))
        invoice = item.attachments.get(kind=Attachment.KIND_INVOICE)
        Path(settings.MEDIA_ROOT, invoice.file.name).unlink()
        self.client.force_login(self.staff)
        with override_settings(SESSION_COOKIE_DOMAIN=".example.com"):
            response = self.client.get("/export/zip/", {"batch": self.batch.pk})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.cookies["messages"]["domain"], ".example.com")

    def test_sheet_title_sanitizes_invalid_characters(self):
        # 批次名含 openpyxl 标签禁用字符 / 时替换为空格，导出不报错
        self.batch.name = "2025/09 批次"
        self.batch.save()
        self.client.force_login(self.staff)
        response = self.client.get("/export/excel/", {"batch": self.batch.pk})
        sheet = load_workbook(BytesIO(response.content)).active
        self.assertRegex(sheet.title, r"^2025 09 批次_\d{8}-\d{4}$")

    def test_sheet_title_truncates_long_batch_name(self):
        self.batch.name = "超长批次名" * 20  # 100 字符（模型上限）
        self.batch.save()
        self.client.force_login(self.staff)
        response = self.client.get("/export/excel/", {"batch": self.batch.pk})
        sheet = load_workbook(BytesIO(response.content)).active
        self.assertEqual(len(sheet.title), 31)
        self.assertRegex(sheet.title, r"_\d{8}-\d{4}$")

    def test_excel_seq_follows_position(self):
        Item.objects.create(
            owner=self.student,
            title="后提交排前",
            category=self.category,
            batch=self.batch,
            actual_amount="2.00",
            position=1,
            status=Item.STATUS_APPROVED,
        )
        Item.objects.create(
            owner=self.student,
            title="先提交排后",
            category=self.category,
            batch=self.batch,
            actual_amount="1.00",
            position=2,
            status=Item.STATUS_APPROVED,
        )
        self.client.force_login(self.staff)
        sheet = load_workbook(
            BytesIO(self.client.get("/export/excel/", {"batch": self.batch.pk}).content)
        ).active
        self.assertEqual(sheet.cell(row=2, column=1).value, 1)
        self.assertEqual(sheet.cell(row=2, column=2).value, "后提交排前")
        self.assertEqual(sheet.cell(row=3, column=1).value, 2)
        self.assertEqual(sheet.cell(row=3, column=2).value, "先提交排后")

    def test_excel_and_zip_group_same_payer_within_category(self):
        """同类别多付款人且 position 交错：类别内先按付款人姓名聚拢，Excel 与 zip 顺序一致。"""
        created = [
            self._create_item(self.student, title="张三一"),
            self._create_item(self.student_b, title="李四一"),
            self._create_item(self.student, title="张三二"),
            self._create_item(self.student_b, title="李四二"),
            self._create_item(self.staff, title="管理员一"),
        ]
        for item in created:
            self._approve(item)
        self.client.force_login(self.staff)
        sheet = load_workbook(
            BytesIO(self.client.get("/export/excel/", {"batch": self.batch.pk}).content)
        ).active
        rows = [
            (sheet.cell(row=row, column=1).value, sheet.cell(row=row, column=2).value)
            for row in range(2, sheet.max_row + 1)
            if isinstance(sheet.cell(row=row, column=1).value, int)
        ]
        self.assertEqual(
            rows,
            [
                (1, "张三一"),
                (2, "张三二"),
                (3, "李四一"),
                (4, "李四二"),
                (5, "管理员一"),
            ],
        )
        names = zipfile.ZipFile(
            BytesIO(_response_bytes(self.client.get("/export/zip/", {"batch": self.batch.pk})))
        ).namelist()
        self.assertEqual(
            [name for name in names if "_发票_" in name],
            [
                "信息服务费_01_张三_发票_1.pdf",
                "信息服务费_02_张三_发票_1.pdf",
                "信息服务费_03_李四_发票_1.pdf",
                "信息服务费_04_李四_发票_1.pdf",
                "信息服务费_05_管理员_发票_1.pdf",
            ],
        )

    def test_excel_orders_blank_first_name_by_username(self):
        """first_name 为空时按 username 排序。"""
        late = User.objects.create_user("bbb", password="pw")
        early = User.objects.create_user("aaa", password="pw")
        for user, position in ((late, 1), (early, 2)):
            Item.objects.create(
                owner=user,
                title=user.username,
                category=self.category,
                batch=self.batch,
                actual_amount="1.00",
                position=position,
                status=Item.STATUS_APPROVED,
            )
        self.client.force_login(self.staff)
        sheet = load_workbook(
            BytesIO(self.client.get("/export/excel/", {"batch": self.batch.pk}).content)
        ).active
        self.assertEqual(
            [
                (sheet.cell(row=2, column=1).value, sheet.cell(row=2, column=2).value),
                (sheet.cell(row=3, column=1).value, sheet.cell(row=3, column=2).value),
            ],
            [(1, "aaa"), (2, "bbb")],
        )

    def test_excel_orders_same_name_payers_by_id(self):
        """同名付款人按 id 升序兜底，不受 position 影响。"""
        first = User.objects.create_user("same1", password="pw", first_name="Same")
        second = User.objects.create_user("same2", password="pw", first_name="Same")
        for user, position in ((second, 1), (first, 2)):
            Item.objects.create(
                owner=user,
                title=user.username,
                category=self.category,
                batch=self.batch,
                actual_amount="1.00",
                position=position,
                status=Item.STATUS_APPROVED,
            )
        self.client.force_login(self.staff)
        sheet = load_workbook(
            BytesIO(self.client.get("/export/excel/", {"batch": self.batch.pk}).content)
        ).active
        self.assertEqual(
            [sheet.cell(row=row, column=2).value for row in (2, 3)],
            ["same1", "same2"],
        )

    def test_export_without_batches_yields_empty_files(self):
        Batch.objects.all().delete()
        self.client.force_login(self.staff)
        response = self.client.get("/export/excel/")
        self.assertEqual(response.status_code, 200)
        sheet = load_workbook(BytesIO(response.content)).active
        self.assertEqual(sheet.max_row, 1)  # 仅表头
        response = self.client.get("/export/zip/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(zipfile.ZipFile(BytesIO(_response_bytes(response))).namelist()), 0)


class ExportZipCacheTests(SubmissionTestCase):
    """导出 zip 缓存命中、失效、缺失警告与并发单飞（#176）。"""

    @staticmethod
    def _pdf_bytes():
        buf = BytesIO()
        c = pdf_canvas.Canvas(buf)
        c.showPage()
        c.save()
        return buf.getvalue()

    def _approved_with_png(self, title="缓存条目", category=None):
        item = Item.objects.create(
            owner=self.student,
            uploaded_by=self.student,
            payer_name="张三",
            batch=self.batch,
            category=category or self.category,
            title=title,
            actual_amount=Decimal("10.00"),
            position=Item.next_position(),
            status=Item.STATUS_APPROVED,
        )
        attachment = Attachment(item=item, kind=Attachment.KIND_PAYMENT)
        attachment.file.save(f"{title}.png", ContentFile(PNG_1X1), save=True)
        return item, attachment

    def _export(self):
        self.client.force_login(self.staff)
        return self.client.get("/export/zip/", {"batch": self.batch.pk})

    def _cache_root(self):
        return Path(settings.MEDIA_ROOT) / "exports"

    def test_second_export_hits_cache(self):
        self._approved_with_png()
        self._export()
        with mock.patch.object(
            exporting, "build_zip_to_cache", wraps=exporting.build_zip_to_cache
        ) as spy:
            response = self._export()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(spy.call_count, 0)  # 第二次命中缓存，不再构建

    def test_cache_key_changes_when_item_content_changes(self):
        item, _attachment = self._approved_with_png()
        groups = views._approved_by_category(self.batch)
        before = exporting.export_cache_key(self.batch, groups)
        item.title = "改过标题"
        item.save()  # auto_now 只在全字段保存时刷新 updated_at
        groups = views._approved_by_category(self.batch)
        self.assertNotEqual(before, exporting.export_cache_key(self.batch, groups))

    def test_cache_key_changes_on_reorder_and_category_rename(self):
        item, _attachment = self._approved_with_png()
        groups = views._approved_by_category(self.batch)
        before = exporting.export_cache_key(self.batch, groups)
        # 与视图调序相同的保存方式：调序只写 position，键里的位置序列失效
        item.position = item.position + 1
        item.save(update_fields=["position"])
        groups = views._approved_by_category(self.batch)
        self.assertNotEqual(before, exporting.export_cache_key(self.batch, groups))
        # 类别名进 zip 内文件名，改名后旧缓存不能命中
        self.category.name = "信息服务费改"
        self.category.save()
        groups = views._approved_by_category(self.batch)
        self.assertNotEqual(before, exporting.export_cache_key(self.batch, groups))

    def test_missing_warning_on_build_and_cache_hit(self):
        _item, attachment = self._approved_with_png()
        default_storage.delete(attachment.file.name)  # 物理文件缺失
        first = self._export()
        first_notes = [str(m) for m in get_messages(first.wsgi_request)]
        self.assertTrue(any("附件文件缺失未导出" in note for note in first_notes))
        second = self._export()
        second_notes = [str(m) for m in get_messages(second.wsgi_request)]
        self.assertTrue(any("附件文件缺失未导出" in note for note in second_notes))

    def test_export_busy_returns_429_until_lock_released(self):
        self._approved_with_png()
        root = self._cache_root()
        root.mkdir(parents=True, exist_ok=True)
        fd = os.open(root / f"batch{self.batch.pk}.lock", os.O_RDWR | os.O_CREAT)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertEqual(self._export().status_code, 429)
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)
        self.assertEqual(self._export().status_code, 200)

    def test_prune_removes_oldest_cache_and_spares_media(self):
        _item, attachment = self._approved_with_png()
        root = self._cache_root()
        root.mkdir(parents=True, exist_ok=True)
        (root / "old.zip").write_bytes(b"0" * 500)
        (root / "batch999.lock").write_text("")
        with override_settings(EXPORT_CACHE_MAX_BYTES=100):
            self.assertEqual(self._export().status_code, 200)
        self.assertFalse((root / "old.zip").exists())
        self.assertTrue((root / "batch999.lock").exists())
        self.assertTrue(attachment.file.storage.exists(attachment.file.name))

    def test_stream_build_reads_same_data_as_legacy(self):
        """续读回归：重复消费同一 groups，两条路径必须拿到同样的附件字节。"""
        self._approved_with_png("条目甲")
        cat2 = Category.objects.create(name="交通费", order=1)
        self._approved_with_png("条目乙", category=cat2)
        groups = views._approved_by_category(self.batch)

        # 桩的输出依赖输入字节：续读拿到空数据时输出随之改变，内容比对
        # 才抓得住；真实的盖章内容一致性由 ExportStampingTests 覆盖
        def input_dependent_stamp(data, _name, _seq, _lines, _payer):
            return b"STAMPED|" + data

        with mock.patch.object(stamping, "stamped_pdf", side_effect=input_dependent_stamp) as stamp:
            legacy = exporting.build_zip(groups)
            _missing, path = exporting.build_zip_to_cache("names-test", groups)
        self.assertEqual(stamp.call_count, 4)  # 两条路径 × 两个附件
        with zipfile.ZipFile(BytesIO(legacy.data)) as legacy_zip:
            legacy_data = {info.filename: legacy_zip.read(info) for info in legacy_zip.infolist()}
        with zipfile.ZipFile(path) as stream_zip:
            stream_data = {info.filename: stream_zip.read(info) for info in stream_zip.infolist()}
        self.assertEqual(legacy_data, stream_data)
        self.assertTrue(all(data != b"STAMPED|" for data in stream_data.values()))

    def test_compression_by_attachment_type(self):
        item, _attachment = self._approved_with_png()
        pdf_attachment = Attachment(item=item, kind=Attachment.KIND_INVOICE)
        pdf_attachment.file.save("发票.pdf", ContentFile(self._pdf_bytes()), save=True)
        groups = views._approved_by_category(self.batch)
        _missing, path = exporting.build_zip_to_cache("compress-test", groups)
        with zipfile.ZipFile(path) as zf:
            compress_types = {info.compress_type for info in zf.infolist()}
        self.assertEqual(exporting._zip_compress("png"), (zipfile.ZIP_STORED, None))
        self.assertEqual(exporting._zip_compress("pdf"), (zipfile.ZIP_DEFLATED, 1))
        # 盖章后的附件都是 PDF，走低压缩 DEFLATED；降级原文件才可能 STORED
        self.assertEqual(compress_types, {zipfile.ZIP_DEFLATED})


class InvoiceLedgerExportTests(SubmissionTestCase):
    """发票号码台账：两列一票一行，单据编号与导出 Excel 序号一致。"""

    def setUp(self):
        super().setUp()
        Batch.objects.filter(pk=self.batch.pk).update(
            submitted_at=timezone.now(), submitted_by=self.staff
        )
        self.item_a = Item.objects.create(
            owner=self.student,
            payer_name="张三",
            batch=self.batch,
            category=self.category,
            title="会议费",
            actual_amount=Decimal("20"),
            position=1,
            status=Item.STATUS_APPROVED,
        )
        Attachment.objects.create(
            item=self.item_a, kind=Attachment.KIND_INVOICE, invoice_no="10000001"
        )
        Attachment.objects.create(
            item=self.item_a, kind=Attachment.KIND_INVOICE, invoice_no="10000002"
        )
        Attachment.objects.create(
            item=self.item_a, kind=Attachment.KIND_PAYMENT, order_no=ALIPAY_ORDER_NO
        )
        self.item_b = Item.objects.create(
            owner=self.student_b,
            payer_name="李四",
            batch=self.batch,
            category=self.category,
            title="差旅",
            actual_amount=Decimal("10"),
            position=2,
            status=Item.STATUS_APPROVED,
        )
        Attachment.objects.create(
            item=self.item_b, kind=Attachment.KIND_INVOICE, invoice_no="20000001"
        )

    def _ledger(self):
        return self.client.get("/export/invoice-ledger/", {"batch": self.batch.pk})

    def _ledger_rows(self, response):
        sheet = load_workbook(BytesIO(response.content)).active
        return [
            (sheet.cell(row=row, column=1).value, sheet.cell(row=row, column=2).value)
            for row in range(2, sheet.max_row + 1)
        ]

    def test_ledger_lists_one_row_per_invoice(self):
        self.client.force_login(self.staff)
        response = self._ledger()
        self.assertEqual(response.status_code, 200)
        sheet = load_workbook(BytesIO(response.content)).active
        self.assertEqual(sheet.max_column, 2)
        self.assertEqual(
            (sheet.cell(row=1, column=1).value, sheet.cell(row=1, column=2).value),
            ("单据编号", "发票号码"),
        )
        self.assertEqual(
            self._ledger_rows(response),
            [(1, "10000001"), (1, "10000002"), (2, "20000001")],
        )

    def test_ledger_seq_matches_excel_export(self):
        self.client.force_login(self.staff)
        excel = load_workbook(
            BytesIO(self.client.get("/export/excel/", {"batch": self.batch.pk}).content)
        ).active
        seq_by_title = {
            excel.cell(row=row, column=2).value: excel.cell(row=row, column=1).value
            for row in range(2, excel.max_row + 1)
            if isinstance(excel.cell(row=row, column=1).value, int)
        }
        rows = self._ledger_rows(self._ledger())
        self.assertEqual(
            [seq for seq, _ in rows],
            [seq_by_title["会议费"], seq_by_title["会议费"], seq_by_title["差旅"]],
        )

    def test_ledger_excludes_returned_and_dropped_items(self):
        Item.objects.filter(pk=self.item_b.pk).update(settlement_status=Item.SETTLEMENT_RETURNED)
        self.client.force_login(self.staff)
        self.assertEqual(self._ledger_rows(self._ledger()), [(1, "10000001"), (1, "10000002")])
        Item.objects.filter(pk=self.item_b.pk).update(settlement_status=Item.SETTLEMENT_DROPPED)
        self.assertEqual(self._ledger_rows(self._ledger()), [(1, "10000001"), (1, "10000002")])

    def test_ledger_leaves_missing_number_blank(self):
        Batch.objects.filter(pk=self.batch.pk).update(submitted_at=None)
        invoice = Attachment.objects.filter(item=self.item_a, invoice_no="10000002")
        invoice.update(invoice_no="")
        self.client.force_login(self.staff)
        self.assertEqual(self._ledger_rows(self._ledger())[1], (1, None))

    def test_ledger_includes_only_exported_items_and_keeps_sequence(self):
        pending = Item.objects.create(
            owner=self.student,
            payer_name="钱七",
            batch=self.batch,
            category=self.category,
            title="待审条目",
            actual_amount=Decimal("5"),
            position=3,
        )
        Attachment.objects.create(item=pending, kind=Attachment.KIND_INVOICE, invoice_no="40000001")
        Item.objects.create(
            owner=self.student,
            payer_name="王五",
            batch=self.batch,
            category=self.category,
            title="无发票条目",
            actual_amount=Decimal("5"),
            position=4,
            status=Item.STATUS_APPROVED,
        )
        last = Item.objects.create(
            owner=self.student,
            payer_name="赵六",
            batch=self.batch,
            category=self.category,
            title="末条",
            actual_amount=Decimal("5"),
            position=5,
            status=Item.STATUS_APPROVED,
        )
        Attachment.objects.create(item=last, kind=Attachment.KIND_INVOICE, invoice_no="50000001")
        self.client.force_login(self.staff)
        excel = load_workbook(
            BytesIO(self.client.get("/export/excel/", {"batch": self.batch.pk}).content)
        ).active
        seq_by_title = {
            excel.cell(row=row, column=2).value: excel.cell(row=row, column=1).value
            for row in range(2, excel.max_row + 1)
            if isinstance(excel.cell(row=row, column=1).value, int)
        }
        self.assertEqual(seq_by_title["末条"], 4)
        self.assertEqual(
            self._ledger_rows(self._ledger()),
            [(1, "10000001"), (1, "10000002"), (2, "20000001"), (4, "50000001")],
        )

    def test_ledger_denies_non_creator(self):
        self.client.force_login(self.student)
        self.assertEqual(self._ledger().status_code, 403)
        self.client.force_login(self.student_b)
        self.assertEqual(self._ledger().status_code, 403)
        self.client.force_login(self.staff)
        self.assertEqual(self._ledger().status_code, 200)

    def test_ledger_filename_follows_batch_and_stamp(self):
        self.client.force_login(self.staff)
        response = self._ledger()
        self.assertRegex(
            _content_disposition(response),
            r"^2025 报销批次_\d{8}-\d{4}_发票号码台账\.xlsx$",
        )


class CreatorExportTests(SubmissionTestCase):
    """自助组批次创建人导出自己创建的批次（ADR-0046）。"""

    def setUp(self):
        super().setUp()
        self.self_group = Group.objects.create(name="丙组")
        self.group_settings = GroupSettings.objects.create(group=self.self_group, self_service=True)
        self.member = User.objects.create_user("member", password="pw", first_name="成员甲")
        self.member_b = User.objects.create_user("memberb", password="pw", first_name="成员乙")
        self.self_group.user_set.add(self.member, self.member_b)
        self.own_batch = Batch.objects.create(
            name="成员甲批次", group=self.self_group, created_by=self.member
        )
        self.other_batch = Batch.objects.create(
            name="成员乙批次", group=self.self_group, created_by=self.member_b
        )

    def _approved_item(self, user, title, invoice_no):
        item = self._create_item(user, title=title)
        Attachment.objects.filter(item=item, kind=Attachment.KIND_INVOICE).update(
            invoice_no=invoice_no
        )
        Item.objects.filter(pk=item.pk).update(status=Item.STATUS_APPROVED)
        return item

    def _submit(self, batch, user):
        Batch.objects.filter(pk=batch.pk).update(submitted_at=timezone.now(), submitted_by=user)

    def test_creator_exports_own_submitted_batch(self):
        self._approved_item(self.member, "自己的条目", "90000001")
        self._submit(self.own_batch, self.member)
        self.client.force_login(self.member)
        html = self.client.get("/", {"batch": self.own_batch.pk}).content.decode()
        for label in ("导出 Excel", "导出发票号码台账", "导出 zip"):
            self.assertIn(label, html)
        for path in ("/export/excel/", "/export/invoice-ledger/", "/export/zip/"):
            with self.subTest(path=path):
                response = self.client.get(path, {"batch": self.own_batch.pk})
                self.assertEqual(response.status_code, 200)
        sheet = load_workbook(
            BytesIO(self.client.get("/export/excel/", {"batch": self.own_batch.pk}).content)
        ).active
        titles = [sheet.cell(row=row, column=2).value for row in range(2, sheet.max_row + 1)]
        self.assertIn("自己的条目", titles)
        ledger = load_workbook(
            BytesIO(
                self.client.get("/export/invoice-ledger/", {"batch": self.own_batch.pk}).content
            )
        ).active
        self.assertEqual(
            [(ledger.cell(row=2, column=1).value, ledger.cell(row=2, column=2).value)],
            [(1, "90000001")],
        )
        names = zipfile.ZipFile(
            BytesIO(_response_bytes(self.client.get("/export/zip/", {"batch": self.own_batch.pk})))
        ).namelist()
        self.assertTrue(any("_发票_1." in name for name in names))
        self.assertTrue(any("_支付记录_1." in name for name in names))

    def test_non_creator_member_cannot_export(self):
        self._approved_item(self.member, "自己的条目", "90000001")
        self._submit(self.own_batch, self.member)
        self.client.force_login(self.member_b)
        html = self.client.get("/", {"batch": self.own_batch.pk}).content.decode()
        for path in ("/export/excel/", "/export/invoice-ledger/", "/export/zip/"):
            self.assertNotIn(path, html)
        for path in ("/export/excel/", "/export/invoice-ledger/", "/export/zip/"):
            with self.subTest(path=path):
                response = self.client.get(path, {"batch": self.own_batch.pk})
                self.assertEqual(response.status_code, 403)

    def test_private_group_creator_exports_only_own_batch(self):
        self.group_settings.members_see_own_batches = True
        self.group_settings.save(update_fields=["members_see_own_batches"])
        self._approved_item(self.member, "自己的条目", "90000001")
        self._approved_item(self.member_b, "别人的条目", "90000002")
        self._submit(self.own_batch, self.member)
        self._submit(self.other_batch, self.member_b)
        self.client.force_login(self.member)
        response = self.client.get("/export/excel/", {"batch": self.own_batch.pk})
        self.assertEqual(response.status_code, 200)
        sheet = load_workbook(BytesIO(response.content)).active
        titles = [sheet.cell(row=row, column=2).value for row in range(2, sheet.max_row + 1)]
        self.assertIn("自己的条目", titles)
        self.assertNotIn("别人的条目", titles)
        for path in ("/export/excel/", "/export/invoice-ledger/", "/export/zip/"):
            with self.subTest(path=path):
                response = self.client.get(path, {"batch": self.other_batch.pk})
                self.assertEqual(response.status_code, 403)

    def test_creator_loses_export_when_self_service_disabled(self):
        self._approved_item(self.member, "自己的条目", "90000001")
        self._submit(self.own_batch, self.member)
        self.group_settings.self_service = False
        self.group_settings.save(update_fields=["self_service"])
        self.client.force_login(self.member)
        html = self.client.get("/", {"batch": self.own_batch.pk}).content.decode()
        for path in ("/export/excel/", "/export/invoice-ledger/", "/export/zip/"):
            self.assertNotIn(path, html)
        for path in ("/export/excel/", "/export/invoice-ledger/", "/export/zip/"):
            with self.subTest(path=path):
                response = self.client.get(path, {"batch": self.own_batch.pk})
                self.assertEqual(response.status_code, 403)

    def test_default_batch_uses_own_exportable_batch(self):
        self._approved_item(self.member, "自己的条目", "90000001")
        self._approved_item(self.member_b, "别人的条目", "90000002")
        self._submit(self.own_batch, self.member)
        self._submit(self.other_batch, self.member_b)
        self.client.force_login(self.member)
        sheet = load_workbook(BytesIO(self.client.get("/export/excel/").content)).active
        titles = [sheet.cell(row=row, column=2).value for row in range(2, sheet.max_row + 1)]
        self.assertIn("自己的条目", titles)
        self.assertNotIn("别人的条目", titles)

    def test_default_without_exportable_batch_is_empty(self):
        self._approved_item(self.member_b, "别人的条目", "90000002")
        self._submit(self.other_batch, self.member_b)
        self.own_batch.delete()
        self.client.force_login(self.member)
        response = self.client.get("/export/excel/")
        self.assertEqual(response.status_code, 200)
        sheet = load_workbook(BytesIO(response.content)).active
        self.assertEqual(sheet.max_row, 1)
        names = zipfile.ZipFile(
            BytesIO(_response_bytes(self.client.get("/export/zip/")))
        ).namelist()
        self.assertEqual(names, [])

    def test_anonymous_export_redirects_to_login(self):
        for path in ("/export/excel/", "/export/invoice-ledger/", "/export/zip/"):
            with self.subTest(path=path):
                response = self.client.get(path, {"batch": self.own_batch.pk})
                self.assertEqual(response.status_code, 302)
                self.assertTrue(response["Location"].startswith(settings.LOGIN_URL))


class SubmittedBatchLockTests(SubmissionTestCase):
    """上报批次冻结条目内容：条目/附件/调序/删除写操作对 owner 与 staff 一致拒绝，界面不渲染编辑控件。"""

    def setUp(self):
        super().setUp()
        self.reported = Batch.objects.create(
            name="2025 已上报批", group=self.group, submitted_at=timezone.now()
        )
        self.a_item = Item.objects.create(
            owner=self.student,
            batch=self.reported,
            category=self.category,
            title="已上报条目",
            actual_amount=Decimal("10"),
            position=Item.next_position(),
            status=Item.STATUS_APPROVED,
        )

    def test_field_update_rejected_for_owner_and_staff(self):
        for user in (self.student, self.staff):
            with self.subTest(user=user.username):
                self.client.force_login(user)
                response = self.client.post(
                    f"/items/{self.a_item.pk}/field/",
                    data=json.dumps({"field": "title", "value": "改上报"}),
                    content_type="application/json",
                )
                self.assertEqual(response.status_code, 403)
        self.a_item.refresh_from_db()
        self.assertEqual(self.a_item.title, "已上报条目")

    def test_update_delete_reorder_rejected_for_staff(self):
        self.client.force_login(self.staff)
        response = self.client.post(
            f"/items/{self.a_item.pk}/edit/",
            _item_data(category=self.category.pk, owner=self.staff.pk, status=Item.STATUS_PENDING),
        )
        self.assertEqual(response.status_code, 403)
        self.assertEqual(self.client.post(f"/items/{self.a_item.pk}/delete/").status_code, 403)
        response = self.client.post(
            "/items/reorder/",
            data=json.dumps({"order": [self.a_item.pk], "category": self.category.pk}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 403)
        self.assertTrue(Item.objects.filter(pk=self.a_item.pk).exists())

    def test_attachment_write_rejected_for_staff(self):
        att = Attachment.objects.create(
            item=self.a_item,
            kind=Attachment.KIND_INVOICE,
            file=SimpleUploadedFile("f.png", b"x", content_type="image/png"),
            amount=Decimal("10"),
        )
        self.client.force_login(self.staff)
        self.assertEqual(
            self.client.post(f"/items/attachments/{att.pk}/edit/", {"amount": "11"}).status_code,
            403,
        )
        self.assertEqual(self.client.post(f"/items/attachments/{att.pk}/delete/").status_code, 403)
        self.assertTrue(Attachment.objects.filter(pk=att.pk).exists())

    def test_board_and_panel_render_readonly_for_staff(self):
        self.client.force_login(self.staff)
        response = self.client.get("/", {"batch": self.reported.pk})
        self.assertContains(response, "已上报")
        self.assertNotContains(response, '<td class="drag-handle"')
        self.assertNotContains(response, 'class="danger small row-del"')
        self.assertNotContains(response, 'id="new-item-btn"')
        panel = self.client.get(f"/items/{self.a_item.pk}/panel/")
        self.assertIsNone(panel.context.get("form"))
        self.assertContains(panel, "已上报")

    def test_create_rejected_when_all_batches_submitted(self):
        Batch.objects.all().update(submitted_at=timezone.now())
        self.client.force_login(self.student)
        response = self.client.post(
            "/items/new/", _item_data(category=self.category.pk), follow=True
        )
        self.assertRedirects(response, "/")
        self.assertContains(response, "未上报")
        self.assertEqual(Item.objects.count(), 1)  # 仅剩 setUp 的上报条目，未新建

    def test_admin_bulk_action_skips_submitted_batch(self):
        root = User.objects.create_superuser("root", "root@example.com", "pw")
        self.client.force_login(root)
        response = self.client.post(
            "/admin/core/item/",
            {
                "action": "reject_items",
                "_selected_action": [self.a_item.pk],
                "index": "0",
            },
        )
        self.assertEqual(response.status_code, 302)
        self.a_item.refresh_from_db()
        self.assertEqual(self.a_item.status, Item.STATUS_APPROVED)

    def test_admin_cannot_add_item_to_submitted_batch(self):
        root = User.objects.create_superuser("root", "root@example.com", "pw")
        self.client.force_login(root)
        response = self.client.post(
            "/admin/core/item/add/",
            {
                "title": "后台新增",
                "category": self.category.pk,
                "batch": self.reported.pk,
                "actual_amount": "1.00",
                "invoice_amount": "",
                "status": Item.STATUS_PENDING,
                "payer_name": "张三",
                "position": "1",
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "已上报批次不可在后台新增条目")
        self.assertEqual(Item.objects.count(), 1)

    def test_admin_cannot_delete_submitted_item(self):
        root = User.objects.create_superuser("root", "root@example.com", "pw")
        self.client.force_login(root)
        self.client.post(
            "/admin/core/item/",
            {
                "action": "delete_selected",
                "_selected_action": [self.a_item.pk],
                "index": "0",
                "post": "yes",
            },
        )
        self.assertTrue(Item.objects.filter(pk=self.a_item.pk).exists())


@override_settings(DEEPSEEK_API_KEY="")
class BoardBatchStateTests(SubmissionTestCase):
    """看板批次状态筛选：默认组合隐藏已归档、旧值兼容、链接兼容与空状态入口。"""

    def setUp(self):
        super().setUp()
        self.submitted = Batch.objects.create(
            name="已上报批次", group=self.group, submitted_at=timezone.now()
        )
        self.archived = Batch.objects.create(name="已归档批次", group=self.group)
        Batch.objects.filter(pk=self.archived.pk).update(
            submitted_at=timezone.now(), archived_at=timezone.now()
        )
        self.client.force_login(self.staff)

    def test_board_default_hides_archived_and_marks_default_selected(self):
        response = self.client.get("/")
        self.assertEqual(list(response.context["batches"]), [self.batch, self.submitted])
        self.assertEqual(response.context["current_batch"], self.batch)
        self.assertEqual(response.context["batch_state"], "unarchived")
        self.assertContains(response, '<option value="unarchived" selected>')
        self.assertContains(response, '<option value="all">全部</option>')
        self.assertNotContains(response, '<option value="all" selected')
        self.assertNotContains(response, "已归档批次")

    def test_board_batch_state_tokens_resolve_to_state_sets(self):
        cases = [
            ("draft", [self.batch], self.batch),
            ("submitted", [self.submitted], self.submitted),
            ("archived", [self.archived], self.archived),
            ("unarchived", [self.batch, self.submitted], self.batch),
            ("all", [self.batch, self.submitted, self.archived], self.batch),
        ]
        for token, expected_batches, expected_current in cases:
            with self.subTest(token=token):
                response = self.client.get("/", {"batch_state": token})
                self.assertEqual(response.context["batch_state"], token)
                self.assertEqual(list(response.context["batches"]), expected_batches)
                self.assertEqual(response.context["current_batch"], expected_current)

    def test_board_unknown_batch_state_falls_back_to_default(self):
        response = self.client.get("/", {"batch_state": "bogus"})
        self.assertEqual(response.context["batch_state"], "unarchived")
        self.assertEqual(list(response.context["batches"]), [self.batch, self.submitted])
        self.assertContains(response, '<option value="unarchived" selected>')

    def test_board_batch_link_opens_archived_beyond_default(self):
        response = self.client.get("/", {"batch": self.archived.pk})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["current_batch"], self.archived)
        self.assertIn(self.archived, response.context["batches"])
        self.assertContains(response, f'<option value="{self.archived.pk}" selected')

    def test_board_batch_link_confined_to_visible_batches(self):
        other_group = Group.objects.create(name="乙组")
        other_batch = Batch.objects.create(name="乙组批次", group=other_group)
        other_user = User.objects.create_user("wangwu24", password="pw")
        other_group.user_set.add(other_user)
        self.client.force_login(other_user)
        response = self.client.get("/", {"batch": self.archived.pk})
        self.assertEqual(response.context["current_batch"], other_batch)
        self.assertNotIn(self.archived, response.context["batches"])

    def test_board_explicit_batch_state_wins_over_batch_link(self):
        response = self.client.get("/", {"batch_state": "draft", "batch": self.archived.pk})
        self.assertEqual(response.context["current_batch"], self.batch)
        self.assertNotIn(self.archived, response.context["batches"])

        response = self.client.get("/", {"batch_state": "archived", "batch": self.batch.pk})
        self.assertEqual(response.context["current_batch"], self.archived)
        self.assertEqual(list(response.context["batches"]), [self.archived])

    def test_board_filtered_out_state_shows_entries_only_when_archived_hidden(self):
        self.submitted.delete()
        response = self.client.get("/", {"batch_state": "submitted", "q": "打印"})
        self.assertContains(response, "当前筛选下没有批次")
        self.assertContains(response, "只看已归档")
        self.assertContains(response, "查看全部")
        self.assertContains(response, "batch_state=archived")
        self.assertContains(response, "batch_state=all")
        self.assertContains(response, "q=%E6%89%93%E5%8D%B0")
        # 被筛选隐藏时建批入口仍保留，与既有空状态一致
        self.assertContains(response, 'id="new-batch-name"')

        self.archived.delete()
        response = self.client.get("/", {"batch_state": "submitted"})
        self.assertContains(response, "当前筛选下没有批次")
        self.assertNotContains(response, "只看已归档")
        self.assertContains(response, "查看全部")

    def test_board_empty_states_without_batches_unchanged(self):
        Batch.objects.all().delete()
        response = self.client.get("/")
        self.assertContains(response, "还没有报销批次")

        outsider = User.objects.create_user("wangwu24", password="pw")
        self.client.force_login(outsider)
        response = self.client.get("/")
        self.assertContains(response, "尚未分配组")


@override_settings(DEEPSEEK_API_KEY="")
class BatchSelectionTests(SubmissionTestCase):
    """提交批次选择：显式批次、缺省未上报、看板排序与批量页选项。"""

    def setUp(self):
        super().setUp()
        # 最新批次已上报，旧批次仍开放：缺省应落在旧批次
        self.reported = Batch.objects.create(
            name="已上报批次", group=self.group, submitted_at=timezone.now()
        )

    def test_board_defaults_to_latest_unreported_and_lists_it_first(self):
        newer = Batch.objects.create(name="新未上报批次", group=self.group)
        self.client.force_login(self.student)
        response = self.client.get("/")
        self.assertEqual(response.context["current_batch"], newer)
        group_batches = next(
            items for group, items, _ in response.context["batch_groups"] if group == self.group
        )
        self.assertEqual(group_batches, [newer, self.batch, self.reported])
        self.assertContains(
            response,
            f'id="new-item-btn" data-group="{self.group.pk}" data-batch="{newer.pk}"',
        )

    def test_item_create_follows_requested_batch_and_shows_target(self):
        Batch.objects.create(name="新未上报批次", group=self.group)
        self.client.force_login(self.student)
        response = self.client.get(
            "/items/new/",
            {"group": self.group.pk, "batch": self.batch.pk},
            headers={"x-requested-with": "fetch"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, f'name="batch" value="{self.batch.pk}"')
        self.assertContains(response, self.batch.name)

        response = self.client.post(
            "/items/new/",
            _item_data(category=self.category.pk, batch=self.batch.pk),
        )
        self.assertRedirects(response, "/")
        self.assertEqual(Item.objects.latest("id").batch, self.batch)

    def test_item_create_without_batch_uses_latest_unreported(self):
        self.client.force_login(self.student)
        response = self.client.post("/items/new/", _item_data(category=self.category.pk))
        self.assertRedirects(response, "/")
        self.assertEqual(Item.objects.latest("id").batch, self.batch)

    def test_item_create_default_picks_newest_unreported_batch(self):
        newer = Batch.objects.create(name="新未上报批次", group=self.group)
        Batch.objects.create(name="更新已上报批次", group=self.group, submitted_at=timezone.now())
        self.client.force_login(self.student)
        response = self.client.post("/items/new/", _item_data(category=self.category.pk))
        self.assertRedirects(response, "/")
        self.assertEqual(Item.objects.latest("id").batch, newer)

    def test_item_create_rejects_submitted_batch(self):
        self.client.force_login(self.student)
        response = self.client.post(
            "/items/new/",
            _item_data(category=self.category.pk, batch=self.reported.pk),
            follow=True,
        )
        self.assertRedirects(response, "/")
        self.assertContains(response, "已上报")
        self.assertFalse(Item.objects.exists())

    def test_item_create_rejects_other_group_batch(self):
        other_group = Group.objects.create(name="丙组")
        other_batch = Batch.objects.create(name="丙组批次", group=other_group)
        self.client.force_login(self.student)
        response = self.client.post(
            "/items/new/",
            _item_data(category=self.category.pk, batch=other_batch.pk),
        )
        self.assertEqual(response.status_code, 403)
        self.assertFalse(Item.objects.exists())

    def test_all_batches_submitted_blocks_submission(self):
        Batch.objects.all().update(submitted_at=timezone.now())
        self.client.force_login(self.student)
        response = self.client.get("/")
        self.assertEqual(response.context["current_batch"], self.reported)
        self.assertNotContains(response, 'id="new-item-btn"')

        response = self.client.get("/items/new/", headers={"x-requested-with": "fetch"})
        self.assertEqual(response.status_code, 400)
        self.assertIn("未上报", response.json()["error"])
        self.assertIn("联系管理员", response.json()["error"])

    def test_batch_page_warns_student_to_contact_admin(self):
        Batch.objects.all().update(submitted_at=timezone.now())
        self.client.force_login(self.student)
        response = self.client.get("/items/batch/")
        self.assertContains(response, "没有可提交的未上报批次")
        self.assertContains(response, "联系管理员")

    def test_batch_page_lists_selectable_batches_and_defaults_latest_unreported(self):
        newer = Batch.objects.create(name="新未上报批次", group=self.group)
        self.client.force_login(self.student)
        response = self.client.get("/items/batch/")
        self.assertEqual(response.context["target_batch"], newer)
        self.assertEqual(
            [b["id"] for b in response.context["group_info"]["batches"]], [newer.pk, self.batch.pk]
        )
        self.assertContains(response, 'id="batch-target"')
        self.assertContains(response, self.batch.name)
        self.assertContains(response, '<option value="item">实物图</option>')
        self.assertNotContains(response, self.reported.name)
        self.assertContains(response, f"batch={newer.pk}")

    def test_batch_page_defaults_to_remembered_target(self):
        """上次提交的组与批次优先于第一个有未上报批次的组（issue #130）。"""
        other = Group.objects.create(name="乙组")
        other_batch = Batch.objects.create(name="乙组批次", group=other)
        self.student.groups.add(other)
        session_id, file_ids = self._stage([_png_upload("invoice.png"), _png_upload("payment.png")])
        self.client.force_login(self.student)
        response = self.client.post(
            "/items/batch/submit/",
            json.dumps(
                {
                    "session_id": session_id,
                    "group": other.pk,
                    "batch": other_batch.pk,
                    "groups": [
                        {
                            "title": "打印费",
                            "category": self.category.pk,
                            "payer_name": "张三",
                            "actual_amount": "5.00",
                            "invoice_amount": "5.00",
                            "files": [
                                {"file_id": file_ids[0], "kind": "invoice", "amount": "5.00"},
                                {"file_id": file_ids[1], "kind": "payment", "amount": "5.00"},
                            ],
                        }
                    ],
                }
            ),
            content_type="application/json",
        )
        self.assertRedirects(response, "/")
        page = self.client.get("/items/batch/")
        self.assertEqual(page.context["selected_group"], other)
        self.assertEqual(page.context["target_batch"], other_batch)
        self.assertContains(
            page, f'value="{other_batch.pk}" data-name="{other_batch.name}" selected'
        )

    def test_batch_page_multiple_groups_without_history_leaves_batch_unselected(self):
        other = Group.objects.create(name="乙组")
        Batch.objects.create(name="乙组批次", group=other)
        self.student.groups.add(other)
        self.client.force_login(self.staff)
        page = self.client.get("/items/batch/")
        self.assertIsNone(page.context["target_batch"])
        self.assertIsNone(page.context["group_info"]["selected_batch"])
        self.assertContains(page, "请选择批次")
        # 有可选批次但没有选中时，空批次警告保持隐藏，建批入口也不强调
        self.assertContains(page, 'id="no-batch-warning" hidden')
        self.assertContains(page, 'class="new-batch" id="batch-create-box"')
        self.assertNotContains(page, 'class="new-batch no-batch"')

    def test_explicit_group_wins_over_remembered_target(self):
        other = Group.objects.create(name="乙组")
        other_batch = Batch.objects.create(name="乙组批次", group=other)
        self.student.groups.add(other)
        self.client.force_login(self.student)
        self.client.post(
            "/items/batch/target/",
            json.dumps({"group": other.pk, "batch": other_batch.pk}),
            content_type="application/json",
        )
        page = self.client.get("/items/batch/", {"group": self.group.pk})
        self.assertEqual(page.context["selected_group"], self.group)
        # 两个组都有可提交批次且没有本组记忆时不自动选批次
        self.assertIsNone(page.context["target_batch"])

    def test_remembered_target_falls_back_when_batch_submitted(self):
        other = Group.objects.create(name="乙组")
        other_batch = Batch.objects.create(name="乙组批次", group=other)
        self.student.groups.add(other)
        self.client.force_login(self.student)
        self.client.post(
            "/items/batch/target/",
            json.dumps({"group": other.pk, "batch": other_batch.pk}),
            content_type="application/json",
        )
        Batch.objects.filter(pk=other_batch.pk).update(submitted_at=timezone.now())
        page = self.client.get("/items/batch/")
        self.assertEqual(page.context["selected_group"], self.group)
        self.assertEqual(page.context["target_batch"], self.batch)

    def test_batch_page_auto_selects_lone_selectable_batch_across_groups(self):
        other = Group.objects.create(name="空组")
        self.student.groups.add(other)
        self.client.force_login(self.student)
        page = self.client.get("/items/batch/")
        self.assertEqual(page.context["selected_group"], self.group)
        self.assertEqual(page.context["target_batch"], self.batch)

    def test_board_batch_link_carries_current_group(self):
        self.client.force_login(self.student)
        page = self.client.get("/")
        self.assertContains(page, f'href="/items/batch/?group={self.group.pk}"')

    def test_board_filters_submitted_unsettled_batches(self):
        Item.objects.create(
            owner=self.student,
            batch=self.reported,
            category=self.category,
            title="已上报条目",
            actual_amount=Decimal("5"),
            position=Item.next_position(),
            status=Item.STATUS_APPROVED,
        )
        Item.objects.create(
            owner=self.student,
            batch=self.reported,
            category=self.category,
            title="第二条已通过条目",
            actual_amount=Decimal("6"),
            position=Item.next_position(),
            status=Item.STATUS_APPROVED,
            settlement_status=Item.SETTLEMENT_PAID,
        )
        self.client.force_login(self.student)
        response = self.client.get("/", {"batch_state": "submitted"})
        self.assertEqual(response.context["current_batch"], self.reported)
        self.assertEqual(list(response.context["batches"]), [self.reported])
        # 聚合必须清掉 Item 默认排序，否则每条 approved 条目各成一组、进度恒为 0/1 或 1/1
        self.assertEqual(response.context["current_batch"].approved_count, 2)
        self.assertEqual(response.context["current_batch"].settled_count, 1)
        self.assertContains(response, "已上报 · 结清 1/2")

        response = self.client.get("/", {"batch_state": "archived"})
        self.assertIsNone(response.context["current_batch"])
        self.assertContains(response, "当前筛选下没有批次")

    def test_batch_submit_uses_selected_batch(self):
        newer = Batch.objects.create(name="新未上报批次", group=self.group)
        session_id, file_ids = self._stage([_png_upload("invoice.png"), _png_upload("payment.png")])
        self.client.force_login(self.student)
        response = self.client.post(
            "/items/batch/submit/",
            json.dumps(
                {
                    "session_id": session_id,
                    "group": self.group.pk,
                    "batch": self.batch.pk,
                    "groups": [
                        {
                            "title": "打印费",
                            "category": self.category.pk,
                            "payer_name": "张三",
                            "actual_amount": "5.00",
                            "invoice_amount": "5.00",
                            "files": [
                                {"file_id": file_ids[0], "kind": "invoice", "amount": "5.00"},
                                {"file_id": file_ids[1], "kind": "payment", "amount": "5.00"},
                            ],
                        }
                    ],
                }
            ),
            content_type="application/json",
        )
        self.assertRedirects(response, "/")
        item = Item.objects.latest("id")
        self.assertEqual(item.batch, self.batch)
        self.assertNotEqual(item.batch, newer)

    def test_batch_submit_amount_warnings_match_group_check(self):
        session_id, file_ids = self._stage([_png_upload("invoice.png"), _png_upload("payment.png")])
        self.client.force_login(self.student)
        groups = [
            {
                "title": "物理书",
                "category": self.category.pk,
                "payer_name": "张三",
                "actual_amount": "13.90",
                "invoice_amount": "13.90",
                "files": [
                    {"file_id": file_ids[0], "kind": "invoice", "amount": "12.90"},
                    {"file_id": file_ids[1], "kind": "payment", "amount": "12.90"},
                ],
            }
        ]
        check = self.client.post(
            "/items/batch/check/", json.dumps({"groups": groups}), content_type="application/json"
        )
        self.assertEqual(check.json()["groups"][0]["state"], "mismatch")
        response = self.client.post(
            "/items/batch/submit/",
            json.dumps(
                {
                    "session_id": session_id,
                    "group": self.group.pk,
                    "batch": self.batch.pk,
                    "groups": groups,
                }
            ),
            content_type="application/json",
        )
        self.assertRedirects(response, "/")
        warnings = check_item(Item.objects.latest("id"))
        self.assertIn("发票附件金额合计与填写的发票金额不一致，请核对", warnings)
        self.assertIn("支付与退款附件合计与填写的实付款不一致，请核对", warnings)

    def test_batch_submit_rejects_submitted_and_other_group_batch(self):
        other_group = Group.objects.create(name="丙组")
        other_batch = Batch.objects.create(name="丙组批次", group=other_group)
        session_id, file_ids = self._stage([_png_upload("invoice.png"), _png_upload("payment.png")])
        self.client.force_login(self.student)
        payload = {
            "session_id": session_id,
            "group": self.group.pk,
            "groups": [
                {
                    "title": "打印费",
                    "category": self.category.pk,
                    "actual_amount": "5.00",
                    "invoice_amount": "5.00",
                    "files": [
                        {"file_id": file_ids[0], "kind": "invoice", "amount": "5.00"},
                        {"file_id": file_ids[1], "kind": "payment", "amount": "5.00"},
                    ],
                }
            ],
        }
        response = self.client.post(
            "/items/batch/submit/",
            json.dumps({**payload, "batch": self.reported.pk}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("已上报", response.json()["error"])
        self.assertFalse(Item.objects.exists())

        response = self.client.post(
            "/items/batch/submit/",
            json.dumps({**payload, "batch": other_batch.pk}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 403)
        self.assertIn("无权", response.json()["error"])
        self.assertFalse(Item.objects.exists())


class BatchAddTests(SubmissionTestCase):
    def test_staff_creates_batch(self):
        self.client.force_login(self.staff)
        response = self.client.post(
            "/batches/add/", {"name": "20261008 报销", "group": self.group.pk}
        )
        batch = Batch.objects.get(name="20261008 报销")
        self.assertRedirects(response, f"/?batch={batch.pk}")
        self.assertEqual(batch.created_by, self.staff)

    def test_student_forbidden(self):
        self.client.force_login(self.student)
        self.assertEqual(
            self.client.post("/batches/add/", {"name": "x", "group": self.group.pk}).status_code,
            403,
        )
        self.assertFalse(Batch.objects.filter(name="x").exists())

    def test_duplicate_name_rejected(self):
        self.client.force_login(self.staff)
        response = self.client.post(
            "/batches/add/", {"name": self.batch.name, "group": self.group.pk}, follow=True
        )
        self.assertContains(response, "已存在")
        self.assertEqual(Batch.objects.filter(name=self.batch.name).count(), 1)

    def test_group_required(self):
        self.client.force_login(self.staff)
        response = self.client.post("/batches/add/", {"name": "无组批次"}, follow=True)
        self.assertContains(response, "请选择组")
        self.assertFalse(Batch.objects.filter(name="无组批次").exists())

    def test_same_name_allowed_in_other_group(self):
        other_group = Group.objects.create(name="乙组")
        self.client.force_login(self.staff)
        response = self.client.post(
            "/batches/add/", {"name": self.batch.name, "group": other_group.pk}
        )
        batch = Batch.objects.get(group=other_group, name=self.batch.name)
        self.assertRedirects(response, f"/?batch={batch.pk}")


class BatchPageFlowTests(SubmissionTestCase):
    """批量提交页的目标组切换、页内建批、会话状态保存与恢复（issue #108）。"""

    def _stage_json(self, user, uploads):
        self.client.force_login(user)
        response = self.client.post("/items/batch/stage/", {"files": uploads})
        return response.json()

    def _post_json(self, url, payload):
        return self.client.post(url, data=json.dumps(payload), content_type="application/json")

    def test_batches_endpoint_lists_other_group_choices_for_staff(self):
        other = Group.objects.create(name="乙组")
        other_batch = Batch.objects.create(name="乙组批次", group=other)
        self.client.force_login(self.staff)
        response = self.client.get("/items/batch/batches/", {"group": other.pk})
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["group"]["id"], other.pk)
        self.assertEqual([b["id"] for b in data["batches"]], [other_batch.pk])
        self.assertTrue(data["can_create"])
        # 非自助组不显示批次创建人
        self.assertEqual(data["batches"][0]["label"], other_batch.name)

    def test_batches_endpoint_prefills_remembered_batch(self):
        other = Group.objects.create(name="乙组")
        other_batch = Batch.objects.create(name="乙组批次", group=other)
        self.client.force_login(self.staff)
        self._post_json("/items/batch/target/", {"group": other.pk, "batch": other_batch.pk})
        data = self.client.get("/items/batch/batches/", {"group": other.pk}).json()
        self.assertEqual(data["selected_batch"], other_batch.pk)

    def test_batches_endpoint_prefills_lone_selectable_batch(self):
        other = Group.objects.create(name="乙组")
        self.client.force_login(self.staff)
        data = self.client.get("/items/batch/batches/", {"group": self.group.pk}).json()
        self.assertEqual(data["selected_batch"], self.batch.pk)
        data = self.client.get("/items/batch/batches/", {"group": other.pk}).json()
        self.assertIsNone(data["selected_batch"])

    def test_batches_endpoint_rejects_foreign_group(self):
        other = Group.objects.create(name="乙组")
        self.client.force_login(self.student)
        response = self.client.get("/items/batch/batches/", {"group": other.pk})
        self.assertEqual(response.status_code, 403)

    def test_target_endpoint_remembers_group_and_batch(self):
        self.client.force_login(self.staff)
        response = self._post_json(
            "/items/batch/target/", {"group": self.group.pk, "batch": self.batch.pk}
        )
        self.assertEqual(response.status_code, 200)
        page = self.client.get("/items/batch/")
        self.assertEqual(page.context["target_batch"], self.batch)

    def test_target_endpoint_rejects_incomplete_or_foreign_target(self):
        other = Group.objects.create(name="乙组")
        other_batch = Batch.objects.create(name="乙组批次", group=other)
        self.client.force_login(self.student)
        response = self._post_json("/items/batch/target/", {"group": self.group.pk, "batch": ""})
        self.assertEqual(response.status_code, 400)
        response = self._post_json(
            "/items/batch/target/", {"group": other.pk, "batch": other_batch.pk}
        )
        self.assertEqual(response.status_code, 403)
        response = self._post_json(
            "/items/batch/target/", {"group": self.group.pk, "batch": other_batch.pk}
        )
        self.assertEqual(response.status_code, 400)

    def test_batch_page_renders_target_confirmation_gate(self):
        self.client.force_login(self.student)
        with mock.patch("core.vision.configured", return_value=True):
            page = self.client.get("/items/batch/")
        self.assertContains(page, 'id="submit-target-confirm"')
        self.assertContains(page, 'id="submit-target-name"')
        self.assertContains(page, 'id="target-mismatch"')

    def test_batches_endpoint_self_service_shows_creator_and_member_scope(self):
        self_group = Group.objects.create(name="乙组")
        GroupSettings.objects.create(group=self_group, self_service=True)
        member = User.objects.create_user("member", password="pw", first_name="成员甲")
        self_group.user_set.add(member)
        own = Batch.objects.create(name="自己批次", group=self_group, created_by=member)
        Batch.objects.create(name="他人批次", group=self_group, created_by=self.staff)
        self.client.force_login(member)
        data = self.client.get("/items/batch/batches/", {"group": self_group.pk}).json()
        self.assertTrue(data["show_creator"])
        self.assertTrue(data["can_create"])
        self.assertEqual([b["id"] for b in data["batches"]], [own.pk])
        self.assertIn("成员甲", data["batches"][0]["label"])

    def test_batches_endpoint_limited_group_points_to_settings(self):
        """限制组未开自助：成员选不到管理员批次，指引调整组设置而非建批次。"""
        limited = Group.objects.create(name="丙组")
        GroupSettings.objects.create(group=limited, members_see_own_batches=True)
        member = User.objects.create_user("limited", password="pw", first_name="受限")
        limited.user_set.add(member)
        self.client.force_login(member)
        data = self.client.get("/items/batch/batches/", {"group": limited.pk}).json()
        self.assertFalse(data["can_create"])
        self.assertEqual(data["batches"], [])
        self.assertIn("开启成员自助", data["empty_message"])

    def test_batch_add_fetch_creates_and_returns_json(self):
        self.client.force_login(self.staff)
        response = self.client.post(
            "/batches/add/",
            {"name": "20261117 报销", "group": self.group.pk},
            headers={"x-requested-with": "fetch"},
        )
        self.assertEqual(response.status_code, 200)
        batch = Batch.objects.get(name="20261117 报销")
        payload = response.json()["batch"]
        self.assertEqual(payload["id"], batch.pk)
        self.assertEqual(payload["name"], batch.name)

    def test_batch_add_fetch_reports_validation_errors_as_json(self):
        self.client.force_login(self.staff)
        response = self.client.post(
            "/batches/add/",
            {"name": self.batch.name, "group": self.group.pk},
            headers={"x-requested-with": "fetch"},
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("已存在", response.json()["error"])
        self.assertEqual(Batch.objects.filter(name=self.batch.name).count(), 1)

    def test_batch_add_fetch_keeps_permission_gate(self):
        self.client.force_login(self.student)
        response = self.client.post(
            "/batches/add/",
            {"name": "越权批次", "group": self.group.pk},
            headers={"x-requested-with": "fetch"},
        )
        self.assertEqual(response.status_code, 403)
        self.assertFalse(Batch.objects.filter(name="越权批次").exists())

    def test_batch_page_allows_upload_without_selectable_batch(self):
        Batch.objects.all().update(submitted_at=timezone.now())
        self.client.force_login(self.staff)
        with mock.patch("core.vision.configured", return_value=True):
            response = self.client.get("/items/batch/")
        self.assertContains(response, 'id="batch-upload"')
        self.assertContains(response, "新建批次")
        self.assertContains(response, "请先创建批次")
        # 提交弹窗与上传区同条件渲染，否则无批次时脚本初始化即中断
        self.assertContains(response, 'id="submit-modal"')
        with mock.patch("core.vision.configured", return_value=True):
            self.client.force_login(self.student)
            response = self.client.get("/items/batch/")
        self.assertContains(response, "联系管理员")
        self.assertNotContains(response, 'id="batch-create-form"')

    def test_batch_create_entry_emphasized_without_selectable_batch(self):
        self.client.force_login(self.staff)
        with mock.patch("core.vision.configured", return_value=True):
            content = self.client.get("/items/batch/").content.decode()
        self.assertIn('class="new-batch" id="batch-create-box"', content)
        Batch.objects.all().update(submitted_at=timezone.now())
        with mock.patch("core.vision.configured", return_value=True):
            content = self.client.get("/items/batch/").content.decode()
        self.assertIn('class="new-batch no-batch" id="batch-create-box"', content)

    def test_detect_rejects_unknown_kind(self):
        staged = self._stage_json(self.student, [_png_upload("发票 1.png")])
        response = self._post_json(
            "/items/batch/detect/",
            {
                "session_id": staged["session_id"],
                "file_id": staged["files"][0]["id"],
                "kind": "receipt",
            },
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("kind", response.json()["error"])

    def test_state_save_rejects_oversized_payload(self):
        staged = self._stage_json(self.student, [_png_upload("发票 1.png")])
        response = self._post_json(
            "/items/batch/state/",
            {"session_id": staged["session_id"], "state": {"blob": "x" * 1_100_000}},
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("过大", response.json()["error"])

    def test_state_save_persists_and_page_restores_session(self):
        staged = self._stage_json(self.student, [_png_upload("发票 1.png")])
        session_id, file_id = staged["session_id"], staged["files"][0]["id"]
        state = {
            "paired": True,
            "groupId": self.group.pk,
            "batchId": self.batch.pk,
            "files": [{"id": file_id, "kind": "invoice", "amount": "12.00"}],
            "groups": [{"members": [file_id]}],
        }
        response = self._post_json(
            "/items/batch/state/", {"session_id": session_id, "state": state}
        )
        self.assertEqual(response.status_code, 200)
        with mock.patch("core.vision.configured", return_value=True):
            self.client.force_login(self.student)
            response = self.client.get("/items/batch/")
        self.assertContains(response, "restore-data")
        match = re.search(
            r'<script id="restore-data" type="application/json">(.*?)</script>',
            response.content.decode(),
        )
        payload = json.loads(match.group(1))
        self.assertEqual(payload["session_id"], session_id)
        self.assertEqual(payload["files"][0]["name"], "发票_1.png")
        self.assertTrue(payload["state"]["paired"])
        self.assertEqual(payload["target"]["group_id"], self.group.pk)
        self.assertEqual(payload["target"]["batch_id"], self.batch.pk)
        self.assertEqual(payload["target"]["batch_label"], self.batch.name)

    def test_restore_target_ignores_batch_outside_visibility(self):
        limited = Group.objects.create(name="限制组")
        GroupSettings.objects.create(group=limited, members_see_own_batches=True)
        member = User.objects.create_user("restore_member", password="pw")
        limited.user_set.add(member)
        hidden_batch = Batch.objects.create(name="他人批次", group=limited, created_by=self.staff)
        staged = self._stage_json(member, [_png_upload("票据 1.png")])
        state = {"groupId": limited.pk, "batchId": hidden_batch.pk}
        saved = self._post_json(
            "/items/batch/state/", {"session_id": staged["session_id"], "state": state}
        )
        self.assertEqual(saved.status_code, 200)
        with mock.patch("core.vision.configured", return_value=True):
            self.client.force_login(member)
            response = self.client.get("/items/batch/")
        match = re.search(
            r'<script id="restore-data" type="application/json">(.*?)</script>',
            response.content.decode(),
        )
        payload = json.loads(match.group(1))
        self.assertIsNone(payload["target"])

    def test_state_save_rejects_foreign_session_and_bad_payload(self):
        staged = self._stage_json(self.student, [_png_upload("发票 1.png")])
        self.client.force_login(self.student_b)
        response = self._post_json(
            "/items/batch/state/",
            {"session_id": staged["session_id"], "state": {"paired": True}},
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("不属于当前用户", response.json()["error"])
        self.client.force_login(self.student)
        response = self._post_json("/items/batch/state/", {"session_id": "0" * 32, "state": {}})
        self.assertEqual(response.status_code, 400)
        response = self._post_json(
            "/items/batch/state/", {"session_id": staged["session_id"], "state": ["bad"]}
        )
        self.assertEqual(response.status_code, 400)

    def test_page_restore_scoped_to_session_owner(self):
        staged = self._stage_json(self.student, [_png_upload("发票 1.png")])
        self._post_json(
            "/items/batch/state/",
            {"session_id": staged["session_id"], "state": {"paired": True}},
        )
        with mock.patch("core.vision.configured", return_value=True):
            self.client.force_login(self.student_b)
            response = self.client.get("/items/batch/")
        self.assertNotContains(response, staged["session_id"])

    def test_staged_file_served_to_owner_only(self):
        staged = self._stage_json(self.student, [_png_upload("发票 1.png")])
        url = "/items/batch/file/"
        params = {"session_id": staged["session_id"], "file_id": staged["files"][0]["id"]}
        response = self.client.get(url, params)  # student 仍登录
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "image/png")
        self.assertEqual(_response_bytes(response), PNG_1X1)
        self.client.force_login(self.student_b)
        self.assertEqual(self.client.get(url, params).status_code, 400)
        self.client.force_login(self.student)
        gone = dict(params, file_id="0" * 32)
        self.assertEqual(self.client.get(url, gone).status_code, 400)

    def test_detect_with_kind_reidentifies_staged_file(self):
        staged = self._stage_json(self.student, [_png_upload("发票 1.png")])
        payload = {
            "session_id": staged["session_id"],
            "file_id": staged["files"][0]["id"],
            "kind": "invoice",
        }
        with mock.patch(
            "core.vision.prefill",
            return_value={"_source": "text", "invoice_amount": 12.5, "invoice_no": "2412200000"},
        ) as prefill:
            response = self._post_json("/items/batch/detect/", payload)
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["invoice_no"], "2412200000")
        self.assertEqual(data["invoice_amount"], 12.5)
        prefill.assert_called_once()

    def test_batch_page_file_cards_offer_bulk_selection_and_delete(self):
        """文件卡片区带勾选、全选、批量删除工具条（issue #28）。
        页面脚本没有测试设施，多选、全选与删除后的状态同步依赖浏览器冒烟。"""
        self.client.force_login(self.student)
        with mock.patch("core.vision.configured", return_value=True):
            response = self.client.get("/items/batch/")
        self.assertContains(response, 'id="file-select-all"')
        self.assertContains(response, 'id="file-bulk-count"')
        self.assertContains(response, 'id="file-bulk-delete"')
        self.assertContains(response, 'data-role="pick"')

    def test_batch_page_card_template_has_redetect_button(self):
        """卡片模板带“重新识别”按钮（issue #109）。页面脚本没有测试设施，
        三条重读分支与覆盖语义的行为验证依赖浏览器冒烟。"""
        self.client.force_login(self.student)
        response = self.client.get("/items/batch/")
        self.assertContains(response, 'data-action="redetect">重新识别</button>')

    def test_unmatched_row_always_offers_new_group(self):
        """未配对行的新建组按钮不随已有配对组消失（issue #110）。
        页面脚本没有测试设施，按钮组合与移组行为依赖浏览器冒烟。"""
        self.client.force_login(self.student)
        response = self.client.get("/items/batch/")
        self.assertContains(response, 'dataset.action = "new-group"')

    @override_settings(DEEPSEEK_API_KEY="test-key")
    def test_batch_page_offers_redetect_all_and_rollback_hint(self):
        """配对入口带整批重新识别与回退提示（issue #164）。页面脚本没有测试设施，
        阶段回退、字段保留与会话恢复的行为验证依赖浏览器冒烟。"""
        self.client.force_login(self.student)
        response = self.client.get("/items/batch/")
        self.assertContains(response, 'id="redetect-all-button">重新识别全部</button>')
        self.assertContains(response, 'id="pair-repair-hint"')

    @override_settings(DEEPSEEK_API_KEY="test-key")
    def test_batch_page_resets_pairing_when_appending_after_pairing(self):
        """已配对后追加文件要丢弃旧分组并回到配对步骤（issue #158）。
        页面脚本没有测试设施，复位与重新配对的行为验证依赖浏览器冒烟。"""
        self.client.force_login(self.student)
        response = self.client.get("/items/batch/")
        self.assertContains(response, "追加文件后需重新配对；之前的分组调整不再保留")


class StagingFilePathTests(SubmissionTestCase):
    """暂存路径 O(1) 解析、旧会话回退与批量提交句柄收敛（#173）。"""

    def _stage_uploads(self, count, stem="材料"):
        uploads = [
            SimpleUploadedFile(f"{stem}-{index}.png", PNG_1X1, content_type="image/png")
            for index in range(count)
        ]
        self.client.force_login(self.student)
        response = self.client.post("/items/batch/stage/", {"files": uploads})
        payload = response.json()
        return payload["session_id"], [entry["id"] for entry in payload["files"]]

    def test_meta_registers_names_and_resolution_skips_dir_scan(self):
        session_id, file_ids = self._stage_uploads(3)
        session = staging._root() / session_id
        meta = json.loads((session / "meta.json").read_text(encoding="utf-8"))
        self.assertEqual(set(meta["names"]), set(file_ids))
        for file_id in file_ids:
            path = staging.file_path(session, file_id)
            self.assertTrue(path.exists())
            self.assertEqual(meta["names"][file_id], path.name)

    def test_legacy_session_without_names_falls_back_to_scan(self):
        self.client.force_login(self.student)
        session = staging._root() / ("a" * 32)
        session.mkdir(parents=True)
        file_id = "b" * 32
        payment_id = "d" * 32
        (session / f"{file_id}__旧会话发票.png").write_bytes(PNG_1X1)
        (session / f"{payment_id}__旧会话支付.png").write_bytes(PNG_1X1)
        (session / "meta.json").write_text(
            json.dumps({"user_id": self.student.pk}), encoding="utf-8"
        )
        path = staging.file_path(session, file_id)
        self.assertTrue(path.exists())
        # 回退路径的会话照样能提交
        payload = {
            "session_id": session.name,
            "batch": self.batch.pk,
            "groups": [
                {
                    "title": "旧会话条目",
                    "category": self.category.pk,
                    "payer_name": "张三",
                    "actual_amount": "10.00",
                    "files": [
                        {"file_id": file_id, "kind": "invoice", "amount": "10.00"},
                        {"file_id": payment_id, "kind": "payment"},
                    ],
                }
            ],
        }
        response = self.client.post(
            "/items/batch/submit/", json.dumps(payload), content_type="application/json"
        )
        self.assertRedirects(response, "/")
        self.assertEqual(Item.objects.count(), 1)

    def test_delete_file_syncs_names_mapping(self):
        session_id, file_ids = self._stage_uploads(2)
        session = staging._root() / session_id
        staging.delete_file(session, file_ids[0])
        meta = json.loads((session / "meta.json").read_text(encoding="utf-8"))
        self.assertNotIn(file_ids[0], meta["names"])
        self.assertIn(file_ids[1], meta["names"])

    def test_mixed_session_after_append_still_resolves_old_files(self):
        """升级前建的会话（meta 只有 hashes）追加一次后，旧文件仍可解析（#173）。"""
        legacy_id = "e" * 32
        legacy_dir = staging._root() / legacy_id
        legacy_dir.mkdir(parents=True)
        old_file_id = "f" * 32
        old_stored = f"{old_file_id}__升级前.png"
        (legacy_dir / old_stored).write_bytes(PNG_1X1)
        (legacy_dir / "meta.json").write_text(
            json.dumps({"user_id": self.student.pk, "hashes": {old_file_id: "abc"}}),
            encoding="utf-8",
        )
        # 升级前的会话直接追加：merge 后 names 只登记本轮新文件
        upload = SimpleUploadedFile("升级后.png", PNG_1X1, content_type="image/png")
        session_id, _new_files = staging.create_session(
            self.student.pk, [upload], session_id=legacy_id
        )
        self.assertEqual(session_id, legacy_id)
        session = staging._root() / session_id
        meta = json.loads((session / "meta.json").read_text(encoding="utf-8"))
        self.assertNotIn(old_file_id, meta.get("names", {}))
        # names 未命中旧 file_id 时回退扫描，路径解析不报错
        path = staging.file_path(session, old_file_id)
        self.assertTrue(path.exists())
        self.assertEqual(path.name, old_stored)

    def test_bulk_submit_500_files_constant_handles(self):
        """500 文件提交成功且不触发 EMFILE：句柄生命周期收敛到单文件（#173）。"""
        self.client.force_login(self.student)
        self.client.force_login(self.student)
        session = staging._root() / ("c" * 32)
        session.mkdir(parents=True)
        hashes, names = {}, {}
        groups = []
        for index in range(50):
            file_ids = []
            for file_index in range(10):
                file_id = uuid.uuid4().hex
                name = f"票据-{index}-{file_index}.png"
                stored = f"{file_id}__{name}"
                (session / stored).write_bytes(PNG_1X1)
                hashes[file_id] = hashlib.sha256(PNG_1X1).hexdigest()
                names[file_id] = stored
                kind = "invoice" if file_index == 0 else "payment"
                file_ids.append((file_id, kind))
            groups.append(
                {
                    "title": f"批量条目 {index}",
                    "category": self.category.pk,
                    "payer_name": "张三",
                    "actual_amount": "10.00",
                    "files": [{"file_id": file_id, "kind": kind} for file_id, kind in file_ids],
                }
            )
        (session / "meta.json").write_text(
            json.dumps({"user_id": self.student.pk, "hashes": hashes, "names": names}),
            encoding="utf-8",
        )
        payload = {
            "session_id": session.name,
            "batch": self.batch.pk,
            "groups": groups,
        }
        response = self.client.post(
            "/items/batch/submit/", json.dumps(payload), content_type="application/json"
        )
        self.assertRedirects(response, "/")
        self.assertEqual(Item.objects.count(), 50)
        self.assertEqual(Attachment.objects.count(), 500)
        self.assertFalse((session).exists())  # 提交成功即清理会话


class CheckPerfTests(SubmissionTestCase):
    """深色缓存落库、整批判重单次与 position 基值（#172）。"""

    def _approved_with_png(self, title="校验条目"):
        item = Item.objects.create(
            owner=self.student,
            uploaded_by=self.student,
            payer_name="张三",
            batch=self.batch,
            category=self.category,
            title=title,
            actual_amount=Decimal("10.00"),
            position=Item.next_position(),
            status=Item.STATUS_APPROVED,
        )
        attachment = Attachment(item=item, kind=Attachment.KIND_PAYMENT)
        attachment.file.save(f"{title}.png", ContentFile(PNG_1X1), save=True)
        return item, attachment

    def test_save_caches_dark_flag(self):
        """附件落盘后 post_save 计算深色并写库（#172）。"""
        _item, attachment = self._approved_with_png()
        attachment.refresh_from_db()
        self.assertIsNotNone(attachment.is_dark)

    def test_dark_image_caches_true_and_check_item_warns(self):
        """深色图片缓存为 True，校验仍返回深色警告（缓存恒 False 会静默吞警告）。"""
        item = Item.objects.create(
            owner=self.student,
            uploaded_by=self.student,
            payer_name="张三",
            batch=self.batch,
            category=self.category,
            title="深色凭证",
            actual_amount=Decimal("10.00"),
            position=Item.next_position(),
            status=Item.STATUS_APPROVED,
        )
        black = Image.new("RGB", (200, 200), (0, 0, 0))
        buf = BytesIO()
        black.save(buf, format="PNG")
        attachment = Attachment(item=item, kind=Attachment.KIND_PAYMENT)
        attachment.file.save("黑图.png", ContentFile(buf.getvalue()), save=True)
        attachment.refresh_from_db()
        self.assertTrue(attachment.is_dark)
        self.assertIn(
            "支付或转账凭证疑似深色模式，打印效果差，请改用亮色模式重截",
            check_item(item),
        )

    def test_check_item_with_cache_does_not_decode_image(self):
        item, _attachment = self._approved_with_png()
        item.refresh_from_db()
        with mock.patch("core.validation.Image") as image_mock:
            warnings = check_item(item)
        self.assertIsInstance(warnings, list)
        self.assertEqual(image_mock.open.call_count, 0)  # 已缓存不再解码

    def test_check_item_backfills_missing_cache(self):
        item, attachment = self._approved_with_png()
        Attachment.objects.filter(pk=attachment.pk).update(is_dark=None)
        attachment.refresh_from_db()
        self.assertIsNone(attachment.is_dark)
        check_item(item)
        attachment.refresh_from_db()
        self.assertIsNotNone(attachment.is_dark)  # 历史附件首次校验回填

    def test_batch_submit_hits_duplicates_once(self):
        self.client.force_login(self.student)
        session = staging._root() / ("d" * 32)
        session.mkdir(parents=True)
        groups, hashes, names = [], {}, {}
        for index in range(2):
            ids = []
            for _file_index, kind in enumerate(("invoice", "payment")):
                file_id = uuid.uuid4().hex
                stored = f"{file_id}__{index}-{kind}.png"
                (session / stored).write_bytes(PNG_1X1)
                hashes[file_id] = hashlib.sha256(PNG_1X1).hexdigest()
                names[file_id] = stored
                spec = {"file_id": file_id, "kind": kind}
                if kind == "invoice":
                    spec["amount"] = "10.00"
                ids.append(spec)
            groups.append(
                {
                    "title": f"判重条目 {index}",
                    "category": self.category.pk,
                    "payer_name": "张三",
                    "actual_amount": "10.00",
                    "files": ids,
                }
            )
        (session / "meta.json").write_text(
            json.dumps({"user_id": self.student.pk, "hashes": hashes, "names": names}),
            encoding="utf-8",
        )
        with mock.patch("core.views.duplicate_number_hits_for", return_value={}) as spy:
            response = self.client.post(
                "/items/batch/submit/",
                json.dumps({"session_id": session.name, "batch": self.batch.pk, "groups": groups}),
                content_type="application/json",
            )
        self.assertRedirects(response, "/")
        self.assertEqual(Item.objects.count(), 2)
        self.assertEqual(spy.call_count, 1)  # 整批只算一次判重

    def test_batch_positions_are_unique_and_sequential(self):
        self.client.force_login(self.student)
        session = staging._root() / ("e" * 32)
        session.mkdir(parents=True)
        groups, hashes, names = [], {}, {}
        for index in range(3):
            ids = []
            for _file_index, kind in enumerate(("invoice", "payment")):
                file_id = uuid.uuid4().hex
                stored = f"{file_id}__{index}-{kind}.png"
                (session / stored).write_bytes(PNG_1X1)
                hashes[file_id] = hashlib.sha256(PNG_1X1).hexdigest()
                names[file_id] = stored
                spec = {"file_id": file_id, "kind": kind}
                if kind == "invoice":
                    spec["amount"] = "10.00"
                ids.append(spec)
            groups.append(
                {
                    "title": f"位置条目 {index}",
                    "category": self.category.pk,
                    "payer_name": "张三",
                    "actual_amount": "10.00",
                    "files": ids,
                }
            )
        (session / "meta.json").write_text(
            json.dumps({"user_id": self.student.pk, "hashes": hashes, "names": names}),
            encoding="utf-8",
        )
        self.assertRedirects(
            self.client.post(
                "/items/batch/submit/",
                json.dumps({"session_id": session.name, "batch": self.batch.pk, "groups": groups}),
                content_type="application/json",
            ),
            "/",
        )
        positions = list(Item.objects.order_by("position").values_list("position", flat=True))
        self.assertEqual(positions, list(range(positions[0], positions[0] + len(positions))))


class StagingStateTests(SubmissionTestCase):
    """配对会话元数据的存取与会话定位。"""

    @staticmethod
    def _dir(session_id):
        return Path(settings.MEDIA_ROOT) / "tmp" / "batch" / session_id

    def test_state_roundtrip_keeps_hashes_and_lists_files(self):
        session_id, files = staging.create_session(self.student.id, [_png_upload("发票 1.png")])
        session = staging.session_dir(session_id, self.student.id)
        staging.save_state(session, {"paired": True, "files": [{"id": files[0]["id"]}]})
        self.assertEqual(staging.read_state(session)["paired"], True)
        # 状态写入保留既有 hashes，配对接口仍能回取判重哈希
        self.assertEqual(staging.file_hashes(session), {files[0]["id"]: files[0]["hash"]})
        self.assertEqual([f["name"] for f in staging.session_files(session)], ["发票_1.png"])

    def test_read_state_returns_none_without_state(self):
        session_id, _ = staging.create_session(self.student.id, [_png_upload("a.png")])
        session = staging.session_dir(session_id, self.student.id)
        self.assertIsNone(staging.read_state(session))

    def test_delete_file_removes_file_and_hash_and_keeps_owner(self):
        session_id, files = staging.create_session(
            self.student.id, [_png_upload("a.png"), _png_upload("b.png")]
        )
        session = staging.session_dir(session_id, self.student.id)
        doomed = files[0]["id"]
        staging.delete_file(session, doomed)
        self.assertFalse(any(p.name.startswith(doomed + "__") for p in session.iterdir()))
        self.assertEqual([f["id"] for f in staging.session_files(session)], [files[1]["id"]])
        self.assertEqual(staging.file_hashes(session), {files[1]["id"]: files[1]["hash"]})
        # 元数据其余键保留，删除后会话仍归属原用户
        self.assertEqual(staging.session_dir(session_id, self.student.id), session)
        with self.assertRaises(ValueError):
            staging.session_dir(session_id, self.student_b.id)

    def test_delete_file_rejects_unknown_or_invalid_id(self):
        session_id, _ = staging.create_session(self.student.id, [_png_upload("a.png")])
        session = staging.session_dir(session_id, self.student.id)
        with self.assertRaises(ValueError):
            staging.delete_file(session, "0" * 32)
        with self.assertRaises(ValueError):
            staging.delete_file(session, "../meta.json")
        self.assertEqual(len(staging.session_files(session)), 1)

    def test_append_after_delete_keeps_both_meta_updates(self):
        session_id, files = staging.create_session(self.student.id, [_png_upload("a.png")])
        session = staging.session_dir(session_id, self.student.id)
        staging.delete_file(session, files[0]["id"])
        same_id, added = staging.create_session(
            self.student.id, [_png_upload("b.png")], session_id=session_id
        )
        self.assertEqual(same_id, session_id)
        self.assertEqual(staging.file_hashes(session), {added[0]["id"]: added[0]["hash"]})
        self.assertEqual([f["id"] for f in staging.session_files(session)], [added[0]["id"]])

    def test_active_session_returns_latest_for_owner(self):
        now = time.time()
        first, _ = staging.create_session(self.student.id, [_png_upload("a.png")])
        second, _ = staging.create_session(self.student.id, [_png_upload("b.png")])
        os.utime(self._dir(first), (now - 100, now - 100))
        os.utime(self._dir(second), (now, now))
        self.assertEqual(staging.active_session(self.student.id).name, second)
        self.assertIsNone(staging.active_session(self.student_b.id))
        stale = now - staging.SESSION_TTL_SECONDS - 10
        os.utime(self._dir(first), (stale, stale))
        os.utime(self._dir(second), (stale, stale))
        self.assertIsNone(staging.active_session(self.student.id))


class BatchDeleteTests(SubmissionTestCase):
    """批量页删除暂存文件：真实删盘、同步哈希、限会话归属（ADR-0047）。"""

    def _delete(self, payload):
        return self.client.post(
            "/items/batch/delete/", data=json.dumps(payload), content_type="application/json"
        )

    def test_delete_removes_staged_file_and_hash(self):
        session_id, file_ids = self._stage([_png_upload("发票 1.png"), _png_upload("payment.png")])
        response = self._delete({"session_id": session_id, "file_id": file_ids[0]})
        self.assertEqual(response.status_code, 200)
        session = staging.session_dir(session_id, self.student.id)
        self.assertEqual([f["id"] for f in staging.session_files(session)], [file_ids[1]])
        self.assertEqual(set(staging.file_hashes(session)), {file_ids[1]})

    def test_delete_rejects_foreign_session_and_unknown_file(self):
        session_id, file_ids = self._stage([_png_upload("a.png")])
        self.client.force_login(self.student_b)
        response = self._delete({"session_id": session_id, "file_id": file_ids[0]})
        self.assertEqual(response.status_code, 400)
        self.assertIn("不属于当前用户", response.json()["error"])
        self.client.force_login(self.student)
        response = self._delete({"session_id": session_id, "file_id": "0" * 32})
        self.assertEqual(response.status_code, 400)
        remaining = staging.session_files(staging.session_dir(session_id, self.student.id))
        self.assertEqual([f["id"] for f in remaining], file_ids)
        response = self._delete({"session_id": "0" * 32, "file_id": file_ids[0]})
        self.assertEqual(response.status_code, 400)

    def test_repeated_delete_fails_without_touching_remaining_files(self):
        session_id, file_ids = self._stage([_png_upload("发票 1.png"), _png_upload("payment.png")])
        self.assertEqual(
            self._delete({"session_id": session_id, "file_id": file_ids[0]}).status_code, 200
        )
        response = self._delete({"session_id": session_id, "file_id": file_ids[0]})
        self.assertEqual(response.status_code, 400)
        self.assertIn("文件不存在", response.json()["error"])
        session = staging.session_dir(session_id, self.student.id)
        self.assertEqual([f["id"] for f in staging.session_files(session)], [file_ids[1]])
        self.assertEqual(set(staging.file_hashes(session)), {file_ids[1]})

    def test_delete_all_staged_files_empties_session_and_restore_payload(self):
        session_id, file_ids = self._stage([_png_upload("发票 1.png"), _png_upload("payment.png")])
        for file_id in file_ids:
            response = self._delete({"session_id": session_id, "file_id": file_id})
            self.assertEqual(response.status_code, 200)
        session = staging.session_dir(session_id, self.student.id)
        self.assertEqual(staging.session_files(session), [])
        self.assertEqual(staging.file_hashes(session), {})
        with mock.patch("core.vision.configured", return_value=True):
            response = self.client.get("/items/batch/")
        match = re.search(
            r'<script id="restore-data" type="application/json">(.*?)</script>',
            response.content.decode(),
        )
        self.assertEqual(json.loads(match.group(1))["files"], [])

    def test_restore_payload_omits_deleted_file(self):
        session_id, file_ids = self._stage([_png_upload("发票 1.png"), _png_upload("payment.png")])
        state = {
            "paired": True,
            "files": [
                {"id": file_ids[0], "kind": "invoice"},
                {"id": file_ids[1], "kind": "payment"},
            ],
        }
        self.client.post(
            "/items/batch/state/",
            data=json.dumps({"session_id": session_id, "state": state}),
            content_type="application/json",
        )
        self._delete({"session_id": session_id, "file_id": file_ids[0]})
        with mock.patch("core.vision.configured", return_value=True):
            response = self.client.get("/items/batch/")
        match = re.search(
            r'<script id="restore-data" type="application/json">(.*?)</script>',
            response.content.decode(),
        )
        payload = json.loads(match.group(1))
        self.assertEqual([f["id"] for f in payload["files"]], [file_ids[1]])


class SelfServiceBatchTests(SubmissionTestCase):
    """乙组成员自助：自己建批、条目进自己批次、自己批次内可审核。"""

    def setUp(self):
        super().setUp()
        self.self_group = Group.objects.create(name="乙组")
        GroupSettings.objects.create(group=self.self_group, self_service=True)
        self.member = User.objects.create_user("member", password="pw", first_name="成员甲")
        self.member_b = User.objects.create_user("memberb", password="pw", first_name="成员乙")
        self.outsider = User.objects.create_user("outsider", password="pw", first_name="外组")
        self.self_group.user_set.add(self.member, self.member_b)

    def _create_batch(self, user, name):
        self.client.force_login(user)
        response = self.client.post("/batches/add/", {"name": name, "group": self.self_group.pk})
        batch = Batch.objects.get(group=self.self_group, name=name)
        self.assertRedirects(response, f"/?batch={batch.pk}")
        return batch

    def _review_setup(self):
        batch = self._create_batch(self.member, "审核批次")
        item = Item.objects.create(
            owner=self.member_b,
            title="他人条目",
            category=self.category,
            batch=batch,
            actual_amount="10.00",
            position=1,
        )
        Attachment.objects.create(
            item=item, kind=Attachment.KIND_PAYMENT, file="attachments/p.png", amount="10.00"
        )
        return batch, item

    def test_member_creates_own_batch(self):
        batch = self._create_batch(self.member, "成员批次")
        self.assertEqual(batch.created_by, self.member)

    def test_member_cannot_create_batch_in_non_self_service_group(self):
        self.client.force_login(self.member)
        response = self.client.post("/batches/add/", {"name": "越权批次", "group": self.group.pk})
        self.assertEqual(response.status_code, 403)
        self.assertFalse(Batch.objects.filter(name="越权批次").exists())

    def test_non_member_cannot_create_batch(self):
        self.client.force_login(self.outsider)
        response = self.client.post(
            "/batches/add/", {"name": "外组批次", "group": self.self_group.pk}
        )
        self.assertEqual(response.status_code, 403)

    def test_board_shows_create_batch_for_member(self):
        self.client.force_login(self.member)
        self.assertContains(self.client.get("/"), "创建批次")
        self._create_batch(self.member, "成员批次")
        self.assertContains(self.client.get("/"), "新建批次")

    def test_item_goes_to_own_batch(self):
        own = self._create_batch(self.member, "我的批次")
        self._create_batch(self.member_b, "别人的新批次")
        self.client.force_login(self.member)
        response = self.client.post("/items/new/", _item_data(category=self.category.pk))
        self.assertRedirects(response, "/")
        self.assertEqual(Item.objects.latest("id").batch, own)

    def test_member_batch_choices_only_own_unreported(self):
        own_old = self._create_batch(self.member, "我的旧批次")
        own_new = self._create_batch(self.member, "我的新批次")
        self._create_batch(self.member_b, "别人的批次")
        Batch.objects.filter(pk=own_old.pk).update(submitted_at=timezone.now())
        self.client.force_login(self.member)
        response = self.client.get("/items/batch/", {"group": self.self_group.pk})
        self.assertEqual([b["id"] for b in response.context["group_info"]["batches"]], [own_new.pk])
        self.assertEqual(response.context["target_batch"], own_new)

    def test_member_default_skips_submitted_own_batch(self):
        own_old = self._create_batch(self.member, "我的旧批次")
        own_new = self._create_batch(self.member, "我的新批次")
        Batch.objects.filter(pk=own_new.pk).update(submitted_at=timezone.now())
        self.client.force_login(self.member)
        response = self.client.post("/items/new/", _item_data(category=self.category.pk))
        self.assertRedirects(response, "/")
        self.assertEqual(Item.objects.latest("id").batch, own_old)

    def test_member_cannot_submit_to_other_or_submitted_batch(self):
        self._create_batch(self.member, "我的批次")
        other = self._create_batch(self.member_b, "别人的批次")
        submitted = self._create_batch(self.member, "我的已上报批次")
        Batch.objects.filter(pk=submitted.pk).update(submitted_at=timezone.now())
        self.client.force_login(self.member)
        response = self.client.post(
            "/items/new/", _item_data(category=self.category.pk, batch=other.pk)
        )
        self.assertEqual(response.status_code, 403)
        self.assertFalse(Item.objects.exists())
        response = self.client.post(
            "/items/new/",
            _item_data(category=self.category.pk, batch=submitted.pk),
            follow=True,
        )
        self.assertRedirects(response, "/")
        self.assertContains(response, "已上报")
        self.assertFalse(Item.objects.exists())

    def test_staff_can_select_any_unreported_batch(self):
        own = self._create_batch(self.member, "成员批次")
        other = self._create_batch(self.member_b, "他人批次")
        self.client.force_login(self.staff)
        response = self.client.get("/items/batch/", {"group": self.self_group.pk})
        self.assertEqual(
            {b["id"] for b in response.context["group_info"]["batches"]},
            {own.pk, other.pk},
        )
        response = self.client.post(
            "/items/new/",
            _item_data(
                category=self.category.pk,
                group=self.self_group.pk,
                batch=own.pk,
                owner=self.staff.pk,
                status=Item.STATUS_PENDING,
            ),
        )
        self.assertRedirects(response, "/")
        self.assertEqual(Item.objects.latest("id").batch, own)

    def test_item_without_own_batch_rejected(self):
        self._create_batch(self.member_b, "别人的批次")
        self.client.force_login(self.member)
        response = self.client.post("/items/new/", _item_data(category=self.category.pk))
        self.assertRedirects(response, "/")
        self.assertFalse(Item.objects.exists())
        response = self.client.get("/items/new/", headers={"x-requested-with": "fetch"})
        self.assertEqual(response.status_code, 400)
        self.assertIn("创建自己的批次", response.json()["error"])

    def test_batch_page_shows_own_target(self):
        own = self._create_batch(self.member, "我的批次")
        self.client.force_login(self.member)
        response = self.client.get("/items/batch/")
        self.assertEqual(response.context["target_batch"], own)
        self.assertContains(response, 'id="batch-target"')
        self.assertContains(response, own.name)

    def test_board_shows_batch_creator_in_self_service_group(self):
        self._create_batch(self.member, "甲批次")
        self._create_batch(self.member_b, "乙批次")
        self.client.force_login(self.member)
        response = self.client.get("/")
        self.assertContains(response, "甲批次（成员甲）")
        self.assertContains(response, "乙批次（成员乙）")

    def test_batch_page_shows_batch_creator_in_self_service_group(self):
        own = self._create_batch(self.member, "我的批次")
        self.client.force_login(self.member)
        response = self.client.get("/items/batch/")
        self.assertContains(response, f"{own.name}（成员甲）")

    def test_board_hides_batch_creator_in_normal_group(self):
        batch = Batch.objects.create(name="20261027", group=self.group, created_by=self.staff)
        self.client.force_login(self.staff)
        response = self.client.get("/", {"batch": batch.pk})
        self.assertContains(response, "20261027")
        self.assertNotContains(response, "20261027（管理员）")

    def test_batch_page_hides_batch_creator_in_normal_group(self):
        batch = Batch.objects.create(name="20261028", group=self.group, created_by=self.staff)
        self.client.force_login(self.staff)
        response = self.client.get("/items/batch/")
        self.assertContains(response, batch.name)
        self.assertNotContains(response, f"{batch.name}（管理员）")

    def test_batch_page_warns_without_own_batch(self):
        self._create_batch(self.member_b, "别人的批次")
        self.client.force_login(self.member)
        self.assertContains(self.client.get("/items/batch/"), "你还没有自己的批次")

    def test_batch_submit_uses_own_batch(self):
        own = self._create_batch(self.member, "我的批次")
        self.client.force_login(self.member)
        stage = self.client.post(
            "/items/batch/stage/",
            {"files": [_png_upload("invoice.png"), _png_upload("payment.png")]},
        )
        payload = stage.json()
        response = self.client.post(
            "/items/batch/submit/",
            json.dumps(
                {
                    "session_id": payload["session_id"],
                    "group": self.self_group.pk,
                    "batch": own.pk,
                    "groups": [
                        {
                            "title": "打印费",
                            "category": self.category.pk,
                            "payer_name": "成员甲",
                            "actual_amount": "5.00",
                            "invoice_amount": "5.00",
                            "files": [
                                {
                                    "file_id": payload["files"][0]["id"],
                                    "kind": "invoice",
                                    "amount": "5.00",
                                },
                                {
                                    "file_id": payload["files"][1]["id"],
                                    "kind": "payment",
                                    "amount": "5.00",
                                },
                            ],
                        }
                    ],
                }
            ),
            content_type="application/json",
        )
        self.assertRedirects(response, "/")
        self.assertEqual(Item.objects.latest("id").batch, own)

    def test_batch_submit_without_own_batch_rejected(self):
        foreign = self._create_batch(self.member_b, "别人的批次")
        self.client.force_login(self.member)
        stage = self.client.post("/items/batch/stage/", {"files": [_png_upload("invoice.png")]})
        payload = stage.json()
        response = self.client.post(
            "/items/batch/submit/",
            json.dumps(
                {
                    "session_id": payload["session_id"],
                    "group": self.self_group.pk,
                    "batch": foreign.pk,
                    "groups": [
                        {
                            "title": "打印费",
                            "category": self.category.pk,
                            "actual_amount": "5.00",
                            "invoice_amount": "5.00",
                            "files": [
                                {
                                    "file_id": payload["files"][0]["id"],
                                    "kind": "invoice",
                                    "amount": "5.00",
                                }
                            ],
                        }
                    ],
                }
            ),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 403)
        self.assertIn("无权提交到该批次", response.json()["error"])

    def test_creator_reviews_other_member_item(self):
        _, item = self._review_setup()
        self.client.force_login(self.member)
        response = self.client.post(
            f"/items/{item.pk}/field/",
            json.dumps({"field": "status", "value": "approved", "comment": "通过"}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200)
        item.refresh_from_db()
        self.assertEqual(item.status, Item.STATUS_APPROVED)
        log = AuditLog.objects.filter(action="update", item_pk=item.pk).first()
        self.assertEqual(log.comment, "通过")

    def test_review_requires_comment(self):
        _, item = self._review_setup()
        self.client.force_login(self.member)
        response = self.client.post(
            f"/items/{item.pk}/field/",
            json.dumps({"field": "status", "value": "approved"}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("请填写审核意见", response.json()["error"])

    def test_non_creator_member_cannot_review(self):
        _, item = self._review_setup()
        self.client.force_login(self.member_b)
        response = self.client.post(
            f"/items/{item.pk}/field/",
            json.dumps({"field": "status", "value": "approved", "comment": "通过"}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 403)

    def test_creator_cannot_edit_other_member_fields(self):
        _, item = self._review_setup()
        self.client.force_login(self.member)
        response = self.client.post(
            f"/items/{item.pk}/field/",
            json.dumps({"field": "title", "value": "改标题"}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 403)

    def test_creator_cannot_delete_other_member_item(self):
        _, item = self._review_setup()
        self.client.force_login(self.member)
        self.assertEqual(self.client.post(f"/items/{item.pk}/delete/").status_code, 403)
        self.assertTrue(Item.objects.filter(pk=item.pk).exists())

    def test_panel_shows_review_form_for_creator(self):
        _, item = self._review_setup()
        self.client.force_login(self.member)
        response = self.client.get(f"/items/{item.pk}/panel/")
        self.assertContains(response, f"/items/{item.pk}/review/")
        self.assertNotContains(response, 'id="panel-form"')

    def test_panel_review_form_updates_status(self):
        _, item = self._review_setup()
        self.client.force_login(self.member)
        response = self.client.post(
            f"/items/{item.pk}/review/", {"status": "approved", "comment": "通过"}
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["ok"])
        item.refresh_from_db()
        self.assertEqual(item.status, Item.STATUS_APPROVED)

    def test_panel_review_form_requires_permission(self):
        _, item = self._review_setup()
        self.client.force_login(self.member_b)
        response = self.client.post(
            f"/items/{item.pk}/review/", {"status": "approved", "comment": "通过"}
        )
        self.assertEqual(response.status_code, 403)

    def test_board_status_editable_for_creator_only(self):
        batch, _ = self._review_setup()
        self.client.force_login(self.member)
        response = self.client.get("/", {"batch": batch.pk})
        self.assertContains(response, "cell-status editable")
        self.client.force_login(self.member_b)
        response = self.client.get("/", {"batch": batch.pk})
        self.assertNotContains(response, "cell-status editable")

    def test_board_quick_review_buttons_for_creator_only(self):
        batch, _ = self._review_setup()
        self.client.force_login(self.member)
        response = self.client.get("/", {"batch": batch.pk})
        self.assertContains(response, 'data-quick-status="approved"')
        self.client.force_login(self.member_b)
        response = self.client.get("/", {"batch": batch.pk})
        self.assertNotContains(response, "data-quick-status")


class BatchQuotaTests(SubmissionTestCase):
    """每用户建批上限：99 可建，100 拒绝，已归档计入，删除释放，用户隔离，后台同规则。"""

    def setUp(self):
        super().setUp()
        self.root = User.objects.create_superuser("root", "root@example.com", "pw")
        self.self_group = Group.objects.create(name="自助组")
        GroupSettings.objects.create(group=self.self_group, self_service=True)
        self.member = User.objects.create_user("member", password="pw", first_name="成员甲")
        self.self_group.user_set.add(self.member)

    def _fill(self, user, count=MAX_BATCHES_PER_USER, *, prefix=None, group=None):
        prefix = prefix or (user.username if user else "历史")
        group = group or self.group
        Batch.objects.bulk_create(
            [Batch(name=f"{prefix}-{i}", group=group, created_by=user) for i in range(count)]
        )

    def _post_add(self, user, name="新批次", group=None, *, follow=True):
        self.client.force_login(user)
        return self.client.post(
            "/batches/add/",
            {"name": name, "group": (group or self.group).pk},
            follow=follow,
        )

    def _admin_add(self, name="后台批次", *, group=None, created_by=None):
        self.client.force_login(self.root)
        data = {
            "name": name,
            "group": (group or self.group).pk,
            # 批次留痕内联的 ManagementForm，正常后台页面会带上隐藏字段
            "logs-TOTAL_FORMS": "0",
            "logs-INITIAL_FORMS": "0",
            "logs-MIN_NUM_FORMS": "0",
            "logs-MAX_NUM_FORMS": "1000",
        }
        if created_by is not None:
            data["created_by"] = created_by.pk
        return self.client.post("/admin/core/batch/add/", data)

    def test_hundredth_batch_allowed(self):
        self._fill(self.staff, MAX_BATCHES_PER_USER - 1)
        response = self._post_add(self.staff, "第 100 批", follow=False)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            Batch.objects.filter(created_by=self.staff).count(),
            MAX_BATCHES_PER_USER,
        )

    def test_batch_beyond_limit_rejected(self):
        self._fill(self.staff, MAX_BATCHES_PER_USER)
        before = Batch.objects.count()
        response = self._post_add(self.staff, "超限批次")
        self.assertContains(response, "上限")
        self.assertContains(response, "删除旧批次")
        self.assertFalse(Batch.objects.filter(name="超限批次").exists())
        self.assertEqual(Batch.objects.count(), before)

    def test_archived_batches_count_toward_limit(self):
        self._fill(self.staff, MAX_BATCHES_PER_USER - 1)
        Batch.objects.create(
            name="staff-已归档",
            group=self.group,
            created_by=self.staff,
            submitted_at=timezone.now(),
            archived_at=timezone.now(),
        )
        response = self._post_add(self.staff, "归档后新批")
        self.assertContains(response, "上限")
        self.assertFalse(Batch.objects.filter(name="归档后新批").exists())

    def test_deleting_batch_frees_slot(self):
        self._fill(self.staff, MAX_BATCHES_PER_USER)
        Batch.objects.filter(created_by=self.staff).first().delete()
        response = self._post_add(self.staff, "删除后新批", follow=False)
        self.assertEqual(response.status_code, 302)
        self.assertTrue(Batch.objects.filter(name="删除后新批").exists())
        self.assertEqual(
            Batch.objects.filter(created_by=self.staff).count(),
            MAX_BATCHES_PER_USER,
        )

    def test_limit_is_per_user(self):
        self._fill(self.staff, MAX_BATCHES_PER_USER)
        response = self._post_add(self.member, "成员批次", group=self.self_group, follow=False)
        self.assertEqual(response.status_code, 302)
        self.assertTrue(Batch.objects.filter(name="成员批次", created_by=self.member).exists())

    def test_self_service_member_told_to_contact_admin(self):
        self._fill(
            self.member,
            MAX_BATCHES_PER_USER,
            group=self.self_group,
            prefix="member",
        )
        response = self._post_add(self.member, "成员超限", group=self.self_group)
        self.assertContains(response, "上限")
        self.assertContains(response, "联系管理员")
        self.assertFalse(Batch.objects.filter(name="成员超限").exists())

    def test_batches_without_creator_do_not_count(self):
        self._fill(None, MAX_BATCHES_PER_USER, prefix="历史")
        response = self._post_add(self.staff, "历史之后的新批", follow=False)
        self.assertEqual(response.status_code, 302)
        self.assertTrue(Batch.objects.filter(name="历史之后的新批").exists())

    def test_admin_add_beyond_limit_rejected(self):
        self._fill(self.root, MAX_BATCHES_PER_USER)
        before = Batch.objects.count()
        response = self._admin_add("后台超限")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "上限")
        self.assertFalse(Batch.objects.filter(name="后台超限").exists())
        self.assertEqual(Batch.objects.count(), before)

    def test_admin_add_blank_creator_becomes_operator(self):
        self._fill(self.root, MAX_BATCHES_PER_USER - 1)
        response = self._admin_add("后台新批")
        self.assertEqual(response.status_code, 302)
        batch = Batch.objects.get(name="后台新批")
        self.assertEqual(batch.created_by, self.root)
        self.assertEqual(
            Batch.objects.filter(created_by=self.root).count(),
            MAX_BATCHES_PER_USER,
        )

    def test_admin_add_checks_explicit_creator(self):
        self._fill(self.student, MAX_BATCHES_PER_USER, prefix="student")
        response = self._admin_add("替学生建批", created_by=self.student)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "上限")
        self.assertFalse(Batch.objects.filter(name="替学生建批").exists())

    def test_admin_add_allows_explicit_creator_under_limit(self):
        self._fill(self.student, MAX_BATCHES_PER_USER - 1, prefix="student")
        response = self._admin_add("替学生建批", created_by=self.student)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(Batch.objects.get(name="替学生建批").created_by, self.student)

    def test_admin_change_not_blocked_at_limit(self):
        self._fill(self.root, MAX_BATCHES_PER_USER)
        batch = Batch.objects.filter(created_by=self.root).first()
        self.client.force_login(self.root)
        response = self.client.post(
            f"/admin/core/batch/{batch.pk}/change/",
            {
                "name": "改名后的批次",
                "group": self.group.pk,
                "created_by": self.root.pk,
                "logs-TOTAL_FORMS": "0",
                "logs-INITIAL_FORMS": "0",
                "logs-MIN_NUM_FORMS": "0",
                "logs-MAX_NUM_FORMS": "1000",
            },
        )
        self.assertEqual(response.status_code, 302)
        batch.refresh_from_db()
        self.assertEqual(batch.name, "改名后的批次")


class BatchQuotaConcurrencyTests(TransactionTestCase):
    """并发建批在 PostgreSQL 上由用户行锁串行化。"""

    @skipUnlessDBFeature("has_select_for_update")
    def test_concurrent_creation_stops_at_limit(self):
        group = Group.objects.create(name="并发组")
        user = User.objects.create_user("concurrent", password="pw")
        Batch.objects.bulk_create(
            [
                Batch(name=f"concurrent-{i}", group=group, created_by=user)
                for i in range(MAX_BATCHES_PER_USER - 1)
            ]
        )
        barrier = Barrier(2)
        results = []
        errors = []

        def create(index):
            try:
                barrier.wait(timeout=10)
                with transaction.atomic():
                    if batch_quota_reached(user):
                        results.append((index, False))
                        return
                    Batch.objects.create(name=f"并发-{index}", group=group, created_by=user)
                    results.append((index, True))
            except Exception as exc:
                errors.append(exc)
            finally:
                connections.close_all()

        threads = [Thread(target=create, args=(i,)) for i in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)

        self.assertEqual(errors, [])
        self.assertEqual(len(results), 2)
        self.assertEqual(sum(created for _, created in results), 1)
        self.assertEqual(
            Batch.objects.filter(created_by=user).count(),
            MAX_BATCHES_PER_USER,
        )


class PayerIdentityMigrationTests(TransactionTestCase):
    """0016 必须能从历史条目回填付款人姓名与上传者。"""

    migrate_from = [("core", "0015_groupsettings_members_see_own_batches")]
    migrate_to = [("core", "0016_item_payer_identity_and_invoice_managers")]

    def setUp(self):
        super().setUp()
        # TransactionTestCase 的收尾只清数据，不恢复迁移状态。不迁回最新的话，
        # 同一轮测试里排在后面的数据库用例会面对缺表缺列的旧结构。
        self.addCleanup(self._migrate_to_latest)

    def _migrate_to_latest(self):
        # 0022 的 seed 假定库里只有迁移前的类别。测试迁回 0015/0016 后，0017 会把
        # 差旅费重新灌入，同时留下已改名的高铁/飞机/火车，重放 0022 会中止。
        # 先用 0016 的历史模型清空类别（条目随外键级联，且不带 0021 的 split_group），
        # 再换新 executor 迁到最新，让 0017 从空表重建。
        connection = connections["default"]
        executor = MigrationExecutor(connection)
        executor.migrate(self.migrate_to)
        old_apps = executor.loader.project_state(self.migrate_to).apps
        # Item.category 是 PROTECT，先清条目再清类别
        old_apps.get_model("core", "Item").objects.all().delete()
        old_apps.get_model("core", "Category").objects.all().delete()
        executor = MigrationExecutor(connection)
        executor.migrate(executor.loader.graph.leaf_nodes())

    def test_backfills_payer_name_and_uploader(self):
        executor = MigrationExecutor(connections["default"])
        executor.migrate(self.migrate_from)
        old_apps = executor.loader.project_state(self.migrate_from).apps
        User = old_apps.get_model("auth", "User")
        Group = old_apps.get_model("auth", "Group")
        Batch = old_apps.get_model("core", "Batch")
        Category = old_apps.get_model("core", "Category")
        Item = old_apps.get_model("core", "Item")
        user = User.objects.create(username="olduser", first_name="张", last_name="三")
        group = Group.objects.create(name="组")
        batch = Batch.objects.create(name="批次", group=group)
        category = Category.objects.create(name="类别")
        item = Item.objects.create(
            owner=user,
            batch=batch,
            category=category,
            title="旧条目",
            actual_amount="1.00",
            position=1,
        )
        executor = MigrationExecutor(connections["default"])
        executor.migrate(self.migrate_to)
        new_apps = executor.loader.project_state(self.migrate_to).apps
        NewItem = new_apps.get_model("core", "Item")
        item = NewItem.objects.get(pk=item.pk)
        self.assertEqual(item.payer_name, "张 三")
        self.assertEqual(item.uploaded_by_id, user.pk)

    def test_reverse_refuses_accountless_payer(self):
        executor = MigrationExecutor(connections["default"])
        executor.migrate(self.migrate_to)
        apps = executor.loader.project_state(self.migrate_to).apps
        Group = apps.get_model("auth", "Group")
        Batch = apps.get_model("core", "Batch")
        Category = apps.get_model("core", "Category")
        Item = apps.get_model("core", "Item")
        batch = Batch.objects.create(name="代传批次", group=Group.objects.create(name="代传组"))
        category = Category.objects.create(name="代传类别")
        Item.objects.create(
            owner=None,
            payer_name="外部人员",
            uploaded_by=None,
            batch=batch,
            category=category,
            title="代传条目",
            actual_amount="1.00",
            position=1,
        )
        # 同一个 MigrationExecutor 的 loader 缓存 applied_migrations，前一次迁到 0016
        # 后必须换新实例，否则回退计划仍把 0023 当作已应用，删表时报 no such table。
        with self.assertRaises(RuntimeError):
            MigrationExecutor(connections["default"]).migrate(self.migrate_from)

    def test_stays_at_latest_after_each_test(self):
        # 用例名按字母序排在类内最后（unittest 按方法名排序加载），迁回逻辑若未生效，
        # 这里会读到停在 0016 的迁移状态。
        executor = MigrationExecutor(connections["default"])
        applied = set(executor.recorder.applied_migrations())
        missing = [target for target in executor.loader.graph.leaf_nodes() if target not in applied]
        self.assertEqual(missing, [])


class AdminPagesTests(TestCase):
    """后台组、用户、批次页面可正常渲染（组页面含成员多选）。"""

    def setUp(self):
        self.root = User.objects.create_superuser("root", "root@example.com", "pw")
        self.client.force_login(self.root)

    def test_admin_pages_render(self):
        group = Group.objects.create(name="乙组")
        for url in (
            "/admin/auth/group/add/",
            f"/admin/auth/group/{group.pk}/change/",
            "/admin/auth/user/add/",
            "/admin/core/batch/add/",
            "/admin/core/batch/",
        ):
            with self.subTest(url=url):
                self.assertEqual(self.client.get(url).status_code, 200)

    def test_group_admin_updates_members(self):
        group = Group.objects.create(name="乙组")
        response = self.client.post(
            f"/admin/auth/group/{group.pk}/change/",
            {"name": "乙组", "members": [self.root.pk]},
        )
        self.assertEqual(response.status_code, 302)
        self.assertTrue(group.user_set.filter(pk=self.root.pk).exists())

    def test_group_admin_keeps_inactive_members(self):
        group = Group.objects.create(name="乙组")
        inactive = User.objects.create_user("gone", password="x", is_active=False)
        group.user_set.add(inactive)
        response = self.client.get(f"/admin/auth/group/{group.pk}/change/")
        self.assertContains(response, f'value="{inactive.pk}" selected')

    def test_group_admin_sets_self_service(self):
        group = Group.objects.create(name="乙组")
        response = self.client.post(
            f"/admin/auth/group/{group.pk}/change/",
            {"name": "乙组", "members": [], "self_service": "on"},
        )
        self.assertEqual(response.status_code, 302)
        self.assertTrue(GroupSettings.objects.get(group=group).self_service)

    def test_group_admin_sets_members_see_own_batches(self):
        group = Group.objects.create(name="其他")
        response = self.client.post(
            f"/admin/auth/group/{group.pk}/change/",
            {"name": "其他", "members": [], "members_see_own_batches": "on"},
        )
        self.assertEqual(response.status_code, 302)
        self.assertTrue(GroupSettings.objects.get(group=group).members_see_own_batches)

    def test_group_admin_sets_invoice_managers(self):
        group = Group.objects.create(name="其他")
        member = User.objects.create_user("member", password="pw")
        group.user_set.add(member)
        response = self.client.post(
            f"/admin/auth/group/{group.pk}/change/",
            {"name": "其他", "members": [member.pk], "invoice_managers": [member.pk]},
        )
        self.assertEqual(response.status_code, 302)
        self.assertIn(member, GroupSettings.objects.get(group=group).invoice_managers.all())

    def test_group_admin_rejects_manager_outside_members(self):
        group = Group.objects.create(name="其他")
        outsider = User.objects.create_user("outsider", password="pw")
        response = self.client.post(
            f"/admin/auth/group/{group.pk}/change/",
            {"name": "其他", "members": [], "invoice_managers": [outsider.pk]},
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "发票管理员必须是本组成员")
        self.assertFalse(
            GroupSettings.objects.filter(group=group, invoice_managers=outsider).exists()
        )

    def test_item_admin_change_page_renders_payer_fields(self):
        group = Group.objects.create(name="组")
        batch = Batch.objects.create(name="批次", group=group)
        category = Category.objects.create(name="类别")
        item = Item.objects.create(
            owner=self.root,
            payer_name="管理员",
            uploaded_by=self.root,
            batch=batch,
            category=category,
            actual_amount="1.00",
            position=1,
        )
        response = self.client.get(f"/admin/core/item/{item.pk}/change/")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'name="payer_name"')
        self.assertContains(response, 'name="uploaded_by"')


class StandardCategorySeedTests(TestCase):
    """标准类别由数据迁移灌入，差旅五类占第四到第八位，排在历史类别之前。"""

    NAMES = [
        "设备费",
        "材料费",
        "会议费",
        "市内交通费",
        "高铁/飞机/火车",
        "订票费",
        "住宿费",
        "差旅其他",
        "出版文献费/信息传播/知识产权事务费",
        "劳务费",
        "专家咨询费",
        "办公杂支",
        "通信费",
    ]

    def _rows(self):
        return list(Category.objects.order_by("order", "id").values_list("name", "order"))

    @staticmethod
    def _seed():
        return import_module("core.migrations.0022_split_travel_categories").seed

    @staticmethod
    def _travel_item(batch_name, submitted=False, category=None):
        group, _ = Group.objects.get_or_create(name="差旅组")
        batch = Batch.objects.create(name=batch_name, group=group)
        if submitted:
            batch.submitted_at = timezone.now()
            batch.save(update_fields=["submitted_at"])
        return Item.objects.create(
            batch=batch,
            category=category,
            title="出租车",
            actual_amount=Decimal("10.00"),
            position=Item.next_position(),
        )

    @staticmethod
    def _replace_travel_with_old():
        """还原迁移前状态：删掉改名后的类别，重建差旅费。"""
        Category.objects.filter(name="高铁/飞机/火车").delete()
        return Category.objects.create(name="差旅费", order=4)

    def test_standard_categories_seeded_before_history(self):
        rows = self._rows()
        self.assertEqual([name for name, _ in rows[:13]], self.NAMES)
        self.assertEqual([order for _, order in rows[:13]], list(range(1, 14)))
        history = rows[13:]
        self.assertEqual([order for _, order in history], list(range(14, 14 + len(history))))
        seeded_history = ["信息服务费", "竞赛报名费", "书籍", "办公用品"]
        self.assertEqual([name for name, _ in history if name in seeded_history], seeded_history)
        self.assertFalse(Category.objects.filter(name="差旅费").exists())
        self.assertEqual(
            Category.objects.get(name="差旅其他").description,
            "不属于市内交通费、高铁/飞机/火车、订票费、住宿费的差旅支出",
        )

    def test_seed_rerun_keeps_rows_and_orders(self):
        seed = self._seed()
        before = self._rows()
        seed(django_apps, None)
        self.assertEqual(self._rows(), before)

    def test_seed_reuses_existing_name_and_restores_order(self):
        seed = self._seed()
        Category.objects.filter(name="设备费").update(order=99)
        seed(django_apps, None)
        self.assertEqual(Category.objects.filter(name="设备费").count(), 1)
        self.assertEqual(self._rows()[0], ("设备费", 1))
        self.assertEqual([order for _, order in self._rows()[:13]], list(range(1, 14)))

    def test_seed_renames_travel_category_keeping_pk_and_items(self):
        old = self._replace_travel_with_old()
        item = self._travel_item("20261116云岭", category=old)
        self._seed()(django_apps, None)
        old.refresh_from_db()
        item.refresh_from_db()
        self.assertEqual(old.name, "高铁/飞机/火车")
        self.assertEqual(item.category_id, old.pk)

    def test_seed_aborts_when_travel_items_span_batches(self):
        old = self._replace_travel_with_old()
        first = self._travel_item("20261116云岭", category=old)
        second = self._travel_item("其他批次", category=old)
        with self.assertRaisesMessage(RuntimeError, "分布在多个批次"):
            self._seed()(django_apps, None)
        old.refresh_from_db()
        first.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual(old.name, "差旅费")
        self.assertEqual(first.category_id, old.pk)
        self.assertEqual(second.category_id, old.pk)
        self.assertFalse(Category.objects.filter(name="高铁/飞机/火车").exists())

    def test_seed_aborts_when_travel_batch_submitted(self):
        old = self._replace_travel_with_old()
        self._travel_item("20261116云岭", submitted=True, category=old)
        with self.assertRaisesMessage(RuntimeError, "已上报"):
            self._seed()(django_apps, None)
        old.refresh_from_db()
        self.assertEqual(old.name, "差旅费")


class ItemSplitTests(SubmissionTestCase):
    """条目按发票拆分：按发票金额分摊实付款、按组校验、权限与导出。"""

    def setUp(self):
        super().setUp()
        self.travel, _ = Category.objects.get_or_create(
            name="高铁/飞机/火车", defaults={"order": 5}
        )
        self.booking, _ = Category.objects.get_or_create(name="订票费", defaults={"order": 6})
        self.item = Item.objects.create(
            owner=self.student,
            payer_name="张三",
            uploaded_by=self.student,
            batch=self.batch,
            category=self.travel,
            title="机票",
            actual_amount=Decimal("696.95"),
            invoice_amount=Decimal("718.00"),
            status=Item.STATUS_APPROVED,
            position=Item.next_position(),
        )
        self.flight = Attachment.objects.create(
            item=self.item,
            kind=Attachment.KIND_INVOICE,
            file=_png_upload("flight.png"),
            amount=Decimal("670.00"),
            invoice_no="001",
        )
        self.fee = Attachment.objects.create(
            item=self.item,
            kind=Attachment.KIND_INVOICE,
            file=_png_upload("fee.png"),
            amount=Decimal("48.00"),
            invoice_no="002",
        )
        self.payment = Attachment.objects.create(
            item=self.item,
            kind=Attachment.KIND_PAYMENT,
            file=_png_upload("payment.png"),
            amount=Decimal("696.95"),
            order_no=ALIPAY_ORDER_NO,
        )

    def _split(self, **overrides):
        data = {
            "invoices": [self.fee.pk],
            "title": "代订附加产品",
            "category": self.booking.pk,
        }
        data.update(overrides)
        self.client.force_login(self.student)
        return self.client.post(
            f"/items/{self.item.pk}/split/", data, headers={"x-requested-with": "fetch"}
        )

    def _new_item(self):
        return Item.objects.exclude(pk=self.item.pk).get()

    def test_split_allocates_actual_by_invoice_amount(self):
        response = self._split()
        self.assertEqual(response.status_code, 200, response.content)
        self.item.refresh_from_db()
        new = self._new_item()
        self.assertEqual(new.actual_amount, Decimal("46.59"))
        self.assertEqual(self.item.actual_amount, Decimal("650.36"))
        self.assertEqual(new.invoice_amount, Decimal("48.00"))
        self.assertEqual(self.item.invoice_amount, Decimal("670.00"))
        self.assertTrue(new.split_group)
        self.assertEqual(new.split_group, self.item.split_group)
        self.assertEqual(new.status, Item.STATUS_PENDING)
        self.assertEqual(self.item.status, Item.STATUS_PENDING)
        self.assertEqual(new.batch_id, self.batch.pk)
        self.assertEqual(new.payer_name, "张三")
        self.assertEqual(new.owner, self.student)
        self.assertEqual(new.uploaded_by, self.student)
        self.assertEqual(Attachment.objects.get(pk=self.fee.pk).item_id, new.pk)
        self.assertEqual(Attachment.objects.get(pk=self.flight.pk).item_id, self.item.pk)
        self.assertEqual(Attachment.objects.get(pk=self.payment.pk).item_id, self.item.pk)
        self.assertEqual([w for w in check_item(self.item) if "不一致" in w], [])
        self.assertEqual([w for w in check_item(new) if "不一致" in w], [])
        self.assertNotIn("实付金额高于发票金额，请核对", check_item(self.item))
        self.assertNotIn("实付金额高于发票金额，请核对", check_item(new))

    def test_split_tail_stays_with_larger_invoice(self):
        response = self._split(invoices=[self.flight.pk], title="机票", category=self.travel.pk)
        self.assertEqual(response.status_code, 200, response.content)
        self.item.refresh_from_db()
        new = self._new_item()
        self.assertEqual(new.actual_amount, Decimal("650.36"))
        self.assertEqual(self.item.actual_amount, Decimal("46.59"))

    def test_split_accepts_manual_share_that_keeps_total(self):
        response = self._split(actual_amount="100.00")
        self.assertEqual(response.status_code, 200, response.content)
        self.item.refresh_from_db()
        self.assertEqual(self._new_item().actual_amount, Decimal("100.00"))
        self.assertEqual(self.item.actual_amount, Decimal("596.95"))

    def test_split_rejects_share_above_original_actual(self):
        response = self._split(actual_amount="700.00")
        self.assertEqual(response.status_code, 400)
        self.item.refresh_from_db()
        self.assertEqual(self.item.actual_amount, Decimal("696.95"))
        self.assertEqual(Item.objects.count(), 1)

    def test_split_rejects_moving_every_invoice(self):
        response = self._split(invoices=[self.flight.pk, self.fee.pk])
        self.assertEqual(response.status_code, 400)
        self.assertEqual(Item.objects.count(), 1)
        self.assertEqual(Attachment.objects.get(pk=self.fee.pk).item_id, self.item.pk)

    def test_split_rejects_submitted_batch(self):
        Batch.objects.filter(pk=self.batch.pk).update(submitted_at=timezone.now())
        response = self._split()
        self.assertEqual(response.status_code, 403)
        self.assertEqual(Item.objects.count(), 1)
        self.assertEqual(Attachment.objects.get(pk=self.fee.pk).item_id, self.item.pk)

    def test_split_rejects_returned_item_in_submitted_batch(self):
        Batch.objects.filter(pk=self.batch.pk).update(submitted_at=timezone.now())
        Item.objects.filter(pk=self.item.pk).update(settlement_status=Item.SETTLEMENT_RETURNED)
        response = self._split()
        self.assertEqual(response.status_code, 403)
        self.assertEqual(Item.objects.count(), 1)

    def test_split_rejects_archived_batch(self):
        Batch.objects.filter(pk=self.batch.pk).update(archived_at=timezone.now())
        response = self._split()
        self.assertEqual(response.status_code, 403)
        self.assertEqual(Item.objects.count(), 1)

    def test_split_requires_edit_permission(self):
        self.client.force_login(self.student_b)
        response = self.client.post(
            f"/items/{self.item.pk}/split/",
            {"invoices": [self.fee.pk], "title": "代订", "category": self.booking.pk},
            headers={"x-requested-with": "fetch"},
        )
        self.assertEqual(response.status_code, 403)
        self.assertEqual(Item.objects.count(), 1)

    def test_split_panel_only_shows_with_multiple_invoices(self):
        self.client.force_login(self.student)
        panel = self.client.get(f"/items/{self.item.pk}/panel/")
        self.assertContains(panel, "拆分条目")
        single = Item.objects.create(
            owner=self.student,
            payer_name="张三",
            uploaded_by=self.student,
            batch=self.batch,
            category=self.travel,
            title="出租车",
            actual_amount=Decimal("30.00"),
            invoice_amount=Decimal("30.00"),
            position=Item.next_position(),
        )
        Attachment.objects.create(
            item=single,
            kind=Attachment.KIND_INVOICE,
            file=_png_upload("taxi.png"),
            amount=Decimal("30.00"),
        )
        panel = self.client.get(f"/items/{single.pk}/panel/")
        self.assertNotContains(panel, "拆分条目")

    def test_export_splits_rows_and_keeps_payment_once(self):
        self.assertEqual(self._split().status_code, 200)
        Item.objects.filter(batch=self.batch).update(status=Item.STATUS_APPROVED)
        self.client.force_login(self.staff)

        response = self.client.get("/export/excel/", {"batch": self.batch.pk})
        sheet = load_workbook(BytesIO(response.content)).active
        data_rows = [row for row in sheet.iter_rows(min_row=2) if isinstance(row[0].value, int)]
        self.assertEqual([row[2].value for row in data_rows], ["高铁/飞机/火车", "订票费"])
        self.assertEqual([row[3].value for row in data_rows], [650.36, 46.59])
        payment_url = f"/items/attachments/{self.payment.pk}/file/"
        for row in data_rows:
            self.assertIn(payment_url, row[5].hyperlink.target)
        subtotals = [row for row in sheet.iter_rows() if row[0].value == "小记"]
        self.assertEqual(len(subtotals), 2)
        self.assertEqual(sheet.cell(row=sheet.max_row, column=1).value, "合计")

        response = self.client.get("/export/zip/", {"batch": self.batch.pk})
        names = zipfile.ZipFile(BytesIO(_response_bytes(response))).namelist()
        self.assertEqual(sum("_发票_" in name for name in names), 2)
        self.assertEqual(sum("_支付记录_" in name for name in names), 1)

    def test_export_keeps_group_payment_when_holder_excluded(self):
        self.assertEqual(self._split().status_code, 200)
        Item.objects.filter(pk=self.item.pk).update(settlement_status=Item.SETTLEMENT_RETURNED)
        Item.objects.filter(batch=self.batch).exclude(pk=self.item.pk).update(
            status=Item.STATUS_APPROVED
        )
        self.client.force_login(self.staff)
        response = self.client.get("/export/zip/", {"batch": self.batch.pk})
        names = zipfile.ZipFile(BytesIO(_response_bytes(response))).namelist()
        self.assertEqual(sum("_发票_" in name for name in names), 1)
        self.assertEqual(sum("_支付记录_" in name for name in names), 1)

    def test_split_rejects_item_without_payment_side(self):
        item = Item.objects.create(
            owner=self.student,
            payer_name="张三",
            uploaded_by=self.student,
            batch=self.batch,
            category=self.travel,
            title="只有发票",
            actual_amount=Decimal("10.00"),
            invoice_amount=Decimal("10.00"),
            position=Item.next_position(),
        )
        first = Attachment.objects.create(
            item=item,
            kind=Attachment.KIND_INVOICE,
            file="attachments/i1.png",
            amount=Decimal("5.00"),
        )
        Attachment.objects.create(
            item=item,
            kind=Attachment.KIND_INVOICE,
            file="attachments/i2.png",
            amount=Decimal("5.00"),
        )
        before = Item.objects.count()
        self.client.force_login(self.student)
        response = self.client.post(
            f"/items/{item.pk}/split/",
            {"invoices": [first.pk], "title": "新条目", "category": self.booking.pk},
            headers={"x-requested-with": "fetch"},
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("缺少付款凭证", response.json()["error"])
        self.assertEqual(Item.objects.count(), before)
        item.refresh_from_db()
        self.assertFalse(item.split_group)

    def test_export_keeps_group_transfer_when_holder_excluded(self):
        self.payment.kind = Attachment.KIND_TRANSFER
        self.payment.order_no = ""
        self.payment.merchant_no = ""
        self.payment.save()
        self.assertEqual(self._split().status_code, 200)
        Item.objects.filter(pk=self.item.pk).update(settlement_status=Item.SETTLEMENT_RETURNED)
        Item.objects.filter(batch=self.batch).exclude(pk=self.item.pk).update(
            status=Item.STATUS_APPROVED
        )
        self.client.force_login(self.staff)
        response = self.client.get("/export/zip/", {"batch": self.batch.pk})
        names = zipfile.ZipFile(BytesIO(_response_bytes(response))).namelist()
        self.assertTrue(any("_对公转账凭证_" in name for name in names), names)

    def test_split_group_payment_side_checks_whole_group(self):
        """拆分出的条目自己没有支付附件，但同组有支付记录，审核不应被缺付款凭证拦下。"""
        self.assertEqual(self._split().status_code, 200)
        new = self._new_item()
        self.assertFalse(
            any(a.kind in Attachment.PAYMENT_SIDE_KINDS for a in new.attachments.all())
        )
        self.assertFalse(missing_payment_side(new))
        self.client.force_login(self.staff)
        response = self.client.post(
            f"/items/{new.pk}/review/", {"status": "approved", "comment": "通过"}
        )
        self.assertEqual(response.status_code, 200)
        new.refresh_from_db()
        self.assertEqual(new.status, Item.STATUS_APPROVED)


class AdjustmentTests(SubmissionTestCase):
    """优惠与扣款调整记录：不进入实付公式、按发票净额拆分、与退款分开展示。"""

    def setUp(self):
        super().setUp()
        self.travel, _ = Category.objects.get_or_create(
            name="高铁/飞机/火车", defaults={"order": 5}
        )
        self.item = Item.objects.create(
            owner=self.student,
            payer_name="张三",
            uploaded_by=self.student,
            batch=self.batch,
            category=self.travel,
            title="机票",
            actual_amount=Decimal("696.95"),
            invoice_amount=Decimal("718.00"),
            status=Item.STATUS_APPROVED,
            position=Item.next_position(),
        )
        self.flight = Attachment.objects.create(
            item=self.item,
            kind=Attachment.KIND_INVOICE,
            file=_png_upload("flight.png"),
            amount=Decimal("670.00"),
            invoice_no="001",
        )
        self.fee = Attachment.objects.create(
            item=self.item,
            kind=Attachment.KIND_INVOICE,
            file=_png_upload("fee.png"),
            amount=Decimal("48.00"),
            invoice_no="002",
        )
        self.payment = Attachment.objects.create(
            item=self.item,
            kind=Attachment.KIND_PAYMENT,
            file=_png_upload("payment.png"),
            amount=Decimal("696.95"),
            order_no=ALIPAY_ORDER_NO,
        )

    def _adjustment(self, **overrides):
        values = {
            "item": self.item,
            "kind": Attachment.KIND_DISCOUNT,
            "amount": Decimal("21.05"),
            "note": "下单立减",
            "invoice": self.flight,
        }
        values.update(overrides)
        return Attachment.objects.create(**values)

    def _edit(self, **overrides):
        self.item.refresh_from_db()
        self.client.force_login(self.student)
        data = {
            "title": self.item.title,
            "payer_name": self.item.payer_name,
            "category": self.item.category_id,
            "actual_amount": "696.95",
            "invoice_amount": "718.00",
            "version": self.item.updated_at.isoformat(),
        }
        data.update(overrides)
        return self.client.post(
            f"/items/{self.item.pk}/edit/", data, headers={"x-requested-with": "fetch"}
        )

    def _split(self, invoice, **overrides):
        self.client.force_login(self.student)
        data = {"invoices": [invoice.pk], "title": "机票", "category": self.travel.pk}
        data.update(overrides)
        return self.client.post(
            f"/items/{self.item.pk}/split/", data, headers={"x-requested-with": "fetch"}
        )

    def test_panel_creates_discount_without_changing_actual_amount(self):
        response = self._edit(
            new_adjustment_0_kind="discount",
            new_adjustment_0_amount="21.05",
            new_adjustment_0_note="下单立减",
            new_adjustment_0_invoice=str(self.flight.pk),
        )
        self.assertEqual(response.status_code, 200, response.content)
        adjustment = Attachment.objects.get(kind=Attachment.KIND_DISCOUNT)
        self.assertEqual(adjustment.amount, Decimal("21.05"))
        self.assertEqual(adjustment.note, "下单立减")
        self.assertEqual(adjustment.invoice_id, self.flight.pk)
        self.assertEqual(adjustment.file.name, "")
        self.item.refresh_from_db()
        self.assertEqual(self.item.actual_amount, Decimal("696.95"))
        self.assertEqual(self.item.invoice_amount, Decimal("718.00"))
        warnings = check_item(self.item)
        self.assertFalse([w for w in warnings if "差额" in w], warnings)
        self.assertNotIn("支付与退款附件合计与填写的实付款不一致，请核对", warnings)

    def test_panel_rejects_adjustment_without_note(self):
        response = self._edit(
            new_adjustment_0_kind="discount",
            new_adjustment_0_amount="21.05",
            new_adjustment_0_note="",
            new_adjustment_0_invoice=str(self.flight.pk),
        )
        self.assertEqual(response.status_code, 400)
        self.assertFalse(Attachment.objects.filter(kind=Attachment.KIND_DISCOUNT).exists())

    def test_panel_rejects_invoice_from_another_item(self):
        other = Item.objects.create(
            owner=self.student,
            payer_name="张三",
            uploaded_by=self.student,
            batch=self.batch,
            category=self.travel,
            title="其他",
            actual_amount=Decimal("10.00"),
            invoice_amount=Decimal("10.00"),
            position=Item.next_position(),
        )
        foreign = Attachment.objects.create(
            item=other,
            kind=Attachment.KIND_INVOICE,
            file=_png_upload("other.png"),
            amount=Decimal("10.00"),
        )
        response = self._edit(
            new_adjustment_0_kind="discount",
            new_adjustment_0_amount="1.00",
            new_adjustment_0_note="优惠",
            new_adjustment_0_invoice=str(foreign.pk),
        )
        self.assertEqual(response.status_code, 400)
        self.assertFalse(Attachment.objects.filter(kind=Attachment.KIND_DISCOUNT).exists())

    def test_split_moves_bound_adjustment_and_allows_net_invoice_share(self):
        adjustment = self._adjustment()
        response = self._split(self.flight)
        self.assertEqual(response.status_code, 200, response.content)
        self.item.refresh_from_db()
        new = Item.objects.exclude(pk=self.item.pk).get()
        self.assertEqual(new.actual_amount, Decimal("648.95"))
        self.assertEqual(self.item.actual_amount, Decimal("48.00"))
        self.assertEqual(new.invoice_amount, Decimal("670.00"))
        self.assertEqual(self.item.invoice_amount, Decimal("48.00"))
        self.assertEqual(Attachment.objects.get(pk=adjustment.pk).item_id, new.pk)
        self.assertEqual(Attachment.objects.get(pk=self.payment.pk).item_id, self.item.pk)
        self.assertFalse([w for w in check_item(new) if "差额" in w], check_item(new))
        self.assertFalse([w for w in check_item(self.item) if "差额" in w], check_item(self.item))

    def test_split_leaves_unbound_adjustment_on_original_item(self):
        adjustment = self._adjustment(invoice=None)
        response = self._split(self.fee)
        self.assertEqual(response.status_code, 200, response.content)
        self.item.refresh_from_db()
        self.assertEqual(self.item.actual_amount, Decimal("648.95"))
        self.assertEqual(Attachment.objects.get(pk=adjustment.pk).item_id, self.item.pk)

    def test_unexplained_invoice_difference_warns(self):
        warnings = check_item(self.item)
        self.assertTrue([w for w in warnings if "差额" in w], warnings)
        self._adjustment()
        warnings = check_item(self.item)
        self.assertFalse([w for w in warnings if "差额" in w], warnings)

    def test_discount_above_invoice_warns(self):
        self._adjustment(amount=Decimal("700.00"))
        warnings = check_item(self.item)
        self.assertTrue([w for w in warnings if "优惠" in w and "发票" in w], warnings)

    def test_attachment_edit_keeps_adjustment_in_sync(self):
        adjustment = self._adjustment()
        self.client.force_login(self.student)
        response = self.client.post(
            f"/items/attachments/{adjustment.pk}/edit/",
            {"kind": "deduction", "amount": "5.00", "note": "手续费", "invoice": ""},
            headers={"x-requested-with": "fetch"},
        )
        self.assertEqual(response.status_code, 200, response.content)
        adjustment.refresh_from_db()
        self.assertEqual(adjustment.kind, Attachment.KIND_DEDUCTION)
        self.assertEqual(adjustment.amount, Decimal("5.00"))
        self.assertIsNone(adjustment.invoice_id)
        response = self.client.post(
            f"/items/attachments/{adjustment.pk}/edit/",
            {"kind": "deduction", "amount": "5.00", "note": "", "invoice": ""},
            headers={"x-requested-with": "fetch"},
        )
        self.assertEqual(response.status_code, 400)

    def test_invoice_kind_change_unbinds_adjustment(self):
        adjustment = self._adjustment()
        self.client.force_login(self.student)
        response = self.client.post(
            f"/items/attachments/{self.flight.pk}/edit/",
            {"kind": "payment", "amount": "670.00", "order_no": ALIPAY_ORDER_NO},
            headers={"x-requested-with": "fetch"},
        )
        self.assertEqual(response.status_code, 200, response.content)
        adjustment.refresh_from_db()
        self.assertIsNone(adjustment.invoice_id)

    def test_audit_lists_identical_new_adjustments_separately(self):
        response = self._edit(
            new_adjustment_0_kind="deduction",
            new_adjustment_0_amount="5.00",
            new_adjustment_0_note="手续费",
            new_adjustment_1_kind="deduction",
            new_adjustment_1_amount="5.00",
            new_adjustment_1_note="手续费",
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(Attachment.objects.filter(kind=Attachment.KIND_DEDUCTION).count(), 2)
        log = self.item.audit_logs.first()
        self.assertEqual(log.snapshot["attachments"].count("新增 扣款 5.00 元 手续费"), 2)

    def test_batch_path_rejects_adjustment_kinds(self):
        issues = batch_group_issues(
            ["invoice", "discount"], "机票", self.travel.pk, Decimal("10.00")
        )
        self.assertTrue([issue for issue in issues if "调整记录" in issue], issues)
        with self.assertRaises(ValueError):
            build_attachment(
                Attachment.KIND_DISCOUNT,
                _png_upload("discount.png"),
                {"amount": "5.00", "note": "优惠"},
            )

    def test_export_marks_adjustment_separately_and_zip_skips_it(self):
        self._adjustment()
        self.client.force_login(self.staff)
        response = self.client.get("/export/excel/", {"batch": self.batch.pk})
        sheet = load_workbook(BytesIO(response.content)).active
        header = [cell.value for cell in sheet[1]]
        self.assertIn("调整", header)
        column = header.index("调整") + 1
        self.assertEqual(sheet.cell(row=2, column=column).value, "优惠 21.05（下单立减）")
        response = self.client.get("/export/zip/", {"batch": self.batch.pk})
        self.assertEqual(response.status_code, 200)
        names = zipfile.ZipFile(BytesIO(_response_bytes(response))).namelist()
        self.assertFalse([name for name in names if "优惠" in name or "扣款" in name])

    def test_sidebar_and_admin_distinguish_adjustment_from_refund(self):
        self._adjustment()
        self.client.force_login(self.student)
        panel = self.client.get(f"/items/{self.item.pk}/panel/")
        self.assertContains(panel, "优惠与扣款")
        self.assertContains(panel, "下单立减")
        self.assertContains(panel, "退款记录")
        self.staff.is_superuser = True
        self.staff.save(update_fields=["is_superuser"])
        self.client.force_login(self.staff)
        admin_page = self.client.get(f"/admin/core/item/{self.item.pk}/change/")
        self.assertContains(admin_page, "优惠 21.05 下单立减")


class BulkCategoryTests(SubmissionTestCase):
    """看板批量改类别：同权与整批拒绝。"""

    def setUp(self):
        super().setUp()
        self.target, _ = Category.objects.get_or_create(name="市内交通费", defaults={"order": 4})
        self.item_a = Item.objects.create(
            owner=self.student,
            payer_name="张三",
            uploaded_by=self.student,
            batch=self.batch,
            category=self.category,
            title="出租车",
            actual_amount=Decimal("10.00"),
            invoice_amount=Decimal("10.00"),
            position=Item.next_position(),
        )
        self.item_b = Item.objects.create(
            owner=self.student,
            payer_name="张三",
            uploaded_by=self.student,
            batch=self.batch,
            category=self.category,
            title="网约车",
            actual_amount=Decimal("20.00"),
            invoice_amount=Decimal("20.00"),
            position=Item.next_position(),
        )

    def _post(self, ids, category=None):
        return self.client.post(
            "/items/bulk-category/",
            data=json.dumps({"ids": ids, "category": category or self.target.pk}),
            content_type="application/json",
        )

    def test_bulk_category_moves_items_to_target(self):
        existing = Item.objects.create(
            owner=self.student,
            payer_name="张三",
            uploaded_by=self.student,
            batch=self.batch,
            category=self.target,
            title="已有市内交通",
            actual_amount=Decimal("5.00"),
            invoice_amount=Decimal("5.00"),
            position=Item.next_position(),
        )
        self.client.force_login(self.student)
        response = self._post([self.item_a.pk, self.item_b.pk])
        self.assertEqual(response.status_code, 200, response.content)
        self.item_a.refresh_from_db()
        self.item_b.refresh_from_db()
        self.assertEqual(self.item_a.category, self.target)
        self.assertEqual(self.item_b.category, self.target)
        self.assertGreater(self.item_a.position, existing.position)
        self.assertGreater(self.item_b.position, self.item_a.position)

    def test_bulk_category_rejects_when_any_item_not_editable(self):
        self.item_b.uploaded_by = self.student_b
        self.item_b.save(update_fields=["uploaded_by"])
        self.client.force_login(self.student)
        response = self._post([self.item_a.pk, self.item_b.pk])
        self.assertEqual(response.status_code, 403)
        self.item_a.refresh_from_db()
        self.item_b.refresh_from_db()
        self.assertEqual(self.item_a.category, self.category)
        self.assertEqual(self.item_b.category, self.category)

    def test_bulk_category_rejects_submitted_batch(self):
        Batch.objects.filter(pk=self.batch.pk).update(submitted_at=timezone.now())
        self.client.force_login(self.student)
        response = self._post([self.item_a.pk])
        self.assertEqual(response.status_code, 403)
        self.item_a.refresh_from_db()
        self.assertEqual(self.item_a.category, self.category)

    def test_bulk_category_rejects_invalid_category(self):
        self.client.force_login(self.student)
        response = self._post([self.item_a.pk], category=999999)
        self.assertEqual(response.status_code, 400)


class BulkReviewTests(SubmissionTestCase):
    """批量审核通过：共用审核意见、逐条权限、单号判重、上报批次拒绝。"""

    def setUp(self):
        super().setUp()
        self.item_a = self._pending_item("硬盘")
        self.item_b = self._pending_item("网费")

    def _pending_item(self, title, batch=None, owner=None):
        item = Item.objects.create(
            owner=owner or self.student,
            uploaded_by=owner or self.student,
            payer_name="张三",
            batch=batch or self.batch,
            category=self.category,
            title=title,
            actual_amount=Decimal("10.00"),
            position=Item.next_position(),
        )
        Attachment.objects.create(item=item, kind=Attachment.KIND_PAYMENT, file="attachments/p.png")
        return item

    def test_bulk_review_skips_missing_payment_side(self):
        missing = Item.objects.create(
            owner=self.student,
            uploaded_by=self.student,
            payer_name="李四",
            batch=self.batch,
            category=self.category,
            title="缺凭证",
            actual_amount=Decimal("10.00"),
            position=Item.next_position(),
        )
        self.client.force_login(self.staff)
        response = self._post([self.item_a.pk, missing.pk])
        self.assertEqual(response.status_code, 200, response.content)
        data = response.json()
        self.assertEqual(data["approved"], 1)
        self.assertEqual(len(data["skipped"]), 1)
        self.assertIn("缺少付款凭证", data["skipped"][0]["reason"])
        missing.refresh_from_db()
        self.assertEqual(missing.status, Item.STATUS_PENDING)

    def _post(self, ids, comment="批量通过"):
        return self.client.post(
            "/items/bulk-review/",
            data=json.dumps({"ids": ids, "comment": comment}),
            content_type="application/json",
        )

    def test_bulk_review_approves_selected_with_shared_comment(self):
        self.client.force_login(self.staff)
        response = self._post([self.item_a.pk, self.item_b.pk], "统一通过")
        self.assertEqual(response.status_code, 200, response.content)
        data = response.json()
        self.assertTrue(data["ok"])
        self.assertEqual(data["approved"], 2)
        self.assertEqual(data["skipped"], [])
        for item in (self.item_a, self.item_b):
            item.refresh_from_db()
            self.assertEqual(item.status, Item.STATUS_APPROVED)
            logs = AuditLog.objects.filter(action="update", item_pk=item.pk)
            self.assertEqual(logs.count(), 1)
            self.assertEqual(logs.first().comment, "统一通过")
            self.assertEqual(logs.first().actor, self.staff)

    def test_bulk_review_requires_comment(self):
        self.client.force_login(self.staff)
        response = self._post([self.item_a.pk], "")
        self.assertEqual(response.status_code, 400)
        self.assertIn("请填写审核意见", response.json()["error"])
        self.item_a.refresh_from_db()
        self.assertEqual(self.item_a.status, Item.STATUS_PENDING)
        self.assertFalse(AuditLog.objects.filter(action="update", item_pk=self.item_a.pk).exists())

    def test_bulk_review_rejects_overlong_comment(self):
        self.client.force_login(self.staff)
        response = self._post([self.item_a.pk], "长" * 201)
        self.assertEqual(response.status_code, 400)
        self.assertIn("最多 200 字", response.json()["error"])
        self.item_a.refresh_from_db()
        self.assertEqual(self.item_a.status, Item.STATUS_PENDING)

    def test_bulk_review_skips_reviewed_items(self):
        self.item_b.status = Item.STATUS_APPROVED
        self.item_b.save(update_fields=["status"])
        self.client.force_login(self.staff)
        response = self._post([self.item_a.pk, self.item_b.pk])
        self.assertEqual(response.status_code, 200, response.content)
        data = response.json()
        self.assertEqual(data["approved"], 1)
        self.assertEqual([entry["id"] for entry in data["skipped"]], [self.item_b.pk])
        self.assertIn("不是待审核", data["skipped"][0]["reason"])
        self.item_a.refresh_from_db()
        self.assertEqual(self.item_a.status, Item.STATUS_APPROVED)
        self.assertFalse(
            AuditLog.objects.filter(item_pk=self.item_b.pk, comment="批量通过").exists()
        )

    def test_bulk_review_skips_items_without_permission_and_masks_title(self):
        self_group = Group.objects.create(name="乙组")
        GroupSettings.objects.create(group=self_group, self_service=True)
        member = User.objects.create_user("member22", password="pw", first_name="成员甲")
        self_group.user_set.add(member)
        batch = Batch.objects.create(name="成员批次", group=self_group, created_by=member)
        reviewable = self._pending_item("可审核", batch=batch, owner=member)
        self.client.force_login(member)
        response = self._post([reviewable.pk, self.item_a.pk])
        self.assertEqual(response.status_code, 200, response.content)
        data = response.json()
        self.assertEqual(data["approved"], 1)
        self.assertEqual([entry["id"] for entry in data["skipped"]], [self.item_a.pk])
        self.assertEqual(data["skipped"][0]["reason"], "无权审核")
        self.assertEqual(data["skipped"][0]["title"], f"条目 #{self.item_a.pk}")
        reviewable.refresh_from_db()
        self.assertEqual(reviewable.status, Item.STATUS_APPROVED)
        self.item_a.refresh_from_db()
        self.assertEqual(self.item_a.status, Item.STATUS_PENDING)

    def test_bulk_review_skips_duplicate_numbers_and_approves_rest(self):
        Attachment.objects.create(
            item=self.item_a, kind=Attachment.KIND_INVOICE, invoice_no="12345678"
        )
        Attachment.objects.create(
            item=self.item_b, kind=Attachment.KIND_INVOICE, invoice_no="12345678"
        )
        clean = self._pending_item("住宿费")
        self.client.force_login(self.staff)
        response = self._post([self.item_a.pk, self.item_b.pk, clean.pk])
        self.assertEqual(response.status_code, 200, response.content)
        data = response.json()
        self.assertEqual(data["approved"], 1)
        self.assertEqual(
            {entry["id"] for entry in data["skipped"]}, {self.item_a.pk, self.item_b.pk}
        )
        for entry in data["skipped"]:
            self.assertIn("单号与系统内其他条目重复", entry["reason"])
            self.assertIn("12345678", entry["reason"])
        for item in (self.item_a, self.item_b):
            item.refresh_from_db()
            self.assertEqual(item.status, Item.STATUS_PENDING)
        clean.refresh_from_db()
        self.assertEqual(clean.status, Item.STATUS_APPROVED)

    def test_bulk_review_masks_duplicate_evidence_for_unviewable_items(self):
        self_group = Group.objects.create(name="乙组")
        GroupSettings.objects.create(group=self_group, self_service=True)
        member = User.objects.create_user("member22", password="pw", first_name="成员甲")
        self_group.user_set.add(member)
        batch = Batch.objects.create(name="成员批次", group=self_group, created_by=member)
        mine = self._pending_item("成员条目", batch=batch, owner=member)
        Attachment.objects.create(item=mine, kind=Attachment.KIND_INVOICE, invoice_no="87654321")
        other = self._pending_item("甲组条目")
        Attachment.objects.create(item=other, kind=Attachment.KIND_INVOICE, invoice_no="87654321")
        self.client.force_login(member)
        response = self._post([mine.pk])
        self.assertEqual(response.status_code, 400)
        reason = response.json()["skipped"][0]["reason"]
        self.assertIn("其他组", reason)
        self.assertIn("87654321", reason)
        self.assertNotIn("甲组条目", reason)
        self.assertNotIn("张三", reason)

    def test_bulk_review_rejects_any_submitted_batch_without_changes(self):
        other_batch = Batch.objects.create(name="另一批", group=self.group)
        pending = self._pending_item("另一批条目", batch=other_batch)
        Batch.objects.filter(pk=self.batch.pk).update(submitted_at=timezone.now())
        self.client.force_login(self.staff)
        response = self._post([self.item_a.pk, pending.pk])
        self.assertEqual(response.status_code, 403)
        self.assertIn("已上报批次不可审核", response.json()["error"])
        for item in (self.item_a, pending):
            item.refresh_from_db()
            self.assertEqual(item.status, Item.STATUS_PENDING)

    def test_bulk_review_without_eligible_items_reports_reasons(self):
        self.client.force_login(self.student)
        response = self._post([self.item_a.pk])
        self.assertEqual(response.status_code, 400)
        data = response.json()
        self.assertIn("没有可审核的待审核条目", data["error"])
        self.assertEqual(data["skipped"][0]["id"], self.item_a.pk)
        self.assertEqual(data["skipped"][0]["reason"], "无权审核")

    def test_bulk_review_rejects_invalid_ids(self):
        self.client.force_login(self.staff)
        self.assertEqual(self._post([]).status_code, 400)
        self.assertEqual(self._post(["1"]).status_code, 400)
        self.assertEqual(self._post([True]).status_code, 400)

    def test_board_offers_bulk_review_for_reviewable_rows(self):
        self.client.force_login(self.staff)
        content = self.client.get("/").content.decode()
        self.assertIn('id="bulk-approve"', content)
        self.assertIn('id="bulk-review-comment"', content)
        rows = dict(re.findall(r'<tr data-pk="(\d+)"(.*?)</tr>', content, re.S))
        self.assertIn('class="row-select"', rows[str(self.item_a.pk)])
        self.assertIn('data-reviewable="1"', rows[str(self.item_a.pk)])

    def test_board_hides_bulk_review_without_review_rights(self):
        self.client.force_login(self.student)
        content = self.client.get("/").content.decode()
        self.assertNotIn('id="bulk-approve"', content)
        self.assertNotIn('id="bulk-review-comment"', content)
        rows = dict(re.findall(r'<tr data-pk="(\d+)"(.*?)</tr>', content, re.S))
        # 可删除的自己的条目仍可勾选，但不可批量审核
        self.assertIn('class="row-select"', rows[str(self.item_a.pk)])
        self.assertNotIn('data-reviewable="1"', rows[str(self.item_a.pk)])

    def test_board_review_checkbox_for_creator_on_other_member_item(self):
        self_group = Group.objects.create(name="乙组")
        GroupSettings.objects.create(group=self_group, self_service=True)
        member = User.objects.create_user("member22", password="pw", first_name="成员甲")
        self_group.user_set.add(member)
        batch = Batch.objects.create(name="成员批次", group=self_group, created_by=member)
        item = self._pending_item("他人条目", batch=batch, owner=self.student)
        self.client.force_login(member)
        content = self.client.get(f"/?batch={batch.pk}").content.decode()
        rows = dict(re.findall(r'<tr data-pk="(\d+)"(.*?)</tr>', content, re.S))
        self.assertIn('class="row-select"', rows[str(item.pk)])
        self.assertIn('data-reviewable="1"', rows[str(item.pk)])
        self.assertIn('id="bulk-approve"', content)

    def test_board_marks_delete_and_category_eligibility_per_row(self):
        self_group = Group.objects.create(name="乙组")
        GroupSettings.objects.create(group=self_group, self_service=True)
        member = User.objects.create_user("member22", password="pw", first_name="成员甲")
        self_group.user_set.add(member)
        batch = Batch.objects.create(name="成员批次", group=self_group, created_by=member)
        mine = self._pending_item("本人条目", batch=batch, owner=member)
        other = self._pending_item("他人条目", batch=batch, owner=self.student)
        self.client.force_login(member)
        content = self.client.get(f"/?batch={batch.pk}").content.decode()
        rows = dict(re.findall(r'<tr data-pk="(\d+)"(.*?)</tr>', content, re.S))
        self.assertIn('data-deletable="1"', rows[str(mine.pk)])
        self.assertIn('data-editable="1"', rows[str(mine.pk)])
        # 可审核但不可改的行也要能勾选，删除与改类别再按行标记收口
        self.assertIn('class="row-select"', rows[str(other.pk)])
        self.assertIn('data-reviewable="1"', rows[str(other.pk)])
        self.assertNotIn('data-deletable="1"', rows[str(other.pk)])
        self.assertNotIn('data-editable="1"', rows[str(other.pk)])


class BatchLifecycleTests(SubmissionTestCase):
    """批次上报、撤回上报与解除归档：看板按钮、权限与批次留痕。"""

    def setUp(self):
        super().setUp()
        self.item = Item.objects.create(
            owner=self.student,
            batch=self.batch,
            category=self.category,
            title="硬盘",
            actual_amount=Decimal("10"),
            position=Item.next_position(),
            status=Item.STATUS_APPROVED,
        )
        Attachment.objects.create(
            item=self.item,
            kind=Attachment.KIND_INVOICE,
            file="attachments/i.png",
            invoice_no="INV-LIFECYCLE",
        )
        Attachment.objects.create(
            item=self.item, kind=Attachment.KIND_PAYMENT, file="attachments/p.png"
        )

    def _report(self, batch=None):
        return self.client.post(f"/batches/{(batch or self.batch).pk}/report/", follow=True)

    def test_staff_reports_batch_and_locks_content(self):
        self.client.force_login(self.staff)
        response = self._report()
        self.assertEqual(response.redirect_chain, [(f"/?batch={self.batch.pk}", 302)])
        self.assertContains(response, "已上报批次 2025 报销批次")
        self.batch.refresh_from_db()
        self.assertIsNotNone(self.batch.submitted_at)
        self.assertEqual(self.batch.submitted_by, self.staff)
        log = self.batch.logs.get()
        self.assertEqual(log.action, "submit")
        self.assertEqual(log.actor, self.staff)
        self.assertContains(response, "已上报")
        self.assertNotContains(response, f"/batches/{self.batch.pk}/report/")
        self.assertNotContains(response, '<td class="drag-handle"')
        self.assertNotContains(response, 'id="new-item-btn"')

    def test_report_rejected_with_pending_items(self):
        Item.objects.create(
            owner=self.student,
            batch=self.batch,
            category=self.category,
            title="待审条目",
            actual_amount=Decimal("1"),
            position=Item.next_position(),
        )
        self.client.force_login(self.staff)
        response = self._report()
        self.assertContains(response, "还有 1 条待审核条目")
        self.batch.refresh_from_db()
        self.assertIsNone(self.batch.submitted_at)
        self.assertFalse(self.batch.logs.exists())

    def test_report_rejected_without_approved_items(self):
        Item.objects.filter(pk=self.item.pk).update(status=Item.STATUS_REJECTED)
        self.client.force_login(self.staff)
        response = self._report()
        self.assertContains(response, "没有已通过条目")
        self.batch.refresh_from_db()
        self.assertIsNone(self.batch.submitted_at)

    def test_self_service_creator_can_report_but_other_member_cannot(self):
        group = Group.objects.create(name="自助组")
        GroupSettings.objects.create(group=group, self_service=True)
        member = User.objects.create_user("member", password="pw", first_name="成员")
        other = User.objects.create_user("other", password="pw", first_name="其他")
        group.user_set.add(member, other)
        batch = Batch.objects.create(name="成员批次", group=group, created_by=member)
        item = Item.objects.create(
            owner=member,
            batch=batch,
            category=self.category,
            title="成员条目",
            actual_amount=Decimal("2"),
            position=Item.next_position(),
            status=Item.STATUS_APPROVED,
        )
        Attachment.objects.create(
            item=item,
            kind=Attachment.KIND_INVOICE,
            file="attachments/i.png",
            invoice_no="INV-MEMBER",
        )
        Attachment.objects.create(item=item, kind=Attachment.KIND_PAYMENT, file="attachments/p.png")
        self.client.force_login(other)
        self.assertEqual(self.client.post(f"/batches/{batch.pk}/report/").status_code, 403)
        self.client.force_login(member)
        self.assertEqual(self._report(batch).status_code, 200)
        batch.refresh_from_db()
        self.assertEqual(batch.submitted_by, member)

    def test_student_forbidden(self):
        self.client.force_login(self.student)
        response = self.client.post(f"/batches/{self.batch.pk}/report/")
        self.assertEqual(response.status_code, 403)
        self.batch.refresh_from_db()
        self.assertIsNone(self.batch.submitted_at)

    def test_withdraw_forbidden_for_student(self):
        self.client.force_login(self.staff)
        self._report()
        self.client.force_login(self.student)
        response = self.client.post(f"/batches/{self.batch.pk}/withdraw/")
        self.assertEqual(response.status_code, 403)
        self.batch.refresh_from_db()
        self.assertIsNotNone(self.batch.submitted_at)
        self.assertFalse(self.batch.logs.filter(action="withdraw").exists())

    def test_unarchive_forbidden_for_student(self):
        self.batch.submitted_at = timezone.now()
        self.batch.archived_at = timezone.now()
        self.batch.save()
        self.client.force_login(self.student)
        response = self.client.post(f"/batches/{self.batch.pk}/unarchive/")
        self.assertEqual(response.status_code, 403)
        self.batch.refresh_from_db()
        self.assertIsNotNone(self.batch.archived_at)
        self.assertFalse(self.batch.logs.filter(action="unarchive").exists())

    def test_withdraw_restores_editable_and_logs(self):
        self.client.force_login(self.staff)
        self._report()
        response = self.client.post(f"/batches/{self.batch.pk}/withdraw/", follow=True)
        self.assertContains(response, "已撤回批次")
        self.batch.refresh_from_db()
        self.assertIsNone(self.batch.submitted_at)
        self.assertIsNone(self.batch.submitted_by)
        self.assertEqual(
            list(self.batch.logs.values_list("action", flat=True)),
            ["withdraw", "submit"],
        )
        response = self.client.post(
            f"/items/{self.item.pk}/field/",
            data=json.dumps({"field": "title", "value": "改回可编辑"}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200)

    def test_withdraw_blocked_after_settlement(self):
        extra = Item.objects.create(
            owner=self.student,
            batch=self.batch,
            category=self.category,
            title="办公用品",
            actual_amount=Decimal("1"),
            position=Item.next_position(),
            status=Item.STATUS_APPROVED,
        )
        Attachment.objects.create(
            item=extra,
            kind=Attachment.KIND_INVOICE,
            file="attachments/i2.png",
            invoice_no="INV-EXTRA",
        )
        Attachment.objects.create(
            item=extra, kind=Attachment.KIND_PAYMENT, file="attachments/p2.png"
        )
        self.client.force_login(self.staff)
        self._report()
        response = self.client.post(
            f"/items/{self.item.pk}/settlement/",
            {"status": "paid", "paid_on": "2026-11-08"},
        )
        self.assertEqual(response.status_code, 200)
        response = self.client.post(f"/batches/{self.batch.pk}/withdraw/", follow=True)
        self.assertContains(response, "已有结算记录")
        self.batch.refresh_from_db()
        self.assertIsNotNone(self.batch.submitted_at)

    def test_unarchive_then_rearchive_after_settlement(self):
        self.client.force_login(self.staff)
        self._report()
        self.client.post(
            f"/items/{self.item.pk}/settlement/",
            {"status": "paid", "paid_on": "2026-11-08"},
        )
        self.batch.refresh_from_db()
        self.assertIsNotNone(self.batch.archived_at)
        response = self.client.post(f"/batches/{self.batch.pk}/unarchive/", follow=True)
        self.assertContains(response, "已解除批次")
        self.batch.refresh_from_db()
        self.assertIsNone(self.batch.archived_at)
        self.assertEqual(self.batch.logs.filter(action="unarchive").count(), 1)
        self.client.post(
            f"/items/{self.item.pk}/settlement/",
            {"status": "paid", "paid_on": "2026-11-09"},
        )
        self.batch.refresh_from_db()
        self.assertIsNotNone(self.batch.archived_at)
        self.assertEqual(self.batch.logs.filter(action="archive").count(), 2)

    def test_get_not_allowed(self):
        self.client.force_login(self.staff)
        response = self.client.get(f"/batches/{self.batch.pk}/report/")
        self.assertEqual(response.status_code, 405)

    def test_missing_batch_returns_404(self):
        self.client.force_login(self.staff)
        response = self.client.post("/batches/999999/report/")
        self.assertEqual(response.status_code, 404)


class SettlementTests(SubmissionTestCase):
    """条目结算：到账、财务退回、不再上报、重新上报与自动归档。"""

    def setUp(self):
        super().setUp()
        self.batch = Batch.objects.create(
            name="202511 已上报批",
            group=self.group,
            submitted_at=timezone.now(),
            submitted_by=self.staff,
        )
        self.item = Item.objects.create(
            owner=self.student,
            batch=self.batch,
            category=self.category,
            title="版面费",
            actual_amount=Decimal("7400"),
            position=Item.next_position(),
            status=Item.STATUS_APPROVED,
        )

    def _settle(self, item=None, **data):
        return self.client.post(f"/items/{(item or self.item).pk}/settlement/", data)

    def _number_attachments(self, item, invoice_no, order_no):
        Attachment.objects.create(
            item=item, kind=Attachment.KIND_INVOICE, invoice_no=invoice_no, amount="10.00"
        )
        Attachment.objects.create(
            item=item, kind=Attachment.KIND_PAYMENT, order_no=order_no, amount="10.00"
        )

    def test_reentry_from_returned_blocked_on_duplicate(self):
        """财务退回条目转回可导出状态前复查单号判重（#168）。"""
        self.client.force_login(self.staff)
        self._number_attachments(self.item, "12345678", ALIPAY_ORDER_NO)
        self.assertEqual(
            self._settle(status=Item.SETTLEMENT_RETURNED, reason="发票有误").status_code, 200
        )
        other_batch = Batch.objects.create(name="另一批", group=self.group)
        other = Item.objects.create(
            owner=self.student_b,
            batch=other_batch,
            category=self.category,
            title="另一批条目",
            actual_amount=Decimal("10"),
            position=Item.next_position(),
            status=Item.STATUS_APPROVED,
        )
        # 此时原条目处于财务退回，不参与判重候选，另一批条目可通过审核
        self._number_attachments(other, "12345678", "20" + "8" * 26)
        self.client.force_login(self.staff)
        response = self._settle(status=Item.SETTLEMENT_UNSETTLED)
        self.assertEqual(response.status_code, 400)
        self.assertIn("无法恢复导出", response.json()["error"])
        self.assertIn(f"条目 #{other.pk}", response.json()["error"])
        self.item.refresh_from_db()
        self.assertEqual(self.item.settlement_status, Item.SETTLEMENT_RETURNED)
        response = self._settle(status=Item.SETTLEMENT_PAID, paid_on="2026-12-01")
        self.assertEqual(response.status_code, 400)
        self.item.refresh_from_db()
        self.assertEqual(self.item.settlement_status, Item.SETTLEMENT_RETURNED)

    def test_reentry_from_returned_allowed_without_duplicate(self):
        self.client.force_login(self.staff)
        self._number_attachments(self.item, "12345678", ALIPAY_ORDER_NO)
        self._settle(status=Item.SETTLEMENT_RETURNED, reason="发票有误")
        other_batch = Batch.objects.create(name="另一批", group=self.group)
        other = Item.objects.create(
            owner=self.student_b,
            batch=other_batch,
            category=self.category,
            title="另一批条目",
            actual_amount=Decimal("10"),
            position=Item.next_position(),
            status=Item.STATUS_APPROVED,
        )
        self._number_attachments(other, "87654321", "20" + "8" * 26)
        self.client.force_login(self.staff)
        response = self._settle(status=Item.SETTLEMENT_UNSETTLED)
        self.assertEqual(response.status_code, 200)
        self.item.refresh_from_db()
        self.assertEqual(self.item.settlement_status, Item.SETTLEMENT_UNSETTLED)

    def test_settlement_group_reentry_blocked_on_duplicate(self):
        """拆分组按同一结算状态整组更新时逐条复查单号判重。"""
        self.client.force_login(self.staff)
        self._number_attachments(self.item, "12345678", ALIPAY_ORDER_NO)
        self._settle(status=Item.SETTLEMENT_RETURNED, reason="发票有误")
        sibling = Item.objects.create(
            owner=self.student,
            batch=self.batch,
            category=self.category,
            title="同批条目",
            actual_amount=Decimal("10"),
            position=Item.next_position(),
            status=Item.STATUS_APPROVED,
        )
        self._number_attachments(sibling, "87654321", "20" + "7" * 26)
        other_batch = Batch.objects.create(name="另一批", group=self.group)
        other = Item.objects.create(
            owner=self.student_b,
            batch=other_batch,
            category=self.category,
            title="另一批条目",
            actual_amount=Decimal("10"),
            position=Item.next_position(),
            status=Item.STATUS_APPROVED,
        )
        self._number_attachments(other, "12345678", "20" + "8" * 26)
        with self.assertRaises(settlement.BatchStateError) as ctx:
            settlement.set_settlement_group(
                [self.item, sibling], Item.SETTLEMENT_UNSETTLED, actor=self.staff
            )
        self.assertIn("无法恢复导出", str(ctx.exception))
        self.item.refresh_from_db()
        sibling.refresh_from_db()
        self.assertEqual(self.item.settlement_status, Item.SETTLEMENT_RETURNED)
        self.assertEqual(sibling.settlement_status, Item.SETTLEMENT_UNSETTLED)

    def test_staff_marks_paid_with_date_and_audit(self):
        self.client.force_login(self.staff)
        response = self._settle(status="paid", paid_on="2026-11-08")
        self.assertEqual(response.status_code, 200)
        self.item.refresh_from_db()
        self.assertEqual(self.item.settlement_status, Item.SETTLEMENT_PAID)
        self.assertEqual(self.item.paid_on.isoformat(), "2026-11-08")
        log = AuditLog.objects.filter(item=self.item, action="update").first()
        self.assertEqual(log.snapshot["settlement_status"], ["unsettled", "paid"])
        self.assertEqual(log.snapshot["paid_on"], ["", "2026-11-08"])

    def test_paid_requires_date(self):
        self.client.force_login(self.staff)
        response = self._settle(status="paid")
        self.assertEqual(response.status_code, 400)
        self.assertIn("到账日期", response.json()["error"])
        self.item.refresh_from_db()
        self.assertEqual(self.item.settlement_status, Item.SETTLEMENT_UNSETTLED)

    def test_returned_requires_reason(self):
        self.client.force_login(self.staff)
        self.assertEqual(self._settle(status="returned").status_code, 400)
        response = self._settle(status="returned", reason="银行卡号错误")
        self.assertEqual(response.status_code, 200)
        self.item.refresh_from_db()
        self.assertEqual(self.item.settlement_status, Item.SETTLEMENT_RETURNED)
        self.assertEqual(self.item.settlement_reason, "银行卡号错误")
        self.assertIsNone(self.item.paid_on)

    def test_returned_item_unlocks_content_but_not_delete(self):
        self.client.force_login(self.staff)
        self._settle(status="returned", reason="金额不对")
        response = self.client.post(
            f"/items/{self.item.pk}/field/",
            data=json.dumps({"field": "actual_amount", "value": "7200.00"}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200)
        self.item.refresh_from_db()
        self.assertEqual(str(self.item.actual_amount), "7200.00")
        # 财务退回条目行内可编辑但不出现删除按钮（上报批次一律不可删）
        board = self.client.get("/", {"batch": self.batch.pk})
        self.assertContains(board, "cell-amount editable")
        self.assertNotContains(board, 'class="danger small row-del"')
        self.assertEqual(self.client.post(f"/items/{self.item.pk}/delete/").status_code, 403)

    def test_returned_item_can_be_reported_again(self):
        self.client.force_login(self.staff)
        self._settle(status="returned", reason="金额不对")
        response = self._settle(status="unsettled")
        self.assertEqual(response.status_code, 200)
        self.item.refresh_from_db()
        self.assertEqual(self.item.settlement_status, Item.SETTLEMENT_UNSETTLED)
        self.assertEqual(self.item.settlement_reason, "")

    def test_owner_can_drop_returned_item(self):
        self.client.force_login(self.staff)
        self._settle(status="returned", reason="财务退回")
        self.client.force_login(self.student)
        response = self._settle(status="dropped", reason="不再申请")
        self.assertEqual(response.status_code, 200)
        self.item.refresh_from_db()
        self.assertEqual(self.item.settlement_status, Item.SETTLEMENT_DROPPED)
        self.assertEqual(self.item.settlement_reason, "不再申请")

    def test_owner_cannot_settle_others_or_confirm_paid(self):
        self.client.force_login(self.staff)
        self._settle(status="returned", reason="财务退回")
        self.client.force_login(self.student_b)
        self.assertEqual(self._settle(status="dropped", reason="越权").status_code, 403)
        self.client.force_login(self.student)
        self.assertEqual(self._settle(status="paid", paid_on="2026-11-08").status_code, 403)

    def test_self_service_creator_resubmits_but_cannot_confirm_paid(self):
        member = User.objects.create_user("creator", password="pw", first_name="建批人")
        self.group.user_set.add(member)
        GroupSettings.objects.create(group=self.group, self_service=True)
        self.batch.created_by = member
        self.batch.save(update_fields=["created_by"])
        self.client.force_login(self.staff)
        self._settle(status="returned", reason="财务退回")
        self.client.force_login(member)
        self.assertEqual(self._settle(status="paid", paid_on="2026-11-08").status_code, 403)
        response = self._settle(status="unsettled")
        self.assertEqual(response.status_code, 200)
        self.item.refresh_from_db()
        self.assertEqual(self.item.settlement_status, Item.SETTLEMENT_UNSETTLED)

    def test_admin_revokes_dropped_to_returned(self):
        Item.objects.create(
            owner=self.student,
            batch=self.batch,
            category=self.category,
            title="另一条",
            actual_amount=Decimal("1"),
            position=Item.next_position(),
            status=Item.STATUS_APPROVED,
        )
        self.client.force_login(self.staff)
        self._settle(status="returned", reason="财务退回")
        self._settle(status="dropped", reason="不再申请")
        response = self._settle(status="returned", reason="撤销不再上报")
        self.assertEqual(response.status_code, 200)
        self.item.refresh_from_db()
        self.assertEqual(self.item.settlement_status, Item.SETTLEMENT_RETURNED)

    def test_last_settlement_auto_archives_and_blocks_updates(self):
        second = Item.objects.create(
            owner=self.student,
            batch=self.batch,
            category=self.category,
            title="办公用品",
            actual_amount=Decimal("1741.60"),
            position=Item.next_position(),
            status=Item.STATUS_APPROVED,
        )
        self.client.force_login(self.staff)
        self._settle(status="paid", paid_on="2026-11-08")
        self.batch.refresh_from_db()
        self.assertIsNone(self.batch.archived_at)
        response = self._settle(second, status="dropped", reason="财务不认")
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["archived"])
        self.batch.refresh_from_db()
        self.assertIsNotNone(self.batch.archived_at)
        self.assertEqual(self.batch.logs.filter(action="archive").count(), 1)
        response = self._settle(status="paid", paid_on="2026-11-09")
        self.assertEqual(response.status_code, 400)
        self.assertIn("已归档", response.json()["error"])

    def test_rejected_items_do_not_block_closure(self):
        Item.objects.create(
            owner=self.student,
            batch=self.batch,
            category=self.category,
            title="审核退回条目",
            actual_amount=Decimal("1"),
            position=Item.next_position(),
            status=Item.STATUS_REJECTED,
        )
        self.client.force_login(self.staff)
        self._settle(status="paid", paid_on="2026-11-08")
        self.batch.refresh_from_db()
        self.assertIsNotNone(self.batch.archived_at)

    def test_board_shows_settlement_badge_and_filter(self):
        second = Item.objects.create(
            owner=self.student,
            batch=self.batch,
            category=self.category,
            title="办公用品",
            actual_amount=Decimal("1741.60"),
            position=Item.next_position(),
            status=Item.STATUS_APPROVED,
        )
        second.settlement_status = Item.SETTLEMENT_RETURNED
        second.settlement_reason = "财务退回"
        second.save()
        self.client.force_login(self.student)
        response = self.client.get("/", {"batch": self.batch.pk, "settlement": "returned"})
        self.assertEqual([row["item"].pk for row in response.context["rows"]], [second.pk])
        self.assertContains(response, "财务退回")

    def test_export_excludes_returned_and_dropped_but_keeps_paid(self):
        paid = self.item
        returned = Item.objects.create(
            owner=self.student,
            batch=self.batch,
            category=self.category,
            title="财务退回条目",
            actual_amount=Decimal("1"),
            position=Item.next_position(),
            status=Item.STATUS_APPROVED,
            settlement_status=Item.SETTLEMENT_RETURNED,
            settlement_reason="退回",
        )
        dropped = Item.objects.create(
            owner=self.student,
            batch=self.batch,
            category=self.category,
            title="不再上报条目",
            actual_amount=Decimal("2"),
            position=Item.next_position(),
            status=Item.STATUS_APPROVED,
            settlement_status=Item.SETTLEMENT_DROPPED,
            settlement_reason="不报了",
        )
        paid.settlement_status = Item.SETTLEMENT_PAID
        paid.paid_on = timezone.localdate()
        paid.save()
        self.client.force_login(self.staff)
        response = self.client.get("/export/excel/", {"batch": self.batch.pk})
        sheet = load_workbook(BytesIO(response.content)).active
        titles = [sheet.cell(row=r, column=2).value for r in range(2, sheet.max_row + 1)]
        self.assertIn("版面费", titles)
        self.assertNotIn(returned.title, titles)
        self.assertNotIn(dropped.title, titles)


class BulkSettlementTests(SubmissionTestCase):
    """批量结算：同一批条目整批校验，共享写入与一次自动归档。"""

    url = "/items/bulk-settlement/"

    def setUp(self):
        super().setUp()
        self.batch = Batch.objects.create(
            name="202512 已上报批",
            group=self.group,
            submitted_at=timezone.now(),
            submitted_by=self.staff,
        )
        self.first = self._bulk_item("版面费")
        self.second = self._bulk_item("办公用品")

    def _bulk_item(self, title, **overrides):
        values = {
            "owner": self.student,
            "payer_name": "张三",
            "uploaded_by": self.student,
            "batch": self.batch,
            "category": self.category,
            "title": title,
            "actual_amount": Decimal("10.00"),
            "position": Item.next_position(),
            "status": Item.STATUS_APPROVED,
        }
        values.update(overrides)
        return Item.objects.create(**values)

    def _bulk(self, payload):
        return self.client.post(self.url, data=json.dumps(payload), content_type="application/json")

    def _number_attachments(self, item, invoice_no, order_no):
        Attachment.objects.create(
            item=item, kind=Attachment.KIND_INVOICE, invoice_no=invoice_no, amount="10.00"
        )
        Attachment.objects.create(
            item=item, kind=Attachment.KIND_PAYMENT, order_no=order_no, amount="10.00"
        )

    def test_paid_requires_valid_date_without_writes(self):
        self.client.force_login(self.staff)
        missing = self._bulk(
            {
                "ids": [self.first.pk, self.second.pk],
                "status": Item.SETTLEMENT_PAID,
            }
        )
        self.assertEqual(missing.status_code, 400)
        self.assertIn("到账日期", missing.json()["error"])
        invalid = self._bulk(
            {
                "ids": [self.first.pk, self.second.pk],
                "status": Item.SETTLEMENT_PAID,
                "paid_on": "2026-13-40",
            }
        )
        self.assertEqual(invalid.status_code, 400)
        self.assertIn("格式无效", invalid.json()["error"])
        for item in (self.first, self.second):
            item.refresh_from_db()
            self.assertEqual(item.settlement_status, Item.SETTLEMENT_UNSETTLED)
            self.assertIsNone(item.paid_on)

    def test_returned_and_dropped_require_reason_with_length_limit(self):
        self.client.force_login(self.staff)
        missing = self._bulk(
            {
                "ids": [self.first.pk],
                "status": Item.SETTLEMENT_RETURNED,
                "reason": "   ",
            }
        )
        self.assertEqual(missing.status_code, 400)
        self.assertIn("须填写原因", missing.json()["error"])
        too_long = self._bulk(
            {
                "ids": [self.first.pk],
                "status": Item.SETTLEMENT_DROPPED,
                "reason": "不" * 201,
            }
        )
        self.assertEqual(too_long.status_code, 400)
        self.assertIn("最多 200 字", too_long.json()["error"])
        invalid_status = self._bulk({"ids": [self.first.pk], "status": "unknown", "reason": "原因"})
        self.assertEqual(invalid_status.status_code, 400)
        self.assertIn("结算状态无效", invalid_status.json()["error"])
        for item in (self.first, self.second):
            item.refresh_from_db()
            self.assertEqual(item.settlement_status, Item.SETTLEMENT_UNSETTLED)
            self.assertEqual(item.settlement_reason, "")

    def test_pending_item_rejects_whole_selection(self):
        pending = self._bulk_item("待审核", status=Item.STATUS_PENDING)
        self.client.force_login(self.staff)
        response = self._bulk(
            {
                "ids": [self.first.pk, pending.pk],
                "status": Item.SETTLEMENT_PAID,
                "paid_on": "2026-12-01",
            }
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("只有已通过条目参与结算", response.json()["error"])
        for item in (self.first, pending):
            item.refresh_from_db()
            self.assertEqual(item.settlement_status, Item.SETTLEMENT_UNSETTLED)
        self.batch.refresh_from_db()
        self.assertIsNone(self.batch.archived_at)

    def test_unauthorized_item_rejects_whole_selection(self):
        for item in (self.first, self.second):
            item.settlement_status = Item.SETTLEMENT_RETURNED
            item.settlement_reason = "财务退回"
            item.save(update_fields=["settlement_status", "settlement_reason"])
        self.second.uploaded_by = self.student_b
        self.second.save(update_fields=["uploaded_by"])
        self.client.force_login(self.student)
        response = self._bulk(
            {
                "ids": [self.first.pk, self.second.pk],
                "status": Item.SETTLEMENT_DROPPED,
                "reason": "不再申请",
            }
        )
        self.assertEqual(response.status_code, 403)
        for item in (self.first, self.second):
            item.refresh_from_db()
            self.assertEqual(item.settlement_status, Item.SETTLEMENT_RETURNED)
        self.batch.refresh_from_db()
        self.assertIsNone(self.batch.archived_at)

    def test_duplicate_reentry_rejects_whole_selection_without_partial_write(self):
        for item in (self.first, self.second):
            item.settlement_status = Item.SETTLEMENT_RETURNED
            item.settlement_reason = "财务退回"
            item.save(update_fields=["settlement_status", "settlement_reason"])
        self._number_attachments(self.first, "12345678", "20" + "8" * 26)
        other_batch = Batch.objects.create(name="另一批", group=self.group)
        other = self._bulk_item("另一批条目", batch=other_batch)
        self._number_attachments(other, "12345678", "20" + "9" * 26)
        item_pks = [self.first.pk, self.second.pk]
        before_updates = AuditLog.objects.filter(item_pk__in=item_pks, action="update").count()
        self.client.force_login(self.staff)
        response = self._bulk({"ids": item_pks, "status": Item.SETTLEMENT_UNSETTLED})
        self.assertEqual(response.status_code, 400)
        self.assertIn("无法恢复导出", response.json()["error"])
        for item in (self.first, self.second):
            item.refresh_from_db()
            self.assertEqual(item.settlement_status, Item.SETTLEMENT_RETURNED)
            self.assertIsNone(item.paid_on)
        self.assertEqual(
            AuditLog.objects.filter(item_pk__in=item_pks, action="update").count(),
            before_updates,
        )

    def test_archived_and_unsubmitted_batches_reject_bulk_settlement(self):
        self.client.force_login(self.staff)
        self.batch.archived_at = timezone.now()
        self.batch.save(update_fields=["archived_at"])
        archived = self._bulk(
            {
                "ids": [self.first.pk, self.second.pk],
                "status": Item.SETTLEMENT_PAID,
                "paid_on": "2026-12-01",
            }
        )
        self.assertEqual(archived.status_code, 400)
        self.assertIn("已归档", archived.json()["error"])
        draft_batch = Batch.objects.create(name="未上报批", group=self.group)
        draft = self._bulk_item("未上报条目", batch=draft_batch)
        unsubmitted = self._bulk(
            {
                "ids": [draft.pk],
                "status": Item.SETTLEMENT_PAID,
                "paid_on": "2026-12-01",
            }
        )
        self.assertEqual(unsubmitted.status_code, 400)
        self.assertIn("尚未上报", unsubmitted.json()["error"])
        for item in (self.first, self.second, draft):
            item.refresh_from_db()
            self.assertEqual(item.settlement_status, Item.SETTLEMENT_UNSETTLED)

    def test_cross_batch_and_missing_item_reject_whole_selection(self):
        other_batch = Batch.objects.create(
            name="另一已上报批",
            group=self.group,
            submitted_at=timezone.now(),
            submitted_by=self.staff,
        )
        other = self._bulk_item("别批条目", batch=other_batch)
        self.client.force_login(self.staff)
        crossed = self._bulk(
            {
                "ids": [self.first.pk, other.pk],
                "status": Item.SETTLEMENT_PAID,
                "paid_on": "2026-12-01",
            }
        )
        self.assertEqual(crossed.status_code, 400)
        self.assertIn("同一批次", crossed.json()["error"])
        missing = self._bulk(
            {
                "ids": [self.first.pk, 999999],
                "status": Item.SETTLEMENT_PAID,
                "paid_on": "2026-12-01",
            }
        )
        self.assertEqual(missing.status_code, 400)
        self.assertIn("不存在", missing.json()["error"])
        for item in (self.first, other):
            item.refresh_from_db()
            self.assertEqual(item.settlement_status, Item.SETTLEMENT_UNSETTLED)

    def test_reentry_allows_shared_payment_group_payment_number(self):
        for item in (self.first, self.second):
            item.settlement_status = Item.SETTLEMENT_RETURNED
            item.settlement_reason = "财务退回"
            item.shared_payment_group = "pay-reentry"
            item.save(
                update_fields=["settlement_status", "settlement_reason", "shared_payment_group"]
            )
        self._number_attachments(self.first, "12345678", "20" + "8" * 26)
        self._number_attachments(self.second, "87654321", "20" + "8" * 26)
        self.client.force_login(self.staff)
        response = self._bulk(
            {"ids": [self.first.pk, self.second.pk], "status": Item.SETTLEMENT_UNSETTLED}
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json(), {"ok": True, "updated": 2, "archived": False})
        for item in (self.first, self.second):
            item.refresh_from_db()
            self.assertEqual(item.settlement_status, Item.SETTLEMENT_UNSETTLED)

    def test_split_group_selection_updates_whole_group_and_archives_once(self):
        for item in (self.first, self.second):
            item.split_group = "split-bulk"
            item.save(update_fields=["split_group"])
        self.client.force_login(self.staff)
        response = self._bulk(
            {
                "ids": [self.first.pk],
                "status": Item.SETTLEMENT_PAID,
                "paid_on": "2026-12-01",
            }
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json(), {"ok": True, "updated": 2, "archived": True})
        for item in (self.first, self.second):
            item.refresh_from_db()
            self.assertEqual(item.settlement_status, Item.SETTLEMENT_PAID)
            self.assertEqual(item.paid_on.isoformat(), "2026-12-01")
        self.batch.refresh_from_db()
        self.assertIsNotNone(self.batch.archived_at)
        self.assertEqual(self.batch.logs.filter(action="archive").count(), 1)

    def test_split_group_pending_sibling_rejects_whole_selection(self):
        self.first.split_group = "split-bulk"
        self.first.save(update_fields=["split_group"])
        self.second.split_group = "split-bulk"
        self.second.status = Item.STATUS_PENDING
        self.second.save(update_fields=["split_group", "status"])
        self.client.force_login(self.staff)
        response = self._bulk(
            {
                "ids": [self.first.pk],
                "status": Item.SETTLEMENT_PAID,
                "paid_on": "2026-12-01",
            }
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("只有已通过条目参与结算", response.json()["error"])
        self.first.refresh_from_db()
        self.second.refresh_from_db()
        self.assertEqual(self.first.settlement_status, Item.SETTLEMENT_UNSETTLED)
        self.assertEqual(self.second.settlement_status, Item.SETTLEMENT_UNSETTLED)
        self.batch.refresh_from_db()
        self.assertIsNone(self.batch.archived_at)

    def test_shared_payment_group_does_not_settle_unselected_sibling(self):
        for item in (self.first, self.second):
            item.shared_payment_group = "pay-bulk"
            item.save(update_fields=["shared_payment_group"])
        self.client.force_login(self.staff)
        response = self._bulk(
            {
                "ids": [self.first.pk],
                "status": Item.SETTLEMENT_PAID,
                "paid_on": "2026-12-01",
            }
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json(), {"ok": True, "updated": 1, "archived": False})
        self.first.refresh_from_db()
        self.second.refresh_from_db()
        self.assertEqual(self.first.settlement_status, Item.SETTLEMENT_PAID)
        self.assertEqual(self.second.settlement_status, Item.SETTLEMENT_UNSETTLED)
        self.batch.refresh_from_db()
        self.assertIsNone(self.batch.archived_at)

    def test_bulk_settlement_does_not_archive_until_last_item_settled(self):
        self.client.force_login(self.staff)
        first = self._bulk(
            {
                "ids": [self.first.pk],
                "status": Item.SETTLEMENT_PAID,
                "paid_on": "2026-12-01",
            }
        )
        self.assertEqual(first.status_code, 200, first.content)
        self.assertFalse(first.json()["archived"])
        self.batch.refresh_from_db()
        self.assertIsNone(self.batch.archived_at)
        second = self._bulk(
            {"ids": [self.second.pk], "status": Item.SETTLEMENT_DROPPED, "reason": "不再申请"}
        )
        self.assertEqual(second.status_code, 200, second.content)
        self.assertTrue(second.json()["archived"])
        self.batch.refresh_from_db()
        self.assertIsNotNone(self.batch.archived_at)
        self.assertEqual(self.batch.logs.filter(action="archive").count(), 1)

    def test_reentry_rejects_duplicates_among_selected_items_without_writes(self):
        for item in (self.first, self.second):
            item.settlement_status = Item.SETTLEMENT_RETURNED
            item.settlement_reason = "财务退回"
            item.save(update_fields=["settlement_status", "settlement_reason"])
        self._number_attachments(self.first, "12345678", "20" + "8" * 26)
        self._number_attachments(self.second, "12345678", "20" + "9" * 26)
        item_pks = [self.first.pk, self.second.pk]
        before_updates = AuditLog.objects.filter(item_pk__in=item_pks, action="update").count()
        self.client.force_login(self.staff)
        response = self._bulk({"ids": item_pks, "status": Item.SETTLEMENT_UNSETTLED})
        self.assertEqual(response.status_code, 400)
        self.assertIn("无法恢复导出", response.json()["error"])
        for item in (self.first, self.second):
            item.refresh_from_db()
            self.assertEqual(item.settlement_status, Item.SETTLEMENT_RETURNED)
        self.assertEqual(
            AuditLog.objects.filter(item_pk__in=item_pks, action="update").count(),
            before_updates,
        )

    def test_board_offers_checkboxes_and_bulk_settlement_for_settleable_rows(self):
        pending = self._bulk_item("待审核", status=Item.STATUS_PENDING)
        self.client.force_login(self.staff)
        response = self.client.get("/", {"batch": self.batch.pk})
        rows = {row["item"].pk: row for row in response.context["rows"]}
        for item in (self.first, self.second):
            self.assertTrue(rows[item.pk]["settleable"])
            self.assertTrue(rows[item.pk]["selectable"])
        self.assertFalse(rows[pending.pk]["settleable"])
        self.assertFalse(rows[pending.pk]["selectable"])
        self.assertEqual(response.context["settleable_count"], 2)
        self.assertContains(response, 'id="bulk-settlement"')
        self.assertContains(response, 'data-settleable="1"', count=2)
        self.assertContains(response, 'class="row-select"', count=2)

    def test_board_hides_bulk_settlement_outside_submitted_unarchived_batches(self):
        draft_batch = Batch.objects.create(name="未上报批", group=self.group)
        draft = self._bulk_item("未上报条目", batch=draft_batch)
        self.client.force_login(self.staff)
        unsubmitted = self.client.get("/", {"batch": draft_batch.pk})
        draft_row = next(row for row in unsubmitted.context["rows"] if row["item"].pk == draft.pk)
        self.assertFalse(draft_row["settleable"])
        self.assertNotContains(unsubmitted, 'id="bulk-settlement"')
        self.batch.archived_at = timezone.now()
        self.batch.save(update_fields=["archived_at"])
        archived = self.client.get("/", {"batch": self.batch.pk})
        self.assertNotContains(archived, 'id="bulk-settlement"')
        self.assertNotContains(archived, 'class="row-select"')

    def test_board_select_all_scope_follows_filtered_rows(self):
        self.first.settlement_status = Item.SETTLEMENT_RETURNED
        self.first.settlement_reason = "财务退回"
        self.first.save(update_fields=["settlement_status", "settlement_reason"])
        self.second.settlement_status = Item.SETTLEMENT_PAID
        self.second.paid_on = date(2026, 12, 1)
        self.second.save(update_fields=["settlement_status", "paid_on"])
        self.client.force_login(self.staff)
        response = self.client.get(
            "/", {"batch": self.batch.pk, "settlement": Item.SETTLEMENT_RETURNED}
        )
        self.assertEqual([row["item"].pk for row in response.context["rows"]], [self.first.pk])
        self.assertEqual(response.context["selectable_count"], 1)
        self.assertEqual(response.context["settleable_count"], 1)
        self.assertContains(response, 'class="row-select"', count=1)
        self.assertContains(response, 'id="select-all"')

    def test_non_admin_board_selects_returned_items_they_can_settle(self):
        self.first.settlement_status = Item.SETTLEMENT_RETURNED
        self.first.settlement_reason = "财务退回"
        self.first.save(update_fields=["settlement_status", "settlement_reason"])
        self.second.settlement_status = Item.SETTLEMENT_PAID
        self.second.paid_on = date(2026, 12, 1)
        self.second.save(update_fields=["settlement_status", "paid_on"])
        self.client.force_login(self.student)
        response = self.client.get("/", {"batch": self.batch.pk})
        rows = {row["item"].pk: row for row in response.context["rows"]}
        self.assertTrue(rows[self.first.pk]["settleable"])
        self.assertTrue(rows[self.first.pk]["selectable"])
        self.assertFalse(rows[self.first.pk]["can_settle"])
        self.assertFalse(rows[self.second.pk]["settleable"])
        self.assertContains(response, 'id="bulk-settlement"')
        self.assertContains(response, 'class="row-select"', count=1)

    def test_non_staff_cannot_bulk_mark_paid_or_returned(self):
        self.client.force_login(self.student)
        paid = self._bulk(
            {
                "ids": [self.first.pk, self.second.pk],
                "status": Item.SETTLEMENT_PAID,
                "paid_on": "2026-12-01",
            }
        )
        self.assertEqual(paid.status_code, 403)
        returned = self._bulk(
            {
                "ids": [self.first.pk, self.second.pk],
                "status": Item.SETTLEMENT_RETURNED,
                "reason": "财务退回",
            }
        )
        self.assertEqual(returned.status_code, 403)
        for item in (self.first, self.second):
            item.refresh_from_db()
            self.assertEqual(item.settlement_status, Item.SETTLEMENT_UNSETTLED)
        self.assertFalse(
            AuditLog.objects.filter(
                item_pk__in=[self.first.pk, self.second.pk], action="update"
            ).exists()
        )

    def test_uploader_can_bulk_drop_own_returned_items(self):
        for item in (self.first, self.second):
            item.settlement_status = Item.SETTLEMENT_RETURNED
            item.settlement_reason = "财务退回"
            item.save(update_fields=["settlement_status", "settlement_reason"])
        self.client.force_login(self.student)
        response = self._bulk(
            {
                "ids": [self.first.pk, self.second.pk],
                "status": Item.SETTLEMENT_DROPPED,
                "reason": "不再申请",
            }
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json(), {"ok": True, "updated": 2, "archived": True})
        for item in (self.first, self.second):
            item.refresh_from_db()
            self.assertEqual(item.settlement_status, Item.SETTLEMENT_DROPPED)
            self.assertEqual(item.settlement_reason, "不再申请")

    def test_self_service_creator_can_bulk_reset_returned_items(self):
        member = User.objects.create_user("creator22", password="pw", first_name="建批人")
        self.group.user_set.add(member)
        GroupSettings.objects.create(group=self.group, self_service=True)
        self.batch.created_by = member
        self.batch.save(update_fields=["created_by"])
        for item in (self.first, self.second):
            item.settlement_status = Item.SETTLEMENT_RETURNED
            item.settlement_reason = "财务退回"
            item.save(update_fields=["settlement_status", "settlement_reason"])
        self.client.force_login(member)
        paid = self._bulk(
            {
                "ids": [self.first.pk],
                "status": Item.SETTLEMENT_PAID,
                "paid_on": "2026-12-01",
            }
        )
        self.assertEqual(paid.status_code, 403)
        response = self._bulk(
            {"ids": [self.first.pk, self.second.pk], "status": Item.SETTLEMENT_UNSETTLED}
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json(), {"ok": True, "updated": 2, "archived": False})
        for item in (self.first, self.second):
            item.refresh_from_db()
            self.assertEqual(item.settlement_status, Item.SETTLEMENT_UNSETTLED)
            self.assertEqual(item.settlement_reason, "")

    def test_bulk_paid_updates_selected_items_logs_and_archives_once(self):
        self.client.force_login(self.staff)
        response = self._bulk(
            {
                "ids": [self.first.pk, self.second.pk],
                "status": Item.SETTLEMENT_PAID,
                "paid_on": "2026-12-01",
            }
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json(), {"ok": True, "updated": 2, "archived": True})
        for item in (self.first, self.second):
            item.refresh_from_db()
            self.assertEqual(item.settlement_status, Item.SETTLEMENT_PAID)
            self.assertEqual(item.paid_on.isoformat(), "2026-12-01")
            log = AuditLog.objects.filter(item=item, action="update").first()
            self.assertEqual(log.snapshot["settlement_status"], ["unsettled", "paid"])
            self.assertEqual(log.snapshot["paid_on"], ["", "2026-12-01"])
        self.batch.refresh_from_db()
        self.assertIsNotNone(self.batch.archived_at)
        self.assertEqual(self.batch.logs.filter(action="archive").count(), 1)


@override_settings(DEEPSEEK_API_KEY="test-key")
class ImportBatchCommandTests(SubmissionTestCase):
    def setUp(self):
        super().setUp()
        self.root = User.objects.create_user("root", password="pw", is_superuser=True)

    def call(self, directory, *args):
        out = StringIO()
        call_command("import_batch", str(directory), *args, stdout=out)
        return out.getvalue()

    def _write(self, tmp, person, files):
        directory = Path(tmp) / person if person else Path(tmp)
        directory.mkdir(parents=True, exist_ok=True)
        paths = []
        for name in files:
            path = directory / name
            path.write_bytes(PNG_1X1)
            paths.append(path)
        return paths

    def test_person_dir_creates_pending_item(self):
        with tempfile.TemporaryDirectory() as tmp:
            self._write(tmp, "张三", ["invoice.jpg", "payment.jpg"])
            with mock.patch("core.vision.detect") as detect:
                detect.side_effect = [
                    {
                        "kind": "invoice",
                        "invoice_amount": 100,
                        "invoice_no": "INV1",
                        "items_summary": "移动硬盘",
                    },
                    {"kind": "payment", "amount": 100, "order_no": ALIPAY_ORDER_NO},
                ]
                with mock.patch(
                    "core.vision.field_suggest",
                    return_value={
                        "suggestions": [{"title": "硬盘", "category_id": self.category.pk}]
                    },
                ):
                    out = self.call(tmp, "--batch", "导入测试批")
        batch = Batch.objects.get(name="导入测试批")
        item = Item.objects.get()
        self.assertEqual(item.owner, self.student)  # 人名张三按 first_name 匹配
        self.assertEqual(item.status, Item.STATUS_PENDING)
        self.assertEqual(item.batch, batch)
        self.assertEqual(item.title, "硬盘")
        self.assertEqual(str(item.actual_amount), "100.00")
        self.assertEqual(item.attachments.count(), 2)
        self.assertIn("建条 1 条", out)

    def test_fallback_title_cleans_invoice_summary(self):
        """AI 没给明细时，兜底取发票摘要并清理星号品类前缀。"""
        with tempfile.TemporaryDirectory() as tmp:
            self._write(tmp, "张三", ["invoice.jpg", "payment.jpg"])
            with mock.patch("core.vision.detect") as detect:
                detect.side_effect = [
                    {
                        "kind": "invoice",
                        "invoice_amount": 100,
                        "items_summary": "*日用杂品*绝缘胶带、*软饮料*宝矿力",
                    },
                    {"kind": "payment", "amount": 100, "order_no": ALIPAY_ORDER_NO},
                ]
                with mock.patch("core.vision.field_suggest", return_value={"suggestions": []}):
                    self.call(tmp, "--batch", "导入测试批")
        self.assertEqual(Item.objects.get().title, "绝缘胶带、宝矿力")

    def test_fallback_title_keeps_whole_segments_under_limit(self):
        """兜底超长摘要在分隔符处收拢，不用 [:50] 截断在词中间。"""
        summary = (
            "卫星遥感图像解译/高分辨率对地观测和商业遥感权威专著技术体系自主卫星对地观测/"
            "成像卫星学习型双层任务规划理论/对地观测卫星任务规划与调度技术/"
            "面向卫星任务调度的智能方法与技术/遥感成像卫星在轨实时处理技术"
        )
        with tempfile.TemporaryDirectory() as tmp:
            self._write(tmp, "张三", ["invoice.jpg", "payment.jpg"])
            with mock.patch("core.vision.detect") as detect:
                detect.side_effect = [
                    {"kind": "invoice", "invoice_amount": 100, "items_summary": summary},
                    {"kind": "payment", "amount": 100, "order_no": ALIPAY_ORDER_NO},
                ]
                with mock.patch("core.vision.field_suggest", return_value={"suggestions": []}):
                    self.call(tmp, "--batch", "导入测试批")
        title = Item.objects.get().title
        self.assertLessEqual(len(title), 40)
        self.assertTrue(title.endswith("等 6 件"))

    def test_unknown_person_falls_back_to_executor(self):
        root = self.root
        with tempfile.TemporaryDirectory() as tmp:
            self._write(tmp, "王五", ["invoice.jpg", "payment.jpg"])
            with mock.patch("core.vision.detect") as detect:
                detect.side_effect = [
                    {"kind": "invoice", "invoice_amount": 50},
                    {"kind": "payment", "amount": 50, "order_no": ALIPAY_ORDER_NO},
                ]
                with mock.patch("core.vision.field_suggest", return_value={"suggestions": []}):
                    out = self.call(tmp, "--batch", "导入测试批")
        item = Item.objects.get()
        self.assertEqual(item.owner, root)
        self.assertIn("人名 王五 无匹配账号", out)
        self.assertIn("归执行者 root", out)

    def test_missing_category_suggestion_falls_back_to_misc_category(self):
        """类别建议无效时优先回退“其他”，即使它不是类别表的第一行。"""
        other = Category.objects.create(name="其他", order=20)
        with tempfile.TemporaryDirectory() as tmp:
            self._write(tmp, "张三", ["invoice.jpg", "payment.jpg"])
            with mock.patch("core.vision.detect") as detect:
                detect.side_effect = [
                    {"kind": "invoice", "invoice_amount": 50},
                    {"kind": "payment", "amount": 50, "order_no": ALIPAY_ORDER_NO},
                ]
                with mock.patch("core.vision.field_suggest", return_value={"suggestions": []}):
                    out = self.call(tmp, "--batch", "回退测试批")
        item = Item.objects.get()
        self.assertEqual(item.category, other)
        self.assertIn("回退其他类别", out)

    def test_unrecognized_type_reported_as_detect_failure(self):
        """模型判不出类型的文件按识别失败报告，不进入配对。"""
        with tempfile.TemporaryDirectory() as tmp:
            self._write(tmp, "张三", ["scan.jpg"])
            with mock.patch("core.vision.detect", return_value={"kind": "unknown"}):
                out = self.call(tmp, "--batch", "导入测试批")
        self.assertEqual(Item.objects.count(), 0)
        self.assertIn("识别成功 0 张，识别失败 1 张", out)

    def test_single_sided_file_reported_not_created(self):
        with tempfile.TemporaryDirectory() as tmp:
            self._write(tmp, None, ["01 论文录用通知.pdf"])
            with mock.patch(
                "core.vision.detect", return_value={"kind": "invoice", "invoice_amount": 200}
            ):
                out = self.call(tmp, "--batch", "导入测试批")
        self.assertEqual(Item.objects.count(), 0)
        self.assertIn("找不到对应支付记录", out)
        self.assertIn("未成条目", out)

    def test_negative_amount_file_reported_not_created(self):
        """识别出负数金额的文件按识别失败报告，导入不中断、不建条目。"""
        with tempfile.TemporaryDirectory() as tmp:
            self._write(tmp, "张三", ["invoice.jpg", "payment.jpg"])
            with mock.patch("core.vision.detect") as detect:
                detect.side_effect = [
                    {"kind": "invoice", "invoice_amount": -5},
                    {"kind": "payment", "amount": 100},
                ]
                out = self.call(tmp, "--batch", "导入测试批")
        self.assertEqual(Item.objects.count(), 0)
        self.assertIn("识别金额为负", out)
        self.assertIn("找不到对应发票", out)

    def test_missing_amount_attachments_do_not_break_import(self):
        """附件识别不到金额时导入不崩溃，无法配对的按未成条目报告。"""
        with tempfile.TemporaryDirectory() as tmp:
            self._write(tmp, "张三", ["invoice.jpg", "payment.jpg"])
            with mock.patch("core.vision.detect") as detect:
                detect.side_effect = [
                    {"kind": "invoice", "invoice_amount": 100},
                    {"kind": "payment"},
                ]
                with mock.patch(
                    "core.vision.group_suggest", return_value={"groups": [], "attach": []}
                ):
                    out = self.call(tmp, "--batch", "导入测试批")
        self.assertEqual(Item.objects.count(), 0)
        self.assertIn("payment.jpg", out)

    def test_model_can_attach_support_during_import(self):
        """导入命令保留证明材料的模型成组通道：规则配不上的材料随组落库。"""
        with tempfile.TemporaryDirectory() as tmp:
            self._write(tmp, "张三", ["invoice.jpg", "payment.jpg", "flow.jpg"])
            with mock.patch("core.vision.detect") as detect:
                detect.side_effect = [
                    {"kind": "invoice", "invoice_amount": 100, "items_summary": "测试材料"},
                    {"kind": "payment", "amount": 110},
                    {
                        "kind": "support",
                        "amount": 1096.50,
                        "items_summary": "腾讯云充值 1096.50 元",
                    },
                ]
                with (
                    mock.patch(
                        "core.vision.group_suggest",
                        side_effect=lambda records, **kwargs: {
                            "groups": [[record["id"] for record in records]],
                            "attach": [],
                        },
                    ) as group_suggest,
                    mock.patch("core.vision.field_suggest", return_value={"suggestions": []}),
                ):
                    self.call(tmp, "--batch", "导入测试批")
        item = Item.objects.get()
        self.assertEqual(item.attachments.count(), 3)
        self.assertTrue(item.attachments.filter(kind=Attachment.KIND_SUPPORT).exists())
        self.assertIn("support", {record["kind"] for record in group_suggest.call_args[0][0]})

    def test_multiple_groups_require_group_argument(self):
        Group.objects.create(name="乙组")
        with (
            tempfile.TemporaryDirectory() as tmp,
            self.assertRaisesMessage(CommandError, "--group"),
        ):
            self.call(tmp)

    def test_group_argument_creates_batch_in_group(self):
        group = Group.objects.create(name="乙组")
        with tempfile.TemporaryDirectory() as tmp:
            self._write(tmp, "张三", ["invoice.jpg", "payment.jpg"])
            with mock.patch("core.vision.detect") as detect:
                detect.side_effect = [
                    {"kind": "invoice", "invoice_amount": 100},
                    {"kind": "payment", "amount": 100, "order_no": ALIPAY_ORDER_NO},
                ]
                with mock.patch("core.vision.field_suggest", return_value={"suggestions": []}):
                    out = self.call(tmp, "--batch", "导入测试批", "--group", "乙组")
        batch = Batch.objects.get(name="导入测试批")
        self.assertEqual(batch.group, group)
        self.assertIn("乙组", out)

    def test_dry_run_creates_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            self._write(tmp, "张三", ["invoice.jpg", "payment.jpg"])
            with mock.patch("core.vision.detect") as detect:
                detect.side_effect = [
                    {"kind": "invoice", "invoice_amount": 100},
                    {"kind": "payment", "amount": 100, "order_no": ALIPAY_ORDER_NO},
                ]
                with mock.patch("core.vision.field_suggest", return_value={"suggestions": []}):
                    out = self.call(tmp, "--batch", "导入测试批", "--dry-run")
        self.assertEqual(Item.objects.count(), 0)
        self.assertFalse(Batch.objects.filter(name="导入测试批").exists())
        self.assertIn("DRY-RUN 未落库", out)


class ExportFormulaSafetyTests(SubmissionTestCase):
    """导出 Excel 的用户文本一律写成文本单元格，防公式注入。"""

    def test_title_starting_with_equals_is_not_a_formula(self):
        item = Item.objects.create(
            owner=self.student,
            title='=HYPERLINK("http://evil","点我")',
            category=self.category,
            batch=self.batch,
            actual_amount="1.00",
            position=1,
            status=Item.STATUS_APPROVED,
        )
        self.client.force_login(self.staff)
        response = self.client.get("/export/excel/", {"batch": self.batch.pk})
        sheet = load_workbook(BytesIO(response.content)).active
        cell = sheet.cell(row=2, column=2)
        self.assertEqual(cell.data_type, "s")
        self.assertTrue(str(cell.value).startswith("="))
        self.assertIsNotNone(item)


class RobustInputTests(SubmissionTestCase):
    """行内接口对非法输入返回 400，不抛 500。"""

    def test_field_update_non_dict_json_is_400(self):
        item = self._create_item(self.student)
        self.client.force_login(self.student)
        response = self.client.post(
            f"/items/{item.pk}/field/", "[]", content_type="application/json"
        )
        self.assertEqual(response.status_code, 400)

    def test_field_update_bad_category_value_is_400(self):
        item = self._create_item(self.student)
        self.client.force_login(self.student)
        for bad in ("abc", "[1]", "0", "-3"):
            response = self.client.post(
                f"/items/{item.pk}/field/",
                json.dumps({"field": "category", "value": bad}),
                content_type="application/json",
            )
            self.assertEqual(response.status_code, 400, bad)
            self.assertIn("类别无效", response.json()["error"])

    def test_field_update_bad_owner_value_is_400(self):
        item = self._create_item(self.student)
        self.client.force_login(self.staff)
        response = self.client.post(
            f"/items/{item.pk}/field/",
            json.dumps({"field": "owner", "value": "abc"}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("付款人无效", response.json()["error"])

    def test_reorder_bad_category_value_is_400(self):
        item = self._create_item(self.student)
        self.client.force_login(self.staff)
        response = self.client.post(
            "/items/reorder/",
            json.dumps({"category": "abc", "order": [item.pk]}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 400)

    def test_reorder_non_dict_json_is_400(self):
        self.client.force_login(self.staff)
        response = self.client.post("/items/reorder/", "null", content_type="application/json")
        self.assertEqual(response.status_code, 400)

    def test_prefill_kind_error_lists_all_kinds(self):
        self.client.force_login(self.student)
        response = self.client.post(
            "/items/prefill/", {"file": _png_upload("a.png"), "kind": "bad"}
        )
        self.assertEqual(response.status_code, 400)
        message = response.json()["error"]
        for kind in ("invoice", "payment", "refund", "support"):
            self.assertIn(kind, message)


class DraftCheckTests(SubmissionTestCase):
    """规则本体走服务端核对接口（core/validation.py）。"""

    def test_item_draft_check_returns_server_warnings(self):
        self.client.force_login(self.student)
        response = self.client.post(
            "/items/draft-check/",
            json.dumps(
                {
                    "actual_amount": "5.00",
                    "invoice_amount": "10.00",
                    "attachments": [
                        {"kind": "payment", "amount": "5.00", "order_no": "bad"},
                        {"kind": "invoice", "amount": "10.00"},
                    ],
                }
            ),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200)
        warnings = response.json()["warnings"]
        self.assertTrue(any("平台单号格式不符" in w for w in warnings))

    def test_adjustment_explains_invoice_gap(self):
        self.client.force_login(self.student)
        base = {
            "actual_amount": "696.95",
            "invoice_amount": "718.00",
            "attachments": [
                {"kind": "invoice", "amount": "718.00"},
                {"kind": "payment", "amount": "696.95", "order_no": ALIPAY_ORDER_NO},
            ],
        }
        response = self.client.post(
            "/items/draft-check/", json.dumps(base), content_type="application/json"
        )
        self.assertTrue(any("差额" in w for w in response.json()["warnings"]))
        base["adjustments"] = [{"kind": "discount", "amount": "21.05", "note": "下单立减"}]
        response = self.client.post(
            "/items/draft-check/", json.dumps(base), content_type="application/json"
        )
        self.assertFalse(any("差额" in w for w in response.json()["warnings"]))

    def test_batch_group_check_reports_missing_fields(self):
        self.client.force_login(self.student)
        response = self.client.post(
            "/items/batch/check/",
            json.dumps(
                {
                    "groups": [
                        {
                            "title": "",
                            "category": "",
                            "actual_amount": "",
                            "files": [{"kind": "invoice", "amount": "10.00"}],
                        },
                        {
                            "title": "有支付",
                            "category": self.category.pk,
                            "payer_name": "张三",
                            "actual_amount": "10.00",
                            "files": [{"kind": "payment", "amount": "10.00"}],
                        },
                    ],
                }
            ),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200)
        results = response.json()["groups"]
        self.assertIn("缺少明细", results[0]["issues"])
        self.assertIn("类别无效或未选择", results[0]["issues"])
        self.assertEqual(results[0]["state"], "solo")
        self.assertIn("缺少发票", results[1]["issues"])
        self.assertEqual(results[1]["state"], "no_invoice")

    def test_batch_group_check_flags_invoice_plus_item_as_missing_payment_side(self):
        self.client.force_login(self.student)
        response = self.client.post(
            "/items/batch/check/",
            json.dumps(
                {
                    "groups": [
                        {
                            "title": "实物照片",
                            "category": self.category.pk,
                            "payer_name": "张三",
                            "actual_amount": "",
                            "files": [{"kind": "invoice", "amount": "10.00"}, {"kind": "item"}],
                        }
                    ]
                }
            ),
            content_type="application/json",
        )
        result = response.json()["groups"][0]
        self.assertIn("缺少付款凭证", "".join(result["issues"]))
        self.assertEqual(result["state"], "solo")

    def test_batch_group_check_transfer_is_payment_side(self):
        self.client.force_login(self.student)
        response = self.client.post(
            "/items/batch/check/",
            json.dumps(
                {
                    "groups": [
                        {
                            "title": "对公转账",
                            "category": self.category.pk,
                            "payer_name": "张三",
                            "actual_amount": "80.00",
                            "invoice_amount": "80.00",
                            "files": [
                                {"kind": "invoice", "amount": "80.00"},
                                {"kind": "transfer", "amount": "80.00"},
                            ],
                        }
                    ]
                }
            ),
            content_type="application/json",
        )
        result = response.json()["groups"][0]
        self.assertEqual(result["issues"], [])
        self.assertEqual(result["state"], "ok")

    def test_batch_group_check_flags_transfer_missing_amount(self):
        self.client.force_login(self.student)
        response = self.client.post(
            "/items/batch/check/",
            json.dumps(
                {
                    "groups": [
                        {
                            "title": "对公转账缺金额",
                            "category": self.category.pk,
                            "payer_name": "张三",
                            "actual_amount": "10.00",
                            "invoice_amount": "10.00",
                            "files": [
                                {"kind": "invoice", "amount": "10.00"},
                                {"kind": "transfer"},
                            ],
                        }
                    ]
                }
            ),
            content_type="application/json",
        )
        result = response.json()["groups"][0]
        self.assertIn("对公转账凭证缺少金额", "".join(result["issues"]))

    def test_batch_group_check_mismatch_state(self):
        self.client.force_login(self.student)
        response = self.client.post(
            "/items/batch/check/",
            json.dumps(
                {
                    "groups": [
                        {
                            "title": "金额不平",
                            "category": self.category.pk,
                            "payer_name": "张三",
                            "actual_amount": "80.00",
                            "files": [
                                {"kind": "invoice", "amount": "100.00"},
                                {"kind": "payment", "amount": "80.00"},
                            ],
                        }
                    ]
                }
            ),
            content_type="application/json",
        )
        self.assertEqual(response.json()["groups"][0]["state"], "mismatch")
        self.assertEqual(response.json()["groups"][0]["issues"], [])

    def _group_check_state(self, **fields):
        group = {
            "title": "手改金额",
            "category": self.category.pk,
            "payer_name": "张三",
            "files": [
                {"kind": "invoice", "amount": "41.80"},
                {"kind": "payment", "amount": "42.00"},
            ],
        }
        group.update(fields)
        self.client.force_login(self.student)
        response = self.client.post(
            "/items/batch/check/",
            json.dumps({"groups": [group]}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200)
        return response.json()["groups"][0]

    def test_batch_group_check_submitted_invoice_above_attachments_is_mismatch(self):
        result = self._group_check_state(actual_amount="42.00", invoice_amount="42.00")
        self.assertEqual(result["state"], "mismatch")
        self.assertEqual(result["sides"], ["invoice"])

    def test_batch_group_check_falls_back_to_attachment_totals(self):
        result = self._group_check_state(actual_amount="42.00")
        self.assertEqual(result["state"], "mismatch")
        self.assertEqual(result["sides"], ["pair"])

    def test_batch_group_check_submitted_actual_below_payments_is_mismatch(self):
        result = self._group_check_state(actual_amount="41.80")
        self.assertEqual(result["state"], "mismatch")
        self.assertEqual(result["sides"], ["payment"])

    def test_batch_group_check_flags_both_sides_against_attachment_totals(self):
        result = self._group_check_state(
            actual_amount="13.90",
            invoice_amount="13.90",
            files=[
                {"kind": "invoice", "amount": "12.90"},
                {"kind": "payment", "amount": "12.90"},
            ],
        )
        self.assertEqual(result["state"], "mismatch")
        self.assertEqual(result["sides"], ["invoice", "payment"])

    def test_batch_group_check_reports_matching_amounts(self):
        result = self._group_check_state(
            actual_amount="12.90",
            invoice_amount="12.90",
            files=[
                {"kind": "invoice", "amount": "12.90"},
                {"kind": "payment", "amount": "12.90"},
            ],
        )
        self.assertEqual(result["state"], "ok")
        self.assertEqual(result["sides"], [])

    def test_batch_group_check_flags_gap_between_sides_when_attachments_match(self):
        result = self._group_check_state(
            actual_amount="698.90",
            invoice_amount="699.00",
            files=[
                {"kind": "invoice", "amount": "699.00"},
                {"kind": "payment", "amount": "698.90"},
            ],
        )
        self.assertEqual(result["state"], "mismatch")
        self.assertEqual(result["sides"], ["pair"])

    def test_batch_group_check_treats_refund_gap_as_explained(self):
        result = self._group_check_state(
            actual_amount="80.00",
            invoice_amount="100.00",
            files=[
                {"kind": "invoice", "amount": "100.00"},
                {"kind": "payment", "amount": "100.00"},
                {"kind": "refund", "amount": "20.00"},
            ],
        )
        self.assertEqual(result["state"], "ok")
        self.assertEqual(result["sides"], [])

    def test_batch_group_check_counts_refund_without_payment_amount(self):
        result = self._group_check_state(
            actual_amount="80.00",
            invoice_amount="100.00",
            files=[
                {"kind": "invoice", "amount": "100.00"},
                {"kind": "payment"},
                {"kind": "refund", "amount": "20.00"},
            ],
        )
        self.assertEqual(result["state"], "mismatch")
        self.assertEqual(result["sides"], ["payment", "pair"])

    def test_batch_group_check_keeps_pair_check_without_payment_amount(self):
        result = self._group_check_state(
            actual_amount="80.00",
            invoice_amount="100.00",
            files=[{"kind": "invoice", "amount": "100.00"}, {"kind": "payment"}],
        )
        self.assertEqual(result["state"], "mismatch")
        self.assertEqual(result["sides"], ["pair"])

    def test_batch_group_check_invalid_invoice_amount_reports_issue(self):
        result = self._group_check_state(actual_amount="42.00", invoice_amount="abc")
        self.assertIn("发票金额格式不正确", result["issues"])
        self.assertEqual(result["state"], "mismatch")

    def test_group_check_rejects_invalid_json(self):
        self.client.force_login(self.student)
        response = self.client.post(
            "/items/batch/check/", "not json", content_type="application/json"
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"], "请求体不是合法 JSON")

    def test_group_check_rejects_missing_groups(self):
        self.client.force_login(self.student)
        response = self.client.post(
            "/items/batch/check/", json.dumps({}), content_type="application/json"
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"], "缺少 groups 列表")

    def test_group_check_flags_non_object_group(self):
        self.client.force_login(self.student)
        response = self.client.post(
            "/items/batch/check/", json.dumps({"groups": ["nope"]}), content_type="application/json"
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json()["groups"],
            [{"issues": ["组信息无效"], "state": "no_invoice", "sides": []}],
        )

    def test_draft_check_rejects_invalid_json(self):
        self.client.force_login(self.student)
        response = self.client.post(
            "/items/draft-check/", "not json", content_type="application/json"
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"], "请求体不是合法 JSON")

    def test_draft_check_rejects_missing_attachments(self):
        self.client.force_login(self.student)
        response = self.client.post(
            "/items/draft-check/", json.dumps({}), content_type="application/json"
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"], "缺少 attachments 列表")

    def test_draft_check_skips_file_only_rules(self):
        """未保存草稿无文件，深色模式等文件类检查自动跳过。"""
        self.client.force_login(self.student)
        response = self.client.post(
            "/items/draft-check/",
            json.dumps(
                {
                    "actual_amount": "10.00",
                    "invoice_amount": "10.00",
                    "attachments": [
                        {"kind": "invoice", "amount": "10.00"},
                        {"kind": "payment", "amount": "10.00", "order_no": ALIPAY_ORDER_NO},
                    ],
                }
            ),
            content_type="application/json",
        )
        self.assertEqual(response.json()["warnings"], [])


@override_settings(DEEPSEEK_API_KEY="test-key")
class MergePageResultsTests(SimpleTestCase):
    """多页识别合并：金额取值、类型判定、support 有意义判定。"""

    def test_merge_takes_first_nonempty_invoice_amount(self):
        from core import vision

        pages = [
            {"kind": "invoice", "invoice_amount": None, "invoice_no": "INV1"},
            {"kind": "invoice", "invoice_amount": 160.0, "invoice_no": ""},
        ]
        merged = vision._merge_page_results(pages, "invoice")
        self.assertEqual(merged["invoice_amount"], 160.0)
        self.assertEqual(merged["invoice_no"], "INV1")

    def test_merge_uses_caller_kind_for_prefill_path(self):
        """prefill 路径的识别结果不含 kind 字段，仍按调用方指定类型合并金额。"""
        from core import vision

        pages = [
            {"amount": 100.0, "order_no": "A1"},
            {"amount": 50.0, "order_no": ""},
        ]
        merged = vision._merge_page_results(pages, "payment")
        self.assertEqual(merged["amount"], 150.0)
        self.assertEqual(merged["order_no"], "A1")

    def test_merge_keeps_repair_flag_with_its_own_number(self):
        """纠正标记跟着提供单号的那一页，不给另一页未纠正的单号挂提示。"""
        from core import vision

        unrepaired = "45000000" + "123" + "20261120" + "1100223344"
        pages = [
            {"kind": "payment", "amount": 138.0, "order_no": unrepaired},
            {
                "kind": "payment",
                "amount": 0.0,
                "order_no": "4500000404202611209371126968",
                "order_no_repaired": True,
            },
        ]
        merged = vision._merge_page_results(pages, "payment")
        self.assertEqual(merged["order_no"], unrepaired)
        self.assertNotIn("order_no_repaired", merged)

    def test_merge_inherits_repair_flag_from_number_page(self):
        from core import vision

        pages = [
            {"kind": "payment", "amount": 138.0, "order_no": ""},
            {
                "kind": "payment",
                "amount": 0.0,
                "order_no": "4500000404202611209371126968",
                "order_no_repaired": True,
            },
        ]
        merged = vision._merge_page_results(pages, "payment")
        self.assertTrue(merged["order_no_repaired"])

    def test_support_result_with_only_items_summary_is_kept(self):
        from core import vision

        result = {"amount": None, "items_summary": "充值 100 元入余额"}
        self.assertTrue(vision._meaningful("support", result))
        self.assertFalse(vision._meaningful("support", {"amount": None, "items_summary": ""}))


class NonFiniteAmountTests(SubmissionTestCase):
    """金额为 NaN、Infinity 等非有限值时不得 500：宽松解析当缺金额，提交报 400。"""

    def test_draft_check_non_finite_amount_is_not_500(self):
        self.client.force_login(self.student)
        for bad in ("sNaN", "NaN", "Infinity"):
            response = self.client.post(
                "/items/draft-check/",
                json.dumps(
                    {
                        "actual_amount": "10.00",
                        "invoice_amount": "10.00",
                        "attachments": [{"kind": "payment", "amount": bad}],
                    }
                ),
                content_type="application/json",
            )
            self.assertEqual(response.status_code, 200, bad)

    def test_batch_group_check_non_finite_amount_is_not_500(self):
        self.client.force_login(self.student)
        response = self.client.post(
            "/items/batch/check/",
            json.dumps(
                {
                    "groups": [
                        {
                            "title": "非有限金额",
                            "category": self.category.pk,
                            "actual_amount": "sNaN",
                            "files": [
                                {"kind": "invoice", "amount": "10.00"},
                                {"kind": "payment", "amount": "NaN"},
                            ],
                        }
                    ]
                }
            ),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["groups"][0]["state"], "ok")

    def test_submit_non_finite_amount_is_400(self):
        session_id, file_ids = self._stage([_png_upload("invoice.png"), _png_upload("payment.png")])
        self.client.force_login(self.student)
        response = self.client.post(
            "/items/batch/submit/",
            json.dumps(
                {
                    "session_id": session_id,
                    "batch": self.batch.pk,
                    "groups": [
                        {
                            "title": "非有限金额",
                            "category": self.category.pk,
                            "payer_name": "张三",
                            "actual_amount": "10.00",
                            "invoice_amount": "10.00",
                            "files": [
                                {"file_id": file_ids[0], "kind": "invoice", "amount": "10.00"},
                                {"file_id": file_ids[1], "kind": "payment", "amount": "sNaN"},
                            ],
                        }
                    ],
                }
            ),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("金额格式不正确", response.json()["error"])
        self.assertFalse(Item.objects.exists())


class SessionCheckTests(TestCase):
    """nginx auth_request 子请求：登录态判定与用户名透传。"""

    def setUp(self):
        self.user = User.objects.create_user("wangwu24", password="pw")

    def test_anonymous_returns_401_without_username(self):
        response = self.client.get("/accounts/session-check/")
        self.assertEqual(response.status_code, 401)
        self.assertFalse(response.has_header("X-User"))

    def test_authenticated_returns_204_with_username(self):
        self.client.force_login(self.user)
        response = self.client.get("/accounts/session-check/")
        self.assertEqual(response.status_code, 204)
        self.assertEqual(response["X-User"], "wangwu24")


class LoginRedirectTests(TestCase):
    """登录回跳白名单：只接受配置过的站外主机。"""

    def setUp(self):
        # 本地登录页只服务 staff 应急入口，回跳白名单逻辑仍用同一视图验证
        self.user = User.objects.create_user("wangwu24", password="pw", is_staff=True)

    def _login(self, next_url):
        return self.client.post(
            "/accounts/login/?next=" + quote(next_url, safe=""),
            {"username": "wangwu24", "password": "pw"},
        )

    @override_settings(LOGIN_REDIRECT_ALLOWED_HOSTS=["mineru.example.com"])
    def test_allowed_host_redirects_back(self):
        response = self._login("https://mineru.example.com/mineru/")
        self.assertRedirects(
            response, "https://mineru.example.com/mineru/", fetch_redirect_response=False
        )

    @override_settings(LOGIN_REDIRECT_ALLOWED_HOSTS=["mineru.example.com"])
    def test_unlisted_host_falls_back_to_board(self):
        response = self._login("https://evil.example.com/steal")
        self.assertRedirects(response, "/", fetch_redirect_response=False)

    def test_empty_configuration_rejects_external_host(self):
        response = self._login("https://mineru.example.com/mineru/")
        self.assertRedirects(response, "/", fetch_redirect_response=False)


class LogoutRedirectTests(TestCase):
    """退出回跳白名单：与登录一致，站外主机需显式配置，未带 next 回登录页。"""

    def setUp(self):
        self.user = User.objects.create_user("wangwu24", password="pw")
        self.client.login(username="wangwu24", password="pw")

    def _logout(self, next_url):
        return self.client.post("/accounts/logout/?next=" + quote(next_url, safe=""))

    @override_settings(LOGIN_REDIRECT_ALLOWED_HOSTS=["mineru.example.com"])
    def test_allowed_host_redirects_back(self):
        response = self._logout("https://mineru.example.com/")
        self.assertRedirects(response, "https://mineru.example.com/", fetch_redirect_response=False)

    @override_settings(LOGIN_REDIRECT_ALLOWED_HOSTS=["mineru.example.com"])
    def test_unlisted_host_falls_back_to_login_page(self):
        response = self._logout("https://evil.example.com/steal")
        self.assertRedirects(response, "/accounts/login/", fetch_redirect_response=False)


class SettingsTestEnvIsolationTests(SimpleTestCase):
    """测试设置固定环境敏感缺省值，本地 shell 导出的环境变量不改变测试结果。"""

    HOSTILE_ENV = {
        "DJANGO_LOGIN_REDIRECT_HOSTS": "mineru.example.com",
        "OIDC_ALLOW_LOCAL_LOGIN": "1",
        "OIDC_CLIENT_ID": "local-client",
        "OIDC_CLIENT_SECRET": "secret",
        "OIDC_ISSUER": "https://id.example.com",
        "DEEPSEEK_API_KEY": "sk-x",
        "ASSISTANT_ENABLED": "1",
        "APP_REPO_URL": "",
        "EXPECTED_INVOICE_TITLE": "示例大学",
        "EXPECTED_INVOICE_TAX_ID": "12345678",
        "DATABASE_URL": "postgres://localhost/other",
        "TEST_DATABASE_URL": "postgres://localhost/other",
    }

    def test_default_database_is_sqlite_without_url(self):
        """缺省（无 TEST_DATABASE_URL/DATABASE_URL）测试库仍为项目内 sqlite（#171）。"""
        from importlib import reload

        from config import settings_test

        try:
            with mock.patch.dict(os.environ, {"TEST_DATABASE_URL": "", "DATABASE_URL": ""}):
                pinned = reload(settings_test)
                self.assertEqual(
                    pinned.DATABASES["default"]["ENGINE"], "django.db.backends.sqlite3"
                )
                self.assertEqual(
                    pinned.DATABASES["default"]["NAME"], str(settings_test.BASE_DIR / "db.sqlite3")
                )
        finally:
            reload(settings_test)

    def test_hostile_env_does_not_change_pinned_values(self):
        from importlib import reload

        from config import settings as prod_settings
        from config import settings_test

        try:
            with mock.patch.dict("os.environ", self.HOSTILE_ENV):
                reload(prod_settings)
                pinned = reload(settings_test)
                self.assertEqual(pinned.LOGIN_REDIRECT_ALLOWED_HOSTS, [])
                self.assertIs(pinned.OIDC_ALLOW_LOCAL_LOGIN, False)
                self.assertEqual(pinned.OIDC_CLIENT_ID, "")
                self.assertEqual(pinned.OIDC_CLIENT_SECRET, "")
                self.assertEqual(pinned.DEEPSEEK_API_KEY, "")
                self.assertIs(pinned.ASSISTANT_ENABLED, False)
                self.assertEqual(
                    pinned.APP_REPO_URL,
                    "https://github.com/example/invoice-manager",
                )
                self.assertEqual(pinned.EXPECTED_INVOICE_TITLE, "")
                self.assertEqual(pinned.EXPECTED_INVOICE_TAX_ID, "")
                # DATABASES 按 #171 由 TEST_DATABASE_URL/DATABASE_URL 切换，
                # 不再属于固定值；敌意变量下应解析出 PostgreSQL 配置
                self.assertEqual(
                    pinned.DATABASES["default"]["ENGINE"], "django.db.backends.postgresql"
                )
                self.assertEqual(pinned.DATABASES["default"]["NAME"], "other")
                self.assertEqual(
                    pinned.PASSWORD_HASHERS,
                    ["django.contrib.auth.hashers.MD5PasswordHasher"],
                )
        finally:
            reload(prod_settings)
            reload(settings_test)


class BrandNameTests(SubmissionTestCase):
    """顶栏品牌名为报销管理系统，不再带批次副标题。"""

    def test_board_shows_system_name_without_subtitle(self):
        self.client.force_login(self.student)
        response = self.client.get("/")
        self.assertContains(response, "报销管理系统")
        self.assertNotContains(response, "票据与批次")


class LoginPageBrandingTests(SimpleTestCase):
    """登录页是全站统一入口，不渲染报销业务品牌，并标注跨站回跳目标。"""

    def test_login_page_is_neutral(self):
        response = self.client.get("/accounts/login/")
        self.assertNotContains(response, "报销管理", status_code=200)
        self.assertContains(response, "统一登录")

    @override_settings(LOGIN_REDIRECT_ALLOWED_HOSTS=["mineru.example.com"])
    def test_offsite_next_shows_target_host(self):
        response = self.client.get("/accounts/login/?next=https://mineru.example.com/x/")
        self.assertContains(response, "mineru.example.com", status_code=200)

    def test_onsite_next_hides_target_host(self):
        response = self.client.get("/accounts/login/?next=/board/")
        self.assertNotContains(response, "登录后将返回", status_code=200)


class BrandingAssetsTests(SubmissionTestCase):
    """站点品牌素材：标签页图标与顶栏、登录页 logo。"""

    # logo 由部署环境通过 DJANGO_BRANDING_STATIC_DIR 提供，不是仓库资产，只测图标。
    ASSETS = ("core/favicon.ico",)

    def test_pages_link_static_favicon(self):
        self.client.force_login(self.student)
        for url in ("/", "/items/batch/"):
            response = self.client.get(url)
            self.assertContains(
                response,
                '<link rel="icon" href="/static/core/favicon.ico" type="image/x-icon">',
                status_code=200,
            )

    def test_login_page_links_static_favicon(self):
        response = self.client.get("/accounts/login/")
        self.assertContains(
            response,
            '<link rel="icon" href="/static/core/favicon.ico" type="image/x-icon">',
            status_code=200,
        )

    @override_settings(
        APP_BRAND_LOGO="branding/logo.png",
        APP_BRAND_LOGO_DARK="branding/logo-dark.png",
        APP_BRAND_LOGO_ALT="示例品牌",
    )
    def test_pages_reference_configured_logos(self):
        self.client.force_login(self.student)
        for url in ("/", "/items/batch/"):
            content = self.client.get(url).content.decode()
            self.assertIn('src="/static/branding/logo.png"', content)
            self.assertIn('src="/static/branding/logo-dark.png"', content)
            self.assertIn('alt="示例品牌"', content)

    @override_settings(
        APP_BRAND_LOGO="branding/logo.png",
        APP_BRAND_LOGO_DARK="",
        APP_BRAND_LOGO_ALT="示例品牌",
    )
    def test_login_page_references_configured_logos(self):
        content = self.client.get("/accounts/login/").content.decode()
        # dark 未配置时回落到 light，两张图都指向同一个文件
        self.assertEqual(content.count('src="/static/branding/logo.png"'), 2)
        self.assertIn('alt="示例品牌"', content)

    @override_settings(APP_BRAND_LOGO="", APP_BRAND_LOGO_DARK="")
    def test_pages_omit_logo_without_branding_assets(self):
        self.client.force_login(self.student)
        content = self.client.get("/").content.decode()
        self.assertNotIn('class="brand-mark"', content)
        self.assertIn("报销管理系统", content)

    def test_assets_are_packaged_with_the_app(self):
        for name in self.ASSETS:
            with self.subTest(name=name):
                self.assertIsNotNone(finders.find(name))

    def test_collectstatic_publishes_assets(self):
        with tempfile.TemporaryDirectory() as tmp, self.settings(STATIC_ROOT=Path(tmp)):
            call_command("collectstatic", "--noinput", verbosity=0)
            for name in self.ASSETS:
                with self.subTest(name=name):
                    self.assertTrue((Path(tmp) / name).is_file())


class AssistantConfigTests(SimpleTestCase):
    """AI 助手的启用条件。"""

    def test_enabled_with_key_and_flag(self):
        from . import assistant

        with override_settings(ASSISTANT_ENABLED=True, DEEPSEEK_API_KEY="key"):
            self.assertTrue(assistant.configured())

    def test_disabled_by_flag(self):
        from . import assistant

        with override_settings(ASSISTANT_ENABLED=False, DEEPSEEK_API_KEY="key"):
            self.assertFalse(assistant.configured())

    def test_disabled_without_key(self):
        from . import assistant

        with override_settings(ASSISTANT_ENABLED=True, DEEPSEEK_API_KEY=""):
            self.assertFalse(assistant.configured())


class AssistantPromptTests(SimpleTestCase):
    """系统提示包含指南、角色、页面与站内路由白名单。"""

    def test_board_prompt_includes_guide_and_student_role(self):
        from . import assistant

        user = SimpleNamespace(is_staff=False)
        with mock.patch("core.assistant.load_guide", return_value="指南正文：先选批次"):
            prompt = assistant.build_system_prompt(user, "board")
        self.assertIn("指南正文：先选批次", prompt)
        self.assertIn("学生", prompt)
        self.assertIn("报销表格", prompt)
        self.assertIn("/items/batch/", prompt)
        self.assertIn("不要编造", prompt)

    def test_batch_prompt_includes_staff_role_and_page(self):
        from . import assistant

        user = SimpleNamespace(is_staff=True)
        with mock.patch("core.assistant.load_guide", return_value="指南正文"):
            prompt = assistant.build_system_prompt(user, "batch_create")
        self.assertIn("管理员", prompt)
        self.assertIn("批量提交", prompt)
        self.assertIn("/admin/", prompt)

    def test_normalize_page_rejects_unknown(self):
        from . import assistant

        with self.assertRaises(ValueError):
            assistant.normalize_page("admin")

    def test_guide_file_loads(self):
        self.assertIn("报销管理用户指南", assistant.load_guide())

    def test_normalize_page_rejects_wrong_type(self):
        from . import assistant

        with self.assertRaises(ValueError):
            assistant.normalize_page(["board"])


class AssistantMessagesTests(SimpleTestCase):
    """对话消息的校验边界。"""

    def test_accepts_user_and_assistant_messages(self):
        messages = assistant.normalize_messages(
            [
                {"role": "user", "content": "怎么报销"},
                {"role": "assistant", "content": "先选批次"},
            ]
        )
        self.assertEqual(
            messages,
            [
                {"role": "user", "content": "怎么报销"},
                {"role": "assistant", "content": "先选批次"},
            ],
        )

    def test_rejects_empty_list(self):
        with self.assertRaises(ValueError):
            assistant.normalize_messages([])

    def test_rejects_unknown_role(self):
        with self.assertRaises(ValueError):
            assistant.normalize_messages([{"role": "system", "content": "x"}])

    def test_rejects_empty_content(self):
        with self.assertRaises(ValueError):
            assistant.normalize_messages([{"role": "user", "content": "  "}])

    def test_rejects_too_many_messages(self):
        messages = [{"role": "user", "content": "x"} for _ in range(100)]
        with self.assertRaises(ValueError):
            assistant.normalize_messages(messages)

    def test_rejects_long_message(self):
        with self.assertRaises(ValueError):
            assistant.normalize_messages([{"role": "user", "content": "x" * 100_000}])

    def test_rejects_total_length_over_limit(self):
        messages = [{"role": "user", "content": "x" * 3500} for _ in range(6)]
        with self.assertRaises(ValueError):
            assistant.normalize_messages(messages)


class AssistantAskTests(SimpleTestCase):
    """模型调用与回复解析。"""

    def setUp(self):
        self.user = SimpleNamespace(is_staff=False)
        guide = mock.patch("core.assistant.load_guide", return_value="指南正文")
        guide.start()
        self.addCleanup(guide.stop)

    def _post_response(self, content="先选批次。"):
        return {"choices": [{"message": {"content": content}}]}

    def test_ask_sends_system_prompt_and_history(self):
        with (
            mock.patch("core.assistant._post", return_value=self._post_response()) as post,
            override_settings(DEEPSEEK_MODEL="base-model", ASSISTANT_MODEL=""),
        ):
            reply = assistant.ask([{"role": "user", "content": "怎么报销"}], self.user, "board")
        self.assertEqual(reply, "先选批次。")
        payload = post.call_args.args[0]
        self.assertEqual(payload["model"], "base-model")
        self.assertEqual(payload["messages"][0]["role"], "system")
        self.assertIn("指南正文", payload["messages"][0]["content"])
        self.assertEqual(payload["messages"][-1], {"role": "user", "content": "怎么报销"})

    def test_assistant_model_overrides_default(self):
        with (
            mock.patch("core.assistant._post", return_value=self._post_response()) as post,
            override_settings(DEEPSEEK_MODEL="base-model", ASSISTANT_MODEL="assistant-model"),
        ):
            assistant.ask([{"role": "user", "content": "怎么报销"}], self.user, "board")
        self.assertEqual(post.call_args.args[0]["model"], "assistant-model")

    def test_ask_drops_old_history(self):
        history = [{"role": "user", "content": f"旧问题 {index}"} for index in range(50)]
        history.append({"role": "user", "content": "当前问题"})
        with mock.patch("core.assistant._post", return_value=self._post_response()) as post:
            assistant.ask(history, self.user, "board")
        sent = post.call_args.args[0]["messages"][1:]
        self.assertLess(len(sent), len(history))
        self.assertEqual(sent[-1], {"role": "user", "content": "当前问题"})
        self.assertNotIn({"role": "user", "content": "旧问题 0"}, sent)

    def test_ask_raises_when_model_fails(self):
        with (
            mock.patch("core.assistant._post", return_value=None),
            self.assertRaises(assistant.AssistantError),
        ):
            assistant.ask([{"role": "user", "content": "怎么报销"}], self.user, "board")

    def test_ask_raises_on_malformed_response(self):
        with (
            mock.patch("core.assistant._post", return_value={"choices": []}),
            self.assertRaises(assistant.AssistantError),
        ):
            assistant.ask([{"role": "user", "content": "怎么报销"}], self.user, "board")


class AssistantTransportTests(SimpleTestCase):
    """_post 走共享的重试与 thinking 回退。"""

    def setUp(self):
        llm.reset_breaker()
        self.addCleanup(llm.reset_breaker)
        sleep = mock.patch("core.llm.time.sleep")
        sleep.start()
        self.addCleanup(sleep.stop)

    def _response(self, content):
        return BytesIO(json.dumps({"choices": [{"message": {"content": content}}]}).encode())

    def test_retries_without_thinking_on_400(self):
        bad = urllib.error.HTTPError(
            "http://example.test", 400, "Bad Request", {}, BytesIO(b"thinking")
        )
        good = self._response("ok")
        with mock.patch("core.llm.urllib.request.urlopen", side_effect=[bad, good]) as urlopen:
            result = assistant._post(
                {
                    "model": "m",
                    "thinking": {"type": "disabled"},
                    "messages": [],
                }
            )
        self.assertEqual(result["choices"][0]["message"]["content"], "ok")
        first = json.loads(urlopen.call_args_list[0].args[0].data)
        second = json.loads(urlopen.call_args_list[1].args[0].data)
        self.assertIn("thinking", first)
        self.assertNotIn("thinking", second)

    def test_returns_none_after_second_failure(self):
        errors = [
            urllib.error.HTTPError("http://example.test", 500, "Server Error", {}, BytesIO(b"x"))
            for _ in range(2)
        ]
        with mock.patch("core.llm.urllib.request.urlopen", side_effect=errors):
            self.assertIsNone(assistant._post({"model": "m", "messages": []}))


class AssistantViewTests(SubmissionTestCase):
    """POST /assistant/chat/ 的鉴权、校验与响应。"""

    def _post(self, payload=None, data=None):
        body = json.dumps(payload) if data is None else data
        return self.client.post("/assistant/chat/", data=body, content_type="application/json")

    def _question(self, page="board"):
        return {"messages": [{"role": "user", "content": "怎么报销"}], "page": page}

    def test_anonymous_returns_401_json(self):
        response = self._post(self._question())
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response["Content-Type"], "application/json")
        self.assertFalse(response.has_header("Location"))
        self.assertIn("error", response.json())

    @override_settings(ASSISTANT_ENABLED=False, DEEPSEEK_API_KEY="key")
    def test_disabled_returns_403(self):
        self.client.force_login(self.student)
        response = self._post(self._question())
        self.assertEqual(response.status_code, 403)
        self.assertIn("error", response.json())

    @override_settings(ASSISTANT_ENABLED=True, DEEPSEEK_API_KEY="key")
    def test_invalid_json_returns_400(self):
        self.client.force_login(self.student)
        response = self._post(data="{not json")
        self.assertEqual(response.status_code, 400)

    @override_settings(ASSISTANT_ENABLED=True, DEEPSEEK_API_KEY="key")
    def test_invalid_messages_returns_400(self):
        self.client.force_login(self.student)
        response = self._post({"messages": [], "page": "board"})
        self.assertEqual(response.status_code, 400)

    @override_settings(ASSISTANT_ENABLED=True, DEEPSEEK_API_KEY="key")
    def test_invalid_page_returns_400(self):
        self.client.force_login(self.student)
        response = self._post(self._question(page="admin"))
        self.assertEqual(response.status_code, 400)

    @override_settings(ASSISTANT_ENABLED=True, DEEPSEEK_API_KEY="key")
    def test_reply_returned(self):
        self.client.force_login(self.student)
        with mock.patch("core.views.assistant.ask", return_value="先选批次") as ask:
            response = self._post(self._question())
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"reply": "先选批次"})
        messages, user, page = ask.call_args.args
        self.assertEqual(messages, [{"role": "user", "content": "怎么报销"}])
        self.assertEqual(user, self.student)
        self.assertEqual(page, "board")

    @override_settings(ASSISTANT_ENABLED=True, DEEPSEEK_API_KEY="key")
    def test_model_failure_returns_502(self):
        self.client.force_login(self.student)
        with mock.patch(
            "core.views.assistant.ask",
            side_effect=assistant.AssistantError("服务暂时不可用"),
        ):
            response = self._post(self._question())
        self.assertEqual(response.status_code, 502)
        self.assertEqual(response.json(), {"error": "服务暂时不可用"})

    def test_get_not_allowed(self):
        self.client.force_login(self.student)
        response = self.client.get("/assistant/chat/")
        self.assertEqual(response.status_code, 405)

    def test_csrf_required(self):
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.student)
        response = client.post(
            "/assistant/chat/",
            data=json.dumps(self._question()),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 403)


class AssistantEntryTests(SubmissionTestCase):
    """助手入口只对登录用户显示，且受开关与密钥控制。"""

    @override_settings(ASSISTANT_ENABLED=True, DEEPSEEK_API_KEY="key")
    def test_entry_visible_on_board(self):
        self.client.force_login(self.student)
        response = self.client.get("/")
        self.assertContains(response, 'id="assistant-toggle"')

    @override_settings(ASSISTANT_ENABLED=True, DEEPSEEK_API_KEY="key")
    def test_entry_visible_on_batch_page(self):
        self.client.force_login(self.student)
        response = self.client.get("/items/batch/")
        self.assertContains(response, 'id="assistant-toggle"')

    @override_settings(ASSISTANT_ENABLED=False, DEEPSEEK_API_KEY="key")
    def test_entry_hidden_when_disabled(self):
        self.client.force_login(self.student)
        response = self.client.get("/")
        self.assertNotContains(response, 'id="assistant-toggle"')

    @override_settings(ASSISTANT_ENABLED=True, DEEPSEEK_API_KEY="")
    def test_entry_hidden_without_key(self):
        self.client.force_login(self.student)
        response = self.client.get("/")
        self.assertNotContains(response, 'id="assistant-toggle"')

    @override_settings(ASSISTANT_ENABLED=True, DEEPSEEK_API_KEY="key")
    def test_entry_not_on_login_page(self):
        response = self.client.get("/accounts/login/")
        self.assertNotContains(response, 'id="assistant-toggle"')

    @override_settings(ASSISTANT_ENABLED=True, DEEPSEEK_API_KEY="key")
    def test_panel_markup_present(self):
        self.client.force_login(self.student)
        response = self.client.get("/")
        self.assertContains(response, 'id="assistant-panel"')
        self.assertContains(response, 'id="assistant-csrf"')
        self.assertContains(response, 'data-assistant-page="board"')
        self.assertContains(response, 'data-question="第一次报销该从哪里开始？"')

    @override_settings(ASSISTANT_ENABLED=True, DEEPSEEK_API_KEY="key")
    def test_batch_page_identifier(self):
        self.client.force_login(self.student)
        response = self.client.get("/items/batch/")
        self.assertContains(response, 'data-assistant-page="batch_create"')


class AdviceTestCase(SubmissionTestCase):
    """修正建议测试的公共条目构造：附件用 PDF 占位，避开深色截图检查。"""

    def _item(self, **overrides):
        data = {
            "title": "移动硬盘",
            "category": self.category,
            "actual_amount": Decimal("0"),
            "invoice_amount": Decimal("15.00"),
            "batch": self.batch,
            "payer_name": "张三",
            "owner": self.student,
            "uploaded_by": self.student,
        }
        data.update(overrides)
        return Item.objects.create(**data)

    def _attachment(self, item, kind, amount, **extra):
        return Attachment.objects.create(
            item=item, kind=kind, amount=amount, file=f"attachments/{kind}-{item.pk}.pdf", **extra
        )


class AdvicePayloadTests(AdviceTestCase):
    """建议请求的载荷：只含本条目白名单字段，附带确定性合计。"""

    def test_expected_actual_amount_subtracts_refunds(self):
        item = self._item(actual_amount=Decimal("0"), invoice_amount=Decimal("15.00"))
        self._attachment(item, Attachment.KIND_INVOICE, Decimal("20.00"))
        self._attachment(item, Attachment.KIND_PAYMENT, Decimal("20.00"))
        self._attachment(item, Attachment.KIND_REFUND, Decimal("5.00"))

        payload = advice.build_request(item, check_item(item))

        self.assertEqual(payload["item"]["actual_amount"], "0.00")
        self.assertEqual(payload["computed"]["payment_total"], "20.00")
        self.assertEqual(payload["computed"]["refund_total"], "5.00")
        self.assertEqual(payload["computed"]["expected_actual_amount"], "15.00")
        self.assertIn("支付与退款附件合计与填写的实付款不一致，请核对", payload["warnings"])
        self.assertIn("15.00", json.dumps(payload, ensure_ascii=False))

    def test_missing_order_no_lists_invoice_remark_candidates(self):
        item = self._item()
        self._attachment(
            item,
            Attachment.KIND_INVOICE,
            Decimal("15.00"),
            ocr_data={"remark_order_no": "4200123456", "buyer_name": "某单位"},
        )
        self._attachment(item, Attachment.KIND_PAYMENT, Decimal("15.00"), order_no="")

        payload = advice.build_request(item, check_item(item))

        self.assertEqual(len(payload["computed"]["payments_missing_order_no"]), 1)
        self.assertEqual(payload["computed"]["payments_missing_order_no"][0]["index"], 1)
        self.assertEqual(payload["computed"]["invoice_remark_order_nos"], ["4200123456"])
        self.assertEqual(payload["attachments"][0]["remark_order_no"], "4200123456")

    def test_missing_order_no_without_remarks_is_empty_list(self):
        item = self._item()
        self._attachment(item, Attachment.KIND_INVOICE, Decimal("15.00"), ocr_data={})
        self._attachment(item, Attachment.KIND_PAYMENT, Decimal("15.00"), order_no="")

        payload = advice.build_request(item, check_item(item))

        self.assertEqual(payload["computed"]["invoice_remark_order_nos"], [])

    def test_payload_omits_payer_names_other_items_and_files(self):
        other = self._item(
            title="他人条目", payer_name="李四", owner=self.student_b, uploaded_by=self.student_b
        )
        number = ALIPAY_ORDER_NO
        self._attachment(other, Attachment.KIND_PAYMENT, Decimal("10.00"), order_no=number)
        item = self._item()
        self._attachment(item, Attachment.KIND_PAYMENT, Decimal("10.00"), order_no=number)

        payload = advice.build_request(item, check_item(item))
        text = json.dumps(payload, ensure_ascii=False)

        self.assertNotIn("张三", text)
        self.assertNotIn("李四", text)
        self.assertNotIn("他人条目", text)
        self.assertNotIn("attachments/", text)
        self.assertNotIn("buyer_name", text)
        self.assertIn(f"支付记录平台单号 {number}", text)


class AdviceConfigTests(SimpleTestCase):
    """入口只在识别服务配置后出现。"""

    def test_enabled_requires_api_key(self):
        with override_settings(DEEPSEEK_API_KEY="key"):
            self.assertTrue(advice.enabled())
        with override_settings(DEEPSEEK_API_KEY=""):
            self.assertFalse(advice.enabled())


class AdviceAskTests(AdviceTestCase):
    """模型调用的成功与失败路径。"""

    def setUp(self):
        super().setUp()
        self.item = self._item()
        self._attachment(self.item, Attachment.KIND_PAYMENT, Decimal("15.00"), order_no="")
        self.warnings = check_item(self.item)

    @override_settings(DEEPSEEK_API_KEY="key")
    def test_ask_returns_model_text(self):
        response = {"choices": [{"message": {"content": "  把实付款改成 15.00  "}}]}
        with mock.patch("core.vision._post", return_value=response) as post:
            text = advice.ask(self.item, self.warnings)

        self.assertEqual(text, "把实付款改成 15.00")
        payload = post.call_args[0][0]
        self.assertEqual(payload["model"], settings.DEEPSEEK_MODEL)
        self.assertIn("只依据", payload["messages"][0]["content"])
        self.assertIn("15.00", payload["messages"][1]["content"])

    @override_settings(DEEPSEEK_API_KEY="key")
    def test_ask_reports_service_failure(self):
        with (
            mock.patch("core.vision._post", return_value=None),
            self.assertRaises(advice.AdviceError),
        ):
            advice.ask(self.item, self.warnings)

    @override_settings(DEEPSEEK_API_KEY="key")
    def test_ask_reports_malformed_reply(self):
        with (
            mock.patch("core.vision._post", return_value={"choices": []}),
            self.assertRaises(advice.AdviceError),
        ):
            advice.ask(self.item, self.warnings)


class AdviceEndpointTests(AdviceTestCase):
    """侧边栏与看板的建议入口。"""

    def setUp(self):
        super().setUp()
        self.item = self._item()
        self._attachment(self.item, Attachment.KIND_PAYMENT, Decimal("15.00"), order_no="")

    def test_panel_hides_entry_without_key(self):
        self.client.force_login(self.student)
        with override_settings(DEEPSEEK_API_KEY=""):
            response = self.client.get(f"/items/{self.item.pk}/panel/")
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "怎么改")
        self.assertContains(response, "支付与退款附件合计与填写的实付款不一致")

    def test_panel_shows_entry_with_key(self):
        self.client.force_login(self.student)
        with override_settings(DEEPSEEK_API_KEY="key"):
            response = self.client.get(f"/items/{self.item.pk}/panel/")
        self.assertContains(response, "怎么改")

    def test_endpoint_returns_advice_without_payer_or_files(self):
        self.client.force_login(self.student)
        response_body = {"choices": [{"message": {"content": "把实付款改成 15.00"}}]}
        with (
            override_settings(DEEPSEEK_API_KEY="key"),
            mock.patch("core.vision._post", return_value=response_body) as post,
        ):
            response = self.client.post(f"/items/{self.item.pk}/advice/")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["advice"], "把实付款改成 15.00")
        sent = post.call_args[0][0]["messages"][1]["content"]
        self.assertIn("15.00", sent)
        self.assertNotIn("张三", sent)
        self.assertNotIn("attachments/", sent)

    def test_panel_hides_entry_for_locked_item(self):
        self.item.batch.submitted_at = timezone.now()
        self.item.batch.save(update_fields=["submitted_at"])
        self.client.force_login(self.student)
        with override_settings(DEEPSEEK_API_KEY="key"):
            response = self.client.get(f"/items/{self.item.pk}/panel/")
        self.assertContains(response, "支付与退款附件合计与填写的实付款不一致")
        self.assertNotContains(response, "怎么改")

    def test_board_disables_advice_action_without_key(self):
        self.client.force_login(self.student)
        with override_settings(DEEPSEEK_API_KEY=""):
            response = self.client.get("/")
        self.assertContains(response, "adviceEnabled: false")
        with override_settings(DEEPSEEK_API_KEY="key"):
            response = self.client.get("/")
        self.assertContains(response, "adviceEnabled: true")

    def test_endpoint_requires_config(self):
        self.client.force_login(self.student)
        with override_settings(DEEPSEEK_API_KEY=""):
            response = self.client.post(f"/items/{self.item.pk}/advice/")
        self.assertEqual(response.status_code, 503)

    def test_endpoint_reports_model_failure(self):
        self.client.force_login(self.student)
        with (
            override_settings(DEEPSEEK_API_KEY="key"),
            mock.patch("core.vision._post", return_value=None),
        ):
            response = self.client.post(f"/items/{self.item.pk}/advice/")
        self.assertEqual(response.status_code, 502)
        self.assertIn("error", response.json())

    def test_endpoint_requires_warnings(self):
        item = self._item(actual_amount=Decimal("15.00"))
        self._attachment(item, Attachment.KIND_PAYMENT, Decimal("15.00"), order_no=ALIPAY_ORDER_NO)
        self.client.force_login(self.student)
        with override_settings(DEEPSEEK_API_KEY="key"):
            response = self.client.post(f"/items/{item.pk}/advice/")
        self.assertEqual(response.status_code, 400)

    def test_endpoint_denies_users_outside_group(self):
        outsider = User.objects.create_user("wangwu24", password="pw", first_name="王五")
        self.client.force_login(outsider)
        with override_settings(DEEPSEEK_API_KEY="key"):
            response = self.client.post(f"/items/{self.item.pk}/advice/")
        self.assertEqual(response.status_code, 403)

    def test_endpoint_requires_login(self):
        response = self.client.post(f"/items/{self.item.pk}/advice/")
        self.assertEqual(response.status_code, 302)


class AppVersionTests(SimpleTestCase):
    def test_version_matches_latest_released_changelog_section(self):
        changelog = (Path(settings.BASE_DIR) / "CHANGELOG.md").read_text(encoding="utf-8")
        match = re.search(r"^## \[(\d+\.\d+\.\d+)\]", changelog, re.M)
        self.assertIsNotNone(match, "CHANGELOG.md 缺少已发布版本段")
        self.assertEqual(settings.APP_VERSION, match.group(1))

    def test_version_matches_tauri_conf(self):
        conf = json.loads(
            (Path(settings.BASE_DIR) / "desktop" / "tauri" / "tauri.conf.json").read_text(
                encoding="utf-8"
            )
        )
        self.assertEqual(settings.APP_VERSION, conf["version"])


class AppVersionDisplayTests(SubmissionTestCase):
    def test_header_shows_version_on_board(self):
        self.client.force_login(self.student)
        self.assertContains(self.client.get("/"), f"v{settings.APP_VERSION}")


class ReleaseNotesTests(SimpleTestCase):
    SAMPLE = """
# Changelog

## [Unreleased]

## [1.2.3] - 2026-12-01

### FEAT
- **第一条更新**：正文。另有说明。(#12)
- 没有加粗标题的更新，见 [说明](https://example.com)，只取第一句。第二句不显示。
- **使用 `APP_REPO_URL` 配置仓库**：正文。
- **加粗标题后接空格** 正文不应进入标题。
- 冒号分隔的更新：正文不进入标题。

### FIX
- **修复某项**：正文。

## [1.2.2] - 2026-11-01

### FEAT
- **旧版本**：不应出现。
"""

    def test_parses_current_version_sections_and_titles(self):
        release = release_notes.parse_release(self.SAMPLE, "1.2.3")
        self.assertEqual(release["version"], "1.2.3")
        self.assertEqual(release["date"], "2026-12-01")
        self.assertEqual(
            release["sections"],
            [
                {
                    "label": "新增",
                    "items": [
                        "第一条更新",
                        "没有加粗标题的更新，见 说明，只取第一句",
                        "使用 APP_REPO_URL 配置仓库",
                        "加粗标题后接空格",
                        "冒号分隔的更新",
                    ],
                },
                {"label": "修复", "items": ["修复某项"]},
            ],
        )

    def test_long_fallback_title_is_truncated(self):
        release = release_notes.parse_release(
            "## [1.0.0] - 2026-12-01\n\n### FEAT\n- " + "长" * 90 + "。正文。",
            "1.0.0",
        )
        self.assertEqual(release["sections"][0]["items"], ["长" * 79 + "…"])

    def test_item_before_section_heading_gets_default_label(self):
        release = release_notes.parse_release(
            "## [1.0.0] - 2026-12-01\n\n- **无章节条目**：正文。",
            "1.0.0",
        )
        self.assertEqual(release["sections"], [{"label": "更新", "items": ["无章节条目"]}])

    def test_missing_version_returns_empty_sections(self):
        release = release_notes.parse_release(self.SAMPLE, "9.9.9")
        self.assertEqual(release, {"version": "9.9.9", "date": "", "sections": []})

    def test_current_release_matches_installed_version(self):
        release = release_notes.current_release()
        self.assertEqual(release["version"], settings.APP_VERSION)
        self.assertTrue(release["sections"], "当前版本的 CHANGELOG 段没有可展示的条目")

    def test_parse_releases_returns_versions_newest_first(self):
        releases = release_notes.parse_releases(self.SAMPLE)
        self.assertEqual([item["version"] for item in releases], ["1.2.3", "1.2.2"])
        self.assertEqual(releases[1]["sections"], [{"label": "新增", "items": ["旧版本"]}])

    def test_releases_after_uses_login_baseline(self):
        parsed = release_notes.parse_releases(self.SAMPLE)
        with mock.patch("core.release_notes.all_releases", return_value=parsed):
            self.assertEqual(
                [item["version"] for item in release_notes.releases_after("1.2.2")], ["1.2.3"]
            )
            self.assertEqual(release_notes.releases_after("1.2.3"), [])
            self.assertEqual(
                [item["version"] for item in release_notes.releases_after("")], ["1.2.3"]
            )
            self.assertEqual(
                [item["version"] for item in release_notes.releases_after("9.9.9")], ["1.2.3"]
            )

    def test_all_releases_returns_empty_when_changelog_missing(self):
        with (
            tempfile.TemporaryDirectory() as temp_dir,
            self.assertLogs("core.release_notes", level="ERROR"),
            override_settings(BASE_DIR=Path(temp_dir)),
        ):
            self.assertEqual(release_notes.all_releases(), [])

    def test_missing_changelog_returns_empty_sections(self):
        with (
            tempfile.TemporaryDirectory() as temp_dir,
            self.assertLogs("core.release_notes", level="ERROR"),
            override_settings(BASE_DIR=Path(temp_dir)),
        ):
            release = release_notes.current_release()
        self.assertEqual(release["version"], settings.APP_VERSION)
        self.assertEqual(release["sections"], [])

    def test_unreadable_changelog_returns_empty_sections(self):
        with (
            tempfile.TemporaryDirectory() as temp_dir,
            self.assertLogs("core.release_notes", level="ERROR"),
            override_settings(BASE_DIR=Path(temp_dir)),
        ):
            (Path(temp_dir) / "CHANGELOG.md").write_bytes(b"\xff\xfe\x00")
            release = release_notes.current_release()
        self.assertEqual(release["version"], settings.APP_VERSION)
        self.assertEqual(release["sections"], [])


class UpdateNoticeTests(SubmissionTestCase):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.student)

    def _version_chips(self, response):
        return response.content.decode().count('class="update-notice-version"')

    def test_board_shows_current_release_and_links(self):
        response = self.client.get("/")
        release = release_notes.current_release()
        self.assertTrue(release["sections"])
        key = f"invoice-manager.update-notice.seen:{self.student.pk}"
        self.assertContains(response, 'id="update-notice"')
        self.assertContains(response, f"v{release['version']}")
        self.assertContains(response, escape(release["sections"][0]["items"][0]))
        self.assertContains(response, "欢迎参与系统维护")
        self.assertContains(response, 'href="/changelog/"')
        self.assertContains(response, settings.APP_REPO_URL)
        self.assertContains(response, f'"{key}") === "{settings.APP_VERSION}"')
        self.assertContains(response, f'"{key}", "{settings.APP_VERSION}"')
        self.assertEqual(self._version_chips(response), 1)

    def test_notice_only_renders_on_board(self):
        self.assertNotContains(self.client.get("/items/batch/"), 'id="update-notice"')

    def test_login_lists_every_version_released_since_last_login(self):
        releases = release_notes.all_releases()
        self.assertGreaterEqual(len(releases), 3)
        LoginRelease.objects.filter(user=self.student).delete()
        LoginRelease.objects.create(user=self.student, version=releases[2]["version"])
        self.client.force_login(self.student)
        response = self.client.get("/")
        self.assertContains(response, "登录以来的更新")
        for release in releases[:2]:
            self.assertContains(response, f"v{release['version']}")
        self.assertEqual(self._version_chips(response), 2)
        self.assertEqual(LoginRelease.objects.get(user=self.student).version, settings.APP_VERSION)

    def test_no_notice_when_nothing_released_since_last_login(self):
        LoginRelease.objects.filter(user=self.student).delete()
        LoginRelease.objects.create(user=self.student, version=settings.APP_VERSION)
        self.client.force_login(self.student)
        self.assertNotContains(self.client.get("/"), 'id="update-notice"')

    def test_first_login_shows_only_current_version(self):
        LoginRelease.objects.filter(user=self.student).delete()
        self.client.force_login(self.student)
        response = self.client.get("/")
        self.assertContains(response, "本次更新")
        self.assertEqual(self._version_chips(response), 1)

    @override_settings(APP_REPO_URL="https://example.com/team/repo")
    def test_repo_url_comes_from_settings(self):
        response = self.client.get("/")
        self.assertContains(response, "https://example.com/team/repo")
        self.assertContains(response, "https://example.com/team/repo/blob/main/CONTRIBUTING.md")

    @override_settings(APP_REPO_URL="")
    def test_notice_keeps_changelog_entry_without_repo_url(self):
        response = self.client.get("/")
        self.assertContains(response, 'id="update-notice"')
        self.assertContains(response, 'href="/changelog/"')
        self.assertNotContains(response, "贡献指南")

    @override_settings(APP_REPO_URL="")
    def test_empty_release_section_falls_back_to_changelog_entry(self):
        empty = [{"version": settings.APP_VERSION, "date": "", "sections": []}]
        with mock.patch("core.release_notes.all_releases", return_value=empty):
            response = self.client.get("/")
        self.assertContains(response, 'id="update-notice"')
        self.assertContains(response, "本版没有列出更新要点")
        self.assertContains(response, 'href="/changelog/"')


class ChangelogPageTests(SubmissionTestCase):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.student)

    def test_page_lists_every_release(self):
        response = self.client.get("/changelog/")
        releases = release_notes.all_releases()
        self.assertGreater(len(releases), 1)
        for release in releases:
            self.assertContains(response, f"v{release['version']}")
        self.assertContains(response, escape(releases[0]["sections"][0]["items"][0]))

    def test_page_requires_login(self):
        self.client.logout()
        response = self.client.get("/changelog/")
        self.assertEqual(response.status_code, 302)

    @override_settings(APP_REPO_URL="")
    def test_page_renders_without_repo_url(self):
        self.assertNotContains(self.client.get("/changelog/"), "在仓库看原文")

    def test_header_version_links_to_page(self):
        self.assertContains(self.client.get("/"), 'class="brand-version" href="/changelog/"')


class FeedbackPromptTests(SubmissionTestCase):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.student)

    def _submit_item(self):
        """新建一条条目但不跟随重定向，保留会话里待弹的反馈标记。"""
        response = self.client.post("/items/new/", _item_data(category=self.category.pk))
        self.assertRedirects(response, "/", fetch_redirect_response=False)
        return Item.objects.latest("id")

    @override_settings(FEEDBACK_ENABLED=True)
    def test_account_without_uploaded_item_is_never_prompted(self):
        self.assertNotContains(self.client.get("/"), "用起来还顺手吗")
        self.assertEqual(self.client.post("/feedback/", {"rating": "5"}).status_code, 404)
        self.assertEqual(self.client.post("/feedback/dismiss/").status_code, 404)
        self.assertFalse(Feedback.objects.exists())

        self.client.force_login(self.staff)
        self.assertNotContains(self.client.get("/"), "用起来还顺手吗")
        self.assertEqual(self.client.post("/feedback/", {"rating": "5"}).status_code, 404)
        self.assertFalse(Feedback.objects.exists())

    @override_settings(FEEDBACK_ENABLED=True)
    def test_prompt_appears_once_after_item_created(self):
        self.assertNotContains(self.client.get("/"), "用起来还顺手吗")
        self._submit_item()
        self.assertContains(self.client.get("/"), "用起来还顺手吗")
        self.assertNotContains(self.client.get("/"), "用起来还顺手吗")

    @override_settings(FEEDBACK_ENABLED=True)
    def test_batch_submit_also_triggers_prompt(self):
        staged = self.client.post(
            "/items/batch/stage/",
            {"files": [_png_upload("invoice.png"), _png_upload("payment.png")]},
        ).json()
        response = self.client.post(
            "/items/batch/submit/",
            json.dumps(
                {
                    "session_id": staged["session_id"],
                    "group": self.group.pk,
                    "batch": self.batch.pk,
                    "groups": [
                        {
                            "title": "明细",
                            "category": self.category.pk,
                            "payer_name": "张三",
                            "actual_amount": "10.00",
                            "files": [
                                {
                                    "file_id": staged["files"][0]["id"],
                                    "kind": "invoice",
                                    "amount": "10.00",
                                },
                                {
                                    "file_id": staged["files"][1]["id"],
                                    "kind": "payment",
                                    "amount": "10.00",
                                },
                            ],
                        }
                    ],
                }
            ),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 302)
        self.assertContains(self.client.get("/"), "用起来还顺手吗")

    @override_settings(FEEDBACK_ENABLED=True)
    def test_low_rating_requires_friction_option(self):
        self._submit_item()
        response = self.client.post("/feedback/", {"rating": "2", "next": "/"}, follow=True)
        self.assertRedirects(response, "/")
        self.assertFalse(Feedback.objects.exists())
        self.assertContains(response, "用起来还顺手吗")
        self.assertIn(
            "至少选一项不顺手的地方。",
            [str(message) for message in response.context["messages"]],
        )

        response = self.client.post(
            "/feedback/",
            {
                "rating": "2",
                "friction": ["recognition", "other"],
                "friction_note": "发票抬头总是识别错",
                "next": "/",
            },
        )
        self.assertRedirects(response, "/")
        feedback = Feedback.objects.get(user=self.student)
        self.assertEqual(feedback.rating, 2)
        self.assertEqual(feedback.friction, ["recognition", "other"])
        self.assertEqual(feedback.friction_note, "发票抬头总是识别错")
        self.assertEqual(feedback.suggestion, "")
        self.assertIsNotNone(feedback.submitted_at)

    @override_settings(FEEDBACK_ENABLED=True)
    def test_high_rating_requires_suggestion(self):
        self._submit_item()
        response = self.client.post("/feedback/", {"rating": "5", "next": "/"}, follow=True)
        self.assertRedirects(response, "/")
        self.assertFalse(Feedback.objects.exists())
        self.assertContains(response, "用起来还顺手吗")
        self.assertIn(
            "请填写还有哪些可以改进。",
            [str(message) for message in response.context["messages"]],
        )

        self.client.post(
            "/feedback/", {"rating": "5", "suggestion": "希望支持手机录入", "next": "/"}
        )
        feedback = Feedback.objects.get(user=self.student)
        self.assertEqual(feedback.rating, 5)
        self.assertEqual(feedback.suggestion, "希望支持手机录入")
        self.assertEqual(feedback.friction, [])

    @override_settings(FEEDBACK_ENABLED=True)
    def test_rating_options_have_text_labels(self):
        self._submit_item()
        response = self.client.get("/")
        for label in ("很不顺手", "不顺手", "一般", "顺手", "很顺手"):
            self.assertContains(response, label)

    @override_settings(FEEDBACK_ENABLED=True)
    def test_dismiss_cools_down_then_prompts_once_more(self):
        self._submit_item()
        self.client.post("/feedback/dismiss/", {"next": "/"})
        feedback = Feedback.objects.get(user=self.student)
        self.assertIsNotNone(feedback.dismissed_at)
        self.assertEqual(feedback.dismissed_count, 1)

        self._submit_item()
        self.assertNotContains(self.client.get("/"), "用起来还顺手吗")

        Feedback.objects.filter(pk=feedback.pk).update(
            dismissed_at=timezone.now() - timedelta(days=7, minutes=1)
        )
        self._submit_item()
        self.assertContains(self.client.get("/"), "用起来还顺手吗")

        self.client.post("/feedback/dismiss/", {"next": "/"})
        feedback.refresh_from_db()
        self.assertEqual(feedback.dismissed_count, 2)
        self._submit_item()
        self.assertNotContains(self.client.get("/"), "用起来还顺手吗")

    @override_settings(FEEDBACK_ENABLED=True)
    def test_submitted_feedback_is_never_prompted_again(self):
        self._submit_item()
        self.client.post("/feedback/", {"rating": "4", "suggestion": "整体顺手", "next": "/"})
        self._submit_item()
        self.assertNotContains(self.client.get("/"), "用起来还顺手吗")

    @override_settings(FEEDBACK_ENABLED=False)
    def test_disabled_hides_prompt_and_rejects_posts(self):
        self._submit_item()
        self.assertNotContains(self.client.get("/"), "用起来还顺手吗")
        self.assertEqual(self.client.post("/feedback/", {"rating": "5"}).status_code, 404)
        self.assertEqual(self.client.post("/feedback/dismiss/").status_code, 404)

    @override_settings(FEEDBACK_ENABLED=True)
    def test_closed_feedback_is_not_overwritten(self):
        Feedback.objects.create(
            user=self.student, rating=3, friction=["table"], submitted_at=timezone.now()
        )
        self._submit_item()
        self.client.post("/feedback/", {"rating": "5", "suggestion": "改主意"})
        feedback = Feedback.objects.get(user=self.student)
        self.assertEqual(feedback.rating, 3)
        self.assertEqual(feedback.friction, ["table"])
        self.assertEqual(feedback.suggestion, "")

    @override_settings(FEEDBACK_ENABLED=True)
    def test_next_is_limited_to_same_origin(self):
        self._submit_item()
        response = self.client.post(
            "/feedback/",
            {"rating": "4", "suggestion": "整体顺手", "next": "https://evil.example/"},
        )
        self.assertRedirects(response, "/")


class SplitGroupTests(SubmissionTestCase):
    """拆分组：看板与侧边栏展示、组级审核、组级结算与删除保护。"""

    def setUp(self):
        super().setUp()
        self.travel, _ = Category.objects.get_or_create(
            name="高铁/飞机/火车", defaults={"order": 5}
        )
        self.booking, _ = Category.objects.get_or_create(name="订票费", defaults={"order": 6})
        self.primary = Item.objects.create(
            owner=self.student,
            payer_name="张三",
            uploaded_by=self.student,
            batch=self.batch,
            category=self.travel,
            title="机票",
            actual_amount=Decimal("650.36"),
            invoice_amount=Decimal("670.00"),
            status=Item.STATUS_PENDING,
            position=Item.next_position(),
            split_group="group-1",
        )
        self.sibling = Item.objects.create(
            owner=self.student,
            payer_name="张三",
            uploaded_by=self.student,
            batch=self.batch,
            category=self.booking,
            title="代订附加产品",
            actual_amount=Decimal("46.59"),
            invoice_amount=Decimal("48.00"),
            status=Item.STATUS_PENDING,
            position=Item.next_position(),
            split_group="group-1",
        )
        Attachment.objects.create(
            item=self.primary,
            kind=Attachment.KIND_INVOICE,
            file=_png_upload("primary.png"),
            amount=Decimal("670.00"),
            invoice_no="001",
        )
        Attachment.objects.create(
            item=self.sibling,
            kind=Attachment.KIND_INVOICE,
            file=_png_upload("sibling.png"),
            amount=Decimal("48.00"),
            invoice_no="002",
        )
        Attachment.objects.create(
            item=self.primary,
            kind=Attachment.KIND_PAYMENT,
            file=_png_upload("payment.png"),
            amount=Decimal("696.95"),
            order_no=ALIPAY_ORDER_NO,
        )

    def _login(self, user=None):
        self.client.force_login(user or self.student)

    def _submit_batch(self):
        Batch.objects.filter(pk=self.batch.pk).update(submitted_at=timezone.now())
        Item.objects.filter(pk__in=[self.primary.pk, self.sibling.pk]).update(
            status=Item.STATUS_APPROVED
        )

    def test_board_marks_both_split_rows(self):
        self._login()
        response = self.client.get("/")
        self.assertContains(response, 'class="badge split"', count=2)
        self.assertContains(response, 'data-split-count="1"', count=2)
        self.assertContains(response, '<span class="title-text">机票</span>', count=1)
        self.assertNotContains(response, "机票拆分组")

    def test_item_update_validation_keeps_split_group_section(self):
        self._login()
        response = self.client.post(f"/items/{self.primary.pk}/edit/", {"title": ""})
        self.assertContains(response, "拆分组")

    def test_panel_shows_group_totals_and_sibling(self):
        self._login()
        response = self.client.get(f"/items/{self.primary.pk}/panel/")
        self.assertContains(response, "拆分组")
        self.assertContains(response, "代订附加产品")
        self.assertContains(response, "组内实付合计 696.95 元")
        self.assertContains(response, "发票合计 718.00 元")
        self.assertContains(response, "支付净额 696.95 元")

    def test_ordinary_item_has_no_split_markup(self):
        other = Item.objects.create(
            owner=self.student,
            payer_name="张三",
            uploaded_by=self.student,
            batch=self.batch,
            category=self.travel,
            title="普通条目",
            actual_amount=Decimal("10.00"),
            position=Item.next_position(),
        )
        self._login()
        response = self.client.get(f"/items/{other.pk}/panel/")
        self.assertNotContains(response, "拆分组")

    def test_group_review_updates_both_with_comment(self):
        self._login(self.staff)
        response = self.client.post(
            f"/items/{self.primary.pk}/field/",
            data=json.dumps(
                {"field": "status", "value": "approved", "comment": "整组通过", "apply_group": "1"}
            ),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.primary.refresh_from_db()
        self.sibling.refresh_from_db()
        self.assertEqual(self.primary.status, Item.STATUS_APPROVED)
        self.assertEqual(self.sibling.status, Item.STATUS_APPROVED)
        self.assertTrue(
            AuditLog.objects.filter(item_pk=self.primary.pk, comment="整组通过").exists()
        )
        self.assertTrue(
            AuditLog.objects.filter(item_pk=self.sibling.pk, comment="整组通过").exists()
        )

    def test_group_review_without_flag_updates_only_current(self):
        self._login(self.staff)
        response = self.client.post(
            f"/items/{self.primary.pk}/field/",
            data=json.dumps({"field": "status", "value": "approved", "comment": "单条通过"}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.primary.refresh_from_db()
        self.sibling.refresh_from_db()
        self.assertEqual(self.primary.status, Item.STATUS_APPROVED)
        self.assertEqual(self.sibling.status, Item.STATUS_PENDING)

    def test_group_review_rejects_submitted_batch_without_partial_update(self):
        self._submit_batch()
        self._login(self.staff)
        response = self.client.post(
            f"/items/{self.primary.pk}/field/",
            data=json.dumps(
                {"field": "status", "value": "rejected", "comment": "整组退回", "apply_group": "1"}
            ),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 403)
        self.primary.refresh_from_db()
        self.sibling.refresh_from_db()
        self.assertEqual(self.primary.status, Item.STATUS_APPROVED)
        self.assertEqual(self.sibling.status, Item.STATUS_APPROVED)

    def test_group_settlement_updates_both_and_archives_once(self):
        self._submit_batch()
        self._login(self.staff)
        response = self.client.post(
            f"/items/{self.primary.pk}/settlement/",
            {"status": "paid", "paid_on": "2026-11-21", "apply_group": "1"},
            headers={"x-requested-with": "fetch"},
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.primary.refresh_from_db()
        self.sibling.refresh_from_db()
        self.batch.refresh_from_db()
        self.assertEqual(self.primary.settlement_status, Item.SETTLEMENT_PAID)
        self.assertEqual(self.sibling.settlement_status, Item.SETTLEMENT_PAID)
        self.assertIsNotNone(self.primary.paid_on)
        self.assertIsNotNone(self.sibling.paid_on)
        self.assertIsNotNone(self.batch.archived_at)

    def test_group_settlement_does_not_archive_while_other_items_unsettled(self):
        self._submit_batch()
        other = Item.objects.create(
            owner=self.student,
            payer_name="张三",
            uploaded_by=self.student,
            batch=self.batch,
            category=self.travel,
            title="另一条",
            actual_amount=Decimal("10.00"),
            status=Item.STATUS_APPROVED,
            position=Item.next_position(),
        )
        self._login(self.staff)
        response = self.client.post(
            f"/items/{self.primary.pk}/settlement/",
            {"status": "paid", "paid_on": "2026-11-21", "apply_group": "1"},
            headers={"x-requested-with": "fetch"},
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.batch.refresh_from_db()
        other.refresh_from_db()
        self.assertIsNone(self.batch.archived_at)
        self.assertEqual(other.settlement_status, Item.SETTLEMENT_UNSETTLED)

    def test_group_settlement_rejects_pending_sibling_without_partial_update(self):
        Batch.objects.filter(pk=self.batch.pk).update(submitted_at=timezone.now())
        Item.objects.filter(pk=self.primary.pk).update(status=Item.STATUS_APPROVED)
        self._login(self.staff)
        response = self.client.post(
            f"/items/{self.primary.pk}/settlement/",
            {"status": "paid", "paid_on": "2026-11-21", "apply_group": "1"},
            headers={"x-requested-with": "fetch"},
        )
        self.assertEqual(response.status_code, 400)
        self.primary.refresh_from_db()
        self.sibling.refresh_from_db()
        self.assertEqual(self.primary.settlement_status, Item.SETTLEMENT_UNSETTLED)
        self.assertEqual(self.sibling.settlement_status, Item.SETTLEMENT_UNSETTLED)

    def _board_rows(self):
        response = self.client.get("/")
        content = response.content.decode()
        rows = dict(re.findall(r'<tr data-pk="(\d+)"(.*?)</tr>', content, re.S))
        return response, rows

    def test_board_shows_delete_controls_for_split_rows(self):
        self._login()
        response, rows = self._board_rows()
        self.assertIn('class="row-select"', rows[str(self.primary.pk)])
        self.assertIn('class="row-select"', rows[str(self.sibling.pk)])
        self.assertIn("row-del", rows[str(self.primary.pk)])
        self.assertIn("row-del", rows[str(self.sibling.pk)])
        self.assertContains(response, 'data-split-group="group-1"', count=2)

    def test_single_delete_removes_whole_group_with_audit(self):
        self._login()
        response = self.client.post(
            f"/items/{self.primary.pk}/delete/", headers={"x-requested-with": "fetch"}
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json(), {"ok": True, "deleted": 2})
        self.assertFalse(Item.objects.filter(split_group="group-1").exists())
        self.assertFalse(
            Attachment.objects.filter(item_id__in=[self.primary.pk, self.sibling.pk]).exists()
        )
        logs = {log.item_pk: log for log in AuditLog.objects.filter(action="delete")}
        self.assertEqual(set(logs), {self.primary.pk, self.sibling.pk})
        primary_kinds = {entry["kind"] for entry in logs[self.primary.pk].snapshot["attachments"]}
        sibling_kinds = {entry["kind"] for entry in logs[self.sibling.pk].snapshot["attachments"]}
        self.assertEqual(primary_kinds, {"invoice", "payment"})
        self.assertEqual(sibling_kinds, {"invoice"})

    def test_bulk_delete_expands_group_from_one_id(self):
        self._login()
        response = self.client.post(
            "/items/bulk-delete/",
            data=json.dumps({"ids": [self.sibling.pk]}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json(), {"ok": True, "deleted": 2})
        self.assertFalse(Item.objects.filter(split_group="group-1").exists())
        self.assertEqual(AuditLog.objects.filter(action="delete").count(), 2)

    def test_bulk_delete_group_selected_twice_deletes_once(self):
        self._login()
        response = self.client.post(
            "/items/bulk-delete/",
            data=json.dumps({"ids": [self.primary.pk, self.sibling.pk]}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json(), {"ok": True, "deleted": 2})

    def test_bulk_delete_includes_member_created_before_lock(self):
        """预检查之后、加锁之前同组新增的条目也要删掉，避免留下单条。"""
        original = views._unit_blockers
        extra_box = []
        fired = []

        def interleave(user, items, group_ids=None):
            if not fired:
                fired.append(True)
                extra = Item.objects.create(
                    owner=self.student,
                    payer_name="张三",
                    uploaded_by=self.student,
                    batch=self.batch,
                    category=self.booking,
                    title="并发拆出的条目",
                    actual_amount=Decimal("1.00"),
                    position=Item.next_position(),
                    split_group="group-1",
                )
                Attachment.objects.create(
                    item=extra,
                    kind=Attachment.KIND_INVOICE,
                    file=_png_upload("extra.png"),
                    amount=Decimal("1.00"),
                    invoice_no="003",
                )
                extra_box.append(extra)
            return original(user, items, group_ids)

        self._login()
        with mock.patch("core.views._unit_blockers", side_effect=interleave):
            response = self.client.post(
                "/items/bulk-delete/",
                data=json.dumps({"ids": [self.primary.pk]}),
                content_type="application/json",
            )
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json(), {"ok": True, "deleted": 3})
        self.assertFalse(Item.objects.filter(split_group="group-1").exists())
        self.assertTrue(AuditLog.objects.filter(action="delete", item_pk=extra_box[0].pk).exists())

    def test_bulk_delete_reports_member_deleted_after_lock_expand(self):
        """锁内展开后同组条目又被后台删除：返回重试提示，不抛 KeyError。"""
        original = views._split_group_targets
        calls = []

        def interleave(items):
            result = original(items)
            calls.append(True)
            if len(calls) == 2:
                phantom = Item.objects.create(
                    owner=self.student,
                    payer_name="张三",
                    uploaded_by=self.student,
                    batch=self.batch,
                    category=self.booking,
                    title="展开后消失的条目",
                    actual_amount=Decimal("1.00"),
                    position=Item.next_position(),
                    split_group="group-1",
                )
                result.append(phantom)
                phantom.delete()
            return result

        self._login()
        self.client.raise_request_exception = False
        with mock.patch("core.views._split_group_targets", side_effect=interleave):
            response = self.client.post(
                "/items/bulk-delete/",
                data=json.dumps({"ids": [self.primary.pk]}),
                content_type="application/json",
            )
        self.assertEqual(response.status_code, 400)
        self.assertIn("已被删除", response.json()["error"])
        self.assertEqual(Item.objects.filter(split_group="group-1").count(), 2)

    def test_group_delete_does_not_leak_hidden_item_title(self):
        outsider = User.objects.create_user("outsider22", password="pw")
        self.client.force_login(outsider)
        response = self.client.post(
            f"/items/{self.primary.pk}/delete/", headers={"x-requested-with": "fetch"}
        )
        self.assertEqual(response.status_code, 403)
        error = response.json()["error"]
        self.assertIn("只能删除自己的条目", error)
        self.assertNotIn("机票", error)
        self.assertNotIn("代订附加产品", error)
        self.assertEqual(Item.objects.filter(split_group="group-1").count(), 2)

    def test_group_delete_rejects_when_sibling_not_editable(self):
        Item.objects.filter(pk=self.sibling.pk).update(uploaded_by=self.student_b)
        self._login()
        response = self.client.post(
            f"/items/{self.primary.pk}/delete/", headers={"x-requested-with": "fetch"}
        )
        self.assertEqual(response.status_code, 403)
        self.assertIn("代订附加产品", response.json()["error"])
        self.assertIn("只能删除自己的条目", response.json()["error"])
        self.assertEqual(Item.objects.filter(split_group="group-1").count(), 2)
        self.assertFalse(AuditLog.objects.filter(action="delete").exists())
        _, rows = self._board_rows()
        self.assertNotIn("row-select", rows[str(self.primary.pk)])
        self.assertNotIn("row-select", rows[str(self.sibling.pk)])

    def test_submitted_batch_has_no_split_delete_controls(self):
        self._submit_batch()
        self._login(self.staff)
        response, rows = self._board_rows()
        self.assertIn('data-settleable="1"', rows[str(self.primary.pk)])
        self.assertIn('data-settleable="1"', rows[str(self.sibling.pk)])
        self.assertNotIn("row-del", rows[str(self.primary.pk)])
        self.assertNotIn("row-del", rows[str(self.sibling.pk)])
        response = self.client.post(
            f"/items/{self.primary.pk}/delete/", headers={"x-requested-with": "fetch"}
        )
        self.assertEqual(response.status_code, 403)
        self.assertEqual(Item.objects.filter(split_group="group-1").count(), 2)


class BatchDeletionTests(SubmissionTestCase):
    """后台单批删除：权限、状态、确认、令牌、快照、留痕与配额。"""

    def setUp(self):
        super().setUp()
        self.root = User.objects.create_superuser(
            "root", "root@example.com", "pw", first_name="超级管理员"
        )
        self.item = self._create_item(self.student, title="测试发票")
        self.attachment = self.item.attachments.first()

    def _url(self, batch=None):
        batch = batch or self.batch
        return f"/admin/core/batch/{batch.pk}/delete-batch/"

    def _get_token(self, batch=None):
        batch = batch or self.batch
        self.client.force_login(self.root)
        response = self.client.get(self._url(batch))
        self.assertEqual(response.status_code, 200)
        match = re.search(r'name="token" value="([^"]+)"', response.content.decode())
        self.assertIsNotNone(match)
        return match.group(1)

    def _post(self, batch=None, **overrides):
        batch = batch or self.batch
        data = {
            "token": self._get_token(batch),
            "confirm_name": batch.name,
            "confirmed": "yes",
        }
        data.update(overrides)
        self.client.force_login(self.root)
        return self.client.post(self._url(batch), data)

    def _manifest(self, deletion):
        path = Path(settings.DELETED_BATCH_SNAPSHOT_ROOT, deletion.snapshot_dir) / "manifest.json"
        return json.loads(path.read_text(encoding="utf-8"))

    def test_superuser_deletes_batch_with_snapshot_and_audit(self):
        item_pk = self.item.pk
        stored = Path(settings.MEDIA_ROOT, self.attachment.file.name)
        self.assertTrue(stored.exists())

        response = self._post()

        self.assertRedirects(response, "/admin/core/batch/")
        self.assertFalse(Batch.objects.filter(pk=self.batch.pk).exists())
        self.assertFalse(Item.objects.filter(pk=item_pk).exists())
        self.assertFalse(Attachment.objects.filter(item_id=item_pk).exists())
        deletion = BatchDeletion.objects.get()
        self.assertEqual(deletion.batch_name, "2025 报销批次")
        self.assertEqual(deletion.group_name, "甲组")
        self.assertEqual(deletion.item_count, 1)
        self.assertEqual(deletion.amount_total, Decimal("100.00"))
        self.assertEqual(deletion.attachment_count, 2)
        self.assertEqual(len(deletion.attachment_names), 2)
        self.assertEqual(deletion.missing_files, [])
        self.assertEqual(deletion.actor, self.root)
        self.assertEqual(deletion.actor_name, "超级管理员")
        self.assertIsNone(deletion.files_cleaned_at)
        self.assertTrue(deletion.snapshot_dir.startswith("deleted-batches/"))
        # 原文件按决策保留 30 天
        self.assertTrue(stored.exists())

        snapshot = Path(settings.DELETED_BATCH_SNAPSHOT_ROOT, deletion.snapshot_dir)
        self.assertTrue((snapshot / "汇总.xlsx").exists())
        self.assertTrue((snapshot / "票据.zip").exists())
        ws = load_workbook(BytesIO((snapshot / "汇总.xlsx").read_bytes())).active
        self.assertEqual(ws.cell(row=2, column=2).value, "测试发票")
        self.assertEqual(ws.cell(row=2, column=3).value, self.category.name)
        self.assertEqual(ws.cell(row=2, column=4).value, 100.0)
        names = zipfile.ZipFile(BytesIO((snapshot / "票据.zip").read_bytes())).namelist()
        self.assertTrue(any("_发票_" in name for name in names))
        self.assertTrue(any("_支付记录_" in name for name in names))

        manifest = self._manifest(deletion)
        self.assertEqual(manifest["item_count"], 1)
        self.assertEqual(manifest["amount_total"], "100.00")
        self.assertEqual(manifest["deleted_by"], "超级管理员")
        self.assertEqual(manifest["items"][0]["title"], "测试发票")
        self.assertEqual(len(manifest["items"][0]["attachments"]), 2)

        log = AuditLog.objects.get(action=AuditLog.ACTION_DELETE, item_pk=item_pk)
        self.assertEqual(log.actor_name, "超级管理员")
        self.assertEqual(log.snapshot["attachments"][0]["file"], self.attachment.file.name)

    def test_other_batch_export_sequence_is_unaffected(self):
        other = Batch.objects.create(name="其他批次", group=self.group)
        Item.objects.create(
            owner=self.student,
            payer_name="张三",
            uploaded_by=self.student,
            batch=other,
            category=self.category,
            title="其他条目",
            actual_amount=Decimal("5.00"),
            status=Item.STATUS_APPROVED,
            position=1,
        )
        self._post()
        self.assertFalse(Batch.objects.filter(pk=self.batch.pk).exists())
        self.client.force_login(self.staff)
        response = self.client.get("/export/excel/", {"batch": other.pk})
        self.assertEqual(response.status_code, 200)
        sheet = load_workbook(BytesIO(response.content)).active
        self.assertEqual(sheet.cell(row=2, column=1).value, 1)
        self.assertEqual(sheet.cell(row=2, column=2).value, "其他条目")

    def test_deleted_batch_disappears_from_board(self):
        self._post()
        self.client.force_login(self.student)
        response = self.client.get("/")
        names = [
            batch.name for _, batches, _ in response.context["batch_groups"] for batch in batches
        ]
        self.assertNotIn("2025 报销批次", names)

    def test_delete_releases_quota(self):
        target = Batch.objects.create(name="待删配额批次", group=self.group, created_by=self.root)
        Batch.objects.bulk_create(
            [
                Batch(name=f"配额-{index}", group=self.group, created_by=self.root)
                for index in range(MAX_BATCHES_PER_USER - 1)
            ]
        )
        self.assertEqual(Batch.objects.filter(created_by=self.root).count(), MAX_BATCHES_PER_USER)
        self._post(batch=target)
        self.assertEqual(
            Batch.objects.filter(created_by=self.root).count(), MAX_BATCHES_PER_USER - 1
        )
        self.client.force_login(self.root)
        response = self.client.post(
            "/batches/add/", {"name": "配额释放后新批", "group": self.group.pk}, follow=True
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(Batch.objects.filter(name="配额释放后新批").exists())

    def test_reported_batch_is_blocked_until_withdrawn(self):
        self.batch.submitted_at = timezone.now()
        self.batch.save(update_fields=["submitted_at"])
        self.client.force_login(self.root)
        response = self.client.get(self._url())
        self.assertContains(response, "批次已上报，请先撤回上报再删除")
        response = self.client.post(
            self._url(), {"confirm_name": self.batch.name, "confirmed": "yes"}
        )
        self.assertContains(response, "先撤回上报")
        self.assertTrue(Batch.objects.filter(pk=self.batch.pk).exists())
        self.assertFalse(BatchDeletion.objects.exists())

    def test_archived_batch_is_blocked(self):
        self.batch.submitted_at = timezone.now()
        self.batch.archived_at = timezone.now()
        self.batch.save(update_fields=["submitted_at", "archived_at"])
        self.client.force_login(self.root)
        response = self.client.get(self._url())
        self.assertContains(response, "批次已归档，不能删除")
        response = self.client.post(
            self._url(), {"confirm_name": self.batch.name, "confirmed": "yes"}
        )
        self.assertContains(response, "批次已归档")
        self.assertTrue(Batch.objects.filter(pk=self.batch.pk).exists())

    def test_settlement_record_blocks_delete(self):
        Item.objects.filter(pk=self.item.pk).update(
            settlement_status=Item.SETTLEMENT_PAID, paid_on=date(2026, 11, 1)
        )
        self.client.force_login(self.root)
        response = self.client.get(self._url())
        self.assertContains(response, "批次内已有结算记录，不能删除")
        response = self.client.post(
            self._url(), {"confirm_name": self.batch.name, "confirmed": "yes"}
        )
        self.assertContains(response, "结算记录")
        self.assertTrue(Batch.objects.filter(pk=self.batch.pk).exists())

    def test_staff_without_superuser_cannot_delete(self):
        self.client.force_login(self.staff)
        response = self.client.get(self._url())
        self.assertEqual(response.status_code, 403)
        self.assertTrue(Batch.objects.filter(pk=self.batch.pk).exists())

    def test_anonymous_redirects_to_login(self):
        self.client.logout()
        response = self.client.get(self._url())
        self.assertEqual(response.status_code, 302)
        self.assertIn("next=", response["Location"])

    def test_name_mismatch_is_rejected(self):
        token = self._get_token()
        response = self.client.post(
            self._url(),
            {"token": token, "confirm_name": self.batch.name + " ", "confirmed": "yes"},
        )
        self.assertContains(response, "批次全名不一致")
        self.assertTrue(Batch.objects.filter(pk=self.batch.pk).exists())

    def test_checkbox_is_required(self):
        token = self._get_token()
        response = self.client.post(self._url(), {"token": token, "confirm_name": self.batch.name})
        self.assertContains(response, "请勾选删除确认句")
        self.assertTrue(Batch.objects.filter(pk=self.batch.pk).exists())

    def test_invalid_token_is_rejected(self):
        self.client.force_login(self.root)
        response = self.client.post(
            self._url(),
            {"token": "not-a-token", "confirm_name": self.batch.name, "confirmed": "yes"},
        )
        self.assertContains(response, "确认令牌无效")
        self.assertTrue(Batch.objects.filter(pk=self.batch.pk).exists())

    def test_token_is_bound_to_batch(self):
        other = Batch.objects.create(name="另一批次", group=self.group)
        token = self._get_token(other)
        response = self.client.post(
            self._url(),
            {"token": token, "confirm_name": self.batch.name, "confirmed": "yes"},
        )
        self.assertContains(response, "确认令牌与批次不匹配")
        self.assertTrue(Batch.objects.filter(pk=self.batch.pk).exists())
        self.assertTrue(Batch.objects.filter(pk=other.pk).exists())

    def test_expired_token_is_rejected(self):
        token = self._get_token()
        self.client.force_login(self.root)
        with mock.patch(
            "core.batch_deletion._load_token",
            side_effect=batch_deletion.BatchDeletionError("确认已过期，请重新打开确认页"),
        ):
            response = self.client.post(
                self._url(),
                {"token": token, "confirm_name": self.batch.name, "confirmed": "yes"},
            )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "确认已过期")
        self.assertTrue(Batch.objects.filter(pk=self.batch.pk).exists())

    def test_token_max_age_is_enforced(self):
        summary = batch_deletion.summarize(batch_deletion.load_items(self.batch))
        token = batch_deletion.issue_token(self.batch, summary)
        with (
            mock.patch.object(batch_deletion, "TOKEN_MAX_AGE", -1),
            self.assertRaises(batch_deletion.BatchDeletionError) as caught,
        ):
            batch_deletion._load_token(token, self.batch)
        self.assertIn("已过期", str(caught.exception))

    def test_missing_source_file_is_recorded_not_blocking(self):
        Path(settings.MEDIA_ROOT, self.attachment.file.name).unlink()
        response = self._post()
        self.assertRedirects(response, "/admin/core/batch/")
        deletion = BatchDeletion.objects.get()
        self.assertEqual(len(deletion.missing_files), 1)
        self.assertEqual(deletion.missing_files[0]["file"], self.attachment.display_name)
        manifest = self._manifest(deletion)
        self.assertEqual(manifest["missing_files"], deletion.missing_files)
        names = zipfile.ZipFile(
            BytesIO(
                (
                    Path(settings.DELETED_BATCH_SNAPSHOT_ROOT, deletion.snapshot_dir) / "票据.zip"
                ).read_bytes()
            )
        ).namelist()
        self.assertFalse(any("_发票_" in name for name in names))
        self.assertTrue(any("_支付记录_" in name for name in names))

    def test_board_has_no_batch_delete_entry(self):
        self.client.force_login(self.root)
        response = self.client.get("/")
        self.assertNotIn("delete-batch", response.content.decode())

    def test_default_delete_url_is_blocked(self):
        self.client.force_login(self.root)
        response = self.client.post(f"/admin/core/batch/{self.batch.pk}/delete/", {"post": "yes"})
        self.assertEqual(response.status_code, 403)
        self.assertTrue(Batch.objects.filter(pk=self.batch.pk).exists())

    def test_snapshot_dirname_does_not_escape_batch_root(self):
        self.batch.name = "../../危险/批次"
        self.batch.save(update_fields=["name"])
        self._post()
        deletion = BatchDeletion.objects.get()
        root = (Path(settings.DELETED_BATCH_SNAPSHOT_ROOT) / "deleted-batches").resolve()
        snapshot = Path(settings.DELETED_BATCH_SNAPSHOT_ROOT, deletion.snapshot_dir).resolve()
        self.assertEqual(snapshot.parent, root)
        self.assertTrue((snapshot / "manifest.json").exists())

    def test_token_replay_after_delete_is_rejected(self):
        token = self._get_token()
        response = self.client.post(
            self._url(),
            {"token": token, "confirm_name": self.batch.name, "confirmed": "yes"},
        )
        self.assertRedirects(response, "/admin/core/batch/")
        self.client.force_login(self.root)
        response = self.client.post(
            self._url(),
            {"token": token, "confirm_name": self.batch.name, "confirmed": "yes"},
        )
        self.assertEqual(response.status_code, 404)
        self.assertFalse(Batch.objects.filter(pk=self.batch.pk).exists())

    def test_item_count_change_is_rejected(self):
        token = self._get_token()
        Item.objects.create(
            owner=self.student,
            payer_name="张三",
            uploaded_by=self.student,
            batch=self.batch,
            category=self.category,
            title="新增条目",
            actual_amount=Decimal("1.00"),
            position=2,
        )
        response = self.client.post(
            self._url(),
            {"token": token, "confirm_name": self.batch.name, "confirmed": "yes"},
        )
        self.assertContains(response, "批次内容已变化")
        self.assertTrue(Batch.objects.filter(pk=self.batch.pk).exists())
        self.assertTrue(Item.objects.filter(pk=self.item.pk).exists())

    def test_amount_change_is_rejected(self):
        token = self._get_token()
        Item.objects.filter(pk=self.item.pk).update(actual_amount=Decimal("100.01"))
        response = self.client.post(
            self._url(),
            {"token": token, "confirm_name": self.batch.name, "confirmed": "yes"},
        )
        self.assertContains(response, "批次内容已变化")
        self.assertTrue(Batch.objects.filter(pk=self.batch.pk).exists())

    def test_attachment_count_change_is_rejected(self):
        token = self._get_token()
        Attachment.objects.create(item=self.item, kind=Attachment.KIND_ITEM, note="额外")
        response = self.client.post(
            self._url(),
            {"token": token, "confirm_name": self.batch.name, "confirmed": "yes"},
        )
        self.assertContains(response, "批次内容已变化")
        self.assertTrue(Batch.objects.filter(pk=self.batch.pk).exists())

    def test_snapshot_failure_rolls_back(self):
        token = self._get_token()
        with (
            mock.patch("core.batch_deletion.build_snapshot", side_effect=OSError("disk full")),
            self.assertLogs("core.batch_deletion", level="ERROR"),
        ):
            response = self.client.post(
                self._url(),
                {"token": token, "confirm_name": self.batch.name, "confirmed": "yes"},
            )
        self.assertContains(response, "快照生成失败，未删除任何记录")
        self.assertTrue(Batch.objects.filter(pk=self.batch.pk).exists())
        self.assertTrue(Item.objects.filter(pk=self.item.pk).exists())
        self.assertFalse(BatchDeletion.objects.exists())
        self.assertFalse((Path(settings.DELETED_BATCH_SNAPSHOT_ROOT) / "deleted-batches").exists())

    def test_snapshot_partial_directory_is_removed(self):
        summary = batch_deletion.summarize(batch_deletion.load_items(self.batch))
        with (
            mock.patch("core.batch_deletion.exporting.build_zip", side_effect=OSError("boom")),
            self.assertRaises(OSError),
        ):
            batch_deletion.build_snapshot(self.batch, summary, self.root)
        self.assertFalse((Path(settings.DELETED_BATCH_SNAPSHOT_ROOT) / "deleted-batches").exists())

    def test_transaction_failure_rolls_back_and_removes_snapshot(self):
        summary = batch_deletion.summarize(batch_deletion.load_items(self.batch))
        token = batch_deletion.issue_token(self.batch, summary)
        with (
            mock.patch(
                "core.batch_deletion.BatchDeletion.objects.create", side_effect=RuntimeError("boom")
            ),
            self.assertRaises(RuntimeError),
        ):
            batch_deletion.delete_batch(
                self.batch,
                actor=self.root,
                token=token,
                confirm_name=self.batch.name,
                confirmed=True,
            )
        self.assertTrue(Batch.objects.filter(pk=self.batch.pk).exists())
        self.assertTrue(Item.objects.filter(pk=self.item.pk).exists())
        self.assertFalse(BatchDeletion.objects.exists())
        self.assertFalse(AuditLog.objects.filter(action=AuditLog.ACTION_DELETE).exists())
        self.assertFalse((Path(settings.DELETED_BATCH_SNAPSHOT_ROOT) / "deleted-batches").exists())

    def test_snapshot_includes_all_item_statuses(self):
        rejected = self._create_item(self.student, title="退回条目")
        Item.objects.filter(pk=rejected.pk).update(status=Item.STATUS_REJECTED)
        response = self._post()
        self.assertRedirects(response, "/admin/core/batch/")
        deletion = BatchDeletion.objects.get()
        manifest = self._manifest(deletion)
        self.assertEqual([row["title"] for row in manifest["items"]], ["测试发票", "退回条目"])
        self.assertEqual(manifest["items"][1]["status"], Item.STATUS_REJECTED)

    def test_admin_changelist_has_custom_entry_and_no_default_delete(self):
        self.client.force_login(self.root)
        html = self.client.get("/admin/core/batch/").content.decode()
        self.assertIn(f"/admin/core/batch/{self.batch.pk}/delete-batch/", html)
        self.assertNotIn('value="delete_selected"', html)
        change = self.client.get(f"/admin/core/batch/{self.batch.pk}/change/").content.decode()
        self.assertIn(f"/admin/core/batch/{self.batch.pk}/delete-batch/", change)

    def test_staff_with_view_permission_has_no_custom_entry(self):
        self.staff.user_permissions.add(
            Permission.objects.get(codename="view_batch", content_type__app_label="core")
        )
        self.client.force_login(self.staff)
        response = self.client.get("/admin/core/batch/")
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("delete-batch", response.content.decode())


class BatchDeletionCleanupTests(SubmissionTestCase):
    """30 天保留期清理：只删原文件，快照长期保留。"""

    def setUp(self):
        super().setUp()
        self.root = User.objects.create_superuser("root", "root@example.com", "pw")
        self.item = self._create_item(self.student)
        self.attachment = self.item.attachments.first()
        self.path = Path(settings.MEDIA_ROOT, self.attachment.file.name)
        self.deletion = BatchDeletion.objects.create(
            batch_name="旧批次",
            group_name="甲组",
            item_count=1,
            amount_total=Decimal("100.00"),
            attachment_count=1,
            attachment_names=[self.attachment.display_name],
            stored_files=[self.attachment.file.name],
            snapshot_dir="deleted-batches/old",
            actor=self.root,
            actor_name="超级管理员",
        )
        self.snapshot = Path(settings.DELETED_BATCH_SNAPSHOT_ROOT, "deleted-batches", "old")
        self.snapshot.mkdir(parents=True)
        (self.snapshot / "manifest.json").write_text("{}", encoding="utf-8")

    def _age(self, days):
        BatchDeletion.objects.filter(pk=self.deletion.pk).update(
            created_at=timezone.now() - timedelta(days=days)
        )
        self.deletion.refresh_from_db()

    def test_old_files_are_deleted_and_snapshot_kept(self):
        self.assertTrue(self.path.exists())
        self._age(31)
        call_command("cleanup_deleted_batches")
        self.deletion.refresh_from_db()
        self.assertFalse(self.path.exists())
        self.assertIsNotNone(self.deletion.files_cleaned_at)
        self.assertTrue((self.snapshot / "manifest.json").exists())

    def test_recent_files_are_kept(self):
        self._age(29)
        call_command("cleanup_deleted_batches")
        self.deletion.refresh_from_db()
        self.assertTrue(self.path.exists())
        self.assertIsNone(self.deletion.files_cleaned_at)

    def test_dry_run_does_not_delete(self):
        self._age(31)
        call_command("cleanup_deleted_batches", "--dry-run")
        self.deletion.refresh_from_db()
        self.assertTrue(self.path.exists())
        self.assertIsNone(self.deletion.files_cleaned_at)

    def test_missing_file_still_marks_cleaned(self):
        self.path.unlink()
        self._age(31)
        call_command("cleanup_deleted_batches")
        self.deletion.refresh_from_db()
        self.assertIsNotNone(self.deletion.files_cleaned_at)


class BatchDeletionLockTests(TransactionTestCase):
    """PostgreSQL 行锁：删除等待在途上报，锁内复查后拒绝。"""

    @skipUnlessDBFeature("has_select_for_update")
    def test_delete_waits_for_inflight_submit_and_rechecks(self):
        group = Group.objects.create(name="删除锁组")
        root = User.objects.create_superuser("delete-root", "root@example.com", "pw")
        category = Category.objects.create(name="删除锁类别", order=0)
        batch = Batch.objects.create(name="删除锁批次", group=group)
        Item.objects.create(
            payer_name="锁定",
            batch=batch,
            category=category,
            title="锁定条目",
            actual_amount="1.00",
            position=1,
            status=Item.STATUS_PENDING,
        )
        token = batch_deletion.issue_token(
            batch, batch_deletion.summarize(batch_deletion.load_items(batch))
        )
        batch_locked = Barrier(2)
        errors = []

        def submitter():
            try:
                with transaction.atomic():
                    Batch.objects.select_for_update().get(pk=batch.pk)
                    batch_locked.wait(timeout=10)
                    time.sleep(0.3)
                    Batch.objects.filter(pk=batch.pk).update(submitted_at=timezone.now())
            except Exception as exc:
                errors.append(exc)
            finally:
                connections.close_all()

        thread = Thread(target=submitter)
        thread.start()
        try:
            batch_locked.wait(timeout=10)
            with self.assertRaises(batch_deletion.BatchDeletionError) as caught:
                batch_deletion.delete_batch(
                    batch,
                    actor=root,
                    token=token,
                    confirm_name=batch.name,
                    confirmed=True,
                )
            self.assertIn("已上报", str(caught.exception))
        finally:
            thread.join(timeout=10)
        self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])
        self.assertTrue(Batch.objects.filter(pk=batch.pk).exists())


class AttachmentFileConsistencyTests(SubmissionTestCase):
    """附件文件与数据库一致性：回滚不留孤儿，删除回收磁盘（#170）。"""

    def _attachment_files(self):
        return sorted(
            str(path.relative_to(settings.MEDIA_ROOT))
            for path in Path(settings.MEDIA_ROOT).rglob("*")
            if path.is_file() and path.relative_to(settings.MEDIA_ROOT).parts[0] == "attachments"
        )

    def _file_storage(self):
        return Attachment._meta.get_field("file").storage

    def _flaky_call(self, original, fail_on):
        """第 fail_on 次调用 original 抛错，其余照常执行。"""
        calls = {"count": 0}

        def flaky(inner_self, *args, **kwargs):
            calls["count"] += 1
            if calls["count"] == fail_on:
                raise RuntimeError("boom")
            return original(inner_self, *args, **kwargs)

        return flaky

    def _flaky_save(self, fail_on):
        """第 fail_on 次 Attachment.save 抛错，其余照常保存。"""
        return self._flaky_call(Attachment.save, fail_on)

    def test_item_create_rollback_reclaims_files(self):
        self.client.force_login(self.student)
        with (
            mock.patch.object(Attachment, "save", autospec=True, side_effect=self._flaky_save(2)),
            self.assertRaises(RuntimeError),
        ):
            self.client.post("/items/new/", _item_data(category=self.category.pk))
        self.assertFalse(Item.objects.exists())
        self.assertEqual(self._attachment_files(), [])

    def test_item_update_rollback_reclaims_new_files(self):
        item = self._create_item(self.student)
        before = self._attachment_files()
        self.assertTrue(before)
        self.client.force_login(self.staff)
        data = {
            "title": item.title,
            "category": item.category.pk,
            "actual_amount": str(item.actual_amount),
            "invoice_amount": str(item.invoice_amount or ""),
            "status": item.status,
            "owner": item.owner.pk,
            "version": item.updated_at.isoformat(),
            "payments": [_png_upload("extra1.png"), _png_upload("extra2.png")],
        }
        with (
            mock.patch.object(Attachment, "save", autospec=True, side_effect=self._flaky_save(2)),
            self.assertRaises(RuntimeError),
        ):
            self.client.post(f"/items/{item.pk}/edit/", data)
        self.assertEqual(Attachment.objects.count(), 2)
        self.assertEqual(self._attachment_files(), before)

    def test_batch_submit_rollback_reclaims_files(self):
        session_id, file_ids = self._stage([_png_upload("a.png"), _png_upload("b.png")])
        self.client.force_login(self.student)
        groups = [
            {
                "title": "硬盘",
                "category": self.category.pk,
                "payer_name": "张三",
                "actual_amount": "80.00",
                "invoice_amount": "100.00",
                "files": [
                    {"file_id": file_ids[0], "kind": "invoice", "amount": "100.00"},
                    {"file_id": file_ids[1], "kind": "payment", "amount": "100.00"},
                ],
            }
        ]
        with (
            mock.patch.object(Attachment, "save", autospec=True, side_effect=self._flaky_save(2)),
            self.assertRaises(RuntimeError),
        ):
            self.client.post(
                "/items/batch/submit/",
                json.dumps({"session_id": session_id, "batch": self.batch.pk, "groups": groups}),
                content_type="application/json",
            )
        self.assertFalse(Item.objects.exists())
        self.assertEqual(self._attachment_files(), [])

    def test_item_delete_reclaims_files_on_commit(self):
        item = self._create_item(self.student)
        names = [a.file.name for a in item.attachments.all() if a.file]
        self.assertTrue(names)
        storage = self._file_storage()
        self.client.force_login(self.staff)
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(f"/items/{item.pk}/delete/")
        self.assertEqual(response.status_code, 302)
        self.assertFalse(Item.objects.filter(pk=item.pk).exists())
        self.assertFalse(any(storage.exists(name) for name in names))

    def test_item_delete_keeps_files_on_rollback(self):
        item_a = self._create_item(self.student)
        item_b = self._create_item(self.student)
        names = [a.file.name for item in (item_a, item_b) for a in item.attachments.all() if a.file]
        self.client.force_login(self.staff)
        with (
            mock.patch.object(
                Item, "delete", autospec=True, side_effect=self._flaky_call(Item.delete, 2)
            ),
            self.assertRaises(RuntimeError),
        ):
            self.client.post(
                "/items/bulk-delete/",
                json.dumps({"ids": [item_a.pk, item_b.pk]}),
                content_type="application/json",
            )
        self.assertEqual(Item.objects.filter(pk__in=[item_a.pk, item_b.pk]).count(), 2)
        storage = self._file_storage()
        self.assertTrue(all(storage.exists(name) for name in names))

    def test_attachment_delete_keeps_file_on_rollback(self):
        item = self._create_item(self.student)
        attachment = item.attachments.get(kind=Attachment.KIND_INVOICE)
        self.client.force_login(self.staff)
        with (
            mock.patch.object(views, "_backfill_item_amounts", side_effect=RuntimeError("boom")),
            self.assertRaises(RuntimeError),
        ):
            self.client.post(f"/items/attachments/{attachment.pk}/delete/")
        self.assertTrue(Attachment.objects.filter(pk=attachment.pk).exists())
        self.assertTrue(attachment.file.storage.exists(attachment.file.name))

    def test_attachment_delete_removes_file_on_commit(self):
        item = self._create_item(self.student)
        attachment = item.attachments.get(kind=Attachment.KIND_INVOICE)
        self.client.force_login(self.staff)
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(f"/items/attachments/{attachment.pk}/delete/")
        self.assertEqual(response.status_code, 302)
        self.assertFalse(Attachment.objects.filter(pk=attachment.pk).exists())
        self.assertFalse(attachment.file.storage.exists(attachment.file.name))

    def test_find_orphan_attachments_reports_and_deletes(self):
        item = self._create_item(self.student)
        storage = self._file_storage()
        stray = storage.save("attachments/199901/stray.png", ContentFile(b"stray"))
        retained = "attachments/199901/retained.png"
        storage.save(retained, ContentFile(b"retained"))
        BatchDeletion.objects.create(
            batch_name="已删批次",
            group_name="甲组",
            item_count=1,
            amount_total=Decimal("1.00"),
            attachment_count=1,
            attachment_names=["retained.png"],
            stored_files=[retained],
            snapshot_dir="deleted-batches/已删批次",
        )
        output = StringIO()
        call_command("find_orphan_attachments", stdout=output)
        self.assertIn(stray, output.getvalue())
        self.assertNotIn(retained, output.getvalue())
        # 刚写入的文件在写入保护期内不删，回拨 mtime 后才可删除
        past = time.time() - 3600
        os.utime(default_storage.path(stray), (past, past))
        call_command("find_orphan_attachments", "--delete", stdout=StringIO())
        self.assertFalse(storage.exists(stray))
        self.assertTrue(storage.exists(retained))
        self.assertEqual(
            set(self._attachment_files()) - {retained},
            {a.file.name for a in item.attachments.all() if a.file},
        )

    def test_find_orphan_attachments_skips_recent_writes(self):
        """写入保护期内的孤儿文件不删，保护期过后才删除（#170）。"""
        storage = self._file_storage()
        fresh = storage.save("attachments/199901/fresh.png", ContentFile(b"fresh"))
        output = StringIO()
        call_command("find_orphan_attachments", "--delete", stdout=output)
        self.assertTrue(storage.exists(fresh))
        self.assertIn("写入保护期", output.getvalue())
        past = time.time() - 3600
        os.utime(default_storage.path(fresh), (past, past))
        call_command("find_orphan_attachments", "--delete", stdout=StringIO())
        self.assertFalse(storage.exists(fresh))


class StorageReportTests(SubmissionTestCase):
    """存储监控命令：总量与分组统计、剩余天数估算与告警（#180）。"""

    def _attachment_with_file(self, item, content=PNG_1X1):
        attachment = Attachment(item=item, kind=Attachment.KIND_PAYMENT)
        attachment.file.save("storage-report.png", ContentFile(content), save=True)
        return attachment

    def _archived_batch_with_file(self, name, days_ago):
        batch = Batch.objects.create(name=name, group=self.group)
        Batch.objects.filter(pk=batch.pk).update(
            archived_at=timezone.now() - timedelta(days=days_ago),
        )
        item = Item.objects.create(
            owner=self.student,
            uploaded_by=self.student,
            payer_name="张三",
            batch=batch,
            category=self.category,
            title="归档条目",
            actual_amount=Decimal("10.00"),
            position=Item.next_position(),
            status=Item.STATUS_APPROVED,
        )
        attachment = Attachment(item=item, kind=Attachment.KIND_PAYMENT)
        attachment.file.save(f"{name}.png", ContentFile(PNG_1X1), save=True)
        return batch, attachment

    def test_report_lists_totals_groups_and_batches(self):
        item = self._create_item(self.student)
        self._attachment_with_file(item)
        output = StringIO()
        call_command("storage_report", stdout=output)
        text = output.getvalue()
        self.assertIn("附件存储总量", text)
        self.assertIn("甲组", text)
        self.assertIn("2025 报销批次", text)
        self.assertIn("暂存会话", text)
        self.assertNotIn("低于", text)  # 磁盘充足时不告警

    def test_report_shows_archive_date_for_archived_batches(self):
        batch, _attachment = self._archived_batch_with_file("归档日期批", days_ago=40)
        batch.refresh_from_db()
        expected = timezone.localtime(batch.archived_at).strftime("%Y-%m-%d")
        output = StringIO()
        call_command("storage_report", stdout=output)
        self.assertIn(f"{expected} 归档", output.getvalue())

    def test_report_counts_snapshot_tree_in_bucket(self):
        snapshot_dir = Path(settings.DELETED_BATCH_SNAPSHOT_ROOT, "deleted-batches", "旧批-1")
        snapshot_dir.mkdir(parents=True)
        (snapshot_dir / "票据.zip").write_bytes(b"x" * 100)
        (snapshot_dir / "manifest.json").write_text("{}", encoding="utf-8")
        output = StringIO()
        call_command("storage_report", stdout=output)
        text = output.getvalue()
        self.assertIn("删除快照：102.0 B（2 个文件）", text)
        self.assertIn("附件存储总量", text)

    def test_report_alarms_when_remaining_days_below_threshold(self):
        item = self._create_item(self.student)
        self._attachment_with_file(item)
        with (
            mock.patch(
                "core.management.commands.storage_report.shutil.disk_usage",
                return_value=SimpleNamespace(free=1024),
            ),
            self.assertRaises(CommandError),
        ):
            call_command("storage_report", stdout=StringIO())

    def test_report_rejects_nonpositive_options(self):
        with self.assertRaises(CommandError):
            call_command("storage_report", "--days-threshold", "0", stdout=StringIO())


class CleanupArchivedAttachmentsTests(SubmissionTestCase):
    """归档批次附件清理：dry-run 清单、快照先行与保留期过滤（#180）。"""

    def _file_storage(self):
        return Attachment._meta.get_field("file").storage

    def _archived_batch_with_file(self, name, days_ago):
        batch = Batch.objects.create(name=name, group=self.group)
        Batch.objects.filter(pk=batch.pk).update(
            submitted_at=timezone.now() - timedelta(days=days_ago + 5),
            archived_at=timezone.now() - timedelta(days=days_ago),
        )
        item = Item.objects.create(
            owner=self.student,
            uploaded_by=self.student,
            payer_name="张三",
            batch=batch,
            category=self.category,
            title="归档条目",
            actual_amount=Decimal("10.00"),
            position=Item.next_position(),
            status=Item.STATUS_APPROVED,
        )
        attachment = Attachment(item=item, kind=Attachment.KIND_PAYMENT)
        attachment.file.save(f"{name}.png", ContentFile(PNG_1X1), save=True)
        return batch, attachment

    def test_dry_run_lists_only_expired_archives(self):
        old_batch, _old_attachment = self._archived_batch_with_file("旧批", days_ago=40)
        recent_batch, _recent_attachment = self._archived_batch_with_file("新批", days_ago=5)
        output = StringIO()
        call_command("cleanup_archived_attachments", "--days", "30", stdout=output)
        text = output.getvalue()
        self.assertIn("旧批", text)
        self.assertNotIn("新批", text)
        self.assertIn("dry-run", text)
        storage = self._file_storage()
        self.assertTrue(
            storage.exists(old_batch and Attachment.objects.get(item__batch=old_batch).file.name)
        )

    def test_execute_writes_snapshot_then_deletes_files(self):
        batch, attachment = self._archived_batch_with_file("过期批", days_ago=40)
        name = attachment.file.name
        storage = self._file_storage()
        output = StringIO()
        call_command("cleanup_archived_attachments", "--days", "30", "--execute", stdout=output)
        self.assertFalse(storage.exists(name))
        self.assertTrue(Attachment.objects.filter(pk=attachment.pk).exists())  # 行保留
        self.assertIn("导出快照", output.getvalue())
        snapshots = list((Path(settings.DELETED_BATCH_SNAPSHOT_ROOT) / "deleted-batches").iterdir())
        self.assertTrue(snapshots)
        self.assertTrue(any((path / "票据.zip").exists() for path in snapshots))

    def test_execute_marks_batch_and_skips_rerun(self):
        batch, _attachment = self._archived_batch_with_file("已清理批", days_ago=40)
        output = StringIO()
        call_command("cleanup_archived_attachments", "--days", "30", "--execute", stdout=output)
        self.assertTrue(BatchLog.objects.filter(batch=batch, action=BatchLog.ACTION_CLEAN).exists())
        rerun = StringIO()
        call_command("cleanup_archived_attachments", "--days", "30", stdout=rerun)
        self.assertIn("没有归档超过", rerun.getvalue())

    def test_execute_counts_only_existing_files(self):
        batch, attachment = self._archived_batch_with_file("部分缺失批", days_ago=40)
        extra = Attachment(item=attachment.item, kind=Attachment.KIND_PAYMENT)
        extra.file.save("missing-already.png", ContentFile(PNG_1X1), save=True)
        self._file_storage().delete(extra.file.name)  # 预先缺失，模拟上次部分清理
        output = StringIO()
        call_command("cleanup_archived_attachments", "--days", "30", "--execute", stdout=output)
        self.assertIn("已清理 1 个附件文件，另有 1 个文件此前已清理", output.getvalue())
        self.assertTrue(BatchLog.objects.filter(batch=batch, action=BatchLog.ACTION_CLEAN).exists())

    def test_partial_failure_keeps_snapshot_and_retry_reuses_it(self):
        batch, attachment = self._archived_batch_with_file("部分失败批", days_ago=40)
        extra = Attachment(item=attachment.item, kind=Attachment.KIND_PAYMENT)
        extra.file.save("second.png", ContentFile(PNG_1X1), save=True)
        storage = self._file_storage()
        snapshot_root = Path(settings.DELETED_BATCH_SNAPSHOT_ROOT, "deleted-batches")
        first_err, second_out = StringIO(), StringIO()
        real_delete = default_storage.delete

        def flaky_delete(name):
            if name == attachment.file.name:
                raise OSError("boom")
            return real_delete(name)

        with mock.patch.object(default_storage, "delete", side_effect=flaky_delete):
            call_command(
                "cleanup_archived_attachments",
                "--days",
                "30",
                "--execute",
                stdout=StringIO(),
                stderr=first_err,
            )
        self.assertTrue(storage.exists(attachment.file.name))  # 失败文件保留
        self.assertFalse(storage.exists(extra.file.name))  # 成功文件已删，副本只在快照里
        self.assertFalse(BatchLog.objects.filter(action=BatchLog.ACTION_CLEAN).exists())
        snapshots = list(snapshot_root.glob(f"*-{batch.pk}-*"))
        self.assertEqual(len(snapshots), 1)
        self.assertTrue((snapshots[0] / "failed.json").exists())
        self.assertIn("快照", first_err.getvalue())
        # 重试：复用同一份快照，不新建，剩余文件清理成功并清掉失败清单
        call_command(
            "cleanup_archived_attachments",
            "--days",
            "30",
            "--execute",
            stdout=second_out,
            stderr=StringIO(),
        )
        self.assertIn("复用快照", second_out.getvalue())
        self.assertEqual(len(list(snapshot_root.glob(f"*-{batch.pk}-*"))), 1)
        self.assertFalse(storage.exists(attachment.file.name))
        self.assertTrue(BatchLog.objects.filter(batch=batch, action=BatchLog.ACTION_CLEAN).exists())
        self.assertFalse((snapshots[0] / "failed.json").exists())

    def test_retry_failure_keeps_reused_snapshot(self):
        batch, attachment = self._archived_batch_with_file("重试失败批", days_ago=40)
        extra = Attachment(item=attachment.item, kind=Attachment.KIND_PAYMENT)
        extra.file.save("second.png", ContentFile(PNG_1X1), save=True)
        storage = self._file_storage()
        snapshot_root = Path(settings.DELETED_BATCH_SNAPSHOT_ROOT, "deleted-batches")
        real_delete = default_storage.delete

        def flaky_delete(name):
            if name == attachment.file.name:
                raise OSError("boom")
            return real_delete(name)

        with mock.patch.object(default_storage, "delete", side_effect=flaky_delete):
            call_command(
                "cleanup_archived_attachments",
                "--days",
                "30",
                "--execute",
                stdout=StringIO(),
                stderr=StringIO(),
            )
        err = StringIO()
        with mock.patch.object(default_storage, "delete", side_effect=OSError("boom")):
            call_command(
                "cleanup_archived_attachments",
                "--days",
                "30",
                "--execute",
                stdout=StringIO(),
                stderr=err,
            )
        # 复用的快照里存着首轮已删除文件的副本，重试再失败也不能回退
        self.assertNotIn("本轮快照已回退", err.getvalue())
        self.assertEqual(len(list(snapshot_root.glob(f"*-{batch.pk}-*"))), 1)
        self.assertTrue(storage.exists(attachment.file.name))
        self.assertFalse(BatchLog.objects.filter(action=BatchLog.ACTION_CLEAN).exists())

    def test_retry_reuses_snapshot_with_bracket_in_batch_name(self):
        batch, attachment = self._archived_batch_with_file("批次[1]", days_ago=40)
        extra = Attachment(item=attachment.item, kind=Attachment.KIND_PAYMENT)
        extra.file.save("second.png", ContentFile(PNG_1X1), save=True)
        real_delete = default_storage.delete

        def flaky_delete(name):
            if name == attachment.file.name:
                raise OSError("boom")
            return real_delete(name)

        with mock.patch.object(default_storage, "delete", side_effect=flaky_delete):
            call_command(
                "cleanup_archived_attachments",
                "--days",
                "30",
                "--execute",
                stdout=StringIO(),
                stderr=StringIO(),
            )
        second_out, second_err = StringIO(), StringIO()
        with mock.patch.object(default_storage, "delete", side_effect=OSError("boom")):
            call_command(
                "cleanup_archived_attachments",
                "--days",
                "30",
                "--execute",
                stdout=second_out,
                stderr=second_err,
            )
        # 名字里的 [] 不能让 glob 匹配失败，否则重试会再建一份完整快照：
        # 匹配成功走复用分支；匹配失败时 build_snapshot 对已有目录抛
        # FileExistsError，stderr 会记“写入导出快照失败”
        self.assertNotIn("本轮快照已回退", second_err.getvalue())
        self.assertNotIn("写入导出快照失败", second_err.getvalue())
        snapshots = list(Path(settings.DELETED_BATCH_SNAPSHOT_ROOT, "deleted-batches").iterdir())
        self.assertEqual(len(snapshots), 1)

    def test_execute_rolls_back_snapshot_when_nothing_deleted(self):
        batch, attachment = self._archived_batch_with_file("全失败批", days_ago=40)
        storage = self._file_storage()
        snapshot_root = Path(settings.DELETED_BATCH_SNAPSHOT_ROOT, "deleted-batches")
        err = StringIO()
        with mock.patch.object(default_storage, "delete", side_effect=OSError("boom")):
            call_command(
                "cleanup_archived_attachments",
                "--days",
                "30",
                "--execute",
                stdout=StringIO(),
                stderr=err,
            )
        self.assertIn("本轮快照已回退", err.getvalue())
        self.assertTrue(storage.exists(attachment.file.name))
        self.assertEqual(list(snapshot_root.glob(f"*-{batch.pk}-*")), [])
        self.assertFalse(BatchLog.objects.filter(action=BatchLog.ACTION_CLEAN).exists())

    def test_execute_skips_batch_when_snapshot_fails(self):
        batch, attachment = self._archived_batch_with_file("快照失败批", days_ago=40)
        storage = self._file_storage()
        with mock.patch.object(
            batch_deletion, "build_snapshot", side_effect=RuntimeError("磁盘满")
        ):
            call_command(
                "cleanup_archived_attachments", "--days", "30", "--execute", stdout=StringIO()
            )
        self.assertTrue(storage.exists(attachment.file.name))
