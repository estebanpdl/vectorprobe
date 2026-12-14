"""Publish immutable draft reviews and verify evidence in approved query files."""

import csv
from datetime import datetime, timedelta
from hashlib import sha256
from io import StringIO
import json
from pathlib import Path
import re
from tempfile import TemporaryDirectory

from ..auth import protection
from ..configuration.schema import StudyError, unique_json_object
from ..planning.planner import digest
from .jobs import _bytes, _new_directory, _read, _write
from .prompt_template import variant_names
from .review_workbook import WORKBOOK, workbook_bytes


COLUMNS = ("id", "text", "language", "narrative", "variant", "provenance_id")
MANIFEST = "queries.manifest.json"
SHA256 = re.compile("[0-9a-f]{64}")


def candidate_records(term, source, receipt, candidates, *, narrative=None):
    for index, item in enumerate(candidates, 1):
        fact = dict(**item["provenance"], named_url=source, source_text_sha256=term["source_text_sha256"],
                    provider=receipt["provider"], model=receipt["model"], draft_time=receipt["draft_time"],
                    attempt_id=receipt["attempt_id"], receipt_sha256=receipt["receipt_sha256"],
                    response_sha256=receipt["response_sha256"], draft_job=receipt["draft_job"],
                    original_text=item["text"], original_text_sha256=sha256(item["text"].encode()).hexdigest(),
                    language=item["language"], narrative=narrative, variant=item["variant"], candidate_index=index)
        key = digest("draft-provenance", fact)
        row = dict(id="q-" + key, text=item["text"], language=item["language"], narrative=narrative,
                   variant=item["variant"], provenance_id=key)
        yield row, key, fact


def publish_review(proposal, approval, outcomes, records):
    rows, provenance = [], {}
    for row, key, fact in records:
        rows.append(row)
        provenance[key] = fact
    content = StringIO(newline="")
    writer = csv.DictWriter(content, COLUMNS, lineterminator="\n")
    writer.writeheader()
    writer.writerows(rows)
    csv_bytes = content.getvalue().encode("utf-8")
    payload = dict(version=1, draft_job=proposal.identity, approval=approval, journal="../../draft.sqlite",
                   sources=proposal.scope["entries"], template=proposal.scope["template"], outcomes=outcomes,
                   provenance=provenance, draft_csv_sha256=sha256(csv_bytes).hexdigest())
    fingerprint = digest("draft-manifest", payload)
    manifest_bytes = _bytes(dict(**payload, manifest_sha256=fingerprint))
    root = proposal.directory / "reviews"
    protection.ensure_home(root)
    destination = root / fingerprint
    files = {"queries.draft.csv": csv_bytes, MANIFEST: manifest_bytes}
    workbook = workbook_bytes(COLUMNS, rows, provenance, proposal.titles)
    if destination.exists():
        protection.check_private(destination, directory=True)
        for name, data in files.items():
            if _read(destination / name) != data:
                raise StudyError("published draft review differs from its journal")
        # Add the workbook to a verified legacy review without rewriting either sealed file.
        target = destination / WORKBOOK
        if protection.inspect_path(target) is not None:
            if _read(target) != workbook:
                raise StudyError("published draft workbook differs from its journal")
        elif workbook is not None:
            with TemporaryDirectory(dir=root, prefix=".workbook-") as staging:
                staged = Path(staging) / WORKBOOK
                _write(staged, workbook)
                staged.replace(target)
                protection.sync_directory(destination)
    else:
        if workbook is not None:
            files[WORKBOOK] = workbook
        with TemporaryDirectory(dir=root, prefix=".publish-") as staging:
            review = _new_directory(Path(staging) / "review")
            for name, data in files.items():
                _write(review / name, data)
            protection.sync_directory(review)
            review.rename(destination)
            protection.sync_directory(root)
    return dict(directory=str(destination), draft_csv=str(destination / "queries.draft.csv"),
                manifest=str(destination / MANIFEST), candidates=len(rows), outcomes=outcomes)


def _valid_record(key, record, job, variants):
    hashes = ("draft_job", "occurrence_id", "snapshot_id", "source_text_sha256", "original_text_sha256",
              "template_sha256", "schema_sha256", "receipt_sha256", "response_sha256", "attempt_id")
    fields = ("language", "named_url", "source_passage", "claim", "original_text", "provider", "model",
              "draft_time", "template_version")
    return (isinstance(record, dict) and record.get("draft_job") == job
            and all(isinstance(record.get(k), str) and SHA256.fullmatch(record[k]) for k in hashes)
            and all(isinstance(record.get(k), str) and record[k].strip() for k in fields)
            and (record.get("narrative") is None or
                 (isinstance(record["narrative"], str) and record["narrative"].strip()))
            and record.get("variant") in variants and variant_names(record) == variants
            and type(record.get("schema_version")) is int and record["schema_version"] == 1
            and (record.get("attribution") is None or isinstance(record["attribution"], str))
            and key == digest("draft-provenance", record)
            and sha256(record["original_text"].encode()).hexdigest() == record["original_text_sha256"])


def load_provenance(query_path):
    path = query_path.with_suffix(".manifest.json")
    try:
        data = json.loads(path.read_bytes().decode("utf-8-sig"), object_pairs_hook=unique_json_object)
        if not isinstance(data, dict) or type(data.get("version")) is not int or data["version"] != 1:
            raise StudyError("expected a version 1 draft manifest")
        fingerprint = data.pop("manifest_sha256", None)
        if digest("draft-manifest", data) != fingerprint:
            raise StudyError("draft manifest SHA-256 mismatch")
        facts = data["provenance"]
        if not isinstance(facts, dict):
            raise StudyError("expected a provenance index")
        template = data.get("template", {})
        if not isinstance(template, dict):
            raise StudyError("expected a draft template record")
        variants = variant_names(template)
        for key, record in facts.items():
            if not _valid_record(key, record, data.get("draft_job"), variants):
                raise StudyError("invalid provenance record or original text digest")
            if datetime.fromisoformat(record["draft_time"]).utcoffset() != timedelta(0):
                raise StudyError("expected a UTC timestamp for draft_time")
        return facts
    except (OSError, ValueError, KeyError, RecursionError) as exc:
        raise StudyError(f"{path}: {exc}") from exc


def approved_record(facts, row, provenance_id, where):
    record = facts.get(provenance_id)
    if (record is None or row["id"] != "q-" + provenance_id or
            ("narrative" in record and row.get("narrative") != record["narrative"]) or
            (row["language"], row.get("variant")) != (record["language"], record["variant"])):
        raise StudyError(f"{where}: unknown provenance or mismatched source row")
    return record
