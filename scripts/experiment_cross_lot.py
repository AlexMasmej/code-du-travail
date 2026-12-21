"""Pinned, unreviewed editorial experiment. Never writes repository or publisher output. Do not treat output as an accepted contribution or use it for publication."""
from pathlib import Path
import sys,json,copy,re,hashlib,collections,subprocess
sys.path.insert(0,str(Path.cwd()/'scripts'))
import measure
from validate_contribution import complete_words
if not __debug__:
    raise SystemExit('Do not run with optimizations; the experimental checks must execute.')
root=Path.cwd().resolve()
BASE='0bcb9d742f14247c3bfe1b81ea930de7df44f6e6'
if len(sys.argv)!=3 or sys.argv[1]!=BASE or subprocess.check_output(['git','rev-parse','HEAD'],text=True).strip()!=BASE:
    raise SystemExit('Run from a detached checkout of the exact pilot base, with BASE and an isolated output directory.')
output=Path(sys.argv[2]).resolve()
if output==root or root in output.parents or output.exists():
    raise SystemExit('Output must be a new directory outside the trusted checkout. This trial is not a publication.')
if subprocess.check_output(['git','status','--porcelain','--untracked-files=all','--','corpus','contributions','scripts'],text=True).strip():
    raise SystemExit('Pilot inputs differ from the pinned base.')
manifest,src=measure.load_corpus(root); initial=measure.get_contributions(root,'simplify',src); edited=copy.deepcopy(initial)
articles={a['number']:a for aa in src.values() for a in aa}; byid={a['id']:a['number'] for aa in src.values() for a in aa}
sections={byid[s['article_ids'][0]]:(u,s) for u,rec in edited.items() for s in rec['sections'] if len(s['article_ids'])==1}
original={n:s['text'] for n,(u,s) in sections.items()}; changes=[]
def label(n):return n[0]+'. '+n[1:]
def norm(t):return ' '.join(t.replace('’',"'").replace('É','E').split())
def names(ns):return ', '.join(map(label,ns))
def edit(n,old,new):
 s=sections[n][1]; assert s['text'].count(old)==1,(n,old);s['text']=s['text'].replace(old,new,1)
def exact(ns,spans,kind,scope,marker):
 # Span equality after typographic normalization only. Explicit anchors ensure the article's original context applies.
 assert len(ns)==len(spans) and len({norm(x) for x in spans})==1,(ns,spans)
 assert len(set(ns))>=2
 assert len({n[0] for n in ns})==1
 anchor=ns[0]; common=f'{kind} — {names(ns)} (chacun dans son champ propre) :\n{spans[0]}'
 if kind.startswith('Alinéas') or kind.startswith('Calcul commun'):
  start=2 if kind.startswith('Alinéas') else 1
  common=f'{kind} — {names(ns)} (les références aux alinéas désignent ceux de l’article consulté) :\n'+'\n'.join(f'Al. {i} : {p}' for i,p in enumerate(spans[0].split('\n'),start))
 edit(anchor,spans[0],common)
 for n,old in zip(ns[1:],spans[1:]):edit(n,old,f'{marker} : texte commun sous {label(anchor)}.')
 changes.append(dict(type='exact',articles=ns,scope=scope,span=spans[0],original_spans=spans,anchor=anchor,locators=marker))
def full(ns,kind,scope):exact(ns,[original[n] for n in ns],kind,scope,'Texte de cet article')
# 1. Recourse: identical source. The two active-voice main variants are the same proposition, but remain excluded from automatic exact-span proof.
rec=['L3142-3','L3142-39','L3142-45','L3142-57','L3142-63','L3142-69','L3142-76']
spans=[next(p for p in original[n].split('\n') if p.startswith('En cas de différend')) for n in rec]
assert len({norm(articles[n]['text'][articles[n]['text'].index('En cas de différend'):].split('A défaut de réponse')[0]) for n in rec})==1
exact(rec,spans,'Recours prud’homal commun','La contestation directe concerne le refus prévu dans le régime de congé propre à chaque article, pas un droit de refus nouveau.','Alinéa de recours prud’homal')
# The identical transitional note is printed once, with all original article numbers. Keep the note's original wording and date.
notes=[articles[n]['note'] for n in rec];assert len(set(notes))==1 and notes[0];anchor=rec[0]
s=sections[anchor][1];s['text']+=f'\nNote d’application commune à {names(rec)} : {notes[0]}'
for n in rec:
 s=sections[n][1];assert not s.get('incorporated_note_ids');s['incorporated_note_ids']=[articles[n]['id']]
 if n!=anchor:s['text']+=f'\nNote d’application : voir la note commune sous {label(anchor)}.'
