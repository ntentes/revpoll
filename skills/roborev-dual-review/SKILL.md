---
name: roborev-dual-review
description: Use when the user wants roborev to review every commit with two reviewer models (a two-member panel), to swap one member of an existing panel, or to undo that, so that revpoll can compare the two.
---

# Set up two roborev reviewers

revpoll never configures roborev; this skill is for you, the agent, using
roborev's own commands. `roborev config set` cannot change panels, so the
panel is edited in roborev's config file: `~/.roborev/config.toml`, or
`$ROBOREV_DATA_DIR/config.toml` when that is set.

## 1. Look first

The commands in this skill are bash (they use `printf %q`); run them with
bash. Work out roborev's data directory first, so every later command reads
and writes the same config:

    # roborev takes ROBOREV_DATA_DIR literally; revpoll runs it from home, so a relative value is relative to home
    dir=$(CDPATH= cd -- "$HOME" && CDPATH= cd -- "${ROBOREV_DATA_DIR:-.roborev}" && pwd -P) || exit 1
    [ -n "${ROBOREV_DATA_DIR:-}" ] && export ROBOREV_DATA_DIR="$dir"   # absolute from here on
    roborev config list --global --show-origin
    roborev doctor

Read the `[review]`, `[review.subagents.*]` and `[review.panels.*]` blocks of
"$dir/config.toml" and tell the user what is set today. Back it up beside it,
keeping earlier backups, and give the user the exact undo command now, with
both paths written out, so it still works in a new shell later:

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

    scratch=$(mktemp -d) && cd "$scratch" && git init -q && echo "x = 1" > a.py \
      && git add a.py && git commit -qm "probe" \
      && [ "$(git rev-parse --show-toplevel)" = "$(cd "$scratch" && pwd -P)" ] \
      && roborev review HEAD --panel none --agent <agent> --model <model> [--reasoning <level>] --wait

Keep the probe in that one chain: if any step fails, nothing is reviewed. Run
every probe the same way, from inside "$scratch" only.

Both must finish with a real review. If one fails (unknown model, missing
access, a provider that does not serve it), stop and tell the user; do not add
it to the panel.

## 4. Edit the config

Add one block per reviewer and a panel that lists both, and point reviews at it:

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

Keep any existing keys in those sections. Ask the user about `allow_failure`:
with `true`, a commit still gets a review when one member fails, but revpoll
then counts that commit in a one-model line-up, outside the comparison.

## 5. Check

    roborev config validate --global
    roborev doctor

If reviews still use the old setup, `roborev daemon restart`.

## 6. Prove it

    revpoll baseline   # on a fresh install this starts scoring now; it never moves an existing start

The proof is the next real review in the user's project: from now on the
panel reviews every commit anyway, and a real review keeps synthetic data off
the scoreboard. With the user's go-ahead, wait for the post-commit review of
their next commit (or run `roborev review HEAD --wait` in their project), then

    roborev job show --job <id>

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

Repeat the undo command printed in step 1 (both paths and the data directory
written out, so it restarts the right daemon from any shell).
