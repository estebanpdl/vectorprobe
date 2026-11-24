"""Run one direct request without inheriting provider configuration or logging."""

import json
import os
from pathlib import Path
import subprocess
import sys

from ..auth.schema import AuthError, Credential
from ..schema import integer
from .redaction import sanitize
from .requests import prepare

_BOOTSTRAP = ("import sys; sys.path.insert(0, sys.argv[1]); "
              "from vectorprobe.providers.worker import main; main()")


def worker_environment():
    # Child SDKs may read ambient URLs, headers, proxies, credentials, telemetry,
    # dotenv, or profile configuration. Only OS loader essentials cross this pipe.
    allowed = ("SYSTEMROOT", "WINDIR", "SYSTEMDRIVE") if os.name == "nt" else ()
    return {name: os.environ[name] for name in allowed if name in os.environ}


def dispatch_once(request: dict, credential: Credential, *, timeout: int = 120) -> dict:
    endpoint, _ = prepare(request)
    integer(timeout, "request_timeout_seconds")
    if credential.value is None:
        raise AuthError("Provider credential is missing")
    root = str(Path(__file__).resolve().parents[2])
    command = [sys.executable, "-I", "-B", "-c", _BOOTSTRAP, root]
    data = json.dumps([request, credential.value, timeout]).encode("ascii")
    identity = sanitize({"requested_model": request["model"], "endpoint": endpoint}, [credential.value], receipt=True)
    unknown = {**identity, "provider": request["provider"], "api_version": request["api_version"],
               "status": "outcome_unknown", "receipt": "missing",
               "dispatched": None, "safe_to_retry": False, "cost_usd": None, "billing_evidence": None,
               "raw_issue": "adapter process did not return a reliable receipt"}
    try:
        child = subprocess.run(command, input=data, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                               cwd=root, env=worker_environment(), timeout=timeout + 30, check=False)
    except (OSError, subprocess.TimeoutExpired):
        # A pipe failure can occur after the worker has sent the POST.
        return unknown
    try:
        if child.returncode == 0:
            result = json.loads(child.stdout)
            if isinstance(result, dict) and result.get("status"):
                return sanitize(result, [credential.value], receipt=True)
    except (ValueError, RecursionError):
        pass
    return unknown
