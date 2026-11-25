import io
import json
import os
import pathlib
import sqlite3
import tempfile
import unittest
from unittest import mock

from revpoll.cli import main
from revpoll.hook import Close, Decision, decide, find_closes, run_hook
from revpoll.ledger import Ledger
from revpoll.ops import CheckResult
from revpoll.roborev import HOOK_BUDGET_SECONDS, HOOK_TIMEOUT_SECONDS, JobInfo
from revpoll.settings import Settings

from tests.helpers import R205, FakeRoborev, V


def ids(cmd):
    return [c.job_id for c in find_closes(cmd)]


def bash(cmd):
    return {"tool_name": "Bash", "tool_input": {"command": cmd}}


def run_with_raw(text, result=None, enforce=True, warning=None, agent="claude-code"):
    out, err = io.StringIO(), io.StringIO()
    code = run_hook(io.StringIO(text), out, err, lambda job: result, enforce, warning=warning, agent=agent)
    return code, out.getvalue(), err.getvalue()


def run_with(payload, result, **kwargs):
    return run_with_raw(json.dumps(payload), result, **kwargs)


class FindClosesTests(unittest.TestCase):
    def test_close_forms(self):
        for cmd, expected in [
            ("roborev close 205", [205]),
            ("roborev address 205", [205]),
            ("roborev resolve 205", [205]),
            ("roborev job close 205", [205]),
            ("roborev job address 205", [205]),
            ("roborev job resolve 205", [205]),
            ("/usr/local/bin/roborev close 205", [205]),
            ("ROBOREV_COLOR_MODE=never roborev close 205", [205]),
            ("roborev -v close 205", [205]),
            ("cd repo && roborev comment --job 205 -m 'done' && roborev close 205", [205]),
            ("roborev close 205; roborev job close 206", [205, 206]),
            ("roborev job close 205 2>&1", [205]),
            ("roborev close 205 > /tmp/out", [205]),
            ("roborev close 205 >/tmp/out", [205]),
            ("roborev close 205 2>/dev/null", [205]),
            ("roborev close 205 > /tmp/out 2>&1 | tail -1", [205]),
            ("roborev close 2>&1 205", [205]),
            ("roborev close 205 > 'my file.txt'", [205]),
            ("roborev close 205 # then 206", [205]),
            ("roborev close 205 \\\n  2>&1", [205]),
            ("(roborev close 205)", [205]),
            ("roborev close 205>/tmp/out", []),  # the shell reads 205 as a file descriptor here
            ("roborev close 205 206", [205]),
            ("roborev close --reopen 205", []),
            ("roborev close 205 --reopen", []),
            ("roborev show --job 205 --json", []),
            ("roborev job show 205", []),
            ("git commit -m 'roborev close 205'", []),
            ("echo roborev close 205", []),
            ("echo 'a > b' && roborev close 205", [205]),
            ("roborev close", []),
            ("roborev close abc", []),
            ("", []),
            # shell keywords and transparent prefixes in front of the command
            ("if true; then roborev close 205; fi", [205]),
            ("for j in 1; do roborev close 205; done", [205]),
            ("command roborev close 205", [205]),
            ("env ROBOREV_COLOR_MODE=never roborev close 205", [205]),
            # roborev's own flag forms
            ("roborev close 205 --reopen=false", [205]),
            ("roborev close 205 --reopen=true", []),
            ("roborev close 205 --reopen --reopen=false", [205]),
            ("roborev close 205 --help", []),
            ("roborev close -h", []),
            # punctuation that is an argument, not an operator
            ("echo ';' roborev close 205", []),
            ("echo \\; roborev close 205", []),
            ("echo 'a && b' && roborev close 205", [205]),
            # a quoted redirection target with an escaped quote in it
            ('roborev close > "a\\"b.txt" 205', [205]),
        ]:
            self.assertEqual(ids(cmd), expected, cmd)

    def test_other_daemon_is_flagged(self):
        self.assertEqual(find_closes("roborev close 205"), [Close(205, False)])
        self.assertEqual(find_closes("roborev --server 127.0.0.1:7999 close 205"), [Close(205, True)])
        self.assertEqual(find_closes("roborev close 205 --server unix:///tmp/r.sock"), [Close(205, True)])
        self.assertEqual(find_closes("roborev --server=127.0.0.1:7999 close 205"), [Close(205, True)])
        self.assertEqual(find_closes("ROBOREV_DATA_DIR=/tmp/r roborev close 205"), [Close(205, True)])

    def test_mentions_in_quotes_and_heredocs_are_ignored(self):  # Review Focus 1
        cmd = (
            "roborev comment --commenter roborev-fix --job 205 -m \"$(cat <<'ROBOREV_COMMENT'\n"
            "- high orders.py: Fix: will roborev close 205 after tests\n"
            "ROBOREV_COMMENT\n)\""
        )
        self.assertEqual(ids(cmd), [])
        self.assertEqual(ids(cmd + "\nroborev close 205"), [205])
        plain = "cat <<EOF > notes.txt\nroborev close 99\nEOF\nroborev close 205"
        self.assertEqual(ids(plain), [205])
        hyphenated = "cat <<END-NOTE\nroborev close 99\nEND-NOTE\nroborev close 205"
        self.assertEqual(ids(hyphenated), [205])

    def test_unparsable_command_finds_nothing(self):
        self.assertEqual(ids("roborev close 205 'unterminated"), [])


