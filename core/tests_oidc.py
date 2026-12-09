import os
import subprocess
import sys
from unittest import mock
from urllib.error import URLError
from urllib.parse import parse_qs, urlparse

from django.conf import settings
from django.contrib.auth.models import User
from django.shortcuts import resolve_url
from django.test import TestCase, override_settings

OIDC = {
    "OIDC_ISSUER": "https://login.example.com",
    "OIDC_CLIENT_ID": "client-id",
    "OIDC_CLIENT_SECRET": "client-secret",
}


@override_settings(**OIDC)
class OidcStartTests(TestCase):
    def test_redirects_to_authorize_with_state_and_pkce(self):
        response = self.client.get("/oidc/start/")
        self.assertEqual(response.status_code, 302)
        target = urlparse(response["Location"])
        query = parse_qs(target.query)
        self.assertEqual(target.netloc, "login.example.com")
        self.assertEqual(target.path, "/login/oauth/authorize")
        self.assertEqual(query["client_id"], ["client-id"])
        self.assertEqual(query["response_type"], ["code"])
        self.assertEqual(query["code_challenge_method"], ["S256"])
        self.assertTrue(query["state"][0])
        self.assertIn("oidc_verifier", self.client.session)

    def test_rejects_external_next_target(self):
        self.client.get("/oidc/start/?next=https://evil.example.com/steal")
        self.assertEqual(self.client.session["oidc_next"], resolve_url(settings.LOGIN_REDIRECT_URL))

    def test_fallback_keeps_next_target(self):
        with override_settings(OIDC_CLIENT_ID=""):
            response = self.client.get("/oidc/start/?next=/assistant/chat/")
        self.assertIn("next=%2Fassistant%2Fchat%2F", response["Location"])

    def test_falls_back_to_local_login_without_client_id(self):
        with override_settings(OIDC_CLIENT_ID=""):
            response = self.client.get("/oidc/start/")
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response["Location"].endswith("/accounts/login/"))


