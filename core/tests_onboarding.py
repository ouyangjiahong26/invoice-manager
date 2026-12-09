import tempfile
from pathlib import Path

from django.contrib.auth.models import User
from django.test import TestCase, override_settings

from core.onboarding import PROMO_SESSION_KEY


class PromoGateTests(TestCase):
    def setUp(self):
        self.root = self.enterContext(tempfile.TemporaryDirectory(ignore_cleanup_errors=True))
        self.video = Path(self.root) / "promo.mp4"
        self.video.write_bytes(b"0123456789abcdef")
        self.enterContext(
            override_settings(
                PROMO_GATE_ENABLED=True,
                PROMO_VIDEO_PATH=self.video,
                APP_PROMO_COVER="core/promo-cover.jpg",
            )
        )
        self.user = User.objects.create_user("zhangsan22", first_name="张三")
        self.client.force_login(self.user)

    def test_first_visit_redirects_to_welcome(self):
        response = self.client.get("/")
        self.assertEqual(response.status_code, 302)
        self.assertIn("/welcome/?next=%2F", response["Location"])

    def test_welcome_page_shows_video_and_skip(self):
        response = self.client.get("/welcome/?next=/")
        self.assertContains(response, "报销管理系统")
        self.assertNotContains(response, "票据与批次")
        video_stat = self.video.stat()
        cover = Path(__file__).resolve().parent / "static" / "core" / "promo-cover.jpg"
        cover_stat = cover.stat()
        version = (
            f"{int(video_stat.st_mtime)}-{video_stat.st_size}"
            f"-{int(cover_stat.st_mtime)}-{cover_stat.st_size}"
        )
        self.assertContains(response, f'src="/welcome/video/?v={version}"')
        self.assertContains(response, f"promo-cover.jpg?v={version}")
        self.assertContains(response, "进入系统")
        self.assertNotContains(response, "无旁白")
        self.assertNotContains(response, "随时进入系统")

    def test_enter_sets_session_and_returns_to_target(self):
        response = self.client.post("/welcome/enter/", {"next": "/"})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], "/")
        self.assertTrue(self.client.session[PROMO_SESSION_KEY])
        self.assertEqual(self.client.get("/").status_code, 200)

    def test_enter_rejects_external_target(self):
        response = self.client.post("/welcome/enter/", {"next": "https://evil.example.com/steal"})
        self.assertEqual(response["Location"], "/")

    def test_welcome_redirects_after_seen(self):
        session = self.client.session
        session[PROMO_SESSION_KEY] = True
        session.save()
        response = self.client.get("/welcome/?next=/")
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], "/")

    def test_login_resets_seen_flag(self):
        session = self.client.session
        session[PROMO_SESSION_KEY] = True
        session.save()
        self.client.force_login(self.user)
        self.assertNotIn(PROMO_SESSION_KEY, self.client.session)
        self.assertEqual(self.client.get("/").status_code, 302)

    def test_head_is_not_gated(self):
        response = self.client.head("/")
        self.assertEqual(response.status_code, 200)

    def test_post_is_not_gated(self):
        response = self.client.post("/")
        self.assertEqual(response.status_code, 200)

    def test_session_check_is_exempt(self):
        response = self.client.get("/accounts/session-check/")
        self.assertEqual(response.status_code, 204)

    def test_video_full_response(self):
        response = self.client.get("/welcome/video/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "video/mp4")
        self.assertEqual(response["Content-Length"], "16")
        self.assertEqual(response["Accept-Ranges"], "bytes")
        self.assertEqual(b"".join(response.streaming_content), b"0123456789abcdef")

    def test_video_range_response(self):
        response = self.client.get("/welcome/video/", headers={"range": "bytes=2-5"})
        self.assertEqual(response.status_code, 206)
        self.assertEqual(response["Content-Range"], "bytes 2-5/16")
        self.assertEqual(response["Content-Length"], "4")
        self.assertEqual(b"".join(response.streaming_content), b"2345")

    def test_video_suffix_range(self):
        response = self.client.get("/welcome/video/", headers={"range": "bytes=-4"})
        self.assertEqual(response.status_code, 206)
        self.assertEqual(response["Content-Range"], "bytes 12-15/16")
        self.assertEqual(b"".join(response.streaming_content), b"cdef")

    def test_video_unsatisfiable_range(self):
        response = self.client.get("/welcome/video/", headers={"range": "bytes=99-"})
        self.assertEqual(response.status_code, 416)
        self.assertEqual(response["Content-Range"], "bytes */16")

    def test_missing_video_disables_gate(self):
        with override_settings(PROMO_VIDEO_PATH=Path("/nonexistent/promo.mp4")):
            response = self.client.get("/")
        self.assertEqual(response.status_code, 200)

    def test_anonymous_goes_to_login_not_welcome(self):
        self.client.logout()
        response = self.client.get("/")
        self.assertEqual(response.status_code, 302)
        self.assertNotIn("/welcome/", response["Location"])
