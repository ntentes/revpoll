"""The Claude Code PreToolUse hook: block closing a roborev review until its findings are recorded."""

from __future__ import annotations

import contextlib
import json
import os
import pathlib
import re
import shlex
import shutil
import stat
import sys
import tempfile
from dataclasses import dataclass
from typing import Callable

from .ops import PANEL_MEMBER, CheckResult
from .record import IMPACT_HELP

CLOSE_VERBS = ("close", "address", "resolve")
ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
HEREDOC = re.compile(r"(?<!<)<<(?!<)(-?)\s*(['\"]?)([A-Za-z_][A-Za-z0-9_.-]*)\2")
# Longest first, so ">>" is not read as ">" twice.
REDIRECTS = ("&>>", "<<<", "<<-", "&>", ">>", "<<", ">&", "<&", ">|", "<>", ">", "<")
SEPARATOR_CHARS = set("();<>|&")
# Punctuation that is quoted or escaped is an argument, not an operator. shlex forgets the
# quoting, so such characters are swapped for these stand-ins before it runs.
QUOTED_PUNCTUATION = {ord(c): 0xE000 + i for i, c in enumerate("();<>|&")}
# Words the shell allows in front of a command without changing which command runs.
PREFIX_WORDS = {"if", "then", "elif", "else", "while", "until", "do", "!", "{", "time", "command",
                "builtin", "exec", "nohup", "env", "sudo"}
TRUE_VALUES = {"1", "t", "true"}
OTHER_DAEMON = "it belongs to another roborev daemon"
AGENTS = ("claude-code", "codex", "copilot")
# Names the supported harnesses give their shell tool, compared without regard to case.
SHELL_TOOLS = {"bash", "powershell", "shell", "local_shell", "exec_command", "run_shell_command"}
# Programs whose `-c` argument is a script to run, as opposed to, say, `rg -c PATTERN`.
SHELL_PROGRAMS = {"sh", "bash", "zsh", "dash", "ksh", "fish"}


@dataclass(frozen=True)
class Close:
    job_id: int
    other_daemon: bool  # the command selected a daemon with --server or ROBOREV_DATA_DIR=


@dataclass(frozen=True)
class Decision:
    block: bool
    message: str  # block text for the agent, or a one-line warning, or ""


def _drop_heredoc_bodies(command: str) -> str:
    """Remove the text of here-documents: it is data, not commands."""
    kept: list[str] = []
    pending: list[tuple[str, bool]] = []  # (delimiter, strip leading tabs)
    for line in command.split("\n"):
        if pending:
            delimiter, strip_tabs = pending[0]
            candidate = line.lstrip("\t") if strip_tabs else line
            if candidate == delimiter:
                pending.pop(0)
            continue
        kept.append(line)
        pending = [(m.group(3), m.group(1) == "-") for m in HEREDOC.finditer(line)]
    return "\n".join(kept)


def _skip_word(text: str, i: int) -> int:
    """Index just past the shell word starting at i (quotes honoured)."""
    n = len(text)
    while i < n:
        c = text[i]
        if c in " \t\n;|&<>()":
            break
        if c == "\\" and i + 1 < n:
            i += 2
        elif c == "'":
            end = text.find("'", i + 1)
            i = n if end == -1 else end + 1
        elif c == '"':
            i += 1
            while i < n and text[i] != '"':
                i += 2 if text[i] == "\\" else 1
            i += 1
        else:
            i += 1
    return i


