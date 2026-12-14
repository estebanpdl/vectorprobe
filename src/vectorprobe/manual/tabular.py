"""Read and write the observation table without spreadsheet type inference."""

import csv
from io import BytesIO, TextIOWrapper
from pathlib import Path
from tempfile import NamedTemporaryFile

from ..configuration.queries import csv_field_capacity
from ..configuration.schema import StudyError
from ..reporting.export_xlsx import MAX_ROWS
from .evidence import require_outside_git, restricted_directory
from .records import FIELDS, HELP_FIELDS, NOTICE, PLANNED_FIELDS, REQUIRED_FIELDS, starter, template_instructions
from .template_xlsx import SHEET, write_xlsx


HEADERS = (*FIELDS, *HELP_FIELDS)


def file_format(path):
    suffix = path.suffix.lower()
    if suffix not in {".csv", ".xlsx"}:
        raise StudyError("manual observations require a UTF-8 .csv or .xlsx file")
    return suffix


def _starter_rows(study):
    if study.gui is None:
        yield from (starter(query) for query in study.queries)
        return
    queries = [starter(query) for query in study.queries]
    for surface, settings in study.gui.surfaces.items():
        conditions = tuple(settings.combinations())
        for query in queries:
            for repetition in range(1, study.gui.repetitions + 1):
                for search, reasoning in conditions:
                    yield dict(query, surface=surface, repetition=str(repetition),
                               planned_search=search, planned_reasoning=reasoning)


def write_template(study, path: Path) -> int:
    suffix = file_format(path)
    count = len(study.queries) if study.gui is None else study.gui.row_count(len(study.queries))
    if suffix == ".xlsx" and count >= MAX_ROWS:
        raise StudyError("the study exceeds the Excel row limit; use CSV")
    instructions = template_instructions(count if study.gui is not None else None)
    headers = HEADERS if study.gui is not None else tuple(name for name in HEADERS if name not in PLANNED_FIELDS)
    require_outside_git(path.parent.resolve())
    restricted_directory(study.source_path.parent / "ev", create=True)

    def rows():
        for row in _starter_rows(study):
            row["instructions"] = instructions
            row["system_prompt_notice"] = NOTICE if study.system_prompt is not None else ""
            yield [row.get(name, "") for name in headers]

    with NamedTemporaryFile(dir=path.parent, prefix=".manual-template-", delete=False) as stream:
        temporary = Path(stream.name)
    try:
        if suffix == ".csv":
            with temporary.open("w", encoding="utf-8", newline="") as stream:
                writer = csv.writer(stream)
                writer.writerow(headers)
                writer.writerows(rows())
        else:
            with temporary.open("wb") as stream:
                surfaces = tuple(study.gui.surfaces) if study.gui is not None else ()
                write_xlsx(stream, headers, rows(), row_count=count, surfaces=surfaces)
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)
    return count


def _csv_rows(data):
    with TextIOWrapper(BytesIO(data), encoding="utf-8-sig", errors="surrogateescape", newline="") as stream:
        with csv_field_capacity(len(data)):
            try:
                reader = csv.reader(stream, strict=True)
                yield from enumerate(reader, 1)
            except csv.Error as exc:
                raise StudyError(f"CSV line {reader.line_num}: {exc}") from exc


def read_table(suffix, data, errors):
    if suffix == ".csv":
        rows = _csv_rows(data)
    else:
        from ..xlsx_input import workbook_rows
        # Preserve a pasted Boolean for the attestation diagnostic instead of skipping the starter.
        rows = workbook_rows(data, errors, SHEET, integers={"repetition"}, stringify={"verbatim_paste_attested"})
    try:
        _, header = next(rows, (0, []))
        if suffix == ".xlsx":
            while header and not header[-1]:
                header.pop()
        if len(header) != len(set(header)) or not (set(REQUIRED_FIELDS) <= set(header) <= set(HEADERS)):
            raise StudyError("row 1: expected all observation fields and unique, known column names")
        for number, values in rows:
            if not any(values):
                continue
            if suffix == ".xlsx":
                if any(values[len(header):]):
                    errors.append(f"row {number}: data outside the header")
                values = (values + [""] * len(header))[:len(header)]
            elif len(values) != len(header):
                errors.append(f"row {number}: expected {len(header)} fields, got {len(values)}")
                continue
            yield number, dict(zip(header, values))
    finally:
        rows.close()
