"""
Written text to spoken text (design 7, step 1).

A wrong conversion is worse than none: "5-6 weeks" read as a phone number is a bug, "5-6 weeks"
left alone is only a little ugly. So half of these tests are about text that must NOT change.

Run: python -m unittest discover -s tests
"""
import glob
import os
import random
import re
import sys
import time
import unittest
from datetime import date

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from retell.speech import MAX_WAIT, Sentences, finished_part, spoken, turn_size, written  # noqa: E402

TODAY = date(2026, 12, 12)
KB = os.path.join(os.path.dirname(__file__), "..", "docs", "kb", "fmcg")

PAIRS = {
    "references": [
        ("SHP-48213 is at sea.", "S H P, 4 8 2 1 3 is at sea."),
        ("The reference is T-3F9A21.", "The reference is T, 3 F 9 A 2 1."),
        ("Q-FACADE", "Q, F A C A D E"),  # a random reference can look like a word
    ],
    "product codes": [
        ("OIL-SF-5L", "OIL, S F, 5 L"),
        ("OIL-PO-20L", "OIL, P O, 20 L"),
        ("GRN-RICE-25", "G R N, RICE, 25"),
        ("HH-LP-2KG or HH-LP-500G", "H H, L P, 2 K G or H H, L P, 500 G"),
        ("BEV-WATER-1500", "BEV, WATER, 1500"),
    ],
    "dates": [
        ("It arrives on 2026-12-28.", "It arrives on 28 December."),
        ("2027-01-19", "19 January"),
        ("2027-07-01", "1 July 2027"),
        ("12/01/2027", "12 January"),  # day first, as in Europe
        ("01.02.2025 or 28-12-2026", "1 February 2025 or 28 December"),
        ("12/28/2026", "28 December"),  # can only be month first
    ],
    "times": [
        ("08:00 to 18:00 CET", "8 AM to 6 PM Central European Time"),
        ("Central European Time (CET)", "Central European Time"),  # as our own page writes it
        ("08:00-18:00", "8 AM to 6 PM"),
        ("16:30 CEST", "4 30 PM Central European Summer Time"),
        ("09:05", "9 oh 5 AM"),
        ("12:00 and 00:00", "noon and midnight"),
        ("12:15 and 00:15", "12 15 PM and 12 15 AM"),
        ("8:00 am, 8:30 PM, 3:30 p.m. today", "8 AM, 8 30 PM, 3 30 PM today"),
    ],
    "money": [
        ("above EUR 50,000", "above 50,000 euros"),
        ("€1,250.50", "1,250 euros 50"),
        ("1250.00 EUR", "1250 euros"),
        ("$1", "1 dollar"),
        ("£20.05", "20 pounds and 5 pence"),
        ("€0.85 per can", "85 cents per can"),
        ("€1.5 million", "1.5 million euros"),
        ("€50–60 or EUR 50,000-60,000", "50 to 60 euros or 50,000 to 60,000 euros"),
    ],
    "phone numbers": [
        ("Call 699 123 456.", "Call 6 9 9, 1 2 3, 4 5 6."),
        ("+31 10 123 4567", "plus 3 1 1, 0 1 2, 3 4 5, 6 7"),
        ("+49 (0)40 123 45 67", "plus 4 9 4, 0 1 2, 3 4 5, 6 7"),  # the (0) isn't dialled after +49
        ("0101234567", "0 1 0, 1 2 3, 4 5 6, 7"),
    ],
    "emails": [
        ("Write to ana.b@example.com.", "Write to ana dot b at example dot com."),
        ("sales-eu_1@example.co.uk", "sales dash eu underscore 1 at example dot co dot uk"),
    ],
    "units and ranges": [
        ("A 20ft container", "A 20 foot container"),
        ("in 20ft and 40ft units", "in 20 foot and 40 foot units"),
        ("5 kg and 25 kg bags", "5 kilos and 25 kilo bags"),
        ("a 1 kg pack, 750ml", "a 1 kilo pack, 750 millilitres"),
        ("1.5 L bottles", "1.5 litre bottles"),
        ("3–4 weeks", "3 to 4 weeks"),
        ("6-8 weeks, 10-15% off", "6 to 8 weeks, 10 to 15% off"),
        ("3 – 4 weeks", "3 to 4 weeks"),
        ("2-5 kg", "2 to 5 kilos"),
    ],
    "symbols": [
        ("**SHP-48213** is `at sea`.", "S H P, 4 8 2 1 3 is at sea."),
        ("- Rice\n- Oil", "Rice\nOil"),
        ("## Shipping\n* By *sea*", "Shipping\nBy sea"),
    ],
}

