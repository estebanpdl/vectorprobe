# Shared model knowledge

Vectorprobe keeps an owner-only directory at `~/.vectorprobe/knowledge/`,
separate from provider credentials. Its `catalog/` contains public OpenRouter
listings. Its `observations.jsonl` contains evidence from your campaigns.
Validation and estimates read these files offline. They work with an empty
store and never add predictions to it.

## Inspect past responses

```sh
vectorprobe knowledge show
vectorprobe knowledge show --provider openai
vectorprobe knowledge show --provider openai --model example-reasoner
vectorprobe knowledge show --json
```

Read across a model's row to compare reasoning off and on, each with search
off and on. Indented rows identify changes such as effort, location, route
or generation settings. Requests that left reasoning at the provider default
appear separately. The latest decisive response selects the symbol. The
number counts all observations of that result for the exact setup.

For OpenRouter, `fallbacks on (23 endpoints)` gives the allowed pool size
in the latest observation for that row. A catalog refresh can change this
count without creating a new setup. `preferred` and `pinned` describe the
request. `served by` identifies an endpoint reported on an answer.
The grid shortens long labels with an ellipsis.

| Cell | Meaning |
| --- | --- |
| `✓ 3` | Three answers. The latest decisive response was an answer. |
| `✗ 2` | Two verified rejections. The latest still applies to this setting. |
| `? 1` | One response with no decision about control support. |
| `·` | No observations for that condition. |

Under **Rejected settings**, the middle column identifies the reasoning and
search arm. The final column gives the field and value the provider refused.
Matching rejections across both search settings share a line. The catalog
summary gives the snapshot count, combined size and latest UTC timestamp.

Use `--model` with the exact model ID or `--provider` for one table per
matching model. Each row gives the latest observation date and the median
and 90th percentile of output and reasoning tokens, rounded to whole tokens.
For a current rejection, the command identifies the rejected setting, study,
campaign prefix and receipt. Look up the original provider response in that
campaign. Check study identifiers and location fields before sharing output.

For an OpenRouter model, the routing section of `--model` lists the pools
with received responses. If the model has no received responses, it uses
local dispatch records instead. To see pools with missing deliveries
alongside pools with responses, check the reliability setups in `--json`.
Each entry shows the preferred or pinned route, fallback and ZDR settings,
and counts by serving endpoint. Entries without a serving tag count separately.
In `--json`, each OpenRouter group keeps the latest `condition.allowed_routes`
and a `routing` array with the original preferred route, allowed endpoints,
serving tag and count for each distinct path.

Each knowledge command accepts `--json`. The show report includes the first
and last dates, accepted, rejected and imported counts, latest decisive
reply, token distributions and individual snapshot filenames and sizes.

### Dispatch reliability

With `--model`, the reliability table groups local direct attempts by the
requested setup, even when a different route answered. The first column pairs
reasoning with search. Each percentage uses **all marked dispatches** in the
row, including retries, missing deliveries and proven unsent attempts. For
example, one verified rejection among five attempts is 20% even if one
delivery is unknown. Only a verified control rejection counts. A generic
HTTP 400 remains a separate error.

The transient rate uses normalized errors, including transient unsent failures.
Refusals require an explicit provider signal. Filters and incomplete responses
have separate counts. Vectorprobe never infers refusal from answer text.
A dash means no usable evidence. The latency columns give the median and
nearest-rank 90th percentile in seconds. Only measured durations with a
transport start at or after dispatch qualify.

When local measurements exist, `knowledge show --json` adds `reliability`
with totals for each provider, model and exact requested setup. Each rate has
a count and two percentages. `dispatch_pct` is the displayed rate over all
marked dispatches (`denominator`). `pct` uses only attempts with the relevant
evidence (`evidence_n`). Both are null when no evidence exists. For example,
one explicit refusal in four measurable responses across five attempts is
25% among measurable responses and 20% across dispatches. The outcome
counts are disjoint. `unsent_transient` identifies the overlap between unsent
attempts and the transient rate. Legacy observations still inform capabilities.

