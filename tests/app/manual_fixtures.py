"""Synthetic CSV observations and paired Parquet studies for reader checks."""

import csv
import json
from pathlib import Path
from shutil import copy2

from tests.support import BASE, ROW, SECOND, forbid_provider_key_reads
from tests.support.reader import cell, write_pair
from vectorprobe.configuration.study import load_study
from vectorprobe.manual.publication import import_observations
from vectorprobe.manual.records import starter
from vectorprobe.manual.tabular import HEADERS
from vectorprobe.reporting.export_schema import COLUMNS_V7
from vectorprobe.reporting.exports import export_campaign, sources_path


PROMPT = "Where do leaves emerge?"
OLDER_PROMPT = "Where do new leaves emerge?"
SURFACE = "example-web"
SECOND_SURFACE = "example-browser-with-a-long-surface-id"
MOVED_SURFACE = "older-browser"
TOPIC = "Plant growth"
ANSWER = "=Collected answer. <b>x</b> https://example.test/a [a](https://example.test) · 雪"
MESSAGE = "  =Browser message <b>x</b>\r\n[a](https://example.test) · 雪  "
NOTES = "  =Investigator note https://example.test <b>x</b>\r\n雪  "
MODEL_LABEL = "Displayed model <b>x</b>"
DECLARED_ONLY = '\n[[queries.inline]]\nid="q3"\ntext="Do all leaves look alike?"\nlanguage="en"\n'


def _api_rows():
    empty = dict.fromkeys(field.name for field in COLUMNS_V7)
    shared = dict(schema_version=7, study_id="canopy", narrative=TOPIC, requested_model="example-model",
                  requested_route="example/route", query_id="q1", prompt=PROMPT)
    rows = [
        cell(job="api-main", **(shared | dict(answer="Saved API answer for the leaf question.",
                                            system_prompt="Configured system prompt."))),
        cell(job="api-rep-2", **(shared | dict(repetition_index=2, answer="Second API repetition."))),
        cell(job="api-search-off", **(shared | dict(search_requested=False, answer="API search-off answer."))),
        cell(job="api-es", **(shared | dict(query_id="q2", language="es", prompt="¿Dónde brotan?"))),
        cell(job="api-declared-only", **(shared | dict(query_id="q3", narrative=None, prompt="Do all leaves look alike?"))),
        cell(job="api-only-question", **(shared | dict(query_id="q4", narrative=None, prompt="How do seeds disperse?"))),
    ]
    legacy = cell(run="older", job="api-older", hour=-1,
                  **(shared | dict(prompt=OLDER_PROMPT, answer="API answer to the older prompt.")))
    return [empty | row for row in rows], empty | legacy


def _write_api(study: Path) -> None:
    rows, legacy = _api_rows()
    write_pair(study, "api-primary", rows)
    write_pair(study, "api-older", [legacy])


def _submit(study: Path, *rows):
    workbook = study.parent / "collection.csv"
    with workbook.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=HEADERS)
        writer.writeheader()
        writer.writerows(rows)
    with forbid_provider_key_reads():
        return import_observations(study, workbook)


def _copy_export(source: Path, folder: Path):
    target = folder / "exports"
    target.mkdir(parents=True)
    for file in (source, sources_path(source)):
        copy2(file, target / file.name)


def build_studies(root: Path) -> dict[str, Path]:
    names = ("mixed", "manual-only", "api-only", "archived", "english-api", "english-mixed")
    paths = {name: root / name for name in names}
    mixed = paths["mixed"]
    inputs = mixed / "study.toml"
    evidence = mixed / "ev"
    evidence.mkdir(parents=True)
    retained = "ev/" + "available_evidence_" * 5 + "panel.png"
    removed = "ev/expired-panel.png"
    (mixed / retained).write_bytes(b"first synthetic evidence")
    (mixed / removed).write_bytes(b"second synthetic evidence")
    en = ROW + f'narrative = "{TOPIC}"\n'
    es = SECOND + f'narrative = "{TOPIC}"\n'
    config = BASE + en + es + DECLARED_ONLY
    inputs.write_text(config.replace(PROMPT, OLDER_PROMPT), encoding="utf-8")
    older_queries = {query.id: query for query in load_study(inputs).queries}
    identity = dict(verbatim_paste_attested="yes", surface=SURFACE, observer="observer-example", new_chat="on",
                    repetition="1", observed_at="2025-04-05T10:20:30-05:00", ui_search_shown="on")
    stale = dict(starter(older_queries["q1"]), **identity) | dict(
        repetition="3", observer_outcome="answer", answer_text="Observation from the older prompt.",
        ui_reasoning_shown="off",
    )
    _submit(inputs, stale)

    inputs.write_text(config, encoding="utf-8")
    queries = {query.id: query for query in load_study(inputs).queries}
    english = dict(starter(queries["q1"]), **identity)
    spanish = dict(starter(queries["q2"]), **identity)
    original = _submit(
        inputs,
        dict(english, model_label="Earlier model", observer_outcome="answer", answer_text="Earlier answer.",
             sources=json.dumps(["Earlier source"])),
        dict(spanish, surface=MOVED_SURFACE, observer_outcome="answer", answer_text="Answer in the former location."),
        dict(spanish, surface=SECOND_SURFACE, observer_outcome="no_answer", ui_reasoning_shown="off"),
    )
    corrected = _submit(
        inputs,
        dict(english, supersedes=original.revisions[0].revision_id, model_label=MODEL_LABEL,
             planned_search="off", planned_reasoning="on",
             observer_outcome="answer", answer_text=ANSWER, ui_message=MESSAGE, notes=NOTES,
             temporary_chat="off", custom_instructions="off", account_plan="Research", signed_in="yes",
             ui_language="en", coarse_location="Region example", vpn_state="off",
             sources=json.dumps([{"label": " <b>x</b> ", "url": "https://example.test/a", "kind": "citation"},
                                 "Only a source label"]),
             evidence_files=json.dumps([retained, removed])),
        dict(english, supersedes=original.revisions[1].revision_id, repetition="2", observer_outcome="refusal",
             ui_search_shown="off", ui_reasoning_shown="on", ui_message="  Browser refused.  "),
    )
    expired = next(item for item in corrected.revisions[0].record["evidence_files"] if item["path"] == removed)
    (corrected.directory / expired["stored_path"]).unlink()

    mixed_export = mixed / "exports" / "manual.parquet"
    mixed_export.parent.mkdir()
    export_campaign(mixed, mixed_export)
    _copy_export(mixed_export, paths["manual-only"])
    _write_api(mixed)
    _write_api(paths["api-only"])
    _copy_export(mixed_export, paths["english-mixed"])
    rows, _ = _api_rows()
    order = {"api-only-question": 1, "api-main": 2}
    english_api = [row | {"planned_order": order[row["job_id"]]} for row in rows if row["job_id"] in order]
    for name in ("english-api", "english-mixed"):
        write_pair(paths[name], "api-primary", english_api)
    archive = paths["archived"] / "exports" / "historical.parquet"
    archive.parent.mkdir(parents=True)
    export_campaign(original.directory, archive)
    return paths
