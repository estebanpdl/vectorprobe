"""Freeze one versioned cost forecast for the work selected under a campaign lock."""

from dataclasses import asdict, dataclass
from datetime import datetime
from decimal import Decimal
import json

from .duration import Prediction, predict
from .journal import encode, timestamp
from ..accounting.estimates import balance_record, price_selection
from ..accounting.history_forecast import ForecastCell
from ..accounting.history_preview import history_preview
from ..accounting.pricing import snapshot, usd
from ..accounting.spend import Balance, balance
from ..configuration.schema import StudyError
from ..knowledge.evidence import forecast_history
from ..planning.planner import digest


@dataclass(frozen=True)
class Forecast:
    forecast_id: int
    summary: dict
    selected: dict
    items: list
    balance: Balance
    history_preview: dict
    cutoff: datetime
    duration: Prediction

    @property
    def reference(self):
        return self.summary | {"forecast_id": self.forecast_id}


def estimates(items, identities, mode, budget, current, cutoff):
    """Calculate both estimates once for the same ordered jobs and launch prices."""
    history, evidence, attempts = forecast_history((req for _, req, _ in items), cutoff)
    selected, quotes = price_selection(items, mode, budget, current, history)
    cells = [ForecastCell(key, req, language, prices, quote)
             for (key, language), (_, req, prices), quote in zip(identities, items, quotes, strict=True)]
    answers = [row for row in attempts if row["outcome"] == "accepted"]
    preview = history_preview(cells, answers, budget["catalog"], cutoff, evidence["available"])
    return selected, quotes, evidence, preview, attempts


def _prices(db, campaign, work, request):
    if work.prepared_id:
        saved = db.execute("""SELECT price_snapshot, pricing_revision FROM exposures
                              WHERE job_id=? AND attempt_id=?""", (work.job_id, work.prepared_id)).fetchone()
        if saved is None:
            raise StudyError("Prepared attempt has no active reservation")
        if saved["price_snapshot"] is not None:
            return json.loads(saved["price_snapshot"]), saved["pricing_revision"]
    # Legacy prepared intents without a price are priced at first reservation.
    return snapshot(campaign.manifest["policy"]["budget"]["catalog"], request), campaign.revision


def _target(job, work, prices, pricing_revision):
    request = job.cell.request
    return dict(job_id=job.id, active_revision=job.active_revision,
                active_request_digest=job.cell.admission.request_digest,
                provider=job.provider, model=request["model"], route=request.get("route"),
                reason=work.reason, prepared_attempt_id=work.prepared_id,
                resend_of_attempt_id=work.resend_of, price_snapshot=prices, pricing_revision=pricing_revision)


def freeze(db, campaign, command, work, clock, fault, *, resend=False, retry_unsupported=False):
    """Commit before any dispatch marker, including for invocations that select no work."""
    manifest = campaign.manifest
    budget = manifest["policy"]["budget"]
    catalog = budget["catalog"]
    items, targets = [], []
    for intent in work:
        job = campaign.jobs[intent.job_id]
        request = job.cell.request
        prices, revision = _prices(db, campaign, intent, request)
        reason = "new" if command == "run" else ("prepared " if intent.prepared_id else "") + intent.reason
        items.append((reason, request, prices))
        targets.append(_target(job, intent, prices, revision))

    cutoff = timestamp(clock.now())
    current = balance(db)
    identities = [(t["job_id"], campaign.jobs[t["job_id"]].cell.admission.language) for t in targets]
    instant = datetime.fromisoformat(cutoff)
    selected, quotes, evidence, preview, rows = estimates(items, identities, manifest["transport_mode"],
                                                          budget, current, instant)
    duration = predict(items, identities, quotes, rows, instant.timestamp(), current, launch=(db, campaign, work))
    for target, quote in zip(targets, quotes, strict=True):
        target["estimated_usd"] = None if quote.missing else usd(quote.subtotal)
        target["basis"] = {key: usd(value) if isinstance(value, Decimal) else value
                           for key, value in asdict(quote).items()}

    summary = dict(version=1, method="planning_quote", method_version=1, scope="one_dispatch_per_selected_job",
                   calls=selected["calls"], prepared_calls=selected["prepared_calls"],
                   replacements=sum(t["resend_of_attempt_id"] is not None for t in targets),
                   estimated_usd=selected["estimated_usd"], known_subtotal_usd=selected["known_subtotal_usd"],
                   incomplete_calls=selected["incomplete_calls"], range_usd=None, history_available=evidence["available"])
    record = dict(summary, origin="pre_dispatch", run_id=manifest["run_id"], revision=campaign.revision,
                  command=command, transport=manifest["transport_mode"], seed=preview["seed"], history_preview=preview,
                  duration_estimate=duration.report, history_cutoff=cutoff, history_digest=evidence["digest"],
                  history_count=evidence["count"],
                  catalog=catalog["version"], catalog_digest=digest("catalog", catalog), cap_usd=budget.get("max_usd"),
                  resend_unknown=resend, retry_unsupported=retry_unsupported, balance=balance_record(current),
                  selected=selected, targets=targets)
    payload = encode(record)
    with db:
        cursor = db.execute("""INSERT INTO forecasts (revision, command, frozen_at, version, payload)
                               VALUES (?, ?, ?, ?, ?)""",
                            (campaign.revision, command, timestamp(clock.now()), record["version"], payload))
        fault("before_forecast_commit")
    return Forecast(cursor.lastrowid, summary, selected, items, current, preview, instant, duration)
