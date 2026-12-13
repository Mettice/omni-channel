"""
The current user message must reach the LLM exactly once.

Bug: handlers saved the message, then loaded history (which now contained it),
then appended it again. These tests use an in-memory fake DB and a fake LLM,
so they need no network and no API keys.

Run: python -m unittest discover -s tests
"""
import asyncio
import json
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

# Blank secrets before import so config.py never loads real keys from .env.
for _k in ("OPENAI_API_KEY", "RETELL_API_KEY", "SUPABASE_URL", "SUPABASE_KEY"):
    os.environ[_k] = ""

from aiohttp import web  # noqa: E402
from aiohttp.test_utils import make_mocked_request  # noqa: E402

from retell import db, server, sessions  # noqa: E402

TEST_SECRET = "test-session-secret"
TOKEN = sessions.sign_token("c_" + "U" * 22, TEST_SECRET, ttl=3600)[0]


class FakeDB:
    """Stands in for Supabase: save appends, load returns everything saved."""

    def __init__(self):
        self.rows = []

    def save(self, customer_id, role, message, channel="voice"):
        self.rows.append({"role": "assistant" if role == "agent" else "user", "content": message})
        return True

    def load(self, customer_id):
        return list(self.rows)


class FakeWS:
    """Minimal stand-in for aiohttp's WebSocketResponse used by llm_websocket."""
    close_code = 1000  # the caller hung up

    def __init__(self, events):
        self._events = [
            type("Msg", (), {"type": web.WSMsgType.TEXT, "data": json.dumps(e)})()
            for e in events
        ]
        self.sent = []

    async def prepare(self, request):
        pass

    def __aiter__(self):
        return self._gen()

    async def _gen(self):
        """Like a patient caller: waits for each reply to end before the next event."""
        for m in self._events:
            yield m
            event = json.loads(m.data)
            if event["interaction_type"] in ("response_required", "reminder_required"):
                await asyncio.wait_for(self._completed(event["response_id"]), 5)

    async def _completed(self, response_id):
        while not any(e.get("response_id") == response_id and e.get("content_complete")
                      for e in map(json.loads, self.sent)):
            await asyncio.sleep(0.001)

    async def send_str(self, s):
        self.sent.append(s)

    async def close(self):
        pass


def user_contents(messages):
    return [m["content"] for m in messages if m["role"] == "user"]


class HistoryDedupTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.db = FakeDB()
        self.captured = {}
        self._orig = {}
        patches = {
            "SESSION_SECRET": TEST_SECRET,
            "save_message": self.db.save,
            "get_customer_messages": self.db.load,
            "start_conversation": lambda *a, **k: None,
            "track_message": lambda *a, **k: None,
            "get_call_mapping": lambda call_id: "u1",
            "delete_call_mapping": lambda call_id: True,
            "_process_intents": self._noop_async,
        }
        for name, fn in patches.items():
            self._orig[name] = getattr(server, name)
            setattr(server, name, fn)

    def tearDown(self):
        for name, fn in self._orig.items():
            setattr(server, name, fn)

    @staticmethod
    async def _noop_async(*a, **k):
        return None

    async def test_chat_sends_user_message_once(self):
        async def fake_llm(messages):
            self.captured["messages"] = messages
            return "ok"

        self._orig["generate_response"] = server.generate_response
        server.generate_response = fake_llm

        req = make_mocked_request("POST", "/chat", headers={
            "Content-Type": "application/json", "Authorization": f"Bearer {TOKEN}"})

        async def body():
            return {"player_id": "u1", "message": "where is my order"}

        req.json = body
        await server.chat(req)

        self.assertEqual(user_contents(self.captured["messages"]), ["where is my order"])
        # The message must still be persisted.
        self.assertIn({"role": "user", "content": "where is my order"}, self.db.rows)

    async def test_chat_prompt_is_system_plus_history_plus_message(self):
        """Context strategy is a plain sliding window: DB history goes to the LLM untouched."""
        prior = [
            {"role": "user" if i % 2 == 0 else "assistant", "content": f"turn {i}"}
            for i in range(10)
        ]
        self.db.rows.extend(prior)

        async def fake_llm(messages):
            self.captured["messages"] = messages
            return "ok"

        self._orig["generate_response"] = server.generate_response
        server.generate_response = fake_llm

        req = make_mocked_request("POST", "/chat", headers={
            "Content-Type": "application/json", "Authorization": f"Bearer {TOKEN}"})

        async def body():
            return {"player_id": "u1", "message": "new question"}

        req.json = body
        await server.chat(req)

        sent = self.captured["messages"]
        self.assertEqual(sent[0]["role"], "system")
        self.assertEqual(sent[1:-1], prior)
        self.assertEqual(sent[-1], {"role": "user", "content": "new question"})

    async def test_voice_sends_user_message_once(self):
        async def fake_stream(messages, on_text, tools=None, tool_choice="auto"):
            self.captured["messages"] = messages
            await on_text("ok")
            return {"role": "assistant", "content": "ok"}

        self._orig["stream_completion"] = server.stream_completion
        server.stream_completion = fake_stream

        fake_ws = FakeWS([
            {"interaction_type": "response_required", "response_id": 1,
             "transcript": [{"role": "user", "content": "where is my order"}]},
        ])
        self._orig["web"] = server.web
        server.web = type("FakeWebModule", (), {
            "WebSocketResponse": lambda: fake_ws,
            "WSMsgType": web.WSMsgType,
        })

        self._orig["LLM_WS_SECRET"] = server.LLM_WS_SECRET
        server.LLM_WS_SECRET = "test-ws-secret"
        req = make_mocked_request("GET", "/llm-websocket/test-ws-secret/call1",
                                  match_info={"secret": "test-ws-secret", "call_id": "call1"})
        await server.llm_websocket(req)

        self.assertEqual(user_contents(self.captured["messages"]), ["where is my order"])
        self.assertIn({"role": "user", "content": "where is my order"}, self.db.rows)

    def test_memory_covers_ten_turns(self):
        """A detour in the middle of a quote must not push out the quantity."""
        client = mock.MagicMock()
        query = client.table.return_value.select.return_value.eq.return_value.order.return_value
        query.limit.return_value.execute.return_value.data = []
        with mock.patch.object(db, "get_supabase", lambda: client):
            db.get_customer_messages("c1")
        query.limit.assert_called_once_with(20)


if __name__ == "__main__":
    unittest.main()
