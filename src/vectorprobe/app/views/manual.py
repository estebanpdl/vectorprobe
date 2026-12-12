"""Read GUI observations, including their provenance and available revisions."""

from dataclasses import dataclass

import streamlit as st

from ...reporting.manual_projection import prompt_key
from ..coordinates import Query, Question
from ..data import Take
from ..manual_data import ManualData
from ..presentation import OBSERVER_OUTCOMES, recorded_prompt, secondary_text
from ..question_source import show_drafting_model, show_question_source, utc_time
from ..text import inline_text, neutralize_markdown


CONVERSATION_FIELDS = (
    ("New chat", "new_chat"), ("Temporary chat", "temporary_chat"),
    ("Memory", "memory_personalization"), ("Custom instructions", "custom_instructions"),
)
ACCOUNT_FIELDS = (
    ("Plan", "plan"), ("Signed in", "signed_in"), ("UI language", "ui_language"),
    ("Coarse location", "coarse_location"), ("VPN", "vpn_state"),
)
BIND = {"bind": "query-params"}


@dataclass
class ManualSelection:
    surface: str | None
    coverage: dict[str, str]
    takes: tuple[Take, ...]
    matching_filters: bool
    has_observations: bool


def has_observations(data: ManualData, question: Question) -> bool:
    return any(
        Query(take.cell["language"], take.cell["query_id"]) in question.prompts
        for history in data.history.values()
        for take in history
    )


def _shown_control(label: str, key: str, field: str, takes: tuple[Take, ...]) -> str:
    present = {take.cell[field] for take in takes}
    options = ("All", *(value for value in ("on", "off", "unknown") if value in present))
    return st.segmented_control(label, options, default="All", required=True, key=key, wrap=True, **BIND)


def _matches(take: Take, api_prompts: set[tuple]) -> bool:
    key = prompt_key(take.cell)
    return key[-1] is not None and key in api_prompts


def select(data: ManualData, query: Query, api_prompts: set[tuple]) -> ManualSelection:
    # Keep the newest available revision inspectable when the current one is missing.
    primary = (data.current.get(owner, history[0]) for owner, history in data.history.items())
    takes = tuple(take for take in primary if Query(take.cell["language"], take.cell["query_id"]) == query)
    coverage = {surface: state for (surface, query_id, lang), state in data.coverage.items()
                if (query_id, lang) == (query.query_id, query.language)}
    surfaces = {take.cell["surface"] for take in takes}
    linked = st.query_params.get("surface") or st.session_state.get("surface")
    if linked in coverage:
        surfaces.add(linked)
    if not surfaces:
        return ManualSelection(None, coverage, (), False, False)

    options = sorted(surfaces)
    default_key = f"manual-surface-default-{query.language}-{query.query_id}"
    default = st.session_state.get(default_key)
    if default not in surfaces:
        paired = {take.cell["surface"] for take in takes if take.cell["is_current_revision"]
                  and _matches(take, api_prompts)}
        default = next((surface for surface in options if surface in paired), options[0])
        st.session_state[default_key] = default
    surface_col, search_col, reasoning_col, reps_col = st.columns([2, 3, 3, 2])
    with surface_col:
        surface = st.selectbox("Surface", options, index=options.index(default), key="surface", **BIND)
    scoped = tuple(take for take in takes if take.cell["surface"] == surface)
    if not scoped:
        return ManualSelection(surface, coverage, (), False, False)

    with search_col:
        search = _shown_control("Search shown in UI", "ui-search", "ui_search_shown", scoped)
    with reasoning_col:
        reasoning = _shown_control("Reasoning shown in UI", "ui-reasoning", "ui_reasoning_shown", scoped)
    matching = [take for take in scoped if
                (search == "All" or take.cell["ui_search_shown"] == search)
                and (reasoning == "All" or take.cell["ui_reasoning_shown"] == reasoning)]
    if not matching:
        return ManualSelection(surface, coverage, (), False, True)

    matching.sort(key=lambda take: (take.cell["repetition"], take.cell["observation_id"]))
    repetitions = sorted({take.cell["repetition"] for take in matching})
    with reps_col:
        default = repetitions[:1]
        previous = st.session_state.get("mrep")
        if previous and not set(previous).intersection(repetitions):
            st.session_state["mrep"] = default
            default = None
        selected = st.pills("Manual repetitions", repetitions, default=default,
                            selection_mode="multi", key="mrep", wrap=True, **BIND)
    return ManualSelection(surface, coverage, tuple(take for take in matching if take.cell["repetition"] in selected),
                           True, True)


