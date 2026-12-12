"""Paced, size-limited GET requests with validated DNS pins and explicit redirects."""

from dataclasses import dataclass
from email.utils import parsedate_to_datetime
import http.client
import ipaddress
import queue
import socket
import ssl
import threading
import time
from urllib.parse import urljoin, urlsplit
import zlib

from .recipe import USER_AGENT, Limits, origin, web_url


class FetchError(Exception):
    def __init__(self, outcome, message, history=()):
        super().__init__(message)
        self.outcome = outcome
        self.history = list(history)


@dataclass
class Budget:
    deadline: float
    bytes_left: int


@dataclass
class Response:
    url: str
    status: int
    headers: dict[str, str]
    body: bytes
    history: list[dict]


def public_address(value):
    address = ipaddress.ip_address(value)
    if (not address.is_global or address.is_multicast or address.is_reserved or
            getattr(address, "scope_id", None) or
            (address.version == 6 and (address.ipv4_mapped or address.sixtofour or address.teredo
                                       or address in ipaddress.ip_network("64:ff9b::/96")))):
        raise FetchError("unsafe_destination", "destination does not have exclusively public addresses")
    return str(address)


def public_name(host):
    stripped = host.rstrip(".").lower()
    try:
        ipaddress.ip_address(stripped)
    except ValueError:
        if ("." not in stripped or stripped.endswith((".localhost", ".local", ".internal", ".home.arpa"))):
            raise FetchError("unsafe_destination", "local hostnames are outside the public capture scope")
    else:
        public_address(stripped)


_resolver_slots = threading.BoundedSemaphore(4)


def resolve(host, port, seconds):
    """Bound OS name resolution independently of socket connect/read timeouts."""
    try:
        return [str(ipaddress.ip_address(host))]
    except ValueError:
        pass
    result = queue.Queue(maxsize=1)
    if not _resolver_slots.acquire(blocking=False):
        raise FetchError("timeout", "name resolver is still busy")

    def lookup():
        try:
            records = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
            result.put([record[4][0] for record in records])
        except Exception as exc:
            result.put(exc)
        finally:
            _resolver_slots.release()

    threading.Thread(target=lookup, daemon=True).start()
    try:
        answer = result.get(timeout=seconds)
    except queue.Empty as exc:
        raise FetchError("timeout", "name resolution timed out") from exc
    if isinstance(answer, Exception):
        raise answer
    return answer


def _body(response, limit):
    length = response.getheader("Content-Length")
    if length and length.isdecimal() and int(length) > limit:
        raise FetchError("size_limit", "response exceeds the byte limit")
    encoded = response.read(limit + 1)
    if len(encoded) > limit:
        raise FetchError("size_limit", "response exceeds the byte limit")
    if (length and length.isdecimal() and len(encoded) != int(length)
            and response.status not in (204, 304) and not response.chunked):
        raise FetchError("invalid_response", "response ended before its declared content length")
    encoding = (response.getheader("Content-Encoding") or "identity").strip().lower()
    if encoding == "identity":
        return encoded, len(encoded)
    if encoding not in {"gzip", "deflate"}:
        raise FetchError("unsupported_encoding", f"unsupported response encoding {encoding}")
    stream = zlib.decompressobj(31 if encoding == "gzip" else zlib.MAX_WBITS)
    try:
        decoded = stream.decompress(encoded, limit + 1)
    except zlib.error as exc:
        raise FetchError("invalid_response", "invalid compressed response") from exc
    if len(decoded) > limit:
        raise FetchError("size_limit", "decoded response exceeds the byte limit")
    if not stream.eof or stream.unused_data:
        raise FetchError("invalid_response", "incomplete or concatenated compressed response")
    return decoded, max(len(encoded), len(decoded))


