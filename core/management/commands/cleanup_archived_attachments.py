"""列出并清理超过保留期的已归档批次附件，清理前写入导出快照（#180）。

快照写到 media 之外（settings.DELETED_BATCH_SNAPSHOT_ROOT），不抵消清理释放的空间；
清理完成的批次记 BatchLog 留痕，不再重复进入清单。
"""

import contextlib
import json
from datetime import timedelta
from pathlib import Path

from django.core.files.storage import default_storage
from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from core import batch_deletion
from core.attachments import human_size
from core.models import Batch, BatchLog


class Command(BaseCommand):
    help = (
        "列出超过保留期的已归档批次及其附件字节清单（缺省 dry-run）；"
        "带 --execute 时逐批写入导出快照后删除附件原文件，快照失败整批跳过"
    )

    def add_arguments(self, parser):
        parser.add_argument("--days", type=int, required=True, help="归档保留天数")
        parser.add_argument("--execute", action="store_true", help="执行清理，缺省只列清单")

    def handle(self, *args, **options):
        days = options["days"]
        if days <= 0:
            raise CommandError("保留天数必须为正整数")
        cutoff = timezone.now() - timedelta(days=days)
        batches = list(
            Batch.objects.filter(archived_at__isnull=False, archived_at__lt=cutoff)
            .exclude(logs__action=BatchLog.ACTION_CLEAN)
            .select_related("group")
            .order_by("archived_at")
        )
        if not batches:
            self.stdout.write(f"没有归档超过 {days} 天的批次。")
            return
        rows = self._collect(batches)
        if not options["execute"]:
            self.stdout.write("dry-run：加 --execute 写入导出快照后清理以上附件文件。")
            return
        self._execute(rows)

    def _collect(self, batches):
        """逐批读取条目与附件文件清单，输出清单与合计，返回 (批次, 条目, 文件) 行。"""
        rows = []
        total_files = 0
        total_bytes = 0
        for batch in batches:
            items = batch_deletion.load_items(batch)
            entries = []
            for item in items:
                for attachment in item.attachments.all():
                    if not attachment.file:
                        continue
                    try:
                        size = attachment.file.size
                    except (OSError, ValueError):
                        size = 0
                    entries.append((attachment.file.name, size))
            total_files += len(entries)
            total_bytes += sum(size for _name, size in entries)
            rows.append((batch, items, entries))
            self.stdout.write(
                f"{timezone.localtime(batch.archived_at):%Y-%m-%d} {batch.group.name} / "
                f"{batch.name}：{len(entries)} 个附件文件，"
                f"{human_size(sum(size for _name, size in entries))}"
            )
        self.stdout.write(
            f"共 {len(rows)} 个批次、{total_files} 个附件文件、{human_size(total_bytes)}"
        )
        return rows

    def _execute(self, rows):
        cleaned_batches = 0
        cleaned_files = 0
        for batch, items, entries in rows:
            try:
                existing = batch_deletion.find_snapshot(batch)
                if existing:
                    snapshot = existing
                else:
                    summary = batch_deletion.summarize(items)
                    snapshot = batch_deletion.build_snapshot(batch, summary, actor=None)
            except Exception as exc:  # 快照失败整批跳过，不动任何文件
                self.stderr.write(f"{batch.name}：写入导出快照失败，整批跳过：{exc}")
                continue
            deleted = 0
            skipped = 0
            failed = []
            for name, _size in entries:
                if not default_storage.exists(name):
                    skipped += 1  # 此前已清理，复核存在性后不再计数
                    continue
                try:
                    default_storage.delete(name)
                    deleted += 1
                except Exception as exc:  # 单个文件失败不阻断整批其余文件
                    failed.append(name)
                    self.stderr.write(f"{batch.name}：删除 {name} 失败：{exc}")
            if failed:
                # 失败批次不记清理留痕，批次下次仍进清单重试
                self._note_failure(batch.name, snapshot, existing, deleted, failed)
                continue
            if existing:
                self._clear_failure_note(snapshot)  # 上轮失败清单已全部处理完
            BatchLog.objects.create(batch=batch, action=BatchLog.ACTION_CLEAN, actor=None)
            cleaned_batches += 1
            cleaned_files += deleted
            note = f"，另有 {skipped} 个文件此前已清理" if skipped else ""
            reused = "复用快照" if existing else "导出快照"
            self.stdout.write(
                f"{batch.name}：已清理 {deleted} 个附件文件{note}，{reused} {snapshot.relative}"
            )
        self.stdout.write(
            self.style.SUCCESS(f"已清理 {cleaned_batches} 个批次、{cleaned_files} 个附件文件")
        )

    def _note_failure(self, batch_name, snapshot, reused, deleted, failed):
        """按本轮删除进度处理失败批次，不记清理留痕。

        复用的快照一律保留：里面存着之前轮次已删除文件的副本，回退等于丢票据
        （重试全失败时本轮 deleted 恒为 0，不能据此回退）。新建的快照只在本轮
        一个都没删掉时回退，原件都在，无副本丢失，快照桶不积累；本轮有删除则
        保留并记失败清单，重试复用。失败清单都写入快照目录的 failed.json。
        """
        if not reused and deleted == 0:
            batch_deletion.remove_snapshot(snapshot)
            self.stderr.write(
                f"{batch_name}：{len(failed)} 个文件未删除，本轮快照已回退，待下次重试"
            )
            return
        Path(snapshot.absolute, "failed.json").write_text(
            json.dumps(
                {"failed_at": timezone.localtime().isoformat(), "failed_files": failed},
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
        self.stderr.write(
            f"{batch_name}：{len(failed)} 个文件未删除，快照 {snapshot.relative} 保留，"
            "失败清单已记入 failed.json，待下次重试"
        )

    def _clear_failure_note(self, snapshot):
        with contextlib.suppress(OSError):
            Path(snapshot.absolute, "failed.json").unlink()
