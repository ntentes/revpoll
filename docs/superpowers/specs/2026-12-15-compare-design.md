# `revpoll compare` and the comparison-report skill — design

Date: 2026-12-15. Status: approved in conversation with the owner.

## Purpose

When two reviewer models review the same commits, show how often each was
wrong, how often each was right and how serious its valid findings were, and
whether each caught the other's serious findings. Output a text summary, JSON,
or a self-contained HTML page that can be published anywhere (Posit Connect
included), plus a skill that walks an agent through producing and publishing it.

This was first built by hand outside revpoll (a Quarto page reading the ledger
directly). Moving it into revpoll lets it use revpoll's own line-up grouping,
model aliases, baseline and final-verdict rules, so its totals always agree
with `revpoll report`.

## Scope

1. A structured `why` on invalid verdicts.
2. A new `revpoll compare` command and `revpoll/compare.py` module.
3. A new `invalid_reason_groups` setting for verdicts recorded without `why`.
4. A skill, `skills/revpoll-compare-report/SKILL.md`.
5. A second skill, `skills/roborev-dual-review/SKILL.md`, that helps an agent
   configure a two-reviewer roborev panel.
6. Tests, and a README update that presents the two-reviewer comparison as
   revpoll's main use, near the top.

No change to how reviews are synced or how `report` counts.

## 1. `why` on invalid verdicts

- `revpoll record` accepts an optional `"why"` on an `invalid` entry: one of
  `wrong` (the reviewer misread the code or was mistaken), `stale` (already
  fixed, or about code that has since changed) or `intentional` (the behaviour
  is a deliberate choice or an already-made decision). Case-insensitive.
- `why` on a `fix`, `decline` or `ask` entry is an error, like `impact` on
  `invalid`. A `why` outside the three values is an error.
- It stays optional so existing agents and scripts keep working. The record
  help, the README and the hook's block message ask for it on invalid verdicts.
- Ledger: a nullable `why TEXT` column on `verdicts`, added on open when
  missing (`ALTER TABLE ... ADD COLUMN`; a concurrent "duplicate column" error
  from another session doing the same is treated as success). Older revpoll
  versions name their columns when reading and inserting, so they keep working
  on a migrated ledger and leave `why` empty.
- `Verdict` gains `why: str | None = None` (last field, defaulted, so existing
  constructors are unchanged).

## 2. `revpoll compare`

```
revpoll compare [--since D] [--until D] [--repo NAME] [--lineup A B]...
                [--json | --html FILE [--notes FILE]] [--details]
```

`--lineup A B` (repeatable) keeps only the named two-model line-ups; the two
labels are separate arguments, in either order, so a label that itself contains
" + " is never ambiguous. An unknown line-up is a usage error that lists the
ones available.

Same reviews as `report` (`ops.scored_reviews`, same `--since/--until/--repo`),
grouped by line-up with `report.labels_for` and the model aliases. Only
line-ups of exactly two models are compared; others are ignored (the text
output says how many line-ups were skipped). A finding's verdict is the one
`report._final_verdict` picks.

Per line-up: `lineup` (the two labels, sorted), `reviews`, `first`/`last`
(earliest and latest `completed_at`), `unjudged` (findings without a final
verdict, including unattributed ones, as in `report`), `unattributed` (findings
with no `raised_by`; left out of every member and coverage count, as in
`report`).

Per member, two scopes — `all` (every finding the member raised) and `alone`
(findings only that member raised):

- `raised`, `judged`, `fix`, `decline`, `invalid`
- `invalid_by_reason`: `stale`, `intentional`, `wrong` counts. `why` when
  recorded; otherwise the `invalid_reason_groups` keyword rule (section 3).
- `invalid_reason_from_keywords`: how many of those invalid verdicts had no
  `why` and were grouped by keyword.
- `invalid_labelled_high_plus`: invalid findings whose (merged) severity is
  high or critical.
- `valid_by_impact`, `fixed_by_impact`: per impact.

Coverage, per member and impact: `n` (the member's valid findings at that
impact; for critical and high, fixed findings only, so declined or invalid
ones never count as "important") and `also` (how many of those the other
member also raised).

Rates are not stored; renderers compute them (per 100 reviews of the line-up,
shares of judged or valid findings).

### Outputs

- Text (default): per line-up, a compact block with the counts above and the
  key rates.
