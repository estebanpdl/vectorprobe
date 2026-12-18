"""Render one selected take and the evidence attached to it."""

from collections import Counter
from collections.abc import Sequence
from decimal import Decimal
import json
from pathlib import PurePosixPath
import re

import streamlit as st

from ..coordinates import ModelRoute, take_picker_key
from ..data import Coordinate, StudyData, Take
from ..presentation import (
    NOT_SENT, OTHER_OUTCOME, OUTCOMES, SOURCE_CAVEAT, SOURCE_MARKS, is_visible, outcome_key, outcome_mark,
    recorded_prompt, secondary_text,
)
from ..question_source import show_question_source
from ..text import inline_text, neutralize_markdown
from . import search_raw


GAP_COPY = {
    "incomplete": "The response contained search results but no final answer.",
    "unverified": "This cell was admitted to the study and was never sent.",
    "unsupported": "This cell was admitted to the study and was never sent.",
    "skipped": "The study explicitly excluded this cell from dispatch.",
}
ERROR_SOURCE_FIELDS = (
    "http_status", "provider_error_type", "provider_error_code", "upstream_error_code", "upstream_provider",
)
_HTTP_URL = re.compile(r"https?://[^\s<>\x00-\x1f\x7f]+", re.IGNORECASE)

_error_message = st.components.v2.component(
    "provider_error_message",
    html='<pre data-testid="provider-error-message"></pre>',
    css="""
pre {
    margin: 0;
    font: inherit;
    white-space: break-spaces;
    overflow-wrap: anywhere;
}
""",
    js="""
export default function ({ parentElement, data }) {
    parentElement.querySelector("pre").textContent = data.message;
}
""",
)


def _sent_controls(cell: dict) -> dict:
    sent = cell.get("reasoning_controls_sent") or {}
    if isinstance(sent, str):
        try:
            sent = json.loads(sent)
        except ValueError:
            return {}
    return sent if isinstance(sent, dict) else {}


def provider_default_note(cell: dict) -> str | None:
    if cell.get("reasoning_condition") != "provider_default":
        return None
    sent = _sent_controls(cell)
    effort = sent.get("completion_args.reasoning_effort") or sent.get("effort")
    return f"† Reasoning: provider default (effort {effort} sent)" if effort else "† Reasoning: provider default"


def _reasoning(cell, key):
    text = cell.get("reasoning_text")
    opaque = cell.get("has_opaque_content")
    if not text:
        secondary_text("Provider reasoning: opaque only" if opaque else "No provider reasoning in the export")
        return
    # Older exports stored between-tool updates as summaries.
    updates = (cell.get("reasoning_kind") == "between_tools"
               or _sent_controls(cell).get("thinking.type") == "between_tools")
    title = "Updates between tool calls · reasoning off" if updates else "Provider reasoning"
    label = f"{title} · {len(text.split()):,} words · not part of the answer"
    if opaque:
        label += " · opaque blocks"
    with st.expander(label), st.container(key=f"answer-reasoning-{key}"):
        st.markdown(neutralize_markdown(text))


def _search_link(url: str, *, label: str | None = None) -> str:
    if _HTTP_URL.fullmatch(url) is None:
        # Keep malformed multiline values inside a single Markdown list item.
        return inline_text(url.replace("\r\n", " ").replace("\r", " ").replace("\n", " "), verbatim=True)
    literal = inline_text(label or url, verbatim=True)
    destination = url.replace("\\", "\\\\").replace("&", r"\&")
    return f"[{literal}](<{destination}>)"


def _show_queries(queries: Sequence[str]) -> None:
    if not queries:
        return
    # Keep Streamlit's list indentation handling outside the continued code span.
    hard_break = "\\\n  &#8203;"
    items = []
    for query in queries:
        lines = re.split(r"\r\n?|\n", query)
        items.append("- " + hard_break.join(inline_text(line, verbatim=True) for line in lines))
    st.markdown("\n".join(items))


def _search_queries(cell, key):
    queries = []
    links = []
    for record in cell.get("search_queries") or ():
        if not isinstance(record, dict):
            continue
        text = record.get("query")
        if isinstance(text, str):
            queries.append(text)
        url = record.get("url")
        if isinstance(url, str) and url.strip():
            links.append(url)
    if queries:
        with st.container(key=f"search-queries-{key}"):
            st.markdown("**Searched for**")
            _show_queries(queries)
            if links:
                st.markdown("**Search links**")
                st.markdown("\n".join(f"- {_search_link(url)}" for url in links))


def _raw_search_data(cell, key):
    if cell["schema_version"] < 14 or not cell["search_requested"]:
        return
    raw = cell.get("search_raw")
    if raw is None:
        if cell["status"] == "answered":
            secondary_text("No raw search data was recorded for this answer.")
        return

    nodes = search_raw.build_nodes(raw)
    if nodes is None:
        with st.expander("Raw search data", expanded=False):
            st.code(raw, language=None, wrap_lines=True)
        return
    unit = "path" if len(nodes) == 1 else "paths"
    with st.expander(f"Raw search data · {len(nodes):,} {unit}", expanded=False):
        search_raw.show(nodes, key=f"search-raw-{key}")


