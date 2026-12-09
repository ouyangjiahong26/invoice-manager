"""本地服务基础设施测试：数据目录约定、服务设置、启动入口与初始化逻辑。"""

import importlib
import os
import socket
import tempfile
from pathlib import Path
from unittest import mock

from config.local import default_data_dir, pick_free_port
from core.management.commands.local_serve import (
    LOCK_FILENAME,
    Command,
    StartupError,
    acquire_instance_lock,
    read_lock_port,
    release_instance_lock,
    reset_admin_password,
    stdin_is_pipe,
    write_lock_port,
)
from django.conf import settings
from django.contrib.auth.models import User
from django.test import TestCase, override_settings

REPO_URL = "https://github.com/ouyangjiahong26/invoice-manager"


class _StopServer:
    """run() 即刻以 Ctrl+C 结束的假服务器，用于验证优雅退出。"""

    def run(self):
        raise KeyboardInterrupt


class LocalConventionsTest(TestCase):
    def test_default_data_dir_uses_xdg_data_home(self):
        with mock.patch.dict(os.environ, {"XDG_DATA_HOME": tempfile.gettempdir()}):
            expected = Path(tempfile.gettempdir()) / "invoice-manager"
            self.assertEqual(default_data_dir(), expected)

    def test_default_data_dir_falls_back_to_home(self):
        env = {"XDG_DATA_HOME": ""}
        with mock.patch.dict(os.environ, env):
            expected = Path.home() / ".local" / "share" / "invoice-manager"
            self.assertEqual(default_data_dir(), expected)

    def test_default_data_dir_uses_localappdata_on_windows(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = {"LOCALAPPDATA": tmp}
            with (
                mock.patch("sys.platform", "win32"),
                mock.patch.dict(os.environ, env),
            ):
                self.assertEqual(default_data_dir(), Path(tmp) / "invoice-manager")

    def test_pick_free_port_returns_bindable_port(self):
        port = pick_free_port()
        self.assertIsInstance(port, int)
        # 取得与占用之间存在被抢占的窗口，这是已知取舍（见方案文档），这里只验证端口可用。
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind(("127.0.0.1", port))


class LocalSettingsTest(TestCase):
    def _reload_local_settings(self, extra_env):
        saved = os.environ.copy()
        try:
            for key in ("INVOICE_DATA_DIR", "INVOICE_PORT"):
                os.environ.pop(key, None)
            os.environ.update(extra_env)
            import config.settings_local as local_settings

            importlib.reload(local_settings)
            return local_settings
        finally:
            os.environ.clear()
            os.environ.update(saved)

    def test_settings_derive_from_data_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            mod = self._reload_local_settings({"INVOICE_DATA_DIR": tmp})
            root = Path(tmp).resolve()
            self.assertEqual(mod.DATA_DIR, root)
            self.assertEqual(mod.DATABASES["default"]["NAME"], root / "invoice.sqlite3")
            self.assertEqual(mod.DATABASES["default"]["OPTIONS"]["timeout"], 20)
            self.assertEqual(mod.MEDIA_ROOT, root / "media")
            self.assertEqual(mod.STATIC_ROOT, root / "static")
            self.assertEqual(mod.DELETED_BATCH_SNAPSHOT_ROOT, root / "snapshots")
            self.assertFalse(mod.DEBUG)
            self.assertTrue(mod.OIDC_ALLOW_LOCAL_LOGIN)
            self.assertEqual(mod.ALLOWED_HOSTS, ["127.0.0.1", "localhost"])
            self.assertEqual(mod.APP_REPO_URL, REPO_URL)

    def test_settings_default_data_dir_when_env_missing(self):
        mod = self._reload_local_settings({})
        self.assertEqual(mod.DATA_DIR, default_data_dir())

    def test_settings_csrf_origins_follow_port(self):
        with tempfile.TemporaryDirectory() as tmp:
            mod = self._reload_local_settings({"INVOICE_DATA_DIR": tmp, "INVOICE_PORT": "8742"})
            self.assertIn("http://127.0.0.1:8742", mod.CSRF_TRUSTED_ORIGINS)
        mod = self._reload_local_settings({})
        self.assertEqual(mod.CSRF_TRUSTED_ORIGINS, [])

    def test_settings_use_whitenoise_stack(self):
        with tempfile.TemporaryDirectory() as tmp:
            mod = self._reload_local_settings({"INVOICE_DATA_DIR": tmp})
            self.assertEqual(
                mod.STORAGES["staticfiles"]["BACKEND"],
                "whitenoise.storage.CompressedManifestStaticFilesStorage",
            )
            self.assertEqual(mod.MIDDLEWARE[1], "whitenoise.middleware.WhiteNoiseMiddleware")
            self.assertEqual(mod.MIDDLEWARE[0], "django.middleware.security.SecurityMiddleware")
            self.assertEqual(mod.WHITENOISE_MAX_AGE, 60 * 60 * 24 * 365)

    def test_settings_log_handler_points_to_data_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            mod = self._reload_local_settings({"INVOICE_DATA_DIR": tmp})
            log_file = Path(tmp) / "logs" / "local-server.log"
            self.assertEqual(mod.LOGGING["handlers"]["file"]["filename"], str(log_file))
            self.assertTrue((Path(tmp) / "logs").is_dir())
            self.assertIn("file", mod.LOGGING["root"]["handlers"])

    def test_settings_reuse_secret_key_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "secret_key.txt").write_text("reuse-me\n", encoding="utf-8")
            mod = self._reload_local_settings({"INVOICE_DATA_DIR": tmp})
            self.assertEqual(mod.SECRET_KEY, "reuse-me")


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


