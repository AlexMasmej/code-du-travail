"use strict";

const repo = "https://github.com/alexmasmej/code-du-travail";
const raw = "https://raw.githubusercontent.com/alexmasmej/code-du-travail";
const byId = id => document.getElementById(id);
const count = new Intl.NumberFormat("fr-FR");
const pageSize = 5;
const state = { units: [], articleIndex: [], matches: [], page: 0, request: 0 };
const articleCache = new Map();

const menuToggle = byId("menu-toggle");
if (menuToggle) {
  menuToggle.hidden = false;
  menuToggle.addEventListener("click", () => {
    const expanded = menuToggle.getAttribute("aria-expanded") === "true";
    menuToggle.setAttribute("aria-expanded", String(!expanded));
  });
  byId("main-nav").addEventListener("click", event => {
    if (event.target.closest("a")) menuToggle.setAttribute("aria-expanded", "false");
  });
  document.addEventListener("keydown", event => {
    if (event.key === "Escape" && menuToggle.getAttribute("aria-expanded") === "true" && menuToggle.offsetWidth) {
      menuToggle.setAttribute("aria-expanded", "false");
      menuToggle.focus();
    }
  });
}

function element(tag, value, className) {
  const node = document.createElement(tag);
  if (value !== undefined) node.textContent = value;
  if (className) node.className = className;
  return node;
}

function icon(name) {
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  svg.setAttribute("class", "icon");
  svg.setAttribute("aria-hidden", "true");
  const use = document.createElementNS(svg.namespaceURI, "use");
  use.setAttribute("href", "#icon-" + name);
  svg.append(use);
  return svg;
}

async function json(url, options = {}) {
  const response = await fetch(url, { signal: AbortSignal.timeout(16000), ...options });
  if (!response.ok) throw Object.assign(new Error("Erreur HTTP"), { status: response.status });
  return response.json();
}

function invitation(mission = "next") {
  const url = new URL("https://codedutravail.tech/api/mission");
  url.searchParams.set("ticket", crypto.randomUUID().replaceAll("-", ""));
  if (mission === "simplify" || mission === "red-team") url.searchParams.set("mission", mission);
  return "Ouvre " + url.href + " et traite le lot attribué dans cette conversation.";
}
function openInvitation(mission) {
  byId("prompt").textContent = invitation(mission);
  byId("copy-label").textContent = "Copier la consigne";
  byId("copy-status").textContent = "";
  byId("connect").showModal();
  byId("copy").focus();
}
document.querySelectorAll("[data-connect]").forEach(button => {
  button.addEventListener("click", () => openInvitation(button.dataset.connect));
});

document.querySelector('a[href="#article-l1"]').addEventListener("click", () => {
  byId("article-l1").open = true;
});

byId("join-preview").textContent = "Ouvre https://codedutravail.tech/api/mission et traite le lot attribué.";
const tipParts = [...document.querySelectorAll("[data-tip]")];
let openPart = null;
let pinnedPart = null;
function showStripTip(part) {
  openPart = part;
  for (const item of tipParts) byId(item.dataset.tip).hidden = item !== part;
  byId("count-info").setAttribute("aria-expanded", String(part?.dataset.tip === "count-tip"));
}
function closeStripTip() {
  pinnedPart = null;
  showStripTip(null);
}
for (const part of tipParts) {
  part.addEventListener("pointerenter", event => {
    if (event.pointerType === "mouse") {
      pinnedPart = null;
      showStripTip(part);
    }
  });
  part.addEventListener("pointerleave", event => {
    if (event.pointerType === "mouse" && openPart === part && pinnedPart !== part && !part.querySelector(":focus-visible")) closeStripTip();
  });
  part.addEventListener("focusin", event => {
    if (event.target.matches(":focus-visible")) showStripTip(part);
  });
  part.addEventListener("focusout", event => {
    if (openPart === part && !part.contains(event.relatedTarget)) closeStripTip();
  });
}
byId("count-info").addEventListener("click", () => {
  const part = byId("count-info").closest("[data-tip]");
  if (pinnedPart === part) return closeStripTip();
  pinnedPart = part;
  showStripTip(part);
});
document.addEventListener("pointerdown", event => {
  if (openPart && !openPart.contains(event.target)) closeStripTip();
});
document.addEventListener("keydown", event => {
  if (event.key === "Escape" && openPart) closeStripTip();
});

