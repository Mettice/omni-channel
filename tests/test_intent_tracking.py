"""
Detected intents are recorded for the statistics, once each. Nothing else happens with them.

Run: python -m unittest discover -s tests
"""
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

for _k in ("OPENAI_API_KEY", "RETELL_API_KEY", "SUPABASE_URL", "SUPABASE_KEY"):
    os.environ[_k] = ""

from retell import server  # noqa: E402


class IntentTrackingTest(unittest.IsolatedAsyncioTestCase):
    async def test_each_intent_is_recorded_once(self):
        async def detect(message):
            return [("escalate", 0.82), ("pricing", 0.5)]

        with mock.patch.object(server, "detect_intents_hybrid", detect), \
                mock.patch.object(server, "track_intent") as track:
            await server._process_intents("c_ana", "a manager, about prices", "chat")
        self.assertEqual([c.args for c in track.call_args_list],
                         [("c_ana", "escalate", 0.82), ("c_ana", "pricing", 0.5)])

    async def test_a_failure_stays_in_the_background(self):
        async def detect(message):
            raise RuntimeError("embeddings down")

        with mock.patch.object(server, "detect_intents_hybrid", detect), self.assertLogs("omni", "ERROR"):
            await server._process_intents("c_ana", "hi", "chat")


if __name__ == "__main__":
    unittest.main()
