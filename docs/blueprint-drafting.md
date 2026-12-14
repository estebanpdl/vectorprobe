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

The first command fetches the page. The second shows a review block. This example uses illustrative costs and a shortened job digest.

```text
Blueprint draft review | spring

  Pages        1 total, 1 captured, 0 failed

  Captured     https://garden.example/notes/spring (249 characters, en)

  Model        openai/example-drafting-model
  Route        direct
  Calls        1 planned, limit 1
  Estimate     USD 0.001664
  Worst case   USD 0.068800
  Spend cap    uncapped
  Job SHA-256  7fb0f36cd7d4df2d

  Next         Review the full messages before typing yes.

  Messages     blueprint-previews/7fb0f36cd7d4df2d/preview.txt
  Details      blueprint-previews/7fb0f36cd7d4df2d/preview.summary.json

Type yes to approve as "Reviewer" and send this job:
```

Read `preview.txt` for the full job digest and the exact system and user messages for each page. The adjacent `preview.summary.json` includes the complete proposal, pricing evidence and messages. Keep both private. The folder name uses the first 16 characters of the digest. A changed proposal gets its own preview.

**Typing `yes` authorizes sending the captured text to the provider and can incur charges.** Any other answer cancels. The preview remains available after cancellation. Vectorprobe saves `blueprint-drafts/<full job digest>/approval.toml` beside the job journal only after confirmation, then runs the job. The approval records your OS username unless you supply `--approved-by "Study reviewer"`.

Each call gets one progress line on standard error. A `saved` status identifies a reused receipt. The summary reports candidate and outcome counts, known costs and any problems. It points to the review folder containing `queries.draft.xlsx`, `queries.draft.csv` and `queries.manifest.json`. Review the questions before adding them to a study.

## Choose the questions and limits

A plain URL uses the recipe’s languages. For a page with its own languages or narrative label, use an entry such as `{ url = "https://garden.example/notes/spring", languages = ["en", "ru"], narrative = "First blossoms" }`. The label follows the questions into both draft files and the manifest. Only the rendered system and user messages go to the model. Drafting uses no search tools.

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

For an **offline preview**, omit the approval options. Vectorprobe verifies the saved capture and writes the same private preview files without asking for approval.

```sh
vectorprobe blueprint sources.toml --draft draft.toml
```

For machine-readable output, use `vectorprobe blueprint sources.toml --draft draft.toml --json`. This prints the complete proposal, including `job_sha256` and `messages`, directly to standard output. With `--approval FILE --json`, standard output contains the final JSON result. With `--approve --json`, the review and prompt go to standard error, the preview files are still written, and standard output is reserved for the final JSON result. This interactive combination requires all three streams to be terminals.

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

1. Open `queries.draft.xlsx` in the review directory under `blueprint-drafts/<job digest>/reviews/`. Its **Queries** sheet contains the CSV columns plus the source passage, claim, attribution, URL and title. The **Review guide** explains how to save a copy. Compare the question with its source and check meaning, negation, uncertainty and translation.
2. Delete unwanted rows. Filtering or hiding a row keeps it in the study. Edit `text` as needed and leave `id`, `language`, `narrative`, `variant`, `provenance_id` and the review columns with their original question. Keep URLs as plain text. The loader rejects formulas and external links, including on other sheets.
3. Save a copy outside the original review folder as `garden.xlsx`. Alternatively, select and edit the same rows from `queries.draft.csv` and save `garden.csv`. Copy `queries.manifest.json` beside the approved file as `garden.manifest.json`. The two filenames must share the same base name.
4. Declare the retained languages in the study and add the approved file.

```toml
[[queries.files]]
id = "garden"
path = "garden.xlsx"
```

The [study loader](study-reference.md#reviewed-questions-from-source-pages) refuses both `.draft.xlsx` and `.draft.csv` suffixes. For rows with provenance it verifies the paired manifest, original text digest and row metadata. It uses the edited text as the study question and keeps the link to its original wording.

The page title comes from the verified capture snapshot referenced by the manifest. It is a reading aid and can be blank. Only the approved question text goes into the query. Editing review columns cannot replace evidence in the manifest.

Replaying the same approved job can add a missing workbook to a verified older review. Keep the published originals intact. If the data exceeds Excel’s limits of 32,767 UTF-16 units per cell or 1,048,575 data rows, use the complete CSV and manifest. The terminal gives a warning in this case. With `--json`, the original result fields stay the same. Look for `queries.draft.xlsx` in the returned `directory`.

The journal freezes the source and effective prompt with each API admission or manual observation. The [exported provenance](export-data-dictionary.md#approved-query-provenance) includes the drafting provider and model, source snapshot, passage, claim, template and receipt identifiers. Keep the original capture and draft journal for the life of the study.
