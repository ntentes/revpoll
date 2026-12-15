"""SQLite storage: a copy of each scorable review, an append-only list of verdicts, sync state."""

from __future__ import annotations

import os
import pathlib
import sqlite3
import threading
import time
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import Callable

from .model import Review, review_from_json, review_to_json

SCHEMA = """
CREATE TABLE IF NOT EXISTS reviews (
    uuid TEXT PRIMARY KEY,
    completed_at TEXT NOT NULL,
    project TEXT NOT NULL,
    data TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_reviews_completed ON reviews(completed_at);
CREATE TABLE IF NOT EXISTS verdicts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    review_uuid TEXT NOT NULL,
    job_id INTEGER,
    finding INTEGER NOT NULL,
    fingerprint TEXT NOT NULL,
    verdict TEXT NOT NULL,
    impact TEXT,
    reason TEXT NOT NULL,
    recorded_at TEXT NOT NULL,
    snapshot TEXT,
    why TEXT
);
CREATE INDEX IF NOT EXISTS idx_verdicts_finding ON verdicts(review_uuid, finding);
CREATE TABLE IF NOT EXISTS unread (
    review_uuid TEXT PRIMARY KEY,
    raw_row TEXT NOT NULL,
    reason TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS job_facts (
    review_uuid TEXT PRIMARY KEY,
    job_id INTEGER,
    review_type TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""

INIT_WAIT_SECONDS = 30
CONVERT_WAIT_SECONDS = 5
TIME_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
# When revpoll started on this machine. Reviews completed before it were triaged, if at all,
# without revpoll, so nothing recorded their verdicts and they must not count as unjudged.
SCORING_STARTED = "scoring_started"
SCORED_SINCE = "scored_since"  # the newest pre-v0.75 review; nothing up to it is scored

# How this session came by the start of scoring: see Ledger.start_origin.
NEW = "new"
KEPT = "kept"
EARLIER = "earlier install"


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime(TIME_FORMAT)

VERDICT_COLUMNS = "review_uuid, job_id, finding, fingerprint, verdict, impact, reason, recorded_at, why"


@dataclass(frozen=True)
class Verdict:
    review_uuid: str
    job_id: int | None
    finding: int
    fingerprint: str
    verdict: str
    impact: str | None
    reason: str
    recorded_at: str
    why: str | None = None


def default_ledger_path() -> pathlib.Path:
    try:
        override = os.environ.get("REVPOLL_DB")
        if override:
            return pathlib.Path(override).expanduser()
        return pathlib.Path.home() / ".revpoll" / "ledger.db"
    except RuntimeError as exc:  # "~someone" for a user that does not exist, or no home at all
        raise OSError(f"the ledger path cannot be resolved ({override or '~'}): {exc}") from exc


class Ledger:
    def __init__(self, path: pathlib.Path, now: Callable[[], str] = utc_now, busy_timeout: float = 30,
                 init_wait: float = INIT_WAIT_SECONDS, convert_wait: float = CONVERT_WAIT_SECONDS):
        """`busy_timeout` is how long a read or write waits for another session's lock;
        `init_wait` and `convert_wait` bound the two start-up steps the busy timeout does not cover.
        A hook passes small values: it has to answer inside its harness's time limit."""
        self.path = pathlib.Path(path)
        self._now = now
        self._busy_timeout = busy_timeout
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        # NEW when this session started the clock, KEPT when a start was already recorded,
        # EARLIER when it was taken from what an earlier version of revpoll left behind.
        self.start_origin = KEPT
        self._db = self._connect()
        try:
            with self._lock:
                # Leave WAL before anything is written: a ledger that has to be refused must be
                # refused untouched.
                self._leave_wal(convert_wait)
                self._initialise(init_wait)
        except BaseException:
            # Do not leave a half-opened connection behind: it can hold a lock that stops the
            # next attempt, here or in another session.
            self._db.close()
            raise

    def _connect(self) -> sqlite3.Connection:
        # Other sessions may be writing: wait for them rather than fail.
        return sqlite3.connect(self.path, timeout=self._busy_timeout, check_same_thread=False)

    def _add_missing_columns(self) -> None:
        """Columns added since the ledger was created. Nullable, so older versions keep working."""
        columns = {row[1] for row in self._db.execute("PRAGMA table_info(verdicts)")}
        if "why" not in columns:
            try:
                self._db.execute("ALTER TABLE verdicts ADD COLUMN why TEXT")
            except sqlite3.OperationalError as exc:
                if "duplicate column" not in str(exc):  # another session added it first
                    raise

    def _initialise(self, wait: float) -> None:
        # Creating the tables can collide with another session doing the same. Wait and try again.
        deadline = time.monotonic() + wait
        while True:
            try:
                self._db.executescript(SCHEMA)
                self._add_missing_columns()
                origin = self._start_scoring()
                self._db.commit()
                self.start_origin = origin
                return
            except sqlite3.OperationalError as exc:
                if "locked" not in str(exc) and "busy" not in str(exc):
                    raise
                if time.monotonic() >= deadline:
                    raise
                # Undo the attempt: left pending, its start would be committed by the next one and
                # then read back as a start that was already there.
                self._db.rollback()
                time.sleep(0.05)

    def _leave_wal(self, wait: float) -> None:
        """Move a ledger made in WAL mode by an earlier version to the rollback journal.

        The ledger may sit on a network home directory shared by several hosts. WAL needs shared
        memory, which hosts do not share; the rollback journal needs only file locks.

        Changing mode needs the file to itself. If another session still has it open when the
        wait runs out, this open fails: using the ledger in WAL while another host may have it
        open is exactly the unsafe case, and a refused command can simply be run again. The
        connection is reopened between attempts because a failed attempt can leave it holding
        a lock that would stop the other session converting too.
        """
        if self._db.execute("PRAGMA journal_mode").fetchone()[0].lower() != "wal":
            return
        deadline = time.monotonic() + wait
        while True:
            try:
                if self._db.execute("PRAGMA journal_mode=DELETE").fetchone()[0].lower() != "wal":
                    return
            except sqlite3.OperationalError as exc:
                if "locked" not in str(exc) and "busy" not in str(exc):
                    raise
            self._db.close()
            self._db = self._connect()
            if time.monotonic() >= deadline:
                raise sqlite3.OperationalError(
                    f"the ledger {self.path} is in use by another session and has not yet been moved "
                    "off WAL mode, so it cannot be opened safely; try again in a moment"
                )
            time.sleep(0.05)

    def _start_scoring(self) -> str:
        """Record when scoring starts, once, and say how it was arrived at.

        A start that is already recorded is kept: updating or reinstalling revpoll never moves
        it. A new ledger starts now. A ledger made before the start was recorded keeps what the
        earlier install was working from: its first judged review, so that everything revpoll has
        already scored stays scored, or else the cutoff it had, which may have been set by hand.
        With neither it starts now, even if it holds synced reviews: none of them was logged
        through revpoll, and counting them all would bring back the history a start leaves out.
        """
        if self._db.execute("SELECT 1 FROM meta WHERE key = ?", (SCORING_STARTED,)).fetchone():
            return KEPT
        first_judged = self._db.execute(
            "SELECT MIN(r.completed_at) FROM verdicts v JOIN reviews r ON r.uuid = v.review_uuid"
        ).fetchone()[0]
        cutoff = self._db.execute("SELECT value FROM meta WHERE key = ?", (SCORED_SINCE,)).fetchone()
        earlier = first_judged or (cutoff[0] if cutoff else None)
        inserted = self._db.execute(
            "INSERT OR IGNORE INTO meta (key, value) VALUES (?, ?)", (SCORING_STARTED, earlier or self._now())
        ).rowcount
        if not inserted:  # another session recorded it first
            return KEPT
        return EARLIER if earlier else NEW

    def judged_review_ids(self) -> set[str]:
        """Reviews that have at least one recorded verdict."""
        return {uuid for (uuid,) in self._read("SELECT DISTINCT review_uuid FROM verdicts")}

    def close(self) -> None:
        with self._lock:
            self._db.close()

    def _write(self, sql: str, rows: list[tuple]) -> None:
        with self._lock:
            with self._db:  # one transaction
                self._db.executemany(sql, rows)

    def _read(self, sql: str, params: tuple = ()) -> list[tuple]:
        with self._lock:
            return self._db.execute(sql, params).fetchall()

    # reviews

    def upsert_review(self, review: Review) -> None:
        self._write(
            "INSERT INTO reviews (uuid, completed_at, project, data) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(uuid) DO UPDATE SET completed_at = excluded.completed_at, "
            "project = excluded.project, data = excluded.data",
            [(review.uuid, review.completed_at, review.project, review_to_json(review))],
        )

    def _typed(self, reviews: list[Review]) -> list[Review]:
        """Fill in the review type of single-reviewer reviews from what job lookups have taught us.

        roborev's export gives a review type for panel members only. It is kept beside the
        review, not in it, so that a later sync cannot overwrite it with the export's blank.
        """
        if len(reviews) == 1:  # one review: look up its own fact, not everyone's
            types = dict(self._read(
                "SELECT review_uuid, review_type FROM job_facts WHERE review_uuid = ? AND review_type != ''",
                (reviews[0].uuid,),
            ))
        else:
            types = dict(self._read("SELECT review_uuid, review_type FROM job_facts WHERE review_type != ''"))
        out = []
        for review in reviews:
            learned = types.get(review.uuid)
            lone = len(review.reviewers) == 1 and review.reviewers[0].name == ""
            if learned and lone and not review.reviewers[0].review_type:
                review = replace(review, reviewers=(replace(review.reviewers[0], review_type=learned),))
            out.append(review)
        return out

    def note_job(self, review_uuid: str, job_id: int, review_type: str) -> None:
        """Remember what a job lookup said about a review: its job number and its review type.

        Nothing is written when the ledger already holds the same facts, so a repeated lookup,
        such as the hook checking a close, stays read-only.
        """
        known = self._read("SELECT job_id, review_type FROM job_facts WHERE review_uuid = ?", (review_uuid,))
        if known and known[0][0] == job_id and (not review_type or known[0][1] == review_type):
            return
        self._write(
            "INSERT INTO job_facts (review_uuid, job_id, review_type) VALUES (?, ?, ?) "
            "ON CONFLICT(review_uuid) DO UPDATE SET job_id = excluded.job_id, "
            "review_type = CASE WHEN excluded.review_type != '' THEN excluded.review_type "
            "ELSE job_facts.review_type END",
            [(review_uuid, job_id, review_type or "")],
        )

    def job_ids(self) -> dict[str, int]:
        found = self._read("SELECT review_uuid, job_id FROM job_facts WHERE job_id IS NOT NULL")
        return dict(found)

    def get_review(self, uuid: str) -> Review | None:
        found = self._read("SELECT data FROM reviews WHERE uuid = ?", (uuid,))
        return self._typed([review_from_json(found[0][0])])[0] if found else None

    def reviews(self, since: str | None = None, until: str | None = None,
                project: str | None = None, after: str | None = None) -> list[Review]:
        """Reviews completed in [since, until), optionally only those completed after `after`."""
        clauses, params = [], []
        if after:
            clauses.append("completed_at > ?")
            params.append(after)
        if since:
            clauses.append("completed_at >= ?")
            params.append(since)
        if until:
            clauses.append("completed_at < ?")
            params.append(until)
        if project:
            clauses.append("project = ?")
            params.append(project)
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        found = self._read(f"SELECT data FROM reviews{where} ORDER BY completed_at, uuid", tuple(params))
        return self._typed([review_from_json(data) for (data,) in found])

    def find_reviews(self, id_prefix: str) -> list[Review]:
        """Reviews whose id starts with the given text."""
        found = self._read(
            "SELECT data FROM reviews WHERE substr(uuid, 1, ?) = ? ORDER BY uuid", (len(id_prefix), id_prefix)
        )
        return self._typed([review_from_json(data) for (data,) in found])

    # verdicts

    def add_verdicts(self, verdicts: list[Verdict], snapshots: dict[int, str]) -> None:
        self._write(
            f"INSERT INTO verdicts ({VERDICT_COLUMNS}, snapshot) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (v.review_uuid, v.job_id, v.finding, v.fingerprint, v.verdict, v.impact, v.reason,
                 v.recorded_at, v.why, snapshots.get(v.finding))
                for v in verdicts
            ],
        )

    def latest_verdicts(self, review_uuid: str | None = None) -> dict[tuple[str, int], Verdict]:
        sql = (
            f"SELECT {VERDICT_COLUMNS} FROM verdicts WHERE id IN "
            "(SELECT MAX(id) FROM verdicts GROUP BY review_uuid, finding)"
        )
        params: tuple = ()
        if review_uuid:
            sql += " AND review_uuid = ?"
            params = (review_uuid,)
        return {(row[0], row[2]): Verdict(*row) for row in self._read(sql, params)}

    def verdict_history(self, review_uuid: str, finding: int) -> list[Verdict]:
        found = self._read(
            f"SELECT {VERDICT_COLUMNS} FROM verdicts WHERE review_uuid = ? AND finding = ? ORDER BY id",
            (review_uuid, finding),
        )
        return [Verdict(*row) for row in found]

    # reviews roborev returned that could not be parsed

    def save_unread(self, review_uuid: str, raw_row: str, reason: str) -> None:
        self._write(
            "INSERT INTO unread (review_uuid, raw_row, reason) VALUES (?, ?, ?) "
            "ON CONFLICT(review_uuid) DO UPDATE SET raw_row = excluded.raw_row, reason = excluded.reason",
            [(review_uuid, raw_row, reason)],
        )

    def unread(self) -> list[tuple[str, str, str]]:
        return self._read("SELECT review_uuid, raw_row, reason FROM unread ORDER BY review_uuid")

    def clear_unread(self, review_uuid: str) -> None:
        self._write("DELETE FROM unread WHERE review_uuid = ?", [(review_uuid,)])

    # sync state

    def get_meta(self, key: str) -> str | None:
        found = self._read("SELECT value FROM meta WHERE key = ?", (key,))
        return found[0][0] if found else None

    def set_meta(self, key: str, value: str) -> None:
        self.set_meta_many({key: value})

    def set_meta_many(self, values: dict[str, str]) -> None:
        """Save several values in one transaction: all of them, or none."""
        self._write(
            "INSERT INTO meta (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            list(values.items()),
        )
