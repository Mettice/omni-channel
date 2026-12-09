"""
Client IP for rate limiting must not come from anything the client can
set. X-Forwarded-For is only trusted for the entries our own proxies
appended (TRUSTED_PROXY_HOPS, counted from the right).

Run: python -m unittest discover -s tests
"""
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

for _k in ("OPENAI_API_KEY", "RETELL_API_KEY", "SUPABASE_URL", "SUPABASE_KEY", "N8N_WEBHOOK_BASE"):
    os.environ[_k] = ""

from aiohttp.test_utils import make_mocked_request  # noqa: E402

from retell import server  # noqa: E402

PEER = "10.0.0.1"  # the TCP peer: the proxy, or the client if there is no proxy


def request(xff=None):
    transport = mock.Mock()
    transport.get_extra_info.side_effect = lambda name, default=None: (
        (PEER, 5555) if name == "peername" else default)
    headers = {"X-Forwarded-For": xff} if xff is not None else {}
    return make_mocked_request("POST", "/chat", headers=headers, transport=transport)


class ClientIpTest(unittest.TestCase):
    def setUp(self):
        self._orig = server.TRUSTED_PROXY_HOPS
        server._rate_limit_store.clear()

    def tearDown(self):
        server.TRUSTED_PROXY_HOPS = self._orig
        server._rate_limit_store.clear()

    def test_no_proxy_ignores_forwarded_header(self):
        server.TRUSTED_PROXY_HOPS = 0
        self.assertEqual(server._get_client_ip(request("1.2.3.4")), PEER)

    def test_one_proxy_uses_rightmost_entry(self):
        # Client sent "6.6.6.6" itself; our proxy appended the real IP
        server.TRUSTED_PROXY_HOPS = 1
        self.assertEqual(server._get_client_ip(request("6.6.6.6, 203.0.113.7")), "203.0.113.7")

    def test_two_proxies_count_from_the_right(self):
        server.TRUSTED_PROXY_HOPS = 2
        ip = server._get_client_ip(request("6.6.6.6, 203.0.113.7, 10.1.1.1"))
        self.assertEqual(ip, "203.0.113.7")

    def test_header_missing_or_short_falls_back_to_peer(self):
        server.TRUSTED_PROXY_HOPS = 2
        self.assertEqual(server._get_client_ip(request()), PEER)
        self.assertEqual(server._get_client_ip(request("203.0.113.7")), PEER)

    def test_rotating_fake_header_cannot_bypass_limit(self):
        for hops, xff in ((0, "{i}.0.0.1"), (1, "{i}.0.0.1, 203.0.113.7")):
            server.TRUSTED_PROXY_HOPS = hops
            server._rate_limit_store.clear()
            allowed = [
                server.check_rate_limit(f"chat:{server._get_client_ip(request(xff.format(i=i)))}")
                for i in range(server.RATE_LIMIT_REQUESTS + 1)
            ]
            self.assertTrue(all(allowed[:-1]), hops)
            self.assertFalse(allowed[-1], f"limit bypassed with hops={hops}")


if __name__ == "__main__":
    unittest.main()
