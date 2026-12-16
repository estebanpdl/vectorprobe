"""Private JSONL evidence, deduplicated imports and explicit removal."""

from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import sys

from ..auth import protection
from ..configuration.schema import StudyError, unique_json_object
from ..configuration.settings import ENDPOINTS, GENERATION_KEYS, SEARCH_KEYS
from ..configuration.search_locations import FIELDS
from .observations import canonical, received, surface, timestamp
from .storage import knowledge_directory, read_private, replace_private, write_new


_BASE = {"version", "kind", "provider", "model", "study_id", "campaign", "receipt", "observed_at",
         "condition", "outcome", "imports"}
_API = _BASE | {"endpoint", "api_version", "adapter", "route", "served_route", "served_provider", "control",
                "usage", "cost_usd", "cost_kind", "error"}
_CONDITION = {"reasoning", "enabled", "effort", "generation", "reasoning_controls", "capture", "web_search",
              "search_options", "location", "location_fields", "allowed_routes", "allow_fallbacks", "zdr"}
_CONTROL_NAMES = {"reasoning.effort", "reasoning_effort", "completion_args.reasoning_effort", "reasoning.enabled",
                  "thinking.type", "thinking.budget_tokens", "thinkingConfig.thinkingBudget", "thinkingConfig.thinkingLevel"}
_CAPTURE = {"reasoning.summary", "thinking.display", "thinkingConfig.includeThoughts", "use_encrypted_content"}
_NAME = "observations.jsonl"
_NOTICE = ".observations-recovered"
_HEX = re.compile("[0-9a-f]{64}")


def _require(check):
    if not check:
        raise StudyError("Invalid knowledge observation")


def _time(value):
    _require(isinstance(value, str) and datetime.fromisoformat(value).tzinfo is not None)


def _scalars(values, keys):
    _require(isinstance(values, dict) and values.keys() <= keys
             and all(v is None or type(v) in (str, bool, int, float) for v in values.values()))


def _validate(row):
    _require(isinstance(row, dict) and type(row.get("version")) is int and row.get("version") == 1
             and row.get("kind") in ("api", "surface"))
    api = row["kind"] == "api"
    _require(row.keys() == (_API if api else _BASE | {"surface", "supersedes"}))
    for key in ("study_id", "campaign", "receipt", "outcome"):
        _require(isinstance(row[key], str) and row[key])
    _require(_HEX.fullmatch(row["campaign"]) and _HEX.fullmatch(row["receipt"]))
    _time(row["observed_at"])
    _require(isinstance(row["imports"], list))
    for source in row["imports"]:
        _require(isinstance(source, dict) and source.keys() == {"sha256", "imported_at"})
        _require(_HEX.fullmatch(source["sha256"]))
        _time(source["imported_at"])
    condition = row["condition"]
    _require(isinstance(condition, dict))
    if not api:
        _require(row["provider"] is None and isinstance(row["surface"], str))
        _require(all(v is None or isinstance(v, str) for v in (row["model"], row["supersedes"])))
        _require(condition.keys() == {"ui_reasoning_shown", "ui_search_shown"})
        _require(all(v in ("on", "off", "unknown") for v in condition.values()))
        _require(row["outcome"] in ("answer", "refusal", "no_answer"))
        return
    _require(row["provider"] in ENDPOINTS and condition.keys() == _CONDITION)
    for key in ("model", "endpoint", "api_version", "adapter"):
        _require(isinstance(row[key], str) and row[key])
    for key in ("route", "served_route", "served_provider", "cost_kind", "cost_usd", "control"):
        _require(row[key] is None or isinstance(row[key], str))
    _require(condition["reasoning"] in ("on", "off", "provider_default"))
    _require(all(type(condition[k]) is bool for k in ("web_search", "zdr", "allow_fallbacks")))
    _require(condition["enabled"] is None or type(condition["enabled"]) is bool)
    _require(condition["effort"] is None or isinstance(condition["effort"], str))
    _require(isinstance(condition["location"], str))
    _require(isinstance(condition["allowed_routes"], list) and
             all(isinstance(tag, str) for tag in condition["allowed_routes"]))
    _scalars(condition["generation"], GENERATION_KEYS)
    _scalars(condition["search_options"], SEARCH_KEYS[row["provider"]])
    _scalars(condition["location_fields"], FIELDS)
    _scalars(condition["reasoning_controls"], _CONTROL_NAMES)
    _require(isinstance(condition["capture"], dict))
    capture = dict(condition["capture"])
    _require(capture.pop("include", []) in ([], ["reasoning.encrypted_content"]))
    _scalars(capture, _CAPTURE)
    _require(isinstance(row["usage"], dict) and row["usage"].keys() == {"input", "output", "reasoning"})
    _require(all(v is None or (type(v) is int and 0 <= v < 2**63) for v in row["usage"].values()))
    if row["outcome"] in ("rejected", "received_error"):
        _require(row["outcome"] == "rejected" or row["control"] is None)
        _scalars(row["error"], {"code", "type", "message"})
        _require(row["error"].keys() == {"code", "type", "message"})
    else:
        _require(row["error"] is None and row["control"] is None)


