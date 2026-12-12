"""
Grounded voice (design 3, step 6): the voice handler uses the same retrieval
as chat, but nothing like "[1]" may be spoken. The LLM streams token by
token, so a citation can arrive split across chunks ("[", "1", "]").

Fake WebSocket, fake streaming LLM, fake retriever: no network, no keys.

Run: python -m unittest discover -s tests
"""
import json
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(__file__))  # for test_history_dedup.FakeWS

for _k in ("OPENAI_API_KEY", "RETELL_API_KEY", "SUPABASE_URL", "SUPABASE_KEY", "N8N_WEBHOOK_BASE"):
    os.environ[_k] = ""

from aiohttp.test_utils import make_mocked_request  # noqa: E402

from retell import server  # noqa: E402
from retell.kb.prompting import CitationStripper, build_kb_instructions  # noqa: E402
from retell.kb.retriever import Passage, Retrieval  # noqa: E402

from test_history_dedup import FakeWS  # noqa: E402

SEA = Passage("shipping.md#sea-freight", "Shipping › Sea freight", "Sea freight takes 3 to 6 weeks.", 0.74)


def run_stripper(chunks):
    s = CitationStripper()
    return "".join(s.feed(c) for c in chunks) + s.flush()


class CitationStripperTest(unittest.TestCase):
    def test_citation_split_across_chunks(self):
        self.assertEqual(run_stripper(["Takes 3 to 6 weeks ", "[", "1", "]", "."]), "Takes 3 to 6 weeks.")

    def test_several_citations_and_text_after(self):
        self.assertEqual(run_stripper(["LC is fine [2", "][1] and ", "cheap [3]."]), "LC is fine and cheap.")

    def test_non_citation_brackets_are_kept(self):
        self.assertEqual(run_stripper(["Code [OIL-SF-5L] ", "in [2024]."]), "Code [OIL-SF-5L] in [2024].")

    def test_unfinished_bracket_is_released_at_the_end(self):
        self.assertEqual(run_stripper(["about 5 [", "4"]), "about 5 [4")

    def test_voice_prompt_forbids_spoken_citations(self):
        self.assertIn("according to our", build_kb_instructions([SEA], voice=True))
        self.assertNotIn("Cite every fact", build_kb_instructions([SEA], voice=True))


class FakeRetriever:
    def __init__(self, passages=(), fail=False):
        self.passages, self.fail, self.queries = list(passages), fail, []

    async def retrieve(self, query):
        self.queries.append(query)
        if self.fail:
            raise RuntimeError("supabase down")
        return Retrieval(self.passages, self.passages[0].similarity if self.passages else 0.0, bool(self.passages))


class GroundedVoiceTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.rows, self.captured, self._orig = [], {}, {}
        self.retriever = FakeRetriever([SEA])
        self.chunks = ["Sea freight takes 3 to 6 weeks ", "[", "1", "]", "."]

        async def fake_stream(messages, ws, response_id):
            self.captured["messages"] = messages
            for c in self.chunks:  # mimics llm.generate_response_streaming
                await ws.send_str(json.dumps({"response_id": response_id, "content": c, "content_complete": False}))
            await ws.send_str(json.dumps({"response_id": response_id, "content": "", "content_complete": True}))
            return "".join(self.chunks)

        async def get_retriever():
            return self.retriever

        async def noop(*a, **k):
            return None

        patches = {
            "LLM_WS_SECRET": "s3cret",
            "STREAMING_CHUNK_DELAY": 0,
            "KB_ENABLED": True,
            "_get_kb_retriever": get_retriever,
            "generate_response_streaming": fake_stream,
            "save_message": lambda cid, role, msg, channel="voice": self.rows.append(
                {"role": "assistant" if role == "agent" else "user", "content": msg}),
            "get_customer_messages": lambda cid: list(self.rows),
            "get_call_mapping": lambda call_id: "c_" + "V" * 22,
            "delete_call_mapping": lambda call_id: True,
            "start_conversation": lambda *a, **k: None,
            "track_message": lambda *a, **k: None,
            "_process_intents": noop,
        }
        for name, value in patches.items():
            self._orig[name] = getattr(server, name)
            setattr(server, name, value)

    def tearDown(self):
        for name, value in self._orig.items():
            setattr(server, name, value)

    async def call(self, user_text):
        ws = FakeWS([{"interaction_type": "response_required", "response_id": 1,
                      "transcript": [{"role": "user", "content": user_text}]}])
        orig_ws = server.web.WebSocketResponse
        server.web.WebSocketResponse = lambda *a, **k: ws
        try:
            req = make_mocked_request("GET", "/llm-websocket/s3cret/call1",
                                      match_info={"secret": "s3cret", "call_id": "call1"})
            await server.llm_websocket(req)
        finally:
            server.web.WebSocketResponse = orig_ws
        events = [e for e in map(json.loads, ws.sent) if e.get("response_id") == 1]  # not the greeting
        spoken = "".join(e.get("content", "") for e in events)
        return spoken, events

    async def test_spoken_text_has_no_citations(self):
        spoken, events = await self.call("how long to ship a container to Lagos")
        self.assertEqual(spoken, "Sea freight takes 3 to 6 weeks.")
        self.assertTrue(events[-1]["content_complete"])
        self.assertIn("<sources>", self.captured["messages"][0]["content"])

    async def test_saved_reply_matches_what_was_spoken(self):
        await self.call("how long to ship a container to Lagos")
        self.assertEqual(self.rows[-1], {"role": "assistant", "content": "Sea freight takes 3 to 6 weeks."})

    async def test_retrieval_failure_still_answers(self):
        self.retriever = FakeRetriever(fail=True)
        self.chunks = ["I don't know that one. Our support team can help you with it."]
        spoken, _ = await self.call("how long to ship")
        self.assertEqual(spoken, "I don't know that one. Our support team can help you with it.")
        self.assertNotIn("<sources>", self.captured["messages"][0]["content"])

    async def test_kb_disabled_keeps_old_prompt(self):
        server.KB_ENABLED = False
        await self.call("hello")
        self.assertNotIn("Knowledge base rules", self.captured["messages"][0]["content"])
        self.assertEqual(self.retriever.queries, [])


if __name__ == "__main__":
    unittest.main()
