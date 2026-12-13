# Draft study questions from source pages

## Quick start

Keep both files in a private study directory outside Git. Replace the example URL with a public page and `example-drafting-model` with a model ID supported by the selected adapter. The drafting model can also participate in the study.

**`sources.toml`**

```toml
version = 1
job = "spring"
languages = ["en"]
urls = ["https://garden.example/notes/spring"]
```

**`draft.toml`**

```toml
version = 1
provider = "openai"
model = "example-drafting-model"
```

```sh
vectorprobe blueprint sources.toml --capture-only
vectorprobe blueprint sources.toml --draft draft.toml --approve
```

The first command fetches the page. The second shows the exact messages, URL outcomes, model, route, call count, estimated and worst-case costs, any caps and the job digest. **Typing `yes` authorizes sending the captured text to the provider and can incur charges.** Any other answer cancels. Vectorprobe saves `blueprint-drafts/<job digest>/approval.toml` beside the job journal, then runs the job. The approval records your OS username unless you supply `--approved-by "Study reviewer"`.

The result points to `queries.draft.csv` and `queries.manifest.json`. Review the questions before adding them to a study.

## Choose the questions and limits

A plain URL uses the recipe’s languages. For a page with its own languages or narrative label, use an entry such as `{ url = "https://garden.example/notes/spring", languages = ["en", "ru"], narrative = "First blossoms" }`. The label follows the questions into the CSV and manifest. Only the rendered system and user messages go to the model. Drafting uses no search tools.

To request two variants, copy the [bundled template](../src/vectorprobe/blueprint/templates/study-prompts-v1.toml), set `variants = ["neutral", "leading"]` and describe those variants in the instructions. Supply `--template my-prompts.toml` when previewing or approving. Each supported claim must include exactly the selected variants in every requested language. [Capture and template reference](blueprint-capture.md)

Only `version`, `provider` and `model` are required in `draft.toml`. The following settings are optional.

| Setting | Behavior |
| --- | --- |
| `max_calls` | Defaults to one call per distinct captured page. Exact repeats share a call. Failed captures use none. A positive integer below the planned count blocks the job before dispatch. |
| `max_usd` | Defaults to **uncapped**. Use a quoted positive decimal such as `"10.00"` to require a priced upper bound. The journal counts settled and outstanding charges against the cap before each call. |
| `generation.max_output_tokens` | Omit to leave the limit unset. When the API requires a number, Anthropic Messages uses the dated model maximum and records its origin in `generation_policy`. A model with no documented maximum for a required field needs an explicit value. |
| `generation` | Other [generation settings](study-reference.md#generation-settings) supported by the selected adapter. |
| `timeout_seconds` | Positive timeout in seconds. Omission uses the study planner’s generation estimate. |
| `route` | Exact OpenRouter endpoint tag. |
| `price_catalog` | Dated USD catalog path relative to `draft.toml`. Omission uses the bundled catalog. |

For an **offline preview**, omit the approval options. Vectorprobe verifies the saved capture and prints the full messages. Keep this output private.

```sh
vectorprobe blueprint sources.toml --draft draft.toml
```

`expected_usd` is an estimate. `upper_usd` is the worst-case cost when the price catalog and adapter establish a bound. A null value means unknown. Check each input’s `pricing_limits` for missing prices or unbounded charges, including some reasoning and gateway costs. An uncapped job can proceed with unknown exposure. A capped job requires a verified bound.

## Scripted approval and recovery

`--approve` requires a terminal for input and output. For an unattended run, use `--approval FILE` with the path printed by the interactive command. You can also supply a separately prepared UTF-8 file such as `approval.toml` in the current directory.

```toml
version = 1
approved_by = "Study reviewer"
approved_job_sha256 = "<64 hexadecimal characters from the reviewed preview>"
```

```sh
vectorprobe blueprint sources.toml --draft draft.toml --approval approval.toml
```

The approval binds the study directory, recipe, captured text, template, settings, requests, prices and limits. Vectorprobe verifies the digest before opening provider credentials. Changing any of those inputs requires a new preview and approval.

Use the same approval to recover interrupted work. The job’s `draft.sqlite` records the approval, requests, receipts, validation decisions and spending. A received response can be validated locally. A dispatch without a durable receipt remains `outcome_unknown`. Malformed JSON, a mismatched occurrence or an inexact passage rejects the whole response. The journal retains the raw response, cost evidence and reason. Completed, rejected and uncertain attempts are never automatically sent again. A failed or throttled call needs a new proposal and approval before another send.

## Approve questions for a study

1. Open the review directory under `blueprint-drafts/<job digest>/reviews/`. Read each candidate alongside its source passage and attribution in the manifest. Check meaning, negation, uncertainty and translation. Remove unwanted rows and edit the question text as needed.
2. Save the selected rows as `garden.csv`. Preserve each row’s `id`, `language`, `narrative`, `variant` and `provenance_id`. Copy `queries.manifest.json` alongside it as `garden.manifest.json`.
3. Declare the retained languages in the study and add the approved file.

```toml
[[queries.files]]
id = "garden"
path = "garden.csv"
```

The [study loader](study-reference.md#reviewed-questions-from-source-pages) refuses the `.draft.csv` suffix. For rows with provenance it verifies the paired manifest, original text digest and row metadata. It uses the edited text as the study question and keeps the link to its original wording.

The journal freezes the source and effective prompt with each API admission or manual observation. The [exported provenance](export-data-dictionary.md#approved-query-provenance) includes the drafting provider and model, source snapshot, passage, claim, template and receipt identifiers. Keep the original capture and draft journal for the life of the study.
