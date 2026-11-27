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

## Cell identity, assignment and request

A source without a prefix below is a field in `results.jsonl`. An attempt source belongs to the matching row in `attempts.jsonl`.

| Columns | Type | Meaning and source |
| --- | --- | --- |
| `schema_version`, `study_id`, `run_id`, `job_id` | Integer, then text | Source result schema version, study label, campaign key digest and immutable cell identifier. |
| `attempt_id`, `attempt_count`, `attempts` | Text, integer, list of records | Selected attempt, total attempts and complete ordinal history. An undispatched cell may have zero attempts and an empty list. |
| `plan_revision`, `spec_digest`, `request_digest`, `active_revision`, `active_spec_digest`, `active_request_digest` | Integer revisions, text digests | First admission and active definition. An eligible adapter upgrade retains the original job ID. |
| `planned_order`, `dispatch_order`, `repetition_index` | Integer | One-based admission position, actual selected dispatch position across the campaign, and repetition within the coordinate. |
| `query_id`, `language`, `narrative`, `variant`, `tags` | Text, tags are a list of text | Study-supplied labels. Pair translations using study labels and the intended prompt mapping. |
| `prompt`, `system_prompt`, `generation`, `generation_policy` | Text prompts, JSON settings | Frozen `effective_request` fields. The policy records effective values, origins and defaults when available. |
| `provider`, `requested_model`, `returned_model`, `returned_model_version` | Text | Adapter assignment, requested model ID, returned model ID and explicit response version. A version can be present on its own. |
| `endpoint`, `api_version`, `requested_region`, `served_region` | Text | Configured API, version and region from the effective request, then the observed serving region. |
| `requested_route`, `returned_upstream`, `reported_provider`, `endpoint_model`, `served_tag`, `route_evidence` | Text | Configured route and returned upstream. The next three come from `gateway_route.reported_provider`, `.endpoint_model` and `.reported_endpoint`. Evidence may identify only a provider. A selected endpoint's dated model alias and its served tag are independent. |
| `allow_fallbacks`, `zdr_required`, `zdr_reported` | Flag | Gateway route policy and explicit zero-data-retention evidence. An omitted serving tag or confirmation stays null. |
| `transport_mode`, `adapter`, `sdk_version`, `request_id`, `response_id` | Text | Saved transport, selected attempt's adapter and SDK, and provider identifiers. `fake` identifies fixtures. |
| `admission_capability`, `capability`, `capability_reason` | Text | Original and active capability dispositions, plus the active mapping's explanation. |

## Search and reasoning

| Columns | Type | Meaning and source |
| --- | --- | --- |
| `search_requested`, `search_sent`, `search_observed` | Flag, flag, text | Assigned condition, evidence the tool was sent, and observation from the receipt. Availability alone does not establish use. |
| `search_scope`, `search_mechanism`, `search_version`, `search_off_condition_evidence` | Text, last is a flag | Evidence scope, tool and version, and whether evidence appeared in an off condition. |
| `search_signal_count`, `search_occurrence_count`, `search_occurrences`, `billed_search_units` | Integer counts, occurrences are a list of records | Lengths of normalized `search.signals` and `search.occurrences`. Each occurrence has text `kind`, `path`, `url` and `title` in provider order, including duplicates. Billing units come separately from `accounting.counts.search`. Raw spans and signal details remain accessible by job and attempt ID. |
| `reasoning_requested`, `reasoning_condition`, `reasoning_effective_enabled` | Flag, text, flag | Explicit binary coordinate (null when omitted), saved `reasoning.requested` (`off`, `on` or `provider_default`), and resolved enablement. Historical cells can lack the whole projection. |
| `reasoning_provider_default` | JSON | Dated documented default with its model, endpoint, effort and source when known. A provider can choose a different default for another endpoint or version. |
| `reasoning_controls`, `reasoning_control_origins`, `reasoning_controls_sent` | JSON | Saved mode settings, their origins, and settings evidenced as sent. An empty sent object records omitted controls in a received request. A null sent object means delivery did not establish the settings. |
| `reasoning_capture`, `reasoning_capture_origin`, `reasoning_capture_sent` | JSON, text, JSON | Visibility options (such as a summary or signature request), source of that choice and options evidenced as sent. Some providers supply readable content automatically. |
| `echoed_effort`, `echoed_effort_path` | Text | Verbatim effort from the selected raw response and its JSON path. Responses endpoints use `$.reasoning.effort`. xAI uses `$.settings.reasoning_effort`. Both fields are null when the receipt supplied no recognized echo. |
| `reasoning_observed`, `reasoning_reported_tokens` | Text, integer | `reasoning.observed` and `.reported_tokens`. Values include `used`, `not_used`, `unknown` and `not_applicable`. A positive count or readable evidence can support use. Absent or conflicting evidence limits inference. |
| `reasoning_kind`, `reasoning_blocks`, `reasoning_text` | Text, list of records, text | Aggregate kind, ordered normalized blocks, and readable block text joined with a newline. Each block preserves its raw response `path`, nullable `kind`, and nullable `text`. Opaque blocks have kind `encrypted-redacted` and null text. |
| `has_readable_text`, `has_opaque_content`, `reasoning_conflict`, `reasoning_off_condition_evidence` | Flag | Normalized visibility, opaque presence, conflicting evidence and observed use with an effective off setting. Interpret these alongside delivery and block kind. |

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

