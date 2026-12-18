"""Ledger of model routes, conditions and repetitions, linked to Read."""

from collections import defaultdict
from collections.abc import Callable
from functools import lru_cache
from itertools import product
import tomllib

import pandas as pd
import streamlit as st

from ..coordinates import (
    Condition, ModelRoute, Query, Question, cell_link, language_name, manual_link, select_question, study_questions,
    take_picker_key,
)
from ..data import StudyData
from ..text import inline_text
from ..presentation import (
    MATRIX_CONDITION_WIDTH, MATRIX_ROUTE_WIDTH, MATRIX_ROW_HEIGHT, OTHER_OUTCOME, OUTCOMES,
    counts_line, is_visible, outcome_key, outcome_mark, question_panel, secondary_text,
)
from ..streamlit_app import APP_DIR
from .cell import show_error


LEDGER_PRECISION_WIDTH = 76

_observe_theme = st.components.v2.component(
    "coverage_theme",
    js="""
export default function ({ parentElement, data, setStateValue }) {
    const host = parentElement.host;
    let reported = data.current;

    function reportTheme() {
        const background = getComputedStyle(host).getPropertyValue("--st-background-color").trim().toLowerCase();
        const mode = data.modes[background];
        if (mode && mode !== reported) {
            reported = mode;
            setStateValue("mode", mode);
        }
    }

    const observer = new MutationObserver(reportTheme);
    for (let element = host; element; element = element.parentElement) {
        observer.observe(element, { attributes: true, attributeFilter: ["class", "style"] });
    }
    reportTheme();
    return () => observer.disconnect();
}
""",
)


@lru_cache(maxsize=1)
def _themes():
    with (APP_DIR / ".streamlit" / "config.toml").open("rb") as file:
        return tomllib.load(file)["theme"]


def _palette():
    themes = _themes()
    key = "coverage-theme-mode"
    mode = st.session_state.get(key, {}).get("mode")
    if mode not in ("light", "dark"):
        mode = st.context.theme.type or "light"
    modes = {themes[name]["backgroundColor"].lower(): name for name in ("light", "dark")}
    # The browser applies theme changes before Python's session theme is updated.
    with st.container(key="coverage-theme-observer"):
        _observe_theme(key=key, data={"current": mode, "modes": modes})
    return themes[mode]


def _style_for(outcome, palette):
    if outcome is None:
        return f"color: {palette['grayTextColor']}"
    if outcome.color is None:
        return f"color: {palette['textColor']}"
    style = f"color: {palette[outcome.color + 'TextColor']}"
    if outcome.fill:
        style += f"; background-color: {palette[outcome.color + 'BackgroundColor']}"
    return style


def _route_precisions(study, question):
    tags_by_route = defaultdict(set)
    for coord in question.coordinates:
        if coord.route:
            tags_by_route[ModelRoute.from_coordinate(coord)].add(
                study.takes[coord][0].cell.get("listed_route_precision")
            )

    labels = {}
    for route, tags in tags_by_route.items():
        if None in tags:
            labels[route] = "unknown"
        elif len(tags) == 1:
            labels[route] = next(iter(tags))
        else:
            labels[route] = "mixed"
    return labels


def _ledger_slot(study, question, route, condition, reps, show_not_sent):
    glyphs = []
    outcomes = []
    extra_takes = 0
    provider_default = False
    for rep in reps:
        key = question.coordinate(condition.query, route, condition.search, condition.reasoning, rep)
        takes = study.takes.get(key, ())
        if not takes or not is_visible(takes[0], show_not_sent):
            glyphs.append("·")
            continue
        outcome = OUTCOMES.get(outcome_key(takes[0].cell), OTHER_OUTCOME)
        glyphs.append(outcome.glyph)
        outcomes.append(outcome)
        extra_takes += len(takes) - 1
        provider_default |= takes[0].cell.get("reasoning_condition") == "provider_default"
    summary = "".join(glyphs)
    if extra_takes:
        summary += f" +{extra_takes:,}"
    if provider_default:
        summary += " †"
    return summary, max(outcomes, key=lambda outcome: outcome.severity, default=None)