class InstanceLockTest(TestCase):
    def test_second_lock_fails_until_released(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            first = acquire_instance_lock(root)
            self.assertIsNotNone(first)
            self.assertIsNone(acquire_instance_lock(root))
            release_instance_lock(*first)
            again = acquire_instance_lock(root)
            self.assertIsNotNone(again)
            release_instance_lock(*again)

    def test_write_and_read_lock_port(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            lock = acquire_instance_lock(root)
            self.assertIsNotNone(lock)
            fd, lock_file = lock
            write_lock_port(fd, 8742)
            self.assertEqual(read_lock_port(lock_file), 8742)
            release_instance_lock(fd, lock_file)
            # 释放只清空内容不删文件，避免解锁与 unlink 之间的双实例窗口
            self.assertTrue(lock_file.exists())
            self.assertIsNone(read_lock_port(lock_file))

    def test_read_lock_port_ignores_bad_content(self):
        with tempfile.TemporaryDirectory() as tmp:
            bad = Path(tmp) / "bad.lock"
            bad.write_text("not-a-port\n", encoding="utf-8")
            self.assertIsNone(read_lock_port(bad))


class LocalBootstrapTest(TestCase):
    def _bootstrap(self, port):
        return Command()._bootstrap(port)

    def test_bootstrap_initializes_fresh_data_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with (
                override_settings(
                    DATA_DIR=root, MEDIA_ROOT=root / "media", STATIC_ROOT=root / "static"
                ),
                mock.patch("core.management.commands.local_serve.call_command") as run,
            ):
                self._bootstrap(8742)
                run.assert_any_call("migrate", interactive=False)
                run.assert_any_call("collectstatic", interactive=False, verbosity=0)
                run.assert_any_call("seed_demo_data", "--force")
                self.assertTrue(User.objects.filter(username="admin", is_superuser=True).exists())
                credentials = root / "first-run-credentials.txt"
                self.assertTrue(credentials.is_file())
                text = credentials.read_text(encoding="utf-8")
                self.assertIn("admin", text)
                self.assertIn("http://127.0.0.1:8742/", text)
                self.assertIn("demo-pass-2026", text)
                self.assertIn(str(root), text)
                self.assertTrue((root / ".bootstrapped").exists())

    def test_bootstrap_is_idempotent(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".bootstrapped").write_text("ok", encoding="utf-8")
            with (
                override_settings(
                    DATA_DIR=root, MEDIA_ROOT=root / "media", STATIC_ROOT=root / "static"
                ),
                mock.patch("core.management.commands.local_serve.call_command") as run,
            ):
                self._bootstrap(8742)
                # 迁移与静态文件收集每次启动都执行，账号与演示数据只在首启生成
                run.assert_any_call("migrate", interactive=False)
                run.assert_any_call("collectstatic", interactive=False, verbosity=0)
                self.assertFalse(
                    any(c.args and c.args[0] == "seed_demo_data" for c in run.call_args_list)
                )
                self.assertFalse(User.objects.filter(username="admin").exists())


class HandleBusyTest(TestCase):
    def test_second_instance_reports_running_address(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            held = acquire_instance_lock(root)
            self.assertIsNotNone(held)
            with (
                override_settings(
                    DATA_DIR=root, MEDIA_ROOT=root / "media", STATIC_ROOT=root / "static"
                ),
                self.assertRaisesMessage(StartupError, "服务已在运行"),
            ):
                Command().handle(port=8742)
            release_instance_lock(*held)


class HandleRunTest(TestCase):
    def _run_handle(self, tmp, browser_env):
        root = Path(tmp)
        os.environ.pop("INVOICE_OPEN_BROWSER", None)
        env = {"INVOICE_OPEN_BROWSER": browser_env} if browser_env else {}
        with (
            override_settings(
                DATA_DIR=root, MEDIA_ROOT=root / "media", STATIC_ROOT=root / "static"
            ),
            mock.patch("core.management.commands.local_serve.call_command"),
            # 不打桩看门狗的话，测试运行器的 stdin 是已到 EOF 的管道时进程会被 os._exit(0)
            mock.patch("core.management.commands.local_serve.start_stdin_watchdog"),
            mock.patch("core.management.commands.local_serve.webbrowser.open") as opened,
            mock.patch.object(Command, "_create_server", return_value=_StopServer()),
            mock.patch.dict(os.environ, env),
        ):
            # KeyboardInterrupt 走“服务已停止”分支并正常返回
            Command().handle(port=8745)
        return opened

    def test_browser_not_opened_by_default(self):
        with tempfile.TemporaryDirectory() as tmp:
            opened = self._run_handle(tmp, "")
            opened.assert_not_called()
            # 退出后锁内容已清空，文件保留
            self.assertTrue((Path(tmp) / LOCK_FILENAME).exists())
            self.assertIsNone(read_lock_port(Path(tmp) / LOCK_FILENAME))

    def test_browser_opened_when_env_set(self):
        with tempfile.TemporaryDirectory() as tmp:
            opened = self._run_handle(tmp, "1")
            opened.assert_called_once_with("http://127.0.0.1:8745/")


class ResetPasswordTest(TestCase):
    def test_reset_rewrites_credentials_and_password(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with override_settings(
                DATA_DIR=root, MEDIA_ROOT=root / "media", STATIC_ROOT=root / "static"
            ):
                User.objects.create_superuser("admin", "", "old-pass")
                new_password = reset_admin_password(0)
                user = User.objects.get(username="admin")
                self.assertTrue(user.check_password(new_password))
                self.assertFalse(user.check_password("old-pass"))
                text = (root / "first-run-credentials.txt").read_text(encoding="utf-8")
                self.assertIn(new_password, text)
                self.assertIn("demo-pass-2026", text)
                # 口令重置时端口未知，凭据里省略服务地址行
                self.assertNotIn("http://127.0.0.1:", text)


class EntryFailureTest(TestCase):
    def test_fail_message_contains_data_dir_and_log_path(self):
        from local.entry import _fail

        with tempfile.TemporaryDirectory() as tmp, mock.patch("builtins.print") as out:
            code = _fail(["启动失败：数据库初始化失败"], Path(tmp))
        lines = "\n".join(str(call.args[0]) for call in out.call_args_list if call.args)
        self.assertEqual(code, 1)
        self.assertIn("启动失败：数据库初始化失败", lines)
        self.assertIn(str(Path(tmp)), lines)
        self.assertIn("local-server.log", lines)


class EntryResetTest(TestCase):
    def test_reset_refuses_when_service_running(self):
        from local.entry import _reset_password

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            held = acquire_instance_lock(root)
            self.assertIsNotNone(held)
            with (
                override_settings(
                    DATA_DIR=root, MEDIA_ROOT=root / "media", STATIC_ROOT=root / "static"
                ),
                mock.patch("django.setup"),
                mock.patch("django.core.management.call_command"),
                mock.patch("core.management.commands.local_serve.reset_admin_password") as reset,
                mock.patch("builtins.print") as out,
            ):
                code = _reset_password(root)
            release_instance_lock(*held)
            self.assertEqual(code, 1)
            reset.assert_not_called()
            printed = "\n".join(str(call.args[0]) for call in out.call_args_list if call.args)
            self.assertIn("服务正在运行", printed)

    def test_reset_reports_new_password(self):
        from local.entry import _reset_password

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with (
                override_settings(
                    DATA_DIR=root, MEDIA_ROOT=root / "media", STATIC_ROOT=root / "static"
                ),
                mock.patch("django.setup"),
                mock.patch("django.core.management.call_command"),
                mock.patch(
                    "core.management.commands.local_serve.reset_admin_password",
                    return_value="fresh-pass",
                ),
                mock.patch("builtins.print") as out,
            ):
                code = _reset_password(root)
            self.assertEqual(code, 0)
            printed = "\n".join(str(call.args[0]) for call in out.call_args_list if call.args)
            self.assertIn("fresh-pass", printed)


class EntryArgumentTest(TestCase):
    def _run_main(self, tmp, argv):
        with (
            mock.patch("django.setup"),
            mock.patch("django.core.management.execute_from_command_line", return_value=0) as run,
        ):
            # 在 patch.dict 退出前捕获 main 设置的环境变量，退出后会还原
            code, browser_env = self._call_main(tmp, argv)
        return code, run, browser_env

    def _call_main(self, tmp, argv):
        from local.entry import main

        os.environ.pop("INVOICE_OPEN_BROWSER", None)
        with mock.patch.dict(os.environ, {"INVOICE_DATA_DIR": str(tmp)}):
            code = main(argv)
            return code, os.environ.get("INVOICE_OPEN_BROWSER")

    def test_no_browser_flag_does_not_set_open_env(self):
        with tempfile.TemporaryDirectory() as tmp:
            code, run, browser_env = self._run_main(tmp, ["--no-browser", "--port", "8743"])
            self.assertEqual(code, 0)
            passed = run.call_args.args[0]
            self.assertEqual(passed, ["entry", "local_serve", "--port", "8743"])
            self.assertIsNone(browser_env)

    def test_default_sets_open_browser_env(self):
        with tempfile.TemporaryDirectory() as tmp:
            code, run, browser_env = self._run_main(tmp, ["--port", "8744"])
            self.assertEqual(code, 0)
            passed = run.call_args.args[0]
            self.assertEqual(passed, ["entry", "local_serve", "--port", "8744"])
            self.assertEqual(browser_env, "1")

    def test_version_prints_app_version(self):
        from local.entry import main

        with mock.patch("builtins.print") as out:
            code = main(["--version"])
        self.assertEqual(code, 0)
        printed = [str(call.args[0]) for call in out.call_args_list if call.args]
        self.assertEqual(printed, [settings.APP_VERSION])
