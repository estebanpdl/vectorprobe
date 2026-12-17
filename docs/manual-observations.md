# Record a browser observation

Use this procedure to record what a browser app displayed for a study prompt. Each completed row describes one fresh chat with one prompt on one surface. Vectorprobe imports the investigator’s record locally. API calls, schedules and budgets belong to dispatch campaigns.

Manual imports and corrections stay in the study journal and its exports. They do not update the [shared API knowledge store](knowledge-store.md) or affect predictions for a future run.

## Prepare the collection sheet

Work in the directory containing your existing `study.toml`. Keep the study and the collection sheet outside Git work trees. The template uses the study’s inline and file-based queries. Choose the command for the format you will edit.

```sh
vectorprobe manual template study.toml round-1.xlsx
vectorprobe manual template study.toml round-1.csv
```

Either command creates `ev/` beside `study.toml` on first use and prints its location. Use this folder for the screenshots or other redacted files you want to attach. You can save the sheet in a different directory.

To prepare one row per planned observation, add a `[gui]` table to the study. For example, this plan makes six rows per query, four on `example-web` and two on `search-app`.

```toml
[gui]
surfaces = ["example-web", "search-app"]
repetitions = 2
web_search = [false, true]

[gui.surface_settings."search-app"]
web_search = [true]
```

