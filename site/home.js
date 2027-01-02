/* Homepage: recompute the anchored log in the visitor's browser, and draw the line.
   The hash rule is in fold.js. */
{
const $ = id => document.getElementById(id);
const calm = matchMedia("(prefers-reduced-motion: reduce)").matches;
const TITLES = [
  "Workspace created",
  "Operator added to the workspace",
  "Backups allowed for backup-agent",
  "Code pushes allowed for the Claude Code agent",
  "Anchoring allowed for anchor-writer",
  "API key created for backup-agent",
  "backup-agent ran a backup, allowed",
];
const expected = $("theirs").textContent.trim();
let original = [], entries = [], brokenAt = -1, run = 0;

const short = h => h.slice(0, 16) + "…" + h.slice(-6);

function build() {
  entries.forEach((e, i) => {
    const li = document.createElement("li");
    li.className = "entry";
    li.innerHTML = `<span class="stop"></span><div><button type="button" aria-expanded="false" aria-controls="edit${i}"><b></b><span class="mono"></span><span class="mono hash"></span></button>
      <div class="edit" id="edit${i}" hidden><label for="res${i}">Resource in this entry</label><input id="res${i}" autocomplete="off" autocapitalize="off" spellcheck="false"><pre></pre></div></div>`;
    li.querySelector("b").textContent = TITLES[i] || e.action;
    li.querySelector("button .mono").textContent = e.timestamp.slice(11, 19);
    const input = li.querySelector("input"), button = li.querySelector("button"), edit = li.querySelector(".edit");
    input.value = e.resource;
    button.onclick = () => { edit.hidden = !edit.hidden; button.setAttribute("aria-expanded", String(!edit.hidden)); draw(); };
    input.oninput = () => { entries[i] = { ...entries[i], resource: input.value }; check(); };
    $("entries").append(li);
  });
}

async function check(slowly) {
  const mine = ++run, rows = [...$("entries").children];
  let head = "0".repeat(64), broken = -1;
  for (let i = 0; i < entries.length; i++) {
    const text = canonical(entries[i]);
    head = await sha256(head + text);
    if (slowly && !calm) await new Promise(r => setTimeout(r, 110));
    if (mine !== run) return;
    if (broken < 0 && head !== original[i]._chain_hash) broken = i;
    rows[i].classList.toggle("cutoff", broken >= 0);
    rows[i].querySelector(".hash").textContent = short(head);
    rows[i].querySelector("pre").textContent = text;
  }
  brokenAt = broken;
  const ok = head === expected;
  $("verdict").classList.toggle("bad", !ok);
  $("said").textContent = ok ? "Match. Nothing was changed." : `No match. The log breaks at entry ${broken + 1}.`;
  $("mine").textContent = head;
  $("tamper").textContent = broken >= 0 ? "Restore the log" : "Change entry 4";
  document.querySelectorAll("main .stop").forEach(s => { if (!s.closest(".entry")) s.classList.toggle("cutoff", broken >= 0); });
  draw();
}

$("tamper").onclick = () => {
  const inputs = [...document.querySelectorAll(".entry input")];
  if (brokenAt >= 0) { entries = original.map(e => ({ ...e })); inputs.forEach((el, i) => el.value = original[i].resource); }
  else { entries[3] = { ...entries[3], resource: "repo/everything" }; inputs[3].value = "repo/everything"; }
  check();
};

/* ---- anchors ---- */
fetch("anchors.json").then(r => r.json()).then(d => {
  $("anchors").innerHTML = d.anchors.map(a => `<li><span class="n">${Number(a.entry_count).toLocaleString("en")} entries</span><time>${new Date(a.block_time).toLocaleDateString("en-GB", { day: "numeric", month: "long", year: "numeric", timeZone: "UTC" })}</time><a href="https://cardanoscan.io/transaction/${encodeURIComponent(a.tx)}?tab=metadata">Block ${Number(a.block).toLocaleString("en")}</a></li>`).join("");
  draw();
}).catch(() => { $("anchors").innerHTML = '<li><a href="verify/">Open the list of anchors</a></li>'; });

/* ---- the line: through every stop, with 45-degree corners between sections ---- */
function draw() {
  const main = $("main"), box = main.getBoundingClientRect(), stops = [...main.querySelectorAll(".stop")];
  if (!stops.length) return;
  const at = stops.map(s => { const r = s.getBoundingClientRect(); return { x: r.left - box.left + r.width / 2, y: r.top - box.top + r.height / 2, s }; });
  const path = pts => pts.map((p, i) => {
    if (!i) return `M${p.x} ${p.y}`;
    const q = pts[i - 1], dx = p.x - q.x;
    if (Math.abs(dx) < 2) return `L${p.x} ${p.y}`;
    const top = p.s.closest("[data-band],section").getBoundingClientRect().top - box.top, y = top - 44, d = Math.sign(dx), c = 34;
    return `L${q.x} ${y - c} L${q.x + d * c} ${y} L${p.x - d * c} ${y} L${p.x} ${y + c} L${p.x} ${p.y}`;
  }).join(" ");
  $("whole").setAttribute("d", path(at));
  $("cut").setAttribute("d", brokenAt >= 0 ? path(at.slice(brokenAt)) : "");
}
new ResizeObserver(draw).observe($("main"));
document.fonts?.ready.then(draw);

$("copy").onclick = async () => {
  try { await navigator.clipboard.writeText($("commands").textContent); $("copy").textContent = "Copied"; }
  catch { getSelection().selectAllChildren($("commands")); $("copy").textContent = "Selected"; }
  setTimeout(() => $("copy").textContent = "Copy", 1600);
};

fetch("first-entries.ndjson").then(r => { if (!r.ok) throw new Error(r.status); return r.text(); }).then(t => {
  original = t.trim().split("\n").map(l => JSON.parse(l));
  entries = original.map(e => ({ ...e }));
  build();
  return check(true);
}).catch(() => { $("said").textContent = "The log could not be loaded. Reload the page to try again."; });
}
