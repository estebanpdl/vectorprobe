"""Commit attempt boundaries, reconcile delivery evidence and select eligible work."""

from dataclasses import asdict, dataclass
from email.utils import parsedate_to_datetime
import json
import math

from .adapter import TransportReceipt
from .campaign import verify_cell
from .journal import encode, encode_receipt
from ..planning import planner
from . import rate_limits
from ..planning.planner import digest
from ..accounting.pricing import money
from ..evidence.evidence import is_error_response, received_error, successful, transport_error_fields
from ..evidence.route_evidence import fallback_charge, gateway_mismatches
from ..evidence.search_evidence import search_evidence
from ..evidence.reasoning_evidence import reasoning_record
from ..configuration.schema import StudyError
from ..configuration.settings import ENDPOINTS
from ..accounting.spend import reserve
from ..accounting.usage import account


def _seconds(value, now):
    try:
        number = float(value)
    except (ValueError, TypeError, OverflowError):
        try:
            number = parsedate_to_datetime(value).timestamp() - now
        except (ValueError, TypeError, AttributeError, OverflowError, OSError):
            return 0.0
    return max(0.0, number) if math.isfinite(number) else 0.0


def retry_hint(observation, now):
    wait = _seconds(observation.get("retry_after"), now)
    body = observation.get("body")
    error = body.get("error") if isinstance(body, dict) else None
    details = error.get("details") if isinstance(error, dict) else None
    for detail in details if isinstance(details, list) else ():
        if isinstance(detail, dict) and detail.get("@type") == "type.googleapis.com/google.rpc.RetryInfo":
            delay = detail.get("retryDelay")
            if isinstance(delay, str) and delay.endswith("s"):
                wait = max(wait, _seconds(delay[:-1], now))
    return wait


def normalize(job, observed):
    delivery, body = observed["delivery"], observed["body"]
    sdk_error = (observed.get("sdk_receipt") or {}).get("sdk_error")
    if delivery == "missing":
        return {"status": "outcome_unknown", "observed": "unknown", "safe_to_retry": False,
                **transport_error_fields(sdk_error, observed["issue"])}
    if delivery == "unsent":
        kind = observed.get("error_class") or "unclassified"
        return {"status": "unsent", "observed": "not_applicable", "safe_to_retry": kind == "transient",
                "error_class": kind, "billing_evidence": {"kind": "proven_unsent", "source": "transport boundary"},
                **transport_error_fields(sdk_error, observed.get("issue"))}
    if delivery != "received":
        raise StudyError("Unknown transport delivery evidence")
    status = observed["http_status"]
    req = job.cell.request
    if is_error_response(status, body, observed.get("grpc_status")):
        result = received_error(job.provider, status, body, search_requested=req["web_search"],
                                grpc_status=observed.get("grpc_status"))
        if (req["region"] or req["route"] or
                (req["endpoint"], req["api_version"]) != ENDPOINTS[job.provider]):
            result.update(billing_evidence=None, safe_to_retry=False)
        evidence = observed.get("billing_evidence")
        if ("gateway_pool" not in req and isinstance(evidence, dict)
                and evidence.get("kind") in {"documented_unbilled", "measured_unbilled"}
                and (not req["web_search"] or evidence.get("scope") == "entire attempt")):
            result.update(billing_evidence=evidence, safe_to_retry=result["error_class"] == "transient")
        charge = observed.get("reported_charge")
        if "gateway_pool" in req:
            charge = fallback_charge(body, charge, failed=True, search=req["web_search"])
        if isinstance(charge, dict) and charge.get("source") and charge.get("currency"):
            amount = money(charge.get("amount"))
            if amount is not None:
                kind = "measured_unbilled" if amount == 0 else "reported_charge"
                result.update(billing_evidence={"kind": kind, "source": charge["source"], "scope": "entire attempt"},
                              safe_to_retry=amount == 0 and result["error_class"] == "transient")
        search = search_evidence(job.provider, body, req["web_search"]) if isinstance(body, dict) else None
        if job.provider == "openrouter" and isinstance(body, dict):
            upstream = (observed.get("sdk_receipt") or {}).get("returned_upstream")
            mismatches = gateway_mismatches(req, body, upstream)
            if mismatches:
                result.update(safe_to_retry=False, reason=", ".join(mismatches))
        capacity_status = status in (429, 503, 529) or observed.get("grpc_status") in ("RESOURCE_EXHAUSTED", "UNAVAILABLE")
        if capacity_status and not result.get("pressure_reason"):
            result["safe_to_retry"] = False
        return result | {"observed": search["observed"] if search else "unknown", "search_evidence": search}
    return successful(job.provider, body, req["web_search"], request=req,
                      upstream=(observed.get("sdk_receipt") or {}).get("returned_upstream")) | {"safe_to_retry": False}


