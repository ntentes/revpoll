"""What revpoll does: keep the ledger in step with roborev, record verdicts, check a review."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Callable

from .ledger import Ledger
from .model import FormatError, review_from_export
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
    ledger.clear_unread(key)
    if review is None:
        return False
    ledger.upsert_review(review)
    return True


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

    # roborev returns no cursor when nothing is new; keep the one we have.
    if new.next_cursor:
        ledger.set_meta("export_cursor", new.next_cursor)
    ledger.set_meta("last_sync", boundary)

    skipped = [f"review {uuid}: {reason}" for uuid, _, reason in ledger.unread()]
    return SyncResult(stored=stored, skipped=skipped)
