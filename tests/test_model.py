import json
import pathlib
import unittest

from revpoll.model import FormatError, review_from_export, review_from_json, review_to_json

FIX = pathlib.Path(__file__).parent / "fixtures"


def rows(name):
    return json.loads((FIX / name).read_text())["reviews"]


def by_uuid(prefix):
    return next(r for r in rows("export_panel_sample.json") if r["review_id"].startswith(prefix))


def clone(row):
    return json.loads(json.dumps(row))


# Per-finding attribution of tests/fixtures/export_same_harness.json, verified by hand
# against each member's own document (see tests/fixtures/README.md).
EXPECTED_SAME_HARNESS = [(0, 1)] * 8 + [(0,)]


class ParseTests(unittest.TestCase):
    def test_panel_with_shared_and_unique_findings(self):  # job 205
        r = review_from_export(by_uuid("270fc39a"))
        self.assertEqual(
            [(x.name, x.harness, x.model) for x in r.reviewers],
            [("sol", "copilot", "gpt-5.6-sol"), ("sonnet", "claude-code", "claude-sonnet-5-5")],
        )
        self.assertEqual([x.finding_count for x in r.reviewers], [6, 7])
        self.assertEqual([f.number for f in r.findings], [1, 2, 3, 4, 5, 6, 7])
        self.assertEqual(
            [f.severity for f in r.findings],
            ["high", "high", "medium", "medium", "medium", "medium", "low"],
        )
        self.assertEqual([f.raised_by for f in r.findings], [(0, 1)] * 6 + [(1,)])
        self.assertEqual(len({f.fingerprint for f in r.findings}), 7)

    def test_failed_member_is_absent(self):  # job 202
        r = review_from_export(by_uuid("aab0d282"))
        self.assertEqual([x.model for x in r.reviewers], ["gpt-5.6-sol"])
        self.assertEqual({f.raised_by for f in r.findings}, {(0,)})

    def test_passing_member_stays_in_lineup(self):  # job 214
        r = review_from_export(by_uuid("55f31aa9"))
        self.assertEqual([x.verdict for x in r.reviewers], ["fail", "pass"])
        self.assertEqual([f.raised_by for f in r.findings], [(0,)])

    def test_all_pass_has_no_findings(self):  # job 211
        r = review_from_export(by_uuid("5929f6c3"))
        self.assertEqual((len(r.reviewers), r.findings), (2, ()))

    def test_single_reviewer_raises_everything(self):
        r = review_from_export(rows("export_single.json")[0])
        self.assertEqual(len(r.reviewers), 1)
        self.assertEqual(r.reviewers[0].name, "")
        self.assertTrue(r.findings and all(f.raised_by == (0,) for f in r.findings))

    def test_same_harness_members_attributed_by_position(self):
        r = review_from_export(rows("export_same_harness.json")[0])
        self.assertEqual(len({x.harness for x in r.reviewers}), 1)
        self.assertEqual(len({x.model for x in r.reviewers}), 2)
        self.assertEqual([f.raised_by for f in r.findings], EXPECTED_SAME_HARNESS)
        self.assertTrue({(0,), (1,)} & set(EXPECTED_SAME_HARNESS))

    def test_own_severity_traced_for_unique_finding(self):  # job 205, finding 7
        r = review_from_export(by_uuid("270fc39a"))
        self.assertEqual(r.findings[6].own_severity, "low")
        self.assertTrue(all(f.own_severity is None for f in r.findings[:6]))  # shared findings
        single = review_from_export(rows("export_single.json")[0])
        self.assertTrue(all(f.own_severity == f.severity for f in single.findings))
        # a panel with one surviving member (job 202) is still traced through the member's document
        row = clone(by_uuid("aab0d282"))
        row["document"]["findings"][0]["severity"] = "critical"  # the merged label only
        first = review_from_export(row).findings[0]
        self.assertEqual((first.severity, first.own_severity), ("critical", "high"))

    def test_own_severity_unavailable_when_not_traceable(self):
        row = clone(by_uuid("270fc39a"))
        row["document"]["findings"][6].update(start_line=1, end_line=100, location="orders.py:1-100")
        self.assertIsNone(review_from_export(row).findings[6].own_severity)  # overlaps all seven

    def test_legacy_review_is_not_scorable(self):
        row = dict(
            by_uuid("270fc39a"),
            subagents=[],
            document={"schema_version": 0, "legacy": {"markdown": "x", "recorded_verdict": False}},
        )
        self.assertIsNone(review_from_export(row))

    def test_label_mismatch_gives_unattributed(self):
        row = clone(by_uuid("270fc39a"))
        row["document"]["source_labels"] = ["somebody-else", "claude-code"]
        self.assertTrue(all(f.raised_by is None for f in review_from_export(row).findings))

    def test_label_carries_a_non_default_review_type(self):
        # roborev v0.75 labels a member with a non-default review type as "agent (type)" (seen on job 227)
        row = clone(by_uuid("270fc39a"))
        row["subagents"][1]["review_type"] = "security"
        row["document"]["source_labels"] = ["copilot", "claude-code (security)"]
        r = review_from_export(row)
        self.assertEqual([f.raised_by for f in r.findings], [(0, 1)] * 6 + [(1,)])
        self.assertEqual(r.reviewers[1].review_type, "security")
        row["document"]["source_labels"] = ["copilot", "claude-code (design)"]  # the wrong type is a mismatch
        self.assertTrue(all(f.raised_by is None for f in review_from_export(row).findings))

    def test_repeated_source_counts_once(self):
        row = clone(by_uuid("270fc39a"))
        row["document"]["findings"][6]["sources"] = [2, 2]
        finding = review_from_export(row).findings[6]
        self.assertEqual((finding.raised_by, finding.own_severity), ((1,), "low"))

    def test_non_voting_member_is_left_out(self):  # Review Focus 3
        row = clone(by_uuid("270fc39a"))
        row["subagents"].append(dict(row["subagents"][0], name="shadow", non_voting=True))
        r = review_from_export(row)
        self.assertEqual((len(r.reviewers), r.non_voting), (2, 1))
        self.assertEqual(r.findings[6].raised_by, (1,))

    def test_missing_field_names_the_field(self):
        row = clone(by_uuid("270fc39a"))
        del row["document"]["findings"][0]["severity"]
        with self.assertRaisesRegex(FormatError, "severity"):
            review_from_export(row)

    def test_review_type_that_is_not_text_is_a_format_error(self):
        row = clone(by_uuid("270fc39a"))
        row["subagents"][0]["review_type"] = {"name": "design"}
        with self.assertRaisesRegex(FormatError, "review_type"):
            review_from_export(row)
        single = clone(rows("export_single.json")[0])
        single["review_type"] = ["design"]
        with self.assertRaisesRegex(FormatError, "review_type"):
            review_from_export(single)
        single["review_type"] = None  # absent, null and empty all mean "not given"
        self.assertEqual(review_from_export(single).reviewers[0].review_type, "")

    def test_a_review_with_no_model_is_named_after_its_harness(self):
        # Older roborev reviews ran on the agent's default model and recorded none.
        single = clone(rows("export_single.json")[0])
        single["model"] = None
        self.assertEqual(review_from_export(single).reviewers[0].model, "copilot-default")
        panel = clone(by_uuid("270fc39a"))
        panel["subagents"][1]["model"] = ""
        r = review_from_export(panel)
        self.assertEqual([x.model for x in r.reviewers], ["gpt-5.6-sol", "claude-code-default"])
        self.assertEqual(r.findings[6].raised_by, (1,))  # attribution is unaffected

    def test_a_harness_that_is_not_text_is_a_format_error(self):
        single = clone(rows("export_single.json")[0])
        single.update(agent=["copilot"], model=None)
        with self.assertRaisesRegex(FormatError, "agent"):
            review_from_export(single)
        panel = clone(by_uuid("270fc39a"))
        panel["subagents"][0]["agent"] = 7
        with self.assertRaisesRegex(FormatError, "agent"):
            review_from_export(panel)

    def test_completed_at_that_is_not_text_is_a_format_error(self):
        row = clone(by_uuid("270fc39a"))
        row["completed_at"] = 1764014415
        with self.assertRaisesRegex(FormatError, "completed_at"):
            review_from_export(row)

    def test_json_round_trip(self):
        r = review_from_export(by_uuid("270fc39a"))
        self.assertEqual(review_from_json(review_to_json(r)), r)


if __name__ == "__main__":
    unittest.main()
