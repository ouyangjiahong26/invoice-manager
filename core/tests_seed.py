"""演示数据命令的行为测试。"""

import json
import tempfile
from decimal import Decimal
from pathlib import Path

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase, override_settings
from django.utils import timezone

from core.models import Attachment, Batch, Item
from core.validation import check_item


class SeedDemoDataTests(TestCase):
    def setUp(self):
        self.media = tempfile.mkdtemp(prefix="demo-seed-")
        self.override = override_settings(MEDIA_ROOT=Path(self.media), DEBUG=False)
        self.override.enable()
        self.addCleanup(self.override.disable)
        self.export = Path(self.media) / "capture-config.json"

    def run_seed(self, *args):
        call_command("seed_demo_data", "--force", f"--export={self.export}", *args)

    def test_creates_two_groups_and_demo_accounts(self):
        self.run_seed()
        self.assertTrue(Group.objects.filter(name="演示组").exists())
        self.assertTrue(Group.objects.filter(name="归档演示组").exists())
        self.assertTrue(get_user_model().objects.filter(username="demo_admin").exists())

    def test_covers_three_batch_states_and_attachment_kinds(self):
        self.run_seed()
        self.assertTrue(
            Batch.objects.filter(archived_at__isnull=True, submitted_at__isnull=True).exists()
        )
        self.assertTrue(
            Batch.objects.filter(archived_at__isnull=True, submitted_at__isnull=False).exists()
        )
        self.assertTrue(Batch.objects.filter(archived_at__isnull=False).exists())
        kinds = set(Attachment.objects.values_list("kind", flat=True))
        for kind in (
            Attachment.KIND_INVOICE,
            Attachment.KIND_PAYMENT,
            Attachment.KIND_REFUND,
            Attachment.KIND_DISCOUNT,
            Attachment.KIND_DEDUCTION,
            Attachment.KIND_ORDER,
            Attachment.KIND_SUPPORT,
            Attachment.KIND_ITEM,
        ):
            self.assertIn(kind, kinds)

    def test_has_split_group_and_warning_case(self):
        self.run_seed()
        self.assertEqual(
            Item.objects.exclude(split_group="").values("split_group").distinct().count(), 1
        )
        warning = Item.objects.filter(actual_amount__gt=100, invoice_amount=100).first()
        self.assertIsNotNone(warning)
        messages = check_item(warning)
        self.assertTrue(
            any("实付" in message and "差额" in message for message in messages),
            messages,
        )

    def test_second_run_keeps_counts(self):
        self.run_seed()
        counts = (
            Item.objects.count(),
            Attachment.objects.count(),
            Batch.objects.count(),
        )
        payment = Attachment.objects.filter(
            item__title="拆分组 显示器支架", kind=Attachment.KIND_PAYMENT
        ).first()
        self.assertIsNotNone(payment)
        payment.amount = Decimal("1.00")
        payment.order_no = "stale"
        payment.save()
        self.run_seed()
        self.assertEqual(
            (Item.objects.count(), Attachment.objects.count(), Batch.objects.count()), counts
        )
        payment.refresh_from_db()
        self.assertEqual(str(payment.amount), "198.00")
        self.assertEqual(payment.order_no, "4200001234202611205555666677")

    def test_reset_rebuilds_without_duplicates(self):
        self.run_seed()
        self.run_seed("--reset")
        self.assertEqual(
            Item.objects.count(),
            json.loads(self.export.read_text(encoding="utf-8"))["counts"]["total"],
        )

    def test_refuses_without_force_outside_debug(self):
        with self.assertRaises(CommandError):
            call_command("seed_demo_data", f"--export={self.export}")

    def test_exports_capture_config(self):
        self.run_seed()
        config = json.loads(self.export.read_text(encoding="utf-8"))
        self.assertEqual({entry["name"] for entry in config["groups"]}, {"演示组", "归档演示组"})
        self.assertEqual(set(config["batches"]), {"unreported", "submitted", "archived"})
        self.assertIn("panel", config["items"])
        self.assertEqual(set(config["users"]), {"admin", "student", "student2", "invoice_manager"})
        self.assertTrue(config["allowlist"]["names"])
        self.assertIn("q", config["filters"])

    def test_timestamps_are_fixed_for_repeatable_captures(self):
        self.run_seed()
        first = list(Item.objects.order_by("pk").values_list("created_at", flat=True))
        self.run_seed("--reset")
        second = list(Item.objects.order_by("pk").values_list("created_at", flat=True))
        self.assertEqual(first, second)
        self.assertEqual({timezone.localtime(stamp).hour for stamp in second}, {9})
