# Reviewer scoreboard for roborev (`revpoll`) — design

Date: 2026-11-24. Status: approved by the user in conversation; revision 5
adds corrections from roborev review 215.

## Intent

roborev reviews every commit. Claude Code then triages the findings, because it
holds the context of the decisions made in the session. The question this tool
answers is: **which reviewer model produces findings that are actually worth
acting on?**

Counting raised findings rewards noise. So Claude Code triages as it does
today, and each finding gets a recorded verdict and an impact rating. A report
then scores each model on what survived triage.

The tool does not decide which models review. It scores whatever roborev is
configured to run: one reviewer, or a panel of two, four, or any number. When
several models review the same commits, the report compares them like for like.

This is a standing scoreboard, kept running as models come and go.

## What roborev already provides (verified on v0.75.0)

Sample runs (a two-reviewer panel on a scratch repository) showed:

- A **panel** runs several reviewers on the same commit and merges their
  findings into one review. Configured with `[review.subagents.<name>]`,
  `[review.panels.<name>]`, and `review.hook_review_panel` for post-commit
  reviews.
- Each finding is structured: `severity` (critical, high, medium or low),
  `kind`, `topic`, `confidence`, `file`, `start_line`, `end_line`, `location`,
  `problem`, `fix`.
- Each finding in a merged panel review has `sources`: 1-based positions into
  the review's `source_labels`. `source_labels` holds the agent name of each
  member that completed, in member order. Overlap between reviewers is
  therefore already computed.
- `roborev export reviews` returns every review with its `document` (findings),
  `closed`, `agent`, `model`, `duration_ms`, `cost`, and a `subagents` list
  (each with `name`, `agent`, `model`, `verdict`, `duration_ms`, `document`).
- `roborev show --job <id> --json` returns `structured_output` (same document),
  `uuid`, `closed`, `job` (repo, commit, branch), and for a panel a `panel`
  block listing members with `job_id`, `name`, `agent`, `status`.
- The `/roborev-fix` skill gives each finding Fix, Decline, Invalid or Ask and
  writes a free-text comment line per finding.

Behaviours the tool must handle, each seen in a sample run:

- **A single-reviewer review has no panel data.** `subagents` is an empty
  list, findings carry no `sources`, and the model is the review's own `agent`
  and `model`.
- **A failed member disappears.** When one reviewer fails, `source_labels` and
  the export's `subagents` list contain only the members that completed. (Seen
  with a model Copilot no longer serves.) The `panel.members` list in `roborev
  show --json` still lists the failed member, with its status.
- **A passing member stays visible.** A reviewer that completes with no
  findings appears in `subagents` with `verdict: pass` and an empty findings
  list, and its agent stays in `source_labels`. So "found nothing" and "never
  ran" can be told apart from the export alone.
- **Reviews made before v0.75 have no structured findings.** Their `document`
  holds only the original text. They cannot be scored.
- **The review `uuid` from `show --json` equals `review_id` in the export.**
  The export has no job id; the uuid is the join key.
- **Cost is empty.** `cost.usd` and token counts were null on every job.

Sample jobs in the local roborev database, usable as test fixtures (repo
`panel-sample`): 202 (one member failed), 205 (both reviewers found issues,
one finding unique), 208 and 211 (both passed), 214 (one reviewer found an
issue, the other passed). The builder may run further reviews in a scratch
repository to capture other cases, and must not put test instructions in a
config file inside the reviewed checkout: in one sample, a reviewer that was
not given the instruction also changed its verdict.

What roborev lacks: a per-finding verdict that can be queried, a stable finding
reference in the triage comment, any impact rating, and any per-model report.

## Goals

1. Record, for every finding in a review, Claude Code's verdict and an impact
   rating, with one command per review. This holds whether the review came from
   one reviewer or a panel of any size.
2. Make recording hard to skip: a review cannot be closed from Claude Code
   until its findings are recorded.
3. Report per model: how many findings it raised, how many were valid, how many
   it alone caught, how much impact they carried, and how well its own severity
   labels match the impact.
4. Follow roborev's configuration without any setup of its own: when the user
   changes reviewers or panel size in roborev, the scoreboard picks it up.
5. Keep working across roborev updates.

## Non-goals

- Configuring roborev. The tool never writes roborev's config and names no
  agent or model anywhere in its code.
- Hiding the source model from Claude during triage. Decided against: the
  user's candidates are not Claude models, and verdicts are tied to code
  evidence.
- Changing or replacing `/roborev-fix`. roborev overwrites its skills on
  update; triage stays there.
