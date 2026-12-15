---
name: roborev-dual-review
description: Use when the user wants roborev to review every commit with two reviewer models (a two-member panel), to swap one member of an existing panel, or to undo that, so that revpoll can compare the two.
---

# Set up two roborev reviewers

revpoll never configures roborev; this skill is for you, the agent, using
roborev's own commands. `roborev config set` cannot change panels, so the
panel is edited in roborev's config file: `~/.roborev/config.toml`, or
`$ROBOREV_DATA_DIR/config.toml` when that is set.

If the user asks to undo a setup, skip to step 7.

## 1. Look first

The commands in this skill are bash (they use `printf %q`); run them with
bash. Shell state does not carry between the separate commands you run, so
start every later command block with the next two lines (recompute `dir` and
export `ROBOREV_DATA_DIR`), or write the value out. Work out roborev's data
directory first, so every command reads and writes the same config:

    # roborev takes ROBOREV_DATA_DIR literally; revpoll runs it from home, so a relative value is relative to home
    dir=$(CDPATH= cd -- "$HOME" && CDPATH= cd -- "${ROBOREV_DATA_DIR:-.roborev}" && pwd -P) || exit 1
    [ -n "${ROBOREV_DATA_DIR:-}" ] && export ROBOREV_DATA_DIR="$dir"   # absolute from here on
    [ -d "$dir" ] && [ -f "$dir/config.toml" ] || { echo "no roborev config in $dir"; exit 1; }
    roborev config list --global --show-origin
    roborev doctor

If the data directory or config.toml does not exist, stop and tell the user
that roborev has not been set up (`roborev init`, `roborev doctor`). In
`roborev doctor`, look for failed or warning checks for the agents you will
use. `roborev config list` output includes secrets (API keys, auth keys) and
the free-text review guidelines: summarise the structure to the user and never
repeat a secret value.

Read the `[review]`, `[review.subagents.*]` and `[review.panels.*]` blocks of
"$dir/config.toml" and tell the user what is set today. Back it up beside it,
keeping earlier backups; if the backup fails, stop: do not edit without one.
Give the user the exact undo command now, with both paths written out, so it
still works in a new shell later. Say that it copies the whole backup over the
current config, so it is only right if nothing else was changed since;
otherwise use step 7:

    mkdir -p "$dir/backups"
    backup="$dir/backups/config.toml.pre-dual-$(date -u +%Y%m%dT%H%M%SZ)"
    (umask 077 && cp "$dir/config.toml" "$backup") \
      && printf 'undo: cp %q %q && ROBOREV_DATA_DIR=%q roborev daemon restart\n' \
           "$backup" "$dir/config.toml" "$dir"

## 2. Agree the two reviewers

Ask the user which two. Suggest models from different families: two models
that think alike miss the same things. Only use agents (harnesses) that are
installed and that the user's organisation allows; never install a new tool
without asking. `roborev review --help` lists the agents roborev supports.

## 3. Try each one alone, on a scratch repository

Probe in a throwaway repository with one trivial commit, so no project code
goes to a candidate that may be rejected and no stray one-model reviews land
in the project's scoreboard:

    dir=$(CDPATH= cd -- "$HOME" && CDPATH= cd -- "${ROBOREV_DATA_DIR:-.roborev}" && pwd -P) || exit 1
    [ -n "${ROBOREV_DATA_DIR:-}" ] && export ROBOREV_DATA_DIR="$dir"   # absolute from here on
    g="env -u GIT_DIR -u GIT_WORK_TREE -u GIT_INDEX_FILE -u GIT_COMMON_DIR -u GIT_OBJECT_DIRECTORY git"   # inherited GIT_* variables must not point git at the user's repository
    scratch=$(CDPATH= cd -- "$(mktemp -d)" && pwd -P) && echo "scratch: $scratch" && cd "$scratch" && $g init -q && echo "x = 1" > a.py \
      && $g add a.py && $g commit -qm "probe" \
      && [ "$($g rev-parse --show-toplevel)" = "$(cd "$scratch" && pwd -P)" ] \
      && env -u GIT_DIR -u GIT_WORK_TREE -u GIT_INDEX_FILE -u GIT_COMMON_DIR -u GIT_OBJECT_DIRECTORY roborev review HEAD --panel none --agent <agent> --model <model> [--reasoning <level>] --wait

