"""Render the step-by-step evidence saved for one API take."""

import re
from urllib.parse import urlsplit

import streamlit as st

from ..anatomy import (
    Row, TextRun, Trace, build_trace, link_url, marked_markdown, numbered, queries, source_number, step_label,
    step_reference, trace_markdown,
)
from ..coordinates import (
    Question, cell_link, language_name, reasoning_name, search_name, select_question, study_questions,
)
from ..data import Coordinate, StudyData
from ..presentation import OTHER_OUTCOME, OUTCOMES, outcome_key, outcome_mark, secondary_text
from ..text import inline_text, neutralize_markdown
from .cell import _HTTP_URL, _search_link, _select_take, _show_queries


_FULL_TEXT_LIMIT = 480
_PREVIEW_LIMIT = 280
_ONLY_LINK = re.compile(r"\s*\(?\[[^\]]+\]\(.+\)\)?[.!?]?\s*", re.DOTALL)
_ENCRYPTED = "The provider returned this reasoning encrypted, without readable text."
_BIND = {"bind": "query-params"}
_REPETITION_KEY = "anatomy-rep"


def _static_choice(label: str, value: str) -> None:
    with st.container(gap=None):
        st.markdown(f":small[{label}]")
        st.markdown(inline_text(value))


def _choice(label, key, values, *, display=str):
    if len(values) == 1:
        _static_choice(label, display(values[0]))
        return values[0]
    if key != "model" and len(values) <= 4 and all(len(str(value)) <= 12 for value in values):
        return st.segmented_control(label, values, default=values[0], required=True, key=key, **_BIND)
    return st.selectbox(label, values, key=key, **_BIND)


def _select_coordinate(question: Question) -> Coordinate:
    routes = {route.id(): route for route in question.routes()}
    by_language = {query.language: query for query in question.api_queries()}
    model_column, language_column, search_column, reasoning_column, rep_column = st.columns([2, 1, 1, 1, 1])
    with model_column:
        route = routes[_choice("Model route", "model", sorted(routes))]
    with language_column:
        query = by_language[_choice("Language", "lang", list(by_language), display=language_name)]
    with search_column:
        search = _choice("Search", "search", tuple(map(search_name, question.search_values())))
    with reasoning_column:
        reasoning = _choice("Reasoning", "reasoning", question.reasoning_arms(), display=reasoning_name)
    with rep_column:
        rep = _choice("Repetition", _REPETITION_KEY, question.repetitions())
    return question.coordinate(query, route, search == "on", reasoning, rep)


def _status_line(coordinate: Coordinate, status: str) -> str:
    route = f"{coordinate.provider} / {coordinate.route}" if coordinate.route else coordinate.provider
    outcome = OUTCOMES.get(status, OTHER_OUTCOME)
    metadata = (
        f"{route} · Search {search_name(coordinate.search_requested)} · "
        f"Reasoning {reasoning_name(coordinate.reasoning_arm)} · Repetition {coordinate.repetition}"
    )
    return f"{inline_text(metadata)} · {outcome_mark(outcome)} {inline_text(outcome.label)}"


def _state(message: str, detail: str = "", *, link_to_read=None, params=None) -> None:
    with st.container(border=True, key="gap-anatomy-state", gap="xsmall"):
        st.markdown(f"**{message}**")
        if detail:
            secondary_text(detail)
        if params is not None:
            link_to_read(params)


def _missing_steps(cell: dict, status: str, link_to_read, params: dict[str, str]) -> None:
    if status != "answered":
        detail = (
            "This take ended with an error. Read shows the recorded HTTP status and provider message."
            if status == "received_error" else "This take has no answer. Read shows the recorded reason."
        )
        _state("No response to trace.", detail, link_to_read=link_to_read, params=params)
    elif cell["schema_version"] < 15:
        _state(
            "This export has no response steps.",
            "Steps start with export schema 15. From the study directory, run "
            "`vectorprobe export CAMPAIGN_DIRECTORY exports/cells.parquet --latest-schema` and reopen the study.",
        )
    else:
        _state(
            "The receipt records no steps for this take.",
            "The answer is in Read. Nothing in this receipt gives an order.",
            link_to_read=link_to_read, params=params,
        )


