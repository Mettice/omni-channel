"""
Error responses must not leak internals (provider errors, raw upstream
bodies, exception text). They return a generic message plus a request ID
that also appears in the server log.

Run: python -m unittest discover -s tests
"""
import json
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

for _k in ("OPENAI_API_KEY", "RETELL_API_KEY", "SUPABASE_URL", "SUPABASE_KEY", "N8N_WEBHOOK_BASE"):
    os.environ[_k] = ""

from aiohttp.test_utils import make_mocked_request  # noqa: E402

from retell import db, server, sessions  # noqa: E402

SECRET = "sk-internal-detail-12345"
SESSION_SECRET = "test-session-secret"
AUTH = {"Authorization": "Bearer " + sessions.sign_token("c_" + "U" * 22, SESSION_SECRET, ttl=3600)[0]}


def json_request(path, body, method="POST"):
    req = make_mocked_request(method, path, headers={"Content-Type": "application/json", **AUTH})

    async def _json():
        return body

    req.json = _json
    return req


class ErrorResponseTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._orig = {}
        self.patch(server, "SESSION_SECRET", SESSION_SECRET)

    def patch(self, obj, name, value):
        self._orig[(obj, name)] = getattr(obj, name)
        setattr(obj, name, value)

    def tearDown(self):
        for (obj, name), value in self._orig.items():
            setattr(obj, name, value)

    def assert_generic(self, resp, status):
        body = json.loads(resp.text)
        self.assertEqual(resp.status, status)
        self.assertNotIn(SECRET, resp.text)
        self.assertIn("error", body)
        self.assertRegex(body.get("request_id", ""), r"^[0-9a-f]{8}$")
        return body

    async def test_chat_llm_failure_is_generic(self):
        async def failing_llm(messages):
            raise RuntimeError(f"OpenAI API error (HTTP 429): {SECRET}")

        for name, fn in {
            "generate_response": failing_llm,
            "get_customer_messages": lambda cid: [],
            "save_message": lambda *a, **k: True,
            "start_conversation": lambda *a, **k: None,
            "track_message": lambda *a, **k: None,
        }.items():
            self.patch(server, name, fn)

        with self.assertLogs("omni", level="ERROR") as logs:
            resp = await server.chat(json_request("/chat", {"player_id": "u1", "message": "hi"}))

        body = self.assert_generic(resp, 500)
        self.assertNotIn("OpenAI", resp.text)
        # The real error and the same request ID are in the log
        joined = "\n".join(logs.output)
        self.assertIn(body["request_id"], joined)
        self.assertIn(SECRET, joined)

    async def test_retell_error_body_is_not_forwarded(self):
        class FakeResp:
            status = 401

            async def text(self):
                return json.dumps({"message": f"Invalid API key {SECRET}"})

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

        class FakeSession:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

            def post(self, *a, **k):
                return FakeResp()

        self.patch(server, "RETELL_API_KEY", "test-key")
        self.patch(server.aiohttp, "ClientSession", FakeSession)

        with self.assertLogs("omni", level="ERROR"):
            resp = await server.create_call(make_mocked_request("POST", "/create-call", headers=AUTH))

        self.assert_generic(resp, 502)
        self.assertNotIn("Invalid API key", resp.text)

    async def test_domains_db_failure_is_generic(self):
        class FailingSupabase:
            def table(self, name):
                raise RuntimeError(f"connection to db failed: {SECRET}")

        self.patch(db, "get_supabase", lambda: FailingSupabase())

        with self.assertLogs("omni", level="ERROR"):
            resp = await server.api_domains_list(make_mocked_request("GET", "/api/domains"))

        self.assert_generic(resp, 500)


if __name__ == "__main__":
    unittest.main()
