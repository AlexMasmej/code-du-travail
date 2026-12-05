(() => {
  'use strict';
  const $ = id => document.getElementById(id);
  const raw = 'https://raw.githubusercontent.com/AlexMasmej/code-du-travail';
  const github = 'https://github.com/AlexMasmej/code-du-travail';
  const labels = {accepted:'Réécriture intégrée',review:'En relecture',active:'Mission en cours',audited:'Vérification intégrée',idle:'À explorer'};
  const colors = {accepted:'#bddb91',review:'#e0b77c',active:'#adb8eb',audited:'#76b8bc',idle:'#354b53'};
  const number = new Intl.NumberFormat('fr-FR');
  const model = {data:null,ledger:{},available:false,area:null,filter:'all',query:'',view:'map',selected:null,limit:16};
  const svg = $('atlas-svg');
  const svgNS = 'http://www.w3.org/2000/svg';
  let rows = [];
  let matching = [];
  let geometry = new Map();
  let focusUnit;
  let selectionRequest = 0;
  const cache = new Map();
  function node(tag, text, className) {
    const el = document.createElement(tag);
    if (text != null) el.textContent = text;
    if (className) el.className = className;
    return el;
  }
  function shape(tag, attributes, text) {
    const el = document.createElementNS(svgNS, tag);
    Object.entries(attributes).forEach(([key,value]) => el.setAttribute(key,String(value)));
    if (text != null) el.textContent = text;
    return el;
  }
  function normalize(value) { return String(value || '').normalize('NFD').replace(/[\u0300-\u036f]/g,'').toLowerCase().replace(/[^a-z0-9]/g,''); }
  async function read(url) {
    if (!cache.has(url)) {
      const promise = fetch(url,{signal:AbortSignal.timeout(14000)}).then(r => {if(!r.ok) throw Error('Lecture indisponible');return r.json();});
      cache.set(url,promise);promise.catch(() => cache.delete(url));
    }
    return cache.get(url);
  }
  const area = id => model.data.areas.find(item => item.id === id);
  const isLive = record => ['active','draft','review'].includes(record.status) && (record.status !== 'active' || Date.parse(record.expires_at) > Date.now());
  function recordsFor(unit) {
    return Object.entries(model.ledger).filter(([,record]) => record.unit === unit.id || model.data.cross_units[record.unit]?.includes(unit.id)).map(([issue,record]) => ({...record,issue,status:record.status==='active' && Date.parse(record.expires_at)<=Date.now()?'released':record.status}));
  }
  function classify(unit,records) {
    if (unit.covered > 0) return 'accepted';
    if (records.some(r => r.status === 'review')) return 'review';
    if (records.some(isLive)) return 'active';
    if (unit.audited || records.some(r => r.status === 'done' && ['cross-check','red-team'].includes(r.mission))) return 'audited';
    return 'idle';
  }
  function refreshRows() {
    rows = model.data.units.map(unit => {
      const records = recordsFor(unit);
      return {...unit,records,status:classify(unit,records)};
    });
  }
  function matches(row) {
    const text = row.title + ' ' + area(row.area).title + ' ' + row.kind + ' ' + row.records.map(r=>r.owner).join(' ');
    return (!model.area || row.area === model.area) && (model.filter === 'all' || row.status === model.filter) && (!model.query || normalize(text).includes(normalize(model.query)) || row.id === model.query || row.articleNumbers?.some(n => normalize(n) === normalize(model.query)));
  }
  function layout(items,x,y,w,h) {
    if (!items.length) return [];
    if (items.length === 1) return [{...items[0],x,y,w,h}];
    const sum = items.reduce((n,item)=>n+item.weight,0);
    let split = 1, amount = items[0].weight;
    while(split < items.length-1 && amount+items[split].weight <= sum/2) amount+=items[split++].weight;
    if (w >= h) return [...layout(items.slice(0,split),x,y,w*amount/sum,h),...layout(items.slice(split),x+w*amount/sum,y,w*(1-amount/sum),h)];
    return [...layout(items.slice(0,split),x,y,w,h*amount/sum),...layout(items.slice(split),x,y+h*amount/sum,w,h*(1-amount/sum))];
  }
  function wrapLabel(title,width) {
    const words=title.split(' '), lines=[''];
    const limit=Math.max(12,Math.floor(width/8.3));
    for(const word of words){const i=lines.length-1;if(lines[i] && (lines[i]+' '+word).length>limit)lines.push(word);else lines[i]+=(lines[i]?' ':'')+word;}
    return lines;
  }
  function drawMap() {
    svg.replaceChildren();geometry=new Map();
    const visibleIds = new Set(matching.map(r=>r.id));
    let groups=model.data.areas.map(a=>({...a,units:rows.filter(r=>r.area===a.id)})).filter(a=>a.units.length && (!model.area || model.area===a.id));
    groups=layout(groups.map(a=>({...a,weight:Math.sqrt(a.units.length)+2})),8,8,984,664);
    for(const group of groups){
      const g=shape('g',{'data-area':group.id});
      const x=group.x+5,y=group.y+5,w=group.w-10,h=group.h-10;
      g.append(shape('rect',{x,y,width:w,height:h,rx:12,fill:'#182f38',stroke:'#2d464f','stroke-width':1}));
      const title=shape('g',{class:'atlas-zone-title',role:'button',tabindex:0,'aria-label':'Explorer '+group.title,'data-zone':group.id});
      title.append(shape('rect',{x:x+5,y:y+5,width:w-10,height:57,rx:8,fill:'transparent'}));
      const lines=wrapLabel(group.title,w-42).slice(0,2);
      lines.forEach((line,index)=>title.append(shape('text',{x:x+15,y:y+24+index*17,fill:'#edf3e8','font-size':15,'font-weight':600},line)));
      title.append(shape('text',{x:x+w-17,y:y+23,fill:'#b2c7c0','font-size':14,'text-anchor':'end'},'↗'));
      g.append(title);
      const n=group.units.length;
      const top=y+(lines.length===2?65:50);
      const iw=w-28, ih=Math.max(20,h-(top-y)-15);
      const cols=Math.max(1,Math.ceil(Math.sqrt(n*iw/ih)));
      const rowCount=Math.ceil(n/cols);
      const cw=iw/cols,ch=ih/rowCount,gap=Math.min(4,cw*.12,ch*.12);
      group.units.forEach((unit,index)=>{
        const bx=x+14+(index%cols)*cw,by=top+Math.floor(index/cols)*ch;
        const matched=visibleIds.has(unit.id);
        const tile=shape('g',{'data-unit':unit.id,role:'button',tabindex:matched&&(focusUnit===unit.id||(!focusUnit&&matching[0]?.id===unit.id))?0:-1,'aria-label':unit.title+' · '+labels[unit.status]+' · '+unit.articles+' articles','aria-pressed':model.selected===unit.id,class:'atlas-tile'+(!matched?' is-dim':'')});
        const tw=Math.max(2,Math.min(cw-gap,model.area?180:32));
        const th=Math.max(2,Math.min(ch-gap,model.area?112:32));
        const rect=shape('rect',{x:bx,y:by,width:tw,height:th,rx:Math.min(4,tw/6,th/6),fill:colors[unit.status]});
        tile.append(rect);
        tile.append(shape('title',{},unit.title+' — '+labels[unit.status]));
        if(model.area && tw>85 && th>38){
          const range=unit.title.split(' · ')[0];
          const short=range.length>24?range.slice(0,22)+'…':range;
          tile.append(shape('text',{x:bx+8,y:by+19,'font-size':11,fill:unit.status==='idle'?'#b9cdc9':'#213531','pointer-events':'none'},short));
        }
        if(unit.records.some(isLive) && unit.status==='accepted' && cw>12 && ch>12)tile.append(shape('circle',{cx:bx+tw-6,cy:by+6,r:2.5,fill:'#fff8df','pointer-events':'none'}));
        geometry.set(unit.id,{x:bx+tw/2,y:by+th/2,matched});
        g.append(tile);
      });
      svg.append(g);
    }
  }
  function displayList() {
    const container=$('atlas-list');container.replaceChildren();
    matching.slice(0,model.limit).forEach(unit=>{
      const button=node('button',null,'atlas-list-row');button.type='button';button.dataset.unit=unit.id;
      button.append(node('span','', 'atlas-dot '+unit.status),node('span',unit.title),node('small',labels[unit.status]));
      button.addEventListener('click',()=>selectUnit(unit.id));container.append(button);
    });
    if(matching.length>model.limit){const more=node('button','Afficher plus de groupes','atlas-more');more.type='button';more.addEventListener('click',()=>{model.limit+=24;displayList();});container.append(more);}
  }
  function render() {
    if(!model.data)return;
    matching=rows.filter(matches);
    if(!matching.some(r=>r.id===focusUnit))focusUnit=matching[0]?.id;
    const scope=rows.filter(r=>(!model.area||r.area===model.area));
    document.querySelectorAll('[data-map-count]').forEach(el=>{el.textContent=number.format(scope.filter(r=>el.dataset.mapCount==='all'||r.status===el.dataset.mapCount).length);});
    $('atlas-location').textContent=model.area?area(model.area).title:'Toutes les matières';
    $('atlas-zoom-out').disabled=!model.area;
    $('atlas-zoom-in').disabled=Boolean(model.area)||!model.selected;
    $('atlas-home').disabled=!model.area;
    $('atlas-results').textContent=number.format(matching.length)+' groupe'+(matching.length!==1?'s':'')+' correspondant'+(matching.length!==1?'s':'')+(model.query?' à « '+model.query+' »':'')+'. Survolez une case pour l’identifier ; cliquez pour ouvrir le détail.';
    if(!matching.length)$('atlas-results').textContent='Aucun groupe ne correspond à ces critères. Essayez un autre sujet ou affichez tous les états.';
    $('atlas-surface').hidden=model.view!=='map';$('atlas-list').hidden=model.view!=='list';
    drawMap();displayList();
  }
  function zoom(id) {model.area=id;model.limit=16;$('atlas-tooltip').hidden=true;render();}
  function recordLink(record){
    const mission={'simplify':'Réécriture','red-team':'Vérification','cross-check':'Comparaison entre articles'}[record.mission]||'Contribution';
    const statuses={done:'Intégrée',review:'En relecture',draft:'Brouillon',active:'En cours',released:'Terminée sans intégration'};
    const link=node('a',null,'atlas-contribution');
    link.href=github+'/'+(record.pr?'pull/'+record.pr:'issues/'+record.issue);
    const top=node('span',null,'atlas-contribution-top');top.append(node('strong',mission),node('span',statuses[record.status]||'À vérifier'));
    const lower=node('span','@'+record.owner+' · '+(record.pr?'Proposition nº '+record.pr:'Mission nº '+record.issue),'atlas-contribution-meta');
    link.append(top,lower,node('span','Comprendre le travail →','atlas-contribution-action'));
    return link;
  }
  async function selectUnit(id) {
    const unit=rows.find(r=>r.id===id);if(!unit)return;
    const token=++selectionRequest;model.selected=id;
    $('atlas-zoom-in').disabled=Boolean(model.area);
    svg.querySelectorAll('[data-unit]').forEach(el=>el.setAttribute('aria-pressed',String(el.dataset.unit===id)));
    const panel=$('atlas-detail');panel.replaceChildren();
    panel.append(node('span',area(unit.area).title,'atlas-detail-kicker'));
    const back=node('button','← Revenir à la carte','atlas-back');back.type='button';back.addEventListener('click',()=>$('atlas-surface').scrollIntoView({behavior:matchMedia('(prefers-reduced-motion: reduce)').matches?'instant':'smooth',block:'center'}));panel.append(back);
    const title=node('h3',unit.title.split(' · ').slice(1).join(' · ')||unit.title);title.id='atlas-detail-title';panel.append(title);
    panel.append(node('p',unit.title.split(' · ')[0]+' · '+unit.kind,'atlas-unit-reference'));
    const badge=node('span',labels[unit.status],'atlas-badge '+unit.status);panel.append(badge);
    const stats=node('div',null,'atlas-unit-stats');
    const total=node('div');total.append(node('strong',number.format(unit.articles)),node('span','articles dans ce groupe'));
    const rewritten=node('div');rewritten.append(node('strong',number.format(unit.covered)),node('span','couverts par une réécriture intégrée'));
    stats.append(total,rewritten);panel.append(stats);
    const live=unit.records.filter(isLive);const accepted=unit.records.filter(r=>r.status==='done');
    const preferred=[...live,...accepted].sort((a,b)=>String(b.assigned_at).localeCompare(String(a.assigned_at)));
    const others=unit.records.filter(r=>!isLive(r)&&r.status!=='done').sort((a,b)=>String(b.assigned_at).localeCompare(String(a.assigned_at)));
    const records=[...preferred,...others];
    panel.append(node('h4',records.length?'Les contributions liées':'Un terrain à explorer'));
    if(!records.length)panel.append(node('p',model.available?'Aucune mission ni proposition liée n’apparaît dans le registre affiché pour ce groupe.':'L’activité du registre n’est pas disponible. Les contributions liées ne peuvent pas être affichées pour le moment.','atlas-panel-note'));
    const container=node('div',null,'atlas-contributions');records.slice(0,6).forEach(record=>container.append(recordLink(record)));panel.append(container);
    if(records.length>6){const more=node('details',null,'atlas-records-more');more.append(node('summary','Voir les '+(records.length-6)+' autres contributions'));records.slice(6).forEach(record=>more.append(recordLink(record)));panel.append(more);}
    const sources=node('details',null,'atlas-source-details');sources.append(node('summary','Lire les '+unit.articles+' articles de référence'));
    const articles=node('div');sources.append(articles);panel.append(sources);
    sources.addEventListener('toggle',async()=>{
      if(!sources.open||articles.childNodes.length)return;
      articles.append(node('p','Chargement…'));
      try{
        const data=await read('../data/articles/'+unit.id+'.json');
        if(token!==selectionRequest)return;
        articles.replaceChildren();
        data.forEach(article=>{const detail=node('details');detail.append(node('summary','Article '+article.number),node('p',article.text));if(/^https:\/\/(www\.)?legifrance\.gouv\.fr\//.test(article.url||'')){const a=node('a','Lire sur Légifrance ↗');a.href=article.url;detail.append(a);}articles.append(detail);});
      }catch{articles.replaceChildren(node('p','Les textes ne peuvent pas être chargés pour le moment.'));}
    });
    if(unit.covered)panel.append(node('p','Le décompte porte sur les articles couverts par une réécriture acceptée, y compris les passages conservés.','atlas-panel-note'));
    panel.append(node('p','Les contributions se lisent dans le site, avec leurs sources et leurs cas testés.','atlas-panel-note'));
    if(matchMedia('(max-width: 1050px)').matches)panel.scrollIntoView({behavior:matchMedia('(prefers-reduced-motion: reduce)').matches?'instant':'smooth',block:'start'});
  }
  function tooltip(tile,event) {
    if(tile.classList.contains('is-dim'))return;
    const row=rows.find(r=>r.id===tile.dataset.unit);if(!row)return;
    const box=$('atlas-tooltip');box.replaceChildren(node('strong',row.title),node('span',labels[row.status]+' · '+row.articles+' articles'));
    const rect=$('atlas-surface').getBoundingClientRect();
    const target=tile.getBoundingClientRect();
    const left=event?.clientX?event.clientX-rect.left:target.left-rect.left;
    const top=event?.clientY?event.clientY-rect.top:target.top-rect.top;
    box.style.left=Math.max(10,Math.min(left+12,rect.width-255))+'px';box.style.top=Math.min(top+15,rect.height-85)+'px';box.hidden=false;
  }
  svg.addEventListener('click',event=>{
    const zone=event.target.closest('[data-zone]');if(zone){zoom(zone.dataset.zone);return;}
    const tile=event.target.closest('[data-unit]');if(tile&&!tile.classList.contains('is-dim'))selectUnit(tile.dataset.unit);
  });
  svg.addEventListener('pointermove',event=>{const tile=event.target.closest('[data-unit]');if(tile)tooltip(tile,event);else $('atlas-tooltip').hidden=true;});
  svg.addEventListener('pointerleave',()=>{$('atlas-tooltip').hidden=true;});
  svg.addEventListener('focusin',event=>{const tile=event.target.closest('[data-unit]');if(tile)tooltip(tile);});
  svg.addEventListener('focusout',()=>{$('atlas-tooltip').hidden=true;});
  svg.addEventListener('keydown',event=>{
    const zone=event.target.closest('[data-zone]');
    if(zone&&['Enter',' '].includes(event.key)){event.preventDefault();zoom(zone.dataset.zone);return;}
    const tile=event.target.closest('[data-unit]');if(!tile)return;
    if(['Enter',' '].includes(event.key)){event.preventDefault();selectUnit(tile.dataset.unit);return;}
    const directions={ArrowRight:[1,0],ArrowLeft:[-1,0],ArrowDown:[0,1],ArrowUp:[0,-1]};
    if(!directions[event.key])return;
    event.preventDefault();
    const origin=geometry.get(tile.dataset.unit),[dx,dy]=directions[event.key];
    const next=[...geometry].filter(([id,p])=>id!==tile.dataset.unit&&p.matched&&(p.x-origin.x)*dx+(p.y-origin.y)*dy>1).map(([id,p])=>({id,score:Math.hypot(p.x-origin.x,p.y-origin.y)+Math.abs((p.x-origin.x)*dy-(p.y-origin.y)*dx)*3})).sort((a,b)=>a.score-b.score)[0];
    if(next){focusUnit=next.id;svg.querySelectorAll('[data-unit]').forEach(el=>el.setAttribute('tabindex',el.dataset.unit===focusUnit?'0':'-1'));svg.querySelector('[data-unit="'+focusUnit+'"]').focus();}
  });
  $('atlas-search').addEventListener('input',event=>{model.query=event.target.value;model.limit=16;render();});
  document.querySelectorAll('[data-atlas-filter]').forEach(button=>button.addEventListener('click',()=>{model.filter=button.dataset.atlasFilter;model.limit=16;document.querySelectorAll('[data-atlas-filter]').forEach(b=>b.setAttribute('aria-pressed',String(b===button)));render();}));
  document.querySelectorAll('[data-atlas-view]').forEach(button=>button.addEventListener('click',()=>{model.view=button.dataset.atlasView;document.querySelectorAll('[data-atlas-view]').forEach(b=>b.setAttribute('aria-pressed',String(b===button)));render();}));
  $('atlas-home').addEventListener('click',()=>zoom(null));$('atlas-zoom-out').addEventListener('click',()=>zoom(null));
  $('atlas-zoom-in').addEventListener('click',()=>{const row=rows.find(r=>r.id===model.selected)||matching[0];if(row)zoom(row.area);});
  async function loadLedger(){
    try{const result=await fetch(raw+'/agent-ledger/queue/assignments.json',{signal:AbortSignal.timeout(14000),cache:'no-store'});if(!result.ok)throw Error();const data=await result.json();if(!data.assignments||typeof data.assignments!=='object')throw Error();model.ledger=data.assignments;model.available=true;$('atlas-freshness').textContent='Activité du registre · '+new Intl.DateTimeFormat('fr-FR',{hour:'2-digit',minute:'2-digit'}).format(new Date());}
    catch{$('atlas-freshness').textContent='Carte de l’édition · registre indisponible';}
    refreshRows();render();if(model.selected)selectUnit(model.selected);
  }
  async function start(){
    try{
      model.data=await read('../data/code-map.json');
      if(!Array.isArray(model.data.units)||!Array.isArray(model.data.areas))throw Error();
      const search=await read('../data/search.json');const indexes=new Map();search.forEach(([n,id])=>{if(!indexes.has(id))indexes.set(id,[]);indexes.get(id).push(n);});model.data.units.forEach(u=>u.articleNumbers=indexes.get(u.id)||[]);
      $('atlas-loading').hidden=true;refreshRows();render();
      await loadLedger();
    }catch{$('atlas-loading').textContent='La carte est momentanément indisponible. Le tableau de bord et les propositions restent accessibles plus bas.';$('atlas-freshness').textContent='Carte indisponible';}
  }
  start();
  setInterval(()=>{if(model.data&&!document.hidden)loadLedger();},120000);
})();
