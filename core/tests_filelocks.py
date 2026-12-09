"""core.filelocks 的分支覆盖。

Linux 上 fcntl 真实可用，验证 POSIX 分支；Windows 分支 mock 掉 msvcrt，
验证 seek 与错误码判断的逻辑，真机行为由 CI 的 check-windows 作业把守。"""

import os
import tempfile
import unittest.mock as mock

from django.test import SimpleTestCase

from . import filelocks


class PosixBranchTests(SimpleTestCase):
    def test_lock_ex_nb_locks_and_unlocks(self):
        with tempfile.TemporaryFile() as handle:
            fd = handle.fileno()
            self.assertIs(filelocks.lock_ex_nb(fd), True)

            filelocks.unlock(fd)

    def test_lock_ex_blocks_then_unlock(self):
        with tempfile.TemporaryFile() as handle:
            fd = handle.fileno()
            filelocks.lock_ex(fd)
            filelocks.unlock(fd)
            filelocks.lock_ex(fd)
            filelocks.unlock(fd)


class WindowsBranchTests(SimpleTestCase):
    """mock msvcrt 与 fcntl 缺席，走 Windows 分支的逻辑。"""

    def _patched(self, locking_side_effect):
        msvcrt = mock.Mock(locking=locking_side_effect)
        return mock.patch.multiple(
            filelocks, fcntl=None, msvcrt=msvcrt,
            create=True,
        )

    def test_lock_ex_nb_seeks_to_zero_and_locks(self):
        with tempfile.TemporaryFile() as handle:
            fd = handle.fileno()
            handle.write(b'x' * 10)
            handle.flush()
            handle.seek(5)
            with mock.patch.object(os, 'lseek') as lseek:
                with self._patched(mock.Mock()):
                    self.assertIs(filelocks.lock_ex_nb(fd), True)
                lseek.assert_any_call(fd, 0, os.SEEK_SET)

    def test_lock_ex_nb_busy_errno_returns_false(self):
        err = OSError(13, 'Permission denied')
        with tempfile.TemporaryFile() as handle:
            fd = handle.fileno()
            with self._patched(mock.Mock(side_effect=err)):
                self.assertIs(filelocks.lock_ex_nb(fd), False)

    def test_lock_ex_nb_other_errno_raises(self):
        err = OSError(22, 'Invalid argument')
        with tempfile.TemporaryFile() as handle:
            fd = handle.fileno()
            with self._patched(mock.Mock(side_effect=err)):
                with self.assertRaises(OSError):
                    filelocks.lock_ex_nb(fd)

    def test_unlock_seeks_to_zero(self):
        with tempfile.TemporaryFile() as handle:
            fd = handle.fileno()
            with mock.patch.object(os, 'lseek') as lseek:
                with self._patched(mock.Mock()):
                    filelocks.unlock(fd)
                lseek.assert_any_call(fd, 0, os.SEEK_SET)
