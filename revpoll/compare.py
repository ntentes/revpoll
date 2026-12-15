"""Two reviewer models on the same commits: how often each was wrong, how often right,
how serious its valid findings were, and whether each caught the other's serious ones."""

from __future__ import annotations

import datetime
import html
import json
import re
from dataclasses import asdict, dataclass, field, replace

from .ledger import Verdict
from .model import Review
from .report import HIGH_PLUS, IMPACT_ORDER, VALID, _final_verdict, _grid, labels_for
from .settings import DEFAULT_REASON_GROUPS

REASONS = ("stale", "intentional", "wrong")


def _zeros(keys) -> dict[str, int]:
    return {k: 0 for k in keys}


@dataclass
class Scope:
    raised: int = 0
    judged: int = 0
    fix: int = 0
    decline: int = 0
    invalid: int = 0
    invalid_by_reason: dict[str, int] = field(default_factory=lambda: _zeros(REASONS))
    invalid_reason_from_keywords: int = 0
    invalid_labelled_high_plus: int = 0
    valid_by_impact: dict[str, int] = field(default_factory=lambda: _zeros(IMPACT_ORDER))
    fixed_by_impact: dict[str, int] = field(default_factory=lambda: _zeros(IMPACT_ORDER))


@dataclass
class Coverage:
    impact: str
    n: int  # this member's valid findings at this impact (critical and high: fixed only)
    also: int  # of those, how many the other member also raised


@dataclass
class Member:
    label: str
    all: Scope
    alone: Scope
    coverage: list[Coverage]


@dataclass
class Pair:
    lineup: tuple[str, str]
    reviews: int
    first: str
    last: str
    unjudged: int
    unattributed: int
    invalid_reason_from_keywords: int  # invalid verdicts without "why", each counted once
    members: list[Member]


@dataclass
class Serious:
    """A critical or high finding that was fixed and that only one member raised. Holds the
    finding's text: for `--details` only, never for JSON or HTML."""
    lineup: tuple[str, str]
    model: str
    impact: str
    project: str
    commit: str | None
    review_uuid: str
    location: str | None
    problem: str


@dataclass
class Comparison:
    pairs: list[Pair]
    skipped_lineups: int
    serious: list[Serious]


def reason_group(verdict: Verdict, groups: dict[str, list[str]]) -> tuple[str, bool]:
    """Why an invalid finding was invalid, and whether that was worked out from its reason's words."""
    if verdict.why in REASONS:
        return verdict.why, False
    text = verdict.reason or ""
    for name in ("stale", "intentional"):
        for term in groups.get(name, []):
            if re.search(r"(?<!\w)" + re.escape(term), text, re.IGNORECASE):
                return name, True
    return "wrong", True


def _counts_for_coverage(verdict: Verdict) -> bool:
    # Critical and high count only when fixed: a declined or invalid one is not "important".
    return verdict.verdict == "fix" if verdict.impact in HIGH_PLUS else verdict.verdict in VALID


def _count(scope: Scope, severity: str, verdict: Verdict | None, groups) -> None:
    scope.raised += 1
    if verdict is None:
        return
    scope.judged += 1
    if verdict.verdict == "invalid":
        scope.invalid += 1
        group, by_keyword = reason_group(verdict, groups)
        scope.invalid_by_reason[group] += 1
        scope.invalid_reason_from_keywords += by_keyword
        if severity in HIGH_PLUS:
            scope.invalid_labelled_high_plus += 1
        return
    if verdict.verdict == "fix":
        scope.fix += 1
        if verdict.impact in scope.fixed_by_impact:
            scope.fixed_by_impact[verdict.impact] += 1
    else:
        scope.decline += 1
    if verdict.impact in scope.valid_by_impact:  # an impact revpoll does not know is left out of these counts
        scope.valid_by_impact[verdict.impact] += 1


