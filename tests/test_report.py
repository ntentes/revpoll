import dataclasses
import io
import json
import os
import pathlib
import tempfile
import unittest
from unittest import mock

from revpoll.cli import main
from revpoll.ledger import Ledger
from revpoll.model import review_from_export
from revpoll.report import build, canonical_model, list_models, render_json, render_text
from revpoll.settings import Settings, load_settings, load_settings_from

from tests.helpers import ALL, R202, R205, R208, R211, R214, SOLO, FakeRoborev, V, clone, early, panel_row

SOL, SONNET = "gpt-5.6-sol", "claude-sonnet-5-5"

VERDICTS_205 = [
    (1, "fix", "critical"), (2, "fix", "high"), (3, "fix", "medium"), (4, "invalid", None),
    (5, "decline", "low"), (6, "fix", "medium"), (7, "decline", "low"),
]


def verdict_map(pairs):
    """{(uuid, finding): Verdict} from (review, finding, verdict, impact) tuples."""
    return {(r.uuid, n): V(r, n, verdict, impact, "r") for r, n, verdict, impact in pairs}


def same_verdicts_for(review):
    return verdict_map([(review, n, v, i) for n, v, i in VERDICTS_205])


REVIEWS = list(ALL)
VERDICTS = {**same_verdicts_for(R205), **verdict_map([(R214, 1, "invalid", None)])}
TABLES = build(REVIEWS, VERDICTS)


def row_for(table, label):
    return next(r for r in table.rows if r.label == label)


def with_reviewers(review, models, harnesses=None):
    reviewers = tuple(
        dataclasses.replace(rv, model=models[i], harness=(harnesses[i] if harnesses else rv.harness))
        for i, rv in enumerate(review.reviewers)
    )
    return dataclasses.replace(review, reviewers=reviewers)


def promoted_review_205():
    """Job 205 with the merged severity of finding 7 raised to high; the member's own label stays low."""
    row = clone(panel_row("270fc39a"))
    row["document"]["findings"][6]["severity"] = "high"
    return review_from_export(row)


def solo_review(labels):
    """A single-reviewer review whose findings carry the given severity labels."""
    row = clone(panel_row("270fc39a"))
    row["subagents"] = []
    row["document"].pop("source_labels", None)
    row["document"]["findings"] = [
        {"severity": s, "problem": f"problem {i}", "location": f"a.py:{i}", "file": "a.py",
         "start_line": i, "end_line": i}
        for i, s in enumerate(labels, start=1)
    ]
    return review_from_export(row)