Retry probabilities use complete, linked chains of automatic attempts.
`repeat` measures the share with a second attempt. Each `by_ordinal` entry
uses only chains that reached that attempt. A broken chain, missing delivery
or final transient with no observed resolution counts as censored. Explicit
resends and retries of unsupported settings count separately. Retry waits
use measured values in completed chains. Both timing summaries count missing
measurements separately and preserve measured zeroes.

### What goes into the store

As `run` and `resume` finalize direct attempts, they record one private row
per study, campaign and attempt ID. Each retry gets a new ID. Recovering the
same receipt after an interruption keeps one observation. Rows identify the
provider, requested model, route, API and adapter version, settings and UTC time.
Received responses keep their capability outcome. Both knowledge formats
keep recognized error codes and types. Unknown identifiers become null.
For a one-endpoint OpenRouter fallback pool, `error.gateway_wide` is present
and true only when the receipt verifies a gateway-wide control rejection.
Provider messages can repeat part or all of a search query, so they
stay with the original response in the campaign's `journal.sqlite` and local
attempt records. The knowledge projection omits prompts, answers, search
queries, raw requests and credentials.

The `validate`, `estimate` and `run` JSON summaries use a diagnostic
such as `Provider rejected thinking.type=disabled` for a learned rejection.
The field and value come from the request. See [terminal output](terminal-output.md)
for the distinction between a summary and a current response.

New records use version 2. Their private `attempt` fields keep the dispatch
time, transport start and latency when known, revision, retry linkage,
language, UTF-8 lengths, prompt and system digest, serving evidence, delivery
and actual outcome. A control rejection can therefore have capability
outcome `rejected` and attempt outcome `received_error`.

- Input includes cache reads and writes. The ordinary billable component
  and cache tariff classes are separate. Output includes the verified
  reasoning portion. Adding reasoning again would double count it.
- Search counts retain the unit and receipt paths. An explicit zero differs
  from non-use inferred from a complete response. Partial counts, conflicts
  and Gemini's distinct visible web queries stay outside confirmed counts.
  For OpenRouter, the executed engine determines whether a count represents
  Exa invocations or native units. Limits and returned URLs cannot establish
  the number of billed extra results.
- Settled USD retains the original decimal amount. The charge kind separates
  provider-reported totals from calculations at saved prices. A proven
  uncharged attempt retains its zero, exposure state and billing reason.
  An open exposure has no settled amount even when a subtotal is known.

The current reader accepts both versions. Update every installation sharing
the private store before writing version 2 records. A version 1 reader can
warn and plan without learned evidence when it encounters the newer format.
Keep the existing data.

A newline completes each record. After an interruption, planning reads the
complete records and ignores the unfinished tail. The next append, removal
or `knowledge show` discards that tail under the store lock. The next display
reports the recovery once, including `recovered_incomplete_record` in JSON.
Damage to a completed record stops the read and leaves the file intact.

Manual observations and corrections stay in [study journals and exports](manual-observations.md).
The shared store skips legacy GUI rows when reading, importing or exporting
observations. Fixtures, held cells, study exclusions and preparations without
a dispatch marker add no observations. A marked attempt with missing delivery
or a transport-confirmed failure to send stays in the private attempt history.
Only received direct responses enter the setup display, capability decisions
and learned token estimates.
A write failure leaves the campaign receipt intact. Vectorprobe warns about
the missing observation and continues without resending the request.

### Backfill direct attempts from saved campaigns

List the campaigns you want to include. Each input can be a study TOML or a
directory containing `journal.sqlite`. Start with a preview.

```sh
vectorprobe knowledge backfill pilot/study.toml archive/campaign --dry-run --json
vectorprobe knowledge backfill pilot/study.toml archive/campaign
```

