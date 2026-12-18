"""Campaign-local evidence of a rejected control on an otherwise dispatchable cell."""

from dataclasses import dataclass, field
import json
import re

from .journal import encode
from ..evidence.evidence import transient_status
from ..evidence.provider_errors import POLICY_CODES, unsupported_field
from ..evidence.route_evidence import gateway_attempts, gateway_mismatches
from ..providers.capabilities import sent_tool


def _condition(cell):
    req = cell.request
    # A parameter rejection can apply to another prompt, but never extrapolate
    # across arms, deployments, languages, or effective generation settings.
    return encode([req["provider"], req["model"], req["endpoint"], req["api_version"], req.get("route"),
                   (req["wire"] or {}).get("provider"), cell.admission.language, req.get("system_prompt"),
                   req["web_search"], req.get("search_options"), req.get("search_location"),
                   req["generation_policy"]["effective"], req["reasoning"]["requested"],
                   req["reasoning"]["controls"], req["reasoning"]["capture"]])


# Only a field present in the serialized body can contribute names. Include
# provider spellings and the corresponding generation setting where it exists.
_ALIASES = {
    "max_tokens": ("max_output_tokens",),
    "reasoning.effort": ("reasoning", "reasoning_effort"),
    "reasoning.enabled": ("reasoning",),
    "thinking.type": ("thinking",),
    "thinking.budget_tokens": ("thinking", "thinking_budget"),
    "generationConfig.maxOutputTokens": ("max_output_tokens", "maxOutputTokens"),
    "generationConfig.temperature": ("temperature",),
    "generationConfig.topP": ("top_p", "topP"),
    "generationConfig.thinkingConfig.thinkingBudget": ("thinking_budget", "thinkingBudget", "thinkingConfig.thinkingBudget"),
    "generationConfig.thinkingConfig.thinkingLevel": ("thinking_level", "thinkingLevel", "thinkingConfig.thinkingLevel"),
}


def control_names(path):
    """Return the provider path and the names a rejection may use for it."""
    if path.startswith("completion_args."):
        key = path.removeprefix("completion_args.")
        return (path, key, *_ALIASES.get(key, ()))
    return (path, *_ALIASES.get(path, ()))


def _serialized_controls(request):
    wire = request.get("wire") or {}
    fields = {}
    paths = {}

    def add(path, value, *aliases):
        fields[path] = value
        for name in (*control_names(path), *aliases):
            paths.setdefault(name, set()).add(path)

    for path in (*_ALIASES, "reasoning_effort", "max_output_tokens", "temperature", "top_p"):
        node = wire
        for part in path.split("."):
            if not isinstance(node, dict) or part not in node:
                break
            node = node[part]
        else:
            add(path, node)
    for key in (wire.get("completion_args") or {}).keys() & {"reasoning_effort", "max_tokens", "temperature", "top_p"}:
        add(f"completion_args.{key}", wire["completion_args"][key])
    tool_name, _ = sent_tool(request)
    if tool_name:
        aliases = {"openrouter:web_search": ("web_search",), "google_search": ("googleSearch",)}
        add(tool_name, None, *aliases.get(tool_name, ()))
        for tool in wire["tools"]:
            if any("user_location" in node for node in (tool, tool.get("parameters") or {}, tool.get("web_search") or {})):
                add("user_location", None)
    return fields, paths


def same_control(request, left, right):
    """An alias is equivalent only if each name identifies the same single wire field."""
    _, paths = _serialized_controls(request)
    return len(paths.get(left, ())) == 1 and paths[left] == paths.get(right)


def _upstream(receipt):
    return receipt.get("returned_upstream") or (receipt.get("sdk_receipt") or {}).get("returned_upstream")


def _covers_route(request, body, receipt, outcome):
    if request["provider"] != "openrouter":
        return True
    if gateway_mismatches(request, body, _upstream(receipt)):
        return False
    only = request["wire"].get("provider", {}).get("only", [])
    return len(only) == 1 or gateway_rejection(body, receipt, outcome)


def gateway_rejection(body, receipt, outcome):
    """Require structured request validation without evidence of an upstream attempt."""
    error = body.get("error")
    if not isinstance(error, dict) or not error.get("param") or error.get("metadata"):
        return False
    if outcome.get("error_code") not in ("unsupported_parameter", "unsupported_value"):
        return False
    message = outcome.get("error_message")
    if isinstance(message, str) and re.search(r"\b(endpoints?|upstreams?|providers?)\b", message, re.I):
        return False
    metadata = body.get("openrouter_metadata") or {}
    if isinstance(metadata, dict) and (metadata.get("attempts") or metadata.get("attempt")
                                      or metadata.get("strategy") == "fallback"):
        return False
    hops = gateway_attempts(body, _upstream(receipt), failed=True)
    return not any(hop.get(field) for hop in hops for field in ("endpoint_tag", "tag", "provider", "provider_name"))


def _coded_field(code, parameter):
    if code in ("unsupported_parameter", "unsupported_value"):
        return parameter
    if isinstance(code, str):
        if code.startswith("unsupported_"):
            return code.removeprefix("unsupported_")
        if code.endswith("_unsupported"):
            return code.removesuffix("_unsupported")
    return None


