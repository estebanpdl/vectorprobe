"""Redact credentials without losing the surrounding provider evidence."""

import re
from urllib.parse import unquote, unquote_plus

MASK = "[REDACTED]"
_SENSITIVE = {
    "authorization", "proxyauthorization", "apikey", "xapikey", "xgoogapikey",
    "accesstoken", "refreshtoken", "idtoken", "authtoken", "password", "secret", "clientsecret",
    "cookie", "setcookie", "credential", "credentials", "xamzsecuritytoken", "signature",
    "token", "key", "privatekey", "secretkey", "clienttoken",
    "xamzcredential", "xamzsignature", "xgoogcredential", "xgoogsignature",
}
_QUERY = re.compile(r"([?&#])([^?&#=\s]+)=([^&#\s]*)")
_USERINFO = re.compile(r"(https?://)[^/\s?#]+@", re.I)
_AUTH = re.compile(r"\b(Bearer|Basic) +[A-Za-z0-9._~+/%=-]+", re.I)
_KEY_IN_TEXT = re.compile(r"\b(sk-(?:ant-)?[\w.*-]{8,}|AIza[\w*-]{12,})(?!\w)")
_URL_CHARACTER = re.compile(r"%[0-9a-fA-F]{2}|.", re.DOTALL)
_DIAGNOSTIC_FIELDS = {"error_message", "raw_text_excerpt", "raw_issue", "sdk_error"}


def _name(name):
    return re.sub(r"[^a-z0-9]", "", name.lower())


def _sensitive(name):
    return name in _SENSITIVE or name.endswith("apikey")


def _mask_key(value, key):
    if "%" in value:
        # Keys are printable ASCII. Each escaped byte counts as one character,
        # so decoded offsets can be mapped back to the exact original spelling.
        decoded = unquote(value, encoding="latin-1")
        if decoded != value and key in decoded:
            offsets = [char.start() for char in _URL_CHARACTER.finditer(value)] + [len(value)]
            parts = []
            start = 0
            for part in decoded.split(key):
                end = start + len(part)
                parts.append(value[offsets[start]:offsets[end]].replace(key, MASK))
                start = end + len(key)
            return MASK.join(parts)
    return value.replace(key, MASK)


def sanitize(data, secrets, *, receipt=False):
    secrets = sorted({key for key in secrets if key}, key=len, reverse=True)

    def string(value, diagnostic):
        for key in secrets:
            if key in MASK:
                value = MASK.join(_mask_key(part, key) for part in value.split(MASK))
            else:
                value = _mask_key(value, key)
        if not diagnostic:
            return value
        value = _USERINFO.sub(r"\1" + MASK + "@", value)
        value = _AUTH.sub(lambda m: m[1] + " " + MASK, value)
        value = _KEY_IN_TEXT.sub(MASK, value)

        def parameter(match):
            name = _name(unquote_plus(match[2]))
            if (_sensitive(name) or name in {"sig", "auth"}
                    or any(key in unquote_plus(match[3]) for key in secrets)):
                return match[1] + match[2] + "=" + MASK
            return match[0]

        return _QUERY.sub(parameter, value)

    def clean(value, diagnostic):
        if isinstance(value, str):
            return string(value, diagnostic)
        if isinstance(value, list):
            return [clean(item, diagnostic) for item in value]
        if isinstance(value, dict):
            result = {}
            for key, item in value.items():
                sanitized_key = string(key, diagnostic)
                if diagnostic and _sensitive(_name(key)):
                    result[sanitized_key] = MASK
                else:
                    result[sanitized_key] = clean(item, diagnostic)
            return result
        return value

    if receipt:
        # Application-defined keys and control values must remain interpretable,
        # even if a locally configured key is a short word such as "status".
        fixed = {"provider", "adapter", "sdk", "sdk_version", "operation", "api_version", "status",
                 "receipt", "error_class", "raw_format", "grpc_status", "transport_mode", "billing_evidence"}
        return {field: value if field in fixed else clean(value, field in _DIAGNOSTIC_FIELDS)
                for field, value in data.items()}
    return clean(data, diagnostic=True)
