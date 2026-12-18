# Study reader

From the repository root, install the optional dependencies with `python -m pip install -e ".[app]"`. Run `vectorprobe app path/to/study` to open the reader in your default browser. The launcher resolves the study folder before starting Streamlit in the same interpreter and binds the server to loopback. Each session opens one study.

The first visit follows your system's Light or Dark setting. Open the menu in the upper right to select **Light**, **Dark** or **System**. The browser remembers the selection for that page.

Read opens on the first question and selects the first axis with at least two values, checking Language, Search, Reasoning and Model in order. Values follow campaign and admission order. Two values appear side by side. With three or more, choose which two to compare. Error cards show the recorded HTTP status, provider fields and message when available. Expand **Error field sources** to see which fields and response paths supplied the values.

Anatomy traces one API take through recorded reasoning, searches, opened pages and text. The spine follows the recorded order. The adjacent panel holds evidence without a recorded position. Citation badges identify passages and show any matching URLs in the recorded results. Anatomy uses response steps from export schema 15 and later. Open an older take in Read, or re-export its campaign to add available steps.

Coverage uses the same condition order and opens a selected cell and repetition in Read. Select a repetition above the grid, then a model and condition. Each symbol represents one repetition, in order.

- **● Answer returned** means the provider returned a final answer. It doesn't describe the answer's content. Check the recorded controls and reasoning evidence to see whether the service applied a setting.
- **R Rejected** identifies an explicit parameter rejection. Select it for the recorded HTTP status, code, type and message. **Open in Read** places it beside the other condition.
- **H Held in campaign** marks a matching repeat that was never sent. Its card names the control and the earlier rejected attempt. The short attempt reference matches the rejection card. Expand **Cell details** for the full ID.
- **✕ Error** covers other received errors. Historical unsupported cells without a campaign reference and study exclusions keep their original labels.

The sidebar toggle for unsent cells also hides held repeats. The reader derives these labels from the export and leaves the saved capability prediction and outcome unchanged.

Sources groups cited, returned and media rows from the default takes by exported domain. Filter by condition, model route and evidence kind, then select a domain to see its repetition matrix and source rows. Select a row and choose **Open in Read** to view that take. Titles and URLs are plain text.

The qualified Windows x64 environment uses Python 3.14.7, Streamlit 1.66.1, pandas 3.0.6 and PyArrow 26.0.1. To install only the reader dependencies into an existing development environment, use `python -m pip install -r app/requirements.lock`. The core CLI has its own dependency lock. [Reader lock](requirements.lock)

## Files and entry points

The installed application is the `vectorprobe.app` package under `src/vectorprobe/app/`. The launcher uses `streamlit_app/` as the working directory in both wheel and editable installations. Its `reader.py` loads the study and registers Read, Anatomy, Sources and Coverage through Streamlit navigation. The same directory holds `.streamlit/config.toml`, `theme/reading.css` and the locally served font files and licences in `static/fonts/`.

## Export interface

`vectorprobe.app.data.discover_exports(study: Path) -> tuple[ExportPair, ...]` searches the study's `exports/` tree for named Parquet pairs. For example, `later/study-main.parquet` and `later/study-main.sources.parquet` form a pair whose campaign key is `later/study-main`. Each pair exposes `campaign`, `cells` and `sources`. The relative stem distinguishes identical filenames in different directories. Within a manual namespace, discovery reads pairs directly inside 64-hex campaign directories. It also finds campaign-local pairs under the configured output when that output is inside the selected study. Unpaired files, linkage tables, overflow companions and hidden staging directories are skipped.

`load_study(study: Path) -> StudyData` returns the following fields.

| Field | Contents |
| --- | --- |
| `study_id` | The ID in the cell rows, or `None` for an empty study. |
| `campaigns` | An ordered tuple of discovered campaign keys, including combined selections. |
| `takes` | API takes keyed by `Coordinate`. Each value is a tuple of `Take(campaign, cell)`. The cell dictionary contains the typed Parquet fields, including nullable values, nested attempt records and UTC timestamps. |
| `sources` | API sources keyed by `(campaign, job_id)`. Each value is a tuple of source dictionaries in rank order. A cell with zero sources maps to an empty tuple. Sources must match the cell's run, job and selected attempt. |
| `manual` | GUI observations, revision history, sources and per-surface coverage from schema 8 and 9 pairs. |

`coordinate(cell)` uses query ID, language, provider, requested model, requested route, search setting, reasoning arm, repetition, variant, location profile and normalized fields. Provider-default reasoning has its own `default` arm. Search-off, current neutral, historical OpenAI defaults and named profiles remain distinguishable. Use `study.for_location("name")` to select a profile. Pass `qualified_only=True` to select observed comparable searches and exclude execution gaps, reported conflicts and gateway downgrades.

At each coordinate the first take is the latest answered take. When the coordinate has no answer, the latest recorded take comes first. Recency uses the receipt end time, then its start time or scheduled time when the later fields are absent. IDs and the campaign key break ties. Duplicate copies of the same run, job and selected attempt count once in the coordinate index. Each distinct selected attempt remains available, including earlier failures preserved in checkpoint exports.

```python
from pathlib import Path
from vectorprobe.app.data import load_study

study = load_study(Path("studies/example"))
for coordinate, takes in study.takes.items():
    selected, *other_takes = takes
    sources = study.sources[selected.campaign, selected.cell["job_id"]]
```

