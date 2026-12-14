"""Lay out the observation sheet and its field legend."""

from ..configuration.schema import StudyError
from ..reporting.export_xlsx import MAX_ROWS, MAX_TEXT_UNITS
from .records import FIELD_CHOICES, GUI_STARTER_FIELDS, HELP_FIELDS, QUERY_FIELDS


SHEET = "Observations"
EXTRA_ROWS = 500
SURFACE_LIST = "PlannedSurfaces"
SURFACE_HINT = "surface: pick from the list, or type a new short app name."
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


def _headers_and_legend(book, sheet, headers, surfaces):
    guide = book.add_worksheet("How to fill")
    guide.set_column(0, 0, 28)
    guide.set_column(1, 1, 50)
    guide.set_column(2, 2, 65)
    body = book.add_format({"text_wrap": True, "valign": "top"})
    heading = {"bold": True, "font_color": "#FFFFFF", "align": "center",
               "valign": "vcenter", "text_wrap": True}
    section = book.add_format({**heading, "bg_color": "#303948"})
    guide.write_row(0, 0, ("Header group", "How to fill", "Columns in Observations"), section)
    groups = _header_groups(headers)
    for row, (name, color, fields, guidance) in enumerate(groups, 1):
        style = book.add_format({**heading, "bg_color": color})
        members = []
        for column, field in enumerate(headers):
            if field in fields:
                sheet.write_string(0, column, field, style)
                members.append(field)
        guide.write_string(row, 0, name, style)
        guide.write_string(row, 1, guidance, body)
        guide.write_string(row, 2, ", ".join(members), body)

    row = len(groups) + 2
    values_heading = "Fixed values and suggested surfaces" if surfaces else "Allowed values"
    guide.write_row(row, 0, ("Field", values_heading, "Excel drop-downs and CSV entry"), section)
    guide.write_column(row + 1, 2, (
        "In Excel, select a cell and choose a value from its drop-down.",
        "In CSV, type fixed values exactly as shown.",
        "Leave unused rows untouched. Import checks pasted values too.",
    ), body)
    for name in headers:
        if name in FIELD_CHOICES:
            row += 1
            guide.write_row(row, 0, (name, ", ".join(FIELD_CHOICES[name])), body)
    row += 1
    guide.write_string(row, 0, "surface", body)
    if surfaces:
        guide.write_string(row, 2, SURFACE_HINT, body)
        # A range preserves commas in names and avoids Excel's 255-character inline list limit.
        for offset, surface in enumerate(surfaces):
            guide.write_string(row + offset, 1, surface, body)
        book.define_name(SURFACE_LIST, f"='How to fill'!$B${row + 1}:$B${row + len(surfaces)}")
    else:
        guide.write_string(row, 1, "Free text", body)


def _dropdowns(sheet, headers, row_count, surfaces):
    last_row = min(row_count + EXTRA_ROWS, MAX_ROWS - 1)
    for column, name in enumerate(headers):
        if name == "surface" and surfaces:
            source = f"={SURFACE_LIST}"
            prompt = SURFACE_HINT
            error_type = "warning"
            error_message = "This app isn't in the study plan. Use it anyway?"
        elif name in FIELD_CHOICES:
            source = list(FIELD_CHOICES[name])
            prompt = f"Choose a value for {name}."
            error_type = "stop"
            error_message = "Choose a value from the list."
        else:
            continue
        sheet.data_validation(1, column, last_row, column, {
            "validate": "list", "source": source, "ignore_blank": True,
            "show_input": True, "input_message": prompt,
            "show_error": True, "error_type": error_type, "error_message": error_message,
        })


def write_xlsx(stream, headers, rows, *, row_count, surfaces):
    import xlsxwriter

    with xlsxwriter.Workbook(stream, {"in_memory": True, "strings_to_urls": False,
                                      "strings_to_formulas": False}) as book:
        sheet = book.add_worksheet(SHEET)
        _headers_and_legend(book, sheet, headers, surfaces)
        _dropdowns(sheet, headers, row_count, surfaces)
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
