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
5. Tests, README sections.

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
revpoll compare [--since D] [--until D] [--repo NAME] [--json | --html FILE [--notes FILE]] [--details]
```

Same reviews as `report` (`ops.scored_reviews`, same `--since/--until/--repo`),
grouped by line-up with `report.labels_for` and the model aliases. Only
line-ups of exactly two models are compared; others are ignored (the text
output says how many line-ups were skipped). A finding's verdict is the one
`report._final_verdict` picks.

Per line-up: `lineup` (the two labels, sorted), `reviews`, `first`/`last`
(earliest and latest `completed_at`), `unjudged` (findings without a final
verdict), `unattributed` (findings with no `raised_by`; left out of every count,
as in `report`).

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
- `--json`: `{"lineups": [...], "skipped_lineups": N, "scored_from": ...}`.
  Counts only; never finding text, locations or verdict reasons.
- `--html FILE`: one self-contained HTML file (inline CSS, no scripts, no
  external requests). Sections: intro (snapshot time, what fixed / declined /
  invalid / valid mean, per line-up commits, dates, unjudged count), invalid
  findings per 100 reviews by reason, valid findings per 100 reviews with
  impact mix and % fixed, coverage by impact with simple CSS bars, optional
  notes, and "how to read this" (small samples; verdicts not blind; how many
  invalid reasons were grouped by keyword). All text is HTML-escaped.
- `--notes FILE` (with `--html`): JSON written by the agent and approved by the
  user, e.g.

  ```json
  {"written": "2026-12-15",
   "lineups": {"gemini-4-carbon + openai.gpt-6.2-astra": {
     "counts": {"openai.gpt-6.2-astra": {"critical": 1, "high": 8}, "gemini-4-carbon": {"high": 1}},
     "items": [{"model": "openai.gpt-6.2-astra", "impact": "critical", "text": "..."}]}}}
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

1. `revpoll pending`, and judge what is open, so the numbers are complete.
2. `revpoll compare` to see which two-model line-ups exist; agree with the user
   which to publish and the date range.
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

README: a "Comparing two reviewers" section for the command and a "Skills"
section on installing the skill (symlink into `~/.claude/skills/`, or the
agent's equivalent).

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
