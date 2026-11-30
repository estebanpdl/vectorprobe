import csv
from decimal import Decimal
import re
from xml.etree import ElementTree as ET
from zipfile import ZipFile


def csv_rows(path):
    with path.open(encoding="utf-8", newline="") as stream:
        return list(csv.DictReader(stream))


def xlsx_cells(archive, sheet=1):
    ns = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
    xml = ET.fromstring(archive.read(f"xl/worksheets/sheet{sheet}.xml"))
    rows = []
    for row in xml.findall(f"{ns}sheetData/{ns}row"):
        fields = {}
        for cell in row.findall(f"{ns}c"):
            col = cell.attrib["r"].rstrip("0123456789")
            assert cell.find(f"{ns}f") is None, "formula in analytical workbook"
            if cell.get("t") == "inlineStr":
                raw = cell.findtext(f"{ns}is/{ns}t", default="")
                fields[col] = re.sub(r"_x([0-9a-fA-F]{4})_", lambda m: chr(int(m[1], 16)), raw)
            elif cell.get("t") == "b":
                fields[col] = cell.findtext(f"{ns}v") == "1"
            else:
                fields[col] = Decimal(cell.findtext(f"{ns}v"))
        rows.append(fields)
    return rows


def xlsx_rows(path):
    with ZipFile(path) as archive:
        header, *rows = xlsx_cells(archive)
    return [{name: row.get(col) for col, name in header.items()} for row in rows]
