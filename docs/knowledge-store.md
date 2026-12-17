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

| Cell | Meaning |
| --- | --- |
| `✓ 3` | Three answers. The latest decisive response was an answer. |
| `✗ 2` | Two verified rejections. The latest still applies to this setting. |
| `? 1` | One response with no decision about control support. |
| `·` | No observations for that condition. |

Under **Rejected settings**, each line names the field and value the provider refused.
Matching rejections across both search settings share a line. The catalog
summary gives the snapshot count, combined size and latest UTC timestamp.

Use `--model` with the exact model ID or `--provider` for one table per
matching model. Each row gives the latest observation date and the median
and 90th percentile of output and reasoning tokens, rounded to whole tokens.
For a current rejection, the command quotes the saved provider message when
available and gives the study, campaign prefix and receipt. Check the message
and location fields before sharing this output.

Each knowledge command accepts `--json`. The show report includes the first
and last dates, accepted, rejected and imported counts, latest decisive
reply, token distributions and individual snapshot filenames and sizes.

### What goes into the store

As `run` and `resume` process received direct responses, they append one row
per receipt. Each row records the UTC time, study and campaign IDs, receipt
reference, provider, model, requested and served route when known, API and
adapter version, controls, outcome, reported token counts and available cost
information. Rejections carry the provider's code, type and message. The
projection omits prompts, answers, raw requests and credentials. It drops
error fields containing an entire prompt, system instruction or answer, or
a shared span of 30 characters after normalizing whitespace and case.
Shorter fragments and paraphrases can remain. Review error fields, study
identifiers and location details before sharing a file.

The original provider response stays in the campaign's `journal.sqlite` and
local attempt records. The private ledger retains the error message subject
to the omissions above. A shared observation can therefore carry provider
text. The `validate`, `estimate` and `run` JSON summaries use a diagnostic
such as `Provider rejected thinking.type=disabled` for a learned rejection.
The field and value come from the request. See [terminal output](terminal-output.md)
for the distinction between a summary and a current response.

A received error without a confirmed control now has the outcome
`received_error`. The minimum reader for these rows is Vectorprobe 0.1.0
from commit `d99e8de` or later. Earlier builds can report the same package
version. Once the store contains such a row, those builds cannot read the
store or import its export. Planning warns and proceeds without learned
evidence. Reinstall the current build in every environment sharing the
store before switching between them. Keep the existing data.

A newline completes each record. After an interruption, planning reads the
complete records and ignores the unfinished tail. The next append, removal
or `knowledge show` discards that tail under the store lock. The next display
reports the recovery once, including `recovered_incomplete_record` in JSON.
Damage to a completed record stops the read and leaves the file intact.

Manual observations and corrections stay in [study journals and exports](manual-observations.md).
The shared store skips legacy GUI rows when reading, importing or exporting
observations. Fixture responses, requests with uncertain delivery, held cells
and study exclusions add no observations.
A write failure leaves the campaign receipt intact. Vectorprobe warns about
the missing observation and continues without resending the request.

### Recover controls from an earlier campaign

Older builds recorded every received error as `rejected`. A row with no
`control` counts as an observation only. Its text cannot tell a rejected
setting from a retryable response or a conflicting parameter. To check
those rows against the original direct campaign, run this once offline.

```sh
vectorprobe knowledge recover-controls path/to/study.toml
```

You can also pass the campaign directory containing `journal.sqlite`.
`Verified` counts confirmed control rejections in the journal. `Recovered`
counts matching ledger rows that gained a control. The command checks
the saved request, transport status and provider error. It preserves
receipt dates, costs and import history. It leaves missing or forgotten
observations absent and never contacts a provider or edits the campaign.
Running it again recovers zero rows. A conflict stops the update.

Without the original receipts, leave the rows undecided. New requests
can supply their own evidence. If `resume` encounters the same generic
receipt saved just before an upgrade, it keeps that row without a duplicate
or a knowledge-write warning.

### How a new study uses the evidence

Vectorprobe uses learned evidence only when the provider, model, endpoint,
API version, adapter, route, routing constraints and all reasoning, search,
location and generation settings match exactly. A rejection counts only
when Vectorprobe can name the sent field the provider rejected. The
structured parameter and any field named in the diagnostic must agree.
An endpoint-specific error cannot reject an entire fallback pool. An answer
from a fallback endpoint cannot establish support on the preferred one.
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

For a matching condition, `estimate` uses the median reported output from
past answers. The terminal counts how many calls have these samples.
The JSON report and `knowledge show --json` give the sample size, most recent
sample date and nearest-rank 90th percentile. Vectorprobe summarizes reported reasoning separately
without billing those tokens twice. A missing sample leaves the existing
estimate in place. These observations can span different prompts. Small
samples and changes in workload can make the estimates less representative.
The study's limits and the upper bound for dispatch stay in force.

## Share or remove observations

```sh
vectorprobe knowledge export pilot.json
vectorprobe knowledge import pilot.json
vectorprobe knowledge forget --provider openai --model example-reasoner
```

Export writes all API observations to a new private file outside the application
home. Keep the exchange file and its parent outside that directory. Use a
regular file with no links or junctions in its path. Catalog files and
credentials stay on the source machine. Import only files you trust.
Vectorprobe validates the batch, merges new observations and
adds the file's SHA-256 digest and import time to their provenance. Repeating
an import adds no duplicates. Conflicting records for the same receipt and
time fail the import.

`forget` permanently removes observations matching every supplied filter.
Use `--model` alone to match an exact model across providers, or `--all` alone
to clear every observation, including any legacy GUI rows. Campaign journals,
catalog snapshots, credentials and previous exports stay intact. Reimporting
a saved file can restore the API observations.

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