def build(reviews: list[Review], verdicts: dict[tuple[str, int], Verdict],
          aliases: dict[str, list] | None = None,
          reason_groups: dict[str, list[str]] | None = None) -> Comparison:
    groups = DEFAULT_REASON_GROUPS if reason_groups is None else reason_groups
    grouped: dict[tuple[str, ...], list[tuple[Review, list[str]]]] = {}
    for review in reviews:
        if not review.reviewers:
            continue
        labels = labels_for(review, aliases=aliases or {})
        grouped.setdefault(tuple(sorted(labels)), []).append((review, labels))

    pairs: list[Pair] = []
    serious: list[Serious] = []
    skipped = 0
    for lineup, members in grouped.items():
        if len(lineup) != 2:
            skipped += 1
            continue
        scopes = {label: (Scope(), Scope()) for label in lineup}
        covered = {label: {k: [0, 0] for k in IMPACT_ORDER} for label in lineup}
        unjudged = unattributed = keyword_grouped = 0
        for review, labels in members:
            for finding in review.findings:
                verdict = _final_verdict(review, finding, verdicts)
                if verdict is None:
                    unjudged += 1
                if finding.raised_by is None:
                    unattributed += 1
                    continue
                raisers = {labels[i] for i in set(finding.raised_by)}
                if verdict is not None and verdict.verdict == "invalid" and reason_group(verdict, groups)[1]:
                    keyword_grouped += 1
                for label in raisers:
                    everything, alone = scopes[label]
                    _count(everything, finding.severity, verdict, groups)
                    if len(raisers) == 1:
                        _count(alone, finding.severity, verdict, groups)
                    if (verdict is not None and verdict.verdict in VALID and verdict.impact in IMPACT_ORDER
                            and _counts_for_coverage(verdict)):
                        covered[label][verdict.impact][0] += 1
                        covered[label][verdict.impact][1] += len(raisers) == 2
                if (len(raisers) == 1 and verdict is not None and verdict.verdict == "fix"
                        and verdict.impact in HIGH_PLUS):
                    serious.append(Serious(lineup=lineup, model=next(iter(raisers)), impact=verdict.impact,
                                           project=review.project, commit=review.commit,
                                           review_uuid=review.uuid, location=finding.location,
                                           problem=finding.problem))
        times = [review.completed_at for review, _ in members]
        pairs.append(Pair(
            lineup=lineup, reviews=len(members), first=min(times), last=max(times),
            unjudged=unjudged, unattributed=unattributed, invalid_reason_from_keywords=keyword_grouped,
            members=[Member(label=label, all=scopes[label][0], alone=scopes[label][1],
                            coverage=[Coverage(k, *covered[label][k]) for k in IMPACT_ORDER])
                     for label in lineup],
        ))
    pairs.sort(key=lambda p: (-p.reviews, p.lineup))
    return Comparison(pairs=pairs, skipped_lineups=skipped, serious=serious)


def select(result: Comparison, wanted: list[tuple[str, ...]]) -> Comparison:
    keep = set(wanted)
    return replace(result, pairs=[p for p in result.pairs if p.lineup in keep],
                   serious=[s for s in result.serious if s.lineup in keep])


def per100(n: int, reviews: int) -> float | None:
    return 100 * n / reviews if reviews else None


def share(n: int, d: int) -> float | None:
    return n / d if d else None


def _num(value: float | None) -> str:
    return "-" if value is None else f"{value:.1f}"


def _pct(value: float | None) -> str:
    return "-" if value is None else f"{value * 100:.0f}%"


def _high_plus(counts: dict[str, int]) -> int:
    return sum(counts[k] for k in HIGH_PLUS)


def _serious_coverage(m: Member) -> tuple[int, int]:
    n = sum(c.n for c in m.coverage if c.impact in HIGH_PLUS)
    also = sum(c.also for c in m.coverage if c.impact in HIGH_PLUS)
    return n, also


