#!/usr/bin/env python3
"""Check a GrantLayer audit export against its anchor on the Cardano chain.

This is only the entry point. The verifier itself is one self-contained file,
anchor_verifier/verify_anchor.py in this folder, which needs nothing but Python.
To run it somewhere else, copy that file instead of this one.

    python3 verify-anchor.py --ndjson export.ndjson \\
        --tx-id <cardano_tx_id> [--network preprod|mainnet] [--hmac-key KEY]
        [--allow-longer-log]
    python3 verify-anchor.py --discover [--network preprod|mainnet]

Exit codes: 0 verified, 1 failed, 2 wrong usage or the verifier file is missing.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

_VERIFIER = Path(__file__).resolve().parent / "anchor_verifier" / "verify_anchor.py"

if not _VERIFIER.is_file():
    print(
        f"NOT CHECKED: {_VERIFIER} is missing. This script only starts that file. "
        "Download scripts/anchor_verifier/verify_anchor.py and run it directly.",
        file=sys.stderr,
    )
    sys.exit(2)

# Loaded by path, so no other module of the same name can take its place.
_spec = importlib.util.spec_from_file_location("grantlayer_verify_anchor", _VERIFIER)
assert _spec is not None and _spec.loader is not None
_module = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_module)

PROFILE = _module.PROFILE
VerifyError = _module.VerifyError
entry_canonical = _module.entry_canonical
chain_hash = _module.chain_hash
recompute_head = _module.recompute_head
main = _module.main

if __name__ == "__main__":
    sys.exit(main())