changes.append(dict(type='note',articles=rec,anchor=anchor,note=notes[0]))
ref=['L3142-45','L3142-51','L3142-63','L3142-69']; spans=['\n'.join(original[n].split('\n')[:2]) for n in ref]
exact(ref,spans,'Motif et procédure de refus communs','Conserver le texte propre à L3142-70 en cas d’urgence ; ne pas étendre le silence vaut accord de L3142-69 aux autres congés.','Alinéas relatifs au refus')
# The eight common numbered rules of two separate leave schemes: same exact 1°–6°, 8°, separate instrument and 7°.
a,b='L3142-117','L3142-129';aa=original[a].split('\n');bb=original[b].split('\n');assert len(aa)==len(bb)==9 and aa[1:7]==bb[1:7] and aa[8]==bb[8]
exact([a,b],['\n'.join(aa[1:7]),'\n'.join(bb[1:7])],'1° à 6° communs','L3142-117 conserve la priorité de l’accord d’entreprise et L3142-129 conserve son accord collectif non qualifié ; le 7° demeure distinct.','1° à 6° (mêmes numéros)')
exact([a,b],[aa[8],bb[8]],'8° commun','Conserve le texte sur maintien du lien et accompagnement le cas échéant dans les deux régimes.','8°')
# 2. Federation of the three parallel European negotiation regimes.
full(['D2352-9','D2362-9','D2372-9'],'Calcul commun de la répartition des sièges syndicaux','Quotient au sein du collège, plus fort reste, égalité départagée par suffrages cumulés au premier tour. Les trois alinéas gardent leur repère.')
full(['D2352-14','D2372-14'],'Première réunion — règle commune','D2362-14 reste distinct : personnes physiques/personnes morales et alinéa 2 de L2362-4 au lieu de L2352-9.')
ns=['D2352-8','D2372-8'];exact(ns,['\n'.join(original[n].split('\n')[1:]) for n in ns],'Alinéas 2 à 4 communs','Le premier alinéa propre à chaque article reste le calcul d’effectif ; D2362-8 et ses salariés assimilés ne sont pas regroupés.','Alinéas 2 à 4 (mêmes numéros)')
ns=['D2352-11','D2372-11'];exact(ns,['\n'.join(original[n].split('\n')[1:]) for n in ns],'Alinéas 2 à 6 communs','Condition d’absence de représentation au premier alinéa conservée ; le renvoi historique R2324-18 et suivants reste inchangé, sans correction implicite.','Alinéas 2 à 6 (mêmes numéros)')
# Exact 1°, preserve local 2° (different entity types) and election type.
ns=['D2362-12','D2372-12'];exact(ns,[original[n].split('\n')[1] for n in ns],'1° commun','Condition d’attribution d’un siège supplémentaire et 2° propres à chaque texte.','1°')
# 3. Conventions d’insertion : mêmes règles d’exécution, de bilan et de retrait,
# mais bénéficiaires, destinataires et procédures locales demeurent distincts.
ns=['R5132-3','R5132-10-8','R5132-13','R5132-29']; rows={n:original[n].split('\n') for n in ns}
assert all(len(row)==10 for row in rows.values())
exact(ns,[row[1] for row in rows.values()],'Avenants annuels — règle commune','La convention pluriannuelle reste celle propre à chaque dispositif.','Alinéa 2')
exact(ns[:3],[rows[n][3] for n in ns[:3]],'Alinéa introductif du bilan commun','R5132-29 conserve son alinéa introductif actuel et le destinataire ainsi que les populations restent distincts.','Présentation du bilan')
exact(ns,[row[4] for row in rows.values()],'1° commun du bilan','Le destinataire et la population concernés par le bilan restent définis dans l’alinéa 3 de chacun des articles.','1°')
exact(ns,['\n'.join(row[6:8]) for row in rows.values()],'3° à 4° communs du bilan','Le 2° est conservé séparément, notamment l’emploi pénitentiaire dans R5132-3 et R5132-29.','3° à 4° (mêmes numéros)')
exact(ns[:3],[rows[n][8] for n in ns[:3]],'5° commun du bilan','R5132-29 conserve le 5° accepté sur main.','5°')
exact(ns,[row[9] for row in rows.values()],'6° commun du bilan','Les résultats restent propres aux personnes sorties de chaque structure.','6°')
ns=['R5132-4','R5132-10-9','R5132-15'];full(ns,'Contrôle de la convention — règle commune','Le préfet et l’employeur dans le champ propre à chaque convention ; R5132-35 conserve explicitement les ateliers et chantiers.')
ns=['R5132-5','R5132-10-10','R5132-16','R5132-32'];full(ns,'Résiliation pour non-respect de la convention — règle commune','Conserve lettre recommandée, délai minimal d’un mois pour observations, et faculté de demander le reversement. Ne pas confondre avec la résiliation obligatoire pour fausses déclarations ou détournement.')
# Parametric rule: the only difference is the exact cited procedure. Expose it next to each article, not in an annex.
ns=['R5132-6','R5132-10-11','R5132-26','R5132-43']; targets=['R5132-5','R5132-10-10','R5132-16','R5132-32'];tmpl=original[ns[0]].replace(label(targets[0]),'[procédure propre]')
for n,t in zip(ns,targets): assert original[n].replace(label(t),'[procédure propre]')==tmpl
anchor=ns[0]; common=f'Retrait obligatoire — règle commune à {names(ns)} :\n'+tmpl.replace('[procédure propre]','l’article de procédure indiqué ci-dessous pour chaque dispositif')+'\n'+f'Pour {label(anchor)}, article de procédure : {label(targets[0])}.'
edit(anchor,original[anchor],common)
for n,t in zip(ns[1:],targets[1:]):edit(n,original[n],f'Retrait obligatoire : règle commune sous {label(anchor)}. Article de procédure : {label(t)}.')
changes.append(dict(type='parameter',articles=ns,anchor=anchor,template=tmpl,parameters=dict(zip(ns,targets)),original_spans=[original[n] for n in ns]))
# Count ALL preserved notes and inserted locators; unchanged files are not credited.
units={sections[n][0] for ch in changes for n in ch['articles']}; counts=[]
for u in sorted(units):
 notes={a['id']:a['note'] for a in src[u] if a.get('note')};counts.append([u,complete_words(initial[u],notes),complete_words(edited[u],notes)])
