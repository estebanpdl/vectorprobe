# Terminal output and JSON reports

The `retrieval-control` walkthrough uses a fresh copy of `examples/study.toml`
from the repository root and the offline fixture. Prices and IDs depend on
the study and catalog. Paths below use forward slashes.

## Check the plan

```text
$ vectorprobe validate examples/study.toml
Validation | retrieval-control

  Plan       16 cells, 2 queries, 2 models
  New work   16 calls
  Transport  offline fixture

  Details    examples/results/30429258563094ca.validate.summary.json
```

A cell is one combination of query, model and study conditions. The plan includes
cells the adapter cannot send. Check `Skipped` for reasons. When adding to a
campaign, `New work` counts eligible additions. A newly supported cell already in
the campaign can become eligible on `resume`.

### Read a skipped group

This separate offline study pairs one English query with `gpt-6.2-sol`.
It turns reasoning off and runs 20 repetitions with web search on and
20 with search off.

```text
  Coverage   40 unsupported

  Skipped    40 unsupported cells in 1 group (all shown)
  Skipped    40 cells   openai/gpt-6.2-sol   reasoning off is not supported

  Details    all groups: results/<run_id_prefix>.validate.summary.json
```

The offline rules reject reasoning off in both cases, so one line covers
all 40 cells. The sentence names the settings that explain the skip. A
combination can read `reasoning off and web search on`. A location restriction
can read `search location co`. The report keeps the original rule text.

If no setting explains a skip, the terminal shows the offline diagnostic.
For example, a model can be missing from the local snapshot.

```text
  Skipped    80 cells   openrouter/qwen/qwen4-max   not yet verified: OpenRouter model qwen/qwen4-max is absent from the snapshot. Use refresh-models STUDY.toml
```

A skip says `condition not identified` only when both the setting and the
diagnostic are missing. Skipped cells never reach a provider.

Unsupported and unverified cells have separate totals. The terminal lists
the five largest groups for each status. Add the displayed cell counts to
the `More` count to recover the corresponding `Coverage` figure. For example,
five rows of 40 cells plus 140 cells in four more groups account for all
340 unsupported cells. An unverified setting reads `not yet verified`.

The saved report and `--json` include every group in `groups_by_cause`.
Each entry records the provider, model, status, causal settings in `cause`,
distinct original diagnostics in `reasons` and the total `count`. When the
cause is unknown, only matching diagnostics are grouped together.
The two original 20-cell entries stay in `unavailable`. This entry covers
the 20 cells with search on.

```json
{
  "provider": "openai",
  "model": "gpt-6.2-sol",
  "status": "unsupported",
  "reason": "gpt-6.2-sol: disabled mode is unsupported on this endpoint",
  "condition": {"reasoning": "off", "search": "on", "location": "none", "language": "en"},
  "cause_axis": ["reasoning"],
  "location": "none",
  "count": 20
}
```

`condition` records the assignments and any implicated controls. An omitted
reasoning assignment reads `provider_default`. Search-off cells have a null
location. `cause_axis` lists the keys that explain the failure. An empty
list means the diagnostic could not be attributed to a particular setting.

After dispatch, `run` and `resume` use `(provider: "…")` only to quote
text from a response. A rejection can include `(provider: "Unsupported language")`.
Quotes and line breaks are JSON-escaped to keep each message on one line.
The refusal or error keeps its own outcome and condition fields in `results.issues`.

## Estimate the cost

```text
$ vectorprobe estimate examples/study.toml
Estimate | retrieval-control

  New work       16 calls
  Transport      offline fixture
  List estimate  USD 1.56842240
  Upper bound    Unbounded for 12 calls
  Fixture spend  USD 0

  Details        examples/results/30429258563094ca.estimate.summary.json
```

The list estimate uses expected usage. An unbounded call lacks a finite maximum
and can block direct dispatch under a cap. A partial estimate covers only the
components with known prices. Check the report for each model's assumptions,
missing rates and limits.

Both planning commands can create the configured output directory. They write
`<first 16 characters of run_id>.<command>.summary.json` there and leave the
campaign journal untouched.

## Run and resume

`run` and `resume` show a preflight when work or warnings need attention.
Direct preflight includes the spend cap and existing exposure. Review the
estimate before starting a direct run. Each completed attempt adds one progress
line on stderr, including retries. The order can vary. Here are the first
progress line and the final summary from the example.

```text
$ vectorprobe run examples/study.toml
Run preflight | retrieval-control

  New work       16 calls
  Transport      offline fixture
  Fixture spend  USD 0

  Call   1  answered      gemini/gemini-3.5-flash-lite  budburst-en #1  search off
  ...

Run | retrieval-control

  Cells          16 answered
  This command   16 calls
  Fixture spend  USD 0

  Directory      examples/results/<run_id>
  Records        results.jsonl, attempts.jsonl, journal.sqlite
  Details        run.summary.json
```

`Cells` covers the entire saved campaign. `This command` counts just the attempts
completed during this invocation. Resuming a completed study sends nothing.
Run preflight shows the proposed study's skips. The final summary lists any
additional skips from earlier revisions under `Retained`. Resume shows all
campaign skips together. The final `Details` line points to the saved report.

