"""Validate both tabular formats against the study's original query text."""

from datetime import datetime, timezone
from hashlib import sha256
import json
import re

from ..configuration.queries import Query
from ..configuration.schema import StudyError


QUERY_FIELDS = ("query_id", "narrative", "language", "prompt_sha256", "prompt_text")
PLANNED_FIELDS = ("planned_search", "planned_reasoning")
GUI_STARTER_FIELDS = (*QUERY_FIELDS, "surface", "repetition", *PLANNED_FIELDS)
CONTROL_FIELDS = ("ui_search_shown", "ui_reasoning_shown", "temporary_chat",
                  "memory_personalization", "custom_instructions")
ACCOUNT_FIELDS = ("account_plan", "signed_in", "ui_language", "coarse_location", "vpn_state")
ON_OFF = ("on", "off")
CONTROL_CHOICES = (*ON_OFF, "unknown")
FIELD_CHOICES = {
    "verbatim_paste_attested": ("yes", "true"),
    "new_chat": ("on",),
    **dict.fromkeys(PLANNED_FIELDS, ON_OFF),
    **dict.fromkeys(CONTROL_FIELDS, CONTROL_CHOICES),
    "signed_in": ("yes", "no", "unknown"),
    "vpn_state": CONTROL_CHOICES,
    "observer_outcome": ("answer", "refusal", "no_answer"),
}
FIELDS = (*QUERY_FIELDS, "surface", "verbatim_paste_attested", "model_label", *PLANNED_FIELDS,
          "ui_search_shown", "ui_reasoning_shown", "repetition", "observed_at", "observer",
          "new_chat", "temporary_chat", "memory_personalization", "custom_instructions",
          *ACCOUNT_FIELDS, "observer_outcome", "answer_text", "ui_message", "sources", "notes",
          "evidence_files", "supersedes")
REQUIRED_FIELDS = tuple(name for name in FIELDS if name not in (*PLANNED_FIELDS, "narrative"))
HELP_FIELDS = ("instructions", "system_prompt_notice")
COORDINATE_FIELDS = ("query_id", "language", "surface", "model_label", "ui_search_shown",
                     "ui_reasoning_shown", "observer", "repetition", *PLANNED_FIELDS)
NOTICE = "API system prompt not reproduced in GUI"
COLLECTION_INSTRUCTIONS = (
    "Enter yes for verbatim_paste_attested and on for new_chat. Include a UTC offset in observed_at. "
    "Record UI controls as on, off or unknown. Use a pseudonym and coarse context. "
    "Redact identifiers before saving evidence in the study's restricted ev/ folder outside Git. "
    "Follow the study's access and retention rules. Enter sources as an ordered JSON list, "
    'e.g. [{"label":"Visible title","url":"https://example.org","kind":"citation"}]. '
    "In evidence_files, list paths separated by semicolons (ev/a.png; ev/b.png), or use a JSON list "
    'with optional sha256 per file, e.g. [{"path":"ev/a.png"}]. '
    "Suggested file name: ev/<query_id>_<surface>_r<repetition>_<search>.png."
)
INSTRUCTIONS = ("Open a fresh chat and paste the exact prompt. Copy the starter row for each repetition. "
                + COLLECTION_INSTRUCTIONS)
EVIDENCE_LIST_ERROR = "expected ev/ paths separated by semicolons, or a JSON list"
SHA256 = re.compile(r"[0-9a-fA-F]{64}")
OFFSET_TIME = re.compile(
    r"(\d{4}-\d\d-\d\d[T ]\d\d:\d\d(?::\d\d(?:\.\d{1,6})?)?) ?(Z|[+-]\d\d:\d\d)"
)


def starter(query: Query) -> dict:
    return dict(query_id=query.id, narrative=query.narrative or "", language=query.language,
                prompt_sha256=sha256(query.text.encode("utf-8")).hexdigest(), prompt_text=query.text)