def _revision_key(take: Take) -> str:
    return f"manual-revision-{take.cell['observation_id']}"


def displayed_revision(data: ManualData, take: Take) -> Take:
    selected = st.session_state.get(_revision_key(take))
    return next((revision for revision in data.history[take.cell["observation_id"]]
                 if revision.cell["observation_revision_id"] == selected), take)


def _revision_picker(data: ManualData, take: Take) -> None:
    row = take.cell
    history = data.history[row["observation_id"]]
    if len(history) < 2:
        return
    labels = {}
    for revision in history:
        meta = revision.cell
        state = "current" if meta["is_current_revision"] else "superseded"
        label = f"Rev {meta['revision_number']:,} · {state}"
        if any(meta[field] != row[field] for field in ("surface", "language", "query_id")):
            label += f" · {meta['surface']} · {meta['language'].upper()} {meta['query_id']}"
        labels[meta["observation_revision_id"]] = inline_text(label)
    with st.container(horizontal=True, gap="xsmall", vertical_alignment="center"):
        st.markdown(":small[Revision]")
        st.pills("Revision", labels, default=row["observation_revision_id"], required=True,
                 format_func=labels.__getitem__, key=_revision_key(take), wrap=True, persist_state="session",
                 label_visibility="collapsed")


def _evidence(files: list[dict]) -> None:
    if not files:
        secondary_text("No evidence files.")
        return
    noun = "file" if len(files) == 1 else "files"
    st.markdown(f"Evidence · {len(files):,} {noun}")
    st.text("\n".join(f"{file['path']} · {file['availability']}" for file in files))


def _details(row: dict, files: list[dict]) -> None:
    with st.expander("Observation details"):
        st.text(f"Observed · {utc_time(row['observed_at'])} · entered with offset {row['observed_at_offset']}")
        st.text(f"Observer · {row['observer']}")
        context = row.get("account_context") or {}
        st.text(" · ".join(f"{label} {context.get(field) or 'unknown'}" for label, field in ACCOUNT_FIELDS))
        if (notes := row.get("notes")) is not None:
            st.markdown("Investigator note")
            with st.container(key=f"manual-note-{row['observation_revision_id']}"):
                st.code(notes, language=None, wrap_lines=True)
        st.text(f"Revision {row['revision_number']:,} of {row['current_revision_number']:,}")
        st.text(f"Observation ID · {row['observation_id']}")
        st.text(f"Revision ID · {row['observation_revision_id']}")
        st.text(f"Imported · {utc_time(row['imported_at'])} · {row['input_format']}")
        st.text(f"Source row · {row['source_row']:,}")
        for file in files:
            st.text(f"{file['path']} · SHA-256 {file['sha256']}\nStored path · {file['stored_path']}")


def _sources(sources: tuple[dict, ...]) -> None:
    if not sources:
        secondary_text("No sources recorded.")
        return
    lines = []
    for source in sources:
        parts = (source.get(field) for field in ("label", "url", "kind"))
        lines.append(" · ".join((f"{source['rank']:,}", *(part for part in parts if part is not None))))
    with st.expander(f"Sources as shown · {len(sources):,}"):
        # The native text element strips its outer whitespace.
        literal = "\n".join(lines)
        st.text(literal if literal == literal.rstrip() else literal + "\u200b")
        secondary_text("Labels and kinds as shown in the browser. They aren't API citation kinds.")