def _source(link, *, host_only: bool = False) -> str:
    url, title = link_url(link), link.get("title")
    if not url:
        return inline_text(title) if title else ":small[:gray[URL not recorded]]"
    host = None
    if host_only and _HTTP_URL.fullmatch(url):
        try:
            host = urlsplit(url).hostname
        except ValueError:
            pass
    address = _search_link(url, label=host)
    return f"{inline_text(title)} · {address}" if title and title != host else address


def _badges(numbers) -> str:
    return "".join(f" :blue-badge[{number}]" for number in numbers)


def _result_list(step_path: str, links, trace: Trace, reference_urls: set[str]) -> None:
    entries = [(link, link_url(link), trace.result_citations(step_path, link)) for link in links]
    urls = {url for _, url, _ in entries if url}
    cited_urls = {url for _, url, numbers in entries if url and numbers}
    cited = len(cited_urls) + sum(url is None and bool(numbers) for _, url, numbers in entries)
    label = numbered(len(links), "result") + " listed"
    label += f" · {cited} cited in the text" if cited else " · none cited in the text"
    if reference_urls:
        label += f" · {len(urls & reference_urls)} in the response's references"
    with st.expander(label):
        lines = []
        for n, (link, url, numbers) in enumerate(entries, 1):
            markers = _badges(numbers)
            if url in reference_urls:
                markers += " :gray-badge[ref]"
            lines.append(f"{n}. {_source(link)}{markers}")
        st.markdown("\n".join(lines))


def _plain(text: str) -> str:
    text = neutralize_markdown(text)
    text = re.sub(r"(?m)^ {0,3}(?:#{1,6}|[-+*]|\d+[.)]|>)\s+", "", text)
    text = re.sub(r"\x60+|\*\*|__|~~|(?<!\w)[*_](?=\w)|(?<=\w)[*_](?!\w)", "", text)
    return " ".join(re.sub(r"\\([\\*_~\[\]<>|$])", r"\1", text).split())


