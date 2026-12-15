"""Campaign-local evidence of a rejected control on an otherwise dispatchable cell."""

import json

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


def _rejected_control(request, outcome, body):
    """Require an explicit capability rejection. A generic 400 or a refusal is insufficient."""
    if (outcome.get("status") != "received_error" or outcome.get("error_class") != "terminal"
            or not isinstance(body, dict)):
        return None
    error = body.get("error") if isinstance(body.get("error"), dict) else body
    code = outcome.get("error_code")
    parameter = error.get("param")
    names = set()
    if request["reasoning"]["controls"]:
        names.update(("reasoning", "reasoning_effort", "thinking"))
        names.update(request["reasoning"]["controls"])
    if request["web_search"]:
        names.add("web_search")
        if (request.get("search_location") or {}).get("fields"):
            names.add("user_location")
    for name in sorted(names):
        if code in (f"unsupported_{name}", f"{name}_unsupported"):
            return name
        if code in ("unsupported_parameter", "unsupported_value") and parameter == name:
            return name
    return None


class RejectedControls:
    """Rebuild skips from durable attempts without modifying admitted jobs or fabricating receipts."""

    def __init__(self):
        self.attempted = set()
        self.rejected = {}

    @classmethod
    def load(cls, db, jobs):
        result = cls()
        if any(job.cell.admission.capability == "unverified" and job.cell.dispatchable for job in jobs.values()):
            for row in db.execute("SELECT job_id, attempt_id, outcome, observation FROM attempts ORDER BY rowid"):
                cell = jobs[row["job_id"]].cell
                if cell.admission.capability == "unverified":
                    result.attempted.add(row["job_id"])
                    if row["outcome"] and '"received_error"' in row["outcome"]:
                        result.record(cell, row["attempt_id"], json.loads(row["outcome"]),
                                      json.loads(row["observation"])["body"])
        return result

    def record(self, cell, attempt_id, outcome, body):
        if cell.admission.capability != "unverified":
            return
        self.attempted.add(cell.admission.job_id)
        if control := _rejected_control(cell.request, outcome, body):
            self.rejected.setdefault(_condition(cell), f"{control} unsupported in campaign attempt {attempt_id}")

    def reason(self, cell):
        if (self.rejected and cell.admission.capability == "unverified" and cell.dispatchable
                and cell.admission.job_id not in self.attempted):
            return self.rejected.get(_condition(cell))
        return None
