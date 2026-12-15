"""What revpoll does: keep the ledger in step with roborev, record verdicts, check a review."""

from __future__ import annotations

import contextlib
import hashlib
import json
import re
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Callable

from .ledger import SCORED_SINCE, SCORING_STARTED, TIME_FORMAT, Ledger, Verdict, utc_now
from .model import Finding, FormatError, Review, is_legacy, review_from_export
from .record import FINAL, parse_entries
from .roborev import Roborev

SYNC_OVERLAP = timedelta(minutes=5)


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


def _note_legacy(ledger: Ledger, row: dict) -> None:
    """Remember the newest review that predates structured findings.

    Before roborev v0.75 a failing review has no structured findings, while a passing one looks
    like any other. Scoring the old passes without the old failures would skew every per-review
    number, so nothing completed up to the newest legacy review is scored.
    """
    completed = row.get("completed_at")
    if isinstance(completed, str) and completed > (ledger.get_meta(SCORED_SINCE) or ""):
        ledger.set_meta(SCORED_SINCE, completed)


def baseline(ledger: Ledger) -> str:
    """The moment scoring starts: revpoll's start on this machine, or the last legacy review if later."""
    return max(ledger.get_meta(SCORING_STARTED) or "", ledger.get_meta(SCORED_SINCE) or "")


def scored_reviews(ledger: Ledger, since: str | None = None, until: str | None = None,
                   project: str | None = None) -> list[Review]:
    """The reviews the scoreboard counts.

    A review counts when it completed after revpoll started on this machine (and after the last
    legacy review), or when someone recorded a verdict for it: an older review that was
    deliberately judged through revpoll has been logged, which is all the start date protects.
    """
    started = ledger.get_meta(SCORING_STARTED) or ""
    legacy = ledger.get_meta(SCORED_SINCE) or ""
    judged = ledger.judged_review_ids()
    return [
        review
        for review in ledger.reviews(since=since, until=until, project=project)
        if (review.completed_at >= started and review.completed_at > legacy) or review.uuid in judged
    ]


def set_baseline(ledger: Ledger, when: str, now: Callable[[], str] = utc_now) -> str:
    """Move the start of scoring. Accepts "now", YYYY-MM-DD, or YYYY-MM-DDTHH:MM:SSZ."""
    text = when.strip()
    if text.lower() == "now":
        moment = now()
    else:
        for pattern in ("%Y-%m-%d", TIME_FORMAT):
            try:
                moment = datetime.strptime(text, pattern).strftime(TIME_FORMAT)
                break
            except ValueError:
                continue
        else:
            raise ValueError('give "now", a date as YYYY-MM-DD, or a UTC time as YYYY-MM-DDTHH:MM:SSZ')
    ledger.set_meta(SCORING_STARTED, moment)
    return moment


def unread_notes(ledger: Ledger, project: str | None = None, since: str | None = None,
                 until: str | None = None) -> list[str]:
    """One line per review roborev returned that revpoll could not read, from the baseline on,
    optionally for one project only.

    Unreadable reviews from before scoring started would not be counted anyway, so they are
    not worth a warning on every report.
    """
    start = baseline(ledger)
    judged = ledger.judged_review_ids()
    notes = []
    for uuid, raw_row, reason in ledger.unread():
        try:
            row = json.loads(raw_row)
            completed, row_project = row.get("completed_at"), row.get("project")
        except (json.JSONDecodeError, AttributeError):
            completed, row_project = None, None
        if project is not None and isinstance(row_project, str) and row_project != project:
            continue
        # A review with recorded verdicts is on the scoreboard whatever its date, so it is reported.
        if isinstance(completed, str) and completed < start and uuid not in judged:
            continue
        dated = isinstance(completed, str) and re.match(r"\d{4}-\d{2}-\d{2}", completed)
        if dated and ((since and completed < since) or (until and completed >= until)):
            continue
        notes.append(f"review {uuid}: {reason}")
    return notes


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

    return SyncResult(stored=stored, skipped=unread_notes(ledger))


@dataclass(frozen=True)
class CheckResult:
    status: str  # "complete" | "missing" | "skip"
    missing: tuple[int, ...]  # finding numbers without a final verdict
    total: int
    note: str  # why it was skipped, or which recorded findings have since changed; "" otherwise


class NotScorable(Exception):
    """The job is not a review revpoll scores; the message says why."""


class BadReviewId(Exception):
    """The review id given with --review does not pick out exactly one review."""


MIN_REVIEW_ID = 6
PANEL_MEMBER = "panel member"
NO_FINDINGS = "no structured findings"
UNREADABLE = "roborev's output for it could not be read"