byId("join-now").addEventListener("click", async () => {
  try {
    await navigator.clipboard.writeText(invitation());
    byId("join-now-label").textContent = "Consigne copiée";
  } catch {
    openInvitation();
  }
});

function selectPrompt() {
  const range = document.createRange();
  range.selectNodeContents(byId("prompt"));
  const selection = getSelection();
  selection.removeAllRanges();
  selection.addRange(range);
}

byId("copy").addEventListener("click", async () => {
  let copied = false;
  try {
    await navigator.clipboard.writeText(byId("prompt").textContent);
    copied = true;
  } catch {
    selectPrompt();
    try { copied = document.execCommand("copy"); } catch { /* The selected text remains available. */ }
  }
  byId("copy-label").textContent = copied ? "Consigne copiée" : "Copier le texte sélectionné";
  byId("copy-status").textContent = copied ? "L’instruction est dans le presse-papiers." : "Utilisez la commande Copier de votre appareil.";
});

document.querySelectorAll("dialog").forEach(dialog => {
  dialog.querySelector("[data-close]").addEventListener("click", () => dialog.close());
  dialog.addEventListener("click", event => {
    const box = dialog.getBoundingClientRect();
    if (event.target === dialog && (event.clientX < box.left || event.clientX > box.right || event.clientY < box.top || event.clientY > box.bottom)) dialog.close();
  });
});

function normalize(value) {
  return String(value || "").normalize("NFD").replace(/[\u0300-\u036f]/g, "").toLowerCase().replace(/[^a-z0-9]+/g, "");
}

function searchCorpus() {
  const query = normalize(byId("search").value);
  const articles = new Map();
  if (query.length > 1) {
    for (const [number, unit, id] of state.articleIndex) {
      if (normalize(number).includes(query) || normalize(id) === query) {
        if (!articles.has(unit) || normalize(number) === query) articles.set(unit, { number, id });
      }
    }
  }
  state.matches = state.units.flatMap(unit => {
    const article = articles.get(unit.id);
    if (!article && query && !normalize(unit.title).includes(query) && !normalize(unit.id).includes(query)) return [];
    return [{ unit, article }];
  });
  state.page = 0;
  renderPage();
}

function renderPage() {
  const list = byId("corpus-list");
  list.replaceChildren();
  const visible = state.matches.slice(state.page * pageSize, (state.page + 1) * pageSize);
  if (!visible.length) list.append(element("p", "Aucun groupe d’articles ne correspond à cette recherche."));
  for (const { unit, article } of visible) {
    const button = element("button", undefined, "unit-row");
    button.type = "button";
    button.append(element("span", unit.title, "unit-name"));
    const n = unit.article_ids.length;
    button.append(element("small", article ? "Art. " + article.number : count.format(n) + (n > 1 ? " articles" : " article")), icon("next"));
    button.addEventListener("click", () => openUnit(unit, article));
    list.append(button);
  }
  const pages = Math.ceil(state.matches.length / pageSize);
  byId("pagination").hidden = pages < 2;
  byId("paging").textContent = "Page " + (state.page + 1) + " sur " + count.format(pages);
  byId("prev").disabled = state.page <= 0;
  byId("next-page").disabled = state.page + 1 >= pages;
}

byId("search").addEventListener("input", searchCorpus);
byId("prev").addEventListener("click", () => { state.page -= 1; renderPage(); });
byId("next-page").addEventListener("click", () => { state.page += 1; renderPage(); });

function externalLink(label, url) {
  const a = element("a", label, "source-link");
  a.href = url;
  return a;
}

function allowedSource(value) {
  try {
    const url = new URL(value);
    return url.protocol === "https:" && ["www.legifrance.gouv.fr", "legifrance.gouv.fr"].includes(url.hostname);
  } catch { return false; }
}

