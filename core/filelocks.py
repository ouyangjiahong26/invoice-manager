"""跨平台的文件锁：POSIX 用 fcntl.flock，Windows 用 msvcrt.locking。

两处使用（批量上传会话的 meta 锁与导出缓存的批次锁）都只需要
互斥与尝试性加锁两个语义，本模块把它们统一成 lock_ex、lock_ex_nb 与 unlock。"""

import os

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None
    import msvcrt


def lock_ex(fd) -> None:
    """对已打开的文件描述符加独占锁，阻塞直到成功。"""
    if fcntl is not None:
        fcntl.flock(fd, fcntl.LOCK_EX)
    else:
        msvcrt.locking(fd, msvcrt.LK_LOCK, 1)


def lock_ex_nb(fd) -> bool:
    """尝试加独占锁，锁被占用时返回 False。"""
    if fcntl is not None:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        return True
    try:
        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
    except OSError:
        return False
    return True


def unlock(fd) -> None:
    """释放锁。"""
    if fcntl is not None:
        fcntl.flock(fd, fcntl.LOCK_UN)
    else:
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
