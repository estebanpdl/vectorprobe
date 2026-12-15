"""Immutable OpenRouter listings and the fingerprint of the bytes used for planning."""

from dataclasses import dataclass
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
import re

from ..auth import protection
from ..auth.schema import AuthError
from ..configuration.schema import StudyError, unique_json_object
from .storage import knowledge_directory, read_private, replace_private


_FILENAME = re.compile(r"openrouter-[0-9]{8}T[0-9]{6}\.[0-9]{6}Z\.json")


@dataclass(frozen=True)
class Snapshot:
    data: dict
    origin: str
    sha256: str

    def reference(self):
        return {"origin": self.origin, "sha256": self.sha256, "retrieved_at": self.data["retrieved_at"]}

    def covers(self, model):
        return model in self.data["models"] or self.unavailable_at(model) is not None

    def unavailable_at(self, model):
        return self.data.get("empty_models", {}).get(model) or self.data.get("delisted_models", {}).get(model)


def _timestamp(value):
    stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if stamp.tzinfo is None:
        raise ValueError("expected a timezone")
    return stamp


def _decode(raw, origin):
    try:
        data = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=unique_json_object)
        _timestamp(data["retrieved_at"])
        if type(data["format"]) is not int or data["format"] != 1 or not isinstance(data["models"], dict):
            raise ValueError("invalid format or model table")
        covered = set(data["models"])
        for table in ("empty_models", "delisted_models"):
            unavailable = data.get(table, {})
            if not isinstance(unavailable, dict) or covered.intersection(unavailable):
                raise ValueError(f"invalid {table} table")
            for stamp in unavailable.values():
                _timestamp(stamp)
            covered.update(unavailable)
        for listing in data["models"].values():
            if not isinstance(listing, dict):
                raise ValueError("invalid model listing")
            if "retrieved_at" in listing:
                _timestamp(listing["retrieved_at"])
        return Snapshot(data, origin, sha256(raw).hexdigest())
    except (ValueError, KeyError, TypeError, AttributeError, RecursionError) as exc:
        raise StudyError(f"Invalid OpenRouter snapshot ({origin}): {exc}") from exc


def local_snapshot(path, origin):
    try:
        return _decode(path.read_bytes(), origin)
    except OSError as exc:
        raise StudyError(f"Invalid OpenRouter snapshot {path}: {exc}") from exc


def _directory(*, create=False):
    root = knowledge_directory(create=create)
    if root is None:
        return None
    path = root / "catalog"
    if create:
        protection.ensure_home(path)
    elif protection.inspect_path(path) is None:
        return None
    else:
        protection.check_private(path, directory=True)
    return path


def inventory():
    directory = _directory()
    if directory is None:
        return []
    files = []
    for path in sorted(directory.iterdir()):
        if _FILENAME.fullmatch(path.name):
            protection.check_private(path)
            files.append({"file": path.name, "bytes": path.stat().st_size})
    return files


def _pointer_bytes(path):
    before = protection.inspect_path(path)
    if before is None:
        return None
    try:
        return read_private(path)
    except AuthError:
        # A publication between open and validation changes the file identity.
        # Retry once against the new pointer with all private checks intact.
        after = protection.inspect_path(path)
        if after is None or os.path.samestat(before, after):
            raise
        return read_private(path)


def current_snapshot():
    directory = _directory()
    if directory is None:
        return None
    try:
        raw = _pointer_bytes(directory / "current")
        if raw is None:
            return None
        pointer = json.loads(raw, object_pairs_hook=unique_json_object)
        name = pointer["file"]
        if not isinstance(name, str) or not _FILENAME.fullmatch(name):
            raise ValueError("invalid snapshot name")
        path = directory / name
        if protection.inspect_path(path) is None:
            raise ValueError("snapshot is missing")
        snapshot = _decode(read_private(path), "shared")
        if pointer["sha256"] != snapshot.sha256 or pointer["retrieved_at"] != snapshot.data["retrieved_at"]:
            raise ValueError("snapshot fingerprint mismatch")
        return snapshot
    except (ValueError, OSError, KeyError, TypeError, RecursionError) as exc:
        raise StudyError(f"Invalid shared OpenRouter catalog: {exc}") from exc


def publish(models, sources, *, targeted, skipped=(), empty=()):
    """Merge only after taking the lock so independent refreshes cannot lose each other."""
    directory = _directory(create=True)
    with protection.private_lock(directory / ".catalog.lock", busy="Model catalog is busy. Retry later."):
        try:
            previous = current_snapshot()
        except StudyError as exc:
            # A complete refresh can rebuild corrupt data. Never ignore unsafe
            # permissions, I/O failures or a partial update's missing history.
            if targeted or skipped or isinstance(exc.__cause__, (AuthError, OSError)):
                raise
            previous = None
        now = datetime.now(timezone.utc)
        stamp = now.isoformat(timespec="microseconds")
        path = directory / f"openrouter-{now:%Y%m%dT%H%M%S.%fZ}.json"
        prior = previous.data if previous else {}
        rows = dict(prior.get("models", {}))
        confirmed = dict(prior.get("empty_models", {}))
        delisted = dict(prior.get("delisted_models", {}))
        if not targeted:
            # An omission matters only for a previously covered model. Failed
            # requests keep their prior evidence and original retrieval time.
            for key in sorted(rows.keys() - models.keys() - set(empty) - set(skipped)):
                del rows[key]
                delisted[key] = stamp
        for key in empty:
            rows.pop(key, None)
            delisted.pop(key, None)
            confirmed[key] = stamp
        for key, value in models.items():
            confirmed.pop(key, None)
            delisted.pop(key, None)
            rows[key] = value | {"retrieved_at": stamp}
        data = {"format": 1, "retrieved_at": stamp, "sources": sources, "models": rows,
                "empty_models": confirmed, "delisted_models": delisted, "skipped_models": list(skipped)}
        raw = (json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode("utf-8")
        pointer = {"file": path.name, "sha256": sha256(raw).hexdigest(), "retrieved_at": stamp}
        replace_private(directory / "current", (json.dumps(pointer) + "\n").encode("utf-8"),
                        snapshot=(path, raw))
        return path, data
