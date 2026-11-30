"""Check compatibility imports without adding the checkout to the installed interpreter."""

from importlib import import_module
from pathlib import Path
import sys


MODULE_ALIASES = (
    ("vectorprobe.exports", "vectorprobe.reporting.exports"),
    ("vectorprobe.export_schema", "vectorprobe.reporting.export_schema"),
    ("vectorprobe.export_sources", "vectorprobe.reporting.export_sources"),
    ("vectorprobe.export_xlsx", "vectorprobe.reporting.export_xlsx"),
    ("vectorprobe.study", "vectorprobe.configuration.study"),
    ("vectorprobe.schema", "vectorprobe.configuration.schema"),
    ("vectorprobe.settings", "vectorprobe.configuration.settings"),
    ("vectorprobe.queries", "vectorprobe.configuration.queries"),
    ("vectorprobe.search_locations", "vectorprobe.configuration.search_locations"),
    ("vectorprobe.planner", "vectorprobe.planning.planner"),
    ("vectorprobe.request_policy", "vectorprobe.planning.request_policy"),
    ("vectorprobe.family_rules", "vectorprobe.model_metadata.family_rules"),
    ("vectorprobe.reasoning_modes", "vectorprobe.model_metadata.reasoning_modes"),
    ("vectorprobe.adapter", "vectorprobe.execution.adapter"),
    ("vectorprobe.journal", "vectorprobe.execution.journal"),
    ("vectorprobe.campaign", "vectorprobe.execution.campaign"),
    ("vectorprobe.attempts", "vectorprobe.execution.attempts"),
    ("vectorprobe.runner", "vectorprobe.execution.runner"),
    ("vectorprobe.rate_limits", "vectorprobe.execution.rate_limits"),
    ("vectorprobe.results", "vectorprobe.execution.results"),
    ("vectorprobe.pricing", "vectorprobe.accounting.pricing"),
    ("vectorprobe.model_prices", "vectorprobe.accounting.model_prices"),
    ("vectorprobe.gateway_search_prices", "vectorprobe.accounting.gateway_search_prices"),
    ("vectorprobe.usage", "vectorprobe.accounting.usage"),
    ("vectorprobe.spend", "vectorprobe.accounting.spend"),
    ("vectorprobe.mistral_billing", "vectorprobe.accounting.mistral_billing"),
    ("vectorprobe.reconcile", "vectorprobe.accounting.reconcile"),
    ("vectorprobe.gateway_catalog", "vectorprobe.providers.openrouter.catalog"),
    ("vectorprobe.gateway_pool", "vectorprobe.providers.openrouter.pool"),
    ("vectorprobe.gateway_search", "vectorprobe.providers.openrouter.search"),
    ("vectorprobe.providers.xai_rpc", "vectorprobe.providers.xai.rpc"),
    ("vectorprobe.providers.evidence", "vectorprobe.evidence.evidence"),
    ("vectorprobe.providers.location_evidence", "vectorprobe.evidence.location_evidence"),
    ("vectorprobe.providers.reasoning_evidence", "vectorprobe.evidence.reasoning_evidence"),
    ("vectorprobe.providers.redaction", "vectorprobe.evidence.redaction"),
    ("vectorprobe.providers.route_evidence", "vectorprobe.evidence.route_evidence"),
    ("vectorprobe.providers.route_search", "vectorprobe.evidence.route_search"),
    ("vectorprobe.providers.search_evidence", "vectorprobe.evidence.search_evidence"),
)


if __name__ == "__main__":
    package_root = Path(sys.argv[1]).resolve()
    for old_path, new_path in MODULE_ALIASES:
        old = import_module(old_path)
        new = import_module(new_path)
        assert old is new, (old_path, new_path)
        assert Path(new.__file__).resolve().is_relative_to(package_root), new.__file__
