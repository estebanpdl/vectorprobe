# Vectorprobe

Vectorprobe expands multilingual studies into individual model requests. The offline transport produces synthetic OpenAI-shaped responses. Other configured providers remain visible as unverified cells. Each result identifies its transport.

## Run the example

Install with Python 3.11 or later. The [operator tour](docs/operator-tour.md) covers installation, local keys, study inputs, output interpretation and the separately approved adapter check.

```sh
python -m pip install -e .
vectorprobe validate examples/study.toml
vectorprobe validate examples/study.toml --runs 3
vectorprobe run examples/study.toml
```

The paired example has 16 cells across two prompts, two models, two search conditions and two repetitions. Three repetitions produce 24 cells. Omit `run.web_search` for search-off only. Set `web_search = [false, true]` for both conditions. Search-on makes the tool available for automatic selection. The result records observed tool use separately.

## Supply prompts

List query tables in `queries.inline`, then optionally add `[[queries.files]]` entries with unique `id` and `path` values. Paths are relative to the study file. Inline, CSV and JSONL rows require `id`, `text` and a declared `language`. Optional fields are `narrative`, `variant` and a string array of `tags`. CSV stores tags as JSON in a single field. TXT files require a file-level language. Each nonblank line becomes one prompt with an ID of the form `file-id:physical-line-number`. Append new TXT prompts at the end when reusing a run key. Inserting or deleting lines changes subsequent IDs. All inputs use UTF-8 and accept an initial BOM.

```sh
vectorprobe validate examples/study.toml --query "What affects spring budburst?" --language en
```

An ad-hoc query replaces the inputs for this invocation. Its ID uses the SHA-256 digest of the exact UTF-8 prompt. Supply `--language` with an ad-hoc query in a multilingual study. A single-language study selects its declared tag automatically.

## Read the output

Each campaign writes UTF-8 `results.jsonl` below `output.directory/<run_id>/`. Each line holds one cell with its assignment, effective request, receipt, observed search state and outcome. Nulls represent unavailable fields. The fixture carries no measured token usage, model revision or price.

Reusing the study ID and run key preserves existing rows. Validation reports matching cells, previously admitted cells omitted from this invocation, and additions. A changed request, label or capability on an existing coordinate requires a new run key. Publication stages a complete local file. An interrupted writer may leave `results.jsonl.tmp`. Preserve the published results and remove the temporary file only after confirming the writer has stopped.

Exit code 0 means validation succeeded or all cells have a recorded terminal outcome, including planned unverified cells. Exit code 1 means the result includes an error, unknown outcome, incomplete response or truncation. Exit code 2 indicates invalid arguments, an invalid study, a campaign conflict or a local file error.