def _footnote(source):
    domain, title = source.get("domain"), source.get("title")
    parts = [f"● {source['rank']:,}", domain or "—"]
    if not title or title != domain:
        parts.append(title or "—")
    return " · ".join(parts)


def _sources(sources, key):
    if not sources:
        secondary_text("No source URLs were exported for this take.")
        return
    cited = sorted((source for source in sources if source["kind"] == "cited"), key=lambda source: source["rank"])
    if cited:
        with st.container(key=f"source-footnotes-{key}"):
            secondary_text("Cited sources")
            st.text("\n".join(map(_footnote, cited)))

    ordered = sorted(sources, key=lambda source: (source["kind"] != "cited", source["rank"]))
    rows = [{
        "Rank": source["rank"],
        "Evidence": SOURCE_MARKS.get(source["kind"], SOURCE_MARKS["unknown"]),
        "Domain": source.get("domain"),
        "URL": source["url"],
        "Title": source.get("title") or "",
    } for source in ordered]
    counts = Counter(row["Evidence"] for row in rows)
    label = [f"Sources · {len(rows):,}"]
    for mark in SOURCE_MARKS.values():
        if counts[mark]:
            glyph, name = mark.split(" ", 1)
            label.append(f"{glyph} {counts[mark]:,} {name.lower()}")
    with st.expander(" · ".join(label)):
        secondary_text(SOURCE_CAVEAT)
        st.dataframe(
            rows, hide_index=True, alt="Source URLs and evidence for this take",
            column_config={column: st.column_config.TextColumn(column) for column in ("Domain", "URL", "Title")},
        )


def _details(cell):
    with st.expander("Cell details"):
        cost = cell.get("cost_usd")
        kind = cell.get("cost_kind") or "unknown"
        if kind != "unknown" and cost is not None:
            st.text(f"Cost · {Decimal(str(cost)):.4g} USD · {kind}")
        else:
            st.text("Cost unknown")
        for label, field in (("Job", "job_id"), ("Attempt", "attempt_id"), ("Held by attempt", "held_by_attempt_id"),
                             ("Finished", "ended_at"),
                             ("Output tokens", "output_tokens")):
            value = cell.get(field)
            if value is not None:
                st.text(f"{label} · {value:,}" if isinstance(value, int) else f"{label} · {value}")


def _error_field_sources(cell, message_field):
    evidence = cell.get("provider_error_evidence") or {}
    lines = []
    for field in (*ERROR_SOURCE_FIELDS, message_field):
        value = cell.get(field)
        if value is None:
            continue
        parts = [field]
        if path := evidence.get(field, {}).get("path"):
            parts.append(path)
        if field != message_field:
            parts.append(str(value))
        lines.append(" · ".join(parts))
    if lines:
        with st.expander("Error field sources"), st.container(gap="xsmall"):
            for line in lines:
                st.text(line)


def show_error(cell: dict, *, key: str) -> None:
    if outcome_key(cell) == "rejected":
        secondary_text("The provider rejected a request parameter.")
        st.text(f"Control · {cell['rejected_control']}")
        if attempt := cell.get("attempt_id"):
            st.text(f"Rejected attempt · {attempt[:12]}")
    else:
        secondary_text("The provider returned an error.")
    http_status = cell.get("http_status")
    diagnostics = [f"HTTP {http_status}"] if http_status is not None else []
    if (error_type := cell.get("provider_error_type")) is not None:
        diagnostics.append(str(error_type))
    # A numeric code can repeat the HTTP status. Both fields remain visible in the sources.
    if (code := cell.get("provider_error_code")) is not None and code != http_status:
        diagnostics.append(str(code))
    provider = cell.get("upstream_provider")
    if (upstream_code := cell.get("upstream_error_code")) is not None:
        diagnostics.append(f"{upstream_code} ({provider})" if provider else str(upstream_code))
    elif provider is not None:
        diagnostics.append(f"upstream provider {provider}")
    if diagnostics:
        st.text(" · ".join(diagnostics))
    if (attempts := cell.get("attempt_count")) is not None:
        st.text(f"Attempts · {attempts:,}")
    message_field = "provider_error_message" if cell.get("provider_error_message") is not None else "error_message"
    if (message := cell.get(message_field)) is not None:
        # Streamlit's native text element trims indentation and trailing newlines.
        _error_message(data={"message": message}, key=f"provider-error-message-{key}")
    _error_field_sources(cell, message_field)


def _gap(cell, label, key):
    st.markdown(f"**{label}**")
    status = cell["status"]
    if status == "received_error":
        show_error(cell, key=key)
        return
    if outcome_key(cell) == "held":
        secondary_text("A matching request was rejected earlier in this campaign. This repeat was never sent.")
        st.text(f"Control · {cell['held_control']}")
        st.text(f"Rejected attempt · {cell['held_by_attempt_id'][:12]}")
        st.text("Attempts · 0")
        return
    if status in GAP_COPY:
        secondary_text(GAP_COPY[status])
    if status in NOT_SENT:
        if (attempts := cell.get("attempt_count")) is not None:
            st.text(f"Attempts · {attempts:,}")
    for message in dict.fromkeys((cell.get("reason"), cell.get("error_message"))):
        if message:
            st.text(message)


