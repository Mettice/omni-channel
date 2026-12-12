"""
Each detected intent must fire its own n8n webhook exactly once.

Bug: _process_intents looped over detected intents but, on every pass, called
a function that re-ran keyword matching and fired ALL keyword webhooks. So
semantic-only intents never fired, and keyword ones fired N times.

Run: python -m unittest discover -s tests
"""
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

for _k in ("OPENAI_API_KEY", "RETELL_API_KEY", "SUPABASE_URL", "SUPABASE_KEY", "N8N_WEBHOOK_BASE"):
    os.environ[_k] = ""

import httpx  # noqa: E402

from retell import intents, server  # noqa: E402
from retell.tools.actions import MemoryActionStore  # noqa: E402

BASE = "https://n8n.test/webhook"


class FakeResponse:
    status_code = 200
    text = "ok"


class FakeAsyncClient:
    """Records every POST instead of hitting the network."""

    posts = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def post(self, url, json=None, timeout=None):
        FakeAsyncClient.posts.append((url, json))
        return FakeResponse()


class _IntentWebhookCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        FakeAsyncClient.posts = []
        self.tracked = []
        self._orig = [
            (server, "detect_intents_hybrid", server.detect_intents_hybrid),
            (server, "track_intent", server.track_intent),
            (intents, "N8N_WEBHOOK_BASE", intents.N8N_WEBHOOK_BASE),
            (intents, "httpx", intents.httpx),
        ]
        intents.N8N_WEBHOOK_BASE = BASE
        intents.httpx = type("FakeHttpx", (), {
            "AsyncClient": FakeAsyncClient,
            "TimeoutException": httpx.TimeoutException,
            "RequestError": httpx.RequestError,
        })
        server.track_intent = lambda cid, name, conf, webhook_triggered=False: \
            self.tracked.append((name, webhook_triggered))

    def tearDown(self):
        for mod, name, val in self._orig:
            setattr(mod, name, val)

    def _detect(self, results):
        async def fake(message, domain=None):
            return results
        server.detect_intents_hybrid = fake


class IntentWebhookTest(_IntentWebhookCase):
    async def test_each_detected_intent_fires_its_webhook_once(self):
        # "zzz" matches no keywords, so only the detector's output should matter.
        self._detect([("escalate", 0.82, "/escalate"), ("bonus", 0.5, "/bonus")])

        await server._process_intents("u1", "zzz", "chat")

        urls = sorted(url for url, _ in FakeAsyncClient.posts)
        self.assertEqual(urls, [f"{BASE}/bonus", f"{BASE}/escalate"])
        intents_sent = sorted(body["intent"] for _, body in FakeAsyncClient.posts)
        self.assertEqual(intents_sent, ["bonus", "escalate"])
        self.assertEqual(sorted(self.tracked), [("bonus", True), ("escalate", True)])

    async def test_payload_shape_unchanged_for_n8n(self):
        self._detect([("escalate", 0.82, "/escalate")])

        await server._process_intents("u1", "zzz", "voice")

        _, body = FakeAsyncClient.posts[0]
        self.assertEqual(set(body), {"customer_id", "message", "channel", "intent", "domain"})
        self.assertEqual(body["customer_id"], "u1")
        self.assertEqual(body["channel"], "voice")

    async def test_no_webhook_base_means_no_calls(self):
        intents.N8N_WEBHOOK_BASE = ""
        self._detect([("escalate", 0.82, "/escalate")])

        await server._process_intents("u1", "zzz", "chat")

        self.assertEqual(FakeAsyncClient.posts, [])
        self.assertEqual(self.tracked, [("escalate", False)])


class WebhooksWithToolsTest(_IntentWebhookCase):
    """
    When the model can act through write tools, the webhook would do the same action
    twice. Without them it is still the only way to reach a person.
    """

    async def posts(self, tools_on, domain="fmcg", store=None):
        FakeAsyncClient.posts, self.tracked[:] = [], []
        self._detect([("escalate", 0.82, "/escalate")])
        with mock.patch.object(server, "TOOLS_ENABLED", tools_on), mock.patch.object(server, "DOMAIN", domain), \
                mock.patch.object(server, "_get_action_store", lambda: store):
            await server._process_intents("u1", "I want a manager", "chat")
        return len(FakeAsyncClient.posts)

    async def test_write_tools_replace_the_webhook_but_the_intent_is_still_tracked(self):
        self.assertEqual(await self.posts(True, store=MemoryActionStore()), 0)
        self.assertEqual(self.tracked, [("escalate", False)])

    async def test_webhook_still_fires_without_write_tools(self):
        self.assertEqual(await self.posts(False, store=MemoryActionStore()), 1)  # tools off
        self.assertEqual(await self.posts(True, store=None), 1)  # no action table: read tools only
        self.assertEqual(await self.posts(True, domain="ecommerce", store=MemoryActionStore()), 1)  # no tools there
        self.assertEqual(self.tracked, [("escalate", True)])


if __name__ == "__main__":
    unittest.main()