@override_settings(**OIDC)
class OidcCallbackTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user("alice", password="secret")

    def _state(self):
        self.client.get("/oidc/start/")
        return self.client.session["oidc_state"]

    def _callback(self, state, **patches):
        with (
            mock.patch("core.oidc._post_form", **patches.get("token", {})),
            mock.patch("core.oidc._get_json", **patches.get("claims", {})),
        ):
            return self.client.get("/oidc/callback/", {"code": "the-code", "state": state})

    def test_rejects_mismatched_state(self):
        self._state()
        response = self.client.get("/oidc/callback/", {"code": "the-code", "state": "forged"})
        self.assertEqual(response.status_code, 400)
        self.assertNotIn("_auth_user_id", self.client.session)

    def test_non_ascii_state_is_rejected_without_server_error(self):
        self._state()
        response = self.client.get("/oidc/callback/", {"code": "the-code", "state": "伪造状态"})
        self.assertEqual(response.status_code, 400)

    def test_logs_in_existing_user(self):
        state = self._state()
        response = self._callback(
            state,
            token={"return_value": {"access_token": "token"}},
            claims={"return_value": {"preferred_username": "alice"}},
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(int(self.client.session["_auth_user_id"]), self.user.pk)

    def test_unknown_username_is_refused_without_creating_account(self):
        state = self._state()
        response = self._callback(
            state,
            token={"return_value": {"access_token": "token"}},
            claims={"return_value": {"preferred_username": "ghost"}},
        )
        self.assertEqual(response.status_code, 403)
        self.assertFalse(User.objects.filter(username="ghost").exists())
        self.assertNotIn("_auth_user_id", self.client.session)

    def test_missing_code_is_refused(self):
        state = self._state()
        response = self.client.get("/oidc/callback/", {"state": state})
        self.assertEqual(response.status_code, 400)
        self.assertNotIn("_auth_user_id", self.client.session)

    def test_missing_access_token_is_reported(self):
        state = self._state()
        response = self._callback(
            state,
            token={"return_value": {}},
            claims={"return_value": {"preferred_username": "alice"}},
        )
        self.assertEqual(response.status_code, 502)
        self.assertNotIn("_auth_user_id", self.client.session)

    def test_inactive_account_is_refused(self):
        self.user.is_active = False
        self.user.save(update_fields=["is_active"])
        state = self._state()
        response = self._callback(
            state,
            token={"return_value": {"access_token": "token"}},
            claims={"return_value": {"preferred_username": "alice"}},
        )
        self.assertEqual(response.status_code, 403)
        self.assertNotIn("_auth_user_id", self.client.session)

    def test_token_endpoint_failure_is_reported(self):
        state = self._state()
        response = self._callback(state, token={"side_effect": URLError("boom")})
        self.assertEqual(response.status_code, 502)


@override_settings(**OIDC)
class EmergencyLoginTests(TestCase):
    def test_non_staff_cannot_use_local_login(self):
        User.objects.create_user("bob", password="secret")
        response = self.client.post("/accounts/login/", {"username": "bob", "password": "secret"})
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("_auth_user_id", self.client.session)

    def test_local_login_stays_closed_when_oidc_credentials_missing(self):
        # 回归：漏配凭据时不得静默放开普通账号的旧口令登录
        User.objects.create_user("carol", password="secret")
        with override_settings(OIDC_CLIENT_ID=""):
            response = self.client.post(
                "/accounts/login/", {"username": "carol", "password": "secret"}
            )
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("_auth_user_id", self.client.session)

    def test_local_login_open_when_explicitly_enabled(self):
        User.objects.create_user("carol", password="secret")
        with override_settings(OIDC_ALLOW_LOCAL_LOGIN=True):
            response = self.client.post(
                "/accounts/login/", {"username": "carol", "password": "secret"}
            )
        self.assertEqual(response.status_code, 302)
        self.assertIn("_auth_user_id", self.client.session)

    def test_staff_can_use_local_login(self):
        user = User.objects.create_user("boss", password="secret", is_staff=True)
        response = self.client.post("/accounts/login/", {"username": "boss", "password": "secret"})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(int(self.client.session["_auth_user_id"]), user.pk)


class SessionCheckTests(TestCase):
    def test_anonymous_gets_401_instead_of_a_login_redirect(self):
        response = self.client.get("/accounts/session-check/")
        self.assertEqual(response.status_code, 401)


@override_settings(**OIDC)
class LogoutCascadeTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user("dave", password="secret")
        self.client.login(username="dave", password="secret")

    def test_logout_redirects_to_identity_provider(self):
        response = self.client.post("/accounts/logout/")
        self.assertIn("login.example.com/api/logout", response["Location"])
        self.assertNotIn("_auth_user_id", self.client.session)

    @override_settings(LOGIN_REDIRECT_ALLOWED_HOSTS=["mineru.example.com"])
    def test_logout_keeps_allowlisted_next(self):
        response = self.client.post("/accounts/logout/?next=https://mineru.example.com/")
        query = parse_qs(urlparse(response["Location"]).query)
        self.assertEqual(query["post_logout_redirect_uri"], ["https://mineru.example.com/"])

    def test_logout_drops_external_next(self):
        response = self.client.post("/accounts/logout/?next=https://evil.example.com/steal")
        query = parse_qs(urlparse(response["Location"]).query)
        self.assertNotIn("evil.example.com", query["post_logout_redirect_uri"][0])


class AccountLinkTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user("erin", password="secret")
        self.client.force_login(self.user)

    @override_settings(**OIDC)
    def test_logged_in_page_links_to_unified_login_account(self):
        response = self.client.get("/")
        self.assertContains(response, "https://login.example.com/account")

    @override_settings(OIDC_CLIENT_ID="")
    def test_no_account_link_without_oidc(self):
        response = self.client.get("/")
        self.assertEqual(response.context["account_url"], "")
        self.assertNotContains(response, "账户</a>")


class OidcIssuerDefaultTests(TestCase):
    def test_default_issuer_is_empty_without_env(self):
        env = {key: value for key, value in os.environ.items() if key != "OIDC_ISSUER"}
        result = subprocess.run(
            [
                sys.executable,
                "-c",
                "import config.settings as s; print(s.OIDC_ISSUER)",
            ],
            cwd=settings.BASE_DIR,
            env=env,
            capture_output=True,
            text=True,
            check=True,
            timeout=30,
        )
        self.assertEqual(result.stdout.strip(), "")
