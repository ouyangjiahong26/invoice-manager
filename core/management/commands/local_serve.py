"""本地服务入口：初始化数据目录，然后在回环端口提供本地服务。

由 local/entry.py 调用（PyInstaller 打包后的可执行文件、Tauri 桌面壳的
sidecar 与开发态共用）。每次启动都执行迁移与静态文件收集，升级安装后的
新迁移在下次启动生效；首次启动额外生成本地管理员账号（写入凭据文件）
与演示数据，完成后写标记文件。服务用 waitress 在 127.0.0.1:<端口> 上提供
WSGI 服务，静态文件由 whitenoise 下发。

启动失败统一抛 StartupError，带一句可操作的中文原因，由入口格式化输出。
同一数据目录只允许一个服务进程：单实例锁失败时读出已运行实例的端口写进
错误信息。桌面壳异常退出会关闭 stdin 管道，看门狗线程读到 EOF 就退出
进程，避免残留孤儿服务。
"""

import contextlib
import os
import secrets
import stat
import threading
import webbrowser
from pathlib import Path

from config.local import pick_free_port
from core.filelocks import lock_ex_nb, unlock
from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.core.management.base import BaseCommand

BOOTSTRAP_MARKER = ".bootstrapped"
CREDENTIALS_FILENAME = "first-run-credentials.txt"
ADMIN_USERNAME = "admin"
LOCK_FILENAME = "server.lock"
DEMO_ACCOUNTS_HINT = (
    "演示账号 demo_admin、demo_student、demo_student2、demo_invoice 的口令是公开的"
    " demo-pass-2026，正式使用前请在 /admin/ 停用或修改这些账号。"
)


class StartupError(Exception):
    """启动失败，信息面向最终用户，一句话说明原因与下一步。"""


def credentials_text(password: str, port: int) -> str:
    """首次启动与口令重置共用的凭据文件内容。口令重置时端口未知，省略地址行。"""
    data_dir = Path(settings.DATA_DIR)
    lines = [
        f"用户名 {ADMIN_USERNAME}",
        f"密码 {password}",
        "",
        "这是本地管理员账号，登录后请自行修改密码。",
    ]
    if port > 0:
        lines.append(f"服务地址 http://127.0.0.1:{port}/")
    lines.extend([f"数据目录 {data_dir}", DEMO_ACCOUNTS_HINT, ""])
    return "\n".join(lines)


def _write_credentials(data_dir: Path, password: str, port: int) -> Path:
    credentials = data_dir / CREDENTIALS_FILENAME
    credentials.write_text(credentials_text(password, port), encoding="utf-8")
    # Windows 的 FAT 文件系统不支持 POSIX 权限，失败忽略
    with contextlib.suppress(OSError):
        os.chmod(credentials, 0o600)
    return credentials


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


def acquire_instance_lock(data_dir: Path):
    """尝试拿单实例锁。拿到返回 (文件描述符, 锁文件路径)，已有实例运行时返回 None。"""
    lock_file = data_dir / LOCK_FILENAME
    fd = os.open(lock_file, os.O_RDWR | os.O_CREAT, 0o600)
    if not lock_ex_nb(fd):
        os.close(fd)
        return None
    return fd, lock_file


def write_lock_port(fd: int, port: int) -> None:
    """把本实例的端口写进锁文件，供下一个进程在“已在运行”提示里使用。"""
    os.ftruncate(fd, 0)
    os.lseek(fd, 0, os.SEEK_SET)
    os.write(fd, f"port={port}\n".encode())


def read_lock_port(lock_file: Path) -> int | None:
    """读锁文件里记录的端口，文件缺失或内容不含端口时返回 None。"""
    try:
        text = lock_file.read_text(encoding="utf-8")
    except OSError:
        return None
    for line in text.splitlines():
        if line.startswith("port="):
            with contextlib.suppress(ValueError):
                return int(line[5:])
    return None


def release_instance_lock(fd: int, lock_file: Path) -> None:
    """释放单实例锁并清空锁文件内容。

    不删除文件：先解锁再 unlink 会让下一个进程锁住已脱离目录的 inode，
    与新建的锁文件并存出极窄的双实例窗口。残留文件不阻塞下次启动，
    清空端口内容即可。
    """
    with contextlib.suppress(OSError):
        unlock(fd)
    os.close(fd)
    with contextlib.suppress(OSError):
        fd = os.open(lock_file, os.O_WRONLY)
        try:
            os.ftruncate(fd, 0)
        finally:
            os.close(fd)