The loader accepts schemas 4 through 15 in the same study directory. Older schema 4 exports can omit `listed_route_precision`, in which case the reader supplies `None`. Schema 5 adds serving evidence. Schema 6 adds requested and reported search location. The API source join follows the selected attempt. Unknown schemas, inconsistent source joins and mixed study IDs raise `ExportError`. A directory with no matching pairs produces an empty result.

Schema 15 exposes [response steps](../docs/export-data-dictionary.md#response-steps) on each take. Select a coordinate by query, language, variant, provider, model, route, search setting, reasoning arm, location and repetition. Keep the selected take when following a link. Its `target_path` can reference either group. The two lists are `None` for older schemas and missing evidence. An empty list means this group has no entries.

```python
take = study.takes[coordinate][0]
ordered = take.cell["steps"] or []
unknown = take.cell["unordered_steps"] or []
by_path = {step["path"]: step for step in (*ordered, *unknown)}
sources = study.sources[take.campaign, take.cell["job_id"]]
by_url = {source["url"]: source for source in sources}
```

Display `unknown` separately. Its indices never give a position in `ordered`. Treat the provider's strings as untrusted text. Only `citation` links describe cited material. Keep `source` and `uncited` links separate. When both offsets are available, use `step["text"][link["start_index"]:link["end_index"]]` for the passage.

In Read, **Searched for** lists every [recorded web query](../docs/export-data-dictionary.md#recorded-web-queries) from the selected API attempt. Each query is one list item, shown exactly as recorded. This works with schema 13 and later. The list is absent when the export contains no queries.

Schema 14 shows **Search links** below the queries when the provider returned matching URLs. Eligible HTTP(S) URLs open in a new tab, and other values appear as text.

At the end of a search-on take with recorded evidence, expand **Raw search data** after **Cell details** to inspect individual response paths. Embedded HTML and URLs appear as literal text in the tree. A search-on answer with no recorded fragments shows a short note below **Cell details**.

The journal stores object keys in lexical order. The reader sorts only the top-level paths by numeric index so that `$.outputs[2]` precedes `$.outputs[10]`. Nested keys and array items keep their stored order.

New campaigns automatically use the latest export schema, and earlier campaigns keep their saved schema unless you pass `--latest-schema`. The legacy schema 10 migration still exports schema 12 by default. A study TOML file selects one dispatch campaign. Passing the study directory combines its campaigns at the latest schema.

To read an older campaign with the new fields, start in the study directory and create `exports/` if needed. Run `vectorprobe export study.toml exports/cells.parquet --latest-schema`, then open the study with `vectorprobe app .`.

For questions from reviewed drafts, expand **Question source** in Read to see the passage, original wording, drafting provider and model. The reader accepts the additional comparison fields in schema 10 and leaves them out of the display. Schema 11 keeps the identifiers for analysis.

Schema 12 uses the runner's decision for each selected attempt, even if a parameter rejection has no repeat or the service supplied only a message. The fields `rejected_control`, `held_control` and `held_by_attempt_id` keep this evidence separate from the provider's recorded error. In older exports, the reader can identify a rejection when a held repeat names that attempt. To recover a lone rejection, run `vectorprobe export CAMPAIGN_DIRECTORY exports/cells.parquet --latest-schema` from the study directory, then reopen the study with `vectorprobe app .`.

Schema 7 supplies `provider_error_code`, `provider_error_type`, `upstream_error_code`, `upstream_provider`, `provider_error_message` and `sdk_error_type` on `Take.cell` and each entry in `Take.cell["attempts"]`. The loader decodes `provider_error_evidence` to a dictionary of `{"path", "value"}` records and restores the original integer or string codes. Fields without evidence are nullable. Older schemas expose `None` for the new fields. If two tables contain the same selected receipt, the loader prefers the copy with the newer schema. [Column sources](../docs/export-data-dictionary.md#reported-errors-schema-7)

For manual observations, `study.manual.current[observation_id]` selects the current GUI take when its revision is present. `study.manual.history[observation_id]` holds available revisions newest first. Each take exposes its surface, model label, observed controls, conversation state, outcome, UI message and evidence pointers. Schema 9 adds `planned_search` and `planned_reasoning`. Read displays each recorded instruction alongside the visible settings. Schema 8 takes expose `None` for both instructions. `study.manual.sources[observation_revision_id]` holds its source entries in rank order. Older API takes expose `None` for manual-specific fields.

```python
for take in study.manual.observations(surface="example-web", ui_search_shown="on"):
    row = take.cell
    sources = study.manual.sources[row["observation_revision_id"]]
```

`manual.observations()` selects current revisions by default. Pass `include_history=True` for earlier revisions or `ui_reasoning_shown` to filter by the displayed reasoning setting. `study.manual.coverage[(surface, query_id, language)]` holds `observed` or `not observed` from the exported snapshot. For overlapping snapshots, the loader uses the highest manual campaign count, then the newest pair timestamp. Re-export from the study directory to evaluate coverage against the current prompt wording. [Coverage and pairing rules](../docs/export-data-dictionary.md#manual-observations-and-coverage)

Streamlit caches parsed data in memory. The cache key includes both paths, modification times in nanoseconds and file sizes for every pair. Each load rediscovers the files and checks for changes during the read. The loader reads the paired Parquet data and may consult the study TOML to locate manual exports. Views should present source URLs and evidence paths as text and neutralize links and images before rendering any model-supplied Markdown. [Field definitions](../docs/export-data-dictionary.md)