## Outcome, usage and financial evidence

| Columns | Type | Meaning and source |
| --- | --- | --- |
| `status`, `dispatch_state`, `delivery`, `http_status`, `grpc_status`, `finish_reason` | Text, except integer HTTP status | Normalized cell outcome, selected journal attempt state, receipt delivery, transport statuses and provider finish reason. A successful finish can still yield an incorrect answer. Correctness is assessed by the study. |
| `answer`, `reason`, `error_class`, `error_code`, `error_message`, `raw_format`, `raw_issue` | Text | Final-answer text and normalized diagnostics. A parse failure or reasoning-only truncation can leave the answer null. Use the receipt IDs for raw evidence. |
| `scheduled_at`, `started_at`, `ended_at`, `provider_created_at` | UTC, except native timestamp as JSON | Local UTC timestamps for admission, transport start and attempt observation. Provider timestamps retain their original numeric or string representation. |
| `wait_seconds`, `latency_seconds`, `request_timeout_seconds`, `transport_timeout_seconds`, `worker_timeout_seconds`, `timeout_basis` | Numbers for durations, integers for deadlines, JSON basis | Recorded wait and measured latency. The request deadline retains its sizing basis. The transport deadline is the duration passed to the SDK after applying its representable maximum. Older receipts omit this value. The worker cutoff includes a grace period. |
| `input_tokens`, `output_tokens`, `non_reasoning_output_tokens`, `reasoning_tokens`, `total_tokens`, `reported_total_tokens`, `cached_input_tokens`, `cache_write_tokens` | Integer | Selected `token_counts` from accounting. The normalized total may be derived. Historical accounting can include billing assumptions. Use `reasoning_reported_tokens` for the observed reasoning count. Never add reasoning tokens to an output total that already includes them. |
| `native_output_tokens`, `native_candidate_tokens`, `native_completion_tokens` | Integer | Native `usage.output_tokens`, Gemini `usageMetadata.candidatesTokenCount`, and `usage.completion_tokens` as applicable. A provider can report a native count while the normalized visible/reasoning split is null. |
| `cost_kind`, `cost_usd`, `settled_cost_usd`, `known_subtotal_usd` | Text kind, USD amounts | Source classification, selected journal cost, amount in a settled or uncharged state, and known priced subtotal. Fixture costs are synthetic. A partial subtotal can coexist with an open charge. |
| `cost_components_usd`, `missing_cost_components`, `price_catalog` | JSON, list of text, text | Named priced components, missing evidence and catalog version from the selected attempt's accounting. |
| `exposure_state`, `reservation_usd`, `open_exposure_upper_usd`, `open_exposure_unbounded`, `open_attempt_count` | Text, USD, USD, flag, integer | Selected exposure state, original reservation, current open upper bound, and whether the open amount lacks a finite bound. The count includes **all** open attempts on the cell. A closed attempt has a null open upper bound and a false unbounded flag. A cell without attempts has null attempt-level fields. |

Each record in `attempts` has its own `attempt_id`, `ordinal`, `active_revision`, `admission_reason`, `resend_of_attempt_id`, `dispatch_order`, `dispatch_state`, `delivery`, `status`, `http_status`, `grpc_status`, `finish_reason`, `latency_seconds`, both timeout fields, cost kind, settled cost, known subtotal, exposure state, reservation, open upper bound and unbounded flag. It also carries its observed reasoning, reported count, kind, blocks, echoed effort and echo path. Types and units match their cell-level counterparts. A replacement can answer a question while an earlier attempt still has an open charge. For campaign spend, aggregate `attempts` once per attempt ID.
