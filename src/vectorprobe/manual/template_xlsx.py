"""Lay out the observation sheet and its field legend."""

from ..configuration.schema import StudyError
from ..reporting.export_xlsx import MAX_TEXT_UNITS
from .records import GUI_STARTER_FIELDS, HELP_FIELDS, QUERY_FIELDS


SHEET = "Observations"
WRAPPED_WIDTHS = {"narrative": 22, "prompt_text": 52, "answer_text": 58,
                  "ui_message": 52, "sources": 54, "notes": 52}
WIDTHS = {"query_id": 16, "language": 11, "prompt_sha256": 18, "surface": 18,
          "observed_at": 30, "evidence_files": 48, "instructions": 55}


def _header_groups(headers):
    starter = GUI_STARTER_FIELDS if "planned_search" in headers else QUERY_FIELDS
    prefilled = {*starter, *HELP_FIELDS}
    required = {"surface", "repetition", "verbatim_paste_attested", "observed_at",
                "observer", "new_chat", "observer_outcome", "answer_text"} - prefilled
    evidence = {"sources", "evidence_files", "supersedes"}
    optional = set(headers) - prefilled - required - evidence
    return (
        ("Pre-filled study values", "#24476A", prefilled,
         "Read the study values and instructions. Paste only prompt_text into the chat."),
        ("Required observer fields", "#116158", required,
         "Complete these for each observation. Enter answer_text when observer_outcome is answer."),
        ("Optional context", "#4D5265", optional,
         "Record visible settings, messages and notes. Use unknown for a hidden control."),
        ("Evidence and corrections", "#79451F", evidence,
         "List visible sources and redacted files. Use supersedes for a correction."),
    )


def _headers_and_legend(book, sheet, headers):
    guide = book.add_worksheet("How to fill")
    guide.set_column(0, 0, 28)
    guide.set_column(1, 1, 50)
    guide.set_column(2, 2, 65)
    body = book.add_format({"text_wrap": True, "valign": "top"})
    heading = {"bold": True, "font_color": "#FFFFFF", "align": "center",
               "valign": "vcenter", "text_wrap": True}
    guide.write_row(0, 0, ("Header group", "How to fill", "Columns in Observations"),
                    book.add_format({**heading, "bg_color": "#303948"}))
    for row, (name, color, fields, guidance) in enumerate(_header_groups(headers), 1):
        style = book.add_format({**heading, "bg_color": color})
        members = []
        for column, field in enumerate(headers):
            if field in fields:
                sheet.write_string(0, column, field, style)
                members.append(field)
        guide.write_string(row, 0, name, style)
        guide.write_string(row, 1, guidance, body)
        guide.write_string(row, 2, ", ".join(members), body)


def write_xlsx(stream, headers, rows):
    import xlsxwriter

    with xlsxwriter.Workbook(stream, {"in_memory": True, "strings_to_urls": False,
                                      "strings_to_formulas": False}) as book:
        sheet = book.add_worksheet(SHEET)
        _headers_and_legend(book, sheet, headers)
        sheet.freeze_panes(1, 6)
        text = book.add_format({"num_format": "@", "valign": "top"})
        wrapped = book.add_format({"num_format": "@", "valign": "top", "text_wrap": True})
        for column, name in enumerate(headers):
            if name in WRAPPED_WIDTHS:
                sheet.set_column(column, column, WRAPPED_WIDTHS[name], wrapped)
            else:
                sheet.set_column(column, column, WIDTHS.get(name, 23), text)
        for row, values in enumerate(rows, 1):
            for column, (name, value) in enumerate(zip(headers, values, strict=True)):
                if value:
                    if len(value.encode("utf-16-le")) > 2 * MAX_TEXT_UNITS:
                        raise StudyError(f"row {row + 1}, {name}: exceeds Excel's cell limit; use CSV")
                    sheet.write_string(row, column, value, wrapped if name in WRAPPED_WIDTHS else text)
                elif name in WRAPPED_WIDTHS:
                    sheet.write_blank(row, column, None, wrapped)
