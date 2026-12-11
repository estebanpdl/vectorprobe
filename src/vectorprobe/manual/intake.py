"""Prepare one complete import and keep its evidence private until publication."""

from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory

from ..configuration.schema import StudyError
from ..configuration.study import Study
from .evidence import copy_evidence, evidence_availability, restricted_directory, verify_original
from .records import require_valid, starter, validate_record
from .tabular import file_format, read_table


@dataclass(frozen=True)
class ObservationRow:
    number: int
    record: dict


@dataclass(frozen=True)
class PreparedBatch:
    input_sha256: str
    rows: tuple[ObservationRow, ...]
    directory: Path | None


def _duplicates(rows, errors):
    coordinates = {}
    corrections = {}
    for row in rows:
        record = row.record
        coordinate = tuple(record[key] for key in (
            "query_id", "language", "surface", "model_label", "ui_search_shown",
            "ui_reasoning_shown", "observer", "repetition",
        ))
        previous = coordinates.setdefault(coordinate, row.number)
        if previous != row.number:
            errors.append(f"row {row.number}, repetition: duplicate observation coordinates from row {previous}")
        revision = record["supersedes"]
        if revision:
            previous = corrections.setdefault(revision, row.number)
            if previous != row.number:
                errors.append(f"row {row.number}, supersedes: revision already referenced on row {previous}")


@contextmanager
def prepare_import(study: Study, path: Path, *, staging_parent: Path | None = None):
    """Yield a validated batch with verified file copies for the caller's transaction."""
    suffix = file_format(path)
    data = path.read_bytes()
    queries = {query.id: starter(query) for query in study.queries}
    rows, errors = [], []
    for number, fields in read_table(suffix, data, errors):
        record = validate_record(fields, queries, number, errors)
        if record is not None:
            rows.append(ObservationRow(number, record))
    _duplicates(rows, errors)
    with ExitStack() as stack:
        directory = None
        declared = [row for row in rows if row.record["evidence_files"]]
        if declared:
            try:
                root = restricted_directory(study.source_path.parent / "ev")
                parent = restricted_directory(staging_parent) if staging_parent is not None else root
                directory = Path(stack.enter_context(TemporaryDirectory(dir=parent, prefix=".manual-intake-")))
            except (OSError, StudyError) as exc:
                for row in declared:
                    errors.append(f"row {row.number}, evidence_files: {exc}")
                require_valid(errors)
            originals = {}
            for row in declared:
                copied = []
                seen = set()
                for entry in row.record["evidence_files"]:
                    try:
                        pointer = copy_evidence(root, entry, directory)
                        name = pointer["path"]
                        if name in seen:
                            raise StudyError(f"duplicate attachment {name}")
                        seen.add(name)
                        if name in originals and originals[name][1] != pointer:
                            raise StudyError(f"{name}: evidence changed during import")
                        originals[name] = (row.number, pointer)
                        copied.append(pointer)
                    except (OSError, StudyError) as exc:
                        errors.append(f"row {row.number}, evidence_files: {exc}")
                row.record["evidence_files"] = copied
            for number, pointer in originals.values():
                try:
                    verify_original(root, pointer)
                    if evidence_availability(directory, pointer) != "available":
                        raise StudyError("staged evidence disappeared during import")
                except (OSError, StudyError) as exc:
                    errors.append(f"row {number}, evidence_files: {exc}")
        require_valid(errors)
        yield PreparedBatch(sha256(data).hexdigest(), tuple(rows), directory)
