import json
import unittest

from revpoll.record import RecordError, parse_entries


class ParseEntriesTests(unittest.TestCase):
    def test_valid_entries(self):
        es = parse_entries(
            '[{"finding":1,"verdict":"fix","impact":"high","reason":"bound it"},'
            ' {"finding":4,"verdict":"invalid","reason":"by design"}]',
            7,
        )
        self.assertEqual(
            [(e.finding, e.verdict, e.impact) for e in es], [(1, "fix", "high"), (4, "invalid", None)]
        )

    def test_loose_input_is_normalised(self):  # Review Focus 4
        e = parse_entries('[{"finding":"3","verdict":"Fix","impact":" High ","reason":"a\\nb"}]', 7)[0]
        self.assertEqual((e.finding, e.verdict, e.impact, e.reason), (3, "fix", "high", "a b"))

    def test_every_problem_is_listed(self):
        with self.assertRaises(RecordError) as cm:
            parse_entries(
                '[{"finding":9,"verdict":"fix","reason":"x"},'
                ' {"finding":2,"verdict":"invalid","impact":"low","reason":"x"},'
                ' {"finding":3,"verdict":"maybe","reason":"x"},'
                ' {"finding":4,"verdict":"decline","impact":"huge","reason":""},'
                ' {"finding":4,"verdict":"ask","reason":"x"}]',
                7,
            )
        text = "\n".join(cm.exception.problems)
        for needle in (
            "finding 9 does not exist",
            "finding 9: impact is required",
            "finding 2: impact is not allowed",
            "finding 3: verdict",
            "finding 4: impact",
            "finding 4: reason is required",
            "finding 4 appears more than once",
        ):
            self.assertIn(needle, text)

    def test_odd_finding_numbers_are_rejected_not_crashed_on(self):
        for odd in ("\u00b2", "9" * 5000, "", "1.5", True, None):
            entry = {"finding": odd, "verdict": "invalid", "reason": "x"}
            with self.assertRaises(RecordError, msg=repr(odd)[:20]):
                parse_entries(json.dumps([entry]), 7)

    def test_not_a_json_array(self):
        for bad in ("", "{}", "not json", "[]", "[1]"):
            with self.assertRaises(RecordError, msg=bad):
                parse_entries(bad, 7)

    def test_why_is_accepted_on_invalid_and_normalised(self):
        e = parse_entries('[{"finding":4,"verdict":"invalid","why":" Stale ","reason":"fixed in abc"}]', 7)[0]
        self.assertEqual((e.verdict, e.why), ("invalid", "stale"))
        e = parse_entries('[{"finding":4,"verdict":"invalid","reason":"x"}]', 7)[0]
        self.assertIsNone(e.why)

    def test_why_is_rejected_off_invalid_and_outside_its_values(self):
        with self.assertRaises(RecordError) as cm:
            parse_entries(
                '[{"finding":1,"verdict":"fix","impact":"high","why":"wrong","reason":"x"},'
                ' {"finding":2,"verdict":"invalid","why":"nonsense","reason":"x"},'
                ' {"finding":3,"verdict":"ask","why":"stale","reason":"x"}]',
                7,
            )
        text = "\n".join(cm.exception.problems)
        self.assertIn("finding 1: why is only for invalid", text)
        self.assertIn("finding 2: why must be one of wrong, stale, intentional", text)
        self.assertIn("finding 3: why is only for invalid", text)


if __name__ == "__main__":
    unittest.main()
