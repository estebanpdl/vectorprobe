"""Study order, question coordinates and cell links for the reader."""

from collections import Counter, defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from functools import cached_property
from typing import NamedTuple

import streamlit as st

from .data import Coordinate, StudyData, Take


class ModelRoute(NamedTuple):
    provider: str
    model: str
    route: str | None

    @classmethod
    def from_coordinate(cls, coordinate: Coordinate):
        return cls(coordinate.provider, coordinate.model, coordinate.route)

    def id(self) -> str:
        suffix = f"@{self.route}" if self.route else ""
        return f"{self.provider}:{self.model}{suffix}"

    def label(self) -> str:
        return f"{self.model} · {self.provider} / {self.route}" if self.route else f"{self.model} · {self.provider}"

    def ledger_label(self) -> str:
        return f"{self.model} @ {self.route}" if self.route else self.label()


class Query(NamedTuple):
    language: str
    query_id: str

    @classmethod
    def from_coordinate(cls, coordinate: Coordinate):
        return cls(coordinate.language, coordinate.query_id)


class Condition(NamedTuple):
    query: Query
    search: bool
    reasoning: str

    def heading(self) -> str:
        search = "+" if self.search else "−"
        arm = {"on": "+", "off": "−"}.get(self.reasoning, self.reasoning)
        return f"{self.query.language.upper()} {search}/{arm}"

    def description(self) -> str:
        language = language_name(self.query.language)
        return f"{language} · Search {search_name(self.search)} · Reasoning {reasoning_name(self.reasoning)}"


@dataclass
class Question:
    narrative: str | None
    variant: str | None
    prompts: dict[Query, str | None]
    coordinates: tuple[Coordinate, ...]

    def label(self) -> str:
        return self._label(self.prompts)

    def saved_labels(self) -> set[str]:
        """Accept API-only labels and the earlier English-first order."""
        labels = set()
        for queries in (tuple(self.prompts), self.api_queries()):
            if queries:
                labels.add(self._label(queries))
                labels.add(self._label(sorted(queries, key=lambda query: (query.language != "en", query))))
        return labels

    def _label(self, queries: Iterable[Query]) -> str:
        query_ids = " / ".join(f"{query.language.upper()} {query.query_id}" for query in queries)
        return " · ".join(part for part in (self.narrative, self.variant, query_ids) if part)

    def routes(self) -> tuple[ModelRoute, ...]:
        return tuple(dict.fromkeys(ModelRoute.from_coordinate(key) for key in self.coordinates))

    def languages(self) -> tuple[str, ...]:
        return tuple(query.language for query in self.prompts)

    def api_queries(self) -> tuple[Query, ...]:
        return tuple(dict.fromkeys(map(Query.from_coordinate, self.coordinates)))

    def search_values(self) -> tuple[bool, ...]:
        return tuple(dict.fromkeys(key.search_requested for key in self.coordinates))

    def reasoning_arms(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys(key.reasoning_arm for key in self.coordinates))

    def axis_values(self) -> dict[str, tuple[str, ...]]:
        """Return the URL values in study order, with axes in default priority order."""
        return {
            "language": tuple(query.language for query in self.api_queries()),
            "search": tuple(map(search_name, self.search_values())),
            "reasoning": self.reasoning_arms(),
            "model": tuple(route.id() for route in self.routes()),
        }

    def repetitions(self) -> tuple[int, ...]:
        return tuple(sorted({key.repetition for key in self.coordinates}))

    @cached_property
    def _unambiguous_coordinates(self):
        # Older reader links have no location selector. Resolve the original
        # coordinate only when the available search arm is unambiguous.
        matches = {}
        for key in self.coordinates:
            base = key._replace(location_profile=None, location_fields=(), historical_location=None)
            matches[base] = None if base in matches else key
        return matches

    def coordinate(self, query: Query, model: ModelRoute, search: bool, reasoning: str, rep: int) -> Coordinate:
        base = Coordinate(query.query_id, query.language, *model, search, reasoning, rep, self.variant)
        return self._unambiguous_coordinates.get(base) or base


def language_name(language: str) -> str:
    return {"en": "English", "es": "Spanish"}.get(language, language)


def search_name(search: bool) -> str:
    return "on" if search else "off"


