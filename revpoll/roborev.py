"""The only module that runs the roborev binary."""

from __future__ import annotations

import json
import pathlib
import subprocess
from dataclasses import dataclass
from typing import Callable

TIMEOUT_SECONDS = 60
PAGE_SIZE = 200  # reviews per roborev call, so one slow export cannot use up the whole timeout

Runner = Callable[[list[str]], tuple[int, str, str]]


class RoborevError(Exception):
    """roborev could not be run, failed, or printed something that is not JSON."""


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


def _run(argv: list[str]) -> tuple[int, str, str]:
    # Run from the home directory: outside a repository roborev never mistakes a job id for a git ref.
    try:
        done = subprocess.run(
            argv, capture_output=True, text=True, timeout=TIMEOUT_SECONDS, cwd=pathlib.Path.home()
        )
    except FileNotFoundError as exc:
        raise RoborevError("roborev is not installed or not on PATH") from exc
    except subprocess.TimeoutExpired as exc:
        raise RoborevError(f"roborev did not answer within {TIMEOUT_SECONDS}s") from exc
    except OSError as exc:  # present but not runnable, for one
        raise RoborevError(f"roborev could not be run: {exc}") from exc
    return done.returncode, done.stdout, done.stderr


class Roborev:
    def __init__(self, run: Runner | None = None):
        self._run = run or _run

    def _json(self, argv: list[str]) -> dict:
        code, out, err = self._run(argv)
        if code != 0:
            raise RoborevError(f"`{' '.join(argv)}` failed ({code}): {err.strip() or out.strip()}")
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
            except RoborevError:
                if not may_drop_cursor:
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