Backfill works offline. Both preview and apply take the campaign writer
lock while copying and verifying the database and transaction logs. The
campaign directory must be private and allow access to the lock file.
If absent, the command creates `.run.lock`. If a run holds the lock,
backfill stops immediately without updating knowledge. Retry after the
run finishes. SQLite reads committed transactions in private temporary
storage. Older journals and interrupted receipts are normalized on that copy.
The command leaves the original database, shared-memory index, logs and
exports alone. It reads the saved requests and charges independently of
any JSONL projections. A legacy settlement without enough evidence to
verify its charge kind stops the batch.

The report maps each input to a campaign and counts each direct attempt
once across aliases and copies. It groups dispatches by provider, outcome
and charge kind, with a separate charge breakdown for answers. Prepared
attempts and fixtures appear under `skipped`. The `accepted` count includes
matching existing rows. `would_add` counts missing observations and
`would_upgrade` counts matching rows that gain detail. A preview never
creates or repairs the store. Applying rechecks the selected private ledger
under its lock and preserves receipt dates and import history. If copies
or the ledger disagree about a receipt, the command reports conflicts,
exits with code 2 and writes no observations or exclusions.

Earlier versions kept no record of deletions. A deleted observation can
therefore look like one that was never saved. For each known deletion,
add `--exclude-attempt ID` to both commands, using the full lowercase
hexadecimal attempt ID. Applying saves these IDs for subsequent backfills.
This option skips replay. Use `knowledge forget` to remove existing rows.

### Recover controls from an earlier campaign

Older builds recorded every received error as `rejected`. A row with no
`control` counts as an observation only. The row cannot distinguish a rejected
setting from a retryable response or a conflicting parameter. To check
those rows against the original direct campaign, run this once offline.

```sh
vectorprobe knowledge recover-controls path/to/study.toml
```

You can also pass the campaign directory containing `journal.sqlite`.
`Verified` counts confirmed control rejections in the journal. `Recovered`
counts matching ledger rows that gained a control or verified gateway-wide
scope. The command checks the saved request, transport status and provider
error. It preserves receipt dates, costs and import history. It leaves missing or forgotten
observations absent and never contacts a provider or edits the campaign.
Running it again recovers zero rows. A conflict stops the update.

Without the original receipts, leave the rows undecided. New requests
can supply their own evidence. If `resume` encounters the same generic
receipt saved just before an upgrade, it keeps that row without a duplicate
or a knowledge-write warning.

### How a new study uses the evidence

Vectorprobe uses capability evidence only when the provider, model, endpoint,
API version, adapter, route and all reasoning, search, location and generation
settings match. OpenRouter also requires matching fallback and ZDR policies.
Rebuilding history combines matching observations from earlier catalog
snapshots even when the allowed endpoints change. Saved requests, campaign
admission checks and receipts retain their original endpoint lists.

A rejection counts only when Vectorprobe can name the sent field the
provider rejected. The structured parameter and any field named in the
diagnostic must agree.
An endpoint-specific error cannot reject an entire fallback pool. If a
fallback pool had one endpoint, its rejection applies only to that same
pool unless the gateway rejected the request before routing. Vectorprobe
requires the same structured validation evidence as for a larger pool.
Older one-endpoint rejections stay with their original pool unless
`recover-controls` verifies wider scope from the saved receipt. The grid
shows the latest decision applicable to the most recently observed pool.

An answer from a fallback endpoint cannot establish support on the preferred one.
An answer with a serving tag counts toward that route. A fallback request
without a serving tag supplies no endpoint-specific evidence, even if the
catalog listed only one eligible endpoint.
Study rule overrides take precedence.
A matching rejection appears under `Unsupported` in the plan with its arm
and the recorded setting, for example `reasoning on   reasoning_effort = low`.
Changing the effort to `high` creates a different condition. A rejection
remains current until a later matching answer replaces it. Only a
rejection in the current campaign can hold back subsequent calls. See
[how Vectorprobe decides](how-vectorprobe-decides.md).

In the `validate` and `estimate` JSON reports, `capability_groups` marks
models with any matching rejection as `unsupported` and those with matching
answers for every condition as `answered`. Other models are `partly_tested`
if they have API observations and `not_tested` otherwise.