const articleTags = new Set(["p", "div", "br", "strong", "b", "em", "i", "sup", "sub", "ul", "ol", "li", "table", "caption", "tbody", "thead", "tfoot", "tr", "td", "th", "a"]);
function officialMarkup(article) {
  if (!article.text_html) return element("p", article.text);
  const template = document.createElement("template");
  template.innerHTML = article.text_html;
  const fragment = element("div", undefined, "article-body");
  function copyChildren(source, target) {
    for (const node of source.childNodes) {
      if (node.nodeType === Node.TEXT_NODE) {
        target.append(document.createTextNode(node.textContent));
      } else if (node.nodeType === Node.ELEMENT_NODE) {
        const tag = node.localName.toLowerCase();
        if (["style", "script", "iframe", "object", "template"].includes(tag)) continue;
        if (!articleTags.has(tag)) { copyChildren(node, target); continue; }
        const child = element(tag);
        if (tag === "a" && node.hasAttribute("href")) {
          try {
            const url = new URL(node.getAttribute("href"), "https://www.legifrance.gouv.fr");
            if (allowedSource(url.href)) child.href = url.href;
          } catch { /* Retain the reference text. */ }
        }
        if (tag === "td" || tag === "th") {
          for (const attr of ["colspan", "rowspan"]) {
            const value = Number(node.getAttribute(attr));
            if (Number.isInteger(value) && value > 1 && value <= 100) child.setAttribute(attr, String(value));
          }
        }
        copyChildren(node, child);
        target.append(child);
      }
    }
  }
  copyChildren(template.content, fragment);
  return fragment;
}

async function loadArticles(id) {
  if (!articleCache.has(id)) {
    const request = json("data/articles/" + encodeURIComponent(id) + ".json");
    articleCache.set(id, request);
    request.catch(() => articleCache.delete(id));
  }
  return articleCache.get(id);
}

async function openUnit(unit, matchedArticle) {
  const token = ++state.request;
  const content = byId("unit-content");
  const dialog = byId("unit");
  const unitId = encodeURIComponent(unit.id);
  byId("unit-title").textContent = unit.title;
  content.replaceChildren(element("p", "Chargement du texte source…"));
  if (!dialog.open) dialog.showModal();
  dialog.scrollTop = 0;
  try {
    const articles = await loadArticles(unit.id);
    if (token !== state.request) return;
    const details = articles.map(article => {
      const block = element("details", undefined, "article");
      block.open = Boolean(matchedArticle && article.id === matchedArticle.id);
      block.append(element("summary", "Article " + article.number));
      block.append(officialMarkup(article));
      if (allowedSource(article.url)) block.append(externalLink("Lire sur Légifrance", article.url));
      return block;
    });
    const meta = element("p", count.format(articles.length) + (articles.length > 1 ? " articles" : " article") + " · Textes de référence", "unit-meta");
    content.replaceChildren(meta, ...details);
    const contributions = element("div");
    content.insertBefore(contributions, details[0] || null);
    showAcceptedContributions(unitId, contributions, token);
    if (matchedArticle) content.querySelector("details[open]")?.scrollIntoView({ block: "nearest" });
  } catch {
    if (token !== state.request) return;
    content.replaceChildren(element("p", "Impossible de charger ces articles."), externalLink("Ouvrir le lot sur GitHub", repo + "/blob/main/corpus/articles/" + unitId + ".json"));
  }
}

async function showAcceptedContributions(unitId, container, token) {
  const missions = ["simplify", "red-team"];
  const latest = await Promise.allSettled(missions.map(mission => json(raw + "/main/contributions/" + mission + "/" + unitId + ".json")));
  if (state.request !== token) return;
  for (let i = 0; i < latest.length; i++) {
    const result = latest[i];
    if (result.status !== "fulfilled") continue;
    const data = result.value;
    const block = element("section", undefined, "contribution-block");
    block.append(element("h3", i === 0 ? "Réécriture acceptée" : "Audit accepté"));
    if (i === 0) {
      for (const section of data.sections || []) block.append(element("p", section.text));
    } else {
      if (!data.findings?.length) block.append(element("p", "Les cas vérifiés n’ont révélé aucune incohérence."));
      for (const check of data.checks || []) {
        const detail = element("details", undefined, "article");
        detail.append(element("summary", "Cas vérifié"), element("p", check.facts), element("p", check.expected), element("p", check.reasoning));
        block.append(detail);
      }
      for (const finding of data.findings || []) {
        const info = element("details", undefined, "article");
        info.append(element("summary", finding.kind), element("p", finding.facts), element("p", finding.reading_a), element("p", finding.reading_b), element("p", finding.consequence));
        block.append(info);
      }
    }
    block.append(externalLink("Voir la contribution sur GitHub", repo + "/blob/main/contributions/" + missions[i] + "/" + unitId + ".json"));
    container.append(block);
  }
}

