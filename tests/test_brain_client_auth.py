"""Tests for WorldQuant Brain authentication flows."""

from __future__ import annotations

import json
import os
import sys
import threading
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import requests

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from brain_scraper.client import (
    BrainClient,
    BrainRateLimited,
    BrainReauthenticationRequired,
    PERSONA_LINK_RESOLVE_TIMEOUT_SECONDS,
    PersonaAuthRequired,
)
from brain_scraper.config import BrainConfig


class _Response:
    def __init__(self, status_code=200, data=None, headers=None, text=""):
        self.status_code = status_code
        self._data = data or {}
        self.headers = headers or {}
        self.text = text

    def json(self):
        return self._data

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


class TestBrainClientAuth(unittest.TestCase):
    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self.session_path = os.path.join(self._tmpdir.name, "brain_session.json")

    def tearDown(self):
        self._tmpdir.cleanup()

    def _config(self, **kwargs):
        return BrainConfig(session_path=self.session_path, **kwargs)

    def test_authenticate_raises_persona_required_for_inquiry_response(self):
        client = BrainClient(
            self._config(
                api_base_url="https://api.worldquantbrain.com",
                username="user@example.com",
                password="secret",
                account_mode="consultant",
            )
        )
        session = MagicMock()
        session.post.return_value = _Response(
            status_code=200,
            data={"inquiry": "inq-123", "next": "persona"},
        )
        persona_session = MagicMock()
        persona_session.cookies.get.return_value = None
        persona_session.get.return_value = _Response(
            status_code=200,
            text='<meta name="csrf-token" content="csrf-123">',
        )
        persona_session.post.return_value = _Response(
            status_code=200,
            data={"one_time_link": "https://withpersona.com/verify?one-time-token=abc"},
        )
        client._thread_local.session = session

        with patch("brain_scraper.client.requests.Session", return_value=persona_session):
            with self.assertRaises(PersonaAuthRequired) as ctx:
                client.authenticate()

        self.assertEqual(ctx.exception.inquiry_id, "inq-123")
        self.assertEqual(
            ctx.exception.persona_url,
            "https://withpersona.com/verify?one-time-token=abc",
        )
        self.assertEqual(ctx.exception.payload["inquiry"], "inq-123")
        self.assertEqual(
            ctx.exception.payload["completion_url"],
            "https://api.worldquantbrain.com/persona",
        )
        self.assertEqual(ctx.exception.payload["completion_payload"]["inquiry"], "inq-123")
        self.assertFalse(client.authenticated)
        persona_session.get.assert_called_once_with(
            "https://withpersona.com/verify?inquiry-id=inq-123",
            timeout=PERSONA_LINK_RESOLVE_TIMEOUT_SECONDS,
        )
        persona_session.post.assert_called_once()

    def test_authenticate_raises_persona_required_even_when_status_is_401(self):
        client = BrainClient(
            self._config(
                api_base_url="https://api.worldquantbrain.com",
                username="user@example.com",
                password="secret",
                account_mode="consultant",
            )
        )
        session = MagicMock()
        session.post.return_value = _Response(
            status_code=401,
            data={"inquiry": "inq-401"},
            text='{"inquiry":"inq-401"}',
        )
        persona_session = MagicMock()
        persona_session.cookies.get.return_value = None
        persona_session.get.return_value = _Response(status_code=200, text="")
        persona_session.post.return_value = _Response(status_code=401, text="Unauthorized")
        client._thread_local.session = session

        with patch("brain_scraper.client.requests.Session", return_value=persona_session):
            with self.assertRaises(PersonaAuthRequired) as ctx:
                client.authenticate()

        self.assertEqual(ctx.exception.inquiry_id, "inq-401")
        self.assertEqual(
            ctx.exception.persona_url,
            "https://withpersona.com/verify?inquiry-id=inq-401",
        )
        self.assertEqual(
            ctx.exception.payload["completion_url"],
            "https://api.worldquantbrain.com/persona",
        )

    def test_complete_persona_auth_reauthenticates_and_marks_thread_authenticated(self):
        client = BrainClient(
            self._config(
                api_base_url="https://api.worldquantbrain.com",
                username="user@example.com",
                password="secret",
                account_mode="consultant",
            )
        )
        session = MagicMock()
        session.post.return_value = _Response(status_code=204, data={})
        session.get.return_value = _Response(status_code=200, data={"id": "u1"})
        client._thread_local.session = session

        client.complete_persona_auth({"inquiry": "inq-123"})

        session.post.assert_called_once_with(
            "https://api.worldquantbrain.com/persona",
            json={"inquiry": "inq-123"},
            timeout=30,
        )
        session.get.assert_called_with(
            "https://api.worldquantbrain.com/authentication", timeout=15
        )
        self.assertTrue(client.authenticated)
        self.assertIn(threading.current_thread().ident, client._authenticated_threads)

    def test_complete_persona_auth_reports_not_ready_when_callback_404(self):
        client = BrainClient(
            self._config(
                api_base_url="https://api.worldquantbrain.com",
                username="user@example.com",
                password="secret",
                account_mode="consultant",
            )
        )
        session = MagicMock()
        session.post.return_value = _Response(status_code=404, text="not found")
        client._thread_local.session = session

        with self.assertRaisesRegex(RuntimeError, "not accepted"):
            client.complete_persona_auth({"inquiry": "inq-123"}, timeout_seconds=0)

        self.assertFalse(client.authenticated)

    def test_restore_authenticated_session_does_not_post_credentials(self):
        client = BrainClient(
            self._config(
                api_base_url="https://api.worldquantbrain.com",
                username="user@example.com",
                password="secret",
                account_mode="consultant",
            )
        )
        session = MagicMock()
        session.get.return_value = _Response(status_code=200, data={"user": {"id": "u1"}})
        client._thread_local.session = session

        restored = client.restore_authenticated_session()

        self.assertTrue(restored)
        self.assertTrue(client.authenticated)
        session.post.assert_not_called()
        session.get.assert_called_with(
            "https://api.worldquantbrain.com/authentication", timeout=15
        )

    def test_interactive_auth_reuses_pending_persona_without_waiting_or_posting(self):
        client = BrainClient(
            self._config(
                api_base_url="https://api.worldquantbrain.com",
                username="user@example.com",
                password="secret",
                account_mode="consultant",
            )
        )
        session = MagicMock()
        session.get.return_value = _Response(status_code=204, data={})
        client._thread_local.session = session
        challenge = PersonaAuthRequired(
            "https://withpersona.com/verify?inquiry-id=shared",
            inquiry_id="shared",
            payload={"inquiry": "shared"},
        )
        client._pending_persona_auth = challenge

        with self.assertRaises(PersonaAuthRequired) as ctx:
            client.authenticate_or_raise_pending_persona()

        self.assertIs(ctx.exception, challenge)
        session.post.assert_not_called()

    def test_consultant_401_retry_requires_user_gated_reauth(self):
        client = BrainClient(
            self._config(
                api_base_url="https://api.worldquantbrain.com",
                username="user@example.com",
                password="secret",
                account_mode="consultant",
            )
        )
        session = MagicMock()
        session.request.return_value = _Response(status_code=401, data={})
        session.get.return_value = _Response(status_code=204, data={})
        client._thread_local.session = session

        with self.assertRaises(BrainReauthenticationRequired):
            client._request_with_retry(
                "GET",
                "https://api.worldquantbrain.com/simulations/1",
                max_backoff_retries=1,
            )

        session.post.assert_not_called()
        session.get.assert_called_with(
            "https://api.worldquantbrain.com/authentication", timeout=15
        )

    def test_request_retry_deadline_caps_large_retry_after(self):
        client = BrainClient(
            self._config(
                api_base_url="https://api.worldquantbrain.com",
                username="user@example.com",
                password="secret",
            )
        )
        session = MagicMock()
        session.request.return_value = _Response(
            status_code=429,
            headers={"Retry-After": "600"},
        )
        client._thread_local.session = session

        with self.assertRaises(requests.exceptions.Timeout):
            client._request_with_retry(
                "PATCH",
                "https://api.worldquantbrain.com/alphas/a1",
                max_elapsed_seconds=0.01,
            )

        self.assertEqual(session.request.call_count, 1)

    def test_authenticate_configures_session_like_login_script(self):
        client = BrainClient(
            self._config(
                api_base_url="https://api.worldquantbrain.com",
                username="user@example.com",
                password="secret",
            )
        )
        session = MagicMock()
        session.post.return_value = _Response(status_code=201, data={"user": {"id": "u1"}})
        client._thread_local.session = session

        client.authenticate()

        self.assertFalse(session.verify)
        self.assertIsNone(session.auth)
        session.post.assert_called_once()
        _, kwargs = session.post.call_args
        self.assertEqual(kwargs["timeout"], 30)
        self.assertEqual(kwargs["json"], {"expiry": 14400})
        self.assertIsNotNone(kwargs["auth"])

    def test_probe_self_uses_authenticated_session(self):
        client = BrainClient(
            self._config(
                api_base_url="https://api.worldquantbrain.com",
                username="user@example.com",
                password="secret",
            )
        )
        session = MagicMock()
        session.get.return_value = _Response(status_code=200, data={"id": "u1"})
        client._thread_local.session = session

        data = client.probe_self()

        self.assertEqual(data, {"id": "u1"})
        session.get.assert_called_once_with(
            "https://api.worldquantbrain.com/users/self",
            timeout=30,
        )

    def test_persona_callback_failure_never_posts_credentials(self):
        """A failing completion poll must not POST credentials or hit withpersona.com.

        Regression for the 429 rate-limit spiral: every credential POST makes
        Brain mint a NEW face-scan link, killing the QR the user is scanning.
        """
        client = BrainClient(
            self._config(
                api_base_url="https://api.worldquantbrain.com",
                username="user@example.com",
                password="secret",
                account_mode="consultant",
            )
        )
        session = MagicMock()
        session.post.return_value = _Response(status_code=400, text="not done")
        client._thread_local.session = session

        payload = {
            "inquiry": "inq-123",
            "persona_url": "https://withpersona.com/verify?inquiry-id=inq-123",
            "completion_url": "https://api.worldquantbrain.com/authentication/persona?inquiry=inq-123",
            "completion_payload": None,
        }
        with self.assertRaisesRegex(RuntimeError, "not accepted"):
            client.complete_persona_auth(payload, timeout_seconds=0)

        posted_urls = [call[0][0] for call in session.post.call_args_list]
        self.assertTrue(posted_urls)  # the callback itself was attempted
        for url in posted_urls:
            self.assertNotIn("withpersona.com", url)
            self.assertFalse(url.rstrip("/").endswith("/authentication"))
        self.assertFalse(client.authenticated)

    def test_complete_persona_auth_failure_keeps_pending_challenge(self):
        """A failed poll must NOT clear the pending challenge or wake waiters.

        Clearing it broke authenticate()'s dedupe: concurrent threads each
        POSTed credentials, and Brain minted a new face-scan link per POST.
        """
        client = BrainClient(
            self._config(
                api_base_url="https://api.worldquantbrain.com",
                username="user@example.com",
                password="secret",
                account_mode="consultant",
            )
        )
        challenge = PersonaAuthRequired(
            "https://withpersona.com/verify?inquiry-id=inq-123",
            inquiry_id="inq-123",
            payload={"inquiry": "inq-123"},
        )
        client._pending_persona_auth = challenge
        client._auth_complete_event.clear()
        session = MagicMock()
        session.post.return_value = _Response(status_code=400, text="not done")
        client._thread_local.session = session

        with self.assertRaisesRegex(RuntimeError, "not accepted"):
            client.complete_persona_auth({"inquiry": "inq-123"}, timeout_seconds=0)

        self.assertIs(client._pending_persona_auth, challenge)
        self.assertFalse(client._auth_complete_event.is_set())

    def test_authenticate_waits_on_pending_challenge_without_posting(self):
        """While a Persona challenge is pending, authenticate() must wait, not POST."""
        client = BrainClient(
            self._config(
                api_base_url="https://api.worldquantbrain.com",
                username="user@example.com",
                password="secret",
                account_mode="consultant",
            )
        )
        client._pending_persona_auth = PersonaAuthRequired(
            "https://withpersona.com/verify?inquiry-id=inq-123",
            inquiry_id="inq-123",
            payload={"inquiry": "inq-123"},
        )
        client._auth_complete_event.set()  # simulate completion arriving instantly
        session = MagicMock()
        # 1st GET: initial probe fails; 2nd GET (after wait): session is valid.
        session.get.side_effect = [
            _Response(status_code=204),
            _Response(status_code=200, data={"user": {"id": "u1"}}),
        ]
        client._thread_local.session = session

        client.authenticate()

        session.post.assert_not_called()
        self.assertTrue(client.authenticated)

    def test_authenticate_raises_reauth_required_when_pending_cleared(self):
        """A waiter must never get the stale PersonaAuthRequired back."""
        client = BrainClient(
            self._config(
                api_base_url="https://api.worldquantbrain.com",
                username="user@example.com",
                password="secret",
                account_mode="consultant",
            )
        )
        client._pending_persona_auth = PersonaAuthRequired(
            "https://withpersona.com/verify?inquiry-id=inq-stale",
            inquiry_id="inq-stale",
            payload={"inquiry": "inq-stale"},
        )
        session = MagicMock()
        session.get.return_value = _Response(status_code=204)
        client._thread_local.session = session

        def clear_and_wake(timeout=None):
            client._pending_persona_auth = None
            return True

        with patch.object(client._auth_complete_event, "wait", side_effect=clear_and_wake):
            with self.assertRaises(BrainReauthenticationRequired):
                client.authenticate()

        session.post.assert_not_called()

    def test_authenticate_raises_rate_limited_on_429(self):
        client = BrainClient(
            self._config(
                api_base_url="https://api.worldquantbrain.com",
                username="user@example.com",
                password="secret",
                account_mode="consultant",
            )
        )
        session = MagicMock()
        session.get.return_value = _Response(status_code=204)
        session.post.return_value = _Response(
            status_code=429, headers={"Retry-After": "120"}, text="Too Many Requests"
        )
        client._thread_local.session = session

        with self.assertRaises(BrainRateLimited) as ctx:
            client.authenticate()

        self.assertEqual(ctx.exception.retry_after, 120.0)
        self.assertFalse(client.authenticated)

    def test_callback_success_then_reauth_allowed(self):
        """After the API callback succeeds, the credential re-auth path still works."""
        client = BrainClient(
            self._config(
                api_base_url="https://api.worldquantbrain.com",
                username="user@example.com",
                password="secret",
                account_mode="consultant",
            )
        )
        session = MagicMock()
        # Callback POST succeeds; session probe says not authenticated yet;
        # the follow-up credential POST succeeds and the next probe passes.
        session.post.side_effect = [
            _Response(status_code=201, data={}),          # persona callback
            _Response(status_code=201, data={"user": {"id": "u1"}}),  # re-auth
        ]
        session.get.side_effect = [
            _Response(status_code=204),                    # probe after callback
            _Response(status_code=200, data={"user": {"id": "u1"}}),  # probe after re-auth
        ]
        client._thread_local.session = session

        client.complete_persona_auth({"inquiry": "inq-123"})

        self.assertTrue(client.authenticated)
        self.assertEqual(session.post.call_count, 2)
        reauth_call = session.post.call_args_list[1]
        self.assertTrue(reauth_call[0][0].rstrip("/").endswith("/authentication"))

    def test_concurrent_authenticate_only_posts_once_and_waits(self):
        client = BrainClient(
            self._config(
                api_base_url="https://api.worldquantbrain.com",
                username="user@example.com",
                password="secret",
                account_mode="consultant",
            )
        )
        
        session = MagicMock()
        # Initial probe returns 204 (not authenticated)
        session.get.return_value = _Response(status_code=204)
        
        # Mock authenticate POST to return Persona challenge
        session.post.return_value = _Response(
            status_code=200,
            data={"inquiry": "inq-123"},
        )
        
        persona_session = MagicMock()
        persona_session.cookies.get.return_value = None
        
        def mock_get(url, *args, **kwargs):
            if "/authentication" in url:
                return _Response(status_code=204)
            return _Response(status_code=200)

        def mock_post(url, *args, **kwargs):
            if "/authentication" in url:
                return _Response(status_code=200, data={"inquiry": "inq-123"})
            return _Response(
                status_code=200,
                data={"one_time_link": "https://withpersona.com/verify?one-time-token=abc"},
            )

        persona_session.get.side_effect = mock_get
        persona_session.post.side_effect = mock_post
        
        client._thread_local.session = session
        
        exceptions = []
        threads = []
        barrier = threading.Barrier(2)
        
        def run_auth():
            barrier.wait()
            try:
                client.authenticate()
            except PersonaAuthRequired as e:
                exceptions.append(e)
                # Wake up other threads immediately
                client._clear_pending_persona_auth()
            except Exception as e:
                exceptions.append(e)

        with patch("brain_scraper.client.requests.Session", return_value=persona_session):
            for _ in range(2):
                t = threading.Thread(target=run_auth)
                t.start()
                threads.append(t)
                
            for t in threads:
                t.join(timeout=5)
                
        self.assertEqual(len(exceptions), 2)
        self.assertTrue(any(isinstance(exc, PersonaAuthRequired) for exc in exceptions))
        
        # Verify that post was called only ONCE for authentication
        auth_posts = [
            call for call in persona_session.post.call_args_list
            if "/authentication" in call[0][0]
        ]
        self.assertEqual(len(auth_posts), 1)

    def test_clients_share_auth_gate_but_keep_independent_http_transports(self):
        config = self._config(
            api_base_url="https://api.worldquantbrain.com",
            username="user@example.com",
            password="secret",
            account_mode="consultant",
        )
        first = BrainClient(config)
        second = BrainClient(config)

        first_session = MagicMock()
        second_session = MagicMock()
        first._thread_local.session = first_session
        second._thread_local.session = second_session

        self.assertIs(first.session, first_session)
        self.assertIs(second.session, second_session)
        self.assertIsNot(first.session, second.session)
        self.assertIs(first._auth_lock, second._auth_lock)
        self.assertIs(first._auth_complete_event, second._auth_complete_event)

        challenge = PersonaAuthRequired(
            "https://withpersona.com/verify?inquiry-id=shared",
            inquiry_id="shared",
        )
        first._pending_persona_auth = challenge
        self.assertIs(second._pending_persona_auth, challenge)

    def test_cookie_epoch_change_replaces_only_that_clients_stale_transport(self):
        session_file = Path(self.session_path)
        session_file.write_text(
            json.dumps({
                "base_url": "https://api.worldquantbrain.com",
                "cookies": [{
                    "name": "session",
                    "value": "old",
                    "domain": "api.worldquantbrain.com",
                    "path": "/",
                    "expires": None,
                }],
            }),
            encoding="utf-8",
        )
        client = BrainClient(
            self._config(
                api_base_url="https://api.worldquantbrain.com",
                username="user@example.com",
                password="secret",
            )
        )
        stale_session = client.session

        session_file.write_text(
            json.dumps({
                "base_url": "https://api.worldquantbrain.com",
                "cookies": [{
                    "name": "session",
                    "value": "fresh-cookie-value",
                    "domain": "api.worldquantbrain.com",
                    "path": "/",
                    "expires": None,
                }],
            }),
            encoding="utf-8",
        )

        self.assertTrue(client._load_session_from_disk_if_changed(force=True))
        self.assertIsNot(client.session, stale_session)
        self.assertEqual(client.session.cookies.get("session"), "fresh-cookie-value")

    def test_reset_authenticated_session_removes_disk_and_in_memory_cookies(self):
        session_file = Path(self.session_path)
        session_file.write_text(
            json.dumps({
                "base_url": "https://api.worldquantbrain.com",
                "cookies": [{
                    "name": "session",
                    "value": "persisted-cookie",
                    "domain": "api.worldquantbrain.com",
                    "path": "/",
                    "expires": None,
                }],
            }),
            encoding="utf-8",
        )
        config = self._config(
            api_base_url="https://api.worldquantbrain.com",
            username="user@example.com",
            password="secret",
        )
        first = BrainClient(config)
        second = BrainClient(config)
        thread_id = threading.current_thread().ident
        first._authenticated_threads.add(thread_id)
        second._authenticated_threads.add(thread_id)
        first._pending_persona_auth = PersonaAuthRequired(
            "https://withpersona.com/verify?inquiry-id=stale",
            inquiry_id="stale",
        )

        self.assertEqual(first.session.cookies.get("session"), "persisted-cookie")
        self.assertEqual(second.session.cookies.get("session"), "persisted-cookie")
        self.assertTrue(first.reset_authenticated_session())

        self.assertFalse(session_file.exists())
        self.assertIsNone(first._pending_persona_auth)
        self.assertFalse(first.authenticated)
        self.assertFalse(second.authenticated)
        self.assertIsNone(first.session.cookies.get("session"))
        self.assertIsNone(second.session.cookies.get("session"))
        self.assertFalse(first.reset_authenticated_session())

    def test_independent_clients_can_patch_alpha_and_simulate_concurrently(self):
        config = self._config(
            api_base_url="https://api.worldquantbrain.com",
            username="user@example.com",
            password="secret",
        )
        ensemble_client = BrainClient(config)
        auto_submit_client = BrainClient(config)
        both_entered = threading.Barrier(3)
        release = threading.Event()
        errors = []

        def run_request(client, method, url):
            session = MagicMock()

            def request(*args, **kwargs):
                both_entered.wait(timeout=2)
                if not release.wait(timeout=2):
                    raise TimeoutError("test release was not signalled")
                return _Response(status_code=200)

            session.request.side_effect = request
            client._thread_local.session = session
            try:
                client._request_with_retry(method, url, max_backoff_retries=1)
            except Exception as exc:  # pragma: no cover - asserted below
                errors.append(exc)

        simulation = threading.Thread(
            target=run_request,
            args=(ensemble_client, "POST", "https://api.worldquantbrain.com/simulations"),
        )
        hide = threading.Thread(
            target=run_request,
            args=(auto_submit_client, "PATCH", "https://api.worldquantbrain.com/alphas/a1"),
        )
        simulation.start()
        hide.start()
        both_entered.wait(timeout=2)
        release.set()
        simulation.join(timeout=2)
        hide.join(timeout=2)

        self.assertFalse(simulation.is_alive())
        self.assertFalse(hide.is_alive())
        self.assertEqual(errors, [])


if __name__ == "__main__":
    unittest.main()