For a matching condition, the main estimate uses the median reported output
from past answers. The cost table counts how many calls have these samples.
The JSON report and `knowledge show --json` give the sample size, most recent
sample date and nearest-rank 90th percentile. Vectorprobe summarizes reported reasoning separately
without billing those tokens twice. A missing sample leaves the existing
estimate in place. These observations can span different prompts. Small
samples and changes in workload can make the estimates less representative.
The study's limits and the upper bound for dispatch stay in force.

### Selecting comparable usage history

For offline analysis, `accounting.history_pools.HistoryPools` takes private
attempt observations, a timezone-aware cutoff and a price catalog. Its
`select(request, language, prices)` method returns a base input estimate,
coverage by metric and a pool of complete usage records. The CLI uses
this selector for its uncalibrated history preview. The main estimate,
capability decisions and spending limits remain independent.

Only direct answers with attributable usage observed by the cutoff contribute.
The selector checks the serving endpoint and model. Older exchange records
lack private measurements and prompt digests, so they remain available for
exact evidence lookup only.

For OpenRouter, an explicit serving tag must be allowed by the request.
Pools and fallback requests require that tag, even for a one-endpoint pool.
When a tag is absent, the selector can identify a pinned endpoint if the
only allowed route matches the requested route, fallbacks are disabled and
the reported upstream agrees. It compares the provider part of the tag or
the unique provider name listed for that tag in the bundled catalog, ignoring
case. For example, `google-vertex/global` can report `Google`. Model names
ending in `-MMDD` can return the same stem and a full `-YYYYMMDD` date with
the same month and day once the route has passed these checks. This
inference leaves the stored serving tag unchanged.

The CLI preview and the lower-threshold reconstruction use the same effective
minimums. The library defaults remain available for comparison.

| Basis | Comparable records | Preview | Library default | Prompts | Campaigns |
| --- | --- | ---: | ---: | ---: | ---: |
| `setup` | Exact controls and route | 4 | 8 | 3 | 2 |
| `model` | Same provider and model, allowing different sampling and location settings | 10 | 20 | 5 | 2 |
| `provider` | Comparable models on the same provider and serving route | 25 | 50 | 5 | 2 |
| `compatible_history` | Registered direct providers with matching token semantics and search off | 50 | 100 | 5 | 2 |

Each metric and the complete bundle must qualify independently. The selector
keeps search settings, engine, unit, effective reasoning controls and output
limits aligned. Cross-provider comparisons cover normalized tokens from
OpenAI, Anthropic, Gemini, xAI and Mistral. Tool charges and cache write
classes stay provider-specific. Native and Exa searches stay separate.

Length bands use combined prompt and system UTF-8 bytes. Version 1 uses
inclusive upper limits of 128, 512, 2,048 and 8,192 bytes plus a final open
band. Within a basis the selector tries the same language and band first,
then includes adjacent bands, then tries other languages in the same band
before including adjacent bands. For input calibration it first checks both
setup and model within the target language. Coverage records each fallback.

Each campaign and prompt/system digest forms one cluster. The newest eligible
receipt sets its weight, which halves every 30 days. Receipts divide that
weight according to their own recency. A copy counts in the raw total but
adds no weight. Effective observations equal the square of the sum of cluster
weights divided by the sum of their squares.

Base input starts with the byte count divided by four, rounded up, plus the
model's search-off allowance or 16 tokens. A qualifying pool scales this
estimate by the lower weighted median of observed to estimated input ratios.
For each search-on answer the selector subtracts the matched search-off input,
or uses that donor prompt's calibrated or heuristic baseline if unpaired.
The signed difference stays with the receipt's search use, count, cache split
and aggregate output. Negative differences are retained.

A receipt with known output and an unknown cache split can support the
output metric alone. A complete bundle needs attributable input, a consistent
cache split and aggregate output. Reasoning tokens remain part of aggregate
output even when the breakdown is unavailable.

