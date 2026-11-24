import json
import pathlib
import tempfile
import unittest

from revpoll.roborev import Roborev, RoborevError
from revpoll.roborev import _run as default_runner

FIX = pathlib.Path(__file__).parent / "fixtures"


class FakeRun:
    """Stands in for the roborev binary: records argv, replays queued results."""

    def __init__(self, results):
        self.results = list(results)
        self.calls = []

    def __call__(self, argv):
        self.calls.append(list(argv))
        return self.results.pop(0)


def page(reviews, truncated=False, next_cursor=None):
    return json.dumps({"reviews": reviews, "truncated": truncated, "next_cursor": next_cursor})


class RoborevTests(unittest.TestCase):
    def test_job_info_reads_uuid_and_role(self):
        run = FakeRun([(0, (FIX / "show_205.json").read_text(), "")])
        info = Roborev(run).job_info(205)
        self.assertEqual(run.calls[0], ["roborev", "show", "--job", "205", "--json"])
        self.assertEqual(
            (info.job_id, info.uuid, info.panel_role),
            (205, "270fc39a-93b1-4256-9ea7-63821ca3f3af", "synthesis"),
        )

    def test_job_info_reads_the_review_type(self):
        design = json.dumps({"uuid": "u-1", "job": {"review_type": "design"}})
        self.assertEqual(Roborev(FakeRun([(0, design, "")])).job_info(215).review_type, "design")
        bare = json.dumps({"uuid": "u-2", "job": {}})
        self.assertEqual(Roborev(FakeRun([(0, bare, "")])).job_info(216).review_type, "")

    def test_member_job_role(self):
        run = FakeRun([(0, (FIX / "show_203_member.json").read_text(), "")])
        self.assertEqual(Roborev(run).job_info(203).panel_role, "member")

    def test_export_follows_truncated_pages(self):
        run = FakeRun(
            [
                (0, page([{"review_id": "a"}], truncated=True, next_cursor="c1"), ""),
                (0, page([{"review_id": "b"}], next_cursor="c2"), ""),
            ]
        )
        result = Roborev(run).export(cursor="c0")
        self.assertEqual(([r["review_id"] for r in result.rows], result.next_cursor), (["a", "b"], "c2"))
        self.assertEqual(run.calls[0], ["roborev", "export", "reviews", "--limit", "200", "--cursor", "c0"])
        self.assertEqual(run.calls[1], ["roborev", "export", "reviews", "--limit", "200", "--cursor", "c1"])

    def test_rejected_cursor_falls_back_to_full_export(self):
        run = FakeRun([(3, "", "cursor belongs to a different database"), (0, page([]), "")])
        Roborev(run).export(cursor="stale")
        self.assertEqual(run.calls[1], ["roborev", "export", "reviews", "--limit", "200"])

    def test_updated_since_is_passed_through(self):
        run = FakeRun([(0, page([]), "")])
        Roborev(run).export(updated_since="2026-11-24T00:00:00Z")
        self.assertEqual(
            run.calls[0],
            ["roborev", "export", "reviews", "--limit", "200", "--updated-since", "2026-11-24T00:00:00Z"],
        )

    def test_updated_since_is_kept_while_paging(self):
        run = FakeRun(
            [
                (0, page([{"review_id": "a"}], truncated=True, next_cursor="c1"), ""),
                (0, page([{"review_id": "b"}]), ""),
            ]
        )
        result = Roborev(run).export(updated_since="2026-11-24T00:00:00Z")
        self.assertEqual([r["review_id"] for r in result.rows], ["a", "b"])
        self.assertEqual(
            run.calls[1],
            ["roborev", "export", "reviews", "--limit", "200", "--cursor", "c1",
             "--updated-since", "2026-11-24T00:00:00Z"],
        )

    def test_export_without_a_reviews_list_is_an_error(self):
        for body in ('{"truncated": false, "next_cursor": "c9"}', '{"reviews": {}, "truncated": false}'):
            with self.assertRaisesRegex(RoborevError, "reviews"):
                Roborev(FakeRun([(0, body, "")])).export()

    def test_failure_on_a_later_page_is_raised_not_retried_forever(self):
        run = FakeRun(
            [(0, page([{"review_id": "a"}], truncated=True, next_cursor="c1"), "")]
            + [(1, "", "timed out")] * 5
        )
        with self.assertRaisesRegex(RoborevError, "timed out"):
            Roborev(run).export(cursor="c0")
        self.assertEqual(len(run.calls), 2)

    def test_stale_cursor_is_dropped_only_once(self):
        run = FakeRun(
            [(3, "", "cursor belongs to a different database"),
             (0, page([{"review_id": "a"}], truncated=True, next_cursor="c1"), "")]
            + [(1, "", "timed out")] * 5
        )
        with self.assertRaisesRegex(RoborevError, "timed out"):
            Roborev(run).export(cursor="stale")
        self.assertEqual(len(run.calls), 3)

    def test_roborev_that_cannot_be_executed_is_a_roborev_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            binary = pathlib.Path(tmp) / "roborev"
            binary.write_text("#!/bin/sh\n")
            binary.chmod(0o644)  # present, but not executable
            with self.assertRaises(RoborevError):
                default_runner([str(binary), "status"])

    def test_failure_raises_with_stderr(self):
        with self.assertRaisesRegex(RoborevError, "daemon not running"):
            Roborev(FakeRun([(1, "", "daemon not running")])).job_info(1)

    def test_non_json_output_raises(self):
        with self.assertRaises(RoborevError):
            Roborev(FakeRun([(0, "not json", "")])).job_info(1)


if __name__ == "__main__":
    unittest.main()
