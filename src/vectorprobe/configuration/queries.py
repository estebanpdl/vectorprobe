"""Decode study inputs without normalizing prompt text."""

import csv
import hashlib
import io
import json
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path
from threading import RLock

from .schema import StudyError, strings, table, text, unique_json_object as _unique_object


@dataclass(frozen=True)
class Query:
    id: str
    text: str
    language: str
    narrative: str | None = None
    variant: str | None = None
    tags: tuple[str, ...] = ()


@dataclass(frozen=True, kw_only=True)
class SourcedQuery(Query):
    provenance_id: str
    provenance: dict


def provenance_fields(query: Query) -> dict:
    """Copy verified draft evidence into a journal record, preserving ordinary record identities."""
    if isinstance(query, SourcedQuery):
        return {"provenance_id": query.provenance_id, "provenance": deepcopy(query.provenance)}
    return {}


FIELDS = {"id", "text", "language", "narrative", "variant", "tags"}
REQUIRED = {"id", "text", "language"}
_CSV_LOCK = RLock()


@contextmanager
def csv_field_capacity(byte_count):
    """Let a quoted field occupy the whole input without changing later readers' limit."""
    with _CSV_LOCK:
        previous = csv.field_size_limit()
        csv.field_size_limit(max(previous, byte_count))
        try:
            yield
        finally:
            csv.field_size_limit(previous)


def query_row(raw: dict, langs: tuple[str, ...], where: str) -> Query:
    row = table(raw, where, FIELDS)
    required = {name: text(row.get(name), f"{where}.{name}") for name in sorted(REQUIRED)}
    if required["language"] not in langs:
        raise StudyError(f"{where}.language: {required['language']!r} is not declared")
    labels = {name: text(row[name], f"{where}.{name}") for name in ("narrative", "variant")
              if name in row}
    return Query(**required, **labels, tags=strings(row.get("tags", []), f"{where}.tags"))


def adhoc_query(prompt: str, language: str | None, langs: tuple[str, ...]) -> Query:
    text(prompt, "--query")
    if len(langs) == 1:
        if language is not None:
            raise StudyError("--language is only accepted with --query in a multilingual study")
        language = langs[0]
    elif language not in langs:
        raise StudyError(f"--query requires --language from {', '.join(langs)}")
    return Query("adhoc:" + hashlib.sha256(prompt.encode("utf-8")).hexdigest(), prompt, language)


def _csv_rows(stream, path):
    reader = csv.reader(stream, strict=True)
    try:
        header = next(reader, [])
        if (not REQUIRED <= set(header) <= FIELDS | {"provenance_id"} or len(header) != len(set(header))):
            raise StudyError(f"{path}:1: CSV header requires id,text,language and unique known columns")
        while True:
            start = reader.line_num + 1
            values = next(reader, None)
            if values is None:
                return
            if len(values) != len(header):
                raise StudyError(f"{path}:{start}: expected {len(header)} columns, got {len(values)}")
            row = {key: value for key, value in zip(header, values) if key in REQUIRED or value != ""}
            if "tags" in row:
                try:
                    row["tags"] = json.loads(row["tags"])
                except ValueError as exc:
                    raise StudyError(f"{path}:{start}: invalid JSON in tags: {exc}") from exc
            yield f"{path}:{start}", row
    except csv.Error as exc:
        raise StudyError(f"{path}:{reader.line_num}: {exc}") from exc


def _file_rows(path: Path, file_id: str, language: str | None, hashes: dict):
    try:
        data = path.read_bytes()
        hashes[file_id] = hashlib.sha256(data).hexdigest()
        # Keep invalid bytes on their source row so validation can identify the field.
        with io.TextIOWrapper(io.BytesIO(data), encoding="utf-8-sig", errors="surrogateescape", newline="") as stream:
            if path.suffix.lower() == ".csv":
                with csv_field_capacity(len(data)):
                    yield from _csv_rows(stream, path)
                return
            for line_number, line in enumerate(stream, 1):
                where = f"{path}:{line_number}"
                if path.suffix.lower() == ".txt":
                    prompt = line.rstrip("\r\n")
                    if prompt.strip():
                        yield where, {"id": f"{file_id}:{line_number}", "text": prompt, "language": language}
                else:
                    try:
                        yield where, json.loads(line, object_pairs_hook=_unique_object)
                    except (ValueError, RecursionError) as exc:
                        raise StudyError(f"{where}: invalid JSON object: {exc}") from exc
    except (OSError, UnicodeError) as exc:
        raise StudyError(f"{path}: {exc}") from exc


def expand_queries(config: dict, directory: Path, langs: tuple[str, ...],
                   prompt: str | None, language: str | None, hashes: dict | None = None) -> tuple[Query, ...]:
    if hashes is None:
        hashes = {}
    if language is not None and prompt is None:
        raise StudyError("--language requires --query in a multilingual study")
    sources = table(config, "queries", {"inline", "files"})
    for name, rows in sources.items():
        if not isinstance(rows, list):
            raise StudyError(f"queries.{name}: expected an array of tables")
    queries: dict[str, Query] = {}
    manifests = {}

    def add(raw, where, csv_path=None):
        provenance_id = None
        if csv_path is not None and "provenance_id" in raw:
            raw = raw.copy()
            provenance_id = text(raw.pop("provenance_id"), f"{where}.provenance_id")
        query = query_row(raw, langs, where)
        if provenance_id is not None:
            from ..blueprint.draft_review import approved_record, load_provenance
            if csv_path not in manifests:
                manifests[csv_path] = load_provenance(csv_path)
            record = approved_record(manifests[csv_path], raw, provenance_id, where)
            query = SourcedQuery(**vars(query), provenance_id=provenance_id, provenance=record)
        if query.id in queries:
            raise StudyError(f"{where}: duplicate query id {query.id!r}")
        queries[query.id] = query

    for index, raw in enumerate(sources.get("inline", []), 1):
        add(raw, f"queries.inline[{index}]")

    seen_files = set()
    for index, raw in enumerate(sources.get("files", []), 1):
        where = f"queries.files[{index}]"
        entry = table(raw, where, {"id", "path", "language"})
        file_id = text(entry.get("id"), f"{where}.id")
        if file_id in seen_files:
            raise StudyError(f"{where}: duplicate file id {file_id!r}")
        seen_files.add(file_id)
        path = directory / text(entry.get("path"), f"{where}.path")
        if path.name.casefold().endswith(".draft.csv"):
            raise StudyError(f"{where}.path: review the draft and save an approved CSV before adding it")
        extension = path.suffix.lower()
        if extension not in {".txt", ".csv", ".jsonl"}:
            raise StudyError(f"{where}.path: expected a TXT, CSV or JSONL file")
        file_language = entry.get("language")
        if extension == ".txt" and file_language not in langs:
            raise StudyError(f"{where}.language: TXT requires a declared language")
        if extension != ".txt" and "language" in entry:
            raise StudyError(f"{where}.language: CSV and JSONL supply a language per row")
        if prompt is None:
            for location, row in _file_rows(path, file_id, file_language, hashes):
                add(row, location, path if extension == ".csv" else None)

    if prompt is not None:
        return (adhoc_query(prompt, language, langs),)
    if not queries:
        raise StudyError("queries: supply at least one nonempty query row or use --query")
    return tuple(queries.values())
