# Terminal output and JSON reports

These examples use a fresh copy of `examples/study.toml` from the repository root.
The study uses the offline fixture. Prices and IDs depend on the study and catalog.
Paths below use forward slashes.

## Check the plan

```text
$ vectorprobe validate examples/study.toml
Validation | retrieval-control

  Plan       16 cells, 2 queries, 2 models
  New work   16 calls
  Transport  offline fixture

  Details    examples/results/30429258563094ca.validate.summary.json
```

A cell is one combination of query, model and study conditions. The plan includes
cells the adapter cannot send. Check `Skipped` for reasons. When adding to a
campaign, `New work` counts eligible additions. A newly supported cell already in
the campaign can become eligible on `resume`.

## Estimate the cost

```text
$ vectorprobe estimate examples/study.toml
Estimate | retrieval-control

  New work       16 calls
  Transport      offline fixture
  List estimate  USD 1.56842240
  Upper bound    Unbounded for 12 calls
  Fixture spend  USD 0

  Details        examples/results/30429258563094ca.estimate.summary.json
```

The list estimate uses expected usage. An unbounded call lacks a finite maximum
and can block direct dispatch under a cap. A partial estimate covers only the
components with known prices. Check the report for each model's assumptions,
missing rates and limits.

Both planning commands can create the configured output directory. They write
`<first 16 characters of run_id>.<command>.summary.json` there and leave the
campaign journal untouched.

## Run and resume

`run` and `resume` show a preflight when work or warnings need attention.
Direct preflight includes the spend cap and existing exposure. Review the
estimate before starting a direct run. Each completed attempt adds one progress
line on stderr, including retries. The order can vary. Here are the first
progress line and the final summary from the example.

```text
$ vectorprobe run examples/study.toml
Run preflight | retrieval-control

  New work       16 calls
  Transport      offline fixture
  Fixture spend  USD 0

  Call   1  answered      gemini/gemini-3.5-flash-lite  budburst-en #1  search off
  ...

Run | retrieval-control

  Cells          16 answered
  This command   16 calls
  Fixture spend  USD 0

  Directory      examples/results/<run_id>
  Records        results.jsonl, attempts.jsonl, journal.sqlite
  Details        run.summary.json
```

`Cells` covers the entire saved campaign. `This command` counts just the attempts
completed during this invocation. Resuming a completed study sends nothing.

```text
$ vectorprobe resume examples/study.toml
Resume | retrieval-control

  Cells          16 answered
  This command   0 calls
  Fixture spend  USD 0

  Directory      examples/results/<run_id>
  Records        results.jsonl, attempts.jsonl, journal.sqlite
  Details        resume.summary.json
```

Open the files under `Directory` to trace each result and attempt. If an outcome
is unknown, check the attempt records before using `--resend-unknown`. A replacement
can duplicate work and incur another charge. If a summary write fails after
dispatch, check the saved records before taking any further action.

## Use the reports from scripts

```sh
vectorprobe validate examples/study.toml --json
vectorprobe estimate examples/study.toml --json
vectorprobe run examples/study.toml --json
vectorprobe resume examples/study.toml --json
```

By default each command replaces its own matching summary file with the latest
report. With `--json`, it prints the report as one JSON object on stdout, skips
progress and leaves summary files alone. **A JSON run or resume still dispatches
eligible requests and writes campaign records.** Use `validate` or `estimate` for
an offline preview.

| Report field | What to look for |
| --- | --- |
| `version`, `command`, `study_id`, `run_id`, `transport` | Report format version 1, action and campaign identity |
| `eligible_calls`, `warnings`, `gateway_pools` | Selected work, caveats and gateway candidates |
| `matrix`, `comparison`, `capabilities`, `locations`, `unavailable` | Study dimensions, changes and coverage for validate, estimate and run |
| `pricing.selected.groups`, `pricing.later_resume` | Prices, assumptions and limits by request group, with upgrades priced separately for a later resume |
| `replacements`, `outstanding` | Resume candidates, selected replacements and open attempts before dispatch |
| `results` | Final campaign counts, calls made, balance, stops, issues and record paths after run or resume |

Validation skips pricing. USD amounts use decimal strings. A null estimate means
some prices are missing. A null upper bound means at least one call lacks a
finite maximum. Check `pricing.selected.known_subtotal_usd` and
`pricing.selected.bounded_usd` for the portions that can be priced or bounded.

Check the exit status as well as stdout. A run or resume can return a report
with exit code 1 for incomplete work. Input and execution errors can exit with
code 2 and a diagnostic on stderr before a report is available.
