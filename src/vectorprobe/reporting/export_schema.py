"""Ordered analytical columns and their sources in a result or attempt projection."""

from typing import NamedTuple

from ..evidence.provider_errors import ERROR_VALUES
from ..execution.journal import encode


class Column(NamedTuple):
    name: str
    kind: str = "text"
    source: str = ""


BLOCK_FIELDS = (Column("path"), Column("kind"), Column("text"))
OCCURRENCE_FIELDS = (Column("kind"), Column("path"), Column("url"), Column("title"), Column("source_kind"))
SOURCE_KEYS = (
    Column("run_id"), Column("job_id"), Column("attempt_id"), Column("study_id"), Column("query_id"),
    Column("language"), Column("provider"), Column("requested_model"), Column("search_requested", "bool"),
    Column("reasoning_requested", "bool"), Column("reasoning_condition", source="reasoning.requested"),
    Column("repetition_index", "int"),
)
SOURCE_COLUMNS_V7 = SOURCE_KEYS + (
    Column("rank", "int"), Column("kind"), Column("title"), Column("url"), Column("domain"), Column("path"),
)
SOURCE_COLUMNS = SOURCE_COLUMNS_V7 + (Column("observation_revision_id"), Column("label"))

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

PROVIDER_ERROR_COLUMNS = tuple(Column(name) for name in ERROR_VALUES) + (Column("provider_error_evidence", "json"),)
ATTEMPT_FIELDS_V7 = ATTEMPT_FIELDS + (Column("error_class", source="outcome.error_class"), *PROVIDER_ERROR_COLUMNS)
EXPORT_SCHEMA_VERSION = 15

