# Core extraction plan: `foldlog` (working title)

Status: proposal, 2027-01-02. Based on main at `b9d490a`. No code changes yet.

## Result

**Recommendation: build smaller.** As a general "signed log for anything" package, foldlog has
**no real advantage**. Free packages already offer a hash-chained log with a verifier, and at least one
adds RFC 3161, OpenTimestamps and Sigstore support (section 5).

Worth building is the small part only GrantLayer needs: a frozen, dependency-free verifier for the
five published mainnet anchors, plus RFC 3161 as a second, cheaper anchor. Keep it in this repository.
Publish it separately only when someone outside GrantLayer wants to verify their own log with it.

Three defects found on the way matter regardless of this plan:

1. `scripts/verify-audit.py` calls our real mainnet log **broken** when the backend's packages are
   not installed. Its fallback fold (lines 77-82) keeps `reason_code: null`; the real fold drops it
   (`audit_compliance.py:60-64`). On the 29-entry mainnet fixture it reports "broken" without them and "valid" with them.
2. The fifth anchor (1,338 entries, `site/anchors.json:43-49`) has no regression test. The fixture stops
   at 29 entries (`test_mainnet_anchor_heads.py:53-80`).
3. `GRANTLAYER_CARDANO_ANCHOR_LABEL` (`config.py:82`) never reaches the transaction. The writer uses the constant
   (`writer.py:181`, `writer.py:208`), but the database stores the configured value (`jobs.py:381`).

## 1. The cut

Line counts are whole files unless a range is given.

| Part | Lines | Coupling to GrantLayer | Decision |
|---|---|---|---|
| `scripts/verify-anchor.py` | 369 | No imports. Fixed label (`:61`), two GrantLayer field names (`:77`), manifest line (`:128`) | **Take**: this is the core |
| Fold in `backend/src/api/routers/audit_compliance.py:52-111` | 60 | Pure code, but its module imports FastAPI, SQLAlchemy, ORM and auth (`:11-21`) | **Leave** as the second implementation |
| `backend/src/anchoring/models.py` | 54 | None. Label 923350 (`:19`), payload `{h, s, t}` (`:26-54`) | **Take** the payload rules |
| `backend/src/anchoring/writer.py` | 236 | `CardanoConfig` (`:19`); pycardano and blockfrost, imported late (`:116-117`, `:171-179`) | **Leave** |
| `backend/src/anchoring/config.py` | 209 | `_secret` from core (`:19`), workspace ID (`:80`), import cycle with `core/config.py:526-530` | **Leave** |
| Anchor job, `backend/src/workers/jobs.py:139-419` | 281 | Database, grants, workspace, one anchor per day (`:152-187`, `:245-258`) | **Leave** |
| Keyring, `backend/src/core/crypto_signing.py:172-217` | 46 | `config` and `Grant` (`:26-27`), needs `cryptography` (`:12-24`) | **Leave** |
| Ed25519 check, `scripts/verify-grant.py:74-183` | 110 | None, standard library only | **Later**, only if heads get signed |

The keyring does not belong in the package. It signs grants (`crypto_signing.py:262-280`), not the log. No
anchor check uses a key. `backend/src/anchoring/__init__.py` (8 lines) holds only a docstring.

The backend must **not** import the new package. Today two separate implementations check each other
(`test_fold_golden_vectors.py:42-86`). Shared code would end that.

Four properties of today's verifier are fine for our exports but not for "any log". I tested the first three:

- Fields starting with `_` are not hashed (`verify-anchor.py:84`). Adding `"_note": "approved"` goes unnoticed.
- Duplicate JSON keys go unnoticed (`:125`): a second `approved` value leaves the head unchanged.
- A line that is not a JSON object crashes with `AttributeError` instead of a clean failure (`:128`, `:147`).
- The export must have exactly as many entries as the anchor (`:244-248`). A longer, newer export fails against an
  older anchor. The bundle builder has to cut it first (`build_agent_evidence_bundle.py:30-31`).

## 2. Frozen profile for existing anchors

Anchors carry no format version (`SPECIFICATION.md:405-411`), so the rules need a fixed name:
`grantlayer-export-v1`. It covers:

- start value `"0" * 64`; SHA-256 over previous hash plus entry text, no separator (`verify-anchor.py:60`, `:96-98`);
- JSON with sorted keys, default spacing, ASCII escapes (`:89-93`; the docstring at `:82` wrongly says "compact");
- `_` fields dropped, and the two named fields dropped when null (`:77`, `:84-88`);
- payload `{h, s, t}` under label 923350, extra keys ignored (`SPECIFICATION.md:266-270`).

The profile keeps the weaknesses from section 1, because fixing them could change what verifies. It warns instead.
New logs get a second, strict profile that rejects `_` fields, duplicate keys, floats and non-objects. A rule
change always means a new profile, never an edit.

Tests that must pass before the old script is replaced:

1. **Vectors:** all 6 single-entry and 2 chain vectors in `fold_golden_vectors.json`, byte for byte.
2. **Real heads:** anchors 1 to 4 from the 29-entry fixture. I re-ran this with today's script: all four match.
   Anchor 5 needs its 1,338-entry export, which is not in the repository (decision 3).
