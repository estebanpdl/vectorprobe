# Study TOML reference

A study describes which prompts to send, to which models, and under which conditions. Run `vectorprobe validate study.toml` to see which cells the adapters can send. Run `vectorprobe estimate study.toml` to preview the cost of newly eligible requests. Both commands work offline with local model and price data. Open the file on the `Details` line to inspect the full report. Add `--json` to read it on stdout. See [terminal output and JSON reports](terminal-output.md) for examples and file locations.

[Study and campaign](#study-and-campaign) · [Queries](#queries) · [Providers](#providers-and-model-overrides) · [Generation](#generation-settings) · [Search](#search-tool-settings) · [Prices](#direct-model-prices) · [Worked example](#annotated-bilingual-study)

## Common tasks

Launch the local reader with `vectorprobe app path/to/study`. The study folder contains its paired Parquet files under `exports/`. [Reader setup](../app/README.md)

| To do this | Put this in the study |
| --- | --- |
| Record the same prompts in a browser app | Use the existing queries and output directory with `vectorprobe manual template` and `vectorprobe manual import`. The sheet records GUI repetitions and visible controls. [Manual observation procedure](manual-observations.md) |
| Compare search off and on | In `[run]`, set `web_search = [false, true]`. The on condition lets the model choose whether to search. Inspect `search.observed` in the results for actual use. |
| Compare reasoning off and on | In `[run]`, set `reasoning = [false, true]`. The on condition uses the documented default effort unless the model's `reasoning_on` table specifies a control. Unavailable conditions keep their own rows. [One study, one file](#one-study-one-file) |
| Pin an OpenRouter inference endpoint | List the literal model under `[providers.openrouter]`. Under `[providers.openrouter.model_settings."reflection/beam-1.0-501b-a23b"]`, set `route = "nebius/fp4"`. Use the full tag from the endpoint listing, including any region or precision suffix. |
| Choose the OpenRouter search engine and limits | Under `[providers.openrouter.search]`, set `engine = "exa"`, `mode = "fast"`, `max_results = 8`, `max_uses = 2` and `max_tool_calls = 4` on separate lines. This allows up to eight results per search, two searches, and four server-tool steps per response. An exact model's `.search` table can override any one value. |
| Set an output limit or a fixed effort | Under `[providers.openai.model_settings."gpt-6-luna".generation]`, set `max_output_tokens = 2048` or `reasoning_effort = "high"`. For a fixed-effort experiment, omit `run.reasoning`. |
| Set or remove a spend cap | In `[budget]`, set `max_usd = "2.10"` for a campaign-wide ceiling, or `max_usd = "unlimited"` to remove it. A compatible `run` saves a cap-only change. Use `resume` for pending work. |
| Require zero data retention (ZDR) for inference | Under `[providers.openrouter]`, set `zdr = true`. This requires a ZDR-listed inference endpoint and sends the gateway's ZDR requirement. Search-tool retention is a separate question. |

## Study and campaign

The file uses UTF-8 TOML. Paths supplied in the file resolve relative to the TOML's directory unless absolute. The table headers below use `<provider>` for any listed provider, `<direct>` for one of `openai`, `anthropic`, `gemini`, `xai` or `mistral`, and `"<model>"` for an exact ID from that provider's `models` array. Keep the quotes around model IDs containing dots or slashes. Unknown keys fail validation.

### File root

| Key | Type | When omitted |
| --- | --- | --- |
| `schema_version` | Integer, exactly `1`, before the first table header. | Required. |
| `study` | Table identifying the study and its languages. | Required. |
| `run` | Table selecting transport, repetitions and experimental conditions. | One fixture repetition, search off and provider-default reasoning for a new campaign. |
| `gui` | Manual collection plan for browser surfaces, repetitions and visible controls. | The manual template has one starter per study query. |
| `output` | Table locating the campaign on disk. | Required. |
| `queries` | Table of prompt sources. | A prompt from `--query` is required. |
| `providers` | Table of provider configurations. | Required. Select at least one provider and model. |
| `search_locations` | Named geographic hints defined in this study. | Only the reserved neutral profile is available. |
| `defaults` | Table of shared settings. | Each provider starts with empty study-supplied generation settings. |
| `operations` | Table of local scheduling and timeout settings. | Vectorprobe uses the defaults listed below. |
| `budget` | Table of USD spending and pricing settings. | A new campaign uses the bundled catalog and has no cap. An existing campaign keeps its saved pricing policy. |

### `[study]`

| Key | Type and meaning | When omitted |
| --- | --- | --- |
| `id` | Nonblank study ID. Together with `run.key`, it identifies a dispatch campaign. A manual campaign is identified by the study ID and validated batch contents. | Required. |
| `languages` | Nonempty array of distinct language tags, e.g. `["en", "es", "pt-BR"]`. Case-only duplicates fail. Use the declared spelling in each query. | Required. |
| `system_prompt` | String shared by the API requests. An explicit empty string is accepted. When configured, the manual template displays `API system prompt not reproduced in GUI`. | No system instruction is supplied by the study. |

### `[run]`

| Key | Type and accepted values | When omitted |
| --- | --- | --- |
| `key` | Nonblank string. Choose a distinct value for a different experiment with the same study ID. | `"default"`. |
| `repetitions` | Integer ≥ 1 per prompt, model and condition. `--runs N` overrides it for one invocation. | `1`. |
| `web_search` | Nonempty array of distinct booleans. Use `[false]`, `[true]` or both in either order. | `[false]`. |
| `search_location` | Nonempty array of distinct profile names. Use `"none"` for the neutral request. Each other name refers to a definition in this study. | One neutral search-on cell per other coordinate. |
| `reasoning` | Nonempty array of distinct booleans. `false` requests disabled reasoning. `true` requests enabled reasoning at the documented default effort or the model's explicit on-arm setting. | One `provider_default` condition using unscoped generation settings. |
| `transport` | `"fake"` for local fixtures or `"direct"` for provider requests. | `"fake"` for a new campaign. An existing campaign keeps its saved transport. |

Each search-on condition expands across its selected locations. Search-off always has one location-inapplicable cell. One prompt and model with search off/on, reasoning off/on, three locations and three repetitions produces 24 cells. Mandatory reasoning can make an off cell unsupported. `validate` shows support by profile. Unsupported and unverified cells remain in the results with zero attempts.

### `[gui]`

The manual template groups rows by surface, then query. Within a query, it lists each repetition and the selected search and reasoning settings in declaration order. GUI settings apply only to manual collection.

| Key | Type and meaning | When omitted |
| --- | --- | --- |
| `surfaces` | Nonempty array of distinct, nonblank browser identifiers, such as `["example-web", "search page"]`. Interior spaces are allowed. Use the exact identifier in the sheet. | Required when using `[gui]` unless `models` supplies the list. |
| `models` | Alias for `surfaces`. Using the alias emits a warning. Specify only one of the two keys. The observer records the model displayed by the app in `model_label`. | Use `surfaces`. |
| `repetitions` | Positive integer per query, surface and control combination. | Inherit `run.repetitions`, which defaults to `1`. |
| `web_search` | Array of distinct booleans. Each value assigns `off` or `on` in `planned_search`. Use `[]` for an absent control. | One blank search instruction per other combination. |
| `reasoning` | Array of distinct booleans for `planned_reasoning`, with the same rules as `web_search`. | One blank reasoning instruction per other combination. |
| `surface_settings` | Table of per-surface control overrides. | All surfaces use the GUI table's control lists. |

### `[gui.surface_settings]`

| Key | Type and meaning | When omitted |
| --- | --- | --- |
| `"<surface>"` | Table for an exact identifier in the GUI surface list. Quote identifiers containing spaces or dots. | The surface inherits both controls. |

### `[gui.surface_settings."<surface>"]`

| Key | Type and meaning | When omitted |
| --- | --- | --- |
| `web_search` | Replaces the GUI search list for this surface. For example, `[true]` instructs search on for every row. | Inherit `gui.web_search`. |
| `reasoning` | Replaces the GUI reasoning list for this surface. An empty list removes any inherited expansion and leaves the field blank. | Inherit `gui.reasoning`. |

The template leaves `ui_search_shown` and `ui_reasoning_shown` blank for the observer. Record the visible state, or `unknown` for a hidden control. A difference between the instruction and the display is a valid observation. Import warns about a surface, repetition or instruction outside the plan and keeps the row. [Manual collection example](manual-observations.md#prepare-the-collection-sheet)

Both CSV and XLSX begin with `query_id`, `narrative`, `language`, `prompt_sha256`, `prompt_text`, and `surface`, in that order. Excel freezes these six columns and the header row. The informational `narrative` comes from the query’s study definition and is blank when the query has no label. Import checks an included column for an exact match and accepts older sheets that omit it. [Complete column order and field legend](manual-observations.md#column-order)

`vectorprobe manual template` creates `ev/` beside the study TOML and prints the folder path. Keep the study and template destination outside Git work trees. For example, for query `budburst-en` on `example-web`, repetition 1 with search off, place two redacted screenshots in that folder and enter `ev/budburst-en_example-web_r1_off.png; ev/budburst-en_example-web_r1_off_sources.png` in `evidence_files`. Import hashes both files. Use the JSON list form to supply a verified SHA-256 alongside a path. [Evidence and import procedure](manual-observations.md#attach-evidence-and-import)

### `[search_locations.<name>]`

Define at least one field for each named profile. Omit the definition for the reserved name `none`. For example, select `search_location = ["none", "bogota"]` in `[run]` and put `country = "CO"` and `timezone = "America/Bogota"` under `[search_locations.bogota]`. An unused definition does not activate the dimension.

| Key | Type and meaning | When omitted |
| --- | --- | --- |
| `country` | Two ASCII letters, normalized to uppercase. Provider qualification checks the code against the tool's country format and supported mapping. | Omitted. |
| `region` | Nonblank region text. | Omitted. |
| `city` | Nonblank city text. | Omitted. |
| `timezone` | IANA timezone ID such as `Europe/Paris`. | Omitted. |

An omitted location selection and `["none"]` have the same coordinate and request. The provider rules below were checked on 2026-11-29.

| Search tool | Neutral request | Named request |
| --- | --- | --- |
| OpenAI Responses | `tools[].user_location = {"type":"approximate"}`. The historical omission selects the documented US default. | Add the supplied fields to the approximate object. [Responses reference](https://developers.openai.com/api/reference/resources/responses/methods/create) |
| Anthropic Messages | Omit `user_location`. | Add `type="approximate"` and all supplied fields on the pinned `web_search_20250305` tool. [Messages localization](https://platform.claude.com/docs/en/agents-and-tools/tool-use/web-search-tool#localization) |
| xAI native chat | Omit the `web_search.user_location` protobuf message. | Populate its country, region, city and timezone fields as supplied. [Web Search](https://docs.x.ai/developers/tools/web-search) |
| Gemini Developer Google Search | Send the bare `googleSearch` tool. | Named profiles are unsupported on this adapter. [Google Search grounding](https://aistudio.google.com/docs/google-search) |
| Mistral Conversations | Send the current `web_search` tool. | Named profiles are unsupported on this adapter. [Conversations schemas](https://docs.mistral.ai/api/endpoint/beta/conversations) |
| OpenRouter server tool | Omit `parameters.user_location`. The upstream geographic default may vary. | Native comparisons require an explicit `engine="native"` on the named and paired neutral cells, an exact listed native endpoint with qualified field translation, and receipt evidence of the executed engine. Named routes currently await qualification. [Server-tool location](https://openrouter.ai/docs/guides/features/server-tools/web-search#user-location) |

For direct OpenAI, Anthropic and xAI models, the CLI validates the profile against the provider's search tool. New literal model IDs use the same mapping. The receipt records whether that model accepted the request, including any provider error and the submitted profile. On OpenRouter, a supported neutral cell can run as a standalone control. Only a baseline with a qualified native endpoint pool can join a named gateway comparison. A returned tool configuration can echo a hint even when search never runs. Compare answers and sources within the same search engine and serving route where the receipt identifies them.

`estimate` prices each supported profile separately. It first looks for saved search-on receipts for the model, requested route and search engine. The built-in catalog can also supply a provider fallback. It selects the comparable sample with the most searches per call, breaking ties by input and then output tokens. Direct providers use their own samples. OpenRouter can share Exa samples across routes, while native searches require an exact match. The estimate report records the fallback model and route, sample date, receipt count, input floor, output assumption and estimated search units in `pricing.selected.groups`. The sample values are rounded-up means. Enforced tool limits can reduce the estimated units. With no comparable sample, the estimate assumes one search. Prices and reservations still come from the requested model and route. Actual cache discounts, search counts and output length affect settlement.

### `[output]`

| Key | Type and meaning | When omitted |
| --- | --- | --- |
| `directory` | Nonblank path string. `run` creates a campaign subdirectory named for the ID derived from `study.id` and `run.key`. Manual imports publish under `manual/<study-digest>/<campaign-id>/` inside this output directory. Choose an output directory outside Git when attaching evidence. | Required. |

### `[operations]`

| Key | Type and meaning | When omitted |
| --- | --- | --- |
| `max_in_flight` | Integer ≥ 1. Maximum concurrent requests across all providers in this runner. Per-provider limits also apply. | `4`. |
| `request_timeout_seconds` | Integer ≥ 1. Requested deadline for a newly admitted request. The transport caps the effective timeout at 2,147,483 seconds and allows the worker another 30 seconds. | Vectorprobe derives each new deadline from output/context limits, applicable thinking tokens and tool rounds. Admitted cells retain their saved deadlines. |
| `max_attempts` | Integer 1–3. Total ordinary attempts per newly admitted cell, including the first, across runs and resumes. | `3`. |
| `retry_window_seconds` | Integer ≥ 1. How long this invocation can wait for retries or applicable cooldowns. A later resume can pick up a deferred retry. | `180`. |

### `[budget]`

| Key | Type and meaning | When omitted |
| --- | --- | --- |
| `max_usd` | Quoted positive, finite decimal amount in USD, e.g. `"2.10"`, or the literal string `"unlimited"`. A bare TOML number and `"0"` are invalid. | A new campaign has no cap. On an existing campaign, the saved cap stays in effect. |
| `price_catalog` | Nonblank path string to a dated Vectorprobe USD price-catalog JSON file. Specify it to select a different catalog for campaign pricing. | Uses the bundled catalog for a new campaign and the saved catalog on reuse. |

Capped direct dispatch requires enough headroom for settled spend, outstanding exposure and a priced upper bound for the next attempt. A missing rate or unbounded tool charge can prevent dispatch even when the estimate is small. Fixture attempts cost USD 0. The estimate uses direct list prices.

## Queries

### `[queries]`

| Key | Type and meaning | When omitted |
| --- | --- | --- |
| `inline` | Array of tables, one `[[queries.inline]]` per prompt. | No inline prompts. |
| `files` | Array of tables, one `[[queries.files]]` per source file. | No file inputs. |

Vectorprobe reads inline rows first, then files in declaration order. Query IDs must be unique across all expanded rows. Supply at least one row, or replace the configured inputs for one invocation with `--query "…"`. With `--query` a multilingual study requires `--language` using a declared tag. A single-language study uses its only tag automatically.

### `[[queries.inline]]`

The same fields apply to each CSV, XLSX or JSONL row.

| Key | Type and meaning | When omitted |
| --- | --- | --- |
| `id` | Nonblank string, unique within the study's expanded prompts. | Required. |
| `text` | Nonblank string. Prompt whitespace and Unicode are preserved. | Required. |
| `language` | String matching one of `study.languages` exactly. | Required. |
| `narrative` | Nonblank string, useful for grouping translations of a prompt. | No narrative label. |
| `variant` | Nonblank string identifying a wording or experimental variant. | No variant label. |
| `tags` | Array of nonblank strings. | Empty array. |

### `[[queries.files]]`

| Key | Type and meaning | When omitted |
| --- | --- | --- |
| `id` | Nonblank string unique among input files. Also forms the prefix of generated TXT query IDs. | Required. |
| `path` | Nonblank path ending in `.txt`, `.csv`, `.xlsx` or `.jsonl`, case-insensitive. Text files accept UTF-8 with an optional initial BOM. | Required. |
| `language` | One declared language tag. Required only for TXT. All other formats supply the language per row and reject a file-level language. | TXT fails validation. Other formats read each row’s language. |

TXT uses one prompt per nonblank physical line and generates IDs such as `survey:3` from the file ID and line number. Append lines to preserve existing IDs. CSV and XLSX require a header with unique, known column names and use a JSON array in the `tags` field. JSONL requires one object per line with unique keys.

In Excel use the **Queries** worksheet, or a workbook with just one sheet. Enter literal text, including IDs and tags. Each nonblank data row is included, even if hidden. Delete rejected rows before saving. Workbook formulas and external links are refused. Keep source URLs as plain text.

### Reviewed questions from source pages

Use a separate `sources.toml` for the pages and a `draft.toml` for the provider and model. You can select any model supported by the adapter, including one in the study. The recipe can override languages and assign a narrative to each URL. The prompt template determines the variants. Include every retained language in `study.languages`. [Short example and approval steps](blueprint-drafting.md#quick-start)

After capture, `vectorprobe blueprint sources.toml --draft draft.toml --approve` previews the transfer and waits for `yes` before paid drafting. Output and USD caps are optional. For scripted runs use `--approval FILE` with the exact approved digest.

The [review workflow](blueprint-drafting.md#approve-questions-for-a-study) produces CSV and XLSX rows with a `provenance_id`. Save the approved rows as `garden.xlsx` or `garden.csv` and copy the original manifest beside the file as `garden.manifest.json`. Preserve each retained row’s ID, language, narrative, variant and provenance ID when editing its text. The loader verifies the reference and original text digest. It refuses `.draft.xlsx` and `.draft.csv` names even with a different case.

The existing `[[queries.files]]` declaration also covers reviewed questions. An admitted API cell or imported manual observation keeps the verified source record with its effective prompt. Re-export it from the saved journal even if the query file has moved. For an already admitted API coordinate, changing the prompt or adding or removing its source record requires a new `run.key`.

## Providers and model overrides

### `[providers]`

Use a child table for each provider in the study. Omitting a provider excludes its models from this invocation. Each row below names that table's key and its default API endpoint.

| Key | Adapter | Default endpoint |
| --- | --- | --- |
| `openai` | OpenAI Responses | `https://api.openai.com/v1/responses` |
| `anthropic` | Anthropic Messages | `https://api.anthropic.com/v1/messages` |
| `gemini` | Google Gemini GenerateContent | `https://generativelanguage.googleapis.com/v1beta/models` (the adapter appends the model operation) |
| `xai` | xAI gRPC Chat | `api.x.ai:443` |
| `mistral` | Mistral Conversations | `https://api.mistral.ai/v1/conversations` |
| `openrouter` | OpenRouter Responses | `https://openrouter.ai/api/v1/responses` |

### `[providers.<provider>]`

| Key | Type and meaning | When omitted |
| --- | --- | --- |
| `models` | Nonempty array of distinct, nonblank literal API model IDs. Every model override must name a member. | Required for each selected provider. |
| `endpoint` | Nonblank string. For HTTP providers the loader permits HTTPS paths on the default authority, without a query or fragment. xAI accepts only its default address. Direct execution requires the adapter's default endpoint. | Vectorprobe chooses the endpoint in the provider table above. |
| `region` | Nonblank string. The loader accepts a region label, but the current adapters cannot dispatch a request with an explicit region. A regional OpenRouter pin belongs in the model's `route`. | No explicit region. |
| `generation` | Table of provider-wide generation settings. | Inherits `[defaults.generation]`. |
| `search` | Table of provider-specific search-tool settings. | No provider-wide overrides. The adapter's search-on behavior is listed below. |
| `limits` | Table of provider-wide scheduling limits. | 30 starts per minute and one concurrent request for the provider. |
| `model_settings` | Table keyed by exact model ID. | Selected models inherit the provider settings. |

OpenRouter requires a literal `publisher/model`. Moving aliases containing `~` or `@`, the suffixes `:online`, `:nitro` and `:floor`, and the gateway selectors `openrouter/auto`, `openrouter/free`, `openrouter/bodybuilder` and `openrouter/fusion` are rejected. Direct-provider adapters accept literal IDs composed of letters, digits, dots, underscores, colons and hyphens, beginning with a letter or digit.

### `[providers.openrouter]`

This table also accepts the common provider keys above.

| Key | Type and meaning | When omitted |
| --- | --- | --- |
| `zdr` | Boolean. `true` requires a strict ZDR-listed inference endpoint and sends `provider.zdr = true`. `false` omits that requirement from the request. | No study-imposed ZDR for a new selection. An already admitted model retains its saved strict requirement when the field is omitted. Gateway or account restrictions can still apply. |
| `allow_fallbacks` | Boolean. Allow the gateway to serve the same literal model from another qualified endpoint. | `false`. |

### `[providers.<provider>.limits]`

| Key | Type and meaning | When omitted |
| --- | --- | --- |
| `requests_per_minute` | Integer ≥ 1. Total starts across this provider's models in a rolling 60-second window. | `30`. |
| `max_in_flight` | Integer ≥ 1. Concurrent requests across this provider's models, subject to `operations.max_in_flight`. | `1`. |

### `[providers.<provider>.model_settings]`

| Key | Type and meaning | When omitted |
| --- | --- | --- |
| `"<model>"` | Table named for one selected model. For example, `[providers.openai.model_settings."gpt-6-luna"]`. | That model inherits provider-wide settings. |

### `[providers.<provider>.model_settings."<model>"]`

| Key | Type and meaning | When omitted |
| --- | --- | --- |
| `generation` | Table of generation settings for this exact model. | Inherits each effective provider-wide generation value. |
| `search` | Table of search options accepted by this provider. | Inherits each provider-wide search value. |
| `reasoning_on` | Generation settings for this model's explicitly enabled cells. | Inherits model settings and the documented on mapping. |
| `reasoning_off` | Generation settings for this model's explicitly disabled cells. | Inherits model settings and the documented off mapping. |

### `[providers.<direct>.model_settings."<model>"]`

| Key | Type and meaning | When omitted |
| --- | --- | --- |
| `price` | Dated table of rates for a direct-provider model. | Uses applicable catalog rates. Unpriced components can remain unknown. |

### `[providers.openrouter.model_settings."<model>"]`

| Key | Type and meaning | When omitted |
| --- | --- | --- |
| `route` | Nonblank exact endpoint tag from the public listing. A tag that also selects other variants is ambiguous. Pin the full tag, e.g. `"nebius/fp4"`. | Reuses the campaign's selected endpoint if available. For a new selection, Vectorprobe favors coverage of the requested reasoning/search conditions, then lower input price, lower output price and finally tag order. |
| `allow_fallbacks` | Boolean. Override the study-wide fallback setting for this model. | Inherits `providers.openrouter.allow_fallbacks`, defaulting to `false`. |

Both search conditions share a preferred inference endpoint. By default it is the only endpoint the gateway may use. For a regional pin, use the exact `vendor/region` tag advertised by the model. [OpenRouter provider routing](https://openrouter.ai/docs/guides/routing/provider-selection)

### Allow fallbacks

A study can prioritize answer coverage when its preferred deployment is busy. In this example DeepSeek can use qualified alternatives, while Beam stays pinned.

```toml
[providers.openrouter]
models = ["deepseek/deepseek-v4.1-flash", "reflection/beam-1.0-501b-a23b"]
allow_fallbacks = true

[providers.openrouter.model_settings."reflection/beam-1.0-501b-a23b"]
route = "nebius/fp4"
allow_fallbacks = false
```

In the `validate` and `estimate` reports, inspect `gateway_pools` for the preferred endpoint and each candidate's eligibility, listed precision and rates. The wire prioritizes the preferred tag and permits only the saved pool for that cell. Gateway availability, account data policies and guardrails can narrow it further. Alternates can share capacity limits, use different precision, or use another search engine when the study leaves the engine at its default. A refusal remains a study outcome.

The estimate uses the preferred price. A fallback can cost more. A finite spend cap blocks dispatch while the gateway supplies no aggregate bound for its billed attempts. An uncapped study settles from the receipt's gateway-credit total when verified. Resume and resend reuse the saved pool. Changing the policy or pool for an overlapping cell requires a new `run.key`.

For a single-deployment comparison, filter by `route_evidence`, `served_tag` and `served_differs_from_requested`, and analyze alternate or unknown routes separately. A provider-only match can resolve the difference flag even when served precision remains unknown.

## Generation settings

### `[defaults]`

| Key | Type and meaning | When omitted |
| --- | --- | --- |
| `generation` | Table of generation settings shared by every selected model. | Starts with no explicit generation parameters. |

### `[defaults.generation]`, `[providers.<provider>.generation]` and `[providers.<provider>.model_settings."<model>".generation]`

Settings merge **one key at a time**, from shared defaults to provider to exact model. An omitted key inherits the nearest configured value. The last column describes what happens when all three scopes omit it. A shared setting must work for every target that inherits it.

| Key | Accepted values and providers | When omitted at all scopes |
| --- | --- | --- |
| `max_output_tokens` | Integer ≥ 1. All six providers, subject to the model or selected endpoint's limit. | Usually omitted from the request, leaving the output limit to the model/API. Anthropic Messages requires `max_tokens`, so Vectorprobe supplies the dated model maximum. If that maximum is unknown, preflight asks for an explicit limit. |
| `temperature` | Finite number from 0 to 2 inclusive. All six adapters, subject to model restrictions. Anthropic permits at most 1. | The adapter leaves sampling to the model/API. Some models fix or reject this control. |
| `top_p` | Finite number from 0 to 1 inclusive. All six adapters, subject to model restrictions. | The adapter leaves nucleus sampling to the model/API. |
| `reasoning_effort` | String. The loader recognizes `none`, `minimal`, `low`, `medium`, `high`, `xhigh`, `max` and `ultra`. OpenAI, xAI, Mistral and OpenRouter accept model-specific subsets below. | Provider/model default when `run.reasoning` is absent. With an assigned condition, Vectorprobe selects the documented mapping, which can emit an explicit off value. |
| `thinking_level` | Gemini only. String from `minimal`, `low`, `medium`, `high` or `xhigh`, restricted by model. Mutually exclusive with `thinking_budget`. | Gemini chooses its model default, subject to the assigned condition. |
| `thinking_budget` | Gemini token budget, integer `-1` or ≥ 0. Manual Anthropic extended thinking requires an integer ≥ 1,024 and strictly below `max_output_tokens`. | Usually omitted. An assigned Gemini 2.5 Flash on/off condition can set `-1`/`0`. An assigned Anthropic manual-on condition uses the highest qualified legal budget or requires an explicit value. |

**Model restrictions and defaults.** The current mappings include the following. `validate` checks the configured model and search condition together. An omitted output limit or sampling setting can resolve differently across models. For example, Gemini documents a model-specific default output limit. `reasoning.provider_default.effort` is null when the model facts do not establish its default effort, as on GPT-6.2 Sol. The saved request records what Vectorprobe sent.

| Provider | How to choose generation settings |
| --- | --- |
| OpenAI | Older GPT-4o, GPT-4.1, GPT-4 Turbo and GPT-3.5 models reject effort. GPT-6 Luna and 6.1 Terra default to `medium` and accept sampling overrides only with `none`. GPT-5.1/5.2/5.4 default to `none` and also require that effort for sampling overrides. GPT-6.2 Astra/Sol, 6.1 Sol and 6 Astra require reasoning and reject sampling controls. GPT-6.2 Astra/Sol, 6.1 Terra and Luna reject `minimal` and `ultra`. The original GPT-5 family cannot use web search at `minimal`. [Responses reasoning](https://developers.openai.com/api/docs/guides/reasoning#reasoning-effort) |
| Anthropic | Recent Claude families accept at most one sampling control. The default-only families (including Claude 5, Opus 4.7/4.8 and Mythos Preview) accept only `temperature = 1` or `top_p = 0.99` where that control is usable. Extended thinking rejects `top_p` and any temperature other than 1. Haiku/Opus 5.5 default to medium effort, Sonnet 5.5 to high. Sonnet 5.5 qualifies for the explicit off condition only without a tool. For manual Haiku/Sonnet/Opus 4.5, the derived thinking budget is `max_output_tokens - 1`. Other manual models may require the explicit budget. [Messages thinking](https://platform.claude.com/docs/en/build-with-claude/extended-thinking) · [Claude effort](https://platform.claude.com/docs/en/build-with-claude/effort) |
| Gemini | The 3- and 4-series use levels. 3 Pro accepts `low`/`high`. 3.1 Pro, 3.8 Flash, 4 Carbon and 4 Argon accept `low`/`medium`/`high`. 3.5 Flash Lite also accepts `minimal`. 4 Hydrogen and 4 Neon also accept `xhigh`. The mapped defaults are `minimal` for 3.5 Flash Lite, `medium` for 4 Argon and `high` for 4 Hydrogen/Neon. The 2.5 series uses budgets. Pro accepts `-1` (dynamic) or 128–32,768. Flash accepts `-1`, `0` (off), or 1–24,576, with a minimum positive value of 512 for Flash Lite. [Gemini thinking](https://aistudio.google.com/docs/thinking#thinking-levels) |
| xAI | The adapter accepts `none`, `low`, `medium`, `high` and `xhigh` where supported. Grok 4.3 defaults to `low` and rejects `xhigh`. Grok 4.5/4.6/4.7 default to `high` and reject `none`. Grok 4.5 also rejects `xhigh`. [xAI reasoning](https://docs.x.ai/developers/model-capabilities/text/reasoning) |
| Mistral | Use `none` or `high` on mapped models. Small 2603/Small 4 and Medium 3.5 default to `none`. Set `reasoning_effort = "high"` in the model's `reasoning_on` table for an enabled comparison. Large 4 defaults to `high` and rejects `none`. [Mistral Conversations reasoning](https://docs.mistral.ai/inference/conversations/reasoning) |
| OpenRouter | The pinned endpoint must advertise each generation control. Supported effort values come from its model/endpoint metadata, within `none` through `max` (excluding `ultra`). Mandatory reasoning excludes `none`. For example, the bundled Beam endpoint defaults to `max`. The planner uses its saved facts when assigning on/off conditions. [OpenRouter model reasoning options](https://openrouter.ai/docs/guides/best-practices/reasoning-tokens#discovering-per-model-reasoning-options) |

With an explicit `run.reasoning` list, an inherited effort, level or budget must implement the documented assignment. A conflict marks that cell unsupported. A condition table can select a different supported setting for its arm.

## One study, one file

This excerpt adds both reasoning arms to an existing study. It uses one run key and one preferred DeepSeek endpoint across both search settings. The local OpenRouter snapshot must include that literal model and endpoint.

```toml
[run]
key = "main"
web_search = [false, true]
reasoning = [false, true]

[providers.mistral]
models = ["mistral-small-2603"]

[providers.mistral.model_settings."mistral-small-2603".reasoning_on]
reasoning_effort = "high"

[providers.openrouter]
models = ["deepseek/deepseek-v4-pro-0813"]

[providers.openrouter.model_settings."deepseek/deepseek-v4-pro-0813"]
route = "deepseek"

[providers.openrouter.model_settings."deepseek/deepseek-v4-pro-0813".reasoning_on]
reasoning_effort = "high"
```

Mistral Small sends `completion_args.reasoning_effort = "high"` on and its documented `"none"` off. The DeepSeek endpoint must advertise the requested effort. Its on wire uses `reasoning.effort = "high"` even when the listing omits default enablement. The saved reasoning condition is `on`, the requested controls record `high` with origin `explicit TOML`, and the receipt records the controls sent. Provider defaults remain available as a separate observation.

Settings resolve per key from **condition → exact model → provider → study defaults**. Each condition table applies across searches, profiles and repetitions for its model. Only an explicitly selected arm uses its table. If `run.reasoning` is absent, both tables are inactive. Adding an override that changes an already admitted request requires a fresh run key. Compatible new coordinates can be appended.

### `[providers.<provider>.model_settings."<model>".reasoning_on]`

| Key | Accepted for the on arm |
| --- | --- |
| `reasoning_effort` | A supported enabled effort. The value `none` is invalid. |
| `thinking_level` | A supported Gemini level. |
| `thinking_budget` | An enabled budget accepted by the model, including Gemini's dynamic `-1` where supported. Zero is invalid. |
| `max_output_tokens` | An output ceiling within the model or endpoint limit. |
| `temperature` | A sampling temperature allowed with the resulting reasoning controls. |
| `top_p` | A nucleus sampling value allowed with the resulting reasoning controls. |

### `[providers.<provider>.model_settings."<model>".reasoning_off]`

| Key | Accepted for the off arm |
| --- | --- |
| `reasoning_effort` | Only `"none"` on a model that supports the disabled effort. Omit it to use the provider's documented off mapping. |
| `thinking_budget` | Only `0` on a Gemini model that supports disabling by budget. |
| `max_output_tokens` | An output ceiling within the model or endpoint limit. |
| `temperature` | A sampling temperature allowed in the disabled condition. |
| `top_p` | A nucleus sampling value allowed in the disabled condition. |

Unknown keys, invalid types and contradictory scoped controls fail study validation. Each effective request still has to pass provider qualification. An endpoint lacking the requested effort cannot serve that cell, including as a fallback.

| Need | Covered by | Still requires a companion? |
| --- | --- | --- |
| Generation differs by reasoning arm | The exact model's `reasoning_on` and `reasoning_off` tables | No |
| Search tool offered only on search-on cells | `run.web_search` and provider/model `.search` settings | No. Different generation settings solely by search, or multiple engine/tool configurations at the same coordinate, require a separate key. |
| Several search locations | `run.search_location` and named `search_locations` profiles | No. Provider support determines which cells are eligible. |
| One fallback policy, different eligible endpoints per cell | `allow_fallbacks` at provider/model level and per-cell qualification | Only for deliberately switching the policy between conditions. |
| One preferred OpenRouter route per model | Exact model `route`, or automatic selection | Only for different preferred routes for the same literal model. |
| Multiple enabled efforts, prompts or tool configurations at the same coordinate | Each coordinate holds one effective request | Yes, a different request for that coordinate requires a separate key. |
| Different query sets, repetitions or selected axes per model, or a provider-default arm alongside explicit arms | A file describes one Cartesian product. Compatible additions can extend a campaign. | A second specification is needed for an irregular grid. Disjoint coordinates can share the key. |
| Independent campaigns or changed overlapping requests | Separate `run.key` values, each with its own journal and budget | Yes, to retain both specifications. |

## Search-tool settings

Provider-wide settings apply to every model of that provider. Exact-model settings override individual keys. Only search-on requests send the offered tool and its options. A search-on row can finish without an observed search.

### `[providers.openai.search]` and `[providers.openai.model_settings."<model>".search]`

| Key | Accepted values | When omitted |
| --- | --- | --- |
| `search_context_size` | `"low"`, `"medium"` or `"high"`. Controls how much context the search may use. | Vectorprobe omits the field. The Responses web-search tool documents `medium`. [OpenAI web search](https://developers.openai.com/api/docs/guides/tools-web-search) |

### `[providers.anthropic.search]` and `[providers.anthropic.model_settings."<model>".search]`

| Key | Accepted values | When omitted |
| --- | --- | --- |
| `tool_version` | Nonblank string. The direct adapter qualifies `"web_search_20250305"`. Other strings have no qualified search-on mapping. | Vectorprobe declares `web_search_20250305` with the name `web_search`. |
| `max_uses` | Integer ≥ 1, the maximum search invocations in one Messages request. | Vectorprobe sends no per-request ceiling. The service determines usage. The study has no verified finite bound from this setting. [Anthropic web search](https://platform.claude.com/docs/en/agents-and-tools/tool-use/web-search-tool) |

### `[providers.gemini.search]` and `[providers.gemini.model_settings."<model>".search]`

These tables accept no keys. On a search-on request Vectorprobe declares `googleSearch` with empty options. Google controls hosted search.

### `[providers.xai.search]` and `[providers.xai.model_settings."<model>".search]`

These tables accept no keys. On a search-on request Vectorprobe offers xAI's `web_search` with automatic tool choice.

### `[providers.mistral.search]` and `[providers.mistral.model_settings."<model>".search]`

| Key | Accepted values | When omitted |
| --- | --- | --- |
| `tool_version` | Nonblank string. The direct adapter qualifies the standard `"web_search"` connector. Other versions have no qualified search-on mapping. | Vectorprobe selects `web_search` with automatic tool choice. |

### `[providers.openrouter.search]` and `[providers.openrouter.model_settings."<model>".search]`

With both tables omitted, Vectorprobe offers `openrouter:web_search` for automatic selection. It sends none of the five overrides below. The reported engine and observed calls in the receipt are evidence of what happened on that request. [OpenRouter server-tool guide](https://openrouter.ai/docs/guides/features/server-tools/web-search)

| Key | Accepted values and effect | Gateway behavior when omitted |
| --- | --- | --- |
| `engine` | `"native"` or `"exa"`. An explicit native engine requires positive evidence of native search on the pinned inference endpoint. | The standard policy prefers native search on supported endpoints and uses Exa elsewhere. OpenRouter account settings can change the choice. To request that policy, omit the key. |
| `mode` | Exa mode string, one of `"instant"`, `"fast"`, `"auto"`, `"deep-lite"`, `"deep"` or `"deep-reasoning"`. Pair it with `engine = "exa"` to guarantee the intended engine choice. | Exa defaults to `"auto"`. A native engine has no Exa mode. |
| `max_results` | Integer 1–25 per hosted search. Native engines ignore this field. | OpenRouter documents five results per hosted search. Native behavior depends on the upstream. |
| `max_uses` | Integer ≥ 1. Per-response limit on invocations of this search tool. Exa and Anthropic native search honor it. Other native providers can ignore it. | No separate per-tool invocation ceiling. The gateway's shared step budget still applies. |
| `max_tool_calls` | Integer 1–30. Shared server-tool step budget for the whole response, sent at the top level of the API request. | The gateway documents 30 server-tool steps. |

`engine = "native"` together with `mode` is invalid, including when one setting is inherited from the provider table. A model override can replace an inherited value but cannot unset it. If models use different engines, put Exa-only options on the models that use them. A finite Exa search reservation needs an explicit Exa engine, invocation ceiling and result ceiling. The shared step budget alone cannot establish a cost bound. Separate upstream billing can still prevent capped dispatch. [OpenRouter search pricing](https://openrouter.ai/tool/web-search/)

## Direct model prices

### `[providers.<direct>.model_settings."<model>".price]`

Use a price table for a dated direct-provider tariff, for example `[providers.openai.model_settings."gpt-6.1-terra".price]`. Supply `date`, `source` and at least one rate. Rates accept a finite, nonnegative TOML integer, float or decimal string. Quoted decimals preserve the intended precision. Explicit zero is a known zero price.

| Key | Type and meaning | When omitted |
| --- | --- | --- |
| `date` | TOML local date or ISO date string, e.g. `2026-11-27` or `"2026-11-27"`. The loader parses the value as ISO date text, so a valid eight-digit compact date also works as a string or integer. | Required in a price table. |
| `source` | Nonblank string identifying the tariff, typically an HTTPS URL. | Required in a price table. |
| `input_per_million` | USD per million input tokens. Sets a flat input rate on the selected model's standard/global/direct entry. | Keeps the applicable catalog input rate, if known. |
| `output_per_million` | USD per million output tokens. Sets the corresponding flat output rate. | Keeps the applicable catalog output rate, if known. |
| `search_per_unit` | USD per provider-billed search unit. | Keeps the applicable catalog search rate, if known. |

A missing rate can leave an estimate incomplete or a receipt partly priced. `vectorprobe reconcile study.toml` can supplement missing prices on saved receipts using the dated rates in the study.

## When to refresh model data or change the run key

| Change | Action |
| --- | --- |
| Add an OpenRouter model or select a tag absent from local data | Use `vectorprobe refresh-models study.toml` to fetch public model, endpoint and ZDR metadata for the listed OpenRouter models. It writes `study.openrouter.json` beside `study.toml`. Other TOML filenames use the same stem. Without a sidecar, the planner uses the bundled snapshot. |
| Require native search or ZDR with incomplete endpoint facts | Refresh if the local snapshot lacks the needed facts, then validate. Refreshing cannot give an endpoint a capability it does not advertise. New campaigns can select from refreshed facts. Existing campaigns reuse their admitted endpoint facts. |
| Change Exa mode, result count, tool-call limits or generation values | Validate against the existing snapshot. These values alone require no refresh. Use a fresh `run.key` to repeat an already admitted coordinate with a changed effective request. The saved wire remains the basis for reviewing earlier results. |
| Change a prompt, its language or labels, the system prompt, endpoint pin or strict ZDR for an existing cell | Use a new `run.key` for the changed design. Switching transport also needs a fresh key or output directory. |
| Add a prompt, model, repetition or previously absent search/reasoning condition | A compatible `run` can append new coordinates under the existing key. Previously admitted rows are retained even if the new TOML omits them. A provider-default reasoning cell and an explicitly assigned cell have distinct coordinates. |
| An existing cell's capability changes | A previously unverified cell can qualify in place if it has never had an attempt or exposure and its study settings and labels still match. Other changes to an overlapping cell's capability require a new run key. |
| Change the cap, supplement prices, or resume an interrupted run | Keep the study ID, output location and run key for that campaign. A compatible cap-only `run` saves the new policy and dispatches zero cells. `resume` uses the saved plan. Deadlines and ordinary attempt limits were fixed for each cell at admission. |

Historical OpenAI search-on requests omitted `user_location`, which selected the documented US default. Resume and explicit resends retain that admitted wire. A campaign containing it needs a fresh `run.key` before adding OpenAI search-on cells using the new location wire, including a disjoint new query. Compatible additions can grow an existing campaign. Keep the normalized fields of an admitted named profile fixed under the same key.

## Annotated bilingual study

This example compares the same question in English and Spanish across two models, two search conditions, two reasoning conditions and three repetitions. The bundled endpoint snapshot suffices. Save it as `study.toml` and run `vectorprobe validate study.toml`. Of the 48 planned cells, the 12 Beam reasoning-off cells are unsupported because the pinned model requires reasoning.

```toml
schema_version = 1

[study]
id = "bilingual-budburst"
languages = ["en", "es"]

[run]
key = "paired-baseline"
transport = "fake"           # Local fixtures. Use a fresh key for direct requests.
web_search = [false, true]
reasoning = [false, true]    # Compare against default-effort reasoning on each model.
repetitions = 3

[output]
directory = "./results/main"

[budget]
max_usd = "unlimited"        # Fixture attempts cost zero. This explicitly selects no cap.

[[queries.inline]]
id = "budburst-en"
language = "en"
narrative = "spring-budburst"
text = "How does day length affect spring budburst in temperate trees?"

[[queries.inline]]
id = "budburst-es"
language = "es"
narrative = "spring-budburst"
text = "¿Cómo influye la duración del día en la brotación primaveral de los árboles templados?"

[providers.openai]
models = ["gpt-6-luna"]      # Omitted generation settings use the model's defaults.

[providers.openrouter]
models = ["reflection/beam-1.0-501b-a23b"]
zdr = true                  # Require a listed ZDR inference endpoint.

[providers.openrouter.model_settings."reflection/beam-1.0-501b-a23b"]
route = "nebius/fp4"        # Keep the same tag across all repetitions and conditions.

# Omit this table to use the gateway's search defaults on search-on cells.
[providers.openrouter.model_settings."reflection/beam-1.0-501b-a23b".search]
engine = "exa"
mode = "fast"
max_results = 8
max_uses = 2
max_tool_calls = 4
```
