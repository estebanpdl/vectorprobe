"""Publish one local fake result per admitted cell, preserving completed output."""

import json
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from .adapter import Outcome, Transport, dispatch
from .planner import Admission, Cell, Comparison, Coordinate, Plan, compare_cells, digest, job_identity, research_digest
from .schema import StudyError


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def results_path(plan: Plan) -> Path:
    return plan.study.output / plan.run_id / "results.jsonl"


def _old_admission(row: dict) -> Admission:
    coord = Coordinate(row["query_id"], row["provider"], row["requested_model"],
                       row["search_requested"], row["repetition_index"])
    if (not all(isinstance(value, str) for value in (coord.query_id, coord.provider, coord.requested_model))
            or type(coord.search_requested) is not bool or type(coord.repetition_index) is not int
            or coord.repetition_index < 1):
        raise ValueError("invalid saved coordinate")
    if (row["request_digest"] != research_digest(row["effective_request"])
            or row["job_id"] != job_identity(row["run_id"], coord, row["request_digest"])):
        raise ValueError("saved request or job identity mismatch; use a new output directory or run key for older fixtures")
    return Admission(row["run_id"], row["job_id"], coord, row["request_digest"], row["language"],
                     row["narrative"], row["variant"], tuple(row["tags"]), row["capability"])


@dataclass
class Preview:
    previous: list[dict]
    comparison: Comparison
    additions: list[Cell]


def preview(plan: Plan) -> Preview:
    path = results_path(plan)
    previous = []
    admissions = []
    try:
        stream = path.open(encoding="utf-8")
    except FileNotFoundError:
        stream = None
    if stream is not None:
        with stream:
            for line, value in enumerate(stream, 1):
                try:
                    row = json.loads(value)
                    if (row["schema_version"] != 1 or row["transport_mode"] != "fake"
                            or row["run_id"] != plan.run_id or type(row["plan_revision"]) is not int
                            or row["plan_revision"] < 1 or not isinstance(row["status"], str)):
                        raise ValueError("incompatible offline result")
                    admissions.append(_old_admission(row))
                    previous.append(row)
                except (KeyError, ValueError, TypeError) as exc:
                    raise StudyError(f"{path}:{line}: invalid result: {exc}") from exc
        if not previous:
            raise StudyError(f"{path}: empty offline result file")
    comparison = compare_cells(admissions, (c.admission for c in plan.cells))
    new = {cell.coordinate for cell in comparison.added}
    return Preview(previous, comparison, [c for c in plan.cells if c.admission.coordinate in new])


def _record(plan: Plan, cell: Cell, revision: int, spec: str, transport: Transport) -> dict:
    a = cell.admission
    req = cell.request
    scheduled = _now()
    started = None
    receipt = None
    if a.capability == "supported":
        started = _now()
        receipt = dispatch(req, transport)
    outcome = receipt.outcome if receipt else Outcome("unverified", "not_applicable",
                                                       reason=f"no offline adapter for {a.coordinate.provider}")
    raw = receipt.response if receipt else None
    body = raw if isinstance(raw, dict) else {}
    return {
        "schema_version": 1, "transport_mode": "fake", "study_id": plan.study.id,
        **a.identity_fields(), "plan_revision": revision, "spec_digest": spec,
        "attempt_id": digest("attempt", {"job_id": a.job_id, "ordinal": 1}) if receipt else None,
        "effective_request": req, "sdk_version": None,
        "returned_model": body.get("model"), "returned_model_version": body.get("model_version"),
        "returned_upstream": None, "served_region": None, "response_id": body.get("id"),
        "search": {"requested": a.coordinate.search_requested, "scope": "offline",
                   "mechanism": "web_search" if receipt and a.coordinate.search_requested else None,
                   "sent": bool(receipt and a.coordinate.search_requested), "observed": outcome.observed},
        "scheduled_at": scheduled, "started_at": started, "ended_at": _now(),
        "provider_created_at": body.get("created_at"), "latency_seconds": receipt.latency_seconds if receipt else None,
        "status": outcome.status, "provider_status": body.get("status"),
        "answer": outcome.answer, "reason": outcome.reason,
        "error_code": outcome.error_code, "error_message": outcome.error_message,
        "usage": body.get("usage"), "cost_usd": None,
        "raw_format": "fixture_json" if receipt else None,
        "raw_request": receipt.wire if receipt else None, "raw_response": raw,
    }


def _write_results(stream, plan: Plan, view: Preview, transport: Transport) -> Counter:
    counts = Counter(row["status"] for row in view.previous)
    if not view.additions:
        return counts
    revision = 1 + max((row["plan_revision"] for row in view.previous), default=0)
    spec = view.comparison.spec_digest

    def write(row):
        stream.write(json.dumps(row, ensure_ascii=False, allow_nan=False, separators=(",", ":")) + "\n")

    for row in view.previous:
        write(row)
    for cell in view.additions:
        row = _record(plan, cell, revision, spec, transport)
        write(row)
        counts[row["status"]] += 1
    return counts


def publish(plan: Plan, transport: Transport, preflight) -> Counter:
    path = results_path(plan)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    stage = path.with_suffix(".jsonl.tmp")
    try:
        stream = stage.open("x", encoding="utf-8", newline="\n")
    except FileExistsError as exc:
        raise StudyError(f"offline publication already in progress or interrupted: {stage}") from exc
    try:
        with stream:
            view = preview(plan)
            preflight(plan, view)
            counts = _write_results(stream, plan, view, transport)
        if view.additions:
            stage.replace(path)
        else:
            stage.unlink()
    except BaseException:
        stage.unlink(missing_ok=True)
        raise
    return counts
