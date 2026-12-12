# Draft study questions from a saved capture

Start with a completed source capture and keep its recipe and evidence in the private study directory. Specific source text will be sent to the selected drafting provider only when you run the job with an approval file. [Capture and prompt templates](blueprint-capture.md)

## Preview the proposed job

Save the following example as `draft.toml`. Replace the placeholder `example-drafting-model` with a model supported by your selected provider before pricing the job. Choose a model outside the full studied set in the capture recipe. The preview uses Vectorprobe’s native adapter and dated pricing to estimate the cost for your sources.

```toml
version = 1
provider = "openai"
model = "example-drafting-model"
max_calls = 3
max_usd = "10.00"

[generation]
max_output_tokens = 1200
```

```sh
vectorprobe blueprint sources.toml --draft draft.toml
```

The preview works offline. It verifies the captured bytes, lists every URL outcome and shows the full system and user messages for each distinct successful snapshot. It also shows the selected route, per-call estimate and upper bound, total estimated exposure, physical call limit, USD cap and the exact job digest. Include `--template my-prompts.toml` in both preview and execution to use an edited template.

The settings require a positive `max_calls`, a finite positive USD amount as a quoted decimal and an explicit `generation.max_output_tokens`. You can supply other generation settings supported by the selected adapter, an optional `timeout_seconds`, an OpenRouter `route`, or a dated `price_catalog` path relative to the settings file. The request uses the two rendered messages. Search tools and study-level search and reasoning conditions are excluded.

Model names are freely selectable within the native adapters. A paid job needs a defensible bound from the selected price catalog and adapter. The preview lists the reason when it cannot establish one. Examples include unknown model prices, unbounded reasoning tokens or an OpenRouter endpoint with possible external billing. A custom catalog can supply dated prices and limits for an additional model. The job uses one attempt per source. If the number of source calls exceeds `max_calls`, review a new proposal before sending.

## Run an approved job

Review the exact URLs, onward text, model, generation bounds, maximum physical calls and exposure. Tools and assistants may prepare and share the preview. Only the human study operator writes `approval.toml`, recording their name and the digest of the specific job they approve in a separate UTF-8 file.

```toml
version = 1
approved_by = "Study reviewer"
approved_job_sha256 = "<64 hexadecimal characters from the reviewed preview>"
```

```sh
vectorprobe blueprint sources.toml --draft draft.toml --approval approval.toml
```

This command can make paid calls. Vectorprobe checks the approval against the current proposal before opening credentials or dispatching. The approval binds the study directory, inputs, template, request settings and prices. The journal reserves the priced upper bound before each dispatch and counts outstanding exposure against the cap. A blocked source appears in the results with a reason.

Run the same command to recover an interrupted job. A durable received response can be validated locally. A dispatch with no durable receipt remains `outcome_unknown` and retains its exposure. A response with malformed JSON, a mismatched occurrence or an inexact quoted passage is recorded as `rejected`. One bad claim rejects the whole response. The job retains the raw provider response, receipt, cost evidence and reason. Completed, rejected and uncertain attempts are never automatically sent again.

A failed or throttled drafting call has no automatic retry, and sending that source again requires a new proposal and a new human approval.

The result names a review directory inside `blueprint-drafts/<job digest>/reviews/`. It contains `queries.draft.csv` and `queries.manifest.json`. The job’s `draft.sqlite` retains its approval, requests, receipts, validation decisions and spending records. The manifest lists the source outcomes, including valid empty responses. Each candidate links its original text and digest to the source snapshot, exact quoted passage, attributed claim, template and schema versions, drafting provider and model, time and receipt.

## Approve questions for a study

1. Read each candidate alongside its source passage and attribution. Check meaning, negation, uncertainty and translation. Remove unwanted rows and edit the question text as needed.
2. Save the selected rows under an ordinary CSV name such as `garden.csv`. Keep the original `id`, `language`, `variant` and `provenance_id` on each retained row. Copy `queries.manifest.json` alongside the approved CSV as `garden.manifest.json`.
3. Add the approved file explicitly to the study TOML.

```toml
[[queries.files]]
id = "garden"
path = "garden.csv"
```

The loader refuses the `.draft.csv` suffix. For approved rows that declare provenance it checks the paired manifest, original text digest, row identity, language and variant. It uses the edited text as the study question and retains the link to the original wording. Ordinary query files continue to use their existing format. [Study file reference](study-reference.md)

The study journal freezes the approved prompt and source record when it admits an API cell or imports a manual observation. After a study’s model set changes, inspect `drafting_model_matches_requested` for overlap with the assignment and `drafting_model_matches_returned` for overlap supported by a receipt. Either flag can be null when the identity is unknown. Keep the original capture and draft journal for the life of the study so the exported snapshot and receipt digests can be followed back to evidence. [Query provenance fields](export-data-dictionary.md#approved-query-provenance)
