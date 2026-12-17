# How Vectorprobe decides what to send

Start with `vectorprobe validate study.toml`. The plan shows the size of the
study and what happened on earlier requests. The [terminal guide](terminal-output.md)
explains the model groups and the difference between a past rejection and a
cell held in the current campaign.

## Where the defaults come from

1. The study selects the models, prompts and conditions. Explicit generation
   settings take precedence, from the condition table down through model,
   provider and study defaults.
2. The [dated model rules](../src/vectorprobe/resources/model_metadata/rules-2026-12-15.json)
   list each provider's controls and model families. Entries carry a source
   link and the date the advice was recorded. The initial entries transcribe
   existing mappings. Later entries can cite a provider receipt for a correction.
   Within a provider, patterns match from the start of the model ID in file
   order. Later values win and effort exclusions accumulate.
3. For OpenRouter, the planner looks up each model in the [shared catalog](knowledge-store.md).
   It can also read an existing study snapshot or the bundled baseline.
   An exact tag wins over a unique literal prefix. A bad or
   ambiguous pin fails validation. A new model can run unpinned unless strict
   ZDR is required. Check the served endpoint in the receipt.
4. Each adapter translates the request into API fields. Missing required input,
   incompatible study settings and fields the adapter cannot encode are
   configuration errors. Normal credential checks and spend limits still apply.

## What a prediction means

For each new request, a study rule override wins. Otherwise Vectorprobe checks
[observations from direct responses](knowledge-store.md) for the same model,
route, API, adapter and controls. A matching rejection puts the model under
`Unsupported` until a later answer clears it for that condition. The report
records the date and campaign. The next campaign still tries that condition.
Knowledge is keyed by the exact controls sent, so a corrected mapping starts
a new record on the next observation and keeps the earlier rejection as history.
Without decisive evidence, the planner uses the dated rules or endpoint
listing, then a generic attempt. The original wire request and any existing
admission stay intact.

The JSON reports keep sources and dates in `predictions`. For output estimates,
check `pricing.selected.groups[].learned_tokens` or run `vectorprobe knowledge show --model <name>`.
The median informs the expected cost. The 90th percentile describes the sample.
Neither changes a reservation.

## When capability is uncertain

A family rule or endpoint listing can suggest a default or warn that the request
may fail. **A prediction never skips a cell.** With no known mapping for an
explicit arm, the adapter tries these controls unless the study supplies one.

| Adapter | Reasoning off | Reasoning on |
| --- | --- | --- |
| OpenAI Responses | Effort `none` | Effort `medium` |
| xAI Chat | `EFFORT_NONE` | `EFFORT_MEDIUM` |
| Mistral Conversations | Effort `none` | Effort `high` |
| Anthropic Messages | Thinking `disabled` | `adaptive`, or manual with an explicit budget |
| Gemini GenerateContent | Budget `0` | Dynamic budget `-1` |
| OpenRouter Responses | `reasoning.enabled = false` | `reasoning.enabled = true` |

Without a reasoning assignment the study keeps the provider default. Check
`unconfirmed` in the validation report for the affected conditions. Estimates
include these calls and identify any missing prices. An attempted cell keeps
its original capability label and its actual outcome, including verbatim
provider error fields where supplied.

## Override one model

Use an exact model already in the provider's `models` list. For example, if a
new model enables reasoning by default and accepts `none` to disable it,
this study can opt into that mapping.

```toml
[providers.openai.model_settings."future-model".rules]
default_enabled = true
default_effort = "medium"
on = "omit"
off = "none"
source = "Study pilot"
date = 2026-12-15
```

Copy the settings you want to change from the rules file. `omit` leaves that
control to the service. `unverified` and `unsupported` normally lead to a
generic attempt. If `off_search` is `unsupported` and `off` specifies an explicit
control, the planner tries that control and keeps the search warning.
A provider's error message never changes the request mapping.
`controls`, `efforts`, `levels` and other lists replace
the corresponding advice. Use `inherit = false` to clear family settings first.
Use a [condition table](study-reference.md#one-study-one-file) to choose a
specific wire value. Give a changed study a new run key when it overlaps
previously admitted requests.

## Skip a model or condition

```toml
[providers.openai.model_settings."future-model"]
skip = [{ reasoning = false, web_search = true }, { search_location = "bogota" }]
```

All fields in a table must match. A match in any table skips that cell. Use
`skip = true` instead to exclude the whole model. These rows have status
`skipped` and no attempts.

A terminal provider rejection that explicitly identifies an unsupported
control can also stop later matching calls in the **same campaign**. The
failed row keeps the receipt. Each unsent match references the attempt and has
status `unsupported`. The named control must match a field in the serialized
request or an alias for that field. A generic error, refusal or retryable
status cannot establish this. An error tied to one upstream leaves calls
eligible when the gateway can also use another endpoint.

To retry the rejected controls and attempt their held-back matches, use
`vectorprobe resume study.toml --retry-unsupported`. This can incur charges.
If interrupted after preparing a retry, running the command again uses the
same attempt ID and reservation. Earlier attempts remain in `attempts.jsonl`.
An answer clears the matching hold. The flag leaves explicit study exclusions
intact. Older campaigns may
retain historical exclusions. Use a new run key to plan them afresh.