class DecideTests(unittest.TestCase):
    def test_blocks_with_instructions(self):
        d = decide(bash("roborev close 205"), lambda j: CheckResult("missing", (2, 5), 7, ""))
        self.assertTrue(d.block)
        for needle in (
            "review 205",
            "findings 2, 5",
            "revpoll record 205 <<'EOF'",
            "revpoll findings 205",
            "critical",
            "what would have happened",
            "do not copy the reviewer's severity",
        ):
            self.assertIn(needle, d.message)

    def test_block_names_every_incomplete_review(self):
        results = {205: CheckResult("missing", (1,), 7, ""), 206: CheckResult("complete", (), 2, ""),
                   207: CheckResult("missing", (3, 4), 4, "finding 3 changed since it was recorded")}
        d = decide(bash("roborev close 205; roborev close 206; roborev close 207"), results.__getitem__)
        self.assertTrue(d.block)
        self.assertIn("review 205", d.message)
        self.assertIn("finding 1 has", d.message)
        self.assertNotIn("review 206", d.message)
        self.assertIn("finding 3 changed since it was recorded", d.message)

    def test_a_failed_lookup_does_not_cancel_a_block_already_found(self):
        def check(job):
            if job == 202:
                return CheckResult("missing", (1, 2), 6, "")
            raise RuntimeError("roborev did not answer within 8s")

        for command in ("roborev close 202; roborev close 205", "roborev close 205; roborev close 202"):
            d = decide(bash(command), check)
            self.assertTrue(d.block, command)
            self.assertIn("review 202 cannot be closed yet", d.message)
            self.assertNotIn("review 205 cannot be closed", d.message)

    def test_complete_and_panel_member_are_allowed_quietly(self):
        for result in (CheckResult("complete", (), 7, ""), CheckResult("skip", (), 0, "panel member")):
            self.assertEqual(decide(bash("roborev close 205"), lambda j: result), Decision(False, ""))

    def test_unscorable_review_is_allowed_with_a_warning(self):
        d = decide(bash("roborev close 205"), lambda j: CheckResult("skip", (), 0, "no structured findings"))
        self.assertFalse(d.block)
        self.assertEqual(d.message, "revpoll: review 205 not checked (no structured findings)")

    def test_other_daemon_is_allowed_with_a_warning_and_never_checked(self):
        never = lambda j: self.fail("check must not run")  # noqa: E731
        d = decide(bash("roborev --server 127.0.0.1:7999 close 205"), never)
        self.assertFalse(d.block)
        self.assertEqual(d.message, "revpoll: review 205 not checked (it belongs to another roborev daemon)")

    def test_fails_open_with_warning(self):
        def boom(j):
            raise RuntimeError("daemon\ndown")

        d = decide(bash("roborev close 205"), boom)
        self.assertFalse(d.block)
        self.assertIn("revpoll", d.message)
        self.assertIn("daemon down", d.message)
        self.assertEqual(len(d.message.splitlines()), 1)

    def test_other_tools_and_disabled_enforcement_are_ignored(self):
        never = lambda j: self.fail("check must not run")  # noqa: E731
        self.assertEqual(decide({"tool_name": "Edit", "tool_input": {}}, never), Decision(False, ""))
        self.assertEqual(decide(bash("roborev close 205"), never, enforce=False), Decision(False, ""))
        self.assertEqual(decide(bash("git status"), never), Decision(False, ""))
        self.assertEqual(decide({}, never), Decision(False, ""))
        self.assertEqual(decide(None, never), Decision(False, ""))
        self.assertEqual(decide({"tool_name": "Bash", "tool_input": {"command": 5}}, never), Decision(False, ""))


