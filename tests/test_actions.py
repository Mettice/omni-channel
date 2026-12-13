"""
Confirmation and duplicate protection for write tools (design 4, step 3).

Rules the SERVER enforces (not the prompt):
- request_quote never runs on its first call: it becomes a pending proposal,
  and the model is told to ask the customer.
- It runs only when called again with the exact same arguments, by the same
  customer, in a LATER chat message (turn), before the proposal expires.
- A claimed proposal runs once, even if two requests race for it.
- escalate_to_human runs without confirmation but at most once per message.

In-memory store and a recording backend: no database, no network.

Run: python -m unittest discover -s tests
"""
import asyncio
import os
import sys
import unittest
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from postgrest.exceptions import APIError  # noqa: E402

from retell.tools.actions import ActionRunner, MemoryActionStore, SupabaseActionStore  # noqa: E402
from retell.tools.backends import DemoBackend  # noqa: E402
from retell.tools.registry import tools_for  # noqa: E402

TOOLS = tools_for("fmcg")
QUOTE = {"items": [{"product_code": "OIL-SF-5L", "quantity": 200}],
         "destination_country": "Nigeria", "incoterm": "CIF", "contact": "ana@example.com"}
ESCALATE = {"reason": "customer_request", "summary": "Wants to talk to sales", "contact": ""}
ALICE, BOB = "c_" + "A" * 22, "c_" + "B" * 22


class RecordingBackend:
    def __init__(self, fail=False, delay=0.0):
        self.calls, self.fail, self.delay, self.demo = [], fail, delay, DemoBackend()

    async def run(self, tool, args, customer_id, idempotency_key):
        self.calls.append((tool, customer_id, idempotency_key))
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.fail:
            raise RuntimeError("sales system down")
        return await self.demo.run(tool, args, customer_id, idempotency_key)


class Clock:
    def __init__(self):
        self.t = datetime(2026, 12, 11, 12, 0, tzinfo=timezone.utc)

    def __call__(self):
        return self.t


class ActionRunnerTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.store, self.backend, self.clock = MemoryActionStore(), RecordingBackend(), Clock()

    def runner(self, turn, backend=None):
        return ActionRunner(backend or self.backend, self.store, TOOLS, turn_id=turn, now=self.clock)

    async def test_read_tool_runs_directly_and_is_not_stored(self):
        result = await self.runner("t1").run("track_shipment", {"reference": "SHP-48213"}, ALICE, "k")
        self.assertEqual(result["status"], "at sea")
        self.assertEqual(len(self.backend.calls), 1)
        self.assertEqual(self.store.rows, {})

    async def test_first_quote_call_only_proposes(self):
        result = await self.runner("t1").run("request_quote", QUOTE, ALICE, "k")
        self.assertEqual(result["status"], "needs_confirmation")
        self.assertIn("200 x OIL-SF-5L", result["summary"])
        self.assertIn("same arguments", result["next_step"])
        self.assertEqual(self.backend.calls, [])
        self.assertEqual([r["status"] for r in self.store.rows.values()], ["pending"])

    async def test_a_quote_without_a_contact_is_not_even_proposed(self):
        """Nobody could send the customer the quote."""
        for nothing in ("", "  "):
            result = await self.runner("t1").run("request_quote", {**QUOTE, "contact": nothing}, ALICE, "k")
            self.assertIn("email address or phone number", result["error"])
        self.assertEqual((self.store.rows, self.backend.calls), ({}, []))

    async def test_a_quote_contact_must_come_from_the_customer(self):
        runner = ActionRunner(self.backend, self.store, TOOLS, turn_id="t1", now=self.clock,
                              customer_words=["quote me 200 cartons to Nigeria"])
        self.assertIn("did not write", (await runner.run("request_quote", QUOTE, ALICE, "k"))["error"])
        self.assertEqual(self.store.rows, {})

    async def test_the_customer_confirms_the_contact_too(self):
        first = await self.runner("t1").run("request_quote", QUOTE, ALICE, "k")
        self.assertIn("ana@example.com", first["summary"])
        corrected = {**QUOTE, "contact": "ana@example.org"}
        second = await self.runner("t2").run("request_quote", corrected, ALICE, "k")
        self.assertEqual(second["status"], "needs_confirmation")
        self.assertEqual(self.backend.calls, [])

    async def test_a_ticket_still_works_without_a_contact(self):
        ticket = {"reason": "complaint", "summary": "Pallet arrived wet", "contact": ""}
        self.assertEqual((await self.runner("t1").run("escalate_to_human", ticket, ALICE, "k"))["status"], "escalated")

    async def test_model_cannot_confirm_in_the_same_turn(self):
        runner = self.runner("t1")
        await runner.run("request_quote", QUOTE, ALICE, "k")
        again = await runner.run("request_quote", QUOTE, ALICE, "k")
        self.assertEqual(again["status"], "waiting_for_customer")
        self.assertEqual(self.backend.calls, [])

    async def test_confirmed_in_a_later_turn_runs_once(self):
        await self.runner("t1").run("request_quote", QUOTE, ALICE, "k")
        result = await self.runner("t2").run("request_quote", QUOTE, ALICE, "k")
        self.assertEqual(result["status"], "submitted")
        self.assertRegex(result["quote_ref"], r"^Q-")
        self.assertEqual(len(self.backend.calls), 1)
        self.assertEqual([r["status"] for r in self.store.rows.values()], ["done"])
        self.assertEqual(next(iter(self.store.rows.values()))["result"], result)  # audit log keeps it

    async def test_changed_arguments_are_a_new_proposal(self):
        await self.runner("t1").run("request_quote", QUOTE, ALICE, "k")
        changed = {**QUOTE, "items": [{"product_code": "OIL-SF-5L", "quantity": 300}]}
        result = await self.runner("t2").run("request_quote", changed, ALICE, "k")
        self.assertEqual(result["status"], "needs_confirmation")
        self.assertIn("300 x OIL-SF-5L", result["summary"])
        self.assertEqual(self.backend.calls, [])

    async def test_expired_proposal_must_be_asked_again(self):
        await self.runner("t1").run("request_quote", QUOTE, ALICE, "k")
        self.clock.t += timedelta(minutes=11)
        result = await self.runner("t2").run("request_quote", QUOTE, ALICE, "k")
        self.assertEqual(result["status"], "needs_confirmation")
        self.assertEqual(self.backend.calls, [])
        self.assertEqual(sorted(r["status"] for r in self.store.rows.values()), ["expired", "pending"])

    async def test_another_customer_cannot_confirm_my_proposal(self):
        await self.runner("t1").run("request_quote", QUOTE, ALICE, "k")
        result = await self.runner("t2").run("request_quote", QUOTE, BOB, "k")
        self.assertEqual(result["status"], "needs_confirmation")
        self.assertEqual(self.backend.calls, [])

    async def test_done_action_is_not_rerun_by_a_later_yes(self):
        await self.runner("t1").run("request_quote", QUOTE, ALICE, "k")
        await self.runner("t2").run("request_quote", QUOTE, ALICE, "k")
        result = await self.runner("t3").run("request_quote", QUOTE, ALICE, "k")
        self.assertEqual(result["status"], "needs_confirmation")  # a new request must be confirmed again
        self.assertEqual(len(self.backend.calls), 1)

    async def test_racing_confirmations_run_once(self):
        slow = RecordingBackend(delay=0.05)
        await self.runner("t1", slow).run("request_quote", QUOTE, ALICE, "k")
        a, b = await asyncio.gather(self.runner("t2", slow).run("request_quote", QUOTE, ALICE, "k"),
                                    self.runner("t3", slow).run("request_quote", QUOTE, ALICE, "k"))
        self.assertEqual(len(slow.calls), 1)
        self.assertEqual(sorted([a["status"], b["status"]]), ["in_progress", "submitted"])

    async def test_failed_backend_is_recorded_and_reported_generically(self):
        await self.runner("t1").run("request_quote", QUOTE, ALICE, "k")
        result = await self.runner("t2", RecordingBackend(fail=True)).run("request_quote", QUOTE, ALICE, "k")
        self.assertIn("error", result)
        self.assertNotIn("sales system down", result["error"])
        self.assertEqual([r["status"] for r in self.store.rows.values()], ["failed"])

    async def test_backend_error_result_marks_failed(self):
        bad = {**QUOTE, "items": [{"product_code": "OIL-XX-9L", "quantity": 1}]}
        await self.runner("t1").run("request_quote", bad, ALICE, "k")
        result = await self.runner("t2").run("request_quote", bad, ALICE, "k")
        self.assertIn("OIL-XX-9L", result["error"])
        self.assertEqual([r["status"] for r in self.store.rows.values()], ["failed"])

    async def test_escalation_runs_without_confirmation_once_per_turn(self):
        runner = self.runner("t1")
        first = await runner.run("escalate_to_human", ESCALATE, ALICE, "k")
        second = await runner.run("escalate_to_human", ESCALATE, ALICE, "k")
        self.assertEqual(first["status"], "escalated")
        self.assertEqual(first, second)
        self.assertEqual(len(self.backend.calls), 1)

    async def test_escalation_in_a_new_turn_runs_again(self):
        await self.runner("t1").run("escalate_to_human", ESCALATE, ALICE, "k")
        await self.runner("t2").run("escalate_to_human", ESCALATE, ALICE, "k")
        self.assertEqual(len(self.backend.calls), 2)

    async def test_idempotency_key_reaches_the_backend(self):
        await self.runner("t1").run("request_quote", QUOTE, ALICE, "k")
        await self.runner("t2").run("request_quote", QUOTE, ALICE, "k")
        row = next(iter(self.store.rows.values()))
        self.assertEqual(self.backend.calls[0][2], row["idempotency_key"])


class FakeQuery:
    def __init__(self, client):
        self.client, self.calls = client, []

    def __getattr__(self, name):
        def record(*args, **kwargs):
            self.calls.append((name, args))
            return self
        return record

    def execute(self):
        self.client.log.append(self.calls)
        if self.client.raise_on_insert and any(c[0] == "insert" for c in self.calls):
            raise APIError({"code": "23505", "message": "duplicate key"})
        return type("R", (), {"data": self.client.data})()


class FakeClient:
    def __init__(self, data=None, raise_on_insert=False):
        self.data, self.raise_on_insert, self.log = data or [], raise_on_insert, []

    def table(self, name):
        q = FakeQuery(self)
        q.calls.append(("table", (name,)))
        return q


class SupabaseActionStoreTest(unittest.TestCase):
    def test_insert_returns_false_on_duplicate_key(self):
        store = SupabaseActionStore("", "", client=FakeClient(raise_on_insert=True))
        self.assertFalse(store.insert({"idempotency_key": "k"}))

    def test_claim_is_a_conditional_update(self):
        client = FakeClient(data=[{"id": "x"}])
        self.assertTrue(SupabaseActionStore("", "", client=client).claim("x"))
        calls = client.log[0]
        self.assertIn(("update", ({"status": "running"},)), calls)
        self.assertIn(("eq", ("status", "pending")), calls)  # only a still-pending row can be claimed

    def test_claim_lost_race(self):
        self.assertFalse(SupabaseActionStore("", "", client=FakeClient(data=[])).claim("x"))


if __name__ == "__main__":
    unittest.main()
