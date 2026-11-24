import dataclasses
import io
import json
import pathlib
import tempfile
import unittest

from revpoll.cli import main
from revpoll.ledger import Ledger
from revpoll.roborev import JobInfo, RoborevError

from tests.helpers import ALL, MEMBER_UUID, R205, FailingRoborev, FakeRoborev, rows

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
        self.led = Ledger(pathlib.Path(self._tmp.name) / "ledger.db")
        self.addCleanup(self.led.close)
        for review in ALL:
            self.led.upsert_review(review)

    def run_cli(self, argv, stdin="", roborev=None):
        out, err = io.StringIO(), io.StringIO()
        code = main(argv, stdin=io.StringIO(stdin), stdout=out, stderr=err, ledger=self.led,
                    roborev=roborev or FakeRoborev(jobs=JOBS))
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


if __name__ == "__main__":
    unittest.main()
