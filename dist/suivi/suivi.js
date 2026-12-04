"use strict";

const repository = "https://github.com/AlexMasmej/code-du-travail";
const pulls = "https://api.github.com/repos/AlexMasmej/code-du-travail/pulls?state=all&sort=updated&direction=desc&per_page=30";
const every = 120_000;
const $ = id => document.getElementById(id);
const preview = Boolean($("home-proposals"));
const number = new Intl.NumberFormat("fr-FR");
const date = new Intl.DateTimeFormat("fr-FR", { dateStyle: "medium", timeStyle: "short" });
const clock = new Intl.DateTimeFormat("fr-FR", { hour: "2-digit", minute: "2-digit" });
const states = { open: "À relire", merged: "Intégrée", closed: "Classée" };
let proposals = null;
let filter = "all";
let limit = 5;
let busy = false;
let lastAttempt = 0;
let lastRead = null;
let fingerprint;

function node(tag, text, className) {
  const item = document.createElement(tag);
  if (text) item.textContent = text;
  if (className) item.className = className;
  return item;
}

async function read(url) {
  const response = await fetch(url, { signal: AbortSignal.timeout(12000), cache: "no-cache" });
  if (!response.ok) throw new Error("HTTP " + response.status);
  return response.json();
}

async function updateEdition() {
  try {
    const m = await read("../data/metrics.json");
    if (![m.source_articles, m.covered_articles, m.baseline_pages, m.manuscript_pages, m.audited_units, m.confirmed_findings].every(Number.isInteger)) throw new Error("Édition incomplète");
    $("covered").textContent = number.format(m.covered_articles);
    $("total").textContent = "sur " + number.format(m.source_articles);
    $("pages").textContent = number.format(m.manuscript_pages);
    $("baseline").textContent = "Édition de départ : " + number.format(m.baseline_pages) + " pages A4.";
    $("audits").textContent = number.format(m.audited_units);
    $("findings").textContent = m.confirmed_findings === 0 ? "Aucune incohérence documentée dans ces lots." :
      number.format(m.confirmed_findings) + (m.confirmed_findings === 1 ? " incohérence documentée." : " incohérences documentées.");
    const link = node("a", "Lire le manuscrit (PDF)", "text-link");
    link.href = "../data/manuscrit.pdf";
    $("edition").replaceChildren("Chiffres de la dernière édition publiée. ", link);
  } catch {
    $("edition").textContent = $("covered").textContent === "—" ? "Les chiffres du manuscrit sont temporairement indisponibles." : "Derniers chiffres disponibles du manuscrit.";
  }
}

// Keep the author's first descriptive paragraph, omitting assignment references and template headings.
function excerpt(body) {
  const paragraph = String(body || "").replace(/<!--[^]*?-->/g, "").split(/\n\s*\n/)
    .map(part => part.split("\n").filter(line => line.trim() && !/^\s*(?:#{1,6}\s|(?:closes?|fix(?:es)?|resolves?)\s+(?:#|https?:)|[-*]\s|\||```)/i.test(line)).join(" ").trim())
    .find(part => part.length > 20);
  if (!paragraph) return "";
  const plain = paragraph.replace(/\[([^\]]+)\]\([^)]+\)/g, "$1").replace(/[*`]/g, "").replace(/\s+/g, " ");
  return plain.length <= 245 ? plain : plain.slice(0, 242).replace(/\s+\S*$/, "") + "…";
}

function drawPreview() {
  const list = $("proposals");
  list.replaceChildren();
  for (const item of proposals.slice(0, 3)) {
    const row = node("li");
    const link = node("a");
    link.href = repository + "/pull/" + item.id;
    link.append(node("span", states[item.state] + " · nº " + item.id, "preview-status " + item.state), document.createTextNode(item.title));
    row.append(link);
    list.append(row);
  }
  if (!proposals.length) list.append(node("li", "Aucune proposition pour le moment."));
}

function draw() {
  const list = $("proposals");
  const items = (proposals || []).filter(item => filter === "all" || item.state === filter);
  const visible = items.slice(0, limit);
  list.replaceChildren();
  $("more").hidden = visible.length === items.length;
  for (const item of visible) {
    const row = node("li");
    const meta = node("div", "", "row-meta");
    meta.append(node("span", states[item.state], "row-state " + item.state), node("span", "· Proposition nº " + item.id));
    const link = node("a", item.title);
    link.href = repository + "/pull/" + item.id;
    const heading = node("h3");
    heading.append(link);
    row.append(meta, heading);
    if (item.summary) row.append(node("p", item.summary, "row-summary"));
    const credit = node("p", "", "row-credit");
    const stamp = node("time", date.format(new Date(item.when)));
    stamp.dateTime = item.when;
    credit.append("@" + item.author + " · ", stamp);
    row.append(credit);
    list.append(row);
  }
  if (proposals !== null && !items.length) list.append(node("li", "Aucune proposition dans cette vue parmi les dernières mises à jour."));
}

async function updateFeed() {
  try {
    const data = await read(pulls);
    if (!Array.isArray(data)) throw new Error("Fil indisponible");
    const items = data.map(pr => ({
      id: pr.number, title: pr.title, author: pr.user?.login || "compte supprimé",
      state: pr.merged_at ? "merged" : pr.state === "closed" ? "closed" : "open",
      when: pr.updated_at, summary: excerpt(pr.body)
    }));
    const signature = JSON.stringify(items);
    proposals = items;
    if (fingerprint !== signature) {
      if (preview) drawPreview();
      else draw();
    }
    fingerprint = signature;
    lastRead = new Date();
    $("freshness").textContent = "Actualisé à " + clock.format(lastRead);
    $("feed-note").hidden = true;
  } catch {
    $("freshness").textContent = lastRead ? "Dernière lecture à " + clock.format(lastRead) : "Connexion indisponible";
    $("feed-note").hidden = false;
    $("feed-note").textContent = lastRead ? "L’actualisation a échoué. Les dernières propositions reçues restent affichées." : "Le fil GitHub est momentanément indisponible. L’historique complet reste accessible ci-dessous.";
  }
}

async function refresh() {
  if (busy || document.hidden || Date.now() - lastAttempt < every) return;
  busy = true;
  const firstRead = lastAttempt === 0;
  lastAttempt = Date.now();
  try {
    const updates = [updateFeed()];
    if (!preview) updates.push(updateEdition());
    else if (!firstRead) updates.push(loadMetrics());
    await Promise.all(updates);
  }
  finally { busy = false; }
}

for (const button of document.querySelectorAll("[data-filter]")) {
  button.addEventListener("click", () => {
    filter = button.dataset.filter;
    limit = 5;
    for (const option of document.querySelectorAll("[data-filter]")) option.setAttribute("aria-pressed", String(option === button));
    draw();
  });
}
if (!preview) $("more").addEventListener("click", () => { limit += 5; draw(); });
document.addEventListener("visibilitychange", refresh);
setInterval(refresh, every);
refresh();