def render_text(result: Comparison, unreadable: int, scored_from: str | None) -> str:
    lines: list[str] = []
    if not result.pairs:
        lines.append("No two-model line-ups in these reviews.")
    for index, pair in enumerate(result.pairs):
        if index:
            lines.append("")
        r = pair.reviews
        a, b = pair.members
        lines += [
            f"Line-up: {' + '.join(pair.lineup)}",
            f"  {r} review{'s' if r != 1 else ''}, {pair.first[:10]} to {pair.last[:10]}; "
            f"{pair.unjudged} unjudged findings, {pair.unattributed} unattributed",
            "",
        ]
        body = []
        for title, fn in (
            ("Raised (judged)", lambda m: f"{m.all.raised} ({m.all.judged})"),
            ("Fixed / declined / invalid", lambda m: f"{m.all.fix} / {m.all.decline} / {m.all.invalid}"),
            ("Valid by impact, critical/high/medium/low",
             lambda m: "/".join(str(m.all.valid_by_impact[k]) for k in IMPACT_ORDER)),
            ("Invalid per 100 reviews", lambda m: _num(per100(m.all.invalid, r))),
            ("  stale", lambda m: _num(per100(m.all.invalid_by_reason["stale"], r))),
            ("  intentional", lambda m: _num(per100(m.all.invalid_by_reason["intentional"], r))),
            ("  wrong", lambda m: _num(per100(m.all.invalid_by_reason["wrong"], r))),
            ("  on its own", lambda m: _num(per100(m.alone.invalid, r))),
            ("Valid per 100 reviews", lambda m: _num(per100(m.all.fix + m.all.decline, r))),
            ("  on its own", lambda m: _num(per100(m.alone.fix + m.alone.decline, r))),
            ("  on its own, high or critical", lambda m: _num(per100(_high_plus(m.alone.valid_by_impact), r))),
            ("Critical or high (fixed), other also raised",
             lambda m: "{1} of {0}".format(*_serious_coverage(m))),
        ):
            body.append([title, fn(a), fn(b)])
        lines += _grid(["", a.label, b.label], body)
        keyword = pair.invalid_reason_from_keywords
        if keyword:
            lines.append(f"  {keyword} invalid verdicts had no \"why\"; grouped by the words of their reason")
    if result.skipped_lineups:
        lines += ["", f"{result.skipped_lineups} line-ups of one or three or more models not compared."]
    if unreadable:
        lines += ["", f"{unreadable} reviews in this scope could not be read; these numbers may leave them out "
                      "or use an older copy (`revpoll report` lists them)."]
    if scored_from:
        lines += ["", f"Scoring reviews completed since {scored_from}."]
    return "\n".join(lines) + "\n"


def render_json(result: Comparison, unreadable: int, scored_from: str | None) -> str:
    document = {
        "lineups": [asdict(p) for p in result.pairs],
        "skipped_lineups": result.skipped_lineups,
        "unreadable_reviews": unreadable,
        "scored_from": scored_from,
    }
    return json.dumps(document, indent=2) + "\n"


def render_details(result: Comparison) -> str:
    """Local only: the serious findings only one member raised, with their text."""
    if not result.serious:
        return "No fixed critical or high findings were raised by only one model.\n"
    lines = []
    for s in result.serious:
        lines.append(f"{' + '.join(s.lineup)}  only {s.model}  {s.impact}  {s.project}  "
                     f"{(s.commit or '-')[:7]}  {s.review_uuid[:8]}  {s.location or '-'}")
        lines.append(f"    {' '.join(s.problem.split())}")
    return "\n".join(lines) + "\n"


class NotesError(ValueError):
    """The notes file is not in the expected shape; the message says where."""


def load_notes(text: str) -> dict:
    try:
        return _load_notes(text)
    except (RecursionError, ValueError) as exc:
        if isinstance(exc, NotesError):
            raise
        raise NotesError("notes file could not be read") from None


