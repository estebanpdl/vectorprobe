"""Local SQLite journal and exclusive campaign ownership."""

from contextlib import contextmanager
from datetime import datetime, timezone
from hashlib import sha256
import errno
import json
import os
from pathlib import Path
import sqlite3
import time

from ..auth import protection
from ..configuration.schema import StudyError


FORMAT = 5
MANUAL_APPLICATION_ID = int.from_bytes(b"VPMJ", "big")
DRAFT_APPLICATION_ID = int.from_bytes(b"VPDJ", "big")
DRAFT_JOURNAL = "draft.sqlite"
DRAFT_REQUIRED = "Use blueprint with the saved settings and job approval to recover a drafting journal."
DISPATCH_REQUIRED = "A dispatch campaign is required. This journal contains manual observations."
ROUTE_LIMITS = """CREATE TABLE IF NOT EXISTS route_limits (
    route TEXT PRIMARY KEY, consecutive INTEGER NOT NULL, retry_at REAL NOT NULL, paused_until REAL NOT NULL)"""
FINISHED_SDK_FIXTURE = """EXISTS (SELECT 1 FROM attempts a WHERE a.attempt_id=exposures.attempt_id
                          AND a.state='finished' AND json_extract(a.observation,'$.sdk_receipt.transport_mode')='fake')"""
PROJECTIONS = ("results.jsonl", "study.snapshot.json", "attempts.jsonl")
FORECASTS = """CREATE TABLE IF NOT EXISTS forecasts (
    forecast_id INTEGER PRIMARY KEY, revision INTEGER NOT NULL REFERENCES revisions,
    command TEXT NOT NULL, frozen_at TEXT NOT NULL, version INTEGER NOT NULL, payload TEXT NOT NULL)"""
SCHEMA = ROUTE_LIMITS + ";\n" + FORECASTS + ";\n" + """
CREATE TABLE revisions (
    revision INTEGER PRIMARY KEY, spec_digest TEXT NOT NULL, manifest_digest TEXT NOT NULL, manifest TEXT NOT NULL
);
CREATE TABLE jobs (
    position INTEGER PRIMARY KEY, job_id TEXT NOT NULL UNIQUE, coordinate TEXT NOT NULL UNIQUE,
    admitted_revision INTEGER NOT NULL REFERENCES revisions, active_revision INTEGER NOT NULL REFERENCES revisions,
    admitted TEXT NOT NULL, active TEXT NOT NULL, normal_limit INTEGER NOT NULL,
    scheduled_at REAL NOT NULL
);
CREATE TABLE attempts (
    attempt_id TEXT PRIMARY KEY, job_id TEXT NOT NULL REFERENCES jobs(job_id),
    ordinal INTEGER NOT NULL, reason TEXT NOT NULL, resend_of_attempt_id TEXT REFERENCES attempts,
    active_revision INTEGER NOT NULL REFERENCES revisions, adapter TEXT NOT NULL, wire TEXT NOT NULL,
    state TEXT NOT NULL, prepared_at REAL NOT NULL, dispatched_at REAL, transport_started_at REAL,
    observed_at REAL, received_at REAL,
    wait_seconds REAL NOT NULL DEFAULT 0, latency_seconds REAL, observation TEXT, outcome TEXT,
    retry_at REAL, forecast_id INTEGER REFERENCES forecasts, UNIQUE(job_id, ordinal)
);
CREATE TABLE exposures (
    job_id TEXT NOT NULL REFERENCES jobs(job_id), attempt_id TEXT UNIQUE REFERENCES attempts,
    state TEXT NOT NULL, cost_usd TEXT, evidence TEXT, reservation_usd TEXT, price_snapshot TEXT,
    pricing_revision INTEGER REFERENCES revisions, accounting TEXT
);
CREATE INDEX job_exposures ON exposures(job_id);
CREATE TABLE cooldowns (provider TEXT PRIMARY KEY, until_time REAL NOT NULL);
"""


def encode(value) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def encode_receipt(value) -> str:
    """Keep malformed provider text as JSON escapes in UTF-8 SQLite records."""
    return encode(value).encode("utf-8", errors="backslashreplace").decode("utf-8")


def timestamp(seconds):
    if seconds is None:
        return None
    try:
        return datetime.fromtimestamp(seconds, timezone.utc).isoformat(timespec="microseconds")
    except (OverflowError, OSError, ValueError):
        # A provider can supply a Retry-After beyond the range of calendar dates.
        return None


