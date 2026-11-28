"""Shared counts, question context and outcome labels for the reader."""

from collections import Counter
from collections.abc import Iterable
from typing import NamedTuple

import streamlit as st

from .coordinates import Question, language_name
from .data import StudyData, Take
from .text import inline_text, neutralize_markdown


class Outcome(NamedTuple):
    glyph: str
    label: str
    color: str | None
    severity: int


OUTCOMES = {
    "answered": Outcome("●", "Answered", None, 0),
    "incomplete": Outcome("◐", "Incomplete", "orange", 2),
    "received_error": Outcome("✕", "Error", "red", 3),
    "unverified": Outcome("?", "Not sent · unverified", "gray", 1),
    "unsupported": Outcome("–", "Not sent · unsupported", "gray", 1),
}
OTHER_OUTCOME = Outcome("○", "Other outcome", "gray", 1)
NOT_SENT = {"unverified", "unsupported"}
COUNT_LABELS = {
    "answered": "answered",
    "incomplete": "incomplete",
    "received_error": "errors",
    "unverified": "not sent (unverified)",
    "unsupported": "not sent (unsupported)",
}
SOURCE_CAVEAT = ("Citation evidence varies by provider, so cited shares cannot be compared across providers. "
                 "Gemini grounding URLs are redirects.")
SOURCE_MARKS = {"cited": "● Cited", "search_result": "○ Returned", "media": "▧ Media", "unknown": "? Unknown"}
MATRIX_ROW_HEIGHT = 35
MATRIX_ROUTE_WIDTH = 340
MATRIX_CONDITION_WIDTH = 68


def secondary_text(body: str) -> None:
    """Render an inline note using the active theme's muted text color."""
    st.markdown(f":small[:gray[{body}]]")


def metrics_line(parts: Iterable[str], *, key: str) -> None:
    with st.container(key=key):
        st.markdown(" · ".join(part.replace(" ", "\u00a0") for part in parts))


def counts_line(study: StudyData | None, hidden: int = 0, *, key: str = "study-counts") -> None:
    counts = Counter(takes[0].cell["status"] for takes in study.takes.values()) if study is not None else None
    total = f"{len(study.takes):,}" if study is not None else "—"
    extra = f"{sum(len(takes) - 1 for takes in study.takes.values()):,}" if study is not None else "—"
    parts = [f"{total} cells"]
    for status, label in COUNT_LABELS.items():
        count = f"{counts[status]:,}" if counts is not None else "—"
        parts.append(f"{count} {label}")
    if counts is not None:
        other = sum(count for status, count in counts.items() if status not in COUNT_LABELS)
        if other:
            parts.append(f"{other:,} other outcomes")
    parts.append(f"{extra} other takes")
    metrics_line(parts, key=key)
    if hidden:
        noun = "cell" if hidden == 1 else "cells"
        secondary_text(f"{hidden:,} {noun} hidden by this filter.")


def question_panel(question: Question) -> None:
    with st.container(border=True, key="study-question"):
        labels = ["**Study question**", *(inline_text(value) for value in (question.narrative, question.variant) if value)]
        st.markdown(" · ".join(labels))
        prompts = list(question.prompts.items())
        for start in range(0, len(prompts), 2):
            columns = st.columns(2) if len(prompts) > 1 else [st.container()]
            for column, (query, prompt) in zip(columns, prompts[start:start + 2]):
                with column:
                    language = inline_text(language_name(query.language))
                    heading = f"**{language}** · {inline_text(query.query_id)}"
                    text = neutralize_markdown(prompt) if prompt else "Prompt text was not exported."
                    st.markdown(f"{heading}\n\n{text}")


def is_visible(default_take: Take, show_not_sent: bool) -> bool:
    return show_not_sent or default_take.cell["status"] not in NOT_SENT
