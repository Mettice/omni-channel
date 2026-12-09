"""
SupabaseKBStore against a fake client that records the query-builder calls.
Checks pagination past PostgREST's 1000-row page, batching, and the conflict key.

Run: python -m unittest discover -s tests
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from retell.kb.store import SupabaseKBStore, store_from_env  # noqa: E402


class FakeQuery:
    def __init__(self, client, table):
        self.client, self.calls = client, [("table", table)]

    def __getattr__(self, name):
        def record(*args, **kwargs):
            self.calls.append((name, args, kwargs))
            return self
        return record

    def execute(self):
        self.client.queries.append(self.calls)
        rng = next((c for c in self.calls if c[0] == "range"), None)
        data = []
        if rng:
            start, end = rng[1]
            data = [{"source": f"s{i}", "content_hash": f"h{i}"}
                    for i in range(start, min(end + 1, self.client.total_rows))]
        return type("Result", (), {"data": data})()


class FakeClient:
    def __init__(self, total_rows=0):
        self.total_rows, self.queries = total_rows, []

    def table(self, name):
        return FakeQuery(self, name)

    def rpc(self, name, params):
        self.queries.append([("rpc", name, params)])
        return type("RPC", (), {"execute": lambda s: type("R", (), {"data": [{"source": "a"}]})()})()


class StoreTest(unittest.TestCase):
    def test_existing_paginates_past_1000_rows(self):
        client = FakeClient(total_rows=2500)
        found = SupabaseKBStore("", "", client=client).existing("fmcg", "m")
        self.assertEqual(len(found), 2500)
        self.assertEqual(len(client.queries), 3)  # 0-999, 1000-1999, 2000-2999
        first = client.queries[0]
        self.assertIn(("eq", ("domain", "fmcg"), {}), first)
        self.assertIn(("eq", ("embedding_model", "m"), {}), first)

    def test_upsert_batches_and_uses_unique_key(self):
        client = FakeClient()
        SupabaseKBStore("", "", client=client).upsert([{"source": str(i)} for i in range(250)])
        self.assertEqual(len(client.queries), 3)
        upsert_call = next(c for c in client.queries[0] if c[0] == "upsert")
        self.assertEqual(len(upsert_call[1][0]), 100)
        self.assertEqual(upsert_call[2], {"on_conflict": "domain,embedding_model,source"})

    def test_delete_is_scoped_to_domain_and_model(self):
        client = FakeClient()
        SupabaseKBStore("", "", client=client).delete("fmcg", "m", ["a", "b"])
        calls = client.queries[0]
        self.assertIn(("eq", ("domain", "fmcg"), {}), calls)
        self.assertIn(("eq", ("embedding_model", "m"), {}), calls)
        self.assertIn(("in_", ("source", ["a", "b"]), {}), calls)

    def test_match_calls_sql_function(self):
        client = FakeClient()
        rows = SupabaseKBStore("", "", client=client).match([0.1] * 384, "fmcg", "m", k=4)
        name, params = client.queries[0][0][1], client.queries[0][0][2]
        self.assertEqual(name, "match_kb_chunks")
        self.assertEqual((params["p_domain"], params["p_model"], params["match_count"]), ("fmcg", "m", 4))
        self.assertEqual(rows, [{"source": "a"}])

    def test_requires_service_role_key(self):
        with self.assertRaises(ValueError):
            store_from_env({"SUPABASE_URL": "https://x.supabase.co", "SUPABASE_KEY": "anon-only"})


if __name__ == "__main__":
    unittest.main()
