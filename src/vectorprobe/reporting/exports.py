"""Render one analytical row per admitted cell from a read-only journal snapshot."""

from contextlib import closing, contextmanager
import csv
from datetime import datetime
from itertools import islice
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
from tempfile import TemporaryDirectory, TemporaryFile

from ..auth.protection import sync_directory
from ..execution.campaign import locate, read_campaign
from .export_inputs import StudyInput, export_input
from .export_schema import (
    ATTEMPT_FIELDS, ATTEMPT_FIELDS_V7, BLOCK_FIELDS, COLUMNS, COLUMNS_BY_VERSION, COLUMNS_V4,
    EXPORT_SCHEMA_VERSION, SOURCE_COLUMNS, SOURCE_COLUMNS_V7, STRUCTS, project_fields,
)
from .export_sources import source_projection
from .export_xlsx import write_xlsx
from .manual_projection import ManualProjection, prompt_hash
from ..execution.journal import FORMAT, check_directory, connect, encode, upgrade, writer_lock
from ..evidence.evidence import response_metadata
from ..evidence.reasoning_evidence import OPAQUE
from ..execution.results import cell_records, project, response_fields, revision_digests
from ..configuration.schema import StudyError


CSV_NULL = r"\N"
ROW_GROUP_SIZE = 256
FORMULA_PREFIX = re.compile(r"^[\s\ufeff\x00-\x1f]*[=+@＝＋－＠-]")


@contextmanager
def _snapshot(directory, expected_run):
    check_directory(directory, required=True)
    with connect(directory, readonly=True) as source:
        campaign = read_campaign(source, expected_run)
        if not campaign.revision:
            raise StudyError("Campaign journal has no admitted revision")
        if source.execute("PRAGMA user_version").fetchone()[0] == FORMAT:
            yield source, campaign
        else:
            # Apply the same accounting migrations as resume, only to a private snapshot.
            with closing(sqlite3.connect(":memory:")) as copy:
                copy.row_factory = sqlite3.Row
                source.backup(copy)
                upgrade(copy, campaign.manifest["transport_mode"])
                yield copy, campaign


def _blocks(reasoning):
    items = (reasoning or {}).get("blocks")
    if items is None:
        return None
    blocks = [project_fields(item, BLOCK_FIELDS) for item in items]
    for block in blocks:
        if block["kind"] == OPAQUE:
            block["text"] = None
    return blocks


def _effort(provider, body):
    if provider in ("openai", "openrouter"):
        section, key = "reasoning", "effort"
    elif provider == "xai":
        section, key = "settings", "reasoning_effort"
    else:
        return None, None
    data = body.get(section)
    value = data.get(key) if isinstance(data, dict) else None
    return (value, f"$.{section}.{key}") if isinstance(value, str) and value else (None, None)


def _attempt(provider, attempt, exposure):
    raw = attempt.get("raw_response")
    body = raw if isinstance(raw, dict) else {}
    effort, path = _effort(provider, body)
    closed = attempt["exposure"] in ("settled", "uncharged")
    return attempt | {
        "finish_reason": response_metadata(provider, body).get("finish_reason"),
        "echoed_effort": effort, "echoed_effort_path": path,
        "reasoning_blocks": _blocks(attempt.get("reasoning")),
        "settled_cost_usd": attempt["cost_usd"] if closed else None,
        "open_exposure_upper_usd": exposure["upper_usd"] if exposure else None,
        "open_exposure_unbounded": exposure is not None and exposure["upper_usd"] is None,
    }


def _listed_route_precision(request):
    """Read an explicit precision suffix on the endpoint saved at admission."""
    endpoint = request.get("gateway_endpoint") or {}
    tag = endpoint.get("tag")
    if (request.get("provider") != "openrouter" or not endpoint.get("retrieved_at")
            or not isinstance(tag, str) or tag != request.get("route")):
        return None
    _, separator, suffix = tag.lower().rpartition("/")
    if separator and suffix in {"fp4", "fp8", "fp16", "fp32", "bf16", "int4", "int8", "nf4", "nvfp4", "mxfp4"}:
        return suffix
    return None


