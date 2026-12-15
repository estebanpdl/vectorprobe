"""Read error fields from the captured response body and SDK exception."""


ERROR_VALUES = ("provider_error_code", "provider_error_type", "upstream_error_code",
                "upstream_provider", "provider_error_message", "sdk_error_type")
ERROR_FIELDS = (*ERROR_VALUES, "provider_error_evidence")
POLICY_CODES = ("content_policy_violation", "image_content_policy_violation")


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
