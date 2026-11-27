"""Ordered analytical columns and their sources in a result or attempt projection."""

from typing import NamedTuple

from .journal import encode


class Column(NamedTuple):
    name: str
    kind: str = "text"
    source: str = ""


BLOCK_FIELDS = (Column("path"), Column("kind"), Column("text"))
OCCURRENCE_FIELDS = (Column("kind"), Column("path"), Column("url"), Column("title"))

ATTEMPT_FIELDS = (
    Column("attempt_id"), Column("ordinal", "int"), Column("active_revision", "int"),
    Column("admission_reason"), Column("resend_of_attempt_id"), Column("dispatch_order", "int"),
    Column("dispatch_state", source="state"), Column("delivery", source="receipt"), Column("status"),
    Column("http_status", "int"), Column("grpc_status"), Column("finish_reason"),
    Column("latency_seconds", "float"), Column("request_timeout_seconds", "int", "request_timeout.seconds"),
    Column("transport_timeout_seconds", "int", "request_timeout.transport_seconds"),
    Column("worker_timeout_seconds", "int", "request_timeout.worker_seconds"),
    Column("cost_kind"), Column("settled_cost_usd", "usd"), Column("known_subtotal_usd", "usd", "accounting.known_subtotal_usd"),
    Column("exposure_state", source="exposure"), Column("reservation_usd", "usd"), Column("open_exposure_upper_usd", "usd"),
    Column("open_exposure_unbounded", "bool"), Column("reasoning_observed", source="reasoning.observed"),
    Column("reasoning_reported_tokens", "int", "reasoning.reported_tokens"),
    Column("reasoning_kind", source="reasoning.kind"), Column("reasoning_blocks", "blocks"),
    Column("echoed_effort"), Column("echoed_effort_path"),
)