def _clamp(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    prefix = text[:limit - 1].rstrip()
    return (prefix.rsplit(" ", 1)[0] if " " in prefix and not text[limit - 1].isspace() else prefix) + "…"


def _show_text(text: str, markdown: str, *, final: bool = False) -> None:
    if final or len(text) <= _FULL_TEXT_LIMIT:
        st.markdown(markdown)
    else:
        secondary_text(inline_text(_clamp(_plain(text), _PREVIEW_LIMIT)))
        with st.expander(f"Read all {numbered(len(text), 'character')}"):
            st.markdown(markdown)


def _before(text: str, index: int, label: str) -> None:
    before = _plain(text[:index])
    if not before:
        return
    excerpt = before[-160:]
    if len(before) > len(excerpt):
        if not before[-161].isspace() and " " in excerpt:
            excerpt = excerpt.split(" ", 1)[1]
        excerpt = "…" + excerpt.lstrip()
    secondary_text(f"{label} “{inline_text(excerpt)}”")


def _show_passages(run: TextRun, positions_shown: bool) -> None:
    st.markdown(f"**Where the text came from · {numbered(len(run.passages), 'cited passage')}**")
    reference_points = set()
    for passage in run.passages:
        with st.container(key=f"anatomy-passage-{passage.number}", gap="xsmall"):
            badge = _badges((passage.number,)).lstrip()
            if not positions_shown or passage.position is None:
                badge += " :small[:gray[position not shown]]"
            if passage.start is not None:
                cited = run.text[passage.start:passage.position]
                quote = neutralize_markdown(_clamp(" ".join(cited.split()), 200))
                with st.container(key=f"answer-anatomy-quote-{passage.number}"):
                    st.markdown(f"{badge} “{quote}”")
                if len(_plain(cited).strip(" ()[]")) < 60 or _ONLY_LINK.fullmatch(cited):
                    _before(run.text, passage.start, "Text before the cited range:")
            elif passage.position is not None and passage.position not in reference_points:
                end = "the end of the text" if passage.position >= len(run.text.rstrip()) else "this point"
                st.markdown(f"{badge} Reference placed at {end}. The receipt gives no cited range.")
                _before(run.text, passage.position, "Text before this point:")
                reference_points.add(passage.position)
            elif passage.position is not None:
                st.markdown(f"{badge} Same point in the text.")
            else:
                st.markdown(f"{badge} The receipt gives no cited range.")
            for source in passage.sources:
                st.markdown(_source(source.link, host_only=True))
                secondary_text(" · ".join(map(inline_text, source.evidence)))


def _show_run(row: Row, key: str) -> None:
    run = row.text_run
    body, positions_shown = marked_markdown(run)
    with st.container(key=f"answer-anatomy-run-{key}"):
        with st.container(key=f"anatomy-text-{key}", gap="xsmall"):
            _show_text(run.text, body, final=row.final or row.steps[0]["order"] == "unknown")
    if not positions_shown:
        secondary_text("Markers are hidden for this text.")
    if run.passages:
        with st.container(key=f"anatomy-passages-{key}", gap="xsmall"):
            _show_passages(run, positions_shown)
    if run.uncited:
        label = numbered(len(run.uncited), "link") + " attached to the text, marked uncited by the provider"
        with st.expander(label):
            st.markdown("\n".join(f"{i}. {_source(link)}" for i, link in enumerate(run.uncited, 1)))


def _row_meta(trace: Trace, row: Row) -> str:
    step = row.steps[0]
    if row.kind == "text":
        segments = sum(step["kind"] == "text" for step in row.steps)
        refs = len(row.steps) - segments
        meta = numbered(len(row.text_run.text), "character")
        if segments > 1:
            meta += f" in {numbered(segments, 'segment')}"
        return meta + (f" · {numbered(refs, 'reference')} in place" if refs else "")
    if row.kind == "encrypted":
        return f"×{len(row.steps)}" if len(row.steps) > 1 else ""
    if row.kind in {"reasoning", "refusal"}:
        text = step.get("text") or ""
        return numbered(len(text), "character") if text else "no text"
    if row.kind == "search":
        count = len(queries(step))
        return numbered(count, "query", "queries") if count else "no query recorded"
    if row.kind in {"search_results", "tool_result"}:
        target = next((trace.by_path[link["target_path"]] for link in step.get("links") or ()
                       if link["kind"] == "result_of" and link.get("target_path") in trace.by_path), None)
        return f"of {step_reference(target)}" if target else "not linked to a call"
    if row.kind == "tool_call":
        return step.get("provider_type") or ""
    return "" if row.kind in {"open_page", "find_in_page"} else row.kind


def _utc_entry_time(value: str) -> str | None:
    match = re.fullmatch(r"\d{4}-\d\d-\d\dT(\d\d:\d\d:\d\d(?:\.\d+)?)(?:Z|\+00:00)", value)
    return match[1] if match else None


def _show_entries(row: Row, seen: set[str]) -> None:
    for step in row.steps:
        path, created = step.get("entry_path"), step.get("created_at")
        if path and created and path not in seen:
            seen.add(path)
            end = step.get("completed_at")
            start_utc = _utc_entry_time(created)
            end_utc = _utc_entry_time(end) if end else None
            if start_utc and (end is None or end_utc):
                times = f"{start_utc} → {end_utc} UTC" if end_utc else f"{start_utc} UTC"
            else:
                times = f"{created} → {end}" if end else created
            secondary_text(f"Entry {inline_text(path, verbatim=True)} · {inline_text(times)}")


def _show_row(trace: Trace, row: Row, seen: set[str], reference_urls: set[str], *, last: bool) -> None:
    step, end = row.steps[0], row.steps[-1]
    number = step["index"] + 1
    count, path = str(number), step["path"]
    if step is not end:
        count += f"–{end['index'] + 1}"
        path += f" … {end['path']}"
    label = "Final text" if row.final else step_label(step, row.kind)
    meta = _row_meta(trace, row)
    row_style = row.kind if row.kind in {"encrypted", "text"} else "plain"
    end_style = "-last" if last else ""
    with st.container(key=f"anatomy-step-{row_style}-{number}{end_style}", gap="xsmall"):
        with st.container(key=f"anatomy-head-{number}", horizontal=True, horizontal_alignment="distribute"):
            heading = f":gray[{inline_text(count, verbatim=True)}] **{inline_text(label)}**"
            if meta:
                heading += f" :gray[{inline_text(meta)}]"
            if row.kind == "text":
                # The spine node takes the accent from Streamlit's primary text role.
                heading = ":primary[&#8203;]" + heading
            st.markdown(heading)
            with st.container(key=f"anatomy-path-{number}", width="content"):
                secondary_text(inline_text(path, verbatim=True))
        _show_entries(row, seen)
        _show_step_body(step, row, str(number))
        if links := trace.listed.get(step["path"]):
            _result_list(step["path"], links, trace, reference_urls)


def _show_step_body(step, row: Row, key: str) -> None:
    if row.text_run is not None:
        _show_run(row, key)
    elif row.kind == "encrypted":
        secondary_text(_ENCRYPTED)
    elif row.kind in {"reasoning", "refusal"}:
        if text := step.get("text"):
            with st.container(key=f"anatomy-reasoning-{key}", gap="xsmall"):
                _show_text(text, trace_markdown(text))
        elif row.kind == "reasoning":
            secondary_text("Empty reasoning item.")
    elif row.kind == "search":
        with st.container(key=f"anatomy-queries-{key}", gap="xsmall"):
            _show_queries(queries(step))
    elif row.kind in {"find_in_page", "open_page"}:
        if row.kind == "find_in_page" and step.get("summary"):
            st.markdown(inline_text(step["summary"], verbatim=True))
        if url := step.get("url"):
            st.markdown(_search_link(url))
    elif row.kind not in {"search_results", "tool_result"} and step.get("summary"):
        st.markdown(inline_text(step["summary"]))


def _show_sources(trace: Trace, sources) -> None:
    st.markdown(f"**Sources · {len(sources):,}**")
    full = []
    for step, link in sources:
        n = source_number(step)
        badges = _badges(trace.result_citations(step["path"], link)) or " :small[:gray[not cited]]"
        st.markdown(f"{n}\\. {_source(link, host_only=True)}{badges}")
        if link_url(link):
            full.append(f"{n}\\. {_source(link)}")
    if full:
        with st.expander("Full URLs"):
            st.markdown("\n\n".join(full))


def _show_rail(trace: Trace, provider: str) -> None:
    st.markdown("### Order not recorded")
    with st.container(key="anatomy-rail", border=True, gap="small"):
        if not trace.unordered:
            secondary_text("Every recorded step has a position in the order. Nothing was recorded without one.")
            return
        secondary_text(
            "The receipt lists these without a position. They are not placed before, between or after the steps."
        )
        searches = [step for step in trace.unordered if step["kind"] == "search"]
        if searches:
            st.markdown(f"**Searches · {len(searches):,}**")
            with st.container(key="anatomy-queries-unordered"):
                _show_queries([query for step in searches for query in queries(step)])
        sources = [(step, link) for step in trace.unordered if step["kind"] in {"search_results", "source"}
                   for link in trace.listed.get(step["path"], ())]
        if sources:
            _show_sources(trace, sources)
        if trace.references:
            st.markdown(f"**References for the whole response · {len(trace.references):,}**")
            item = "URL" if all(link_url(link) for link in trace.references) else "reference"
            with st.expander(numbered(len(trace.references), item)):
                st.markdown("\n".join(f"{i}. {_source(link)}" for i, link in enumerate(trace.references, 1)))
        for row in trace.unordered_rows:
            step = row.steps[0]
            kind = row.kind
            if kind in {"search", "search_results", "source"} or (kind == "citation" and provider == "xai"):
                continue
            key = f"unordered-{step['index']}"
            if kind == "citation":
                st.markdown("**Citation links without a text position**")
                for link in step.get("links") or ():
                    if link["kind"] == "citation":
                        st.markdown(_source(link, host_only=True))
                continue
            label = step_label(step, kind)
            if kind == "encrypted" and (count := _row_meta(trace, row)):
                label += f" {count}"
            st.markdown(f"**{inline_text(label)}**")
            _show_step_body(step, row, key)


def _show_trace(trace: Trace, coordinate: Coordinate) -> None:
    with st.container(key="anatomy-counts"):
        secondary_text(trace.counts)
    if coordinate.search_requested and not trace.searched:
        secondary_text("Search was on, but the receipt records no search.")
    if trace.order:
        tokens = " → ".join(f"**{inline_text(token).replace(' ', chr(160))}**" for token in trace.order)
        if trace.unordered:
            tokens += f" · plus {len(trace.unordered):,} without a recorded position"
        st.markdown(f"Order: {tokens}")
    if coordinate.provider == "mistral" and any(step.get("created_at") for row in trace.rows for step in row.steps):
        secondary_text(
            "Times are the provider's entry timestamps, as recorded. "
            "Steps inside one entry share them. No step has a time of its own."
        )

    with st.container(key="anatomy-columns"):
        spine, rail = st.columns([3, 2], gap="large")
        with spine:
            st.markdown("### In order")
            with st.container(key="anatomy-spine", gap=None):
                seen = set()
                reference_urls = {url for link in trace.references if (url := link_url(link))}
                for index, row in enumerate(trace.rows):
                    _show_row(trace, row, seen, reference_urls, last=index == len(trace.rows) - 1)
            if not trace.has_text:
                secondary_text("No text step recorded.")
        with rail:
            _show_rail(trace, coordinate.provider)


def show(study: StudyData, link_to_read) -> None:
    # Older Anatomy links used the same URL key as Read's multi-select.
    legacy_rep = st.query_params.pop("rep", None)
    if legacy_rep is not None and _REPETITION_KEY not in st.query_params:
        st.query_params[_REPETITION_KEY] = legacy_rep
        st.rerun()

    with st.container(key="anatomy-page", gap="small"):
        st.title("Anatomy")
        secondary_text(
            "Follow one take from the request to its final text: what the model reasoned, searched, opened and cited, "
            "in the order the receipt records."
        )
        if not study.takes:
            _state("Anatomy reads API takes.", "This study has only manual observations. Read shows them.")
            return

        all_questions = study_questions(study)
        questions = [question for question in all_questions if question.coordinates]
        with st.container(key="anatomy-selector", gap="small"):
            question = select_question(questions, "question", bind=True)
            if question is None:
                return
            if len(questions) == 1:
                _static_choice("Question", question.label())
            coordinate = _select_coordinate(question)
        st.divider()
        takes = study.takes.get(coordinate)
        if not takes:
            _state("No take at this combination.", "Choose another model, condition or repetition.")
            return

        take = _select_take(study.study_id, coordinate, takes)
        cell = take.cell
        status = outcome_key(cell)
        with st.container(key="anatomy-take", gap="xsmall"):
            st.markdown(f"## {inline_text(coordinate.model)}")
            with st.container(key="anatomy-caption"):
                secondary_text(_status_line(coordinate, status))
        params = cell_link(coordinate, question)
        if len(all_questions) > 1:
            params["question"] = question.label()
        trace = build_trace(cell)
        if trace is None:
            _missing_steps(cell, status, link_to_read, params)
        elif not (trace.rows or trace.unordered):
            _state("The receipt recorded no steps.", link_to_read=link_to_read, params=params)
        else:
            _show_trace(trace, coordinate)
