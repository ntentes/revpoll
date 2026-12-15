import dataclasses
import io
import json
import pathlib
import tempfile
import unittest

from revpoll.cli import main
from revpoll.compare import REASONS, build, reason_group, select
from revpoll.ledger import Ledger
from revpoll.report import build as report_build
from revpoll.settings import DEFAULT_REASON_GROUPS, Settings

from tests.helpers import ALL, R205, R214, FailingRoborev, FakeRoborev, V, early
from tests.test_report import VERDICTS_205, verdict_map

SONNET, SOL = "claude-sonnet-5-5", "gpt-5.6-sol"
PAIR = (SONNET, SOL)


def verdicts(overrides=None, extra=()):
    base = {n: (v, i) for n, v, i in VERDICTS_205}
    base.update(overrides or {})
    pairs = [(R205, n, v, i) for n, (v, i) in base.items()] + list(extra)
    return verdict_map(pairs)


DEFAULT = verdicts(extra=[(R214, 1, "invalid", None)])


def member(result, label):
    pair = next(p for p in result.pairs if p.lineup == PAIR)
    return next(m for m in pair.members if m.label == label)


def cov(m, impact):
    c = next(c for c in m.coverage if c.impact == impact)
    return (c.n, c.also)


class BuildTests(unittest.TestCase):
    def test_only_two_model_lineups_are_compared(self):
        result = build(ALL, DEFAULT)
        self.assertEqual([p.lineup for p in result.pairs], [PAIR])
        self.assertEqual(result.skipped_lineups, 1)  # the solo gpt-5.6-sol review
        pair = result.pairs[0]
        self.assertEqual((pair.reviews, pair.unjudged, pair.unattributed), (4, 0, 0))
        self.assertLessEqual(pair.first, pair.last)

    def test_all_and_alone_counts(self):
        result = build(ALL, DEFAULT)
        sol, sonnet = member(result, SOL), member(result, SONNET)
        self.assertEqual((sol.all.raised, sol.all.judged, sol.all.fix, sol.all.decline, sol.all.invalid),
                         (7, 7, 4, 1, 2))
        self.assertEqual((sol.alone.raised, sol.alone.invalid), (1, 1))
        self.assertEqual((sonnet.all.raised, sonnet.all.fix, sonnet.all.decline, sonnet.all.invalid), (7, 4, 2, 1))
        self.assertEqual((sonnet.alone.raised, sonnet.alone.decline, sonnet.alone.valid_by_impact["low"]), (1, 1, 1))
        self.assertEqual(sol.all.fixed_by_impact, {"critical": 1, "high": 1, "medium": 2, "low": 0})

    def test_totals_match_report(self):
        result = build(ALL, DEFAULT)
        table = next(t for t in report_build(ALL, DEFAULT) if t.lineup == PAIR)
        for row in table.rows:
            m = member(result, row.label)
            self.assertEqual((m.all.raised, m.all.judged, m.all.fix, m.all.decline, m.all.invalid),
                             (row.raised, row.judged, row.fix, row.decline, row.invalid))
        self.assertEqual(result.pairs[0].unjudged, table.unjudged_findings)

    def test_coverage_counts_fixed_only_for_critical_and_high(self):
        result = build(ALL, verdicts({2: ("decline", "high"), 3: ("decline", "medium")}))
        sol = member(result, SOL)
        self.assertEqual(cov(sol, "critical"), (1, 1))
        self.assertEqual(cov(sol, "high"), (0, 0))      # declined high is excluded
        self.assertEqual(cov(sol, "medium"), (2, 2))    # declined medium is included
        sonnet = member(result, SONNET)
        self.assertEqual(cov(sonnet, "low"), (2, 1))    # finding 7 only sonnet raised

    def test_serious_lists_fixed_high_plus_raised_by_one_only(self):
        result = build(ALL, verdicts({7: ("fix", "high")}))
        self.assertEqual([(s.model, s.impact) for s in result.serious], [(SONNET, "high")])
        self.assertEqual(result.serious[0].review_uuid, R205.uuid)

    def test_invalid_reasons_use_why_then_keywords(self):
        vs = verdicts()
        key = (R205.uuid, 4)
        result = build(ALL, {**vs, key: dataclasses.replace(vs[key], reason="was stale", why="intentional")})
        self.assertEqual(member(result, SOL).all.invalid_by_reason, {"stale": 0, "intentional": 1, "wrong": 0})
        self.assertEqual(member(result, SOL).all.invalid_reason_from_keywords, 0)
        result = build(ALL, {**vs, key: dataclasses.replace(vs[key], reason="Already fixed in abc")})
        self.assertEqual(member(result, SOL).all.invalid_by_reason["stale"], 1)
        self.assertEqual(member(result, SOL).all.invalid_reason_from_keywords, 1)

    def test_keyword_grouped_verdicts_are_counted_once_per_finding(self):
        # R205 finding 4 is shared by both members, R214 finding 1 is not: two verdicts, not three.
        self.assertEqual(build(ALL, DEFAULT).pairs[0].invalid_reason_from_keywords, 2)

    def test_invalid_labelled_high_plus(self):
        result = build(ALL, verdicts({1: ("invalid", None)}))
        self.assertEqual(member(result, SOL).all.invalid_labelled_high_plus, 1)  # finding 1 is labelled high

    def test_unattributed_findings_count_as_unjudged_only(self):
        f7 = dataclasses.replace(R205.findings[6], raised_by=None)
        review = dataclasses.replace(R205, findings=R205.findings[:6] + (f7,))
        result = build([review], {k: v for k, v in verdicts().items() if k != (R205.uuid, 7)})
        pair = result.pairs[0]
        self.assertEqual((pair.unattributed, pair.unjudged), (1, 1))
        self.assertEqual(member(result, SONNET).all.raised, 6)


