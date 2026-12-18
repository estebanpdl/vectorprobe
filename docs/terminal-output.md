# Terminal output and JSON reports

The examples use a fresh copy of `examples/study.toml`, the offline fixture
and no previous observations. Paths use forward slashes. The examples
abbreviate model names and the campaign directory. Timing and prices can vary.

**Before opening an older campaign**, keep a backup if you need to use a
previous build. `run`, `resume` and `reconcile` upgrade a format 4 journal to
format 5 in place. Builds that support only formats 1–4 cannot open it afterward.

## Check the plan

```text
$ vectorprobe validate examples/study.toml
 Validate · retrieval-control
 16 cells = 2 queries × 2 models × 2 conditions × 2 repetitions
 All new · offline fixture
 Estimate  USD 1.57
 Preview  not enough history yet

 Capabilities, from past runs
  · Not tested         2 models  <first model>, <second model>

 Details  examples/results/30429258563094ca.validate.summary.json
```

A cell combines a query, a model, a condition and a repetition. Conditions
include the distinct combinations of search, reasoning and location in the
study. The matrix includes existing cells and exclusions. `eligible_calls`
counts new requests eligible for dispatch.

### Read the capability counts

The plan groups models by evidence from past runs. It shows each matching
rejection on the model's line. For example, another study might show

```text
 Capabilities, from past runs
  ✓ Answered           2 models  every condition answered before
  ✗ Unsupported         1 model  20 cells rejected before
      openai   example-text   reasoning off + search on   reasoning.effort = none
      Tried again in each run; an answer marks it supported.
  ◐ Partly tested       1 model  example-small
  · Not tested         4 models  example-a, example-b, example-c, 1 more
```

**Unsupported** means a past response rejected a specific control for a
matching request. The line gives the arm, rejected field and value sent to
the provider. For example, a rejection of `reasoning_effort = low` says
nothing about support for `high`. The count covers cells that match the rejected
settings. A later answer replaces the rejection for its condition. Once
every planned condition has a matching answer, the model moves to **Answered**.
**Partly tested** models have observations with incomplete coverage. **Not
tested** models have no API observations. Only nonempty groups appear.
If the evidence cannot be read, the plan says so.

The report records the [source, date and condition](how-vectorprobe-decides.md)
under `predictions`. A learned rejection may leave a request `unverified`
and eligible. `unconfirmed` includes predictions from rules and endpoint
listings. Inspect `gateway_pools` for OpenRouter candidates and their
dispositions. A fallback may serve the request at a different price.

### Read a skipped group

An explicit study exclusion prevents dispatch. For example, an exclusion of
reasoning off can apply to 20 repetitions with search on and 20 with search off.

```text
  Skipped  40 skipped cells in 1 group (all shown)
  Skipped  40 cells   openai/example-text   reasoning off   skipped by study TOML
```

The report keeps the conditions in `unavailable` and combines them in
`groups_by_cause`. When there are more than five groups for a status, add
the displayed counts to the `More` count for the full total.

A rejection in the **current campaign** can hold later matching cells.
The rejected request keeps its error and attempt ID. A held cell has
status `unsupported`, a reference to the earlier attempt and no dispatch
of its own. `resume --retry-unsupported` retries rejected controls and
releases matching holds. Explicit study exclusions stay in force.

## Estimate the cost

```text
$ vectorprobe estimate examples/study.toml
 Estimate · retrieval-control
 16 calls · offline fixture

 Cost by provider (list prices only)
provider   models   calls   estimate USD   tokens from past answers   unpriced
──────────────────────────────────────────────────────────────────────────────
openai          1       8           1.02                     0 of 8          0
gemini          1       8           0.55                     0 of 8          0
──────────────────────────────────────────────────────────────────────────────
total           2      16           1.57                    0 of 16          0

 Can cost more   12 calls with no fixed ceiling — uncapped search, Gemini dynamic thinking
 Rule of thumb   Sample or heuristic output for 16 calls without a matching median.
 Fixture spend   USD 0.00
 Preview  not enough history yet

 Capabilities, from past runs
  · Not tested         2 models  <first model>, <second model>

 Details  examples/results/30429258563094ca.estimate.summary.json   (per model: --by-model)
```

Add `--by-model` to group models by provider, ordered by decreasing estimated
cost within each provider. The total uses the full-precision known subtotal.
Rounding each provider to cents can make their displayed sum differ from the
total. `Unpriced` counts calls missing at least one price. A nonzero count
means the subtotal is partial. Calls without a finite upper bound can block
direct dispatch under a cap.

`tokens from past answers` counts calls whose estimated output uses a matching
sample. The report includes medians, sample sizes and 90th percentiles in
`pricing.selected.groups[].learned_tokens`. See the [knowledge store](knowledge-store.md)
for how to inspect the original evidence. Estimated output never changes the
amount reserved under a spending cap.

### Read the history preview

