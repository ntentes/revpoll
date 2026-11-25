"""The scoreboard starts when revpoll starts: reviews from before that were never logged by it."""

import io
import json
import os
import pathlib
import tempfile
import unittest
from unittest import mock

from revpoll.cli import main
from revpoll.ledger import Ledger
from revpoll.ops import SCORING_STARTED, scored_reviews, sync
from revpoll.roborev import ExportPage, JobInfo
from revpoll.settings import Settings

from tests.helpers import ALL, R202, R205, R214, FakeRoborev, V, clone, rows

AFTER = "2026-12-01T00:00:00Z"  # later than every fixture review, which completed on 2026-11-24
JOBS = {205: JobInfo(205, R205.uuid, "synthesis")}


class BaselineCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.path = pathlib.Path(self._tmp.name) / "ledger.db"

    def ledger(self, now=AFTER):
        led = Ledger(self.path, now=lambda: now)
        self.addCleanup(led.close)
        return led

    def run_cli(self, led, argv, stdin=""):
        out, err = io.StringIO(), io.StringIO()
        code = main(argv, stdin=io.StringIO(stdin), stdout=out, stderr=err, ledger=led,
                    roborev=FakeRoborev(jobs=JOBS), settings=Settings())
        return code, out.getvalue(), err.getvalue()


class StartTests(BaselineCase):
    def test_a_new_ledger_starts_scoring_when_it_is_created(self):
        led = self.ledger()
        self.assertEqual(led.get_meta(SCORING_STARTED), AFTER)
        for review in ALL:  # history: all completed before revpoll existed here
            led.upsert_review(review)
        self.assertEqual(scored_reviews(led), [])
        self.assertIn("No scored reviews", self.run_cli(led, ["report"])[1])
        self.assertIn("Nothing pending", self.run_cli(led, ["pending"])[1])
        self.assertEqual(self.run_cli(led, ["models"])[1].strip(), "No scored reviews yet.")

    def test_reviews_completed_after_the_start_are_scored(self):
        led = self.ledger(now="2026-11-24T19:58:00Z")  # between the fixture reviews
        for review in ALL:
            led.upsert_review(review)
        scored = {r.uuid for r in scored_reviews(led)}
        self.assertNotIn(R202.uuid, scored)  # completed 19:56
        self.assertIn(R205.uuid, scored)  # completed 20:00
        self.assertIn(R214.uuid, scored)

    def test_an_older_review_counts_once_verdicts_are_recorded_for_it(self):
        led = self.ledger()
        for review in ALL:
            led.upsert_review(review)
        self.run_cli(led, ["record", "205"], stdin='[{"finding": 1, "verdict": "invalid", "reason": "r"}]')
        self.assertEqual([r.uuid for r in scored_reviews(led)], [R205.uuid])
        self.assertRegex(self.run_cli(led, ["pending"])[1], rf"{R205.uuid[:8]}.*6 of 7")

    def test_the_start_is_kept_when_the_ledger_is_reopened(self):
        self.ledger(now="2026-11-01T00:00:00Z").close()
        self.assertEqual(self.ledger(now=AFTER).get_meta(SCORING_STARTED), "2026-11-01T00:00:00Z")

    def test_a_ledger_from_before_this_rule_starts_at_its_first_judged_review(self):
        led = self.ledger(now="2020-01-01T00:00:00Z")
        for review in ALL:
            led.upsert_review(review)
        led.add_verdicts([V(R205, 1, "invalid", None, "r")], {})
        led._write("DELETE FROM meta WHERE key = ?", [(SCORING_STARTED,)])  # as older versions left it
        led.close()
        reopened = self.ledger(now=AFTER)
        self.assertEqual(reopened.get_meta(SCORING_STARTED), R205.completed_at)
        scored = {r.uuid for r in scored_reviews(reopened)}
        self.assertNotIn(R202.uuid, scored)  # completed before the first judged review
        self.assertIn(R214.uuid, scored)  # completed after it

    def test_unreadable_reviews_from_before_the_start_are_not_reported(self):
        led = self.ledger(now="2026-11-24T19:58:00Z")
        old, new = clone(rows("export_panel_sample.json")[0]), clone(rows("export_panel_sample.json")[1])
        for row in (old, new):
            del row["document"]["findings"][0]["severity"]
        result = sync(led, FakeRoborev(pages=[ExportPage([old, new], "c")]))
        self.assertEqual(len(result.skipped), 1)
        self.assertIn(new["review_id"], result.skipped[0])


class BaselineCommandTests(BaselineCase):
    def test_shows_the_current_start(self):
        code, out, _ = self.run_cli(self.ledger(), ["baseline"])
        self.assertEqual(code, 0)
        self.assertIn(AFTER, out)

    def test_moves_the_start_and_says_what_is_scored(self):
        led = self.ledger()
        for review in ALL:
            led.upsert_review(review)
        code, out, _ = self.run_cli(led, ["baseline", "2026-11-24T19:58:00Z"])
        self.assertEqual(code, 0)
        self.assertEqual(led.get_meta(SCORING_STARTED), "2026-11-24T19:58:00Z")
        self.assertIn("4 reviews", out)
        self.run_cli(led, ["baseline", "2026-11-25"])  # a date means the start of that day
        self.assertEqual(led.get_meta(SCORING_STARTED), "2026-11-25T00:00:00Z")
        self.assertEqual(scored_reviews(led), [])

    def test_now_and_bad_input(self):
        led = self.ledger()
        self.assertEqual(self.run_cli(led, ["baseline", "now"])[0], 0)
        self.assertNotEqual(led.get_meta(SCORING_STARTED), AFTER)
        before = led.get_meta(SCORING_STARTED)
        code, _, err = self.run_cli(led, ["baseline", "last tuesday"])
        self.assertEqual(code, 1)
        self.assertIn("YYYY-MM-DD", err)
        self.assertEqual(led.get_meta(SCORING_STARTED), before)

    def test_report_says_when_scoring_started(self):
        led = self.ledger(now="2026-11-24T19:58:00Z")
        for review in ALL:
            led.upsert_review(review)
        text = self.run_cli(led, ["report"])[1]
        self.assertIn("Scoring reviews completed since 2026-11-24T19:58:00Z", text)
        data = json.loads(self.run_cli(led, ["report", "--json"])[1])
        self.assertEqual(data["scored_from"], "2026-11-24T19:58:00Z")


class InstallStartsTheClockTests(BaselineCase):
    def test_install_hook_creates_the_ledger_so_scoring_starts_at_install(self):
        settings = pathlib.Path(self._tmp.name) / "claude" / "settings.json"
        with mock.patch.dict(os.environ, {"REVPOLL_DB": str(self.path)}):
            out, err = io.StringIO(), io.StringIO()
            code = main(["install-hook", "--settings", str(settings)], stdin=io.StringIO(""), stdout=out,
                        stderr=err, settings=Settings())
        self.assertEqual(code, 0)
        self.assertTrue(self.path.exists())
        led = Ledger(self.path)
        self.addCleanup(led.close)
        self.assertIsNotNone(led.get_meta(SCORING_STARTED))
        self.assertIn("Scoring starts", out.getvalue())


if __name__ == "__main__":
    unittest.main()
