"""Serialize manual imports and publish each journal together with its evidence."""

from dataclasses import dataclass
from pathlib import Path
import shutil
import stat

from ..auth.protection import sync_directory
from ..configuration.schema import StudyError
from ..configuration.study import load_study, output_locator
from ..execution.journal import writer_lock
from ..knowledge.ledger import record_manual
from .evidence import STAGING_PREFIX, evidence_availability
from .intake import prepare_import
from .journal import (Revision, campaign_id, content_id, namespace, published_campaigns,
                      read_manual_campaign, revision, write_journal)
from .records import coordinates, outside_plan, require_valid


@dataclass(frozen=True)
class _Entry:
    observation_id: str
    revision_id: str
    supersedes: str | None
    coordinates: tuple
    content_id: str


class History:
    def __init__(self, campaigns):
        self.revisions = {}
        self.contents = {}
        children = {}
        for campaign in campaigns:
            for row in campaign.revisions:
                entry = _Entry(row.observation_id, row.revision_id, row.supersedes,
                               coordinates(row.record), content_id(row.record))
                if entry.revision_id in self.revisions:
                    raise StudyError("Duplicate manual revision in published campaigns")
                self.revisions[entry.revision_id] = entry
                self.contents.setdefault(entry.content_id, set()).add(entry.observation_id)
                if entry.supersedes:
                    if entry.supersedes in children:
                        raise StudyError("Published manual revision has multiple successors")
                    children[entry.supersedes] = entry

        for parent, child in children.items():
            previous = self.revisions.get(parent)
            if previous is None or previous.observation_id != child.observation_id:
                raise StudyError("Broken manual observation revision chain")
        self.current = {key: r for key, r in self.revisions.items() if key not in children}
        self.by_coordinate = {r.coordinates: r for r in self.current.values()}
        owners = {r.observation_id for r in self.revisions.values()}
        if (len(self.by_coordinate) != len(self.current)
                or {r.observation_id for r in self.current.values()} != owners
                or len(owners) != len(self.current)):
            raise StudyError("Conflicting current observations in published manual campaigns")
        self.heads = {entry.observation_id: entry.revision_id for entry in self.current.values()}
        self.positions = {}
        for head in self.heads.values():
            chain = []
            item = self.revisions[head]
            while True:
                chain.append(item.revision_id)
                if item.supersedes is None:
                    break
                item = self.revisions[item.supersedes]
            self.positions.update((key, number) for number, key in enumerate(reversed(chain), 1))
        if len(self.positions) != len(self.revisions):
            raise StudyError("Disconnected manual observation revision chain")

    def audit_fields(self, revision):
        head = self.heads[revision.observation_id]
        return {
            "observation_id": revision.observation_id, "observation_revision_id": revision.revision_id,
            "supersedes": revision.supersedes, "revision_number": self.positions[revision.revision_id],
            "current_revision_id": head, "current_revision_number": self.positions[head],
            "is_current_revision": revision.revision_id == head,
        }

    def new_revisions(self, study_id, rows):
        errors, accepted = [], []
        retiring = {r.record["supersedes"] for r in rows if r.record["supersedes"] in self.current}
        for row in rows:
            record = row.record
            previous = record["supersedes"]
            original = self.current.get(previous)
            fingerprint = content_id(record)
            if previous:
                if original is None:
                    message = ("prior manual revision is no longer current" if previous in self.revisions
                               else "no prior manual revision in this study")
                    errors.append(f"row {row.number}, supersedes: {message}")
                    continue
                if fingerprint == original.content_id:
                    errors.append(f"row {row.number}, supersedes: unchanged observation")
                elif self.contents.get(fingerprint, set()) - {original.observation_id}:
                    errors.append(f"row {row.number}, supersedes: unchanged record from another observation")
            elif fingerprint in self.contents:
                errors.append(f"row {row.number}, repetition: unchanged observation carried into a different batch")

            occupied = self.by_coordinate.get(coordinates(record))
            if occupied and (original is None or occupied.revision_id not in retiring):
                errors.append(f"row {row.number}, repetition: coordinates already belong to current revision "
                              f"{occupied.revision_id}")
            accepted.append(revision(study_id, row.number, record, original.observation_id if original else None))
        require_valid(errors)
        return tuple(accepted)


def _plain_directory(path):
    info = path.lstat()
    return stat.S_ISDIR(info.st_mode) and not (getattr(info, "st_file_attributes", 0) & 0x400)


def _clean_staging(root):
    parent = root.resolve(strict=True)
    for path in parent.glob(STAGING_PREFIX + "*"):
        if _plain_directory(path) and path.resolve(strict=True).parent == parent:
            shutil.rmtree(path)


@dataclass(frozen=True)
class ImportResult:
    directory: Path | None
    revisions: tuple[Revision, ...]
    replay: bool = False
    unavailable: int = 0
    plan_warnings: tuple[str, ...] = ()


def import_observations(study_file: Path, path: Path) -> ImportResult:
    output, study_id, _ = output_locator(study_file)
    root = namespace(output, study_id)
    with writer_lock(root, wait_seconds=30):
        study = load_study(study_file)
        if namespace(study.output, study.id) != root:
            raise StudyError("The study ID or output directory changed while acquiring the import lock. Retry the import.")
        _clean_staging(root)
        with prepare_import(study, path, staging_parent=root) as batch:
            if not batch.rows:
                return ImportResult(None, ())
            warnings = tuple(
                f"row {row.number}, {field}: {row.record.get(field, '')!r} not in [gui]"
                for row in batch.rows for field in outside_plan(row.record, study.gui)
            ) if study.gui is not None else ()
            run_id = campaign_id(study.id, (row.record for row in batch.rows))
            destination = root / run_id
            if destination.exists():
                saved = read_manual_campaign(destination, study_id=study.id)
                missing = sum(evidence_availability(destination, ref) == "unavailable"
                              for r in saved.revisions for ref in r.record["evidence_files"])
                return ImportResult(destination, saved.revisions, replay=True, unavailable=missing, plan_warnings=warnings)

            history = History(published_campaigns(root, study.id))
            revisions = history.new_revisions(study.id, batch.rows)
            stage = batch.directory
            write_journal(stage, study, run_id, batch, path.suffix.lower()[1:], revisions)
            require_valid(batch.evidence_errors(study))
            if (stage / "evidence").exists():
                sync_directory(stage / "evidence")
            sync_directory(stage)
            stage.rename(destination)
            sync_directory(root)
            record_manual(study.id, run_id, revisions)
            return ImportResult(destination, revisions, plan_warnings=warnings)
