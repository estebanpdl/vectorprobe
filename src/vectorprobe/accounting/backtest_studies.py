"""Read only explicitly listed journals and retain launch and settlement provenance."""

from dataclasses import dataclass
from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import Path

from .backtest_folds import Observation, utc
from .forecast_backtest import Launch, SampleSource
from ..execution.campaign import read_campaign
from ..knowledge.journals import _records, _snapshot


@dataclass(frozen=True)
class StudyRun:
    campaign: str
    study: str
    role: str
    observations: tuple[Observation, ...]
    launches: dict[str, Launch]
    catalog: dict
    jobs: int


def _availability(record):
    known = [datetime.fromtimestamp(record[k], timezone.utc)
             for k in ("dispatched_at", "received_at", "observed_at") if record[k] is not None]
    details = json.loads(record["accounting"] or "{}")
    # Original measurements cannot be reconstructed reliably from a partial
    # correction log. Withhold this version until the last change was known.
    known.extend(utc(c["reconciled_at"]) for c in details.get("reconciliation_history", []))
    return max(known)


def _read(directory, role):
    with _snapshot(directory) as db:
        campaign = read_campaign(db)
        if not campaign.revision or campaign.manifest["transport_mode"] != "direct":
            raise ValueError("Expected an admitted direct campaign")
        records = dict(_records(db, campaign))
        observations, launches = [], {}
        for record in db.execute("""SELECT attempt_id, dispatched_at, received_at, observed_at,
                                           price_snapshot, accounting
                                    FROM attempts JOIN exposures USING(attempt_id,job_id)
                                    WHERE dispatched_at IS NOT NULL ORDER BY attempt_id"""):
            key = record["attempt_id"]
            entry = records[key]
            if not isinstance(entry, tuple):
                continue
            row, request = entry
            family = " ".join(request["prompt"].casefold().split())
            digest = sha256(family.encode("utf-8")).hexdigest()
            observations.append(Observation(row, _availability(record), digest))
            prices = json.loads(record["price_snapshot"]) if record["price_snapshot"] else None
            launches[key] = Launch(request, prices)
        manifest = campaign.manifest
        catalog = manifest["policy"].get("budget", {}).get("catalog", {})
        return StudyRun(manifest["run_id"], manifest["study_id"], role, tuple(observations),
                        launches, catalog, len(campaign.jobs))


def corpus(path):
    config = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    runs = {}
    receipts = set()
    for role in ("training", "pilots", "holdouts"):
        for name in config.get(role, []):
            run = _read(Path(path).parent / name, role)
            if run.campaign in runs:
                if run != runs[run.campaign]:
                    raise ValueError("Conflicting snapshots or roles for the same campaign")
                continue
            if not receipts.isdisjoint(run.launches):
                raise ValueError("Receipt shared by different campaigns")
            receipts.update(run.launches)
            runs[run.campaign] = run

    source = None
    if sample := config.get("sample"):
        origins = frozenset(sample["campaigns"])
        families = frozenset(o.family for run in runs.values() if run.campaign in origins for o in run.observations)
        source = SampleSource(utc(sample["available_at"]), origins, families, frozenset(sample.get("receipts", [])))
    return runs, source
