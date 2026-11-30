"""Value-free errors and the versioned local credential schema."""

from dataclasses import dataclass, field

from ..configuration.settings import ENDPOINTS

MAX_BYTES = 64 * 1024


class AuthError(ValueError):
    """A credential operation failed. Only fixed diagnostics are safe here."""


@dataclass(frozen=True)
class Credential:
    source: str
    value: str | None = field(default=None, repr=False)


def validate_value(value):
    # API keys are opaque printable ASCII header values. Bound the whole store too.
    if (not isinstance(value, str) or not 1 <= len(value) <= 4096
            or not value.isascii() or not value.isprintable() or any(c.isspace() for c in value)):
        raise AuthError("Invalid credential value")
    return value


def require_key(provider, value):
    if not value:
        raise AuthError(f"Missing store key for {provider}. Run `vectorprobe auth set {provider}`.")
    return validate_value(value)


def unique_object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise AuthError("Duplicate credential store field")
    return result


def validate_store(data):
    if not isinstance(data, dict) or set(data) - {"version", *ENDPOINTS}:
        raise AuthError("Invalid credential store schema")
    if type(data.get("version")) is not int or data["version"] != 1:
        raise AuthError("Unsupported credential store version")
    for provider in ENDPOINTS.keys() & data.keys():
        validate_value(data[provider])
    return data
