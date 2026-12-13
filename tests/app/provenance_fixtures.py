"""Offline drafted questions and reader exports."""

import csv
import json
from pathlib import Path
from shutil import copy2
from unittest.mock import patch

from tests.support.campaigns import Interrupted, interrupt, silent
from vectorprobe.blueprint.draft_review import COLUMNS, candidate_records
from vectorprobe.configuration.study import load_study
from vectorprobe.execution.adapter import fake_transport
from vectorprobe.execution.runner import publish
from vectorprobe.manual.publication import import_observations
from vectorprobe.manual.records import starter
from vectorprobe.manual.tabular import HEADERS
from vectorprobe.planning.planner import compile_plan, digest
from vectorprobe.reporting.exports import export_campaign, sources_path


DRAFTER = "fixture-rill"
OTHER = "fixture-sedge"
UNKNOWN = "fixture-loam"
SURFACE = "fixture-browser"
SOURCE_URL = "https://garden.test/log?literal=<b>x</b>&caption=[a](https://example.test)"
PASSAGE = "  <b>x</b> [a](https://example.test)  \n\n=雪 https://example.test/log\n- entry  "
CLAIM = "=<b>x</b> https://example.test/log"
ATTRIBUTION = "  [a](https://example.test) · Київ  "
ORIGINAL = "  <b>x</b> [a](https://example.test)\nhttps://example.test/log =雪  "
APPROVED = "What did the gardener record?"
UNCHANGED = "How many beds were planted?"
DRAFT_TIME = "2025-04-03T14:12:11.123456+00:00"
CITATION_URL = "https://answers.test/report"
HANDWRITTEN = """\
[[queries.inline]]
id = "handwritten"
language = "en"
text = "Who watered the plants?"
"""


def _write_csv(path, fields, rows):
    with path.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fields)
        writer.writeheader()
        writer.writerows(rows)


def _review(root):
    source = {
        "occurrence_id": "1" * 64,
        "snapshot_id": "2" * 64,
        "template_sha256": "3" * 64,
        "schema_sha256": "4" * 64,
        "schema_version": 1,
        "template_version": "1.0.0",
        "claim": CLAIM,
        "attribution": ATTRIBUTION,
        "source_passage": PASSAGE,
    }
    candidates = (
        dict(text=ORIGINAL, language="en", variant="neutral", provenance=source),
        dict(text=UNCHANGED, language="en", variant="neutral", provenance=source | {"attribution": None}),
    )
    receipt = dict(provider="openai", model=DRAFTER, draft_time=DRAFT_TIME, attempt_id="5" * 64,
                   receipt_sha256="6" * 64, response_sha256="7" * 64, draft_job="8" * 64)
    records = list(candidate_records({"source_text_sha256": "9" * 64}, SOURCE_URL, receipt, candidates))
    manifest = dict(version=1, draft_job=receipt["draft_job"], provenance={key: fact for _, key, fact in records})
    (root / "review.manifest.json").write_text(
        json.dumps(manifest | {"manifest_sha256": digest("draft-manifest", manifest)}), encoding="utf-8",
    )
    edited, unchanged = (row for row, _, _ in records)
    _write_csv(root / "review.csv", COLUMNS, (edited | {"text": APPROVED}, unchanged))
    return edited["id"], unchanged["id"]


def _study(root, *, models, drafted, manual=False):
    (root / "exports").mkdir(parents=True)
    config = f"""\
schema_version = 1
[study]
id = "fixture-garden"
languages = ["en"]
[output]
directory = "campaigns"
[run]
transport = "fake"
[providers.openai]
models = {json.dumps(models)}
"""
    if manual:
        config += f'\n[gui]\nsurfaces = ["{SURFACE}"]\n'
    config += HANDWRITTEN
    if drafted:
        config += '\n[[queries.files]]\nid = "review"\npath = "review.csv"\n'
    path = root / "study.toml"
    path.write_text(config, encoding="utf-8")
    return path


def _reply(wire):
    response = fake_transport(wire)
    if wire["model"] == UNKNOWN:
        response.pop("model")
    response["output"][0]["content"][0]["annotations"] = [{
        "type": "url_citation", "url": CITATION_URL, "title": "Fixture answer citation",
        "start_index": 0, "end_index": 7,
    }]
    return response


def _export_api(plan, output, *, pending=False):
    if pending:
        try:
            publish(plan, fake_transport, silent, fault=interrupt("after_admission"))
        except Interrupted:
            pass
    else:
        publish(plan, _reply, silent)
    export_campaign(plan.study.output / plan.run_id, output)


def build_studies(root: Path) -> tuple[str, str]:
    mixed = root / "mixed"
    config = _study(mixed, models=[DRAFTER, OTHER, UNKNOWN], drafted=True, manual=True)
    edited, unchanged = _review(mixed)
    study = load_study(config)
    _export_api(compile_plan(study), mixed / "exports" / "answers.parquet")
    query = next(query for query in study.queries if query.id == edited)
    rows = [starter(query) | {
        "verbatim_paste_attested": "yes", "surface": SURFACE, "model_label": DRAFTER,
        "observer": "fixture-observer", "new_chat": "on", "ui_search_shown": "off", "repetition": "1",
        "observed_at": "2025-04-05T10:20:30-05:00", "observer_outcome": "answer",
        "answer_text": "An observation from the browser.",
    }]
    sheet = mixed / "manual.csv"
    _write_csv(sheet, HEADERS, rows)
    manual = mixed / "exports" / "manual.parquet"
    export_campaign(import_observations(config, sheet).directory, manual)
    manual_only = root / "manual-only" / "exports"
    manual_only.mkdir(parents=True)
    for path in (manual, sources_path(manual)):
        copy2(path, manual_only / path.name)

    pending = root / "pending"
    config = _study(pending, models=[DRAFTER], drafted=True)
    _review(pending)
    _export_api(compile_plan(load_study(config)), pending / "exports" / "waiting.parquet", pending=True)

    legacy = root / "legacy"
    config = _study(legacy, models=[DRAFTER], drafted=False)
    with patch("vectorprobe.execution.campaign.EXPORT_SCHEMA_VERSION", 9):
        _export_api(compile_plan(load_study(config)), legacy / "exports" / "answers.parquet")
    return edited, unchanged