- `--json`: `{"lineups": [...], "skipped_lineups": N, "unreadable_reviews": N,
  "scored_from": ...}`. Counts only; never finding text, locations or verdict
  reasons. `unreadable_reviews` comes from the existing unread-review handling
  (`ops.unread_notes`, which gains `since`/`until` so rows with a known
  completion time outside the window are not counted; rows whose time cannot
  be read still count); text and HTML show a warning when it is not zero,
  without review ids or parser messages.
- `--html FILE`: one self-contained HTML file (inline CSS, no scripts, no
  external requests). Sections: intro (snapshot time, what fixed / declined /
  invalid / valid mean, per line-up reviews, dates, unjudged count, unreadable
  reviews warning), invalid
  findings per 100 reviews by reason, valid findings per 100 reviews with
  impact mix and % fixed, coverage by impact with simple CSS bars, optional
  notes, and "how to read this" (small samples; verdicts not blind; how many
  invalid reasons were grouped by keyword). All text is HTML-escaped.
- `--notes FILE` (with `--html`): JSON written by the agent and approved by the
  user, e.g.

  ```json
  {"written": "2026-12-15",
   "lineups": [{"models": ["gemini-4-carbon", "openai.gpt-6.2-astra"],
     "counts": {"openai.gpt-6.2-astra": {"critical": 1, "high": 8}, "gemini-4-carbon": {"high": 1}},
     "items": [{"model": "openai.gpt-6.2-astra", "impact": "critical", "text": "..."}]}]}
  ```

  `counts` are the per-impact numbers of serious findings only that model
  raised when the notes were written. The page always says the list is
  hand-written as of `written`, and adds a warning when today's counts differ.
  A notes entry for a line-up that is not in the page is reported on stderr.
- `--details`: prints, to the terminal only, every critical or high fixed
  finding only one member raised: line-up, model, impact, project, commit,
  review id, location and problem text. For the agent drafting notes; it never
  goes into `--json` or `--html`, and it cannot be combined with them.

Exit codes as elsewhere: 0 on success (including "no two-model line-ups"),
1 for a usage error or unreadable notes file, 3 for ledger or roborev failures.

## 3. `invalid_reason_groups` setting

For invalid verdicts without `why`. Default:

```json
"invalid_reason_groups": {"stale": ["stale", "already fixed"], "intentional": ["intentional", "by design"]}
```

A reason matches a group when it contains one of its terms at the start of a
word, case-insensitively ("unintentional" does not match "intentional").
`stale` is tried before `intentional`; no match means `wrong`. Only the keys
`stale` and `intentional` are accepted; a malformed value is dropped with a
settings warning, as for `model_aliases`. A user whose reasons use other
phrasing adds terms (for example `"intentional": ["intentional", "by design",
"locked user decision"]`).

## 4. The skill

`skills/revpoll-compare-report/SKILL.md`, with frontmatter (`name`,
`description`) so Claude Code and other agents that read SKILL.md can load it.
Steps:

1. `revpoll compare` to see which two-model line-ups exist; agree with the user
   which line-ups, repository and dates to publish, and pass the same
   `--lineup`, `--repo`, `--since` and `--until` to every later command.
2. `revpoll pending --all --repo NAME` (open reviews count too), and judge only
   the listed reviews inside the agreed dates and line-up, so the numbers are
   complete; leave genuinely undecided ones and say so.
3. Spot-check the reason grouping: if `invalid_reason_from_keywords` is high,
   read a sample of reasons (locally) and suggest `invalid_reason_groups`
   terms.
4. Optionally draft notes from `revpoll compare --details`: one generic line per
   serious single-model finding, no code, file names, people or customer
   details; show them to the user and get approval before writing the file.
5. `revpoll compare --html report.html [--notes notes.json]`; open or
   screenshot it; check it contains no finding text, locations or reasons.
6. Publish only with the user's go-ahead: any static host, or Posit Connect as
   static content (e.g. `rsconnect::deployApp(appFiles = "report.html",
   appPrimaryDoc = "report.html")`), restricted to named users first, viewers
   added only when the user names them.

## 5. The dual-review skill

`skills/roborev-dual-review/SKILL.md`. revpoll itself still never configures
roborev: the skill is instructions for the user's agent, using roborev's own
commands. `roborev config set` cannot change panels or subagents, so the skill
edits `~/.roborev/config.toml` (or `$ROBOREV_DATA_DIR/config.toml`) directly.
Steps:

