"""The scoreboard: one table per line-up, built from the ledger's reviews and verdicts."""

from __future__ import annotations

import json
import statistics
from collections import Counter
from dataclasses import asdict, dataclass, field

from .ledger import Verdict
from .model import DEFAULT_REVIEW_TYPES, SEVERITIES, Finding, Review
from .record import FINAL

IMPACT_ORDER = ("critical", "high", "medium", "low")
VALID = ("fix", "decline")
HIGH_PLUS = ("high", "critical")
RANK = {name: rank for rank, name in enumerate(SEVERITIES)}


@dataclass
class Row:
    label: str
    harness_reviews: dict[str, int]
    reported_names: dict[str, int]
    raised: int
    raised_by_severity: dict[str, int]
    member_findings: int | None
    judged: int
    fix: int
    decline: int
    invalid: int
    valid_rate: float | None
    fix_rate: float | None
    valid_by_impact: dict[str, int]
    invalid_per_review: float
    median_duration_ms: int | None
    cost_per_valid: float | None
    cost_reported: bool  # roborev gave a cost for every one of this reviewer's reviews
    unique_valid: int | None
    unique_valid_by_impact: dict[str, int] | None
    unique_valid_high_plus: int | None
    shared_valid_by_count: dict[int, int] | None
    passed: int  # reviews this reviewer's own review passed with no findings
    missed_valid: int | None  # valid findings in the line-up that this reviewer did not raise
    missed_valid_by_impact: dict[str, int] | None
    over_rated: int
    matched: int
    under_rated: int
    invalid_rate_by_label: dict[str, float]
    calibration_unavailable: int
    low_sample: bool


@dataclass
class Table:
    lineup: tuple[str, ...]
    reviews: int
    reviews_without_findings: int
    reviews_with_non_voting: int
    unattributed_findings: int
    unjudged_findings: int
    rows: list[Row]


@dataclass(frozen=True)
class ModelSeen:
    harness: str
    reported: str
    chosen: str
    reviews: int
    review_type: str = "default"


def canonical_model(harness: str, model: str, aliases: dict[str, list]) -> str:
    """The name the user chose for this model, or the reported name when no alias matches."""
    plain = None
    for chosen, entries in aliases.items():
        for entry in entries:
            if isinstance(entry, dict):
                if entry.get("harness") == harness and entry.get("model") == model:
                    return chosen  # a harness-specific alias wins over a plain one
            elif entry == model and plain is None:
                plain = chosen
    return plain if plain is not None else model


def labels_for(review: Review, by_harness: bool = False, aliases: dict[str, list] | None = None) -> list[str]:
    """One row label per reviewer, unique within the review."""
    aliases = aliases or {}
    # A design or security reviewer is given a different job from a code reviewer, so a
    # non-default review type is part of who the reviewer is: "model [design]".
    chosen = [
        canonical_model(r.harness, r.model, aliases)
        + ("" if r.review_type in DEFAULT_REVIEW_TYPES else f" [{r.review_type}]")
        for r in review.reviewers
    ]
    counts = Counter(chosen)
    labels = [
        f"{name} ({r.harness})" if by_harness or counts[name] > 1 else name
        for name, r in zip(chosen, review.reviewers)
    ]
    repeats = Counter(labels)
    return [
        f"{name} ({r.harness}, {r.name})" if repeats[label] > 1 else label
        for label, name, r in zip(labels, chosen, review.reviewers)
    ]


@dataclass
class _Tally:
    harness_reviews: Counter = field(default_factory=Counter)
    reported_names: Counter = field(default_factory=Counter)
    raised: int = 0
    raised_by_severity: Counter = field(default_factory=Counter)
    member_findings: int = 0
    judged: int = 0
    verdicts: Counter = field(default_factory=Counter)
    valid_by_impact: Counter = field(default_factory=Counter)
    unique_valid_by_impact: Counter = field(default_factory=Counter)
    shared_valid_by_count: Counter = field(default_factory=Counter)
    passed: int = 0
    missed_valid_by_impact: Counter = field(default_factory=Counter)
    durations: list = field(default_factory=list)
    costs: list = field(default_factory=list)
    cost_missing: bool = False
    over_rated: int = 0
    matched: int = 0
    under_rated: int = 0
    label_judged: Counter = field(default_factory=Counter)
    label_invalid: Counter = field(default_factory=Counter)
    calibration_unavailable: int = 0


