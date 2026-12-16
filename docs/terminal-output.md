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

A cell is one combination of query, model and study conditions. `New work`
counts eligible additions to the campaign. The plan includes existing cells
and any conditions the study explicitly excludes.

Both planning commands show the basis for each prediction. These examples
come from two different conditions in a simulated campaign.

```text
  Basis      openai/example-reasoner   learned 15 Dec (canopy / 6da0c13f, 1 rejection)
  Basis      openai/example-reasoner   learned 15 Dec (canopy / 6da0c13f, 3 answers)
```

A `baseline rules` date identifies bundled advice. `no evidence: will attempt`
means the model lacks matching evidence. Use the report's `predictions` list
to match each source to its condition.

### Read the capability counts

```text
  Coverage   40 unverified
  Planned    40 cells will be attempted (capability not confirmed)
  Warning    Vectorprobe expects: openai/gpt-6.2-sol   reasoning off may be rejected on this endpoint (rules 2026-12-15) https://developers.openai.com/api/docs/guides/reasoning#reasoning-effort
```

An unverified cell with a valid request is included in the estimate and
scheduled for dispatch. `Vectorprobe expects:` introduces a local prediction
from [prior responses, model rules or endpoint listings](how-vectorprobe-decides.md).
`(rules 2026-12-15)` gives the date the rule was recorded.
`(OpenRouter snapshot 2026-12-15)` gives the retrieval date of the endpoint
listing or the model index searched for an absent model. A warning caused by
a study override shows `(study TOML)` with a date if one was supplied. The
source URL follows the label when available. The report's `unconfirmed` list
records the same source, date, reason and condition. `unverified_calls` counts
new calls only.

With fallbacks enabled, check `gateway_pools` in the report. A candidate
marked `alternate (unconfirmed: …)` can still serve the request. The
preferred endpoint determines the cell's capability status.

### Read a skipped group

Suppose a study excludes reasoning off for one model. It has 20 repetitions
with search on and 20 with search off.

```text
  Coverage   40 skipped
  Skipped    40 skipped cells in 1 group (all shown)
  Skipped    40 cells   openai/gpt-6.2-sol   reasoning off   skipped by study TOML
  Details    all groups: examples/results/30429258563094ca.validate.summary.json
```

The cause is the same across both search settings. The report keeps each
condition in `unavailable` and combines them in `groups_by_cause`. For each
status, add the five largest groups shown to the `More` count to recover the
total. `Details` points to the full report.

A provider's explicit rejection can leave later matching cells `unsupported`
in the same campaign. The original cell keeps its error. Unsent matches
reference that attempt and have no provider message of their own. Use
`resume --retry-unsupported` to try those controls again. Study exclusions
remain in force. Old campaigns can also contain unverified placeholders
without a request.

After dispatch, `run` and `resume` use `(provider said: "…")` only to quote
text from a response. A rejection can include `(provider said: "Unsupported language")`.
Quotes and line breaks are JSON-escaped to keep each message on one line.
The refusal or error keeps its own outcome and condition fields in `results.issues`.
The saved summary and `--json` use a local description for a provider error.
For a learned rejection, `predictions[].diagnostic` identifies the control
and, when available, its requested value. Read the original response in
the campaign journal or local attempt records. The [knowledge store](knowledge-store.md)
also retains error details and can recover missing control decisions from
older journals.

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

For example, an `Output` line can show `based on 3 past answers, 15 Dec`,
with output and reasoning medians and 90th percentiles. Look in
`pricing.selected.groups[].learned_tokens` for the sample details. See
[what the knowledge store retains](knowledge-store.md).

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
Run preflight shows the proposed study's skips. The final summary includes
additional skips under `Retained` or `Campaign`. Resume shows all
campaign skips together. `Unverified` counts cells actually attempted in the
campaign, regardless of outcome. The final `Details` line points to the saved report.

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
| `unconfirmed`, `unverified_calls` | Conditions with a request but uncertain capability, and the count of new calls among them |
| `unavailable` | Cells excluded by the study or campaign evidence, plus any legacy placeholders without a request |
| `groups_by_cause` | The same cells combined by status, provider, model and cause, largest first within each status |
| `pricing.selected.groups`, `pricing.later_resume` | Prices, assumptions and limits by request group, with upgrades priced separately for a later resume |
| `replacements`, `retry_unsupported`, `outstanding` | Resume candidates, selected replacement calls including any explicit capability retries, and open attempts before dispatch |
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

Run `refresh-models` with a study to update its OpenRouter models or without
one to request all public text models. Both forms need network access.
The counts cover the models and endpoints fetched in this invocation.
The [shared snapshot](knowledge-store.md) also retains other models after a
targeted update. A full refresh shows up to ten skipped IDs and retains their
previous entries where available. An empty endpoint list drops that model.
A total failure returns status 1. The report includes `skipped` and the full
`skipped_models` list. This example uses simulated public responses and abbreviates
the home directory as `~`.

```text
$ vectorprobe refresh-models models.toml
  Call 1/3  received      model catalog
  Call 2/3  received      retention policies
  Call 3/3  received      example/new-text-model

OpenRouter catalog

  Models     1
  Endpoints  3
  Retrieved  2026-12-14T21:44:22.184321+00:00

  Snapshot   ~/.vectorprobe/knowledge/catalog/openrouter-20261214T214422.184321Z.json
```
