"""Preserve the Excel string escapes used for carriage returns and literal text."""

import re

from openpyxl.cell.text import Text
from openpyxl.reader.excel import ExcelReader
from openpyxl.xml.constants import SHARED_STRINGS, SHEET_MAIN_NS
from openpyxl.xml.functions import iterparse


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
