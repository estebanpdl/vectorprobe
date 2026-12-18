# Analytical export data dictionary

## Export inputs

Run `vectorprobe export INPUT OUTPUT` with an existing destination directory. The suffix `.csv`, `.xlsx` or `.parquet` selects the format for both the named table and its sources companion. For example, `vectorprobe export . summary.csv` in a study folder writes `summary.csv` and `summary.sources.csv` from read-only journal snapshots.

| Input | What the export contains |
| --- | --- |
| Study TOML **file**, e.g. `study.toml` | One dispatch campaign, located by study ID, run key and output directory. Pass `--latest-schema` to export an older campaign with the current columns. |
| Dispatch campaign directory | One API campaign in original admission order. Both dispatch locators keep the saved schema by default, except for the migration from 10 to 12. Use `--latest-schema` for current columns. |
| Published manual campaign directory under `<output.directory>/manual/<study-digest>/<campaign-id>/` | The batch’s observation revisions and sources, with study-wide manual history used to identify the current revision and calculate coverage. |
| Study **directory** containing `study.toml` or a single study TOML | All published campaigns for that study ID in its configured output. The current study queries define the manual coverage coordinates and prompt hashes. |
| Journal-only output directory containing one study | All its published campaigns. Manual coverage uses saved query and language coordinates. For a shared output with multiple study IDs, select the directory containing the intended study TOML. |

**Each API cell has one row.** Cells omitted from a later study revision, explicit skips, unsupported conditions, pending sends, refusals and incomplete answers all retain their row. Join `run_id` and `job_id` to `results.jsonl`. Join the nullable `attempt_id` to the same job in `attempts.jsonl` for the selected attempt. This is the highest recorded ordinal, including a replacement that has yet to finish. The ordered `attempts` column also retains earlier sends and their costs. Published JSONL files can lag an interrupted run. In a mixed export, select the desired `row_kind` before counting.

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

If a value exceeds 32,767 UTF-16 units, its cell shows a preview ending with `[full value in Overflow record N]`. The **Overflow** sheet names a companion `vectorprobe-overflow-<sha256>.jsonl` file beside the workbook. Its one-based line N contains the full original value under `value`, its `column` and the applicable identifiers. Use `run_id` and `job_id` for API cells, `observation_revision_id` for manual observations, and `rank` to identify a source within either. Keep the named file with the workbook when sharing it.

Excel calculates with about 15 significant digits. If a numeric cell needs more precision, a cell comment points to its exact value in the same companion file. A value beyond Excel's numeric range displays the marker directly. CSV and Parquet keep the original USD decimal text, including very small charges and large reservations.

## Manual observations and coverage

Schema 8 adds three row kinds. Use `api_cell` for scheduled API cells, `manual_observation` for individual GUI revisions and `manual_coverage` for the state of each declared query and language per surface. On manual rows `transport_mode` is `manual`. On observation rows `prompt` is the verbatim input `prompt_text`, and `narrative`, `variant` and `tags` come from the saved query. [Collection and correction procedure](manual-observations.md)

