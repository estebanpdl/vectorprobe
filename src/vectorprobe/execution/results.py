"""Rebuild deterministic study, result and attempt projections from the journal."""

from collections import Counter
from contextlib import contextmanager
import json
import os

from ..auth.protection import sync_directory
from .journal import encode, timestamp
from ..evidence.evidence import response_metadata
from ..evidence.location_evidence import location_record
from ..evidence.provider_errors import ERROR_FIELDS, embedded_policy_rejection, reported_error_fields
from ..evidence.response_steps import response_steps
from ..evidence.route_evidence import executed_engines, gateway_mismatches, gateway_route, serving_evidence
from ..evidence.search_audit import reported_search_raw
from ..evidence.search_evidence import reported_search_queries, search_evidence, search_record
from ..evidence.reasoning_evidence import reasoning_record
from ..accounting.spend import outstanding


def response_fields(provider, body, version):
    """Apply the same receipt projection to journal attempts and older JSONL pairs."""
    if version < 13:
        return {}
    fields = {"search_queries": reported_search_queries(provider, body, include_urls=version >= 14)}
    if version >= 14:
        fields["search_raw"] = reported_search_raw(provider, body)
    if version >= 15:
        fields.update(response_steps(provider, body, queries=fields["search_queries"] or ()))
    return fields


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


def _attempt_record(row, job, mode, dispatch_order=None, *, version, legacy_location):
    observation = json.loads(row["observation"]) if row["observation"] else {}
    outcome = json.loads(row["outcome"]) if row["outcome"] else {}
    request = job.cell.request
    sdk = observation.get("sdk_receipt") or {}
    if mode == "direct":
        mode = sdk.get("transport_mode", mode)
    scope = "offline" if mode == "fake" else "direct"
    raw_request = sdk.get("raw_request") if sdk or mode == "direct" else json.loads(row["wire"])
    accounting = json.loads(row["accounting"]) if row["accounting"] else None
    billing = json.loads(row["evidence"]) if row["evidence"] else None
    cost_kind = (accounting or billing or {}).get("kind", "unknown")
    evidence = outcome.pop("search_evidence", None)
    body = observation.get("body")
    serving = version >= 5
    errors = {}
    if version >= 7:
        if observation.get("delivery") == "received" and outcome.get("status") == "received_error":
            errors = reported_error_fields(job.provider, body, sdk)
            if outcome.get("error_class") == "unclassified" and embedded_policy_rejection(observation.get("http_status"), body):
                outcome["error_class"] = "terminal"
        else:
            errors = dict.fromkeys(ERROR_FIELDS)
    reasoning = outcome.pop("reasoning", None)
    if reasoning is None and "reasoning" in request:
        reasoning = reasoning_record(request, observation.get("delivery"), body, upstream=sdk.get("returned_upstream"))
    if evidence is None and observation.get("delivery") == "received" and isinstance(body, dict):
        # Finished receipts from older journals can be reinterpreted locally.
        evidence = search_evidence(job.provider, body, request["web_search"], execution_engines=serving)
        outcome["observed"] = evidence["observed"]
    elif serving and job.provider == "openrouter" and isinstance(body, dict) and evidence:
        signals = evidence.get("signals") or []
        if not any(s["type"] == "executed_search_engine" for s in signals):
            extra = list(executed_engines(body))
            if extra:
                observed = "failed" if evidence.get("observed") == "failed" else "used"
                evidence = evidence | {"signals": [*signals, *extra], "observed": observed,
                                       "off_condition_evidence": not request["web_search"] or evidence.get("off_condition_evidence")}
                outcome["observed"] = observed
    search = search_record(request, observation.get("delivery"), evidence, scope, legacy_engines=not serving)
    routing = {}
    if job.provider == "openrouter":
        data = body if isinstance(body, dict) else {}
        if serving:
            header = sdk.get("upstream_header")
            source = "header.x-openrouter-provider"
            if not header and sdk.get("returned_upstream") != response_metadata("openrouter", data)["returned_upstream"]:
                header, source = sdk.get("returned_upstream"), "sdk_receipt.returned_upstream"
            route = serving_evidence(request, data, header, upstream_source=source,
                                     failed=outcome.get("status") == "received_error")
        else:
            route = gateway_route(request, data, sdk.get("returned_upstream"))
        routing["gateway_route"] = route
    if serving:
        route = routing.get("gateway_route", {})
        routing.update(served_differs_from_requested=route.get("served_differs_from_requested"),
                       served_route_precision=route.get("served_route_precision"))
    return {
        "attempt_id": row["attempt_id"], "job_id": row["job_id"], "ordinal": row["ordinal"],
        "admission_reason": row["reason"], "resend_of_attempt_id": row["resend_of_attempt_id"],
        "active_revision": row["active_revision"], "adapter": sdk.get("adapter", row["adapter"]),
        "sdk_version": sdk.get("sdk_version"), "request_id": sdk.get("request_id"),
        "transport_mode": mode, "state": row["state"], "status": outcome.get("status", row["state"]),
        "reasoning": reasoning, "request_timeout": sdk.get("request_timeout", request.get("request_timeout")),
        "dispatch_order": dispatch_order,
        "prepared_at": timestamp(row["prepared_at"]), "dispatched_at": timestamp(row["dispatched_at"]),
        "transport_started_at": timestamp(row["transport_started_at"]), "received_at": timestamp(row["received_at"]),
        "ended_at": timestamp(row["observed_at"]),
        "wait_seconds": row["wait_seconds"], "latency_seconds": row["latency_seconds"],
        "raw_request": raw_request, "raw_response": observation.get("body"),
        "raw_format": sdk.get("raw_format", "fixture_json" if mode == "fake" and observation.get("delivery") == "received" else None),
        "raw_issue": sdk.get("raw_issue", observation.get("issue")), "raw_text_excerpt": sdk.get("raw_text_excerpt"),
        **({"sdk_error": sdk["sdk_error"]} if "sdk_error" in sdk else {}),
        "receipt": observation.get("delivery"), "http_status": observation.get("http_status"),
        "grpc_status": observation.get("grpc_status"), "returned_upstream": sdk.get("returned_upstream"),
        **routing, **errors,
        "served_region": sdk.get("served_region"),
        "retry_after": observation.get("retry_after"), "retry_at": timestamp(row["retry_at"]),
        "retry_not_before_epoch": row["retry_at"],
        "outcome": outcome, "exposure": row["exposure"], "cost_usd": row["cost_usd"],
        "pricing_revision": row["pricing_revision"], "reservation_usd": row["reservation_usd"],
        "price_snapshot": json.loads(row["price_snapshot"]) if row["price_snapshot"] else None,
        "accounting": accounting, "cost_kind": cost_kind,
        "search": search,
        **response_fields(job.provider, body, version),
        **(location_record(request, raw_request, body, observation.get("delivery"), search,
                           dispatch_marked=row["dispatched_at"] is not None, legacy_campaign=legacy_location)
           if version >= 6 else {}),
        "billing_evidence": billing,
    }


