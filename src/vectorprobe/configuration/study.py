"""Read a version-one study and resolve invocation-local overrides."""

import hashlib
import tomllib
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from pathlib import Path

from .gui import GuiPlan, gui_plan
from .queries import Query, expand_queries
from .schema import StudyError, integer, languages, table, text
from .search_locations import profiles
from .settings import Target, generation_settings, resolve_targets


@dataclass(frozen=True)
class Operations:
    max_in_flight: int = 4
    request_timeout_seconds: int | None = None
    max_attempts: int = 3
    retry_window_seconds: int = 180


@dataclass(frozen=True)
class Budget:
    max_usd: str | None
    price_catalog: Path | None


@dataclass(frozen=True)
class Study:
    id: str
    key: str
    languages: tuple[str, ...]
    system_prompt: str | None
    queries: tuple[Query, ...]
    targets: tuple[Target, ...]
    search: tuple[bool, ...]
    repetitions: int
    output: Path
    operations: Operations
    budget: Budget
    input_hashes: dict = field(default_factory=dict)
    transport: str | None = None
    source_path: Path | None = None
    reasoning: tuple[bool | None, ...] = (None,)
    search_location: tuple[str, ...] | None = None
    search_locations: dict = field(default_factory=dict)
    gui: GuiPlan | None = None


def _conditions(run: dict, name: str) -> tuple:
    if name not in run:
        return (False,) if name == "web_search" else (None,)
    values = run[name]
    if (not isinstance(values, list) or not values or any(type(v) is not bool for v in values)
            or len(values) != len(set(values))):
        default = "[false]" if name == "web_search" else "one provider-default cell"
        raise StudyError(f"run.{name}: use a nonempty list of distinct booleans, e.g. [false, true] (omission selects {default})")
    return tuple(values)


def _policy(raw: dict, directory: Path) -> tuple[Operations, Budget]:
    defaults = Operations()
    ops = table(raw.get("operations", {}), "operations", set(vars(defaults)))
    policy = Operations(**{key: integer(value, f"operations.{key}", maximum=3 if key == "max_attempts" else None)
                           for key, value in ops.items()})
    budget = table(raw.get("budget", {}), "budget", {"max_usd", "price_catalog"})
    cap = budget.get("max_usd")
    if cap is not None and cap != "unlimited":
        try:
            amount = Decimal(text(cap, "budget.max_usd"))
        except InvalidOperation as exc:
            raise StudyError("budget.max_usd: expected a positive decimal string or 'unlimited'") from exc
        if not amount.is_finite() or amount <= 0:
            raise StudyError("budget.max_usd: expected a positive decimal string or 'unlimited'")
    catalog = directory / text(budget["price_catalog"], "budget.price_catalog") if "price_catalog" in budget else None
    return policy, Budget(cap, catalog)


def read_toml(path: Path, *, parse_float=float) -> tuple[dict, str]:
    try:
        data = path.read_bytes()
        return tomllib.loads(data.decode("utf-8-sig"), parse_float=parse_float), hashlib.sha256(data).hexdigest()
    except (OSError, UnicodeError, tomllib.TOMLDecodeError) as exc:
        raise StudyError(f"{path}: {exc}") from exc


def output_locator(path: Path) -> tuple[Path, str, str]:
    """Read the storage coordinates without expanding queries or planning jobs."""
    path = path.absolute()
    raw, _ = read_toml(path)
    try:
        study_id = text(raw["study"]["id"], "study.id")
        key = text(raw.get("run", {}).get("key", "default"), "run.key")
        output = text(raw["output"]["directory"], "output.directory")
    except (KeyError, TypeError, AttributeError) as exc:
        raise StudyError("Campaign locator requires study.id, output.directory and an optional run.key") from exc
    return path.parent / output, study_id, key


def load_study(path: Path, *, runs: int | None = None, query: str | None = None,
               language: str | None = None) -> Study:
    path = Path(path).absolute()
    raw, study_hash = read_toml(path)
    if type(raw.get("schema_version")) is not int or raw["schema_version"] != 1:
        raise StudyError("schema_version: expected the integer 1")
    table(raw, "study file", {"schema_version", "study", "run", "output", "defaults",
                              "providers", "operations", "budget", "queries", "search_locations", "gui"})
    cfg = table(raw.get("study"), "study", {"id", "languages", "system_prompt"})
    study_id = text(cfg.get("id"), "study.id")
    langs = languages(cfg.get("languages"))
    system = cfg.get("system_prompt")
    if system is not None and not isinstance(system, str):
        raise StudyError("study.system_prompt: expected a string")
    run = table(raw.get("run", {}), "run", {"key", "repetitions", "web_search", "reasoning", "transport", "search_location"})
    selected, locations = profiles(raw, run)
    transport = run.get("transport")
    if transport is not None and transport not in ("fake", "direct"):
        raise StudyError("run.transport: expected fake or direct")
    key = text(run.get("key", "default"), "run.key")
    repetitions = integer(run.get("repetitions", 1), "run.repetitions")
    gui = gui_plan(raw["gui"], repetitions) if "gui" in raw else None
    if runs is not None:
        repetitions = integer(runs, "--runs")
    conditions = _conditions(run, "web_search")
    reasoning = _conditions(run, "reasoning")
    output = table(raw.get("output"), "output", {"directory"})
    output_dir = path.parent / text(output.get("directory"), "output.directory")
    defaults = table(raw.get("defaults", {}), "defaults", {"generation"})
    shared = generation_settings(defaults.get("generation", {}), "defaults.generation")
    targets = resolve_targets(raw.get("providers"), shared, assigned=reasoning != (None,))
    ops, budget = _policy(raw, path.parent)
    hashes = {}
    queries = expand_queries(raw.get("queries", {}), path.parent, langs, query, language, hashes)
    return Study(study_id, key, langs, system, queries, targets, conditions, repetitions,
                 output_dir, ops, budget, {"toml": study_hash, "query_files": hashes}, transport, path, reasoning,
                 selected, locations, gui)
