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

Dates are UTC and `--until` is exclusive: to include 15 December, pass
`--until 2026-12-16`. Filter the `pending` list in step 2 with the same window.

## 2. Make the numbers complete

    revpoll pending --all --repo NAME

Judge only the listed reviews inside the agreed dates and line-up
(`revpoll findings`, `revpoll record`). If a review is already partly judged,
run `revpoll check --review <id>` to see which finding numbers still lack a
final verdict, and record verdicts only for those, so existing verdicts are not
replaced. For invalid verdicts, give `"why"`:
`wrong`, `stale` or `intentional`. Leave genuinely undecided findings alone
and tell the user how many remain; the page reports them as unjudged.

## 3. Check how invalid findings were grouped

The "had no why" count appears after each line-up's block in plain
`revpoll compare` output (and in JSON as `invalid_reason_from_keywords`). The
line is omitted when every invalid verdict has a recorded why: no line means
zero. If
that is a large share, read a few of those reasons. `revpoll findings` does not show verdict
reasons, so use a read-only query of the ledger (run any revpoll command first
if it reports a missing `why` column):

    python3 -I -c "import sqlite3,os; c=sqlite3.connect('file:'+os.path.expanduser(os.environ.get('REVPOLL_DB','~/.revpoll/ledger.db'))+'?mode=ro',uri=True); [print(r[0]) for r in c.execute(\"select reason from verdicts where id in (select max(id) from verdicts group by review_uuid, finding) and verdict='invalid' and why is null order by id desc limit 20\")]"

If the user's phrasing differs, suggest terms for `invalid_reason_groups` in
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

The page is one self-contained file. Whatever the host, the page must be
readable only by people the user has named; a public static host is fine only
if the user says so.

On Posit Connect, publish it as static content. Every deploy of the real page
passes `appId`, so it updates the same item rather than creating a new one. A new Connect item's default access
depends on the server (some default to all logged-in users), so on the first
publish do not deploy the real page first. Instead:

1. Deploy a placeholder from a separate temporary folder (not the folder with
   the real `report.html`): a one-line `report.html` saying "placeholder".
   Keep the GUID and appId the deploy prints.

        rsconnect::deployApp(appDir = ".", appFiles = "report.html",
                             appPrimaryDoc = "report.html", appName = "reviewer-comparison")

2. Set the item's access to specific users (owner only) and confirm it, for
   example with the connectapi R package (`connectapi::connect()` reads
   `CONNECT_SERVER` and `CONNECT_API_KEY`):

        client <- connectapi::connect()
        item <- connectapi::content_item(client, "<guid from the deploy output>")
        connectapi::content_update_access_type(item, "acl")
        item <- connectapi::content_item(client, "<guid>"); item$content$access_type   # must be "acl"

   or in the Connect UI (Access: Specific users or groups).
3. List who already has access with `connectapi::get_content_permissions(item)`
   and tell the user, since a refresh reaches existing viewers. Add viewers only
   when the user names them. If the list shows viewers or groups the user did
   not name, stop and ask before deploying; do not publish to them on your own.
4. Only then deploy the real page from the folder with the real `report.html`
   (re-render it, step 5, first if in doubt), to the item you locked:

        rsconnect::deployApp(appDir = ".", appFiles = "report.html",
                             appPrimaryDoc = "report.html", appId = "<that id>")

   Afterwards confirm the content GUID matches and `access_type` is still
   "acl", then tell the user the page is private.

To refresh an existing item, skip the placeholder, so current viewers are never
shown one: check the access type and list the current viewers first (steps 2 and
3 above, asking about any the user did not name), then deploy the real page
directly, again with `appId`. To refresh later, rerun steps 2, 5 and 6. If the page warns that the notes may
be out of date, redo step 4 and re-render (step 5) before publishing again; do
not republish a page with a stale warning without telling the user.