class RunHookTests(unittest.TestCase):
    def test_run_hook_exit_codes(self):
        code, out, err = run_with(bash("roborev close 205"), CheckResult("missing", (1,), 1, ""))
        self.assertEqual((code, out), (2, ""))
        self.assertIn("revpoll record 205", err)
        code, out, err = run_with(bash("roborev close 205"), CheckResult("complete", (), 1, ""))
        self.assertEqual((code, out, err), (0, "", ""))
        self.assertEqual(run_with_raw("not json"), (0, "", ""))

    def test_warnings_reach_the_user_without_blocking(self):
        code, out, err = run_with(bash("roborev close 205"), CheckResult("skip", (), 0, "no structured findings"))
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(
            json.loads(out), {"systemMessage": "revpoll: review 205 not checked (no structured findings)"}
        )
        code, out, _ = run_with(bash("git status"), None, warning="settings: enforce must be true or false")
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out), {"systemMessage": "revpoll: settings: enforce must be true or false"})


def copilot_payload(cmd, as_string=True):
    args = {"command": cmd}
    return {"sessionId": "s", "timestamp": 1, "cwd": "/r", "toolName": "bash",
            "toolArgs": json.dumps(args) if as_string else args}


class OtherHarnessTests(unittest.TestCase):
    MISSING = CheckResult("missing", (1,), 1, "")

    def test_copilot_payload_is_understood(self):
        for payload in (copilot_payload("roborev close 205"), copilot_payload("roborev close 205", False)):
            self.assertTrue(decide(payload, lambda j: self.MISSING).block)
        self.assertFalse(decide(copilot_payload("git status"), lambda j: self.fail("no check")).block)
        other_tool = dict(copilot_payload("roborev close 205"), toolName="view")
        self.assertEqual(decide(other_tool, lambda j: self.fail("no check")), Decision(False, ""))
        garbled = dict(copilot_payload("x"), toolArgs="{not json")
        self.assertEqual(decide(garbled, lambda j: self.fail("no check")), Decision(False, ""))

    def test_codex_argv_style_command_is_understood(self):
        payload = {"tool_name": "shell", "tool_input": {"command": ["bash", "-lc", "roborev close 205"]}}
        self.assertTrue(decide(payload, lambda j: self.MISSING).block)
        plain = {"tool_name": "shell", "tool_input": {"command": ["roborev", "close", "205"]}}
        self.assertTrue(decide(plain, lambda j: self.MISSING).block)

    def test_dash_c_of_a_non_shell_is_an_argument_not_a_script(self):
        search = {"tool_name": "shell",
                  "tool_input": {"command": ["rg", "-c", "roborev close 205", "script.sh"]}}
        self.assertEqual(decide(search, lambda j: self.fail("no check")), Decision(False, ""))

    def test_copilot_powershell_tool_is_a_shell_too(self):
        payload = dict(copilot_payload("roborev close 205"), toolName="powershell")
        self.assertTrue(decide(payload, lambda j: self.MISSING).block)

    def test_copilot_blocks_with_a_deny_decision_and_exit_zero(self):
        code, out, err = run_with(copilot_payload("roborev close 205"), self.MISSING, agent="copilot")
        self.assertEqual((code, err), (0, ""))
        reply = json.loads(out)
        self.assertEqual(reply["permissionDecision"], "deny")
        self.assertIn("revpoll record 205", reply["permissionDecisionReason"])

    def test_copilot_allow_prints_nothing_on_stdout(self):
        done = CheckResult("complete", (), 1, "")
        self.assertEqual(run_with(copilot_payload("roborev close 205"), done, agent="copilot"), (0, "", ""))
        skipped = CheckResult("skip", (), 0, "no structured findings")
        code, out, err = run_with(copilot_payload("roborev close 205"), skipped, agent="copilot")
        self.assertEqual((code, out), (0, ""))  # stdout must stay a single JSON reply or empty
        self.assertIn("not checked", err)

    def test_codex_blocks_like_claude_code(self):
        code, out, err = run_with(bash("roborev close 205"), self.MISSING, agent="codex")
        self.assertEqual((code, out), (2, ""))
        self.assertIn("revpoll record 205", err)


