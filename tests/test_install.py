import io
import json
import os
import pathlib
import shlex
import stat
import sys
import tempfile
import unittest
from unittest import mock

from revpoll.cli import main
from revpoll.hook import default_settings_path, hook_command, install_hook, uninstall_hook
from revpoll.settings import Settings

LABEL = "revpoll: checking roborev review verdicts"
ENTRY = {"matcher": "Bash",
         "hooks": [{"type": "command", "command": "/x/bin/revpoll hook", "statusMessage": LABEL}]}


def write(path, data):
    path.write_text(json.dumps(data))


def read(path):
    return json.loads(path.read_text())


class InstallTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.p = pathlib.Path(self._tmp.name) / "settings.json"
        # install-hook also creates the ledger; keep that inside the temporary directory.
        env = mock.patch.dict(os.environ, {"REVPOLL_DB": str(pathlib.Path(self._tmp.name) / "ledger.db")})
        env.start()
        self.addCleanup(env.stop)
        self.missing = pathlib.Path(self._tmp.name) / "new" / "settings.json"

    def test_install_into_settings_without_hooks(self):
        write(self.p, {"theme": "dark", "model": "m"})
        install_hook(self.p, "/x/bin/revpoll hook")
        self.assertEqual(read(self.p), {"theme": "dark", "model": "m", "hooks": {"PreToolUse": [ENTRY]}})
        self.assertTrue(self.p.read_text().endswith("}\n"))

    def test_install_keeps_other_hooks_and_is_idempotent(self):
        other = {"matcher": "Edit", "hooks": [{"type": "command", "command": "lint"}]}
        write(self.p, {"hooks": {"PreToolUse": [other], "Stop": [{"hooks": []}]}})
        install_hook(self.p, "/x/bin/revpoll hook")
        install_hook(self.p, "/y/bin/revpoll hook")
        data = read(self.p)
        self.assertEqual(data["hooks"]["Stop"], [{"hooks": []}])
        self.assertEqual(
            data["hooks"]["PreToolUse"],
            [other, dict(ENTRY, hooks=[{"type": "command", "command": "/y/bin/revpoll hook",
                                        "statusMessage": LABEL}])],
        )

    def test_install_creates_missing_file_and_backs_up_existing(self):
        install_hook(self.missing, "/x/bin/revpoll hook")
        self.assertEqual(read(self.missing), {"hooks": {"PreToolUse": [ENTRY]}})
        self.assertFalse(self.missing.with_name("settings.json.revpoll-backup").exists())
        write(self.p, {"a": 1})
        install_hook(self.p, "/x/bin/revpoll hook")
        backup = self.p.with_name(self.p.name + ".revpoll-backup")
        self.assertEqual(json.loads(backup.read_text()), {"a": 1})
        install_hook(self.p, "/y/bin/revpoll hook")  # the first backup is the one worth keeping
        self.assertEqual(json.loads(backup.read_text()), {"a": 1})

    def test_install_refuses_unreadable_settings(self):
        for text in ("{not json", "[1, 2]", '{"hooks": []}', '{"hooks": {"PreToolUse": {}}}'):
            self.p.write_text(text)
            with self.assertRaises(ValueError, msg=text):
                install_hook(self.p, "/x/bin/revpoll hook")
            self.assertEqual(self.p.read_text(), text)

    def test_uninstall_removes_only_ours_and_empty_containers(self):
        write(self.p, {"theme": "dark"})
        install_hook(self.p, "/x/bin/revpoll hook")
        uninstall_hook(self.p)
        self.assertEqual(read(self.p), {"theme": "dark"})
        self.assertIn("not installed", uninstall_hook(self.p))
        self.assertIn("not installed", uninstall_hook(self.missing))
        self.assertFalse(self.missing.exists())

    def test_uninstall_leaves_neighbours_alone(self):
        shared = {"matcher": "Bash", "hooks": [{"type": "command", "command": "audit"},
                                               {"type": "command", "command": "/x/bin/revpoll hook"}]}
        write(self.p, {"hooks": {"PreToolUse": [shared], "Stop": [{"hooks": []}]}})
        uninstall_hook(self.p)
        self.assertEqual(
            read(self.p),
            {"hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": "audit"}]}],
                       "Stop": [{"hooks": []}]}},
        )

    def test_hook_command_names_this_tool(self):
        self.assertTrue(hook_command().endswith("revpoll hook"))

    def test_recognises_every_command_form_it_writes(self):
        for command in ("'/opt/My Tools/bin/revpoll' hook", "/usr/bin/python3 -m revpoll hook",
                        "'/opt/My Py/python3' -m revpoll hook", "/opt/pypy3.11/bin/pypy3.11 -m revpoll hook",
                        f"{shlex.quote(sys.executable)} -m revpoll hook --agent codex"):
            write(self.p, {})
            install_hook(self.p, command)
            install_hook(self.p, command)
            self.assertEqual(len(read(self.p)["hooks"]["PreToolUse"]), 1, command)
            uninstall_hook(self.p)
            self.assertEqual(read(self.p), {}, command)

    def test_unrelated_commands_that_mention_revpoll_are_left_alone(self):
        other = {"matcher": "Bash", "hooks": [{"type": "command", "command": "echo revpoll hook"}]}
        write(self.p, {"hooks": {"PreToolUse": [other]}})
        install_hook(self.p, "/x/bin/revpoll hook")
        self.assertEqual(read(self.p)["hooks"]["PreToolUse"], [other, ENTRY])
        uninstall_hook(self.p)
        self.assertEqual(read(self.p)["hooks"]["PreToolUse"], [other])

    def test_backup_and_settings_keep_the_original_permissions(self):
        for mode in (0o600, 0o644):
            write(self.p, {"env": {"TOKEN": "secret"}})
            self.p.chmod(mode)
            backup = self.p.with_name(self.p.name + ".revpoll-backup")
            backup.unlink(missing_ok=True)
            install_hook(self.p, "/x/bin/revpoll hook")
            self.assertEqual(stat.S_IMODE(backup.stat().st_mode), mode)
            self.assertEqual(stat.S_IMODE(self.p.stat().st_mode), mode)

    def test_codex_install_writes_its_hooks_file(self):
        target = pathlib.Path(self._tmp.name) / "codex" / "hooks.json"
        message = install_hook(target, "/x/bin/revpoll hook --agent codex", agent="codex")
        self.assertEqual(
            read(target),
            {"hooks": {"PreToolUse": [{"matcher": "^Bash$", "hooks": [
                {"type": "command", "command": "/x/bin/revpoll hook --agent codex", "timeout": 30,
                 "statusMessage": LABEL}]}]}},
        )
        self.assertIn("/hooks", message)  # Codex asks the user to trust a new hook
        install_hook(target, "/y/bin/revpoll hook --agent codex", agent="codex")
        entries = read(target)["hooks"]["PreToolUse"]
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["hooks"][0]["command"], "/y/bin/revpoll hook --agent codex")
        uninstall_hook(target, agent="codex")
        self.assertEqual(read(target), {})

    def test_codex_install_keeps_roborevs_own_hooks(self):
        target = pathlib.Path(self._tmp.name) / "hooks.json"
        theirs = {"matcher": "^Bash$", "hooks": [{"type": "command", "timeout": 10,
                                                 "command": "/bin/roborev agent-hook run --agent codex"}]}
        write(target, {"hooks": {"PreToolUse": [theirs], "Stop": [{"hooks": []}]}})
        install_hook(target, "/x/bin/revpoll hook --agent codex", agent="codex")
        uninstall_hook(target, agent="codex")
        self.assertEqual(read(target), {"hooks": {"PreToolUse": [theirs], "Stop": [{"hooks": []}]}})

    def test_copilot_install_writes_its_own_hook_file(self):
        target = pathlib.Path(self._tmp.name) / "copilot" / "hooks" / "revpoll.json"
        install_hook(target, "/x/bin/revpoll hook --agent copilot", agent="copilot")
        self.assertEqual(
            read(target),
            {"version": 1, "hooks": {"preToolUse": [
                {"type": "command", "bash": "/x/bin/revpoll hook --agent copilot", "matcher": "bash",
                 "timeoutSec": 30}]}},
        )
        install_hook(target, "/y/bin/revpoll hook --agent copilot", agent="copilot")
        entries = read(target)["hooks"]["preToolUse"]
        self.assertEqual([e["bash"] for e in entries], ["/y/bin/revpoll hook --agent copilot"])
        self.assertIn("removed", uninstall_hook(target, agent="copilot"))
        self.assertFalse(target.exists())  # the file held nothing else, so it goes

    def test_copilot_uninstall_keeps_a_file_that_holds_other_hooks(self):
        target = pathlib.Path(self._tmp.name) / "revpoll.json"
        other = {"type": "command", "bash": "./audit.sh"}
        write(target, {"version": 1, "hooks": {"preToolUse": [other], "sessionEnd": [other]}})
        install_hook(target, "/x/bin/revpoll hook --agent copilot", agent="copilot")
        uninstall_hook(target, agent="copilot")
        self.assertEqual(read(target), {"version": 1, "hooks": {"preToolUse": [other], "sessionEnd": [other]}})

    def test_reinstalling_adds_the_label_to_an_entry_installed_before_labels_existed(self):
        old = {"matcher": "Bash", "hooks": [{"type": "command", "command": "/x/bin/revpoll hook"}]}
        write(self.p, {"hooks": {"PreToolUse": [old]}})
        install_hook(self.p, "/x/bin/revpoll hook")
        self.assertEqual(read(self.p)["hooks"]["PreToolUse"], [ENTRY])

    def test_copilot_hook_is_named_by_its_file(self):
        # Copilot CLI documents no naming field, so the default file name is what identifies the hook.
        self.assertEqual(default_settings_path("copilot").name, "revpoll.json")
        self.assertEqual(default_settings_path("copilot").parent.name, "hooks")

    def test_reinstalling_keeps_a_timeout_the_user_changed(self):
        codex = pathlib.Path(self._tmp.name) / "hooks.json"
        install_hook(codex, "/x/bin/revpoll hook --agent codex", agent="codex")
        data = read(codex)
        data["hooks"]["PreToolUse"][0]["hooks"][0]["timeout"] = 90
        write(codex, data)
        install_hook(codex, "/y/bin/revpoll hook --agent codex", agent="codex")
        entry = read(codex)["hooks"]["PreToolUse"][0]["hooks"][0]
        self.assertEqual((entry["timeout"], entry["statusMessage"]), (90, LABEL))

        copilot = pathlib.Path(self._tmp.name) / "revpoll.json"
        install_hook(copilot, "/x/bin/revpoll hook --agent copilot", agent="copilot")
        data = read(copilot)
        data["hooks"]["preToolUse"][0]["timeoutSec"] = 90
        write(copilot, data)
        install_hook(copilot, "/y/bin/revpoll hook --agent copilot", agent="copilot")
        self.assertEqual(read(copilot)["hooks"]["preToolUse"][0]["timeoutSec"], 90)

    def test_hook_command_carries_the_agent(self):
        self.assertTrue(hook_command("codex").endswith("revpoll hook --agent codex"))
        self.assertTrue(hook_command("copilot").endswith("revpoll hook --agent copilot"))
        self.assertTrue(hook_command("claude-code").endswith("revpoll hook"))

    def test_python_form_must_be_run_by_python(self):
        other = {"matcher": "Bash", "hooks": [{"type": "command", "command": "echo -m revpoll hook"}]}
        write(self.p, {"hooks": {"PreToolUse": [other]}})
        install_hook(self.p, "/x/bin/revpoll hook")
        uninstall_hook(self.p)
        self.assertEqual(read(self.p)["hooks"]["PreToolUse"], [other])

    def test_cli_installs_for_a_named_agent(self):
        target = pathlib.Path(self._tmp.name) / "hooks.json"
        out, err = io.StringIO(), io.StringIO()
        code = main(["install-hook", "--agent", "codex", "--settings", str(target)], stdin=io.StringIO(""),
                    stdout=out, stderr=err, settings=Settings())
        self.assertEqual(code, 0)
        self.assertTrue(read(target)["hooks"]["PreToolUse"][0]["hooks"][0]["command"].endswith("--agent codex"))
        code = main(["install-hook", "--agent", "emacs"], stdin=io.StringIO(""), stdout=io.StringIO(),
                    stderr=err, settings=Settings())
        self.assertEqual(code, 2)  # argparse rejects an agent it has no profile for

    def test_cli_installs_and_uninstalls_with_a_settings_path(self):
        def run(argv):
            out, err = io.StringIO(), io.StringIO()
            code = main(argv, stdin=io.StringIO(""), stdout=out, stderr=err, settings=Settings())
            return code, out.getvalue(), err.getvalue()

        code, out, _ = run(["install-hook", "--settings", str(self.p)])
        self.assertEqual(code, 0)
        self.assertIn(str(self.p), out)
        command = read(self.p)["hooks"]["PreToolUse"][0]["hooks"][0]["command"]
        self.assertTrue(command.endswith("revpoll hook"))
        self.assertEqual(run(["uninstall-hook", "--settings", str(self.p)])[0], 0)
        self.assertEqual(read(self.p), {})
        self.p.write_text("{not json")
        code, _, err = run(["install-hook", "--settings", str(self.p)])
        self.assertEqual(code, 1)
        self.assertIn("not valid JSON", err)


if __name__ == "__main__":
    unittest.main()
