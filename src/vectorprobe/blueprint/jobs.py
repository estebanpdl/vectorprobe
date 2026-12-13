"""Publish immutable capture jobs and verify their original bytes during offline replay."""

from hashlib import sha256
import json
import os
import re

from ..auth import protection
from ..configuration.schema import StudyError
from ..execution.journal import encode
from ..manual.evidence import restricted_directory
from .capture import Collector
from .content import Extractor, utc_now
from .prompt_template import load_template
from .recipe import load_recipe
from .transport import Client


def _write(path, body):
    with os.fdopen(protection.open_private(path, create=True, writable=True), "wb") as target:
        target.write(body)
        target.flush()
        os.fsync(target.fileno())
    return sha256(body).hexdigest()


def _bytes(value):
    return (encode(value) + "\n").encode("utf-8")


def _digest(value):
    if not isinstance(value, str) or not re.fullmatch("[0-9a-f]{64}", value):
        raise StudyError("invalid SHA-256 in the capture job")
    return value


def _read(path, expected=None):
    with os.fdopen(protection.open_private(path), "rb") as source:
        raw = source.read()
    if expected is not None and sha256(raw).hexdigest() != _digest(expected):
        raise StudyError(f"{path.name}: capture SHA-256 mismatch")
    return raw


def _json(path, expected):
    data = json.loads(_read(path, expected))
    if not isinstance(data, dict):
        raise StudyError(f"{path.name}: expected a capture record")
    return data


def _new_directory(path):
    protection.create_private_directory(path)
    protection.check_private(path, directory=True)
    protection.sync_directory(path.parent)
    return path


def _save_snapshot(root, snapshot):
    files = {name: sha256(body).hexdigest() for name, body in snapshot.files.items()}
    metadata = _bytes(dict(version=1, **snapshot.metadata, files=files))
    identity = sha256(metadata).hexdigest()
    destination = _new_directory(root / identity)
    for name, body in snapshot.files.items():
        _write(destination / name, body)
    _write(destination / "snapshot.json", metadata)
    protection.sync_directory(destination)
    return identity


def capture_job(recipe, collector):
    root = recipe.directory
    restricted_directory(recipe.path.parent)
    protection.ensure_home(root.parent)
    try:
        _new_directory(root)
    except FileExistsError as exc:
        raise StudyError("capture job already exists. Select saved snapshots or a new job name") from exc
    _write(root / "recipe.toml", recipe.source)
    snapshots = _new_directory(root / "snapshots")
    receipts = _new_directory(root / "receipts")
    entries = []
    seen = {}
    for index, source in enumerate(recipe.sources, 1):
        url = source.url
        if url not in seen:
            receipt, snapshot = collector.collect(url)
            if snapshot:
                receipt["snapshot_id"] = _save_snapshot(snapshots, snapshot)
            raw = _bytes(dict(version=1, **receipt))
            filename = f"{index:06d}.json"
            digest = _write(receipts / filename, raw)
            protection.sync_directory(receipts)
            seen[url] = dict(named_url=url, receipt=filename, receipt_sha256=digest,
                             outcome=receipt["outcome"], snapshot_id=receipt.get("snapshot_id"))
        entries.append(dict(entry=index, **seen[url], languages=list(source.languages), narrative=source.narrative))
    manifest = dict(version=1, recipe=recipe.preview(), completed_at=utc_now(), entries=entries)
    digest = _write(root / "job.json", _bytes(manifest))
    # This seal is written last. A stopped job can never be mistaken for a complete replay.
    _write(root / "job.sha256", (digest + "\n").encode("ascii"))
    protection.sync_directory(root)
    return manifest


def read_snapshot(root, identity, url):
    """Return verified metadata and extracted text for this named occurrence."""
    directory = root / "snapshots" / _digest(identity)
    record = _json(directory / "snapshot.json", identity)
    if record.get("version") != 1 or record.get("named_url") != url:
        raise StudyError("snapshot does not identify the named source")
    method = record.get("method")
    required = {"main.html", "text.txt", "rendered.html"} if method == "playwright" else {"main.html", "text.txt"}
    files = record.get("files")
    if method not in {"http", "playwright", "wayback"} or not isinstance(files, dict) or set(files) != required:
        raise StudyError("incomplete snapshot file list or unknown method")
    contents = {name: _read(directory / name, digest) for name, digest in files.items()}
    return record, contents["text.txt"].decode("utf-8")


