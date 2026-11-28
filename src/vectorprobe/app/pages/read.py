"""Compare study answers with the other conditions held fixed."""

import streamlit as st

from ..coordinates import (
    Question, comparable_axes, language_name, reasoning_name, search_name, select_question, study_questions,
)
from ..data import Coordinate, StudyData
from ..presentation import counts_line, is_visible, question_panel, secondary_text
from ..text import inline_text
from .cell import show_cell, show_comparison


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
    if previous is not None and len(values[previous]) == 2:
        # The static pair always has the first study value on the left.
        st.session_state.pop(AXIS_KEYS[previous][0], None)
    axis = st.session_state["axis"]
    # A bound B picker can retain its value while hidden.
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


def _controls(question: Question):
    values = question.axis_values()
    axes = comparable_axes(values)
    with st.container(key="read-controls"):
        if axes:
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
            reps = st.pills("Repetitions", repetitions, default=[repetitions[0]], selection_mode="multi",
                            key="rep", **BIND)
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


def show(study: StudyData, show_not_sent: bool) -> None:
    st.title("Read")
    questions = study_questions(study)
    question = select_question(questions, "question", bind=True)
    hidden = sum(not is_visible(takes[0], show_not_sent) for takes in study.takes.values())
    counts_line(study, hidden)
    question_panel(question)

    axis, sides, repetitions = _controls(question)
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
            coordinate = question.coordinate(
                queries[values["language"]], routes[values["model"]], values["search"] == "on",
                values["reasoning"], rep,
            )
            with column:
                rows.append(show_cell(study, coordinate, _heading(axis, coordinate), f"{rep}-{side}", show_not_sent))
        if apparatus is not None:
            with apparatus:
                show_comparison(rep, *rows)
