"""
/chat and /create-call take the customer ID only from a signed session
token (design 2e, step 2). IDs sent in the body or query are ignored.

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

from retell import server, sessions  # noqa: E402

SECRET = "test-session-secret"
ALICE = "c_" + "A" * 22
BOB = "c_" + "B" * 22


def token_for(customer_id, secret=SECRET, ttl=3600):
    return sessions.sign_token(customer_id, secret, ttl=ttl)[0]


def chat_request(body, token=None):
    headers = {"Content-Type": "application/json"}
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    req = make_mocked_request("POST", "/chat", headers=headers)

    async def _json():
        return body

    req.json = _json
    return req


class Base(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._orig = {}
        self.patch(server, "SESSION_SECRET", SECRET)
        server._rate_limit_store.clear()
        self.loaded_for, self.saved_for = [], []

        async def fake_llm(messages):
            return "ok"

        for name, fn in {
            "generate_response": fake_llm,
            "get_customer_messages": lambda cid: self.loaded_for.append(cid) or [],
            "save_message": lambda cid, *a, **k: self.saved_for.append(cid) or True,
            "start_conversation": lambda *a, **k: None,
            "track_message": lambda *a, **k: None,
            "detect_intents_hybrid": lambda *a, **k: [],
        }.items():
            self.patch(server, name, fn)

    def patch(self, obj, name, value):
        self._orig.setdefault((obj, name), getattr(obj, name))
        setattr(obj, name, value)

    def tearDown(self):
        for (obj, name), value in self._orig.items():
            setattr(obj, name, value)
        server._rate_limit_store.clear()


class ChatSessionTest(Base):
    async def test_missing_token_is_401(self):
        resp = await server.chat(chat_request({"player_id": ALICE, "message": "hi"}))
        self.assertEqual(resp.status, 401)
        self.assertEqual(self.loaded_for, [])

    async def test_bad_or_expired_token_is_401(self):
        for token in ("garbage", token_for(ALICE, secret="other"), token_for(ALICE, ttl=-1)):
            resp = await server.chat(chat_request({"message": "hi"}, token))
            self.assertEqual(resp.status, 401)
        self.assertEqual(self.loaded_for, [])

    async def test_body_id_is_ignored_token_id_is_used(self):
        # Token says Alice; body claims Bob. Bob's history must not be touched.
        resp = await server.chat(chat_request({"player_id": BOB, "message": "hi"}, token_for(ALICE)))
        self.assertEqual(resp.status, 200)
        self.assertEqual(self.loaded_for, [ALICE])
        self.assertEqual(set(self.saved_for), {ALICE})

    async def test_no_player_id_needed(self):
        resp = await server.chat(chat_request({"message": "hi"}, token_for(ALICE)))
        self.assertEqual(resp.status, 200)

    async def test_unset_secret_is_503(self):
        self.patch(server, "SESSION_SECRET", "")
        resp = await server.chat(chat_request({"message": "hi"}, token_for(ALICE)))
        self.assertEqual(resp.status, 503)

    async def test_401_is_readable_by_browser(self):
        resp = await server.chat(chat_request({"message": "hi"}))
        self.assertIn("Access-Control-Allow-Origin", resp.headers)


class CreateCallSessionTest(Base):
    def setUp(self):
        super().setUp()
        self.sent_payloads, self.mapped = [], []
        test = self

        class FakeResp:
            status = 201

            async def text(self):
                return json.dumps({"access_token": "at", "call_id": "call_1"})

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

        class FakeSession:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

            def post(self, url, json=None, **k):
                test.sent_payloads.append(json)
                return FakeResp()

        self.patch(server, "RETELL_API_KEY", "test-key")
        self.patch(server.aiohttp, "ClientSession", FakeSession)
        self.patch(server, "store_call_mapping", lambda call_id, cid: self.mapped.append((call_id, cid)) or True)

    def call_request(self, query, token=None):
        headers = {"Authorization": f"Bearer {token}"} if token is not None else {}
        return make_mocked_request("POST", f"/create-call{query}", headers=headers)

    async def test_missing_token_is_401_and_retell_not_called(self):
        resp = await server.create_call(self.call_request(f"?customer_id={ALICE}"))
        self.assertEqual(resp.status, 401)
        self.assertEqual(self.sent_payloads, [])

    async def test_query_id_is_ignored_token_id_is_used(self):
        resp = await server.create_call(self.call_request(f"?customer_id={BOB}", token_for(ALICE)))
        self.assertEqual(resp.status, 200)
        self.assertEqual(self.sent_payloads[0]["metadata"]["customer_id"], ALICE)
        self.assertEqual(self.mapped, [("call_1", ALICE)])


if __name__ == "__main__":
    unittest.main()