- Cost accounting. The report shows cost only if roborev supplies it.
- A dashboard or web page. Terminal output and JSON only.
- Scoring reviews recorded before v0.75 (no structured findings).
- CI or pull-request reviews, and syncing a ledger between machines.

## Anti-goals

- Comparing models on different commits. A model must never be credited with a
  "unique catch" on a commit another model in the same table did not review.
- Friction heavy enough that the hook gets switched off: no more than one
  recording command per review, and the block message must say exactly what to
  run.
- Silent drift: if roborev's output no longer has the fields this relies on,
  the tool must say so, not report wrong numbers.

## Constraints

- Python 3, standard library only (3.14 is on the machine; `sqlite3` and
  `json` cover the needs). One installable command, `revpoll`.
- Read roborev through its CLI (`roborev show --json`, `roborev export
  reviews`), never by opening its database.
- Sources are mapped to members by position: the n-th entry of `source_labels`
  is the n-th **voting** member in `subagents`, in order. Non-voting members
  run but are left out of roborev's merge, so they are left out of attribution
  and of the line-up alike; the report counts the reviews that had one. The
  tool checks that `source_labels` and the voting members have the same length
  and that each label equals that member's agent. If the check
  fails, the finding is recorded as unattributed and the report says how many
  there were. Two members may share an agent (two models through the same CLI);
  position still identifies them.

## Approaches considered

1. **Small ledger beside roborev (chosen).** A command records verdict and
   impact per finding, keyed to roborev's own finding number; a hook blocks
   closing until recorded; a report joins the ledger to roborev's export.
   Independent of roborev's comment format, and supports an impact rating.
2. **Parse the `/roborev-fix` comment lines.** No new recording step, but the
   lines carry only severity and file (four mediums in one file are
   indistinguishable), there is no impact rating, and the format changed in
   v0.75 and can change again.
3. **Wait for upstream.** Open, unmerged proposals add per-model finding
   statistics, but their labels come from the reviewer re-assessing its own
   finding, not from the triage that decided what was acted on.

The user chose a standing scoreboard over a one-off comparison, chose to drop
blinding (which lets option 1 keep `/roborev-fix` as the triage step), asked
for impact to use roborev's severity words, and asked that the tool follow
whatever reviewers roborev is configured with.

## Design

### Flow

1. A commit triggers whatever review roborev is configured for: one reviewer,
   or a panel whose findings roborev merges.
2. Claude Code triages with `/roborev-fix`, unchanged.
3. Claude Code runs `revpoll record <job>` with a verdict for each finding.
4. Claude Code closes the review. The hook allows it once every finding has a
   final verdict.
5. `revpoll report` shows the scoreboard whenever the user wants it.

For a panel, `<job>` is the merged review, which is what `/roborev-fix`
already works from.

### Commands

`revpoll findings <job>` prints the review's findings, numbered from 1 in
document order: number, severity, location, first line of the problem. These
numbers are what `record` refers to.

`revpoll record <job>` reads a JSON array on stdin, one object per finding:

```
revpoll record 205 <<'EOF'
[{"finding": 1, "verdict": "fix",     "impact": "high", "reason": "bound the LIKE pattern; test_search_quote passes"},
 {"finding": 7, "verdict": "decline", "impact": "low",  "reason": "tests planned with the export rewrite"},
 {"finding": 4, "verdict": "invalid",                   "reason": "export is capped to one page by design, see README"}]
EOF
```

- `verdict` is one of `fix`, `decline`, `invalid`, `ask`: the same four words
  `/roborev-fix` uses, with the same meanings. An intentional design choice the
  reviewer flagged is `invalid`.
- `impact` is one of `critical`, `high`, `medium`, `low`. It is required for
  `fix` and `decline`, and rejected for `invalid` and `ask`.
- `reason` is required, one line.
- A call may cover some or all findings. Recording a finding again replaces its
  verdict; earlier entries are kept for audit.
- `ask` is a placeholder: it is stored, but does not count as final.
- The command rejects a finding number that does not exist, and prints which
  findings of the job are still missing a final verdict.

`revpoll check <job>` exits 0 when every finding has a final verdict, and
otherwise lists the missing ones. The hook uses it.

`revpoll report [--since DATE] [--until DATE] [--repo NAME] [--by-harness]
[--json]` prints the scoreboard.

### Impact rating

Impact uses roborev's own severity words, so the reviewer's label and Claude
Code's rating can be compared directly. It answers: *what would have happened
if this had shipped unnoticed?* Claude Code rates it independently of the label
the reviewer gave.

