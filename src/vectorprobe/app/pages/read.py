"""Compare two answers with the other study conditions held fixed."""

import streamlit as st

from ..coordinates import ModelRoute, language_name, reasoning_name, search_name, select_question, study_questions
from ..data import StudyData
from ..presentation import counts_line, is_visible, question_panel
from .cell import show_cell, show_comparison


AXES = ("language", "search", "reasoning", "model")
REASONING_ARMS = ("off", "on")
BIND = {"bind": "query-params"}


def _default_cell(study, question):
    def score(key):
        answered = study.takes[key][0].cell["status"] == "answered"
        peers = (question.coordinate(query, ModelRoute.from_coordinate(key), key.search_requested,
                                     key.reasoning_arm, key.repetition)
                 for query in question.prompts if query.language != key.language)
        paired = any(study.takes.get(peer) and study.takes[peer][0].cell["status"] == "answered"
                     for peer in peers)
        return answered and paired, answered, key.language == "en", -key.repetition

    return max(question.coordinates, key=score)


def _controls(question, anchor):
    languages = {query.language: query for query in question.prompts}
    routes = {route.id(): route for route in question.routes()}
    reasoning = REASONING_ARMS + tuple(sorted({coord.reasoning_arm for coord in question.coordinates}
                                               - set(REASONING_ARMS)))
    axes = tuple(axis for axis in AXES if (axis != "language" or len(languages) > 1)
                 and (axis != "model" or len(routes) > 1))
    default_axis = "language" if "language" in axes else "search"
    default_model = ModelRoute.from_coordinate(anchor).id()
    model_ids = tuple(routes)
    with st.container(key="read-controls"):
        axis_col, rep_col = st.columns([2, 1])
        with axis_col:
            axis = st.segmented_control("Compare", axes, default=default_axis, required=True, key="axis", **BIND)
        with rep_col:
            reps = st.pills("Repetitions", question.repetitions(), default=[anchor.repetition], selection_mode="multi",
                            key="rep", **BIND)
        if axis == "model":
            with st.container(key="model-route-selectors"):
                model_col, vs_col = st.columns(2)
            language_col, search_col, reasoning_col = st.columns(3)
        else:
            model_col, language_col, search_col, reasoning_col = st.columns([2, 1, 1, 1])
            vs_col = None
        with model_col:
            model = st.selectbox("Model route", model_ids, index=model_ids.index(default_model), key="model", **BIND)
        vs = model
        if vs_col is not None:
            with vs_col:
                alternatives = tuple(other for other in model_ids if other != model)
                vs = st.selectbox("Compare with", alternatives, key="vs", **BIND)
        with language_col:
            lang = st.segmented_control("Language", tuple(languages), default=anchor.language, required=True,
                                        key="lang", **BIND)
            other_lang = lang
            if axis == "language":
                alternatives = tuple(other for other in languages if other != lang)
                other_lang = alternatives[0]
                if len(alternatives) > 1:
                    other_lang = st.selectbox("Compare language", alternatives, key="vs-lang")
        with search_col:
            search = st.segmented_control("Search", ("off", "on"), default=search_name(anchor.search_requested),
                                          required=True, key="search", **BIND)
        with reasoning_col:
            arm = st.segmented_control("Reasoning", reasoning, default=anchor.reasoning_arm, required=True,
                                       key="reasoning", **BIND)

    other_search = ("off" if search == "on" else "on") if axis == "search" else search
    other_arm = next(value for value in reasoning if value != arm) if axis == "reasoning" else arm
    if axis == "reasoning" and len(reasoning) > 2:
        # Keep non-binary export labels inspectable without inferring their meaning.
        other_arm = st.selectbox("Compare reasoning arm", [value for value in reasoning if value != arm],
                                 key="vs-reasoning")
    headings = {
        "language": (language_name(lang), language_name(other_lang)),
        "search": (f"Search {search}", f"Search {other_search}"),
        "reasoning": (f"Reasoning {reasoning_name(arm)}", f"Reasoning {reasoning_name(other_arm)}"),
        "model": (routes[model].model, routes[vs].model),
    }[axis]
    conditions = ((languages[lang], routes[model], search == "on", arm),
                  (languages[other_lang], routes[vs], other_search == "on", other_arm))
    return headings, conditions, reps


def show(study: StudyData, show_not_sent: bool, show_media: bool) -> None:
    st.title("Read")
    questions = study_questions(study)
    question = select_question(questions, "question", bind=True)
    hidden = sum(not is_visible(takes[0], show_not_sent) for takes in study.takes.values())
    counts_line(study, hidden)
    question_panel(question)

    headings, conditions, repetitions = _controls(question, _default_cell(study, question))
    if not repetitions:
        st.info("Choose at least one repetition to read.")
        return
    for rep in sorted(repetitions):
        apparatus = st.container(border=True, key=f"comparison-{rep}")
        rows = []
        for side, (column, title, values) in enumerate(zip(st.columns(2, gap="large"), headings, conditions)):
            coordinate = question.coordinate(*values, rep)
            with column:
                rows.append(show_cell(study, coordinate, title, f"{rep}-{side}", show_not_sent, show_media))
        with apparatus:
            show_comparison(rep, *rows)
