---
name: revpoll-compare-report
description: Use when the user wants to compare two roborev reviewer models that reviewed the same commits (which was wrong more often, which found more that mattered, whether each caught the other's serious findings), or to publish that comparison as a web page, for example on Posit Connect.
---

# Compare two reviewers and publish the result

revpoll scores roborev reviews. When two models review the same commits (a
two-member roborev panel), `revpoll compare` sets them side by side. This
skill gets the numbers complete, checks them, optionally adds a short
hand-written list, renders one HTML page and publishes it.

Agree the scope with the user once and pass the same `--repo`, `--since`,
`--until` and `--lineup` to every `revpoll compare` command below.

## 1. Pick the line-up and the scope

    revpoll compare [--repo NAME] [--since YYYY-MM-DD] [--until YYYY-MM-DD]

Show the user the two-model line-ups and their review counts, and agree which
line-up, repository and dates to publish. A line-up is named by its two model
labels as `revpoll report` shows them: `--lineup model-a model-b`.

## 2. Make the numbers complete

    revpoll pending --all --repo NAME

Judge only the listed reviews inside the agreed dates and line-up
(`revpoll findings`, `revpoll record`). For invalid verdicts, give `"why"`:
`wrong`, `stale` or `intentional`. Leave genuinely undecided findings alone
and tell the user how many remain; the page reports them as unjudged.

## 3. Check how invalid findings were grouped

The "how many invalid verdicts had no why" line is at the end of plain
`revpoll compare` output (without `--json` or `--html`). If that is a large
share, read a few of those reasons with `revpoll findings --review <id>`,
which shows the review's findings; verdict reasons are the ones the agent
itself recorded. If the user's phrasing differs, suggest terms for `invalid_reason_groups` in
`~/.revpoll/settings.json`, for example:

    {"invalid_reason_groups": {"intentional": ["intentional", "by design", "locked user decision"]}}

## 4. Optional: a hand-written list of serious single-model findings

    revpoll compare --details --lineup A B

plus the same `--repo`, `--since` and `--until`.

This prints finding text to the terminal only. Draft one plain line per
finding: what went wrong and why it mattered, with no code, file names,
function names, people, customers or internal identifiers. Show the draft to
the user and change it until they approve. Then write `notes.json`:

    {"written": "YYYY-MM-DD",
     "lineups": [{"models": ["A", "B"],
       "counts": {"A": {"critical": 1, "high": 8}, "B": {"high": 1}},
       "items": [{"model": "A", "impact": "critical", "text": "..."}]}]}

`counts` are today's numbers of those findings per model and impact; the page
warns when they change later.

## 5. Render and check

    revpoll compare --html report.html [--notes notes.json] --lineup A B

plus the same `--repo`, `--since` and `--until`.

Open or screenshot the page and check it reads correctly. Leak check: search
the page for every drafted note's source finding text (from `--details`), for
file paths that appear in those findings, and for a few verdict reasons
recorded in step 2; none may appear.

## 6. Publish, only with the user's go-ahead

The page is one self-contained file: put it on any static host. On Posit
Connect, publish it as static content, visible to the owner only at first:

    rsconnect::deployApp(appDir = ".", appFiles = "report.html",
                         appPrimaryDoc = "report.html", appName = "reviewer-comparison")

Run `deployApp` from the folder that holds `report.html`, and keep the same
`appName` so a refresh updates the same item rather than creating a new one.

A new Connect item's default access depends on the server (some default to all
logged-in users). Immediately set the item's access to specific users (owner
only) and confirm it, for example with the connectapi R package:

    client <- connectapi::connect()
    item <- connectapi::content_item(client, "<guid from the deploy output>")
    connectapi::content_update_access_type(item, "acl")
    item <- connectapi::content_item(client, "<guid>"); item$content$access_type   # must be "acl"

or in the Connect UI (Access: Specific users or groups). Only then tell the
user the page is private. Add viewers only when the user names them. To refresh later, rerun steps 2, 5 and 6; if the page warns
that the notes may be out of date, redo step 4.
