"""Browse exported evidence by domain and open individual cells in Read."""

from collections import Counter
from collections.abc import Callable, Iterable
from itertools import product

import streamlit as st

from vectorprobe.app.coordinates import (
    Condition, ModelRoute, Question, cell_link, language_name, reasoning_name, search_name, select_question,
    study_questions, take_picker_key,
)
from vectorprobe.app.data import StudyData
from vectorprobe.app.presentation import (
    MATRIX_CONDITION_WIDTH, MATRIX_ROUTE_WIDTH, MATRIX_ROW_HEIGHT, SOURCE_CAVEAT, SOURCE_MARKS,
    counts_line, metrics_line, question_panel, secondary_text,
)
from vectorprobe.app.source_evidence import SOURCE_KINDS, DomainEvidence, SourceRow, default_source_rows, group_domains
from vectorprobe.app.text import inline_text


DOMAIN_WIDTH = 345
LEDGER_ROW_HEIGHT = 32
LEDGER_HEIGHT = 14 * LEDGER_ROW_HEIGHT
LEDGER_COUNT_WIDTH = 64
LEDGER_EVIDENCE_WIDTH = 103
LANGUAGE_SEGMENT_LIMIT = 4


def _axis_filter(
    label: str, values: tuple[str, ...], display: Callable[[str], str], key: str,
) -> tuple[str, ...]:
    if len(values) == 1:
        st.markdown(f":small[{label} · {inline_text(display(values[0]))}]")
        return values
    if label == "Language" and len(values) > LANGUAGE_SEGMENT_LIMIT:
        selected = st.multiselect(label, values, placeholder="All languages", format_func=display, key=key)
        return tuple(value for value in values if not selected or value in selected)
    options = ("All", *map(display, values))
    selected = st.segmented_control(
        label, range(len(options)), default=0, required=True, format_func=options.__getitem__, key=key, wrap=True,
    )
    return (values[selected - 1],) if selected else values


def _conditions(question: Question, index: int) -> tuple[Condition, ...]:
    language_col, search_col, reasoning_col = st.columns([5, 3, 5])
    with language_col:
        languages = _axis_filter("Language", question.axis_values()["language"], language_name, f"sources-language-{index}")
    with search_col:
        search = _axis_filter("Search", tuple(map(search_name, question.search_values())), str,
                              f"sources-search-{index}")
    with reasoning_col:
        arms = _axis_filter("Reasoning", question.reasoning_arms(), reasoning_name, f"sources-reasoning-{index}")
    queries = [query for query in question.prompts if query.language in languages]
    return tuple(Condition(*values) for values in product(queries, (value == "on" for value in search), arms))


def _source_filters(
    question: Question, rows: list[SourceRow], index: int,
) -> tuple[list[str], set[ModelRoute], str]:
    evidence_col, route_col, find_col = st.columns([2, 2, 1])
    present = {row.kind for row in rows}
    kinds = [kind for kind in SOURCE_KINDS if kind in present]
    with evidence_col:
        evidence = st.pills(
            "Evidence", kinds, selection_mode="multi", default=kinds,
            format_func=lambda kind: SOURCE_MARKS[kind].split(" ", 1)[1],
            key=f"sources-evidence-{index}", wrap=True,
        )
    with route_col:
        routes = {route.id(): route for route in sorted(question.routes(), key=ModelRoute.id)}
        selected = st.multiselect(
            "Model routes", routes, placeholder="All routes", format_func=lambda value: routes[value].ledger_label(),
            key=f"sources-routes-{index}",
        )
    with find_col:
        term = st.text_input("Find a domain", key=f"sources-find-{index}")
    return evidence, {routes[value] for value in selected} if selected else set(routes.values()), term


def _plural(count: int, singular: str) -> str:
    return f"{count:,} {singular if count == 1 else singular + 's'}"


def _kind_counts(counts: Counter[str]) -> Iterable[str]:
    for kind in SOURCE_KINDS:
        yield f"{counts[kind]:,} {SOURCE_MARKS[kind].split(' ', 1)[1].lower()}"