def latest(db, job_id):
    return db.execute("SELECT * FROM attempts WHERE job_id=? ORDER BY ordinal DESC LIMIT 1", (job_id,)).fetchone()


@dataclass(frozen=True)
class Work:
    job_id: str
    reason: str
    due: float = 0
    resend_of: str | None = None
    prepared_id: str | None = None


def eligible(db, job, *, resend=False):
    if not job.cell.dispatchable:
        return None
    attempt = latest(db, job.id)
    if attempt is None:
        return Work(job.id, "initial")
    if attempt["state"] == "prepared":
        return Work(job.id, attempt["reason"], resend_of=attempt["resend_of_attempt_id"],
                    prepared_id=attempt["attempt_id"])
    if attempt["state"] != "finished":
        raise StudyError("Attempt recovery must finish before dispatch")
    outcome = json.loads(attempt["outcome"])
    if outcome["safe_to_retry"] and attempt["ordinal"] < job.normal_limit and attempt["resend_of_attempt_id"] is None:
        return Work(job.id, "retry", attempt["retry_at"] or 0)
    kind = outcome["status"]
    uncertain_error = kind == "received_error" and outcome.get("error_class") == "transient" and not outcome.get("billing_evidence")
    if resend and outcome.get("answer") is None and (kind == "outcome_unknown" or uncertain_error):
        return Work(job.id, "resend_" + kind, attempt["retry_at"] or 0, attempt["attempt_id"])
    return None


def prepare(db, job, work, now, budget, revision, mode):
    with db:
        db.execute("BEGIN IMMEDIATE")
        if work.prepared_id is not None:
            reserve(db, job, work, work.prepared_id, budget, revision, mode)
            return work.prepared_id
        previous = latest(db, job.id)
        ordinal = previous["ordinal"] + 1 if previous else 1
        attempt_id = digest("attempt", {"job_id": job.id, "ordinal": ordinal})
        adapter = f"{job.provider}-direct/1" if mode == "direct" else planner.offline_mapping(job.cell.request)["adapter"]
        db.execute("""INSERT INTO attempts(attempt_id, job_id, ordinal, reason, resend_of_attempt_id,
                      active_revision, adapter, wire, state, prepared_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'prepared', ?)""",
                   (attempt_id, job.id, ordinal, work.reason, work.resend_of, job.active_revision,
                    adapter, encode(job.cell.request["wire"]), now))
        reserve(db, job, work, attempt_id, budget, revision, mode)
    return attempt_id


def mark_dispatched(db, attempt_id, now, wait, *, forecast_id):
    with db:
        # Drafting uses its own approval journal, including pre-forecast formats.
        if forecast_id is None:
            updated = db.execute("""UPDATE attempts SET state='dispatched', dispatched_at=?, wait_seconds=?
                                    WHERE attempt_id=? AND state='prepared'""", (now, wait, attempt_id))
        else:
            updated = db.execute("""UPDATE attempts SET state='dispatched', dispatched_at=?, wait_seconds=?, forecast_id=?
                                    WHERE attempt_id=? AND state='prepared' AND forecast_id IS NULL""",
                                 (now, wait, forecast_id, attempt_id))
        if updated.rowcount != 1:
            raise StudyError("Attempt has already crossed the dispatch boundary")


def receive(db, attempt_id, observation: TransportReceipt, now, latency, started=None):
    with db:
        updated = db.execute("""UPDATE attempts SET state='received', observation=?, observed_at=?, received_at=?,
                                latency_seconds=?, transport_started_at=?
                                WHERE attempt_id=? AND state='dispatched'""",
                             (encode_receipt(asdict(observation)), now, now if observation.delivery == "received" else None,
                              latency, started, attempt_id))
        if updated.rowcount != 1:
            raise StudyError("Receipt has no outstanding dispatch marker")