def _result(campaign, job, attempts, revisions, exposures, version):
    active = job.cell.admission
    first = job.original.admission
    selected = attempts[-1] if attempts else {}
    outcome = selected.get("outcome", {})
    raw = selected.get("raw_response")
    body = raw if isinstance(raw, dict) else {}
    rejection = campaign.rejections.reason(job.cell) if not selected else None
    status = selected.get("status", "pending" if job.cell.dispatchable else active.capability)
    if rejection:
        status = "unsupported"
    request = job.cell.request
    metadata = response_metadata(job.provider, body) if selected else {}
    upstream = selected.get("returned_upstream") or metadata.get("returned_upstream")
    route_evidence = None
    routing = {}
    serving = version >= 5
    if job.provider == "openrouter":
        route = selected.get("gateway_route") or (serving_evidence(request, body) if serving else gateway_route(request, body, upstream))
        routing["gateway_route"] = route
        route_evidence = "unreported"
        if status == "route_mismatch" or (request.get("route") and gateway_mismatches(request, body, upstream, execution_engines=serving)):
            route_evidence = "mismatch"
        elif serving:
            route_evidence = route["granularity"]
        elif route["reported_endpoint"] and route["reported_endpoint"].casefold() == (request.get("route") or "").casefold():
            route_evidence = "exact_endpoint"
        elif isinstance(upstream, str):
            route_evidence = "provider_only"
    if serving:
        route = routing.get("gateway_route", {})
        routing.update(served_differs_from_requested=route.get("served_differs_from_requested"),
                       listed_route_precision=route.get("listed_route_precision"),
                       served_route_precision=route.get("served_route_precision"))
    reason = rejection or request.get("capability_reason") or (
        "Saved offline fixture" if job.cell.dispatchable else "No offline mapping")
    mode = selected.get("transport_mode", campaign.manifest["transport_mode"])
    search = selected.get("search") or search_record(request, None, None, "offline" if mode == "fake" else "direct",
                                                    legacy_engines=not serving)
    location = {}
    if version >= 6:
        location = ({k: v for k, v in selected.items() if k.startswith("search_location_")}
                    if selected else location_record(request, None, None, None, search,
                                                     legacy_campaign=campaign.manifest.get("cell_export_schema", 4) < 6))
    return {
        "schema_version": 1, "transport_mode": mode, "study_id": campaign.manifest["study_id"],
        **first.identity_fields(), "plan_revision": job.admitted_revision, "spec_digest": revisions[job.admitted_revision],
        "active_revision": job.active_revision, "active_spec_digest": revisions[job.active_revision],
        "active_request_digest": active.request_digest, "admission_capability": first.capability,
        "capability": active.capability, "effective_request": request,
        "reasoning": selected.get("reasoning") if selected else reasoning_record(request),
        "request_timeout": selected.get("request_timeout", request.get("request_timeout")),
        "dispatch_order": selected.get("dispatch_order"),
        "capability_matrix": request.get("capability_matrix"), "capability_reason": reason,
        "attempt_id": selected.get("attempt_id"), "attempt_count": len(attempts),
        **(campaign.rejections.control_fields(job.cell, selected.get("attempt_id")) if version >= 12 else {}),
        "normal_attempts_remaining": max(0, job.normal_limit - len(attempts)),
        "outstanding_exposure": exposures, "billing_evidence": selected.get("billing_evidence"),
        "sdk_version": selected.get("sdk_version"), "request_id": selected.get("request_id"),
        "returned_model": metadata.get("returned_model"),
        "returned_model_version": metadata.get("returned_model_version"),
        "returned_upstream": upstream, "route_evidence": route_evidence, **routing,
        "served_region": selected.get("served_region") or metadata.get("served_region"),
        "http_status": selected.get("http_status"), "grpc_status": selected.get("grpc_status"),
        "response_id": metadata.get("response_id"),
        "search": search, **location,
        **({"search_queries": selected.get("search_queries")} if version >= 13 else {}),
        **({"search_raw": selected.get("search_raw")} if version >= 14 else {}),
        **({"steps": selected.get("steps"), "unordered_steps": selected.get("unordered_steps")} if version >= 15 else {}),
        "scheduled_at": timestamp(job.scheduled_at), "started_at": selected.get("transport_started_at"),
        "ended_at": selected.get("ended_at"), "latency_seconds": selected.get("latency_seconds"),
        "provider_created_at": metadata.get("provider_created_at"), "provider_status": metadata.get("finish_reason"),
        "finish_reason": metadata.get("finish_reason"),
        "status": status, "answer": outcome.get("answer"),
        "reason": outcome.get("reason") if selected or status == "pending" else reason,
        "error_code": outcome.get("error_code"), "error_message": outcome.get("error_message"),
        **({"sdk_error": selected["sdk_error"]} if "sdk_error" in selected else {}),
        "error_class": outcome.get("error_class"), "retry_at": selected.get("retry_at"),
        **({field: selected.get(field) for field in ERROR_FIELDS} if version >= 7 else {}),
        "usage": metadata.get("usage"), "cost_usd": selected.get("cost_usd"),
        "token_counts": (selected.get("accounting") or {}).get("token_counts"),
        "cost_kind": selected.get("cost_kind", "unknown"), "accounting": selected.get("accounting"),
        "raw_format": selected.get("raw_format"), "raw_issue": selected.get("raw_issue"),
        "raw_text_excerpt": selected.get("raw_text_excerpt"),
        "raw_request": selected.get("raw_request"), "raw_response": raw,
    }


