"""Validate private attempt measurements before they enter the shared ledger."""

from datetime import datetime
from math import isfinite
import re

from ..accounting.pricing import money
from ..configuration.schema import StudyError
from .metering import SEARCH_UNITS


_ATTEMPT = {
    "job_id", "ordinal", "reason", "previous_attempt_id", "active_revision", "pricing_revision",
    "dispatched_at", "transport_started_at", "latency_seconds", "wait_seconds", "delivery", "outcome",
    "error_class", "language", "repetition_index", "query_digest", "prompt_bytes", "system_bytes",
    "prompt_digest", "served_model", "served_version", "tokens", "search", "exposure", "charge_kind",
    "settled_usd", "known_subtotal_usd",
}
_TOKENS = {
    "input", "billable_input", "cached_input", "cache_write", "write_short", "write_long", "output", "reasoning",
    "non_reasoning_output", "reported_total", "reported_reasoning", "prompt", "tool_prompt",
    "candidates", "thoughts", "completion", "connector",
}
_COUNTS = {"count", "reported_count", "partial_count", "proxy_count", "exa_invocations",
           "native_units", "billed_extra_results"}
_SEARCH = _COUNTS | {"observed", "unit", "basis", "paths", "engine", "tool_charge_usd"}
_PATHS = {
    "openai": r"\$\.output\[\d+\]",
    "anthropic": r"\$\.usage\.server_tool_use\.web_search_requests",
    "gemini": r"\$\.candidates\[\d+\]\.groundingMetadata\.webSearchQueries\[\d+\]",
    "xai": r"\$\.usage\.server_side_tools_used",
    "mistral": r"\$\.usage\.connectors\.web_search",
    "openrouter": r"\$\.(?:error\.metadata\.)?usage\.server_tool_use_details\.web_search_requests",
}


def _require(check):
    if not check:
        raise StudyError("Invalid knowledge attempt")


def _count(value):
    return type(value) is int and 0 <= value < 2**63


def _amount(value):
    return value is None or (isinstance(value, str) and money(value) is not None)


def _search(provider, search):
    _require(isinstance(search, dict) and search.keys() == _SEARCH)
    _require(search["unit"] == SEARCH_UNITS[provider])
    _require(isinstance(search["paths"], list) and
             all(isinstance(p, str) and re.fullmatch(_PATHS[provider], p) for p in search["paths"]))
    _require(all(search[k] is None or _count(search[k]) for k in _COUNTS))
    _require(_amount(search["tool_charge_usd"]))
    _require(search["observed"] in ("unknown", "not_used", "used", "failed"))
    basis, count, engine = search["basis"], search["count"], search["engine"]
    _require(basis in ("reported", "non_use", "actions", "partial", "proxy", "unknown", "conflict"))
    _require((count is not None) == (basis in ("reported", "non_use", "actions")))
    _require((search["proxy_count"] is not None) == (basis == "proxy"))
    _require((search["partial_count"] is not None) == (basis == "partial"))
    if basis == "reported":
        _require(count == search["reported_count"] and bool(search["paths"]))
    if basis == "non_use":
        _require(count == 0 and search["observed"] == "not_used")
    if basis in ("actions", "partial"):
        _require(provider == "openai")
    if provider == "gemini":
        _require(basis in ("proxy", "unknown"))
    else:
        _require(basis != "proxy")
    _require(engine is None or (provider == "openrouter" and engine in ("exa", "native")))
    _require(search["exa_invocations"] == (count if engine == "exa" else None))
    _require(search["native_units"] == (count if engine == "native" else None))
    _require(engine == "exa" or search["billed_extra_results"] is None)


def validate_attempt(row):
    item = row["attempt"]
    _require(isinstance(item, dict) and item.keys() == _ATTEMPT)
    for key in ("job_id", "query_digest", "prompt_digest", "previous_attempt_id"):
        if key != "previous_attempt_id" or item[key] is not None:
            _require(isinstance(item[key], str) and re.fullmatch("[0-9a-f]{64}", item[key]))
    for key in ("active_revision", "ordinal", "repetition_index", "pricing_revision"):
        if key != "pricing_revision" or item[key] is not None:
            _require(_count(item[key]) and item[key] > 0)
    _require(item["reason"] in ("initial", "retry", "resend_outcome_unknown", "resend_received_error",
                                "retry_unsupported", "attempt_unsupported"))
    for key in ("dispatched_at", "transport_started_at"):
        if key != "transport_started_at" or item[key] is not None:
            _require(isinstance(item[key], str) and datetime.fromisoformat(item[key]).tzinfo is not None)
    for key in ("latency_seconds", "wait_seconds"):
        value = item[key]
        _require(value is None or (type(value) in (float, int) and isfinite(value) and value >= 0))
    _require(isinstance(item["language"], str) and item["language"])
    _require(_count(item["prompt_bytes"]) and _count(item["system_bytes"]))
    for key in ("served_model", "served_version"):
        value = item[key]
        _require(value is None or (isinstance(value, str) and re.fullmatch(r"[\w./:+@-]+", value)))
    delivery, status = item["delivery"], item["outcome"]
    _require(item["error_class"] in (None, "transient", "terminal", "unclassified", "local"))
    if delivery == "received":
        _require(status in ("answered", "received_error", "refused", "filtered", "incomplete",
                            "truncated", "route_mismatch", "tool_error", "parse_error"))
        expected = "accepted" if status == "answered" else status
        _require(row["outcome"] in (None, expected) or (status == "received_error" and row["outcome"] == "rejected"))
    else:
        _require((delivery, status) in (("missing", "outcome_unknown"), ("unsent", "unsent")))
        _require(row["outcome"] is None and row["served_route"] is None and row["served_provider"] is None)
    tokens = item["tokens"]
    _require(isinstance(tokens, dict) and tokens.keys() == _TOKENS)
    _require(all(v is None or _count(v) for v in tokens.values()))
    if tokens["write_long"] is not None and tokens["write_short"] is not None:
        _require(tokens["cache_write"] == tokens["write_short"] + tokens["write_long"])
    if tokens["reasoning"] is None:
        _require(tokens["non_reasoning_output"] is None)
    else:
        _require(tokens["reasoning"] == tokens["reported_reasoning"] and
                 tokens["non_reasoning_output"] is not None and
                 tokens["output"] == tokens["reasoning"] + tokens["non_reasoning_output"])
    _search(row["provider"], item["search"])
    _require(_amount(item["known_subtotal_usd"]) and _amount(item["settled_usd"]))
    _require(item["exposure"] in ("settled", "unpriced", "unresolved", "uncharged", "reserved"))
    _require((item["settled_usd"] is not None) == (item["exposure"] in ("settled", "uncharged")))
    _require(item["settled_usd"] == row["cost_usd"])
    if item["exposure"] == "settled":
        _require((row["cost_kind"], item["charge_kind"]) in
                 (("reported", "provider_reported"), ("calculated", "calculated")))
    else:
        _require(item["charge_kind"] == "unpriced")
        if item["exposure"] == "uncharged":
            _require(money(row["cost_usd"]) == 0)
