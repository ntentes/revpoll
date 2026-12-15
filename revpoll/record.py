"""Validation of what the agent passes to `revpoll record`."""

from __future__ import annotations

import json
from dataclasses import dataclass

VERDICTS = ("fix", "decline", "invalid", "ask")
FINAL = ("fix", "decline", "invalid")
IMPACTS = ("critical", "high", "medium", "low")
NEEDS_IMPACT = ("fix", "decline")
WHYS = ("wrong", "stale", "intentional")

IMPACT_HELP = """\
Impact: what would have happened if this had shipped unnoticed?
  critical  data loss, a security hole, or wrong results reaching users or decisions
  high      a real bug on a common path that someone would have hit
  medium    a real bug on an edge case or unusual input
  low       no wrong behaviour today: a robustness, maintainability, test or style gap"""


class RecordError(Exception):
    def __init__(self, problems: list[str]):
        super().__init__("; ".join(problems))
        self.problems = problems


@dataclass(frozen=True)
class Entry:
    finding: int
    verdict: str
    impact: str | None
    reason: str
    why: str | None = None


def _finding_number(value) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        text = value.strip()
        # ASCII digits only, and short: "²" passes isdigit() but is not a number int() accepts.
        if text.isascii() and text.isdigit() and len(text) <= 9:
            return int(text)
    return None


def _word(value) -> str | None:
    """A verdict or impact as the agent wrote it, lower-cased; None when absent or empty."""
    if value is None:
        return None
    text = str(value).strip().lower()
    return text or None


def parse_entries(text: str, finding_count: int) -> list[Entry]:
    """Turn the JSON the agent supplied into entries, or raise RecordError listing every problem."""
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise RecordError([f"input is not JSON: {exc.msg}"]) from exc
    if not isinstance(data, list) or not data:
        raise RecordError(["input must be a JSON array with one object per finding"])

    problems: list[str] = []
    entries: list[Entry] = []
    seen: set[int] = set()

    for position, item in enumerate(data, start=1):
        if not isinstance(item, dict):
            problems.append(f"entry {position}: must be an object")
            continue
        number = _finding_number(item.get("finding"))
        if number is None:
            problems.append(f"entry {position}: 'finding' must be a finding number")
            continue
        label = f"finding {number}"

        if number < 1 or number > finding_count:
            problems.append(f"{label} does not exist (this review has {finding_count})")
        if number in seen:
            problems.append(f"{label} appears more than once")
        seen.add(number)

        verdict = _word(item.get("verdict"))
        if verdict not in VERDICTS:
            problems.append(f"{label}: verdict must be one of {', '.join(VERDICTS)}")
            verdict = None

        impact = _word(item.get("impact"))
        if impact is not None and impact not in IMPACTS:
            problems.append(f"{label}: impact must be one of {', '.join(IMPACTS)}")
        elif verdict in NEEDS_IMPACT and impact is None:
            problems.append(f"{label}: impact is required for {verdict}")
        elif verdict is not None and verdict not in NEEDS_IMPACT and impact is not None:
            problems.append(f"{label}: impact is not allowed for {verdict}")

        why = _word(item.get("why"))
        if why is not None and why not in WHYS:
            problems.append(f"{label}: why must be one of {', '.join(WHYS)}")
        elif why is not None and verdict is not None and verdict != "invalid":
            problems.append(f"{label}: why is only for invalid")

        reason = " ".join(str(item.get("reason") or "").split())
        if not reason:
            problems.append(f"{label}: reason is required")

        if verdict is not None:
            entries.append(Entry(finding=number, verdict=verdict, impact=impact, reason=reason, why=why))

    if problems:
        raise RecordError(problems)
    return entries
