/* Homepage. Three parts: the ticket simulation, the check of the real log, and the line with its train.
   The hash rule is in fold.js. */
{
const $ = id => document.getElementById(id);
const DE = document.documentElement.lang === "de", t = (en, de) => DE ? de : en;
const FILE = name => new URL(name, document.currentScript?.src || location.href).href;
const ANCHORS = FILE("anchors.json"), ENTRIES = FILE("first-entries.ndjson");
const number = n => Number(n).toLocaleString(t("en", "de"));
const calm = matchMedia("(prefers-reduced-motion: reduce)").matches;
const wait = ms => new Promise(r => setTimeout(r, ms));
const short = h => h.slice(0, 16) + "…" + h.slice(-6);
const NS = "http://www.w3.org/2000/svg";

/* ================= the ticket simulation ================= */
const agents = [
  { name: "backup-agent", does: t("Back up the database", "Datenbank sichern"), action: "pg_dump", resource: "db/shop", color: "#ffb400", state: "ok" },
  { name: "deploy-agent", does: t("Push code", "Code pushen"), action: "push", resource: "repo/shop", color: "#5ff0b5", state: "ok" },
  { name: "support-agent", does: t("Read customer records", "Kundendaten lesen"), action: "read", resource: "db/customers", color: "#ff9fce", state: "expired" },
];
const UNTIL = { ok: t("until 1 Feb", "bis 1. Feb."), revoked: t("revoked", "entzogen"), expired: t("expired 1 Jan", "abgelaufen") };
const CODE = { ok: "access_granted", revoked: "grant_revoked", expired: "grant_expired" };
const YES = t("Allowed", "Erlaubt"), NO = t("Refused", "Abgelehnt");
let simHead = GENESIS, simCount = 0, queue = Promise.resolve();

agents.forEach((a, i) => {
  const li = document.createElement("li");
  li.className = "ticket"; li.style.setProperty("--c", a.color);
  li.innerHTML = `<div><h2></h2><span class="until"></span></div><div><span class="does"></span></div><div class="acts"><button type="button">${t("Send request", "Anfragen")}</button><button type="button"></button></div>`;
  li.querySelector("h2").textContent = a.name; li.querySelector(".does").textContent = a.does;
  const [send, flip] = li.querySelectorAll("button");
  send.setAttribute("aria-label", t(`Send a request as ${a.name}`, `Anfrage als ${a.name} senden`));
  a.paint = () => {
    li.classList.toggle("off", a.state !== "ok");
    li.querySelector(".until").textContent = UNTIL[a.state];
    flip.textContent = a.state === "ok" ? t("Revoke ticket", "Entziehen") : t("New ticket", "Neues Ticket");
  };
  send.onclick = () => request(i);
  flip.onclick = () => { a.state = a.state === "ok" ? "revoked" : "ok"; a.paint(); request(i); };
  a.li = li; a.paint(); $("tickets").append(li);
  for (const cls of ["track", "ride"]) { a[cls] = document.createElementNS(NS, "path"); a[cls].setAttribute("class", cls); if (cls === "track") a[cls].style.stroke = a.color; $("tracks").append(a[cls]); }
});

function layTracks() {
  const box = $("map").getBoundingClientRect(), hub = document.querySelector(".hub").getBoundingClientRect();
  const hx = hub.left - box.left + hub.width / 2, hy = hub.top - box.top + hub.height / 2, narrow = innerWidth <= 900;
  agents.forEach((a, i) => {
    const r = a.li.getBoundingClientRect(), y = r.top - box.top + r.height / 2;
    let d;
    if (narrow) { const x = r.left - box.left + 4, t = hx + (i - 1) * 11; d = `M${x} ${y}L${t + 12} ${y}L${t} ${y + 12}L${t} ${hy}`; }
    else {
      const x = r.right - box.left - 2, dy = hy - y, gap = hub.width / 2 + 16;
      d = Math.abs(dy) < 10 ? `M${x} ${hy}L${hx} ${hy}` : `M${x} ${y}L${hx - gap - Math.abs(dy)} ${y}L${hx - gap} ${hy}L${hx} ${hy}`;
    }
    a.track.setAttribute("d", d); a.ride.setAttribute("d", d);
  });
}

function ride(path, color, ms) {
  if (calm || document.hidden) return Promise.resolve();
  const car = document.createElementNS(NS, "rect"), total = path.getTotalLength(), t0 = performance.now();
  for (const [k, v] of Object.entries({ x: -17, y: -10, width: 34, height: 20, rx: 7, fill: "#000", stroke: color, "stroke-width": 4 })) car.setAttribute(k, v);
  $("tracks").append(car);
  return new Promise(done => {
    const step = t => {
      const k = Math.min(1, (t - t0) / ms), at = total * (k < .5 ? 2 * k * k : 1 - (-2 * k + 2) ** 2 / 2);
      const p = path.getPointAtLength(at), q = path.getPointAtLength(Math.min(total, at + 1)), o = path.getPointAtLength(Math.max(0, at - 1));
      car.setAttribute("transform", `translate(${p.x} ${p.y}) rotate(${Math.atan2(q.y - o.y, q.x - o.x) * 180 / Math.PI})`);
      if (k < 1) requestAnimationFrame(step); else { car.remove(); done(); }
    };
    requestAnimationFrame(step);
  });
}

function request(i) {
  const a = agents[i], state = a.state;
  queue = queue.then(async () => {
    await ride(a.ride, a.color, 850);
    const ok = state === "ok";
    simHead = await sha256(simHead + canonical({ seq: ++simCount, timestamp: new Date().toISOString(), subject_id: a.name, action: a.action, resource: a.resource, approved: ok, reason_code: CODE[state] }));
    $("told").className = ok ? "told" : "told no";
    $("told").innerHTML = `${ok ? YES : NO}<small>${CODE[state]}</small>`;
    const li = document.createElement("li");
    li.innerHTML = `<b></b><i class="${ok ? "" : "no"}">${ok ? YES : NO}</i><span class="mono">${simCount}  ${short(simHead)}</span>`;
    li.querySelector("b").textContent = a.does;
    $("book").prepend(li);
    while ($("book").children.length > 4) $("book").lastChild.remove();
  });
  return queue;
}

/* ================= the real log ================= */
const TITLES = [
  t("Workspace created", "Workspace angelegt"),
  t("Operator added to the workspace", "Betreiber zum Workspace hinzugefügt"),
  t("Backups allowed for backup-agent", "Backups für backup-agent erlaubt"),
  t("Code pushes allowed for the Claude Code agent", "Code-Pushes für den Claude-Code-Agenten erlaubt"),
  t("Anchoring allowed for anchor-writer", "Verankern für anchor-writer erlaubt"),
  t("API key created for backup-agent", "API-Schlüssel für backup-agent erstellt"),
  t("backup-agent ran a backup, allowed", "backup-agent macht ein Backup, erlaubt"),
];
const expected = $("theirs").textContent.trim();
let original = [], entries = [], brokenAt = -1, run = 0;

function build() {
  entries.forEach((e, i) => {
    const li = document.createElement("li");
    li.className = "entry";
    li.innerHTML = `<span class="stop"></span><div><button type="button" aria-expanded="false" aria-controls="edit${i}"><b></b><span class="mono"></span><span class="mono hash"></span></button>
      <div class="edit" id="edit${i}" hidden><label for="res${i}">${t("Resource in this entry", "Ressource in diesem Eintrag")}</label><input id="res${i}" autocomplete="off" autocapitalize="off" spellcheck="false"><pre></pre></div></div>`;
    li.querySelector("b").textContent = TITLES[i] || e.action;
    li.querySelector("button .mono").textContent = e.timestamp.slice(11, 19);
    const input = li.querySelector("input"), button = li.querySelector("button"), edit = li.querySelector(".edit");
    input.value = e.resource;
    button.onclick = () => { edit.hidden = !edit.hidden; button.setAttribute("aria-expanded", String(!edit.hidden)); draw(); };
    input.oninput = () => { entries[i] = { ...entries[i], resource: input.value }; check(); };
    $("entries").append(li);
  });
}

async function check() {
  const mine = ++run, rows = [...$("entries").children];
  let head = GENESIS, broken = -1;
  for (let i = 0; i < entries.length; i++) {
    const text = canonical(entries[i]);
    head = await sha256(head + text);
    if (mine !== run) return;
    if (broken < 0 && head !== original[i]._chain_hash) broken = i;
    rows[i].classList.toggle("cutoff", broken >= 0);
    rows[i].querySelector(".hash").textContent = short(head);
    rows[i].querySelector("pre").textContent = text;
  }
  brokenAt = broken;
  const ok = head === expected;
  $("verdict").classList.toggle("bad", !ok);
  $("said").textContent = ok ? t("Match. Nothing was changed.", "Passt. Nichts wurde verändert.")
    : t(`Caught. The log breaks at entry ${broken + 1}.`, `Erwischt. Das Log bricht bei Eintrag ${broken + 1}.`);
  $("mine").textContent = head;
  $("tamper").textContent = broken >= 0 ? t("Restore the log", "Log wiederherstellen") : t("Change entry 4", "Eintrag 4 ändern");
  document.querySelectorAll("main .stop").forEach(s => { if (!s.closest(".entry,.gate")) s.classList.toggle("cutoff", broken >= 0); });
  draw();
}

$("tamper").onclick = () => {
  const inputs = [...document.querySelectorAll(".entry input")];
  if (brokenAt >= 0) { entries = original.map(e => ({ ...e })); inputs.forEach((el, i) => el.value = original[i].resource); }
  else { entries[3] = { ...entries[3], resource: "repo/everything" }; inputs[3].value = "repo/everything"; }
  check();
};

/* ================= anchors ================= */
fetch(ANCHORS).then(r => r.json()).then(d => {
  const most = Math.max(...d.anchors.map(a => a.entry_count));
  $("anchors").innerHTML = d.anchors.map(a => `<li><span class="n">${number(a.entry_count)} ${t("entries", "Einträge")}</span><time>${new Date(a.block_time).toLocaleDateString(t("en-GB", "de-DE"), { day: "numeric", month: "long", year: "numeric", timeZone: "UTC" })}</time><a href="https://cardanoscan.io/transaction/${encodeURIComponent(a.tx)}?tab=metadata">Block ${number(a.block)}</a><span class="bar" style="width:${a.entry_count / most * 100}%"></span></li>`).join("");
  draw();
}).catch(() => { $("anchors").innerHTML = `<li><a href="verify/">${t("Open the list of anchors", "Liste der Anker öffnen")}</a></li>`; });

/* ================= the line and its train ================= */
let length = 0, limit = 0, table = [], pos = -1, moving = false;

function draw() {
  layTracks();
  const main = $("main"), box = main.getBoundingClientRect(), stops = [...main.querySelectorAll(".stop")];
  const at = stops.map(s => { const r = s.getBoundingClientRect(); return { x: r.left - box.left + r.width / 2, y: r.top - box.top + r.height / 2, s }; });
  const path = pts => pts.map((p, i) => {
    if (!i) return `M${p.x} ${p.y}`;
    const q = pts[i - 1], dx = p.x - q.x;
    if (Math.abs(dx) < 2) return `L${p.x} ${p.y}`;
    const band = p.s.closest("[data-band],section").getBoundingClientRect().top - box.top, d = Math.sign(dx), c = Math.min(34, Math.abs(dx) / 2);
    const y = q.s.classList.contains("hub") ? band + 46 : band - 44;
    return `L${q.x} ${y - c} L${q.x + d * c} ${y} L${p.x - d * c} ${y} L${p.x} ${y + c} L${p.x} ${p.y}`;
  }).join(" ");
  const d = path(at), k = brokenAt < 0 ? -1 : stops.indexOf($("entries").children[brokenAt].querySelector(".stop"));
  $("whole").setAttribute("d", d); $("white").setAttribute("d", d);
  $("heroRect").setAttribute("height", $("hero").offsetHeight);
  if (k >= 0) { $("cut").setAttribute("d", path(at.slice(0, k + 1))); limit = $("cut").getTotalLength(); }
  $("cut").setAttribute("d", k >= 0 ? path(at.slice(k)) : "");
  length = $("whole").getTotalLength(); if (k < 0) limit = length;
  table = []; for (let l = 0; l <= length; l += 24) table.push($("whole").getPointAtLength(l).y);
  drive();
}

function drive() {
  if (moving || !table.length) return;
  moving = true;
  const step = () => {
    const y = innerHeight * .58 - $("main").getBoundingClientRect().top;
    let i = table.findIndex(v => v > y); if (i < 0) i = table.length - 1;
    const goal = Math.min(i * 24, limit - 2);
    pos = pos < 0 || calm ? goal : Math.abs(goal - pos) < 1 ? goal : pos + (goal - pos) * .16;
    const p = $("whole").getPointAtLength(pos), a = $("whole").getPointAtLength(Math.max(0, pos - 8)), b = $("whole").getPointAtLength(Math.min(length, pos + 8));
    $("train").setAttribute("transform", `translate(${p.x} ${p.y}) rotate(${Math.atan2(b.y - a.y, b.x - a.x) * 180 / Math.PI})`);
    $("train").style.visibility = p.y > $("hero").offsetHeight + 20 ? "visible" : "hidden";
    $("train").classList.toggle("halt", brokenAt >= 0 && pos >= limit - 4);
    if (Math.abs(goal - pos) > .5) requestAnimationFrame(step); else moving = false;
  };
  requestAnimationFrame(step);
}
addEventListener("scroll", drive, { passive: true });
new ResizeObserver(draw).observe($("main"));
document.fonts?.ready.then(draw);

/* ================= copy button ================= */
$("copy").onclick = async () => {
  try { await navigator.clipboard.writeText($("commands").textContent); $("copy").textContent = t("Copied", "Kopiert"); }
  catch { getSelection().selectAllChildren($("commands")); $("copy").textContent = t("Selected", "Markiert"); }
  setTimeout(() => $("copy").textContent = t("Copy", "Kopieren"), 1600);
};

fetch(ENTRIES).then(r => { if (!r.ok) throw new Error(r.status); return r.text(); }).then(t => {
  original = t.trim().split("\n").map(l => JSON.parse(l));
  entries = original.map(e => ({ ...e }));
  build();
  return check();
}).catch(() => { $("said").textContent = t("The log could not be loaded. Reload the page to try again.", "Das Log konnte nicht geladen werden. Lade die Seite neu."); });

/* One ride per ticket to show how it works. After that, only the visitor sends requests. */
draw();
wait(calm ? 0 : 500).then(() => { request(0); request(1); request(2); });
}