def reasoning_name(arm: str) -> str:
    return arm.replace("_", " ")


def take_picker_key(coordinate: Coordinate) -> str:
    return f"read-take-{hash(coordinate)}"


def comparable_axes(values: dict[str, tuple[str, ...]]) -> tuple[str, ...]:
    return tuple(axis for axis, options in values.items() if len(options) > 1)


def _study_order(study: StudyData) -> list[Coordinate]:
    campaigns = {campaign: index for index, campaign in enumerate(study.campaigns)}

    def admission(take: Take) -> tuple[int, bool, int]:
        order = take.cell.get("planned_order")
        return campaigns[take.campaign], order is None, order or 0

    return sorted(study.takes, key=lambda key: min(map(admission, study.takes[key])))


def study_questions(study: StudyData) -> list[Question]:
    order = {key: index for index, key in enumerate(_study_order(study))}
    groups = defaultdict(dict)
    cells = defaultdict(list)
    known_queries = set()
    for key in order:
        takes = study.takes[key]
        narrative = takes[0].cell.get("narrative") or None
        identity = narrative, key.variant, key.query_id if narrative is None else None
        query = Query.from_coordinate(key)
        known_queries.add(query)
        cells[identity].append(key)
        if not groups[identity].get(query):
            groups[identity][query] = next((take.cell["prompt"] for take in takes if take.cell.get("prompt")), None)

    # Keep the API question and its prompt text when both exports declare the coordinate.
    for take in (*study.manual.current.values(), *study.manual.observations(include_history=True)):
        row = take.cell
        query = Query(row["language"], row["query_id"])
        if query not in known_queries:
            narrative = row.get("narrative") or None
            identity = narrative, row.get("variant"), query.query_id if narrative is None else None
            groups[identity][query] = row["prompt"]
            known_queries.add(query)

    # Coverage exports can declare a coordinate before any prompt text is saved.
    declared = {Query(language, query_id) for _, query_id, language in study.manual.coverage}
    for query in sorted(declared - known_queries):
        groups[None, None, query.query_id][query] = None

    questions = []
    for identity, prompts in groups.items():
        narrative, variant, _ = identity
        queries = list(prompts)
        unique_languages = max(Counter(query.language for query in queries).values()) == 1
        # A shared narrative alone cannot resolve multiple questions in the same language.
        groups_of_queries = [queries] if unique_languages else [[query] for query in queries]
        for matching in groups_of_queries:
            chosen = set(matching)
            questions.append(Question(
                narrative, variant, {query: prompts[query] for query in matching},
                tuple(key for key in cells[identity] if Query.from_coordinate(key) in chosen),
            ))
    return sorted(questions, key=lambda question: order[question.coordinates[0]] if question.coordinates else len(order))


def select_question(questions: list[Question], key: str, *, bind: bool = False) -> Question | None:
    options = {question.label(): question for question in questions}
    if bind and (linked := st.query_params.get(key)) and linked not in options:
        matches = [label for label, question in options.items() if linked in question.saved_labels()]
        if len(matches) == 1:
            label = matches[0]
        else:
            st.info("Choose a question to continue from this saved link.")
            label = st.selectbox("Question", matches or list(options), index=None, key=f"{key}-resolve-link")
            if label is None:
                return None
        st.query_params[key] = label
        # Bound widgets read a snapshot of the query string from the start of the run.
        st.rerun()
    if len(questions) == 1:
        return questions[0]
    label = st.selectbox("Question", options, key=key, bind="query-params" if bind else None)
    return options[label]


def cell_link(key: Coordinate, question: Question) -> dict[str, str]:
    params = {
        "model": ModelRoute.from_coordinate(key).id(),
        "lang": key.language,
        "search": search_name(key.search_requested),
        "reasoning": key.reasoning_arm,
        "rep": str(key.repetition),
    }
    axes = comparable_axes(question.axis_values())
    if axes:
        params["axis"] = axes[0]
    return params


def manual_link(query: Query, surface: str, question: Question, *, multiple_questions: bool) -> dict[str, str]:
    params = {"axis": "manual", "lang": query.language, "surface": surface}
    if multiple_questions:
        params["question"] = question.label()
    return params
