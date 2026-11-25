"""Rebuild deterministic study, result and attempt projections from the journal."""

from collections import Counter
from contextlib import contextmanager
import json
import os

from .auth.protection import sync_directory
from .journal import encode, timestamp
from .providers.evidence import response_metadata
from .providers.search_evidence import search_evidence, search_record


def results_path(plan):
    return plan.study.output / plan.run_id / "results.jsonl"


@contextmanager
def _projection(directory, name, fault):
    path = directory / name
    stage = directory / (name + ".tmp")
    # The single writer owns these staging names, including leftovers after a crash.
    stage.unlink(missing_ok=True)
    try:
        with stage.open("x", encoding="utf-8", newline="\n") as stream:
            yield stream
            stream.flush()
            os.fsync(stream.fileno())
        fault("before_projection_replace")
        stage.replace(path)
    finally:
        stage.unlink(missing_ok=True)


def _attempt_record(row, job):
    observation = json.loads(row["observation"]) if row["observation"] else {}
    outcome = json.loads(row["outcome"]) if row["outcome"] else {}
    request = job.cell.request
    evidence = outcome.pop("search_evidence", None)
    body = observation.get("body")
    if evidence is None and observation.get("delivery") == "received" and isinstance(body, dict):
        # Finished receipts from older journals can be reinterpreted locally.
        evidence = search_evidence(job.provider, body, request["web_search"])
        outcome["observed"] = evidence["observed"]
    return {
        "attempt_id": row["attempt_id"], "job_id": row["job_id"], "ordinal": row["ordinal"],
        "admission_reason": row["reason"], "resend_of_attempt_id": row["resend_of_attempt_id"],
        "active_revision": row["active_revision"], "adapter": row["adapter"], "sdk_version": None,
        "transport_mode": "fake", "state": row["state"], "status": outcome.get("status", row["state"]),
        "prepared_at": timestamp(row["prepared_at"]), "dispatched_at": timestamp(row["dispatched_at"]),
        "transport_started_at": timestamp(row["transport_started_at"]), "received_at": timestamp(row["received_at"]),
        "ended_at": timestamp(row["observed_at"]),
        "wait_seconds": row["wait_seconds"], "latency_seconds": row["latency_seconds"],
        "raw_request": json.loads(row["wire"]), "raw_response": observation.get("body"),
        "receipt": observation.get("delivery"), "http_status": observation.get("http_status"),
        "retry_after": observation.get("retry_after"), "retry_at": timestamp(row["retry_at"]),
        "retry_not_before_epoch": row["retry_at"],
        "outcome": outcome, "exposure": row["exposure"], "cost_usd": row["cost_usd"],
        "search": search_record(request, observation.get("delivery"), evidence, "offline"),
        "billing_evidence": json.loads(row["evidence"]) if row["evidence"] else None,
    }


def _result(campaign, job, attempts, revisions, exposures):
    active = job.cell.admission
    first = job.original.admission
    selected = attempts[-1] if attempts else {}
    outcome = selected.get("outcome", {})
    raw = selected.get("raw_response")
    body = raw if isinstance(raw, dict) else {}
    supported = active.capability == "supported"
    status = selected.get("status", "pending" if supported else active.capability)
    request = job.cell.request
    metadata = response_metadata(job.provider, body) if selected else {}
    reason = request.get("capability_reason") or ("Saved offline fixture" if supported else "No offline mapping")
    return {
        "schema_version": 1, "transport_mode": "fake", "study_id": campaign.manifest["study_id"],
        **first.identity_fields(), "plan_revision": job.admitted_revision, "spec_digest": revisions[job.admitted_revision],
        "active_revision": job.active_revision, "active_spec_digest": revisions[job.active_revision],
        "active_request_digest": active.request_digest, "admission_capability": first.capability,
        "capability": active.capability, "effective_request": request,
        "capability_matrix": request.get("capability_matrix"), "capability_reason": reason,
        "attempt_id": selected.get("attempt_id"), "attempt_count": len(attempts),
        "normal_attempts_remaining": job.normal_limit - sum(a["resend_of_attempt_id"] is None for a in attempts),
        "outstanding_exposure": exposures, "billing_evidence": selected.get("billing_evidence"),
        "sdk_version": None, "returned_model": metadata.get("returned_model"),
        "returned_model_version": metadata.get("returned_model_version"),
        "returned_upstream": None, "served_region": None, "response_id": metadata.get("response_id"),
        "search": selected["search"] if selected else search_record(request, None, None, "offline"),
        "scheduled_at": timestamp(job.scheduled_at), "started_at": selected.get("transport_started_at"),
        "ended_at": selected.get("ended_at"), "latency_seconds": selected.get("latency_seconds"),
        "provider_created_at": metadata.get("provider_created_at"), "provider_status": metadata.get("finish_reason"),
        "finish_reason": metadata.get("finish_reason"),
        "status": status, "answer": outcome.get("answer"),
        "reason": outcome.get("reason") if supported else reason,
        "error_code": outcome.get("error_code"), "error_message": outcome.get("error_message"),
        "error_class": outcome.get("error_class"), "retry_at": selected.get("retry_at"),
        "usage": metadata.get("usage"), "cost_usd": selected.get("cost_usd"),
        "raw_format": "fixture_json" if selected.get("receipt") == "received" else None,
        "raw_request": selected.get("raw_request"), "raw_response": raw,
    }


def project(db, directory, campaign, fault):
    revisions = {row[0]: row[1] for row in db.execute("SELECT revision, spec_digest FROM revisions ORDER BY revision")}
    counts = Counter()
    snapshot = campaign.manifest | {"revision": campaign.revision, "spec_digest": revisions[campaign.revision],
                                    "revisions": [{"revision": k, "spec_digest": v} for k, v in revisions.items()]}
    with _projection(directory, "study.snapshot.json", fault) as stream:
        stream.write(encode(snapshot) + "\n")
    with _projection(directory, "results.jsonl", fault) as results, _projection(directory, "attempts.jsonl", fault) as ledger:
        for job in campaign.jobs.values():
            rows = db.execute("""SELECT a.*, e.state AS exposure, e.cost_usd, e.evidence
                                 FROM attempts a JOIN exposures e USING(attempt_id)
                                 WHERE a.job_id=? ORDER BY ordinal""", (job.id,))
            attempts = [_attempt_record(row, job) for row in rows]
            for record in attempts:
                ledger.write(encode(record) + "\n")
            exposures = [dict(row) for row in db.execute("""SELECT attempt_id, state, cost_usd FROM exposures
                         WHERE job_id=? AND state IN ('reserved','unresolved') ORDER BY rowid""", (job.id,))]
            result = _result(campaign, job, attempts, revisions, exposures)
            results.write(encode(result) + "\n")
            counts[result["status"]] += 1
    sync_directory(directory)
    return counts
