import json
import os
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

import asqlite
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from cogs import dashboard_api
from cogs.utils.db import DatabaseManager


class _FakeHTTPResponse:
    def __init__(self, status: int, payload=None):
        self.status = status
        self._payload = payload

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def json(self):
        return self._payload


class _FakeWebClient:
    """Minimal aiohttp.ClientSession mock supporting .get() and .post() async context managers."""

    def __init__(self):
        self.calls = []
        self.routes = {}

    def set_handler(self, method: str, url: str, handler):
        self.routes[(method.upper(), url)] = handler

    def _dispatch(self, method: str, url: str, **kwargs):
        self.calls.append((method.upper(), url, kwargs))
        handler = self.routes.get((method.upper(), url))
        if handler is None:
            raise AssertionError(f"Unexpected HTTP {method} to {url} with {kwargs}")
        return handler(url, **kwargs)

    def get(self, url: str, **kwargs):
        return self._dispatch("GET", url, **kwargs)

    def post(self, url: str, **kwargs):
        return self._dispatch("POST", url, **kwargs)


class TestDashboardOAuthSessions(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self._tmpdir.name, "test_oauth.db")
        self.conn = await asqlite.connect(self.db_path)
        self.db_manager = DatabaseManager(self.conn)
        await self.db_manager.initialize()

        self.guild_id = 987654321
        await self.db_manager.initialize_default_guild_settings(self.guild_id)
        settings = await self.db_manager.get_guild_settings(self.guild_id)

        self.web_client = _FakeWebClient()
        self.bot = SimpleNamespace(
            user=SimpleNamespace(id=111222333444555666),
            owner_id=None,
            owner_ids=set(),
            db_manager=self.db_manager,
            settings_cache={self.guild_id: settings},
            web_client=self.web_client,
            get_guild=lambda gid: None,
            guilds=[],
        )

        self.app = web.Application()
        dashboard_api.setup_dashboard_routes(self.app, self.bot)
        self.server = TestServer(self.app)
        self.client = TestClient(self.server)
        await self.client.start_server()

    async def asyncTearDown(self):
        await self.client.close()
        await self.conn.close()
        self._tmpdir.cleanup()

    async def _seed_session(
        self,
        session_id: str = "sess-valid-123",
        user_id: str = "4242424242",
        username: str = "marcelo",
        display_name: str = "Marcelo",
        avatar: str = "abc123",
        avatar_url: str = "https://cdn.discordapp.com/avatars/4242424242/abc123.png?size=128",
        access_token: str = "discord-access-token",
        refresh_token: str = "discord-refresh-token",
        expires_at: float = None,
    ):
        if expires_at is None:
            expires_at = time.time() + 3600
        await self.db_manager.create_dashboard_session(
            session_id=session_id,
            user_id=user_id,
            username=username,
            display_name=display_name,
            avatar=avatar,
            avatar_url=avatar_url,
            access_token=access_token,
            refresh_token=refresh_token,
            expires_at=expires_at,
        )
        return session_id

    async def test_login_returns_503_when_client_secret_missing(self):
        with patch.dict(os.environ, {"DISCORD_CLIENT_SECRET": "", "DASHBOARD_URL": "https://spl1ceai.com"}, clear=False):
            resp = await self.client.get("/api/auth/login", allow_redirects=False)
            self.assertEqual(resp.status, 503)
            body = await resp.json()
            self.assertIn("DISCORD_CLIENT_SECRET", body["error"])

    async def test_login_redirects_to_discord_and_sets_state_cookie(self):
        with patch.dict(
            os.environ,
            {"DISCORD_CLIENT_SECRET": "super-secret", "DASHBOARD_URL": "https://spl1ceai.com"},
            clear=False,
        ):
            resp = await self.client.get("/api/auth/login", allow_redirects=False)
            self.assertEqual(resp.status, 302)

            location = resp.headers["Location"]
            parsed = urlparse(location)
            qs = parse_qs(parsed.query)
            self.assertEqual(f"{parsed.scheme}://{parsed.netloc}{parsed.path}", dashboard_api.DISCORD_AUTHORIZE_URL)
            self.assertEqual(qs["response_type"], ["code"])
            self.assertEqual(qs["scope"], ["identify guilds"])
            self.assertEqual(qs["client_id"], [str(self.bot.user.id)])
            self.assertEqual(qs["redirect_uri"], ["https://spl1ceai.com/api/auth/callback"])
            state = qs["state"][0]
            self.assertGreaterEqual(len(state), 20)

            set_cookie = resp.headers.get("Set-Cookie", "")
            self.assertIn(f"{dashboard_api.OAUTH_STATE_COOKIE_NAME}={state}", set_cookie)
            self.assertIn("HttpOnly", set_cookie)
            self.assertIn("SameSite=Lax", set_cookie)
            self.assertIn("Secure", set_cookie)

    async def test_login_omits_secure_cookie_flag_on_http_dashboard_url(self):
        with patch.dict(
            os.environ,
            {"DISCORD_CLIENT_SECRET": "super-secret", "DASHBOARD_URL": "http://localhost:5173"},
            clear=False,
        ):
            resp = await self.client.get("/api/auth/login", allow_redirects=False)
            self.assertEqual(resp.status, 302)
            set_cookie = resp.headers.get("Set-Cookie", "")
            self.assertIn("HttpOnly", set_cookie)
            self.assertIn("SameSite=Lax", set_cookie)
            self.assertNotIn("Secure", set_cookie)

    async def test_callback_rejects_missing_or_mismatched_csrf_state(self):
        with patch.dict(
            os.environ,
            {"DISCORD_CLIENT_SECRET": "super-secret", "DASHBOARD_URL": "https://spl1ceai.com"},
            clear=False,
        ):
            # Missing cookie
            resp1 = await self.client.get("/api/auth/callback?code=abc&state=xyz", allow_redirects=False)
            self.assertEqual(resp1.status, 400)

            # Mismatched cookie
            resp2 = await self.client.get(
                "/api/auth/callback?code=abc&state=wrong-state",
                headers={"Cookie": f"{dashboard_api.OAUTH_STATE_COOKIE_NAME}=expected-state"},
                allow_redirects=False,
            )
            self.assertEqual(resp2.status, 400)
            self.assertIn("Max-Age=0", resp2.headers.get("Set-Cookie", ""))

            # Missing code with valid state
            resp3 = await self.client.get(
                "/api/auth/callback?state=expected-state",
                headers={"Cookie": f"{dashboard_api.OAUTH_STATE_COOKIE_NAME}=expected-state"},
                allow_redirects=False,
            )
            self.assertEqual(resp3.status, 400)

    async def test_callback_redirects_gracefully_on_discord_error_param(self):
        with patch.dict(
            os.environ,
            {"DISCORD_CLIENT_SECRET": "super-secret", "DASHBOARD_URL": "https://test.spl1ceai.com"},
            clear=False,
        ):
            resp = await self.client.get(
                "/api/auth/callback?error=access_denied",
                headers={"Cookie": f"{dashboard_api.OAUTH_STATE_COOKIE_NAME}=some-state"},
                allow_redirects=False,
            )
            self.assertEqual(resp.status, 302)
            self.assertEqual(resp.headers["Location"], "https://test.spl1ceai.com/dashboard?auth_error=access_denied")
            self.assertIn("Max-Age=0", resp.headers.get("Set-Cookie", ""))

    async def test_callback_exchanges_code_creates_session_and_redirects(self):
        self.web_client.set_handler(
            "POST",
            dashboard_api.DISCORD_TOKEN_URL,
            lambda url, **kw: _FakeHTTPResponse(
                200,
                {
                    "access_token": "fresh-access-tok",
                    "refresh_token": "fresh-refresh-tok",
                    "expires_in": 604800,
                    "token_type": "Bearer",
                },
            ),
        )
        self.web_client.set_handler(
            "GET",
            f"{dashboard_api.DISCORD_API_BASE}/users/@me",
            lambda url, **kw: _FakeHTTPResponse(
                200,
                {
                    "id": "555666777",
                    "username": "spl1ce",
                    "global_name": "Spl1ce Dev",
                    "avatar": "a_123456",
                    "discriminator": "0",
                },
            ),
        )

        with patch.dict(
            os.environ,
            {"DISCORD_CLIENT_SECRET": "super-secret", "DASHBOARD_URL": "https://test.spl1ceai.com"},
            clear=False,
        ):
            resp = await self.client.get(
                "/api/auth/callback?code=auth-code-99&state=valid-state-1",
                headers={"Cookie": f"{dashboard_api.OAUTH_STATE_COOKIE_NAME}=valid-state-1"},
                allow_redirects=False,
            )
            self.assertEqual(resp.status, 302)
            self.assertEqual(resp.headers["Location"], "https://test.spl1ceai.com/dashboard")

            # Verify token exchange payload
            post_call = self.web_client.calls[0]
            self.assertEqual(post_call[0], "POST")
            self.assertEqual(post_call[1], dashboard_api.DISCORD_TOKEN_URL)
            self.assertEqual(
                post_call[2]["data"],
                {
                    "client_id": str(self.bot.user.id),
                    "client_secret": "super-secret",
                    "grant_type": "authorization_code",
                    "code": "auth-code-99",
                    "redirect_uri": "https://test.spl1ceai.com/api/auth/callback",
                },
            )

            # Verify Set-Cookie headers (session cookie set + state cookie cleared)
            set_cookies = resp.headers.getall("Set-Cookie")
            session_cookie_hdr = next(c for c in set_cookies if c.startswith(f"{dashboard_api.SESSION_COOKIE_NAME}="))
            state_cookie_hdr = next(c for c in set_cookies if c.startswith(f"{dashboard_api.OAUTH_STATE_COOKIE_NAME}="))
            self.assertIn("HttpOnly", session_cookie_hdr)
            self.assertIn("SameSite=Lax", session_cookie_hdr)
            self.assertIn("Path=/", session_cookie_hdr)
            self.assertIn("Secure", session_cookie_hdr)
            self.assertIn("Max-Age=0", state_cookie_hdr)

            session_id = session_cookie_hdr.split("=", 1)[1].split(";", 1)[0]
            stored = await self.db_manager.get_dashboard_session(session_id)
            self.assertIsNotNone(stored)
            self.assertEqual(stored["user_id"], "555666777")
            self.assertEqual(stored["username"], "spl1ce")
            self.assertEqual(stored["display_name"], "Spl1ce Dev")
            self.assertEqual(stored["avatar"], "a_123456")
            self.assertEqual(
                stored["avatar_url"],
                "https://cdn.discordapp.com/avatars/555666777/a_123456.gif?size=128",
            )
            self.assertEqual(stored["access_token"], "fresh-access-tok")
            self.assertEqual(stored["refresh_token"], "fresh-refresh-tok")

    async def test_auth_me_returns_user_or_401(self):
        # No cookie -> 401
        resp_unauth = await self.client.get("/api/auth/me")
        self.assertEqual(resp_unauth.status, 401)

        # Unknown cookie -> 401
        resp_unknown = await self.client.get(
            "/api/auth/me",
            headers={"Cookie": f"{dashboard_api.SESSION_COOKIE_NAME}=nonexistent"},
        )
        self.assertEqual(resp_unknown.status, 401)

        # Valid session -> 200
        sid = await self._seed_session()
        resp_ok = await self.client.get(
            "/api/auth/me",
            headers={"Cookie": f"{dashboard_api.SESSION_COOKIE_NAME}={sid}"},
        )
        self.assertEqual(resp_ok.status, 200)
        payload = await resp_ok.json()
        self.assertEqual(
            payload,
            {
                "user": {
                    "id": "4242424242",
                    "username": "marcelo",
                    "displayName": "Marcelo",
                    "avatar": "abc123",
                    "avatarUrl": "https://cdn.discordapp.com/avatars/4242424242/abc123.png?size=128",
                }
            },
        )

    async def test_token_auto_refresh_on_expired_session(self):
        sid = await self._seed_session(
            session_id="sess-expiring",
            access_token="old-access",
            refresh_token="old-refresh",
            expires_at=time.time() - 10,
        )

        self.web_client.set_handler(
            "POST",
            dashboard_api.DISCORD_TOKEN_URL,
            lambda url, **kw: _FakeHTTPResponse(
                200,
                {
                    "access_token": "rotated-access",
                    "refresh_token": "rotated-refresh",
                    "expires_in": 3600,
                },
            ),
        )

        with patch.dict(os.environ, {"DISCORD_CLIENT_SECRET": "super-secret"}, clear=False):
            resp = await self.client.get(
                "/api/auth/me",
                headers={"Cookie": f"{dashboard_api.SESSION_COOKIE_NAME}={sid}"},
            )
            self.assertEqual(resp.status, 200)

        updated = await self.db_manager.get_dashboard_session(sid)
        self.assertEqual(updated["access_token"], "rotated-access")
        self.assertEqual(updated["refresh_token"], "rotated-refresh")
        self.assertGreater(updated["expires_at"], time.time() + 3000)

    async def test_failed_refresh_on_expired_session_deletes_session_and_returns_401(self):
        sid = await self._seed_session(
            session_id="sess-revoked",
            expires_at=time.time() - 60,
        )
        self.web_client.set_handler(
            "POST",
            dashboard_api.DISCORD_TOKEN_URL,
            lambda url, **kw: _FakeHTTPResponse(400, {"error": "invalid_grant"}),
        )

        with patch.dict(os.environ, {"DISCORD_CLIENT_SECRET": "super-secret"}, clear=False):
            resp = await self.client.get(
                "/api/auth/me",
                headers={"Cookie": f"{dashboard_api.SESSION_COOKIE_NAME}={sid}"},
            )
            self.assertEqual(resp.status, 401)

        self.assertIsNone(await self.db_manager.get_dashboard_session(sid))

    async def test_auth_guilds_proxies_discord_and_handles_refresh(self):
        # Unauthenticated -> 401
        resp_unauth = await self.client.get("/api/auth/guilds")
        self.assertEqual(resp_unauth.status, 401)

        sid = await self._seed_session(
            session_id="sess-guilds",
            access_token="expired-tok",
            refresh_token="valid-refresh",
            expires_at=time.time() - 5,
        )
        expected_guilds = [
            {"id": str(self.guild_id), "name": "My Server", "permissions": "8", "owner": True},
        ]
        self.web_client.set_handler(
            "POST",
            dashboard_api.DISCORD_TOKEN_URL,
            lambda url, **kw: _FakeHTTPResponse(
                200,
                {"access_token": "refreshed-tok", "refresh_token": "new-refresh", "expires_in": 3600},
            ),
        )

        def _guilds_handler(url, **kw):
            self.assertEqual(kw["headers"]["Authorization"], "Bearer refreshed-tok")
            return _FakeHTTPResponse(200, expected_guilds)

        self.web_client.set_handler("GET", f"{dashboard_api.DISCORD_API_BASE}/users/@me/guilds", _guilds_handler)

        with patch.dict(os.environ, {"DISCORD_CLIENT_SECRET": "super-secret"}, clear=False):
            resp = await self.client.get(
                "/api/auth/guilds",
                headers={"Cookie": f"{dashboard_api.SESSION_COOKIE_NAME}={sid}"},
            )
            self.assertEqual(resp.status, 200)
            self.assertEqual(await resp.json(), expected_guilds)

    async def test_auth_logout_deletes_session_and_clears_cookie(self):
        sid = await self._seed_session(session_id="sess-logout")

        with patch.dict(os.environ, {"DASHBOARD_URL": "https://spl1ceai.com"}, clear=False):
            resp = await self.client.post(
                "/api/auth/logout",
                headers={"Cookie": f"{dashboard_api.SESSION_COOKIE_NAME}={sid}"},
            )
            self.assertEqual(resp.status, 200)
            self.assertEqual(await resp.json(), {"ok": True})
            set_cookie = resp.headers.get("Set-Cookie", "")
            self.assertIn(f"{dashboard_api.SESSION_COOKIE_NAME}=", set_cookie)
            self.assertIn("Max-Age=0", set_cookie)
            self.assertIn("HttpOnly", set_cookie)

        self.assertIsNone(await self.db_manager.get_dashboard_session(sid))

        resp_after = await self.client.get(
            "/api/auth/me",
            headers={"Cookie": f"{dashboard_api.SESSION_COOKIE_NAME}={sid}"},
        )
        self.assertEqual(resp_after.status, 401)

    async def test_guild_endpoints_accept_both_session_cookie_and_bearer_header(self):
        sid = await self._seed_session(session_id="sess-dual", access_token="cookie-discord-token")

        def _users_me(url, **kw):
            return _FakeHTTPResponse(200, {"id": "4242424242"})

        def _users_guilds(url, **kw):
            auth = kw["headers"]["Authorization"]
            if auth in ("Bearer cookie-discord-token", "Bearer legacy-bearer-token"):
                return _FakeHTTPResponse(
                    200,
                    [{"id": str(self.guild_id), "permissions": str(0x8), "owner": False}],
                )
            return _FakeHTTPResponse(401, {"message": "401: Unauthorized"})

        self.web_client.set_handler("GET", f"{dashboard_api.DISCORD_API_BASE}/users/@me", _users_me)
        self.web_client.set_handler("GET", f"{dashboard_api.DISCORD_API_BASE}/users/@me/guilds", _users_guilds)

        # 1. Cookie auth on GET settings + GET quota + POST settings
        cookie_hdr = {"Cookie": f"{dashboard_api.SESSION_COOKIE_NAME}={sid}"}
        r_settings_cookie = await self.client.get(f"/api/guilds/{self.guild_id}/settings", headers=cookie_hdr)
        self.assertEqual(r_settings_cookie.status, 200)
        r_quota_cookie = await self.client.get(f"/api/guilds/{self.guild_id}/quota", headers=cookie_hdr)
        self.assertEqual(r_quota_cookie.status, 200)
        r_save_cookie = await self.client.post(
            f"/api/guilds/{self.guild_id}/settings",
            headers=cookie_hdr,
            json={"prefix": "?"},
        )
        self.assertEqual(r_save_cookie.status, 200)

        # 2. Legacy Bearer auth on GET settings + GET quota
        bearer_hdr = {"Authorization": "Bearer legacy-bearer-token"}
        r_settings_bearer = await self.client.get(f"/api/guilds/{self.guild_id}/settings", headers=bearer_hdr)
        self.assertEqual(r_settings_bearer.status, 200)
        r_quota_bearer = await self.client.get(f"/api/guilds/{self.guild_id}/quota", headers=bearer_hdr)
        self.assertEqual(r_quota_bearer.status, 200)

        # 3. Unauthenticated request rejected with 403
        r_unauth = await self.client.get(f"/api/guilds/{self.guild_id}/settings")
        self.assertEqual(r_unauth.status, 403)

    async def test_cors_headers_allow_credentials_only_for_allowed_origins(self):
        with patch.dict(os.environ, {"DASHBOARD_URL": "https://spl1ceai.com"}, clear=False):
            for allowed in (
                "https://spl1ceai.com",
                "https://www.spl1ceai.com",
                "https://test.spl1ceai.com",
                "http://localhost:5173",
            ):
                resp = await self.client.options("/api/auth/me", headers={"Origin": allowed})
                self.assertEqual(resp.status, 204)
                self.assertEqual(resp.headers.get("Access-Control-Allow-Origin"), allowed)
                self.assertEqual(resp.headers.get("Access-Control-Allow-Credentials"), "true")
                self.assertIn("Origin", resp.headers.get("Vary", ""))

            # Untrusted origin must never get Allow-Origin or Allow-Credentials
            resp_bad = await self.client.get("/api/settings/schema", headers={"Origin": "https://evil.example.com"})
            self.assertEqual(resp_bad.status, 200)
            self.assertIsNone(resp_bad.headers.get("Access-Control-Allow-Origin"))
            self.assertIsNone(resp_bad.headers.get("Access-Control-Allow-Credentials"))

    async def test_callback_prunes_expired_sessions_best_effort(self):
        # Seed an expired session without a refresh token (eligible for cleanup) and an active one
        await self._seed_session(
            session_id="sess-stale",
            refresh_token=None,
            expires_at=time.time() - 120,
        )
        await self._seed_session(
            session_id="sess-active",
            refresh_token="keep-me",
            expires_at=time.time() + 3600,
        )

        self.web_client.set_handler(
            "POST",
            dashboard_api.DISCORD_TOKEN_URL,
            lambda url, **kw: _FakeHTTPResponse(
                200,
                {"access_token": "tok-1", "refresh_token": "ref-1", "expires_in": 3600},
            ),
        )
        self.web_client.set_handler(
            "GET",
            f"{dashboard_api.DISCORD_API_BASE}/users/@me",
            lambda url, **kw: _FakeHTTPResponse(
                200,
                {"id": "12345", "username": "alice", "global_name": "Alice", "avatar": None, "discriminator": "0"},
            ),
        )

        with patch.dict(
            os.environ,
            {"DISCORD_CLIENT_SECRET": "super-secret", "DASHBOARD_URL": "https://spl1ceai.com"},
            clear=False,
        ):
            resp = await self.client.get(
                "/api/auth/callback?code=c1&state=s1",
                headers={"Cookie": f"{dashboard_api.OAUTH_STATE_COOKIE_NAME}=s1"},
                allow_redirects=False,
            )
            self.assertEqual(resp.status, 302)
            self.assertIsNone(await self.db_manager.get_dashboard_session("sess-stale"))
            self.assertIsNotNone(await self.db_manager.get_dashboard_session("sess-active"))

            # Cleanup failure must never break login
            with patch.object(
                self.db_manager,
                "delete_expired_dashboard_sessions",
                side_effect=RuntimeError("db busy"),
            ):
                resp2 = await self.client.get(
                    "/api/auth/callback?code=c2&state=s2",
                    headers={"Cookie": f"{dashboard_api.OAUTH_STATE_COOKIE_NAME}=s2"},
                    allow_redirects=False,
                )
                self.assertEqual(resp2.status, 302)
                self.assertEqual(resp2.headers["Location"], "https://spl1ceai.com/dashboard")


if __name__ == "__main__":
    unittest.main()
