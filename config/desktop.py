"""桌面端原型共享的启动约定：缺省数据目录与本地空闲端口选择。

桌面壳（Tauri sidecar）与本地 Web 服务（issue #1）共用这套约定：数据目录
由 INVOICE_DATA_DIR 指定，缺省落在各平台的用户数据目录。HTTP 只监听回环
地址，端口缺省由启动方临时绑定 127.0.0.1:0 从内核取得空闲端口后传入服务。
"""

import os
import socket
import sys
from pathlib import Path

APP_DATA_SUBDIR = "invoice-manager"


def default_data_dir() -> Path:
    """按平台返回缺省数据目录：Windows 用 LOCALAPPDATA，Linux 用 XDG_DATA_HOME。"""
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return Path(base) / APP_DATA_SUBDIR
    base = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
    return Path(base) / APP_DATA_SUBDIR


def pick_free_port(host: str = "127.0.0.1") -> int:
    """从内核取得一个当前空闲的 TCP 端口。取得后立即释放，存在被抢占的窗口。"""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind((host, 0))
        return int(sock.getsockname()[1])
