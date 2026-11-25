"""Shared fixtures and fakes for the test suite."""

from __future__ import annotations

import json
import pathlib

from revpoll.ledger import Verdict
from revpoll.model import Review, review_from_export
from revpoll.roborev import ExportPage, JobInfo, RoborevError

FIX = pathlib.Path(__file__).parent / "fixtures"


def rows(name: str) -> list[dict]:
    return json.loads((FIX / name).read_text())["reviews"]


def panel_row(prefix: str) -> dict:
    return next(r for r in rows("export_panel_sample.json") if r["review_id"].startswith(prefix))


def clone(row: dict) -> dict:
    return json.loads(json.dumps(row))


R202 = review_from_export(panel_row("aab0d282"))  # second member failed
R205 = review_from_export(panel_row("270fc39a"))  # both found issues; finding 7 unique
R208 = review_from_export(panel_row("57d399ab"))  # both passed
R211 = review_from_export(panel_row("5929f6c3"))  # both passed
R214 = review_from_export(panel_row("55f31aa9"))  # first found one, second passed
ALL = [R202, R205, R208, R211, R214]
SOLO = review_from_export(rows("export_single.json")[0])  # one reviewer, no panel, nine findings

EARLY = "2020-01-01T00:00:00Z"  # a ledger started then scores every fixture review


def early():
    return EARLY


MEMBER_UUID = "33e7e849-ab0d-4dc4-947f-160915d0caa4"  # job 203, a member of 205


def V(review: Review, finding: int, verdict: str, impact: str | None, reason: str,
      job_id: int | None = None, recorded_at: str = "2026-11-24T12:00:00Z") -> Verdict:
    return Verdict(
        review_uuid=review.uuid,
        job_id=job_id,
        finding=finding,
        fingerprint=review.findings[finding - 1].fingerprint,
        verdict=verdict,
        impact=impact,
        reason=reason,
        recorded_at=recorded_at,
    )


class FakeRoborev:
    """Replays export pages and answers job lookups without running roborev."""

    def __init__(self, pages: list[ExportPage] | None = None, jobs: dict[int, JobInfo] | None = None):
        self.pages = list(pages or [])
        self.jobs = dict(jobs or {})
        self.calls: list[dict] = []

    def export(self, cursor: str | None = None, updated_since: str | None = None) -> ExportPage:
        self.calls.append({"cursor": cursor, "updated_since": updated_since})
        return self.pages.pop(0) if self.pages else ExportPage([], None)

    def job_info(self, job_id: int) -> JobInfo:
        if job_id not in self.jobs:
            raise RoborevError(f"job {job_id} not found")
        return self.jobs[job_id]


class FailingRoborev:
    def export(self, cursor=None, updated_since=None):
        raise RoborevError("daemon not running")

    def job_info(self, job_id):
        raise RoborevError("daemon not running")