The main estimate keeps its matching output medians and the selected tariff.
The preview is a separate estimate based on comparable records of input,
output, cache and search usage. With no calls selected, the terminal omits
the preview. If the calculation fails, it shows `History preview unavailable`.
If the calculation succeeds but none of the selected calls has a fully
priced history bundle, the terminal shows `Preview  not enough history yet`.
The JSON report retains the preview subtotal, coverage and fallback sources
under `history_preview` even at zero coverage.

A preview with sufficient history and complete prices might read

```text
 Preview (uncalibrated)  USD 57.00 (44.00–71.00) · 82% from history
```

The parentheses give the 10th and 90th percentiles of simulated totals.
The observed coverage of this range can fall below 80%. A mixed estimate
holds fallback points fixed. A point-only preview has no range. Any pricing
gap leaves a known subtotal and suppresses the full range. For example,
Gemini can return search queries without a billable search count.

The share counts fully priced calls using a qualifying setup, model,
provider or compatible history bundle, divided by all eligible calls
selected for this invocation. A matching output median alone does not
qualify. The November 2026 sample and heuristic points also stay outside
the numerator. The numeric preview includes the sample count when used.
See [how the pools are selected](knowledge-store.md#selecting-comparable-usage-history).

Both planning commands can create the configured output directory. They write
`<first 16 characters of run_id>.<command>.summary.json` there and leave the
campaign journal untouched.

## Run and resume

The first `run`, `resume` or `reconcile` that upgrades an existing campaign
writes format 5 directly to `journal.sqlite`. Older builds that read only
formats 1–4 cannot reopen the journal. Back up the campaign directory first
if you need to return to one of those builds.

`run` previews the cost of newly admitted work. `resume` previews the work
selected after recovery, including any replacement requests you authorized.
Direct campaigns show their spend cap and prior balance. The terminal preview
and JSON report use the same estimate, including matching past answers.

Before dispatch, each invocation saves a forecast in `journal.sqlite`. It
counts one call per selected job. Prepared requests keep their reserved prices.
Automatic retries share the original invocation's forecast. A later resume
gets a new forecast even if it has no work. Spending limits, retry windows
and provider responses can change how many calls actually go out.

Use the report's `forecast.forecast_id` within that campaign to find the
`forecasts` row. Its JSON `payload` records the UTC history cutoff, a digest of
eligible samples, the catalog, ordered jobs, request digests, price snapshots
and estimates. Later prices and answers leave earlier records intact.
`attempts.forecast_id` is set at dispatch. It stays null for earlier campaigns'
historical attempts and for requests still waiting to be dispatched. If the
forecast cannot be saved, the command sends no new requests. After resolving
the write error, use `resume` to recover pending work.

### Expected duration

The preflight uses measured transport times for the exact requested setup.
It schedules the selected jobs with the global and provider concurrency
limits, the provider's rolling minute of request starts, known cooldowns,
route waits and the remaining attempt allowance. A retry releases its
transport slot while it waits. The estimate covers dispatch through the
last scheduled response. Setup and output publication take additional time.

The estimator averages measured latency at each attempt number. Linked,
completed automatic chains supply repeat frequencies and observed waits.
If no repeat was observed, only the selected attempt is projected. For
uncertain retries it averages 32 reproducible schedules. A small history can
miss rare retries. Queue pressure, provider latency and future budget use
can change during a run.

The JSON field `duration_estimate` reports seconds. Runs and resumes also
save this estimate in the frozen forecast.

| Field | Meaning |
| --- | --- |
| `seconds` | Expected elapsed time for the full selection, null for partial or unavailable estimates. |
| `scheduled_seconds` | Elapsed time for the portion the scheduler can estimate. |
| `request_seconds` | Sum of transport times. Concurrent work overlaps in elapsed time. |
| `scheduler_wait_seconds` | Time with no active transport while waiting for a start or retry. |
| `scheduled_attempts`, `expected_retries` | Average scheduled attempts and their automatic retry count. |
| `missing_timing`, `deferred` | Missing measurements and deferred work by reason, averaged across scenarios. |

A pause, excessive wait, expired retry window or attempt that cannot fit
the current spending cap leaves the full ETA blank. The estimate checks
each proposed reservation against the launch balance. Later charges can
still stop dispatch. An unknown setup contributes no invented time.

The interactive bar starts with the same estimate. The display worker uses
actual starts, completions, retry deadlines, holds and stops to estimate
the remaining time. A cold setup can acquire timing from completed attempts
in the current run. A dash means the remaining time is unavailable.

### Progress and results

Setup uses a spinner. Once dispatch starts, a single bar counts completed
attempts, including retries. ✓ counts answers, ✗ counts rejections and other
errors, and ⚠ combines refusals and filtered replies. USD tracks settled
campaign spend. Held repeats leave the progress total without a dispatch.
When redirected, standard output includes a plain line at each crossed 10%
threshold, at most one per update. `NO_COLOR` also selects plain output.

Progress runs on a separate thread, so a slow terminal can lag behind
dispatch. The retry window starts after preflight. If progress fails,
Vectorprobe disables it for the rest of the command and writes one warning
to stderr. An invalid `TQDM_MININTERVAL` value also disables progress.

Vectorprobe builds the terminal totals from the published records after
writing the summary. If the terminal cost summary is unavailable, check
`results.jsonl`, `attempts.jsonl` and the command's summary file before
deciding whether to resume. A display error alone requires no retry.

Here are the final progress line and summary from the example.

```text
$ vectorprobe run examples/study.toml
...
Calls 16/16 (100%)  ✓ 16  ✗ 0  ⚠ 0  USD 0.00

 Run · retrieval-control · finished in 00:03

 Results by provider
provider   calls   answered   rejected   errors   refused    USD
────────────────────────────────────────────────────────────────
openai         8          8          0        0         0   0.00
gemini         8          8          0        0         0   0.00
────────────────────────────────────────────────────────────────
total         16         16          0        0         0   0.00

 Files  examples/results/<run_id>  (results.jsonl, attempts.jsonl, journal.sqlite, run.summary.json)
```

The table counts one final outcome per dispatched campaign cell. It excludes
held, skipped, pending, prepared and unsent cells. USD includes settled
charges for all attempts, even earlier retries. `This command` reports
completed attempts during the invocation when that number differs or when
resuming. Resuming the finished example shows the same table, `This command
0 calls` and `resume.summary.json`.

If problems occur, the summary can include

```text
 Rejected settings
   openai/example-text   reasoning off   2   "Effort \"none\" is unavailable."

 Errors   1 openai 429 (rate limit)
          Resume eligible work with vectorprobe resume results/<run_id>
```

A rejection needs evidence of the sent control. Messages are grouped by
model, setting and exact response before any shortening. The quotes use JSON
escaping for characters such as line breaks and double quotes. A terminal
can shorten a long line with an ellipsis. The complete receipt stays in
`attempts.jsonl`. A generic provider error stays in `Errors`. The saved
summary and `--json` use local diagnostics in `results.issues`.

The printed command resumes eligible work. Check unknown outcomes in
`attempts.jsonl` before considering `--resend-unknown`. A replacement can
duplicate work and incur another charge. If the summary cannot be written
after dispatch, inspect the saved campaign before taking further action.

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
| `capability_groups` | Prior evidence for each model in validation and estimation, or null if history was unreadable |
| `unconfirmed`, `unverified_calls` | Conditions with a request but uncertain capability, and the count of new calls among them |
| `unavailable` | Cells excluded by the study or campaign evidence, plus any legacy placeholders without a request |
| `groups_by_cause` | The same cells combined by status, provider, model and cause, largest first within each status |
| `pricing.selected.groups`, `pricing.later_resume` | Prices, assumptions and limits by request group, with upgrades priced separately for a later resume |
| `forecast` | Journal reference, method, scope, selected calls, estimated USD and known subtotal for this run or resume |
| `history_preview` | Separate uncalibrated estimate for the same selected work, including method, price version, seed, thresholds, known subtotal and range status |
| `history_preview.coverage` | Eligible call count, complete history and exact setup counts and percentages, all basis counts including partial calls, and complete counts by history basis |
| `history_preview.targets` | Job ID, point estimate, known subtotal, any per-job range and zero-based index into `groups` |
| `history_preview.groups` | Usage basis, output source, dated sample, input calibration, metric support, recency, pricing gaps, qualifications and limits |
| `history_preview.provider_ranges_usd` | Provider intervals from the same draws, with null for incomplete or point-only groups |
| `forecast_accuracy.invocations` | Run and resume scores by forecast ID, provider and charge kind, including error, observed coverage and corrections |
| `last_runs` | Largest absolute percentage error of the planning quote across three to five comparable prior campaigns, rounded up |
| `drift` | Providers whose settled amounts missed the preview range in the same direction for three comparable campaigns |
| `replacements`, `retry_unsupported`, `outstanding` | Resume candidates, selected replacement calls including any explicit capability retries, and open attempts before dispatch |
| `results` | Final campaign counts, calls made, balance, stops, issues and record paths after run or resume |

Validation includes an offline estimate for eligible new work when possible.
A missing price does not invalidate the study. Each run or resume saves
the same `history_preview` in the pre-dispatch payload. If the preview
calculation fails, its status is `unavailable` and the main estimate remains
in force. A missing or unreadable history store leaves the labelled point
fallbacks available. The ledger read status is in `history_available`.

When enough complete provider-reported receipts exist for the selected
providers, preflight adds one line such as `Last runs  within ±12% (4 runs)`.
It describes past errors. The separate drift indicator appears only in JSON.
Check the latest `forecast.accuracy.json` in the campaign directory for
[settlement updates and scoring rules](knowledge-store.md#forecast-accuracy).

USD amounts use decimal strings. A null estimate can indicate missing
prices or unknown units. A null upper bound means at least one call lacks a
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

Use `reconcile` to recalculate saved receipts offline. Like `run` and `resume`,
it upgrades a format 4 journal to format 5 in place, even when the report
shows zero changed attempts. Older builds that support only formats 1–4
cannot read the upgraded journal.

Use `reproject` to rebuild the current JSONL views without changing the
source journal format. It upgrades a temporary copy, as do `export` and
`knowledge backfill`.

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