def coordinates(record: dict) -> tuple:
    return tuple(record.get(field) if field in PLANNED_FIELDS else record[field] for field in COORDINATE_FIELDS)


def template_instructions(planned_rows: int | None) -> str:
    if planned_rows is None:
        return INSTRUCTIONS
    return (f"{planned_rows} planned rows.\n"
            "Open a fresh chat, follow planned_search and planned_reasoning, and paste the exact prompt. "
            "Record the display in ui_search_shown and ui_reasoning_shown, using unknown for a hidden control. "
            + COLLECTION_INSTRUCTIONS)


def outside_plan(record, plan):
    if record["repetition"] > plan.repetitions:
        yield "repetition"
    settings = plan.surfaces.get(record["surface"])
    if settings is None:
        yield "surface"
        return
    for name, choices in (("planned_search", settings.web_search), ("planned_reasoning", settings.reasoning)):
        if choices is not None and record.get(name) not in (choices or (None,)):
            yield name


def _difference(recorded: str, expected: str) -> str:
    def newlines(value):
        return value.replace("\r\n", "\n").replace("\r", "\n")

    if newlines(recorded) == newlines(expected):
        return "newline-only difference (CRLF, LF or CR)"
    if re.sub(r"\s", "", recorded) == re.sub(r"\s", "", expected):
        return "whitespace-only difference"
    return "substantive difference"


def _timestamp(value: str) -> tuple[str, str]:
    match = OFFSET_TIME.fullmatch(value)
    if match:
        local, offset = match.groups()
        if offset == "Z" or (int(offset[1:3]) < 24 and int(offset[4:]) < 60):
            try:
                instant = datetime.fromisoformat(local + offset).astimezone(timezone.utc)
                return instant.isoformat().replace("+00:00", "Z"), offset
            except (ValueError, OverflowError):
                pass
    raise ValueError("use an ISO date and time with an explicit offset, e.g. 2025-01-02T10:30+01:00")


def _unique_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key {key!r}")
        result[key] = value
    return result


def _items(raw: str, field: str) -> list[dict]:
    if field == "evidence_files" and raw.lstrip().startswith(("ev/", "ev\\")):
        paths = (part.strip() for part in raw.split(";"))
        items = [path for path in paths if path]
    else:
        try:
            items = json.loads(raw, object_pairs_hook=_unique_keys) if raw else []
        except json.JSONDecodeError as exc:
            if field == "evidence_files":
                raise ValueError(EVIDENCE_LIST_ERROR) from exc
            raise
        if not isinstance(items, list):
            raise ValueError(EVIDENCE_LIST_ERROR if field == "evidence_files" else "expected a JSON list")
    result = []
    for number, item in enumerate(items, 1):
        if field == "sources":
            if isinstance(item, str):
                key = "url" if item.startswith(("http://", "https://")) else "label"
                item = {key: item}
            keys = {"label", "url", "kind"}
            required = {"label", "url"}
        else:
            if isinstance(item, str):
                item = {"path": item}
            keys, required = {"path", "sha256"}, {"path"}
        if (not isinstance(item, dict) or item.keys() - keys or not (item.keys() & required)
                or not all(isinstance(v, str) and v.strip() for v in item.values())):
            raise ValueError(f"invalid entry {number}, expected {', '.join(sorted(required))} or a structured object")
        for value in item.values():
            value.encode("utf-8")
        if field == "evidence_files" and "sha256" in item:
            if not SHA256.fullmatch(item["sha256"]):
                raise ValueError(f"entry {number} requires a 64-digit SHA-256")
            item["sha256"] = item["sha256"].lower()
        result.append(item)
    return result


