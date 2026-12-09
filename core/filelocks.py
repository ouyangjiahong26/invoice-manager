"""跨平台的文件锁：POSIX 用 fcntl.flock，Windows 用 msvcrt.locking。

两处使用（批量上传会话的 meta 锁与导出缓存的批次锁）都只需要
互斥与尝试性加锁两个语义，本模块统一成 lock_ex、lock_ex_nb 与 unlock。

Windows 的 msvcrt.locking 按当前文件位置锁一个字节区间：调用前先 seek 到 0，
加锁与解锁锁的是同一字节，语义与 flock 的整文件锁一致。LK_LOCK 在区间被占
用时最多重试 10 秒后抛 OSError，与 flock 的阻塞语义近似但不完全相同；
当前两个调用方都在多进程低频路径上，等待行为可接受。"""

import os

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None
    import msvcrt


def _seek0(fd) -> None:
    """把文件位置归零，msvcrt.locking 的区间从这里开始。"""
    os.lseek(fd, 0, os.SEEK_SET)


def lock_ex(fd) -> None:
    """对已打开的文件描述符加独占锁，锁区间占用时等待。"""
    if fcntl is not None:
        fcntl.flock(fd, fcntl.LOCK_EX)
    else:
        _seek0(fd)
        msvcrt.locking(fd, msvcrt.LK_LOCK, 1)


def lock_ex_nb(fd) -> bool:
    """尝试加独占锁，锁区间被占用时返回 False。"""
    if fcntl is not None:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        return True
    _seek0(fd)
    try:
        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
    except OSError as exc:
        # msvcrt.locking 失败抛的 OSError 带 errno：锁被占用是 EACCES(13)
        # 或 EDEADLOCK(36)；其他 errno 是权限或句柄等真实故障，吞掉会把
        # 故障伪装成锁忙，照常抛出让调用方看到。
        if exc.errno not in (13, 36):
            raise
        return False
    return True


def unlock(fd) -> None:
    """释放锁，区间与加锁时一致。"""
    if fcntl is not None:
        fcntl.flock(fd, fcntl.LOCK_UN)
    else:
        _seek0(fd)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
