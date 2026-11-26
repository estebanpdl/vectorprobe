"""Recalculate derived search and cost fields from finished direct receipts."""

import json
from time import time

from .campaign import locate, read_campaign
from .journal import connect, encode, timestamp, upgrade, writer_lock
from .model_prices import operator_price, with_overrides
from .pricing import INPUT_RATES, load_catalog, snapshot
from .providers.evidence import is_error_response
from .providers.search_evidence import search_evidence
from .results import project
from .schema import StudyError
from .spend import balance
from .study import read_toml
from .usage import account


RULE_VERSION = "search-receipts/1"


def _later_catalogs(locator, campaign):
    saved = campaign.manifest.get("policy", {}).get("budget", {}).get("catalog")
    raw = {} if locator.is_dir() else read_toml(locator)[0]
    path = raw.get("budget", {}).get("price_catalog")
    catalog = load_catalog(locator.parent / path) if path else saved or load_catalog()
    overrides = [(p, m, operator_price(p, m, opts["price"]))
                 for p, config in raw.get("providers", {}).items()
                 for m, opts in config.get("model_settings", {}).items() if "price" in opts]
    yield with_overrides(catalog, overrides) if overrides else catalog
    yield load_catalog()


def _supplement(original, candidate):
    """Fill only unpublished rates. Keep every previously pinned billing component."""
    old, new = original["entry"], candidate["entry"]
    if not new:
        return original
    if not old:
        return candidate
    entry = dict(old)
    supplements = dict(old.get("supplemental_token_tariffs", {}))
    for key in ("usd_per_million", "long_context_usd_per_million"):
        if key not in old and key != "usd_per_million":
            continue
        rates = dict(old.get(key, {}))
        for component, value in new.get(key, {}).items():
            if rates.get(component) is None and value is not None:
                rates[component] = value
                if key == "usd_per_million":
                    supplements[component] = {k: new[k] for k in ("usd_per_million", "long_context_usd_per_million",
                                              "long_input_threshold", "flat_usd_per_million", "sources", "retrieved", "operator_supplied") if k in new}
        entry[key] = rates
    if supplements:
        entry["supplemental_token_tariffs"] = supplements
    if old.get("usd_per_search") is None and new.get("usd_per_search") is not None:
        entry["usd_per_search"] = new["usd_per_search"]
    if entry == old:
        return original
    entry["supplemental_source"] = {k: new[k] for k in ("retrieved", "sources", "operator_supplied") if k in new}
    return {"version": candidate["version"], "entry": entry}


def _reconcile_receipts(db, campaign, locator):
    changed = 0
    catalogs = None
    rows = db.execute("""SELECT a.attempt_id, a.job_id, a.observation, a.outcome, a.wire, a.active_revision, a.prepared_at,
                                e.price_snapshot, e.state, e.cost_usd, e.accounting
                         FROM attempts a JOIN exposures e USING(attempt_id)
                         WHERE a.state='finished' AND e.price_snapshot IS NOT NULL""")
    for row in rows:
        job = campaign.jobs[row["job_id"]]
        request = job.cell.request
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
        pinned = json.loads(row["price_snapshot"])
        prices = previous_accounting.get("applied_price_snapshot", pinned)
        entry = prices["entry"] or {}
        billed_components = {*INPUT_RATES[job.provider], "output"}
        missing_price = (not entry or any(entry.get("usd_per_million", {}).get(k) is None
                         for k in billed_components.intersection(previous_accounting.get("missing", [])))
                         or (request["web_search"] and entry.get("usd_per_search") is None))
        if row["state"] == "unpriced" and missing_price and job.provider != "openrouter":
            if catalogs is None:
                catalogs = list(_later_catalogs(locator, campaign))
            for catalog in catalogs:
                prices = _supplement(prices, snapshot(catalog, request, as_of=timestamp(row["prepared_at"])[:10]))
        if not request["web_search"] and prices == pinned:
            continue
        result = previous_outcome
        if request["web_search"]:
            search = search_evidence(job.provider, body, True)
            result = previous_outcome | {"observed": search["observed"], "search_evidence": search}
        state, cost, accounting = account(request, prices, observed, result)
        if prices != pinned:
            accounting["applied_price_snapshot"] = prices
        previous = (previous_outcome, row["state"], row["cost_usd"], previous_accounting)
        if (result, state, cost, accounting) == previous:
            continue
        if not isinstance(history, list):
            raise StudyError(f"Invalid reconciliation history for attempt {row['attempt_id']}")
        previous_search = previous_outcome.get("search_evidence") or {}
        accounting["reconciliation_history"] = [*history, {
            "reconciled_at": timestamp(time()), "rule_version": "supplemental-prices/1" if prices != pinned else RULE_VERSION,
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
            changed = _reconcile_receipts(db, campaign, locator) if mode == "direct" else 0
        project(db, directory, campaign, lambda _: None)
        return directory, changed, balance(db)