def _clear_selection() -> None:
    st.session_state["coverage-navigation"] = st.session_state.get("coverage-navigation", 0) + 1


@st.dialog("Error details", width="medium", on_dismiss=_clear_selection)
def _show_error_details(take, target, condition, link, open_cell):
    route = ModelRoute.from_coordinate(target)
    st.text(f"{route.ledger_label()} · {condition.description()} · Repetition {target.repetition:,}")
    show_error(take.cell, key="coverage")
    if st.button("Open in Read", key="coverage-open-error"):
        st.session_state.pop(take_picker_key(target), None)
        _clear_selection()
        open_cell(link)


def _show_api_coverage(study, question, index, queries, multiple_questions, open_cell, show_not_sent):
    routes = sorted(question.routes(), key=ModelRoute.id)
    route_ids = {route.id(): route for route in routes}
    selected = st.sidebar.multiselect("Model routes", tuple(route_ids), placeholder="All routes",
                                      format_func=lambda value: route_ids[value].label(),
                                      key=f"coverage-models-{index}")
    selected_set = {route_ids[value] for value in selected} if selected else set(routes)
    visible_coords = {
        coord for coord in question.coordinates
        if Query.from_coordinate(coord) in queries and ModelRoute.from_coordinate(coord) in selected_set
    }
    hidden = sum(
        coord not in visible_coords or not is_visible(takes[0], show_not_sent)
        for coord, takes in study.takes.items()
    )
    counts_line(study, hidden)
    question_panel(question)
    reps = question.repetitions()
    rep = st.segmented_control(
        "Repetition to open", reps, default=reps[0], required=True, key=f"coverage-rep-{index}",
        help="Selecting a cell opens this repetition in Read. An error opens its details first.",
    )
    rep_order = ", ".join(f"{value:,}" for value in reps)
    secondary_text(
        f"Columns show language, search, then reasoning (+/−). Repetitions left to right · {rep_order}. "
        "+n = additional takes. Select an error to see its details."
    )
    legend = {OUTCOMES.get(outcome_key(study.takes[coord][0].cell), OTHER_OUTCOME) for coord in visible_coords
              if is_visible(study.takes[coord][0], show_not_sent)}
    labels = [f"{outcome_mark(outcome)} {outcome.label}" for outcome in (*OUTCOMES.values(), OTHER_OUTCOME)
              if outcome in legend]
    secondary_text(" · ".join([*labels, "† Provider default", "“·” no visible row"]))

    conditions = [Condition(*values) for values in product(queries, question.search_values(), question.reasoning_arms())]
    columns = {condition.heading(): condition for condition in conditions}
    model_column = "Model / route"
    precision_column = "Precision"
    precisions = _route_precisions(study, question)
    palette = _palette()
    visible_routes = [route for route in routes if route in selected_set]
    rows, styles = [], []
    for route in visible_routes:
        precision = precisions.get(route, "")
        row = {model_column: route.ledger_label(), precision_column: precision}
        style = {precision_column: f"color: {palette['grayTextColor']}"} if precision == "unknown" else {}
        for heading, condition in columns.items():
            row[heading], outcome = _ledger_slot(study, question, route, condition, reps, show_not_sent)
            style[heading] = _style_for(outcome, palette)
        rows.append(row)
        styles.append(style)

    frame = pd.DataFrame(rows)
    css = pd.DataFrame(styles, columns=frame.columns).fillna("")
    styled = frame.style.apply(lambda _: css, axis=None)
    config = {
        model_column: st.column_config.TextColumn(width=MATRIX_ROUTE_WIDTH),
        precision_column: st.column_config.TextColumn(width=LEDGER_PRECISION_WIDTH),
        **{heading: st.column_config.TextColumn(width=MATRIX_CONDITION_WIDTH, help=condition.description())
           for heading, condition in columns.items()},
    }
    generation = st.session_state.get("coverage-navigation", 0)
    ledger_key = hash((index, tuple(visible_routes), tuple(columns), rep, show_not_sent, generation))
    # Include the header and room for the horizontal scrollbar on narrower desktops.
    height = MATRIX_ROW_HEIGHT * (len(rows) + 1) + 18
    event = st.dataframe(
        styled, column_config=config, hide_index=True, on_select="rerun",
        selection_mode="single-cell", key=f"coverage-ledger-{ledger_key}",
        height=height, row_height=MATRIX_ROW_HEIGHT,
        alt="Coverage by model route and condition. Each cell lists outcomes by repetition.",
    )
    if event.selection.cells:
        row, heading = event.selection.cells[0]
        if heading not in columns or not 0 <= row < len(visible_routes):
            return
        condition = columns[heading]
        target = question.coordinate(condition.query, visible_routes[row], condition.search, condition.reasoning, rep)
        takes = study.takes.get(target, ())
        if takes and is_visible(takes[0], show_not_sent):
            link = cell_link(target, question)
            if multiple_questions:
                link["question"] = question.label()
            if takes[0].cell["status"] == "received_error":
                _show_error_details(takes[0], target, condition, link, open_cell)
            else:
                _clear_selection()
                open_cell(link)
        else:
            st.info(f"No visible export row for repetition {rep:,} at this selection.")


