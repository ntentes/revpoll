import dataclasses
import io
import json
import pathlib
import sqlite3
import tempfile
import unittest
from unittest import mock

from revpoll import ops
from revpoll.cli import main
from revpoll.ledger import Ledger
from revpoll.roborev import JobInfo, RoborevError
from revpoll.settings import Settings

from tests.helpers import ALL, MEMBER_UUID, R202, R205, R208, R214, SOLO, FailingRoborev, FakeRoborev, early, rows

JOBS = {
    205: JobInfo(205, R205.uuid, "synthesis"),
    203: JobInfo(203, MEMBER_UUID, "member"),
    999: JobInfo(999, "00000000-0000-0000-0000-000000000999", ""),  # never appears in the export
}


def entries(overrides=None):
    base = {
        1: ("fix", "critical"), 2: ("fix", "high"), 3: ("fix", "medium"), 4: ("invalid", None),
        5: ("decline", "low"), 6: ("fix", "medium"), 7: ("decline", "low"),
    }
    base.update(overrides or {})
    out = []
    for n, (verdict, impact) in base.items():
        entry = {"finding": n, "verdict": verdict, "reason": f"reason {n}"}
        if impact:
            entry["impact"] = impact
        out.append(entry)
    return json.dumps(out)


ALL_SEVEN = entries()
ALL_SEVEN_WITH_ASK_ON_3 = entries({3: ("ask", None)})


class CliCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.led = Ledger(pathlib.Path(self._tmp.name) / "ledger.db", now=early)
        self.addCleanup(self.led.close)
        for review in ALL:
            self.led.upsert_review(review)

    def run_cli(self, argv, stdin="", roborev=None):
        out, err = io.StringIO(), io.StringIO()
        # Explicit settings: results must not depend on the developer's own ~/.revpoll/settings.json.
        code = main(argv, stdin=io.StringIO(stdin), stdout=out, stderr=err, ledger=self.led,
                    roborev=roborev or FakeRoborev(jobs=JOBS), settings=Settings())
        return code, out.getvalue(), err.getvalue()


class RecordCliTests(CliCase):
    def test_findings_lists_numbered(self):
        code, out, _ = self.run_cli(["findings", "205"])
        self.assertEqual(code, 0)
        self.assertRegex(out.splitlines()[0], r"^\s*1\s+high\s+orders\.py:19-24\s+\S")
        self.assertEqual(len(out.splitlines()), 7)

    def test_partial_record_reports_what_is_missing(self):
        code, out, _ = self.run_cli(
            ["record", "205"], stdin='[{"finding":1,"verdict":"fix","impact":"critical","reason":"r"}]'
        )
        self.assertEqual(code, 1)
        self.assertIn("still missing: 2, 3, 4, 5, 6, 7", out)

    def test_ask_is_stored_but_not_final(self):
        self.run_cli(["record", "205"], stdin=ALL_SEVEN_WITH_ASK_ON_3)
        self.assertEqual(self.led.latest_verdicts(R205.uuid)[(R205.uuid, 3)].verdict, "ask")
        code, out, _ = self.run_cli(["check", "205"])
        self.assertEqual(code, 1)
        self.assertIn("3", out)

    def test_complete_record_then_check_passes(self):
        code, out, _ = self.run_cli(["record", "205"], stdin=ALL_SEVEN)
        self.assertEqual(code, 0)
        self.assertEqual(self.run_cli(["check", "205"])[0], 0)
        stored = self.led.latest_verdicts(R205.uuid)[(R205.uuid, 7)]
        self.assertEqual((stored.verdict, stored.impact, stored.job_id), ("decline", "low", 205))

    def test_invalid_input_writes_nothing(self):
        code, _, err = self.run_cli(["record", "205"], stdin='[{"finding":1,"verdict":"fix","reason":"r"}]')
        self.assertEqual(code, 1)
        self.assertIn("impact is required", err)
        self.assertEqual(self.led.latest_verdicts(R205.uuid), {})

    def test_changed_finding_counts_as_missing(self):
        self.run_cli(["record", "205"], stdin=ALL_SEVEN)
        row = json.loads((pathlib.Path(__file__).parent / "fixtures" / "export_panel_sample.json").read_text())
        changed = next(r for r in row["reviews"] if r["review_id"] == R205.uuid)
        changed["document"]["findings"][1]["problem"] += " (reworded)"
        from revpoll.model import review_from_export
        self.led.upsert_review(review_from_export(changed))
        code, out, _ = self.run_cli(["check", "205"])
        self.assertEqual(code, 1)
        self.assertIn("2", out)
        self.assertIn("changed since it was recorded", out)

    def test_unreadable_review_is_reported_not_recorded(self):
        # roborev now returns this review without a field revpoll needs; the ledger still holds the old copy
        row = next(r for r in rows("export_panel_sample.json") if r["review_id"] == R205.uuid)
        del row["document"]["findings"][0]["severity"]
        self.led.save_unread(R205.uuid, json.dumps(row), "review: missing field 'severity'")
        code, _, err = self.run_cli(["record", "205"], stdin=ALL_SEVEN)
        self.assertEqual(code, 1)
        self.assertIn("could not be read", err)
        self.assertIn("severity", err)
        self.assertEqual(self.led.latest_verdicts(R205.uuid), {})
        code, out, _ = self.run_cli(["check", "205"])
        self.assertEqual(code, 0)
        self.assertIn("could not be read", out)

    def test_findings_refreshes_before_numbering(self):
        fake = FakeRoborev(jobs=JOBS)
        self.run_cli(["findings", "205"], roborev=fake)
        self.assertTrue(fake.calls)  # numbers shown must be the ones `record` will see

    def test_findings_needs_a_successful_refresh(self):
        class ExportDown(FakeRoborev):
            def export(self, cursor=None, updated_since=None):
                raise RoborevError("daemon not running")

        code, out, err = self.run_cli(["findings", "205"], roborev=ExportDown(jobs=JOBS))
        self.assertEqual((code, out), (3, ""))  # cached numbering is not shown: record could see another
        self.assertIn("daemon not running", err)

    def test_member_job_is_skipped(self):  # Review Focus 2
        code, out, _ = self.run_cli(["check", "203"])
        self.assertEqual(code, 0)
        self.assertIn("panel member", out)

    def test_review_unknown_to_export_is_skipped(self):
        code, out, _ = self.run_cli(["check", "999"])
        self.assertEqual(code, 0)
        self.assertIn("no structured findings", out)

    def test_roborev_failure_exit_code(self):
        code, _, err = self.run_cli(["check", "205"], roborev=FailingRoborev())
        self.assertEqual(code, 3)
        self.assertIn("daemon not running", err)

    def test_record_help_prints_the_impact_scale(self):
        code, out, _ = self.run_cli(["record", "--help"])
        self.assertEqual(code, 0)
        for word in ("critical", "high", "medium", "low", "what would have happened"):
            self.assertIn(word, out)


