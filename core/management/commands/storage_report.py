"""附件存储监控：media 总量、按组与批次统计、剩余天数估算与告警（#180）。"""

import os
import shutil
from collections import defaultdict
from datetime import timedelta
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from core.attachments import human_size
from core.models import Attachment

CHUNK = 900  # sqlite 参数上限以内，分批按文件名回查归属
BUCKET_ACTIVE = "附件（活跃批次）"
BUCKET_ARCHIVED = "附件（已归档批次）"
BUCKET_STAGING = "暂存会话"
BUCKET_SNAPSHOT = "删除快照"
BUCKET_OTHER = "其他"
BUCKETS = (BUCKET_ACTIVE, BUCKET_ARCHIVED, BUCKET_STAGING, BUCKET_SNAPSHOT, BUCKET_OTHER)


def _static_bucket(relative):
    """attachments 之外的目录桶；attachments 归属到批次后再分活跃与已归档。

    deleted-batches 是快照挪出 media 前的历史位置，存量文件仍归快照桶。
    """
    if relative.parts[:1] == ("tmp",):
        return BUCKET_STAGING
    if relative.parts[:1] == ("deleted-batches",):
        return BUCKET_SNAPSHOT
    return BUCKET_OTHER


def _collect_files(roots, recent_cutoff):
    """遍历目录树列表，返回 (总量字节, 窗口内新增字节, 目录桶, 附件相对名到字节的映射)。

    roots 每项是 (根, 是否快照树)：快照树在 media 之外，文件全部计入快照桶；
    media 树下的 attachments 文件归属到批次后再分活跃与已归档，其余按目录归类。
    """
    total_bytes = 0
    recent_bytes = 0
    buckets = defaultdict(lambda: [0, 0])  # 字节、文件数
    attachment_files = {}
    for root, snapshot_tree in roots:
        for current, _dirs, files in os.walk(root):
            relative = Path(current).relative_to(root)
            for name in files:
                path = Path(current) / name
                stat = path.stat()
                total_bytes += stat.st_size
                if stat.st_mtime >= recent_cutoff.timestamp():
                    recent_bytes += stat.st_size
                if snapshot_tree:
                    buckets[BUCKET_SNAPSHOT][0] += stat.st_size
                    buckets[BUCKET_SNAPSHOT][1] += 1
                elif relative.parts[:1] == ("attachments",):
                    attachment_files[(relative / name).as_posix()] = stat.st_size
                else:
                    bucket = _static_bucket(relative)
                    buckets[bucket][0] += stat.st_size
                    buckets[bucket][1] += 1
    return total_bytes, recent_bytes, buckets, attachment_files


def _attachment_owners(names):
    """按文件名回查附件归属：{文件名: (批次名, 归档时间或 None, 组名)}。"""
    owners = {}
    names = list(names)
    for start in range(0, len(names), CHUNK):
        rows = Attachment.objects.filter(file__in=names[start : start + CHUNK]).values_list(
            "file",
            "item__batch__name",
            "item__batch__archived_at",
            "item__batch__group__name",
        )
        for name, batch_name, archived_at, group_name in rows:
            owners[name] = (
                batch_name or "（无批次）",
                archived_at,
                group_name or "（无组）",
            )
    return owners


def _attribute(attachment_files, owners, buckets):
    """把附件文件按归属累计进桶、按组与按批次统计，返回聚合结果。"""
    group_bytes = defaultdict(int)
    batch_bytes = defaultdict(lambda: [0, "（无组）", None])  # 字节、组名、归档时间
    for name, size in attachment_files.items():
        batch_name, archived_at, group_name = owners.get(name, ("（未知归属）", None, "（未知）"))
        bucket = BUCKET_ARCHIVED if archived_at else BUCKET_ACTIVE
        buckets[bucket][0] += size
        buckets[bucket][1] += 1
        group_bytes[group_name] += size
        batch_bytes[batch_name][0] += size
        batch_bytes[batch_name][1] = group_name
        batch_bytes[batch_name][2] = archived_at
    return group_bytes, batch_bytes


def _print_report(
    output,
    *,
    total_bytes,
    free_bytes,
    buckets,
    group_bytes,
    batch_bytes,
    recent_bytes,
    daily_bytes,
    remaining_days,
    window,
    top,
):
    output.write(f"附件存储总量：{human_size(total_bytes)}")
    output.write("按类别：")
    for bucket in BUCKETS:
        size, count = buckets[bucket]
        output.write(f"  {bucket}：{human_size(size)}（{count} 个文件）")
    output.write(f"可用磁盘：{human_size(free_bytes)}")
    if remaining_days is None:
        output.write(f"近 {window} 天无新增，无法估算剩余天数")
    else:
        output.write(
            f"近 {window} 天新增 {human_size(recent_bytes)}，日均 {human_size(daily_bytes)}，"
            f"按此增速估算剩余 {remaining_days} 天"
        )
    output.write(f"按组 Top {top}：")
    for group, size in sorted(group_bytes.items(), key=lambda item: -item[1])[:top]:
        output.write(f"  {group}：{human_size(size)}")
    output.write(f"按批次 Top {top}：")
    for batch_name, (size, group_name, archived_at) in sorted(
        batch_bytes.items(), key=lambda item: -item[1][0]
    )[:top]:
        archived_label = f"，{timezone.localtime(archived_at):%Y-%m-%d} 归档" if archived_at else ""
        output.write(f"  {group_name} / {batch_name}：{human_size(size)}{archived_label}")


class Command(BaseCommand):
    help = (
        "输出附件存储总量（含 media 与快照目录）、按组与批次统计与剩余天数估算；"
        "剩余天数低于告警阈值时以非零退出码结束（供定时任务告警）"
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--days-threshold", type=int, default=90, help="剩余天数告警阈值，缺省 90"
        )
        parser.add_argument(
            "--growth-window", type=int, default=14, help="增速统计窗口天数，缺省 14"
        )
        parser.add_argument("--top", type=int, default=10, help="按组与批次各显示前 N 名")

    def handle(self, *args, **options):
        threshold = options["days_threshold"]
        window = options["growth_window"]
        top = options["top"]
        if threshold <= 0 or window <= 0 or top <= 0:
            raise CommandError("阈值、窗口与 top 必须为正整数")

        media_root = Path(settings.MEDIA_ROOT)
        snapshot_root = Path(settings.DELETED_BATCH_SNAPSHOT_ROOT)
        roots = [(media_root, False)]
        if not snapshot_root.resolve().is_relative_to(media_root.resolve()):
            roots.append((snapshot_root, True))
        recent_cutoff = timezone.now() - timedelta(days=window)
        total_bytes, recent_bytes, buckets, attachment_files = _collect_files(roots, recent_cutoff)
        owners = _attachment_owners(attachment_files)
        group_bytes, batch_bytes = _attribute(attachment_files, owners, buckets)
        free_bytes = shutil.disk_usage(media_root).free
        daily_bytes = recent_bytes / window
        remaining_days = int(free_bytes // daily_bytes) if daily_bytes > 0 else None
        _print_report(
            self.stdout,
            total_bytes=total_bytes,
            free_bytes=free_bytes,
            buckets=buckets,
            group_bytes=group_bytes,
            batch_bytes=batch_bytes,
            recent_bytes=recent_bytes,
            daily_bytes=daily_bytes,
            remaining_days=remaining_days,
            window=window,
            top=top,
        )
        if remaining_days is not None and remaining_days < threshold:
            raise CommandError(
                f"按当前增速估算剩余 {remaining_days} 天，低于 {threshold} 天告警阈值，"
                "请安排扩容或清理"
            )
