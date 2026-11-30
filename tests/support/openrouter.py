import json

from vectorprobe.providers.openrouter import catalog as gateway
from . import BASE, FIXTURE_ROOT, ROW


MODEL = "example/new-text-model"


def public_listing():
    endpoint = {"model_id": MODEL, "provider_name": "Example Cloud", "tag": "example/fp8",
                "context_length": 8000, "max_completion_tokens": 300,
                "supported_parameters": ["max_tokens", "reasoning_effort", "tools", "tool_choice"],
                "supports_tool_choice": {"auto": True},
                "pricing": {"prompt": "0.0000004", "completion": "0.0000008", "request": "0.001"}}
    endpoints = [endpoint, endpoint | {"tag": "example/fp4"},
                 endpoint | {"tag": "other/fast", "pricing": {"prompt": "0", "completion": "0"}}]
    return {f"{gateway.ROOT}/models": [{"id": MODEL, "architecture": {"input_modalities": ["text"], "output_modalities": ["text"]},
                                        "reasoning": {"supported_efforts": ["high"], "mandatory": True}}],
            f"{gateway.ROOT}/endpoints/zdr": [{"model_id": MODEL, "tag": r["tag"], "safety_retention": i == 2}
                                              for i, r in enumerate(endpoints)],
            f"{gateway.ROOT}/models/{MODEL}/endpoints": {"id": MODEL, "endpoints": endpoints}}


BEAM = "reflection/beam-1.0-501b-a23b"
NEBIUS = "nebius/fp4"
SKY = "What color is a clear daytime sky? Answer in one word."
PREFERRED = "vendor-a/fp8"
ALTERNATE = "vendor-b/fp4"
ROUTER = f'[providers.openrouter]\nmodels=["{MODEL}"]'
STUDY = BASE.replace('[providers.openai]\nmodels = ["gpt-6-luna"]', ROUTER) + ROW + f'''
[run]
web_search=[false]
transport="direct"
[providers.openrouter.model_settings."{MODEL}"]
route="{PREFERRED}"
'''
ENABLED = STUDY.replace(ROUTER, ROUTER + '\nallow_fallbacks=true')
FIXTURES = FIXTURE_ROOT / "openrouter"


def receipt(name):
    return json.loads((FIXTURES / (name + "-served.json")).read_text("utf-8"))


def endpoint(tag, provider, **fields):
    return {"tag": tag, "provider": provider, "context": 8000, "max_output": 300, "zdr": True,
            "auto_tools": True, "parameters": ["max_tokens", "reasoning", "temperature", "tool_choice", "tools"],
            "native_web_search": True, "reasoning": {"default_enabled": True, "mandatory": False,
                                                     "default_effort": "medium", "supported_efforts": ["none", "medium"]},
            "prices": {"prompt": "1", "completion": "2", "input_cache_read": "0.5", "input_cache_write": None},
            "per_request": "0", **fields}


DEEPSEEK_PRO = "deepseek/deepseek-v4-pro-0813"


def deepseek_listing(study_path):
    efforts = {"mandatory": False, "default_effort": "high", "supported_efforts": ["none", "high"]}
    rows = [endpoint("deepseek", "DeepSeek", reasoning=efforts),
            endpoint("alternate", "Alternate", reasoning=efforts | {"supported_efforts": ["none"]})]
    listing = {"source": "https://example.org/endpoints", "input": ["text"], "output": ["text"], "endpoints": rows}
    snapshot = {"format": 1, "retrieved_at": "2026-10-01T00:00:00Z", "models": {DEEPSEEK_PRO: listing}}
    gateway.sidecar(study_path).write_text(json.dumps(snapshot), encoding="utf-8")