class ReviewIdTests(CliCase):
    """`--review <id>` stands in for a job number: roborev's export knows reviews by id only."""

    def test_check_and_record_by_review_id_prefix(self):
        prefix = R205.uuid[:8]
        code, out, _ = self.run_cli(["check", "--review", prefix])
        self.assertEqual(code, 1)
        self.assertIn("still missing: 1, 2, 3, 4, 5, 6, 7", out)
        self.assertEqual(self.run_cli(["record", "--review", prefix], stdin=ALL_SEVEN)[0], 0)
        self.assertEqual(self.run_cli(["check", "--review", R205.uuid])[0], 0)
        self.assertIsNone(self.led.latest_verdicts(R205.uuid)[(R205.uuid, 1)].job_id)
        self.assertEqual(len(self.run_cli(["findings", "--review", prefix])[1].splitlines()), 7)

    def test_unknown_short_or_ambiguous_ids_are_refused(self):
        for bad, needle in (("ffffffff", "no review"), ("27", "at least 6"), ("", "at least 6")):
            code, _, err = self.run_cli(["record", "--review", bad], stdin=ALL_SEVEN)
            self.assertEqual(code, 1, bad)
            self.assertIn(needle, err)
        twin = dataclasses.replace(R202, uuid=R205.uuid[:8] + "-0000-0000-0000-000000000000")
        self.led.upsert_review(twin)
        code, _, err = self.run_cli(["record", "--review", R205.uuid[:8]], stdin=ALL_SEVEN)
        self.assertEqual(code, 1)
        self.assertIn("more than one", err)
        self.assertEqual(self.led.latest_verdicts(), {})

    def test_job_and_review_are_alternatives(self):
        self.assertEqual(self.run_cli(["check"])[0], 2)
        self.assertEqual(self.run_cli(["check", "205", "--review", R205.uuid[:8]])[0], 2)


class ReviewTypeTests(CliCase):
    def test_looking_a_review_up_by_job_teaches_the_ledger_its_type(self):
        self.led.upsert_review(SOLO)
        jobs = {**JOBS, 215: JobInfo(215, SOLO.uuid, "", "design")}
        self.run_cli(["check", "215"], roborev=FakeRoborev(jobs=jobs))
        out = self.run_cli(["report", "--json"])[1]
        lineups = [tuple(t["lineup"]) for t in json.loads(out)["tables"]]
        self.assertIn(("gpt-5.6-sol [design]",), lineups)
        listing = self.run_cli(["pending", "--all"])[1]  # this sample review is still open
        self.assertIn("job 215", listing)  # the job number is remembered, as a hint
        self.assertIn("(gpt-5.6-sol [design])", listing)
        self.assertRegex(self.run_cli(["models"])[1], r"copilot\s+gpt-5\.6-sol\s+gpt-5\.6-sol\s+1\s+design")

    def test_check_still_answers_when_the_job_facts_cannot_be_saved(self):
        class FactsReadOnly(Ledger):
            def note_job(self, review_uuid, job_id, review_type):
                raise sqlite3.OperationalError("attempt to write a readonly database")

        led = FactsReadOnly(self.led.path)
        self.addCleanup(led.close)
        result = ops.check(205, led, FakeRoborev(jobs=JOBS))
        self.assertEqual((result.status, result.missing), ("missing", (1, 2, 3, 4, 5, 6, 7)))

    def test_a_repeated_lookup_writes_nothing(self):
        ops.check(205, self.led, FakeRoborev(jobs=JOBS))
        with mock.patch.object(self.led, "_write", wraps=self.led._write) as written:
            ops.check(205, self.led, FakeRoborev(jobs=JOBS))
        self.assertEqual(written.call_count, 0)