COLUMNS_V4 = (
    # Researcher view
    Column("schema_version", "int"), Column("study_id"), Column("query_id"), Column("language"),
    Column("narrative"), Column("prompt", source="effective_request.prompt"),
    Column("system_prompt", source="effective_request.system_prompt"), Column("provider"),
    Column("requested_model"), Column("returned_model"), Column("returned_model_version"),
    Column("reasoning_text"), Column("answer"),
    # Conditions and outcomes
    Column("repetition_index", "int"), Column("search_requested", "bool"),
    Column("search_observed", source="search.observed"), Column("reasoning_requested", "bool"),
    Column("reasoning_condition", source="reasoning.requested"),
    Column("echoed_effort", source="selected.echoed_effort"),
    Column("reasoning_observed", source="reasoning.observed"), Column("status"), Column("finish_reason"),
    Column("reason"), Column("error_class"),
    Column("source_count", "int"), Column("cited_count", "int"), Column("media_count", "int"),
    Column("source_domains"), Column("source_urls"), Column("source_kinds"), Column("source_titles"),
    # Token and search usage
    Column("input_tokens", "int", "token_counts.input"), Column("output_tokens", "int", "token_counts.output"),
    Column("reasoning_tokens", "int", "token_counts.reasoning"),
    Column("cached_input_tokens", "int", "token_counts.cached_input"),
    Column("billed_search_units", "int", "accounting.counts.search"),
    Column("non_reasoning_output_tokens", "int", "token_counts.non_reasoning_output"),
    Column("total_tokens", "int", "token_counts.total"),
    Column("reported_total_tokens", "int", "token_counts.reported_total"),
    Column("cache_write_tokens", "int", "token_counts.cache_write"),
    Column("reasoning_reported_tokens", "int", "reasoning.reported_tokens"),
    Column("native_output_tokens", "int", "usage.output_tokens"),
    Column("native_candidate_tokens", "int", "usage.candidatesTokenCount"),
    Column("native_completion_tokens", "int", "usage.completion_tokens"),
    # Costs and exposure
    Column("cost_kind"), Column("cost_usd", "usd"),
    Column("settled_cost_usd", "usd", "selected.settled_cost_usd"),
    Column("known_subtotal_usd", "usd", "accounting.known_subtotal_usd"),
    Column("cost_components_usd", "json", "accounting.components_usd"),
    Column("missing_cost_components", "strings", "accounting.missing"),
    Column("price_catalog", source="accounting.catalog_version"),
    Column("exposure_state", source="selected.exposure"),
    Column("reservation_usd", "usd", "selected.reservation_usd"),
    Column("open_exposure_upper_usd", "usd", "selected.open_exposure_upper_usd"),
    Column("open_exposure_unbounded", "bool", "selected.open_exposure_unbounded"),
    Column("open_attempt_count", "int"),
    # Study settings and their evidence
    Column("variant"), Column("tags", "strings"), Column("admission_capability"), Column("capability"),
    Column("capability_reason"), Column("generation", "json", "effective_request.generation"),
    Column("generation_policy", "json", "effective_request.generation_policy"),
    Column("request_timeout_seconds", "int", "request_timeout.seconds"),
    Column("transport_timeout_seconds", "int", "request_timeout.transport_seconds"),
    Column("worker_timeout_seconds", "int", "request_timeout.worker_seconds"),
    Column("timeout_basis", "json", "request_timeout.basis"),
    Column("endpoint", source="effective_request.endpoint"),
    Column("api_version", source="effective_request.api_version"),
    Column("requested_region", source="effective_request.region"), Column("served_region"),
    Column("requested_route", source="effective_request.route"), Column("returned_upstream"),
    Column("reported_provider", source="gateway_route.reported_provider"),
    Column("endpoint_model", source="gateway_route.endpoint_model"),
    Column("served_tag", source="gateway_route.reported_endpoint"), Column("route_evidence"),
    Column("allow_fallbacks", "bool", "gateway_route.allow_fallbacks"),
    Column("zdr_required", "bool", "gateway_route.zdr_required"),
    Column("zdr_reported", "bool", "gateway_route.zdr_reported"), Column("search_sent", "bool", "search.sent"),
    Column("search_scope", source="search.scope"), Column("search_mechanism", source="search.mechanism"),
    Column("search_version", source="search.version"),
    Column("openrouter_search_settings", "json", "search.settings"),
    Column("reported_search_engines", "strings", "search.reported_engines"),
    Column("search_off_condition_evidence", "bool", "search.off_condition_evidence"),
    Column("search_signal_count", "int"), Column("search_occurrence_count", "int"),
    Column("search_occurrences", "occurrences"),
    Column("reasoning_effective_enabled", "bool", "reasoning.effective_enabled"),
    Column("reasoning_provider_default", "json", "reasoning.provider_default"),
    Column("reasoning_controls", "json", "reasoning.controls"),
    Column("reasoning_control_origins", "json", "reasoning.origins"),
    Column("reasoning_controls_sent", "json", "reasoning.controls_sent"),
    Column("reasoning_capture", "json", "reasoning.capture"),
    Column("reasoning_capture_origin", source="reasoning.capture_origin"),
    Column("reasoning_capture_sent", "json", "reasoning.capture_sent"),
    Column("reasoning_kind", source="reasoning.kind"), Column("reasoning_blocks", "blocks"),
    Column("has_readable_text", "bool", "reasoning.has_readable_text"),
    Column("has_opaque_content", "bool", "reasoning.has_opaque_content"),
    Column("reasoning_conflict", "bool", "reasoning.conflicting_evidence"),
    Column("reasoning_off_condition_evidence", "bool", "reasoning.off_condition_evidence"),
    # Identity and provenance
    Column("run_id"), Column("job_id"), Column("attempt_id"), Column("attempt_count", "int"),
    Column("plan_revision", "int"), Column("active_revision", "int"), Column("spec_digest"),
    Column("request_digest"), Column("active_spec_digest"), Column("active_request_digest"),
    Column("planned_order", "int"), Column("dispatch_order", "int"), Column("transport_mode"),
    Column("adapter", source="selected.adapter"), Column("sdk_version"), Column("request_id"),
    Column("response_id"), Column("scheduled_at", "utc"), Column("started_at", "utc"),
    Column("ended_at", "utc"), Column("provider_created_at", "json"),
    Column("wait_seconds", "float", "selected.wait_seconds"), Column("latency_seconds", "float"),
    Column("dispatch_state", source="selected.state"), Column("delivery", source="selected.receipt"),
    Column("http_status", "int"), Column("grpc_status"), Column("error_code"), Column("error_message"),
    Column("raw_format"), Column("raw_issue"),
    Column("echoed_effort_path", source="selected.echoed_effort_path"), Column("attempts", "attempts"),
    Column("listed_route_precision"),
)

COLUMNS_V5 = tuple(column._replace(source="gateway_route.served_tag") if column.name == "served_tag" else column
                for column in COLUMNS_V4) + (
    Column("served_differs_from_requested", "bool"), Column("served_route_precision"),
    Column("allowed_tags", "strings", "gateway_route.allowed_tags"),
    Column("served_provider", source="gateway_route.served_provider"),
    Column("serving_granularity", source="gateway_route.granularity"),
    Column("served_provider_source", source="gateway_route.provider_source"),
    Column("served_tag_source", source="gateway_route.tag_source"),
    Column("listed_precision_source", source="gateway_route.listed_precision_source"),
    Column("served_precision_source", source="gateway_route.served_precision_source"),
)

COLUMNS_V6 = COLUMNS_V5 + (Column("search_location_profile"), Column("search_location_requested", "json"),
                           Column("search_location_reported", "json"), Column("search_location_evidence", "json"))
_AFTER_OUTCOME = COLUMNS_V6.index(Column("error_class")) + 1
COLUMNS_V7 = COLUMNS_V6[:_AFTER_OUTCOME] + PROVIDER_ERROR_COLUMNS + tuple(
    Column("attempts", "attempts_v7") if column.name == "attempts" else column for column in COLUMNS_V6[_AFTER_OUTCOME:])
