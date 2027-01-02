"""Child process for the guard tests: records every byte it receives.

usage: recording_server.py LOGFILE. Answers each request with its own method
name; a few `test/*` methods trigger special behaviour.
"""

import json
import os
import sys

log = open(sys.argv[1], "ab", buffering=0)


def send(message):
    sys.stdout.buffer.write(json.dumps(message).encode() + b"\n")
    sys.stdout.buffer.flush()


for line in sys.stdin.buffer:
    log.write(line)
    try:
        message = json.loads(line)
    except ValueError:
        continue
    method = message.get("method")
    if method == "test/exit":
        os._exit(message["params"]["code"])
    if method == "test/emit":
        # Raw text, so that a test controls every byte of the server's output.
        sys.stdout.buffer.write(message["params"]["raw"].encode() + b"\n")
        sys.stdout.buffer.flush()
        continue
    if method is not None and "id" in message:
        name = (message.get("params") or {}).get("name")
        send({"jsonrpc": "2.0", "id": message["id"], "result": {"ran": name or method}})
