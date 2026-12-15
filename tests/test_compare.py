import dataclasses
import io
import json
import os
import pathlib
import re
import tempfile
import unittest
from unittest import mock

from revpoll.cli import main
from revpoll.compare import REASONS, NotesError, Serious, build, load_notes, notes_problems, reason_group, render_html, select
from revpoll.ledger import Ledger, Verdict
from revpoll.report import build as report_build
from revpoll.settings import DEFAULT_REASON_GROUPS, Settings

from tests.helpers import ALL, R205, R214, FailingRoborev, FakeRoborev, V, early
from tests.test_report import VERDICTS_205, verdict_map, with_reviewers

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


class OddImpactTests(unittest.TestCase):
    def test_a_verdict_with_an_unknown_impact_does_not_crash_and_is_left_out_of_impact_counts(self):
        vs = dict(DEFAULT)
        key = (R205.uuid, 1)
        vs[key] = Verdict(R205.uuid, None, 1, vs[key].fingerprint, "fix", "urgent", "odd", "2026-01-01T00:00:00Z")
        base, odd = build(ALL, DEFAULT), build(ALL, vs)
        for label in PAIR:
            a, b = member(base, label), member(odd, label)
            self.assertEqual((a.all.fix, a.all.decline, a.all.invalid), (b.all.fix, b.all.decline, b.all.invalid))
            self.assertEqual(sum(b.all.fixed_by_impact.values()), sum(a.all.fixed_by_impact.values()) - 1)
            self.assertEqual(sum(c.n for c in b.coverage), sum(c.n for c in a.coverage) - 1)
        render_html(odd, 0, None, snapshot_at="2026-12-15T12:00:00Z")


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

    def test_select_filters_serious_too(self):
        serious = Serious(lineup=("a", "b"), model="a", impact="high", project="p", commit=None,
                          review_uuid="u", location=None, problem="x")
        result = dataclasses.replace(build(ALL, DEFAULT), serious=[serious])
        self.assertEqual(select(result, [PAIR]).serious, [])
        self.assertEqual(select(result, [("a", "b")]).serious, [serious])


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

    def add_lineup(self, models):
        review = dataclasses.replace(with_reviewers(R205, models), uuid="second-lineup-uuid")
        self.led.upsert_review(review)

    def test_lineup_keeps_one_pair_and_excludes_another(self):
        self.add_lineup(["model-x", "model-y"])
        code, out, err = self.run_cli(["compare", "--json"])
        self.assertEqual(len(json.loads(out)["lineups"]), 2, err)
        code, out, err = self.run_cli(["compare", "--json", "--lineup", SONNET, SOL])
        self.assertEqual([x["lineup"] for x in json.loads(out)["lineups"]], [[SONNET, SOL]])
        code, out, err = self.run_cli(["compare", "--json", "--lineup", "model-y", "model-x"])
        self.assertEqual([x["lineup"] for x in json.loads(out)["lineups"]], [["model-x", "model-y"]])

    def test_a_label_with_plus_is_matched_exactly(self):
        self.add_lineup(["alpha + beta", "gamma"])
        code, out, err = self.run_cli(["compare", "--json", "--lineup", "alpha + beta", "gamma"])
        self.assertEqual((code, [x["lineup"] for x in json.loads(out)["lineups"]]), (0, [["alpha + beta", "gamma"]]), err)
        code, out, err = self.run_cli(["compare", "--json", "--lineup", "alpha", "gamma"])
        self.assertEqual(code, 1)

    def test_details_with_html_is_rejected(self):
        target = self.dir / "x.html"
        code, out, err = self.run_cli(["compare", "--details", "--html", str(target)])
        self.assertEqual(code, 1)
        self.assertFalse(target.exists())

    def test_json_fails_when_the_refresh_fails(self):
        out, err = io.StringIO(), io.StringIO()
        code = main(["compare", "--json"], stdout=out, stderr=err, ledger=self.led,
                    roborev=FailingRoborev(), settings=Settings())
        self.assertEqual(code, 3)
        self.assertEqual(out.getvalue(), "")

    def test_html_target_checks(self):
        folder = self.dir / "page"
        folder.mkdir()
        code, out, err = self.run_cli(["compare", "--html", str(folder)])
        self.assertEqual(code, 1)
        self.assertIn("folder", err)
        gone = self.dir / "gone"
        link = self.dir / "link.html"
        link.symlink_to(gone / "real.html")
        code, out, err = self.run_cli(["compare", "--html", str(link)])
        self.assertEqual(code, 1)
        self.assertIn("does not exist", err)
        self.assertFalse(gone.exists())

    def test_html_is_written_whole_and_leaves_no_temp_files(self):
        target = self.dir / "ok.html"
        code, out, err = self.run_cli(["compare", "--html", str(target)])
        self.assertEqual(code, 0, err)
        self.assertTrue(target.read_text(encoding="utf-8").strip().endswith("</html>"))
        self.assertEqual(sorted(p.name for p in self.dir.iterdir() if p.suffix != ".db" and "ledger" not in p.name),
                         ["ok.html"])

    def test_new_page_respects_umask(self):
        old = os.umask(0o077)
        self.addCleanup(os.umask, old)
        target = self.dir / "private.html"
        code, out, err = self.run_cli(["compare", "--html", str(target)])
        self.assertEqual(code, 0, err)
        self.assertEqual(target.stat().st_mode & 0o777, 0o600)

    def test_failed_replace_leaves_no_temp_file(self):
        before = sorted(p.name for p in self.dir.iterdir())
        with mock.patch("revpoll.cli.os.replace", side_effect=OSError("boom")):
            code, out, err = self.run_cli(["compare", "--html", str(self.dir / "x.html")])
        self.assertEqual(code, 1)
        self.assertIn("boom", err)
        self.assertEqual(sorted(p.name for p in self.dir.iterdir()), before)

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

    def test_html_written(self):
        target = self.dir / "page.html"
        code, out, err = self.run_cli(["compare", "--html", str(target)])
        self.assertEqual(code, 0, err)
        self.assertIn("Valid findings", target.read_text())
        code, out, err = self.run_cli(["compare", "--notes", str(target)])
        self.assertEqual(code, 1)
        bad = self.dir / "notes.json"
        bad.write_bytes(b"\xff\xfe{")
        code, out, err = self.run_cli(["compare", "--html", str(target), "--notes", str(bad)])
        self.assertEqual(code, 1)
        self.assertIn("notes file", err)

    def test_html_folder_must_exist_before_refreshing(self):
        target = self.dir / "missing" / "page.html"
        code, out, err = self.run_cli(["compare", "--html", str(target)])
        self.assertEqual(code, 1)
        self.assertIn(f"revpoll: the folder for {target} does not exist", err)
        self.assertNotIn("refresh", err)

    def test_html_will_not_overwrite_its_inputs(self):
        notes = self.dir / "notes.json"
        notes.write_text(json.dumps({"written": "2026-12-15", "lineups": []}))
        ledger_file = self.led.path
        before = (notes.read_bytes(), ledger_file.read_bytes())
        code, out, err = self.run_cli(["compare", "--html", str(notes), "--notes", str(notes)])
        self.assertEqual(code, 1)
        self.assertIn(f"revpoll: --html would overwrite {notes}; choose another path", err)
        self.assertEqual(notes.read_bytes(), before[0])
        code, out, err = self.run_cli(["compare", "--html", str(self.dir / "." / "ledger.db")])
        self.assertEqual(code, 1)
        self.assertIn("--html would overwrite", err)
        self.assertEqual(ledger_file.read_bytes(), before[1])

    def test_empty_repo_is_a_usage_error(self):
        for value in ("", "  "):
            code, out, err = self.run_cli(["compare", "--repo", value])
            self.assertEqual(code, 1)
            self.assertIn("revpoll: --repo needs a project name", err)

    def test_empty_options_are_usage_errors(self):
        for opt in ("--html", "--notes", "--since", "--until"):
            for value in ("", "  "):
                with self.subTest(opt=opt, value=value):
                    argv = ["compare", opt, value]
                    if opt == "--notes":
                        argv += ["--html", str(self.dir / "p.html")]
                    code, out, err = self.run_cli(argv)
                    self.assertEqual(code, 1)
                    self.assertIn(f"revpoll: {opt} needs a value", err)

    def test_html_will_not_overwrite_a_hard_link_to_its_notes(self):
        notes = self.dir / "notes.json"
        notes.write_text(json.dumps({"written": "2026-12-15", "lineups": []}))
        link = self.dir / "page.html"
        os.link(notes, link)
        before = notes.read_bytes()
        code, out, err = self.run_cli(["compare", "--html", str(link), "--notes", str(notes)])
        self.assertEqual(code, 1)
        self.assertIn("--html would overwrite", err)
        self.assertEqual(notes.read_bytes(), before)

    def test_symlink_loop_is_a_usage_error(self):
        a, b = self.dir / "a", self.dir / "b"
        a.symlink_to(b)
        b.symlink_to(a)
        code, out, err = self.run_cli(["compare", "--html", str(a)])
        self.assertEqual(code, 1)
        self.assertIn(f"revpoll: cannot resolve {a}", err)
        notes = self.dir / "notes.json"
        notes.write_text(json.dumps({"written": "2026-12-15", "lineups": []}))
        code, out, err = self.run_cli(["compare", "--html", str(self.dir / "p.html"), "--notes", str(a)])
        self.assertEqual(code, 1)
        self.assertIn(f"revpoll: cannot resolve {a}", err)