def _final_verdict(review: Review, finding: Finding,
                   verdicts: dict[tuple[str, int], Verdict]) -> Verdict | None:
    """The verdict that counts for this finding: final, and recorded against the finding as it stands."""
    verdict = verdicts.get((review.uuid, finding.number))
    if verdict is None or verdict.verdict not in FINAL:
        return None
    if verdict.fingerprint != finding.fingerprint:
        return None
    return verdict


def _count_finding(tally: _Tally, finding: Finding, verdict: Verdict | None) -> None:
    raisers = len(set(finding.raised_by))
    tally.raised += 1
    tally.raised_by_severity[finding.severity] += 1
    if verdict is None:
        return
    tally.judged += 1
    tally.verdicts[verdict.verdict] += 1
    valid = verdict.verdict in VALID
    if valid:
        tally.valid_by_impact[verdict.impact] += 1
        if raisers == 1:
            tally.unique_valid_by_impact[verdict.impact] += 1
        else:
            tally.shared_valid_by_count[raisers] += 1

    # Calibration compares the reviewer's own label with the recorded impact. The merged
    # severity is never used: the merge step may have rewritten it.
    own = finding.own_severity
    if own is None:
        tally.calibration_unavailable += 1
        return
    tally.label_judged[own] += 1
    if not valid:
        tally.label_invalid[own] += 1
    elif RANK.get(own, -1) > RANK.get(verdict.impact, -1):
        tally.over_rated += 1
    elif RANK.get(own, -1) < RANK.get(verdict.impact, -1):
        tally.under_rated += 1
    else:
        tally.matched += 1


def _row(label: str, tally: _Tally, reviews: int, comparative: bool, min_samples: int) -> Row:
    valid = tally.verdicts["fix"] + tally.verdicts["decline"]
    cost = None
    if tally.costs and not tally.cost_missing and valid > 0:
        cost = sum(tally.costs) / valid
    unique_by_impact = {k: tally.unique_valid_by_impact[k] for k in IMPACT_ORDER}
    missed_by_impact = {k: tally.missed_valid_by_impact[k] for k in IMPACT_ORDER}
    return Row(
        label=label,
        harness_reviews=dict(tally.harness_reviews),
        reported_names=dict(tally.reported_names),
        raised=tally.raised,
        raised_by_severity={k: tally.raised_by_severity[k] for k in IMPACT_ORDER},
        member_findings=tally.member_findings if comparative else None,
        judged=tally.judged,
        fix=tally.verdicts["fix"],
        decline=tally.verdicts["decline"],
        invalid=tally.verdicts["invalid"],
        valid_rate=valid / tally.judged if tally.judged else None,
        fix_rate=tally.verdicts["fix"] / tally.judged if tally.judged else None,
        valid_by_impact={k: tally.valid_by_impact[k] for k in IMPACT_ORDER},
        invalid_per_review=tally.verdicts["invalid"] / reviews if reviews else 0.0,
        median_duration_ms=int(statistics.median(tally.durations)) if tally.durations else None,
        cost_per_valid=cost,
        cost_reported=bool(tally.costs) and not tally.cost_missing,
        unique_valid=sum(unique_by_impact.values()) if comparative else None,
        unique_valid_by_impact=unique_by_impact if comparative else None,
        unique_valid_high_plus=sum(unique_by_impact[k] for k in HIGH_PLUS) if comparative else None,
        shared_valid_by_count=dict(sorted(tally.shared_valid_by_count.items())) if comparative else None,
        passed=tally.passed,
        missed_valid=sum(missed_by_impact.values()) if comparative else None,
        missed_valid_by_impact=missed_by_impact if comparative else None,
        over_rated=tally.over_rated,
        matched=tally.matched,
        under_rated=tally.under_rated,
        invalid_rate_by_label={
            k: tally.label_invalid[k] / tally.label_judged[k] for k in IMPACT_ORDER if tally.label_judged[k]
        },
        calibration_unavailable=tally.calibration_unavailable,
        low_sample=tally.judged < min_samples,
    )


