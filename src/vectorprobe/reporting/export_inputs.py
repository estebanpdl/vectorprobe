"""Resolve campaign locators and bounded study directories for analytical exports."""

from dataclasses import dataclass
from pathlib import Path

from ..configuration.schema import StudyError
from ..configuration.study import load_study
from ..execution.campaign import locate
from ..manual.journal import ManualCampaign, digest_directories, namespace, published_campaigns, read_manual_campaign
from ..manual.records import SHA256, starter


@dataclass(frozen=True)
class StudyInput:
    api: tuple[Path, ...]
    manual: tuple[ManualCampaign, ...]
    study_id: str | None
    declared_prompts: dict[tuple[str, str], str] | None = None
    selected_manual: str | None = None
    planned_surfaces: tuple[str, ...] = ()


def study_config(directory):
    default = directory / "study.toml"
    if default.is_file():
        return default
    files = sorted(directory.glob("*.toml"))
    return files[0] if len(files) == 1 and files[0].name != "pyproject.toml" else None


def _study_input(output, study_id=None, declared_prompts=None, planned_surfaces=()):
    api = tuple(path for path in digest_directories(output) if (path / "journal.sqlite").is_file())
    roots = (namespace(output, study_id),) if study_id is not None else digest_directories(output / "manual")
    manual = []
    for root in roots:
        for campaign in published_campaigns(root, study_id):
            saved_id = campaign.manifest["study_id"]
            if root != namespace(output, saved_id):
                raise StudyError("Manual journal is outside its study namespace")
            manual.append(campaign)
    if len({campaign.manifest["study_id"] for campaign in manual}) > 1:
        raise StudyError("Multiple study IDs in this output directory. Select the directory containing the study TOML.")
    return StudyInput(api, tuple(manual), study_id, declared_prompts, planned_surfaces=planned_surfaces)


def export_input(locator):
    """A file still locates a single dispatch run. A study directory selects its campaigns."""
    directory, expected_run = locate(locator)
    if not locator.is_dir():
        return directory, expected_run
    if directory.parent.parent.name == "manual" and SHA256.fullmatch(directory.parent.name):
        if not SHA256.fullmatch(directory.name) or directory not in digest_directories(directory.parent):
            raise StudyError("Expected a published manual campaign directory")
        chosen = read_manual_campaign(directory)
        study_id = chosen.manifest["study_id"]
        root = directory.parent
        if root != namespace(root.parent.parent, study_id):
            raise StudyError("Manual journal is outside its study namespace")
        campaigns = tuple(chosen if path == directory else read_manual_campaign(path, study_id=study_id)
                          for path in digest_directories(root))
        return StudyInput((), campaigns, study_id, selected_manual=directory.name)
    if (directory / "journal.sqlite").exists():
        return directory, expected_run
    if config := study_config(directory):
        study = load_study(config)
        declared_prompts = {(q.id, q.language): starter(q)["prompt_sha256"] for q in study.queries}
        surfaces = tuple(study.gui.surfaces) if study.gui is not None else ()
        return _study_input(study.output, study.id, declared_prompts, surfaces)
    if (directory / "manual").is_dir() or any(digest_directories(directory)):
        return _study_input(directory)
    return directory, expected_run