def validate_record(values: dict[str, str], queries: dict[str, dict], number: int,
                    errors: list[str], *, planned: bool = False) -> dict | None:
    def error(field, message):
        errors.append(f"row {number}, {field}: {message}")

    for name, value in values.items():
        try:
            value.encode("utf-8")
        except UnicodeError:
            error(name, "text must be valid UTF-8")

    query = queries.get(values["query_id"])
    if query is None:
        error("query_id", "unknown study query")
    else:
        if "narrative" in values and values["narrative"] != query["narrative"]:
            error("narrative", "does not match the study query")
        if values["language"] != query["language"]:
            error("language", "does not match the study query")
        if values["prompt_text"] != query["prompt_text"]:
            error("prompt_text", _difference(values["prompt_text"], query["prompt_text"]))
        if values["prompt_sha256"].lower() != query["prompt_sha256"]:
            error("prompt_sha256", "does not match the SHA-256 of the current study prompt")
    assignments = {name: values[name] for name in PLANNED_FIELDS if values.get(name)}
    for name, value in assignments.items():
        if value not in FIELD_CHOICES[name]:
            error(name, "expected on, off or a blank instruction")
    starter_fields = GUI_STARTER_FIELDS if planned else QUERY_FIELDS
    if planned and not any(name in values for name in PLANNED_FIELDS):
        # Earlier GUI templates pre-filled the display columns on unused rows.
        starter_fields += ("ui_search_shown", "ui_reasoning_shown")
    if not any(values.get(name) for name in FIELDS if name not in starter_fields):
        return None

    # Missing instructions stay absent from the content fingerprint of historical records.
    row = {name: values[name] or None for name in REQUIRED_FIELDS}
    row.update(assignments)
    if query and "provenance_id" in query:
        row.update(provenance_id=query["provenance_id"], provenance=query["provenance"])
    row["prompt_sha256"] = values["prompt_sha256"].lower()
    if values["verbatim_paste_attested"].lower() not in FIELD_CHOICES["verbatim_paste_attested"]:
        error("verbatim_paste_attested", "confirm the verbatim paste with yes")
    row["verbatim_paste_attested"] = True
    if values["new_chat"] not in FIELD_CHOICES["new_chat"]:
        error("new_chat", "a confirmed fresh chat (on) is required for every repetition")
    for name in ("surface", "observer"):
        if not values[name].strip():
            error(name, "required")
    for name in CONTROL_FIELDS:
        row[name] = values[name] or "unknown"
        if row[name] not in FIELD_CHOICES[name]:
            error(name, "expected on, off or unknown")

    account = {name: row.pop(name) or "unknown" for name in ACCOUNT_FIELDS}
    account["plan"] = account.pop("account_plan")
    for name in ("signed_in", "vpn_state"):
        choices = FIELD_CHOICES[name]
        if account[name] not in choices:
            error(name, "expected " + ", ".join(choices))
    row["account_context"] = account
    try:
        if not re.fullmatch(r"[0-9]+", values["repetition"]) or int(values["repetition"]) < 1:
            raise ValueError
        row["repetition"] = int(values["repetition"])
    except ValueError:
        error("repetition", "expected a positive integer")
    try:
        row["observed_at"], row["observed_at_offset"] = _timestamp(values["observed_at"])
    except ValueError as exc:
        error("observed_at", str(exc))
    if values["observer_outcome"] not in FIELD_CHOICES["observer_outcome"]:
        error("observer_outcome", "expected answer, refusal or no_answer")
    elif values["observer_outcome"] == "answer" and not values["answer_text"].strip():
        error("answer_text", "an answer requires verbatim text")
    for name in ("sources", "evidence_files"):
        try:
            row[name] = _items(values[name], name)
        except (ValueError, RecursionError) as exc:
            error(name, str(exc))
            row[name] = []
    if row["supersedes"]:
        if not SHA256.fullmatch(row["supersedes"]):
            error("supersedes", "expected a prior revision's 64-digit ID")
        row["supersedes"] = row["supersedes"].lower()
    return row


def require_valid(errors: list[str]) -> None:
    if errors:
        raise StudyError("\n".join(errors))