class PendingTests(CliCase):
    def test_lists_closed_reviews_with_unjudged_findings_newest_first(self):
        code, out, _ = self.run_cli(["pending"])
        self.assertEqual(code, 0)
        for review, count in ((R202, 6), (R205, 7), (R214, 1)):
            self.assertRegex(out, rf"{review.uuid[:8]}.*\b{count} of {count}\b")
        self.assertNotIn(R208.uuid[:8], out)  # no findings, nothing to judge
        self.assertLess(out.index(R214.uuid[:8]), out.index(R202.uuid[:8]))  # newest first
        self.assertIn(f"revpoll record --review {R214.uuid} ", out)  # the whole id: a prefix can clash
        self.assertIn(f"revpoll findings --review {R214.uuid}\n", out)

    def test_judged_reviews_drop_off_and_partial_ones_show_what_is_left(self):
        self.run_cli(["record", "205"], stdin=ALL_SEVEN)
        self.run_cli(["record", "--review", R202.uuid[:8]],
                     stdin='[{"finding": 1, "verdict": "invalid", "reason": "r"}]')
        out = self.run_cli(["pending"])[1]
        self.assertNotIn(R205.uuid[:8], out)
        self.assertRegex(out, rf"{R202.uuid[:8]}.*\b5 of 6\b")

    def test_open_reviews_are_listed_only_with_all(self):
        self.led.upsert_review(dataclasses.replace(R214, closed=False))
        self.assertNotIn(R214.uuid[:8], self.run_cli(["pending"])[1])
        out = self.run_cli(["pending", "--all"])[1]
        self.assertRegex(out, rf"{R214.uuid[:8]}.*open")

    def test_repo_filter_and_nothing_pending(self):
        self.assertIn("Nothing pending", self.run_cli(["pending", "--repo", "elsewhere"])[1])

    def test_unreadable_reviews_are_reported_not_passed_over(self):
        row = next(r for r in rows("export_panel_sample.json") if r["review_id"] == R202.uuid)
        del row["document"]["findings"][0]["severity"]
        self.led.save_unread(R202.uuid, json.dumps(row), "review: missing field 'severity'")
        for review in (R205, R214):
            self.run_cli(["record", "--review", review.uuid],
                         stdin=json.dumps([{"finding": f.number, "verdict": "invalid", "reason": "r"}
                                           for f in review.findings]))
        self.led.upsert_review(dataclasses.replace(R202, findings=()))  # nothing readable is pending
        out = self.run_cli(["pending"])[1]
        self.assertIn("could not be read", out)
        self.assertIn("severity", out)
        self.assertNotIn("every closed review", out)

    def test_verdicts_are_loaded_once_however_many_reviews(self):
        with mock.patch.object(self.led, "latest_verdicts", wraps=self.led.latest_verdicts) as loaded:
            self.run_cli(["pending"])
        self.assertEqual(loaded.call_count, 1)

    def test_known_job_number_is_a_hint_and_commands_use_the_review_id(self):
        # A job number belongs to one roborev daemon; the review id is the same everywhere.
        self.run_cli(["record", "205"], stdin='[{"finding": 1, "verdict": "invalid", "reason": "r"}]')
        out = self.run_cli(["pending"])[1]
        self.assertRegex(out, rf"{R205.uuid[:8]}.*job 205")
        self.assertIn(f"revpoll record --review {R205.uuid} ", out)
        self.assertNotIn("revpoll record 205", out)


class RecordWhyTests(CliCase):
    def test_why_is_stored(self):
        text = json.loads(ALL_SEVEN)
        text[3]["why"] = "intentional"
        code, out, err = self.run_cli(["record", "205"], stdin=json.dumps(text))
        self.assertEqual(code, 0, err)
        self.assertEqual(self.led.latest_verdicts(R205.uuid)[(R205.uuid, 4)].why, "intentional")
        self.assertIsNone(self.led.latest_verdicts(R205.uuid)[(R205.uuid, 1)].why)

    def test_record_help_mentions_why(self):
        code, out, err = self.run_cli(["record", "--help"])
        self.assertIn('"why"', out + err)


if __name__ == "__main__":
    unittest.main()