def _load_notes(text: str) -> dict:
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise NotesError(f"not JSON ({exc.msg})") from exc
    if not isinstance(data, dict) or not isinstance(data.get("written"), str) \
            or not isinstance(data.get("lineups"), list):
        raise NotesError('must be an object with "written" (a date) and "lineups" (a list)')
    written = data["written"]
    try:
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", written, re.ASCII):
            raise ValueError(written)
        datetime.datetime.strptime(written, "%Y-%m-%d")
    except ValueError:
        raise NotesError('"written" must be a date as YYYY-MM-DD') from None
    try:
        # A lone surrogate from a JSON escape cannot be written to the page: refuse it up front.
        json.dumps(data, ensure_ascii=False).encode("utf-8")
    except UnicodeEncodeError:
        raise NotesError("contains text that is not valid Unicode") from None
    lineups = {}
    for entry in data["lineups"]:
        models = entry.get("models") if isinstance(entry, dict) else None
        if not (isinstance(models, list) and len(models) == 2 and all(isinstance(m, str) for m in models)):
            raise NotesError('each line-up needs "models": the two model labels')
        key = " and ".join(models)
        if not isinstance(entry.get("counts"), dict) or not isinstance(entry.get("items"), list):
            raise NotesError(f'line-up {key!r} needs "counts" (an object) and "items" (a list)')
        counts = {}
        for model, by_impact in entry["counts"].items():
            if model not in models:
                raise NotesError(f'line-up {key!r}: counts name {model!r}, which is not one of the two models')
            if not isinstance(by_impact, dict) or not all(
                    k in HIGH_PLUS and isinstance(v, int) and not isinstance(v, bool) and v >= 0
                    for k, v in by_impact.items()):
                raise NotesError(f'line-up {key!r}: counts for {model!r} must map critical/high to whole numbers')
            counts[model] = dict(by_impact)
        for item in entry["items"]:
            if not isinstance(item, dict) or not all(isinstance(item.get(k), str) for k in ("model", "impact", "text")):
                raise NotesError(f'line-up {key!r}: each item needs "model", "impact" and "text"')
            if item["model"] not in models or item["impact"] not in HIGH_PLUS:
                raise NotesError(f'line-up {key!r}: an item\'s "model" must be one of the two and its "impact" '
                                 'critical or high')
        for model in models:
            for impact in HIGH_PLUS:
                have = sum(1 for i in entry["items"] if i["model"] == model and i["impact"] == impact)
                if have > counts.get(model, {}).get(impact, 0):
                    raise NotesError(f'line-up {key!r}: items do not match counts for {model!r} ({impact})')
        pair_key = tuple(sorted(models))
        if pair_key in lineups:
            raise NotesError(f"line-up {key!r} appears more than once")
        lineups[pair_key] = {"counts": counts, "items": entry["items"]}
    return {"written": data["written"], "lineups": lineups}


def serious_counts(result: Comparison, lineup: tuple[str, ...]) -> dict[str, dict[str, int]]:
    counts: dict[str, dict[str, int]] = {}
    for s in result.serious:
        if s.lineup == lineup:
            counts.setdefault(s.model, {}).setdefault(s.impact, 0)
            counts[s.model][s.impact] += 1
    return counts


def _counts_match(written: dict, now: dict, members: list[str]) -> bool:
    return all(written.get(m, {}).get(k, 0) == now.get(m, {}).get(k, 0) for m in members for k in HIGH_PLUS)


def notes_problems(result: Comparison, notes: dict | None) -> list[str]:
    if not notes:
        return []
    shown = {p.lineup for p in result.pairs}
    return [f"the notes are for {k[0]!r} and {k[1]!r}, a line-up not on the page" for k in notes["lineups"]
            if k not in shown]


CSS = """
body{font-family:system-ui,-apple-system,Segoe UI,sans-serif;max-width:60rem;margin:2rem auto;padding:0 1rem;
color:#191919;line-height:1.45}
h1{margin-bottom:.2rem}h2{margin-top:2.2rem;border-bottom:1px solid #e6e6e6;padding-bottom:.3rem}
table{border-collapse:collapse;width:100%;margin:.8rem 0 .3rem}th,td{padding:.35rem .5rem;text-align:right;
border-bottom:1px solid #e6e6e6;vertical-align:bottom}th:first-child,td:first-child{text-align:left}
th{font-weight:600}.note{color:#666;font-size:.9rem}.warn{background:#fff4e5;border-left:4px solid #f2a600;
padding:.5rem .8rem}.bar{display:inline-block;height:.8rem;background:#257de0;border-radius:0 4px 4px 0;
vertical-align:middle}.b2{background:#f47230}.cell{display:flex;gap:.5rem;align-items:center;justify-content:flex-end}
"""


