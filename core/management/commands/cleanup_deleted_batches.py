"""清理批次删除留痕中超过保留期的附件原始文件，删除快照长期保留。"""

from datetime import timedelta

from django.core.files.storage import default_storage
from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from core.models import BatchDeletion


class Command(BaseCommand):
    help = "清理批次删除留痕中超过保留期的附件原始文件，保留删除快照"

    def add_arguments(self, parser):
        parser.add_argument("--days", type=int, default=30, help="保留天数，缺省 30")
        parser.add_argument("--dry-run", action="store_true", help="只打印，不删除")

    def handle(self, *args, **options):
        days = options["days"]
        if days < 0:
            raise CommandError("保留天数不能为负")
        cutoff = timezone.now() - timedelta(days=days)
        rows = BatchDeletion.objects.filter(
            created_at__lt=cutoff, files_cleaned_at__isnull=True
        ).order_by("created_at")
        total_rows = rows.count()
        total_files = 0
        cleaned_files = 0
        for row in rows:
            names = list(dict.fromkeys(row.stored_files or []))
            total_files += len(names)
            if options["dry_run"]:
                self.stdout.write(
                    f"{row.created_at:%Y-%m-%d %H:%M} {row.batch_name}：{len(names)} 个文件"
                )
                continue
            failed = []
            for name in names:
                try:
                    default_storage.delete(name)
                except Exception as exc:  # 单个文件失败不阻断其余留痕
                    failed.append(name)
                    self.stderr.write(f"{row.batch_name}：删除 {name} 失败：{exc}")
            if failed:
                self.stderr.write(f"{row.batch_name}：{len(failed)} 个文件未清理，保留待下次重试")
                continue
            cleaned_files += len(names)
            row.files_cleaned_at = timezone.now()
            row.save(update_fields=["files_cleaned_at"])
        if options["dry_run"]:
            self.stdout.write(f"dry-run：{total_rows} 条留痕，{total_files} 个文件待清理")
        else:
            self.stdout.write(f"已处理 {total_rows} 条留痕，清理 {cleaned_files} 个文件")
