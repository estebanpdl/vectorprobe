"""Immutable SQLite journals for manual campaigns and their observation revisions."""

from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
import stat

from ..auth import protection
from ..configuration.schema import StudyError
from ..execution.journal import MANUAL_APPLICATION_ID, encode
from ..planning.planner import digest
from .records import SHA256, starter


FORMAT = 1
SCHEMA = """
CREATE TABLE manual_campaign (
    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
    run_id TEXT UNIQUE NOT NULL, study_id TEXT NOT NULL,
    transport TEXT NOT NULL CHECK (transport = 'manual'),
    input_sha256 TEXT NOT NULL, input_format TEXT NOT NULL,
    imported_at TEXT NOT NULL, study_snapshot TEXT NOT NULL
);
CREATE TABLE manual_observations (
    source_row INTEGER PRIMARY KEY, observation_id TEXT NOT NULL UNIQUE,
    revision_id TEXT NOT NULL UNIQUE, supersedes TEXT UNIQUE, record TEXT NOT NULL
);
"""


def namespace(output: Path, study_id: str) -> Path:
    return output / "manual" / digest("manual-study", study_id)


def content_id(record):
    values = {k: v for k, v in record.items() if k not in {"supersedes", "evidence_files"}}
    # Copied filenames and attachment declaration order do not identify the
    # observation. The order of visible GUI sources is part of its content.
    values["evidence_files"] = sorted((e["path"], e["sha256"]) for e in record["evidence_files"])
    return digest("manual-record", values)


def campaign_id(study_id, records):
    rows = sorted((content_id(record), record["supersedes"] or "") for record in records)
    return digest("manual-campaign", [study_id, rows])


@dataclass(frozen=True)
class Revision:
    source_row: int
    observation_id: str
    revision_id: str
    record: dict

    @property
    def supersedes(self):
        return self.record["supersedes"]


def revision(study_id, source_row, record, observation_id=None):
    fingerprint = content_id(record)
    if observation_id is None:
        observation_id = digest("manual-observation", [study_id, fingerprint])
    revision_id = digest("manual-revision", [observation_id, record["supersedes"], fingerprint])
    return Revision(source_row, observation_id, revision_id, record)


@dataclass(frozen=True)
class ManualCampaign:
    directory: Path
    manifest: dict
    revisions: tuple[Revision, ...]


def write_journal(directory, study, run_id, batch, input_format, revisions):
    snapshot = {
        "languages": study.languages, "input_hashes": study.input_hashes,
        "system_prompt_configured": study.system_prompt is not None,
        "queries": [starter(q) | {"narrative": q.narrative, "variant": q.variant, "tags": q.tags}
                    for q in study.queries],
    }
    with closing(sqlite3.connect(directory / "journal.sqlite")) as db:
        db.execute("PRAGMA synchronous=FULL")
        db.executescript(f"BEGIN IMMEDIATE; PRAGMA application_id={MANUAL_APPLICATION_ID}; "
                         f"PRAGMA user_version={FORMAT};" + SCHEMA)
        db.execute("INSERT INTO manual_campaign VALUES (1, ?, ?, 'manual', ?, ?, ?, ?)",
                   (run_id, study.id, batch.input_sha256, input_format,
                    datetime.now(timezone.utc).isoformat(), encode(snapshot)))
        db.executemany("INSERT INTO manual_observations VALUES (?, ?, ?, ?, ?)",
                       ((r.source_row, r.observation_id, r.revision_id, r.supersedes, encode(r.record))
                        for r in revisions))
        db.commit()


def read_manual_campaign(directory: Path, *, study_id=None) -> ManualCampaign:
    path = (directory / "journal.sqlite").absolute()
    if protection.inspect_path(path) is None:
        raise StudyError(f"Missing manual journal in {directory}")
    # Publication closes the SQLite writer before renaming the whole directory.
    # An immutable connection also avoids creating any files while reading.
    with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro&immutable=1", uri=True)) as db:
        db.row_factory = sqlite3.Row
        if (db.execute("PRAGMA application_id").fetchone()[0] != MANUAL_APPLICATION_ID
                or db.execute("PRAGMA user_version").fetchone()[0] != FORMAT):
            raise StudyError(f"Unsupported manual journal in {directory}")
        header = db.execute("SELECT * FROM manual_campaign WHERE singleton=1").fetchone()
        if header is None or header["transport"] != "manual":
            raise StudyError(f"Invalid manual campaign in {directory}")
        saved_study = header["study_id"]
        if study_id is not None and saved_study != study_id:
            raise StudyError("Manual campaign belongs to a different study")
        try:
            manifest = dict(header)
            del manifest["singleton"]
            manifest["study_snapshot"] = json.loads(manifest["study_snapshot"])
            revisions = []
            for row in db.execute("SELECT * FROM manual_observations ORDER BY source_row"):
                record = json.loads(row["record"])
                owner = row["observation_id"] if row["supersedes"] else None
                item = revision(saved_study, row["source_row"], record, owner)
                if (item.observation_id != row["observation_id"] or item.supersedes != row["supersedes"]
                        or item.revision_id != row["revision_id"]):
                    raise StudyError("Manual observation revision fingerprint mismatch")
                revisions.append(item)
            if (not revisions or directory.name != header["run_id"]
                    or campaign_id(saved_study, (r.record for r in revisions)) != header["run_id"]):
                raise StudyError("Manual campaign identity does not match the recorded batch")
        except (KeyError, TypeError, json.JSONDecodeError) as exc:
            raise StudyError("Invalid manual observation journal") from exc
    return ManualCampaign(directory, manifest, tuple(revisions))


def digest_directories(root: Path):
    """List only real, digest-named directories at this level of a published namespace."""
    root_info = protection.inspect_path(root)
    if root_info is not None and stat.S_ISDIR(root_info.st_mode):
        for path in sorted(root.iterdir()):
            if SHA256.fullmatch(path.name):
                info = path.lstat()
                if stat.S_ISDIR(info.st_mode) and not (getattr(info, "st_file_attributes", 0) & 0x400):
                    yield path


def published_campaigns(root: Path, study_id: str | None = None):
    for path in digest_directories(root):
        yield read_manual_campaign(path, study_id=study_id)