def _e(text) -> str:
    return html.escape(str(text), quote=True)


def _table(header: list[str], rows: list[list[str]]) -> str:
    head = "".join(f"<th>{h}</th>" for h in header)
    body = "".join("<tr>" + "".join(f"<td>{c}</td>" for c in row) + "</tr>" for row in rows)
    return f"<table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table>"


def _pair_html(pair: Pair, result: Comparison, notes: dict | None) -> list[str]:
    r = pair.reviews
    out = [f"<h2>{_e(' + '.join(pair.lineup))}</h2>",
           f"<p>{r} review{'s' if r != 1 else ''} by both, {_e(pair.first[:10])} to {_e(pair.last[:10])}."
           + ((" 1 finding is not judged yet and is left out." if pair.unjudged == 1
                else f" {pair.unjudged} findings are not judged yet and are left out.") if pair.unjudged else "")
           + ((" 1 finding could not be attributed to either model and is left out." if pair.unattributed == 1
                else f" {pair.unattributed} findings could not be attributed to either model and are left out.")
              if pair.unattributed else "")
           + "</p>"]

    out.append("<h3>Invalid findings</h3>")
    rows = []
    for m in pair.members:
        a, o = m.all, m.alone
        rows.append([_e(m.label), _num(per100(a.invalid_by_reason["stale"], r)),
                     _num(per100(a.invalid_by_reason["intentional"], r)),
                     _num(per100(a.invalid_by_reason["wrong"], r)), _num(per100(a.invalid, r)),
                     _pct(share(a.invalid_labelled_high_plus, a.invalid)),
                     _num(per100(o.invalid_by_reason["wrong"], r)), _num(per100(o.invalid, r)),
                     _pct(share(o.invalid, o.judged))])
    out.append(_table(["Per 100 reviews", "Stale", "Intentional", "Wrong", "Total", "% labelled high or critical",
                       "Wrong, on its own", "Total, on its own", "% of its own judged findings"], rows))
    out.append('<p class="note">Stale: already fixed, or about code that has changed. Intentional: a deliberate '
               "choice or a settled decision. Wrong: the reviewer misread the code or was mistaken, the kind that "
               "costs most to disprove.</p>")

    out.append("<h3>Valid findings</h3>")
    rows = []
    for m in pair.members:
        a, o = m.all, m.alone
        o_valid = o.fix + o.decline
        ov = o.valid_by_impact
        rows.append([_e(m.label), _num(per100(a.fix + a.decline, r)), _num(per100(o_valid, r)),
                     _num(per100(_high_plus(ov) + ov["medium"], r)), _num(per100(_high_plus(ov), r)),
                     _pct(share(_high_plus(ov), o_valid)), _pct(share(ov["medium"], o_valid)),
                     _pct(share(ov["low"], o_valid)), _pct(share(o.fix, o_valid))])
    out.append(_table(["Per 100 reviews", "Valid", "Valid on its own", "…medium or higher", "…high or critical",
                       "Own: % high or critical", "Own: % medium", "Own: % low", "Own: % fixed"], rows))

    out.append("<h3>Did each model catch what the other found?</h3>")
    out.append("<p>For each model's valid findings, how many the other model also raised. Critical and high count "
               "fixed findings only; any declined or judged invalid are left out. Medium and low count fixed or "
               "declined findings.</p><ul>")
    for m, other in ((pair.members[0], pair.members[1]), (pair.members[1], pair.members[0])):
        n, also = _serious_coverage(m)
        out.append(f"<li>Of {_e(m.label)}'s {n} critical or high finding{'s' if n != 1 else ''}, {_e(other.label)} also raised "
                   f"<strong>{also}</strong> ({_pct(share(also, n))}).</li>")
    out.append("</ul>")
    rows = []
    for impact in IMPACT_ORDER:
        row = [impact.capitalize() + (" (fixed)" if impact in HIGH_PLUS else "")]
        for index, m in enumerate(pair.members):
            c = next(c for c in m.coverage if c.impact == impact)
            rate = share(c.also, c.n)
            width = 0 if rate is None else round(rate * 100)
            css = "bar" + (" b2" if index else "")
            row.append(f'<span class="cell">{c.also} of {c.n}<span class="{css}" style="width:{width * 1.2:.0f}px">'
                       "</span></span>")
        rows.append(row)
    header = ["Impact"] + [f"{_e(m.label)}'s findings, also raised by {_e(o.label)}"
                           for m, o in ((pair.members[0], pair.members[1]), (pair.members[1], pair.members[0]))]
    out.append(_table(header, rows))

    entry = (notes or {}).get("lineups", {}).get(pair.lineup)
    if entry:
        now = serious_counts(result, pair.lineup)
        stale = not _counts_match(entry["counts"], now, list(pair.lineup))
        if entry["items"] or stale:
            out.append("<h3>The serious findings only one model raised</h3>")
            line = f"Written by hand as of {_e(notes['written'])}."
            if stale:
                line += (" The counts have changed since then, so this list may be out of date.")
            out.append(f'<p class="note">{line}</p>')
            if entry["items"]:
                out.append("<ul>")
                for item in entry["items"]:
                    out.append(f"<li><strong>{_e(item['impact'].capitalize())}</strong>, only {_e(item['model'])}: "
                               f"{_e(item['text'])}</li>")
                out.append("</ul>")
    return out


