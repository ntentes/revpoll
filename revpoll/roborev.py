"""The only module that runs the roborev binary."""

from __future__ import annotations

import json
import pathlib
import subprocess
from dataclasses import dataclass
from typing import Callable

TIMEOUT_SECONDS = 60

Runner = Callable[[list[str]], tuple[int, str, str]]


class RoborevError(Exception):
    """roborev could not be run, failed, or printed something that is not JSON."""


@dataclass(frozen=True)
class JobInfo:
    job_id: int
    uuid: str
    panel_role: str  # "" | "member" | "synthesis"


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
        return JobInfo(job_id=job_id, uuid=uuid, panel_role=job.get("panel_role") or "")

    def export(self, cursor: str | None = None, updated_since: str | None = None) -> ExportPage:
        """All matching export rows, following roborev's pagination.

        A rejected cursor (roborev exits non-zero) is dropped and the export is retried in full.
        """
        rows: list[dict] = []
        next_cursor: str | None = None
        while True:
            argv = ["roborev", "export", "reviews"]
            if cursor:
                argv += ["--cursor", cursor]
            if updated_since:
                argv += ["--updated-since", updated_since]
            try:
                data = self._json(argv)
            except RoborevError:
                if not cursor:
                    raise
                cursor = None
                rows = []
                continue
            rows.extend(data.get("reviews") or [])
            next_cursor = data.get("next_cursor") or next_cursor
            if data.get("truncated") and data.get("next_cursor"):
                cursor = data["next_cursor"]
                continue
            return ExportPage(rows=rows, next_cursor=next_cursor)
