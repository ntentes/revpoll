"""Reviews as revpoll sees them, parsed from `roborev export reviews` rows."""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass

SEVERITIES = ("low", "medium", "high", "critical")  # ascending rank

MIN_SCHEMA_VERSION = 3


class FormatError(Exception):
    """roborev's output lacks a field revpoll relies on; the message names it."""


@dataclass(frozen=True)
class Reviewer:
    name: str
    harness: str
    model: str
    review_type: str
    verdict: str
    finding_count: int
    duration_ms: int | None
    cost_usd: float | None


@dataclass(frozen=True)
class Finding:
    number: int
    severity: str
    own_severity: str | None
    kind: str | None
    topic: str | None
    confidence: float | None
    location: str | None
    problem: str
    raised_by: tuple[int, ...] | None
    fingerprint: str


@dataclass(frozen=True)
class Review:
    uuid: str
    project: str
    commit: str | None
    branch: str | None
    completed_at: str
    closed: bool
    reviewers: tuple[Reviewer, ...]
    non_voting: int
    findings: tuple[Finding, ...]


def _need(mapping: dict, key: str, where: str):
    if not isinstance(mapping, dict) or key not in mapping or mapping[key] is None:
        raise FormatError(f"{where}: missing field '{key}'")
    return mapping[key]


def _text(mapping: dict, key: str, where: str) -> str:
    """A required field that must be text: it is compared and sorted as text later."""
    value = _need(mapping, key, where)
    if not isinstance(value, str):
        raise FormatError(f"{where}: field '{key}' is not text")
    return value


def fingerprint(severity: str, location: str | None, problem: str) -> str:
    text = f"{severity}|{location or ''}|{problem}"
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def is_legacy(row: dict) -> bool:
    """A review from before roborev stored structured findings: its document is the old text only."""
    document = row.get("document") if isinstance(row, dict) else None
    return isinstance(document, dict) and "legacy" in document


def _scorable(document) -> bool:
    if not isinstance(document, dict) or "legacy" in document:
        return False
    version = document.get("schema_version")
    return isinstance(version, int) and version >= MIN_SCHEMA_VERSION


def _cost(entry: dict) -> float | None:
    cost = entry.get("cost")
    return cost.get("usd") if isinstance(cost, dict) else None


def _member_findings(member: dict) -> list[dict]:
    document = member.get("document")
    if not isinstance(document, dict):
        return []
    return document.get("findings") or []


def _review_type(entry: dict, where: str) -> str:
    """The entry's review type; absent, null and empty all mean it was not given."""
    value = entry.get("review_type")
    if value is None:
        return ""
    if not isinstance(value, str):
        raise FormatError(f"{where}: field 'review_type' is not text")
    return value


def _model_name(entry: dict, where: str) -> str:
    """The reviewer's model. A review that recorded none ran on its harness's default model,
    which roborev did not note; it is named "<harness>-default" so that it has a row of its
    own, and can be mapped to the real model with an alias."""
    model = entry.get("model")
    if model is None or model == "":
        return f"{_text(entry, 'agent', where)}-default"
    if not isinstance(model, str):
        raise FormatError(f"{where}: field 'model' is not text")
    return model


def _reviewer_from_member(member: dict, where: str) -> Reviewer:
    return Reviewer(
        name=member.get("name") or "",
        harness=_text(member, "agent", where),
        model=_model_name(member, where),
        review_type=_review_type(member, where),
        verdict=member.get("verdict") or "",
        finding_count=len(_member_findings(member)),
        duration_ms=member.get("duration_ms"),
        cost_usd=_cost(member),
    )


DEFAULT_REVIEW_TYPES = ("", "default", "review", "general")


def _source_label(reviewer: Reviewer) -> str:
    """How roborev names this member in `source_labels`: its agent, plus a non-default review type."""
    if reviewer.review_type in DEFAULT_REVIEW_TYPES:
        return reviewer.harness
    return f"{reviewer.harness} ({reviewer.review_type})"


def _lines(finding: dict) -> tuple[int, int] | None:
    start, end = finding.get("start_line"), finding.get("end_line")
    if isinstance(start, int) and isinstance(end, int):
        return start, end
    return None


