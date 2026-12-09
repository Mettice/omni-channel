"""
CORS allow-list: with ALLOWED_ORIGINS set, only listed origins get an
Access-Control-Allow-Origin header. Unset keeps the old "*" behavior.

Run: python -m unittest discover -s tests
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

for _k in ("OPENAI_API_KEY", "RETELL_API_KEY", "SUPABASE_URL", "SUPABASE_KEY", "N8N_WEBHOOK_BASE"):
    os.environ[_k] = ""

from aiohttp.test_utils import AioHTTPTestCase  # noqa: E402

from retell import server  # noqa: E402

GOOD = "https://shop.example.com"
EVIL = "https://evil.example.net"


class CorsTest(AioHTTPTestCase):
    async def get_application(self):
        return server.create_app()

    def setUp(self):
        self._orig = server.ALLOWED_ORIGINS
        super().setUp()

    def tearDown(self):
        super().tearDown()
        server.ALLOWED_ORIGINS = self._orig

    async def test_allowed_origin_is_echoed(self):
        server.ALLOWED_ORIGINS = [GOOD]
        resp = await self.client.get("/health", headers={"Origin": GOOD})
        self.assertEqual(resp.headers.get("Access-Control-Allow-Origin"), GOOD)
        self.assertIn("Origin", resp.headers.get("Vary", ""))

    async def test_other_origin_gets_no_cors_header(self):
        server.ALLOWED_ORIGINS = [GOOD]
        resp = await self.client.get("/health", headers={"Origin": EVIL})
        self.assertNotIn("Access-Control-Allow-Origin", resp.headers)

    async def test_preflight_for_allowed_origin(self):
        server.ALLOWED_ORIGINS = [GOOD]
        resp = await self.client.options("/chat", headers={
            "Origin": GOOD, "Access-Control-Request-Method": "POST"})
        self.assertEqual(resp.status, 204)
        self.assertEqual(resp.headers.get("Access-Control-Allow-Origin"), GOOD)

    async def test_unset_keeps_wildcard(self):
        server.ALLOWED_ORIGINS = []
        resp = await self.client.options("/chat", headers={
            "Origin": EVIL, "Access-Control-Request-Method": "POST"})
        self.assertEqual(resp.headers.get("Access-Control-Allow-Origin"), "*")


if __name__ == "__main__":
    unittest.main()
