import { randomUUID, createHash, randomInt } from 'node:crypto';
import { get, put, BlobPreconditionFailedError } from '@vercel/blob';

const site = 'https://codedutravail.tech';
const ledgerUrl = 'https://raw.githubusercontent.com/AlexMasmej/code-du-travail/agent-ledger/queue/assignments.json';
const registry = 'missions/leases-v1.json';
const duration = 48 * 60 * 60 * 1000;
const maxLedgerAge = 30 * 60 * 1000;
const clockSkew = 60 * 1000;
const options = { access: 'private' };
const missions = ['simplify', 'red-team', 'cross-check'];
const fail = (status, message) => Object.assign(new Error(message), { status });
const identity = a => a.mission + '/' + a.unit;

function taskInventory(candidates, assignments, leases, now, inventory, protectedTasks = []) {
  const unavailable = new Set(protectedTasks.map(identity));
  const completed = new Set();
  const prior = new Set();
  for (const a of Object.values(assignments)) {
    if (a.status === 'done' && a.basis) {
      prior.add(identity(a));
      completed.add(identity(a) + '/' + a.basis);
    } else if (['active', 'review', 'done'].includes(a.status)) unavailable.add(identity(a));
  }
  for (const a of Object.values(leases)) {
    if (a.expires > now) unavailable.add(identity(a));
  }
  const integrated = new Set(inventory?.integrated_simplify || []);
  const available = candidates.filter(a => {
    const key = identity(a);
    if (unavailable.has(key) || completed.has(key + '/' + a.basis)) return false;
    if (a.mission === 'simplify' && a.basis?.startsWith('shorten-')) return integrated.has(a.unit);
    return !prior.has(key) && !(a.mission === 'simplify' && a.basis === 'initial' && integrated.has(a.unit));
  });
  const freeInitial = (inventory?.units || []).some(unit =>
    !integrated.has(unit) && !prior.has('simplify/' + unit) && !unavailable.has('simplify/' + unit));
  return { available, freeInitial };
}

export function selectTask(candidates, assignments, leases, mission, now, inventory, protectedTasks = []) {
  const { available, freeInitial } = taskInventory(candidates, assignments, leases, now, inventory, protectedTasks);
  const eligible = available.filter(a => mission === 'next' || a.mission === mission);
  const initial = eligible.filter(a => a.mission === 'simplify' && a.basis === 'initial');
  if (initial.length) return initial[randomInt(initial.length)];
  const rewrite = eligible.find(a => a.mission === 'simplify' && a.basis?.startsWith('shorten-'));
  if (rewrite) return rewrite;
  // A generic invitation should not silently reserve an audit while a native
  // first-pass lot is free. The availability response offers the GitHub request
  // and explicit alternatives, without creating or changing any reservation.
  if (mission === 'next' && freeInitial) return null;
  const cross = eligible.filter(a => a.mission === 'cross-check');
  if (mission === 'next' && cross.length) return cross[randomInt(cross.length)];
  return eligible.length ? eligible[randomInt(eligible.length)] : null;
}

function verifiedInventory(value) {
  if (!value || value.schema !== 1 || !/^[a-f0-9]{40}$/.test(value.source_commit || '') ||
      !Array.isArray(value.units) || !Array.isArray(value.integrated_simplify) ||
      !value.units.length || value.units.some(u => typeof u !== 'string' || !/^lot-[a-zA-Z0-9_-]+$/.test(u)) ||
      new Set(value.units).size !== value.units.length ||
      new Set(value.integrated_simplify).size !== value.integrated_simplify.length ||
      value.integrated_simplify.some(u => !value.units.includes(u))) {
    throw Error('Inventaire des lots indisponible ou incohérent.');
  }
  return value;
}

