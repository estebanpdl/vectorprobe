"""Load versioned prompt assets and render a verified source as user data."""

from dataclasses import dataclass
from hashlib import sha256
from importlib.resources import files
import json
from pathlib import Path
import re
from string import Template
import tomllib

from ..configuration.schema import StudyError, languages, strings, table, text
from ..execution.journal import encode
from ..planning.planner import digest


DEFAULT_TEMPLATE = "study-prompts-v1.toml"
OUTPUT_SCHEMA = "study-prompts-v1.schema.json"
SCHEMA_VERSION = 1
LEGACY_VARIANTS = ("neutral", "leading", "counter")


def variant_names(template):
    """Version 1 templates and manifests originally implied three phrasings."""
    if "variants" not in template:
        return LEGACY_VARIANTS
    names = strings(template["variants"], "template.variants", distinct=True)
    if "language" in names:
        raise StudyError("template.variants: language is reserved for the language tag")
    return names


def _output_schema(raw, variants):
    schema = json.loads(raw)
    group = schema["$defs"]["localizedPrompts"]
    required = ["language", *variants]
    if group["required"] == required:
        return raw
    group["required"] = required
    group["properties"] = {name: {"$ref": "#/$defs/text"} for name in required}
    return encode(schema).encode("utf-8")


@dataclass(frozen=True)
class DraftPrompt:
    template: "PromptTemplate"
    snapshot_id: str
    occurrence_id: str
    languages: tuple[str, ...]
    narrative: str
    system: str
    message: str

    def provenance(self):
        return dict(snapshot_id=self.snapshot_id, occurrence_id=self.occurrence_id, **self.template.identity())

    def preview(self):
        return dict(**self.provenance(), languages=list(self.languages),
                    messages=[dict(role="system", content=self.system), dict(role="user", content=self.message)])


@dataclass(frozen=True)
class PromptTemplate:
    version: str
    sha256: str
    system: str
    message: str
    variants: tuple[str, ...]
    schema_bytes: bytes

    def identity(self):
        return dict(template_version=self.version, template_sha256=self.sha256, schema_version=SCHEMA_VERSION,
                    schema_sha256=sha256(self.schema_bytes).hexdigest(), variants=list(self.variants))

    def render(self, snapshot_id: str, narrative: str, target_languages: tuple[str, ...]) -> DraftPrompt:
        if not isinstance(snapshot_id, str) or not re.fullmatch("[0-9a-f]{64}", snapshot_id):
            raise StudyError("expected a snapshot SHA-256")
        text(narrative, "source narrative")
        tags = languages(list(target_languages))
        occurrence = digest("blueprint-occurrence", dict(snapshot_id=snapshot_id, languages=tags,
                            text_sha256=sha256(narrative.encode("utf-8")).hexdigest(), **self.identity()))
        controls = dict(occurrence_id=occurrence, languages=tags)
        values = {key: encode(value) for key, value in controls.items()}
        # The system role receives only template text, trusted controls and the bundled schema.
        system = Template(self.system).substitute(values)
        system += "\n\n" + encode(dict(**controls, output_schema=json.loads(self.schema_bytes)))
        message = Template(self.message).substitute(values, narrative=encode(narrative))
        return DraftPrompt(self, snapshot_id, occurrence, tags, narrative, system, message)


def load_template(path: Path | None = None) -> PromptTemplate:
    assets = files("vectorprobe.blueprint").joinpath("templates")
    source = path if path is not None else assets.joinpath(DEFAULT_TEMPLATE)
    if not source.is_file():
        raise StudyError(f"expected a prompt template file at {source}")
    raw = source.read_bytes()
    try:
        data = table(tomllib.loads(raw.decode("utf-8-sig")), "template",
                     {"version", "schema_version", "variants", "system", "message"})
        version = text(data.get("version"), "template.version")
        variants = variant_names(data)
        if type(data.get("schema_version")) is not int or data["schema_version"] != SCHEMA_VERSION:
            raise StudyError(f"expected template schema_version {SCHEMA_VERSION}")
        for role in ("system", "message"):
            prompt = Template(text(data.get(role), f"template.{role}"))
            if not prompt.is_valid():
                raise StudyError(f"invalid placeholder in template.{role}. Use $$ for a literal dollar sign")
            names = set(prompt.get_identifiers())
            unknown = names - {"narrative", "languages", "occurrence_id"}
            if unknown:
                raise StudyError(f"unknown placeholder in template.{role}: {', '.join(sorted(unknown))}")
            if role == "system" and "narrative" in names:
                raise StudyError("the narrative placeholder belongs in the message role")
            if role == "message" and "narrative" not in names:
                raise StudyError("template.message must include the narrative placeholder")
    except ValueError as exc:
        raise StudyError(f"{source.name}: {exc}") from exc
    return PromptTemplate(version, sha256(raw).hexdigest(), data["system"], data["message"], variants,
                          _output_schema(assets.joinpath(OUTPUT_SCHEMA).read_bytes(), variants))
