"""Command line for revpoll: argument parsing and exit codes."""

from __future__ import annotations

import argparse
import contextlib
import os
import pathlib
import sqlite3
import sys
import tempfile
import time
from datetime import datetime

from . import compare, hook, ops, report
from .ledger import EARLIER, NEW, SCORING_STARTED, Ledger, default_ledger_path, utc_now
from .record import IMPACT_HELP, RecordError
from .roborev import HOOK_BUDGET_SECONDS, HOOK_TIMEOUT_SECONDS, Roborev, RoborevError
from .settings import Settings, load_settings

OK, INCOMPLETE, FAILED = 0, 1, 3
HOOK_LEDGER_WAIT_SECONDS = 3  # per wait on a ledger another session has locked
HOOK_DEADLINE_SECONDS = 20  # the whole hook invocation; harnesses allow about 30
_clock = time.monotonic

RECORD_HELP = f"""\
Record a verdict for each finding of a review. Reads a JSON array on stdin:

  revpoll record 205 <<'EOF'
  [{{"finding": 1, "verdict": "fix", "impact": "high", "reason": "one line"}},
   {{"finding": 2, "verdict": "invalid", "why": "stale", "reason": "one line"}}]
  EOF

Verdicts: fix (the code changed), decline (true, not worth fixing now),
invalid (wrong, stale or intentional), ask (keeps the review open).
Impact is required for fix and decline, and not allowed for invalid or ask.
For invalid, also give "why": wrong (the reviewer misread or was mistaken),
stale (already fixed, or about code that has changed) or intentional (a
deliberate choice or a settled decision).

{IMPACT_HELP}

Rate impact yourself; do not copy the reviewer's severity.
"""


def _first_line(text: str, limit: int = 100) -> str:
    line = text.strip().splitlines()[0] if text.strip() else ""
    return line if len(line) <= limit else line[: limit - 1] + "…"


def _numbers(values) -> str:
    return ", ".join(str(v) for v in values)


def _cmd_findings(args, ledger, roborev, stdin, out, err) -> int:
    # `record` refreshes before it binds numbers to findings, so the numbers shown here must
    # come from an equally fresh copy; if roborev cannot be reached, show nothing.
    ops.sync(ledger, roborev)
    try:
        review = ops.resolve(args.target, ledger, roborev, refresh=False)
    except ops.NotScorable as exc:
        print(f"review {args.target} has nothing to record ({exc})", file=out)
        return OK
    for f in review.findings:
        print(f"{f.number:>3}  {f.severity:<8}  {f.location or '-'}  {_first_line(f.problem)}", file=out)
    return OK


def _report_check(job: int, result: ops.CheckResult, out) -> int:
    if result.status == "skip":
        print(f"review {job} not checked ({result.note})", file=out)
        return OK
    if result.status == "complete":
        print(f"review {job}: all {result.total} findings have a final verdict", file=out)
        return OK
    print(f"review {job}: still missing: {_numbers(result.missing)}", file=out)
    if result.note:
        print(f"review {job}: {result.note}", file=out)
    return INCOMPLETE


def _cmd_check(args, ledger, roborev, stdin, out, err) -> int:
    return _report_check(args.target, ops.check(args.target, ledger, roborev), out)


