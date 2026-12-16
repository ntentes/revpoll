"""install.sh, run in a temporary home with a fake uv and a fake revpoll: no network, no real tools."""

from __future__ import annotations

import os
import pathlib
import shutil
import subprocess
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "install.sh"
SKILLS = ("roborev-dual-review", "revpoll-compare-report")

FAKE_UV = """#!/bin/sh
# Fake uv: `tool install` drops a fake revpoll into $FAKE_BIN; `tool dir --bin` prints it.
if [ "$1 $2" = "tool install" ]; then
  echo "uv $*" >> "$LOG"
  cat > "$FAKE_BIN/revpoll" <<'EOF'
#!/bin/sh
echo "fresh $* PATH1=${PATH%%:*}" >> "$LOG"
EOF
  chmod +x "$FAKE_BIN/revpoll"
elif [ "$1 $2 $3" = "tool dir --bin" ]; then
  echo "$FAKE_BIN"
fi
"""

STALE_REVPOLL = """#!/bin/sh
echo "stale $*" >> "$LOG"
"""


@unittest.skipUnless(shutil.which("sh") and shutil.which("curl"), "needs sh and curl")
class InstallScriptTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = pathlib.Path(self._tmp.name)
        self.home = self.dir / "home"
        self.tools = self.dir / "tools"  # holds the fake uv; on PATH
        self.fake_bin = self.dir / "fakebin"  # where the fake uv "installs" revpoll; not on PATH
        for d in (self.home, self.tools, self.fake_bin):
            d.mkdir()
        self.log = self.dir / "log"
        self._write(self.tools / "uv", FAKE_UV)

    def _write(self, path, text):
        path.write_text(text)
        path.chmod(0o755)

    def run_script(self, *args, extra_path=(), env=None):
        path = ":".join([*map(str, extra_path), str(self.tools), "/usr/bin", "/bin"])
        full_env = {"HOME": str(self.home), "PATH": path, "LOG": str(self.log), "FAKE_BIN": str(self.fake_bin),
                    "REVPOLL_SOURCE": f"file://{ROOT}", "REVPOLL_RAW": f"file://{ROOT}"}
        full_env.update(env or {})
        return subprocess.run(["sh", str(SCRIPT), *args], capture_output=True, text=True, env=full_env, timeout=60)

    def log_lines(self):
        return self.log.read_text().splitlines() if self.log.exists() else []

    def skill(self, name):
        return self.home / ".claude" / "skills" / name

    def test_default_installs_revpoll_the_claude_code_hook_and_the_skills(self):
        done = self.run_script()
        self.assertEqual(done.returncode, 0, done.stderr)
        lines = self.log_lines()
        self.assertTrue(any(l.startswith("uv tool install") for l in lines), lines)
        hook = [l for l in lines if l.startswith("fresh install-hook")]
        self.assertEqual(len(hook), 1, lines)
        self.assertIn("--agent claude-code", hook[0])
        # The fresh copy's folder is first on PATH, so install-hook records that copy.
        self.assertIn(f"PATH1={self.fake_bin}", hook[0])
        for name in SKILLS:
            self.assertEqual(self.skill(name).joinpath("SKILL.md").read_text(),
                             (ROOT / "skills" / name / "SKILL.md").read_text())
        self.assertIn("not on your PATH", done.stdout)

    def test_another_agent_gets_its_hook_and_no_skills_without_a_folder(self):
        done = self.run_script("--agent", "codex")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertTrue(any("install-hook --agent codex" in l for l in self.log_lines()))
        self.assertFalse((self.home / ".claude").exists())
        self.assertIn("give --skills-dir", done.stdout)

    def test_skills_dir_and_no_hook(self):
        target = self.dir / "agent-skills"
        done = self.run_script("--no-hook", "--skills-dir", str(target))
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertFalse(any("install-hook" in l for l in self.log_lines()))
        self.assertTrue((target / SKILLS[0] / "SKILL.md").is_file())

    def test_environment_variables_work_like_options(self):
        done = self.run_script(env={"REVPOLL_NO_HOOK": "1", "REVPOLL_NO_SKILLS": "1"})
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertFalse(any("install-hook" in l for l in self.log_lines()))
        self.assertFalse((self.home / ".claude").exists())

    def test_a_changed_skill_is_kept_and_backups_are_never_overwritten(self):
        folder = self.skill(SKILLS[0])
        folder.mkdir(parents=True)
        for text in ("mine 1", "mine 2"):
            (folder / "SKILL.md").write_text(text)
            done = self.run_script("--no-hook")
            self.assertEqual(done.returncode, 0, done.stderr)
        backups = sorted(p.read_text() for p in folder.glob("SKILL.md.*.bak"))
        self.assertEqual(backups, ["mine 1", "mine 2"])
        # An unchanged skill makes no new backup.
        self.run_script("--no-hook")
        self.assertEqual(len(list(folder.glob("SKILL.md.*.bak"))), 2)
        self.assertEqual(list(folder.glob(".SKILL.md.*")), [])  # no temp files left

    def test_a_linked_skill_folder_is_left_alone(self):
        clone = self.dir / "clone-skill"
        clone.mkdir()
        (clone / "SKILL.md").write_text("from my clone")
        self.skill(SKILLS[0]).parent.mkdir(parents=True)
        self.skill(SKILLS[0]).symlink_to(clone)
        done = self.run_script("--no-hook")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual((clone / "SKILL.md").read_text(), "from my clone")
        self.assertEqual(sorted(p.name for p in clone.iterdir()), ["SKILL.md"])
        self.assertIn("it is a link", done.stdout)
        self.assertTrue((self.skill(SKILLS[1]) / "SKILL.md").is_file())

    def test_a_stale_revpoll_earlier_on_path_is_not_used(self):
        stale = self.dir / "stale"
        stale.mkdir()
        self._write(stale / "revpoll", STALE_REVPOLL)
        done = self.run_script("--no-skills", extra_path=[stale])
        self.assertEqual(done.returncode, 0, done.stderr)
        lines = self.log_lines()
        self.assertFalse(any(l.startswith("stale") for l in lines), lines)
        self.assertTrue(any(l.startswith("fresh install-hook") for l in lines), lines)
        self.assertIn("another revpoll comes first", done.stdout)

    def test_bad_input_is_refused_before_installing(self):
        for args in (["--frob"], ["--agent", "vim"], ["--ref", "main;rm -rf ~"], ["--agent"]):
            done = self.run_script(*args)
            self.assertNotEqual(done.returncode, 0, args)
        self.assertEqual(self.log_lines(), [])

    def test_a_failed_skill_download_stops_and_leaves_no_temp_file(self):
        done = self.run_script("--no-hook", env={"REVPOLL_RAW": f"file://{self.dir}/nowhere"})
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("could not download", done.stderr)
        self.assertEqual(list(self.skill(SKILLS[0]).glob(".SKILL.md.*")), [])

    def test_help(self):
        done = self.run_script("--help")
        self.assertEqual(done.returncode, 0)
        self.assertIn("--skills-dir", done.stdout)
        self.assertEqual(self.log_lines(), [])


if __name__ == "__main__":
    unittest.main()
