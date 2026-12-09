"""桌面端基础设施测试：数据目录约定、健康检查端点与服务入口的初始化逻辑。"""

import importlib
import os
import socket
import tempfile
from pathlib import Path
from unittest import mock

from config.desktop import default_data_dir, pick_free_port
from core.management.commands.desktop_serve import Command, stdin_is_pipe
from django.contrib.auth.models import User
from django.test import TestCase, override_settings


class DesktopConventionsTest(TestCase):
    def test_default_data_dir_uses_xdg_data_home(self):
        with mock.patch.dict(os.environ, {"XDG_DATA_HOME": tempfile.gettempdir()}):
            expected = Path(tempfile.gettempdir()) / "invoice-manager"
            self.assertEqual(default_data_dir(), expected)

    def test_default_data_dir_falls_back_to_home(self):
        env = {"XDG_DATA_HOME": ""}
        with mock.patch.dict(os.environ, env):
            expected = Path.home() / ".local" / "share" / "invoice-manager"
            self.assertEqual(default_data_dir(), expected)

    def test_pick_free_port_returns_bindable_port(self):
        port = pick_free_port()
        self.assertIsInstance(port, int)
        # 取得与占用之间存在被抢占的窗口，这是已知取舍（见方案文档），这里只验证端口可用。
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind(("127.0.0.1", port))


class DesktopSettingsTest(TestCase):
    def _reload_desktop_settings(self, extra_env):
        saved = os.environ.copy()
        try:
            for key in ("INVOICE_DATA_DIR", "INVOICE_DESKTOP_PORT"):
                os.environ.pop(key, None)
            os.environ.update(extra_env)
            import config.settings_desktop as desktop_settings

            importlib.reload(desktop_settings)
            return desktop_settings
        finally:
            os.environ.clear()
            os.environ.update(saved)

    def test_settings_derive_from_data_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            mod = self._reload_desktop_settings({"INVOICE_DATA_DIR": tmp})
            root = Path(tmp).resolve()
            self.assertEqual(mod.DATA_DIR, root)
            self.assertEqual(mod.DATABASES["default"]["NAME"], root / "invoice.sqlite3")
            self.assertEqual(mod.MEDIA_ROOT, root / "media")
            self.assertEqual(mod.STATIC_ROOT, root / "static")
            self.assertEqual(mod.DELETED_BATCH_SNAPSHOT_ROOT, root / "snapshots")
            self.assertFalse(mod.DEBUG)
            self.assertTrue(mod.OIDC_ALLOW_LOCAL_LOGIN)
            self.assertEqual(mod.ALLOWED_HOSTS, ["127.0.0.1", "localhost"])

    def test_settings_default_data_dir_when_env_missing(self):
        mod = self._reload_desktop_settings({})
        self.assertEqual(mod.DATA_DIR, default_data_dir())

    def test_settings_csrf_origins_follow_port(self):
        with tempfile.TemporaryDirectory() as tmp:
            mod = self._reload_desktop_settings(
                {"INVOICE_DATA_DIR": tmp, "INVOICE_DESKTOP_PORT": "8742"}
            )
            self.assertIn("http://127.0.0.1:8742", mod.CSRF_TRUSTED_ORIGINS)
        mod = self._reload_desktop_settings({})
        self.assertEqual(mod.CSRF_TRUSTED_ORIGINS, [])


class HealthzTest(TestCase):
    def test_healthz_returns_ok_without_auth(self):
        response = self.client.get("/healthz/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content, b"ok")


class StdinDetectionTest(TestCase):
    def test_pipe_fd_is_detected(self):
        read_fd, write_fd = os.pipe()
        try:
            self.assertTrue(stdin_is_pipe(read_fd))
        finally:
            os.close(read_fd)
            os.close(write_fd)

    def test_devnull_fd_is_not_pipe(self):
        with open(os.devnull, "rb") as devnull:
            self.assertFalse(stdin_is_pipe(devnull.fileno()))


class DesktopBootstrapTest(TestCase):
    def _bootstrap(self):
        return Command()._bootstrap()

    def test_bootstrap_initializes_fresh_data_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with (
                override_settings(
                    DATA_DIR=root, MEDIA_ROOT=root / "media", STATIC_ROOT=root / "static"
                ),
                mock.patch("core.management.commands.desktop_serve.call_command") as run,
            ):
                self._bootstrap()
                run.assert_any_call("migrate", interactive=False)
                run.assert_any_call("collectstatic", interactive=False, verbosity=0)
                run.assert_any_call("seed_demo_data", "--force")
                self.assertTrue(User.objects.filter(username="admin", is_superuser=True).exists())
                credentials = root / "first-run-credentials.txt"
                self.assertTrue(credentials.is_file())
                self.assertIn("admin", credentials.read_text(encoding="utf-8"))
                self.assertTrue((root / ".bootstrapped").exists())

    def test_bootstrap_is_idempotent(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".bootstrapped").write_text("ok", encoding="utf-8")
            with (
                override_settings(
                    DATA_DIR=root, MEDIA_ROOT=root / "media", STATIC_ROOT=root / "static"
                ),
                mock.patch("core.management.commands.desktop_serve.call_command") as run,
            ):
                self._bootstrap()
                # 迁移与静态文件收集每次启动都执行，账号与演示数据只在首启生成
                run.assert_any_call("migrate", interactive=False)
                run.assert_any_call("collectstatic", interactive=False, verbosity=0)
                self.assertFalse(
                    any(c.args and c.args[0] == "seed_demo_data" for c in run.call_args_list)
                )
                self.assertFalse(User.objects.filter(username="admin").exists())
