import io
import json
import pathlib
import stat
import tempfile
import unittest

from revpoll.cli import main
from revpoll.hook import hook_command, install_hook, uninstall_hook
from revpoll.settings import Settings

ENTRY = {"matcher": "Bash", "hooks": [{"type": "command", "command": "/x/bin/revpoll hook"}]}


def write(path, data):
    path.write_text(json.dumps(data))


def read(path):
    return json.loads(path.read_text())


class InstallTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.p = pathlib.Path(self._tmp.name) / "settings.json"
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
            [other, dict(ENTRY, hooks=[{"type": "command", "command": "/y/bin/revpoll hook"}])],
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
                        "'/opt/My Py/python3' -m revpoll hook"):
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