def _domain_ledger(
    domains: dict[str, DomainEvidence], languages: tuple[str, ...], question_index: int,
) -> str | None:
    language_columns = {language: language.upper() for language in languages} if len(languages) > 1 else {}
    rows = []
    for domain, group in domains.items():
        counts = group.kind_counts()
        by_language = Counter(key.language for key in group.cells)
        rows.append({
            "Domain": domain, "Cells": len(group.cells),
            **{SOURCE_MARKS[kind]: counts[kind] for kind in SOURCE_KINDS},
            **{column: by_language[language] for language, column in language_columns.items()},
            "Routes": len(group.routes()),
        })
    columns = {"Domain": st.column_config.TextColumn(width=DOMAIN_WIDTH)}
    columns.update({
        column: st.column_config.NumberColumn(width=LEDGER_COUNT_WIDTH)
        for column in ("Cells", *language_columns.values(), "Routes")
    })
    columns.update({
        SOURCE_MARKS[kind]: st.column_config.NumberColumn(width=LEDGER_EVIDENCE_WIDTH) for kind in SOURCE_KINDS
    })
    # A row selection is positional. Reuse it only for the same ordered domains.
    identity = hash((question_index, tuple(domains)))
    with st.container(key="sources-ledger"):
        event = st.dataframe(
            rows, column_config=columns, hide_index=True, height=LEDGER_HEIGHT, row_height=LEDGER_ROW_HEIGHT,
            on_select="rerun", selection_mode="single-row", key=f"sources-domains-{identity}",
            alt="Source domains and cell counts by evidence, language and model route.",
        )
    selected = event.selection.rows[0] if event.selection.rows else -1
    return rows[selected]["Domain"] if 0 <= selected < len(rows) else None


def _where_it_appears(question: Question, group: DomainEvidence, conditions: tuple[Condition, ...]) -> None:
    st.markdown("### Where it appears")
    reps = question.repetitions()
    secondary_text(
        " · ".join(SOURCE_MARKS[kind] for kind in SOURCE_KINDS)
        + " · “·” no source for this domain. Repetitions left to right · "
        + ", ".join(f"{rep:,}" for rep in reps)
    )
    marks = {kind: SOURCE_MARKS[kind][0] for kind in SOURCE_KINDS}
    rows = []
    headings = {condition.heading(): condition for condition in conditions}
    for route in sorted(group.routes(), key=ModelRoute.id):
        row = {"Model / route": route.ledger_label()}
        for heading, condition in headings.items():
            coordinates = (question.coordinate(condition.query, route, condition.search, condition.reasoning, rep)
                           for rep in reps)
            row[heading] = "".join(marks.get(group.cells.get(key), "·") for key in coordinates)
        rows.append(row)
    columns = {
        "Model / route": st.column_config.TextColumn(width=MATRIX_ROUTE_WIDTH),
        **{heading: st.column_config.TextColumn(width=MATRIX_CONDITION_WIDTH, help=condition.description())
           for heading, condition in headings.items()},
    }
    with st.container(key="sources-matrix"):
        st.dataframe(
            rows, column_config=columns, hide_index=True, row_height=MATRIX_ROW_HEIGHT,
            height=MATRIX_ROW_HEIGHT * (len(rows) + 1) + 18,
            alt="The domain’s strongest evidence by model route and condition, one mark per repetition.",
        )


