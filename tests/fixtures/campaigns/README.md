# Saved campaign fixtures

Each archive contains a version-1 study with a relative output path and its original campaign directory. The journals came from the Git revisions below, using synthetic queries about maple trees and local transports. The direct-mode examples used injected receipts. The longest source title is repeated synthetic text that exceeds Excel's cell limit.

| Archive | Journal format | Producer | Cells | Frozen behavior |
| --- | --- | --- | ---: | --- |
| `pre-journal.zip` | Before SQLite | `6a9b40d` | 1 | An OpenAI fixture result that journaled commands must preserve and refuse to adopt. |
| `activation.zip` | 1 | `f1020d9` | 2 | A completed OpenAI request with the implicit service tier and an unattempted Gemini placeholder. Activation retains the admitted job ID. |
| `interrupted.zip` | 2 | `12c6b40` | 3 | A finished request, a dispatch interrupted before its receipt, and an untouched cell across two revisions. Ordinary resume and explicit resend take different paths. |
| `legacy-grok.zip` | 3 | `cd35c57` | 1 | Pending Grok 4.3 with implicit `EFFORT_NONE` and the original coordinate that omits reasoning. |
| `legacy-gateway.zip` | 3 | `cd35c57` | 2 | Pinned OpenRouter search-off and historical Exa search-on with one use, one result and one tool call. |
| `openai-pair.zip` | 4 | `6ddf43a` | 4 | OpenAI Responses with search off/on crossed with explicit reasoning off/on. Both search-on requests contain exactly `{"type":"web_search"}`. |
| `gateway-ledger.zip` | 4 | `6ddf43a` | 2 | Search off/on pinned to `featherless/fp8`, a 429 and successful retry, a settled high-precision charge, an open exposure, a cited URL and a returned source. |
| `paused-route.zip` | 4 | `6ddf43a` | 4 | Three rate-limit receipts with outstanding exposure and one unsent cell on the same paused route. |

The omitted `user_location` in the OpenAI tool carried the documented U.S. default at capture. The fixture records the requested tool. Its synthetic receipts make no claim about the location used by a provider. The growth test substitutes a serializer that emits `{"user_location":{"type":"approximate"}}` and checks that a changed overlapping cell requires a new run key before admission. [OpenAI Responses request schema, checked 2026-11-29](https://developers.openai.com/api/reference/resources/responses/methods/create)

## Provenance and comparison

The producer's planner admitted the study and its runner wrote the journal. The format-2 study began with one query. A second admission added two queries and stopped at the dispatch marker. The format-3 studies stopped immediately after admission. A fixed clock and single in-flight request determined the order of the format-4 gateway receipts and the route pause.

The `expected/` directories were captured once with exporter `6ddf43a`, CPython 3.14.7, PyArrow 26.0.1 and XlsxWriter 3.3.4. Each journal has a study snapshot, result and attempt JSONL, schema-4 cells in CSV, XLSX and Parquet, and the source companion in each format. The gateway ledger also has two content-addressed workbook overflow files. The exporter used a private in-memory migration for earlier journal formats.

Tests unpack the archives into per-test directories, check the journal before and after read-only export, then exercise migrations and resume on those copies. Expected files are versioned reference bytes. Add a separately identified fixture when extending coverage for a new format.