def check_directory(directory: Path, *, required=False):
    journal = directory / "journal.sqlite"
    if journal.is_file() and journal.stat().st_size:
        # SQLite stores application_id at byte 68. Check before creating a
        # writer lock. The connection also checks the ID with any WAL applied.
        protection.inspect_path(journal)
        with journal.open("rb") as stream:
            if stream.read(16) == b"SQLite format 3\0":
                stream.seek(68)
                identity = int.from_bytes(stream.read(4), "big")
                if identity == MANUAL_APPLICATION_ID:
                    raise StudyError(DISPATCH_REQUIRED)
                if identity == DRAFT_APPLICATION_ID:
                    raise StudyError(DRAFT_REQUIRED)
        return
    if any((directory / name).exists() for name in (*PROJECTIONS, "results.jsonl.tmp")):
        raise StudyError("Pre-journal fixture preserved. Use a new output directory or run key "
                         "([output].directory or [run].key) for journaled work.")
    if required:
        raise StudyError(f"No campaign journal in {directory}")


def require_dispatch(db, *, drafting=False):
    identity = db.execute("PRAGMA application_id").fetchone()[0]
    if identity == MANUAL_APPLICATION_ID:
        raise StudyError(DISPATCH_REQUIRED)
    if identity == DRAFT_APPLICATION_ID and not drafting:
        raise StudyError(DRAFT_REQUIRED)


@contextmanager
def writer_lock(directory: Path, *, existing=False, wait_seconds=0):
    check_directory(directory, required=existing)
    protection.ensure_home(directory)
    path = directory / ".run.lock"
    protection.inspect_path(path)
    protection.inspect_path(directory / "journal.sqlite")
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_BINARY", 0)
    fd = os.open(path, flags, 0o600)
    try:
        deadline = time.monotonic() + wait_seconds
        while True:
            try:
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError as exc:
                if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                    raise
                if time.monotonic() >= deadline:
                    raise StudyError("Campaign is busy. Retry after the current writer finishes.") from None
                time.sleep(0.05)
        check_directory(directory, required=existing)
        yield
    finally:
        # Closing the descriptor also releases the kernel lock after a process exit.
        os.close(fd)


def enable_wal(db):
    if db.execute("PRAGMA journal_mode=WAL").fetchone()[0] != "wal":
        raise StudyError("Campaign journal requires SQLite write-ahead logging")


def upgrade(db, mode):
    version = db.execute("PRAGMA user_version").fetchone()[0]
    if version == FORMAT:
        return
    with db:
        db.execute("BEGIN IMMEDIATE")
        if version == 1:
            for column in ("reservation_usd TEXT", "price_snapshot TEXT",
                           "pricing_revision INTEGER REFERENCES revisions", "accounting TEXT"):
                db.execute(f"ALTER TABLE exposures ADD COLUMN {column}")
        # Direct attempts reserve before their transport is known. A captured SDK
        # fixture releases that hold while retaining the amount originally admitted.
        correction = """UPDATE exposures SET state='uncharged', cost_usd='0',
                        accounting=json_object('kind','fixture','token_counts',json_extract(accounting,'$.token_counts'))"""
        if version < 3:
            if mode == "fake":
                db.execute(correction + ", reservation_usd='0'")
            else:
                db.execute(correction + f" WHERE {FINISHED_SDK_FIXTURE}")
        db.execute(ROUTE_LIMITS)
        db.execute(FORECASTS)
        if "forecast_id" not in {column[1] for column in db.execute("PRAGMA table_info(attempts)")}:
            db.execute("ALTER TABLE attempts ADD COLUMN forecast_id INTEGER REFERENCES forecasts")
        db.execute(f"PRAGMA user_version={FORMAT}")


@contextmanager
def connect(directory: Path, *, readonly=False, create=False, filename="journal.sqlite"):
    path = (directory / filename).absolute()
    mode = "ro" if readonly else "rwc" if create else "rw"
    db = sqlite3.connect(f"{path.as_uri()}?mode={mode}", uri=True)
    db.row_factory = sqlite3.Row
    try:
        drafting = filename == DRAFT_JOURNAL
        require_dispatch(db, drafting=drafting)
        if drafting:
            db.create_function("sha256_utf8", 1, lambda value: sha256(value.encode("utf-8")).hexdigest(),
                               deterministic=True)
        db.execute("PRAGMA foreign_keys=ON")
        if readonly:
            db.execute("BEGIN")
        else:
            db.execute("PRAGMA synchronous=FULL")
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if create and version == 0 and not db.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone():
            if any((directory / name).exists() for name in PROJECTIONS):
                raise StudyError("Existing projections have no usable journal. Use a new output directory or run key.")
            enable_wal(db)
            application = f"PRAGMA application_id={DRAFT_APPLICATION_ID};" if drafting else ""
            db.executescript(f"BEGIN IMMEDIATE;\n{SCHEMA}\n{application}\nPRAGMA user_version={FORMAT};\nCOMMIT;")
        elif drafting and db.execute("PRAGMA application_id").fetchone()[0] != DRAFT_APPLICATION_ID:
            raise StudyError("The selected journal does not contain a drafting job")
        elif version not in (1, 2, 3, 4, FORMAT):
            raise StudyError("Unsupported campaign journal format")
        yield db
    finally:
        db.close()