def _show_manual_coverage(
    study: StudyData, question: Question, language: str | None, multiple_questions: bool,
    open_cell: Callable[[dict[str, str]], None],
) -> None:
    coverage = study.manual.coverage
    queries = [query for query in question.prompts if language in (None, query.language)]
    targets = {(query.query_id, query.language) for query in queries}
    surfaces = sorted({surface for surface, query_id, lang in coverage if (query_id, lang) in targets})
    if not surfaces:
        return
    with st.container(key="manual-coverage", gap="xsmall"):
        st.header("Manual coverage", anchor=False)
        secondary_text("A coordinate is observed when it has at least one current manual observation, "
                       "whatever its repetitions or outcome. Manual collection has no schedule. "
                       "Select a cell to open it in Read.")
        widths = [2, *[1 for _ in queries]]
        headers = st.columns(widths, gap="small")
        headers[0].markdown("**Surface**")
        for col, query in zip(headers[1:], queries):
            col.markdown(f"**{inline_text(query.language.upper())} {inline_text(query.query_id)}**")
        for surface in surfaces:
            columns = st.columns(widths, gap="small", vertical_alignment="center")
            columns[0].text(surface)
            for col, query in zip(columns[1:], queries):
                state = coverage.get((surface, query.query_id, query.language))
                if state is None:
                    col.text("—")
                    continue
                label = ":gray[not observed]" if state == "not observed" else state
                key = f"manual-coverage-{surface}-{query.language}-{query.query_id}"
                hint = f"{surface} · {query.language.upper()} {query.query_id}"
                if col.button(label, key=key, help=inline_text(hint), type="tertiary"):
                    open_cell(manual_link(query, surface, question, multiple_questions=multiple_questions))


def show(study: StudyData, open_cell: Callable[[dict[str, str]], None], show_not_sent: bool) -> None:
    st.title("Coverage")
    questions = study_questions(study)
    question = select_question(questions, "coverage-question")
    index = questions.index(question)
    language = st.sidebar.selectbox("Language", (None, *question.languages()),
                                    format_func=lambda value: language_name(value) if value else "All languages",
                                    key=f"coverage-language-{index}")
    multiple_questions = len(questions) > 1
    api_queries = [query for query in question.api_queries() if language in (None, query.language)]
    if api_queries:
        _show_api_coverage(study, question, index, api_queries, multiple_questions, open_cell, show_not_sent)
    else:
        counts_line(study)
        question_panel(question)
    _show_manual_coverage(study, question, language, multiple_questions, open_cell)