def _unique(rows):
    result = {}
    for row in rows:
        _validate(row)
        key = tuple(row[k] for k in ("kind", "study_id", "campaign", "receipt", "observed_at"))
        if key in result:
            if result[key] | {"imports": []} != row | {"imports": []}:
                raise StudyError("Conflicting knowledge records for one receipt")
        else:
            result[key] = row
    return result


def _read(path, *, repair=False):
    if protection.inspect_path(path) is None:
        return {}
    raw = read_private(path)
    # The newline commits the record. Split before decoding in case a UTF-8 character tore.
    end = raw.rfind(b"\n") + 1
    try:
        lines = raw[:end].decode("utf-8").split("\n")[:-1]
        rows = _unique(json.loads(line, object_pairs_hook=unique_json_object) for line in lines)
    except (ValueError, TypeError, KeyError, RecursionError, OverflowError) as exc:
        raise StudyError("Invalid knowledge observations file") from exc
    if repair and end < len(raw):
        replace_private(path.with_name(_NOTICE), b"pending\n")
        replace_private(path, raw[:end])
    return rows


def _load(*, show):
    directory = knowledge_directory()
    if directory is None or protection.inspect_path(directory / _NAME) is None:
        return [], False
    with protection.private_lock(directory / ".observations.lock", busy="Knowledge store is busy. Retry later."):
        rows = list(_read(directory / _NAME, repair=show).values())
        notice = directory / _NOTICE
        if show and protection.inspect_path(notice) is not None and read_private(notice):
            replace_private(notice, b"")
            return rows, True
        return rows, False


def read():
    return _load(show=False)[0]


def read_for_display():
    return _load(show=True)


def _interrupted(path):
    if protection.inspect_path(path) is None:
        return False
    with os.fdopen(protection.open_private(path), "rb") as stream:
        if not stream.seek(0, os.SEEK_END):
            return False
        stream.seek(-1, os.SEEK_END)
        return stream.read(1) != b"\n"


def _encode(rows):
    return "".join(canonical(row) + "\n" for row in rows).encode("utf-8")


def _append_locked(path, rows):
    raw = _encode(rows)
    fd = protection.open_private(path, writable=True, create=protection.inspect_path(path) is None)
    with os.fdopen(fd, "r+b") as stream:
        stream.seek(0, os.SEEK_END)
        stream.write(raw)
        stream.flush()
        os.fsync(fd)
    protection.sync_directory(path.parent)


def append(rows, *, provenance=None, check_existing=True):
    batch = _unique(rows)
    if not batch:
        return 0
    directory = knowledge_directory(create=True)
    path = directory / _NAME
    with protection.private_lock(directory / ".observations.lock", busy="Knowledge store is busy. Retry later."):
        if check_existing or _interrupted(path):
            seen = _read(path, repair=True)
            _unique([*seen.values(), *batch.values()])
            batch = {key: row for key, row in batch.items() if key not in seen}
        if not batch:
            return 0
        if provenance:
            for row in batch.values():
                row["imports"].append(provenance)
        _append_locked(path, batch.values())
        return len(batch)


def _warn():
    try:
        print("vectorprobe: receipt saved in campaign. Could not update shared knowledge.", file=sys.stderr)
    except (OSError, ValueError):
        pass


