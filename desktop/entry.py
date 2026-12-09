"""桌面端 sidecar 入口：设置环境后交给 desktop_serve 管理命令。

开发态直接 `python desktop/entry.py --port 0` 运行。PyInstaller 打包后由
Tauri 桌面壳作为 sidecar 拉起，端口由壳从内核取得后经 --port 传入。数据
目录取 INVOICE_DATA_DIR 或平台缺省值，首次启动前在目录内生成持久会话
密钥，避免每次运行更换密钥导致已有会话失效。
"""

import argparse
import contextlib
import os
import secrets
import sys
from pathlib import Path


def _ensure_secret_key(data_dir: Path) -> None:
    key_file = data_dir / "secret_key.txt"
    if key_file.is_file():
        return
    data_dir.mkdir(parents=True, exist_ok=True)
    key_file.write_text(secrets.token_urlsafe(48) + "\n", encoding="utf-8")
    # Windows 的 FAT 文件系统不支持 POSIX 权限，失败忽略
    with contextlib.suppress(OSError):
        os.chmod(key_file, 0o600)


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="发票报销管理桌面端本地服务")
    parser.add_argument("--port", type=int, default=0, help="HTTP 端口，0 表示自动选择")
    args = parser.parse_args(argv)

    # PyInstaller 把 config 与 core 冻结进包内，无需仓库路径。开发态补上仓库根，
    # 且要先于任何 config 导入，否则开发态找不到包。
    if not getattr(sys, "frozen", False):
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

    from config.desktop import default_data_dir

    raw = (os.environ.get("INVOICE_DATA_DIR") or "").strip()
    data_dir = Path(raw).expanduser().resolve() if raw else default_data_dir()
    _ensure_secret_key(data_dir)

    os.environ["DJANGO_SETTINGS_MODULE"] = "config.settings_desktop"
    os.environ["INVOICE_DATA_DIR"] = str(data_dir)
    if args.port:
        os.environ["INVOICE_DESKTOP_PORT"] = str(args.port)

    import django

    django.setup()

    from django.core.management import execute_from_command_line

    return execute_from_command_line(["entry", "desktop_serve", "--port", str(args.port)])


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
