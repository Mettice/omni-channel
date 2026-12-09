"""
Voice WebSocket auth (design 2e, step 4). Retell sends no auth on the custom
LLM socket, so only connections to /llm-websocket/<LLM_WS_SECRET>/<call_id>
are accepted; the handshake is refused for anything else.

Run: python -m unittest discover -s tests
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

for _k in ("OPENAI_API_KEY", "RETELL_API_KEY", "SUPABASE_URL", "SUPABASE_KEY", "N8N_WEBHOOK_BASE"):
    os.environ[_k] = ""

import aiohttp  # noqa: E402
from aiohttp.test_utils import AioHTTPTestCase  # noqa: E402

from retell import server  # noqa: E402

WS_SECRET = "test-ws-secret-abc"


class WsSecretTest(AioHTTPTestCase):
    async def get_application(self):
        return server.create_app()

    def setUp(self):
        self._orig = server.LLM_WS_SECRET
        server.LLM_WS_SECRET = WS_SECRET
        self.connected_calls = []
        self._orig_mapping = server.get_call_mapping
        server.get_call_mapping = lambda call_id: self.connected_calls.append(call_id)
        super().setUp()

    def tearDown(self):
        super().tearDown()
        server.LLM_WS_SECRET = self._orig
        server.get_call_mapping = self._orig_mapping

    async def handshake_status(self, path):
        try:
            ws = await self.client.ws_connect(path)
        except aiohttp.WSServerHandshakeError as e:
            return e.status
        await ws.close()
        return 101

    async def test_right_secret_connects(self):
        self.assertEqual(await self.handshake_status(f"/llm-websocket/{WS_SECRET}/call_1"), 101)
        self.assertEqual(self.connected_calls, ["call_1"])

    async def test_wrong_secret_is_refused_before_handler_runs(self):
        self.assertEqual(await self.handshake_status("/llm-websocket/wrong-secret/call_1"), 403)
        self.assertEqual(self.connected_calls, [])

    async def test_old_route_without_secret_is_gone(self):
        self.assertEqual(await self.handshake_status("/llm-websocket/call_1"), 404)
        self.assertEqual(self.connected_calls, [])

    async def test_unset_secret_is_closed(self):
        server.LLM_WS_SECRET = ""
        # Even an empty secret segment can't match an unset secret
        self.assertEqual(await self.handshake_status("/llm-websocket/x/call_1"), 503)
        self.assertEqual(self.connected_calls, [])


if __name__ == "__main__":
    unittest.main()