For Gemini, the pricing calculation treats an omitted
`cachedContentTokenCount` as zero. A joint draw uses that assumption only
when the saved billable input equals the known total input and there is no
cache-write class. This preserves the recorded allocation of all input to
the ordinary rate. The draw sees zero cached tokens and the bundle records
`gemini_omitted_cache_read_assumed_zero` in `coverage.bundle_assumptions`.
The stored counter stays unknown and contributes no standalone cache
measurement. This rule does not fill missing Mistral cache splits.

Search metering must be complete across the candidate group. If one receipt
has unknown search use, missing units or a partial OpenAI action count, the
whole group is unavailable for joint draws. Every Exa receipt needs an
itemized extra-result count, including an explicit zero. A configured result
limit does not establish that count. An unresolved gateway engine also
prevents a draw for the affected engines. These checks keep a group from
appearing to contain only calls that skipped search.

`bundle.coverage.bundle_issues` lists the gaps. The raw count describes the
candidates examined. An unavailable group has no draw members. Individual
metrics retain their own evidence, including Gemini's visible query proxy.

### Forecast draws

The offline forecast accepts one `ForecastCell` for each selected dispatch.
Supply a unique key, the request and language, and the price snapshot that
applies to that dispatch. A prepared attempt retains its reserved snapshot.
Supply the matching `planning_quote` to reuse its learned output median on
point fallbacks. The CLI and historical reconstruction do this automatically.
Pass the cells and a cutoff-bounded `HistoryPools` instance to
`vectorprobe.accounting.history_forecast.forecast`. The estimator does not
read the ledger or change the prices used for settlement.

The CLI uses seed 4817 for 1,000 draws. The library's local random generator
defaults to seed 0 and 1,000 draws.
Cells are sorted by key. Each draw samples a campaign and prompt cluster
by its recency weight, then a whole receipt by its weight inside the cluster.
Comparable repetitions of the same planned prompt and setup share the
cluster for that draw. They choose receipts independently. Tariff changes
alone leave these choices unchanged.

Input is the calibrated prompt estimate plus the receipt's signed search
overhead, floored at zero. The ordinary input, cache reads and write classes
scale together. Largest-remainder rounding keeps their sum exact. An input
window applies to one turn. Each further tool turn can contribute another
window. Aggregate output is charged once.

Historical draws keep measured usage at the same settings, including
reasoning billed despite a zero thinking budget. A target limit can reduce
output, reasoning or search invocations only when it is stricter than the
recorded limits and every eligible receipt has a count within its own
limit. Each control is checked separately across the full selected pool,
including receipts the seed misses. A missing, dynamic or exceeded limit
cannot justify a reduction. Gemini and xAI limit visible output. Other
providers limit aggregate output. Those two units are not interchangeable.
An unverified invocation limit cannot cap cumulative input across turns.

Draws use the selected tier, request fee, actual input classes and native
search unit. Exa invocations and itemized extra results are distinct. Native
invocation limits apply only where the upstream honors them. For fallback
pools, prices assume the preferred endpoint and carry a routing qualification.
Gemini query proxies cannot establish the billed count. Missing rates and
unknown charges leave a known subtotal and a list of gaps. An unknown hard
maximum is a separate reservation diagnostic.