def _refuse_unread(ledger: Ledger, uuid: str) -> None:
    # If roborev's latest copy of this review could not be read, say so: an older cached copy
    # must not be judged in its place, and "no findings" would hide the real reason.
    for unread_uuid, _, reason in ledger.unread():
        if unread_uuid == uuid:
            raise NotScorable(f"{UNREADABLE}: {reason}")


def _resolve_review_id(text: str, ledger: Ledger, roborev: Roborev, refresh: bool) -> Review:
    prefix = text.strip().lower()
    if len(prefix) < MIN_REVIEW_ID or not re.fullmatch(r"[0-9a-f-]+", prefix):
        raise BadReviewId(
            f"a review id needs at least {MIN_REVIEW_ID} characters of the id `revpoll pending` prints"
        )
    if refresh:
        sync(ledger, roborev)
    matches = ledger.find_reviews(prefix)
    if not matches:
        raise BadReviewId(f"no review in the ledger has an id starting with {prefix}")
    if len(matches) > 1:
        raise BadReviewId(f"more than one review has an id starting with {prefix}; give more of it")
    _refuse_unread(ledger, matches[0].uuid)
    return matches[0]


def resolve(target: int | str, ledger: Ledger, roborev: Roborev, refresh: bool = True) -> Review:
    """The review behind a roborev job number, or behind a review id (or unique prefix of one).

    A job number is looked up in roborev and the ledger is synced once if it has not seen the
    review. A review id is looked up in the ledger, which is refreshed first unless told not to.
    """
    if isinstance(target, str):
        return _resolve_review_id(target, ledger, roborev, refresh)
    info = roborev.job_info(target)
    if info.panel_role == "member":
        # A member's findings are triaged through the merged review, never on their own.
        raise NotScorable(PANEL_MEMBER)
    # The export does not carry a lone reviewer's review type or the job number; this lookup does.
    # These facts are a convenience: failing to save them must not stop the check itself.
    with contextlib.suppress(sqlite3.Error):
        ledger.note_job(info.uuid, target, info.review_type)
    review = ledger.get_review(info.uuid)
    if review is None:
        sync(ledger, roborev)
        review = ledger.get_review(info.uuid)
    _refuse_unread(ledger, info.uuid)
    if review is None:
        raise NotScorable(NO_FINDINGS)
    return review


def _status(review: Review, latest: dict[tuple[str, int], Verdict]) -> CheckResult:
    """Which findings still lack a final verdict, given the latest verdict per finding."""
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


def check(target: int | str, ledger: Ledger, roborev: Roborev) -> CheckResult:
    try:
        review = resolve(target, ledger, roborev)
    except NotScorable as exc:
        return CheckResult(status="skip", missing=(), total=0, note=str(exc))
    return _status(review, ledger.latest_verdicts(review.uuid))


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


def record(target: int | str, text: str, ledger: Ledger, roborev: Roborev,
           now: Callable[[], str] = utc_now) -> CheckResult:
    """Store the agent's verdicts for a review. Nothing is written unless every entry is valid."""
    sync(ledger, roborev)
    review = resolve(target, ledger, roborev, refresh=False)
    job_id = target if isinstance(target, int) else None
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
            why=e.why,
        )
        for e in entries
    ]
    snapshots = {e.finding: _snapshot(review, by_number[e.finding]) for e in entries}
    ledger.add_verdicts(verdicts, snapshots)
    return _status(review, ledger.latest_verdicts(review.uuid))


@dataclass(frozen=True)
class Pending:
    review: Review
    missing: tuple[int, ...]
    job_id: int | None  # known only if something was recorded against the review by job number


def pending(ledger: Ledger, project: str | None = None, include_open: bool = False) -> list[Pending]:
    """Scored reviews with findings that still lack a final verdict, newest first.

    By default only closed reviews: those are the ones that got past triage unrecorded.
    """
    latest = ledger.latest_verdicts()  # loaded once, for every review
    job_ids = {uuid: v.job_id for (uuid, _), v in latest.items() if v.job_id is not None}
    job_ids.update(ledger.job_ids())
    found = []
    for review in scored_reviews(ledger, project=project):
        if not review.findings or not (review.closed or include_open):
            continue
        status = _status(review, latest)
        if status.missing:
            found.append(Pending(review=review, missing=status.missing, job_id=job_ids.get(review.uuid)))
    found.sort(key=lambda p: (p.review.completed_at, p.review.uuid), reverse=True)
    return found