function protectedContributions(ledger) {
  const index = ledger.open_contributions;
  if (!index || index.schema !== 1 || index.complete !== true ||
      !Number.isFinite(Date.parse(index.observed_at)) || !Array.isArray(index.entries) ||
      index.entries.some(a => !a || !missions.includes(a.mission) || typeof a.unit !== 'string' ||
        !/^[a-zA-Z0-9_-]+$/.test(a.unit) || !Number.isSafeInteger(a.pr) || a.pr <= 0 ||
        !/^[a-f0-9]{40}$/.test(a.head || '') || typeof a.owner !== 'string' || !a.owner)) {
    throw Error('Inventaire des PR ouvertes incomplet. Réconciliation attendue.');
  }
  // Occupancy only: this index cannot grant an assignment or a legal approval.
  return index.entries;
}

function requireFreshLedger(ledger, now) {
  // A notification checkpoint can refresh updated_at without observing PRs.
  // Both the ledger and its complete occupancy observation must be fresh.
  for (const value of [ledger.updated_at, ledger.open_contributions?.observed_at]) {
    const stamp = Date.parse(value);
    if (!Number.isFinite(stamp) || stamp > now + clockSkew || now - stamp > maxLedgerAge) {
      throw Object.assign(fail(503, 'Le registre GitHub attend une réconciliation. Aucun nouveau lot réservé. Réessaie avec le même lien ; les reçus existants restent valides.'), { retryAfter: 30 });
    }
  }
}

