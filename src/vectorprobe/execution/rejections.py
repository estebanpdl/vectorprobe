"""Campaign-local evidence of a rejected control on an otherwise dispatchable cell."""

from dataclasses import dataclass, field
import json
import re

from .journal import encode


def _condition(cell):
    req = cell.request
    # A parameter rejection can apply to another prompt, but never extrapolate
    # across arms, deployments, languages, or effective generation settings.
    return encode([req["provider"], req["model"], req["endpoint"], req["api_version"], req.get("route"),
                   (req["wire"] or {}).get("provider"), cell.admission.language, req.get("system_prompt"),
                   req["web_search"], req.get("search_options"), req.get("search_location"),
                   req["generation_policy"]["effective"], req["reasoning"]["requested"],
                   req["reasoning"]["controls"], req["reasoning"]["capture"]])


def rejected_control(request, outcome, body):
    """Require an explicit capability rejection. A generic 400 or a refusal is insufficient."""
    if ("generation_policy" not in request or outcome.get("status") != "received_error"
            or outcome.get("error_class") != "terminal"
            or not isinstance(body, dict)):
        return None
    error = body.get("error") if isinstance(body.get("error"), dict) else body
    code = outcome.get("error_code")
    parameter = error.get("param")
    names = set(request["generation_policy"]["effective"])
    if request["reasoning"]["controls"]:
        names.update(("reasoning", "reasoning_effort", "thinking"))
        names.update(request["reasoning"]["controls"])
    if request["web_search"]:
        names.add("web_search")
        if (request.get("search_location") or {}).get("fields"):
            names.add("user_location")
    message = outcome.get("error_message") or ""
    for name in sorted(names):
        if code in (f"unsupported_{name}", f"{name}_unsupported"):
            return name
        if code in ("unsupported_parameter", "unsupported_value") and parameter == name:
            return name
        if re.fullmatch(rf"(?:unsupported {re.escape(name)}|{re.escape(name)} (?:is )?(?:unsupported|not supported))"
                        r"(?: (?:on|by|for) this (?:model|endpoint))?[.!]?", message.strip(), re.I):
            return name
    return None


@dataclass
class RejectedControls:
    """Rebuild skips from durable attempts without modifying admitted jobs or fabricating receipts."""

    attempted: set = field(default_factory=set)
    rejected: dict = field(default_factory=dict)
    failed: dict = field(default_factory=dict)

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
            body = json.loads(row["receipt"])["body"] if row["receipt"] else None
            result.record(cell, row["attempt_id"], outcome, body)
        return result

    def record(self, cell, attempt_id, outcome, body):
        if "generation_policy" not in cell.request:
            return
        job_id = cell.admission.job_id
        self.attempted.add(job_id)
        self.failed.pop(job_id, None)
        if control := rejected_control(cell.request, outcome, body):
            self.rejected[_condition(cell)] = f"{control} unsupported in campaign attempt {attempt_id}"
            self.failed[job_id] = attempt_id
        elif self.rejected and outcome.get("status") == "answered":
            self.rejected.pop(_condition(cell), None)

    def reason(self, cell):
        if (self.rejected and cell.dispatchable and "generation_policy" in cell.request
                and cell.admission.job_id not in self.attempted):
            return self.rejected.get(_condition(cell))
        return None
