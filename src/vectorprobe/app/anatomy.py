"""Build a response trace from one take's exported steps."""

from collections import defaultdict
from collections.abc import Iterator
from dataclasses import dataclass
from itertools import groupby
import re

from .text import neutralize_markdown


Step = dict
Link = dict
SEARCH_ACTIONS = {"search", "open_page", "find_in_page"}
STEP_LABELS = {
    "reasoning": "Reasoning",
    "encrypted": "Encrypted reasoning",
    "search": "Search",
    "search_results": "Results",
    "open_page": "Opened page",
    "find_in_page": "Searched in page",
    "tool_call": "Tool call",
    "tool_result": "Tool result",
    "text": "Text",
    "refusal": "Refusal",
}
_MARKER = "\ue000"
_CHUNK = re.compile(r"groundingChunks\[(\d+)\]$")
_STRONG = re.compile(r"(?<!\\)(\*{2}|_{2})(?=\S).*?(?<=\S)(?<!\\)\1")
_BLOCK_PREFIX = r"((?:[ \t]*>[ \t]*)*[ \t]*(?:(?:[-+*]|\d+[.)])[ \t]+)?)"
_FENCE = re.compile(_BLOCK_PREFIX + r"(\x60{3,}|~{3,})(.*)")
_HEADING = re.compile(_BLOCK_PREFIX + r"#{1,6}(?:[ \t]+(.*))?[ \t]*$")
_SETEXT = re.compile(r"((?:[ \t]*>[ \t]*)*[ \t]*)(?:=+|-+)[ \t]*$")


@dataclass(frozen=True)
class PassageSource:
    link: Link
    evidence: tuple[str, ...]


@dataclass(frozen=True)
class Passage:
    number: int
    start: int | None
    position: int | None
    sources: tuple[PassageSource, ...]


@dataclass(frozen=True)
class TextRun:
    text: str
    passages: tuple[Passage, ...]
    uncited: tuple[Link, ...]


@dataclass(frozen=True)
class Row:
    kind: str
    steps: tuple[Step, ...]
    text_run: TextRun | None = None
    final: bool = False


@dataclass(frozen=True)
class Trace:
    rows: tuple[Row, ...]
    unordered: tuple[Step, ...]
    unordered_rows: tuple[Row, ...]
    by_path: dict[str, Step]
    listed: dict[str, tuple[Link, ...]]
    cited_by: dict[str, tuple[int, ...]]
    cited_targets: dict[str, tuple[int, ...]]
    references: tuple[Link, ...]
    counts: str
    order: tuple[str, ...]
    searched: bool

    @property
    def has_text(self) -> bool:
        return any(step["kind"] == "text" for row in self.rows + self.unordered_rows for step in row.steps)

    def result_citations(self, step_path: str, link: Link) -> tuple[int, ...]:
        by_url = self.cited_by.get(link_url(link), ())
        # A provider-stated step identifies its result when the step lists just one.
        if len(self.listed[step_path]) == 1 and (by_target := self.cited_targets.get(step_path)):
            return tuple(sorted(set(by_url).union(by_target)))
        return by_url


def numbered(count: int, singular: str, plural: str | None = None) -> str:
    return f"{count:,} {singular if count == 1 else plural or singular + 's'}"


def queries(step: Step) -> tuple[str, ...]:
    return tuple(step.get("queries") or ())


def link_url(link: Link) -> str | None:
    url = link.get("url")
    return url if url and url.strip() else None


def _links(step: Step, kind: str) -> tuple[Link, ...]:
    return tuple(link for link in step.get("links") or () if link["kind"] == kind)


def _kind(step: Step) -> str:
    if step["kind"] == "reasoning" and step.get("opaque"):
        return "encrypted"
    return "text" if step["kind"] == "citation" else step["kind"]


def step_label(step: Step, kind: str) -> str:
    return STEP_LABELS.get(kind) or step.get("provider_type") or "Other step"


def source_number(step: Step) -> int:
    match = _CHUNK.search(step["path"])
    return int(match[1]) + 1 if match else step["index"] + 1


def step_reference(step: Step) -> str:
    label = step_label(step, _kind(step)).lower()
    if step["order"] == "ordered":
        return f"step {step['index'] + 1} ({label})"
    if step["kind"] in {"search_results", "source"}:
        return f"source {source_number(step)} without a position"
    return f"{label} without a position"


def _passage_source(link: Link, by_path: dict[str, Step], listings: dict[str, list]) -> PassageSource:
    target = link.get("target_path")
    lines = []
    if target in by_path:
        lines.append(f"The provider links this passage to {step_reference(by_path[target])}")
    url = link_url(link)
    if url:
        for step, number in listings.get(url, ()):
            if step["path"] != target:
                lines.append(f"Same URL as result {number} of {step_reference(step)}")
    if not lines:
        lines.append("Not among the results listed in the steps." if url else "Citation URL unavailable.")
    return PassageSource(link, tuple(lines))


