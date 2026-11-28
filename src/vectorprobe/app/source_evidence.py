"""Project the default takes into source rows and per-domain evidence."""

from collections import Counter, defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import NamedTuple

from .coordinates import ModelRoute, Question
from .data import Coordinate, StudyData


SOURCE_KINDS = ("cited", "search_result", "media")
_STRENGTH = {kind: strength for strength, kind in enumerate(reversed(SOURCE_KINDS), 1)}


class SourceRow(NamedTuple):
    coordinate: Coordinate
    domain: str | None
    kind: str
    rank: int
    title: str
    url: str


@dataclass
class DomainEvidence:
    rows: list[SourceRow] = field(default_factory=list)
    cells: dict[Coordinate, str] = field(default_factory=dict)

    def add(self, row: SourceRow) -> None:
        self.rows.append(row)
        previous = self.cells.get(row.coordinate)
        if _STRENGTH[row.kind] > _STRENGTH.get(previous, 0):
            self.cells[row.coordinate] = row.kind

    def kind_counts(self) -> Counter[str]:
        return Counter(self.cells.values())

    def routes(self) -> set[ModelRoute]:
        return {ModelRoute.from_coordinate(coordinate) for coordinate in self.cells}


def default_source_rows(study: StudyData, question: Question) -> list[SourceRow]:
    """Use study coordinate order and the loader's rank order within each take."""
    rows = []
    for coordinate in question.coordinates:
        take = study.takes[coordinate][0]
        for source in study.sources.get((take.campaign, take.cell["job_id"]), ()):
            if source["kind"] in _STRENGTH:
                rows.append(SourceRow(coordinate, source.get("domain"), source["kind"],
                                      source["rank"], source.get("title") or "", source["url"]))
    return rows


def group_domains(rows: Iterable[SourceRow]) -> dict[str, DomainEvidence]:
    domains = defaultdict(DomainEvidence)
    for row in rows:
        if row.domain:
            domains[row.domain].add(row)
    return dict(sorted(domains.items(), key=lambda item: (-len(item[1].cells), item[0])))
