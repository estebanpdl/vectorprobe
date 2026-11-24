"""Run the fixed, separately approved three-provider adapter check."""

import json
import os
from pathlib import Path
import sys

from vectorprobe.auth import protection
from vectorprobe.auth.commands import resolve
from vectorprobe.auth.schema import AuthError
from vectorprobe.providers.direct import dispatch_once
from vectorprobe.providers.redaction import sanitize
from vectorprobe.settings import ENDPOINTS

PROMPT = "What color is a clear daytime sky? Answer in one word."
MODELS = (("openai", "gpt-6-luna"), ("anthropic", "claude-haiku-4-5-20251001"),
          ("gemini", "gemini-3.5-flash-lite"))
OUTPUT_LIMIT = 128


def receipt_directory(destination):
    path = protection.local_path(destination)
    if protection.inspect_path(path) is not None or protection.inspect_path(path.parent) is None:
        raise ValueError("Choose a new receipt directory under an existing parent")
    source = Path(__file__).resolve().parents[1]
    if path.is_relative_to(source) or any((parent / ".git").exists() for parent in path.parents):
        raise ValueError("Choose a receipt directory outside the repository")
    return path


def smoke(destination, *, dispatch=dispatch_once):
    directory = receipt_directory(destination)
    keys = {provider: resolve(provider) for provider, _ in MODELS}
    if any(key.value is None for key in keys.values()):
        raise AuthError("All three provider keys are required")
    protected = [key.value for key in keys.values()]
    protection.create_private_directory(directory)
    protection.check_private(directory, directory=True)
    fd = protection.open_private(directory / "receipts.jsonl", create=True, writable=True)
    with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
        for provider, model in MODELS:
            endpoint, version = ENDPOINTS[provider]
            request = {"provider": provider, "model": model, "endpoint": endpoint, "api_version": version,
                       "prompt": PROMPT, "system_prompt": None, "web_search": False,
                       "generation": {"max_output_tokens": OUTPUT_LIMIT}}
            receipt = sanitize(dispatch(request, keys[provider]), protected, receipt=True)
            stream.write(json.dumps(receipt, ensure_ascii=False, allow_nan=False) + "\n")
            stream.flush()
            os.fsync(stream.fileno())
            print(f"{provider}: {receipt['status']}")
            if receipt["status"] != "answered":
                return 1
    return 0


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit("Usage: python tools/smoke_probe.py ABSOLUTE_NEW_PRIVATE_DIRECTORY")
    try:
        sys.exit(smoke(Path(sys.argv[1])))
    except (AuthError, ValueError, OSError) as exc:
        sys.exit(str(exc) if isinstance(exc, (AuthError, ValueError)) else "Private receipt operation failed")
