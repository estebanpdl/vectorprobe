"""Synthetic private observations for offline usage forecasts."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from vectorprobe.knowledge import ledger
from vectorprobe.knowledge.observations import attempt_observation, scope
from vectorprobe.planning.planner import digest
from tests.support.blueprint_models import MODELS
from tests.support.openrouter import endpoint
from tests.support.providers import request, target


CUTOFF = datetime(2026, 12, 1, tzinfo=timezone.utc)


def gateway(search=False, *, route="willow/primary", **changes):
    facts = endpoint(route, "Willow", model=MODELS["openrouter"])
    return target("openrouter", search, model=facts["model"], route=route, gateway_endpoint=facts, **changes)


def forecast_catalog():
    """Fixed test rates and usage samples, independent of the installed price list."""
    rates = dict(input="2", cached="1", write_short="2", write_long="3", output="4")
    entries = [
        dict(provider=provider, models=[model], tier="standard", region="global", route="direct",
             usd_per_million=rates, usd_per_search="0.01", input_limit=1_000_000, output_limit=8192)
        for provider, model in MODELS.items() if provider in {"openai", "gemini", "xai"}
    ]
    for entry in entries:
        if entry["provider"] == "xai":
            entry.update(long_input_threshold=200_000,
                         long_context_usd_per_million=dict(input="4", cached="2", output="8"))
    samples = [
        dict(provider=provider, model=MODELS[provider], route="direct", receipts=5, input_floor=120,
             output=48, searches=2) for provider in ("openai", "gemini")
    ]
    samples.append(dict(provider="openrouter", model=MODELS["openrouter"], route="willow/primary",
                        receipts=3, input_floor=80, output=32, searches=2, engine="exa"))
    return dict(version="fixture", entries=entries,
                input_allowances=[dict(provider="openai", model=MODELS["openai"], route="direct", off=5, on=80)],
                search_estimate=dict(date="2026-11-30", source="Synthetic searches", samples=samples),
                openrouter_search=dict(exa_usd_per_call={"auto": "0.007"}, included_results=10,
                                       usd_per_extra_result="0.001", default_results=5))


def make_request(provider="openai", model="orchard", *, search=False, **changes):
    options = dict(prompt="How tall?", system_prompt=None, model=model, web_search=search,
                   generation={"max_output_tokens": 128})
    return request(provider, **(options | changes))


def receipt(req, index=0, *, campaign=0, prompt=None, language="en", age=0, inputs=38, output=12,
            cached=0, repetition=1, route=None, engine=None, searches=None):
    """Build a versioned receipt with a distinct dispatch ID and repeatable prompt identity."""
    if prompt is not None:
        req = req | {"prompt": prompt}
    coord = SimpleNamespace(query_id=req["prompt"], repetition_index=repetition)
    admission = SimpleNamespace(run_id=digest("campaign", campaign), language=language, coordinate=coord)
    job = SimpleNamespace(cell=SimpleNamespace(request=req, admission=admission))
    instant = (CUTOFF - timedelta(days=age)).timestamp()
    key = [campaign, scope(req), req["prompt"], req.get("system_prompt"), index]
    marker = dict(attempt_id=digest("receipt", key), job_id=digest("job", key), adapter=req["provider"] + "-direct/1",
                  ordinal=1, reason="initial", resend_of_attempt_id=None, active_revision=1, state="finished",
                  dispatched_at=instant, transport_started_at=instant, observed_at=instant, latency_seconds=0,
                  wait_seconds=0)
    observed = dict(delivery="received", sdk_receipt={"transport_mode": "direct"}, body={"model": req["model"]})
    outcome = dict(status="answered", answer="A tree.")
    accounting = dict(kind="unpriced", token_counts=dict(input=inputs, output=output, reasoning=None),
                      counts={"input": inputs - cached if inputs is not None and cached is not None else None})
    row = attempt_observation("orchard", job, marker, observed, outcome, accounting, None,
                              mode="direct", exposure="unpriced", pricing_revision=1)
    row["attempt"]["tokens"]["cached_input"] = cached
    search = row["attempt"]["search"]
    if req["provider"] == "openrouter":
        row.update(served_route=route, served_provider="Orchard")
        search["engine"] = engine
        if searches is not None:
            search.update(basis="reported", reported_count=searches, count=searches,
                          observed="used" if searches else "not_used",
                          paths=["$.usage.server_tool_use_details.web_search_requests"])
            if engine:
                search["exa_invocations" if engine == "exa" else "native_units"] = searches
    elif req["provider"] == "openai" and searches is not None:
        search.update(basis="actions" if searches else "non_use", count=searches,
                      observed="used" if searches else "not_used", paths=[f"$.output[{i}]" for i in range(searches)])
    ledger._validate(row)
    return row


def population(req, count, **fields):
    return [receipt(req, i, campaign=i // 5, prompt=f"Tree {i % 5}?", **fields) for i in range(count)]
