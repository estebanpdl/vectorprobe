"""Prepare one complete import and keep its evidence private until publication."""

from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory

from ..configuration.schema import StudyError
from ..configuration.study import Study
from .evidence import STAGING_PREFIX, copy_evidence, evidence_availability, restricted_directory, verify_original
from .records import coordinates, require_valid, starter, validate_record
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

    def evidence_errors(self, study):
        errors = []
        pointers = {ref["path"]: (row.number, ref) for row in self.rows for ref in row.record["evidence_files"]}
        for number, pointer in pointers.values():
            try:
                verify_original(study.source_path.parent / "ev", pointer)
                if evidence_availability(self.directory, pointer) != "available":
                    raise StudyError("staged evidence disappeared during import")
            except (OSError, StudyError) as exc:
                errors.append(f"row {number}, evidence_files: {exc}")
        return errors


def _duplicates(rows, errors):
    seen = {}
    corrections = {}
    for row in rows:
        record = row.record
        previous = seen.setdefault(coordinates(record), row.number)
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
        if staging_parent is not None:
            directory = Path(stack.enter_context(TemporaryDirectory(dir=staging_parent, prefix=STAGING_PREFIX)))
        if declared:
            try:
                root = restricted_directory(study.source_path.parent / "ev")
                if directory is None:
                    directory = Path(stack.enter_context(TemporaryDirectory(dir=root, prefix=STAGING_PREFIX)))
                else:
                    restricted_directory(directory)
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
                        if name in originals and originals[name] != pointer:
                            raise StudyError(f"{name}: evidence changed during import")
                        originals[name] = pointer
                        copied.append(pointer)
                    except (OSError, StudyError) as exc:
                        errors.append(f"row {row.number}, evidence_files: {exc}")
                row.record["evidence_files"] = copied
        batch = PreparedBatch(sha256(data).hexdigest(), tuple(rows), directory)
        errors.extend(batch.evidence_errors(study))
        require_valid(errors)
        yield batch