print('counts',counts,flush=True)
a=sum(x[1] for x in counts);b=sum(x[2] for x in counts)
print('net',a,b,a-b,'articles',len({n for ch in changes for n in ch['articles']}),'lots',len(units),flush=True)
# Record incoming and outgoing references, even across lots. Use complete corpus and integrated drafts, not only pilot.
refs=lambda t:set(re.findall(r'\b[LRD]\.?\s*\d{3,4}(?:-\d+)+',t))
key=lambda r:re.sub(r'[.\s]','',r)
selected={n for ch in changes for n in ch['articles']}; incoming=collections.defaultdict(set); out=collections.defaultdict(set)
full_draft={i:s['text'] for rec in initial.values() for s in rec['sections'] for i in s['article_ids']}
for aa in src.values():
 for x in aa:
  n=x['number'];t=x['text']+' '+x.get('note','')+' '+full_draft.get(x['id'],'');rr={key(y) for y in refs(t)}
  for y in rr&selected:incoming[y].add(n)
  if n in selected:out[n].update(rr)
out={n:sorted(rr) for n,rr in out.items()}
report={'base':sys.argv[1],'counts':counts,'words_before':a,'words_after':b,'articles':sorted(selected),'changes':changes,'incoming':{n:sorted(incoming[n]) for n in selected},'outgoing':out,'proposed_texts':{n:sections[n][1]['text'] for n in selected},'source_versions':{n:{'id':articles[n]['id'],'date':articles[n]['valid_from'],'lot':sections[n][0]} for n in selected}}
output.mkdir(exist_ok=False,parents=True);(output/'crosslot-trial.json').write_text(json.dumps(report,ensure_ascii=False,indent=2))
# Same complete source, layout, fonts, notes, margins; render full manuscript, not extrapolated pages.
base=measure.render_pdf(output/'base.pdf',src,initial,manifest['as_of'],not manifest['full_scope_verified']);trial=measure.render_pdf(output/'trial.pdf',src,edited,manifest['as_of'],not manifest['full_scope_verified']);print('full pages and lines',base,trial,flush=True)
report.update(base_pages=base[0],trial_pages=trial[0]);(output/'crosslot-trial.json').write_text(json.dumps(report,ensure_ascii=False,indent=2))
