"""Check a proposed set of study prompts against its exact source and template."""

import json
from jsonschema import Draft202012Validator, ValidationError

from ..configuration.schema import StudyError, unique_json_object
from ..execution.journal import encode
from .prompt_template import DraftPrompt


def checked_candidates(raw: str | bytes, prompt: DraftPrompt) -> list[dict]:
    """Return candidates with locally derived provenance after the whole response passes."""
    if not isinstance(raw, (str, bytes)):
        raise StudyError("draft output must be a JSON document")
    try:
        source = raw.decode("utf-8-sig") if isinstance(raw, bytes) else raw
        result = json.loads(source, object_pairs_hook=unique_json_object)
        # Escaped unpaired surrogates and nonfinite numbers cannot enter a UTF-8 study file.
        encode(result).encode("utf-8")
    except (ValueError, RecursionError) as exc:
        raise StudyError(f"invalid draft JSON: {exc}") from exc
    validator = Draft202012Validator(json.loads(prompt.template.schema_bytes))
    try:
        validator.validate(result)
    except ValidationError as exc:
        raise StudyError(f"draft output {exc.json_path} fails the schema rule {exc.validator}") from exc
    if result["occurrence_id"] != prompt.occurrence_id:
        raise StudyError("draft occurrence ID differs from the rendered input")

    requested = {tag.lower(): tag for tag in prompt.languages}
    candidates = []
    for index, claim in enumerate(result["claims"], 1):
        if claim["passage"] not in prompt.narrative:
            raise StudyError(f"claim {index} has no exact matching passage in the source")
        facts = dict(**prompt.provenance(), source_passage=claim["passage"], claim=claim["claim"],
                     attribution=claim["attribution"])
        seen = set()
        for group in claim["prompts"]:
            tag = group["language"].lower()
            if not group["language"].isascii() or tag not in requested or tag in seen:
                raise StudyError(f"claim {index} contains an unrequested or repeated language")
            seen.add(tag)
            for variant in ("neutral", "leading", "counter"):
                candidates.append(dict(text=group[variant], language=requested[tag], variant=variant,
                                       provenance=facts.copy()))
        if seen != requested.keys():
            raise StudyError(f"claim {index} is missing a requested language")
    return candidates
