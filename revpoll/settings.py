"""User settings: enforcement, the low-sample threshold, and model aliases."""

from __future__ import annotations

import json
import os
import pathlib
from dataclasses import dataclass, field

# How invalid verdicts recorded without "why" are grouped, by words in their reason.
DEFAULT_REASON_GROUPS: dict[str, list[str]] = {
    "stale": ["stale", "already fixed"],
    "intentional": ["intentional", "by design"],
}


def _default_groups() -> dict[str, list[str]]:
    return {k: list(v) for k, v in DEFAULT_REASON_GROUPS.items()}


@dataclass(frozen=True)
class Settings:
    enforce: bool = True
    min_samples: int = 20
    # chosen name -> spellings; a spelling is a string (any harness) or {"harness", "model"}
    model_aliases: dict[str, list] = field(default_factory=dict)
    invalid_reason_groups: dict[str, list[str]] = field(default_factory=_default_groups)


def settings_path() -> pathlib.Path:
    override = os.environ.get("REVPOLL_SETTINGS")
    if override:
        return pathlib.Path(override).expanduser()
    return pathlib.Path.home() / ".revpoll" / "settings.json"


def _describe(entry) -> str:
    if isinstance(entry, dict):
        return f"{entry.get('harness')}:{entry.get('model')}"
    return str(entry)


def _clean_aliases(raw, problems: list[str]) -> dict[str, list]:
    """Drop malformed entries and entries that point one spelling at two chosen names."""
    if not isinstance(raw, dict):
        problems.append("model_aliases must be an object; ignored")
        return {}

    def scope_key(entry):
        # Plain spellings and harness-specific ones are separate scopes: they may coexist.
        if isinstance(entry, str):
            return ("plain", entry)
        return ("harness", entry["harness"], entry["model"])

    well_formed: dict[str, list] = {}
    owners: dict[tuple, set[str]] = {}
    for chosen, entries in raw.items():
        if not isinstance(entries, list):
            problems.append(f"model_aliases[{chosen!r}] must be a list; ignored")
            continue
        kept = []
        for entry in entries:
            is_plain = isinstance(entry, str) and entry
            is_scoped = (
                isinstance(entry, dict)
                and isinstance(entry.get("harness"), str)
                and isinstance(entry.get("model"), str)
            )
            if not (is_plain or is_scoped):
                problems.append(f"model_aliases[{chosen!r}] has a malformed entry {entry!r}; ignored")
                continue
            kept.append(entry)
            owners.setdefault(scope_key(entry), set()).add(chosen)
        well_formed[chosen] = kept

    cleaned: dict[str, list] = {}
    reported: set[tuple] = set()
    for chosen, entries in well_formed.items():
        kept = []
        for entry in entries:
            key = scope_key(entry)
            if len(owners[key]) > 1:
                if key not in reported:
                    reported.add(key)
                    names = ", ".join(sorted(owners[key]))
                    problems.append(f"alias {_describe(entry)!r} is listed under {names}; ignored")
                continue
            kept.append(entry)
        if kept:
            cleaned[chosen] = kept
    return cleaned


def _clean_reason_groups(raw, problems: list[str]) -> dict[str, list[str]]:
    """Each group given replaces its default; malformed groups fall back to the default."""
    groups = _default_groups()
    if raw is None:
        return groups
    if not isinstance(raw, dict):
        problems.append("invalid_reason_groups must be an object; using the defaults")
        return groups
    for name, terms in raw.items():
        if name not in groups:
            problems.append(f"invalid_reason_groups[{name!r}]: only 'stale' and 'intentional' can be set; ignored")
            continue
        if not isinstance(terms, list):
            problems.append(f"invalid_reason_groups[{name!r}] must be a list of words; using the default")
            continue
        kept = [t.strip() for t in terms if isinstance(t, str) and t.strip()]
        if len(kept) != len(terms):
            problems.append(f"invalid_reason_groups[{name!r}] has entries that are not words; ignored them")
        groups[name] = kept
    return groups


def load_settings_from(text: str | None) -> tuple[Settings, str | None]:
    """Settings from the file's text (None when the file is absent), and a warning if any."""
    if text is None:
        return Settings(), None
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        return Settings(), f"settings file is not valid JSON ({exc.msg}); using defaults"
    if not isinstance(data, dict):
        return Settings(), "settings file must hold a JSON object; using defaults"

    problems: list[str] = []
    enforce = data.get("enforce", True)
    if not isinstance(enforce, bool):
        problems.append("enforce must be true or false; using true")
        enforce = True
    min_samples = data.get("min_samples", 20)
    if isinstance(min_samples, bool) or not isinstance(min_samples, int) or min_samples < 0:
        problems.append("min_samples must be a whole number; using 20")
        min_samples = 20
    aliases = _clean_aliases(data.get("model_aliases", {}), problems)
    reason_groups = _clean_reason_groups(data.get("invalid_reason_groups"), problems)

    warning = ("settings: " + "; ".join(problems)) if problems else None
    return Settings(enforce=enforce, min_samples=min_samples, model_aliases=aliases,
                    invalid_reason_groups=reason_groups), warning


def load_settings() -> tuple[Settings, str | None]:
    path = settings_path()
    try:
        text = path.read_text()
    except FileNotFoundError:
        text = None
    except (OSError, UnicodeDecodeError) as exc:
        return Settings(), f"settings file {path} could not be read ({exc}); using defaults"
    return load_settings_from(text)