def build(reviews: list[Review], verdicts: dict[tuple[str, int], Verdict], by_harness: bool = False,
          min_samples: int = 20, aliases: dict[str, list] | None = None) -> list[Table]:
    """Group reviews by line-up and score each model within its line-up."""
    aliases = aliases or {}
    grouped: dict[tuple[str, ...], list[tuple[Review, list[str]]]] = {}
    for review in reviews:
        if not review.reviewers:
            continue
        labels = labels_for(review, by_harness, aliases)
        grouped.setdefault(tuple(sorted(labels)), []).append((review, labels))

    tables = []
    for lineup, members in grouped.items():
        tallies = {label: _Tally() for label in lineup}
        table = Table(lineup=lineup, reviews=len(members), reviews_without_findings=0,
                      reviews_with_non_voting=0, unattributed_findings=0, unjudged_findings=0, rows=[])
        for review, labels in members:
            if not review.findings:
                table.reviews_without_findings += 1
            if review.non_voting:
                table.reviews_with_non_voting += 1
            for label, reviewer in zip(labels, review.reviewers):
                tally = tallies[label]
                tally.harness_reviews[reviewer.harness] += 1
                tally.reported_names[reviewer.model] += 1
                tally.member_findings += reviewer.finding_count
                # Passed means the reviewer's own review said so. An empty finding count alone
                # is not enough: a member whose own document is missing also counts as zero.
                if reviewer.verdict == "pass" and reviewer.finding_count == 0:
                    tally.passed += 1
                if reviewer.duration_ms is not None:
                    tally.durations.append(reviewer.duration_ms)
                if reviewer.cost_usd is None:
                    tally.cost_missing = True
                else:
                    tally.costs.append(reviewer.cost_usd)
            for finding in review.findings:
                verdict = _final_verdict(review, finding, verdicts)
                if verdict is None:
                    table.unjudged_findings += 1
                if finding.raised_by is None:
                    table.unattributed_findings += 1
                    continue
                raisers = set(finding.raised_by)
                for index in raisers:
                    _count_finding(tallies[labels[index]], finding, verdict)
                if verdict is not None and verdict.verdict in VALID:
                    # A valid finding that a reviewer in this line-up did not raise is one it missed.
                    for index, label in enumerate(labels):
                        if index not in raisers:
                            tallies[label].missed_valid_by_impact[verdict.impact] += 1
        comparative = len(lineup) > 1
        table.rows = [_row(label, tallies[label], table.reviews, comparative, min_samples)
                      for label in sorted(lineup)]
        tables.append(table)

    tables.sort(key=lambda t: (-t.reviews, t.lineup))
    return tables


def list_models(reviews: list[Review], aliases: dict[str, list] | None = None) -> list[ModelSeen]:
    """Every harness and reported model name seen, with the name it currently maps to."""
    aliases = aliases or {}
    seen: Counter = Counter()
    for review in reviews:
        for reviewer in review.reviewers:
            kind = "default" if reviewer.review_type in DEFAULT_REVIEW_TYPES else reviewer.review_type
            seen[(reviewer.harness, reviewer.model, kind)] += 1
    return [
        ModelSeen(harness=harness, reported=model, chosen=canonical_model(harness, model, aliases),
                  reviews=count, review_type=kind)
        for (harness, model, kind), count in sorted(seen.items())
    ]


# rendering


def _percent(value: float | None) -> str:
    return "-" if value is None else f"{value * 100:.0f}%"


def _duration(ms: int | None) -> str:
    if ms is None:
        return "-"
    seconds = round(ms / 1000)
    return f"{seconds // 60}m {seconds % 60:02d}s" if seconds >= 60 else f"{seconds}s"


def _levels(counts: dict[str, int]) -> str:
    return ", ".join(f"{k} {counts.get(k, 0)}" for k in IMPACT_ORDER)


def _plural(count: int, word: str) -> str:
    return f"{count} {word}" if count == 1 else f"{count} {word}s"


def _grid(header: list[str], body: list[list[str]]) -> list[str]:
    widths = [max(len(row[i]) for row in [header] + body) for i in range(len(header))]
    lines = []
    for row in [header] + body:
        cells = [row[0].ljust(widths[0])] + [cell.rjust(widths[i]) for i, cell in enumerate(row) if i > 0]
        lines.append("  " + "  ".join(cells).rstrip())
    return lines