```text
$ vectorprobe resume examples/study.toml
Resume | retrieval-control

  Cells          16 answered
  This command   0 calls
  Fixture spend  USD 0

  Directory      examples/results/<run_id>
  Records        results.jsonl, attempts.jsonl, journal.sqlite
  Details        resume.summary.json
```

Open the files under `Directory` to trace each result and attempt. If an outcome
is unknown, check the attempt records before using `--resend-unknown`. A replacement
can duplicate work and incur another charge. If a summary write fails after
dispatch, check the saved records before taking any further action.

## Use the reports from scripts

```sh
vectorprobe validate examples/study.toml --json
vectorprobe estimate examples/study.toml --json
vectorprobe run examples/study.toml --json
vectorprobe resume examples/study.toml --json
```

By default each command replaces its own matching summary file with the latest
report. With `--json`, it prints the report as one JSON object on stdout, skips
progress and leaves summary files alone. **A JSON run or resume still dispatches
eligible requests and writes campaign records.** Use `validate` or `estimate` for
an offline preview.

| Report field | What to look for |
| --- | --- |
| `version`, `command`, `study_id`, `run_id`, `transport` | Report format version 1, action and campaign identity |
| `eligible_calls`, `warnings`, `gateway_pools` | Selected work, caveats and gateway candidates |
| `matrix`, `comparison`, `capabilities`, `locations` | Study dimensions, changes and coverage for validate, estimate and run |
| `unavailable` | Unsupported and unverified groups in the proposal, or the entire saved campaign for resume |
| `groups_by_cause` | The same cells combined by status, provider, model and cause, largest first within each status |
| `pricing.selected.groups`, `pricing.later_resume` | Prices, assumptions and limits by request group, with upgrades priced separately for a later resume |
| `replacements`, `outstanding` | Resume candidates, selected replacements and open attempts before dispatch |
| `results` | Final campaign counts, calls made, balance, stops, issues and record paths after run or resume |

Validation skips pricing. USD amounts use decimal strings. A null estimate means
some prices are missing. A null upper bound means at least one call lacks a
finite maximum. Check `pricing.selected.known_subtotal_usd` and
`pricing.selected.bounded_usd` for the portions that can be priced or bounded.

Check the exit status as well as stdout. A run or resume can return a report
with exit code 1 for incomplete work. Input and execution errors can exit with
code 2 and a diagnostic on stderr before a report is available.

## Manage local records

The examples below use short placeholders for campaign directories and a
synthetic study. Add `--json` at the end of any command in this section to
print a version 1 report on stdout without progress lines. The command still
performs the operation. Keep the reported data files for full details.

### Reconcile and reproject

Use `reconcile` to recalculate saved receipts offline. Use `reproject` to
rebuild the current JSONL views from the saved journal.

```text
$ vectorprobe reconcile study.toml
Receipt reconciliation

  Changed attempts  0
  Settled           USD 0

  Directory         results/<run_id>
  Records           results.jsonl, attempts.jsonl, study.snapshot.json

$ vectorprobe reproject study.toml
Campaign projections

  Cells      16

  Directory  results/<run_id>
  Records    results.jsonl, attempts.jsonl, study.snapshot.json
```

### Export

Both tables are counted. The source table can be empty even when every
question has an answer.

```text
$ vectorprobe export study.toml cells.csv
Export | CSV

  Rows         16
  Source rows  0

  Cells        cells.csv
  Sources      cells.sources.csv
```

### Manual collection

Keep the study and manual files outside Git working trees. Fill in the
[observation template](manual-observations.md) before running the second command.

```text
$ vectorprobe manual template study.toml manual.xlsx
Manual template | retrieval-control

  Created   2 starter rows

  Template  manual.xlsx
  Evidence  ev

$ vectorprobe manual import study.toml manual.xlsx
Manual import

  Published     1 observation
  Verified      0 attachments

  Directory     results/manual/<study digest>/<campaign digest>
  Journal       journal.sqlite
  Revision IDs  import.summary.json
```

The report maps original row numbers to observation and revision IDs.
`Already imported` identifies an existing batch. A file with no completed
observations publishes no campaign. Use `--json` to receive the mapping in
`revisions` and leave any saved summary alone.

### Local credentials

```text
$ vectorprobe auth status openai
Credential status | openai

  Key   missing

  Next  vectorprobe auth set openai
```

`auth set` still requires a masked terminal prompt. `auth status` checks only
the local store. `auth remove` reports whether a key was removed or already
absent. None of these commands prints the key or creates a credential report
file. For example, `vectorprobe auth status openai --json` returns a status
of `store` or `missing`.

### Refresh public model data

`refresh-models` requires network access and literal OpenRouter model IDs in
the study. This example uses simulated public responses. The snapshot holds
the full listing, prices and endpoint facts.

```text
$ vectorprobe refresh-models models.toml
  Call 1/3  received      model catalog
  Call 2/3  received      retention policies
  Call 3/3  received      example/new-text-model

OpenRouter catalog

  Models     1
  Endpoints  3
  Retrieved  2026-12-14T21:44:22+00:00

  Snapshot   models.openrouter.json
```
