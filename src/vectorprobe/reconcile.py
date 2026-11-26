"""Recalculate derived search and cost fields from finished direct receipts."""

import json
from time import time

from .campaign import locate, read_campaign
from .journal import connect, encode, timestamp, upgrade, writer_lock
from .providers.evidence import is_error_response
from .providers.search_evidence import search_evidence
from .results import project
from .schema import StudyError
from .spend import balance
from .usage import account


RULE_VERSION = "search-receipts/1"


def _reconcile_receipts(db, campaign):
    changed = 0
    rows = db.execute("""SELECT a.attempt_id, a.job_id, a.observation, a.outcome, a.wire, a.active_revision,
                                e.price_snapshot, e.state, e.cost_usd, e.accounting
                         FROM attempts a JOIN exposures e USING(attempt_id)
                         WHERE a.state='finished' AND e.price_snapshot IS NOT NULL""")
    for row in rows:
        job = campaign.jobs[row["job_id"]]
        request = job.cell.request
        if not request["web_search"]:
            continue
        observed = json.loads(row["observation"])
        body = observed.get("body")
        status = observed.get("http_status")
        grpc_status = observed.get("grpc_status")
        success = grpc_status == "OK" if job.provider == "xai" else type(status) is int and 200 <= status < 300
        if (observed["delivery"] != "received" or not success or not isinstance(body, dict)
                or is_error_response(status, body, grpc_status) or (observed.get("sdk_receipt") or {}).get("transport_mode") == "fake"):
            continue
        if job.active_revision != row["active_revision"] or encode(request["wire"]) != row["wire"]:
            raise StudyError("Recorded attempt differs from its saved request")
        previous_outcome = json.loads(row["outcome"])
        previous_accounting = json.loads(row["accounting"]) if row["accounting"] else {}
        history = previous_accounting.pop("reconciliation_history", [])
        search = search_evidence(job.provider, body, True)
        result = previous_outcome | {"observed": search["observed"], "search_evidence": search}
        state, cost, accounting = account(request, json.loads(row["price_snapshot"]), observed, result)
        previous = (previous_outcome, row["state"], row["cost_usd"], previous_accounting)
        if (result, state, cost, accounting) == previous:
            continue
        if not isinstance(history, list):
            raise StudyError(f"Invalid reconciliation history for attempt {row['attempt_id']}")
        previous_search = previous_outcome.get("search_evidence") or {}
        accounting["reconciliation_history"] = [*history, {
            "reconciled_at": timestamp(time()), "rule_version": RULE_VERSION,
            "previous": {"observed": previous_search.get("observed", previous_outcome.get("observed")),
                         "exposure_state": row["state"], "cost_usd": row["cost_usd"]},
        }]
        db.execute("UPDATE attempts SET outcome=? WHERE attempt_id=?", (encode(result), row["attempt_id"]))
        db.execute("UPDATE exposures SET state=?, cost_usd=?, accounting=? WHERE attempt_id=?",
                   (state, cost, encode(accounting), row["attempt_id"]))
        changed += 1
    return changed


def reconcile(locator):
    directory, expected_run = locate(locator)
    with writer_lock(directory, existing=True), connect(directory) as db:
        campaign = read_campaign(db, expected_run)
        if not campaign.revision:
            raise StudyError("No admitted campaign to reconcile")
        mode = campaign.manifest["transport_mode"]
        upgrade(db, mode)
        with db:
            db.execute("BEGIN IMMEDIATE")
            changed = _reconcile_receipts(db, campaign) if mode == "direct" else 0
        project(db, directory, campaign, lambda _: None)
        return directory, changed, balance(db)
