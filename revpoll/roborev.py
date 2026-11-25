"""The only module that runs the roborev binary."""

from __future__ import annotations

import json
import os
import pathlib
import re
import subprocess
import time
from dataclasses import dataclass
from typing import Callable

TIMEOUT_SECONDS = 20  # per roborev call; a healthy daemon answers in well under a second
HOOK_TIMEOUT_SECONDS = 8  # one call inside a harness hook, which is itself given about 30 seconds
HOOK_BUDGET_SECONDS = 15  # all of a hook's roborev calls together
CURSOR_REJECTED = 3  # roborev's exit code for a cursor that belongs to another database
PAGE_SIZE = 200  # reviews per roborev call, so one slow export cannot use up the whole timeout
DAEMON_ALIVE_SECONDS = 120  # roborev's daemon writes its log about once a minute

Runner = Callable[[list[str]], tuple[int, str, str]]
Executor = Callable[[list[str], float], tuple[int, str, str]]


class RoborevError(Exception):
    """roborev could not be run, failed, or printed something that is not JSON."""


class RoborevFailed(RoborevError):
    """roborev ran and exited with an error."""

    def __init__(self, message: str, code: int, detail: str):
        super().__init__(message)
        self.code = code
        self.detail = detail


class RoborevUnreachable(RoborevError):
    """roborev never answered: it is missing, could not be started, or ran out of time.
    Distinct from roborev answering with an error, which is what a rejected cursor looks like."""


@dataclass(frozen=True)
class JobInfo:
    job_id: int
    uuid: str
    panel_role: str  # "" | "member" | "synthesis"
    review_type: str = ""  # "default", "design", "security", ...; "" when roborev does not say


@dataclass(frozen=True)
class ExportPage:
    rows: list[dict]
    next_cursor: str | None


def default_daemon_log() -> pathlib.Path | None:
    """Where roborev's daemon writes its log, or None if that cannot be worked out.

    roborev takes ROBOREV_DATA_DIR literally, without expanding "~", and revpoll runs roborev
    from the home directory, so a relative value is relative to home.
    """
    try:
        home = pathlib.Path.home()
    except RuntimeError:
        return None
    data_dir = os.environ.get("ROBOREV_DATA_DIR")
    return (home / data_dir if data_dir else home / ".roborev") / "daemon.log"


def _execute(argv: list[str], timeout: float) -> tuple[int, str, str]:
    # Run from the home directory: outside a repository roborev never mistakes a job id for a git ref.
    done = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, cwd=pathlib.Path.home())
    return done.returncode, done.stdout, done.stderr


def _no_answer(timeout: float, daemon_log: pathlib.Path | None) -> str:
    """Why roborev may not have answered. A daemon that is alive but out of reach is the case
    worth naming: on a home directory shared between machines, each machine has its own
    loopback, so only the session that started the daemon can talk to it."""
    message = f"roborev did not answer within {timeout:g}s"
    try:
        # Never negative: on a network home another machine's clock can run ahead of this one's.
        age = max(0.0, time.time() - daemon_log.stat().st_mtime) if daemon_log else None
    except OSError:
        age = None
    if age is not None and age < DAEMON_ALIVE_SECONDS:
        # A recent log write does not prove where the daemon is, so this says what is likely.
        return (f"{message}, although its daemon wrote its log {age:.0f}s ago. If this home directory is "
                "shared between machines, the daemon is probably running in another session that this one "
                "cannot reach: stop it there, or run revpoll there. Otherwise check `roborev status`")
    return f"{message}; check that its daemon is running with `roborev status`"


def _run(argv: list[str], timeout: float = TIMEOUT_SECONDS, execute: Executor = _execute,
         daemon_log: pathlib.Path | None = None) -> tuple[int, str, str]:
    try:
        return execute(argv, timeout)
    except FileNotFoundError as exc:
        raise RoborevUnreachable("roborev is not installed or not on PATH") from exc
    except subprocess.TimeoutExpired as exc:
        raise RoborevUnreachable(_no_answer(timeout, daemon_log)) from exc
    except OSError as exc:  # present but not runnable, for one
        raise RoborevUnreachable(f"roborev could not be run: {exc}") from exc


