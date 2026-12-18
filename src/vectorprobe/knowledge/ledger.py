"""Private JSONL evidence, deduplicated imports and explicit removal."""

from contextlib import nullcontext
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
from . import exclusions
from .accuracy import forget_locked
from .attempt_schema import validate_attempt
from .observations import attempt_observation, canonical, received_view, single_fallback, timestamp, without_diagnostics
from .storage import knowledge_directory, read_private, replace_private, write_new


_API = {"version", "kind", "provider", "model", "study_id", "campaign", "receipt", "observed_at",
        "condition", "outcome", "imports", "endpoint", "api_version", "adapter", "route",
        "served_route", "served_provider", "control", "usage", "cost_usd", "cost_kind", "error"}
_CONDITION = {"reasoning", "enabled", "effort", "generation", "reasoning_controls", "capture", "web_search",
              "search_options", "location", "location_fields", "allowed_routes", "allow_fallbacks", "zdr"}
_CONTROL_NAMES = {"reasoning.effort", "reasoning_effort", "completion_args.reasoning_effort", "reasoning.enabled",
                  "thinking.type", "thinking.budget_tokens", "thinkingConfig.thinkingBudget", "thinkingConfig.thinkingLevel"}
_CAPTURE = {"reasoning.summary", "thinking.display", "thinkingConfig.includeThoughts", "use_encrypted_content"}
_NAME = "observations.jsonl"
_NOTICE = ".observations-recovered"
_HEX = re.compile("[0-9a-f]{64}")


class _Conflict(StudyError):
    """Two valid observations disagree on the same receipt."""


def _require(check):
    if not check:
        raise StudyError("Invalid knowledge observation")


def _time(value):
    _require(isinstance(value, str) and datetime.fromisoformat(value).tzinfo is not None)


def _scalars(values, keys):
    _require(isinstance(values, dict) and values.keys() <= keys
             and all(v is None or type(v) in (str, bool, int, float) for v in values.values()))


def _validate(row):
    """Check the stored shape before discarding legacy diagnostics for use and comparison."""
    _require(isinstance(row, dict) and type(row.get("version")) is int and row["version"] in (1, 2))
    enriched = row["version"] == 2
    _require(row.keys() == (_API | {"attempt"} if enriched else _API) and row["kind"] == "api")
    for key in ("study_id", "campaign", "receipt"):
        _require(isinstance(row[key], str) and row[key])
    _require((enriched and row["outcome"] is None) or (isinstance(row["outcome"], str) and row["outcome"]))
    _require(_HEX.fullmatch(row["campaign"]) and _HEX.fullmatch(row["receipt"]))
    _time(row["observed_at"])
    _require(isinstance(row["imports"], list))
    for source in row["imports"]:
        _require(isinstance(source, dict) and source.keys() == {"sha256", "imported_at"})
        _require(_HEX.fullmatch(source["sha256"]))
        _time(source["imported_at"])
    condition = row["condition"]
    _require(isinstance(condition, dict))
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
        _scalars(row["error"], {"code", "type", "message", "gateway_wide"})
        _require({"code", "type"} <= row["error"].keys())
        if "gateway_wide" in row["error"]:
            _require(row["error"]["gateway_wide"] is True and row["control"] and single_fallback(row)
                     and row["error"]["code"] in (None, "unsupported_parameter", "unsupported_value")
                     and not row["served_route"] and not row["served_provider"])
    else:
        _require(row["error"] is None and row["control"] is None)
    if enriched:
        validate_attempt(row)
    return without_diagnostics(row)


def _identity(row):
    return row["study_id"], row["campaign"], row["receipt"]


def _combine(prior, row, request=None):
    """Compare a shared receipt in its common version, retaining local measurements and provenance."""
    from ..execution.rejections import same_control

    if prior["version"] == row["version"]:
        left, right = prior, row
    else:
        left, right = received_view(prior), received_view(row)
        if left is None or right is None:
            raise _Conflict("Conflicting knowledge records for one receipt")
    original = left | {"imports": []}
    incoming = right | {"imports": []}
    if (left["error"] and right["error"]
            and (left["error"].get("gateway_wide") or right["error"].get("gateway_wide"))):
        # Older projections lack scope. Keep verified scope from either copy and compare all other fields.
        original["error"] = left["error"] | {"gateway_wide": True}
        incoming["error"] = right["error"] | {"gateway_wide": True}
        prior = prior | {"error": original["error"]}
    same = original == incoming
    if not same and request is not None:
        # Only a verified local receipt can repair an older undecided rejection.
        if (prior["outcome"] == "rejected" and prior["control"] is None
                and row["outcome"] in ("received_error", "rejected")):
            same = original == (incoming | {"outcome": "rejected", "control": None})
            prior = prior | {"control": row["control"]}
        elif original == (incoming | {"control": prior["control"]}):
            same = same_control(request, prior["control"], row["control"])
    if not same:
        raise _Conflict("Conflicting knowledge records for one receipt")
    if prior["version"] == 1 and row["version"] == 2:
        prior = prior | {"version": 2, "attempt": row["attempt"]}
    return prior