def _normalise(command: str) -> str:
    """Rewrite a command so that shlex can split it into simple commands.

    Outside quotes: redirections are removed, comments are removed, line continuations are
    joined, and newlines become `;`. shlex cannot do the redirection step itself: it drops the
    spacing that tells a file descriptor (`2>out`) from an argument (`205 > out`).
    """
    out: list[str] = []
    i, n = 0, len(command)
    quote = ""
    while i < n:
        c = command[i]
        if quote:
            out.append(c.translate(QUOTED_PUNCTUATION))
            if c == "\\" and quote == '"' and i + 1 < n:
                out.append(command[i + 1].translate(QUOTED_PUNCTUATION))
                i += 1
            elif c == quote:
                quote = ""
            i += 1
            continue
        if c in "'\"":
            quote = c
            out.append(c)
            i += 1
            continue
        if c == "\\" and i + 1 < n:
            if command[i + 1] == "\n":  # line continuation
                i += 2
                continue
            out.append("\\" + command[i + 1].translate(QUOTED_PUNCTUATION))
            i += 2
            continue
        if c == "\n":
            out.append(" ; ")
            i += 1
            continue
        if c == "#" and (not out or out[-1][-1] in " \t;|&("):
            end = command.find("\n", i)
            i = n if end == -1 else end
            continue
        operator = next((op for op in REDIRECTS if command.startswith(op, i)), None)
        if operator and not (operator in ("<", ">") and command.startswith("(", i + 1)):
            # A run of digits written directly against the operator is its file descriptor.
            digits = 0
            while digits < len(out) and out[-1 - digits].isdigit() and len(out[-1 - digits]) == 1:
                digits += 1
            before = out[-1 - digits] if digits < len(out) else " "
            if digits and before[-1] in " \t;|&(":
                del out[len(out) - digits :]
            i += len(operator)
            while i < n and command[i] in " \t":
                i += 1
            if i < n and command[i] == "&":  # the "&1" of ">&1" when written apart
                i += 1
            i = _skip_word(command, i)
            out.append(" ")
            continue
        out.append(c)
        i += 1
    return "".join(out)


