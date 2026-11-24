"""Command line for revpoll: argument parsing and exit codes."""

from __future__ import annotations

import argparse
import contextlib
import sqlite3
import sys

from . import ops
from .ledger import Ledger, default_ledger_path
from .record import IMPACT_HELP, RecordError
from .roborev import Roborev, RoborevError

OK, INCOMPLETE, FAILED = 0, 1, 3

RECORD_HELP = f"""\
Record a verdict for each finding of a review. Reads a JSON array on stdin:

  revpoll record 205 <<'EOF'
  [{{"finding": 1, "verdict": "fix", "impact": "high", "reason": "one line"}},
   {{"finding": 2, "verdict": "invalid", "reason": "one line"}}]
  EOF

Verdicts: fix (the code changed), decline (true, not worth fixing now),
invalid (wrong, stale or intentional), ask (keeps the review open).
Impact is required for fix and decline, and not allowed for invalid or ask.

{IMPACT_HELP}

Rate impact yourself; do not copy the reviewer's severity.
"""


def _first_line(text: str, limit: int = 100) -> str:
    line = text.strip().splitlines()[0] if text.strip() else ""
    return line if len(line) <= limit else line[: limit - 1] + "…"


def _numbers(values) -> str:
    return ", ".join(str(v) for v in values)


def _cmd_findings(args, ledger, roborev, stdin, out, err) -> int:
    try:
        review = ops.resolve(args.job, ledger, roborev)
    except ops.NotScorable as exc:
        print(f"review {args.job} has nothing to record ({exc})", file=out)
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
    return _report_check(args.job, ops.check(args.job, ledger, roborev), out)


def _cmd_record(args, ledger, roborev, stdin, out, err) -> int:
    try:
        result = ops.record(args.job, stdin.read(), ledger, roborev)
    except RecordError as exc:
        print(f"revpoll: nothing recorded for review {args.job}:", file=err)
        for problem in exc.problems:
            print(f"  {problem}", file=err)
        return INCOMPLETE
    except ops.NotScorable as exc:
        print(f"revpoll: review {args.job} cannot be recorded ({exc})", file=err)
        return INCOMPLETE
    return _report_check(args.job, result, out)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="revpoll",
        description="Scoreboard of which roborev reviewer models produce findings worth acting on.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    findings = sub.add_parser("findings", help="list a review's findings, numbered")
    findings.add_argument("job", type=int, help="roborev job id of the review")
    findings.set_defaults(run=_cmd_findings)

    record = sub.add_parser(
        "record",
        help="record a verdict and impact for each finding",
        description=RECORD_HELP,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    record.add_argument("job", type=int, help="roborev job id of the review")
    record.set_defaults(run=_cmd_record)

    check = sub.add_parser("check", help="exit 0 when every finding has a final verdict")
    check.add_argument("job", type=int, help="roborev job id of the review")
    check.set_defaults(run=_cmd_check)

    return parser


def main(argv=None, *, stdin=None, stdout=None, stderr=None, ledger=None, roborev=None) -> int:
    stdin = stdin or sys.stdin
    out = stdout or sys.stdout
    err = stderr or sys.stderr

    parser = build_parser()
    try:
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            args = parser.parse_args(argv)
    except SystemExit as exc:  # --help, or a usage error
        return exc.code if isinstance(exc.code, int) else INCOMPLETE

    owns_ledger = ledger is None
    try:
        ledger = ledger or Ledger(default_ledger_path())
        return args.run(args, ledger, roborev or Roborev(), stdin, out, err)
    except (RoborevError, sqlite3.Error, OSError) as exc:
        print(f"revpoll: {exc}", file=err)
        return FAILED
    finally:
        if owns_ledger and ledger is not None:
            ledger.close()


if __name__ == "__main__":
    sys.exit(main())