def _show_rows(
    rows: list[SourceRow], question: Question, has_question_picker: bool, open_cell: Callable[[dict[str, str]], None],
) -> None:
    st.markdown("### Rows")
    frame = []
    for row in rows:
        coordinate = row.coordinate
        frame.append({
            "Route": ModelRoute.from_coordinate(coordinate).ledger_label(),
            "Language": language_name(coordinate.language),
            "Search": search_name(coordinate.search_requested),
            "Reasoning": reasoning_name(coordinate.reasoning_arm),
            "Rep": coordinate.repetition,
            "Evidence": SOURCE_MARKS[row.kind],
            "Rank": row.rank,
            "Title": row.title,
            "URL": row.url,
        })
    columns = {
        name: st.column_config.TextColumn(width=width) for name, width in (
            ("Route", 300), ("Language", 82), ("Search", 64), ("Reasoning", 86), ("Evidence", 106),
            ("Title", 135), ("URL", 230),
        )
    } | {"Rep": st.column_config.NumberColumn(width=48), "Rank": st.column_config.NumberColumn(width=54)}
    # Changing the row order or membership must clear the old positional selection.
    with st.container(key="sources-rows"):
        event = st.dataframe(
            frame, column_config=columns, hide_index=True, on_select="rerun", selection_mode="single-row",
            key=f"sources-evidence-rows-{hash(tuple(rows))}", row_height=LEDGER_ROW_HEIGHT,
            alt="Individual source rows for the selected domain, in study and rank order.",
        )
        selected = event.selection.rows[0] if event.selection.rows else -1
        selected_row = rows[selected] if 0 <= selected < len(rows) else None
        if selected_row is not None:
            with st.container(key="sources-row-details"):
                st.text(f"Title · {selected_row.title}\nURL · {selected_row.url}")
        opened = st.button("Open in Read", type="secondary", disabled=selected_row is None, key="sources-open-read")
        if opened and selected_row is not None:
            coordinate = selected_row.coordinate
            # Sources show the default take, even if this reader inspected an older one before.
            st.session_state.pop(take_picker_key(coordinate), None)
            link = cell_link(coordinate, question)
            if has_question_picker:
                link["question"] = question.label()
            open_cell(link)


def show(study: StudyData, open_cell: Callable[[dict[str, str]], None]) -> None:
    st.title("Sources")
    counts_line(study)
    if study.manual.history:
        secondary_text("Manual observations list their sources in Read.")
    questions = study_questions(study)
    question = select_question(questions, "sources-question")
    index = questions.index(question)
    question_panel(question)
    if not question.coordinates:
        st.info("No source rows in this selection.")
        return

    rows = default_source_rows(study, question)
    conditions = _conditions(question, index)
    evidence, routes, term = _source_filters(question, rows, index)
    condition_keys = {(item.query.language, item.search, item.reasoning) for item in conditions}
    scoped = [
        row for row in rows
        if row.kind in evidence and ModelRoute.from_coordinate(row.coordinate) in routes
        and (row.coordinate.language, row.coordinate.search_requested, row.coordinate.reasoning_arm) in condition_keys
    ]
    needle = term.casefold()
    matched = [row for row in scoped if not needle or (row.domain and needle in row.domain.casefold())]
    domains = group_domains(matched)
    metrics_line((
        "In this selection", _plural(len(matched), "source row"), *_kind_counts(Counter(row.kind for row in matched)),
        _plural(len({row.coordinate for row in matched}), "cell"), _plural(len(domains), "domain"),
    ), key="study-counts-sources")

    if not scoped:
        st.info("No source rows in this selection.")
    elif not matched:
        st.info(f"No domain contains “{inline_text(term)}”.")
    elif not domains:
        st.info("No domains were exported for these source rows.")
    else:
        languages = tuple(dict.fromkeys(item.query.language for item in conditions))
        domain = _domain_ledger(domains, languages, index)
        if domain is None:
            secondary_text("Select a domain to see where it appears.")
        else:
            group = domains[domain]
            with st.container(key="sources-domain"):
                st.header(inline_text(domain), anchor=False)
            metrics_line((
                _plural(len(group.cells), "cell"), *_kind_counts(group.kind_counts()), _plural(len(group.routes()), "route"),
            ), key="study-counts-domain")
            _where_it_appears(question, group, conditions)
            _show_rows(group.rows, question, len(questions) > 1, open_cell)
    secondary_text(SOURCE_CAVEAT)