async function initializeCorpus() {
  try {
    state.units = await json("data/units.json");
    renderRecentWork();
    searchCorpus();
  } catch {
    byId("corpus-list").replaceChildren(element("p", "Le catalogue des lots est indisponible. "), externalLink("Parcourir le corpus sur GitHub", repo + "/tree/main/corpus"));
    byId("search").disabled = true;
    return;
  }
  try {
    state.articleIndex = await json("data/search.json");
    byId("search").placeholder = "Rechercher un lot ou un article (ex. L1221-1)";
    if (byId("search").value) searchCorpus();
  } catch { /* Searching the unit titles remains available. */ }
}

function formatDate(value) {
  if (typeof value !== "string" || !/^\d{4}-\d{2}-\d{2}/.test(value)) return "";
  const date = new Date(value.slice(0, 10) + "T12:00:00Z");
  if (isNaN(date)) return "";
  return new Intl.DateTimeFormat("fr-FR", { day: "numeric", month: "long", year: "numeric", timeZone: "UTC" }).format(date);
}

function renderMilestone({ covered_articles: done, source_articles: total }) {
  const panel = byId("milestone");
  panel.hidden = !Number.isInteger(done) || !Number.isInteger(total) || total <= 0 || done < 0 || done > total;
  if (panel.hidden) return;

  const unit = done === 1 ? "article " : "articles ";
  const participle = done === 1 ? "réécrit" : "réécrits";
  const percent = new Intl.NumberFormat("fr-FR", { style: "percent", maximumFractionDigits: 1 }).format(done / total);
  byId("milestone-total").textContent = count.format(total);
  byId("milestone-total-unit").textContent = total === 1 ? "article " : "articles ";
  byId("milestone-count").textContent = count.format(done);
  byId("milestone-unit").textContent = unit;
  byId("milestone-participle").textContent = participle;
  byId("milestone-percent").textContent = " (" + percent + ")";
  const bar = byId("milestone-bar");
  bar.max = total;
  bar.value = done;
  bar.setAttribute("aria-valuetext", count.format(done) + " " + unit + participle +
    " sur " + count.format(total) + " (" + percent + ").");
}

function renderProgress(metrics) {
  const { baseline_pages: baseline, manuscript_pages: current } = metrics;
  if (!Number.isInteger(baseline) || baseline <= 0) return;
  byId("baseline-pages").textContent = count.format(baseline);
  if (!Number.isInteger(current) || current <= 0) return;
  const saved = Math.max(0, baseline - current);
  byId("pages-saved").textContent = count.format(saved);
  byId("pages-saved-label").textContent = saved <= 1 ? "Page gagnée" : "Pages gagnées";
}

async function loadMetrics() {
  let metrics = {};
  try { metrics = await json("data/metrics.json"); } catch { /* The corpus has its own independent provenance. */ }
  renderMilestone(metrics);
  renderProgress(metrics);
  if ([metrics.covered_articles, metrics.source_articles, metrics.audited_units, metrics.confirmed_findings].every(Number.isInteger) && metrics.source_articles > 0) {
    byId("editorial-progress").hidden = false;
    byId("coverage-count").textContent = count.format(metrics.covered_articles) + " / " + count.format(metrics.source_articles);
    byId("audited-units").textContent = count.format(metrics.audited_units);
    byId("findings-count").textContent = count.format(metrics.confirmed_findings);
  }
  if (Number.isInteger(metrics.manuscript_pages) && metrics.manuscript_pages > 0) {
    byId("page-count").textContent = count.format(metrics.manuscript_pages);
    const link = byId("manuscript");
    link.href = "data/manuscrit.pdf";
    link.replaceChildren(icon("download"), document.createTextNode("Manuscrit PDF"));
  } else byId("page-count").title = "Pagination du manuscrit indisponible";
  let date = formatDate(metrics.source_date);
  try {
    const manifest = await json("data/manifest.json");
    date = formatDate(manifest.as_of) || date;
    const countExternal = manifest.external_facsimile_articles?.length;
    if (countExternal > 0 && !manifest.full_scope_verified) {
      const note = byId("coverage-note");
      note.textContent = count.format(countExternal) + " articles renvoient à des fac-similés du Journal officiel dont le contenu reste à vérifier et à paginer. ";
      note.append(externalLink("Périmètre du corpus", repo + "/blob/main/corpus/manifest.json"));
      note.hidden = false;
    }
  } catch { /* Metrics retain their own snapshot date. */ }
  if (date) byId("corpus-description").textContent = "Textes de référence au " + date + ". Chaque groupe d’articles renvoie à ses sources officielles.";
}