def merge_recovered(records, *, add_missing=False):
    """Repair verified (observation, request) pairs. Ordinary imports still require exact matches."""
    from ..execution.rejections import same_control

    batch = _unique(row for row, _ in records)
    if not batch:
        return 0
    requests = {row["receipt"]: request for row, request in records}
    directory = knowledge_directory(create=add_missing)
    if directory is None:
        return 0
    path = directory / _NAME
    changed = 0
    added = []
    with protection.private_lock(directory / ".observations.lock", busy="Knowledge store is busy. Retry later."):
        seen = _read(path, repair=True)
        for key, row in batch.items():
            prior = seen.get(key)
            if prior is None:
                if add_missing:
                    added.append(row)
                continue
            original = prior | {"imports": []}
            if original == row:
                continue
            if (original == (row | {"control": prior["control"]})
                    and same_control(requests[row["receipt"]], prior["control"], row["control"])):
                continue
            # Before the outcome split all received errors were labelled rejected.
            # An undecided duplicate already records the receipt. Leave it intact.
            if (prior["outcome"] != "rejected" or prior["control"] is not None
                    or row["outcome"] not in ("received_error", "rejected")
                    or original != (row | {"outcome": "rejected", "control": None})):
                raise StudyError("Conflicting knowledge records for one receipt")
            if row["control"]:
                seen[key] = prior | {"control": row["control"]}
                changed += 1
        if changed:
            replace_private(path, _encode([*seen.values(), *added]))
        elif added:
            _append_locked(path, added)
    return changed + len(added)


def record_api(study_id, job, *args, recovering=False):
    try:
        row = received(study_id, job, *args)
        if row and recovering:
            merge_recovered([(row, job.cell.request)], add_missing=True)
        elif row:
            append([row], check_existing=False)
    except (OSError, ValueError, KeyError, TypeError, OverflowError, RecursionError):
        _warn()


def record_manual(study_id, run_id, revisions):
    try:
        append(surface(study_id, run_id, revision) for revision in revisions)
    except (OSError, ValueError, KeyError, TypeError, OverflowError, RecursionError):
        _warn()


def _exchange_path(path):
    path = protection.local_path(Path(path).absolute())
    home = protection.home_path().resolve()
    if path.resolve().is_relative_to(home):
        raise StudyError("Use an exchange file outside the application home")
    # The destination itself need not exist. Check its actual directory before
    # creating it, including when the input uses a different directory alias.
    parent = path.parent.resolve(strict=True)
    if parent.is_relative_to(home):
        raise StudyError("Use an exchange file outside the application home")
    info = protection.inspect_path(path)
    if info is not None and (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1):
        raise StudyError("Expected a regular, unlinked exchange file")
    return parent / path.name, info


def _read_exchange(path):
    source, expected = _exchange_path(path)
    if expected is None:
        raise StudyError("Knowledge exchange file is missing")
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    with os.fdopen(os.open(source, flags), "rb") as stream:
        opened = os.fstat(stream.fileno())
        _, current = _exchange_path(source)
        if (not stat.S_ISREG(opened.st_mode) or opened.st_nlink != 1 or current is None
                or not os.path.samestat(expected, opened) or not os.path.samestat(current, opened)):
            raise StudyError("Knowledge exchange file changed while opening")
        return stream.read()


def export_file(path):
    rows = read()
    payload = {"version": 1, "exported_at": timestamp(), "observations": rows}
    target, _ = _exchange_path(path)
    write_new(target, (canonical(payload) + "\n").encode("utf-8"))
    return len(rows)


def import_file(path):
    raw = _read_exchange(path)
    try:
        data = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=unique_json_object)
        _require(isinstance(data, dict) and data.keys() == {"version", "exported_at", "observations"})
        _require(data["version"] == 1 and isinstance(data["observations"], list))
        _time(data["exported_at"])
        source = {"sha256": hashlib.sha256(raw).hexdigest(), "imported_at": timestamp()}
        return append(data["observations"], provenance=source)
    except (TypeError, KeyError, ValueError, RecursionError, OverflowError) as exc:
        raise StudyError("Invalid or conflicting knowledge import") from exc


def matches(row, provider, model):
    actual = "surface" if row["kind"] == "surface" else row["provider"]
    return (provider is None or actual == provider) and (model is None or row["model"] == model)


def forget(provider, model):
    directory = knowledge_directory()
    if directory is None:
        return 0
    path = directory / _NAME
    with protection.private_lock(directory / ".observations.lock", busy="Knowledge store is busy. Retry later."):
        rows = _read(path, repair=True).values()
        keep = [row for row in rows if not matches(row, provider, model)]
        removed = len(rows) - len(keep)
        if removed:
            replace_private(path, _encode(keep))
        return removed