def _cmd_pending(args, ledger, roborev, stdin, out, err) -> int:
    _refresh(ledger, roborev, err)
    skipped = ops.unread_notes(ledger, project=args.repo)
    found = ops.pending(ledger, project=args.repo, include_open=args.all)

    def report_skipped():
        # A review revpoll cannot read may well be pending: never let it pass unmentioned.
        if skipped:
            noun = "review" if len(skipped) == 1 else "reviews"
            print(f"\n{len(skipped)} {noun} could not be read and may also be pending:", file=out)
            for line in skipped:
                print(f"  {line}", file=out)

    if not found:
        # Say what was looked at: reviews from before the baseline are left out, not judged.
        scope = f"reviews {'of ' + args.repo + ' ' if args.repo else ''}completed since {ops.baseline(ledger)}"
        if skipped:
            print(f"Nothing pending among {scope} that revpoll could read.", file=out)
        else:
            print(f"Nothing pending among {scope}: each closed one has a final verdict for every "
                  "finding.", file=out)
        report_skipped()
        return OK
    noun = "review has" if len(found) == 1 else "reviews have"
    print(f"{len(found)} {noun} findings without a final verdict:", file=out)
    for item in found:
        review = item.review
        short = review.uuid[:8]
        # Commands name the review by its whole id. A short prefix can match more than one
        # review, and a job number belongs to one roborev daemon, so it is shown only as a hint.
        target = f"--review {review.uuid}"
        hint = f"  job {item.job_id}" if item.job_id is not None else ""
        lineup = " + ".join(report.labels_for(review, aliases=args.settings.model_aliases))
        print("", file=out)
        print(
            f"  {short}  {review.project or '-'}  {(review.commit or '-')[:7]}  {review.completed_at[:10]}  "
            f"{'closed' if review.closed else 'open'}  {len(item.missing)} of {len(review.findings)} "
            f"findings unjudged  ({lineup}){hint}",
            file=out,
        )
        print(f"      revpoll findings {target}", file=out)
        print(f"      revpoll record {target} <<'EOF' ... EOF", file=out)
    print("", file=out)
    print("`revpoll record --help` shows the input format and the impact scale.", file=out)
    report_skipped()
    return OK


def _cmd_record(args, ledger, roborev, stdin, out, err) -> int:
    try:
        result = ops.record(args.target, stdin.read(), ledger, roborev)
    except RecordError as exc:
        print(f"revpoll: nothing recorded for review {args.target}:", file=err)
        for problem in exc.problems:
            print(f"  {problem}", file=err)
        return INCOMPLETE
    except ops.NotScorable as exc:
        print(f"revpoll: review {args.target} cannot be recorded ({exc})", file=err)
        return INCOMPLETE
    return _report_check(args.target, result, out)


def _refresh(ledger, roborev, err) -> list[str]:
    """Sync before reading. A failed sync is a warning: the ledger still answers."""
    try:
        return ops.sync(ledger, roborev).skipped
    except RoborevError as exc:
        print(f"revpoll: could not refresh from roborev ({exc}); showing what the ledger holds", file=err)
        return ops.unread_notes(ledger)


def _date(text: str) -> str:
    # Return the padded form: the ledger compares dates as text, where "2026-2-01" sorts wrongly.
    return datetime.strptime(text, "%Y-%m-%d").strftime("%Y-%m-%d")


class _Unresolvable(OSError):
    def __init__(self, which):
        super().__init__(which)
        self.which = which


def _resolve(path, which):
    try:
        resolved = pathlib.Path(path).resolve()
        try:
            os.stat(resolved)  # newer Pythons leave a symlink loop unresolved instead of raising
        except FileNotFoundError:
            pass
        return resolved
    except (RuntimeError, OSError):
        raise _Unresolvable(which) from None


def _same_file(html, other) -> bool:
    """True when both names reach the same file: hard links and symlinks included."""
    target = _resolve(html, "html")
    guarded = _resolve(other, "other")
    if target.exists() and guarded.exists():
        return os.path.samefile(target, guarded)
    return target == guarded


def _write_atomically(target: pathlib.Path, text: str) -> None:
    """Write beside the target, then rename: a failed write never leaves half a page or a temp file."""
    if target.exists():
        mode = target.stat().st_mode & 0o777
    else:
        umask = os.umask(0)
        os.umask(umask)
        mode = 0o666 & ~umask
    tmp = tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=target.parent, delete=False)
    name = tmp.name
    try:
        tmp.write(text)
        tmp.flush()
        tmp.close()
        os.chmod(name, mode)  # not the temp file's 0600
        os.replace(name, target)
    except BaseException:
        try:
            tmp.close()
        except OSError:
            pass
        try:
            os.unlink(name)
        except OSError:
            pass
        raise


