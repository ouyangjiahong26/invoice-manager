"""媒体目录隔离 mixin：供 TestCase 与 TransactionTestCase 的测试基类共用（#171）。"""

import tempfile

from django.test import override_settings


class MediaIsolationMixin:
    """把 MEDIA_ROOT 与 DELETED_BATCH_SNAPSHOT_ROOT 隔离到用例专属的临时目录。

    原逻辑在 SubmissionTestCase.setUp 内；并发用例的基类（TransactionTestCase
    系）也需要同一隔离，否则附件会写进仓库 media-dev/ 且并行 worker 互相污染。
    """

    def setUp(self):
        self.media_root = self.enterContext(tempfile.TemporaryDirectory(ignore_cleanup_errors=True))
        self.enterContext(override_settings(MEDIA_ROOT=self.media_root))
        # 快照根与生产一致放在 media 之外，同样按用例隔离，避免写进仓库 snapshots/
        self.snapshot_root = self.enterContext(
            tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        )
        self.enterContext(override_settings(DELETED_BATCH_SNAPSHOT_ROOT=self.snapshot_root))
        super().setUp()