3. **Old against new:** keep today's script unchanged as a test fixture. Run both on the same valid, edited,
   shortened, reordered and random logs. Exit code and output must be identical, except for the new warnings.
4. **Python 3.11 to 3.14**, because the format depends on the output of `json.dumps`.
5. **By hand before release:** all five transactions against the live chain. Not in CI, which must work offline.

## 3. Anchor backends

```python
class AnchorBackend(Protocol):
    def submit(self, head: Head) -> Receipt: ...               # optional extra, may need keys
    def check(self, head: Head, receipt: Receipt) -> Evidence: ...  # time, time_source, not_checked
```

`Evidence` must say who vouches for the time. Today's script prints `t` as "anchored at"
(`verify-anchor.py:233`, `:304`), but `t` is our own clock (`writer.py:107`). Only the block time is independent.

| | Cardano (existing) | RFC 3161 timestamp authority | Sigstore Rekor v2 |
|---|---|---|---|
| **Cost** | 170,737 lovelace (0.17 ADA) measured on the test network (`PARITY_BACKLOG.md:90`), matching the [fee formula](https://developers.cardano.org/docs/developers/curriculum/fundamentals/core-concepts/fees/) for 349 bytes | Sigstore lists [four public ones](https://docs.sigstore.dev/cosign/verifying/timestamps/): its own, GitHub, FreeTSA, DigiCert. [DigiCert's page](https://knowledge.digicert.com/general-information/rfc3161-compliant-time-stamp-authority-server) states no price and no limit | No price or rate limit found in the sources read |
| **You need** | Funded wallet, signing key, pycardano | One HTTP request | A signature plus public key or certificate ([client docs](https://packagist.org/packages/k2gl/rekor-client)), **and** a timestamp authority |
| **Trust** | The chain, plus Koios: the script believes its answer (`verify-anchor.py:191-202`) | One company and its key. If the key leaks, its tokens ["cannot be trusted anymore"](https://www.rfc-editor.org/rfc/rfc3161.txt) | The log operator, limited by public append-only proofs |
| **Availability** | Koios without a key: [5,000 requests a day](https://koios.rest/tiers.html) | Easy to swap or use two | 99.5% target, [published for v1](https://raw.githubusercontent.com/sigstore/rekor/main/README.md). v2 servers [rotate](https://blog.sigstore.dev/rekor-v2-ga/); addresses must not be hardcoded |
| **Offline check** | **No.** Needs the network, although the script calls itself "offline" (`:2`) | **Yes**, with token and certificates: [`openssl ts -verify`](https://docs.openssl.org/1.1.1/man1/ts) | Should work with the proof [returned at upload](https://blog.sigstore.dev/rekor-v2-ga/) and the log key; not tested |
| **Proves** | This head was public by the block time | The authority saw this hash by its stated time | This signed hash is in a public log |
| **Does not prove** | Who sent it: anyone can use the label, and the script does not check the sender | Who asked: the token [does not identify the requester](https://www.rfc-editor.org/rfc/rfc3161) | **When**: v2 [no longer returns signed timestamps](https://blog.sigstore.dev/rekor-v2-ga/) |

No backend proves that entries were true or complete, or that the operator did not keep a second, different log.

What follows from this:

- **RFC 3161 comes first.** It is cheap, checkable offline and needs no wallet. Tokens must be stored with their
  certificates and [renewed over time](https://www.rfc-editor.org/rfc/rfc3161.txt).
- **Rekor: do not build.** It needs a signing key and a timestamp authority anyway, and v2 has
  [no lookup by hash](https://blog.sigstore.dev/rekor-v2-ga/).
- **"Dependency-free" holds only for the fold and Cardano.** Python's standard library cannot check the
  certificate signatures in an RFC 3161 token. That needs the `openssl` program or
  [rfc3161-client](https://pypi.org/project/rfc3161-client/), as an optional extra.

## 4. Public API

Five names: `read_ndjson`, `fold`, `verify`, `Receipt` and the profiles. Backends live in `foldlog.anchors`.

```python
from foldlog import Receipt, read_ndjson, verify
from foldlog.anchors import Rfc3161
from foldlog.profiles import STRICT_V1

entries = read_ndjson("audit.ndjson", profile=STRICT_V1)
receipt = Receipt.load("audit.tsr.json")      # covers the first receipt.size entries
result = verify(entries, receipt, backend=Rfc3161(ca_file="tsa-root.pem"))

print(result.ok, result.covered, len(entries))       # e.g. True 1338 1502
print(result.time, result.time_source, result.not_checked)
```

`verify` checks the first `size` entries, so old receipts stay usable while the log grows. Entries after that are
reported as not covered. The command line keeps today's options and exit codes.

## 5. Comparison with existing tools

I read project pages and PyPI descriptions on 2027-01-02. I did not run these tools or read their source, so
feature claims are the projects' own. This is a sample of a crowded field, not a full survey.

| Tool | Licence | Any log? | External anchor | Compared with foldlog |
|---|---|---|---|---|
| [omega-evidence](https://pypi.org/project/omega-evidence/0.20.0/) 0.20.0 | Apache-2.0 | Yes, own ledger format | RFC 3161, OpenTimestamps; reads Sigstore bundles | **Ahead of us** on nearly everything; needs `cryptography` |
| [cryptovalid-opencore](https://pypi.org/project/cryptovalid-opencore/0.35.1/) 0.35.1 | AGPL-3.0 and Apache-2.0 | Yes, own JSONL format | RFC 3161, OpenTimestamps (extra) | **Ahead**: verifiers in six languages, standard-library replay |
| [zeropx-receipt-chain](https://pypi.org/project/zeropx-receipt-chain/0.3.0/) 0.3.0 | MIT | Yes, own JSONL format | Stores any receipt, checks none | Same small idea, zero dependencies, already published |
| [ledger-verify](https://github.com/aben-consulting/ledger-verify) | Apache-2.0 | Yes | None; you store the head yourself | Same core; calls itself a teaching implementation |
| [lacre](https://github.com/frontierforgetech/lacre) | MIT core | Agent receipts | RFC 3161, paid service only | Adds Ed25519 and RFC 8785; verifier is free |
| [verilog](https://github.com/ronitspatil/verilog) | Not stated | Agent runs | EVM chain | Merkle trees and per-agent signatures; heavy setup |
| [Tessera](https://github.com/transparency-dev/tessera) | Apache-2.0 | Yes | Witness signatures | The serious choice for large public logs; Go, needs operating |
| [Label 309 SDK](https://raw.githubusercontent.com/cardanowall/label-309-ts/HEAD/packages/sdk-ts/README.md) | Apache-2.0 | Content hashes, Merkle roots | Cardano | Already covers general Cardano anchoring |

Two more checked and left out: [quoxproof](https://github.com/quoxai/quoxproof) and
[ai-audit-trail](https://github.com/sundsoffice-tech/ai-audit-trail) describe no external anchor. Eight more GitHub
projects from the search could not be read because of a fetch limit. One may overlap with section 3:
[credible-deals-infra-test](https://github.com/rapturt9/credible-deals-infra-test), whose search entry names Rekor,
OpenTimestamps and FreeTSA anchoring.

**Where foldlog is better:** it verifies our existing anchors, which no other tool does. It stays small enough to read in one
sitting, and two implementations already share test vectors. In this sample it is the only one that anchors a
*log head* on Cardano, but I found no sign that anyone is asking for that.

**Where it is not:** no signatures, no proof for a single entry, no tool for writing logs, one language, no users.
Clear "does not prove" statements are not special either: lacre and ledger-verify have them too.

## 6. Work steps, risks, decision

Size includes tests, estimated: S under 200 changed lines, M 200 to 500.

| # | Step | Size | Needs |
|---|---|---|---|
| 1 | Fix the three defects listed under "Result" | S | Decision 3 for the fifth anchor |
| 2 | Move the verifier into its own folder with the frozen profile; old script stays as a thin wrapper | M | – |
| 3 | Old-against-new tests and Python 3.11 to 3.14 in CI | S | 2 |
| 4 | Check older anchors against longer logs; show block time instead of `t` | S | 2 |
| 5 | RFC 3161 backend through `openssl`, with stored certificates | M | 2, decision 2 |
| 6 | Strict profile for new logs, with its own vectors | M | 2 |
| – | **Stop here.** Go on only if an outside user asks | | Decision 1 |
| 7 | Own repository, packaging, PyPI, documentation | M | 1 to 6, decisions 4 and 5 |

Step 4 changes the printed report on purpose, so it comes after the identity test in step 3.

Biggest risks:

- **An anchor stops verifying.** Serious, because transactions cannot be changed. Covered by section 2.
- **Nobody uses it.** Likely: the field is crowded and several tools are ahead. Hence the stop after step 6.
- **Maintenance for strangers.** A published format cannot be changed freely, and security reports need answers.
- **Overclaiming.** "Offline", "zero trust" and "dependency-free" are each only partly true today (section 3).
- **Line references drift.** The specification already cites old lines for the writer: `SPECIFICATION.md:274` names
  `writer.py:174`, the code is at `:208`. It also counts four anchors (`:282`); five are published.

**Decisions for Anton**

1. **Scope:** build smaller (recommended), build the full package, or do not build. Step 1 is worth doing in every case.
2. **RFC 3161 provider:** Sigstore, GitHub, FreeTSA or DigiCert. Using two independent ones reduces the trust in either.
3. **Fifth anchor:** publish its 1,338-entry export as a test fixture after a privacy check, or test it privately.
   The repository is public, so publishing cannot be undone.
4. **Licence** (only for step 7): Apache-2.0 like this repository (`pyproject.toml:11`), MIT, or BSD-3-Clause.
5. **Name** (only for step 7): `foldlog` (PyPI returned no such project on 2027-01-02), `grantlayer-verify`, or
   another. Trademarks were not checked.