class Roborev:
    def __init__(self, run: Runner | None = None, timeout: float = TIMEOUT_SECONDS,
                 execute: Executor = _execute, daemon_log: pathlib.Path | None = None,
                 budget: float | None = None, clock: Callable[[], float] = time.monotonic):
        """`timeout` bounds one roborev call. `budget`, when given, bounds all the calls this
        object makes together: a hook has one time limit however many calls it needs."""
        log = daemon_log or default_daemon_log()
        deadline = None if budget is None else clock() + budget

        def bounded(argv: list[str]) -> tuple[int, str, str]:
            allowed = timeout
            if deadline is not None:
                remaining = deadline - clock()
                if remaining <= 0:
                    raise RoborevUnreachable(f"revpoll ran out of time waiting for roborev ({budget:g}s in all)")
                allowed = min(timeout, remaining)
            return _run(argv, allowed, execute, log)

        self._run = run or bounded

    def _json(self, argv: list[str]) -> dict:
        code, out, err = self._run(argv)
        if code != 0:
            detail = err.strip() or out.strip()
            raise RoborevFailed(f"`{' '.join(argv)}` failed ({code}): {detail}", code, detail)
        try:
            data = json.loads(out)
        except json.JSONDecodeError as exc:
            raise RoborevError(f"`{' '.join(argv)}` did not print JSON") from exc
        if not isinstance(data, dict):
            raise RoborevError(f"`{' '.join(argv)}` printed unexpected JSON")
        return data

    def job_info(self, job_id: int) -> JobInfo:
        data = self._json(["roborev", "show", "--job", str(job_id), "--json"])
        uuid = data.get("uuid")
        if not uuid:
            raise RoborevError(f"roborev returned no review uuid for job {job_id}")
        job = data.get("job") or {}
        return JobInfo(
            job_id=job_id,
            uuid=uuid,
            panel_role=job.get("panel_role") or "",
            review_type=job.get("review_type") or "",
        )

    def export(self, cursor: str | None = None, updated_since: str | None = None) -> ExportPage:
        """All matching export rows, fetched a bounded page at a time.

        If roborev rejects the cursor the caller passed in, it is dropped once and the export
        starts over in full. Any other failure, including one on a later page, is raised.
        """
        rows: list[dict] = []
        next_cursor: str | None = None
        may_drop_cursor = cursor is not None
        while True:
            argv = ["roborev", "export", "reviews", "--limit", str(PAGE_SIZE)]
            if cursor:
                argv += ["--cursor", cursor]
            if updated_since:
                argv += ["--updated-since", updated_since]
            try:
                data = self._json(argv)
            except RoborevFailed as failure:
                # Drop the cursor only when roborev says the cursor is the problem: exit code 3 is
                # its "cursor from another database", and other rejections name the cursor. Any
                # other failure, such as roborev giving up on its own daemon, is raised as it is.
                # The request's own URL carries a cursor parameter, so URLs are left out of the search.
                said = re.sub(r"\S+://\S+", "", failure.detail).lower()
                rejected = failure.code == CURSOR_REJECTED or "cursor" in said
                if not (may_drop_cursor and rejected):
                    raise
                may_drop_cursor = False
                cursor = None
                rows = []
                continue
            # Past the first reply, cursors come from roborev itself: a failure is not a stale cursor.
            may_drop_cursor = False
            page = data.get("reviews")
            if not isinstance(page, list):
                # Never read a reply without its reviews as "nothing new": that hides format drift.
                raise RoborevError("`roborev export reviews` returned no `reviews` list")
            rows.extend(page)
            next_cursor = data.get("next_cursor") or next_cursor
            if data.get("truncated") and data.get("next_cursor"):
                cursor = data["next_cursor"]
                continue
            return ExportPage(rows=rows, next_cursor=next_cursor)
