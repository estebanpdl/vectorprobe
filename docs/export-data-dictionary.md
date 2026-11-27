# Analytical export data dictionary

Run `vectorprobe export study.toml summary.csv`, `vectorprobe export study.toml summary.xlsx` or `vectorprobe export CAMPAIGN_DIRECTORY summary.parquet`. Each command reads one SQLite snapshot in original admission order. The TOML locator needs only the study ID, run key and output directory. Use an existing directory for the destination. The command replaces the named summary after the complete file has been written.

**One row represents one admitted cell.** Count rows before applying outcome filters. Cells omitted from a later study revision, unsupported conditions, pending sends, refusals and incomplete answers all retain their row. Join `run_id` and `job_id` to `results.jsonl`. Join the nullable `attempt_id` to the same job in `attempts.jsonl` for the selected attempt. This is the highest recorded ordinal, including a replacement that has yet to finish. The ordered `attempts` column also retains earlier sends and their costs. Published JSONL files can lag an interrupted run. Export uses the journal.

## File conventions

| Type in the tables | Parquet | CSV |
| --- | --- | --- |
| Text | UTF-8 string | UTF-8 field with reversible spreadsheet escaping |
| Integer, number, flag | Signed 64-bit integer, 64-bit floating point, Boolean | Base-10 integer, decimal or floating-point number, lowercase `true` or `false` |
| UTC | Timestamp with microsecond precision and UTC timezone | ISO 8601 with UTC offset |
| USD | Exact base-10 string in the journal's precision | Same decimal text. Use a decimal type when summing or comparing money. |
| JSON | UTF-8 string containing compact JSON | Same JSON text. Object keys are sorted. |
| List | Typed list of strings or records | Compact JSON array in the same element order |

Every column has a fixed type even when an entire campaign has missing values. An unavailable value is null in Parquet and the literal two characters `\N` in CSV. Zero is a measured or recorded zero. Empty text, `[]`, and `{}` each retain their own meaning. CSV uses double-quoted fields, doubled embedded quotes and CRLF record boundaries. A quoted value can contain commas and line breaks. Read it with a CSV parser.

A CSV text field beginning with a formula marker such as `=`, `+`, `-` or `@` receives one leading apostrophe. The guard also covers leading whitespace before a marker, common full-width markers and initial tab or line breaks. A literal apostrophe prefix or the literal text `\N` also receives an apostrophe. To recover the original text in a program, detect the null marker first, then remove one initial apostrophe from an escaped field. JSON array and object cells can be parsed directly. Parquet stores typed strings as supplied. Byte-identical repeats require the same journal snapshot and writer version.

### Excel workbooks

`Cells 1` has the same columns and order as CSV and Parquet. Each worksheet holds a header and up to 1,048,575 data rows. Further rows continue on `Cells 2`, `Cells 3` and so on. An empty cell represents null. Token counts and USD amounts are Excel numbers, flags are Boolean, and local timestamps are ISO 8601 strings with their UTC offset. Lists and records use JSON text. All text is written as an explicit string cell, including values beginning with `=`, `+`, `-`, `@`, a tab or a carriage return. Excel displays the original text without evaluating it.

If a value exceeds 32,767 UTF-16 units, its cell shows a preview ending with `[full value in Overflow record N]`. The **Overflow** sheet names a companion `vectorprobe-overflow-<sha256>.jsonl` file beside the workbook. Its one-based line N contains the full original value under `value`, plus the `run_id`, `job_id` and `column` needed to rejoin it. The same convention covers long answers, reasoning, and serialized lists of attempts. Keep the named file with the workbook when sharing it.

Excel calculates with about 15 significant digits. If a numeric cell needs more precision, a cell comment points to its exact value in the same companion file. A value beyond Excel's numeric range displays the marker directly. CSV and Parquet keep the original USD decimal text, including very small charges and large reservations.

## Researcher view

Export schema version 2 places the question, models, reasoning text and final answer first. Continue across the row for conditions, usage and costs. Join keys and receipt provenance appear at the end. CSV, XLSX and Parquet use the same ordered fields and retain the original admission order.

### Questions and answers

| Columns in file order | Type | Meaning and source |
| --- | --- | --- |
| `schema_version` | Integer | Version 2 of the analytical export. The journal and JSONL projections retain their own versions. |
| `study_id`, `query_id`, `language`, `narrative` | Text | Study and query identifiers, language, and the study-supplied narrative label. Pair translations using the study's intended prompt mapping. |
| `prompt`, `system_prompt` | Text | Frozen user and optional system instructions from the effective request. |
| `provider`, `requested_model`, `returned_model`, `returned_model_version` | Text | Assigned adapter and model, followed by the model and version the provider actually reported. Either returned field can be absent. |
| `reasoning_text`, `answer` | Text | Readable reasoning blocks joined with a newline, then the final answer. Use the answer for narrative analysis. Either can be null independently. |