def _text_run(steps: tuple[Step, ...], provider: str | None, first_number: int,
              by_path: dict[str, Step], listings: dict[str, list]) -> TextRun:
    segments = []
    uncited = []
    places = {}
    offset = 0
    for step in steps:
        text = (step.get("text") or "") if step["kind"] == "text" else ""
        if step["kind"] == "text":
            segments.append(text)
        uncited.extend(_links(step, "uncited"))
        for link in _links(step, "citation"):
            start, end = link.get("start_index"), link.get("end_index")
            if step["kind"] == "citation":
                place = (None, offset, step["index"])
            elif start is not None and end is not None and 0 <= start <= end <= len(text):
                place = (offset + start, offset + end, None)
            elif provider == "anthropic" and step["order"] == "ordered" and start is None and end is None:
                place = (offset, offset + len(text), None)
            else:
                place = (None, None, step["index"])
            places.setdefault(place, []).append(_passage_source(link, by_path, listings))
        offset += len(text)

    def in_text_order(place):
        start, position, _ = place
        return position is None, position or 0, start if start is not None else position or 0

    passages = tuple(
        Passage(number, start, position, tuple(places[start, position, index]))
        for number, (start, position, index) in enumerate(sorted(places, key=in_text_order), first_number)
    )
    return TextRun("".join(segments), passages, tuple(uncited))


def _row_groups(steps: tuple[Step, ...], *, group_text: bool) -> Iterator[tuple[str, tuple[Step, ...]]]:
    for kind, group in groupby(steps, key=_kind):
        if kind == "encrypted" or (group_text and kind == "text"):
            yield kind, tuple(group)
        else:
            for step in group:
                yield step["kind"], (step,)


def _rows(steps: tuple[Step, ...], provider: str | None,
          by_path: dict[str, Step], listings: dict[str, list], *,
          group_text: bool, next_number: int = 1) -> tuple[Row, ...]:
    rows = []
    final_index = None
    if group_text:
        final_index = next((step["index"] for step in reversed(steps) if _kind(step) == "text"), None)
    for kind, members in _row_groups(steps, group_text=group_text):
        if kind == "text":
            run = _text_run(members, provider, next_number, by_path, listings)
            rows.append(Row(kind, members, run, members[-1]["index"] == final_index))
            next_number += len(run.passages)
        else:
            rows.append(Row(kind, members))
    return tuple(rows)


def _order(steps: tuple[Step, ...]) -> tuple[str, ...]:
    names = []
    for step in steps:
        kind = _kind(step)
        names.append({"open_page": "Open page", "find_in_page": "Find in page"}.get(kind) or step_label(step, kind))
    tokens = []
    for name, group in groupby(names):
        count = sum(1 for _ in group)
        tokens.append(f"{name} ×{count}" if count > 1 else name)
    return tuple(tokens)


def _counts(steps: tuple[Step, ...], unordered: tuple[Step, ...], runs: tuple[TextRun, ...],
            references: tuple[Link, ...]) -> str:
    all_steps = steps + unordered
    searches = [step for step in all_steps if step["kind"] == "search"]
    queried = sum(len(queries(step)) for step in searches)
    opened = sum(step["kind"] == "open_page" for step in all_steps)
    cited = sum(len(run.passages) for run in runs)
    uncited = sum(len(run.uncited) for run in runs)
    parts = [numbered(len(steps), "step") + " in order"]
    if unordered:
        parts.append(f"{len(unordered):,} without a position")
    parts.extend((numbered(len(searches), "search", "searches"), numbered(queried, "query", "queries")))
    if opened:
        parts.append(numbered(opened, "page") + " opened")
    parts.append(numbered(cited, "cited passage") if cited else "no cited passages")
    if references:
        parts.append(numbered(len(references), "reference") + " for the whole response")
    if uncited:
        parts.append(numbered(uncited, "link") + " marked uncited")
    return " · ".join(parts)