def render_html(result: Comparison, unreadable: int, scored_from: str | None, snapshot_at: str,
                notes: dict | None = None) -> str:
    parts = [
        "<!doctype html><html lang=\"en\"><head><meta charset=\"utf-8\">",
        "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">",
        "<title>Two reviewers on the same commits</title>", f"<style>{CSS}</style></head><body>",
        "<h1>Two reviewers on the same commits</h1>",
        f'<p class="note">Snapshot {_e(snapshot_at)}' + (f"; scoring reviews completed since {_e(scored_from)}"
                                                          if scored_from else "") + ".</p>",
        "<p>Each finding a reviewer raises is judged: <strong>fixed</strong>, <strong>declined</strong> (real, but "
        "not worth changing) or <strong>invalid</strong> (not a real problem: wrong, stale, or an intentional choice). Fixed and declined findings are "
        "<em>valid</em>. Each model below is compared only on reviews where both models reviewed the same "
        "change, so they saw the same code. Rates are per 100 of those reviews; <em>on its own</em> means "
        "findings the other model did not also raise.</p>",
    ]
    if unreadable:
        parts.append(f'<p class="warn">{unreadable} reviews in this scope could not be read; these numbers '
                     "may leave them out or use an older copy of them.</p>")
    if not result.pairs:
        parts.append("<p>No two-model line-ups in these reviews.</p>")
    for pair in result.pairs:
        parts += _pair_html(pair, result, notes)
    keyword = sum(p.invalid_reason_from_keywords for p in result.pairs)
    parts += [
        "<h2>How to read this</h2><ul>",
        "<li><strong>Small samples.</strong> A handful of findings can move a rate noticeably.</li>",
        "<li><strong>Not blind.</strong> Verdicts were recorded during normal triage, knowing which model "
        "raised each finding.</li>",
        f"<li><strong>Why invalid.</strong> {keyword} invalid verdicts had no recorded reason type and were "
        "grouped by the words of their reason.</li>" if keyword else "",
        "</ul>",
        '<p class="note">Only counts, and any hand-written notes above, appear here. No review text, code or '
        "file names are included.</p>",
        "</body></html>",
    ]
    return "\n".join(p for p in parts if p) + "\n"