<a id="search-and-reasoning"></a>

### Conditions and outcomes

| Columns in file order | Type | Meaning and source |
| --- | --- | --- |
| `repetition_index` | Integer | One-based repetition in the study coordinate. |
| `search_requested`, `search_observed` | Flag, text | Assigned search condition and evidence of tool use in the receipt. |
| `reasoning_requested`, `reasoning_condition`, `echoed_effort`, `reasoning_observed` | Flag, text, text, text | Explicit binary assignment, saved condition (on, off or provider_default), returned effort and observed reasoning use. An omitted assignment has a null flag. |
| `status`, `finish_reason`, `reason`, `error_class` | Text | Normalized cell outcome, provider finish reason, outcome explanation and error classification. Correctness is assessed by the study. |

### Token and search usage

| Columns in file order | Type | Meaning and source |
| --- | --- | --- |
| `input_tokens`, `output_tokens`, `reasoning_tokens`, `cached_input_tokens`, `billed_search_units` | Integer | Normalized selected-attempt input, output, reasoning and cached input tokens, followed by search units inferred for accounting. A nullable search count can be incomplete. |
| `non_reasoning_output_tokens`, `total_tokens`, `reported_total_tokens`, `cache_write_tokens`, `reasoning_reported_tokens` | Integer | Output excluding reasoning, normalized total, provider-reported total, cache writes and observed reasoning counter. Reasoning may already be part of output. |
| `native_output_tokens`, `native_candidate_tokens`, `native_completion_tokens` | Integer | Native usage.output_tokens, Gemini usageMetadata.candidatesTokenCount and usage.completion_tokens, where supplied. |

<a id="outcome-usage-and-financial-evidence"></a>

### Costs and exposure

| Columns in file order | Type | Meaning and source |
| --- | --- | --- |
| `cost_kind`, `cost_usd`, `settled_cost_usd`, `known_subtotal_usd` | Text, then USD | Cost classification, selected journal cost, closed amount and known priced subtotal. A partial subtotal can coexist with an open charge. |
| `cost_components_usd`, `missing_cost_components`, `price_catalog` | JSON, list, text | Priced components, missing billing evidence and catalog version. |
| `exposure_state`, `reservation_usd`, `open_exposure_upper_usd`, `open_exposure_unbounded`, `open_attempt_count` | Text, USD, USD, flag, integer | Selected attempt's state, original reservation, current open bound and whether it is unbounded. The count covers all open attempts on this cell. A closed attempt has a null upper bound and a false unbounded flag. |

### Study settings and their evidence

| Columns in file order | Type | Meaning and source |
| --- | --- | --- |
| `variant`, `tags` | Text, list | Optional study labels. |
| `admission_capability`, `capability`, `capability_reason` | Text | Original and current capability dispositions and the active mapping's explanation. |
| `generation`, `generation_policy` | JSON | Frozen controls and their effective values, origins and defaults. |
| `request_timeout_seconds`, `transport_timeout_seconds`, `worker_timeout_seconds`, `timeout_basis` | Integers, then JSON | Requested deadline, duration passed to the SDK, worker cutoff with grace period and sizing basis. Older receipts can omit the transport deadline. |
| `endpoint`, `api_version`, `requested_region`, `served_region` | Text | Configured API endpoint, version and region followed by the observed region. |
| `requested_route`, `returned_upstream`, `reported_provider`, `endpoint_model`, `served_tag`, `route_evidence` | Text | Requested endpoint pin, returned upstream, reported provider, endpoint model, served tag and evidence quality. A provider name alone cannot establish the served tag. |
| `allow_fallbacks`, `zdr_required`, `zdr_reported` | Flag | Routing policy, required zero-data retention and explicit receipt evidence. |
| `search_sent`, `search_scope`, `search_mechanism`, `search_version`, `search_off_condition_evidence` | Flag, text, text, text, flag | Evidence the tool definition was sent, its scope, mechanism, version and any evidence on an off condition. |
| `search_signal_count`, `search_occurrence_count`, `search_occurrences` | Integers, list | Lengths of normalized signals and occurrences, then ordered occurrences with kind, path, URL and title, including duplicates. Raw signals are accessible by job and attempt. |
| `reasoning_effective_enabled`, `reasoning_provider_default` | Flag, JSON | Resolved enablement and dated model or endpoint default. |
| `reasoning_controls`, `reasoning_control_origins`, `reasoning_controls_sent` | JSON | Saved settings, origins and controls evidenced as sent. An empty sent object records omission in a delivered request. Null indicates missing evidence. |
| `reasoning_capture`, `reasoning_capture_origin`, `reasoning_capture_sent` | JSON, text, JSON | Visibility options, their source and options evidenced as sent. |
| `reasoning_kind`, `reasoning_blocks` | Text, list | Aggregate kind and ordered blocks with path, nullable kind and nullable text. Opaque blocks use encrypted-redacted and omit text. |
| `has_readable_text`, `has_opaque_content`, `reasoning_conflict`, `reasoning_off_condition_evidence` | Flag | Readable or opaque presence, conflicting evidence and observed use with an effective off setting. |

