"""Stream analytical workbooks and lossless companions for Excel's storage limits."""

from contextlib import ExitStack
from datetime import datetime
from decimal import Decimal
from hashlib import sha256
import math
import os
from pathlib import Path
from tempfile import NamedTemporaryFile

from .export_schema import COLUMNS
from ..execution.journal import encode
from ..configuration.schema import StudyError

MAX_ROWS = 1_048_576
MAX_TEXT_UNITS = 32_767


class Overflow:
    """Line-numbered originals. The digest lets two workbook generations coexist."""

    def __init__(self, directory, stack):
        self.directory = directory
        self.stack = stack
        self.stream = None
        self.digest = sha256()
        self.count = 0

    def save(self, row, column, value):
        if self.stream is None:
            self.stream = NamedTemporaryFile(mode="wb", prefix=".overflow.", suffix=".tmp",
                                             dir=self.directory, delete=False)
            self.stack.callback(Path(self.stream.name).unlink, missing_ok=True)
            self.stack.enter_context(self.stream)
        record = {"run_id": row["run_id"], "job_id": row["job_id"], "column": column, "value": value}
        if row.get("observation_revision_id"):
            record["observation_revision_id"] = row["observation_revision_id"]
        if "rank" in row:
            record.update(attempt_id=row["attempt_id"], rank=row["rank"])
        line = (encode(record) + "\n").encode("utf-8")
        self.stream.write(line)
        self.digest.update(line)
        self.count += 1
        return f"[full value in Overflow record {self.count}]"

    @property
    def filename(self):
        return f"vectorprobe-overflow-{self.digest.hexdigest()}.jsonl"

    def publish(self):
        if self.stream is not None:
            self.stream.flush()
            os.fsync(self.stream.fileno())
            self.stream.close()
            os.replace(self.stream.name, self.directory / self.filename)


def _text_cell(sheet, index, col, value, overflow, record, name):
    if len(value) * 2 > MAX_TEXT_UNITS:
        data = value.encode("utf-16-le")
        if len(data) > MAX_TEXT_UNITS * 2:
            marker = "… " + overflow.save(record, name, value)
            limit = MAX_TEXT_UNITS * 2 - len(marker.encode("utf-16-le"))
            value = data[:limit].decode("utf-16-le", errors="ignore") + marker
    # Explicit string cells preserve all formula prefixes and URL text literally.
    sheet.write_string(index, col, value)


def _number_cell(sheet, index, col, value, overflow, record, name):
    exact = Decimal(value)
    number = float(exact)
    if not math.isfinite(number):
        sheet.write_string(index, col, overflow.save(record, name, value))
        return
    sheet.write_number(index, col, number)
    if Decimal(format(number, ".15g")) != exact:
        sheet.write_comment(index, col, overflow.save(record, name, value))


def _data_sheet(book, number, header, columns, sheet_name):
    sheet = book.add_worksheet(f"{sheet_name} {number}")
    sheet.freeze_panes(1, 0)
    sheet.set_column(0, len(columns) - 1, 20)
    for col, field in enumerate(columns):
        sheet.write_string(0, col, field.name, header)
    return sheet


def write_xlsx(stream, rows, directory, columns=COLUMNS, sheet_name="Cells"):
    try:
        import xlsxwriter
    except ImportError as exc:
        raise StudyError("XLSX export requires XlsxWriter in the Vectorprobe environment") from exc

    options = {"constant_memory": True, "tmpdir": str(directory),
               "strings_to_formulas": False, "strings_to_urls": False}
    with ExitStack() as stack:
        overflow = Overflow(directory, stack)
        with xlsxwriter.Workbook(stream, options) as book:
            book.set_properties({"created": datetime(1980, 1, 1)})
            header = book.add_format({"bold": True, "font_color": "#FFFFFF", "bg_color": "#25495A"})
            sheet_number = 1
            sheet = _data_sheet(book, sheet_number, header, columns, sheet_name)
            index = 0
            count = 0
            for row in rows:
                if index + 1 == MAX_ROWS:
                    sheet.autofilter(0, 0, index, len(columns) - 1)
                    sheet_number += 1
                    sheet = _data_sheet(book, sheet_number, header, columns, sheet_name)
                    index = 0
                index += 1
                for col, field in enumerate(columns):
                    value = row[field.name]
                    if value is None:
                        continue
                    if field.kind == "bool":
                        sheet.write_boolean(index, col, value)
                    elif field.kind == "int" or field.kind == "usd":
                        _number_cell(sheet, index, col, value, overflow, row, field.name)
                    elif field.kind == "float":
                        sheet.write_number(index, col, value)
                    else:
                        text = value if isinstance(value, str) else encode(value)
                        _text_cell(sheet, index, col, text, overflow, row, field.name)
                count += 1
            sheet.autofilter(0, 0, index, len(columns) - 1)
            if overflow.count:
                manifest = book.add_worksheet("Overflow")
                manifest.set_column(0, 0, 110)
                manifest.write_string(0, 0, overflow.filename)
                manifest.write_string(1, 0, "Each marker refers to a one-based line in this UTF-8 JSONL file.")
                manifest.write_string(2, 0, "Each record contains run_id, job_id, column and the full original value.")
        overflow.publish()
    return count
