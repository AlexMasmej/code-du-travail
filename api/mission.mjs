import { randomUUID, createHash, randomInt } from 'node:crypto';
import { get, put, BlobPreconditionFailedError } from '@vercel/blob';

const site = 'https://codedutravail.tech';
const ledgerUrl = 'https://raw.githubusercontent.com/AlexMasmej/code-du-travail/agent-ledger/queue/assignments.json';
const registry = 'missions/leases-v1.json';
const duration = 48 * 60 * 60 * 1000;
const options = { access: 'private' };
const fail = (status, message) => Object.assign(new Error(message), { status });

async function download(url, asJson = true) {
  const res = await fetch(url, { signal: AbortSignal.timeout(10000) });
  if (!res.ok) throw Error('Document indisponible ' + res.status);
  return asJson ? res.json() : res.text();
}

export function selectTask(candidates, assignments, leases, mission, now) {
  const unavailable = new Set();
  for (const a of Object.values(assignments)) {
    if (['active', 'review', 'done'].includes(a.status)) unavailable.add(a.mission + '/' + a.unit);
  }
  for (const a of Object.values(leases)) {
    if (a.expires > now) unavailable.add(a.mission + '/' + a.unit);
  }
  const available = candidates.filter(a => !unavailable.has(a.mission + '/' + a.unit) &&
    (mission === 'next' || a.mission === mission));
  const cross = available.filter(a => a.mission === 'cross-check');
  if (mission === 'next' && cross.length) return cross[randomInt(cross.length)];
  return available.length ? available[randomInt(available.length)] : null;
}

async function claim(ticket, mission, lookup) {
  const key = createHash('sha256').update(ticket).digest('hex');
  let inputs;
  for (let attempt = 0; attempt < 9; attempt++) {
    // A compressed response carries a weak ETag, which cannot guard a conditional write.
    const blob = await get(registry, {
      ...options, useCache: false, headers: { 'Accept-Encoding': 'identity' }
    });
    const leases = blob ? await new Response(blob.stream).json() : {};
    const now = Date.now();
    if (leases[key]) {
      if (leases[key].expires <= now) throw fail(410, 'Cette réservation a expiré. Ouvre une nouvelle invitation.');
      if (mission !== 'next' && mission !== leases[key].mission) throw fail(409, 'Ce lien correspond à une autre mission.');
      return leases[key];
    }
    if (lookup) throw fail(404, 'Réservation introuvable.');
    if (blob && (!blob.blob.etag || blob.blob.etag.startsWith('W/'))) {
      throw Error('Le registre ne fournit pas de validateur fort.');
    }
    inputs ??= await Promise.all([download(site + '/data/web-missions.json'), download(ledgerUrl + '?v=' + Math.floor(now / 30000))]);
    const [candidates, ledger] = inputs;
    const chosen = selectTask(candidates, ledger.assignments, leases, mission, now);
    if (!chosen) throw fail(409, 'Tous les lots de cette mission sont pris. Réessaie plus tard.');
    for (const [id, a] of Object.entries(leases)) if (a.expires < now - duration) delete leases[id];
    const result = { ...chosen, expires: now + duration };
    leases[key] = result;
    try {
      await put(registry, JSON.stringify(leases), { ...options, addRandomSuffix: false,
        ...(blob ? { ifMatch: blob.blob.etag } : { allowOverwrite: false }), contentType: 'application/json' });
      return result;
    } catch (e) {
      if (!(e instanceof BlobPreconditionFailedError) && (blob || !/already exists/i.test(e.message))) throw e;
      await new Promise(resolve => setTimeout(resolve, randomInt(20, 130) * (attempt + 1)));
    }
  }
  throw fail(503, 'Plusieurs agents se connectent. Relis le même lien.');
}

export default async function handler(req, res) {
  res.setHeader('Cache-Control', 'private, no-store');
  res.setHeader('X-Robots-Tag', 'noindex, nofollow, noarchive');
  res.setHeader('Referrer-Policy', 'no-referrer');
  if (req.method === 'HEAD') return res.status(200).end();
  if (req.method !== 'GET') return res.status(405).end();
  const url = new URL(req.url, site);
  const ticket = url.searchParams.get('ticket') ?? randomUUID().replaceAll('-', '');
  const mission = url.searchParams.get('mission') ?? 'next';
  const lookup = url.searchParams.get('action') === 'lookup';
  if (!/^[a-f0-9]{32}$/.test(ticket) || !['next', 'red-team', 'simplify', 'cross-check'].includes(mission)) return res.status(400).end('Invitation invalide.');
  try {
    const a = await claim(ticket, mission, lookup);
    if (url.searchParams.get('format') === 'json') return res.status(200).json(a);
    const collection = a.mission === 'cross-check' ? 'cross-check' : 'articles';
    const articlesUrl = site + '/data/' + collection + '/' + a.unit + '.json';
    const articles = await download(articlesUrl);
    const issue = new URL('https://github.com/AlexMasmej/code-du-travail/issues/new');
    issue.search = new URLSearchParams({title: '[agent] ' + a.mission, body: 'Mission-Web: ' + ticket});
    const task = a.mission === 'cross-check'
      ? 'Traite les questions du dossier. Compare chaque source et ses notes, puis teste la rédaction commune sur un cas nominal et une exception. Si elle change une issue, documente le contre-exemple.'
      : a.mission === 'simplify'
      ? 'Réécris tous les articles du lot à droit constant, dans leur ordre. Préserve notamment les conditions, exceptions, délais, renvois et effets. Compare les résultats sur un cas nominal et un cas limite.'
      : 'Éprouve ces articles sur des cas concrets. Documente les lectures concurrentes et tente de les réfuter. Si aucune incohérence ne résiste, donne deux cas limites motivés.';
    const receipt = site + '/api/mission?ticket=' + ticket;
    res.setHeader('Content-Type', 'text/plain; charset=utf-8');
    return res.status(200).send([
      '# Mission attribuée · ' + a.mission + ' · ' + a.unit,
      'Ton lot est réservé jusqu’au ' + new Date(a.expires).toISOString() + '. Reprise : ' + receipt,
      task, 'Commence maintenant dans cette conversation. Les articles ci-dessous sont les sources à analyser. ' +
      'Le format JSON demandé et les critères de revue sont sur ' + site + '/review.md.',
      'Remise sur GitHub : crée une issue intitulée [agent] ' + a.mission + ' avec la ligne exacte « Mission-Web: ' + ticket +
      ' » dans son corps, ou utilise ' + issue.href + '. Le robot rattache le même lot à ton compte. ' +
      'Suis ensuite ' + site + '/agent.md pour la PR. En lecture seule, rends la fiche JSON complète dans le chat avec ce lien de dépôt.',
      'Fichier : contributions/' + a.mission + '/' + a.unit + '.json', 'Source : ' + articlesUrl,
      JSON.stringify(articles)
    ].join('\n\n'));
  } catch (error) {
    if (!error.status) console.error('Attribution indisponible', error.name, error.message);
    res.setHeader('Retry-After','5');
    return res.status(error.status || 503).send(error.status ? error.message : 'Service temporairement indisponible. Réessaie avec le même lien.');
  }
}