<a id="cell-identity-assignment-and-request"></a>

### Identity and provenance

| Columns in file order | Type | Meaning and source |
| --- | --- | --- |
| `run_id`, `job_id`, `attempt_id`, `attempt_count` | Text, text, text, integer | Campaign digest, immutable job ID, nullable selected attempt ID and total attempts. Use these keys to join the source projections. |
| `plan_revision`, `active_revision`, `spec_digest`, `request_digest`, `active_spec_digest`, `active_request_digest` | Integers, then text | Admission and active revisions, original specification and request digests, then their active equivalents. A compatible adapter upgrade preserves the job ID. |
| `planned_order`, `dispatch_order` | Integer | Admission position and selected attempt's dispatch order. |
| `transport_mode`, `adapter`, `sdk_version`, `request_id`, `response_id` | Text | Saved transport, adapter, SDK version and provider identifiers. The fake transport identifies fixtures. |
| `scheduled_at`, `started_at`, `ended_at`, `provider_created_at` | UTC, except provider timestamp as JSON | Admission, transport start and observation times. The native provider timestamp retains its original representation. |
| `wait_seconds`, `latency_seconds` | Number | Selected attempt's time in the scheduler queue and transport latency. |
| `dispatch_state`, `delivery`, `http_status`, `grpc_status`, `error_code`, `error_message`, `raw_format`, `raw_issue`, `echoed_effort_path` | Text, except integer HTTP status | Journal state, delivery evidence, transport statuses, error diagnostics, raw representation and any raw issue. The last field gives the JSON path of the returned reasoning effort. |
| `attempts` | List | Per-attempt records in ordinal order, including replacements and prior open charges. Sum each attempt ID once to calculate campaign spend. |

The nested `attempts` records retain each ordinal, admission reason, replacement link, dispatch and receipt statuses, timeouts, pricing and exposure, reasoning blocks and effort echo. See the raw attempt ledger for original response bodies and retry timing.

## Reading reasoning evidence

The aggregate kind `none` means a parseable response contained no qualifying block. A null kind can also accompany readable text of undetermined completeness. An opaque-only receipt can have a block, a null token count and no readable text. A historical receipt without a reasoning projection has null reasoning measurements. Use only `answer` for final-answer narrative analysis. Trace text and URLs belong to the reasoning evidence.

**Examples of receipt shapes**

| Model | Off condition | On condition and raw response paths |
| --- | --- | --- |
| GPT-6 Luna | Explicit zero at `$.usage.output_tokens_details.reasoning_tokens` | Summary at `$.output[0].summary[0].text`, with an opaque sibling. Effort echo `medium`. |
| Claude Sonnet 4.6 | Aggregate output present, reasoning split absent | Summary at `$.content[0].thinking` and opaque signature. Count at `$.usage.output_tokens_details.thinking_tokens`. |
| Gemini 2.5 Flash-Lite | 993 native candidate tokens, reasoning split absent | A part with `thought=true` supplies `$.candidates[0].content.parts[0].text`. Count at `$.usageMetadata.thoughtsTokenCount`. |
| Qwen 3.8 27B via OpenRouter | Explicit zero in the Responses usage details | Typed full text at `$.output[0].content[0].text`. Effort echo `xhigh`. Route `near-ai/fp8`, reported provider `Near AI`, dated endpoint model, null served tag. |
| Grok 4.3 | 303 native completion tokens, reasoning split absent | Readable `$.outputs[0].message.reasoning_content` has null kind and an opaque sibling. Count at `$.usage.reasoning_tokens`. Effort echo `EFFORT_LOW`. |

Mistral Conversations fixtures also cover full text in a `thinking` chunk under `$.outputs[].content[].thinking[].text` with only an aggregate completion count. These examples describe individual receipts and adapter fixtures. Trace availability, output wording, tool use, latency and cost can change across repetitions, dates, languages, versions and routes.
