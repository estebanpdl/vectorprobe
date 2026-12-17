"""Read committed campaign evidence without giving SQLite a source file handle."""

from contextlib import contextmanager
from hashlib import file_digest
import json
from pathlib import Path
import shutil
import stat
from tempfile import TemporaryDirectory

from ..accounting.pricing import snapshot
from ..accounting.usage import account
from ..auth import protection
from ..configuration.schema import StudyError
from ..execution import attempts, journal
from ..execution.campaign import read_campaign
from ..planning.planner import digest
from .observations import attempt_observation


def _files(directory):
    parts = {}
    for suffix in ("", "-wal", "-journal"):
        path = directory / ("journal.sqlite" + suffix)
        info = protection.inspect_path(path)
        if info is not None:
            if not stat.S_ISREG(info.st_mode):
                raise StudyError("Expected a regular campaign journal or sidecar")
            parts[path] = info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns
    if (directory / "journal.sqlite") not in parts:
        raise StudyError(f"No campaign journal in {directory}")
    return parts


def _digest(path):
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").digest()


@contextmanager
def _snapshot(directory):
    # Even a read-only SQLite connection can create or update a shared-memory
    # index. Rebuild it locally from a stable database and its matching WAL.
    with TemporaryDirectory() as temp:
        copy = Path(temp) / "campaign"
        protection.create_private_directory(copy)
        # A live provider call can leave a stable dispatch marker while the
        # runner waits. Only recover that marker after ruling out a live writer.
        with journal.writer_lock(directory, existing=True):
            parts = _files(directory)
            for source in parts:
                shutil.copyfile(source, copy / source.name)
            if (parts != _files(directory)
                    or any(_digest(source) != _digest(copy / source.name) for source in parts)
                    or parts != _files(directory)):
                raise StudyError("Campaign changed while copying. Retry after the writer finishes.")
        with journal.connect(copy) as db:
            if db.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                raise StudyError("Invalid campaign snapshot")
            yield db


def _legacy_accounting(campaign, job, attempt, observed, outcome):
    # Format 1 predates the accounting column. Use only evidence the
    # campaign retained, and never substitute a new price for a saved cost.
    catalog = campaign.manifest["policy"].get("budget", {}).get("catalog")
    prices = {}
    if attempt["price_snapshot"]:
        prices = json.loads(attempt["price_snapshot"])
    elif catalog and campaign.revision == 1:
        prices = snapshot(catalog, job.cell.request)
    state, cost, details = account(job.cell.request, prices, observed, outcome)
    if (state, cost) == (attempt["exposure"], attempt["cost_usd"]):
        return details
    if attempt["exposure"] == "settled":
        raise StudyError("Cannot verify the original charge kind for a legacy settlement")
    return {"token_counts": details["token_counts"]}


def _project(campaign, attempt):
    job = campaign.jobs[attempt["job_id"]]
    identity = digest("attempt", {"job_id": job.id, "ordinal": attempt["ordinal"]})
    if (identity != attempt["attempt_id"] or attempt["active_revision"] != job.active_revision
            or attempt["wire"] != journal.encode(job.cell.request["wire"])):
        raise StudyError("Recorded attempt differs from the saved request")
    if (attempt["state"] != "finished" or attempt["dispatched_at"] is None
            or attempt["observed_at"] is None or attempt["exposure"] is None):
        raise StudyError("Incomplete dispatch evidence in campaign")
    observed = json.loads(attempt["observation"])
    outcome = json.loads(attempt["outcome"])
    transport = (observed.get("sdk_receipt") or {}).get("transport_mode", "direct")
    if transport == "fake":
        return None
    if transport != "direct":
        raise StudyError("Unknown saved receipt transport mode")
    accounting = (json.loads(attempt["accounting"]) if attempt["accounting"] is not None
                  else _legacy_accounting(campaign, job, attempt, observed, outcome))
    row = attempt_observation(campaign.manifest["study_id"], job, attempt, observed, outcome,
                              accounting, attempt["cost_usd"], mode=campaign.manifest["transport_mode"],
                              exposure=attempt["exposure"], pricing_revision=attempt["pricing_revision"])
    return (row, job.cell.request) if row else None


def _records(db, campaign):
    mode = campaign.manifest["transport_mode"]
    journal.upgrade(db, mode)
    if mode == "direct":
        # No study_id means recovery cannot write knowledge. Only the marker
        # time survives projection for missing receipts, never a replay clock.
        last = db.execute("SELECT max(dispatched_at) FROM attempts").fetchone()[0]
        attempts.recover(db, campaign, last, lambda low, high: low)
    rows = db.execute("""
        SELECT a.*, e.state AS exposure, e.cost_usd, e.accounting, e.pricing_revision, e.price_snapshot
        FROM attempts a LEFT JOIN exposures e ON a.attempt_id=e.attempt_id AND a.job_id=e.job_id
        ORDER BY a.rowid""")
    for attempt in rows:
        if attempt["state"] == "prepared" and attempt["dispatched_at"] is None:
            value = "prepared"
        elif mode == "fake":
            value = "fixture"
        else:
            value = _project(campaign, attempt) or "fixture"
        yield attempt["attempt_id"], value


def read_journal(directory, expected):
    try:
        with _snapshot(directory) as db:
            version = db.execute("PRAGMA user_version").fetchone()[0]
            campaign = read_campaign(db, expected)
            if not campaign.revision:
                raise StudyError("No admitted campaign to backfill")
            cells = {job.id: job.cell.admission.coordinate.query_id for job in campaign.jobs.values()}
            return campaign.manifest["run_id"], version, cells, dict(_records(db, campaign))
    except StudyError:
        raise
    except (KeyError, TypeError, ValueError, OverflowError, AttributeError, RecursionError) as exc:
        raise StudyError("Invalid campaign evidence for backfill") from exc
