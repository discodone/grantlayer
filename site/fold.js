/* The hash rule for an exported log, as in docs/SPECIFICATION.md section 5.2 and scripts/verify-anchor.py:
   head = sha256(previous head + entry), where the entry is Python's json.dumps(entry, sort_keys=True). */
const OMIT_IF_NULL = ["constraint_violation", "reason_code"];
const quote = s => JSON.stringify(s).replace(/[\u007f-\uffff]/g, c => "\\u" + c.charCodeAt(0).toString(16).padStart(4, "0"));
const pyValue = v => typeof v === "string" ? quote(v)
  : Array.isArray(v) ? "[" + v.map(pyValue).join(", ") + "]"
  : v && typeof v === "object" ? "{" + Object.keys(v).sort().map(k => quote(k) + ": " + pyValue(v[k])).join(", ") + "}"
  : JSON.stringify(v);
const canonical = e => pyValue(Object.fromEntries(Object.entries(e)
  .filter(([k, v]) => !k.startsWith("_") && !(OMIT_IF_NULL.includes(k) && v === null))));
const sha256 = async text => [...new Uint8Array(await crypto.subtle.digest("SHA-256", new TextEncoder().encode(text)))]
  .map(b => b.toString(16).padStart(2, "0")).join("");
const GENESIS = "0".repeat(64);