def _card(data: ManualData, take: Take, shown: Take, shown_prompt: str | None) -> None:
    row = shown.cell
    key = row["observation_revision_id"]
    files = row.get("evidence_files") or []
    outcome = OBSERVER_OUTCOMES[row["observer_outcome"]]
    with st.container(key=f"manual-card-{key}", gap="xsmall"):
        if row["observation_id"] not in data.current:
            st.markdown(f"Revision {row['revision_number']:,} of {row['current_revision_number']:,}. "
                        "The current revision isn't in these exports.")
        elif not row["is_current_revision"]:
            st.markdown(f"Superseded by revision {row['current_revision_number']:,}. Shown for audit.")
        st.markdown(f"#### Repetition {row['repetition']:,}")
        badge, identity = st.columns([1, 6], gap="xsmall", vertical_alignment="center")
        badge.badge("Manual", color="blue")
        with identity:
            model = inline_text(row["model_label"]) if row.get("model_label") is not None else "Model label not shown"
            secondary_text(f"{model} · UI search {row['ui_search_shown']} · UI reasoning {row['ui_reasoning_shown']}")
            instructions = [f"Planned {label} {inline_text(row[field])}"
                            for label, field in (("search", "planned_search"), ("reasoning", "planned_reasoning"))
                            if row.get(field) is not None]
            if instructions:
                secondary_text(" · ".join(instructions))
        secondary_text(" · ".join(f"{label} {row[field]}" for label, field in CONVERSATION_FIELDS))
        show_drafting_model(row, secondary_text, manual=True)
        _revision_picker(data, take)
        st.markdown(f"Observer outcome · {outcome}")
        recorded_prompt(row.get("prompt"), shown_prompt)
        if (answer := row.get("answer_text")) is not None:
            with st.container(border=True, key=f"answer-manual-{key}"):
                st.markdown(neutralize_markdown(answer))
        else:
            with st.container(border=True, key=f"gap-manual-{key}"):
                st.markdown(f"**{outcome} (observer)**")
                secondary_text("No answer text was recorded.")
        if (message := row.get("ui_message")) is not None:
            st.markdown("UI message · verbatim")
            st.code(message, language=None, wrap_lines=True)
        else:
            secondary_text("No UI message recorded.")
        _sources(data.sources.get(key, ()))
        _evidence(files)
        show_question_source(row, secondary_text, key=f"manual-{key}", manual=True)
        _details(row, files)


def show(
    data: ManualData, selection: ManualSelection, api_prompts: set[tuple], *, panel_prompt: str | None,
) -> tuple[Take, ...]:
    if selection.surface is not None:
        with st.container(key="read-manual-surface-heading"):
            st.markdown(f"### {inline_text(selection.surface)}")
    if not selection.has_observations:
        st.info("No manual observation for this prompt.")
        for surface, state in sorted(selection.coverage.items()):
            secondary_text(f"{inline_text(surface)} · {state}")
    elif not selection.matching_filters:
        st.info("No manual observation matches these UI filters.")
    elif not selection.takes:
        st.info("Choose at least one manual repetition to read.")
    shown = tuple((take, displayed_revision(data, take)) for take in selection.takes)
    unpaired = []
    for take, revision in shown:
        # Recheck the displayed revision because an audit can change the prompt or coordinate.
        if api_prompts and not _matches(revision, api_prompts):
            unpaired.append((take, revision))
        else:
            _card(data, take, revision, panel_prompt)
    if unpaired:
        if len(unpaired) == len(shown):
            secondary_text("No paired manual observation for this prompt.")
        noun = "observation" if len(unpaired) == 1 else "observations"
        with st.expander(f"Not paired · {len(unpaired):,} {noun} recorded with a different prompt text",
                         expanded=any(take is not revision for take, revision in unpaired)):
            for take, revision in unpaired:
                st.markdown("Prompt differs from the API prompt for this query.")
                prompt = revision.cell["prompt"]
                recorded_prompt(prompt)
                _card(data, take, revision, prompt)
    return tuple(revision for _, revision in shown)