def _trace_own_severity(merged: dict, own_findings: list[dict]) -> str | None:
    """The severity the member itself gave this finding, if exactly one of its findings matches."""
    file = merged.get("file")
    same_file = [f for f in own_findings if f.get("file") == file]
    span = _lines(merged)
    if span is None:
        exact = [f for f in same_file if f.get("location") == merged.get("location")]
        return exact[0].get("severity") if len(exact) == 1 else None
    exact = [f for f in same_file if _lines(f) == span]
    if len(exact) == 1:
        return exact[0].get("severity")
    overlapping = [
        f for f in same_file if _lines(f) is not None and _lines(f)[0] <= span[1] and span[0] <= _lines(f)[1]
    ]
    if len(overlapping) == 1:
        return overlapping[0].get("severity")
    return None


def review_from_export(row: dict) -> Review | None:
    """Parse one row of `roborev export reviews`. Returns None when it cannot be scored."""
    uuid = _need(row, "review_id", "review")
    where = f"review {uuid}"
    document = row.get("document")
    if not _scorable(document):
        return None

    raw_findings = _need(document, "findings", where)
    members = row.get("subagents") or []
    is_panel = bool(members)
    voting = [m for m in members if not m.get("non_voting")]

    if is_panel:
        reviewers = tuple(_reviewer_from_member(m, where) for m in voting)
    else:
        reviewers = (
            Reviewer(
                name="",
                harness=_text(row, "agent", where),
                model=_model_name(row, where),
                review_type=_review_type(row, where),
                verdict=row.get("verdict") or "",
                finding_count=len(raw_findings),
                duration_ms=row.get("duration_ms"),
                cost_usd=_cost(row),
            ),
        )

    labels = document.get("source_labels") or []
    labels_match = (
        is_panel
        and len(labels) == len(reviewers)
        and all(label == _source_label(reviewer) for label, reviewer in zip(labels, reviewers))
    )

    findings = []
    for number, raw in enumerate(raw_findings, start=1):
        fwhere = f"{where} finding {number}"
        severity = _need(raw, "severity", fwhere)
        problem = _need(raw, "problem", fwhere)
        location = raw.get("location")

        if not is_panel:
            raised_by: tuple[int, ...] | None = (0,)
            own_severity: str | None = severity
        else:
            raised_by = None
            own_severity = None
            sources = raw.get("sources")
            if labels_match and isinstance(sources, list) and sources:
                indexes = [s - 1 for s in sources if isinstance(s, int) and not isinstance(s, bool)]
                if len(indexes) == len(sources) and all(0 <= i < len(reviewers) for i in indexes):
                    raised_by = tuple(dict.fromkeys(indexes))  # a repeated source is one reviewer
            if raised_by is not None and len(raised_by) == 1:
                own_severity = _trace_own_severity(raw, _member_findings(voting[raised_by[0]]))

        findings.append(
            Finding(
                number=number,
                severity=severity,
                own_severity=own_severity,
                kind=raw.get("kind"),
                topic=raw.get("topic"),
                confidence=raw.get("confidence"),
                location=location,
                problem=problem,
                raised_by=raised_by,
                fingerprint=fingerprint(severity, location, problem),
            )
        )

    return Review(
        uuid=uuid,
        project=row.get("project") or "",
        commit=row.get("commit_sha"),
        branch=row.get("branch"),
        completed_at=_text(row, "completed_at", where),
        closed=bool(row.get("closed")),
        reviewers=reviewers,
        non_voting=len(members) - len(voting),
        findings=tuple(findings),
    )


def review_to_json(review: Review) -> str:
    return json.dumps(asdict(review), sort_keys=True)


def review_from_json(text: str) -> Review:
    data = json.loads(text)
    reviewers = tuple(Reviewer(**r) for r in data.pop("reviewers"))
    findings = tuple(
        Finding(**{**f, "raised_by": None if f["raised_by"] is None else tuple(f["raised_by"])})
        for f in data.pop("findings")
    )
    return Review(reviewers=reviewers, findings=findings, **data)
