"""Redact credentials without losing the surrounding provider evidence."""

import re
from urllib.parse import quote, quote_plus, unquote_plus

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


def _name(name):
    return re.sub(r"[^a-z0-9]", "", name.lower())


def sanitize(data, secrets, *, receipt=False):
    secrets = tuple(key for key in secrets if key)
    literals = {item for key in secrets for item in (key, quote(key, safe=""), quote_plus(key))}
    ordered = sorted(literals, key=len, reverse=True)

    def string(value):
        for secret in ordered:
            value = value.replace(secret, MASK)
        value = _USERINFO.sub(r"\1" + MASK + "@", value)
        value = _AUTH.sub(lambda m: m[1] + " " + MASK, value)
        value = _KEY_IN_TEXT.sub(MASK, value)

        def parameter(match):
            name = _name(unquote_plus(match[2]))
            if (name in _SENSITIVE or name in {"sig", "auth"} or name.endswith("apikey")
                    or any(key in unquote_plus(match[3]) for key in secrets)):
                return match[1] + match[2] + "=" + MASK
            return match[0]

        return _QUERY.sub(parameter, value)

    def clean(value):
        if isinstance(value, str):
            return string(value)
        if isinstance(value, list):
            return [clean(item) for item in value]
        if isinstance(value, dict):
            result = {}
            for key, item in value.items():
                name = _name(key)
                result[string(key)] = MASK if name in _SENSITIVE or name.endswith("apikey") else clean(item)
            return result
        return value

    if receipt:
        # Application-defined keys and control values must remain interpretable,
        # even if a locally configured key is a short word such as "status".
        fixed = {"provider", "adapter", "sdk", "sdk_version", "operation", "api_version", "status",
                 "receipt", "error_class", "raw_format", "raw_issue", "billing_evidence"}
        return {field: value if field in fixed else clean(value) for field, value in data.items()}
    return clean(data)
