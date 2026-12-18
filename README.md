# Vectorprobe

Vectorprobe expands multilingual studies into individual model requests. It supports OpenAI Responses, Anthropic Messages, Gemini GenerateContent, xAI gRPC Chat, Mistral Conversations and OpenRouter Responses. It also generates local fixtures. Validation reports capability coverage. Each campaign saves its transport, pricing policy, attempts and receipts.

For every configuration table, accepted value and default, see the [study.toml reference](docs/study-reference.md).

## Install

Vectorprobe requires Python 3.11 or later. The core dependency lock was qualified on Windows x64 with CPython 3.14.7. In that environment, run these commands from the repository root. [Core dependency lock](requirements.lock)

```sh
python -m pip install -r requirements.lock
python -m pip install --no-deps --no-build-isolation -e .
```

For the optional reader, also run `python -m pip install -r app/requirements.lock` in the same environment. Open a study with `vectorprobe app path/to/study`. [Reader lock](app/requirements.lock) · [Reader and export interface](app/README.md)

## Run the example

From the repository root, validate the example, estimate list prices and run the offline campaign. The example writes its journal and projections to `examples/results/<run_id>/`. Use `resume` to finish pending work.

```sh
vectorprobe validate examples/study.toml
vectorprobe estimate examples/study.toml
vectorprobe estimate examples/study.toml --by-model
vectorprobe validate examples/study.toml --runs 3
vectorprobe run examples/study.toml
vectorprobe resume examples/study.toml
```

`validate` and `estimate` show evidence from past runs and a `Details` path. Estimates group costs by provider. Add `--by-model` for a breakdown in decreasing cost order within each provider.

The main estimate uses matching output medians when available. If the preview estimate succeeds but none of the selected calls has fully priced usage history, the terminal shows `Preview  not enough history yet`. The JSON report retains the figures. Once history covers a call, the uncalibrated preview shows the share covered and a range when the total can be priced. A failed calculation shows `History preview unavailable`. With no calls selected, the terminal omits the preview. The preview never changes spending limits.