def _table_text(table: Table) -> list[str]:
    comparative = len(table.lineup) > 1
    lines = [
        f"Line-up: {' + '.join(table.lineup)}",
        f"  {_plural(table.reviews, 'review')}, {table.reviews_without_findings} with no findings",
        "",
    ]
    header = ["Reviewer", "Raised", "Judged", "Fix", "Decline", "Invalid", "Valid", "Fix rate"]
    if comparative:
        header += ["Unique valid", "Missed valid"]
    header += ["Passed", "Invalid/review", "Median time", ""]
    body = []
    for row in table.rows:
        cells = [row.label, str(row.raised), str(row.judged), str(row.fix), str(row.decline),
                 str(row.invalid), _percent(row.valid_rate), _percent(row.fix_rate)]
        if comparative:
            cells += [str(row.unique_valid), str(row.missed_valid)]
        cells += [f"{row.passed} of {table.reviews}", f"{row.invalid_per_review:.2f}",
                  _duration(row.median_duration_ms),
                  "(low sample)" if row.low_sample else ""]
        body.append(cells)
    lines += _grid(header, body)

    for row in table.rows:
        lines += ["", f"  {row.label}"]
        harnesses = ", ".join(f"{name} ({_plural(count, 'review')})" for name, count in sorted(row.harness_reviews.items()))
        lines.append(f"    harness:              {harnesses}")
        if len(row.reported_names) > 1:
            names = ", ".join(f"{name} ({count})" for name, count in sorted(row.reported_names.items()))
            lines.append(f"    reported as:          {names}")
        raised = f"    raised by severity:   {_levels(row.raised_by_severity)}"
        if row.member_findings is not None:
            raised += f"  (own findings before the merge: {row.member_findings})"
        lines.append(raised)
        lines.append(f"    valid by impact:      {_levels(row.valid_by_impact)}")
        if comparative:
            shared = ", ".join(f"{count} raised by {n}" for n, count in row.shared_valid_by_count.items()) or "0"
            lines.append(
                f"    unique valid:         {row.unique_valid} ({_levels(row.unique_valid_by_impact)}); "
                f"high or critical: {row.unique_valid_high_plus}"
            )
            lines.append(f"    shared valid:         {shared}")
            lines.append(f"    missed valid:         {row.missed_valid} ({_levels(row.missed_valid_by_impact)})")
        rates = ", ".join(f"{label} {_percent(rate)}" for label, rate in row.invalid_rate_by_label.items()) or "-"
        lines.append(
            f"    severity calibration: over-rated {row.over_rated}, matched {row.matched}, "
            f"under-rated {row.under_rated}; left out {row.calibration_unavailable}"
        )
        lines.append(f"    invalid rate by label: {rates}")
        if row.cost_per_valid is not None:
            lines.append(f"    cost per valid finding: ${row.cost_per_valid:.2f}")

    lines.append("")
    if all(row.cost_per_valid is None for row in table.rows):
        lines.append("  cost per valid finding: unavailable")
    lines.append(
        f"  unjudged findings: {table.unjudged_findings}; unattributed findings: {table.unattributed_findings}; "
        f"reviews with non-voting members: {table.reviews_with_non_voting}"
    )
    return lines


def render_text(tables: list[Table], skipped: list[str], scored_from: str | None = None) -> str:
    lines: list[str] = []
    if not tables:
        lines.append("No scored reviews in this window.")
    for index, table in enumerate(tables):
        if index:
            lines.append("")
        lines += _table_text(table)
    if skipped:
        lines += ["", f"{_plural(len(skipped), 'review')} skipped (roborev's output could not be read):"]
        lines += [f"  {line}" for line in skipped]
    if scored_from:
        lines += ["", f"Scoring reviews completed since {scored_from}. Older reviews count only if verdicts "
                      "were recorded for them (`revpoll baseline` shows or moves this)."]
    return "\n".join(lines) + "\n"


def render_json(tables: list[Table], skipped: list[str], scored_from: str | None = None) -> str:
    document = {"tables": [asdict(table) for table in tables], "skipped": skipped, "scored_from": scored_from}
    return json.dumps(document, indent=2) + "\n"