def _simple_commands(command: str) -> list[list[str]]:
    lexer = shlex.shlex(_normalise(_drop_heredoc_bodies(command)), posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    lexer.commenters = ""
    commands: list[list[str]] = [[]]
    for token in lexer:
        if token and set(token) <= SEPARATOR_CHARS:
            commands.append([])
        else:
            commands[-1].append(token)
    return [c for c in commands if c]


def _close_in(words: list[str]) -> Close | None:
    other_daemon = False
    while words and (ASSIGNMENT.match(words[0]) or words[0] in PREFIX_WORDS):
        if words[0].startswith("ROBOREV_DATA_DIR="):
            other_daemon = True
        words = words[1:]
    if not words or os.path.basename(words[0]) != "roborev":
        return None

    positional: list[str] = []
    reopen = False
    args = iter(words[1:])
    for word in args:
        if word == "--server":
            other_daemon = True
            next(args, None)
        elif word.startswith("--server="):
            other_daemon = True
        elif word == "--reopen":
            reopen = True
        elif word.startswith("--reopen="):  # roborev takes the last value given
            reopen = word.split("=", 1)[1].lower() in TRUE_VALUES
        elif word in ("-h", "--help"):
            return None  # prints help; closes nothing
        elif word.startswith("-"):
            continue
        else:
            positional.append(word)

    if positional[:1] == ["job"]:
        positional = positional[1:]
    if len(positional) < 2 or positional[0] not in CLOSE_VERBS or reopen:
        return None
    job = positional[1]
    if not (job.isascii() and job.isdigit()):
        return None
    return Close(job_id=int(job), other_daemon=other_daemon)


def find_closes(command: str) -> list[Close]:
    """Every `roborev close|address|resolve <job>` the shell would run. Nothing on a parse error."""
    try:
        commands = _simple_commands(command)
    except ValueError:
        return []
    return [close for close in map(_close_in, commands) if close is not None]


def _block_text(job_id: int, result: CheckResult) -> str:
    numbers = ", ".join(str(n) for n in result.missing)
    subject = f"finding {numbers} has" if len(result.missing) == 1 else f"findings {numbers} have"
    lines = [f"revpoll: review {job_id} cannot be closed yet: {subject} no final verdict."]
    if result.note:
        lines.append(f"({result.note}.)")
    lines += [
        "Record them, then close again:",
        "",
        f"  revpoll record {job_id} <<'EOF'",
        '  [{"finding": N, "verdict": "fix|decline|invalid", "impact": "critical|high|medium|low", '
        '"reason": "one line"}]',
        "  EOF",
        "",
        "Verdicts: fix (the code changed), decline (true, not worth fixing now), invalid (wrong, stale "
        'or intentional). "ask" keeps the review open.',
        "Impact is for fix and decline only; omit it for invalid.",
        'For invalid, also give "why": wrong, stale or intentional.',
        IMPACT_HELP,
        f"Rate impact yourself; do not copy the reviewer's severity. `revpoll findings {job_id}` lists "
        "the numbered findings.",
    ]
    return "\n".join(lines)


def _one_line(text: str) -> str:
    return " ".join(str(text).split())


def _shell_command(payload) -> str | None:
    """The shell command in a pre-tool-use payload, whichever harness sent it.

    Claude Code and Codex send `tool_name` and `tool_input`; Copilot CLI sends `toolName` and
    `toolArgs`, the latter as a JSON string. Anything that is not a shell call gives None.
    """
    if not isinstance(payload, dict):
        return None
    tool = payload.get("tool_name", payload.get("toolName"))
    if not isinstance(tool, str) or tool.lower() not in SHELL_TOOLS:
        return None
    arguments = payload.get("tool_input", payload.get("toolArgs"))
    if isinstance(arguments, str):
        try:
            arguments = json.loads(arguments)
        except json.JSONDecodeError:
            return None
    if not isinstance(arguments, dict):
        return None
    command = arguments.get("command")
    if isinstance(command, list) and command and all(isinstance(word, str) for word in command):
        # An argv such as ["bash", "-lc", "<script>"]: the script is what runs.
        if (len(command) >= 3 and command[1] in ("-c", "-lc")
                and os.path.basename(command[0]) in SHELL_PROGRAMS):
            return command[2]
        return shlex.join(command)
    return command if isinstance(command, str) else None


def decide(payload, check_job: Callable[[int], CheckResult], enforce: bool = True) -> Decision:
    """Whether to block this tool call. Anything unexpected lets the call through with a warning."""
    if not enforce:
        return Decision(False, "")
    try:
        command = _shell_command(payload)
        if command is None:
            return Decision(False, "")

        blocks: list[str] = []
        warnings: list[str] = []
        for close in find_closes(command):
            if close.other_daemon:
                # Job ids are per daemon: checking ours would judge an unrelated review.
                warnings.append(f"revpoll: review {close.job_id} not checked ({OTHER_DAEMON})")
                continue
            try:
                result = check_job(close.job_id)
            except Exception as exc:  # noqa: BLE001 - this close fails open; any other block still stands
                warnings.append(f"revpoll: review {close.job_id} not checked ({_one_line(exc)})")
                continue
            if result.status == "missing":
                blocks.append(_block_text(close.job_id, result))
            elif result.status == "skip" and result.note != PANEL_MEMBER:
                warnings.append(f"revpoll: review {close.job_id} not checked ({result.note})")
        if blocks:
            return Decision(True, "\n\n".join(blocks))
        return Decision(False, _one_line("; ".join(warnings)))
    except Exception as exc:  # noqa: BLE001 - a broken scoreboard must never block the user's work
        return Decision(False, f"revpoll: check skipped ({_one_line(exc)})")


def run_hook(stdin, stdout, stderr, check_job: Callable[[int], CheckResult], enforce: bool,
             warning: str | None = None, agent: str = "claude-code") -> int:
    """Answer one pre-tool-use event in the way the named harness expects.

    Claude Code and Codex: exit code 2 blocks the call and gives stderr to the agent; a warning
    goes to the user as `systemMessage` on stdout. Copilot CLI: a block is exit 0 with a deny
    decision on stdout, and stdout stays empty otherwise.

    Every path except a deliberate block returns 0. Copilot CLI denies the call when its hook
    fails, so an accidental non-zero exit here would stop the user's shell commands.
    """
    try:
        try:
            payload = json.loads(stdin.read())
        except Exception:  # noqa: BLE001 - an unreadable payload is not ours to judge
            payload = None
        decision = decide(payload, check_job, enforce)
        if decision.block:
            if agent == "copilot":
                reply = {"permissionDecision": "deny", "permissionDecisionReason": decision.message}
                stdout.write(json.dumps(reply) + "\n")
                return 0
            stderr.write(decision.message + "\n")
            return 2
        notes = [n for n in (f"revpoll: {warning}" if warning else "", decision.message) if n]
        if notes and agent == "copilot":
            stderr.write("; ".join(notes) + "\n")
        elif notes:
            stdout.write(json.dumps({"systemMessage": "; ".join(notes)}) + "\n")
        return 0
    except Exception:  # noqa: BLE001 - never fail the hook itself
        return 0


# installing the hook into each harness's own config

BACKUP_SUFFIX = ".revpoll-backup"
# No harness lets a hook carry a name. Claude Code and Codex accept a message shown while the
# hook runs, which is the one place to say whose hook this is; Copilot CLI has no such field,
# and its hook is identified by its file, revpoll.json.
HOOK_LABEL = "revpoll: checking roborev review verdicts"


@dataclass(frozen=True)
class _Profile:
    """Where a harness keeps its hooks and what one entry looks like there."""

    event: str  # the pre-tool-use event's key
    nested: bool  # True: an entry holds a "hooks" list; False: the entry is the hook itself
    command_key: str
    matcher: str
    extra: tuple[tuple[str, int | str], ...] = ()
    base: tuple[tuple[str, int], ...] = ()  # top-level keys a new file starts with
    note: str = ""
    delete_when_empty: bool = False  # the file is revpoll's own


_PROFILES = {
    "claude-code": _Profile(
        event="PreToolUse", nested=True, command_key="command", matcher="Bash",
        extra=(("statusMessage", HOOK_LABEL),),
    ),
    "codex": _Profile(
        event="PreToolUse", nested=True, command_key="command", matcher="^Bash$",
        extra=(("timeout", 30), ("statusMessage", HOOK_LABEL)),
        note="Codex asks you to review and trust a new hook: run /hooks in Codex.",
    ),
    "copilot": _Profile(
        event="preToolUse", nested=False, command_key="bash", matcher="bash", extra=(("timeoutSec", 30),),
        base=(("version", 1),), delete_when_empty=True,
    ),
}


def default_settings_path(agent: str = "claude-code") -> pathlib.Path:
    home = pathlib.Path.home()
    if agent == "codex":
        return pathlib.Path(os.environ.get("CODEX_HOME") or home / ".codex") / "hooks.json"
    if agent == "copilot":
        return pathlib.Path(os.environ.get("COPILOT_HOME") or home / ".copilot") / "hooks" / "revpoll.json"
    return home / ".claude" / "settings.json"


def hook_command(agent: str = "claude-code") -> str:
    """The command the harness should run: this installation of revpoll, by absolute path."""
    found = shutil.which("revpoll")
    base = f"{shlex.quote(os.path.abspath(found))} hook" if found else f"{shlex.quote(sys.executable)} -m revpoll hook"
    return base if agent == "claude-code" else f"{base} --agent {agent}"


def _is_ours(hook, command_key: str) -> bool:
    """True for the command forms `hook_command` writes, and nothing else."""
    if not isinstance(hook, dict):
        return False
    try:
        words = shlex.split(str(hook.get(command_key, "")))
    except ValueError:
        return False
    if len(words) >= 2 and words[-2] == "--agent":
        words = words[:-2]
    if len(words) == 2:
        return os.path.basename(words[0]) == "revpoll" and words[1] == "hook"
    if len(words) != 4 or words[1:] != ["-m", "revpoll", "hook"]:
        return False
    # The launcher must be a Python: this interpreter, or one named like CPython or PyPy.
    launcher = os.path.basename(words[0]).lower()
    return words[0] == sys.executable or launcher.startswith(("python", "pypy"))


def _load_settings_file(path: pathlib.Path, event: str) -> tuple[dict, bool]:
    """The config as a dict, and whether the file existed. Raises ValueError if it cannot be used."""
    try:
        text = path.read_text()
    except FileNotFoundError:
        return {}, False
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"{path} is not valid JSON ({exc.msg}); left untouched") from exc
    if not isinstance(data, dict):
        raise ValueError(f"{path} does not hold a JSON object; left untouched")
    hooks = data.get("hooks", {})
    if not isinstance(hooks, dict) or not isinstance(hooks.get(event, []), list):
        raise ValueError(f"{path} has a `hooks` section in a shape revpoll does not know; left untouched")
    return data, True


