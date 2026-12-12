"""
Retell rebuilds a dropped connection in the middle of a call, up to 4 times (design 7, step 0).
The caller never hung up, so the call must carry on: no second greeting, nothing twice.

These run over a real WebSocket, because the difference between "hung up" and "dropped" is in
how the socket closes.

Run: python -m unittest discover -s tests
"""
import asyncio
import json
import os
import sys
import unittest
from unittest import mock

from aiohttp import ClientSession, web

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from retell import graph, server  # noqa: E402
from retell.dialogue import OPEN_QUESTION_NOTE  # noqa: E402

HELLO = server.get_greeting()
TERMS = "Which delivery terms would you like?"


class ReconnectTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.rows, self.saved, self.prompts, self.unmapped = [], [], [], []
        self.answers = []
        self.mapping = {"call1": "c_ana"}

        async def stream_completion(messages, on_text, tools=None, tool_choice="auto"):
            self.prompts.append([dict(m) for m in messages])
            text = self.answers.pop(0)
            await on_text(text)
            return {"role": "assistant", "content": text}

        async def noop(*a, **k):
            return None

        def unmap(call_id):
            self.unmapped.append(call_id)
            self.mapping.pop(call_id, None)

        for name, value in {
            "LLM_WS_SECRET": "s3cret", "STREAMING_CHUNK_DELAY": 0, "KB_ENABLED": False, "TOOLS_ENABLED": False,
            "stream_completion": stream_completion, "get_call_mapping": self.mapping.get,
            "delete_call_mapping": unmap, "start_conversation": lambda *a, **k: None,
            "save_message": lambda c, role, text, channel="voice": self.rows.append((c, role, text)),
            "get_customer_messages": lambda c: self.saved + [
                {"role": "assistant" if r == "agent" else "user", "content": t} for _, r, t in self.rows],
            "track_message": lambda *a, **k: None, "_process_intents": noop,
        }.items():
            patcher = mock.patch.object(server, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        for name in ("generate_response_streaming",):  # the no-tools path calls the model through llm.py
            patcher = mock.patch.dict(getattr(server, name).__globals__, {"stream_completion": stream_completion})
            patcher.start()
            self.addCleanup(patcher.stop)

        # Started like main() does. aiohttp's TestServer would cancel the reply when the client
        # drops; the real server lets it finish.
        runner = web.AppRunner(server.create_app())
        await runner.setup()
        self.addAsyncCleanup(runner.cleanup)
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        self.port = runner.addresses[0][1]
        self.client = ClientSession()
        self.addAsyncCleanup(self.client.close)
        self.addCleanup(server.CALLS.clear)

    async def connect(self, call_id="call1"):
        return await self.client.ws_connect(f"http://127.0.0.1:{self.port}/llm-websocket/s3cret/{call_id}")

    async def drop(self, ws):
        """The network goes away: no goodbye, no close message."""
        ws._response.connection.transport.abort()
        await asyncio.sleep(0.05)

    async def settled(self, check):
        for _ in range(100):
            await asyncio.sleep(0.01)
            if check():
                return
        self.fail("the server never got there")

    async def reply(self, ws, response_id):
        spoken = ""
        while True:
            event = json.loads((await ws.receive(timeout=2)).data)
            if "response_id" not in event:
                continue
            self.assertEqual(event["response_id"], response_id)
            spoken += event["content"]
            if event["content_complete"]:
                return spoken

    async def ask(self, ws, response_id, *turns):
        await ws.send_json({"interaction_type": "response_required", "response_id": response_id,
                            "transcript": [{"role": r, "content": t} for r, t in turns]})
        return await self.reply(ws, response_id)

    def model_saw(self):
        return [m["content"] for m in self.prompts[-1][1:]]

    def remembered(self):
        return "call1" in server.CALLS, "call1" in repr(dict(graph.CHECKPOINTS.storage))

    async def test_the_call_carries_on(self):
        self.saved = [{"role": "user", "content": "I'm Ana"}]
        self.answers = ["Two weeks.", "Four weeks."]
        t = [("agent", HELLO), ("user", "how long by road?")]
        ws = await self.connect()
        self.assertEqual(await self.reply(ws, 0), HELLO)
        await self.ask(ws, 1, *t)
        await self.drop(ws)

        ws = await self.connect()
        t += [("agent", "Two weeks."), ("user", "and by sea?")]
        # reply() fails on any other reply number, so this also proves there's no second greeting
        self.assertEqual(await self.ask(ws, 2, *t), "Four weeks.")
        self.assertEqual(self.model_saw(), ["I'm Ana", HELLO, "how long by road?", "Two weeks.", "and by sea?"])
        self.assertEqual([text for _, _, text in self.rows].count(HELLO), 1)

    async def test_the_open_question_survives(self):
        self.answers = [TERMS, f"Three weeks. {TERMS}"]
        t = [("agent", HELLO), ("user", "quote me 200 cartons")]
        ws = await self.connect()
        await self.reply(ws, 0)
        await self.ask(ws, 1, *t)
        await self.drop(ws)

        ws = await self.connect()
        await self.ask(ws, 2, *t, ("agent", TERMS), ("user", "how long does shipping take"))
        self.assertIn(OPEN_QUESTION_NOTE, self.prompts[-1][0]["content"])

    async def test_the_last_reply_can_still_be_repeated_in_full(self):
        self.answers = ["Sea freight takes three weeks."]
        t = [("agent", HELLO), ("user", "how long by sea?")]
        ws = await self.connect()
        await self.reply(ws, 0)
        await self.ask(ws, 1, *t)
        await self.drop(ws)

        ws = await self.connect()
        self.assertEqual(await self.ask(ws, 2, *t, ("agent", "Sea freight"), ("user", "can you repeat that?")),
                         "Sea freight takes three weeks.")

    async def test_the_customer_is_still_known_without_call_details(self):
        self.answers = ["Hi.", "Hi again."]
        ws = await self.connect()
        await self.reply(ws, 0)
        await ws.send_json({"interaction_type": "call_details", "call": {"metadata": {"customer_id": "c_real"}}})
        await self.ask(ws, 1, ("agent", HELLO), ("user", "hello"))
        await self.drop(ws)

        ws = await self.connect()
        await self.ask(ws, 2, ("agent", HELLO), ("user", "hello"), ("agent", "Hi."), ("user", "still there?"))
        self.assertEqual({customer for customer, _, _ in self.rows}, {"c_real"})

    async def test_call_details_sent_again_change_nothing(self):
        details = {"interaction_type": "call_details", "call": {"metadata": {"customer_id": "c_ana"}}}
        for _ in range(2):
            ws = await self.connect()
            await ws.send_json(details)
            await self.settled(lambda: self.rows)
            await self.drop(ws)
        self.assertEqual(self.rows, [("c_ana", "agent", HELLO)])

    async def test_a_greeting_that_was_cut_short_is_started_again(self):
        with mock.patch.object(server, "STREAMING_CHUNK_DELAY", 0.05):
            ws = await self.connect()
            await ws.receive()  # only the settings
            await self.drop(ws)
            await asyncio.sleep(0.3)
        ws = await self.connect()
        self.assertEqual(await self.reply(ws, 0), HELLO)

    async def test_the_new_connection_can_come_before_the_old_one_is_noticed(self):
        """The old one ending must not wipe the call the new one is using."""
        self.answers = [TERMS, "Three weeks."]
        t = [("agent", HELLO), ("user", "quote me 200 cartons")]
        old = await self.connect()
        await self.reply(old, 0)
        await self.ask(old, 1, *t)
        new = await self.connect()
        await new.send_json({"interaction_type": "ping_pong", "timestamp": 1})
        while json.loads((await new.receive(timeout=2)).data).get("response_type") != "ping_pong":
            pass  # the new connection is being served
        await old.close()
        await asyncio.sleep(0.05)
        self.assertEqual(self.unmapped, [])
        await self.ask(new, 2, *t, ("agent", TERMS), ("user", "how long does shipping take"))
        self.assertIn(OPEN_QUESTION_NOTE, self.prompts[-1][0]["content"])

    async def test_a_normal_hang_up_is_forgotten_at_once(self):
        self.answers = [TERMS]
        ws = await self.connect()
        await self.reply(ws, 0)
        await self.ask(ws, 1, ("agent", HELLO), ("user", "quote me 200 cartons"))
        self.assertEqual(self.remembered(), (True, True))
        await ws.close()
        await self.settled(lambda: self.remembered() == (False, False))
        self.assertEqual(self.unmapped, ["call1"])

    async def test_a_dropped_call_that_never_comes_back_is_forgotten_later(self):
        self.answers = [TERMS]
        with mock.patch.object(server, "RECONNECT_WINDOW", 0.2):
            ws = await self.connect()
            await self.reply(ws, 0)
            await self.ask(ws, 1, ("agent", HELLO), ("user", "quote me 200 cartons"))
            await self.drop(ws)
            self.assertEqual((self.remembered(), self.unmapped), ((True, True), []))
            await self.settled(lambda: self.remembered() == (False, False))
        self.assertEqual(self.unmapped, ["call1"])

    async def test_a_call_that_came_back_is_not_forgotten_by_the_old_timer(self):
        self.answers = [TERMS]
        with mock.patch.object(server, "RECONNECT_WINDOW", 0.1):
            ws = await self.connect()
            await self.reply(ws, 0)
            await self.ask(ws, 1, ("agent", HELLO), ("user", "quote me 200 cartons"))
            await self.drop(ws)
            ws = await self.connect()  # keep it: an unused connection is closed
            await asyncio.sleep(0.25)
        self.assertEqual(self.remembered(), (True, True))

    async def test_another_call_is_greeted_and_shares_nothing(self):
        ws = await self.connect()
        await self.reply(ws, 0)
        await self.drop(ws)
        self.assertEqual(await self.reply(await self.connect("call2"), 0), HELLO)


if __name__ == "__main__":
    unittest.main()
