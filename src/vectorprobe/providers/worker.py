"""Private pipe protocol for one credential-bearing SDK operation."""

import json
import logging
import sys


def main():
    # SDK and transport debug handlers can render entire bodies. This process
    # only communicates a sanitized receipt and has no logging responsibilities.
    logging.disable(sys.maxsize)
    from .sdk import collect
    request, key, timeout = json.load(sys.stdin.buffer)
    receipt = collect(request, key, timeout)
    sys.stdout.buffer.write(json.dumps(receipt, allow_nan=False).encode("ascii"))
