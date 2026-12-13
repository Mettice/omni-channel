"""
The caller speaks again, or hangs up, while a reply is being made (part 4).
Retell throws the old reply away, so the server stops making it. A quote or ticket that is
being sent is never cut off.

Over a real WebSocket, like test_reconnect.

Run: python -m unittest discover -s tests
"""
import asyncio
import json
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(__file__))

import test_reconnect as calls  # noqa: E402
from retell import server  # noqa: E402
from retell.dialogue import OPEN_QUESTION_NOTE  # noqa: E402
from retell.tools.actions import MemoryActionStore  # noqa: E402
from retell.tools.backends import DemoBackend  # noqa: E402

HELLO, TERMS = calls.HELLO, calls.TERMS
QUOTE = {"items": [{"product_code": "OIL-SF-5L", "quantity": 200}],
         "destination_country": "Nigeria", "incoterm": "CIF", "contact": "ana@example.com"}


class SlowBackend(DemoBackend):
    """Sending takes until `go` is set."""

    def __init__(self):
        super().__init__()
        self.started, self.go, self.sent = asyncio.Event(), asyncio.Event(), []

    async def run(self, tool, args, customer_id, key):
        self.started.set()
        await self.go.wait()
        self.sent.append(tool)
        return await super().run(tool, args, customer_id, key)