class ReasonGroupTests(unittest.TestCase):
    def group(self, reason, why=None):
        v = dataclasses.replace(V(R205, 4, "invalid", None, reason), why=why)
        return reason_group(v, DEFAULT_REASON_GROUPS)

    def test_rules(self):
        self.assertEqual(self.group("x", why="wrong"), ("wrong", False))
        self.assertEqual(self.group("stale: fixed in abc"), ("stale", True))
        self.assertEqual(self.group("Intentional, per spec"), ("intentional", True))
        self.assertEqual(self.group("guards against unintentional deletion"), ("wrong", True))
        self.assertEqual(self.group("by design and stale"), ("stale", True))  # stale is tried first
        self.assertEqual(REASONS, ("stale", "intentional", "wrong"))


class SelectTests(unittest.TestCase):
    def test_select(self):
        result = build(ALL, DEFAULT)
        self.assertEqual(select(result, [PAIR]).pairs, result.pairs)
        self.assertEqual(select(result, [("a", "b")]).pairs, [])


if __name__ == "__main__":
    unittest.main()


class CompareCliTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = pathlib.Path(self._tmp.name)
        self.led = Ledger(self.dir / "ledger.db", now=early)
        self.addCleanup(self.led.close)
        for review in ALL:
            self.led.upsert_review(review)
        self.led.add_verdicts(list(DEFAULT.values()), {})

    def run_cli(self, argv):
        out, err = io.StringIO(), io.StringIO()
        code = main(argv, stdout=out, stderr=err, ledger=self.led, roborev=FakeRoborev(), settings=Settings())
        return code, out.getvalue(), err.getvalue()

    def test_text(self):
        code, out, err = self.run_cli(["compare"])
        self.assertEqual(code, 0, err)
        self.assertIn(f"{SONNET} + {SOL}", out)
        self.assertIn("4 reviews", out)
        self.assertIn("Invalid per 100 reviews", out)

    def test_json_has_counts_and_no_text(self):
        code, out, err = self.run_cli(["compare", "--json"])
        self.assertEqual(code, 0, err)
        doc = json.loads(out)
        self.assertEqual(doc["skipped_lineups"], 1)
        self.assertEqual(doc["unreadable_reviews"], 0)
        self.assertEqual(doc["lineups"][0]["lineup"], [SONNET, SOL])
        for f in R205.findings:
            self.assertNotIn(f.problem[:40], out)
        self.assertNotIn(R205.uuid, out)

    def test_lineup_selects_and_unknown_is_an_error(self):
        code, out, err = self.run_cli(["compare", "--json", "--lineup", SOL, SONNET])
        self.assertEqual((code, len(json.loads(out)["lineups"])), (0, 1))
        code, out, err = self.run_cli(["compare", "--lineup", "a", "b"])
        self.assertEqual(code, 1)
        self.assertIn("available", err)

    def test_json_and_html_are_exclusive(self):
        target = self.dir / "page.html"
        code, out, err = self.run_cli(["compare", "--json", "--html", str(target)])
        self.assertNotEqual(code, 0)
        self.assertFalse(target.exists())

    def test_no_snapshot_from_data_that_could_not_be_refreshed(self):
        target = self.dir / "page.html"
        out, err = io.StringIO(), io.StringIO()
        code = main(["compare", "--html", str(target)], stdout=out, stderr=err, ledger=self.led,
                    roborev=FailingRoborev(), settings=Settings())
        self.assertEqual(code, 3)
        self.assertFalse(target.exists())
        code = main(["compare"], stdout=io.StringIO(), stderr=io.StringIO(), ledger=self.led,
                    roborev=FailingRoborev(), settings=Settings())
        self.assertEqual(code, 0)

    def test_text_shows_counts_and_unattributed(self):
        code, out, err = self.run_cli(["compare"])
        self.assertIn("Fixed / declined / invalid", out)
        self.assertIn("4 / 1 / 2", out)
        self.assertIn("0 unattributed", out)

    def test_details_is_terminal_only(self):
        code, out, err = self.run_cli(["compare", "--details", "--json"])
        self.assertEqual(code, 1)
        self.assertIn("--details", err)
        code, out, err = self.run_cli(["compare", "--details"])
        self.assertEqual(code, 0, err)
