"""Two reviewer models on the same commits: how often each was wrong, how often right,
how serious its valid findings were, and whether each caught the other's serious ones."""

from __future__ import annotations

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
        scope.fixed_by_impact[verdict.impact] += 1
    else:
        scope.decline += 1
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
                    if verdict is not None and verdict.verdict in VALID and _counts_for_coverage(verdict):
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