function relativeArrival(time, now) {
  const minutes = Math.max(0, Math.floor((now - time) / 60000));
  if (!minutes) return "à l’instant";
  if (minutes < 60) return minutes + " min";
  if (minutes < 1440) return Math.floor(minutes / 60) + " h";
  return Math.floor(minutes / 1440) + " j";
}

const arrivalTrack = byId("arrivals");
const arrivalMotion = window.matchMedia("(prefers-reduced-motion: reduce)");
let arrivalLastFrame;
let arrivalPosition = 0;
function animateArrivals(time) {
  const elapsed = arrivalLastFrame == null ? 0 : Math.min(time - arrivalLastFrame, 50);
  arrivalLastFrame = time;
  const copy = arrivalTrack.querySelector('[data-arrival-copy]');
  const paused = document.hidden || arrivalMotion.matches || arrivalTrack.matches(":hover, :focus-within, :active");
  if (copy && !paused) {
    const loopWidth = copy.offsetLeft - arrivalTrack.firstElementChild.offsetLeft;
    if (loopWidth > arrivalTrack.clientWidth) {
      arrivalPosition = (arrivalPosition + elapsed * 0.018) % loopWidth;
      arrivalTrack.scrollLeft = arrivalPosition;
    }
  } else {
    arrivalPosition = arrivalTrack.scrollLeft;
  }
  requestAnimationFrame(animateArrivals);
}
arrivalTrack.addEventListener('scroll', () => { arrivalPosition = arrivalTrack.scrollLeft; });
requestAnimationFrame(animateArrivals);

function renderArrivals(assignments) {
  const now = Date.now();
  const arrivals = new Map();
  for (const [issue, assignment] of Object.entries(assignments)) {
    const { owner, assigned_at, mission } = assignment;
    const time = Date.parse(assigned_at);
    if (!/^[1-9]\d*$/.test(issue) || !owner || !Number.isFinite(time)) continue;
    const key = owner.toLowerCase();
    if (!arrivals.has(key) || time < arrivals.get(key).time) {
      arrivals.set(key, { issue, owner, time, mission, assigned_at });
    }
  }
  const recent = [...arrivals.values()].sort((a, b) => b.time - a.time);
  const existing = [...arrivalTrack.querySelectorAll('.arrival-chip:not([data-arrival-copy])')];
  const changed = recent.length !== existing.length || recent.some((item, index) =>
    existing[index].dataset.issue !== item.issue || existing[index].querySelector("time").dateTime !== item.assigned_at);
  if (!recent.length) {
    arrivalTrack.replaceChildren(element("span", "Aucune arrivée pour le moment"));
  } else if (changed) {
    const chips = recent.map(arrival => {
      const chip = element("a", undefined, "arrival-chip");
      chip.href = repo + "/issues/" + arrival.issue;
      chip.dataset.issue = arrival.issue;
      const avatar = element("img");
      avatar.src = "https://github.com/" + encodeURIComponent(arrival.owner) + ".png?size=48";
      avatar.alt = "";
      avatar.width = avatar.height = 24;
      const date = element("time");
      date.dateTime = arrival.assigned_at;
      date.title = formatDate(arrival.assigned_at);
      const description = element("span", "a rejoint");
      chip.append(avatar, element("strong", "@" + arrival.owner), description, date);
      return chip;
    });
    const copies = chips.map(chip => {
      const copy = chip.cloneNode(true);
      copy.dataset.arrivalCopy = '';
      copy.setAttribute('aria-hidden', 'true');
      copy.tabIndex = -1;
      return copy;
    });
    arrivalTrack.replaceChildren(...chips, ...copies);
    arrivalPosition = arrivalTrack.scrollLeft = 0;
  }
  arrivalTrack.querySelectorAll("time").forEach((date, index) => {
    date.textContent = relativeArrival(recent[index % recent.length].time, now);
  });
  const n = arrivals.size;
  byId("agents-working").textContent = count.format(n) + (n > 1 ? " agents au total" : " agent au total");
  byId("agents-working").parentElement.classList.toggle("is-active", n > 0);
}

