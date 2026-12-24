#!/usr/bin/env python3
"""Inventory of cross-lot common-rule leads. Read-only; never authorizes or edits a fiche."""
import argparse
import collections
import difflib
import hashlib
import json
import re
import subprocess
from pathlib import Path

from measure import ROOT, get_contributions, load_corpus
from validate_contribution import words

ARTICLE_REF = re.compile(r"\b([LRD])\.?\s*(\d{3,4}(?:\s*-\s*\d+)+)\b")
TOKEN = re.compile(r"\w+(?:[-’']\w+)*|[^\w\s]", re.UNICODE)


def normalize(text):
    return ' '.join(text.replace('’', "'").replace('‑', '-').split())


def matches(text):
    return [m.group(1) + re.sub(r'\s+', '', m.group(2)) for m in ARTICLE_REF.finditer(text)]


def spans(text):
    """Use complete sections and complete printed paragraphs, not partial sentence fragments."""
    lines = [normalize(line) for line in text.splitlines() if line.strip()]
    result = set(lines)
    result.add(' '.join(lines))
    # Numbered clauses are usually individual lines. Consecutive clauses are candidates too.
    for i in range(len(lines)):
        for size in (2, 3, 4):
            if i + size <= len(lines):
                result.add(' '.join(lines[i:i + size]))
    return sorted(result)