def build_trace(cell: dict) -> Trace | None:
    """Keep unknown-position steps in their own group and join citations by exact URL."""
    if cell.get("steps") is None and cell.get("unordered_steps") is None:
        return None
    steps, unordered = tuple(cell.get("steps") or ()), tuple(cell.get("unordered_steps") or ())
    all_steps = steps + unordered
    by_path = {step["path"]: step for step in all_steps}
    listed = {}
    listings = defaultdict(list)
    for step in all_steps:
        if step["kind"] in {"text", "citation"}:
            continue
        if links := _links(step, "source"):
            listed[step["path"]] = links
            for number, link in enumerate(links, 1):
                if url := link_url(link):
                    listings[url].append((step, number))

    provider = cell.get("provider")
    rows = _rows(steps, provider, by_path, listings, group_text=True)
    ordered_passages = sum(len(row.text_run.passages) for row in rows if row.text_run is not None)
    unordered_rows = _rows(unordered, provider, by_path, listings, group_text=False, next_number=ordered_passages + 1)
    runs = tuple(row.text_run for row in rows + unordered_rows if row.text_run is not None)
    cited_by = defaultdict(list)
    cited_targets = defaultdict(list)
    for run in runs:
        for passage in run.passages:
            urls = {url for source in passage.sources if (url := link_url(source.link))}
            targets = {source.link.get("target_path") for source in passage.sources}
            for url in urls:
                cited_by[url].append(passage.number)
            for target in targets.intersection(listed):
                cited_targets[target].append(passage.number)
    references = tuple(
        link for step in unordered if step["kind"] == "citation" and provider == "xai"
        for link in _links(step, "source")
    )
    return Trace(
        rows=rows, unordered=unordered, unordered_rows=unordered_rows, by_path=by_path, listed=listed,
        cited_by={url: tuple(nums) for url, nums in cited_by.items()},
        cited_targets={path: tuple(nums) for path, nums in cited_targets.items()},
        references=references, counts=_counts(steps, unordered, runs, references), order=_order(steps),
        searched=any(step["kind"] in SEARCH_ACTIONS for step in all_steps),
    )


def _code_spans(text: str) -> list[tuple[int, int]]:
    """Find paired backtick runs, including multi-backtick code spans."""
    ticks = list(re.finditer(r"\x60+", text))
    spans = []
    opening = 0
    while opening < len(ticks):
        start = ticks[opening]
        for closing in range(opening + 1, len(ticks)):
            end = ticks[closing]
            if len(end[0]) == len(start[0]):
                spans.append((start.start(), end.end()))
                opening = closing
                break
        opening += 1
    return spans


def _snap_forward(text: str, position: int, protected: list[tuple[int, int]]) -> int:
    while position < len(text) and not text[position].isspace():
        position += 1
    for start, end in protected:
        if start < position < end:
            position = end
            while position < len(text) and not text[position].isspace():
                position += 1
    return position


def trace_markdown(text: str) -> str:
    """Keep model headings visible without generating Streamlit heading links."""
    lines = []
    fence = ""
    for line in neutralize_markdown(text).split("\n"):
        if boundary := _FENCE.fullmatch(line):
            delimiter, rest = boundary[2], boundary[3]
            if not fence:
                fence = delimiter
            elif delimiter[0] == fence[0] and len(delimiter) >= len(fence) and not rest.strip():
                fence = ""
        elif not fence:
            if heading := _HEADING.fullmatch(line):
                title = re.sub(r"[ \t]+#+[ \t]*$", "", heading[2] or "").strip()
                line = f"{heading[1]}**{title}**" if title else heading[1]
            elif (underline := _SETEXT.fullmatch(line)) and lines:
                prefix = underline[1]
                previous = lines[-1].removeprefix(prefix).strip()
                if lines[-1].startswith(prefix) and previous and not re.match(r"(?:[-+*]|\d+[.)]|#{1,6})(?:\s|$)|>", previous):
                    lines[-1] = f"{prefix}**{previous}**"
                    line = ""
        lines.append(line)
    return "\n".join(lines)


def marked_markdown(run: TextRun) -> tuple[str, bool]:
    """Neutralize the text before substituting trusted passage badges."""
    positioned = [passage for passage in run.passages if passage.position is not None]
    if _MARKER in run.text:
        return trace_markdown(run.text.replace(_MARKER, r"\uE000")), False
    if not positioned:
        return trace_markdown(run.text), True

    protected = sorted(_code_spans(run.text) + [match.span() for match in _STRONG.finditer(run.text)])
    # Keep the sentinel separate from bare URLs that neutralization turns into code.
    placeholder = f" {_MARKER}"
    parts = []
    start = 0
    for passage in positioned:
        end = _snap_forward(run.text, passage.position, protected)
        parts.extend((run.text[start:end], placeholder))
        start = end
    parts.append(run.text[start:])
    safe = trace_markdown("".join(parts))
    lost_marker = safe.count(_MARKER) != len(positioned) or safe.count(placeholder) != len(positioned)
    marker_in_code = any(_MARKER in safe[start:end] for start, end in _code_spans(safe))
    marker_on_fence = any(_MARKER in line and _FENCE.fullmatch(line) for line in safe.splitlines())
    if lost_marker or marker_in_code or marker_on_fence:
        return trace_markdown(run.text), False
    parts = safe.split(placeholder)
    return parts[0] + "".join(
        f" :blue-badge[{passage.number}]{tail}" for passage, tail in zip(positioned, parts[1:])
    ), True
