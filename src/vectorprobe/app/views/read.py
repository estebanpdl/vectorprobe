"""Compare study answers with the other conditions held fixed."""

import streamlit as st

from ..coordinates import (
    Question, Query, comparable_axes, language_name, reasoning_name, search_name, select_question, study_questions,
)
from ...manual.records import NOTICE
from ...reporting.manual_projection import prompt_key
from ..data import Coordinate, StudyData, Take
from ..presentation import counts_line, is_visible, question_panel, secondary_text
from ..text import inline_text
from .cell import show_cell, show_comparison
from . import manual


AXIS_LABELS = {"language": "Language", "search": "Search", "reasoning": "Reasoning", "model": "Model"}
AXIS_KEYS = {
    "language": ("lang", "vs-lang"),
    "search": ("search", "vs-search"),
    "reasoning": ("reasoning", "vs-reasoning"),
    "model": ("model", "vs"),
}
BIND = {"bind": "query-params"}
SEGMENTED_MAX_OPTIONS = 4
SEGMENTED_MAX_LABEL_LENGTH = 12


def _value_label(axis: str, value: str) -> str:
    if axis == "language":
        return language_name(value)
    if axis == "reasoning":
        return reasoning_name(value)
    return value


def _picker_label(axis: str) -> str:
    return "Model route" if axis == "model" else AXIS_LABELS[axis]


def _pick_value(axis: str, values: tuple[str, ...]) -> str:
    key, _ = AXIS_KEYS[axis]
    label = _picker_label(axis)
    if axis == "model":
        options = sorted(values)
        return st.selectbox(label, options, index=options.index(values[0]), key=key, **BIND)
    if (len(values) <= SEGMENTED_MAX_OPTIONS
            and all(len(value) <= SEGMENTED_MAX_LABEL_LENGTH for value in values)):
        return st.segmented_control(label, values, default=values[0], required=True, key=key, **BIND)
    return st.selectbox(label, values, key=key, **BIND)


def _pick_other(axis: str, values: tuple[str, ...], first: str) -> str:
    _, key = AXIS_KEYS[axis]
    options = [value for value in values if value != first]
    if axis == "model":
        options.sort()
    next_value = values[(values.index(first) + 1) % len(values)]
    return st.selectbox("Compare with", options, index=options.index(next_value), key=key, **BIND)


def _change_axis(values: dict[str, tuple[str, ...]]) -> None:
    previous = st.session_state.get("read-compared-axis")
    if previous in AXIS_KEYS and len(values[previous]) == 2:
        # The static pair always has the first study value on the left.
        st.session_state.pop(AXIS_KEYS[previous][0], None)
    axis = st.session_state["axis"]
    # A bound B picker can retain its value while hidden.
    if axis in AXIS_KEYS:
        st.session_state.pop(AXIS_KEYS[axis][1], None)


def _side_controls(values: dict[str, tuple[str, ...]], axis: str | None) -> tuple[dict[str, str], ...]:
    left = {}
    other = None
    if axis is not None and len(values[axis]) > 2:
        with st.container(key="model-route-selectors" if axis == "model" else None):
            first_col, other_col = st.columns(2)
            with first_col:
                left[axis] = _pick_value(axis, values[axis])
            with other_col:
                other = _pick_other(axis, values[axis], left[axis])

    names = [name for name in ("model", "language", "search", "reasoning") if name not in left]
    columns = st.columns([2 if name == "model" else 1 for name in names])
    for name, column in zip(names, columns):
        choices = values[name]
        with column:
            if len(choices) == 1 or name == axis:
                left[name] = choices[0]
                st.markdown(f":small[{_picker_label(name)}]")
                st.markdown(inline_text(" · ".join(_value_label(name, value) for value in choices)))
                if name == axis:
                    other = choices[1]
                    # A fixed pair displays both sides. Clear any unbound URL selection
                    # before it can carry over to the held picker on another axis.
                    key, _ = AXIS_KEYS[name]
                    if key not in st.session_state and key in st.query_params:
                        del st.query_params[key]
            else:
                left[name] = _pick_value(name, choices)

    if axis is None:
        return (left,)
    assert other is not None
    return left, left | {axis: other}


def _controls(question: Question, manual_available: bool, manual_linked: bool):
    values = question.axis_values()
    axes = comparable_axes(values)
    if manual_available:
        axes = (*axes, "manual")
    with st.container(key="read-controls"):
        if manual_linked and not manual_available:
            # A declared coverage coordinate can have no observations at all.
            axis, rep_col = "manual", st.container()
        elif axes:
            axis_col, rep_col = st.columns([2, 1])
            with axis_col:
                axis = st.segmented_control(
                    "Compare", axes, default=axes[0], required=True, key="axis",
                    on_change=_change_axis, args=(values,), **BIND,
                )
        else:
            axis, rep_col = None, st.container()
        st.session_state["read-compared-axis"] = axis
        with rep_col:
            repetitions = question.repetitions()
            # Reject stale state before Streamlit processes it as a multi-select value.
            selected = st.session_state.get("rep", [])
            if (
                not isinstance(selected, list)
                or any(type(rep) is not int for rep in selected)
                or (selected and not any(rep in repetitions for rep in selected))
            ):
                st.session_state.pop("rep", None)
            label = "API repetitions" if axis == "manual" else "Repetitions"
            reps = st.pills(label, repetitions, default=[repetitions[0]], selection_mode="multi",
                            key="rep", **BIND)
        if axis == "manual":
            sides = _side_controls(values | {"language": question.languages()}, None)
            return axis, sides, reps
        sides = _side_controls(values, axis)
        if not axes:
            secondary_text("Nothing to compare: this question has one value on every axis.")
        else:
            singletons = [f"{AXIS_LABELS[name]} ({_value_label(name, choices[0])} only)"
                          for name, choices in values.items() if len(choices) == 1]
            if singletons:
                secondary_text("Not comparable here: " + inline_text(", ".join(singletons)))
    return axis, sides, reps