def _save_settings_file(path: pathlib.Path, data: dict, existed: bool) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    mode = stat.S_IMODE(path.stat().st_mode) if existed else None
    backup = path.with_name(path.name + BACKUP_SUFFIX)
    if existed and not backup.exists():
        # Settings can hold credentials: the copy is created private, then given the original's mode.
        descriptor = os.open(backup, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "wb") as copy:
            copy.write(path.read_bytes())
        os.chmod(backup, mode)
    # Write beside the target and rename, so a crash never leaves half a settings file.
    handle, temp_name = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(handle, "w") as temp:
            temp.write(json.dumps(data, indent=2) + "\n")
        if mode is not None:
            os.chmod(temp_name, mode)
        os.replace(temp_name, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(temp_name)
        raise


def _own_hooks(entry, profile: _Profile) -> list[dict]:
    """The hook dicts inside one entry that are revpoll's."""
    if not isinstance(entry, dict):
        return []
    candidates = entry.get("hooks", []) if profile.nested else [entry]
    if not isinstance(candidates, list):
        return []
    return [hook for hook in candidates if _is_ours(hook, profile.command_key)]


def install_hook(settings_path: pathlib.Path, command: str, agent: str = "claude-code") -> str:
    profile = _PROFILES[agent]
    settings_path = pathlib.Path(settings_path)
    data, existed = _load_settings_file(settings_path, profile.event)
    for key, value in profile.base:
        data.setdefault(key, value)
    entries = data.setdefault("hooks", {}).setdefault(profile.event, [])
    updated = False
    for entry in entries:
        for hook in _own_hooks(entry, profile):
            hook[profile.command_key] = command
            # An entry installed by an older revpoll gains what it lacks, such as the label.
            # Values already there, such as a timeout the user changed, are left alone.
            for key, value in profile.extra:
                hook.setdefault(key, value)
            updated = True
    if not updated:
        hook = {"type": "command", profile.command_key: command, **dict(profile.extra)}
        if profile.nested:
            entries.append({"matcher": profile.matcher, "hooks": [hook]})
        else:
            entries.append({**hook, "matcher": profile.matcher})
    _save_settings_file(settings_path, data, existed)
    message = f"revpoll hook {'updated' if updated else 'installed'} in {settings_path}"
    return f"{message}\n{profile.note}" if profile.note else message


def uninstall_hook(settings_path: pathlib.Path, agent: str = "claude-code") -> str:
    profile = _PROFILES[agent]
    settings_path = pathlib.Path(settings_path)
    data, existed = _load_settings_file(settings_path, profile.event)
    entries = data.get("hooks", {}).get(profile.event, [])
    removed = False
    kept_entries = []
    for entry in entries:
        ours = _own_hooks(entry, profile)
        if not ours:
            kept_entries.append(entry)
            continue
        removed = True
        if profile.nested:
            remaining = [h for h in entry["hooks"] if not _is_ours(h, profile.command_key)]
            if remaining:
                kept_entries.append({**entry, "hooks": remaining})
    if not removed:
        return f"revpoll hook is not installed in {settings_path}"
    if kept_entries:
        data["hooks"][profile.event] = kept_entries
    else:
        del data["hooks"][profile.event]
        if not data["hooks"]:
            del data["hooks"]
    if profile.delete_when_empty and data == dict(profile.base):
        settings_path.unlink()
        backup = settings_path.with_name(settings_path.name + BACKUP_SUFFIX)
        backup.unlink(missing_ok=True)
    else:
        _save_settings_file(settings_path, data, existed)
    return f"revpoll hook removed from {settings_path}"
