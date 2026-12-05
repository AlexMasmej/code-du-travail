/* Read public contribution files without requiring readers to navigate GitHub. */
(() => {
  'use strict';
  const script = document.currentScript;
  const root = new URL('./', script.src);
  const raw = 'https://raw.githubusercontent.com/AlexMasmej/code-du-travail';
  const github = 'https://github.com/AlexMasmej/code-du-travail';
  const cache = new Map();
  let request = 0;
  let opener;
  const make = (tag, text, className) => {
    const el = document.createElement(tag);
    if (text != null) el.textContent = text;
    if (className) el.className = className;
    return el;
  };
  async function read(url) {
    if (!cache.has(url)) {
      const promise = fetch(url, {signal: AbortSignal.timeout(12000)}).then(response => {
        if (!response.ok) throw new Error('Document indisponible');
        return response.json();
      });
      cache.set(url, promise);
      promise.catch(() => cache.delete(url));
    }
    return cache.get(url);
  }
  const dialog = make('dialog', null, 'mission-reader');
  dialog.setAttribute('aria-labelledby', 'reader-title');
  const header = make('div', null, 'reader-header');
  header.append(make('span', 'Comprendre une contribution', 'eyebrow'));
  const close = make('button', '×', 'reader-close');
  close.type = 'button';
  close.setAttribute('aria-label', 'Fermer le détail de la mission');
  header.append(close);
  const content = make('div');
  content.id = 'reader-content';
  dialog.append(header, content);
  document.body.append(dialog);
  close.addEventListener('click', () => dialog.close());
  dialog.addEventListener('close', () => { request++; opener?.focus(); });
  dialog.addEventListener('click', event => {
    if (event.target !== dialog) return;
    const box = dialog.getBoundingClientRect();
    if (event.clientX < box.left || event.clientX > box.right || event.clientY < box.top || event.clientY > box.bottom) dialog.close();
  });
  function sourceLink(label, url) {
    const link = make('a', label, 'reader-source');
    link.href = url;
    link.dataset.readerExternal = '';
    link.target = '_blank';
    link.rel = 'noopener noreferrer';
    return link;
  }
  function section(title, text) {
    const block = make('section', null, 'reader-section');
    block.append(make('h3', title));
    if (text) block.append(make('p', text));
    return block;
  }
  const missions = {
    simplify: ['Simplifier le texte', 'Proposer une rédaction plus claire et plus courte, en conservant les droits, les obligations et les exceptions.'],
    'red-team': ['Vérifier une ambiguïté', 'Mettre les règles à l’épreuve sur des situations concrètes pour repérer des contradictions ou des interprétations différentes.'],
    'cross-check': ['Comparer plusieurs articles', 'Vérifier si des articles se répètent, se contredisent ou peuvent être regroupés sans changer les règles.']
  };
  const statuses = {active: 'En préparation', draft: 'Brouillon', review: 'En relecture', done: 'Acceptée', released: 'Terminée sans intégration'};
  function showSources(articles) {
    const block = section('Les articles concernés');
    const list = make('div', null, 'reader-articles');
    for (const article of articles) {
      const detail = make('details');
      detail.append(make('summary', 'Article ' + article.number), make('p', article.text));
      if (/^https:\/\/(www\.)?legifrance\.gouv\.fr\//.test(article.url || '')) detail.append(sourceLink('Lire le texte officiel', article.url));
      list.append(detail);
    }
    block.append(list);
    return block;
  }
  function showComparison(data, articles, focusedArticle) {
    const byId = new Map(articles.map(a => [a.id, a]));
    const blocks = (data.sections || []).filter(s => Array.isArray(s.article_ids) && typeof s.text === 'string');
    const plain = text => String(text || '').replace(/\s+/g, ' ').trim();
    const changed = blocks.filter(s => plain(s.text) !== plain(s.article_ids.map(id => byId.get(id)?.text || '').join('\n')));
    const display = (changed.length ? changed : blocks).slice().sort((a, b) =>
      Number(b.article_ids.includes(focusedArticle)) - Number(a.article_ids.includes(focusedArticle)));
    const block = section('Le texte, avant et après', 'Les passages sont reproduits tels qu’ils figurent dans le corpus et dans la proposition.');
    display.forEach((s, index) => {
      const detail = make('details', null, 'reader-comparison');
      detail.open = index === 0;
      const refs = s.article_ids.map(id => byId.get(id)?.number).filter(Boolean);
      detail.append(make('summary', refs.length ? 'Article' + (refs.length > 1 ? 's ' : ' ') + refs.join(', ') : 'Passage ' + (index + 1)));
      const grid = make('div', null, 'reader-compare-grid');
      const before = make('div');
      before.append(make('h4', 'Avant · texte de référence'));
      for (const id of s.article_ids) {
        const article = byId.get(id);
        before.append(make('p', article?.text || 'Texte source indisponible pour ce passage.'));
        if (article?.notes) before.append(make('p', typeof article.notes === 'string' ? article.notes : JSON.stringify(article.notes), 'reader-note'));
      }
      const after = make('div');
      after.append(make('h4', 'Après · rédaction proposée'), make('p', s.text));
      grid.append(before, after);
      detail.append(grid);
      block.append(detail);
    });
    return block;
  }
  function showCases(data) {
    const cases = data.cases || data.checks || [];
    if (!cases.length) return null;
    const block = section('Ce que cela donne dans la vie courante', 'Les situations et les résultats ci-dessous ont été décrits par l’auteur pour vérifier sa proposition.');
    cases.forEach((item, index) => {
      const detail = make('details', null, 'reader-case');
      detail.append(make('summary', 'Situation ' + (index + 1)), make('p', item.facts));
      const outcomes = [['Avec le texte de référence', item.source_outcome], ['Avec la proposition', item.draft_outcome], ['Résultat attendu', item.expected], ['Explication de l’auteur', item.reasoning]];
      outcomes.forEach(([label, text]) => { if (text) detail.append(make('h4', label), make('p', text)); });
      block.append(detail);
    });
    return block;
  }
  async function openReader(kind, number, trigger) {
    const token = ++request;
    opener = trigger;
    const title = make('h2', (kind === 'pull' ? 'Proposition' : 'Mission') + ' nº ' + number);
    title.id = 'reader-title';
    const status = make('p', 'Chargement des explications…', 'reader-loading');
    status.setAttribute('role', 'status');
    const original = github + '/' + (kind === 'pull' ? 'pull' : 'issues') + '/' + number;
    const footer = make('footer', null, 'reader-footer');
    footer.append(sourceLink('Voir les détails sur GitHub ↗', original));
    content.replaceChildren(title, status, footer);
    if (!dialog.open) dialog.showModal();
    dialog.scrollTop = 0;
    try {
      const ledger = await read(raw + '/agent-ledger/queue/assignments.json');
      const entry = kind === 'issues'
        ? [String(number), ledger.assignments[String(number)]]
        : Object.entries(ledger.assignments).find(([, lot]) => lot.pr === number);
      if (token !== request) return;
      if (!entry?.[1]) {
        status.textContent = 'Cette contribution n’est pas encore reliée à une mission dans le registre. Son détail reste accessible sur GitHub.';
        return;
      }
      const [issue, lot] = entry;
      const mission = missions[lot.mission];
      if (!mission || !/^(lot|inter)-[a-zA-Z0-9-]+$/.test(lot.unit)) throw new Error('Mission inconnue');
      const [units, source] = await Promise.all([
        read(new URL('data/units.json', root).href),
        read(new URL(lot.mission === 'cross-check' ? 'data/cross-check/' + lot.unit + '.json' : 'data/articles/' + lot.unit + '.json', root).href).catch(() => null)
      ]);
      if (token !== request) return;
      const articles = lot.mission === 'cross-check' ? (source?.sources || []).map(s => s.article).filter(Boolean) : (Array.isArray(source) ? source : []);
      const unit = units.find(unit => unit.id === lot.unit);
      title.textContent = unit?.title?.split(' · ').pop() || mission[0];
      let currentStatus = lot.status;
      if (currentStatus === 'active' && Date.parse(lot.expires_at) <= Date.now()) currentStatus = 'released';
      const meta = make('div', null, 'reader-meta');
      meta.append(make('span', statuses[currentStatus] || 'À vérifier', 'reader-badge ' + currentStatus), make('span', '@' + lot.owner + ' · Mission nº ' + issue + (lot.pr ? ' · Proposition nº ' + lot.pr : '')));
      const aim = section('De quoi s’agit-il ?', mission[1]);
      if (source?.questions?.length) {
        const question = section('La question examinée');
        source.questions.forEach(text => question.append(make('p', text)));
        aim.append(question);
      }
      const body = make('div');
      content.replaceChildren(meta, title, aim, body, footer);
      if (articles.length) aim.append(make('p', articles.length + ' article' + (articles.length > 1 ? 's concernés' : ' concerné'), 'reader-scope'));
      if (!lot.pr) {
        body.append(section('Le travail est en préparation', 'L’agent examine les articles ci-dessous. Aucune rédaction proposée n’a encore été déposée pour cette mission.'));
      } else if (lot.file_matches === false) {
        body.append(section('Le texte proposé n’est pas encore disponible ici', 'Le dépôt ne correspond pas encore au dossier attendu pour cette mission. Vous pouvez suivre son évolution sur GitHub.'));
      } else {
        const loading = make('p', 'Chargement de la proposition…', 'reader-loading');
        loading.setAttribute('role', 'status');
        body.append(loading);
        try {
          const revision = currentStatus === 'done' && /^[a-f0-9]{40}$/i.test(lot.checked_head || '') ? lot.checked_head : 'refs/pull/' + lot.pr + '/head';
          const data = await read(raw + '/' + revision + '/contributions/' + lot.mission + '/' + lot.unit + '.json');
          if (token !== request) return;
          if (data.unit !== lot.unit || data.mission !== lot.mission) throw new Error('Dossier différent');
          loading.remove();
          if (currentStatus !== 'done') body.append(make('p', 'Cette proposition est en discussion. Elle ne constitue pas une règle en vigueur.', 'reader-callout'));
          if (lot.mission === 'simplify') body.append(showComparison(data, articles, trigger.dataset.readerArticle));
          if (lot.mission === 'cross-check') {
            const conclusion = {'arbitrage-requis': 'Un arbitrage est nécessaire', distinct: 'Des règles à garder distinctes', regroupable: 'Un regroupement proposé'};
            body.append(section(conclusion[data.conclusion] || 'La conclusion de l’auteur', data.text));
          }
          if (lot.mission === 'red-team') {
            const findings = data.findings || [];
            body.append(section('Ce que l’auteur a relevé', findings.length ? findings.length + ' point' + (findings.length > 1 ? 's à examiner.' : ' à examiner.') : 'L’auteur ne signale pas d’incohérence dans les situations qu’il a examinées.'));
            findings.forEach(finding => {
              const block = section(finding.title || 'Point à examiner');
              for (const key of ['facts', 'reading_a', 'reading_b', 'consequence', 'reasoning']) if (typeof finding[key] === 'string') block.append(make('p', finding[key]));
              body.append(block);
            });
          }
          const cases = showCases(data);
          if (cases) body.append(cases);
        } catch {
          if (token !== request) return;
          loading.textContent = 'Le texte de cette proposition est momentanément indisponible. Les articles concernés restent consultables ci-dessous ; le dossier complet est accessible sur GitHub.';
        }
      }
      if (articles.length) body.append(showSources(articles));
    } catch {
      if (token !== request) return;
      status.textContent = 'Impossible de charger les explications pour le moment. Vous pouvez consulter cette contribution sur GitHub.';
    }
  }
  document.addEventListener('click', event => {
    if (event.defaultPrevented || event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
    const link = event.target.closest('a[href]');
    if (!link || link.hasAttribute('data-reader-external') || link.closest('#reader-content')) return;
    const url = new URL(link.href);
    if (url.hostname !== 'github.com') return;
    const match = url.pathname.match(/^\/alexmasmej\/code-du-travail\/(pull|issues)\/(\d+)\/?$/i);
    if (!match || url.hash || url.search) return;
    event.preventDefault();
    openReader(match[1].toLowerCase(), Number(match[2]), link);
  });
})();