def _campaign_name(study_id, campaign):
    stem = PurePosixPath(campaign).name
    return stem.removeprefix(f"{study_id}-") if study_id else stem


def _select_take(study_id, coordinate, takes):
    if len(takes) == 1:
        return takes[0]
    names = [_campaign_name(study_id, take.campaign) for take in takes]
    name_counts = Counter(names)
    names = [take.campaign if name_counts[name] > 1 else name for take, name in zip(takes, names)]
    name_counts = Counter(names)
    labels = []
    for index, (take, name) in enumerate(zip(takes, names), 1):
        if name_counts[name] > 1:
            name += f" · {index}"
        outcome = OUTCOMES.get(outcome_key(take.cell), OTHER_OUTCOME)
        labels.append(f"{outcome_mark(outcome)} {inline_text(name)}")
    help_text = "\n\n".join(f"Take {i} · {inline_text(take.campaign)}" for i, take in enumerate(takes, 1))
    index = st.pills("Take", range(len(takes)), default=0, required=True, format_func=labels.__getitem__,
                     key=take_picker_key(coordinate), wrap=True, help=help_text, persist_state="session")
    return takes[index]


def show_cell(
    study: StudyData, coordinate: Coordinate, heading: str, key: str, show_not_sent: bool,
    *, panel_prompt: str | None, repetition_heading: bool = False,
) -> tuple[Take | None, tuple[dict, ...]]:
    if repetition_heading:
        st.markdown(f"#### Repetition {coordinate.repetition:,}")
    else:
        st.markdown(f"### {inline_text(heading)}")
    route = ModelRoute.from_coordinate(coordinate)
    takes = study.takes.get(coordinate, ())
    header = st.container(key=f"route-caption-{key}")
    selected = _select_take(study.study_id, coordinate, takes) if takes and is_visible(takes[0], show_not_sent) else None

    provider_route = f"{route.provider} / {route.route}" if route.route else route.provider
    parts = [provider_route] if heading == route.model else [route.model, provider_route]
    if route.route and takes and takes[0].cell.get("listed_route_precision") is None:
        parts.append("precision unknown")
    if selected:
        if len(takes) == 1:
            parts.append(f"campaign {_campaign_name(study.study_id, selected.campaign)}")
        if note := provider_default_note(selected.cell):
            parts.append(note)
    with header:
        secondary_text(" · ".join(map(inline_text, parts)))

    if selected is None:
        with st.container(border=True, key=f"gap-{key}"):
            st.markdown("**No export row**" if not takes else "**Hidden by the not-sent filter**")
        return None, ()

    cell = selected.cell
    recorded_prompt(cell.get("prompt"), panel_prompt)

    status = outcome_key(cell)
    outcome = OUTCOMES.get(status, OTHER_OUTCOME)
    label = f"{outcome_mark(outcome)} {inline_text(outcome.label)}"
    if status not in OUTCOMES:
        label += f" · {inline_text(status)}"
    if status == "answered" and (answer := cell.get("answer")):
        with st.container(border=True, key=f"answer-{key}"):
            st.markdown(neutralize_markdown(answer))
            secondary_text(label)
    else:
        with st.container(border=True, key=f"gap-{key}"):
            _gap(cell, label, key)
            if status == "answered":
                secondary_text("Answer text was unavailable in this export.")

    _search_queries(cell, key)
    _reasoning(cell, key)
    sources = study.sources.get((selected.campaign, cell["job_id"]), ())
    _sources(sources, key)
    show_question_source(cell, secondary_text, key=key)
    _details(cell)
    _raw_search_data(cell, key)
    return selected, sources


def show_comparison(rep, left, right):
    left_take, left_sources = left
    right_take, right_sources = right
    if not all(take and take.cell["status"] == "answered" and take.cell.get("answer")
               for take in (left_take, right_take)):
        secondary_text(f"Repetition {rep:,} · No comparison · one or both sides have no final answer.")
        return
    words = [len(take.cell["answer"].split()) for take in (left_take, right_take)]
    secondary_text(f"Repetition {rep:,} · Answer words · left `{words[0]:,}` · right `{words[1]:,}`")
    if not left_sources and not right_sources:
        return
    left_domains, right_domains = (
        {source["domain"] for source in sources if source["kind"] == "cited" and source.get("domain")}
        for sources in (left_sources, right_sources)
    )
    groups = (
        ("Left only", left_domains - right_domains),
        ("Both", left_domains & right_domains),
        ("Right only", right_domains - left_domains),
    )
    if left_domains or right_domains:
        summary = " · ".join(f"{title} `{len(domains):,}`" for title, domains in groups)
        with st.expander("Cited domains · " + summary):
            for column, (title, domains) in zip(st.columns(3), groups):
                with column:
                    secondary_text(title)
                    st.markdown(inline_text(", ".join(sorted(domains))) if domains else "—")
            secondary_text(SOURCE_CAVEAT)
