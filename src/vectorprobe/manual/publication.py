"""Serialize manual imports and publish each journal together with its evidence."""

from dataclasses import dataclass
from pathlib import Path
import re
import shutil
import stat

from ..auth.protection import sync_directory
from ..configuration.schema import StudyError
from ..configuration.study import load_study, output_locator
from ..execution.journal import writer_lock
from .evidence import STAGING_PREFIX, evidence_availability, restricted_directory
from .intake import prepare_import
from .journal import (Revision, campaign_id, content_id, namespace, published_campaigns,
                      read_manual_campaign, revision, write_journal)
from .records import SHA256, coordinates, require_valid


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


def _legacy_stage(path):
    # The old intake only created a temporary directory, its evidence subfolder,
    # digest-named copies and temporary copy files. Preserve unfamiliar material.
    entries = list(path.iterdir())
    if not entries:
        return re.fullmatch(r"[a-z0-9_]{8}", path.name[len(STAGING_PREFIX):]) is not None
    folder = path / "evidence"
    if entries != [folder] or not _plain_directory(folder):
        return False
    return all((SHA256.fullmatch(item.name) or item.name.startswith(".copy-"))
               and stat.S_ISREG(item.lstat().st_mode) for item in folder.iterdir())


def _clean_staging(root, *, legacy=False):
    if legacy:
        try:
            restricted_directory(root)
        except (FileNotFoundError, StudyError):
            return
    parent = root.resolve(strict=True)
    for path in parent.glob(STAGING_PREFIX + "*"):
        try:
            if (_plain_directory(path) and path.resolve(strict=True).parent == parent
                    and (not legacy or _legacy_stage(path))):
                shutil.rmtree(path)
        except FileNotFoundError:
            # Study files can share a source evidence folder and clean the
            # same abandoned legacy directory under their separate output locks.
            continue


@dataclass(frozen=True)
class ImportResult:
    directory: Path | None
    revisions: tuple[Revision, ...]
    replay: bool = False
    unavailable: int = 0


def import_observations(study_file: Path, path: Path) -> ImportResult:
    output, study_id, _ = output_locator(study_file)
    root = namespace(output, study_id)
    with writer_lock(root, wait_seconds=30):
        study = load_study(study_file)
        if namespace(study.output, study.id) != root:
            raise StudyError("The study ID or output directory changed while acquiring the import lock. Retry the import.")
        _clean_staging(root)
        _clean_staging(study.source_path.parent / "ev", legacy=True)
        with prepare_import(study, path, staging_parent=root) as batch:
            if not batch.rows:
                return ImportResult(None, ())
            run_id = campaign_id(study.id, (row.record for row in batch.rows))
            destination = root / run_id
            if destination.exists():
                saved = read_manual_campaign(destination, study_id=study.id)
                missing = sum(evidence_availability(destination, ref) == "unavailable"
                              for r in saved.revisions for ref in r.record["evidence_files"])
                return ImportResult(destination, saved.revisions, replay=True, unavailable=missing)

            history = History(published_campaigns(root, study.id))
            revisions = history.new_revisions(study.id, batch.rows)
            stage = batch.directory
            assert stage is not None  # prepare_import received the publication staging parent.
            write_journal(stage, study, run_id, batch, path.suffix.lower()[1:], revisions)
            require_valid(batch.evidence_errors(study))
            if (stage / "evidence").exists():
                sync_directory(stage / "evidence")
            sync_directory(stage)
            stage.rename(destination)
            sync_directory(root)
            return ImportResult(destination, revisions)