def _unique(rows, *, keep_private=False):
    result = {}
    for row in rows:
        if isinstance(row, dict) and row.get("kind") == "exclusion":
            key = exclusions.key(row)
            if keep_private:
                _require(key not in result)
                result[key] = row
            continue
        if isinstance(row, dict) and row.get("kind") == "surface":
            # Keep retired rows intact on unrelated rewrites. Never import or report them.
            if keep_private:
                result[("surface", len(result))] = row
            continue
        row = _validate(row)
        key = _identity(row)
        result[key] = _combine(result[key], row) if key in result else row
    return result


def _decode(raw, *, keep_private):
    # The newline commits the record. Split before decoding in case a UTF-8 character tore.
    end = raw.rfind(b"\n") + 1
    try:
        lines = raw[:end].decode("utf-8").split("\n")[:-1]
        decoded = (json.loads(line, object_pairs_hook=unique_json_object) for line in lines)
        rows = _unique(decoded, keep_private=keep_private)
    except (ValueError, TypeError, KeyError, RecursionError, OverflowError) as exc:
        raise StudyError("Invalid knowledge observations file") from exc
    return rows, end


def _read(path, *, repair=False, keep_private=False):
    if protection.inspect_path(path) is None:
        return {}
    raw = read_private(path)
    rows, end = _decode(raw, keep_private=keep_private)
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


def receipt_times_locked(directory, required):
    """Check the source of a local score under the same lock used by forget."""
    rows = _read(directory / _NAME)
    if required and all(k in rows and rows[k]["version"] == 2 for k in required):
        return [datetime.fromisoformat(rows[k]["observed_at"]) for k in required]
    return []


def read_local():
    """Read one locked snapshot of legacy evidence and private attempt observations."""
    return _load(show=False)[0]


def read():
    return [view for row in read_local() if (view := received_view(row)) is not None]


def read_attempts():
    """Dispatch-level analytics are local. Legacy exchanges have no attempt measurements."""
    return [row for row in read_local() if row["version"] == 2]


def read_for_display(*, include_attempts=False):
    """Read both display views under one lock, consuming the recovery notice once."""
    rows, notice = _load(show=True)
    received = [view for row in rows if (view := received_view(row)) is not None]
    if include_attempts:
        return received, notice, [row for row in rows if row["version"] == 2]
    return received, notice


def _fresh_attempt(path, row):
    # New dispatches dominate writes. Avoid decoding the entire ledger on
    # every call, but check for a prior import or a torn tail under the lock.
    if protection.inspect_path(path) is None:
        return True
    raw = read_private(path)
    return raw.endswith(b"\n") and b"\\u00" not in raw and row["receipt"].encode("ascii") not in raw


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


def _write(batch, *, add_missing, requests=None, fresh=False):
    if not batch:
        return 0
    directory = knowledge_directory(create=add_missing)
    if directory is None:
        return 0
    path = directory / _NAME
    with protection.private_lock(directory / ".observations.lock", busy="Knowledge store is busy. Retry later."):
        if fresh and len(batch) == 1 and _fresh_attempt(path, next(iter(batch.values()))):
            _append_locked(path, batch.values())
            return 1
        seen = _read(path, repair=True, keep_private=True)
        changed = 0
        added = []
        for key, row in batch.items():
            prior = seen.get(key)
            if prior is None:
                if add_missing and not (requests and exclusions.reason(seen, row)):
                    added.append(row)
                continue
            merged = _combine(prior, row, requests.get(key) if requests else None)
            if merged != prior:
                _validate(merged)
                seen[key] = merged
                changed += 1
        if changed:
            replace_private(path, _encode([*seen.values(), *added]))
        elif added:
            _append_locked(path, added)
        return changed + len(added)


def append(rows, *, provenance=None, check_existing=True):
    batch = _unique(rows)
    if provenance:
        for key, row in batch.items():
            batch[key] = row | {"imports": [*row["imports"], provenance]}
            _validate(batch[key])
    return _write(batch, add_missing=True, fresh=not check_existing)