def _cmd_compare(args, ledger, roborev, stdin, out, err) -> int:
    if args.details and (args.json or args.html):
        print("revpoll: --details prints finding text and cannot be combined with --json or --html", file=err)
        return INCOMPLETE
    if args.notes and not args.html:
        print("revpoll: --notes needs --html", file=err)
        return INCOMPLETE
    if args.repo is not None and not args.repo.strip():
        print("revpoll: --repo needs a project name", file=err)
        return INCOMPLETE
    for option in ("html", "notes", "since", "until"):
        value = getattr(args, option)
        if value is not None and not value.strip():
            print(f"revpoll: --{option} needs a value", file=err)
            return INCOMPLETE
    try:
        since = _date(args.since) if args.since else None
        until = _date(args.until) if args.until else None
    except ValueError:
        print("revpoll: --since and --until take a date as YYYY-MM-DD", file=err)
        return INCOMPLETE
    if args.html:
        try:
            target = _resolve(args.html, "html")
        except _Unresolvable:
            print(f"revpoll: cannot resolve {args.html}", file=err)
            return INCOMPLETE
        if target.is_dir():
            print(f"revpoll: --html needs a file, and {args.html} is a folder", file=err)
            return INCOMPLETE
        if not target.parent.is_dir():
            print(f"revpoll: the folder for {args.html} does not exist", file=err)
            return INCOMPLETE
        if not os.access(target.parent, os.W_OK):
            print(f"revpoll: the folder for {args.html} is not writable", file=err)
            return INCOMPLETE
        for guarded in (args.notes, getattr(ledger, "path", None)):
            if not guarded:
                continue
            try:
                same = _same_file(args.html, guarded)
            except (RuntimeError, OSError) as exc:
                bad = args.html if isinstance(exc, _Unresolvable) and exc.which == "html" else guarded
                print(f"revpoll: cannot resolve {bad}", file=err)
                return INCOMPLETE
            if same:
                print(f"revpoll: --html would overwrite {guarded}; choose another path", file=err)
                return INCOMPLETE
    notes = None
    if args.notes:
        try:
            notes = compare.load_notes(pathlib.Path(args.notes).read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, compare.NotesError) as exc:
            print(f"revpoll: notes file {args.notes}: {exc}", file=err)
            return INCOMPLETE
    try:
        ops.sync(ledger, roborev)
    except RoborevError as exc:
        if args.json or args.html:
            # A snapshot is published: never write one from data that could not be refreshed.
            print(f"revpoll: could not refresh from roborev ({exc}); no snapshot written", file=err)
            return FAILED
        print(f"revpoll: could not refresh from roborev ({exc}); showing what the ledger holds", file=err)
    unreadable = len(ops.unread_notes(ledger, project=args.repo, since=since, until=until))
    result = compare.build(
        ops.scored_reviews(ledger, since=since, until=until, project=args.repo),
        ledger.latest_verdicts(),
        aliases=args.settings.model_aliases,
        reason_groups=args.settings.invalid_reason_groups,
    )
    if args.lineup:
        wanted = [tuple(sorted(pair)) for pair in args.lineup]
        available = [p.lineup for p in result.pairs]
        unknown = [w for w in wanted if w not in available]
        if unknown:
            names = "; ".join(" and ".join(repr(x) for x in p) for p in available) or "none"
            print(f"revpoll: no two-model line-up of {unknown[0][0]!r} and {unknown[0][1]!r} in these reviews; "
                  f"available: {names}", file=err)
            return INCOMPLETE
        result = compare.select(result, wanted)
    scored_from = ops.baseline(ledger)
    if args.details:
        out.write(compare.render_details(result))
    elif args.json:
        out.write(compare.render_json(result, unreadable, scored_from))
    elif args.html:
        page = compare.render_html(result, unreadable, scored_from, snapshot_at=utc_now(), notes=notes)
        try:
            _write_atomically(pathlib.Path(args.html).resolve(), page)
        except OSError as exc:
            print(f"revpoll: could not write {args.html} ({exc})", file=err)
            return INCOMPLETE
        for problem in compare.notes_problems(result, notes):
            print(f"revpoll: {problem}", file=err)
        print(f"wrote {args.html}", file=out)
    else:
        out.write(compare.render_text(result, unreadable, scored_from))
    return OK


def _cmd_report(args, ledger, roborev, stdin, out, err) -> int:
    try:
        since = _date(args.since) if args.since else None
        until = _date(args.until) if args.until else None
    except ValueError:
        print("revpoll: --since and --until take a date as YYYY-MM-DD", file=err)
        return INCOMPLETE
    skipped = _refresh(ledger, roborev, err)
    tables = report.build(
        ops.scored_reviews(ledger, since=since, until=until, project=args.repo),
        ledger.latest_verdicts(),
        by_harness=args.by_harness,
        min_samples=args.settings.min_samples,
        aliases=args.settings.model_aliases,
    )
    render = report.render_json if args.json else report.render_text
    out.write(render(tables, skipped, scored_from=ops.baseline(ledger)))
    return OK