def _message_field(provider, message, fields, paths):
    if provider == "openrouter" and message == "Reasoning is mandatory for this endpoint and cannot be disabled.":
        if fields.get("reasoning.enabled") is False:
            return "reasoning.enabled", False
        return "reasoning.effort", "none"
    if diagnostic := unsupported_field(provider, message):
        name, value = diagnostic
        if name is None:
            return diagnostic
        for alias in paths:
            if alias.lower() == name.lower():
                return alias, value
        # A dotted suffix is a value only when the preceding path was sent.
        path, _, suffix = name.rpartition(".")
        if path in paths and value is None:
            return path, suffix
        return diagnostic
    return None


def rejected_control(request, outcome, body, *, receipt=None):
    """Require an explicit capability rejection. A generic 400 or a refusal is insufficient."""
    if ("generation_policy" not in request or outcome.get("status") != "received_error"
            or outcome.get("error_class") != "terminal"
            or not isinstance(body, dict)):
        return None
    # Old journals may have classified a retryable response by its error body.
    transport = receipt if receipt is not None else outcome
    status, grpc = transport.get("http_status"), transport.get("grpc_status")
    if transient_status(status, grpc) or status == 429 or grpc == "RESOURCE_EXHAUSTED":
        return None
    error = body.get("error") if isinstance(body.get("error"), dict) else body
    code = outcome.get("error_code")
    if any(value in POLICY_CODES for value in (code, error.get("code"), error.get("type"), body.get("error_type"))):
        return None
    parameter = error.get("param")
    message = outcome.get("error_message")
    fields, paths = _serialized_controls(request)
    if parameter is not None and (not isinstance(parameter, str) or parameter not in paths):
        return None
    if not _covers_route(request, body, transport, outcome):
        return None
    coded = _coded_field(code, parameter)
    diagnostic = _message_field(request["provider"], message, fields, paths)
    if diagnostic == (None, None):
        # An explicit but unreadable value cannot be verified from the parameter alone.
        return None
    name, value = diagnostic or (None, None)
    # A value-only diagnostic needs a separately identified field.
    name = name or coded
    if name not in paths:
        return None
    candidates = paths[name]
    # A field-bearing code can contradict the message even when its field was never sent.
    for signal in (parameter, coded, _coded_field(error.get("code"), parameter)):
        if signal is not None:
            candidates = candidates.intersection(paths.get(signal, ()))
    if value is not None:
        candidates = {path for path in candidates if fields[path] == value}
    if len(candidates) != 1:
        return None
    return name if len(paths[name]) == 1 else next(iter(candidates))


def rejection_diagnostic(request, control):
    """Render only the validated local control and a bounded setting from this request."""
    fields, paths = _serialized_controls(request)
    matches = paths.get(control, ())
    if len(matches) != 1:
        return "Provider rejected a request setting"
    value = fields[next(iter(matches))]
    label = f"Provider rejected {control}"
    if type(value) in (int, float, bool):
        return label + "=" + json.dumps(value)
    if isinstance(value, str) and value.removeprefix("EFFORT_").lower() in {
        "disabled", "enabled", "adaptive", "between_tools", "none", "minimal", "low", "medium", "high", "xhigh", "max"
    }:
        return label + "=" + value
    return label


@dataclass
class RejectedControls:
    """Rebuild skips from durable attempts without modifying admitted jobs or fabricating receipts."""

    attempted: set = field(default_factory=set)
    rejected: dict = field(default_factory=dict)
    failed: dict = field(default_factory=dict)
    controls: dict = field(default_factory=dict)

    @classmethod
    def load(cls, db, jobs):
        result = cls()
        # Avoid reading answer bodies for unrelated jobs on every preview.
        rows = db.execute("""SELECT job_id, attempt_id, json_extract(outcome, '$.status') AS status,
                             CASE WHEN json_extract(outcome, '$.status')='received_error' THEN outcome END AS error,
                             CASE WHEN json_extract(outcome, '$.status')='received_error' THEN observation END AS receipt
                             FROM attempts ORDER BY observed_at, rowid""")
        for row in rows:
            cell = jobs[row["job_id"]].cell
            outcome = json.loads(row["error"]) if row["error"] else {"status": row["status"]}
            receipt = json.loads(row["receipt"]) if row["receipt"] else {}
            result.record(cell, row["attempt_id"], outcome, receipt)
        return result

    def record(self, cell, attempt_id, outcome, receipt):
        if "generation_policy" not in cell.request:
            return
        job_id = cell.admission.job_id
        self.attempted.add(job_id)
        self.failed.pop(job_id, None)
        if control := rejected_control(cell.request, outcome, receipt.get("body"), receipt=receipt):
            self.controls[attempt_id] = control
            self.rejected[_condition(cell)] = attempt_id
            self.failed[job_id] = attempt_id
        elif self.rejected and outcome.get("status") == "answered":
            self.rejected.pop(_condition(cell), None)

    def _held_by(self, cell):
        if (self.rejected and cell.dispatchable and "generation_policy" in cell.request
                and cell.admission.job_id not in self.attempted):
            return self.rejected.get(_condition(cell))
        return None

    def reason(self, cell):
        if attempt := self._held_by(cell):
            return f"{self.controls[attempt]} unsupported in campaign attempt {attempt}"
        return None

    def control_fields(self, cell, attempt_id):
        """Project the decision made with the full wire and receipt, including a lone rejection."""
        held_by = self._held_by(cell) if attempt_id is None else None
        return dict(rejected_control=self.controls.get(attempt_id),
                    held_control=self.controls.get(held_by), held_by_attempt_id=held_by)