def _warn():
    try:
        print("vectorprobe: receipt saved in campaign. Could not update shared knowledge.", file=sys.stderr)
    except (OSError, ValueError):
        pass


def merge_recovered(records, *, add_missing=False):
    """Only verified (observation, request) pairs can repair a missing control."""
    batch = _unique(row for row, _ in records)
    requests = {_identity(row): request for row, request in records}
    return _write(batch, add_missing=add_missing, requests=requests)


def backfill(records, conflicts, excluded, *, dry_run):
    """Plan against a single ledger image. Publish all changes in one locked replacement."""
    rules = [exclusions.known(receipt) for receipt in excluded]
    records = [(_validate(row), request) for row, request in records]
    write = not dry_run and not conflicts and bool(records or rules)
    directory = knowledge_directory(create=write)
    lock = (protection.private_lock(directory / ".observations.lock", busy="Knowledge store is busy. Retry later.")
            if write else nullcontext())
    with lock:
        path = directory / _NAME if directory else None
        raw = read_private(path) if path and protection.inspect_path(path) is not None else b""
        seen, end = _decode(raw, keep_private=True)
        before = len(seen)
        for rule in rules:
            seen[exclusions.key(rule)] = rule
        new_rules = len(seen) - before
        decisions = dict.fromkeys(conflicts, "conflict")
        for row, request in records:
            receipt = row["receipt"]
            if receipt in conflicts:
                continue
            reason = exclusions.reason(seen, row)
            if reason:
                decisions[receipt] = reason
                continue
            key = _identity(row)
            prior = seen.get(key)
            if prior is None:
                seen[key] = row
                decisions[receipt] = "add"
                continue
            try:
                merged = _combine(prior, row, request)
            except _Conflict:
                decisions[receipt] = "conflict"
                continue
            _validate(merged)
            decisions[receipt] = "existing" if merged == prior else "upgrade"
            seen[key] = merged
        changes = new_rules or any(value in ("add", "upgrade") for value in decisions.values())
        if write and changes and "conflict" not in decisions.values():
            data = _encode(seen.values())
            if end < len(raw):
                replace_private(directory / _NOTICE, b"pending\n")
            replace_private(path, data)
        return decisions, new_rules


def record_api(study_id, job, *args, recovering=False, **kwargs):
    try:
        row = attempt_observation(study_id, job, *args, **kwargs)
        if row and recovering:
            merge_recovered([(row, job.cell.request)], add_missing=True)
        elif row:
            append([row], check_existing=False)
    except Exception:
        # The journal is authoritative even when the optional projection fails.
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
        _require(type(data["version"]) is int and data["version"] == 1 and isinstance(data["observations"], list))
        _require(all(isinstance(row, dict) and row.get("version") == 1 for row in data["observations"]))
        _time(data["exported_at"])
        source = {"sha256": hashlib.sha256(raw).hexdigest(), "imported_at": timestamp()}
        return append(data["observations"], provenance=source)
    except (TypeError, KeyError, ValueError, RecursionError, OverflowError) as exc:
        raise StudyError("Invalid or conflicting knowledge import") from exc


def matches(row, provider, model):
    return (row["kind"] == "api" and (provider is None or row["provider"] == provider)
            and (model is None or row["model"] == model))


def forget(provider, model):
    directory = knowledge_directory(create=True)
    path = directory / _NAME
    with protection.private_lock(directory / ".observations.lock", busy="Knowledge store is busy. Retry later."):
        rows = _read(path, repair=True, keep_private=True)
        rule = exclusions.cutoff(provider, model)
        removed = 0
        for key, row in list(rows.items()):
            if row["kind"] == "exclusion":
                if ("through" in row and (provider is None or row["provider"] == provider)
                        and (model is None or row["model"] == model)
                        and datetime.fromisoformat(row["through"]) <= datetime.fromisoformat(rule["through"])):
                    del rows[key]
            elif (provider is None and model is None) or matches(row, provider, model):
                del rows[key]
                removed += 1
                # Even a receipt dated ahead of this clock must stay forgotten.
                if (row["kind"] == "api" and
                        datetime.fromisoformat(row["observed_at"]) > datetime.fromisoformat(rule["through"])):
                    entry = exclusions.known(row["receipt"])
                    rows[exclusions.key(entry)] = entry
        rows.setdefault(exclusions.key(rule), rule)
        forget_locked(directory, provider, model)
        replace_private(path, _encode(rows.values()))
        return removed