class BuildTests(unittest.TestCase):
    def test_tables_are_one_per_lineup(self):
        self.assertEqual([t.lineup for t in TABLES], [(SONNET, SOL), (SOL,)])
        pair, solo = TABLES
        self.assertEqual((pair.reviews, pair.reviews_without_findings, pair.unjudged_findings), (4, 2, 0))
        self.assertEqual((solo.reviews, solo.unjudged_findings), (1, 6))

    def test_pair_rows(self):
        sonnet, sol = TABLES[0].rows
        self.assertEqual((sol.raised, sol.judged, sol.fix, sol.decline, sol.invalid), (7, 7, 4, 1, 2))
        self.assertAlmostEqual(sol.valid_rate, 5 / 7)
        self.assertAlmostEqual(sol.fix_rate, 4 / 7)
        self.assertEqual(sol.valid_by_impact, {"critical": 1, "high": 1, "medium": 2, "low": 1})
        self.assertEqual((sol.unique_valid, sol.shared_valid_by_count), (0, {2: 5}))
        self.assertEqual(sol.invalid_per_review, 0.5)
        self.assertEqual(sol.member_findings, 7)
        self.assertEqual((sonnet.raised, sonnet.fix, sonnet.decline, sonnet.invalid), (7, 4, 2, 1))
        self.assertEqual(
            (sonnet.unique_valid, sonnet.unique_valid_by_impact["low"], sonnet.unique_valid_high_plus),
            (1, 1, 0),
        )
        self.assertEqual((sonnet.over_rated, sonnet.matched, sonnet.under_rated), (0, 1, 0))
        self.assertEqual(sonnet.invalid_rate_by_label, {"low": 0.0})
        self.assertEqual(sol.harness_reviews, {"copilot": 4})
        self.assertEqual(sol.reported_names, {SOL: 4})
        self.assertTrue(sol.low_sample and sonnet.low_sample)
        self.assertIsNotNone(sol.median_duration_ms)
        self.assertIsNone(sol.cost_per_valid)

    def test_passed_counts_reviews_where_the_reviewer_raised_nothing(self):
        # Line-up of four reviews: both passed 208 and 211; on 214 only gpt-5.6-sol raised a finding.
        sonnet, sol = TABLES[0].rows
        self.assertEqual((sol.passed, sonnet.passed), (2, 3))
        self.assertEqual(TABLES[1].rows[0].passed, 0)  # the solo review raised six findings

    def test_missed_valid_counts_valid_findings_only_others_raised(self):
        sonnet, sol = TABLES[0].rows
        # gpt-5.6-sol did not raise finding 7 of job 205, which was judged valid (decline, low)
        self.assertEqual((sol.missed_valid, sol.missed_valid_by_impact["low"]), (1, 1))
        # claude-sonnet did not raise the one finding on job 214, but that was judged invalid
        self.assertEqual(sonnet.missed_valid, 0)
        self.assertEqual(sum(sonnet.missed_valid_by_impact.values()), 0)
        solo = TABLES[1].rows[0]
        self.assertIsNone(solo.missed_valid)
        self.assertIsNone(solo.missed_valid_by_impact)

    def test_passed_needs_a_pass_verdict_not_just_an_empty_document(self):
        # A member whose own document is missing has no findings to count, but it did not pass.
        undocumented = dataclasses.replace(
            R205, reviewers=(dataclasses.replace(R205.reviewers[0], finding_count=0), R205.reviewers[1])
        )
        row = row_for(build([undocumented], {})[0], SOL)
        self.assertEqual((row.raised, row.passed), (6, 0))

    def test_a_shared_finding_is_missed_by_the_reviewer_who_did_not_raise_it(self):
        third = dataclasses.replace(R205.reviewers[1], name="third", model="model-c", finding_count=0, verdict="pass")
        trio = dataclasses.replace(R205, reviewers=R205.reviewers + (third,))
        table = build([trio], same_verdicts_for(trio))[0]
        c, sonnet, sol = (row_for(table, name) for name in ("model-c", SONNET, SOL))
        # five valid findings shared by the first two, one valid finding unique to claude-sonnet
        self.assertEqual((c.missed_valid, c.passed), (6, 1))
        self.assertEqual(c.missed_valid_by_impact, {"critical": 1, "high": 1, "medium": 2, "low": 2})
        self.assertEqual((sol.missed_valid, sonnet.missed_valid), (1, 0))
        self.assertEqual(sol.shared_valid_by_count, {2: 5})

    def test_missed_valid_ignores_unjudged_and_unattributed_findings(self):
        self.assertEqual([r.missed_valid for r in build([R205], {})[0].rows], [0, 0])  # nothing judged
        unattributed = dataclasses.replace(
            R205, findings=tuple(dataclasses.replace(f, raised_by=None, own_severity=None) for f in R205.findings)
        )
        self.assertEqual([r.missed_valid for r in build([unattributed], VERDICTS)[0].rows], [0, 0])

    def test_solo_row_has_no_comparison_fields(self):
        row = TABLES[1].rows[0]
        self.assertEqual((row.raised, row.judged, row.valid_rate), (6, 0, None))
        self.assertIsNone(row.unique_valid)
        self.assertIsNone(row.member_findings)

    def test_calibration_direction(self):
        solo = solo_review(["high", "low", "medium"])
        verdicts = verdict_map([(solo, 1, "fix", "low"), (solo, 2, "fix", "high"), (solo, 3, "decline", "medium")])
        row = build([solo], verdicts)[0].rows[0]
        self.assertEqual((row.over_rated, row.under_rated, row.matched), (1, 1, 1))

    def test_calibration_uses_own_severity_and_counts_what_it_leaves_out(self):
        sonnet, _ = TABLES[0].rows
        self.assertEqual(sonnet.calibration_unavailable, 6)  # the six shared findings on job 205
        # merged label says high, the member's own label says low, impact is low: matched, not over-rated
        promoted = promoted_review_205()
        self.assertEqual((promoted.findings[6].severity, promoted.findings[6].own_severity), ("high", "low"))
        row = row_for(build([promoted], same_verdicts_for(promoted))[0], SONNET)
        self.assertEqual((row.over_rated, row.matched), (0, 1))
        untraceable = dataclasses.replace(
            R205, findings=R205.findings[:6] + (dataclasses.replace(R205.findings[6], own_severity=None),)
        )
        row = row_for(build([untraceable], VERDICTS)[0], SONNET)
        self.assertEqual((row.matched, row.calibration_unavailable, row.invalid_rate_by_label), (0, 7, {}))

    def test_verdict_for_a_changed_finding_is_not_judged(self):
        promoted = promoted_review_205()
        table = build([promoted], VERDICTS)[0]  # VERDICTS carry the old fingerprint for finding 7
        row = row_for(table, SONNET)
        self.assertEqual((row.raised, row.judged, row.matched), (7, 6, 0))
        self.assertEqual(table.unjudged_findings, 1)

    def test_harness_pools_by_default_and_splits_on_request(self):
        moved = with_reviewers(R211, [SOL, SONNET], harnesses=["codex", "claude-code"])
        pooled = build([R205, moved], {})
        self.assertEqual(len(pooled), 1)
        self.assertEqual(row_for(pooled[0], SOL).harness_reviews, {"copilot": 1, "codex": 1})
        split = build([R205, moved], {}, by_harness=True)
        self.assertEqual(
            sorted(t.lineup for t in split),
            [
                (f"{SONNET} (claude-code)", f"{SOL} (codex)"),
                (f"{SONNET} (claude-code)", f"{SOL} (copilot)"),
            ],
        )

    def test_same_model_twice_in_one_panel_gets_harness_labels(self):
        twin = with_reviewers(R205, ["gpt-x", "gpt-x"], harnesses=["codex", "copilot"])
        self.assertEqual(build([twin], {})[0].lineup, ("gpt-x (codex)", "gpt-x (copilot)"))
        same = with_reviewers(R205, ["gpt-x", "gpt-x"], harnesses=["copilot", "copilot"])
        self.assertEqual(build([same], {})[0].lineup, ("gpt-x (copilot, sol)", "gpt-x (copilot, sonnet)"))

    def test_review_type_gets_its_own_row_and_table(self):
        design = dataclasses.replace(
            SOLO, uuid="design-1", reviewers=(dataclasses.replace(SOLO.reviewers[0], review_type="design"),)
        )
        tables = build([SOLO, design], {})
        self.assertEqual(sorted(t.lineup for t in tables), [(SOL,), (f"{SOL} [design]",)])
        # a code reviewer and a security reviewer on the same model are two rows of one panel
        typed = tuple(dataclasses.replace(r, model=SOL, harness="copilot", review_type=t)
                      for r, t in zip(R205.reviewers, ("default", "security")))
        mixed = dataclasses.replace(R205, reviewers=typed)
        self.assertEqual(build([mixed], {})[0].lineup, (SOL, f"{SOL} [security]"))
        self.assertEqual(build([mixed], {}, by_harness=True)[0].lineup,
                         (f"{SOL} (copilot)", f"{SOL} [security] (copilot)"))
        seen = {(m.reported, m.review_type): m.reviews for m in list_models([SOLO, design, mixed])}
        self.assertEqual(seen, {(SOL, "default"): 2, (SOL, "design"): 1, (SOL, "security"): 1})

    def test_aliases_pool_different_spellings(self):
        renamed = with_reviewers(R211, ["gpt-5.6", SONNET], harnesses=["codex", "claude-code"])
        self.assertEqual(len(build([R205, renamed], {})), 2)
        tables = build([R205, renamed], {}, aliases={"gpt-5.6": [SOL]})
        self.assertEqual([t.lineup for t in tables], [(SONNET, "gpt-5.6")])
        row = row_for(tables[0], "gpt-5.6")
        self.assertEqual(row.reported_names, {SOL: 1, "gpt-5.6": 1})
        self.assertEqual(row.harness_reviews, {"copilot": 1, "codex": 1})

    def test_harness_specific_alias(self):
        aliases = {"gpt-5.6": [{"harness": "copilot", "model": "auto"}]}
        self.assertEqual(canonical_model("copilot", "auto", aliases), "gpt-5.6")
        self.assertEqual(canonical_model("codex", "auto", aliases), "auto")
        self.assertEqual(canonical_model("codex", "gpt-5.6", aliases), "gpt-5.6")

    def test_unattributed_and_non_voting_are_counted(self):
        unattributed = dataclasses.replace(
            R205, findings=tuple(dataclasses.replace(f, raised_by=None, own_severity=None) for f in R205.findings)
        )
        t = build([unattributed, dataclasses.replace(R211, non_voting=1)], {})[0]
        self.assertEqual((t.unattributed_findings, t.reviews_with_non_voting), (7, 1))
        self.assertEqual(sum(r.raised for r in t.rows), 0)

    def test_min_samples_threshold(self):
        self.assertFalse(build(REVIEWS, VERDICTS, min_samples=7)[0].rows[0].low_sample)

    def test_models_listing(self):
        seen = {(m.harness, m.reported): m for m in list_models(REVIEWS, {"gpt-5.6": [SOL]})}
        self.assertEqual((seen[("copilot", SOL)].chosen, seen[("copilot", SOL)].reviews), ("gpt-5.6", 5))
        self.assertEqual(seen[("claude-code", SONNET)].chosen, SONNET)