def reset_admin_password(port: int) -> str:
    """重置本地管理员口令并重写凭据文件，返回新口令。账号缺失时一并创建。"""
    user_model = get_user_model()
    user = user_model.objects.filter(username=ADMIN_USERNAME).first()
    if user is None:
        user = user_model.objects.create_superuser(ADMIN_USERNAME, "", "placeholder-not-used")
    password = secrets.token_urlsafe(12)
    user.set_password(password)
    user.save(update_fields=["password"])
    _write_credentials(Path(settings.DATA_DIR), password, port)
    return password


class Command(BaseCommand):
    help = "初始化本地数据目录并在回环端口提供本地服务"

    def add_arguments(self, parser):
        parser.add_argument("--port", type=int, default=0, help="HTTP 端口，0 表示自动选择空闲端口")

    def handle(self, *args, **options):
        port = int(options["port"])
        if port <= 0:
            port = pick_free_port()
        data_dir = Path(settings.DATA_DIR)
        lock = acquire_instance_lock(data_dir)
        if lock is None:
            running = read_lock_port(data_dir / LOCK_FILENAME)
            address = f"http://127.0.0.1:{running}/" if running else "（端口未知）"
            raise StartupError(
                f"服务已在运行：{address} 若确认没有在运行，删除 {data_dir / LOCK_FILENAME} 后重试。"
            )
        lock_fd, lock_file = lock
        write_lock_port(lock_fd, port)
        # 看门狗要先于首次初始化启用：初始化期间壳被杀时服务才能随 stdin
        # 关闭退出，不会在初始化完成后变成孤儿进程
        start_stdin_watchdog()
        try:
            self._bootstrap(port)
            server = self._create_server(port)
            self._print_banner(port, data_dir)
            if os.environ.get("INVOICE_OPEN_BROWSER") == "1":
                webbrowser.open(f"http://127.0.0.1:{port}/")
            try:
                server.run()
            except KeyboardInterrupt:
                self.stdout.write("服务已停止")
        finally:
            release_instance_lock(lock_fd, lock_file)

    def _print_banner(self, port: int, data_dir: Path) -> None:
        credentials = data_dir / CREDENTIALS_FILENAME
        log_file = data_dir / "logs" / "local-server.log"
        self.stdout.write(f"报销管理系统本地服务 v{settings.APP_VERSION}")
        self.stdout.write(f"服务地址 http://127.0.0.1:{port}/")
        self.stdout.write(f"数据目录 {data_dir}")
        if credentials.is_file():
            self.stdout.write(f"管理员账号见 {credentials}")
        self.stdout.write(f"日志文件 {log_file}")
        self.stdout.write("停止服务：按 Ctrl+C，或直接关闭本窗口")

    def _create_server(self, port: int):
        from config.wsgi import application
        from waitress import create_server

        try:
            return create_server(
                application,
                host="127.0.0.1",
                port=port,
                threads=4,
                channel_timeout=300,
                ident="invoice-manager",
            )
        except OSError as exc:
            raise StartupError(
                f"端口 {port} 已被占用或不可用（{exc}）。用 --port 指定其他端口后重试。"
            ) from exc

    def _bootstrap(self, port: int):
        data_dir = Path(settings.DATA_DIR)
        marker = data_dir / BOOTSTRAP_MARKER
        try:
            data_dir.mkdir(parents=True, exist_ok=True)
            Path(settings.MEDIA_ROOT).mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise StartupError(f"无法创建数据目录 {data_dir}：{exc}") from exc
        # 迁移与静态文件收集每次启动都执行：升级安装后，新迁移在下次启动生效
        try:
            call_command("migrate", interactive=False)
        except Exception as exc:
            raise StartupError(f"数据库初始化失败：{exc}") from exc
        try:
            call_command("collectstatic", interactive=False, verbosity=0)
        except Exception as exc:
            raise StartupError(f"静态文件收集失败：{exc}") from exc
        if marker.exists():
            return
        self.stdout.write("首次启动：生成本地管理员与演示数据")
        try:
            self._ensure_admin(port)
        except Exception as exc:
            raise StartupError(f"创建本地管理员失败：{exc}") from exc
        try:
            call_command("seed_demo_data", "--force")
        except Exception as exc:
            raise StartupError(f"生成演示数据失败：{exc}") from exc
        marker.write_text("local bootstrap ok\n", encoding="utf-8")

    def _ensure_admin(self, port: int):
        user_model = get_user_model()
        if user_model.objects.filter(username=ADMIN_USERNAME).exists():
            return
        password = secrets.token_urlsafe(12)
        user_model.objects.create_superuser(ADMIN_USERNAME, "", password)
        credentials = _write_credentials(Path(settings.DATA_DIR), password, port)
        self.stdout.write(f"本地管理员账号已写入 {credentials}")