def finish(db, job, attempt, jitter, mode, rejections, *, study_id=None, recovering=False):
    observed = json.loads(attempt["observation"])
    result = normalize(job, observed)
    upstream = (observed.get("sdk_receipt") or {}).get("returned_upstream")
    result["reasoning"] = reasoning_record(job.cell.request, observed["delivery"], observed["body"], upstream=upstream)
    pressure = result.get("pressure_reason")
    issue = rate_limits.assess_rejection(job.cell.request, observed) if pressure else None
    if issue and (result.get("billing_evidence") or {}).get("kind") == "documented_unbilled":
        result.update(billing_evidence=None, safe_to_retry=False)
    evidence = result.get("billing_evidence")
    stored = db.execute("SELECT price_snapshot, pricing_revision FROM exposures WHERE attempt_id=?",
                        (attempt["attempt_id"],)).fetchone()
    if stored is None:
        raise StudyError("Saved attempt has no exposure record")
    prices = json.loads(stored[0]) if stored[0] else {}
    fixture = mode == "fake" or (observed.get("sdk_receipt") or {}).get("transport_mode") == "fake"
    exposure, cost, accounting = account(job.cell.request, prices, observed, result, fixture=fixture)
    if pressure:
        decision = rate_limits.bounded_retry(job.cell.request, prices, observed, result, accounting, exposure, issue)
        result["retry_policy"] = {"classification": result["error_class"], "reason": pressure, "decision": decision}
    eligible_at = None
    now = attempt["observed_at"]
    minimum = retry_hint(observed, now)
    if result["safe_to_retry"] or result.get("error_class") == "transient":
        backoff = min(60, 2 ** min(6, attempt["ordinal"] - 1))
        delay = max(minimum, backoff) + jitter(0, min(1.0, backoff / 4))
        if pressure:
            delay = max(minimum, min(rate_limits.MAX_WAIT_SECONDS, delay))
        eligible_at = now + delay
        if pressure:
            result["retry_policy"].update(wait_source="server delay" if minimum >= backoff else "exponential backoff",
                                          delay_seconds=eligible_at - now, retry_at=eligible_at,
                                          server_minimum_seconds=minimum,
                                          defer_to_resume=minimum > rate_limits.MAX_WAIT_SECONDS)
    if study_id is not None and not fixture:
        from ..knowledge.ledger import record_api

        # The received state is durable. Recovery checks the receipt ID if finalization is interrupted.
        record_api(study_id, job, attempt, observed, result, accounting, cost, mode=mode,
                   exposure=exposure, pricing_revision=stored["pricing_revision"], recovering=recovering)
    with db:
        rate_limits.record_route(db, job.cell.request, result, now, eligible_at)
        db.execute("UPDATE attempts SET state='finished', outcome=?, retry_at=? WHERE attempt_id=?",
                   (encode_receipt(result), eligible_at, attempt["attempt_id"]))
        db.execute("UPDATE exposures SET state=?, cost_usd=?, evidence=?, accounting=? WHERE attempt_id=?",
                   (exposure, cost, encode(evidence) if evidence else None, encode(accounting), attempt["attempt_id"]))
        if minimum and not pressure and result.get("error_class") == "transient":
            db.execute("""INSERT INTO cooldowns VALUES (?, ?) ON CONFLICT(provider) DO UPDATE
                          SET until_time=max(until_time, excluded.until_time)""", (job.provider, now + minimum))
    rejections.record(job.cell, attempt["attempt_id"], result, observed)
    return result["status"]


def recover(db, campaign, now, jitter, *, study_id=None):
    rows = db.execute("SELECT * FROM attempts WHERE state IN ('dispatched','received') ORDER BY rowid").fetchall()
    for attempt in rows:
        job = campaign.jobs[attempt["job_id"]]
        verify_cell(job.cell, active=False)
        if attempt["active_revision"] != job.active_revision or attempt["wire"] != encode(job.cell.request["wire"]):
            raise StudyError("Recorded attempt differs from the saved request")
        if attempt["state"] == "dispatched":
            missing = TransportReceipt(http_status=None, delivery="missing", issue="Dispatch marker has no durable receipt")
            receive(db, attempt["attempt_id"], missing, now, None)
            attempt = latest(db, attempt["job_id"])
        finish(db, job, attempt, jitter, campaign.manifest["transport_mode"], campaign.rejections,
               study_id=study_id, recovering=True)