| Columns | Type and interpretation |
| --- | --- |
| `row_kind`, `prompt_sha256` | Row type and SHA-256 of the prompt’s exact UTF-8 bytes. API cells use the prompt in the saved effective request. Coverage rows have a null hash. |
| `paired`, `system_prompt_notice` | In a combined export, the flag identifies an API and GUI match on study ID, query ID, language and prompt hash. A matching API cell with a saved system prompt carries `API system prompt not reproduced in GUI`. Its GUI counterpart carries the notice if any matching API cell had a system prompt. Use the selected API cell’s notice when inspecting one pair. The flag is null on coverage rows and on a standalone API campaign export. |
| `surface`, `model_label`, `verbatim_paste_attested` | Stable GUI identifier, exact visible model label (null when hidden) and the Boolean attestation that the investigator pasted the exact prompt. |
| `ui_search_shown`, `ui_reasoning_shown` | Displayed browser controls or indicators, each `on`, `off` or `unknown`. Use the API assignment and receipt columns for API arms. |
| `planned_search`, `planned_reasoning` | Schema 9. GUI instructions for the observation, each `on`, `off` or null when unrecorded. Compare each instruction to its corresponding `ui_*_shown` field. Coverage and API rows use null. Earlier manual journals retain unrecorded instructions as null on export. |
| `repetition`, `observed_at`, `observed_at_offset`, `observer` | Positive GUI repetition, UTC observation instant, offset originally entered (such as `-05:00` or `Z`), and the observer pseudonym. Use `repetition_index` for API arms. |
| `new_chat`, `temporary_chat`, `memory_personalization`, `custom_instructions` | An accepted repetition has `new_chat=on`. The other three fields describe the conversation settings as `on`, `off` or `unknown`. |
| `account_context` | JSON with `plan`, `signed_in`, `ui_language`, `coarse_location` and `vpn_state`. The intake column `account_plan` becomes `plan`. Unknown values are recorded as `unknown`. |
| `observer_outcome`, `answer_text`, `ui_message`, `notes` | The observer’s category (`answer`, `refusal` or `no_answer`), verbatim answer, verbatim UI banner or error, and separate investigator notes. A refusal or a missing answer can have only a UI message. |
| `run_id`, `input_sha256`, `input_format`, `source_row`, `imported_at` | Manual batch ID, SHA-256 of the accepted input file, `csv` or `xlsx`, one-based source row including the header, and UTC import time recorded in the journal. Replaying an equivalent batch returns the original input provenance. |
| `observation_id`, `observation_revision_id`, `supersedes`, `revision_number` | Stable identity across corrections, identity of this immutable version, prior revision ID (null on the original), and one-based position in the chain. |
| `current_revision_id`, `current_revision_number`, `is_current_revision` | The latest published revision of that logical observation at export time, its one-based position, and whether this row is that revision. Filter on the Boolean for current observations. Use `observation_id` and `revision_number` to read the history. |
| `evidence_files` | Ordered list of records. Each `path` is relative to the study TOML’s directory. Each `stored_path` locates a copy under the configured output directory. `sha256` identifies the accepted bytes. `availability` is `available` or `unavailable` when checked at export. An altered copy raises an integrity error. An empty list means the observation has no attachments. |
| `source_count` | On observations, the number of visible source entries, including repeated URLs and label-only entries. Each entry has its own row in the sources companion. |
| `coverage_state`, `manual_campaign_count` | On coverage rows, `observed` or `not observed` and the number of published manual campaigns in the coverage snapshot. The reader uses that count to compare overlapping snapshots. |

Manual observation fields are null on API rows, including when the reader projects an older API export. On manual rows the API `status`, `error_class`, provider error fields, search and reasoning assignments and evidence, token and cost fields, request and attempt identifiers, model version, provider route, schedule and latency are null. Manual journals have no wire request. Use `answer_text` and `observer_outcome` for the GUI response.

**Coverage.** Count each declared `(query_id, language)` once per surface. With declarations from the study TOML, at least one current observation on that surface must also match the declared prompt SHA-256. Editing the prompt under the same ID and language yields `not observed` until the new text has a current observation. Repetitions and all three observer outcomes count equally toward that single coordinate. For a journal-only export, including a single manual campaign, the saved declarations supply query and language coordinates. Any current observation at the coordinate counts regardless of prompt hash. Exact hash matching still applies to API–GUI pairing.

A study-directory export also includes surfaces declared in `[gui]`, even before the first manual import. In that case each declared query is `not observed` and `manual_campaign_count` is zero. A surface used outside the plan appears alongside planned surfaces. Coverage measures query presence per surface. The template gives the planned row count across repetitions and control combinations.

Use scheduled API cells for API coverage and the distinct manual coverage rows for each GUI surface. The GUI procedure has no scheduled cells or API budget.

## Approved query provenance

Schema 10 and later carry the following nullable fields on each API cell and manual observation imported from a reviewed draft. The values come from the journal. Ordinary questions, coverage rows and historical records without saved provenance have nulls throughout. Answer citations and GUI sources continue to use the companion sources table.

