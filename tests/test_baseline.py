"""The scoreboard starts when revpoll starts: reviews from before that were never logged by it."""

import io
import json
import os
import pathlib
import sqlite3
import tempfile
import unittest
from unittest import mock

from revpoll.cli import main
from revpoll.ledger import EARLIER, KEPT, NEW, Ledger
from revpoll.ops import SCORED_SINCE, SCORING_STARTED, baseline, scored_reviews, set_baseline, sync, unread_notes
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

    def older(self, cutoff=None, judged=()):
        """A ledger as a version from before the start was recorded left it, then closed."""
        led = self.ledger(now="2020-01-01T00:00:00Z")
        for review in ALL:
            led.upsert_review(review)
        if judged:
            led.add_verdicts([V(review, 1, "invalid", None, "r") for review in judged], {})
        if cutoff:
            led.set_meta(SCORED_SINCE, cutoff)
        led._write("DELETE FROM meta WHERE key = ?", [(SCORING_STARTED,)])
        led.close()

    def test_an_earlier_ledger_with_nothing_judged_keeps_the_cutoff_it_had(self):
        # The cutoff is all an earlier install had for a start, and it may have been set by hand.
        self.older(cutoff="2026-11-24T19:58:00Z")
        reopened = self.ledger(now=AFTER)
        self.assertEqual(reopened.get_meta(SCORING_STARTED), "2026-11-24T19:58:00Z")
        self.assertEqual(baseline(reopened), "2026-11-24T19:58:00Z")
        scored = {r.uuid for r in scored_reviews(reopened)}
        self.assertNotIn(R202.uuid, scored)  # completed 19:56
        self.assertIn(R205.uuid, scored)  # completed 20:00: still pending after the update, not dropped

    def test_an_earlier_ledger_with_judged_reviews_starts_at_the_first_of_them_despite_an_older_cutoff(self):
        # An automatic cutoff can be long before revpoll was installed; the first judged review is not.
        self.older(cutoff="2026-11-01T00:00:00Z", judged=[R205])
        self.assertEqual(self.ledger(now=AFTER).get_meta(SCORING_STARTED), R205.completed_at)

    def test_an_earlier_ledger_with_nothing_judged_and_no_cutoff_starts_now(self):
        # It holds synced reviews, but none was logged through revpoll and it names no start:
        # there is nothing of the earlier install's to keep.
        self.older()
        self.assertEqual(self.ledger(now=AFTER).get_meta(SCORING_STARTED), AFTER)

    def test_the_ledger_says_whether_the_start_is_new_or_was_already_there(self):
        self.assertEqual(self.ledger().start_origin, NEW)
        self.assertEqual(self.ledger().start_origin, KEPT)  # opened again, as after an update

    def test_a_start_taken_from_an_earlier_install_is_not_called_new(self):
        self.older(cutoff="2026-11-24T19:58:00Z")
        self.assertEqual(self.ledger(now=AFTER).start_origin, EARLIER)
        self.assertEqual(self.ledger(now=AFTER).start_origin, KEPT)

    def test_an_earlier_ledger_with_nothing_judged_and_no_cutoff_is_new(self):
        self.older()
        self.assertEqual(self.ledger(now=AFTER).start_origin, NEW)

    def test_a_start_recorded_on_a_retry_is_still_reported_as_this_sessions(self):
        class FailsFirstCommit(sqlite3.Connection):
            failed = False

            def commit(self):
                if not FailsFirstCommit.failed:
                    FailsFirstCommit.failed = True
                    raise sqlite3.OperationalError("database is locked")
                super().commit()

        class FlakyLedger(Ledger):
            def _connect(self):
                return sqlite3.connect(self.path, timeout=1, check_same_thread=False, factory=FailsFirstCommit)

        led = FlakyLedger(self.path, now=lambda: AFTER)
        self.addCleanup(led.close)
        self.assertTrue(FailsFirstCommit.failed)
        self.assertEqual(led.start_origin, NEW)
        self.assertEqual(led.get_meta(SCORING_STARTED), AFTER)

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
        self.assertEqual(set_baseline(led, "now", now=lambda: "2030-01-02T03:04:05Z"), "2030-01-02T03:04:05Z")
        self.assertEqual(led.get_meta(SCORING_STARTED), "2030-01-02T03:04:05Z")
        self.assertEqual(self.run_cli(led, ["baseline", " NOW "])[0], 0)
        self.assertRegex(led.get_meta(SCORING_STARTED), r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        before = led.get_meta(SCORING_STARTED)
        code, _, err = self.run_cli(led, ["baseline", "last tuesday"])
        self.assertEqual(code, 1)
        self.assertIn("YYYY-MM-DD", err)
        self.assertEqual(led.get_meta(SCORING_STARTED), before)

    def test_says_so_when_an_older_cutoff_keeps_scoring_from_starting_where_it_was_set(self):
        led = self.ledger()
        led.set_meta(SCORED_SINCE, "2026-11-25T09:00:00Z")  # the newest pre-v0.75 review
        out = self.run_cli(led, ["baseline", "2026-11-23"])[1]
        self.assertEqual(led.get_meta(SCORING_STARTED), "2026-11-23T00:00:00Z")
        self.assertIn("Scoring reviews completed since 2026-11-25T09:00:00Z", out)
        self.assertIn("The baseline is set to 2026-11-23T00:00:00Z", out)
        self.assertIn("pre-v0.75", out)
        self.assertIn("is later and is the one in force", out)
        self.assertNotIn("nothing", out)  # a review with recorded verdicts counts whenever it completed
        self.assertIn("The baseline is set to", self.run_cli(led, ["baseline"])[1])  # also when only shown

    def test_says_nothing_about_a_cutoff_that_is_not_in_the_way(self):
        led = self.ledger()
        led.set_meta(SCORED_SINCE, "2026-11-20T00:00:00Z")
        out = self.run_cli(led, ["baseline", "2026-11-23"])[1]
        self.assertIn("Scoring reviews completed since 2026-11-23T00:00:00Z", out)
        self.assertNotIn("pre-v0.75", out)

    def test_counts_read_naturally(self):
        led = self.ledger(now="2026-11-24T19:58:00Z")
        led.upsert_review(R205)
        self.assertIn("1 review in the ledger is scored", self.run_cli(led, ["baseline"])[1])
        led.upsert_review(R214)
        self.assertIn("2 reviews in the ledger are scored", self.run_cli(led, ["baseline"])[1])

    def test_nothing_pending_says_since_when(self):
        led = self.ledger()
        for review in ALL:  # closed, unjudged, and all from before the baseline
            led.upsert_review(review)
        out = self.run_cli(led, ["pending"])[1]
        self.assertIn(f"Nothing pending among reviews completed since {AFTER}", out)
        self.assertNotIn("every closed review", out)

    def test_nothing_pending_names_the_project_it_was_limited_to(self):
        led = self.ledger(now="2020-01-01T00:00:00Z")
        for review in ALL:
            led.upsert_review(review)  # all unjudged, all in project panel-sample
        out = self.run_cli(led, ["pending", "--repo", "elsewhere"])[1]
        self.assertIn("Nothing pending among reviews of elsewhere completed since", out)

    def test_pending_for_one_project_leaves_out_unreadable_reviews_of_others(self):
        led = self.ledger(now="2020-01-01T00:00:00Z")
        row = clone(rows("export_panel_sample.json")[0])  # project panel-sample
        del row["document"]["findings"][0]["severity"]
        led.save_unread(row["review_id"], json.dumps(row), "review: missing field 'severity'")
        self.assertNotIn("could not be read", self.run_cli(led, ["pending", "--repo", "elsewhere"])[1])
        self.assertIn("could not be read", self.run_cli(led, ["pending", "--repo", "panel-sample"])[1])
        self.assertIn("could not be read", self.run_cli(led, ["pending"])[1])

    def test_an_unreadable_review_that_is_scored_is_still_reported(self):
        led = self.ledger()
        led.upsert_review(R205)  # older than the baseline, but backfilled: it has a verdict
        led.add_verdicts([V(R205, 1, "invalid", None, "r")], {})
        row = clone(next(r for r in rows("export_panel_sample.json") if r["review_id"] == R205.uuid))
        del row["document"]["findings"][0]["severity"]
        led.save_unread(R205.uuid, json.dumps(row), "review: missing field 'severity'")
        self.assertEqual(len(unread_notes(led)), 1)

    def test_unreadable_reviews_outside_a_window_are_left_out(self):
        led = self.ledger(now="2020-01-01T00:00:00Z")
        row = clone(rows("export_panel_sample.json")[0])
        del row["document"]["findings"][0]["severity"]
        led.save_unread(row["review_id"], json.dumps(row), "review: missing field 'severity'")
        when = row["completed_at"][:10]
        self.assertEqual(len(unread_notes(led, since=when)), 1)
        self.assertEqual(len(unread_notes(led, since="2999-01-01")), 0)
        self.assertEqual(len(unread_notes(led, until="2000-01-01")), 0)
        undated = clone(row)
        undated["review_id"] = "00000000-0000-0000-0000-00000000dead"
        del undated["completed_at"]
        led.save_unread(undated["review_id"], json.dumps(undated), "review: missing field 'completed_at'")
        self.assertEqual(len(unread_notes(led, since="2999-01-01")), 1)  # no readable date: still counted
        odd = clone(row)
        odd["review_id"] = "00000000-0000-0000-0000-00000000beef"
        odd["completed_at"] = "unknown"
        led.save_unread(odd["review_id"], json.dumps(odd), "review: bad completed_at")
        # the dated row (inside the window), the undated row and the "unknown" row all count
        self.assertEqual(len(unread_notes(led, until="2026-12-31", since="2026-01-01")), 3)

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

    def install(self):
        settings = pathlib.Path(self._tmp.name) / "claude" / "settings.json"
        with mock.patch.dict(os.environ, {"REVPOLL_DB": str(self.path)}):
            out, err = io.StringIO(), io.StringIO()
            code = main(["install-hook", "--settings", str(settings)], stdin=io.StringIO(""), stdout=out,
                        stderr=err, settings=Settings())
        self.assertEqual(code, 0)
        return out.getvalue()

    def test_a_first_install_says_that_scoring_starts_now(self):
        out = self.install()
        self.assertIn("Scoring starts from", out)
        self.assertNotIn("already", out)

    def test_installing_again_keeps_the_start_and_says_so(self):
        self.ledger(now="2026-11-01T00:00:00Z").close()  # the first install, some time ago
        out = self.install()  # an update or a reinstall, now
        self.assertIn("already set up", out)
        self.assertIn("still starts from 2026-11-01T00:00:00Z", out)
        self.assertNotIn("Scoring starts from", out)
        self.assertIn("revpoll baseline now", out)  # how to start afresh, if that is what was wanted
        self.assertEqual(self.ledger().get_meta(SCORING_STARTED), "2026-11-01T00:00:00Z")

    def test_installing_twice_in_a_row_keeps_the_first_start(self):
        self.install()
        first = self.ledger().get_meta(SCORING_STARTED)
        self.assertIn(f"still starts from {first}", self.install())
        self.assertEqual(self.ledger().get_meta(SCORING_STARTED), first)

    def test_installing_over_an_earlier_versions_ledger_keeps_its_start(self):
        led = self.ledger(now="2020-01-01T00:00:00Z")
        led.set_meta(SCORED_SINCE, "2026-11-24T19:58:00Z")
        led._write("DELETE FROM meta WHERE key = ?", [(SCORING_STARTED,)])
        led.close()
        out = self.install()
        self.assertIn("already set up", out)
        self.assertIn("scoring starts from 2026-11-24T19:58:00Z", out)
        self.assertNotIn("still", out)  # that version recorded no start: this one was worked out
        self.assertIn("earlier version", out)
        self.assertIn("revpoll baseline", out)
        self.assertIn("still starts from 2026-11-24T19:58:00Z", self.install())  # from then on it is kept

    def test_an_inferred_start_is_described_without_naming_the_wrong_source(self):
        led = self.ledger(now="2020-01-01T00:00:00Z")
        led.upsert_review(R205)
        led.add_verdicts([V(R205, 1, "invalid", None, "r")], {})
        led.set_meta(SCORED_SINCE, "2026-11-25T09:00:00Z")  # later than the judged review
        led._write("DELETE FROM meta WHERE key = ?", [(SCORING_STARTED,)])
        led.close()
        out = self.install()
        self.assertIn("scoring starts from 2026-11-25T09:00:00Z", out)
        self.assertIn("the later of", out)
        self.assertNotIn("if nothing was judged", out)
        self.assertNotIn("moves it", out)  # a baseline set earlier than the cutoff would not
        self.assertIn("`revpoll baseline` explains", out)

    def test_a_ledger_path_under_an_unknown_user_is_an_ordinary_error(self):
        settings = pathlib.Path(self._tmp.name) / "claude" / "settings.json"
        with mock.patch.dict(os.environ, {"REVPOLL_DB": "~no-such-user-zz/ledger.db"}):
            out, err = io.StringIO(), io.StringIO()
            code = main(["install-hook", "--settings", str(settings)], stdin=io.StringIO(""), stdout=out,
                        stderr=err, settings=Settings())
            self.assertEqual(code, 0)
            self.assertIn("could not create the ledger", err.getvalue())
            out, err = io.StringIO(), io.StringIO()
            code = main(["baseline"], stdin=io.StringIO(""), stdout=out, stderr=err, settings=Settings())
            self.assertEqual(code, 3)
            self.assertIn("no-such-user-zz", err.getvalue())

    def test_install_hook_does_not_say_an_existing_ledger_will_start_over(self):
        self.path.write_bytes(b"not a database, but it is there" * 40)
        settings = pathlib.Path(self._tmp.name) / "claude" / "settings.json"
        with mock.patch.dict(os.environ, {"REVPOLL_DB": str(self.path)}):
            out, err = io.StringIO(), io.StringIO()
            code = main(["install-hook", "--settings", str(settings)], stdin=io.StringIO(""), stdout=out,
                        stderr=err, settings=Settings())
        self.assertEqual(code, 0)
        self.assertTrue(settings.exists())
        self.assertIn("could not open the ledger", err.getvalue())
        self.assertIn("start is unchanged", err.getvalue())
        self.assertNotIn("first created", err.getvalue())
        self.assertNotIn("starts from", out.getvalue())

    def test_install_hook_says_so_when_the_ledger_cannot_be_created(self):
        settings = pathlib.Path(self._tmp.name) / "claude" / "settings.json"
        blocker = pathlib.Path(self._tmp.name) / "a-directory"
        blocker.mkdir()
        with mock.patch.dict(os.environ, {"REVPOLL_DB": str(blocker)}):
            out, err = io.StringIO(), io.StringIO()
            code = main(["install-hook", "--settings", str(settings)], stdin=io.StringIO(""), stdout=out,
                        stderr=err, settings=Settings())
        self.assertEqual(code, 0)  # the hook itself is installed
        self.assertTrue(settings.exists())
        self.assertIn("could not create the ledger", err.getvalue())
        self.assertNotIn("Scoring starts", out.getvalue())
        # The ledger may exist where this session cannot see it: nothing here may prompt a reset.
        self.assertNotIn("baseline now", err.getvalue())
        self.assertIn("an existing ledger keeps its start", err.getvalue())


if __name__ == "__main__":
    unittest.main()