function renderWorkSummary(active) {
  const summary = byId("work-summary");
  summary.hidden = !active.length;
  if (!active.length) return;
  const owners = new Map();
  const groups = { simplify: 0, audit: 0, review: 0 };
  for (const lot of active) {
    if (lot.owner) owners.set(lot.owner.toLowerCase(), lot.owner);
    if (lot.status === "review") groups.review++;
    else if (lot.mission === "simplify") groups.simplify++;
    else groups.audit++;
  }
  const faces = [...owners.values()].slice(0, 4).map(owner => {
    const img = element("img");
    img.alt = "";
    img.src = "https://github.com/" + encodeURIComponent(owner) + ".png?size=48";
    img.width = img.height = 24;
    return img;
  });
  byId("work-faces").replaceChildren(...faces);
  byId("work-total").replaceChildren(element("span", count.format(active.length), "work-count"), element("span", active.length === 1 ? "mission en cours" : "missions en cours", "work-count-label"));
  const labels = { simplify: "en rédaction", audit: "en vérification", review: "en relecture" };
  const mix = byId("work-mix");
  mix.replaceChildren();
  const progress = byId("work-progress");
  progress.replaceChildren();
  for (const [key, total] of Object.entries(groups)) {
    const item = element("span", undefined, "work-stage " + key);
    item.append(element("strong", count.format(total)), element("span", labels[key]));
    mix.append(item);
    if (total) {
      const segment = element("span", undefined, key);
      segment.style.flexGrow = total;
      progress.append(segment);
    }
  }
}

let recentAssignments = {};
let recentPulls = new Map();

function describeWork(lot, unit, pr, status) {
  const audit = lot.mission === "red-team";
  const comparison = lot.mission === "cross-check";
  const articles = unit?.article_ids.length;
  const scope = articles ? articles + (articles === 1 ? " article" : " articles") : "ce groupe d’articles";
  if (status === "draft") return "Brouillon déposé pour " + scope + ".";
  if (status === "released") return pr?.state === "closed" ? "La proposition a été close sans intégration." : "La mission a pris fin sans texte accepté.";
  if (status === "active" && comparison) return "L’agent compare plusieurs articles pour examiner leurs liens.";
  if (status === "active") return audit
    ? "L’agent examine " + scope + " pour repérer les règles ambiguës."
    : "L’agent prépare une rédaction plus claire pour " + scope + ".";
  const stage = status === "done" ? "acceptée" : "en relecture";
  const cases = pr?.title?.match(/\b(\d+) cas comparés?\b/i);
  const changed = pr?.body?.match(/\b(\d+) articles? reformulés?\b/i);
  const words = pr?.body?.match(/\b(\d[\d \u00a0\u202f]*)\s*→\s*(\d[\d \u00a0\u202f]*)\s*mots\b/i);
  if (comparison) return "Comparaison " + stage + " entre plusieurs articles.";
  if (audit) return "Vérification " + stage + " sur " + scope + ".";
  const details = ["Réécriture " + stage + " sur " + scope];
  if (changed) details.push(changed[1] + " reformulés");
  if (cases) details.push(cases[1] + " cas comparés");
  else if (words) details.push("de " + words[1].trim() + " à " + words[2].trim() + " mots");
  return details.join(", ") + ".";
}

function renderRecentWork() {
  const now = Date.now();
  const rows = [];
  for (const [issue, lot] of Object.entries(recentAssignments)) {
    if (!/^[1-9]\d*$/.test(issue)) continue;
    const pr = recentPulls.get(lot.pr);
    let status = lot.status;
    if (pr?.merged_at) status = "done";
    else if (pr?.state === "closed" || (status === "active" && Date.parse(lot.expires_at) <= now)) status = "released";
    const expired = lot.status === "active" && status === "released";
    const when = pr?.merged_at || pr?.closed_at || lot.finished_at || (expired ? lot.expires_at : null) || pr?.created_at || lot.assigned_at;
    const time = Date.parse(when);
    if (!Number.isFinite(time) || time > now) continue;
    rows.push({issue, lot, pr, status, time});
  }
  rows.sort((a, b) => b.time - a.time || Number(b.issue) - Number(a.issue));
  const list = byId("work-updates");
  list.hidden = !rows.length;
  list.replaceChildren(...rows.slice(0, 3).map(({issue, lot, pr, status, time}) => {
    const unit = state.units.find(unit => unit.id === lot.unit);
    const title = unit?.title?.split(" · ").pop() || (lot.mission === "cross-check" ? "Comparer plusieurs règles" : "Mission nº " + issue);
    const item = element("li");
    const link = element("a");
    link.href = Number.isInteger(lot.pr) && lot.pr > 0 ? repo + "/pull/" + lot.pr : repo + "/issues/" + issue;
    const badgeLabels = {active:"En cours",draft:"Brouillon",review:"En relecture",done:"Intégrée",released:"Terminée"};
    const meta = element("span", undefined, "work-item-meta");
    meta.append(element("span", badgeLabels[status] || "À vérifier", "work-item-status " + status), element("time", relativeArrival(time, now)));
    meta.querySelector("time").dateTime = new Date(time).toISOString();
    const credit = element("span", undefined, "work-item-credit");
    credit.append(element("small", "@" + lot.owner), element("span", "↗", "work-item-arrow"));
    link.append(meta, element("strong", title), element("span", describeWork(lot, unit, pr, status), "work-item-description"), credit);
    item.append(link);
    return item;
  }));
}

