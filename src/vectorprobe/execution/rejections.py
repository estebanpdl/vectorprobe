"""Campaign-local evidence of a rejected control on an otherwise dispatchable cell."""

from dataclasses import dataclass, field
import json

from .journal import encode
from ..evidence.evidence import transient_status
from ..evidence.provider_errors import POLICY_CODES, unsupported_control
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


def _serialized_controls(request):
    wire = request.get("wire") or {}
    fields = {}
    aliases = set()
    for path in (*_ALIASES, "reasoning_effort", "max_output_tokens", "temperature", "top_p"):
        node = wire
        for part in path.split("."):
            if not isinstance(node, dict) or part not in node:
                break
            node = node[part]
        else:
            fields[path] = node
            aliases.update(_ALIASES.get(path, ()))
    for key in (wire.get("completion_args") or {}).keys() & {"reasoning_effort", "max_tokens", "temperature", "top_p"}:
        fields[f"completion_args.{key}"] = wire["completion_args"][key]
        aliases.update((key, *_ALIASES.get(key, ())))
    tool_name, _ = sent_tool(request)
    if tool_name:
        aliases.add(tool_name)
        if tool_name == "openrouter:web_search":
            aliases.add("web_search")
        if tool_name == "google_search":
            aliases.add("googleSearch")
        for tool in wire["tools"]:
            if any("user_location" in node for node in (tool, tool.get("parameters") or {}, tool.get("web_search") or {})):
                aliases.add("user_location")
    return dict.fromkeys(aliases) | fields


def _covers_route(request, body, upstream):
    if request["provider"] != "openrouter":
        return True
    if gateway_mismatches(request, body, upstream):
        return False
    only = request["wire"]["provider"].get("only", [])
    if len(only) == 1:
        return True
    # A named upstream (including an SDK header) cannot reject for its peers.
    hops = gateway_attempts(body, upstream, failed=True)
    return not any(hop.get(field) for hop in hops for field in ("endpoint_tag", "tag", "provider", "provider_name"))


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
    upstream = transport.get("returned_upstream") or (transport.get("sdk_receipt") or {}).get("returned_upstream")
    if not _covers_route(request, body, upstream):
        return None
    error = body.get("error") if isinstance(body.get("error"), dict) else body
    code = outcome.get("error_code")
    if any(value in POLICY_CODES for value in (code, error.get("code"), error.get("type"), body.get("error_type"))):
        return None
    parameter = error.get("param")
    controls = _serialized_controls(request)
    if parameter is not None and (not isinstance(parameter, str) or parameter not in controls):
        return None
    for name in sorted(controls):
        if code in (f"unsupported_{name}", f"{name}_unsupported"):
            return name
        if code in ("unsupported_parameter", "unsupported_value") and parameter == name:
            return name
    message = outcome.get("error_message")
    if (request["provider"] == "openrouter" and len(request["wire"]["provider"].get("only", [])) == 1
            and message == "Reasoning is mandatory for this endpoint and cannot be disabled."):
        if controls.get("reasoning.enabled") is False:
            return "reasoning.enabled"
        if controls.get("reasoning.effort") == "none":
            return "reasoning.effort"
    return unsupported_control(request["provider"], message, controls)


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
