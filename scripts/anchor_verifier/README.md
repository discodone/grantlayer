# Anchor verifier

`verify_anchor.py` checks a GrantLayer audit export against its anchor on the Cardano chain. It is one
file, needs only Python 3.11 or newer, and uses no GrantLayer code. Copy it anywhere and run it:

```
python3 verify_anchor.py --ndjson export.ndjson --tx-id <cardano_tx_id> --network mainnet
```

`scripts/verify-anchor.py` starts the same file, with the same options, output and exit codes.

A log grows after it was anchored. To check an older anchor against a longer log, add
`--allow-longer-log`: the verifier then checks the entries the anchor covers and says how many later
entries it does not cover. Without the option a longer log fails.

The report shows two times. The block time comes from the chain. The payload time is only GrantLayer's
own clock and proves nothing.

## The profile `grantlayer-export-v1` is frozen

Anchors on the chain carry no format version and cannot be changed. The hash rules they were made with
are fixed in the file under the name `grantlayer-export-v1`. Never edit that profile. A different rule
needs a new profile with a new name.

The profile has two known weaknesses. Fixing them could change what verifies, so the verifier prints a
`WARNING:` line on stderr instead and keeps the verdict:

- Top-level fields starting with `_` are not hashed. Any such field other than `_chain_hash` and
  `_prev_hash` (or the four manifest fields on the last line) gets a warning.
- If a JSON key appears twice, only the last value is hashed.

## The backend must not import this

The backend has its own copy of these rules in `backend/src/api/routers/audit_compliance.py`. The two
are separate on purpose, so that each checks the other. `backend/tests/test_frozen_verifier.py` fails
if the backend starts using this folder.