Keep the probe in that one chain: if any step fails, nothing is reviewed. Run
every probe the same way, from inside "$scratch" only (use the path printed
as `scratch:` if a later command needs it). Delete the scratch directory when
you are done, also when a probe fails (`rm -rf "$scratch"`, only that path).

Both must finish with a real review. If one fails (unknown model, missing
access, a provider that does not serve it), stop and tell the user; do not add
it to the panel.

## 4. Edit the config

Before writing, show the user the planned TOML changes and get a yes.

Edit the existing tables in place; do not append. If `[review]`,
`[review.panels]` or a panel or subagent with the chosen name already exists,
change those keys there and keep the panel's existing `synthesis_*` keys.
Never add a second table with the same name: the TOML becomes invalid
("invalid global config TOML"). If a panel with the chosen name already
exists and is used for something else (another `members` list, or not the panel
the user means), pick a new panel name or ask. Choose subagent names no other
panel uses (check every `members` list), or ask before changing one that
another panel also uses. When swapping one member, change only `agent`,
`model`, `provider` and `reasoning` and keep that subagent's existing
`instructions`, `timeout` and other keys. The result should have one block per reviewer and a panel that
lists both, with reviews pointed at it:

    [review]
    default_panel = 'dual'
    hook_review_panel = 'dual'

    [review.subagents.first]
    agent = '<agent>'
    model = '<model>'
    provider = ''
    reasoning = '<level or empty>'
    review_type = 'default'
    instructions = ''
    allow_failure = false
    non_voting = false
    timeout = ''

    [review.subagents.second]
    # the same keys for the second reviewer

    [review.panels]
    [review.panels.dual]
    members = ['first', 'second']

Ask the user about `allow_failure`:
with `true`, a commit still gets a review when one member fails, but revpoll
then counts that commit in a one-model line-up, outside the comparison.

## 5. Check

    roborev config validate --global
    roborev doctor

`config validate` checks structure only; the step 3 probes are what check
the models.

If reviews still use the old setup, `roborev daemon restart`.

## 6. Prove it

    revpoll baseline   # only shows the start; the first revpoll command on a fresh install opens the ledger and starts scoring. Never use `baseline now`: it moves an existing start

The proof is the next real review in the user's project: from now on the
panel reviews every commit anyway, and a real review keeps synthetic data off
the scoreboard. Check the project has roborev's post-commit hook (`roborev
init` installs it; `roborev doctor` reports it), so future commits are
reviewed automatically. With the user's go-ahead, wait for the post-commit
review of their next commit (or run `roborev review HEAD --wait` in their
project), then find `<id>` and show the job:

    roborev job list --repo <project path> --limit 5
    roborev job show --job <id>

`roborev job list --repo` takes the repository path, while `revpoll compare
--repo` (below) takes roborev's project name. `revpoll report` does not show
project names: get it from `revpoll pending --all` (it prints each review's
project) or from roborev's job output; it is usually the repository's directory
name. The
job to show is the panel's merged (parent) job, not a member job.

Both members must have completed (a failed member means the setup failed, even
with `allow_failure`). Then

    revpoll compare --repo <project> --since $(date -u +%Y-%m-%d)

must list a two-model line-up whose two labels are the two models (as revpoll
names them, after any `model_aliases`), with that review counted. Tell the
user that the step-3 probe reviews may now be in revpoll's ledger: if scoring
had already started, unfiltered `revpoll report` counts them in each model's
one-reviewer line-up, which can shift those rates when that line-up is small;
`--repo <project>` leaves them out. Delete the scratch directory.

## 7. Tell the user how to undo it

Simple case: repeat the undo command printed in step 1 (both paths and the
data directory written out, so it restarts the right daemon from any shell).

If that line is lost, or the config has changed since: recompute `dir` as in
step 1 and pick the backup taken before the setup (the newest
`config.toml.pre-dual-*` in `$dir/backups` that predates it; ask the user if
unsure). Show `diff <backup> "$dir/config.toml"`. If the diff shows only the
panel setup changed, copy the backup over the config and restart; if other
settings changed too, restore only the `[review]` panel and subagent parts by
hand. Restart with the data directory set:

    ROBOREV_DATA_DIR="$dir" roborev daemon restart
