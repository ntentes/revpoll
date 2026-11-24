# Fixtures

Real roborev v0.75.0 output from a scratch project named `panel-sample`, a
throwaway repository of deliberately buggy Python. Nothing here comes from any
other project.

Every file was passed through a sanitiser that:

- removes `prompt`, `output`, `content`, `diff_content` and `patch`;
- blanks `source_machine_id`, `session_id`, `database_id`, `worker_id`,
  `web_url`, `next_cursor`, `updated_by_machine_id` and `command_line`;
- replaces the repository's absolute path with `/scratch/panel-sample`.

| File | Command | What it holds |
|---|---|---|
| `export_panel_sample.json` | `roborev export reviews --project panel-sample --since 2026-11-24` | Five panel reviews (see below) |
| `show_205.json` | `roborev show --job 205 --json` | A merged panel review |
| `show_203_member.json` | `roborev show --job 203 --json` | A panel member's own job |
| `export_single.json` | `roborev review <sha> --panel none`, then the export filtered to that review | One reviewer, no panel, nine findings |
| `export_same_harness.json` | `roborev review <sha> --panel twins`, then the export filtered to that review | Two models through the same harness |

## Reviews in `export_panel_sample.json`

| Review id prefix | Job | Case |
|---|---|---|
| `aab0d282` | 202 | Second member failed; only the first appears |
| `270fc39a` | 205 | Both members found issues; finding 7 raised by the second only |
| `57d399ab` | 208 | Both members passed |
| `5929f6c3` | 211 | Both members passed |
| `55f31aa9` | 214 | First member raised one finding; second passed |

## Hand-verified attribution of `export_same_harness.json`

Both members run through `copilot`, so `source_labels` is `["copilot", "copilot"]`
and only position tells them apart. Member `one` is `gpt-5.6-sol`, member `two`
is `gpt-6-astra`.

Each member's own document was read beside the merged one. Findings 1 to 8
appear in both members' documents and carry `sources: [1, 2]`. Finding 9 (a
tracked `__pycache__` file) appears only in member `one`'s document and carries
`sources: [1]`. Position 1 is therefore member `one`: positions in
`source_labels` follow member order.

Expected `raised_by`, zero-based: eight times `(0, 1)`, then `(0,)`.

Note for calibration tests: merged finding 2 is `high`, while member `one`
labelled it `medium` and member `two` labelled it `high`. The merge step does
choose severities.
