"""Shared counts, question context and outcome labels for the reader."""

from collections import Counter
from collections.abc import Iterable
from typing import NamedTuple

import streamlit as st

from .coordinates import Question, language_name
from .data import StudyData, Take
from .question_source import panel_source_cues
from .text import inline_text, neutralize_markdown


class Outcome(NamedTuple):
    glyph: str
    label: str
    color: str | None
    severity: int
    fill: bool = True


OUTCOMES = {
    "answered": Outcome("●", "Answer returned", "green", 0, fill=False),
    "rejected": Outcome("R", "Rejected", "red", 3),
    "held": Outcome("H", "Held in campaign", "orange", 1),
    "incomplete": Outcome("◐", "Incomplete", "orange", 2),
    "received_error": Outcome("✕", "Error", "red", 3),
    "unverified": Outcome("?", "Not sent · unverified", "gray", 1),
    "unsupported": Outcome("–", "Not sent · unsupported", "gray", 1),
    "skipped": Outcome("–", "Skipped by study", "gray", 1),
}
OTHER_OUTCOME = Outcome("○", "Other outcome", "gray", 1)
OBSERVER_OUTCOMES = {"answer": "Answer", "refusal": "Refusal", "no_answer": "No answer"}
NOT_SENT = {"unverified", "unsupported", "skipped"}
COUNT_LABELS = {
    "answered": "answered",
    "rejected": "rejected",
    "held": "held",
    "incomplete": "incomplete",
    "received_error": "errors",
    "unverified": "not sent (unverified)",
    "unsupported": "not sent (unsupported)",
    "skipped": "skipped by study",
}
SOURCE_CAVEAT = ("Citation evidence varies by provider, so cited shares cannot be compared across providers. "
                 "Gemini grounding URLs are redirects.")
SOURCE_MARKS = {"cited": "● Cited", "search_result": "○ Returned", "media": "▧ Media", "unknown": "? Unknown"}
MATRIX_ROW_HEIGHT = 35
MATRIX_ROUTE_WIDTH = 340
MATRIX_CONDITION_WIDTH = 68


def outcome_key(cell: dict) -> str:
    """Keep ambiguous errors and historical exclusions distinct from a campaign hold."""
    status = cell["status"]
    if status == "unsupported" and cell.get("held_control") and cell.get("held_by_attempt_id"):
        return "held"
    if status == "received_error" and cell.get("rejected_control"):
        return "rejected"
    return status


def outcome_mark(outcome: Outcome) -> str:
    """Render the glyph in its outcome colour beside a label."""
    return f":{outcome.color}[{outcome.glyph}]" if outcome.color else outcome.glyph


def secondary_text(body: str) -> None:
    """Render an inline note using the active theme's muted text color."""
    st.markdown(f":small[:gray[{body}]]")


def metrics_line(parts: Iterable[str], *, key: str) -> None:
    with st.container(key=key):
        st.markdown(" · ".join(part.replace(" ", "\u00a0") for part in parts))


def counts_line(study: StudyData | None, hidden: int = 0, *, key: str = "study-counts") -> None:
    counts = Counter(outcome_key(takes[0].cell) for takes in study.takes.values()) if study is not None else None
    total = f"{len(study.takes):,}" if study is not None else "—"
    extra = f"{sum(len(takes) - 1 for takes in study.takes.values()):,}" if study is not None else "—"
    parts = [f"{total} cells"]
    for status, label in COUNT_LABELS.items():
        if status in {"skipped", "held", "rejected"} and not (counts and counts[status]):
            continue
        if counts and (counts["held"] or counts["rejected"]) and not counts[status]:
            continue
        count = f"{counts[status]:,}" if counts is not None else "—"
        if status == "received_error" and count == "1":
            label = "error"
        parts.append(f"{count} {label}")
    if counts is not None:
        other = sum(count for status, count in counts.items() if status not in COUNT_LABELS)
        if other:
            parts.append(f"{other:,} other outcomes")
    parts.append(f"{extra} other takes")
    has_manual = study is not None and bool(study.manual.history or study.manual.coverage)
    if has_manual:
        manual = study.manual
        surfaces = {surface for surface, _, _ in manual.coverage}
        surfaces.update(take.cell["surface"] for history in manual.history.values() for take in history)
        current = len(manual.current)
        earlier = sum(map(len, manual.history.values())) - current
        manual_parts = ["Manual", f"{current:,} current observations", f"{len(surfaces):,} surfaces"]
        if earlier:
            manual_parts.append(f"{earlier:,} earlier revisions")
        with st.container(gap="xsmall"):
            if study.takes:
                metrics_line(("API", *parts), key=key)
            metrics_line(manual_parts, key=f"{key}-manual")
    else:
        metrics_line(parts, key=key)
    if hidden:
        noun = "cell" if hidden == 1 else "cells"
        secondary_text(f"{hidden:,} {noun} hidden by this filter.")


def question_panel(question: Question, *, study: StudyData | None = None) -> None:
    cues = panel_source_cues(study, question) if study is not None else {}
    with st.container(border=True, key="study-question"):
        labels = ["**Study question**", *(inline_text(value) for value in (question.narrative, question.variant) if value)]
        st.markdown(" · ".join(labels))
        prompts = list(question.prompts.items())
        for start in range(0, len(prompts), 2):
            columns = st.columns(2) if len(prompts) > 1 else [st.container()]
            for column, (query, prompt) in zip(columns, prompts[start:start + 2]):
                with column:
                    language = inline_text(language_name(query.language))
                    heading = f"**{language}** · {inline_text(query.query_id)}{cues.get(query, '')}"
                    text = neutralize_markdown(prompt) if prompt else "Prompt text was not exported."
                    st.markdown(f"{heading}\n\n{text}")


def recorded_prompt(prompt: str | None, shown_prompt: str | None = None) -> None:
    if prompt and prompt != shown_prompt:
        st.markdown(f"**Recorded prompt**\n\n{neutralize_markdown(prompt)}")


def is_visible(default_take: Take, show_not_sent: bool) -> bool:
    return show_not_sent or default_take.cell["status"] not in NOT_SENT


def schema_label(study: StudyData) -> str:
    versions = {
        take.cell["schema_version"]
        for index in (study.takes, study.manual.history)
        for group in index.values()
        for take in group
    }
    if not versions:
        return "Manual coverage"
    if len(versions) == 1:
        return f"Schema {min(versions)}"
    first, last = min(versions), max(versions)
    if len(versions) == last - first + 1:
        return f"Schemas {first}–{last}"
    return "Schemas " + ", ".join(map(str, sorted(versions)))