def verified_job(recipe, *, keep_text=False):
    root = recipe.directory
    restricted_directory(root)
    if not (root / "job.sha256").is_file():
        raise StudyError("capture job has no completion seal. Select a completed job")
    try:
        digest = _read(root / "job.sha256").decode("ascii").strip()
        manifest = _json(root / "job.json", _digest(digest))
        if manifest.get("version") != 1 or manifest.get("recipe") != recipe.preview():
            raise StudyError("saved job does not match this recipe")
        _read(root / "recipe.toml", recipe.preview()["recipe_sha256"])
        entries = manifest.get("entries")
        if not isinstance(entries, list) or len(entries) != len(recipe.sources):
            raise StudyError("incomplete named URL receipt list")
        seen = {}
        sources = {}
        for index, (source, entry) in enumerate(zip(recipe.sources, entries), 1):
            url = source.url
            if not isinstance(entry, dict) or entry.get("entry") != index or entry.get("named_url") != url:
                raise StudyError("named URL receipt order differs from the recipe")
            if entry.get("languages") != list(source.languages) or entry.get("narrative") != source.narrative:
                raise StudyError("named URL metadata differs from the recipe")
            reference = {k: entry.get(k) for k in ("receipt", "receipt_sha256", "outcome", "snapshot_id")}
            if url in seen:
                if reference != seen[url]:
                    raise StudyError("repeated URL points to another receipt")
                continue
            if reference["receipt"] != f"{index:06d}.json":
                raise StudyError("invalid capture receipt reference")
            receipt = _json(root / "receipts" / reference["receipt"], _digest(reference["receipt_sha256"]))
            if (receipt.get("version") != 1 or receipt.get("named_url") != url
                    or receipt.get("outcome") != reference["outcome"]
                    or receipt.get("snapshot_id") != reference["snapshot_id"]):
                raise StudyError("capture receipt identity differs from its entry")
            if receipt.get("outcome") == "captured":
                identity = receipt.get("snapshot_id")
                _, narrative = read_snapshot(root, identity, url)
                if keep_text:
                    sources[identity] = (narrative, source.languages)
            elif receipt.get("snapshot_id") is not None:
                raise StudyError("unsuccessful URL receipt points to a snapshot")
            seen[url] = reference
        return manifest, sources
    except (ValueError, UnicodeError, RecursionError) as exc:
        raise StudyError(f"invalid saved capture: {exc}") from exc


def replay_job(recipe):
    manifest, _ = verified_job(recipe)
    return manifest


def draft_inputs(recipe, template):
    manifest, sources = verified_job(recipe, keep_text=True)
    prompts = [template.render(identity, body, tags) for identity, (body, tags) in sources.items()]
    return manifest, prompts


def run(path, *, capture=False, saved=False, template_path=None):
    if capture and template_path is not None:
        raise StudyError("--template applies to a local preview or to --saved-snapshots")
    recipe = load_recipe(path)
    extra = {}
    if capture:
        try:
            extractor = Extractor()
        except ImportError as exc:
            raise StudyError("install the locked trafilatura dependency before capture") from exc
        manifest = capture_job(recipe, Collector(recipe, Client(recipe.limits), extractor))
    elif saved:
        if template_path is None:
            manifest = replay_job(recipe)
        else:
            template = load_template(template_path)
            manifest, prompts = draft_inputs(recipe, template)
            extra = dict(draft_template=template.identity(), draft_inputs=[prompt.preview() for prompt in prompts])
    else:
        template = load_template(template_path)
        preview = dict(**recipe.preview(), draft_template=dict(**template.identity(), system=template.system,
                                                               message=template.message))
        print(json.dumps(preview, ensure_ascii=False, indent=2))
        return 0
    print(json.dumps(dict(job=recipe.job, directory=str(recipe.directory), entries=manifest["entries"], **extra),
                     ensure_ascii=False, indent=2))
    return int(any(entry["outcome"] != "captured" for entry in manifest["entries"]))
