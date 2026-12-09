"""
Unit tests for the eval's scoring math. If the ruler is wrong, every
measurement is wrong, so the metrics get their own tests.

Run: python -m unittest discover -s tests
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

for _k in ("OPENAI_API_KEY", "RETELL_API_KEY", "SUPABASE_URL", "SUPABASE_KEY", "N8N_WEBHOOK_BASE"):
    os.environ[_k] = ""

from evals.intent_eval import score  # noqa: E402


class ScoreTest(unittest.TestCase):
    def test_hand_computed_example(self):
        gold = [{"a"}, {"a"}, {"b"}, set(), set()]
        pred = [{"a"}, set(), {"a"}, {"b"}, set()]
        r = score(gold, pred, ["a", "b"])

        a = r["per_label"]["a"]          # tp=1 fp=1 fn=1
        self.assertEqual((a["tp"], a["fp"], a["fn"]), (1, 1, 1))
        self.assertAlmostEqual(a["precision"], 0.5)
        self.assertAlmostEqual(a["recall"], 0.5)
        self.assertAlmostEqual(a["f1"], 0.5)

        b = r["per_label"]["b"]          # tp=0 fp=1 fn=1
        self.assertEqual((b["tp"], b["fp"], b["fn"]), (0, 1, 1))
        self.assertEqual(b["f1"], 0.0)

        m = r["micro"]                   # tp=1 fp=2 fn=2
        self.assertAlmostEqual(m["precision"], 1 / 3)
        self.assertAlmostEqual(m["recall"], 1 / 3)

        self.assertAlmostEqual(r["false_trigger_rate"], 0.5)  # 1 of 2 negatives fired
        self.assertAlmostEqual(r["exact_match"], 2 / 5)

    def test_precision_undefined_when_nothing_predicted(self):
        r = score([{"a"}], [set()], ["a"])
        a = r["per_label"]["a"]
        self.assertIsNone(a["precision"])   # 0/0: not "0% precise", just no predictions
        self.assertEqual(a["recall"], 0.0)
        self.assertIsNone(a["f1"])

    def test_multi_label_partial_credit(self):
        r = score([{"a", "b"}], [{"a"}], ["a", "b"])
        self.assertEqual(r["per_label"]["a"]["recall"], 1.0)
        self.assertEqual(r["per_label"]["b"]["recall"], 0.0)
        self.assertEqual(r["exact_match"], 0.0)


if __name__ == "__main__":
    unittest.main()