| Fields | Meaning |
| --- | --- |
| `query_provenance_id`, `draft_snapshot_id` | SHA-256 identifiers for the verified candidate record and immutable source snapshot. The provenance ID indexes the paired review manifest. |
| `draft_source_url`, `draft_source_passage` | The operator-named URL and exact passage used to produce the candidate. |
| `draft_claim`, `draft_attribution` | The claim extracted from that passage and its speaker or source when recorded. |
| `draft_template_version`, `draft_template_sha256`, `draft_schema_version`, `draft_schema_sha256` | Version and digest of Vectorprobe’s drafting prompt template and its output schema. The schema version is an integer. |
| `draft_original_text`, `draft_original_text_sha256` | Candidate wording before human review and SHA-256 of its UTF-8 bytes. Compare with `prompt` and `prompt_sha256` for the effective study wording. |
| `drafting_provider`, `drafting_model`, `draft_time` | Provider and literal model ID selected for drafting, and the UTC receipt time. |
| `draft_job_id`, `draft_receipt_sha256` | Identifiers for the original drafting job and its sealed receipt. |

To compare models, use the drafting provider and model alongside `provider`, `requested_model` and any `returned_model` recorded on an API row. Manual observations retain the screen label in `model_label`.

## Researcher view

The following sections describe API receipts. Export schema version 4 adds the OpenRouter search settings from the saved request and the engines reported in the receipt. Source counts and ordered lists follow the conditions and outcome. CSV, XLSX and Parquet use the same ordered fields and retain the campaign’s original admission order.

Later schema 4 writers append `listed_route_precision` after `attempts`. It records a recognized precision suffix on the preferred OpenRouter endpoint in the dated snapshot. Earlier schema 4 tables omit this column.

Schema 5 records the saved pool and serving evidence. Schema 6 adds search location. Schema 7 adds reported errors to each cell and its ordered attempts. Schema 8 adds manual observations and coverage. Schema 9 adds instructed GUI settings. Schema 10 appends approved query provenance. Schema 11 retains that provenance and drops the two model comparison flags. Schema 12 adds the runner's rejection and hold references.