UNCHANGED = [
    "", " ", "Hello, how can I help?", "Yes. Shall I send it?",
    "200 cartons, 1,250,000 units, 0.5% and 100%.", "We are ISO 22000 and HACCP certified.",
    "Under FOB and CIF terms, at 110% of the invoice value.", "In 2026 we moved 25 tonnes.",
    "It takes 6 to 8 weeks.", "Is that a 24/7 service, and/or by rail?", "x-ray, T-SHIRT, VAT-FREE, long-grain",
    "2026-13-45", "45/45/2027", "31.02.2027", "45-45-2027",  # not real dates
    "In 2026 – 3 weeks from now.", "Sea freight – our cheapest option - is slower.",
    "€1.250", "€1.250,50",  # 1250 euros in Germany, 1.25 in England: don't guess about money
    "at 3:30", "a ratio of 1:10",  # morning or afternoon? time at all?
    "25:00", "version 1.2.3", "5*3", "It's 5m long.", "a 5G router",
]


class SpokenTest(unittest.TestCase):
    def test_pairs(self):
        for kind, pairs in PAIRS.items():
            for written, expected in pairs:
                with self.subTest(kind=kind, written=written):
                    self.assertEqual(spoken(written, TODAY), expected)

    def test_left_alone(self):
        for text in UNCHANGED:
            with self.subTest(text=text):
                self.assertEqual(spoken(text, TODAY), text)

    def test_speaking_twice_changes_nothing_more(self):
        """"Can you repeat that?" compares what was heard with what we sent, and converts both."""
        for pairs in PAIRS.values():
            for text, _ in pairs:
                once = spoken(text, TODAY)
                with self.subTest(written=text):
                    self.assertEqual(spoken(once, TODAY), once)

    def test_large_number_ranges_are_not_phone_numbers(self):
        self.assertEqual(spoken("10000-20000 units", TODAY), "10000 to 20000 units")

    def test_the_year_is_said_only_when_it_is_far_away(self):
        self.assertEqual(spoken("2026-12-28", date(2026, 12, 12)), "28 December")
        self.assertEqual(spoken("2026-12-28", date(2025, 1, 1)), "28 December 2026")

    def test_nothing_in_the_knowledge_base_stays_unspeakable(self):
        leftovers = re.compile(r"\d\d:\d\d|\d(?:kg|ml|ft|L)\b|\bCET\b|\bEUR \d|[A-Z]-[A-Z0-9]*\d|\d[–-]\d|\*\*")
        for path in glob.glob(os.path.join(KB, "*.md")):
            with open(path, encoding="utf-8") as fh:
                for line in fh:
                    with self.subTest(line=line.strip()):
                        self.assertIsNone(leftovers.search(spoken(line, TODAY)))

    def test_long_input_is_fast(self):
        started = time.perf_counter()
        for text in ("1-" * 2000, "A-" * 2000, "1 " * 2000, "a." * 2000, "1," * 2000, "9" * 4000, "*" * 4000, "\n- " * 1500):
            spoken(text, TODAY)
        self.assertLess(time.perf_counter() - started, 0.5)


REPLY = ("The current estimate for **SHP-48213** is 2026-12-28, e.g. 3–4 weeks by sea. It costs EUR 1,250.50 [1]. "
         "We're open 08:00 to 18:00 CET.\n- Call +31 10 123 4567! Shall I send it?")


def in_pieces(text, rng):
    at = 0
    while at < len(text):
        size = rng.randint(1, 6)
        yield text[at:at + size]
        at += size


