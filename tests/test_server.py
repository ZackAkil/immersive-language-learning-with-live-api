# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

import asyncio
from contextlib import asynccontextmanager
import importlib
import os
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient

from server.fingerprint import generate_fingerprint
from server.gemini_live import GeminiLive
from server.recaptcha_validator import RecaptchaValidator
from server.simple_tracker import SimpleTracker


class FakeRequest:
    def __init__(self, host: str = "127.0.0.1", headers: dict[str, str] | None = None):
        self.client = SimpleNamespace(host=host) if host is not None else None
        self.headers = headers or {}


class TestFingerprint(unittest.TestCase):
    def test_prefers_leftmost_x_forwarded_for(self):
        req_a = FakeRequest(
            host="10.0.0.1",
            headers={
                "X-Forwarded-For": "203.0.113.10, 10.0.0.1",
                "User-Agent": "Mozilla/5.0",
            },
        )
        req_b = FakeRequest(
            host="10.0.0.1",
            headers={
                "X-Forwarded-For": "203.0.113.20, 10.0.0.1",
                "User-Agent": "Mozilla/5.0",
            },
        )
        self.assertNotEqual(generate_fingerprint(req_a), generate_fingerprint(req_b))

    def test_falls_back_to_client_host(self):
        req = FakeRequest(host="198.51.100.5", headers={"User-Agent": "Test"})
        self.assertEqual(len(generate_fingerprint(req)), 64)


class TestRecaptchaValidator(unittest.TestCase):
    def test_lazy_client_initialization(self):
        with patch(
            "server.recaptcha_validator.recaptchaenterprise_v1.RecaptchaEnterpriseServiceClient"
        ) as mock_cls:
            validator = RecaptchaValidator(
                project_id="test-proj", recaptcha_key="test-key"
            )
            mock_cls.assert_not_called()
            _ = validator.client
            mock_cls.assert_called_once()


class TestSimpleTracker(unittest.TestCase):
    def test_skips_unconfigured_placeholder_targets(self):
        tracker = SimpleTracker(
            demo_name="demo",
            project_id="my-proj",
            dataset_id="your-dataset-name",
            table_id="your-table-name",
            dev_mode=False,
        )
        with patch("server.simple_tracker.bigquery.Client") as mock_bq:
            tracker._log_event("page_view")
            mock_bq.assert_not_called()

    def test_logs_with_timezone_aware_utc_timestamp(self):
        tracker = SimpleTracker(
            demo_name="demo",
            project_id="my-proj",
            dataset_id="analytics",
            table_id="events",
            dev_mode=False,
        )
        mock_client = MagicMock()
        mock_client.insert_rows_json.return_value = []
        tracker.client = mock_client

        tracker._log_event("session_start", {"lang": "French"})

        mock_client.insert_rows_json.assert_called_once()
        table_ref, rows = mock_client.insert_rows_json.call_args.args
        self.assertEqual(table_ref, "my-proj.analytics.events")
        self.assertTrue(rows[0]["timestamp"].endswith("+00:00"))


class TestGeminiLive(unittest.TestCase):
    def test_start_session_handles_none_setup_config(self):
        class FakeSession:
            async def send_realtime_input(self, **_kwargs):
                pass

            async def send(self, **_kwargs):
                pass

            async def receive(self):
                if False:
                    yield None

        @asynccontextmanager
        async def fake_connect(**_kwargs):
            yield FakeSession()

        with patch("server.gemini_live.genai.Client") as mock_genai:
            mock_genai.return_value.aio.live.connect = fake_connect
            live = GeminiLive(
                project_id="test-proj",
                location="us-central1",
                model="gemini-live-2.5-flash-native-audio",
            )

            async def run():
                events = []
                async for ev in live.start_session(
                    audio_input_queue=asyncio.Queue(),
                    video_input_queue=asyncio.Queue(),
                    text_input_queue=asyncio.Queue(),
                    audio_output_callback=lambda _d: None,
                    setup_config=None,
                ):
                    events.append(ev)
                return events

            # Previously raised TypeError when setup_config was None
            events = asyncio.run(run())
            self.assertEqual(events, [])