Schema 13 appends [recorded web queries](#recorded-web-queries). Schema 14 adds query links and [raw search data](#raw-search-data). Schema 15 adds [response steps](#response-steps). New campaigns automatically export at the latest schema, and earlier campaigns keep their saved schema unless you pass `--latest-schema`. The legacy schema 10 migration still exports schema 12 by default. Manual exports and combined study-directory exports use the latest schema. Admitting a new sourced cell advances an older campaign to the current schema. A compatible addition with search location advances it to at least schema 6. A fallback-only addition advances schema 4 to at least schema 5.

| Schema 6 column | Interpretation |
| --- | --- |
| `search_location_profile` | Requested name, including `none` for current neutral cells. Search-off and historical OpenAI rows have null here. A skipped named cell retains its name. |
| `search_location_requested` | JSON object containing the normalized geographic fields. An empty object identifies a current neutral assignment. A null value identifies an inapplicable or historical assignment. |
| `search_location_reported` | Nullable JSON list of structured observations with their scope, raw path and value. Configuration echoes, tool inputs and search-action reports are identified separately. |
| `search_location_evidence` | JSON containing the provider tool path, submitted object or omission, delivery, scope, dated neutral basis, search observation, executed-engine evidence, disagreement and comparison disposition. Search-off has null evidence. |

The attempt ledger stores the location evidence for each attempt. The cell export uses the selected attempt. A documented default describes the provider contract. An echoed configuration describes the tool settings. Neither establishes where a particular search ran. A confirmed non-native downgrade on a named gateway arm has disposition `excluded_non_native`. `engine_uncertain`, `search_use_uncertain`, `no_search` and `reported_conflict` identify different reasons to set a take aside. `localized_request` identifies an observed comparable search with the requested hint. Provider application of the hint can still be unreported.

Gateway receipts can identify each executed engine at `$.openrouter_metadata.pipeline[*].data.executed_engines["openrouter:web_search"][*]`. Each observation retains its raw index. The normalized list preserves repeated executions. Schema 5 and 6 use null when engine evidence is absent. Historical schema 4 uses its original representation.

| Schema 5 column | Meaning |
| --- | --- |
| `served_differs_from_requested` | Nullable boolean for the selected attempt. An exact alternate tag or a different provider proves true. An exact preferred tag or a matching provider with just the preferred tag in the pool proves false. A same-provider ambiguity, conflicting or missing evidence, failed hop, unsent cell or direct-provider row yields null. |
| `served_route_precision` | An explicit final precision or the dated listing precision for an exact served tag. A provider-only inference cannot supply endpoint precision. |
| `allowed_tags` | Allowed endpoint tags saved at admission, preferred first. |
| `served_provider`, `serving_granularity` | Selected provider and the level of detail supported by the receipt (`exact_endpoint`, `provider_only`, `unreported` or `conflicting`). A policy violation remains visible in `route_evidence=mismatch`. |
| `served_provider_source`, `served_tag_source` | Receipt field path, response header or dated listing field supporting the corresponding assertion. |
| `listed_precision_source`, `served_precision_source` | Source of the preferred and served precision. A dated listing can supply its quantization field or a recognized tag suffix. Missing evidence yields null. |

The result JSONL carries the same selected-attempt difference and precision. Its `gateway_route` object identifies the preferred tag from the admission and the allowed tags from the saved wire. It also records the serving sources and granularity. The attempt JSONL keeps gateway strategy, attempt counters and reported hops in `gateway_route` alongside the raw receipt. A study that prioritizes answer coverage can admit alternate deployments with different rates, precision or default search behavior. Use the observed evidence to stratify those rows for a deployment-specific analysis.

### Questions and answers

| Columns in file order | Type | Meaning and source |
| --- | --- | --- |
| `schema_version` | Integer | Cell export schema. Journal and JSONL formats have independent versions. |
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
| `status`, `finish_reason`, `reason`, `error_class` | Text | Normalized cell outcome, provider finish reason, outcome explanation and error classification. `skipped` marks a study exclusion. An unsent `unsupported` match references the earlier rejection in this campaign. Legacy rows may have been withheld by earlier rules. |
| `rejected_control` | Text | Schema 12. The control identified by the runner for the selected rejected attempt, even if no matching cell came later. The runner checks the serialized request, terminal response and route. An error code alone is insufficient. |
| `held_control`, `held_by_attempt_id` | Text | Schema 12. On a matching unsent repeat, the control and the earlier rejected attempt in this run. Join on `run_id` and the rejected row's `attempt_id`. The repeat's own `attempt_id` is null and `attempt_count` is zero. |

### Reported errors (schema 7)

The seven columns immediately after `error_class` describe the selected attempt. Each entry in `attempts` also has these columns and its own retry class. Only a received error contributes values. A successful replacement can therefore have null error fields while its earlier attempt retains the original rejection.

| Column | Source |
| --- | --- |
| `provider_error_code` | `$.error.code` in a nested error, or `$.code` in a flat Mistral error or xAI gRPC status body. |
| `provider_error_type` | `$.error.type` for a nested OpenAI, Anthropic, Mistral or OpenRouter error. Gemini supplies `$.error.status`. A flat Mistral error can supply `$.type`. A response can supply `$.error_type` when its nested type is absent or null. |
| `upstream_error_code` | OpenRouter's `$.error.metadata.provider_error_code`. |
| `upstream_provider` | OpenRouter's `$.error.metadata.provider_name`. An endpoint pin or serving-route observation provides no value here. |
| `provider_error_message` | `$.error.message` in a nested error, or `$.message` in a flat Mistral or xAI body. Whitespace and casing are preserved. |
| `sdk_error_type` | `sdk_receipt.sdk_error.type` in the saved attempt observation, when the client recorded an exception. |
| `provider_error_evidence` | JSON object keyed by column name. Each entry holds `path` and the original typed `value`. Paths starting with `$` address the raw response body. A present null has an entry with a null value. An absent field has no entry. |

The six scalar columns use text in CSV, XLSX and Parquet so integer and string codes share a column. The evidence distinguishes the integer `403` from the string `"403"`. The JSONL projections and reader expose the original types. Missing values stay null, including when only an HTTP status or SDK diagnostic is available.

When a saved pre-location OpenAI admission contains no search tool, a current-schema replay preserves the `historical_unverified` location and a null profile.

`status = received_error` records delivery and `http_status` records the envelope. The retry class is terminal for an embedded error explicitly reporting `content_policy_violation` or `image_content_policy_violation` in a 2xx response. Message text alone does not establish that class. The journal retains its original scheduling and accounting decisions.

### Sources in the cell summary

| Columns in file order | Type | Meaning |
| --- | --- | --- |
| `source_count`, `cited_count`, `media_count` | Integer | Total distinct HTTP(S) URLs across all kinds, the subset cited in the answer, and the subset classified as media. Each count is zero for a recorded empty list and null when occurrence evidence is missing. |
| `source_domains` | Text | Unique source hostnames in first-source order, one per line. Both this field and the sources file's `domain` strip one leading `www.` and preserve other subdomains. |
| `source_urls` | Text | Verbatim URLs, one per line in first-occurrence order. Query strings, fragments and redirect URLs are preserved. |
| `source_kinds` | Text | One kind per line, aligned with `source_urls` and the ranks in the sources file. Media URLs are included and counted separately in `media_count`. |
| `source_titles` | Text | Same order as URLs. A blank line represents a missing title. An entirely untitled group is null. Internal title line breaks become spaces here. The sources file preserves the supplied title. |

### Sources file

For API cells, each row represents one exact URL in one selected attempt. Repeated mentions of the same URL in that attempt share a rank. The same URL in another cell has its own row. Use `kind = cited` to count article citations and `kind = media` to inspect thumbnails separately. A source can appear in a search-off answer. The search-usage fields describe whether a tool ran.

For manual observations, join the companion to `observation_revision_id` in the cell table and order by one-based `rank`. The companion repeats `run_id`, `study_id`, `query_id` and `language`. Each visible entry retains its optional `label`, literal `url` and displayed `kind`. A label-only entry has a null URL. API assignment columns, `job_id`, `attempt_id`, `title`, `domain` and provider `path` are null on GUI source rows. On API source rows the schema 8 `observation_revision_id` and `label` are null.

| Columns in file order | Meaning |
| --- | --- |
| `run_id`, `job_id`, `attempt_id` | Join keys for the campaign, cell and selected attempt in the main file. |
| `study_id`, `query_id`, `language`, `provider`, `requested_model` | Study assignment copied from the cell. |
| `search_requested`, `reasoning_requested`, `reasoning_condition`, `repetition_index` | Search and reasoning flags, effective comparison label and original one-based repetition within this campaign. |
| `rank`, `kind`, `title`, `url`, `domain`, `path` | One-based order of first appearance, best supported classification, first available title, original URL, source hostname and the provider field that supports the classification. |

The four API source kinds are `cited`, `search_result`, `media` and `unknown`. An explicit media classification takes priority for image assets. For other URLs, answer evidence takes priority over a returned result, and a recognized result takes priority over unknown evidence. Each occurrence retains its own raw kind and path in `search_occurrences`. The sources file also has headers and fixed types for campaigns with zero sources. Its Excel sheets are named `Sources 1`, `Sources 2` and so on.

The evidence for `cited` differs by provider, so cited shares cannot be compared directly across providers.

| Provider | Evidence used to classify URLs |
| --- | --- |
| OpenAI | Answer text links and message URL annotations are cited. Web-search action sources and opened URLs are search results until the answer cites them. [Web search](https://developers.openai.com/api/docs/guides/tools-web-search) |
| Anthropic | Text-block citations and answer links are cited. Web-search result blocks supply returned sources. [Web search](https://platform.claude.com/docs/en/agents-and-tools/tool-use/web-search-tool) |
| Gemini | A grounding support points to a chunk in the same candidate. That link, answer URLs and citation metadata supply citations. Grounding chunks can also be returned without citation. The link stays verbatim. A supplied web domain or a hostname-shaped web title identifies the publisher when available. Otherwise the URL hostname is used. Rendered search suggestions and reporting links remain in the raw occurrences. [GenerateContent](https://aistudio.google.com/api-reference/generate-content) |
| xAI | Assistant answer links and message citations with a text span are cited. Tool-role citations, web-tool output and the response-wide source list alone supply returned sources. A message citation of uncertain attachment remains unknown. [Citations](https://docs.x.ai/developers/tools/citations) |
| Mistral | Final message reference chunks and text links are cited. Web connector execution results supply returned sources. Structured JSON embedded in a tool result can supply article titles and identify favicons or thumbnails. [Web search](https://docs.mistral.ai/studio/agents/agent-tools/websearch) |
| OpenRouter | Responses-style answer annotations and links are cited. A URL annotation marked `uncited: true` and web action sources are returned results. [Web search](https://openrouter.ai/docs/guides/features/server-tools/web-search) |

Media fields and the Brave image proxy identify image assets. An unrecognized field with a valid HTTP(S) URL remains `unknown`. Export uses saved receipts and never visits links or resolves redirects.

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
| `admission_capability`, `capability`, `capability_reason` | Text | Original and current capability dispositions and the active mapping's explanation. An `unverified` capability can have an answer or an error. Use `status` and `attempt_id` to identify the outcome. |
| `generation`, `generation_policy` | JSON | Frozen controls and their effective values, origins and defaults. |
| `request_timeout_seconds`, `transport_timeout_seconds`, `worker_timeout_seconds`, `timeout_basis` | Integers, then JSON | Requested deadline, duration passed to the SDK, worker cutoff with grace period and sizing basis. Older receipts can omit the transport deadline. |
| `endpoint`, `api_version`, `requested_region`, `served_region` | Text | Configured API endpoint, version and region followed by the observed region. |
| `requested_route`, `returned_upstream`, `reported_provider`, `endpoint_model`, `served_tag`, `route_evidence` | Text | Preferred endpoint tag, raw upstream and provider reports, endpoint model, serving tag and evidence quality. A failed hop can identify a reported provider. Schema 5 assigns `served_tag` only from evidence tied to the result. |
| `allow_fallbacks`, `zdr_required`, `zdr_reported` | Flag | Routing policy, required zero-data retention and explicit receipt evidence. |
| `search_sent`, `search_scope`, `search_mechanism`, `search_version`, `search_off_condition_evidence` | Flag, text, text, text, flag | Evidence the tool definition was sent, its scope, mechanism, version and any evidence on an off condition. |
| `openrouter_search_settings` | JSON | Engine, mode, max_results, max_uses and max_tool_calls in the saved gateway request. An omitted field reads `provider default`. A null means that the saved request contains no gateway search tool. Check `search_sent` separately for delivery. |
| `reported_search_engines` | String list | Engine labels from the gateway execution pipeline, or the returned search tool when pipeline evidence is absent. Each execution keeps its order. Missing evidence is null in schemas 5 and 6. Historical schema 4 can contain an empty list. |
| `search_signal_count`, `search_occurrence_count`, `search_occurrences` | Integers, list | Lengths of normalized signals and occurrences, then ordered occurrences with their original kind, path, URL, title and derived `source_kind`. Repeated and non-source occurrences are retained. Raw records, attachment spans and signals are accessible by job and attempt. |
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

### Recorded web queries

Schema 13 appends `search_queries` after `held_by_attempt_id`. Parquet stores a nullable list of structs with three text fields. Schema 14 adds a fourth field, `url`. CSV and XLSX store the list as JSON with the usual null and [Excel overflow](#excel-workbooks) conventions.

| Field | Meaning |
| --- | --- |
| `provider` | API provider that returned the receipt. For gateway requests this is `openrouter`. |
| `query` | Web search text as recorded, including whitespace, punctuation and repeated text from separate calls. |
| `path` | Field relative to `raw_response`. In xAI and Mistral paths, `arguments -> $.query` means to decode the argument string as JSON and read its `query` field. |
| `url` | Schema 14. The HTTP or HTTPS `href` of a Gemini search chip whose decoded text matches the query exactly in the same candidate. Repeated matches consume chips in order. A missing match or a provider without chips gives null. Vectorprobe never constructs a search URL. |

The cell and current `results.jsonl` use only the selected attempt. Current `attempts.jsonl` keeps each attempt's own evidence. If a retry has no recorded query, the cell stays null even if an earlier attempt contains text. Manual rows, unobserved searches and receipts without readable query fields also yield null. Replayed copies of a single action ID contribute once. A failed action can still have recorded text.

The order follows the receipt. Use `billed_search_units` for accounting and `reported_search_engines` for engine evidence. Neither is guaranteed to correspond one-to-one with the recorded queries. The sources companion keeps its existing columns and joins.

### Raw search data

Schema 14 appends `search_raw` after `search_queries`. It is JSON text in Parquet, CSV and XLSX. Each key is a path relative to `raw_response`, such as `$.output[0]`, and its value is the corresponding search fragment. The cell uses the selected attempt. Current JSONL projections store the object directly, per attempt in `attempts.jsonl` and for the selected attempt in `results.jsonl`. Manual rows and receipts without search fragments have null. A tool setting or a zero counter alone does not establish that a search ran.

| Provider | Recorded fragments |
| --- | --- |
| Anthropic | Web search tool calls, tool results, web citations and `usage.server_tool_use`. |
| OpenAI | Web search calls, URL citations, returned search tool settings and search usage. |
| Gemini | Each candidate's `groundingMetadata`, including `searchEntryPoint.renderedContent` as a string. Unmatched chips remain in that string. Support offsets and chunk indices remain, while `groundingSupports[].segment.text` is omitted because it repeats the answer. |
| xAI | Web search settings and calls, server-side search usage and citations. Tool content is included only when its single call ID uniquely matches an assistant web search call in the same response. |
| Mistral | Search executions, tool references and the web search connector count. |
| OpenRouter | Search actions and results, URL annotations, search tool and engine entries and the web search count. |

The `search_raw` field excludes answer and reasoning blocks. Search fragments have no size cap. For oversized workbook cells the [Excel overflow file](#excel-workbooks) holds the complete value.

### Response steps

Schema 15 appends two lists to each cell. `steps` follows the provider's output array. `unordered_steps` holds evidence whose position in that sequence is unknown. Keep the groups separate. Array order can include parallel calls and does not establish execution times. A search setting, a usage counter or a URL in prose cannot create a step.

Both lists are null for manual rows and receipts without step evidence. When a receipt has evidence, an empty list means that group is empty. Parquet stores typed lists of records. CSV and XLSX store JSON arrays with the usual [overflow handling](#excel-workbooks). Current `attempts.jsonl` projections carry each attempt's own lists. The cell and `results.jsonl` use only the selected attempt. The nested `attempts` column retains its earlier layout.

From the study directory, run `vectorprobe export CAMPAIGN_DIRECTORY exports/cells.parquet --latest-schema` to derive both lists from saved responses without sending a request or changing the campaign. The [reader interface](../app/README.md#export-interface) supplies null for these fields in older exports.

| Step field | Meaning |
| --- | --- |
| `index`, `order` | Zero-based index within its group. Only `ordered` gives a position in the response sequence. For `unknown` the index identifies an item in the separate list. |
| `kind` | `reasoning`, `search`, `open_page`, `find_in_page`, `search_results`, `tool_call`, `tool_result`, `text`, `citation` or `refusal`. A reasoning step with no readable text can represent an opaque item. |
| `path` | Location in this attempt's `raw_response`. Use the complete path as the step key across both groups. An arrow (` -> `) means to decode the preceding JSON string. |
| `provider_type` | The recorded block's `type` where available. Scalar fields and untyped parts can have null here. |
| `summary` | Nullable provider text such as a query, URL, find pattern, source title, tool name or reported error code. Text and reasoning steps leave this null. |
| `result_count` | Number of listed result or source entries on this step, including repeats. A list can be empty. Null means there is no count available. This value does not measure total hits or billed searches. |
| `opaque` | True for reasoning with explicit encrypted or redacted content and no readable text. False for other reasoning, including an empty item without encryption evidence. Null for other kinds. |
| `text`, `text_length` | The readable segment and its Unicode code point count. Both are null when the step has no text. A text step carries its segment once. Use `answer` for analysis of the complete answer. |
| `queries`, `url` | Recorded query strings for a search action and the provider URL for a page, reference or matching search chip, when available. |
| `links` | List of references described below. An empty list means there is no explicit link. |
| `entry_path`, `created_at`, `completed_at` | Enclosing message or entry when relevant and any recorded entry timestamps as supplied. Mistral can supply both timestamps. All parts of the same entry share them. |

Each link has a `kind` and an evidence `path`. A `result_of` link identifies a call by its unique provider ID. A `citation` identifies a cited source. A `source` records a returned URL without asserting that the answer cites it. An `uncited` link preserves an explicit uncited annotation and omits the page excerpt. An optional `target_path` points to a step in the same receipt, including a grounding chunk in the unknown-order group. A missing or ambiguous ID leaves the result unlinked. Join a link's `url` to the exact URL in the selected attempt's [sources file](#sources-file) when available. A URL alone cannot identify which search supplied it. A link's `title` can be null.

Use `text[start_index:end_index]` on the linked text step. Both indices count Unicode code points from zero and the end is exclusive. OpenAI character ranges must fit the part. Gemini support ranges use UTF-8 bytes, with a missing start defaulting to zero. Both ends must fall on character boundaries and the slice must match the segment text when supplied. The two indices stay null for invalid ranges, ambiguous text parts or uncertain units. The original provider values remain available in the receipt.

**Provider coverage**

| Provider | Evidence and limits |
| --- | --- |
| OpenAI | `output[]` preserves reasoning items, search actions with their returned sources, page opens, finds, calls and outputs. Message parts retain text or refusals. URL annotations belong to their text part. Readable paragraphs within one reasoning item are joined by a newline. |
| Anthropic | `content[]` preserves thinking blocks, calls, results, errors and text segments with citations. A result's `tool_use_id` can point to a call even when several calls precede their results. Signatures and encrypted indices are omitted. |
| Mistral | `outputs[]` records tool executions with returned sources and assistant messages containing text, thinking and references. A reference keeps its own position. Its neighboring text has no implied citation range. |
| Gemini | The first candidate's parts supply thought summaries and text. Search queries and grounding chunks have unknown order. A support links its chunk indices to the stated text part or the sole answer part. Ambiguous supports stay separate. No step copies the support's passage or the search widget HTML. |
| xAI | `outputs[]` preserves assistant calls and tool messages. A repeated call on a tool message supplies its reference. Each assistant message contributes at most one reasoning step. Readable `reasoning_content` takes precedence. Otherwise `encrypted_content` supplies an opaque step with no payload. Tool messages never supply reasoning. Receipt-wide citations have unknown order, as does reasoning that shares a message with calls or answer text. |
| OpenRouter | Responses-style `output[]` records reasoning, search actions, returned sources and text. An annotation marked `uncited: true` retains its own link kind. For a chat receipt, the first choice's message supplies the text and any separate reasoning has unknown order. |

Vectorprobe records completed receipts without streaming events or per-step clocks. A provider can include its own entry timestamps, as Mistral does. Missing timestamps stay null. The campaign's request latency gives no duration for a step or a part within an entry.

## Reading reasoning evidence

When Anthropic receives `thinking.type = between_tools`, its short updates
between tool calls arrive in `thinking` blocks. The export labels readable
updates `between_tools` in `reasoning_kind` and `reasoning_blocks`. They stay
in `reasoning_text` on the off arm, separate from the answer. The reader
labels them **Updates between tool calls**. For older exports, check
`reasoning_controls_sent` because these blocks could be labeled `summary`.

On Sonnet 5.5 off rows with `reasoning_kind = between_tools`, the export
flag `reasoning_off_condition_evidence = true` records these updates
without implying that reasoning was enabled.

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
