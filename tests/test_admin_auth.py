"""
Admin API auth: /api/analytics/* and /api/domains need
"Authorization: Bearer <ADMIN_API_KEY>". With no key configured they
are closed (503), not open. Public routes and CORS preflights stay open.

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

KEY = "test-admin-key-123"
ADMIN_PATHS = ["/api/analytics/stats", "/api/analytics/conversations", "/api/domains"]


class AdminAuthTest(AioHTTPTestCase):
    async def get_application(self):
        return server.create_app()

    def setUp(self):
        self._orig = server.ADMIN_API_KEY
        server.ADMIN_API_KEY = KEY
        super().setUp()

    def tearDown(self):
        super().tearDown()
        server.ADMIN_API_KEY = self._orig

    async def test_no_key_is_401(self):
        for path in ADMIN_PATHS:
            resp = await self.client.get(path)
            self.assertEqual(resp.status, 401, path)

    async def test_wrong_key_is_401(self):
        resp = await self.client.get("/api/domains", headers={"Authorization": "Bearer nope"})
        self.assertEqual(resp.status, 401)

    async def test_write_without_key_is_401(self):
        for method in ("POST", "PUT"):
            resp = await self.client.request(method, "/api/domains", json={"domain": "x"})
            self.assertEqual(resp.status, 401, method)

    async def test_right_key_passes(self):
        # No database configured, so the handler itself answers; it's just not 401
        resp = await self.client.get("/api/domains", headers={"Authorization": f"Bearer {KEY}"})
        self.assertNotIn(resp.status, (401, 503))

    async def test_unset_key_closes_admin_api(self):
        server.ADMIN_API_KEY = ""
        resp = await self.client.get("/api/domains", headers={"Authorization": "Bearer "})
        self.assertEqual(resp.status, 503)

    async def test_preflight_and_public_routes_stay_open(self):
        resp = await self.client.options("/api/domains", headers={
            "Origin": "https://a.example", "Access-Control-Request-Method": "PUT"})
        self.assertEqual(resp.status, 204)
        for path in ("/health", "/api/voices"):
            resp = await self.client.get(path)
            self.assertEqual(resp.status, 200, path)

    async def test_401_is_readable_by_browser(self):
        resp = await self.client.get("/api/domains")
        self.assertIn("Access-Control-Allow-Origin", resp.headers)


if __name__ == "__main__":
    unittest.main()