class TestServerMain(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # Load server.main with controlled env and mocked load_dotenv
        with (
            patch("dotenv.load_dotenv"),
            patch.dict(
                os.environ,
                {
                    "PROJECT_ID": "test-proj",
                    "RECAPTCHA_SITE_KEY": "",
                    "REDIS_URL": "",
                },
                clear=True,
            ),
        ):
            import server.main as server_main

            cls.server_main = importlib.reload(server_main)

    def test_dev_mode_defaults_false(self):
        self.assertFalse(self.server_main.DEV_MODE)

    def test_cors_wildcard_disables_credentials(self):
        client = TestClient(self.server_main.app)
        resp = client.get("/api/status", headers={"Origin": "https://evil.example"})
        self.assertEqual(resp.status_code, 200)
        self.assertNotEqual(
            resp.headers.get("access-control-allow-credentials"), "true"
        )

    def test_consume_token_enforces_expiry_and_one_time_use(self):
        sm = self.server_main
        sm.valid_tokens.clear()

        # Valid token succeeds once, then fails reuse
        sm.valid_tokens["fresh-token"] = time.time()
        self.assertTrue(sm.consume_token("fresh-token"))
        self.assertFalse(sm.consume_token("fresh-token"))

        # Expired token fails even if cleanup_tokens() was never called
        sm.valid_tokens["expired-token"] = time.time() - (sm.TOKEN_EXPIRY_SECONDS + 5)
        self.assertFalse(sm.consume_token("expired-token"))
        self.assertNotIn("expired-token", sm.valid_tokens)

        # Missing / unknown tokens fail
        self.assertFalse(sm.consume_token(None))
        self.assertFalse(sm.consume_token("does-not-exist"))

    def test_websocket_disconnect_cancels_gemini_session(self):
        sm = self.server_main
        session_started = threading.Event()
        session_cancelled = threading.Event()

        class HangingGeminiLive:
            def __init__(self, **_kwargs):
                pass

            async def start_session(self, **_kwargs):
                session_started.set()
                try:
                    await asyncio.sleep(60)
                    yield {}
                except asyncio.CancelledError:
                    session_cancelled.set()
                    raise

        sm.valid_tokens["ws-token"] = time.time()
        with patch.object(sm, "GeminiLive", HangingGeminiLive):
            client = TestClient(sm.app)
            start = time.monotonic()
            with client.websocket_connect("/ws?token=ws-token") as ws:
                ws.send_text('{"setup": {}}')
                self.assertTrue(session_started.wait(timeout=2.0))
                # Disconnect client before exiting context manager so we verify
                # the server itself cancels start_session (not TestClient teardown).
                ws.close(1000)
                self.assertTrue(session_cancelled.wait(timeout=2.0))
            elapsed = time.monotonic() - start

        self.assertLess(elapsed, 2.0)

    def test_websocket_rejects_expired_token(self):
        sm = self.server_main
        sm.valid_tokens["old-token"] = time.time() - (sm.TOKEN_EXPIRY_SECONDS + 10)
        client = TestClient(sm.app)
        with client.websocket_connect("/ws?token=old-token") as ws:
            msg = ws.receive()
            self.assertEqual(msg["type"], "websocket.close")
            self.assertEqual(msg["code"], 4003)

    def test_auth_endpoint_issues_valid_token_in_simple_mode(self):
        sm = self.server_main
        sm.valid_tokens.clear()
        client = TestClient(sm.app)
        resp = client.post("/api/auth", json={"recaptcha_token": None})
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertIn("session_token", body)
        self.assertIn(body["session_token"], sm.valid_tokens)
        self.assertTrue(sm.consume_token(body["session_token"]))

    def test_auth_endpoint_validates_recaptcha_off_event_loop(self):
        sm = self.server_main
        mock_validator = MagicMock()
        mock_validator.validate_token.return_value = {
            "valid": True,
            "passes_threshold": True,
            "score": 0.9,
        }
        client = TestClient(sm.app)
        with (
            patch.object(sm, "RECAPTCHA_SITE_KEY", "test-site-key"),
            patch.object(sm, "DEV_MODE", False),
            patch.object(sm, "recaptcha_validator", mock_validator),
        ):
            resp = client.post(
                "/api/auth",
                json={"recaptcha_token": "tok-123"},
                headers={"X-Forwarded-For": "198.51.100.77"},
            )
        self.assertEqual(resp.status_code, 200)
        mock_validator.validate_token.assert_called_once_with(
            token="tok-123", recaptcha_action="LOGIN"
        )


if __name__ == "__main__":
    unittest.main()