class HookCliTests(unittest.TestCase):
    """The `revpoll hook` command end to end, with a real ledger and a fake roborev."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = pathlib.Path(self._tmp.name)

    def run_hook_cli(self, payload, ledger=None, settings=None):
        out, err = io.StringIO(), io.StringIO()
        code = main(["hook"], stdin=io.StringIO(json.dumps(payload)), stdout=out, stderr=err, ledger=ledger,
                    roborev=FakeRoborev(jobs={205: JobInfo(205, R205.uuid, "synthesis")}),
                    settings=settings or Settings())
        return code, out.getvalue(), err.getvalue()

    def test_blocks_until_recorded_then_allows(self):
        led = Ledger(self.tmp / "ledger.db")
        self.addCleanup(led.close)
        led.upsert_review(R205)
        code, out, err = self.run_hook_cli(bash("roborev job close 205 2>&1"), ledger=led)
        self.assertEqual((code, out), (2, ""))
        self.assertIn("findings 1, 2, 3, 4, 5, 6, 7 have no final verdict", err)
        led.add_verdicts([V(R205, n, "invalid", None, "r") for n in range(1, 8)], {})
        self.assertEqual(self.run_hook_cli(bash("roborev job close 205 2>&1"), ledger=led), (0, "", ""))

    def test_setting_turns_enforcement_off(self):
        led = Ledger(self.tmp / "ledger.db")
        self.addCleanup(led.close)
        led.upsert_review(R205)
        result = self.run_hook_cli(bash("roborev close 205"), ledger=led, settings=Settings(enforce=False))
        self.assertEqual(result, (0, "", ""))

    def test_unusable_ledger_fails_open_with_a_warning(self):
        blocker = self.tmp / "a-file"
        blocker.write_text("not a directory")
        with mock.patch.dict(os.environ, {"REVPOLL_DB": str(blocker / "ledger.db")}):
            code, out, err = self.run_hook_cli(bash("roborev close 205"))
        self.assertEqual((code, err), (0, ""))
        self.assertIn("revpoll: review 205 not checked", json.loads(out)["systemMessage"])

    def test_hook_command_never_exits_non_zero_by_accident(self):
        # Copilot CLI denies a tool call when its hook fails, and exit code 2 blocks everywhere.
        def run(argv, stdin_text):
            out, err = io.StringIO(), io.StringIO()
            code = main(argv, stdin=io.StringIO(stdin_text), stdout=out, stderr=err,
                        roborev=FakeRoborev(), settings=Settings())
            return code

        payload = json.dumps(bash("git status"))
        self.assertEqual(run(["hook", "--agent", "no-such-agent"], payload), 0)
        self.assertEqual(run(["hook", "--bogus-flag"], payload), 0)
        self.assertEqual(run(["hook", "--agent", "copilot"], "not json"), 0)

        class Exploding(io.StringIO):
            def read(self, *args):
                raise RuntimeError("stdin went away")

        out, err = io.StringIO(), io.StringIO()
        code = main(["hook"], stdin=Exploding(), stdout=out, stderr=err, roborev=FakeRoborev(), settings=Settings())
        self.assertEqual(code, 0)

    def test_settings_that_cannot_be_loaded_do_not_fail_the_hook(self):
        with mock.patch("revpoll.cli.load_settings", side_effect=RuntimeError("Can't determine home directory")):
            out, err = io.StringIO(), io.StringIO()
            code = main(["hook", "--agent", "copilot"], stdin=io.StringIO(json.dumps(copilot_payload("git status"))),
                        stdout=out, stderr=err, roborev=FakeRoborev())
        self.assertEqual((code, out.getvalue()), (0, ""))

    def test_copilot_agent_end_to_end(self):
        led = Ledger(self.tmp / "ledger.db")
        self.addCleanup(led.close)
        led.upsert_review(R205)
        out, err = io.StringIO(), io.StringIO()
        code = main(["hook", "--agent", "copilot"],
                    stdin=io.StringIO(json.dumps(copilot_payload("roborev job close 205"))),
                    stdout=out, stderr=err, ledger=led,
                    roborev=FakeRoborev(jobs={205: JobInfo(205, R205.uuid, "synthesis")}), settings=Settings())
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out.getvalue())["permissionDecision"], "deny")

    def test_without_an_injected_client_the_hook_uses_its_own_short_limits(self):
        led = Ledger(self.tmp / "ledger.db")
        self.addCleanup(led.close)
        with mock.patch("revpoll.cli.Roborev", return_value=FakeRoborev()) as made:
            out, err = io.StringIO(), io.StringIO()
            main(["hook"], stdin=io.StringIO(json.dumps(bash("git status"))), stdout=out, stderr=err,
                 ledger=led, settings=Settings())
        made.assert_called_once_with(timeout=8, budget=15)  # literal: these are the promised limits
        self.assertEqual((HOOK_TIMEOUT_SECONDS, HOOK_BUDGET_SECONDS), (8, 15))

    def test_one_ledger_is_opened_for_all_the_closes_in_a_command(self):
        real = Ledger

        with mock.patch.dict(os.environ, {"REVPOLL_DB": str(self.tmp / "ledger.db")}), \
                mock.patch("revpoll.cli.Ledger", side_effect=lambda *a, **k: real(*a, **k)) as opened:
            out, err = io.StringIO(), io.StringIO()
            main(["hook"], stdin=io.StringIO(json.dumps(bash("roborev close 205; roborev close 205; roborev close 205"))),
                 stdout=out, stderr=err, roborev=FakeRoborev(jobs={205: JobInfo(205, R205.uuid, "synthesis")}),
                 settings=Settings())
        self.assertEqual(opened.call_count, 1)
        self.assertEqual(opened.call_args.kwargs["busy_timeout"], 3)

    def test_a_ledger_that_cannot_be_opened_is_tried_once_per_command(self):
        with mock.patch.dict(os.environ, {"REVPOLL_DB": str(self.tmp / "ledger.db")}), \
                mock.patch("revpoll.cli.Ledger", side_effect=sqlite3.OperationalError("database is locked")) as opened:
            out, err = io.StringIO(), io.StringIO()
            code = main(["hook"],
                        stdin=io.StringIO(json.dumps(bash("roborev close 1; roborev close 2; roborev close 3"))),
                        stdout=out, stderr=err, roborev=FakeRoborev(), settings=Settings())
        self.assertEqual(code, 0)
        self.assertEqual(opened.call_count, 1)  # not once per close: each try can wait on the lock
        message = json.loads(out.getvalue())["systemMessage"]
        for job in (1, 2, 3):
            self.assertIn(f"review {job} not checked (database is locked)", message)

    def test_the_hook_stops_checking_when_its_time_is_up(self):
        led = Ledger(self.tmp / "ledger.db")
        self.addCleanup(led.close)
        led.upsert_review(R205)
        ticks = iter([0.0, 1.0])  # the hook starts at 0; the first close is checked at 1s

        def clock():
            return next(ticks, 1000.0)  # every later look at the clock is long past the limit

        with mock.patch("revpoll.cli._clock", side_effect=clock):
            out, err = io.StringIO(), io.StringIO()
            code = main(["hook"], stdin=io.StringIO(json.dumps(bash("roborev close 999; roborev close 205"))),
                        stdout=out, stderr=err, ledger=led,
                        roborev=FakeRoborev(jobs={205: JobInfo(205, R205.uuid, "synthesis"),
                                                  999: JobInfo(999, "00000000-0000-0000-0000-000000000999", "")}),
                        settings=Settings())
        self.assertEqual(code, 0)  # 205 has unjudged findings, but there was no time left to check it
        self.assertIn("ran out of time", json.loads(out.getvalue())["systemMessage"])

    def test_unrelated_commands_never_touch_the_ledger(self):
        with mock.patch.dict(os.environ, {"REVPOLL_DB": str(self.tmp / "never" / "ledger.db")}):
            self.assertEqual(self.run_hook_cli(bash("git status")), (0, "", ""))
        self.assertFalse((self.tmp / "never").exists())


if __name__ == "__main__":
    unittest.main()
