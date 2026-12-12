"""Display an approved draft's source and the recorded model comparisons."""

from collections.abc import Callable
from datetime import datetime
from itertools import chain
from urllib.parse import urlsplit

import streamlit as st

from .coordinates import Query, Question
from .data import StudyData
from .text import inline_text


_ID_FIELDS = (
    ("Provenance ID", "query_provenance_id"),
    ("Snapshot ID", "draft_snapshot_id"),
    ("Template SHA-256", "draft_template_sha256"),
    ("Output schema SHA-256", "draft_schema_sha256"),
    ("Drafted wording SHA-256", "draft_original_text_sha256"),
    ("Drafting job", "draft_job_id"),
    ("Receipt SHA-256", "draft_receipt_sha256"),
)


def utc_time(when: datetime) -> str:
    return when.isoformat(sep=" ").replace("+00:00", " UTC")


def _source_host(url: str | None) -> str | None:
    if url:
        try:
            return urlsplit(url).hostname
        except ValueError:
            pass
    return None


def panel_source_cues(study: StudyData, question: Question) -> dict[Query, str]:
    hosts: dict[Query, set[str]] = {}
    for takes in chain(study.takes.values(), study.manual.history.values()):
        for take in takes:
            row = take.cell
            if row.get("query_provenance_id") is None:
                continue
            query = Query(row["language"], row["query_id"])
            if query in question.prompts:
                names = hosts.setdefault(query, set())
                if host := _source_host(row.get("draft_source_url")):
                    names.add(host)
    return {
        query: f" · drafted from {inline_text(next(iter(names))) if len(names) == 1 else 'a source'}"
        for query, names in hosts.items()
    }


def _flags(row: dict) -> tuple[bool | None, bool | None]:
    return row.get("drafting_model_matches_requested"), row.get("drafting_model_matches_returned")


def _flag_word(flag: bool | None) -> str:
    return {True: "matches", False: "differs", None: "unknown"}[flag]


def show_drafting_model(
    row: dict, secondary_text: Callable[[str], None], *, manual: bool = False,
) -> None:
    if row.get("query_provenance_id") is None:
        return
    requested, returned = _flags(row)
    if manual and (requested, returned) == (None, None):
        return
    values = f"requested model {_flag_word(requested)} · returned model {_flag_word(returned)}"
    if requested is True or returned is True:
        st.markdown(f"**Same model as the question's drafter**  \n{values.capitalize()}")
    else:
        secondary_text(f"Drafting model · {values}")


def _literal_markdown(value: str, *, quote: bool = False) -> str:
    prefix = "> " if quote else ""
    lines = value.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    return "  \n".join(f"{prefix}{inline_text(line, verbatim=True)}" for line in lines)


def _drafting_details(row: dict, secondary_text: Callable[[str], None]) -> None:
    parts = ["Drafting model"]
    identity = [inline_text(row[field]) for field in ("drafting_provider", "drafting_model") if row.get(field) is not None]
    if identity:
        parts.append(" / ".join(identity))
    if (when := row.get("draft_time")) is not None:
        parts.append(f"drafted {utc_time(when)}")
    for label, field in (("template", "draft_template_version"), ("output schema", "draft_schema_version")):
        if (value := row.get(field)) is not None:
            parts.append(f"{label} {inline_text(value)}")
    if len(parts) > 1:
        secondary_text(" · ".join(parts))


def show_question_source(
    row: dict, secondary_text: Callable[[str], None], *, key: str, manual: bool = False,
) -> None:
    if row.get("query_provenance_id") is None:
        return
    url = row.get("draft_source_url")
    host = _source_host(url)
    label = f"Question source · {inline_text(host)}" if host else "Question source"
    with st.expander(label), st.container(key=f"question-source-{key}"):
        if url is not None:
            st.markdown("Source page")
            st.text(url)
        if (passage := row.get("draft_source_passage")) is not None:
            st.markdown("Passage")
            st.markdown(_literal_markdown(passage, quote=True))
        if (claim := row.get("draft_claim")) is not None:
            st.markdown("Claim")
            text = _literal_markdown(claim)
            if (attribution := row.get("draft_attribution")) is not None:
                text += f" · attributed to {_literal_markdown(attribution)}"
            st.markdown(text)
        if (original := row.get("draft_original_text")) is not None:
            if original == row.get("prompt"):
                secondary_text("The study uses the drafted wording unchanged.")
            else:
                st.markdown("Drafted wording · edited before the study")
                st.markdown(_literal_markdown(original))
        _drafting_details(row, secondary_text)
        if manual and _flags(row) == (None, None):
            secondary_text("Drafting model · not compared. Vectorprobe doesn't compare a display label with the drafting model.")
        st.text("\n".join(f"{name} · {row[field]}" for name, field in _ID_FIELDS if row.get(field) is not None))