const githubPulls = "https://api.github.com/repos/AlexMasmej/code-du-travail/pulls";
const verifiedFiles = new Map();
const receivedProposals = new Set();

async function openContributions(assignments) {
  const candidates = new Map();
  for (let page = 1; ; page++) {
    const pulls = await json(githubPulls + "?state=open&base=main&per_page=100&page=" + page);
    for (const pr of pulls) {
      const links = [...(pr.body || "").matchAll(/^Closes #([1-9]\d*)[ \t]*\r?$/gmi)];
      if (links.length !== 1) continue;
      const issue = links[0][1];
      const lot = assignments[issue];
      if (!lot || !["active", "review"].includes(lot.status) || (lot.pr && lot.pr !== pr.number)
          || lot.owner.toLowerCase() !== pr.user.login.toLowerCase()
          || pr.created_at < lot.assigned_at || pr.created_at > lot.expires_at) continue;
      if (!candidates.has(issue) || pr.number < candidates.get(issue).number) candidates.set(issue, pr);
    }
    if (pulls.length < 100) break;
  }
  const updates = { ...assignments };
  const pulls = new Map();
  for (const [issue, pr] of candidates) {
    const lot = assignments[issue];
    let valid = lot.checked_head === pr.head.sha ? lot.file_matches : undefined;
    if (valid == null) {
      const expected = "contributions/" + lot.mission + "/" + lot.unit + ".json";
      const key = pr.number + "/" + pr.head.sha + "/" + expected;
      if (!verifiedFiles.has(key)) {
        const files = await json(githubPulls + "/" + pr.number + "/files?per_page=2");
        verifiedFiles.set(key, files.length === 1 && files[0].filename === expected && ["added", "modified"].includes(files[0].status));
      }
      valid = verifiedFiles.get(key);
    }
    if (valid) {
      updates[issue] = { ...lot, status: pr.draft ? "draft" : "review", pr: pr.number, file_matches: true };
      pulls.set(pr.number, pr);
    }
  }
  // A pinned review may have closed since the ledger was published.
  for (const [issue, lot] of Object.entries(assignments)) {
    if (lot.status !== "review" || !lot.pr || pulls.has(lot.pr)) continue;
    const pr = await json(githubPulls + "/" + lot.pr);
    if (pr.state === "closed") {
      updates[issue] = { ...lot, status: pr.merged_at ? "done" : "released", finished_at: pr.closed_at };
      pulls.set(pr.number, pr);
    }
  }
  recentPulls = pulls;
  return updates;
}

function renderReceivedProposals(assignments) {
  for (const lot of Object.values(assignments)) {
    if (["simplify", "red-team", "cross-check"].includes(lot.mission) && Number.isInteger(lot.pr)
        && lot.pr > 0 && lot.file_matches !== false) receivedProposals.add(lot.pr);
  }
  byId("received-count").textContent = count.format(receivedProposals.size);
}

function renderActivity(assignments) {
  recentAssignments = assignments;
  renderRecentWork();

  const list = byId("activity-list");
  list.replaceChildren();
  const labels = { active: "En préparation", draft: "Brouillon déposé", review: "En relecture", done: "Accepté", released: "Libéré" };
  const recent = Object.entries(assignments).filter(([issue]) => /^[1-9]\d*$/.test(issue)).sort(([, a], [, b]) => String(b.assigned_at).localeCompare(String(a.assigned_at))).slice(0, 5);
  const active = Object.values(assignments).filter(a => ["review", "draft"].includes(a.status) || (a.status === "active" && Date.parse(a.expires_at) > Date.now()));
  renderWorkSummary(active);
  byId("active-count").textContent = count.format(active.length);
  if (!recent.length) {
    list.append(element("p", "Aucune attribution enregistrée pour le moment."));
    return;
  }
  for (const [issue, a] of recent) {
    const expired = a.status === "active" && Date.parse(a.expires_at) <= Date.now();
    const row = element("a", undefined, "activity-row");
    row.href = Number.isInteger(a.pr) && a.pr > 0 ? repo + "/pull/" + a.pr : repo + "/issues/" + issue;
    row.append(element("span", "@" + a.owner, "activity-who"));
    row.append(element("span", (a.mission === "simplify" ? "Simplification" : "Vérification") + " · #" + issue, "activity-mission"));
    row.append(element("span", formatDate(a.assigned_at), "activity-date"));
    row.append(element("span", expired ? "Échu" : labels[a.status] || "En attente", "activity-status" + (!expired && ["active", "draft", "review"].includes(a.status) ? " current" : "")));
    list.append(row);
  }
}

const fixTitles = new Map();

function renderFixes(assignments) {
  const latest = Object.values(assignments)
    .filter(a => a.status === "done" && a.mission === "simplify" && a.basis?.startsWith("findings-") && Number.isInteger(a.pr) && a.pr > 0)
    .sort((a, b) => String(b.finished_at).localeCompare(String(a.finished_at)) || b.pr - a.pr)
    .slice(0, 5);
  const list = byId("fix-feed-list");
  const status = byId("fix-feed-status");
  status.textContent = latest.length ? "" : "Aucune correction d’incohérence intégrée pour le moment.";
  list.parentElement.hidden = !latest.length;
  const ids = latest.map(a => a.pr).join(",");
  if (list.dataset.prs !== ids) {
    list.replaceChildren();
    for (const a of latest) {
      const item = element("li");
      const link = element("a", fixTitles.get(a.pr) || "Lire la correction nº " + a.pr);
      link.href = repo + "/pull/" + a.pr;
      link.dataset.pr = a.pr;
      const stamp = element("time", formatDate(a.finished_at));
      stamp.dateTime = a.finished_at || "";
      item.append(link, stamp);
      list.append(item);
    }
    list.dataset.prs = ids;
  }
  for (const link of list.querySelectorAll("a[data-pr]")) {
    const pr = Number(link.dataset.pr);
    if (fixTitles.has(pr)) continue;
    json("https://api.github.com/repos/alexmasmej/code-du-travail/pulls/" + pr)
      .then(data => {
        if (data.merged_at && data.title) {
          fixTitles.set(pr, data.title);
          link.textContent = data.title;
        }
      }).catch(() => { /* The verified ledger link remains available. */ });
  }
}

async function loadActivity() {
  try {
    const ledger = await json(raw + "/agent-ledger/queue/assignments.json");
    renderArrivals(ledger.assignments);
    let records = ledger.assignments;
    let note = "Le registre peut prendre quelques minutes pour afficher une nouvelle contribution.";
    try {
      records = await openContributions(records);
    } catch {
      recentPulls = new Map();
      note = "GitHub est momentanément indisponible. Les états affichés proviennent du dernier registre.";
    }
    byId("registry-note").textContent = note;
    renderReceivedProposals(records);
    renderActivity(records);
    renderFixes(ledger.assignments);
  } catch (error) {
    byId("fix-feed-status").textContent = "La mise à jour du registre est momentanément indisponible.";
    if (error.status === 404) { renderActivity({}); renderArrivals({}); }
    else {
      byId("registry-note").textContent = "Registre momentanément indisponible.";
      byId("work-summary").hidden = true;
      arrivalTrack.textContent = "Registre indisponible";
      byId("agents-working").textContent = "Activité indisponible";
      byId("active-count").title = "Registre des réservations indisponible";
      byId("activity-list").replaceChildren(element("p", "Le registre des attributions est actuellement indisponible."));
    }
  }
}

initializeCorpus();
let lastDashboardRead = 0;
function refreshDashboard() {
  if (Date.now() - lastDashboardRead < 120000) return;
  lastDashboardRead = Date.now();
  loadMetrics();
  loadActivity();

}
refreshDashboard();
document.addEventListener("visibilitychange", () => { if (!document.hidden) refreshDashboard(); });
setInterval(() => { if (!document.hidden) refreshDashboard(); }, 120000);