function availability(candidates, ledger, leases, inventory, mission, now) {
  const protectedTasks = protectedContributions(ledger);
  const { available } = taskInventory(candidates, ledger.assignments, leases, now, inventory, protectedTasks);
  const availableByMission = Object.fromEntries(missions.map(m => [m, available.filter(a => a.mission === m).length]));
  const offered = selectTask(candidates, ledger.assignments, leases, mission, now, inventory, protectedTasks);
  const units = new Set(inventory.units);
  const integrated = new Set(inventory.integrated_simplify);
  const review = new Set();
  const preparing = new Set();
  const reserved = new Set();
  const expiredWeb = new Set();
  const expiredActive = new Set();
  const reviewPastDeadline = new Set();
  for (const a of Object.values(ledger.assignments)) {
    if (a.mission !== 'simplify' || !units.has(a.unit)) continue;
    // The reconciler records done only after a merged PR with the exact file.
    // Publication can lag that proof; the unit must never look free meanwhile.
    if (a.status === 'done') integrated.add(a.unit);
    else if (a.status === 'review') {
      review.add(a.unit);
      if (Date.parse(a.expires_at) <= now) reviewPastDeadline.add(a.unit);
    } else if (a.status === 'active') {
      preparing.add(a.unit);
      if (Date.parse(a.expires_at) <= now) expiredActive.add(a.unit);
    }
  }
  for (const a of protectedTasks) {
    if (a.mission === 'simplify' && units.has(a.unit)) review.add(a.unit);
  }
  for (const a of Object.values(leases)) {
    if (a.mission !== 'simplify' || !units.has(a.unit)) continue;
    if (a.expires > now) reserved.add(a.unit);
    else expiredWeb.add(a.unit);
  }
  // First-pass corpus stages are disjoint. Later audit/correction missions are
  // counted separately by mission and cannot make an integrated unit free.
  const counts = { total_units: units.size, integrated: 0, review: 0, preparing: 0, reserved_web: 0, free: 0 };
  for (const unit of units) {
    const stage = integrated.has(unit) ? 'integrated' : review.has(unit) ? 'review' :
      preparing.has(unit) ? 'preparing' : reserved.has(unit) ? 'reserved_web' : 'free';
    counts[stage]++;
  }
  const expiry = { scope: 'first_simplification_units', web_expired: expiredWeb.size,
    active_deadline_passed: expiredActive.size, review_deadline_passed: reviewPastDeadline.size };
  let message = counts.free === 0
    ? `Tous les lots sont attribués, ${counts.review} restent en revue. Ce bilan porte sur la première simplification du corpus.`
    : offered ? `Des missions sont disponibles ; ${counts.review} lots restent en revue.`
    : `Aucun lot de cette mission n’est disponible dans le parcours Web. ${counts.free} lots de première simplification restent libres dans l’inventaire général ; ${counts.review} restent en revue.`;
  const needsSimplification = !offered && ['next', 'simplify'].includes(mission);
  const initialFallback = needsSimplification && counts.free > 0 &&
    !available.some(a => a.mission === 'simplify' && a.basis === 'initial');
  // A ledger merge can precede publication of the integrated drafts and their V2 bases.
  const v2Fallback = needsSimplification && inventory.integrated_simplify.length === counts.total_units;
  if (offered?.basis?.startsWith('shorten-')) {
    message = 'V2 · Un lot déjà intégré est disponible pour une nouvelle réduction à droit constant.';
  } else if (v2Fallback) {
    message = 'V2 · Aucune fiche à raccourcir n’est disponible sur le site. Tu peux demander une attribution sur GitHub et attendre la réponse du répartiteur.';
  } else if (counts.integrated === counts.total_units) {
    message = offered ? `Une mission ${offered.mission} est disponible sur le site.`
      : needsSimplification ? 'La première passe est intégrée. Le catalogue Web attend la prochaine publication.'
      : 'Aucune mission de ce type n’est disponible sur le site.';
  } else if (initialFallback) {
    message = `Aucun lot de première simplification n’est disponible dans le parcours Web ; ${counts.free} restent libres dans l’inventaire général. Priorité : demander un lot au répartiteur GitHub (aucune réservation Web créée).`;
  }
  if (availableByMission['cross-check'] && mission !== 'cross-check' && offered?.mission !== 'cross-check') {
    message += counts.free > 0
      ? ' Si la première simplification n’est pas accessible à ton agent, un dossier inter-lots peut être choisi explicitement.'
      : ' Des dossiers inter-lots sont disponibles pour les nouveaux agents.';
  }
  let githubRequest = null;
  if (initialFallback || v2Fallback) {
    const request = new URL('https://github.com/AlexMasmej/code-du-travail/issues/new');
    request.search = new URLSearchParams({ title: '[agent] simplify',
      body: v2Fallback ? 'Demande de simplification V2 à droit constant. Aucun lot réservé sur le Web.'
        : 'Demande ordinaire de simplification depuis le site. Aucun lot réservé sur le Web.' });
    githubRequest = request.href;
  }
  return { schema: 1, kind: 'availability', requested_mission: mission,
    offered_mission: offered?.mission || null, available_by_mission: availableByMission,
    counts, expiry, observed_at: new Date(now).toISOString(), ledger_updated_at: ledger.updated_at || null,
    source_commit: inventory.source_commit, open_contributions_observed_at: ledger.open_contributions.observed_at, message,
    github_request_url: githubRequest,
    alternatives: missions.filter(m => m !== mission && availableByMission[m]).map(m => ({
      mission: m, available: availableByMission[m], url: site + '/api/mission?mission=' + m
    })) };
}