class RenderTests(unittest.TestCase):
    def test_text_output(self):
        text = render_text(TABLES, ["review abc: missing field 'severity'"])
        for needle in (
            f"Line-up: {SONNET} + {SOL}",
            "4 reviews",
            "low sample",
            "cost per valid finding: unavailable",
            "Passed",
            "3 of 4",
            "Missed valid",
            "missed valid:         1 (critical 0, high 0, medium 0, low 1)",
            "1 review skipped",
            "missing field 'severity'",
        ):
            self.assertIn(needle, text)

    def test_cost_line_does_not_blame_roborev_when_cost_exists(self):
        priced = dataclasses.replace(
            R205, reviewers=tuple(dataclasses.replace(r, cost_usd=1.0) for r in R205.reviewers)
        )
        text = render_text(build([priced], {}), [])  # costs known, but nothing judged valid yet
        self.assertIn("cost per valid finding: unavailable", text)
        self.assertNotIn("reported no cost", text)
        # The line gives no reason: with costs known for only some reviews, any reason would be a guess.
        self.assertNotIn("reported no cost", render_text(TABLES, []))
        self.assertNotIn("no valid findings yet", text)

    def test_json_output_is_complete(self):
        data = json.loads(render_json(TABLES, []))
        self.assertEqual(data["tables"][0]["rows"][1]["fix"], 4)
        self.assertEqual(data["tables"][0]["rows"][1]["shared_valid_by_count"], {"2": 5})
        self.assertEqual((data["tables"][0]["rows"][1]["passed"], data["tables"][0]["rows"][1]["missed_valid"]), (2, 1))
        self.assertEqual(data["skipped"], [])


