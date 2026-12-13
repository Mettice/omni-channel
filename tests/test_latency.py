"""
How long the caller waits: measured for each reply, summed up per call, and Retell's own number.

Run: python -m unittest discover -s tests
"""
import asyncio
import json
import os
import sys
import unittest
from unittest import mock

from aiohttp import web

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(__file__))

import test_voice_tools as voice  # noqa: E402
from retell import server  # noqa: E402
from retell.latency import ReplyClock, percentile, summary  # noqa: E402


class NumbersTest(unittest.TestCase):
    def test_percentiles_are_real_waits(self):
        hundred = list(range(100, 0, -1))
        self.assertEqual((percentile(hundred, 50), percentile(hundred, 95)), (50, 95))
        self.assertEqual((percentile([700, 300], 50), percentile([700, 300], 95)), (300, 700))
        self.assertEqual(percentile([400], 95), 400)

    def test_only_the_first_mark_counts(self):
        times = iter([10.0, 10.25, 11.0])
        clock = ReplyClock(now=lambda: next(times))
        clock.mark("answer")
        clock.mark("answer")
        self.assertEqual(str(clock), "answer 250 ms")

    def test_a_reply_without_an_answer_does_not_break_the_summary(self):
        self.assertEqual(summary([{"first words": 100.0, "answer": 900.0}, {"first words": 300.0}]),
                         "2 replies; first words p50 100, p95 300, max 300 ms; answer p50 900, p95 900, max 900 ms")


class CallLatencyTest(voice.VoiceToolsTest):
    """Over the same fake call as the voice tests."""

    async def waits(self, *script):
        self.script = list(script)
        with self.assertLogs("omni", "INFO") as logs, mock.patch.object(server, "RETELL_API_KEY", ""):
            await self.call([("user", "where is SHP-48213")])
        return "\n".join(logs.output)

    async def test_a_filler_is_not_counted_as_the_answer(self):
        run = self.backend.run

        async def slow(*args):
            await asyncio.sleep(0.2)
            return await run(*args)

        self.backend.run = slow
        kept = []
        with mock.patch.object(server, "latency_summary", lambda waits: kept.extend(waits) or "x"):
            log = await self.waits(voice.asks("track_shipment", {"reference": "SHP-48213"}),
                                   voice.says("It is at sea."))
        self.assertRegex(log, r"Latency: ready \d+ ms, first words \d+ ms, answer \d+ ms, done \d+ ms")
        self.assertGreater(kept[0]["answer"] - kept[0]["first words"], 150)

    async def test_the_call_ends_with_one_summary(self):
        self.assertRegex(await self.waits(voice.says("It is at sea.")),
                         r"Latency of call call1: 1 replies; first words p50 \d+")

    async def test_check_ins_are_not_counted(self):
        with self.assertLogs("omni", "INFO") as logs:
            await self.call([("agent", "Anything else?"), voice.SILENCE])
        self.assertNotIn("Latency", "\n".join(logs.output))


# Only the tests above: not the voice tests a second time
for _name in dir(voice.VoiceToolsTest):
    if _name.startswith("test_") and _name not in vars(CallLatencyTest):
        setattr(CallLatencyTest, _name, None)


class RetellReportTest(unittest.IsolatedAsyncioTestCase):
    async def report(self, *answers):
        """Runs against a local stand-in for Retell."""
        answers, self.paths, self.keys = list(answers), [], []

        async def get_call(request):
            self.paths.append(request.path)
            self.keys.append(request.headers["Authorization"])
            status, body = answers.pop(0)
            return web.Response(status=status, text=json.dumps(body), content_type="application/json")

        app = web.Application()
        app.router.add_get("/v2/get-call/{id}", get_call)
        runner = web.AppRunner(app)
        await runner.setup()
        self.addAsyncCleanup(runner.cleanup)
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port, real = runner.addresses[0][1], server.aiohttp.ClientSession.get

        def local(session, url, **kwargs):
            return real(session, url.replace("https://api.retellai.com", f"http://127.0.0.1:{port}"), **kwargs)

        with mock.patch.object(server.aiohttp.ClientSession, "get", local), \
                mock.patch.object(server, "RETELL_REPORT_WAITS", (0, 0)), \
                mock.patch.object(server, "RETELL_API_KEY", "key_test"), self.assertLogs("omni", "INFO") as logs:
            await server._log_retell_latency("call1")
        return "\n".join(logs.output)

    async def test_only_the_numbers_are_logged_and_a_late_report_is_waited_for(self):
        full = {"transcript": "my number is 555", "latency": {"e2e": {"p50": 800, "p95": 1500, "max": 1900}}}
        log = await self.report((200, {"call_id": "call1"}), (200, full))
        self.assertIn("end to end p50 800, p95 1500, max 1900 ms", log)
        self.assertNotIn("555", log)
        self.assertEqual((self.paths, self.keys), (["/v2/get-call/call1"] * 2, ["Bearer key_test"] * 2))

    async def test_a_failure_is_only_a_warning(self):
        log = await self.report((401, {"message": "bad key"}))
        self.assertIn("WARNING", log)
        self.assertNotIn("key_test", log)


if __name__ == "__main__":
    unittest.main()