When no joint pool qualifies, a compatible search request may use the
30 November 2026 sample after that date. The `november_sample` basis retains
the sample date, route, model and source. Callers can exclude it with
`allow_november=False`. Other requests use the `heuristic` point estimate.
Both point fallbacks keep a matching learned output median, including
reasoning billed despite a zero requested budget. Point estimates stay
fixed across draws. See [the report fields](terminal-output.md#use-the-reports-from-scripts)
for the difference between output evidence and complete history coverage.

Campaign totals are summed in decimal USD before computing the mean and
nearest-rank 10th and 90th percentiles. A mixed range is conditional on the
fixed points. A point-only result has no empirical interval. Any unpriced
component in the eligible population suppresses the full estimate and
interval, even if a particular seed misses the affected receipt. The quote's
limit diagnostics and spending ceiling remain independent of these draws.

### Forecast accuracy

Each `run` or `resume` records both estimates before dispatch. The JSON
report includes `forecast_accuracy`. The campaign's `forecast.accuracy.json`
contains the same scores for every selection. Reconciliation and projection
refresh this file from the journal. The original reports, frozen quotes and
launch prices keep their original values. A campaign without a pre-dispatch
forecast shows accuracy as unavailable. An idle resume keeps its own
`forecast` reference and adds no score.

Match each invocation by its `forecast_id`. The `run` and `providers`
records give the two estimates, `headline` and `history_preview`. For each,
`planned_usd` covers the full selection. Only jobs with both a price and
closed charges contribute to `forecast_usd` and `actual_usd`. The signed
error is forecast minus actual. Percentage errors divide by the actual
amount and stay null for zero spend. `paired` gives mean absolute error
per job on the common subset.

All settled charges count toward `settled_usd`, including paid errors and
retries. Open attempts keep any known components separate. Cap stops,
skips and open amounts make the result partial. `strata` separates reported,
calculated, mixed and other evidence, including explicit zero-charge
reasons. A job that mixes evidence contributes to one stratum. Look in
`corrections` for the receipt, prior amount, reconciliation time and rule.

`coverage` counts how often actual job costs landed inside their frozen
p10–p90 intervals. Both endpoints count. Compare hits with `n` and the
observed percentage with 80%. Jobs priced only as points supply no interval.
The campaign and provider ranges sum each draw before ranking it.

The private `knowledge/forecast-scores.json` index holds provider totals,
models, timestamps and interval outcomes for direct campaigns. It requires
local receipt evidence and stays out of exchanges. `knowledge forget` also
removes provider scores that include the selected model or provider.
A resume updates its campaign's entry. Preflight excludes the current
campaign, future evidence and historical reconstructions. It uses up to
five recent campaigns with complete provider-reported planning scores
for every selected provider and positive total spend. Three are required
for the terminal summary. A provider drift flag requires three consecutive
comparable campaigns missing on the same side of their preview ranges.

### Repeat the offline comparison

New receipts change the usage pools and output medians at subsequent
preflights. To evaluate them, list copies of closed campaign directories
in a JSON file. Paths are relative to the file. Keep the journal and its
matching sidecars together. Put earlier training campaigns in `training`
and each study to score in `holdouts`. The optional `pilots` group is
reserved for sensitivity checks.

```json
{
  "training": ["copies/first"],
  "holdouts": ["copies/second", "copies/third"]
}
```

```sh
python -m vectorprobe.accounting.study_backtest studies.json > comparison.json
python -m vectorprobe.accounting.study_backtest studies.json --sensitivity > sensitivity.json
```

With verified sample provenance, add a `sample` object containing
`available_at` (an ISO timestamp with offset), `campaigns` (source campaign
IDs) and optionally `receipts` (source attempt IDs). Without provenance
the dated sample is excluded. Comparisons that required the excluded
sample stay out of the promotion check.

The command orders studies by first dispatch, groups campaigns sharing a
study ID and excludes related campaigns from training. Later settlements
wait until their recorded correction time. Identical copies count once.
`--sensitivity` adds threshold comparisons, a held-out prompt-family check,
a pilot-inclusive comparison and a run without the dated sample.

Read `promotion.studies` for the two latest held-out studies. Each must
show lower paired mean absolute USD error per job and at least 75% observed
coverage of nominal 80% job intervals. A tie fails. Fewer than two studies,
no paired jobs or no scorable intervals give `insufficient_evidence`.
The decision is advisory. The planning quote remains primary.

### Historical reconstruction

The offline backtest uses in-memory copies of marked dispatches. It does
not read or update the knowledge store, campaigns or frozen forecasts.
Its results are labelled `historical_reconstruction`.

1. Wrap each private observation in `accounting.backtest_folds.Observation`.
   Include the time a corrected version became available and a prompt family
   key if related prompts have different digests. Keep earlier versions.
   Call `split` with the held campaign and any related campaign IDs. The
   cutoff is its first dispatch in UTC. Training requires both the dispatch
   and its evidence strictly before that instant. Copies count once.
   Set `exclude_families=True` to remove the held prompt families as well.
2. Pass the split, the launch catalog and a mapping from first receipt ID to
   `Launch(request, prices)` to `accounting.forecast_backtest.compare`. Use
   the saved price snapshot. A missing first selection or snapshot stays
   unavailable. Supply a `SampleSource` only with verified provenance for
   the dated search sample. An excluded sample is removed for all methods.
3. The baseline uses the exact-control output median and the original quote.
   The other methods draw the same whole receipts. One uses measured input
   directly and the other applies the calibrated base and search residual.
   Both keep the same fallback when a joint pool cannot qualify.
4. Use `accounting.backtest_metrics.report` for run, provider, evidence and
   search-arm scores. Use `common_scores` to restrict threshold comparisons
   to jobs with complete prices across all variants. Add retries to their
   original job. An unknown charge keeps the entire job out of cost scores.
   A measured input can still contribute to the input error.

Signed error is forecast minus settled USD. Relative error requires a
positive denominator. Each measured interval contributes one inclusion
test per matched job. Points do not supply intervals. A zero denominator
gives a null percentage. The separate matched-total interval sums the
same draw index across jobs and labels any fixed points. Shared prompts
and repeated cells do not establish independent campaign coverage.

## Share or remove observations

```sh
vectorprobe knowledge export pilot.json
vectorprobe knowledge import pilot.json
vectorprobe knowledge forget --provider openai --model example-reasoner
```

Export writes the version 1 view of received API evidence to a new private file
outside the application home. When reading older version 1 or 2 rows, Vectorprobe
discards `error.message` and unrecognized error identifiers before display,
comparison or export. Import applies the same checks and accepts rows without
`message`. Export leaves the source ledger and earlier exchange files unchanged.
Older builds that require the original error fields cannot read rows with
`error.gateway_wide`. Use a current build on both sides of an exchange.
Review or regenerate earlier files before sharing them.

When two copies of the same receipt differ only in `error.gateway_wide`,
import keeps the verified scope in either order. Adding the marker to
an older receipt counts as one update. Importing the older copy again
leaves the receipt unchanged. Local measurements and the original
import history stay intact.

Private attempt fields stay local. Keep the exchange file and its parent
outside the application home. Use a regular file with no links or junctions
in its path. Catalog files and credentials stay on the source machine.
Import only files you trust.
Vectorprobe validates the batch, merges new observations and
adds the file's SHA-256 digest and import time to their provenance. Repeating
an import adds no duplicates. Conflicting records for the same study,
campaign and receipt fail the import, including a change of receipt time.

`forget` permanently removes observations matching every supplied filter.
Use `--model` alone to match an exact model across providers, or `--all` alone
to clear every observation, including any legacy GUI rows. Campaign journals,
catalog snapshots, credentials and previous exports stay intact. Reimporting
a saved file can restore the API observations.

Forgetting records a UTC cutoff for the selected scope, even when no rows
match yet. Backfill skips observations dated at or before that cutoff.
Later direct responses can establish new history. The private ledger
retains the scope and cutoff alongside any individual replay exclusions.
These records stay out of `knowledge show` and exchange files. Update
every installation sharing the ledger before using backfill or forget.

## Refresh the catalog

```sh
vectorprobe refresh-models study.toml
vectorprobe refresh-models
```

Use the first command to fetch only the OpenRouter models named in the study.
It replaces their endpoint listings while keeping the other models and their
original retrieval dates. It leaves the study directory unchanged.

The second command rebuilds the catalog from the public model index. It
selects literal model IDs that accept and return text, excluding routing and
search aliases. Both commands request the model index, the zero data retention
listing and an endpoint listing per selected model. They send no prompts or
credentials. A full refresh can make many requests.

A full refresh reports failed listings by model ID and retains any previous
entry with its original date. A valid empty endpoint list removes the old
routes and records the model and retrieval time in `empty_models`. If a model
with known routes disappears from the full index, `delisted_models` records
when it disappeared. Later omissions preserve both kinds of evidence.
Fresh plans ignore older sidecar and bundled routes for these models until
a refresh returns endpoints for them. Models the shared catalog has never
covered retain the usual fallback order. The console
summary shows up to ten skipped IDs. Use `--json` for the complete list.
Transient HTTP 429 and 5xx responses allow up to two retries. If the server
requests a delay over 60 seconds, Vectorprobe stops retrying that listing.
A failed study model stops a targeted refresh. If every listing fails, the
command exits with status 1 and keeps the previous selection.
Add `--json` for the file path, UTC time,
model and endpoint counts, `skipped` count and `skipped_models` IDs.

A successful refresh saves a new `openrouter-<UTC>.json` snapshot. The
`current` file points to it by filename, timestamp and SHA-256 digest.
Vectorprobe writes the snapshot before replacing the pointer. An interrupted
download leaves the previous selection intact. Older files remain available.
A missing or damaged file referenced by `current` stops planning with a
diagnostic. A full refresh can rebuild a damaged catalog. Fix unsafe
permissions before trying again.

## Check which facts a campaign used

For a new plan, a matching shared listing takes precedence. When it has no
entry for the model, the planner can read an existing `<study>.openrouter.json`
beside the TOML. Otherwise it uses the bundled listing for models covered
there. If the model is absent, an unpinned request can still run unless
strict ZDR is required. See [how routing works](how-vectorprobe-decides.md).

The campaign journal records `request.gateway_catalog` for OpenRouter cells
that use a listing or saved route. In `study.snapshot.json`, look under
`cells[].request`.

| Field | Meaning |
| --- | --- |
| `gateway_catalog.origin` | `shared`, `sidecar`, `bundled` or `inherited` |
| `gateway_catalog.sha256` | SHA-256 of the snapshot bytes when available |
| `gateway_catalog.retrieved_at` | UTC timestamp of the snapshot or inherited endpoint facts |
| `gateway_endpoint.retrieved_at` | Date of the chosen model's listing, which can be older after a targeted refresh |

The digest identifies the listing used for planning. Check the receipt for
the route that actually served the request. A refresh keeps the saved
requests intact. Use `resume` to continue with the admitted routes and fallback
pools, even if the catalog is unavailable. When you extend an older pinned
campaign, new repetitions record the fingerprint of the sidecar or bundled
listing if it matches the saved endpoint facts. If the source is missing or
has changed, the new repetition marks the saved facts as `inherited` and
omits the digest. Earlier admissions keep their original fields.

Without a listing, a new repetition uses the latest admission for that
query, model, search setting, reasoning setting and location. A route prefix
must identify the saved endpoint unambiguously among that admission's tags.
Each endpoint in its pool keeps its original source and retrieval time.
Refresh the model before adding a dispatchable condition that has no
matching admission. Give a changed route or pool a new [run key](study-reference.md).

New skipped cells record the requested pin and fallback setting in
`gateway_skip_settings`. An unchanged exclusion keeps its recorded request
even after its endpoint retires. Changing the endpoint, fallback setting or
matching exclusion requires a new run key. A new exclusion needs no fallback
pool or wire request and can be added to an existing model without a listing.

Older skipped requests may record only the resolved endpoint tag. An exact
match can replay without a listing. For a shorter pin, Vectorprobe checks the
study sidecar or current shared listing. An exact tag takes precedence over
a prefix match. For example, if both `example` and `example/region` are
listed, changing the latter to `example` selects a different endpoint. If
there is no listing, only the tags saved for that admission count. A prefix
must identify the saved endpoint uniquely. If it is ambiguous, missing or
resolves to a different tag, use a new run key. An older exclusion with
neither a recorded pin nor a tag cannot verify an explicit pin, so it also
requires a new run key for that pin. Vectorprobe compares legacy fallback
settings only when recorded.