class SentencesTest(unittest.TestCase):
    def test_any_way_of_cutting_the_stream_sounds_the_same(self):
        rng = random.Random(7)
        whole = "".join(spoken(s, TODAY) for s in Sentences().feed(REPLY) + ["Shall I send it?"])
        for _ in range(300):
            sentences, said = Sentences(), []
            for piece in in_pieces(REPLY, rng):
                said += sentences.feed(piece)
            said.append(sentences.flush())
            self.assertEqual("".join(spoken(s, TODAY) for s in said), whole)

    def test_a_sentence_is_given_out_as_soon_as_the_next_one_starts(self):
        sentences = Sentences()
        self.assertEqual(sentences.feed("It costs 1."), [])  # could become 1.5
        self.assertEqual(sentences.feed("5 euros."), [])
        self.assertEqual(sentences.feed(" And"), ["It costs 1.5 euros. "])
        self.assertEqual(sentences.flush(), "And")
        self.assertEqual(sentences.flush(), "")

    def test_a_very_long_sentence_is_not_held_back(self):
        text = "word, " * 100
        sentences = Sentences()
        out = [s for word in text.split(" ") for s in sentences.feed(word + " ")]
        self.assertTrue(out)
        self.assertLessEqual(max(map(len, out)), MAX_WAIT)
        self.assertTrue(all(s.endswith(" ") for s in out))  # never in the middle of a word
        self.assertEqual("".join(out) + sentences.flush(), text + " ")

    def test_a_held_sentence_can_be_dropped_unless_its_start_is_out(self):
        sentences = Sentences()
        sentences.feed("Yes. It takes")
        self.assertTrue(sentences.drop())
        self.assertEqual(sentences.flush(), "")
        sentences.feed("word " * 70)
        self.assertFalse(sentences.drop())
        sentences.feed("end. And then")  # the long one is finished: this is a new sentence
        self.assertTrue(sentences.drop())


class TurnSizeTest(unittest.TestCase):
    def test_counts(self):
        for text, expected in (
            ("", (0, 0, 0)),
            ("Yes.", (1, 1, 0)),
            ("It takes 3 to 4 weeks, e.g. to Lagos. Shall I send a quote?", (2, 14, 1)),
            ("Where to? And how many?", (2, 5, 2)),
            ("It costs 1.5 euros", (1, 4, 0)),
            ("Is that SHP-48213? We open at 08:00.", (2, 7, 1)),
        ):
            with self.subTest(text=text):
                self.assertEqual(turn_size(text), expected)

    def test_the_finished_part(self):
        for text, expected in (
            ("It takes 3 weeks. We also ship to", "It takes 3 weeks."),
            ("One. Two? Three and", "One. Two?"),
            ("It takes 3 weeks. We ship.", "It takes 3 weeks. We ship."),  # stopped at a full stop: nothing is missing
            ("It takes about three", "It takes about three"),  # all we have: half an answer beats silence
            ("", ""),
        ):
            with self.subTest(text=text):
                self.assertEqual(finished_part(text), expected)


class WrittenTest(unittest.TestCase):
    """Retell's transcript holds what was said. The model and the tools need the written form."""

    def setUp(self):
        self.changes = {}
        self.said = spoken("SHP-48213 is due 2026-12-28, and SHP-51907 took 5 kg or 25 kg.", TODAY, self.changes)

    def test_there_and_back(self):
        self.assertNotIn("SHP-", self.said)
        self.assertEqual(written(self.said, self.changes), "SHP-48213 is due 2026-12-28, and SHP-51907 took 5 kg or 25 kg.")

    def test_every_pair_comes_back(self):
        for kind in PAIRS.keys() - {"symbols"}:  # markdown is gone for good, and should be
            for text, expected in PAIRS[kind]:
                changes = {}
                back = written(spoken(text, TODAY, changes), changes)
                with self.subTest(written=text):
                    self.assertEqual(spoken(back, TODAY), expected)  # says the same thing again

    def test_an_interrupted_sentence_keeps_the_reference(self):
        self.assertEqual(written("S H P, 4 8 2 1 3 is due 28", self.changes), "SHP-48213 is due 28")

    def test_a_reference_cut_in_the_middle_stays_as_heard(self):
        self.assertEqual(written("S H P, 4 8 2", self.changes), "S H P, 4 8 2")

    def test_retell_may_write_it_a_little_differently(self):
        self.assertEqual(written("s h p 4 8 2 1 3 is due 28 december.", self.changes), "SHP-48213 is due 2026-12-28.")

    def test_only_whole_matches(self):
        self.assertEqual(written("125 kilos, 1,5 kilos, 28 Decembers", self.changes), "125 kilos, 1,5 kilos, 28 Decembers")

    def test_the_longest_match_wins(self):
        """"1,250 euros" is also the start of "1,250 euros 50"."""
        changes = {}
        said = spoken("€1,250 or €1,250.50", TODAY, changes)
        self.assertEqual(written(said, changes), "€1,250 or €1,250.50")

    def test_nothing_to_restore(self):
        self.assertEqual(written("Hello.", {}), "Hello.")
        self.assertEqual(written("", self.changes), "")


if __name__ == "__main__":
    unittest.main()
