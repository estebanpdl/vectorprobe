"""Load GUI observations, their ordered evidence and study-wide coverage snapshots."""

from collections import defaultdict
from dataclasses import dataclass, field
import json

from ..manual.records import SHA256
from ..reporting.manual_projection import PromptPairs, prompt_key
from .export_files import ExportError, Take


@dataclass
class ManualData:
    current: dict[str, Take] = field(default_factory=dict)
    history: dict[str, tuple[Take, ...]] = field(default_factory=dict)
    sources: dict[str, tuple[dict, ...]] = field(default_factory=dict)
    coverage: dict[tuple[str, str, str], str] = field(default_factory=dict)

    def observations(self, *, surface=None, ui_search_shown=None, ui_reasoning_shown=None, include_history=False):
        """Filter GUI takes by their own displayed controls, preserving repetitions."""
        takes = self.current.values()
        if include_history:
            takes = (take for group in self.history.values() for take in group)
        filters = dict(surface=surface, ui_search_shown=ui_search_shown, ui_reasoning_shown=ui_reasoning_shown)
        return tuple(take for take in takes
                     if all(value is None or take.cell[key] == value for key, value in filters.items()))


class ManualIndex:
    def __init__(self):
        self.revisions = {}
        self.heads = {}
        self.sources = {}
        self.coverage = {}
        self.coverage_stamp = (-1, -1)

    def add_pair(self, campaign, rows, sources, stamp):
        revisions, coverage = {}, {}
        generation = None
        for row in rows:
            if row["row_kind"] == "manual_coverage":
                key = row["surface"], row["query_id"], row["language"]
                count = row["manual_campaign_count"]
                if (key in coverage or row["coverage_state"] not in {"observed", "not observed"}
                        or type(count) is not int or count < 0 or generation not in (None, count)
                        or (count == 0 and row["coverage_state"] == "observed")):
                    raise ExportError(f"Inconsistent manual coverage in {campaign}.")
                coverage[key], generation = row["coverage_state"], count
                continue
            revision = row["observation_revision_id"]
            head = row["current_revision_id"]
            owner = row["observation_id"]
            position, length = row["revision_number"], row["current_revision_number"]
            if (not all(isinstance(k, str) and SHA256.fullmatch(k) for k in (revision, head, owner))
                    or revision in revisions or type(position) is not int or type(length) is not int
                    or not 1 <= position <= length or (position == length) != (revision == head)
                    or type(row["source_count"]) is not int or row["source_count"] < 0
                    or row["is_current_revision"] != (head == revision)):
                raise ExportError(f"Inconsistent manual revision in {campaign}: {revision}.")
            revisions[revision] = row
            previous = self.heads.get(owner)
            if previous and previous[0] == length and previous[1] != head:
                raise ExportError(f"Conflicting current revisions for observation {owner}.")
            if previous is None or length > previous[0]:
                self.heads[owner] = length, head

        if generation is not None and (generation, stamp) > self.coverage_stamp:
            self.coverage_stamp = generation, stamp
            self.coverage = coverage
        ranked = defaultdict(list)
        for source in sources:
            revision = source["observation_revision_id"]
            row = revisions.get(revision)
            if (row is None or source["job_id"] is not None or source["attempt_id"] is not None
                    or type(source["rank"]) is not int
                    or any(source[k] != row[k] for k in ("run_id", "study_id", "query_id", "language"))):
                raise ExportError(f"Source does not match its observation revision in {campaign}: {revision}.")
            ranked[revision].append(source)
        for revision, row in revisions.items():
            items = sorted(ranked[revision], key=lambda source: source["rank"])
            if len(items) != row["source_count"] or any(item["rank"] != i for i, item in enumerate(items, 1)):
                raise ExportError(f"Source ranks or count differ from observation {revision} in {campaign}.")
            # Overlapping exports may describe the same revision before and after a retained file went missing.
            if revision not in self.revisions or stamp > self.revisions[revision][0]:
                if isinstance(row["account_context"], str):
                    row["account_context"] = json.loads(row["account_context"])
                self.revisions[revision] = stamp, Take(campaign, row)
                self.sources[revision] = tuple(items)

    def finish(self, api):
        pairs = PromptPairs()
        groups, current = defaultdict(list), {}
        for _, take in self.revisions.values():
            row = take.cell
            length, head = self.heads[row["observation_id"]]
            row.update(current_revision_id=head, current_revision_number=length,
                       is_current_revision=row["observation_revision_id"] == head)
            groups[row["observation_id"]].append(take)
            if row["is_current_revision"]:
                current[row["observation_id"]] = take
            pairs.manual.add(prompt_key(row))
        for takes in api.values():
            for take in takes:
                pairs.add_api(take.cell)
                pairs.annotate(take.cell)
        for _, take in self.revisions.values():
            pairs.annotate(take.cell)
        history = {owner: tuple(sorted(group, key=lambda t: t.cell["revision_number"], reverse=True))
                   for owner, group in groups.items()}
        return ManualData(current, history, self.sources, self.coverage)
