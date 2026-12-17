"""Recalculate derived search and cost fields from finished direct receipts."""

import json
from time import time

from ..execution.attempts import normalize
from ..execution.campaign import locate, read_campaign
from ..execution.journal import connect, encode, timestamp, upgrade, writer_lock
from .mistral_billing import merge_components, read_billing_evidence
from .model_prices import operator_price, with_overrides
from .pricing import INPUT_RATES, load_catalog, snapshot
from ..evidence.evidence import is_error_response
from ..evidence.search_evidence import search_evidence
from ..execution.results import project
from ..execution.forecast_accuracy import publish_accuracy
from ..configuration.schema import StudyError
from .spend import balance
from ..configuration.study import read_toml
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


def _reconcile_receipts(db, campaign, locator, supplied):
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
        if (observed["delivery"] != "received" or not isinstance(body, dict)
                or (observed.get("sdk_receipt") or {}).get("transport_mode") == "fake"):
            continue
        success = success and not is_error_response(status, body, grpc_status)
        settled_gateway = job.provider == "openrouter" and row["state"] == "settled" and observed.get("reported_charge")
        if not (success or settled_gateway):
            continue
        if job.active_revision != row["active_revision"] or encode(request["wire"]) != row["wire"]:
            raise StudyError("Recorded attempt differs from its saved request")
        previous_outcome = json.loads(row["outcome"])
        previous_accounting = json.loads(row["accounting"]) if row["accounting"] else {}
        history = previous_accounting.pop("reconciliation_history", [])
        saved_billing = previous_accounting.get("mistral_billing_evidence", {})
        billing = saved_billing
        if job.provider == "mistral" and row["attempt_id"] in supplied:
            billing = merge_components(saved_billing, supplied.pop(row["attempt_id"]))
        pinned = json.loads(row["price_snapshot"])
        prices = previous_accounting.get("applied_price_snapshot", pinned)
        entry = prices["entry"] or {}
        billed_components = {*INPUT_RATES[job.provider], "output"}
        missing_price = (not entry or any(entry.get("usd_per_million", {}).get(k) is None
                         for k in billed_components.intersection(previous_accounting.get("missing", [])))
                         or (request["web_search"] and entry.get("usd_per_search") is None
                             and "connector_charge_usd" not in billing))
        if row["state"] == "unpriced" and missing_price and job.provider != "openrouter":
            if catalogs is None:
                catalogs = list(_later_catalogs(locator, campaign))
            for catalog in catalogs:
                prices = _supplement(prices, snapshot(catalog, request, as_of=timestamp(row["prepared_at"])[:10]))
        extended = job.provider in {"mistral", "xai", "openrouter"}
        if not extended and not request["web_search"] and prices == pinned:
            continue
        result = previous_outcome
        if job.provider == "openrouter" and success:
            result = normalize(job, observed)
            if "reasoning" in previous_outcome:
                result["reasoning"] = previous_outcome["reasoning"]
        elif request["web_search"]:
            search = search_evidence(job.provider, body, True)
            result = previous_outcome | {"observed": search["observed"], "search_evidence": search}
        state, cost, accounting = account(request, prices, observed, result, mistral_billing=billing)
        if prices != pinned:
            accounting["applied_price_snapshot"] = prices
        previous = (previous_outcome, row["state"], row["cost_usd"], previous_accounting)
        if (result, state, cost, accounting) == previous:
            continue
        if not isinstance(history, list):
            raise StudyError(f"Invalid reconciliation history for attempt {row['attempt_id']}")
        previous_search = previous_outcome.get("search_evidence") or {}
        prior = {"observed": previous_search.get("observed", previous_outcome.get("observed")),
                 "exposure_state": row["state"], "cost_usd": row["cost_usd"]}
        rule = RULE_VERSION
        if extended:
            rule = "adapter-receipts/1"
            prior.update(status=previous_outcome.get("status"), reason=previous_outcome.get("reason"),
                         known_subtotal_usd=previous_accounting.get("known_subtotal_usd"),
                         unbounded_exposure=previous_accounting.get("unbounded_exposure"),
                         missing=previous_accounting.get("missing"))
            if saved_billing:
                prior["mistral_billing_evidence"] = saved_billing
        if prices != previous_accounting.get("applied_price_snapshot", pinned):
            rule = "supplemental-prices/1"
        if billing != saved_billing:
            rule = "mistral-billing/1"
        accounting["reconciliation_history"] = [*history, {
            "reconciled_at": timestamp(time()), "rule_version": rule, "previous": prior,
        }]
        db.execute("UPDATE attempts SET outcome=? WHERE attempt_id=?", (encode(result), row["attempt_id"]))
        db.execute("UPDATE exposures SET state=?, cost_usd=?, accounting=? WHERE attempt_id=?",
                   (state, cost, encode(accounting), row["attempt_id"]))
        changed += 1
    if supplied:
        raise StudyError("Billing evidence requires a successful direct Mistral attempt in this campaign: "
                         + ", ".join(sorted(supplied)))
    return changed


def reconcile(locator, *, billing_evidence=None):
    directory, expected_run = locate(locator)
    with writer_lock(directory, existing=True), connect(directory) as db:
        supplied = read_billing_evidence(billing_evidence) if billing_evidence is not None else {}
        campaign = read_campaign(db, expected_run)
        if not campaign.revision:
            raise StudyError("No admitted campaign to reconcile")
        mode = campaign.manifest["transport_mode"]
        if supplied and mode != "direct":
            raise StudyError("Billing evidence requires a direct campaign")
        upgrade(db, mode)
        with db:
            db.execute("BEGIN IMMEDIATE")
            changed = _reconcile_receipts(db, campaign, locator, supplied) if mode == "direct" else 0
        project(db, directory, campaign, lambda _: None)
        publish_accuracy(db, directory, campaign)
        return directory, changed, balance(db)