| Impact | Meaning |
|---|---|
| critical | Data loss, a security hole, or wrong results reaching users or decisions |
| high | A real bug on a common path that someone would have hit |
| medium | A real bug on an edge case or unusual input |
| low | No wrong behaviour today: a robustness, maintainability, test or style gap |

`critical` is included, my call, because roborev's reviewers can emit it; with
only three levels a reviewer's "critical" would have no counterpart.

The scale is printed by `revpoll record --help` and in the hook's block message.

### Ledger

A SQLite file at `~/.revpoll/ledger.db` (overridable with `REVPOLL_DB`), global
because roborev is machine-wide. One row per recorded verdict, holding:

- the review's `uuid` and job id, repo name, commit, branch;
- the finding number and a fingerprint of the finding (hash of severity,
  location and problem text), so a later mismatch is detectable;
- a snapshot of the finding: severity, kind, topic, confidence, location,
  problem text, and the reviewers that raised it (member name, harness, model);
- verdict, impact, reason, and the time recorded.

The ledger also keeps a small record per review: uuid, repo, commit, time,
closed state, finding count, and each reviewer that completed with its harness
(roborev's `agent`), model, review type, verdict, finding count and duration. `record` and `report` both refresh
these records from `roborev export reviews` before doing anything else, and the
report is then computed from the ledger alone. Reviews with no findings (which
are never passed to `record`) are therefore still counted, and results stay
complete if roborev later stops returning old reviews.

A review the tool cannot read (a field it relies on is missing) is not
dropped: its raw export row and the reason are kept in the ledger, every later
refresh tries to read it again, and every report lists the reviews still
unread. This is how a change in roborev's format shows up.

### Hook

A Claude Code `PreToolUse` hook on the Bash tool, installed in the user's
`~/.claude/settings.json` (there are no hooks there today). It looks for a
command that closes a review: `roborev close`, `address` or `resolve` followed
by a job id, with or without `job` in front (roborev v0.75 accepts all six
forms). It ignores `--reopen`. The job id is the single positional argument;
shell redirections such as `2>&1` are not job ids.

Job ids belong to one roborev daemon. If the close command selects another
daemon (`--server`, or `ROBOREV_DATA_DIR` set on the command), the hook cannot
check it: it lets the close through with a one-line warning instead of
checking a different daemon's review with the same number.

Closing a panel member's own job is allowed without a check, quietly: members'
findings are triaged through the merged review.

For each job id found, it runs the equivalent of `revpoll check`. If findings
lack a final verdict, it blocks the command and tells Claude which finding
numbers are missing, the exact `revpoll record` form, and the impact scale.

The hook enforces on **every review that has structured findings**, whether it
came from one reviewer or a panel. A setting turns enforcement off.

The hook must fail open: if `revpoll` or roborev errors, or the review has no
structured findings, the close proceeds and a one-line warning is shown. A
broken scoreboard must never block the user's work.

Known gaps, accepted: closures made by `roborev fix`, `roborev refine`, the
roborev TUI or web UI, or roborev's MCP tools do not pass through this hook.
Those reviews show up in the report as unjudged.

### Report

Every review belongs to exactly one **line-up**: the set of models that
completed a review of that commit. A single-reviewer review is a line-up of
one. A four-member panel is a line-up of four. A panel run in which a member
failed belongs to the smaller line-up of the members that completed.

The report prints one table per line-up, so every model in a table reviewed
exactly the same commits. A model that appears in several line-ups appears in
several tables; its numbers are never mixed across them, and there is no
combined per-model row.

Findings are counted from the review document roborev produced (the merged one
for a panel), not from each member's own document: a model "raised" a finding
when the finding's sources include it. In a line-up of one, the model raised
every finding. For panels, each member's own finding count is shown beside it
as a cross-check on the merge step.

Per model, within a line-up and the window:

- reviews, and findings raised, split by severity;
- judged coverage: findings with a final verdict, out of findings raised;
- verdict counts: fix, decline, invalid;
- **valid rate**: (fix + decline) / judged; and **fix rate**: fix / judged;
- **valid findings by impact**: counts at critical, high, medium and low;
- noise: invalid findings per review;
- median review duration; cost per valid finding when roborev supplies cost,
  otherwise shown as unavailable.

In line-ups of two or more, also per model:

- **unique valid findings**: valid findings only this model raised, with their
  impact counts, and the number at high or critical;
- shared valid findings, by how many models raised them;
- **missed valid findings**: valid findings in the line-up that this model did
  not raise, with their impact counts.

In every line-up, each row also shows **passed**: the reviews that the model's
own review passed with no findings, out of the line-up's reviews. It is read
from the member's own verdict and document, before the merge, whereas
"raised" is read from the merged review. A model that raised
no findings is then visibly a reviewer that passed, not a missing row.

**Severity calibration**, per model: a comparison of the label the reviewer
gave with the impact Claude Code recorded, as counts of over-rated, matched and
under-rated findings, plus the invalid rate at each label.

It uses the reviewer's **own** severity, not the merged one, because the merge
step can rewrite severity. In a review that was not a panel, the review's
severity is the reviewer's own. In any panel review, including one where only
one member completed, a finding raised by one reviewer has an own severity
only when it can be traced to exactly one finding in that member's own
document: first by identical file and line range, otherwise by
being the only finding of that member that overlaps it. A finding that cannot
be traced this way, and every shared finding, is left out of calibration; the
report shows how many were left out.

Also shown per line-up: reviews with no findings (they count toward reviews),
unattributed findings and unjudged findings. When a model has fewer than 20
judged findings in a table, its rates are marked low-sample (threshold is a
setting).

**Review type.** roborev gives a design, security or other typed reviewer a
different prompt from a code reviewer (job 215 opens "You are a design
reviewer", job 221 "You are a code reviewer"). A non-default review type is
therefore part of the reviewer's identity: its row is labelled `model [type]`
and it forms line-ups of its own. `default`, `review`, `general` and an empty
type all count as default.

The export carries `review_type` for panel members but not for a
single-reviewer review; `roborev show --job` does. So each lookup by job
number records the review's type and job number beside the review in the
ledger, where a later sync cannot overwrite them. A single-reviewer review
that has never been looked up by job number counts as default.

**Harness.** roborev's `agent` is the harness a model runs through (Codex,
Copilot CLI, Claude Code and so on). It is always recorded and always shown
beside the model. By default it does not split line-ups: a line-up is keyed by
model name, so if a model moves from one harness to another while the rest of
the panel stays the same, the table carries on and that model's row shows how
many reviews came through each harness. `--by-harness` keys line-ups by
harness plus model instead, giving a separate table for each combination, for
when the harness itself is what is being compared.

Two members of the same panel are always separate rows, even when they are the
same model through two harnesses; the row label then carries the harness.

**Model aliases.** Harnesses can spell the same model differently. The
settings file holds an alias map from one chosen name to the spellings roborev
reports:

```json
"model_aliases": {
  "gpt-5.6": ["gpt-5.6-sol", "openai/gpt-5.6", {"harness": "copilot", "model": "auto"}]
}
```

A plain string matches that spelling on any harness. An object matches it on
one harness only, for names such as `auto` that mean different things in
different places. The report uses the chosen name for line-ups and rows, and
each row lists the reported spellings it pooled with their review counts.

Aliases are applied when the report is built, never when a verdict is
recorded: the ledger always keeps the name roborev reported, so adding or
changing an alias regroups past results as well.

A harness-specific entry wins over a plain one for the same spelling, and the
two may point to different chosen names: with `auto` listed plainly under `a`
and `{"harness": "copilot", "model": "auto"}` under `b`, Copilot's `auto` maps
to `b` and every other harness's `auto` maps to `a`. A conflict is the same
plain spelling under two chosen names, or the same harness and spelling under
two chosen names. A conflicting entry is ignored, with a warning that names
it; any other alias that still matches the spelling then applies.

`revpoll models` lists every harness and reported model name in the ledger,
the name each currently maps to, and its review count, so the user can see
what needs an alias.

Line-ups do not depend on panel names or member order, so a table keeps
accumulating across panel renames and member reordering.

### Other harnesses

The commands, ledger and report do not depend on which coding agent does the
triage. Only the hook does. It supports three harnesses, chosen with
`revpoll hook --agent <name>` and installed with `revpoll install-hook --agent
<name>`:

| Agent | Config file | Payload | How a close is blocked |
|---|---|---|---|
| `claude-code` (default) | `~/.claude/settings.json` | `tool_name`, `tool_input.command` | exit code 2, message on stderr |
| `codex` | `~/.codex/hooks.json` | same field names as Claude Code | exit code 2, message on stderr |
| `copilot` | `~/.copilot/hooks/revpoll.json` | `toolName`, `toolArgs` (a JSON string) | exit 0 with `{"permissionDecision": "deny", "permissionDecisionReason": ...}` on stdout |

The hook reads either payload shape whichever agent is named, so a harness
that sends the other shape still works.

Copilot CLI denies a tool call when its hook fails, and all three treat exit
code 2 as a block. Failing open therefore means the hook command exits 0 on
every path except a deliberate block: bad arguments, an unknown agent name, an
unreadable payload and any internal error all let the call through.

Codex asks the user to review and trust a newly added hook (`/hooks` in
Codex); `install-hook` says so.

Each profile follows its harness's documented protocol: the Claude Code hooks
reference, Codex's hooks documentation together with roborev's own Codex hook
config, and for Copilot CLI the installed CLI's `copilot help hooks`. None has
been triggered from inside its harness yet; the hook command was exercised by
piping each payload shape into it.

### Where scoring starts

Reviews roborev made before revpoll was set up on a machine may have been
triaged, but nothing recorded how. Counting them would show their findings as
unjudged and fill `pending` with history. So each ledger records a
**baseline** when it is created, and `install-hook` creates the ledger, making
the baseline the install time.

A review is scored when it completed at or after the baseline (and after the
last pre-v0.75 review), or when at least one verdict has been recorded for it.
The second clause keeps deliberate backfills and means the hook can stay
unaware of the baseline: a review it makes the agent record becomes scored.

`revpoll baseline [now|DATE|TIME]` shows or moves it. Once recorded,
the baseline is never moved by revpoll itself: an update or a reinstall opens
the same ledger and keeps it, and `install-hook` says which case it found. A
ledger created before this rule gets its baseline from its first judged
review, so nothing already scored drops out; if nothing was judged, from the
legacy cutoff the earlier version was using (it may have been set by hand);
with neither, from the moment it is first opened. Unreadable reviews from
before the baseline are not reported as skipped. The report states the
baseline in use.

### A home directory shared between machines

Found on a hosted IDE where each session is a separate container with its own
loopback but the same network-mounted `$HOME`:

- The ledger uses SQLite's rollback journal. WAL needs shared memory, which
  separate hosts do not share, so two sessions writing a WAL ledger on a
  shared home can lose writes or corrupt it. A WAL ledger from an earlier
  version is converted on open.
- roborev's daemon listens on one session's loopback, so `roborev` hangs in every
  other session. Each roborev call gets 20 seconds, 8 inside a hook, and when
  it runs out and the daemon's log was written in the last two minutes, the
  error says the daemon belongs to another session.
- Making roborev itself reachable from every session is roborev's to solve
  and is out of scope here. The ledger is keyed on review ids, never on job
  numbers, so it stays valid if each session later runs its own daemon.

A review whose `model` is null or empty is named `<harness>-default` instead
of being treated as unreadable.

### Catching up without a hook

`revpoll pending` lists reviews that were closed while findings still lack a
final verdict, newest first, with the command to record each. It covers
harnesses with no hook, and closes made from roborev's TUI, web UI or MCP
tools. `--all` also lists reviews that are still open.

roborev's export identifies a review by id, not by job number, so `findings`,
`record` and `check` also accept `--review <id>` (the id `pending` prints, or a
unique prefix of it) in place of a job number.

## Setup

- `revpoll install-hook [--agent NAME]` adds the hook entry to that agent's
  config without disturbing other settings, and `revpoll uninstall-hook
  [--agent NAME]` removes it.
- Nothing else. Which models review, and how many, is set in roborev.

## Left to the builder

- Package layout, argument parsing, table formatting, ledger schema details.
- How the audit trail of replaced verdicts is stored.
- The settings file location, and its format beyond the alias map above
  (enforcement and the low-sample threshold).
- Test layout. Tests should run against fixture JSON captured from real
  `roborev show --json` and `roborev export reviews` output, and must not need
  a running roborev daemon. Fixtures must cover: a single-reviewer review with
  findings, a panel where all members found issues, a panel where one member
  passed, a panel where all passed, a panel with a failed member, a review made
  before v0.75, and a panel whose members share an agent. The last case has not
  been observed yet: the builder must capture it and confirm that positions in
  `source_labels` follow member order before relying on it.

## Risks

- **Claude scores its own code's reviews.** It may lean toward "invalid" for
  findings against decisions it made. This applies equally to every model, so
  comparisons hold, but absolute valid rates will read low.
- **In a panel, the merge step is run by one reviewer's agent.** It decides
  which findings are the same and rewrites their text and severity. The
  per-member finding counts in the report are the check on this.
- **Small line-ups fragment the data.** Each change of panel starts a new
  table, and a failed member moves a review to a smaller one. The low-sample
  mark is the guard against reading too much into these.
- **roborev's output format may change.** The tool reads documented CLI output
  and must report missing fields plainly.