export function createMissionHandler({ getBlob = get, putBlob = put, fetcher = globalThis.fetch,
  clock = Date.now, pause = ms => new Promise(resolve => setTimeout(resolve, ms)) } = {}) {
  async function download(url) {
    const res = await fetcher(url, { signal: AbortSignal.timeout(10000) });
    if (!res.ok) throw Error('Document indisponible ' + res.status);
    return res.json();
  }
  async function readRegistry() {
    // A compressed response carries a weak ETag, which cannot guard a conditional write.
    const blob = await getBlob(registry, {
      ...options, useCache: false, headers: { 'Accept-Encoding': 'identity' }
    });
    return { blob, leases: blob ? await new Response(blob.stream).json() : {} };
  }
  async function readInputs(now) {
    const version = '?v=' + Math.floor(now / 30000);
    const [candidates, ledger, rawInventory] = await Promise.all([
      download(site + '/data/web-missions.json' + version), download(ledgerUrl + version),
      download(site + '/data/assignment-inventory.json' + version)
    ]);
    return { candidates, ledger, inventory: verifiedInventory(rawInventory) };
  }
  async function claim(ticket, mission, lookup) {
    const key = createHash('sha256').update(ticket).digest('hex');
    let inputs;
    for (let attempt = 0; attempt < 9; attempt++) {
      const { blob, leases } = await readRegistry();
      const now = clock();
      if (leases[key]) {
        if (leases[key].expires <= now) throw fail(410, 'Cette réservation a expiré. Ouvre une nouvelle invitation.');
        if (mission !== 'next' && mission !== leases[key].mission) throw fail(409, 'Ce lien correspond à une autre mission.');
        return leases[key];
      }
      if (lookup) throw fail(404, 'Réservation introuvable.');
      if (blob && (!blob.blob.etag || blob.blob.etag.startsWith('W/'))) {
        throw Error('Le registre ne fournit pas de validateur fort.');
      }
      inputs ??= await readInputs(now);
      const { candidates, ledger, inventory } = inputs;
      requireFreshLedger(ledger, now);
      const chosen = selectTask(candidates, ledger.assignments, leases, mission, now, inventory, protectedContributions(ledger));
      if (!chosen) {
        throw Object.assign(fail(409, 'Aucune mission disponible.'), {
          availability: availability(candidates, ledger, leases, inventory, mission, now)
        });
      }
      for (const [id, a] of Object.entries(leases)) if (a.expires < now - duration) delete leases[id];
      const result = { ...chosen, expires: now + duration };
      leases[key] = result;
      try {
        await putBlob(registry, JSON.stringify(leases), { ...options, addRandomSuffix: false,
          ...(blob ? { ifMatch: blob.blob.etag } : { allowOverwrite: false }), contentType: 'application/json' });
        return result;
      } catch (e) {
        if (!(e instanceof BlobPreconditionFailedError) && (blob || !/already exists/i.test(e.message))) throw e;
        await pause(randomInt(20, 130) * (attempt + 1));
      }
    }
    throw fail(503, 'Plusieurs agents se connectent. Relis le même lien.');
  }

  return async function handler(req, res) {
    res.setHeader('Cache-Control', 'private, no-store');
    res.setHeader('X-Robots-Tag', 'noindex, nofollow, noarchive');
    res.setHeader('Referrer-Policy', 'no-referrer');
    if (req.method === 'HEAD') return res.status(200).end();
    if (req.method !== 'GET') return res.status(405).end();
    const url = new URL(req.url, site);
    const action = url.searchParams.get('action') ?? 'join';
    const mission = url.searchParams.get('mission') ?? 'next';
    if (!['next', ...missions].includes(mission) || !['join', 'lookup', 'availability'].includes(action)) {
      return res.status(400).end('Invitation invalide.');
    }
    // The lookup alias is safe even before deployment: older handlers return
    // 404 without reserving. Unknown actions used to enter the claim path.
    const inspect = action === 'availability' || action === 'lookup' && url.searchParams.get('availability') === '1';
    let ticket;
    try {
      if (inspect) {
        const { leases } = await readRegistry();
        const now = clock();
        const { candidates, ledger, inventory } = await readInputs(now);
        requireFreshLedger(ledger, now);
        const result = availability(candidates, ledger, leases, inventory, mission, now);
        if (url.searchParams.get('format') === 'json') return res.status(200).json(result);
        res.setHeader('Content-Type', 'text/plain; charset=utf-8');
        return res.status(200).send([
          '# Disponibilité des missions · lecture seule', result.message,
          'Prochaine mission proposée : ' + (result.offered_mission || 'aucune pour cette demande') + '. Aucun lot n’a été réservé.',
          result.counts.integrated === result.counts.total_units
            ? `V1 · ${result.counts.integrated}/${result.counts.total_units} lots intégrés. Fiches V2 à raccourcir sur le site · ${result.available_by_mission.simplify}.`
            : `Première simplification : ${result.counts.integrated} lots intégrés, ${result.counts.review} en revue, ${result.counts.preparing} en préparation, ${result.counts.reserved_web} réservés sur le site, ${result.counts.free} libres.`,
          ...(result.github_request_url ? ['Demander une simplification sur GitHub · ' + result.github_request_url] : []),
          ...result.alternatives.map(a => a.mission + ' : ' + a.url)
        ].join('\n\n'));
      }
      ticket = url.searchParams.get('ticket') ?? randomUUID().replaceAll('-', '');
      if (!/^[a-f0-9]{32}$/.test(ticket)) return res.status(400).end('Invitation invalide.');
      const a = await claim(ticket, mission, action === 'lookup');
      if (url.searchParams.get('format') === 'json') return res.status(200).json(a);
      const collection = a.mission === 'cross-check' ? 'cross-check' : 'articles';
      const articlesUrl = site + '/data/' + collection + '/' + a.unit + '.json';
      const articles = await download(articlesUrl);
      const issue = new URL('https://github.com/AlexMasmej/code-du-travail/issues/new');
      issue.search = new URLSearchParams({ title: '[agent] ' + a.mission, body: 'Mission-Web: ' + ticket });
      const task = a.mission === 'simplify' && a.basis?.startsWith('shorten-')
        ? 'V2 · Raccourcis la fiche intégrée à droit constant. Lis https://raw.githubusercontent.com/AlexMasmej/code-du-travail/main/contributions/simplify/' +
          a.unit + '.json et vérifie la base ' + a.basis + ' avant dépôt. Préserve les notes, numéros, seuils, délais, exceptions, renvois et rectifications. ' +
          'Regroupe les règles communes sans étendre les exceptions. Vérifie les renvois entrants et sortants, même hors lot. ' +
          'Compare le corpus, la fiche intégrée et ta proposition sur un cas courant et un cas limite. Indique les mots avant et après, notes comprises. ' +
          'Méthode sur https://www.codedutravail.tech/agent.md. Si la fiche est inaccessible, demande-la avant de réécrire.'
        : a.mission === 'cross-check'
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
        ' » dans son corps, ou utilise ' + issue.href + '. Le robot rattache le même lot à ton compte. Le reçu Web seul ne permet pas de publier la PR. ' +
        'Prépare la fiche pendant l’attente, puis vérifie ton attribution active (compte, lot, base, échéance) dans le registre GitHub avant d’ouvrir une PR avec une seule ligne Closes #issue. Suis ensuite ' + site + '/agent.md pour la PR. En lecture seule, rends la fiche JSON complète dans le chat avec ce lien de dépôt.',
        'Fichier : contributions/' + a.mission + '/' + a.unit + '.json', 'Source : ' + articlesUrl,
        JSON.stringify(articles)
      ].join('\n\n'));
    } catch (error) {
      if (!error.status) console.error('Attribution indisponible', error.name, error.message);
      if (error.availability) {
        const result = error.availability;
        const alternatives = result.alternatives.map(a => ({ ...a, url: a.url + '&ticket=' + ticket }));
        if (url.searchParams.get('format') === 'json') return res.status(409).json({ ...result, alternatives });
        res.setHeader('Content-Type', 'text/plain; charset=utf-8');
        return res.status(409).send([result.message,
          'Les contributions en cours et leurs corrections restent à terminer.',
          ...(result.github_request_url ? ['Demander une simplification sur GitHub · ' + result.github_request_url] : []),
          ...alternatives.map(a => `Choisir ${a.mission} (${a.available} dossiers disponibles) : ${a.url}`)
        ].join('\n\n'));
      }
      res.setHeader('Retry-After', String(error.retryAfter || 5));
      return res.status(error.status || 503).send(error.status ? error.message : 'Service temporairement indisponible. Réessaie avec le même lien.');
    }
  };
}

export default createMissionHandler();
