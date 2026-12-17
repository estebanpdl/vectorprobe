"""Resolve dated model advice and exact-model study overrides."""

from datetime import date
from functools import cache
import json
import re

from ..configuration.schema import StudyError, table, text
from ..resources import RESOURCE_ROOT


RULE_FILE = RESOURCE_ROOT / "model_metadata" / "rules-2026-12-15.json"
_ACTIONS = {
    "openai": {"none"}, "mistral": {"none"}, "xai": {"none"},
    "anthropic": {"manual", "adaptive", "disabled", "between_tools"},
    "gemini": {"dynamic", "zero"}, "openrouter": {"gateway_enabled", "gateway_disabled", "none"},
}
_VISIBILITY = {"openai": "responses", "mistral": "automatic", "xai": "xai", "anthropic": "anthropic",
               "gemini": "gemini", "openrouter": "gateway"}
_FLAGS = {"default_enabled", "manual_max", "capture_summary", "native_search", "native_max_uses", "inherit"}
_LISTS = {"controls", "efforts", "exclude_efforts", "levels", "search_excludes"}
_LIMITS = {"budget_min", "budget_max", "temperature_max"}
_FIELDS = _FLAGS | _LISTS | _LIMITS | {"on", "off", "off_search", "default_effort", "visibility",
                                       "sampling", "thinking_sampling", "thinking", "date", "source"}


def overrides(value, provider, where):
    rules = table(value, where, _FIELDS).copy()
    for key, field in rules.items():
        label = f"{where}.{key}"
        if key in _FLAGS:
            if type(field) is not bool:
                raise StudyError(f"{label}: expected a boolean")
        elif key in _LISTS:
            if not isinstance(field, list) or any(not isinstance(v, str) or not v for v in field):
                raise StudyError(f"{label}: expected a list of strings")
        elif key in _LIMITS:
            if type(field) is not int or field < 0:
                raise StudyError(f"{label}: expected a nonnegative integer")
        elif key == "date":
            try:
                rules[key] = date.fromisoformat(str(field)).isoformat()
            except ValueError as exc:
                raise StudyError(f"{label}: expected YYYY-MM-DD") from exc
        else:
            text(field, label)
            if key in ("on", "off", "off_search"):
                actions = {"omit", "unsupported", "unverified"} | _ACTIONS[provider]
                if key == "on":
                    actions -= {"disabled", "zero", "gateway_disabled", "none", "between_tools"}
                else:
                    actions -= {"manual", "adaptive", "dynamic", "gateway_enabled"}
                if field not in actions:
                    raise StudyError(f"{label}: invalid {provider} action {field!r}")
            options = {"visibility": {"none", _VISIBILITY[provider]},
                       "sampling": {"any", "none", "exclusive", "default", "reasoning_off"},
                       "thinking_sampling": {"any", "default"}, "thinking": {"level", "budget", "either"}}
            if key in options and field not in options[key]:
                raise StudyError(f"{label}: invalid rule value {field!r}")
    return rules


@cache
def catalog():
    try:
        data = json.loads(RULE_FILE.read_text("utf-8"))
        for provider in _ACTIONS:
            record = data["providers"][provider]
            for item in (record, *record["models"]):
                if not item["source"].startswith("https://"):
                    raise ValueError("missing source URL")
                date.fromisoformat(item["date"])
                if item is not record:
                    re.compile(item["pattern"])
                if "receipt" in item:
                    text(item["receipt"], f"{RULE_FILE.name}.receipt")
                overrides({k: v for k, v in item.items() if k not in ("models", "pattern", "receipt")},
                          provider, RULE_FILE.name)
        return data
    except (KeyError, TypeError, ValueError, AttributeError, OSError, re.error) as exc:
        raise StudyError(f"Invalid model rules in {RULE_FILE.name}: {exc}") from exc


def _provider_defaults(record):
    return {k: v for k, v in record.items() if k not in ("models", "receipt")}


@cache
def _matches(provider, model):
    record = catalog()["providers"][provider]
    result = _provider_defaults(record)
    for entry in record["models"]:
        if re.match(entry["pattern"], model):
            for key, value in entry.items():
                if key == "exclude_efforts":
                    value = sorted(set(result.get(key, [])) | set(value))
                if key not in ("pattern", "receipt"):
                    result[key] = value
    return result


def resolve(provider, model, override=None):
    defaults = _matches(provider, model)
    if not override:
        return defaults
    if not override.get("inherit", True):
        defaults = _provider_defaults(catalog()["providers"][provider])
    return defaults | override


def for_request(request):
    return resolve(request["provider"], request["model"], request.get("model_rules"))


def rule_source(request, key):
    """Cite the rule that set this particular field, even when several patterns match."""
    override = request.get("model_rules") or {}
    if key in override:
        return dict(source_kind="study TOML", source=override.get("source", "study TOML"), date=override.get("date"))
    record = catalog()["providers"][request["provider"]]
    if override.get("inherit", True):
        for entry in reversed(record["models"]):
            if key in entry and re.match(entry["pattern"], request["model"]):
                record = entry
                break
    return dict(source_kind="rules", source=record["source"], date=record["date"])