MANUAL_COLUMNS_V8 = (
    Column("surface"), Column("model_label"), Column("verbatim_paste_attested", "bool"),
    Column("ui_search_shown"), Column("ui_reasoning_shown"), Column("repetition", "int"),
    Column("observed_at", "utc"), Column("observed_at_offset"), Column("observer"), Column("new_chat"),
    Column("temporary_chat"), Column("memory_personalization"), Column("custom_instructions"),
    Column("account_context", "json"), Column("observer_outcome"), Column("answer_text"), Column("ui_message"),
    Column("notes"), Column("evidence_files", "evidence"), Column("input_sha256"), Column("input_format"),
    Column("imported_at", "utc"), Column("source_row", "int"), Column("observation_id"),
    Column("observation_revision_id"), Column("supersedes"), Column("revision_number", "int"),
    Column("current_revision_id"), Column("current_revision_number", "int"), Column("is_current_revision", "bool"),
    Column("coverage_state"), Column("manual_campaign_count", "int"),
)
COLUMNS_V8 = COLUMNS_V7 + (Column("row_kind"), Column("prompt_sha256"), Column("paired", "bool"),
                           Column("system_prompt_notice"), *MANUAL_COLUMNS_V8)
PLANNED_COLUMNS = (Column("planned_search"), Column("planned_reasoning"))
MANUAL_COLUMNS = MANUAL_COLUMNS_V8 + PLANNED_COLUMNS
COLUMNS_V9 = COLUMNS_V8 + PLANNED_COLUMNS
PROVENANCE_COLUMNS = (
    Column("query_provenance_id", source="provenance_id"),
    Column("draft_snapshot_id", source="provenance.snapshot_id"),
    Column("draft_source_url", source="provenance.named_url"),
    Column("draft_source_passage", source="provenance.source_passage"),
    Column("draft_claim", source="provenance.claim"), Column("draft_attribution", source="provenance.attribution"),
    Column("draft_template_version", source="provenance.template_version"),
    Column("draft_template_sha256", source="provenance.template_sha256"),
    Column("draft_schema_version", "int", "provenance.schema_version"),
    Column("draft_schema_sha256", source="provenance.schema_sha256"),
    Column("draft_original_text", source="provenance.original_text"),
    Column("draft_original_text_sha256", source="provenance.original_text_sha256"),
    Column("drafting_provider", source="provenance.provider"), Column("drafting_model", source="provenance.model"),
    Column("draft_time", "utc", "provenance.draft_time"), Column("draft_job_id", source="provenance.draft_job"),
    Column("draft_receipt_sha256", source="provenance.receipt_sha256"),
)
# Schema 10 pairs remain readable with their original comparison fields.
COLUMNS_V10 = COLUMNS_V9 + PROVENANCE_COLUMNS + (
    Column("drafting_model_matches_requested", "bool"), Column("drafting_model_matches_returned", "bool"),
)
COLUMNS_V11 = COLUMNS_V9 + PROVENANCE_COLUMNS
COLUMNS_V12 = COLUMNS_V11 + (Column("rejected_control"), Column("held_control"), Column("held_by_attempt_id"))
COLUMNS_V13 = COLUMNS_V12 + (Column("search_queries", "search_queries"),)
COLUMNS_V14 = COLUMNS_V12 + (Column("search_queries", "search_queries_v14"), Column("search_raw", "json"))
COLUMNS = COLUMNS_V14 + (Column("steps", "steps"), Column("unordered_steps", "steps"))
COLUMNS_BY_VERSION = {4: COLUMNS_V4, 5: COLUMNS_V5, 6: COLUMNS_V6, 7: COLUMNS_V7, 8: COLUMNS_V8,
                      9: COLUMNS_V9, 10: COLUMNS_V10, 11: COLUMNS_V11, 12: COLUMNS_V12, 13: COLUMNS_V13,
                      14: COLUMNS_V14, 15: COLUMNS}

QUERY_FIELDS = (Column("provider"), Column("query"), Column("path"))
STEP_FIELDS = (
    Column("index", "int"), Column("order"), Column("kind"), Column("path"), Column("summary"),
    Column("provider_type"), Column("result_count", "int"), Column("opaque", "bool"),
    Column("text"), Column("text_length", "int"), Column("links", "step_links"), Column("url"),
    Column("queries", "strings"), Column("entry_path"), Column("created_at"), Column("completed_at"),
)
STEP_LINK_FIELDS = (
    Column("kind"), Column("path"), Column("target_path"), Column("url"), Column("title"),
    Column("start_index", "int"), Column("end_index", "int"),
)
STRUCTS = {"blocks": BLOCK_FIELDS, "occurrences": OCCURRENCE_FIELDS, "attempts": ATTEMPT_FIELDS,
           "search_queries": QUERY_FIELDS, "search_queries_v14": QUERY_FIELDS + (Column("url"),),
           "steps": STEP_FIELDS, "step_links": STEP_LINK_FIELDS,
           "attempts_v7": ATTEMPT_FIELDS_V7,
           "evidence": tuple(Column(name) for name in ("path", "sha256", "stored_path", "availability"))}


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
