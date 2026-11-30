"""Study-defined search profiles and the offline qualification of their tool mappings."""

import re
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .schema import StudyError, strings, table, text


FIELDS = {"country", "region", "city", "timezone"}
# ISO 3166-1 assigned alpha-2 codes. A syntactically valid study value can still
# be unsupported by a tool that requires an assigned country.
COUNTRIES = frozenset("""
AD AE AF AG AI AL AM AO AQ AR AS AT AU AW AX AZ BA BB BD BE BF BG BH BI BJ BL BM BN BO BQ BR BS BT BV BW BY BZ
CA CC CD CF CG CH CI CK CL CM CN CO CR CU CV CW CX CY CZ DE DJ DK DM DO DZ EC EE EG EH ER ES ET FI FJ FK FM FO FR
GA GB GD GE GF GG GH GI GL GM GN GP GQ GR GS GT GU GW GY HK HM HN HR HT HU ID IE IL IM IN IO IQ IR IS IT JE JM JO JP
KE KG KH KI KM KN KP KR KW KY KZ LA LB LC LI LK LR LS LT LU LV LY MA MC MD ME MF MG MH MK ML MM MN MO MP MQ MR MS
MT MU MV MW MX MY MZ NA NC NE NF NG NI NL NO NP NR NU NZ OM PA PE PF PG PH PK PL PM PN PR PS PT PW PY QA RE RO RS
RU RW SA SB SC SD SE SG SH SI SJ SK SL SM SN SO SR SS ST SV SX SY SZ TC TD TF TG TH TJ TK TL TM TN TO TR TT TV TW TZ
UA UG UM US UY UZ VA VC VE VG VI VN VU WF WS YE YT ZA ZM ZW
""".split())

DIRECT_MODELS = {
    "openai": {"gpt-4.1", "gpt-4.1-mini", "gpt-4o", "gpt-5", "gpt-5-mini", "gpt-5.1", "gpt-5.2",
               "gpt-5.4", "gpt-6-luna", "gpt-6.1-terra", "gpt-6.2-sol", "gpt-6.2-astra"},
    "anthropic": {"claude-haiku-4-5", "claude-haiku-4-5-20251001", "claude-sonnet-4-5", "claude-sonnet-4-6", "claude-opus-4-6",
                  "claude-haiku-5-5", "claude-sonnet-5-5", "claude-opus-5-5"},
    "xai": {"grok-4.3", "grok-4.7"},
}
# Normalized profiles qualified on an exact (model, endpoint tag). Each entry
# requires a reviewed upstream field translation and an executed-engine receipt.
NATIVE_LOCATION_PROFILES = {}

NEUTRAL = {
    "openai": ("Type-only approximate location avoids the documented US omission default.",
               "https://developers.openai.com/api/reference/resources/responses/methods/create"),
    "anthropic": ("A supplied object needs a geographic field. The tool documents no geographic default on omission.",
                  "https://platform.claude.com/docs/en/agents-and-tools/tool-use/web-search-tool#localization"),
    "gemini": ("The Developer Google Search tool exposes no geographic hint.",
               "https://aistudio.google.com/docs/google-search"),
    "xai": ("The native SDK omits the location message. Web Search documents no geographic default on omission.",
            "https://docs.x.ai/developers/tools/web-search"),
    "mistral": ("The Conversations web search tool exposes no geographic hint.",
                "https://docs.mistral.ai/api/endpoint/beta/conversations"),
    "openrouter": ("Omit the optional gateway location. The upstream default depends on the serving path.",
                   "https://openrouter.ai/docs/guides/features/server-tools/web-search#user-location"),
}


def profiles(raw, run):
    definitions = raw.get("search_locations", {})
    if not isinstance(definitions, dict):
        raise StudyError("search_locations: expected a table of named profiles")
    parsed = {}
    for name, value in definitions.items():
        where = f"search_locations.{name}"
        text(name, "search location profile name")
        if name == "none":
            raise StudyError("search_locations.none: none is reserved for the neutral request")
        fields = table(value, where, FIELDS)
        if not fields:
            raise StudyError(f"{where}: supply at least one location field")
        fields = {k: text(v, f"{where}.{k}") for k, v in fields.items()}
        for key in ("city", "region"):
            if key in fields:
                fields[key] = fields[key].strip()
        if "country" in fields:
            if not re.fullmatch("[A-Za-z]{2}", fields["country"]):
                raise StudyError(f"{where}.country: expected two ASCII letters")
            fields["country"] = fields["country"].upper()
        if "timezone" in fields:
            try:
                zone = fields["timezone"]
                if zone in {"localtime", "posixrules"} or zone.startswith(("posix/", "right/")):
                    raise ValueError("system timezone file")
                ZoneInfo(zone)
            except (ZoneInfoNotFoundError, ValueError) as exc:
                raise StudyError(f"{where}.timezone: expected an IANA timezone ID") from exc
        parsed[name] = fields
    selected = None
    if "search_location" in run:
        selected = strings(run["search_location"], "run.search_location", distinct=True)
        for name in selected:
            if name != "none" and name not in parsed:
                raise StudyError(f"run.search_location: undefined profile {name!r}")
    return selected, parsed


def design(provider, profile, fields):
    result = {"profile": profile, "fields": fields}
    if profile == "none":
        basis, source = NEUTRAL[provider]
        result["basis"] = {"description": basis, "source": source, "checked": "2026-11-29"}
    return result


def gateway_issue(request, facts, profiles):
    if request.get("search_options", {}).get("engine") != "native":
        return "unverified", "A location comparison requires explicit native search on the named and baseline cells"
    if not facts or facts.get("native_web_search") is not True:
        return "unverified", "The exact endpoint has no listing evidence for native search"
    qualified = NATIVE_LOCATION_PROFILES.get((request["model"], facts["tag"]), ())
    if not all(tuple(sorted(fields.items())) in qualified for fields in profiles):
        return "unverified", "Native location translation and execution evidence are unverified for this endpoint"
    return None


def qualification(request):
    location = request.get("search_location")
    if location is None:
        return None
    provider, model = request["provider"], request["model"]
    fields = location["fields"]
    if fields and provider in {"gemini", "mistral"}:
        return "unsupported", "This search tool has no mapping for the supplied location fields"
    if fields.get("country") and fields["country"] not in COUNTRIES:
        return "unsupported", "The search location country is not an assigned ISO 3166-1 alpha-2 code"
    if provider == "openrouter":
        profiles = [fields] if fields else location.get("paired_profiles")
        if profiles:
            return gateway_issue(request, request.get("gateway_endpoint"), profiles)
    elif fields or provider == "openai":
        if model not in DIRECT_MODELS.get(provider, ()):
            return "unverified", f"The search location tool mapping has not been qualified for {model}"
    return None