def _cmd_baseline(args, ledger, roborev, stdin, out, err) -> int:
    if args.when is not None:
        try:
            ops.set_baseline(ledger, args.when)
        except ValueError as exc:
            print(f"revpoll: {exc}", file=err)
            return INCOMPLETE
    count = len(ops.scored_reviews(ledger))
    scored = "1 review in the ledger is scored" if count == 1 else f"{count} reviews in the ledger are scored"
    # Both are read here and the date in force derived from them, so that what is said about the
    # cutoff is true of the cutoff, whatever another session changes meanwhile.
    stored, cutoff = ledger.get_meta(SCORING_STARTED) or "", ledger.get_meta(ops.SCORED_SINCE) or ""
    print(f"Scoring reviews completed since {max(stored, cutoff)}.", file=out)
    if stored < cutoff:
        # Otherwise a baseline set earlier than the cutoff looks as if it was ignored.
        print(f"The baseline is set to {stored}, but the ledger's cutoff for pre-v0.75 reviews ({cutoff}) "
              "is later and is the one in force.", file=out)
    print(f"{scored}; older ones count only if verdicts were recorded for them.", file=out)
    return OK


def _cmd_models(args, ledger, roborev, stdin, out, err) -> int:
    _refresh(ledger, roborev, err)
    seen = report.list_models(ops.scored_reviews(ledger), args.settings.model_aliases)
    if not seen:
        print("No scored reviews yet.", file=out)
        return OK
    rows = [["Harness", "Reported as", "Counted as", "Reviews", "Review type"]]
    rows += [[m.harness, m.reported, m.chosen, str(m.reviews), m.review_type] for m in seen]
    widths = [max(len(r[i]) for r in rows) for i in range(len(rows[0]))]
    for r in rows:
        print("  ".join(cell.ljust(widths[i]) for i, cell in enumerate(r)).rstrip(), file=out)
    return OK


