"""Private replay exclusions share the observation ledger and its commit point."""

from datetime import datetime
import re

from ..configuration.schema import StudyError
from ..configuration.settings import ENDPOINTS
from .observations import timestamp


def known(receipt):
    if not isinstance(receipt, str) or not re.fullmatch("[0-9a-f]{64}", receipt):
        raise StudyError("Expected a 64-character lowercase hexadecimal attempt ID")
    return dict(kind="exclusion", version=1, receipt=receipt)


def cutoff(provider, model):
    return dict(kind="exclusion", version=1, provider=provider, model=model, through=timestamp())


def key(entry):
    if type(entry.get("version")) is int and entry["version"] == 1 and entry.get("kind") == "exclusion":
        if entry.keys() == {"kind", "version", "receipt"}:
            return "excluded", known(entry["receipt"])["receipt"]
        if entry.keys() == {"kind", "version", "provider", "model", "through"}:
            provider, model, through = entry["provider"], entry["model"], entry["through"]
            if ((provider is None or provider in ENDPOINTS)
                    and (model is None or isinstance(model, str) and model)
                    and isinstance(through, str) and datetime.fromisoformat(through).tzinfo is not None):
                return "cutoff", provider, model
    raise StudyError("Invalid knowledge exclusion")


def reason(entries, row):
    if ("excluded", row["receipt"]) in entries:
        return "explicit"
    for provider in (row["provider"], None):
        for model in (row["model"], None):
            rule = entries.get(("cutoff", provider, model))
            if rule and datetime.fromisoformat(row["observed_at"]) <= datetime.fromisoformat(rule["through"]):
                return "forgotten"
    return None