class OutdatedReplyTest(unittest.IsolatedAsyncioTestCase):
    connect, drop, settled = calls.ReconnectTest.connect, calls.ReconnectTest.drop, calls.ReconnectTest.settled
    reply, ask, remembered = calls.ReconnectTest.reply, calls.ReconnectTest.ask, calls.ReconnectTest.remembered

    async def asyncSetUp(self):
        await calls.ReconnectTest.asyncSetUp(self)
        self.stuck, self.stopped = asyncio.Event(), []

        async def stream_completion(messages, on_text, tools=None, tool_choice="auto"):
            """An answer is a text, a tool call, or "..." at its end: the model never finishes."""
            self.prompts.append([dict(m) for m in messages])
            answer = self.answers.pop(0)
            if isinstance(answer, dict):
                return {"role": "assistant", "content": None, "tool_calls": [{
                    "id": "1", "type": "function",
                    "function": {"name": "request_quote", "arguments": json.dumps(answer)}}]}
            await on_text(answer.removesuffix("..."))
            if answer.endswith("..."):
                self.stuck.set()
                try:
                    await asyncio.sleep(60)
                except asyncio.CancelledError:
                    self.stopped.append(answer)
                    raise
            return {"role": "assistant", "content": answer}

        patcher = mock.patch.object(server, "stream_completion", stream_completion)
        patcher.start()
        self.addCleanup(patcher.stop)

    async def send(self, ws, response_id, *turns, kind="response_required"):
        await ws.send_json({"interaction_type": kind, "response_id": response_id,
                            "transcript": [{"role": r, "content": t} for r, t in turns]})

    async def start(self, *turns):
        ws = await self.connect()
        await self.reply(ws, 0)
        await self.send(ws, 1, *turns)
        return ws

    async def newest(self, ws, response_id):
        """The text of this reply, ignoring what is left of older ones."""
        spoken = ""
        while True:
            event = (await ws.receive(timeout=2)).json()
            if event.get("response_id") != response_id:
                continue
            spoken += event["content"]
            if event["content_complete"]:
                return spoken

    def saved_replies(self):
        return [text for _, role, text in self.rows if role == "agent"][1:]  # after the greeting

    async def test_a_new_question_stops_the_old_answer(self):
        self.answers = ["By road it takes two weeks. And...", "By sea it takes four."]
        ws = await self.start(("agent", HELLO), ("user", "how long by road?"))
        await self.stuck.wait()
        await self.send(ws, 2, ("agent", HELLO), ("user", "how long by road? no, by sea"))
        self.assertEqual(await self.newest(ws, 2), "By sea it takes four.")
        self.assertEqual(len(self.stopped), 1)
        self.assertEqual(self.saved_replies(), ["By sea it takes four."])
        self.assertEqual(len(server.CALLS["call1"].waits), 1)  # the stopped one isn't measured

    async def test_pings_and_transcript_updates_do_not_stop_it(self):
        self.answers = ["One. Two..."]
        ws = await self.start(("agent", HELLO), ("user", "count"))
        await self.stuck.wait()
        await self.send(ws, 0, ("agent", HELLO), ("user", "count"), kind="update_only")
        await ws.send_json({"interaction_type": "ping_pong", "timestamp": 7})
        while (await ws.receive(timeout=2)).json().get("timestamp") != 7:
            pass  # answered while the reply is still being made
        self.assertEqual(self.stopped, [])

    async def test_hanging_up_stops_the_answer(self):
        self.answers = ["One. Two..."]
        ws = await self.start(("agent", HELLO), ("user", "count"))
        await self.stuck.wait()
        await ws.close()
        await self.settled(lambda: self.remembered() == (False, False))
        self.assertEqual((len(self.stopped), self.saved_replies()), (1, []))

    async def test_an_open_question_is_not_lost(self):
        self.answers = [TERMS, "Let me see. It...", "Three weeks."]
        t = [("agent", HELLO), ("user", "quote me 200 cartons")]
        ws = await self.start(*t)
        await self.reply(ws, 1)
        t += [("agent", TERMS), ("user", "how long does")]
        await self.send(ws, 2, *t)
        await self.stuck.wait()
        await self.send(ws, 3, *t[:-1], ("user", "how long does shipping take"))
        await self.newest(ws, 3)
        self.assertIn(OPEN_QUESTION_NOTE, self.prompts[-1][0]["content"])

    async def quote_until_yes(self, *after_yes):
        """The caller has said yes, and the quote is on its way."""
        self.backend, self.store = SlowBackend(), MemoryActionStore()
        for name, value in {"TOOLS_ENABLED": True, "_get_tool_backend": lambda: self.backend,
                            "_get_action_store": lambda: self.store}.items():
            patcher = mock.patch.object(server, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        ask = "Shall I send this quote request?"
        self.answers = [QUOTE, ask, QUOTE, *after_yes]
        t = [("agent", HELLO), ("user", "quote 200 cartons of groundnut oil to Lagos, ana@example.com")]
        ws = await self.start(*t)
        self.assertEqual(await self.reply(ws, 1), ask)
        t += [("agent", ask), ("user", "yes")]
        await self.send(ws, 2, *t)
        await asyncio.wait_for(self.backend.started.wait(), 2)
        return ws, t

    def results(self):
        return [row["status"] for row in self.store.rows.values()]

    async def test_a_quote_is_sent_once_when_the_caller_keeps_talking(self):
        """"Yes", and while it is being sent: "please"."""
        ws, t = await self.quote_until_yes(QUOTE, "Your request is in.")
        await self.send(ws, 3, *t[:-1], ("user", "yes please"))
        before = len(self.prompts)
        await asyncio.sleep(0.3)
        self.assertEqual((self.backend.sent, len(self.prompts)), ([], before))  # the next reply waits
        self.backend.go.set()
        self.assertEqual(await self.newest(ws, 3), "Your request is in.")
        self.assertEqual(self.backend.sent, ["request_quote"])
        self.assertEqual(self.results(), ["done"])  # recorded, and no second proposal
        self.assertIn("submitted", self.prompts[-1][-1]["content"])  # the model sees the reference

    async def test_a_quote_is_still_sent_when_the_caller_hangs_up(self):
        ws, _ = await self.quote_until_yes()
        await ws.close()
        await asyncio.sleep(0.05)
        self.backend.go.set()
        await self.settled(lambda: self.remembered()[0] is False)
        self.assertEqual((self.backend.sent, self.results()), (["request_quote"], ["done"]))

    async def test_the_same_quote_can_be_ordered_again_later(self):
        ws, t = await self.quote_until_yes("It's in.", QUOTE, "Shall I send it again?")
        self.backend.go.set()
        await self.newest(ws, 2)
        await self.send(ws, 3, *t, ("agent", "It's in."), ("user", "send the same one again"))
        await self.newest(ws, 3)
        self.assertEqual(self.results(), ["done", "pending"])  # a new request, to be confirmed


if __name__ == "__main__":
    unittest.main()
