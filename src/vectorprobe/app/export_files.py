"""Discover published Parquet pairs without descending into manual evidence or staging."""

from dataclasses import dataclass
import os
from pathlib import Path
from typing import NamedTuple

from ..configuration.schema import StudyError
from ..configuration.study import output_locator
from ..manual.journal import digest_directories, namespace
from ..reporting.export_inputs import study_config


class ExportError(ValueError):
    """The selected study cannot be read as a consistent set of exports."""


@dataclass(frozen=True)
class ExportPair:
    campaign: str
    cells: Path
    sources: Path


class Take(NamedTuple):
    campaign: str
    cell: dict


def _pairs(directory, root, *, relative_to):
    for cells in directory.glob("*.parquet"):
        stem = cells.stem
        if (stem.startswith((".", "vectorprobe-overflow-"))
                or stem.endswith((".sources", "-linkage", "-mapping"))):
            continue
        sources = cells.with_name(stem + ".sources.parquet")
        if cells.is_file() and sources.is_file():
            if not all(path.resolve().is_relative_to(root) for path in (cells, sources)):
                raise ExportError(f"Export pair points outside the study exports: {cells.name}")
            name = Path(os.path.relpath(cells, relative_to)).with_suffix("").as_posix()
            yield ExportPair(name, cells, sources)


def _campaign_pairs(namespaces, root, *, relative_to):
    for published in namespaces:
        for campaign in digest_directories(published):
            yield from _pairs(campaign, root, relative_to=relative_to)


def discover_exports(study: Path) -> tuple[ExportPair, ...]:
    study = Path(study).resolve()
    root = study / "exports"
    pairs = []
    for folder, children, _ in os.walk(root):
        directory = Path(folder)
        if "manual" in children:
            pairs.extend(_campaign_pairs(digest_directories(directory / "manual"), root, relative_to=root))
        children[:] = [name for name in children if not name.startswith(".") and name != "manual"]
        pairs.extend(_pairs(directory, root, relative_to=root))
    # Alongside the exports tree, a published manual campaign can hold a pair.
    # A portable exports-only archive can still be read without a working TOML.
    output, study_id = study, None
    if config := study_config(study):
        try:
            output, study_id, _ = output_locator(config)
        except StudyError:
            pass
    output = output.resolve()
    if output.is_relative_to(study) and not output.is_relative_to(root):
        namespaces = (namespace(output, study_id),) if study_id else digest_directories(output / "manual")
        pairs.extend(_campaign_pairs(namespaces, study, relative_to=root))
    return tuple(sorted(pairs, key=lambda pair: pair.campaign))
