"""Small validators shared by the TOML and row readers."""

import math
import re
from typing import Any


class StudyError(ValueError):
    """An input or campaign is invalid for this invocation."""


def unique_json_object(pairs: list) -> dict:
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError(f"duplicate JSON key {key!r}")
        obj[key] = value
    return obj


def table(value: Any, context: str, keys: set[str]) -> dict:
    if not isinstance(value, dict):
        raise StudyError(f"{context}: expected a table")
    unknown = value.keys() - keys
    if unknown:
        raise StudyError(f"{context}: unknown key(s): {', '.join(sorted(unknown))}")
    return value


def text(value: Any, context: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise StudyError(f"{context}: expected nonblank text")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise StudyError(f"{context}: text must be valid UTF-8") from exc
    return value


def strings(value: Any, context: str, *, distinct: bool = False) -> tuple[str, ...]:
    if not isinstance(value, list):
        raise StudyError(f"{context}: expected an array of strings")
    items = tuple(text(item, context) for item in value)
    if distinct and (not items or len(set(items)) != len(items)):
        raise StudyError(f"{context}: expected a nonempty array of distinct strings")
    return items


def integer(value: Any, context: str, *, maximum: int | None = None) -> int:
    if type(value) is not int or value < 1 or (maximum is not None and value > maximum):
        bound = f" from 1 to {maximum}" if maximum else " greater than zero"
        raise StudyError(f"{context}: expected an integer{bound}")
    return value


def number(value: Any, context: str, maximum: float) -> float:
    if type(value) not in (int, float) or not 0 <= value <= maximum or not math.isfinite(value):
        raise StudyError(f"{context}: expected a finite number from 0 to {maximum:g}")
    return float(value)


_LANGUAGE_TAG = re.compile(
    r"(?:[a-z]{2,3}(?:-[a-z]{3}){0,3}|[a-z]{4,8})"
    r"(?:-[a-z]{4})?(?:-(?:[a-z]{2}|[0-9]{3}))?"
    r"(?P<variants>(?:-(?:[a-z0-9]{5,8}|[0-9][a-z0-9]{3}))*)"
    r"(?P<extensions>(?:-[0-9a-wy-z](?:-[a-z0-9]{2,8})+)*)"
    r"(?:-x(?:-[a-z0-9]{1,8})+)?|x(?:-[a-z0-9]{1,8})+",
    re.ASCII | re.IGNORECASE,
)
_GRANDFATHERED = frozenset("""
    art-lojban cel-gaulish en-gb-oed i-ami i-bnn i-default i-enochian i-hak i-klingon
    i-lux i-mingo i-navajo i-pwn i-tao i-tay i-tsu no-bok no-nyn sgn-be-fr sgn-be-nl
    sgn-ch-de zh-guoyu zh-hakka zh-min zh-min-nan zh-xiang
""".split())


def _language_tag(tag: str) -> bool:
    if not tag.isascii():
        return False
    tag = tag.lower()
    if tag in _GRANDFATHERED:
        return True
    match = _LANGUAGE_TAG.fullmatch(tag)
    if match is None:
        return False
    variants = (match["variants"] or "").split("-")[1:]
    extensions = [key for key in (match["extensions"] or "").split("-") if len(key) == 1]
    return len(set(variants)) == len(variants) and len(set(extensions)) == len(extensions)


def languages(value: Any) -> tuple[str, ...]:
    tags = strings(value, "study.languages", distinct=True)
    if not all(_language_tag(tag) for tag in tags):
        raise StudyError("study.languages: expected language tags such as 'en' or 'pt-BR'")
    if len({tag.lower() for tag in tags}) != len(tags):
        raise StudyError("study.languages: language tags must be distinct")
    return tags