def _heading(axis: str | None, coordinate: Coordinate) -> str:
    if axis == "model":
        return coordinate.model
    if axis == "search":
        return f"Search {search_name(coordinate.search_requested)}"
    if axis == "reasoning":
        return f"Reasoning {reasoning_name(coordinate.reasoning_arm)}"
    return language_name(coordinate.language)


def _coverage_linked(study: StudyData, question: Question) -> bool:
    if st.query_params.get("axis") != "manual":
        return False
    # Bound pickers remove their default values from the URL after resolving a link.
    surface = st.query_params.get("surface") or st.session_state.get("surface")
    lang = st.query_params.get("lang") or st.session_state.get("lang") or question.languages()[0]
    return any(
        query.language == lang and (surface, query.query_id, lang) in study.manual.coverage
        for query in question.prompts
    )


def _show_api_stack(
    study: StudyData, question: Question, query: Query, values: dict[str, str], reps: list[int],
    show_not_sent: bool,
) -> list[Take]:
    if not values:
        st.markdown("### API")
        with st.container(border=True, key="gap-manual-api"):
            st.markdown("**No export row**")
        return []
    route = next(route for route in question.routes() if route.id() == values["model"])
    with st.container(key="read-manual-api-heading"):
        st.markdown(f"### {inline_text(route.model)}")
    if not reps:
        st.info("Choose at least one API repetition to read.")
    selected = []
    for rep in sorted(reps):
        coord = question.coordinate(query, route, values["search"] == "on", values["reasoning"], rep)
        take, _ = show_cell(
            study, coord, route.model, f"manual-api-{rep}", show_not_sent,
            panel_prompt=question.prompts[query], repetition_heading=True,
        )
        if take is not None:
            selected.append(take)
    return selected


def _show_manual(
    study: StudyData, question: Question, values: dict[str, str], reps: list[int], show_not_sent: bool,
) -> None:
    if values:
        language = values["language"]
    else:
        if not study.takes:
            st.markdown("No API exports in this study folder.")
        languages = question.languages()
        with st.container(key="read-controls"):
            language = _pick_value("language", languages) if len(languages) > 1 else languages[0]
    query = next(query for query in question.prompts if query.language == language)
    controls = st.container(key="read-manual-controls")
    notice = st.empty()
    api_takes = []
    if study.takes:
        with st.container(key="read-manual-columns"):
            api_column, manual_column = st.columns(2, gap="large")
        with api_column:
            api_takes = _show_api_stack(study, question, query, values, reps, show_not_sent)
    else:
        manual_column = st.container()
    api_prompts = {prompt_key(take.cell) for take in api_takes}
    with controls:
        selection = manual.select(study.manual, query, api_prompts)
    with manual_column:
        manual_takes = manual.show(study.manual, selection, api_prompts, panel_prompt=question.prompts[query])
    if any(take.cell.get("system_prompt_notice") for take in api_takes or manual_takes):
        notice.markdown(NOTICE)


def show(study: StudyData, show_not_sent: bool) -> None:
    st.title("Read")
    questions = study_questions(study)
    question = select_question(questions, "question", bind=True)
    hidden = sum(not is_visible(takes[0], show_not_sent) for takes in study.takes.values())
    counts_line(study, hidden)
    if question is None:
        return
    question_panel(question, study=study)

    if not question.coordinates:
        _show_manual(study, question, {}, [], show_not_sent)
        return
    axis, sides, repetitions = _controls(
        question, manual.has_observations(study.manual, question), _coverage_linked(study, question),
    )
    if axis == "manual":
        _show_manual(study, question, sides[0], repetitions, show_not_sent)
        return
    if not repetitions:
        st.info("Choose at least one repetition to read.")
        return
    queries = {query.language: query for query in question.prompts}
    routes = {route.id(): route for route in question.routes()}
    for rep in sorted(repetitions):
        apparatus = st.container(border=True, key=f"comparison-{rep}") if len(sides) == 2 else None
        columns = st.columns(2, gap="large") if apparatus is not None else [st.container()]
        rows = []
        for side, (column, values) in enumerate(zip(columns, sides)):
            query = queries[values["language"]]
            coordinate = question.coordinate(
                query, routes[values["model"]], values["search"] == "on", values["reasoning"], rep,
            )
            with column:
                rows.append(show_cell(
                    study, coordinate, _heading(axis, coordinate), f"{rep}-{side}", show_not_sent,
                    panel_prompt=question.prompts[query],
                ))
        if apparatus is not None:
            with apparatus:
                show_comparison(rep, *rows)
