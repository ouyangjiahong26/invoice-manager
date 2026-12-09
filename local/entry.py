"""本地服务启动入口：准备环境后交给 local_serve 管理命令。

PyInstaller 打包后用户直接运行本程序；开发态用
`python local/entry.py --port 0` 运行。Tauri 桌面壳作为 sidecar 拉起同一
入口，端口由壳从内核取得后经 --port 传入，且不设置 INVOICE_OPEN_BROWSER。

入口只做参数解析、数据目录与端口准备、单实例预检和失败信息格式化，
初始化与提供服务在 local_serve 命令里。启动失败时打印原因、数据目录、
日志文件与异常摘要，双击运行（stdin 是终端）时等待回车再退出，避免
窗口一闪而过。模块顶层只导入标准库，Django 相关导入放在函数内。
"""

import argparse
import contextlib
import os
import secrets
import sys
import traceback
from pathlib import Path

LOCK_FILENAME = "server.lock"


def _ensure_secret_key(data_dir: Path) -> None:
    key_file = data_dir / "secret_key.txt"
    if key_file.is_file():
        return
    data_dir.mkdir(parents=True, exist_ok=True)
    key_file.write_text(secrets.token_urlsafe(48) + "\n", encoding="utf-8")
    # Windows 的 FAT 文件系统不支持 POSIX 权限，失败忽略
    with contextlib.suppress(OSError):
        os.chmod(key_file, 0o600)


def _probe_writable(data_dir: Path) -> str | None:
    """确认数据目录可写。不可写时返回一句可操作的原因，可写返回 None。"""
    try:
        data_dir.mkdir(parents=True, exist_ok=True)
        probe = data_dir / ".write-probe"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
    except OSError as exc:
        return (
            f"无法写入数据目录 {data_dir}：{exc}。"
            "请用 --data-dir 指定其他目录，或检查磁盘空间与权限。"
        )
    return None


def _wait_if_tty() -> None:
    """双击运行的典型情形 stdin 是终端，等回车再退出，让用户看清错误。"""
    try:
        if sys.stdin is not None and sys.stdin.isatty():
            input("\n按回车键退出…")
    except (OSError, EOFError):
        pass


def _fail(messages: list[str], data_dir: Path) -> int:
    log_file = data_dir / "logs" / "local-server.log"
    for line in messages:
        print(line)
    print(f"数据目录 {data_dir}")
    print(f"日志文件 {log_file}")
    _wait_if_tty()
    return 1


def _print_version() -> int:
    # 只读 settings 模块的常量，不做 django.setup()
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from config.settings import APP_VERSION

    print(APP_VERSION)
    return 0


def _reset_password(data_dir: Path) -> int:
    """重置口令并输出结果，失败沿启动失败的同一套四行提示输出。"""
    os.environ["DJANGO_SETTINGS_MODULE"] = "config.settings_local"
    os.environ["INVOICE_DATA_DIR"] = str(data_dir)
    import django

    django.setup()
    from core.management.commands.local_serve import (
        acquire_instance_lock,
        read_lock_port,
        reset_admin_password,
    )

    # 先确认没有实例在运行，再动数据库
    lock = acquire_instance_lock(data_dir)
    if lock is None:
        running = read_lock_port(data_dir / LOCK_FILENAME)
        address = f"（http://127.0.0.1:{running}/）" if running else ""
        print(f"服务正在运行{address}，请先停止服务再重置口令。")
        return 1
    from django.core.management import call_command

    # 凭据查询依赖表结构，先确保迁移到位（新数据目录还没有库）
    call_command("migrate", interactive=False)
    port = int(os.environ.get("INVOICE_PORT") or "0")
    password = reset_admin_password(port)
    print(f"管理员口令已重置并写入 {data_dir / 'first-run-credentials.txt'}")
    print(f"新口令 {password}")
    return 0


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="发票报销管理本地服务")
    parser.add_argument("--port", type=int, default=0, help="HTTP 端口，0 表示自动选择")
    parser.add_argument(
        "--data-dir", default="", help="数据目录，缺省取 INVOICE_DATA_DIR 或平台用户数据目录"
    )
    parser.add_argument("--no-browser", action="store_true", help="启动后不自动打开浏览器")
    parser.add_argument(
        "--reset-admin-password",
        action="store_true",
        help="重置本地管理员口令并重写凭据文件，然后退出",
    )
    parser.add_argument("--version", action="store_true", help="打印版本号后退出")
    args = parser.parse_args(argv)

    if args.version:
        return _print_version()

    # PyInstaller 把 config 与 core 冻结进包内，无需仓库路径。开发态补上仓库根，
    # 且要先于任何 config 导入，否则开发态找不到包。
    if not getattr(sys, "frozen", False):
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

    from config.local import default_data_dir, pick_free_port
    from core.management.commands.local_serve import StartupError

    raw = args.data_dir or (os.environ.get("INVOICE_DATA_DIR") or "").strip()
    data_dir = Path(raw).expanduser().resolve() if raw else default_data_dir()
    if reason := _probe_writable(data_dir):
        return _fail([f"启动失败：{reason}"], data_dir)
    _ensure_secret_key(data_dir)

    os.environ["DJANGO_SETTINGS_MODULE"] = "config.settings_local"
    os.environ["INVOICE_DATA_DIR"] = str(data_dir)

    try:
        import django

        # 服务路径要先定端口：settings_local 在导入时读取 INVOICE_PORT 生成
        # CSRF 来源，必须在 django.setup() 之前落进环境变量。口令重置不选
        # 端口也不写 INVOICE_PORT，凭据里省略服务地址行。
        if not args.reset_admin_password:
            port = args.port if args.port > 0 else pick_free_port()
            os.environ["INVOICE_PORT"] = str(port)
            if not args.no_browser:
                os.environ["INVOICE_OPEN_BROWSER"] = "1"

        django.setup()

        if args.reset_admin_password:
            return _reset_password(data_dir)

        from django.core.management import execute_from_command_line

        return execute_from_command_line(["entry", "local_serve", "--port", str(port)])
    except StartupError as exc:
        return _fail([f"启动失败：{exc}"], data_dir)
    except Exception as exc:  # 未经包装的意外失败也要给出可报告的信息
        frames = traceback.format_exception(exc)
        return _fail([f"启动失败：{type(exc).__name__}: {exc}", frames[-1].strip()], data_dir)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
