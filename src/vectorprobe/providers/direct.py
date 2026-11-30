"""Run one direct request without inheriting provider configuration or logging."""

import json
import os
from pathlib import Path
import subprocess
import sys

from ..auth.schema import Credential, require_key
from ..configuration.schema import integer
from ..planning.request_policy import transport_deadlines
from ..evidence.redaction import sanitize
from .requests import prepare

_BOOTSTRAP = ("import sys; sys.path.insert(0, sys.argv[1]); "
              "from vectorprobe.providers.worker import main; main()")


def worker_environment():
    # Child SDKs may read ambient URLs, headers, proxies, credentials, telemetry,
    # dotenv, or profile configuration. Only OS loader essentials cross this pipe.
    allowed = ("SYSTEMROOT", "WINDIR", "SYSTEMDRIVE") if os.name == "nt" else ()
    return {name: os.environ[name] for name in allowed if name in os.environ}


def dispatch_once(request: dict, credential: Credential, *, timeout: int | None = None) -> dict:
    endpoint, _ = prepare(request)
    if timeout is None:
        timeout = request.get("request_timeout", {}).get("seconds", 120)
    integer(timeout, "request_timeout_seconds")
    deadlines = transport_deadlines(request, timeout)
    key = require_key(request["provider"], credential.value if credential.source == "store" else None)
    root = str(Path(__file__).resolve().parents[2])
    command = [sys.executable, "-I", "-B", "-c", _BOOTSTRAP, root]
    data = json.dumps([request, key, timeout]).encode("ascii")
    identity = sanitize({"requested_model": request["model"], "endpoint": endpoint}, [key], receipt=True)
    unknown = {**identity, "provider": request["provider"], "api_version": request["api_version"],
               "status": "outcome_unknown", "receipt": "missing",
               "dispatched": None, "safe_to_retry": False, "cost_usd": None, "billing_evidence": None,
               "raw_issue": "adapter process did not return a reliable receipt", "request_timeout": deadlines}
    try:
        child = subprocess.run(command, input=data, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                               cwd=root, env=worker_environment(), timeout=deadlines["worker_seconds"], check=False)
    except (OSError, subprocess.TimeoutExpired):
        # A pipe failure can occur after the worker has sent the POST.
        return unknown
    try:
        if child.returncode == 0:
            result = json.loads(child.stdout)
            if isinstance(result, dict) and result.get("status"):
                return sanitize(result, [key], receipt=True)
    except (ValueError, RecursionError):
        pass
    return unknown
