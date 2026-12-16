# revpoll

[![tests](https://github.com/ntentes/revpoll/actions/workflows/tests.yml/badge.svg)](https://github.com/ntentes/revpoll/actions/workflows/tests.yml)

A scoreboard for [roborev](https://roborev.io) reviewers. It records what your
coding agent decided about each review finding, and reports which reviewer
models produce findings that were actually worth acting on.

Counting raised findings rewards noise. `revpoll` counts what survives triage.

**Two reviewers, one comparison:** Have roborev review every
commit with two models at once, triage as usual, and revpoll helps you decide which
one is worth keeping: how often each was wrong, how much each found that
mattered, and whether each caught the other's serious findings. The
[`roborev-dual-review`](skills/roborev-dual-review/SKILL.md) skill sets up the
panel; `revpoll compare` reads the result, and the
[`revpoll-compare-report`](skills/revpoll-compare-report/SKILL.md) skill turns
it into a page you can share. See [Comparing two reviewers](#comparing-two-reviewers).

## Install

Python 3.11 or later, no dependencies. roborev v0.75 or later.

```sh
curl -LsSf https://raw.githubusercontent.com/ntentes/revpoll/main/install.sh | sh
```

That installs revpoll (with [uv](https://docs.astral.sh/uv/) if you have it,
else pipx, else `pip --user`), runs `revpoll install-hook` for Claude Code and
copies the two [skills](#skills) into `~/.claude/skills`. Options go after
`sh -s --`:

```sh
curl -LsSf https://raw.githubusercontent.com/ntentes/revpoll/main/install.sh | sh -s -- --agent codex
# --agent claude-code|codex|copilot   which agent's hook to install (default claude-code)
# --no-hook / --no-skills             leave those out
# --ref v0.1.0                        a tag, branch or commit instead of main
# --skills-dir DIR                    where skills go (needed for codex or copilot)
```

[`install.sh`](install.sh) is short; read it first if you prefer. To install
by hand:

```sh
uv tool install "git+https://github.com/ntentes/revpoll.git"
# or: pipx install "git+https://github.com/ntentes/revpoll.git"
# or, from a clone: python3 -m pip install --user -e .
revpoll install-hook                  # Claude Code
revpoll install-hook --agent codex    # Codex
revpoll install-hook --agent copilot  # GitHub Copilot CLI
```

`install-hook` also starts the clock: the scoreboard counts reviews completed
from that moment on. Reviews roborev made before revpoll was installed were
triaged, if at all, without it, so they are left out of the report and of
`pending` rather than shown as unjudged. See [Baseline](#baseline).

Running `install-hook` again, after an update or a reinstall, keeps the
baseline of the first install and says so. See [Update](#update).

`install-hook` adds one pre-tool-use entry to that agent's hook config and
keeps a one-time backup of any file it edits. `revpoll uninstall-hook [--agent
NAME]` removes it. Install it for each agent you triage with.

| Agent | File it edits |
|---|---|
| `claude-code` (default) | `~/.claude/settings.json` |
| `codex` | `~/.codex/hooks.json`; then run `/hooks` in Codex to trust it |
| `copilot` | `~/.copilot/hooks/revpoll.json` (a file of its own) |

No harness lets a hook carry a name. What identifies this one is its command,
which contains `revpoll hook` and is what a harness shows when it asks you to
review or trust a hook. The Claude Code and Codex entries also carry a
`statusMessage`, "revpoll: checking roborev review verdicts", which those
harnesses may show while the hook runs; the hook usually finishes too quickly
for it to appear. Copilot CLI has no such field; its hook is the file
`revpoll.json`. Re-run `install-hook` to add the label to an entry installed
by an older version.

The commands themselves work from any agent that can run a shell. Only the
hook is specific to a harness; without one, use `revpoll pending` to catch up.

## Update

Install the new version over the old one, then run `install-hook` again for
each agent you use:

```sh
curl -LsSf https://raw.githubusercontent.com/ntentes/revpoll/main/install.sh | sh   # repeat your original options: sh -s -- --agent codex ...
```

The installer runs `install-hook` itself. By hand instead:

```sh
uv tool install --reinstall --refresh "git+https://github.com/ntentes/revpoll.git"
# or: python3 -m pip install --user --force-reinstall "git+https://github.com/ntentes/revpoll.git"
# or, for an editable install from a clone: git pull
revpoll install-hook                  # with --agent NAME for each agent you use
```

The version number does not change between commits, so a plain upgrade may
decide nothing is new; the forms above reinstall regardless.

Updating and reinstalling leave `~/.revpoll` alone, so the ledger, its
verdicts and its baseline carry over. `install-hook` reports which case it
found:

- "Scoring starts from ...": a first install; the clock starts now.
- "revpoll was already set up here: scoring still starts from ...": the
  baseline of the earlier install is kept.
- "... set up here by an earlier version, which recorded no start": the
  baseline was worked out from that version's ledger. See
  [Baseline](#baseline) for how, and check that it is the one you want.

`uninstall-hook` also leaves the ledger alone. To start over, either:

- run `revpoll baseline now`. Unjudged reviews from before then drop out;
  reviews you have recorded verdicts for stay on the scoreboard. (`revpoll
  report --since YYYY-MM-DD` limits one report to reviews completed on or
  after that UTC date.)
- or discard everything: with no session using revpoll, delete the ledger,
  `~/.revpoll/ledger.db` (or the path in `REVPOLL_DB`), together with any
  file beside it that has the same name plus `-journal`, `-wal` or `-shm`
  (`ledger.db-journal`, or `scores.sqlite-wal` for a ledger called
  `scores.sqlite`). To keep a copy, move all of those files together without
  renaming them, never the main file alone. Then
  run `revpoll baseline` straight away: it creates the new ledger, and the
  clock starts when it does, not when the old one was removed. Leave
  `~/.revpoll/settings.json` in place; it holds your settings.

To remove revpoll entirely:

1. `revpoll uninstall-hook`, once per agent you installed it for
   (`--agent codex`, `--agent copilot`).
2. `uv tool uninstall revpoll` (or `pipx uninstall revpoll`, or
   `python3 -m pip uninstall revpoll`).
3. The skills, if the installer copied them: delete `SKILL.md` in
   `~/.claude/skills/roborev-dual-review` and
   `~/.claude/skills/revpoll-compare-report` (or in your `--skills-dir`), then
   the folders if nothing else, such as a `SKILL.md.*.bak`, is left in them. If
   you linked those folders to a clone instead, delete only the links.
4. `~/.revpoll` holds the ledger and settings; delete it only if you want them
   gone.

## How it fits your workflow

1. A commit triggers whatever review roborev is configured for: one reviewer,
   or a panel whose findings roborev merges.
2. Your agent triages with `/roborev-fix`, as before.
3. The agent runs `revpoll record <job>` with a verdict for each finding.
4. The agent closes the review. The hook allows it once every finding has a
   final verdict; until then it blocks the close and says exactly what to run.
5. `revpoll report` shows the scoreboard.

revpoll never configures roborev. It scores whatever reviewers roborev runs.

## Commands

```sh
revpoll findings 205        # the review's findings, numbered
revpoll record 205 <<'EOF'  # one verdict per finding
[{"finding": 1, "verdict": "fix",     "impact": "high", "reason": "bound the LIKE pattern"},
 {"finding": 2, "verdict": "decline", "impact": "low",  "reason": "tests come with the export rewrite"},
 {"finding": 3, "verdict": "invalid", "why": "intentional", "reason": "capped to one page by design"}]
EOF
revpoll check 205           # exit 0 when every finding has a final verdict
revpoll pending             # closed reviews whose findings were never recorded
revpoll baseline            # when scoring starts on this machine
revpoll report              # the scoreboard
revpoll report --since 2026-11-01 --repo my-project --by-harness --json
revpoll models              # reviewer models seen, and how aliases map them
revpoll compare             # two models on the same commits, side by side
revpoll compare --lineup model-a model-b --html report.html
```

For a panel, the job is the merged review, the one `/roborev-fix` works from.

`revpoll pending` is the catch-up list: reviews that were closed with findings
still unjudged, whether because no hook was installed or because the close
came from roborev's TUI. It prints a review id for each; `findings`, `record`
and `check` take `--review <id>` in place of a job number. `--all` also lists
reviews that are still open.

### Verdicts

| Verdict | Meaning |
|---|---|
| `fix` | The code changed |
| `decline` | True, but not worth fixing now |
| `invalid` | Wrong, stale, or an intentional choice |
| `ask` | Undecided; the review stays open |

For `invalid`, also give `"why"`: `wrong` (the reviewer misread or was
mistaken), `stale` (already fixed, or about code that has changed) or
`intentional` (a deliberate choice or a settled decision). It is optional;
`revpoll compare` groups invalid verdicts without it by the words of their
reason (see `invalid_reason_groups` under [Settings](#settings)).

### Impact

Required for `fix` and `decline`. It answers: what would have happened if this
had shipped unnoticed? The agent rates it independently of the reviewer's own
severity.

| Impact | Meaning |
|---|---|
| `critical` | Data loss, a security hole, or wrong results reaching users or decisions |
| `high` | A real bug on a common path that someone would have hit |
| `medium` | A real bug on an edge case or unusual input |
| `low` | No wrong behaviour today: a robustness, maintainability, test or style gap |

## Baseline

The baseline is the moment scoring starts on a machine. It is recorded when
the ledger is created, which `install-hook` does.

```sh
revpoll baseline                        # show it
revpoll baseline now                    # start counting from this moment
revpoll baseline 2026-11-25             # or from a date (UTC)
revpoll baseline 2026-11-25T00:25:22Z   # or from an exact UTC time
```

- A review completed before the baseline is not counted and not listed by
  `pending`.
- It is counted once verdicts are recorded for it, so an older review can
  still be judged on purpose: `revpoll record <job>` works for any review.
- The hook does not look at the baseline: closing any review with unrecorded
  findings is still blocked, and recording them makes that review count.
- No review completed up to the last pre-v0.75 failing review is counted,
  whatever the baseline, unless verdicts are recorded for it. (Old passing
  reviews look like new ones; only the old failing ones can be told apart.)
  A baseline set earlier than that review is stored, and `revpoll baseline`
  says that the later cutoff is the one in force.
- Once set, the baseline is kept until you move it: updating or reinstalling
  revpoll does not change it. The one thing that can still push the start of
  scoring later is the rule above, if roborev later reports a pre-v0.75
  failing review newer than the baseline; `revpoll baseline` shows the later
  of the two.
- A ledger created by a version of revpoll from before the baseline existed
  gets one the first time a newer version opens it: its first judged review,
  or, if nothing was judged, the cutoff that version was using (`scored_since`
  in the ledger, which some people set by hand). With neither, it starts at
  that moment.

Every report ends with the baseline in use.

## Reading the report

The report prints one table per **line-up**: the set of models that completed
a review of the same commits. Every model in a table reviewed exactly the same
commits, so the rows compare like with like. A single reviewer is a line-up of
one. If a panel member fails on a commit, that review goes to the smaller
line-up of the members that completed.

| Column or line | Meaning |
|---|---|
| Raised | Findings in the review that are attributed to the model (for a panel, after roborev's merge) |
| Judged | Of those, findings with a final verdict |
| Valid | (fix + decline) / judged |
| Fix rate | fix / judged |
| Unique valid | Valid findings only this model raised |
| Missed valid | Valid findings in the line-up that this model did not raise |
| Passed | Reviews that the model's own review passed with no findings, as "2 of 4" (for a panel, before the merge) |
| Invalid/review | Noise: invalid findings per review |
| valid by impact | Valid findings at each impact level |
| severity calibration | The reviewer's own label against the recorded impact: over-rated, matched, under-rated |
| left out | Findings calibration cannot use: raised by several models, or not traceable to the reviewer's own label |
| low sample | Fewer judged findings than `min_samples`; read the rates with care |

Calibration uses each reviewer's own severity, taken from its own output,
because roborev's merge step can change a finding's severity.

A reviewer with a non-default review type is a different row, labelled with
the type: `gpt-6-astra [design]`, `gpt-5.6-sol [security]`. roborev gives a
design or security reviewer a different job from a code reviewer, so their
numbers are kept apart, in line-ups of their own. For a panel member the type
comes from roborev's export. For a single reviewer the export leaves it out,
and revpoll learns it the first time the review is looked up by job number:
when the hook checks a close (with `enforce` on), or on any `revpoll check`,
`findings` or `record` given a job number. Until then such a review counts as
default.

The harness (roborev's `agent`: Codex, Copilot CLI and so on) is always shown.
By default a model that moves between harnesses stays in the same table;
`--by-harness` gives each harness and model its own.

Nothing is saved as a file: the report is rebuilt from the ledger each time.
Redirect `--json` output to keep a copy.

## Comparing two reviewers

`revpoll compare` takes every line-up of exactly two models (the same reviews
`report` counts, with the same aliases and verdict rules) and sets the two
side by side:

- **Invalid findings** per 100 reviews, split by why (stale, intentional or
  wrong) for everything each raised; for what it raised on its own, the total
  (and, in the HTML page and JSON, how many were wrong).
- **Valid findings** per 100 reviews, how serious they were, and how many were
  fixed rather than declined.
- **Coverage**: of each model's valid findings at each impact, how many the
  other also raised. Critical and high count fixed findings only. Coverage at
  each impact is in the HTML page and JSON; plain text shows the
  critical-and-high summary.

`--json` prints the counts, `--html FILE` writes a self-contained page,
`--notes FILE` (with `--html`) adds a hand-written list of the serious
findings only one model raised, and `--details` prints the text of the fixed
critical and high findings only one model raised, here only, for drafting that
list. The list may name fewer findings than the counts show. `--json` and
`--html` hold counts only, never review text; the page also shows the notes
you supply. `--lineup MODEL MODEL` (repeatable), `--repo`, `--since` and
`--until` narrow it. Dates are UTC, and `--until` is exclusive: to include 15
December, pass `--until 2026-12-16`.

## Settings

`~/.revpoll/settings.json` (or the path in `REVPOLL_SETTINGS`):

```json
{
  "enforce": true,
  "min_samples": 20,
  "model_aliases": {
    "gpt-5.6": ["gpt-5.6-sol", "openai/gpt-5.6", {"harness": "copilot", "model": "auto"}]
  },
  "invalid_reason_groups": {
    "stale": ["stale", "already fixed"],
    "intentional": ["intentional", "by design"]
  }
}
```

- `enforce`: set to `false` to stop the hook blocking closes.
- `min_samples`: judged findings below which a row is marked low sample.
- `model_aliases`: one chosen name for several spellings of the same model. A
  string matches on any harness; an object matches on one harness only and
  wins over a string. Aliases apply when the report is built, so changing one
  regroups past results. `revpoll models` shows the spellings in the ledger.
- `invalid_reason_groups`: for invalid verdicts recorded without `why`, the
  words (matched at the start of a word) that put a reason in the stale or
  intentional group; anything else counts as wrong. Setting a group replaces
  its default list.

The ledger is `~/.revpoll/ledger.db` (or the path in `REVPOLL_DB`). It uses
SQLite's rollback journal, which relies only on file locks. That makes it
usable on a home directory shared between machines, provided the filesystem
gives real cross-host file locking (some network filesystems do when mounted
with cross-host locking; a mount with client-local locks does not). A ledger created in WAL mode by an earlier
version is converted the next time it is opened. If another session has it
open at that moment the command stops and asks you to try again, rather than
write to a WAL ledger that another machine may be using.

## When roborev does not answer

revpoll reads reviews through the `roborev` command, which talks to roborev's
daemon. Each call is given 20 seconds. Inside a hook a call gets 8 and all of
a hook's calls together get 15; each wait on a ledger that another session has
locked is 3 seconds; and the hook stops checking after 20 seconds in all,
letting any remaining closes through with a warning. That keeps it inside its
harness's own limit of about 30. If roborev does not answer:

- `report`, `models` and `pending` say so and show what the ledger already
  holds; `findings`, `record` and `check` stop with the reason.
- The hook lets the close through with a one-line warning.
- If roborev's daemon wrote its log in the last two minutes, the message says
  the daemon is probably running where this session cannot reach it. That is
  what happens on a home directory shared between machines, such as hosted
  IDE sessions that each run in their own container: only the session that
  started the daemon can reach it. Stop it there, or run revpoll there.

A review that recorded no model, as older roborev versions did when the
harness's default model was used, is counted under `<harness>-default`, for
example `copilot-default`. Map it to the real model with a `model_aliases`
entry if you know which it was.

## Known gaps

- Reviews closed by `roborev fix`, `roborev refine`, the roborev TUI or web
  UI, or roborev's MCP tools do not pass through the hook. They show up in the
  report as unjudged findings.
- A close aimed at another roborev daemon (`--server`, `ROBOREV_DATA_DIR`) is
  let through with a warning, not checked.
- The Claude Code hook has blocked a real close from inside Claude Code. The
  Codex and Copilot CLI hooks have not yet been triggered from inside their
  harnesses: each follows that harness's documented hook protocol (for Copilot
  CLI, the installed CLI's own `copilot help hooks`), and the hook command has
  been exercised by piping each payload shape into it.
- A single-reviewer design or security review that is recorded with `--review`
  and never looked up by job number is counted as a default review.
- The hook reads the command the agent is about to run. A close hidden
  inside `bash -c "..."`, a `$(...)` substitution or a script is not seen. The
  hook is a reminder for a cooperative agent, not a security boundary.
- The hook checks the ledger's copy of a review and refreshes it only when the
  review is new to the ledger, so that closing stays fast.
- Reviews made before roborev v0.75 have no structured findings and are not
  scored.
- Cost per valid finding appears only when roborev reports a cost.
- If roborev's output changes shape, affected reviews are listed under
  "skipped" in every report until revpoll can read them.

## Skills

Two agent skills ship in `skills/`:

- `roborev-dual-review`: set up, change or undo a two-reviewer roborev panel.
- `revpoll-compare-report`: produce the two-reviewer comparison and publish it.

revpoll itself never configures roborev; the skills are instructions your
agent follows with roborev's and revpoll's own commands. The
[installer](#install) copies them into `~/.claude/skills` (or `--skills-dir`).
From a clone you can link them instead, so they follow `git pull`:

    mkdir -p ~/.claude/skills
    ln -s "$PWD/skills/roborev-dual-review" ~/.claude/skills/
    ln -s "$PWD/skills/revpoll-compare-report" ~/.claude/skills/

## Development

```sh
python3 -m unittest discover -s tests -v
```

Tests run against sanitised roborev output in `tests/fixtures/` and need no
roborev daemon. See `tests/fixtures/README.md` for how each was captured.

Design notes: `docs/superpowers/specs/`.

## License

MIT. See [LICENSE](LICENSE).
