"""Read and write the observation table without spreadsheet type inference."""

import csv
from io import BytesIO, TextIOWrapper
from pathlib import Path, PurePosixPath
from tempfile import NamedTemporaryFile
from xml.etree import ElementTree
from zipfile import BadZipFile, ZipFile

from ..configuration.queries import csv_field_capacity
from ..configuration.schema import StudyError
from ..reporting.export_xlsx import MAX_ROWS, MAX_TEXT_UNITS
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


def _check_relationships(archive):
    hyperlinks = {}
    for name in archive.namelist():
        if name.lower().startswith("xl/externallinks/"):
            raise StudyError("XLSX: external workbook links are not accepted")
        if name.lower().endswith(".rels"):
            with archive.open(name) as stream:
                for _, rel in ElementTree.iterparse(stream, events=("end",)):
                    kind = rel.get("Type", "").rsplit("/", 1)[-1]
                    if rel.get("TargetMode", "").lower() == "external" or kind in {"externalLink", "externalLinkPath"}:
                        if kind != "hyperlink":
                            raise StudyError("XLSX: external links are not accepted; enter URLs as literal text")
                        part = PurePosixPath(name)
                        owner = str(part.parent.parent / part.name.removesuffix(".rels"))
                        hyperlinks.setdefault(owner, set()).add(rel.get("Id"))
    return hyperlinks


def _check_hyperlinks(archive, sheets, links, errors):
    for sheet in sheets:
        part = sheet._worksheet_path
        if part not in links:
            continue
        found = set()
        with archive.open(part) as stream:
            for _, cell in ElementTree.iterparse(stream, events=("end",)):
                if cell.tag.rsplit("}", 1)[-1] == "hyperlink":
                    target = cell.get("{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id")
                    if target in links[part]:
                        found.add(target)
                        errors.append(f"{sheet.title}!{cell.get('ref')}: external links are not accepted. "
                                      "Remove the hyperlink and keep the URL as literal text.")
                cell.clear()
        links[part] -= found
    if any(links.values()):
        errors.append("XLSX: external links are not accepted. Remove the hyperlink and keep its literal text.")


def _xlsx_rows(data, errors):
    try:
        from openpyxl.utils.exceptions import InvalidFileException
        from .workbook import literal_text, open_workbook
    except ImportError as exc:
        raise StudyError("XLSX import requires openpyxl in the Vectorprobe environment") from exc
    try:
        with ZipFile(BytesIO(data)) as archive:
            links = _check_relationships(archive)
        book = open_workbook(BytesIO(data))
        try:
            sheets = book.worksheets
            if links:
                with ZipFile(BytesIO(data)) as archive:
                    _check_hyperlinks(archive, sheets, links, errors)
            sheet = next((s for s in sheets if s.title == SHEET), None)
            if sheet is None and len(sheets) == 1:
                sheet = sheets[0]
            if sheet is None:
                raise StudyError(f"XLSX requires an {SHEET} worksheet")
            for current in sheets:
                current.reset_dimensions()
                header = []
                for number, cells in enumerate(current.iter_rows(), 1):
                    values = []
                    for col, cell in enumerate(cells):
                        value = cell.value
                        field = header[col] if col < len(header) else f"column {col + 1}"
                        location = f"{current.title}, row {number}, {field}"
                        if cell.data_type == "f":
                            errors.append(f"{location}: formula cells are not accepted")
                        if current is not sheet:
                            continue
                        if value is None:
                            value = ""
                        elif isinstance(value, str) and cell.data_type in {"s", "inlineStr", "str"}:
                            value = literal_text(value)
                            if len(value.encode("utf-16-le")) > 2 * MAX_TEXT_UNITS:
                                errors.append(f"{location}: exceeds Excel's cell limit; use CSV")
                        elif field == "repetition" and type(value) is int:
                            value = str(value)
                        elif field == "verbatim_paste_attested" and not isinstance(value, str):
                            # Let record validation distinguish a pasted Boolean or number from a blank starter.
                            value = str(value)
                        else:
                            if cell.data_type != "f":
                                errors.append(f"{location}: expected a literal text cell")
                            value = ""
                        values.append(value)
                    if current is sheet:
                        if number == 1:
                            header = values
                        yield number, values
        finally:
            book.close()
    except StudyError:
        raise
    except (BadZipFile, InvalidFileException, ElementTree.ParseError, KeyError, IndexError,
            ValueError, TypeError, OSError, RuntimeError, OverflowError) as exc:
        raise StudyError(f"invalid XLSX workbook: {exc}") from exc


def read_table(suffix, data, errors):
    rows = _csv_rows(data) if suffix == ".csv" else _xlsx_rows(data, errors)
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
