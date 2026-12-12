# Capture and replay public source pages

Keep `sources.toml` in a private study directory outside Git. A recipe names the pages, their intended study models and languages, and the origins approved for redirects. This example uses a reserved source domain.

```toml
version = 1
job = "spring-notebook"
urls = ["https://garden.example/notes/spring"]
languages = ["en", "es"]
study_models = ["provider/study-model"]
redirect_origins = ["https://www.garden.example"]

[terms_urls]
"https://garden.example" = "https://garden.example/terms"

[limits]
timeout_seconds = 30
max_bytes = 4194304
max_redirects = 4
max_subresources = 16
interval_seconds = 1
```

**Preview** the exact list, scope, limits and recipe digest locally.

```sh
vectorprobe blueprint sources.toml
```

**Capture** when the named pages are ready to collect. This invocation makes public requests and writes evidence. It stops after capture.

```sh
vectorprobe blueprint sources.toml --capture-only
```

**Replay** verifies the saved recipe, URL receipts, snapshot metadata, HTML and text against their SHA-256 digests. It works offline.

```sh
vectorprobe blueprint sources.toml --saved-snapshots
```

The JSON summary lists one entry per input in order. Exact repeats share a receipt and snapshot. Exit code 0 means all named pages were captured or the preview succeeded. Code 1 means at least one entry has an unsuccessful outcome. Code 2 reports an invalid invocation, recipe, job or evidence file.

## Try a study prompt template offline

The recipe preview includes the bundled system and user message templates, their shared version and SHA-256, and the output schema version and SHA-256. To try a wording change, copy the bundled TOML to your private study directory and edit it. You can compare versions against the same saved evidence. [Bundled template](../src/vectorprobe/blueprint/templates/study-prompts-v1.toml) · [Output schema](../src/vectorprobe/blueprint/templates/study-prompts-v1.schema.json)

```sh
python -c "from importlib.resources import files; from pathlib import Path; Path('my-prompts.toml').write_bytes(files('vectorprobe.blueprint').joinpath('templates', 'study-prompts-v1.toml').read_bytes())"
vectorprobe blueprint sources.toml --template my-prompts.toml
vectorprobe blueprint sources.toml --saved-snapshots --template my-prompts.toml
```

The first preview shows the selected wording and its hashes. The saved-snapshot preview verifies the entire capture before printing one pair of messages per distinct successful snapshot in `draft_inputs`. The user message includes the **full extracted source text**, so keep redirected output with the private study. Both commands work offline. The list of URL outcomes and the replay exit codes still apply.

Templates are UTF-8 TOML with `version`, `schema_version = 1`, `system` and `message`. Use `${narrative}` in the user message. You can also use `${languages}` and `${occurrence_id}` in either role. Each replacement is a complete JSON value, including its own quotes or brackets. Write `$$` for a literal dollar sign. Source text is inserted once, so placeholder-like text inside a source stays literal. The system message carries the requested languages, occurrence ID and local output schema.

Each candidate records the source snapshot, exact passage, attributed claim, occurrence ID, and template and schema identities. Editing even a comment or a line ending changes the template digest and the occurrence ID. A response must match that occurrence, quote its passage verbatim and supply neutral, leading and counter questions for every requested language. A source without a supported claim can return an empty `claims` array. A reviewer still checks whether each question preserves the source’s meaning, attribution and uncertainty.

To price a drafting job, review the exact text transfer and produce a CSV for human review, use the saved recipe with a separate drafting settings file. [Draft study questions from a saved capture](blueprint-drafting.md)

## Recipe settings

| Field | Meaning |
| --- | --- |
| `version` | Required. Use integer `1`. |
| `job` | Required. A fresh directory name of up to 96 ASCII letters, digits, periods, underscores or hyphens, starting with a letter or digit. Windows reserved names and a trailing period are rejected. |
| `urls` | Required nonempty array of exact URLs. Invalid or private destinations receive a failure entry. |
| `languages` | Required nonempty array of distinct study language tags. |
| `study_models` | Required nonempty array of distinct intended model identifiers. Before the pilot, list **every** model in the planned study, including gateway targets. Replace placeholders such as `openai/example-study-model` and `openrouter/example/example-study-model` with your provider/model identifiers. The draft preview checks this list. |
| `redirect_origins` | Optional list of additional HTTP(S) origins. Each source starts with its own origin. An origin contains a scheme, hostname and optional port. |
| `archive_origins` | Defaults to `https://archive.org` for availability lookup and `https://web.archive.org` for timestamped replay. |
| `terms_urls` | Optional mapping from site origin to its terms page. Otherwise capture looks for a terms link on the page. |
| `limits` | Optional integer limits. The example shows the defaults. The maxima are 120 seconds per method, 16 MiB, 10 redirects per request, 64 browser subresources and 60 seconds minimum spacing between requests to one origin. Set a redirect or subresource limit to zero to disable it. Other limits start at one. |

## Install the browser

Install the locked Python dependencies in the Vectorprobe environment. Playwright’s Python package and its Chromium binary have separate installation steps. Use the Chromium release matched to the pinned Playwright package.

```sh
conda run -n vectorprobe python -m pip install -r requirements.lock
conda run -n vectorprobe playwright install chromium
```

Playwright uses its per-user browser cache by default. To keep a shared installation outside Git, set `PLAYWRIGHT_BROWSERS_PATH` to the same absolute directory during installation and capture. For example, in PowerShell use the following commands.

```powershell
$env:PLAYWRIGHT_BROWSERS_PATH = 'D:\research-tools\playwright-browsers'
conda run -n vectorprobe python -m playwright install chromium
```

## What the receipt records

1. An HTTP GET retrieves the named page. Trafilatura extracts the main text and available title, author and publication date. Missing metadata appears as `null`.
2. If HTTP yields no usable article, a fresh headless Chromium context can render the page, press an ordinary visible consent control and scroll to load delayed text. Its main document and eligible GET subresources use the same scoped transport. Service workers, WebSockets, additional document navigations and form submissions are blocked. The snapshot retains both the main response and the rendered document.
3. If both live methods fail, capture queries Wayback for the named URL. An available timestamped copy has a separate replay receipt. The archive capture time, reported replay URL, requested replay URL and local collection time remain distinct. The live failures remain visible even when the archive succeeds.

Each redirect is checked against the approved scope. Every resolved address must be public. The connection uses one validated address and HTTPS verifies the original hostname. The job processes pages serially with a stable user agent and shares pacing and `Retry-After` across page, browser and policy requests. A wait beyond the method deadline yields a throttled receipt. The named list determines which articles the job collects. Discovered HTML links stay in the snapshot as evidence.

For each source origin the receipt records the robots rules and site terms available at collection time, including the observed content, source URL, retrieval time and availability. Known policy URLs are looked up once within their fetch scope. A site can disallow automation or return an unavailable policy document and still receive its named page attempt.

## Evidence on disk

The job lives in `blueprint/<job>/` beside the recipe. It contains the exact input, `receipts/`, `snapshots/`, `job.json` and its completion digest. Each snapshot directory is named for its metadata digest and contains `snapshot.json`, `text.txt` and `main.html`. Browser captures also have `rendered.html`. The main HTML file contains the received entity after HTTP content decoding. Keep these private files for the life of the study.

A completed or interrupted job keeps its name. An interrupted capture retains written receipts. Replay requires the completion digest written after the final receipt. To collect again, select a fresh job name. Keep the original recipe available to verify its job.
