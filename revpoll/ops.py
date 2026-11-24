"""What revpoll does: keep the ledger in step with roborev, record verdicts, check a review."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Callable

from .ledger import Ledger, Verdict
from .model import Finding, FormatError, Review, is_legacy, review_from_export
from .record import FINAL, parse_entries
from .roborev import Roborev

TIME_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
SYNC_OVERLAP = timedelta(minutes=5)


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime(TIME_FORMAT)


@dataclass(frozen=True)
class SyncResult:
    stored: int
    skipped: list[str]  # one line per review still unread: "review <uuid>: <reason>"


def _store_row(ledger: Ledger, row: dict) -> bool:
    """Store one export row. Returns True when a scorable review was stored."""
    uuid = row.get("review_id") if isinstance(row, dict) else None
    key = uuid or "unidentified-" + hashlib.sha256(json.dumps(row, sort_keys=True).encode()).hexdigest()[:12]
    try:
        review = review_from_export(row)
    except FormatError as exc:
        ledger.save_unread(key, json.dumps(row), str(exc))
        return False
    if review is None and is_legacy(row):
        _note_legacy(ledger, row)
    # Store first: if storing fails, the saved row must still be there to retry.
    if review is not None:
        ledger.upsert_review(review)
    ledger.clear_unread(key)
    return review is not None


SCORED_SINCE = "scored_since"


def _note_legacy(ledger: Ledger, row: dict) -> None:
    """Remember the newest review that predates structured findings.

    Before roborev v0.75 a failing review has no structured findings, while a passing one looks
    like any other. Scoring the old passes without the old failures would skew every per-review
    number, so nothing completed up to the newest legacy review is scored.
    """
    completed = row.get("completed_at")
    if isinstance(completed, str) and completed > (ledger.get_meta(SCORED_SINCE) or ""):
        ledger.set_meta(SCORED_SINCE, completed)


def scored_reviews(ledger: Ledger, since: str | None = None, until: str | None = None,
                   project: str | None = None) -> list[Review]:
    """The reviews the scoreboard counts: those completed after the last legacy review."""
    return ledger.reviews(since=since, until=until, project=project, after=ledger.get_meta(SCORED_SINCE))


def sync(ledger: Ledger, roborev: Roborev, now: Callable[[], str] = utc_now) -> SyncResult:
    """Bring the ledger's copy of roborev's reviews up to date."""
    # The boundary is taken before roborev is asked anything, so a review that changes
    # while this runs is picked up by the next sync's updated-since pull.
    boundary = now()
    stored = 0

    for _, raw_row, _ in ledger.unread():
        stored += _store_row(ledger, json.loads(raw_row))

    new = roborev.export(cursor=ledger.get_meta("export_cursor"))
    for row in new.rows:
        stored += _store_row(ledger, row)

    last_sync = ledger.get_meta("last_sync")
    if last_sync:
        since = datetime.strptime(last_sync, TIME_FORMAT) - SYNC_OVERLAP
        changed = roborev.export(updated_since=since.strftime(TIME_FORMAT))
        for row in changed.rows:
            stored += _store_row(ledger, row)

    # The cursor and the boundary are saved together: a cursor without its boundary would
    # resume past reviews whose later changes are never asked for.
    checkpoint = {"last_sync": boundary}
    if new.next_cursor:  # roborev returns no cursor when nothing is new; keep the one we have
        checkpoint["export_cursor"] = new.next_cursor
    ledger.set_meta_many(checkpoint)

    skipped = [f"review {uuid}: {reason}" for uuid, _, reason in ledger.unread()]
    return SyncResult(stored=stored, skipped=skipped)


@dataclass(frozen=True)
class CheckResult:
    status: str  # "complete" | "missing" | "skip"
    missing: tuple[int, ...]  # finding numbers without a final verdict
    total: int
    note: str  # why it was skipped, or which recorded findings have since changed; "" otherwise


class NotScorable(Exception):
    """The job is not a review revpoll scores; the message says why."""


PANEL_MEMBER = "panel member"
NO_FINDINGS = "no structured findings"
UNREADABLE = "roborev's output for it could not be read"


def resolve(job_id: int, ledger: Ledger, roborev: Roborev) -> Review:
    """The review behind a roborev job id, syncing once if the ledger has not seen it."""
    info = roborev.job_info(job_id)
    if info.panel_role == "member":
        # A member's findings are triaged through the merged review, never on their own.
        raise NotScorable(PANEL_MEMBER)
    review = ledger.get_review(info.uuid)
    if review is None:
        sync(ledger, roborev)
        review = ledger.get_review(info.uuid)
    # If roborev's latest copy of this review could not be read, say so: an older cached copy
    # must not be judged in its place, and "no findings" would hide the real reason.
    for uuid, _, reason in ledger.unread():
        if uuid == info.uuid:
            raise NotScorable(f"{UNREADABLE}: {reason}")
    if review is None:
        raise NotScorable(NO_FINDINGS)
    return review


def _status(review: Review, ledger: Ledger) -> CheckResult:
    latest = ledger.latest_verdicts(review.uuid)
    missing, changed = [], []
    for finding in review.findings:
        verdict = latest.get((review.uuid, finding.number))
        if verdict is None or verdict.verdict not in FINAL:
            missing.append(finding.number)
        elif verdict.fingerprint != finding.fingerprint:
            missing.append(finding.number)
            changed.append(finding.number)
    note = ""
    if changed:
        plural = "s" if len(changed) > 1 else ""
        note = f"finding{plural} {', '.join(map(str, changed))} changed since it was recorded"
    return CheckResult(
        status="missing" if missing else "complete",
        missing=tuple(missing),
        total=len(review.findings),
        note=note,
    )


def check(job_id: int, ledger: Ledger, roborev: Roborev) -> CheckResult:
    try:
        review = resolve(job_id, ledger, roborev)
    except NotScorable as exc:
        return CheckResult(status="skip", missing=(), total=0, note=str(exc))
    return _status(review, ledger)


def _snapshot(review: Review, finding: Finding) -> str:
    raised_by = None
    if finding.raised_by is not None:
        raised_by = [
            {"name": review.reviewers[i].name, "harness": review.reviewers[i].harness,
             "model": review.reviewers[i].model}
            for i in finding.raised_by
        ]
    return json.dumps(
        {
            "severity": finding.severity,
            "own_severity": finding.own_severity,
            "kind": finding.kind,
            "topic": finding.topic,
            "confidence": finding.confidence,
            "location": finding.location,
            "problem": finding.problem,
            "raised_by": raised_by,
            "project": review.project,
            "commit": review.commit,
            "branch": review.branch,
        },
        sort_keys=True,
    )


def record(job_id: int, text: str, ledger: Ledger, roborev: Roborev,
           now: Callable[[], str] = utc_now) -> CheckResult:
    """Store the agent's verdicts for a review. Nothing is written unless every entry is valid."""
    sync(ledger, roborev)
    review = resolve(job_id, ledger, roborev)
    entries = parse_entries(text, len(review.findings))
    recorded_at = now()
    by_number = {f.number: f for f in review.findings}
    verdicts = [
        Verdict(
            review_uuid=review.uuid,
            job_id=job_id,
            finding=e.finding,
            fingerprint=by_number[e.finding].fingerprint,
            verdict=e.verdict,
            impact=e.impact,
            reason=e.reason,
            recorded_at=recorded_at,
        )
        for e in entries
    ]
    snapshots = {e.finding: _snapshot(review, by_number[e.finding]) for e in entries}
    ledger.add_verdicts(verdicts, snapshots)
    return _status(review, ledger)