def summary_row(result, attempts, *, source_fields=None, version=EXPORT_SCHEMA_VERSION):
    exposures = {item["attempt_id"]: item for item in result["outstanding_exposure"]}
    history = []
    selected = {}
    for attempt in attempts:
        detail = _attempt(result["provider"], attempt, exposures.get(attempt["attempt_id"]))
        history.append(project_fields(detail, ATTEMPT_FIELDS_V7 if version >= 7 else ATTEMPT_FIELDS))
        if attempt["attempt_id"] == result["attempt_id"]:
            selected = detail
    blocks = selected.get("reasoning_blocks") if selected else _blocks(result.get("reasoning"))
    text = "\n".join(b["text"] for b in blocks or () if b["text"] is not None)
    signals = result["search"].get("signals")
    occurrences = result["search"].get("occurrences")
    if source_fields is None:
        source_fields, _ = source_projection(result)
    # A supplied JSONL pair can predate the requested fields or contain newer query structs.
    if version >= 13 and ("search_queries" not in result or (version >= 14) != ("search_raw" in result)
                          or (version >= 15 and not {"steps", "unordered_steps"} <= result.keys())):
        result = result | response_fields(result["provider"], (selected or result).get("raw_response"), version)
    row = project_fields(result | {
        "schema_version": version,
        "selected": selected, "attempts": history, "open_attempt_count": len(exposures),
        "reasoning_blocks": blocks, "reasoning_text": text or None,
        "listed_route_precision": result.get("listed_route_precision") if "listed_route_precision" in result
                                  else _listed_route_precision(result.get("effective_request") or {}),
        "search_signal_count": len(signals) if signals is not None else None,
        "search_occurrence_count": len(occurrences) if occurrences is not None else None,
        **source_fields,
    }, COLUMNS_BY_VERSION[version])
    if version >= 8:
        row.update(row_kind="api_cell", prompt_sha256=prompt_hash(row["prompt"]))
    return row


def _csv_value(value):
    if value is None:
        return CSV_NULL
    if isinstance(value, (bool, list, dict)):
        return encode(value)
    if isinstance(value, str):
        # Preserve literal escape prefixes and guard formula cells even after a spreadsheet trims spaces.
        if (value == CSV_NULL or value.startswith(("'", "\t", "\r", "\n"))
                or FORMULA_PREFIX.match(value)):
            return "'" + value
    return value


def _write_csv(stream, rows, columns):
    writer = csv.writer(stream, quoting=csv.QUOTE_ALL, lineterminator="\r\n")
    writer.writerow(c.name for c in columns)
    count = 0
    for row in rows:
        writer.writerow(_csv_value(row[c.name]) for c in columns)
        count += 1
    return count


def _arrow_schema(pa, columns):
    primitives = {"text": pa.string(), "usd": pa.string(), "json": pa.string(), "int": pa.int64(), "float": pa.float64(),
                  "bool": pa.bool_(), "utc": pa.timestamp("us", tz="UTC"), "strings": pa.list_(pa.string())}

    def field(column):
        if column.kind in STRUCTS:
            return pa.field(column.name, pa.list_(pa.struct([field(c) for c in STRUCTS[column.kind]])))
        return pa.field(column.name, primitives[column.kind])

    return pa.schema([field(c) for c in columns])


def _write_parquet(stream, rows, columns):
    try:
        import pyarrow as pa
        import pyarrow.parquet as pq
    except ImportError as exc:
        raise StudyError("Parquet export requires PyArrow in the Vectorprobe environment") from exc

    schema = _arrow_schema(pa, columns)
    times = [c.name for c in columns if c.kind == "utc"]
    count = 0
    with pq.ParquetWriter(stream, schema, version="2.6", compression="zstd", compression_level=3,
                          use_dictionary=False) as writer:
        while batch := list(islice(rows, ROW_GROUP_SIZE)):
            for row in batch:
                for name in times:
                    if row[name] is not None:
                        row[name] = datetime.fromisoformat(row[name])
            try:
                table = pa.Table.from_pylist(batch, schema=schema)
            except (OverflowError, pa.ArrowInvalid, pa.ArrowTypeError) as exc:
                raise StudyError(f"Value outside the Parquet export schema: {exc}") from exc
            writer.write_table(table, row_group_size=ROW_GROUP_SIZE)
            count += len(batch)
    return count


def sources_path(output):
    return output.with_name(output.stem + ".sources" + output.suffix)


def _write_table(stage, output, rows, columns, sheet_name):
    suffix = output.suffix.lower()
    options = {"mode": "w", "encoding": "utf-8", "newline": ""} if suffix == ".csv" else {"mode": "wb"}
    with stage.open(**options) as stream:
        if suffix == ".xlsx":
            count = write_xlsx(stream, rows, output.parent, columns, sheet_name)
        elif suffix == ".parquet":
            count = _write_parquet(stream, rows, columns)
        else:
            count = _write_csv(stream, rows, columns)
        stream.flush()
        os.fsync(stream.fileno())
    return count