The rows are grouped by surface and query. The instructions give the total. Omit `gui.repetitions` to use `run.repetitions` or its default of one. Add `reasoning = [false, true]` to assign both reasoning settings. An empty list leaves the instruction blank, including when it overrides a global list. [GUI configuration reference](study-reference.md#gui)

**Use XLSX in Excel.** The generated `Observations` sheet uses text cells to preserve prompt text and timestamps with offsets. Keep URLs as literal text and remove automatic hyperlinks. Formulas and external links anywhere in a workbook cause import to fail. The project’s core dependencies include the XLSX reader, `openpyxl==3.1.5`.

Excel offers drop-downs for fixed values. In CSV, type those values exactly as shown below or on **How to fill**. In both formats, `verbatim_paste_attested` accepts only lowercase `yes`.

With a GUI plan, Excel shows the prompt “surface: pick from the list, or type a new short app name.” For an unplanned app, copy a starter row to a new row, enter the name in `surface` and confirm Excel’s warning.

For prompts, answers or messages longer than Excel’s 32,767 UTF-16-unit cell limit, use UTF-8 CSV. Edit the CSV as text or with a CSV-aware program configured to preserve strings. Excel can convert timestamp offsets and evaluate formula-like text when opening a CSV. Preserve embedded newlines, quote fields containing commas, quotes or line breaks, and double any embedded quote within a quoted field.

### Column order

CSV and XLSX use the same order. Excel keeps row 1 and columns A–F visible as you scroll. The **How to fill** sheet lists every header by name under **Pre-filled study values**, **Required observer fields**, **Optional context**, or **Evidence and corrections**. Long prompts, answers, UI messages, sources and notes wrap in their cells.

| Columns with a GUI plan | Fields, left to right |
| --- | --- |
| A–F | `query_id`, `narrative`, `language`, `prompt_sha256`, `prompt_text`, `surface` |
| G–P | `verbatim_paste_attested`, `model_label`, `planned_search`, `planned_reasoning`, `ui_search_shown`, `ui_reasoning_shown`, `repetition`, `observed_at`, `observer`, `new_chat` |
| Q–Z | `temporary_chat`, `memory_personalization`, `custom_instructions`, `account_plan`, `signed_in`, `ui_language`, `coarse_location`, `vpn_state`, `observer_outcome`, `answer_text` |
| AA–AG | `ui_message`, `sources`, `notes`, `evidence_files`, `supersedes`, `instructions`, `system_prompt_notice` |

Without a GUI plan, the template omits `planned_search` and `planned_reasoning`. Enter the surface and repetition yourself.

`narrative` shows the study’s label for the query. A query without a label has an empty cell. When the column is present, import checks it against the study, including on unused starter rows. Older sheets can omit the column. The study supplies the label for the saved study snapshot.

## Record one repetition

1. Choose the row for the surface, query and repetition. Keep `query_id`, `narrative`, `language`, `prompt_sha256` and `prompt_text` exactly as generated. With a GUI plan, follow the instructions in `planned_search` and `planned_reasoning` where the app offers those controls. The display fields start blank. Without a GUI plan, copy the query starter for each additional observation. You can leave unused starters untouched.
2. Open a fresh chat on the chosen surface. Paste only `prompt_text`, preserving line breaks, whitespace and Unicode. After the verbatim paste, enter `yes` in `verbatim_paste_attested` and `on` in `new_chat`. If the study configures a system prompt, the template displays `API system prompt not reproduced in GUI`.
3. Record the fields below as they appeared. Use a pseudonym for the observer and coarse account or location details. Redact identifying information from evidence before saving it and follow the study’s access and retention rules.

| Fields | What to enter |
| --- | --- |
| `surface`, `model_label` | Use a stable surface name such as `example-web`. Copy the exact displayed model label, or leave it blank when hidden. |
| `repetition`, `observed_at`, `observer` | A positive repetition number, the time of observation with an explicit offset such as `2025-04-05T10:20:30-05:00`, and the observer pseudonym. |
| `planned_search`, `planned_reasoning` | The instructed setting for this chat, `on` or `off`. A blank means no instruction was recorded. Keep the instruction even if the app hides the control or behaves differently. |
| `ui_search_shown`, `ui_reasoning_shown` | Record the state of each displayed control or indicator as `on`, `off` or `unknown`. |
| `temporary_chat`, `memory_personalization`, `custom_instructions` | Record `on`, `off` or `unknown` for each. A fresh chat is required even when the temporary-chat setting is off. |
| `account_plan`, `signed_in`, `ui_language`, `coarse_location`, `vpn_state` | Use `yes`, `no` or `unknown` for sign-in and `on`, `off` or `unknown` for VPN. Enter known values for the other fields. Blank account fields and optional controls become `unknown`. |
| `observer_outcome`, `answer_text`, `ui_message`, `notes` | Choose `answer`, `refusal` or `no_answer`. An `answer` requires verbatim answer text. Preserve banners, errors and policy notices in `ui_message`, including whitespace. Put your own interpretation in `notes`. |
| `sources` | Enter an ordered JSON list of visible labels or URLs. Preserve repetitions and the displayed kind when available. For example, `[{"label":"Spring growth","url":"https://example.org/spring","kind":"citation"},{"label":"Further reading"}]`. |
| `evidence_files`, `supersedes` | Optional attachments and the prior revision ID for a correction. Leave both blank for a new observation without attachments. |

## Attach evidence and import

Place each redacted attachment in the study’s `ev/` folder. A name such as `ev/<query_id>_<surface>_r<repetition>_<search>.png` ties the file to its row. For example, for query `budburst-en` on `example-web`, repetition 1 with search instructed `off`, save the chat screenshot as `ev/budburst-en_example-web_r1_off.png` and the sources screenshot as `ev/budburst-en_example-web_r1_off_sources.png`. Enter both paths in the row’s `evidence_files` cell as shown.

```text
ev/budburst-en_example-web_r1_off.png; ev/budburst-en_example-web_r1_off_sources.png
```

A single path works on its own. Import computes each SHA-256. The equivalent JSON for the first file is `[{"path":"ev/budburst-en_example-web_r1_off.png"}]`. To verify a known digest, add a `sha256` property containing its 64 hex digits. A JSON list also supports a semicolon inside a filename. For example, `["ev/budburst;detail.png"]` refers to one file.

Keep both the original evidence folder and the configured output directory outside Git for imports with attachments. The importer verifies each declared file, copies the accepted bytes and rechecks them before publishing the journal and retained copies together. The retained copy lives at `<output.directory>/manual/<study-digest>/<campaign-id>/evidence/<sha256>`. If that copy is later deleted under the study’s retention policy, the next export keeps its path and digest and marks it `unavailable`. A changed copy fails the integrity check.

Import the format you completed. For the workbook above, run the following command.

```sh
vectorprobe manual import study.toml round-1.xlsx
```

The summary lists the observation and attachment counts, campaign directory and journal. Open `import.summary.json` there for the original input row numbers, observation IDs and revision IDs. `vectorprobe manual import study.toml round-1.xlsx --json` prints the report instead of writing it. Keep the revision ID with the collection notes. Import validates the whole batch against the current study before publication. Diagnostics identify the row and field, including newline-only, other whitespace-only and substantive prompt differences. If the study prompt changed, generate a fresh starter and collect the revised prompt in a new chat. Use `manual import` to add observations. The `run` command creates or extends a dispatch campaign, and `resume` and `reconcile` operate on those campaigns.

Reimporting the same validated batch returns the original campaign, including when its rows were reordered or it was saved in the other supported format. A different batch should contain only new observations and corrections. An unchanged observation carried into that batch is rejected. An untouched, valid template imports zero observations.

With `[gui]`, a row containing only query and planning fields is skipped. Once you enter observer data, import checks the full row. A warning containing `not in [gui]` identifies a surface, repetition or instruction outside the collection plan. The observation is retained. If there are more than five warnings, open the report for the full list.

For example, if search was instructed `off` and the app shows search `on`, keep `planned_search=off` and enter `ui_search_shown=on`. A chat instructed `on` can use the same repetition number, even if both chats show the same state or both controls are hidden.

## Correct a published observation

Use a correction for an error in an existing record. A newly observed chat gets its own observation. To correct a record, generate a new template and fill in the complete corrected row. Put the observation’s **current revision ID** in `supersedes`. Preserve the original observation time when correcting a transcription. Import the correction as its own file.

```sh
vectorprobe manual template study.toml correction.xlsx
```

After completing the row, run `vectorprobe manual import study.toml correction.xlsx`. The correction keeps the observation ID and receives a new revision ID. The earlier revision and its original source row remain available for audit. A later correction must name the new current revision.

The unique observation coordinate comprises query ID, language, surface, displayed model label, both instructed settings, both displayed controls, observer and repetition. If a correction frees a coordinate for a new observation, **import the correction first**, then import the new observation in a separate batch. For example, correct a mistakenly recorded repetition 2 to an unoccupied repetition 1 before importing the actual repetition 2.

## Export the study

From the study directory, create `exports/` once and write the paired tables. The example produces `study-summary.parquet` and `study-summary.sources.parquet`.

```sh
mkdir exports
vectorprobe export . exports/study-summary.parquet
```

Select `row_kind=manual_observation` and `is_current_revision=true` for current GUI observations. Compare `planned_search` with `ui_search_shown` and `planned_reasoning` with `ui_reasoning_shown`. Join sources by `observation_revision_id` and order them by `rank`. For coverage, use the `manual_coverage` rows. The choice of input directory determines whether coverage uses the prompt in the current study TOML or the saved journal coordinates. [Export inputs](export-data-dictionary.md#export-inputs) · [Manual fields and coverage](export-data-dictionary.md#manual-observations-and-coverage)

When the study declares `[gui]`, its directory export includes each planned surface before its first observation. Coverage counts a query once per surface across all repetitions and control settings. The template gives the total number of planned observations.