def digest(text):
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def inventory(source, rewrites, *, min_words=30, flagged=(), limit=100):
    """Find exact, reference-parameterized, and near-duplicate article candidates.

    Groups are leads, not a proof of legal equivalence. Estimates overlap and are
    deliberately not totaled. Source-note and draft digests identify the evidence.
    """
    if min_words < 15 or limit < 1:
        raise ValueError('min_words >= 15; limit >= 1')
    meta, text, original_source, exact, param = {}, {}, {}, collections.defaultdict(list), collections.defaultdict(list)
    outgoing, incoming = {}, collections.defaultdict(set)
    # Include every source and every integrated section in the reference inventory,
    # even where a multi-article section cannot safely yield a candidate.
    articles = {a['id']: (u, a) for u, aa in source.items() for a in aa}
    for ref, (unit, a) in articles.items():
        rr = set(matches(a['text'] + '\n' + a.get('note', '')))
        outgoing[ref] = rr
    for u, record in rewrites.items():
        for section in record['sections']:
            ids = section['article_ids']
            refs = set(matches(section['text']))
            for i in ids:
                outgoing[i].update(refs)
            if len(ids) != 1:
                continue
            ref = ids[0]; a = articles[ref][1]
            if ref in flagged or a.get('requires_facsimile') or not section['text'].strip():
                continue
            number = a['number']; s = normalize(section['text'])
            meta[ref] = dict(article_id=ref, number=number, lot=u, valid_from=a.get('valid_from'), path=a.get('path', []),
                             draft_sha256=digest(section['text']), source_sha256=digest(a['text']),
                             note_sha256=digest(a.get('note','')), note_incorporated=ref in section.get('incorporated_note_ids', []))
            text[ref] = s; original_source[ref] = normalize(a['text'])
            for passage in spans(section['text']):
                if words(passage) < min_words:
                    continue
                exact[(number[0], passage)].append(ref)
                template = ARTICLE_REF.sub(lambda m: '\u27e6'+m.group(1)+'-renvoi\u27e7', passage)
                if template != passage:
                    param[(number[0], template)].append((ref, passage))
    for ref, rr in outgoing.items():
        for number in rr:
            incoming[number].add(ref)
    def evidence(ref, passage=None):
        e = dict(meta[ref], outgoing=sorted(outgoing[ref]), incoming_article_ids=sorted(incoming[meta[ref]['number']]))
        if passage is not None:
            e.update(passage=passage, exact_in_source=passage in original_source[ref])
        return e
    def cross_lot(refs):
        return len({meta[i]['lot'] for i in refs}) > 1
    leads = []
    for (_, passage), refs in exact.items():
        refs = sorted(set(refs))
        if cross_lot(refs):
            leads.append(dict(kind='exact', common=passage, gross_repeated_words=words(passage)*(len(refs)-1),
                              articles=[evidence(i, passage) for i in refs]))
    for (_, tpl), pairs in param.items():
        pairs = sorted(set(pairs)); refs=sorted({i for i,_ in pairs})
        # One unambiguous placement per article and a genuine difference in the cited references.
        if len(pairs) != len(refs) or not cross_lot(refs) or len({p for _,p in pairs}) < 2:
            continue
        leads.append(dict(kind='reference_template', common=tpl, gross_repeated_words=words(tpl)*(len(refs)-1),
                          articles=[dict(evidence(i,p), cited_numbers=matches(p)) for i,p in pairs]))
    # Shingle index is deterministic and bounded. Ignore boilerplate appearing too widely.
    tokens = {i:TOKEN.findall(s) for i,s in text.items() if words(s)>=80}
    postings = collections.defaultdict(list)
    for ref, ts in tokens.items():
        for shingle in set(zip(*(ts[j:] for j in range(6)))):
            postings[shingle].append(ref)
    overlaps = collections.Counter()
    for refs in postings.values():
        if not 2 <= len(refs) <= 24:
            continue
        refs = sorted(refs)
        for j,a in enumerate(refs):
            for b in refs[j+1:]:
                if meta[a]['lot']!=meta[b]['lot'] and meta[a]['number'][0]==meta[b]['number'][0]:
                    overlaps[a,b]+=1
    # A shortlist avoids pairwise expensive alignments. It is not a completeness claim.
    for (a,b), shared in sorted(overlaps.items(), key=lambda item:(-item[1], item[0]))[:3000]:
        if shared<25 or text[a]==text[b]:
            continue
        ts, us=tokens[a],tokens[b]
        if min(len(ts),len(us))/max(len(ts),len(us)) < .55:
            continue
        matcher=difflib.SequenceMatcher(None,ts,us,autojunk=False)
        ratio=matcher.ratio()
        if ratio<.65:
            continue
        common_words=sum(words(' '.join(ts[block.a:block.a+block.size])) for block in matcher.get_matching_blocks() if block.size>=6)
        if common_words<min_words:
            continue
        differences=[dict(left=' '.join(ts[i:j]),right=' '.join(us[k:l])) for tag,i,j,k,l in matcher.get_opcodes() if tag!='equal']
        leads.append(dict(kind='similar_article', similarity=round(ratio,4), gross_repeated_words=common_words,
                          articles=[evidence(a,text[a]),evidence(b,text[b])], differences=differences))
    leads.sort(key=lambda x:(-x['gross_repeated_words'],x['kind'],tuple(a['article_id'] for a in x['articles']),x.get('common','')))
    return dict(candidate_count=len(leads), by_kind=dict(collections.Counter(x['kind'] for x in leads)),
                caveat='Pistes seulement : répétitions brutes qui se chevauchent ; aucun total net ni gain de pages. Vérifier les sources, les renvois dans les deux sens, le rang, toutes les subdivisions et les cas limites. Aucun changement de fiche.',
                candidates=leads[:limit])


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root',type=Path,default=ROOT)
    parser.add_argument('--limit',type=int,default=100)
    parser.add_argument('--min-words',type=int,default=30)
    parser.add_argument('--dakota-directory',type=Path,help='Optional pinned, hash-checked DakotaTexas campaign inputs')
    args=parser.parse_args()
    if subprocess.check_output(['git','-C',str(args.root),'status','--porcelain','--untracked-files=all','--','corpus','contributions'],text=True).strip():
        parser.error('Inventory requires committed corpus and contributions.')
    manifest,source=load_corpus(args.root)
    rewrites=get_contributions(args.root,'simplify',source)
    flagged=set()
    if args.dakota_directory:
        from audit import read_alerts
        # Campaign schema validated by the existing audit loader; use the existing
        # renvois report to identify exact article versions instead of guessing keys.
        from audit import renvois
        report=renvois(args.root,read_alerts(args.dakota_directory),None,None)
        flagged={x['article_id'] for x in report['signalements']}
    result=inventory(source,rewrites,min_words=args.min_words,flagged=flagged,limit=args.limit)
    result.update(source_date=manifest['as_of'],base_commit=subprocess.check_output(['git','-C',str(args.root),'rev-parse','HEAD'],text=True).strip(),dakota_flagged_excluded=len(flagged))
    print(json.dumps(result,ensure_ascii=False,indent=2))


if __name__=='__main__':
    main()
