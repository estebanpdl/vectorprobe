"""Attempt-specific Mistral billing components supplied for offline reconciliation."""

from datetime import date

from .pricing import money, usd
from ..configuration.schema import StudyError, table, text
from ..configuration.study import read_toml


def read_billing_evidence(path):
    data, _ = read_toml(path, parse_float=str)
    rows = table(data, "billing evidence", {"attempts"}).get("attempts")
    if not isinstance(rows, list) or not rows:
        raise StudyError("Billing evidence requires at least one [[attempts]] table")
    result = {}
    for row in rows:
        fields = table(row, "billing attempt", {"attempt_id", "date", "source", "cached_input_tokens", "connector_charge_usd"})
        attempt_id = text(fields.get("attempt_id"), "billing attempt_id")
        if attempt_id in result:
            raise StudyError(f"Duplicate billing evidence for attempt {attempt_id}")
        source = text(fields.get("source"), "billing source")
        try:
            dated = date.fromisoformat(str(fields.get("date", ""))).isoformat()
        except ValueError as exc:
            raise StudyError("Billing evidence date must be YYYY-MM-DD") from exc
        values = {}
        if "cached_input_tokens" in fields:
            cached = fields["cached_input_tokens"]
            if type(cached) is not int or cached < 0:
                raise StudyError("cached_input_tokens must be a nonnegative integer")
            values["cached_input_tokens"] = cached
        if "connector_charge_usd" in fields:
            amount = money(fields["connector_charge_usd"])
            if amount is None:
                raise StudyError("connector_charge_usd must be a finite nonnegative USD amount")
            values["connector_charge_usd"] = usd(amount)
        if not values:
            raise StudyError("Supply cached_input_tokens or connector_charge_usd for each billing attempt")
        result[attempt_id] = {k: {"value": v, "date": dated, "source": source} for k, v in values.items()}
    return result


def merge_components(saved, supplied):
    merged = dict(saved)
    for key, evidence in supplied.items():
        if key in saved:
            if money(evidence["value"]) != money(saved[key]["value"]):
                raise StudyError(f"Billing evidence conflicts with the saved {key}")
        else:
            merged[key] = evidence
    return merged


def cache_usage(usage, evidence):
    if "cached_input_tokens" not in evidence:
        return usage
    total = usage.get("prompt_tokens")
    cached = evidence["cached_input_tokens"]["value"]
    details = usage.get("prompt_tokens_details") or {}
    if type(total) is not int or cached > total:
        raise StudyError("Billed cached input must fit the receipt's prompt_tokens")
    if not isinstance(details, dict) or (details.get("cached_tokens") is not None and details["cached_tokens"] != cached):
        raise StudyError("Billed cached input conflicts with the receipt")
    return usage | {"prompt_tokens_details": details | {"cached_tokens": cached}}
