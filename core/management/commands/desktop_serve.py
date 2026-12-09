"""桌面端原型的服务入口：初始化数据目录，然后在回环端口提供本地服务。

由 desktop/entry.py 调用（PyInstaller 打包后的 sidecar 与开发态共用）。
每次启动都执行迁移与静态文件收集，升级安装后的新迁移在下次启动生效；
首次启动额外生成本地管理员账号（写入凭据文件）与演示数据，完成后写
标记文件。之后在 127.0.0.1:<端口> 上以 runserver --insecure --noreload
提供服务。桌面壳异常退出会关闭 stdin 管道，看门狗线程读到 EOF 就退出
进程，避免残留孤儿服务。
"""

import os
import secrets
import stat
import threading
from pathlib import Path

from config.desktop import pick_free_port
from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.core.management.base import BaseCommand
import contextlib

BOOTSTRAP_MARKER = ".bootstrapped"
CREDENTIALS_FILENAME = "first-run-credentials.txt"
ADMIN_USERNAME = "admin"


def stdin_is_pipe(fd: int = 0) -> bool:
    """stdin 是不是可阻塞读的管道。终端、重定向文件或无效句柄时不启用看门狗。"""
    try:
        return stat.S_ISFIFO(os.fstat(fd).st_mode)
    except OSError:
        return False


def start_stdin_watchdog(fd: int = 0) -> bool:
    """启动看门狗线程：stdin 管道读到 EOF 就退出进程。返回是否启用。"""

    def _watch() -> None:
        # 只有 EOF（父进程已死或管道关闭）才退出；父进程写来的数据不触发退出
        while True:
            try:
                data = os.read(fd, 1)
            except OSError:
                os._exit(0)
            if not data:
                os._exit(0)

    if not stdin_is_pipe(fd):
        return False
    threading.Thread(target=_watch, daemon=True, name="stdin-watchdog").start()
    return True


class Command(BaseCommand):
    help = "初始化桌面端数据目录并在回环端口提供本地服务"

    def add_arguments(self, parser):
        parser.add_argument("--port", type=int, default=0, help="HTTP 端口，0 表示自动选择空闲端口")

    def handle(self, *args, **options):
        port = int(options["port"])
        if port <= 0:
            port = pick_free_port()
        # 看门狗要先于首次初始化启用：初始化期间壳被杀时服务才能随 stdin
        # 关闭退出，不会在初始化完成后变成孤儿进程
        start_stdin_watchdog()
        self._bootstrap()
        self.stdout.write(f"desktop-serve listening on 127.0.0.1:{port}")
        call_command("runserver", "--noreload", "--insecure", f"127.0.0.1:{port}")

    def _bootstrap(self):
        data_dir = Path(settings.DATA_DIR)
        marker = data_dir / BOOTSTRAP_MARKER
        data_dir.mkdir(parents=True, exist_ok=True)
        Path(settings.MEDIA_ROOT).mkdir(parents=True, exist_ok=True)
        # 迁移与静态文件收集每次启动都执行：升级安装后，新迁移在下次启动生效
        call_command("migrate", interactive=False)
        call_command("collectstatic", interactive=False, verbosity=0)
        if marker.exists():
            return
        self.stdout.write("首次启动：生成本地管理员与演示数据")
        self._ensure_admin()
        call_command("seed_demo_data", "--force")
        marker.write_text("desktop bootstrap ok\n", encoding="utf-8")

    def _ensure_admin(self):
        user_model = get_user_model()
        if user_model.objects.filter(username=ADMIN_USERNAME).exists():
            return
        password = secrets.token_urlsafe(12)
        user_model.objects.create_superuser(ADMIN_USERNAME, "", password)
        credentials = Path(settings.DATA_DIR) / CREDENTIALS_FILENAME
        credentials.write_text(
            f"用户名 {ADMIN_USERNAME}\n密码 {password}\n\n"
            "这是首次启动生成的本地管理员账号，登录后请自行修改密码。\n",
            encoding="utf-8",
        )
        with contextlib.suppress(OSError):
            os.chmod(credentials, 0o600)
        self.stdout.write(f"本地管理员账号已写入 {credentials}")
