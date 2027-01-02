/* Verify page: list the anchors and check an exported log on the visitor's device. The hash rule is in fold.js. */
{
const $ = id => document.getElementById(id);
const DE = document.documentElement.lang === "de", t = (en, de) => DE ? de : en;
const FILE = name => new URL(name, document.currentScript?.src || location.href).href;
const ANCHORS = FILE("anchors.json"), ENTRIES = FILE("first-entries.ndjson");
const num = n => Number(n).toLocaleString(t("en", "de"));
const day = d => new Date(d).toLocaleDateString(t("en-GB", "de-DE"), { day: "numeric", month: "long", year: "numeric", timeZone: "UTC" });
let anchors = [];
const loaded = fetch(ANCHORS, { cache: "no-cache" }).then(r => { if (!r.ok) throw 0; return r.json(); }).then(d => {
  anchors = d.anchors;
  $("rows").innerHTML = anchors.map(a => `<tr><td class="n">${num(a.entry_count)} ${t("entries", "Einträge")}</td><td>${day(a.block_time)}</td><td><a href="https://cardanoscan.io/transaction/${encodeURIComponent(a.tx)}?tab=metadata">${num(a.block)}</a></td><td><span class="mono"></span></td></tr>`).join("");
  document.querySelectorAll("#rows .mono").forEach((el, i) => el.textContent = anchors[i].final_hash);
  $("snapshot").textContent = t(`This list is a copy from ${day(d.snapshot_taken_at)}. What counts is the chain itself: open a block to compare.`,
    `Diese Liste ist eine Kopie vom ${day(d.snapshot_taken_at)}. Was zählt, ist die Blockchain selbst: Öffne einen Block und vergleiche.`);
}).catch(() => { $("rows").innerHTML = `<tr><td colspan="4">${t("The list could not be loaded. Reload the page, or read the anchors from Cardano as shown below.", "Die Liste konnte nicht geladen werden. Lade die Seite neu oder lies die Anker wie unten gezeigt direkt von Cardano.")}</td></tr>`; });

function say(kind, title, why, hash) {
  $("out").hidden = false; $("out").className = "out " + kind;
  $("head").textContent = title; $("why").textContent = why; $("hash").textContent = hash || "";
}

async function check(text) {
  await loaded;
  const rows = [];
  for (const [i, line] of text.split("\n").entries()) {
    if (!line.trim()) continue;
    let e;
    try { e = JSON.parse(line); } catch { return say("bad", t("This file can’t be read", "Diese Datei ist nicht lesbar"), t(`Line ${i + 1} is not valid JSON. Choose the .ndjson file as GrantLayer exported it.`, `Zeile ${i + 1} ist kein gültiges JSON. Wähle die .ndjson-Datei so, wie GrantLayer sie exportiert hat.`)); }
    if (e._type !== "manifest") rows.push(e);
  }
  if (!rows.length) return say("bad", t("This file has no entries", "Diese Datei enthält keine Einträge"), t("Choose the .ndjson file as GrantLayer exported it.", "Wähle die .ndjson-Datei so, wie GrantLayer sie exportiert hat."));
  let head = GENESIS, best = null;
  for (const [i, e] of rows.entries()) {
    head = await sha256(head + canonical(e));
    if (e._chain_hash && e._chain_hash !== head) return say("bad", t(`Entry ${i + 1} does not fit`, `Eintrag ${i + 1} passt nicht`), t("The entry was changed after the export, or an entry before it is missing. Nothing from here on can be trusted.", "Der Eintrag wurde nach dem Export verändert, oder davor fehlt einer. Ab hier ist nichts mehr verlässlich."), head);
    const hit = anchors.find(a => a.final_hash === head && a.entry_count === i + 1);
    if (hit) best = hit;
  }
  const n = num(rows.length);
  if (best && best.entry_count === rows.length) return say("", t("Match", "Passt"), t(`All ${n} entries fit the anchor from ${day(best.block_time)}, Cardano block ${num(best.block)}.`, `Alle ${n} Einträge passen zum Anker vom ${day(best.block_time)}, Cardano-Block ${num(best.block)}.`), head);
  if (best) return say("", t(`Match up to entry ${num(best.entry_count)}`, `Passt bis Eintrag ${num(best.entry_count)}`), t(`Those entries fit the anchor from ${day(best.block_time)}. Later entries fit together, but no anchor covers them: ${num(rows.length - best.entry_count)}.`, `Bis dahin passt alles zum Anker vom ${day(best.block_time)}. Spätere Einträge hängen sauber zusammen, aber kein Anker deckt sie ab: ${num(rows.length - best.entry_count)}.`), head);
  say("open", t("The log fits together, but no anchor covers it", "Das Log hängt zusammen, aber kein Anker deckt es ab"), t(`All ${n} entries follow from one another. Their hash is not in the list on this page. For a log from another GrantLayer server, compare it with the anchor of that server.`, `Alle ${n} Einträge bauen aufeinander auf. Ihr Hash steht nicht in der Liste auf dieser Seite. Bei einem Log von einem anderen GrantLayer-Server vergleiche ihn mit dessen Anker.`), head);
}
$("file").onchange = async () => { const f = $("file").files[0]; if (f) check(await f.text()); };
$("sample").onclick = async () => check(await (await fetch(ENTRIES)).text());
for (const type of ["dragover", "dragleave", "drop"]) $("drop").addEventListener(type, e => { e.preventDefault(); $("drop").classList.toggle("over", type === "dragover"); if (type === "drop" && e.dataTransfer.files[0]) e.dataTransfer.files[0].text().then(check); });
}
