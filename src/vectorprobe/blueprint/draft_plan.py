"""Build the exact offline proposal that an operator approves for one drafting job."""

from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path

from ..accounting.pricing import money, quote, snapshot, total_usd, usd
from ..accounting.spend import proposed_budget
from ..configuration.queries import Query
from ..configuration.schema import StudyError, integer, table, text
from ..configuration.settings import generation_settings, resolve_targets
from ..configuration.study import Budget, Operations, Study, read_toml
from ..planning.planner import Plan, compile_plan, digest
from .jobs import verified_job
from .prompt_template import DraftPrompt, load_template


def _model_identity(provider, model):
    """Compare literal provider identities across native and gateway spellings."""
    aliases = {"google": "gemini", "mistralai": "mistral", "x-ai": "xai"}
    value = model.strip().casefold()
    provider = provider.casefold()
    if provider == "openrouter" and "/" in value:
        provider, value = value.split("/", 1)
    return aliases.get(provider, provider), value


def _settings(path, studied):
    raw, file_sha = read_toml(path)
    data = table(raw, "draft", {"version", "provider", "model", "route", "generation", "max_calls", "max_usd",
                                "price_catalog", "timeout_seconds"})
    if type(data.get("version")) is not int or data["version"] != 1:
        raise StudyError("draft.version must be integer 1")
    provider, model = (text(data.get(field), "draft." + field) for field in ("provider", "model"))
    identity = _model_identity(provider, model)
    for named in studied:
        value = named.strip().casefold()
        if (value in {model.casefold(), identity[1]} or
                ("/" in value and _model_identity(*value.split("/", 1)) == identity)):
            raise StudyError(f"drafting model {provider}/{model} is in the studied model set")
    generation = generation_settings(data.get("generation"), "draft.generation")
    integer(generation.get("max_output_tokens"), "draft.generation.max_output_tokens")
    target = {"models": [model]}
    if "route" in data:
        target["model_settings"] = {model: {"route": text(data["route"], "draft.route")}}
    targets = resolve_targets({provider: target}, generation)
    cap = text(data.get("max_usd"), "draft.max_usd")
    if money(cap) is None or money(cap) <= 0:
        raise StudyError("draft.max_usd must be a finite positive USD amount")
    catalog = path.parent / text(data["price_catalog"], "draft.price_catalog") if "price_catalog" in data else None
    calls = integer(data.get("max_calls"), "draft.max_calls")
    timeout = integer(data["timeout_seconds"], "draft.timeout_seconds") if "timeout_seconds" in data else None
    return targets, Budget(cap, catalog), calls, Operations(1, timeout, 1), file_sha


@dataclass
class DraftProposal:
    plan: Plan
    budget: dict
    prompts: dict[str, DraftPrompt]
    scope: dict
    identity: str
    directory: Path
    issues: list[str]

    def preview(self):
        return dict(job_sha256=self.identity, **self.scope, blockers=self.issues,
                    messages=[prompt.preview() for prompt in self.prompts.values()])


def propose(recipe, settings_path, template_path=None):
    settings_path = Path(settings_path).absolute()
    targets, budget, calls, operations, settings_sha = _settings(settings_path, recipe.study_models)
    capture, narratives = verified_job(recipe, keep_text=True)
    template = load_template(template_path)
    prompts = {}
    for snapshot_id, narrative in narratives.items():
        prompt = template.render(snapshot_id, narrative, recipe.languages)
        prompts[prompt.occurrence_id] = prompt
    destination = recipe.path.parent / "blueprint-drafts"
    ids = dict(recipe_sha256=capture["recipe"]["recipe_sha256"], settings_sha256=settings_sha,
               **template.identity(), occurrences=list(prompts))
    queries = tuple(Query(p.occurrence_id, p.message, p.languages[0]) for p in prompts.values())
    study = Study("blueprint-" + recipe.job, digest("draft-inputs", ids), recipe.languages, None, queries,
                  targets, (False,), 1, destination, operations, budget, ids, "direct", settings_path)
    plan = compile_plan(study, system_prompts={p.occurrence_id: p.system for p in prompts.values()})
    frozen_budget = proposed_budget(plan, {})
    terms, issues, estimates, bounds = [], [], [], []
    for cell in plan.cells:
        fact = cell.admission
        prompt = prompts[fact.coordinate.query_id]
        prices = snapshot(frozen_budget["catalog"], cell.request)
        estimate = quote(cell.request, prices)
        if fact.capability != "supported":
            issues.append(cell.request.get("capability_reason") or fact.capability)
        issues.extend(estimate.limits)
        if estimate.missing:
            issues.extend(estimate.missing)
        estimates.append(None if estimate.missing else estimate.subtotal)
        bounds.append(estimate.bound)
        terms.append(dict(**prompt.provenance(), source_text_sha256=sha256(prompt.narrative.encode()).hexdigest(),
                          job_id=fact.job_id, request_sha256=fact.request_digest, route=cell.request.get("route"),
                          timeout=cell.request.get("request_timeout"), price_snapshot=prices,
                          expected_usd=usd(estimates[-1]), upper_usd=usd(estimate.bound),
                          pricing_limits=list(estimate.limits)))
    if len(terms) > calls:
        issues.append(f"{len(terms)} required calls exceed the approved limit of {calls}")
    if any(b is not None and b > money(budget.max_usd) for b in bounds):
        issues.append("an individual call's upper bound exceeds the USD cap")
    target = targets[0]
    scope = dict(version=1, capture_job=recipe.job, study_directory=str(recipe.path.parent.resolve()),
                 recipe_sha256=ids["recipe_sha256"], settings_sha256=settings_sha, template=template.identity(),
                 entries=capture["entries"], studied_models=list(recipe.study_models), languages=list(recipe.languages),
                 provider=target.provider, model=target.model, generation=target.generation, inputs=terms,
                 max_calls=calls, planned_calls=len(terms), max_usd=budget.max_usd,
                 expected_usd=usd(total_usd(estimates)) if all(e is not None for e in estimates) else None,
                 upper_usd=usd(total_usd(bounds)) if all(b is not None for b in bounds) else None)
    identity = digest("draft-approval", scope)
    return DraftProposal(plan, frozen_budget, prompts, scope, identity, destination / identity,
                         list(dict.fromkeys(issues)))


def check_approval(path, proposal):
    raw, _ = read_toml(Path(path))
    data = table(raw, "draft approval", {"version", "approved_job_sha256", "approved_by"})
    if type(data.get("version")) is not int or data["version"] != 1:
        raise StudyError("draft approval.version must be integer 1")
    signer = text(data.get("approved_by"), "draft approval.approved_by")
    if (data.get("approved_job_sha256") != proposal.identity or
            digest("draft-approval", proposal.scope) != proposal.identity):
        raise StudyError("job approval differs from the exact drafting proposal")
    if proposal.issues:
        raise StudyError("draft preflight: " + ", ".join(proposal.issues))
    return dict(approved_job_sha256=proposal.identity, approved_by=signer)
