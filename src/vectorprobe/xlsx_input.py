"""Read literal Excel text for approved queries and manual observations."""

from io import BytesIO
from pathlib import PurePosixPath
import re
from xml.etree import ElementTree
from zipfile import BadZipFile, ZipFile

from openpyxl.cell.text import Text
from openpyxl.reader.excel import ExcelReader
from openpyxl.utils.exceptions import InvalidFileException
from openpyxl.xml.constants import SHARED_STRINGS, SHEET_MAIN_NS
from openpyxl.xml.functions import iterparse

from .configuration.schema import StudyError
from .reporting.export_xlsx import MAX_TEXT_UNITS


class LiteralReader(ExcelReader):
    def read_strings(self):
        # The default shared-string reader strips x005F_ before a caller can
        # distinguish an escaped underscore from a literal carriage return.
        part = self.package.find(SHARED_STRINGS)
        if part is None:
            return
        with self.archive.open(part.PartName.lstrip("/")) as stream:
            for _, node in iterparse(stream):
                if node.tag == f"{{{SHEET_MAIN_NS}}}si":
                    self.shared_strings.append(Text.from_tree(node).content)
                    node.clear()


def open_workbook(stream):
    reader = LiteralReader(stream, read_only=True, data_only=False, keep_links=False)
    try:
        reader.read()
    except BaseException:
        reader.archive.close()
        raise
    return reader.wb


def literal_text(value):
    # Decode once: _x005F_x000D_ is the seven printed characters _x000D_.
    value = re.sub(r"_x([0-9a-fA-F]{4})_", lambda m: chr(int(m[1], 16)), value)
    if re.search(r"[\ud800-\udfff]", value):
        value = value.encode("utf-16-le", "surrogatepass").decode("utf-16-le")
    return value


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


def workbook_rows(data, errors, sheet_name, *, integers=(), stringify=()):
    """Read literal cells and inspect every sheet for formulas and external links."""
    try:
        with ZipFile(BytesIO(data)) as archive:
            links = _check_relationships(archive)
        book = open_workbook(BytesIO(data))
        try:
            sheets = book.worksheets
            if links:
                with ZipFile(BytesIO(data)) as archive:
                    _check_hyperlinks(archive, sheets, links, errors)
            sheet = next((s for s in sheets if s.title == sheet_name), None)
            if sheet is None and len(sheets) == 1:
                sheet = sheets[0]
            if sheet is None:
                raise StudyError(f"XLSX requires a {sheet_name} worksheet")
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
                        elif field in integers and type(value) is int:
                            value = str(value)
                        elif field in stringify and not isinstance(value, str):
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