def revision_digests(db):
    return dict(db.execute("SELECT revision, spec_digest FROM revisions ORDER BY revision"))


def cell_records(db, campaign, revisions, *, version=None):
    """Yield the result and its ordered attempt ledger from the same journal view."""
    saved_version = campaign.manifest.get("cell_export_schema", 4)
    if version is None:
        version = saved_version
    order = {row[0]: i for i, row in enumerate(db.execute(
        "SELECT attempt_id FROM attempts WHERE dispatched_at IS NOT NULL ORDER BY dispatched_at, rowid"), 1)}
    for position, job in enumerate(campaign.jobs.values(), 1):
        rows = db.execute("""SELECT a.*, e.state AS exposure, e.cost_usd, e.evidence, e.reservation_usd,
                                    e.price_snapshot, e.pricing_revision, e.accounting
                             FROM attempts a JOIN exposures e USING(attempt_id)
                             WHERE a.job_id=? ORDER BY ordinal""", (job.id,))
        attempts = [_attempt_record(row, job, campaign.manifest["transport_mode"], order.get(row["attempt_id"]),
                                    version=version, legacy_location=saved_version < 6)
                    for row in rows]
        result = _result(campaign, job, attempts, revisions, outstanding(db, job.id), version)
        result["planned_order"] = position
        yield result, attempts


def project(db, directory, campaign, fault, *, version=None):
    revisions = revision_digests(db)
    counts = Counter()
    snapshot = campaign.manifest | {"revision": campaign.revision, "spec_digest": revisions[campaign.revision],
                                    "revisions": [{"revision": k, "spec_digest": v} for k, v in revisions.items()]}
    with _projection(directory, "study.snapshot.json", fault) as stream:
        stream.write(encode(snapshot) + "\n")
    with _projection(directory, "results.jsonl", fault) as results, _projection(directory, "attempts.jsonl", fault) as ledger:
        for result, attempts in cell_records(db, campaign, revisions, version=version):
            for record in attempts:
                ledger.write(encode(record) + "\n")
            results.write(encode(result) + "\n")
            counts[result["status"]] += 1
    sync_directory(directory)
    return counts