After dispatch, `forecast.accuracy.json` compares both estimates with settled charges, including retries. New evidence informs subsequent estimates. [Check recent accuracy and repeat the offline backtest](docs/knowledge-store.md#forecast-accuracy) to see how well the preview travels to later studies.

`run` and `resume` save the forecast for the selected work in the campaign journal before dispatch. They finish with results by provider and a `Files` line. For scripts, use `vectorprobe estimate examples/study.toml --json` or add `--json` to any of these four commands. See [terminal examples and JSON reports](docs/terminal-output.md) for the forecast reference and the difference between campaign totals and calls made by one command.

The paired example has 16 cells across two prompts, two models, two search conditions and two repetitions. Three repetitions produce 24 cells. Omit `run.web_search` for search-off only. Set `web_search = [false, true]` for both conditions. Search-on makes the tool available for automatic selection. The result records observed tool use separately.

New campaigns default to the offline fixture transport. Every attempt in an offline campaign reserves and costs USD 0, including after an interruption. To send provider requests, choose a fresh campaign key or output location and set `transport = "direct"` in `[run]`. Both `run` and `resume` use the saved transport. `estimate` runs locally without credentials and previews newly enrolled work at dated USD list prices. The preflight names configured zero rates for each model.

Set `[budget].max_usd = "2.10"` to reserve a ceiling across attempts. An unpriced or unbounded component blocks capped dispatch. The current OpenAI and Gemini search mappings have no per-request search limit. Anthropic supports `[providers.anthropic.search].max_uses`. Change the cap with a compatible `run`, then `resume` pending work. Omitting the cap retains it. Setting `max_usd = "unlimited"` removes it.

### Rate limits and retries

The scheduler can retry a structured rate-limit or overload rejection received before any response content. It checks the serving route, usage, charge evidence and the original attempt's saved prices. For a pinned OpenRouter endpoint, the receipt must identify the requested upstream or endpoint and exclude fallback. An open gateway exposure also needs affirmative evidence that gateway credits funded the attempt. The maximum includes input, capped output, applicable request fees and every permitted tool invocation.

| Received evidence | Automatic retry or explicit action |
| --- | --- |
| HTTP 429 with a temporary rate-limit reason, including an upstream shared-pool rejection | Automatic within the attempt limit when the evidence checks pass. A documented, wholly unbilled rejection retains its billing evidence. An unsettled rejection keeps its finite maximum open. |
| HTTP 503/529 with a consistent overload or busy reason, or an equivalent received gRPC status with a rate/busy reason | Same checks. A generic unavailable response alone cannot establish a bounded pre-content rejection. |
| A transient status combined with hard or daily quota wording, a terminal error code or type, or a policy rejection | The attempt stays transient and does not block matching cells. Automatic retry requires verified evidence that the whole attempt was unbilled, even when the maximum charge is known. |
| A charge, any usage counts, partial content, conflicting or missing gateway route evidence, or an unknown maximum | Requires operator action. An uncertain transient receipt can be selected with `resume --resend-unknown`. A settled charge needs a separately authorized request. |
| Hard or daily quota, credit exhaustion, permission errors or HTTP 402 without a conflicting transient status | Terminal. Resolve the cause before authorizing another request. |
| A 2xx response carrying an error with the explicit code or type `content_policy_violation` or `image_content_policy_violation` | Terminal. The outcome is `received_error` with the actual HTTP status. |

For example, if HTTP 503 reports both overload and a daily quota error with billing unresolved, plain `resume` sends nothing for that cell. Check the original receipt before using `resume --resend-unknown`. The replacement links to the first attempt, whose possible charge remains open.

A retry uses the later of the server's delay and a backoff starting at one second, doubling with each attempt to 60 seconds. Jitter adds up to 25% of the backoff, capped at one second. At most 300 seconds of a rate-limit delay can be waited out in one invocation. A larger server minimum stays on disk for a later resume. The campaign retry window also applies. Three consecutive rate-limit or overload rejections pause the serving route for at least 300 seconds, or longer if the server requires it. The runner reports the pause and can continue on other routes. Resume after the recorded time to continue.

Each ordinary attempt uses one of the cell's `max_attempts` slots across invocations. An explicitly selected replacement keeps its link to the previous attempt. Inspect `outcome.retry_policy`, `retry_at` and `wait_seconds` in `attempts.jsonl` for the classification, decision, scheduled delay and actual queue wait. An open bound is included in outstanding bounded USD and every cap check. Only confirmed charges enter settled USD. A gateway receipt can establish its own funding after the fact. A new gateway request still needs its own admissible reservation under a cap.

## Compare reasoning modes

Add `reasoning = [false, true]` to `[run]` for disabled and enabled conditions at each search setting. Omitting it gives one provider-default condition. Use the model’s `reasoning_on` table to request a specific effort. [One study, one file](docs/study-reference.md#one-study-one-file)

**Unconfirmed controls are attempted.** Even a listing that marks reasoning as mandatory leaves the off arm scheduled. A model under `Unsupported` has a matching rejection in a past run. The next campaign still tries that setting. See `unverified_calls` in the report for the number of eligible new calls with unconfirmed capabilities. An explicit rejection can hold back later matching cells in this campaign. Use `vectorprobe resume study.toml --retry-unsupported` to try those controls again. Study exclusions stay in force. [How Vectorprobe decides what to send](docs/how-vectorprobe-decides.md) explains the dated rules, exact-model overrides and evidence.

New studies leave optional generation limits and effort settings to the provider. Anthropic Messages requires `max_tokens`. Vectorprobe uses the dated model maximum when the study omits `max_output_tokens`. Manual extended thinking uses an explicit `thinking_budget` or the highest qualified legal value below that output ceiling. Preflight names the TOML field to supply when the applicable maximum is unknown.

Read the final response in `answer` and returned reasoning in `reasoning.blocks`. Reasoning-capable requests collect available summaries, full traces or opaque evidence, including responses that exhaust their output tokens before answering. `reasoning.reported_tokens` is nullable. Each attempt records its effective timeout and sizing basis. Set `operations.request_timeout_seconds` to choose an explicit deadline.

## Configure direct-provider credentials

Vectorprobe reads provider keys exclusively from the per-user store at `~/.vectorprobe/credentials.json`. For each provider selected for a direct run, enter its key at the masked `vectorprobe auth set` prompt and verify it with `vectorprobe auth status`.

```sh
vectorprobe auth set openai
vectorprobe auth set gemini
vectorprobe auth status openai
```

`auth status` shows whether a local key is saved. Use `auth status openai --json` for the `store` or `missing` status code. Direct preflight checks the selected providers together before sending a request. Validation, estimates, fixture campaigns and offline receipt reconciliation work without keys.

## Compare Grok, Mistral and OpenRouter

Add the following tables to a study. Use `[run].web_search = [false, true]` for paired requests. Each adapter uses the same endpoint for both conditions.

```toml
[providers.xai]
models = ["grok-4.3"]

[providers.mistral]
models = ["mistral-small-2603"]

[providers.openrouter]
models = ["mistralai/mistral-small-2603"]

[providers.openrouter.model_settings."mistralai/mistral-small-2603"]
route = "mistral/zdr"

[providers.openrouter.search]
engine = "exa"
```

Grok 4.3 defaults to low effort on new admissions. A campaign containing the earlier implicit `EFFORT_NONE` mapping requires a fresh run key for additional Grok 4.3 cells. Existing receipts remain readable. `grpc_status` records the RPC status, and `raw_format = "protobuf_json"` labels response messages. Mistral starts a new conversation with `store=false`. Its standard `web_search` tool can return references and connector counts. OpenRouter pins one upstream by default, disables the legacy web plugin, and offers the server tool on search-on cells. With `allow_fallbacks = true`, the same model can answer from a qualified alternate. A conflicting model, unapproved route or explicit search-engine mismatch produces `route_mismatch`. [Allow fallbacks](docs/study-reference.md#allow-fallbacks)

Omit provider-wide and model-specific OpenRouter search settings to use gateway defaults. The standard policy chooses native search on supported endpoints and Exa elsewhere. Account settings can change that choice. OpenRouter documents five results per hosted search, Exa mode `auto`, no per-tool invocation limit and a shared budget of 30 server-tool steps. Set `engine = "native"` to request native search on the pin, or `engine = "exa"` to request Exa. Set `mode`, `max_results` (1–25), `max_uses` or `max_tool_calls` (1–30) explicitly as needed. Model-specific `search` tables override individual settings. Native engines ignore `max_results`, and only Anthropic native search honors `max_uses`. [OpenRouter server-tool guide](https://openrouter.ai/docs/guides/features/server-tools/web-search)

Exa estimates use a dated search-on receipt sample for the model and requested route when available. For an unsampled route the built-in catalog uses the Exa sample with the most searches per call. The estimate report identifies that fallback and records its assumed search units, input floor and output estimate. The fee uses the configured result count, or five by default. Depending on mode, a search costs USD 0.007, 0.012 or 0.015, plus USD 0.001 per result above ten. Native estimates use the pinned endpoint's published search rate when available. A finite Exa search reservation requires an explicit Exa pin, invocation limit and result limit. Unverified upstream funding can still block capped gateway dispatch. Historical exports read the saved wire, including older one-use, one-result requests. To repeat those cells under new settings, choose a new run key and link the original query, model, search condition, reasoning condition and repetition. [OpenRouter search prices](https://openrouter.ai/tool/web-search/)

The built-in catalog can bound these direct search-off routes with an explicit output limit and a disabled Grok reasoning mode. The direct search-on routes have no enforced limit on search invocations. Both OpenRouter conditions can incur an external upstream charge. An existing capped campaign needs a price catalog covering the new route before a placeholder can activate. Keep the campaign directory and set `[budget].price_catalog` to a dated catalog file to admit that policy change.

## Add models to a study

Add a literal model ID to the selected provider’s `models` list. OpenAI, Anthropic, Gemini, xAI and Mistral use provider-specific endpoints. Preflight checks the configured controls, including known sampling and reasoning restrictions. Direct account access is established by the provider response.

Run `vectorprobe refresh-models study.toml` to update the [shared OpenRouter catalog](docs/knowledge-store.md) for the models in a study. Omit the study to refresh all listed text models. The command fetches public metadata without credentials. Validation and estimation work offline with the shared catalog, an existing study snapshot or the bundled baseline.

Use `vectorprobe knowledge show` to compare API answers and rejected settings across models. Add `--model <name>` for token counts, receipt references and OpenRouter routing details. Matching answers and gateway-wide rejections carry over when the catalog changes the fallback pool. An endpoint rejection in a one-member pool applies only to that pool. Past rejections never prevent a new campaign from trying a control. The private [knowledge store](docs/knowledge-store.md) also supports export, import and selective removal. Review study identifiers and location fields before sharing.

A model-specific `route` matches an exact tag first, then a unique case-sensitive prefix. An ambiguous or missing pin fails validation with alternatives. An unlisted model can run without a pin. Strict `zdr = true` requires a listed ZDR endpoint. The campaign saves the selected facts, retrieval time and snapshot digest. Check the served route on each receipt.

The local catalog supplies dated USD prices. A direct model without a published price can run under an unlimited budget. Its receipt keeps token counts and any provider-reported charge. This example supplies prices for a selected model.

```toml
[providers.anthropic.model_settings."claude-sonnet-5-5".price]
date = 2026-11-26
source = "https://platform.claude.com/docs/en/about-claude/pricing"
input_per_million = "2"
output_per_million = "10"
search_per_unit = "0.010"
```

Each rate is optional. The supplied token rates are flat USD per million for their named components. A finite cap still requires limits and rates for all billable components. Use `vectorprobe reconcile study.toml` to apply missing prices to successful recorded receipts. The journal retains the original exposure snapshot and records the supplemental tariff and the previous accounting state.

## Supply prompts

To retain public source pages for a study, preview a private capture recipe with `vectorprobe blueprint sources.toml`. The capture command saves the original HTML, extracted text and a receipt for each named URL. Replay the saved pages offline and use `--template PATH` to try a study prompt template against the verified text. [Source capture, replay and prompt templates](docs/blueprint-capture.md)

Choose the provider and model in `draft.toml`. Run `vectorprobe blueprint sources.toml --draft draft.toml --approve` to check the pages, route, costs and limits. Read the full messages in the private `preview.txt` linked from the terminal. Typing `yes` saves approval for this job and starts drafting. Omit `--approve` for an offline preview. Review the questions in `queries.draft.xlsx` or `queries.draft.csv`. Save the approved rows as `garden.xlsx` or `garden.csv` and copy `queries.manifest.json` beside them as `garden.manifest.json`. [Draft study questions](docs/blueprint-drafting.md)

Blueprint commands print a short summary by default. **Scripts that read the JSON output should add `--json`**, for example `vectorprobe blueprint sources.toml --saved-snapshots --json`. Keep previews and redirected JSON private because they can contain entire source pages.

List query tables in `queries.inline`, then optionally add `[[queries.files]]` entries with unique `id` and `path` values. Paths are relative to the study file. Inline, CSV, XLSX and JSONL rows require `id`, `text` and a declared `language`. Optional fields are `narrative`, `variant` and a string array of `tags`. CSV and XLSX store tags as JSON in a single field. Enter workbook values as literal text. TXT files require a file-level language. Each nonblank line becomes one prompt with an ID of the form `file-id:physical-line-number`. Append new TXT prompts at the end when reusing a run key. Inserting or deleting lines changes subsequent IDs. Text files use UTF-8 and accept an initial BOM.

```sh
vectorprobe validate examples/study.toml --query "What affects spring budburst?" --language en
```

An ad-hoc query replaces the inputs for this invocation. Its ID uses the SHA-256 digest of the exact UTF-8 prompt. Supply `--language` with an ad-hoc query in a multilingual study. A single-language study selects its declared tag automatically.

## Record browser observations

From the study directory, run `vectorprobe manual template study.toml observations.xlsx` to generate one starter row per query. Add a `[gui]` table to pre-fill rows for each planned surface, repetition and control setting. Record each repetition in a fresh browser chat, then import the completed sheet with `vectorprobe manual import study.toml observations.xlsx`. The same commands accept UTF-8 CSV. See `import.summary.json` beside the manual journal for revision IDs. [Collection, evidence and correction procedure](docs/manual-observations.md)

## Read the output

Pass the study TOML to export one dispatch campaign, a published campaign directory to export that campaign, or the directory containing the TOML to combine the study’s API and manual campaigns. Create the ignored `exports/` directory once in the repository root for ad hoc exports. The destination suffix selects the format.

```sh
mkdir exports
vectorprobe export examples/study.toml exports/study-summary.csv
vectorprobe export examples/study.toml exports/study-summary.xlsx
vectorprobe export examples/study.toml exports/study-summary.parquet
```

The API export keeps one row per admitted cell, including unfinished work and unsupported conditions. Schema 7 and later place the reported error code, type, upstream, message and SDK exception beside the outcome, with source paths for each value. The ordered attempt history carries the same fields for earlier sends. `cited_count` shows how many distinct URLs the answer cited and `media_count` counts media URLs. Each line of `source_kinds` classifies the corresponding line of `source_urls`. Open the companion sources table to filter URLs by domain and evidence kind. Join on `run_id`, `job_id` and `attempt_id` to inspect the receipt. A workbook names its overflow file on the Overflow sheet when a value exceeds Excel's limits. [Export data dictionary](docs/export-data-dictionary.md)

In a combined study-directory export, each manual observation revision has its own row. Schema 9 records the instructed search and reasoning settings alongside the displayed controls. Join sources by `observation_revision_id` and read them in `rank` order. Use the `manual_coverage` rows to count observed queries per surface. [Manual fields and coverage](docs/export-data-dictionary.md#manual-observations-and-coverage)

New campaigns automatically export at the latest schema, and earlier campaigns keep their saved schema unless you pass `--latest-schema`. Schema 14 adds provider-supplied links to [recorded web queries](docs/export-data-dictionary.md#recorded-web-queries) and records search evidence by response path in `search_raw`. Schema 15 adds [response steps](docs/export-data-dictionary.md#response-steps) in receipt order and a separate list for evidence with unknown order. Manual rows leave these fields null.

A study TOML file or a dispatch campaign directory selects one campaign. To export an older campaign at schema 15, run `vectorprobe export examples/study.toml exports/study-summary.parquet --latest-schema`. The legacy schema 10 migration still produces schema 12 by default. Combined study-directory exports use the latest schema.

To refresh `attempts.jsonl` and `results.jsonl` with the current fields from the same receipts, run `vectorprobe reproject CAMPAIGN_DIRECTORY`. Both `export` and `reproject` open the journal read-only.

Each dispatch campaign writes UTF-8 `results.jsonl` below `output.directory/<run_id>/`. Each line holds one cell with its assignment, effective request, receipt and outcome. Compare `search.requested` with `search.observed`. Inspect `search.signals` for tool calls, counts and errors, and `search.occurrences` for answer URLs, structured citations and returned sources in provider order. Repeated citations and redirect URIs are preserved. Offline attempts carry `cost_kind = "fixture"`.

To inspect the model's recorded web queries in Python, read a result's original response even if the saved search signals predate query extraction.

```python
from vectorprobe.evidence.search_evidence import reported_search_queries

queries = reported_search_queries(result["provider"], result["raw_response"], include_urls=True)
```

Each record contains `provider`, `query` and `path`. With `include_urls=True`, `url` holds a matching Gemini search link or `None`. In xAI and Mistral paths, `arguments -> $.query` points inside the JSON string stored in `arguments`. The list preserves the original text and order, including repetitions across separate calls. Replayed copies of one action ID contribute once. A failed search can still reveal its query. `None` in place of the list means the receipt had no readable query text. Use the receipt's engine signals and billing evidence separately from the query list.

For direct campaigns, `run`, `resume` and `estimate` show settled spend, any outstanding exposure and the known subtotal when it differs from settled spend. The known subtotal includes the priced portions of open receipts. A Gemini search-on receipt can leave an unbounded charge even when it contains usage and zero visible queries.

To update an existing campaign from saved receipts, run `vectorprobe reconcile CAMPAIGN_DIRECTORY` or `vectorprobe reconcile STUDY.toml`. The command recalculates derived search evidence, gateway classification and accounting locally, then rebuilds `results.jsonl`, `attempts.jsonl` and `study.snapshot.json`. Run `vectorprobe export` again for each CSV, XLSX or Parquet pair you want to refresh. When rehearsing on a copy, pass the copied campaign directory. A copied TOML with an absolute output path still points to its original campaign.

`reconcile`, `reproject`, `export`, `manual template`, `manual import`, `auth`, `knowledge` and `refresh-models` also accept `--json`. See the [command summaries](docs/terminal-output.md#manage-local-records) for examples and report locations.

For a successful Mistral attempt, `vectorprobe reconcile CAMPAIGN_DIRECTORY --billing-evidence FILE.toml` accepts one `[[attempts]]` table per receipt. Supply the exported `attempt_id`, a `date`, a statement or invoice `source` and the documented `cached_input_tokens` or total `connector_charge_usd`, or both. Omit unknown components. The exports retain each supplied value and its source in `accounting.mistral_billing_evidence`. A receipt with a missing cache split keeps its token lower bound.

OpenRouter exports record the requested endpoint, reported provider, reported endpoint and ZDR evidence under `gateway_route`. A listed endpoint model alias can explain a different returned model string. Check `search.signals` for a gateway server-tool invocation and `accounting.counts.search` for billed units. A whole-request reported charge fixes the known subtotal even when individual billing components are unavailable.

In `results.jsonl` and `attempts.jsonl`, each corrected attempt carries an entry in `accounting.reconciliation_history`. It records the UTC time, rule version, and previous search observation, exposure state and USD cost. Another pass adds an entry only when the derived receipt changes again.

Reusing the study ID and run key preserves existing rows. Validation reports matching cells, previously admitted cells omitted from this invocation, and additions. A changed request, label or capability on an existing coordinate requires a new run key. Publication stages a complete local file. An interrupted writer may leave `results.jsonl.tmp`. Preserve the published results and remove the temporary file only after confirming the writer has stopped.

Exit code 0 means the local preview succeeded or execution finished, including explicit skips. Exit code 1 indicates an error, unknown outcome, incomplete response, truncation or pending work such as a cap stop. Exit code 2 indicates invalid arguments, an invalid study, a campaign conflict or a local configuration or storage error.

## Run the offline tests

Use the project environment from the repository root. Run the saved-campaign and installed CLI compatibility gate with the locked dependencies.

```sh
python -m tests tests.test_saved_campaigns tests.test_offline_entrypoints
```

The runner accepts standard `unittest` arguments. Use `python -m tests tests.configuration.test_study` for one module or `python -m tests discover` for discovery. It installs the socket guard before collecting tests and gives console subprocesses the same guard. Each invocation uses a fresh credential home and scratch directory beside the checkout. To select another scratch parent, set `VECTORPROBE_TEST_TMPDIR` to an existing writable directory outside the checkout.

The gate compares disposable copies of historical journals with frozen projection and export files. The wheel check builds and installs locally, uses the environment’s existing dependencies, and exercises both CLI entry points from a separate directory. [Fixture inventory and producer commits](tests/fixtures/campaigns/README.md)