def _run_hook(args, ledger, roborev, stdin, out, err, warning) -> int:
    """The PreToolUse hook. The ledger is opened only when a close command is being checked,
    and any failure to open it is the hook's to report: it must let the close through."""

    # A hook must answer well inside its harness's own limit (about 30 seconds), however many
    # roborev calls and ledger waits a check needs. So: one time budget for all roborev calls in
    # this invocation, and short waits on a ledger that another session has locked.
    client = roborev or Roborev(timeout=HOOK_TIMEOUT_SECONDS, budget=HOOK_BUDGET_SECONDS)
    deadline = _clock() + HOOK_DEADLINE_SECONDS
    opened: list[Ledger] = []  # the hook's own ledger, opened on the first close and reused
    open_failure: list[Exception] = []  # or why it could not be opened, so it is tried only once

    def check_job(job_id: int) -> ops.CheckResult:
        # One overall limit for the invocation: past it, the remaining closes fail open.
        if _clock() > deadline:
            raise TimeoutError(f"revpoll ran out of time ({HOOK_DEADLINE_SECONDS}s) before checking this review")
        if open_failure:
            raise open_failure[0]
        if ledger is None and not opened:
            try:
                opened.append(Ledger(default_ledger_path(), busy_timeout=HOOK_LEDGER_WAIT_SECONDS,
                                     init_wait=HOOK_LEDGER_WAIT_SECONDS, convert_wait=1))
            except Exception as exc:  # noqa: BLE001 - remembered: every retry could wait on the same lock
                open_failure.append(exc)
                raise
        return ops.check(job_id, ledger or opened[0], client)

    agent = args.agent
    if agent not in hook.AGENTS:
        unknown = f"unknown --agent {agent!r}; answering as claude-code"
        warning = f"{warning}; {unknown}" if warning else unknown
        agent = "claude-code"
    try:
        return hook.run_hook(stdin, out, err, check_job, args.settings.enforce, warning=warning, agent=agent)
    finally:
        for own in opened:
            own.close()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="revpoll",
        description="Scoreboard of which roborev reviewer models produce findings worth acting on.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    def targeted(command):
        command.add_argument("job", type=int, nargs="?", help="roborev job number of the review")
        command.add_argument("--review", metavar="ID",
                             help="review id from `revpoll pending` (or a unique prefix), instead of a job number")

    findings = sub.add_parser("findings", help="list a review's findings, numbered")
    targeted(findings)
    findings.set_defaults(run=_cmd_findings)

    record = sub.add_parser(
        "record",
        help="record a verdict and impact for each finding",
        description=RECORD_HELP,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    targeted(record)
    record.set_defaults(run=_cmd_record)

    check = sub.add_parser("check", help="exit 0 when every finding has a final verdict")
    targeted(check)
    check.set_defaults(run=_cmd_check)

    pend = sub.add_parser("pending", help="list closed reviews whose findings were never recorded")
    pend.add_argument("--all", action="store_true", help="also list reviews that are still open")
    pend.add_argument("--repo", help="only reviews of this project (roborev's project name)")
    pend.set_defaults(run=_cmd_pending)

    rep = sub.add_parser("report", help="print the scoreboard, one table per line-up")
    rep.add_argument("--since", help="only reviews completed on or after this date (YYYY-MM-DD)")
    rep.add_argument("--until", help="only reviews completed before this date (YYYY-MM-DD)")
    rep.add_argument("--repo", help="only reviews of this project (roborev's project name)")
    rep.add_argument("--by-harness", action="store_true",
                     help="separate tables for the same model through different harnesses")
    rep.add_argument("--json", action="store_true", help="print JSON instead of text")
    rep.set_defaults(run=_cmd_report)

    cmp = sub.add_parser("compare", help="compare two models that reviewed the same commits")
    cmp.add_argument("--since", help="only reviews completed on or after this date (YYYY-MM-DD)")
    cmp.add_argument("--until", help="only reviews completed before this date (YYYY-MM-DD)")
    cmp.add_argument("--repo", help="only reviews of this project (roborev's project name)")
    cmp.add_argument("--lineup", action="append", nargs=2, metavar=("MODEL", "MODEL"),
                     help="only the line-up of these two models, as `report` labels them (repeatable)")
    fmt = cmp.add_mutually_exclusive_group()
    fmt.add_argument("--json", action="store_true", help="print counts as JSON")
    fmt.add_argument("--html", metavar="FILE", help="write a self-contained HTML page")
    cmp.add_argument("--notes", metavar="FILE", help="with --html: hand-written notes (JSON) to include")
    cmp.add_argument("--details", action="store_true",
                     help="print, here only, the fixed critical or high findings only one model raised")
    cmp.set_defaults(run=_cmd_compare)

    base = sub.add_parser(
        "baseline",
        help="show or move the moment scoring starts",
        description="Reviews completed before the baseline are left out of the scoreboard and of "
                    "`pending`, unless verdicts were recorded for them. It is set when revpoll is first "
                    "used on a machine. With no argument, shows it.",
    )
    base.add_argument("when", nargs="?", help='"now", a date (YYYY-MM-DD) or a UTC time (YYYY-MM-DDTHH:MM:SSZ)')
    base.set_defaults(run=_cmd_baseline)

    models = sub.add_parser("models", help="list reviewer models seen and how aliases map them")
    models.set_defaults(run=_cmd_models)

    hook_parser = sub.add_parser("hook", help="pre-tool-use hook: reads the agent's tool call on stdin")
    hook_parser.add_argument("--agent", default="claude-code",
                             help=f"which harness is calling: {', '.join(hook.AGENTS)}")

    for name, text in (("install-hook", "add the hook to Claude Code's settings"),
                       ("uninstall-hook", "remove the hook from Claude Code's settings")):
        installer = sub.add_parser(name, help=text)
        installer.add_argument("--agent", choices=hook.AGENTS, default="claude-code",
                               help="which harness to install into (default: claude-code)")
        installer.add_argument("--settings", dest="agent_settings", type=pathlib.Path, default=None,
                               help="hook config file to edit (default: the agent's own, e.g. "
                                    "~/.claude/settings.json, ~/.codex/hooks.json, ~/.copilot/hooks/revpoll.json)")

    return parser


def main(argv=None, *, stdin=None, stdout=None, stderr=None, ledger=None, roborev=None,
         settings: Settings | None = None) -> int:
    stdin = stdin or sys.stdin
    out = stdout or sys.stdout
    err = stderr or sys.stderr

    parser = build_parser()
    try:
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            args = parser.parse_args(argv)
            if args.command in ("findings", "record", "check"):
                if (args.job is None) == (args.review is None):
                    parser.error("give a job number or --review ID, one or the other")
                args.target = args.job if args.job is not None else args.review
    except SystemExit as exc:  # --help, or a usage error
        if argv is not None and list(argv[:1]) == ["hook"] or (argv is None and sys.argv[1:2] == ["hook"]):
            return OK  # a hook must never fail by accident: harnesses read that as "block"
        return exc.code if isinstance(exc.code, int) else INCOMPLETE

    if args.command == "hook":
        # Everything the hook does, loading settings included, sits inside this boundary:
        # only a deliberate block may make the hook exit non-zero (see run_hook).
        try:
            warning = None
            if settings is None:
                settings, warning = load_settings()
            args.settings = settings
            return _run_hook(args, ledger, roborev, stdin, out, err, warning)
        except Exception:  # noqa: BLE001
            return OK

    warning = None
    if settings is None:
        settings, warning = load_settings()
    args.settings = settings
    if args.command in ("install-hook", "uninstall-hook"):
        try:
            target = args.agent_settings or hook.default_settings_path(args.agent)
            if args.command == "install-hook":
                print(hook.install_hook(target, hook.hook_command(args.agent), args.agent), file=out)
                # Installing is when revpoll starts here: create the ledger now, so that scoring
                # starts from this moment and not from whenever the first review is closed.
                existed = False
                try:
                    if ledger is None:
                        path = default_ledger_path()
                        existed = path.is_file()
                    opened = ledger or Ledger(path)
                    start = ops.baseline(opened)
                    if opened.start_origin == NEW:
                        print(f"Scoring starts from {start}: reviews completed before then "
                              "are not counted unless you record verdicts for them.", file=out)
                    elif opened.start_origin == EARLIER:
                        # That version recorded no start, so this one was worked out, not kept.
                        print(f"revpoll was already set up here by an earlier version, which recorded no "
                              f"start: scoring starts from {start}, taken from its ledger (the later of "
                              "its first judged review and the cutoff it was using, whichever it has). "
                              "`revpoll baseline` explains it and `revpoll baseline <time>` sets another.",
                              file=out)
                    else:
                        # An update or a reinstall: the first install's start stands.
                        print(f"revpoll was already set up here: scoring still starts from {start}. "
                              "`revpoll baseline now` starts it afresh.", file=out)
                    if ledger is None:
                        opened.close()
                except (sqlite3.Error, OSError) as exc:
                    # The hook is installed and fails open; say plainly what is known about the clock.
                    if existed:
                        print(f"revpoll: the hook is installed, but could not open the ledger ({exc}); its "
                              "scoring start is unchanged. Run `revpoll baseline` to see it once the ledger "
                              "can be opened.", file=err)
                    else:
                        # No ledger was seen, which is not proof that there is none (its folder may
                        # be unreadable from here): say nothing that would prompt moving a start.
                        print(f"revpoll: the hook is installed, but could not create the ledger ({exc}). "
                              "A new ledger starts scoring when it is first created; an existing ledger "
                              "keeps its start. Run `revpoll baseline` to see it once this is resolved.",
                              file=err)
            else:
                print(hook.uninstall_hook(target, args.agent), file=out)
        except (ValueError, OSError) as exc:
            print(f"revpoll: {exc}", file=err)
            return INCOMPLETE
        return OK
    if warning:
        print(f"revpoll: {warning}", file=err)

    owns_ledger = ledger is None
    try:
        ledger = ledger or Ledger(default_ledger_path())
        return args.run(args, ledger, roborev or Roborev(), stdin, out, err)
    except ops.BadReviewId as exc:
        print(f"revpoll: {exc}", file=err)
        return INCOMPLETE
    except (RoborevError, sqlite3.Error, OSError) as exc:
        print(f"revpoll: {exc}", file=err)
        return FAILED
    finally:
        if owns_ledger and ledger is not None:
            ledger.close()


if __name__ == "__main__":
    sys.exit(main())