1. Look first: `roborev config list --global --show-origin`, the existing
   `[review.subagents.*]` and `[review.panels.*]` blocks, `roborev doctor`.
   Back up the config to an absolute path under the roborev data directory
   (a relative `ROBOREV_DATA_DIR` is relative to home, as revpoll treats it),
   never inside a checkout: `<data dir>/backups/
   config.toml.pre-dual-<UTC timestamp>`, created with owner-only permissions,
   so earlier backups are kept.
2. Agree the two reviewers with the user, preferring different model families.
   Use only agents and harnesses that are installed and allowed by the user's
   organisation; never install a new tool without asking.
3. Try each one alone, in a throwaway scratch repository holding one trivial
   commit (so no project code goes to a candidate that may be rejected, and no
   stray one-model reviews land in the project's scoreboard): `roborev review
   HEAD --panel none --agent <a> --model <m> [--reasoning <r>] --wait`. Drop a
   model that fails rather than add it.
4. Edit the config: one `[review.subagents.<name>]` block per reviewer (agent,
   model, provider, reasoning, review_type `default`, `non_voting = false`),
   a `[review.panels.<name>]` block with both as `members`, and
   `review.default_panel` / `review.hook_review_panel` set to it. Ask about
   `allow_failure`, explaining that a failed member puts that commit in a
   one-model line-up in revpoll.
5. Check: `roborev config validate --global`, `roborev doctor`; restart the
   daemon (`roborev daemon restart`) if it does not pick up the change.
6. Prove it: run `revpoll baseline` first (on a fresh install this starts the
   scoring clock before the test review; it never moves an existing one). The
   proof is the next real review in the user's project, with their go-ahead
   (the panel reviews every commit from now on, and a real review keeps
   synthetic data off the scoreboard): `roborev job show` must show both
   members completed (a failed member is a failed setup, even with
   `allow_failure`), and `revpoll compare --repo <project> --since <today>`
   must list a two-model line-up with those two models as revpoll labels them.
   The step-3 probes show up as one-review line-ups under the scratch project;
   say so.
7. Tell the user how to roll back: copy the backup over the config, restart the
   daemon.

Checked by having a fresh agent follow it against a copy of a real config in a
temporary `ROBOREV_DATA_DIR`, up to the probe step.

## 6. README

- Near the top, after the opening paragraphs: revpoll's main use is running two
  reviewers on every commit and finding out which one is worth keeping; point
  to the dual-review skill to set that up and to `revpoll compare` (and its
  skill) to read the result.
- A "Comparing two reviewers" section for the command, `why` in the Verdicts
  section and the record example, `invalid_reason_groups` in Settings.
- A "Skills" section: what each skill does and how to install it (symlink the
  folder into `~/.claude/skills/`, or the agent's equivalent).

## Testing

`tests/test_compare.py`, from the existing two-model fixtures (R205 and the
panel sample) and synthetic verdicts:

- all / alone counts and per-impact numbers match hand-computed values, and
  `all` fix/decline/invalid totals equal `report.build`'s row for the same
  line-up.
- Coverage: a declined high finding is excluded from `n`; a declined medium is
  included; `also` counts only shared findings.
- `why` wins over keywords; keyword fallback and `invalid_reason_from_keywords`;
  "unintentional" falls through to `wrong`.
- `record`: `why` accepted on invalid, rejected on fix/decline/ask and for
  unknown values; stored and read back.
- Ledger: an old ledger without the column is migrated on open; a verdict
  written without `why` reads back as None.
- HTML: well-formed enough to contain each section; no finding problem text,
  location or verdict reason appears; notes warning when counts differ, absent
  when they match; text is escaped.
- `--details` cannot be combined with `--json`/`--html`.
- `--lineup A B` keeps only the named pair (in either order); an unknown pair is
  a usage error; a second pair in the same repository and dates is excluded; a
  label containing " + " is matched exactly.
- `unread_notes` with `since`/`until` leaves out unreadable rows dated outside
  the window and keeps rows with no readable date.
- Unattributed findings without a verdict count in `unjudged`, matching
  `report`.
- `unreadable_reviews` is reported and the HTML warns without ids.