def notes_for(counts, text="<b>XSS</b> in a table", items=None):
    if items is None:
        items = [{"model": SONNET, "impact": "high", "text": text}]
    return load_notes(json.dumps({"written": "2026-12-15", "lineups": [{"models": [SOL, SONNET],
        "counts": counts, "items": items}]}))


class HtmlTests(unittest.TestCase):
    def page(self, notes=None, unreadable=0):
        vs = {k: dataclasses.replace(v, reason="SECRET-REASON-TEXT") for k, v in verdicts({7: ("fix", "high")}).items()}
        return render_html(build(ALL, vs), unreadable, "2020-01-01T00:00:00Z",
                           snapshot_at="2026-12-15T12:00:00Z", notes=notes)

    def test_sections_and_no_finding_text(self):
        page = self.page()
        for heading in ("Invalid findings", "Valid findings", "Did each model catch what the other found?"):
            self.assertIn(heading, page)
        self.assertIn("4 reviews", page)
        for f in R205.findings:
            self.assertNotIn(f.problem[:40], page)
            if f.location:
                self.assertNotIn(f.location, page)
        self.assertNotIn(R205.uuid, page)
        self.assertNotIn("SECRET-REASON-TEXT", page)
        self.assertNotIn("<script", page)

    def test_notes_are_escaped_and_warn_only_when_counts_changed(self):
        current = notes_for({SONNET: {"high": 1}})
        page = self.page(current)
        self.assertIn("&lt;b&gt;XSS&lt;/b&gt;", page)
        self.assertIn("Written by hand as of 2026-12-15", page)
        self.assertNotIn("may be out of date", page)
        two = [{"model": SONNET, "impact": "high", "text": "a"}] * 2
        self.assertIn("may be out of date", self.page(notes_for({SONNET: {"high": 2}}, items=two)))

    def test_unattributed_note_and_singular_coverage(self):
        f7 = dataclasses.replace(R205.findings[6], raised_by=None)
        review = dataclasses.replace(R205, findings=R205.findings[:6] + (f7,))
        vs = {k: v for k, v in verdicts().items() if k != (R205.uuid, 7)}
        page = render_html(build([review], vs), 0, "2020-01-01T00:00:00Z", snapshot_at="2026-12-15T12:00:00Z")
        self.assertIn("1 finding could not be attributed to either model and is left out.", page)
        self.assertNotIn("could not be attributed", self.page())
        self.assertIn("critical or high findings, ", page)
        one = render_html(build(ALL, verdicts({1: ("invalid", None)})), 0, "2020-01-01T00:00:00Z",
                          snapshot_at="2026-12-15T12:00:00Z")
        self.assertRegex(one, r"Of [^<]*'s 1 critical or high finding, ")
        self.assertNotIn("1 critical or high findings", one)

    def test_a_notes_entry_with_no_items_has_no_section(self):
        page = self.page(notes_for({SONNET: {"high": 1}}, items=[]))
        self.assertNotIn("only one model raised", page)
        self.assertIn("only one model raised", self.page(notes_for({SONNET: {"high": 1}})))

    def test_empty_notes_warn_only_when_counts_differ(self):
        self.assertNotIn("only one model raised", self.page(notes_for({SONNET: {"high": 1}}, items=[])))
        stale = self.page(notes_for({SONNET: {"high": 2}}, items=[]))
        self.assertIn("only one model raised", stale)
        self.assertIn("may be out of date", stale)
        self.assertNotIn("<ul><li>", stale)

    def test_invalid_is_defined_as_not_a_real_problem(self):
        self.assertIn("not a real problem: wrong, stale, or an intentional choice", self.page())

    def test_unreadable_warning(self):
        self.assertIn("could not be read", self.page(unreadable=2))
        self.assertNotIn("could not be read", self.page())

    def test_bad_notes(self):
        def one(**kw):
            entry = {"models": ["a", "b"], "counts": {}, "items": []}
            entry.update(kw)
            return json.dumps({"written": "2026-12-15", "lineups": [entry]})
        item = {"model": "a", "impact": "high", "text": "t"}
        cases = [
            ("not JSON", "not JSON"),
            ("[]", "must be an object"),
            ('{"written": "2026-12-15"}', "must be an object"),
            ('{"written": "2026-12-15", "lineups": {}}', "must be an object"),
            ('{"written": 5, "lineups": []}', "must be an object"),
            (one(models=["a"]), "the two model labels"),
            (one(items=[{}]), "each item needs"),
            (one(items=[dict(item, model="c")]), "must be one of the two"),
            (one(items=[dict(item, impact="medium")]), "critical or high"),
            ('{"written": "2026-12-15", "lineups": [{"models": ["a", "b"], "counts": {}, "items": []},'
             ' {"models": ["b", "a"], "counts": {}, "items": []}]}', "appears more than once"),
            (one(counts={"a": {"high": -1}}), "whole numbers"),
            (one(counts={"a": {"high": True}}), "whole numbers"),
            (one(counts={"a": {"high": 1.5}}), "whole numbers"),
            (one(counts={"c": {"high": 1}}), "not one of the two models"),
            (one(items=[dict(item, text="\ud800")], counts={"a": {"high": 1}}), "not valid Unicode"),
            (one(items=[item]), "items do not match counts"),
            (one(counts={"a": {"high": 1}}, items=[item, item]), "items do not match counts"),
            (one(counts={"a": {"critical": 1}}, items=[item]), "items do not match counts"),
            (json.dumps({"written": "2026-13-45", "lineups": []}), "written"),
            (json.dumps({"written": "2026-1-5", "lineups": []}), "written"),
            (json.dumps({"written": "20261215", "lineups": []}), "written"),
            (json.dumps({"written": "2026-12-15T00:00", "lineups": []}), "written"),
            (json.dumps({"written": "x", "lineups": []}), "written"),
            (json.dumps({"written": "2026-12- 5", "lineups": []}), "written"),
            (json.dumps({"written": "2026-W01-1", "lineups": []}), "written"),
            ("[" * 100000, "could not be read"),
            ('{"written": "2026-12-15", "lineups": [], "n": 1' + "0" * 5000 + "}", "could not be read"),
        ]
        for bad, fragment in cases:
            with self.subTest(bad=bad):
                with self.assertRaisesRegex(NotesError, fragment):
                    load_notes(bad)
        # the lone-surrogate case must arrive as a JSON escape, not a Python one
        self.assertIn("\\ud800", cases[14][0])

    def test_notes_may_list_fewer_items_than_counts(self):
        for counts, items in (({"a": {"high": 2}}, [{"model": "a", "impact": "high", "text": "t"}]),
                              ({"a": {"high": 1}}, [])):
            entry = {"models": ["a", "b"], "counts": counts, "items": items}
            loaded = load_notes(json.dumps({"written": "2026-12-15", "lineups": [entry]}))
            self.assertEqual(loaded["lineups"][("a", "b")]["counts"], counts)

    def test_coverage_rows_and_cells(self):
        page = self.page()
        for label in ("Critical (fixed)", "High (fixed)", "Medium", "Low"):
            self.assertIn(f"<td>{label}</td>", page)
        cells = re.findall(r'class="cell">(\d+ of \d+)<', page)
        # per row, claude-sonnet-5-5 then gpt-5.6-sol
        self.assertEqual(cells, ["1 of 1", "1 of 1", "1 of 2", "1 of 1", "2 of 2", "2 of 2", "1 of 1", "1 of 1"])

    def test_zero_denominator_cell(self):
        vs = verdicts({5: ("invalid", None), 7: ("fix", "high")})
        page = render_html(build(ALL, vs), 0, "2020-01-01T00:00:00Z", snapshot_at="2026-12-15T12:00:00Z")
        self.assertIn(">0 of 0<", page)

    def test_notes_problems(self):
        result = build(ALL, DEFAULT)
        self.assertEqual(notes_problems(result, notes_for({}, items=[])), [])
        other = load_notes(json.dumps({"written": "2026-12-15", "lineups": [
            {"models": ["x-model", "y-model"], "counts": {}, "items": []}]}))
        problems = notes_problems(result, other)
        self.assertEqual(len(problems), 1)
        self.assertIn("x-model", problems[0])
        self.assertIn("y-model", problems[0])

    def test_unjudged_sentence_is_singular_aware(self):
        def page_for(reviews, dropped):
            vs = {k: v for k, v in verdicts().items() if k not in dropped}
            return render_html(build(reviews, vs), 0, "2020-01-01T00:00:00Z", snapshot_at="2026-12-15T12:00:00Z")
        # one review in the pair, so one dropped verdict leaves exactly one finding unjudged
        one = page_for([R205], {(R205.uuid, 7)})
        self.assertIn("1 finding is not judged yet and is left out.", one)
        self.assertNotIn("1 findings", one)
        two = page_for([R205], {(R205.uuid, 6), (R205.uuid, 7)})
        self.assertIn("2 findings are not judged yet and are left out.", two)
        self.assertNotIn("not judged yet", page_for([R205], set()))


if __name__ == "__main__":
    unittest.main()