def exchange(url, address, seconds, limit):
    parts = urlsplit(url)
    port = parts.port or (443 if parts.scheme == "https" else 80)
    family = socket.AF_INET6 if ":" in address else socket.AF_INET
    connection = http.client.HTTPConnection(parts.hostname, port, timeout=seconds)
    # Only a numeric address reaches connect. TLS and Host still authenticate the named site.
    sock = socket.socket(family, socket.SOCK_STREAM)
    running = [sock]
    expired = threading.Event()

    def interrupt():
        expired.set()
        try:
            running[0].shutdown(socket.SHUT_RDWR)
        except OSError:
            pass

    timer = threading.Timer(seconds, interrupt)
    timer.daemon = True
    timer.start()
    try:
        sock.settimeout(seconds)
        sock.connect((address, port))
        if parts.scheme == "https":
            sock = ssl.create_default_context().wrap_socket(
                sock, server_hostname=parts.hostname, do_handshake_on_connect=False)
            running[0] = sock
            sock.do_handshake()
        connection.sock = sock
        connection.auto_open = False
        target = parts.path + ("?" + parts.query if parts.query else "")
        connection.request("GET", target, headers={"Host": parts.netloc, "User-Agent": USER_AGENT,
                           "Accept-Encoding": "identity", "Accept": "*/*", "Connection": "close"})
        with connection.getresponse() as response:
            headers = {k.lower(): v for k, v in response.getheaders() if k.lower() in {
                "location", "content-type", "retry-after", "content-language", "access-control-allow-origin",
                "content-security-policy", "cross-origin-resource-policy", "x-content-type-options",
                "referrer-policy"}}
            try:
                body, cost = _body(response, limit)
            except FetchError as exc:
                exc.history = [dict(url=url, address=address, status=response.status, **headers)]
                raise
            except (OSError, http.client.HTTPException) as exc:
                code = "timeout" if expired.is_set() or isinstance(exc, TimeoutError) else "unavailable"
                raise FetchError(code, "response body could not be read",
                                 [dict(url=url, address=address, status=response.status, **headers)]) from exc
            if expired.is_set():
                raise TimeoutError
            return response.status, headers, body, cost
    except (OSError, http.client.HTTPException) as exc:
        if expired.is_set():
            raise TimeoutError("request deadline elapsed") from exc
        raise
    finally:
        timer.cancel()
        connection.close()
        sock.close()


def _retry_seconds(value, wall_time):
    if value.isascii() and value.isdecimal():
        return float(value)
    try:
        return max(0, parsedate_to_datetime(value).timestamp() - wall_time())
    except (TypeError, ValueError, OverflowError, OSError):
        return 0


class Client:
    """A job processes pages serially and shares one pacing ledger across all methods."""

    def __init__(self, limits: Limits, *, resolve_host=resolve, send=exchange,
                 clock=time.monotonic, wall_time=time.time, sleep=time.sleep):
        self.limits = limits
        self.resolve_host = resolve_host
        self.send = send
        self.clock = clock
        self.wall_time = wall_time
        self.sleep = sleep
        self.next_request = {}

    def budget(self):
        return Budget(self.clock() + self.limits.timeout_seconds, self.limits.max_bytes)

    def remaining(self, budget):
        remaining = budget.deadline - self.clock()
        if remaining <= 0:
            raise FetchError("timeout", "method deadline elapsed")
        return remaining

    def get(self, url, allowed, budget=None, *, permit=None):
        budget = budget or self.budget()
        history = []
        try:
            for hop in range(self.limits.max_redirects + 1):
                url = web_url(url)
                site = origin(url)
                if site not in allowed or (permit and not permit(url)):
                    raise FetchError("out_of_scope", "URL is outside the approved fetch scope")
                parts = urlsplit(url)
                public_name(parts.hostname)
                wait = max(0, self.next_request.get(site, 0) - self.clock())
                if wait >= self.remaining(budget):
                    raise FetchError("throttled", "origin pacing or Retry-After exceeds the method deadline")
                if wait:
                    self.sleep(wait)
                port = parts.port or (443 if parts.scheme == "https" else 80)
                addresses = [public_address(ip) for ip in
                             self.resolve_host(parts.hostname, port, self.remaining(budget))]
                if not addresses:
                    raise FetchError("unavailable", "no public address was returned")
                if budget.bytes_left <= 0:
                    raise FetchError("size_limit", "method byte budget exhausted")
                self.next_request[site] = self.clock() + self.limits.interval_seconds
                status, headers, body, cost = self.send(url, addresses[0], self.remaining(budget), budget.bytes_left)
                budget.bytes_left -= cost
                history.append(dict(url=url, address=addresses[0], status=status, **headers))
                if "retry-after" in headers:
                    delay = _retry_seconds(headers["retry-after"].strip(), self.wall_time)
                    self.next_request[site] = max(self.next_request[site], self.clock() + delay)
                self.remaining(budget)
                if budget.bytes_left < 0:
                    raise FetchError("size_limit", "method byte budget exceeded")
                if status not in (301, 302, 303, 307, 308) or not headers.get("location"):
                    return Response(url, status, headers, body, history)
                if hop == self.limits.max_redirects:
                    raise FetchError("redirect_limit", "too many redirects")
                url = urljoin(url, headers["location"])
        except FetchError as exc:
            if exc.outcome == "size_limit":
                budget.bytes_left = 0
            if exc.history and (hint := exc.history[-1].get("retry-after")):
                self.next_request[site] = max(self.next_request.get(site, 0),
                                              self.clock() + _retry_seconds(hint.strip(), self.wall_time))
            exc.history = history + exc.history
            raise
        except TimeoutError as exc:
            raise FetchError("timeout", "request timed out", history) from exc
        except (OSError, ValueError, http.client.HTTPException) as exc:
            raise FetchError("unavailable", str(exc), history) from exc