COLUMNS = (
    Column("schema_version", "int"), Column("study_id"), Column("run_id"), Column("job_id"),
    Column("attempt_id"), Column("attempt_count", "int"), Column("plan_revision", "int"),
    Column("spec_digest"), Column("request_digest"), Column("active_revision", "int"),
    Column("active_spec_digest"), Column("active_request_digest"), Column("planned_order", "int"),
    Column("dispatch_order", "int"), Column("query_id"), Column("language"), Column("narrative"),
    Column("variant"), Column("tags", "strings"), Column("repetition_index", "int"),
    Column("prompt", source="effective_request.prompt"), Column("system_prompt", source="effective_request.system_prompt"),
    Column("provider"), Column("requested_model"), Column("returned_model"), Column("returned_model_version"),
    Column("endpoint", source="effective_request.endpoint"), Column("api_version", source="effective_request.api_version"),
    Column("requested_region", source="effective_request.region"), Column("served_region"),
    Column("requested_route", source="effective_request.route"), Column("returned_upstream"),
    Column("reported_provider", source="gateway_route.reported_provider"),
    Column("endpoint_model", source="gateway_route.endpoint_model"), Column("served_tag", source="gateway_route.reported_endpoint"),
    Column("route_evidence"), Column("allow_fallbacks", "bool", "gateway_route.allow_fallbacks"),
    Column("zdr_required", "bool", "gateway_route.zdr_required"), Column("zdr_reported", "bool", "gateway_route.zdr_reported"),
    Column("transport_mode"), Column("adapter", source="selected.adapter"), Column("sdk_version"), Column("request_id"),
    Column("response_id"), Column("generation", "json", "effective_request.generation"),
    Column("generation_policy", "json", "effective_request.generation_policy"),
    Column("admission_capability"), Column("capability"), Column("capability_reason"),
    Column("search_requested", "bool"), Column("search_sent", "bool", "search.sent"),
    Column("search_observed", source="search.observed"), Column("search_scope", source="search.scope"),
    Column("search_mechanism", source="search.mechanism"), Column("search_version", source="search.version"),
    Column("search_off_condition_evidence", "bool", "search.off_condition_evidence"),
    Column("search_signal_count", "int"), Column("search_occurrence_count", "int"),
    Column("search_occurrences", "occurrences"), Column("billed_search_units", "int", "accounting.counts.search"),
    Column("reasoning_requested", "bool"), Column("reasoning_condition", source="reasoning.requested"),
    Column("reasoning_effective_enabled", "bool", "reasoning.effective_enabled"),
    Column("reasoning_provider_default", "json", "reasoning.provider_default"),
    Column("reasoning_controls", "json", "reasoning.controls"), Column("reasoning_control_origins", "json", "reasoning.origins"),
    Column("reasoning_controls_sent", "json", "reasoning.controls_sent"),
    Column("reasoning_capture", "json", "reasoning.capture"), Column("reasoning_capture_origin", source="reasoning.capture_origin"),
    Column("reasoning_capture_sent", "json", "reasoning.capture_sent"),
    Column("echoed_effort", source="selected.echoed_effort"), Column("echoed_effort_path", source="selected.echoed_effort_path"),
    Column("reasoning_observed", source="reasoning.observed"),
    Column("reasoning_reported_tokens", "int", "reasoning.reported_tokens"),
    Column("reasoning_kind", source="reasoning.kind"), Column("reasoning_blocks", "blocks"),
    Column("reasoning_text"), Column("has_readable_text", "bool", "reasoning.has_readable_text"),
    Column("has_opaque_content", "bool", "reasoning.has_opaque_content"),
    Column("reasoning_conflict", "bool", "reasoning.conflicting_evidence"),
    Column("reasoning_off_condition_evidence", "bool", "reasoning.off_condition_evidence"),
    Column("status"), Column("dispatch_state", source="selected.state"), Column("delivery", source="selected.receipt"),
    Column("http_status", "int"), Column("grpc_status"), Column("finish_reason"), Column("answer"), Column("reason"),
    Column("error_class"), Column("error_code"), Column("error_message"), Column("raw_format"), Column("raw_issue"),
    Column("scheduled_at", "utc"), Column("started_at", "utc"), Column("ended_at", "utc"),
    Column("provider_created_at", "json"), Column("wait_seconds", "float", "selected.wait_seconds"),
    Column("latency_seconds", "float"), Column("request_timeout_seconds", "int", "request_timeout.seconds"),
    Column("transport_timeout_seconds", "int", "request_timeout.transport_seconds"),
    Column("worker_timeout_seconds", "int", "request_timeout.worker_seconds"),
    Column("timeout_basis", "json", "request_timeout.basis"),
    Column("input_tokens", "int", "token_counts.input"), Column("output_tokens", "int", "token_counts.output"),
    Column("non_reasoning_output_tokens", "int", "token_counts.non_reasoning_output"),
    Column("reasoning_tokens", "int", "token_counts.reasoning"), Column("total_tokens", "int", "token_counts.total"),
    Column("reported_total_tokens", "int", "token_counts.reported_total"),
    Column("cached_input_tokens", "int", "token_counts.cached_input"), Column("cache_write_tokens", "int", "token_counts.cache_write"),
    Column("native_output_tokens", "int", "usage.output_tokens"), Column("native_candidate_tokens", "int", "usage.candidatesTokenCount"),
    Column("native_completion_tokens", "int", "usage.completion_tokens"),
    Column("cost_kind"), Column("cost_usd", "usd"), Column("settled_cost_usd", "usd", "selected.settled_cost_usd"),
    Column("known_subtotal_usd", "usd", "accounting.known_subtotal_usd"), Column("cost_components_usd", "json", "accounting.components_usd"),
    Column("missing_cost_components", "strings", "accounting.missing"), Column("price_catalog", source="accounting.catalog_version"),
    Column("exposure_state", source="selected.exposure"), Column("reservation_usd", "usd", "selected.reservation_usd"),
    Column("open_exposure_upper_usd", "usd", "selected.open_exposure_upper_usd"),
    Column("open_exposure_unbounded", "bool", "selected.open_exposure_unbounded"), Column("open_attempt_count", "int"),
    Column("attempts", "attempts"),
)

STRUCTS = {"blocks": BLOCK_FIELDS, "occurrences": OCCURRENCE_FIELDS, "attempts": ATTEMPT_FIELDS}


def project_fields(record, fields):
    values = {}
    for name, kind, source in fields:
        value = record
        for key in (source or name).split("."):
            value = value.get(key) if isinstance(value, dict) else None
        if value is not None:
            if kind == "json":
                value = encode(value)
            elif kind == "strings":
                value = list(value)
            elif kind == "text" and not isinstance(value, str):
                # Some provider error codes are numbers. Never stringify a raw object.
                value = str(value) if type(value) in (int, float) else None
            elif kind == "int" and type(value) is not int:
                value = None
        values[name] = value
    return values
