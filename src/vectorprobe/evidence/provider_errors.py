"""Read error fields from the captured response body and SDK exception."""

import re


ERROR_VALUES = ("provider_error_code", "provider_error_type", "upstream_error_code",
                "upstream_provider", "provider_error_message", "sdk_error_type")
ERROR_FIELDS = (*ERROR_VALUES, "provider_error_evidence")
POLICY_CODES = ("content_policy_violation", "image_content_policy_violation")


_FIELD = r"""(?P<quote>["'`]?)(?P<field>[\w:-]+(?:\.[\w:-]+)*)(?P=quote)"""
_END = r"(?: (?:on|by|for) this (?:model|endpoint))?(?:$|[.!](?=\s|$))"
_UNSUPPORTED = re.compile(_FIELD + r" (?:is )?(?:unsupported|not supported)" + _END, re.I)
_PREFIX = re.compile("unsupported " + _FIELD + _END, re.I)
_VALUE = re.compile(r"""\s*:\s*(?:'([^']+)'|"([^"]+)"|([\w-]+))(?=\s|$|[.!](?:\s|$))""")


def unsupported_field(provider, message):
    """Read the opening field or value. An unreadable value returns (None, None) instead of no diagnostic."""
    if not isinstance(message, str):
        return None
    message = message.strip()
    if provider in ("openai", "openrouter") and (opening := re.match(r"Unsupported\s+value\b", message, re.I)):
        # Later values can be suggestions. An unreadable opening is still a value claim.
        match = _VALUE.match(message, opening.end())
        return None, match[match.lastindex] if match else None
    if match := _UNSUPPORTED.match(message) or _PREFIX.match(message):
        # A generic description supplies no second field alongside a structured parameter.
        if match["field"].lower() not in {"input", "effort", "value", "parameter", "request"}:
            return match["field"], None
    if provider == "anthropic" and message.startswith(
            'To turn thinking off on this model, send "thinking": {"type": "between_tools"} '
            'instead of {"type": "disabled"}.'):
        return "thinking.type", "disabled"
    if provider == "mistral":
        match = re.match(r"reasoning_effort='(\w+)' is not supported" + _END, message)
        if match:
            return "reasoning_effort", match[1]
    if provider == "xai":
        match = re.fullmatch(r"This model does not support `reasoning_effort` value `(\w+)`\.", message)
        if match:
            return "reasoning_effort", "EFFORT_" + match[1].upper()
    return None


def embedded_policy_rejection(status, body):
    """Recognize explicit policy errors carried in a successful HTTP envelope."""
    if status is None or not 200 <= status < 300 or not isinstance(body, dict):
        return False
    error = body.get("error")
    if not isinstance(error, dict):
        return False
    identifiers = (error.get("code"), error.get("type"), body.get("error_type"))
    return any(value in POLICY_CODES for value in identifiers)


def reported_error_fields(provider, body, sdk_receipt):
    """Paths starting with $ refer to the body. SDK paths refer to the journal observation."""
    evidence = {}

    def take(field, node, key, path, *, numeric=False):
        if not isinstance(node, dict) or key not in node:
            return
        value = node[key]
        if value is None or isinstance(value, str) or (numeric and type(value) is int):
            evidence[field] = {"path": f"{path}.{key}", "value": value}

    body = body if isinstance(body, dict) else {}
    error, path = body.get("error"), "$.error"
    if provider in ("mistral", "xai") and not isinstance(error, dict):
        error, path = body, "$"
    take("provider_error_code", error, "code", path, numeric=True)
    take("provider_error_type", error, "status" if provider == "gemini" else "type", path)
    if evidence.get("provider_error_type", {}).get("value") is None:
        take("provider_error_type", body, "error_type", "$")
    take("provider_error_message", error, "message", path)
    if provider == "openrouter" and isinstance(error, dict):
        metadata = error.get("metadata")
        take("upstream_error_code", metadata, "provider_error_code", path + ".metadata", numeric=True)
        take("upstream_provider", metadata, "provider_name", path + ".metadata")
    take("sdk_error_type", sdk_receipt.get("sdk_error"), "type", "sdk_receipt.sdk_error")
    return {field: evidence.get(field, {}).get("value") for field in ERROR_VALUES} | {
        "provider_error_evidence": evidence or None,
    }
