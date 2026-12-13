"""Read a versioned capture recipe without resolving or contacting its URLs."""

from dataclasses import asdict, dataclass
from hashlib import sha256
import ipaddress
import ntpath
from pathlib import Path, PureWindowsPath
import re
import tomllib
from urllib.parse import quote, urlsplit, urlunsplit
import warnings

from ..configuration.schema import StudyError, integer, languages, strings, table, text
from ..manual.evidence import restricted_directory


ARCHIVE_API = "https://archive.org"
ARCHIVE_REPLAY = "https://web.archive.org"
USER_AGENT = "Vectorprobe/0.1 (public study capture)"


def web_url(value: str) -> str:
    """Normalize the wire URL. The recipe and receipts retain the original spelling."""
    if (not isinstance(value, str) or not value or "\\" in value or
            any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in value)):
        raise ValueError("expected an absolute public HTTP(S) URL")
    try:
        parts = urlsplit(value)
        host, port = parts.hostname, parts.port
        if (parts.scheme not in {"http", "https"} or not host or parts.username is not None
                or "%" in host or port == 0 or parts.netloc.endswith(":")):
            raise ValueError
        if ":" in host:
            authority = f"[{ipaddress.IPv6Address(host)}]"
        else:
            authority = host.encode("idna").decode("ascii").lower().removesuffix(".")
            if not re.fullmatch(r"[a-z0-9._-]+", authority):
                raise ValueError
        if port is not None and port != (443 if parts.scheme == "https" else 80):
            authority += f":{port}"
        # Encode Unicode in the request target without changing existing percent escapes.
        path = quote(parts.path or "/", safe="/%:@!$&'()*+,;=-._~")
        query = quote(parts.query, safe="/?%:@!$&'()*+,;=-._~")
        return urlunsplit((parts.scheme, authority, path, query, ""))
    except (ValueError, UnicodeError) as exc:
        raise ValueError("expected an absolute public HTTP(S) URL without credentials") from exc


def origin(url: str) -> str:
    parts = urlsplit(web_url(url))
    return f"{parts.scheme}://{parts.netloc}"


def _origin(value: str) -> str:
    result = origin(value)
    if urlsplit(value).path not in ("", "/") or "?" in value or "#" in value:
        raise ValueError("expected an origin without a path, query or fragment")
    return result


@dataclass(frozen=True)
class Limits:
    timeout_seconds: int = 30
    max_bytes: int = 4 * 1024 * 1024
    max_redirects: int = 4
    max_subresources: int = 16
    interval_seconds: int = 1

    @classmethod
    def read(cls, config):
        maxima = dict(timeout_seconds=120, max_bytes=16 * 1024 * 1024,
                      max_redirects=10, max_subresources=64, interval_seconds=60)
        values = table(config, "limits", set(maxima))
        selected = {}
        for key, value in values.items():
            if key in {"max_redirects", "max_subresources"} and type(value) is int and value == 0:
                selected[key] = 0
            else:
                selected[key] = integer(value, f"limits.{key}", maximum=maxima[key])
        return cls(**selected)


@dataclass(frozen=True)
class Recipe:
    path: Path
    source: bytes
    job: str
    urls: tuple[str, ...]
    languages: tuple[str, ...]
    redirect_origins: tuple[str, ...]
    terms_urls: dict[str, str]
    limits: Limits

    @property
    def directory(self):
        return self.path.parent / "blueprint" / self.job

    def preview(self):
        return dict(version=1, job=self.job, recipe_sha256=sha256(self.source).hexdigest(),
                    urls=list(self.urls), languages=list(self.languages),
                    redirect_origins=list(self.redirect_origins), archive_origins=[ARCHIVE_API, ARCHIVE_REPLAY],
                    terms_urls=self.terms_urls, limits=asdict(self.limits))


def load_recipe(path: Path) -> Recipe:
    path = path.absolute()
    restricted_directory(path.parent)
    if path.is_symlink() or not path.is_file() or path.resolve() != path:
        raise StudyError("expected a regular recipe in the private study directory")
    raw = path.read_bytes()
    keys = {"version", "job", "urls", "languages", "study_models", "redirect_origins",
            "archive_origins", "terms_urls", "limits"}
    try:
        data = table(tomllib.loads(raw.decode("utf-8-sig")), "blueprint", keys)
        if type(data.get("version")) is not int or data["version"] != 1:
            raise StudyError("expected blueprint recipe version 1")
        job = text(data.get("job"), "job")
        reserved = ntpath.isreserved(job) if hasattr(ntpath, "isreserved") else PureWindowsPath(job).is_reserved()
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,95}", job) or job.endswith(".") or reserved:
            raise StudyError("job must be a portable directory name")
        urls = data.get("urls")
        if not isinstance(urls, list) or not urls or not all(isinstance(url, str) for url in urls):
            raise StudyError("urls must be a nonempty array of named URL strings")
        redirects = tuple(_origin(v) for v in strings(data.get("redirect_origins", []), "redirect_origins"))
        archive = [_origin(v) for v in strings(data.get("archive_origins", [ARCHIVE_API, ARCHIVE_REPLAY]),
                                               "archive_origins", distinct=True)]
        if set(archive) != {ARCHIVE_API, ARCHIVE_REPLAY}:
            raise StudyError("archive_origins must contain the HTTPS availability and replay origins")
        terms = data.get("terms_urls", {})
        if not isinstance(terms, dict):
            raise StudyError("terms_urls must map site origins to terms URLs")
        terms = {_origin(site): web_url(text(url, "terms_urls")) for site, url in terms.items()}
        if any(origin(url) not in {site, *redirects} for site, url in terms.items()):
            raise StudyError("terms URLs must use their site's origin or an approved redirect origin")
        if "study_models" in data:
            warnings.warn("study_models is deprecated and ignored. Remove it from new capture recipes.",
                          FutureWarning, stacklevel=2)
        return Recipe(path, raw, job, tuple(urls), languages(data.get("languages")),
                      redirects, terms, Limits.read(data.get("limits", {})))
    except (ValueError, UnicodeError) as exc:
        raise StudyError(f"{path.name}: {exc}") from exc
