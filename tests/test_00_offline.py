"""
The guard in tests/__init__.py: no test can reach a real service, even with real keys in .env.

`discover -s tests` doesn't load tests/__init__.py by itself. It loads files in name order, so
this one is named to come first: before any test file that loads the settings.

Run: python -m unittest discover -s tests
"""
import asyncio
import os
import socket
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import tests  # noqa: E402
from retell import config, db  # noqa: E402

OUTSIDE = "db.example.invalid"


class OfflineTest(unittest.TestCase):
    def run_one(self, body):
        """Run a small test of its own, and return its result."""
        class Case(unittest.TestCase):
            def test(self):
                body()
        result = unittest.TestResult()
        Case("test").run(result)
        return result

    def test_no_service_is_set_up(self):
        for name in tests.SERVICES:
            self.assertEqual(os.environ[name], "", name)
        self.assertEqual((config.SUPABASE_SERVICE_ROLE_KEY, config.OPENAI_API_KEY, config.RETELL_API_KEY,
                          config.SLACK_WEBHOOK_URL), ("", "", "", ""))
        self.assertIsNone(db.get_supabase())

    def test_going_outside_fails_the_test_even_if_the_error_is_swallowed(self):
        def lookup():
            socket.create_connection((OUTSIDE, 443), timeout=1)

        def address():
            with socket.socket() as s:
                s.settimeout(0.1)
                s.connect(("192.0.2.1", 443))  # reserved for examples: nobody answers

        def in_asyncio():
            asyncio.run(asyncio.open_connection(OUTSIDE, 443))

        for attempt in (lookup, address, in_asyncio):
            def body():
                try:
                    attempt()
                except Exception:
                    pass  # like our database code, which logs the error and carries on
            with self.subTest(attempt.__name__):
                result = self.run_one(body)
                self.assertEqual(len(result.failures), 1)
                self.assertIn("tried to leave this computer", result.failures[0][1])

    def test_this_computer_is_allowed(self):
        def body():
            with socket.create_server(("127.0.0.1", 0)) as server:
                socket.create_connection(("localhost", server.getsockname()[1]), timeout=2).close()
        self.assertTrue(self.run_one(body).wasSuccessful())


if __name__ == "__main__":
    unittest.main()
