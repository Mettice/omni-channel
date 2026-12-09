"""
Signed session tokens (design 2e, step 1): the server creates customer IDs
and signs them; clients can't forge, alter or extend a token.

Run: python -m unittest discover -s tests
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

for _k in ("OPENAI_API_KEY", "RETELL_API_KEY", "SUPABASE_URL", "SUPABASE_KEY", "N8N_WEBHOOK_BASE"):
    os.environ[_k] = ""

from aiohttp.test_utils import AioHTTPTestCase  # noqa: E402

from retell import server, sessions  # noqa: E402

SECRET = "test-session-secret"
NOW = 1_800_000_000
DAY = 86_400
ALICE = "c_" + "A" * 22  # valid server-format IDs, so only the signature decides
BOB = "c_" + "B" * 22


class TokenTest(unittest.TestCase):
    def test_round_trip(self):
        token, _ = sessions.sign_token(ALICE, SECRET, ttl=DAY, now=NOW)
        self.assertEqual(sessions.verify_token(token, SECRET, now=NOW + 10), ALICE)

    def test_new_ids_are_server_format_and_unique(self):
        ids = {sessions.new_customer_id() for _ in range(200)}
        self.assertEqual(len(ids), 200)
        for cid in ids:
            self.assertRegex(cid, r"^c_[A-Za-z0-9_-]{20,}$")
            self.assertTrue(server.VALID_ID_PATTERN.match(cid))

    def test_tampering_is_rejected(self):
        token, _ = sessions.sign_token(ALICE, SECRET, ttl=DAY, now=NOW)
        v, cid, exp, sig = token.split(".")
        forged = {
            "other id": f"{v}.{BOB}.{exp}.{sig}",
            "longer expiry": f"{v}.{cid}.{int(exp) + 10 * DAY}.{sig}",
            "bad signature": f"{v}.{cid}.{exp}.{sig[:-2]}AA",
            "other version": f"v2.{cid}.{exp}.{sig}",
            "missing part": f"{v}.{cid}.{exp}",
            "empty": "",
            "garbage": "not-a-token",
        }
        for label, bad in forged.items():
            self.assertIsNone(sessions.verify_token(bad, SECRET, now=NOW), label)

    def test_wrong_secret_is_rejected(self):
        token, _ = sessions.sign_token(ALICE, SECRET, ttl=DAY, now=NOW)
        self.assertIsNone(sessions.verify_token(token, "other-secret", now=NOW))

    def test_expired_is_rejected(self):
        token, expires_at = sessions.sign_token(ALICE, SECRET, ttl=DAY, now=NOW)
        self.assertEqual(expires_at, NOW + DAY)
        self.assertIsNone(sessions.verify_token(token, SECRET, now=NOW + DAY))

    def test_empty_secret_never_signs_or_verifies(self):
        with self.assertRaises(ValueError):
            sessions.sign_token(ALICE, "", ttl=DAY, now=NOW)
        token, _ = sessions.sign_token(ALICE, SECRET, ttl=DAY, now=NOW)
        self.assertIsNone(sessions.verify_token(token, "", now=NOW))


class SessionEndpointTest(AioHTTPTestCase):
    async def get_application(self):
        return server.create_app()

    def setUp(self):
        self._orig = server.SESSION_SECRET
        server.SESSION_SECRET = SECRET
        server._rate_limit_store.clear()
        super().setUp()

    def tearDown(self):
        super().tearDown()
        server.SESSION_SECRET = self._orig
        server._rate_limit_store.clear()

    async def new_session(self, token=None):
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        resp = await self.client.post("/session", headers=headers)
        return resp, (await resp.json())

    async def test_no_token_creates_new_customer(self):
        resp, body = await self.new_session()
        self.assertEqual(resp.status, 200)
        self.assertTrue(body["customer_id"].startswith("c_"))
        self.assertEqual(sessions.verify_token(body["token"], SECRET), body["customer_id"])

    async def test_valid_token_keeps_same_customer(self):
        _, first = await self.new_session()
        _, second = await self.new_session(first["token"])
        self.assertEqual(second["customer_id"], first["customer_id"])
        self.assertGreaterEqual(second["expires_at"], first["expires_at"])

    async def test_bad_token_gets_a_new_customer(self):
        _, first = await self.new_session()
        forged = first["token"][:-2] + "AA"
        _, second = await self.new_session(forged)
        self.assertNotEqual(second["customer_id"], first["customer_id"])

    async def test_unset_secret_is_closed(self):
        server.SESSION_SECRET = ""
        resp, _ = await self.new_session()
        self.assertEqual(resp.status, 503)

    async def test_session_is_rate_limited(self):
        for _ in range(server.RATE_LIMIT_REQUESTS):
            resp, _ = await self.new_session()
            self.assertEqual(resp.status, 200)
        resp, _ = await self.new_session()
        self.assertEqual(resp.status, 429)

    async def test_preflight(self):
        resp = await self.client.options("/session", headers={
            "Origin": "https://a.example", "Access-Control-Request-Method": "POST"})
        self.assertEqual(resp.status, 204)


if __name__ == "__main__":
    unittest.main()
