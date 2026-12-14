"""Build the Excel copy of a draft review from sealed local evidence."""

from datetime import datetime
from io import BytesIO
from math import ceil

from ..reporting.export_xlsx import MAX_ROWS, MAX_TEXT_UNITS


WORKBOOK = "queries.draft.xlsx"
SHEET = "Queries"
# The title lives in the verified snapshot referenced by the manifest.
EVIDENCE = {"source_passage": "source_passage", "claim": "claim", "attribution": "attribution",
            "source_url": "named_url", "source_title": None}
WIDTHS = {"id": 21, "text": 52, "language": 13, "narrative": 24, "variant": 18, "provenance_id": 21,
          "source_passage": 54, "claim": 40, "attribution": 26, "source_url": 36, "source_title": 36}


def _guide(book, heading):
    guide = book.add_worksheet("Review guide")
    guide.set_column(0, 0, 24)
    guide.set_column(1, 1, 84)
    guide.set_row(0, 32)
    guide.write_row(0, 0, ["Step", "Review and approve questions"], heading)
    body = book.add_format({"text_wrap": True, "valign": "vcenter"})
    for index, (step, detail) in enumerate((
        ("1. Check", "Read each question alongside the source passage, claim and attribution. "
                     "The source URL and title refer to the captured page."),
        ("2. Select", "Delete rows you reject. Filtering or hiding a row keeps it in the study."),
        ("3. Edit", "Edit only the text column. Keep the IDs, language, narrative and variant with each question. "
                    "Use literal text without formulas or links."),
        ("4. Save a copy", "Save the workbook outside the review folder as selected.xlsx. "
                          "Keep the original draft intact."),
        ("5. Pair", "Copy queries.manifest.json beside the approved file as selected.manifest.json. "
                    "Use the same base name for both files."),
    ), 1):
        guide.set_row(index, 52)
        guide.write_string(index, 0, step, heading)
        guide.write_string(index, 1, detail, body)


def _values(row, fact, titles, columns):
    details = [fact.get(key) if key else titles.get(fact["snapshot_id"]) for key in EVIDENCE.values()]
    return [row[name] or "" for name in columns] + [value or "" for value in details]


def workbook_bytes(columns, rows, provenance, titles):
    """Return a repeatable workbook, or keep the lossless CSV when Excel cannot hold the data."""
    import xlsxwriter

    if len(rows) >= MAX_ROWS:
        return None
    headers = (*columns, *EVIDENCE)
    stream = BytesIO()
    with xlsxwriter.Workbook(stream, {"in_memory": True, "strings_to_urls": False,
                                       "strings_to_formulas": False}) as book:
        # Pin volatile core properties so replay can verify bytes without trusting an edited workbook.
        first = next(iter(provenance.values()), None)
        created = datetime.fromisoformat(first["draft_time"]) if first else datetime(1980, 1, 1)
        book.set_properties({"created": created})
        sheet = book.add_worksheet(SHEET)
        sheet.freeze_panes(1, 0)
        sheet.set_row(0, 32)
        if rows:
            sheet.autofilter(0, 0, len(rows), len(headers) - 1)
        style = {"bold": True, "font_color": "#FFFFFF", "align": "center",
                 "valign": "vcenter", "text_wrap": True}
        heading = book.add_format({**style, "bg_color": "#24476A"})
        edit = book.add_format({**style, "bg_color": "#116158"})
        evidence = book.add_format({**style, "bg_color": "#79451F"})
        text = book.add_format({"num_format": "@", "valign": "top", "text_wrap": True})
        for col, name in enumerate(headers):
            sheet.set_column(col, col, WIDTHS[name], text)
            header = edit if name == "text" else evidence if name in EVIDENCE else heading
            sheet.write_string(0, col, name, header)
        for number, row in enumerate(rows, 1):
            values = _values(row, provenance[row["provenance_id"]], titles, columns)
            height = 3
            for col, (name, value) in enumerate(zip(headers, values, strict=True)):
                if len(value.encode("utf-16-le")) > 2 * MAX_TEXT_UNITS:
                    return None
                if value:
                    sheet.write_string(number, col, value, text)
                    lines = sum(max(1, ceil(len(line) / (WIDTHS[name] - 3))) for line in value.splitlines())
                    height = max(lines, height)
                else:
                    sheet.write_blank(number, col, None, text)
            sheet.set_row(number, min(390, height * 16 + 8))
        _guide(book, heading)
    return stream.getvalue()