def _publish_pair(stage, output, companion):
    # Serialize the two replacements across exporters writing into the same directory.
    with closing(sqlite3.connect(output.parent / ".vectorprobe-export.lock")) as lock:
        lock.execute("BEGIN IMMEDIATE")
        previous = stage / "previous-sources"
        if companion.exists():
            try:
                os.link(companion, previous)
            except OSError:
                shutil.copyfile(companion, previous)
        os.replace(stage / "sources", companion)
        try:
            os.replace(stage / "cells", output)
        except BaseException:
            if previous.exists():
                os.replace(previous, companion)
            else:
                companion.unlink()
            raise
        sync_directory(output.parent)


def reproject_campaign(locator):
    _, counts = reproject_with_directory(locator)
    return counts


def reproject_with_directory(locator):
    """Refresh JSONL using the latest projection while keeping the saved admission manifest."""
    directory, expected_run = locate(locator)
    with writer_lock(directory, existing=True), _snapshot(directory, expected_run) as (db, campaign):
        from ..execution.forecast_accuracy import publish_accuracy

        counts = project(db, directory, campaign, lambda _: None, version=EXPORT_SCHEMA_VERSION)
        publish_accuracy(db, directory, campaign, update_history=False)
        return directory, counts


def _api_rows(db, campaign, version):
    for result, attempts in cell_records(db, campaign, revision_digests(db), version=version):
        fields, sources = source_projection(result)
        yield summary_row(result, attempts, source_fields=fields, version=version), sources


def _study_rows(selection):
    manual = ManualProjection(selection)
    study_id = selection.study_id
    if manual.campaigns:
        study_id = manual.campaigns[0].manifest["study_id"]
    for directory in selection.api:
        with _snapshot(directory, directory.name) as (db, campaign):
            saved_id = campaign.manifest["study_id"]
            if selection.study_id is not None and saved_id != selection.study_id:
                continue
            if study_id is not None and saved_id != study_id:
                raise StudyError("Multiple study IDs in this output directory. Select the directory containing the study TOML.")
            study_id = saved_id
            for row, sources in _api_rows(db, campaign, EXPORT_SCHEMA_VERSION):
                manual.pairs.add_api(row)
                manual.pairs.annotate(row)
                manual.declared.add((row["query_id"], row["language"]))
                yield row, sources
    yield from manual.observations()
    declared = manual.declared if selection.declared_prompts is None else selection.declared_prompts.keys()
    yield from manual.coverage(study_id, declared)


def _write_pair(output, rows, version):
    companion = sources_path(output)
    with TemporaryDirectory(dir=output.parent, prefix=f".{output.name}.") as staging:
        stage = Path(staging)
        with TemporaryFile(mode="w+", encoding="utf-8", newline="\n", dir=stage) as spool:
            def cells():
                for cell, sources in rows:
                    for source in sources:
                        spool.write(encode(source) + "\n")
                    yield cell

            count = _write_table(stage / "cells", output, cells(), COLUMNS_BY_VERSION[version], "Cells")
            spool.seek(0)
            columns = SOURCE_COLUMNS if version >= 8 else SOURCE_COLUMNS_V7
            source_count = _write_table(stage / "sources", companion, map(json.loads, spool), columns, "Sources")
        _publish_pair(stage, output, companion)
    return count, source_count


def export_campaign(locator, output, *, latest_schema=False):
    count, _ = export_tables(locator, output, latest_schema=latest_schema)
    return count


def export_tables(locator, output, *, latest_schema=False):
    if output.suffix.lower() not in (".csv", ".xlsx", ".parquet"):
        raise StudyError("Export output must end in .csv, .xlsx or .parquet")
    selected = export_input(locator)
    if isinstance(selected, StudyInput):
        with closing(_study_rows(selected)) as rows:
            return _write_pair(output, rows, EXPORT_SCHEMA_VERSION)
    directory, expected_run = selected
    with _snapshot(directory, expected_run) as (db, campaign):
        version = campaign.manifest.get("cell_export_schema", 4)
        if latest_schema:
            version = EXPORT_SCHEMA_VERSION
        elif version == 10:
            # Preserve the historical migration that removed the two comparison flags.
            version = 12
        return _write_pair(output, _api_rows(db, campaign, version), version)
