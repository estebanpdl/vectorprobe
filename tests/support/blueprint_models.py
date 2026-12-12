"""Synthetic models, dated prices and routing facts for drafting and study tests."""

import json

from vectorprobe.providers.openrouter.catalog import sidecar
from . import STUDY_HEADER
from .openrouter import endpoint


DRAFT_MODEL = "orchard-drafter-v1"
MODELS = {"openai": DRAFT_MODEL, "anthropic": "orchard-notes-v1", "gemini": "orchard-leaf-v1",
          "xai": "orchard-sky-v1", "mistral": "orchard-wind-v1", "openrouter": "example/orchard-wind-v1"}
DRAFT_STUDY = STUDY_HEADER + f'[providers.openai]\nmodels = ["{DRAFT_MODEL}"]\n'


def write_draft_prices(directory, *, openai_model=DRAFT_MODEL):
    rates = {"input": "2", "output": "4", "cached": "1", "write_short": "2", "write_long": "2"}
    entries = [
        dict(provider=provider, models=[model], tier="standard", region="global", route="direct",
             retrieved="2025-04-03", sources=["https://prices.test/fixture"], input_limit=32000,
             output_limit=2048, usd_per_million=rates, search_unit="invocation", token_rules="Fixture text rates")
        for provider, model in (MODELS | {"openai": openai_model}).items() if provider != "openrouter"
    ]
    catalog = dict(version="fixture-1", currency="USD", openrouter_endpoint_prices=True, entries=entries)
    (directory / "prices.json").write_text(json.dumps(catalog), encoding="utf-8")


def write_draft_route(settings):
    listing = dict(source="https://router.test/endpoints", input=["text"], output=["text"],
                   endpoints=[endpoint("orchard", "Orchard", max_output=2048)])
    catalog = dict(format=1, retrieved_at="2025-04-03T00:00:00Z", models={MODELS["openrouter"]: listing})
    sidecar(settings).write_text(json.dumps(catalog), encoding="utf-8")