class SettingsTests(unittest.TestCase):
    def test_settings_defaults_and_bad_file(self):
        self.assertEqual(load_settings_from(None), (Settings(True, 20), None))
        s, warning = load_settings_from("{not json")
        self.assertEqual(s, Settings(True, 20))
        self.assertIn("settings", warning)
        self.assertEqual(load_settings_from('{"enforce": false, "min_samples": 5}')[0], Settings(False, 5))

    def test_undecodable_settings_file_warns_and_uses_defaults(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / "settings.json"
            path.write_bytes(b"\xff\xfe not utf-8")
            with mock.patch.dict(os.environ, {"REVPOLL_SETTINGS": str(path)}):
                s, warning = load_settings()
        self.assertEqual(s, Settings(True, 20))
        self.assertIn("could not be read", warning)

    def test_conflicting_alias_is_left_unmapped_with_warning(self):
        s, warning = load_settings_from('{"model_aliases": {"a": ["x"], "b": ["x", "y"]}}')
        self.assertIn("x", warning)
        self.assertEqual(canonical_model("h", "x", s.model_aliases), "x")
        self.assertEqual(canonical_model("h", "y", s.model_aliases), "b")
        s, warning = load_settings_from(
            '{"model_aliases": {"a": [{"harness": "h", "model": "x"}], "b": [{"harness": "h", "model": "x"}]}}'
        )
        self.assertIn("x", warning)
        self.assertEqual(canonical_model("h", "x", s.model_aliases), "x")

    def test_plain_and_harness_alias_for_one_spelling_coexist(self):
        s, warning = load_settings_from(
            '{"model_aliases": {"a": ["auto"], "b": [{"harness": "h", "model": "auto"}]}}'
        )
        self.assertIsNone(warning)
        self.assertEqual(canonical_model("h", "auto", s.model_aliases), "b")
        self.assertEqual(canonical_model("other", "auto", s.model_aliases), "a")


class ReportCliTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.led = Ledger(pathlib.Path(self._tmp.name) / "ledger.db", now=early)
        self.addCleanup(self.led.close)
        for review in ALL:
            self.led.upsert_review(review)
        self.led.add_verdicts(list(VERDICTS.values()), {})

    def run_cli(self, argv):
        out, err = io.StringIO(), io.StringIO()
        code = main(argv, stdin=io.StringIO(""), stdout=out, stderr=err, ledger=self.led,
                    roborev=FakeRoborev(), settings=Settings())
        return code, out.getvalue(), err.getvalue()

    def test_cli_report_filters_and_empty_ledger(self):
        self.assertIn("No scored reviews", self.run_cli(["report", "--since", "2099-01-01"])[1])
        self.assertEqual(self.run_cli(["report", "--since", "tomorrow"])[0], 1)
        data = json.loads(self.run_cli(["report", "--json", "--repo", "panel-sample"])[1])
        self.assertEqual(len(data["tables"]), 2)
        self.assertEqual(data["tables"][0]["rows"][1]["fix"], 4)

    def test_unpadded_dates_mean_the_same_as_padded_ones(self):
        def tables(*flags):
            return len(json.loads(self.run_cli(["report", "--json", *flags])[1])["tables"])

        self.assertEqual(tables("--since", "2026-2-01"), tables("--since", "2026-02-01"))
        self.assertEqual(tables("--since", "2026-2-01"), 2)
        self.assertEqual(tables("--until", "2026-2-01"), 0)

    def test_cli_leaves_out_reviews_from_before_structured_findings(self):
        old = dataclasses.replace(R211, uuid="old-pass", completed_at="2026-06-01T10:00:00Z")
        self.led.upsert_review(old)
        self.led.set_meta("scored_since", "2026-07-01T10:00:00Z")
        data = json.loads(self.run_cli(["report", "--json"])[1])
        self.assertEqual(sum(t["reviews"] for t in data["tables"]), 5)
        self.assertRegex(self.run_cli(["models"])[1], r"copilot\s+gpt-5\.6-sol\s+gpt-5\.6-sol\s+5")

    def test_cli_models_listing(self):
        code, out, _ = self.run_cli(["models"])
        self.assertEqual(code, 0)
        self.assertRegex(out, r"copilot\s+gpt-5\.6-sol\s+gpt-5\.6-sol\s+5")


if __name__ == "__main__":
    unittest.main()
