"""Render one analytical row per admitted cell from a read-only journal snapshot."""

from contextlib import closing, contextmanager
import csv
from datetime import datetime
from itertools import islice
import os
import re
import sqlite3
from tempfile import NamedTemporaryFile

from .auth.protection import sync_directory
from .campaign import locate, read_campaign
from .export_schema import (
    ATTEMPT_FIELDS, BLOCK_FIELDS, COLUMNS, EXPORT_SCHEMA_VERSION, OCCURRENCE_FIELDS, STRUCTS, project_fields,
)
from .export_xlsx import write_xlsx
from .journal import FORMAT, check_directory, connect, encode, upgrade
from .providers.evidence import response_metadata
from .providers.reasoning_evidence import OPAQUE
from .results import cell_records, revision_digests
from .schema import StudyError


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


def summary_row(result, attempts):
    exposures = {item["attempt_id"]: item for item in result["outstanding_exposure"]}
    history = []
    selected = {}
    for attempt in attempts:
        detail = _attempt(result["provider"], attempt, exposures.get(attempt["attempt_id"]))
        history.append(project_fields(detail, ATTEMPT_FIELDS))
        if attempt["attempt_id"] == result["attempt_id"]:
            selected = detail
    blocks = selected.get("reasoning_blocks") if selected else _blocks(result.get("reasoning"))
    text = "\n".join(b["text"] for b in blocks or () if b["text"] is not None)
    signals = result["search"].get("signals")
    occurrences = result["search"].get("occurrences")
    return project_fields(result | {
        "schema_version": EXPORT_SCHEMA_VERSION,
        "selected": selected, "attempts": history, "open_attempt_count": len(exposures),
        "reasoning_blocks": blocks, "reasoning_text": text or None,
        "search_signal_count": len(signals) if signals is not None else None,
        "search_occurrence_count": len(occurrences) if occurrences is not None else None,
        "search_occurrences": ([project_fields(o, OCCURRENCE_FIELDS) for o in occurrences]
                               if occurrences is not None else None),
    }, COLUMNS)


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


def _write_csv(stream, rows):
    writer = csv.writer(stream, quoting=csv.QUOTE_ALL, lineterminator="\r\n")
    writer.writerow(c.name for c in COLUMNS)
    count = 0
    for row in rows:
        writer.writerow(_csv_value(row[c.name]) for c in COLUMNS)
        count += 1
    return count


def _arrow_schema(pa):
    primitives = {"text": pa.string(), "usd": pa.string(), "json": pa.string(), "int": pa.int64(), "float": pa.float64(),
                  "bool": pa.bool_(), "utc": pa.timestamp("us", tz="UTC"), "strings": pa.list_(pa.string())}

    def field(column):
        if column.kind in STRUCTS:
            return pa.field(column.name, pa.list_(pa.struct([field(c) for c in STRUCTS[column.kind]])))
        return pa.field(column.name, primitives[column.kind])

    return pa.schema([field(c) for c in COLUMNS])


def _write_parquet(stream, rows):
    try:
        import pyarrow as pa
        import pyarrow.parquet as pq
    except ImportError as exc:
        raise StudyError("Parquet export requires PyArrow in the Vectorprobe environment") from exc

    schema = _arrow_schema(pa)
    times = [c.name for c in COLUMNS if c.kind == "utc"]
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


def export_campaign(locator, output):
    suffix = output.suffix.lower()
    if suffix not in (".csv", ".xlsx", ".parquet"):
        raise StudyError("Export output must end in .csv, .xlsx or .parquet")
    directory, expected_run = locate(locator)
    stage = None
    try:
        with _snapshot(directory, expected_run) as (db, campaign):
            rows = (summary_row(result, attempts) for result, attempts in cell_records(db, campaign, revision_digests(db)))
            options = {"mode": "w", "encoding": "utf-8", "newline": ""} if suffix == ".csv" else {"mode": "wb"}
            with NamedTemporaryFile(dir=output.parent, prefix=f".{output.name}.", suffix=".tmp",
                                    delete=False, **options) as stream:
                stage = stream.name
                if suffix == ".xlsx":
                    count = write_xlsx(stream, rows, output.parent)
                elif suffix == ".parquet":
                    count = _write_parquet(stream, rows)
                else:
                    count = _write_csv(stream, rows)
                stream.flush()
                os.fsync(stream.fileno())
        os.replace(stage, output)
        stage = None
        sync_directory(output.parent)
        return count
    finally:
        if stage is not None:
            os.unlink(stage)
