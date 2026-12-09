"""巡检附件存储的孤儿文件：有文件、无 Attachment 记录（#170）。

正常路径不该产生孤儿：删除在事务提交后回收文件，写入失败回滚会清掉本次
文件。本命令兜底进程中断或存储删除失败留下的残留。批次删除留痕保留期内
的原文件不算孤儿，按留痕的原始文件路径清单排除。

附件文件先落盘、行随事务提交才可见，命令运行期间可能撞上刚写入尚未提交
的文件：--delete 删除前逐条复查数据库，并跳过最近写入的文件（写入保护期
内即使数据库里仍没有记录也不删）。建议安排在写入低谷时段执行。
"""

from datetime import timedelta

from django.core.files.storage import default_storage
from django.core.management.base import BaseCommand
from django.utils import timezone

from ...models import Attachment, BatchDeletion

# 刚写入的文件即使数据库里还没有记录也不删，覆盖写入到提交之间的窗口
RECENT_WRITE_GRACE = timedelta(minutes=10)


def _walk(storage, prefix):
    """递归列出 storage 下 prefix 目录里的全部文件名，名字带目录前缀。"""
    directories, files = storage.listdir(prefix)
    for name in files:
        yield prefix + name
    for directory in directories:
        yield from _walk(storage, f"{prefix}{directory}/")


class Command(BaseCommand):
    help = "列出附件存储里没有数据库记录的孤儿文件，--delete 一并删除（10 分钟内写入的文件不删）"

    def add_arguments(self, parser):
        parser.add_argument("--delete", action="store_true", help="删除找到的孤儿文件")

    def handle(self, *args, **options):
        known = set(Attachment.objects.exclude(file="").values_list("file", flat=True))
        known |= {
            name
            for row in BatchDeletion.objects.filter(files_cleaned_at__isnull=True)
            for name in (row.stored_files or [])
        }
        orphans = sorted(set(_walk(default_storage, "attachments/")) - known)
        if not orphans:
            self.stdout.write("没有孤儿文件。")
            return
        for name in orphans:
            self.stdout.write(name)
        self.stdout.write(f"共 {len(orphans)} 个孤儿文件。")
        if not options["delete"]:
            self.stdout.write("加 --delete 删除以上文件。")
            return
        skipped = self._delete_orphans(orphans)
        if skipped:
            self.stdout.write(
                self.style.WARNING(f"{len(skipped)} 个文件在写入保护期内，本次跳过：{skipped}")
            )
        self.stdout.write(self.style.SUCCESS(f"已删除 {len(orphans) - len(skipped)} 个孤儿文件。"))

    def _delete_orphans(self, orphans):
        """逐条复查后删除，返回写入保护期内跳过的文件名列表。"""
        skipped = []
        now = timezone.now()
        for name in orphans:
            # 删除前复查数据库：--delete 运行期间可能有附件刚落盘尚未提交
            if Attachment.objects.filter(file=name).exists():
                continue
            try:
                modified = default_storage.get_modified_time(name)
            except (NotImplementedError, OSError):
                modified = None
            if modified is not None and now - modified < RECENT_WRITE_GRACE:
                skipped.append(name)
                continue
            default_storage.delete(name)
        return skipped
