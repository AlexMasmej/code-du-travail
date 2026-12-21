import sys
import unittest
from pathlib import Path

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'scripts'))
sys.path.insert(0,str(Path(__file__).resolve().parent)) # supports an isolated prototype directory
from cross_lot_candidates import inventory, matches, spans

COMMON=('Le représentant désigné informe immédiatement le salarié de la décision prise par le comité et lui transmet les motifs de cette décision par écrit dans un délai de trente jours.')

def article(i,number,text,note=''):
    return dict(id=i, number=number, text=text, note=note, valid_from='2026-01-01', path=['Chapitre test'])

def fixture(*records):
    corpus={};rewrites={}
    for unit,a,t in records:
        corpus.setdefault(unit,[]).append(a)
        rewrites.setdefault(unit,{'sections':[]})['sections'].append({'article_ids':[a['id']],'text':t})
    return corpus,rewrites

class CrossLotCandidatesTest(unittest.TestCase):
    def test_exact_cross_lot_provenance_and_reference_inventory(self):
        a=article('a','L1000-1',COMMON,'Note A')
        b=article('b','L1000-2',COMMON.replace('trente','quarante'),'Note B')
        c=article('c','R1000-3','Voir L. 1000-2.')
        source,draft=fixture(('x',a,COMMON),('y',b,COMMON),('z',c,c['text']))
        out=inventory(source,draft,min_words=20)
        hit=next(x for x in out['candidates'] if x['kind']=='exact')
        self.assertEqual({'a','b'},{x['article_id'] for x in hit['articles']})
        aa,bb=hit['articles'];self.assertTrue(aa['exact_in_source']);self.assertFalse(bb['exact_in_source'])
        self.assertNotEqual(aa['note_sha256'],bb['note_sha256'])
        self.assertEqual(['c'],bb['incoming_article_ids'])
        self.assertEqual(out,inventory(source,draft,min_words=20))
        self.assertEqual(0,inventory(source,draft,min_words=20,flagged={'b'})['candidate_count'])

    def test_template_keeps_parameter_and_does_not_cross_rank(self):
        a=article('a','L1000-1',COMMON+' Voir L. 1000-5.')
        b=article('b','L1000-2',COMMON+' Voir L. 1000-8.')
        c=article('c','R1000-3',COMMON+' Voir L. 1000-8.')
        s,d=fixture(('x',a,a['text']),('y',b,b['text']),('z',c,c['text']))
        out=inventory(s,d,min_words=20)
        hit=next(x for x in out['candidates'] if x['kind']=='reference_template')
        self.assertEqual([['L1000-5'],['L1000-8']],[r['cited_numbers'] for r in hit['articles']])
        self.assertEqual({'a','b'},{x['article_id'] for x in hit['articles']})

    def test_same_lot_multiple_article_and_facsimile_not_eligible_for_detection(self):
        a=article('a','L1000-1',COMMON);b=article('b','L1000-2',COMMON)
        c=article('c','L1000-3',COMMON);c['requires_facsimile']=True
        s,d=fixture(('x',a,COMMON),('x',b,COMMON),('y',c,COMMON))
        self.assertEqual(0,inventory(s,d,min_words=20)['candidate_count'])
        d['x']['sections']=[dict(article_ids=['a','b'],text=COMMON)]
        self.assertEqual(0,inventory(s,d,min_words=20)['candidate_count'])

    def test_numbered_paragraphs_and_article_references_are_not_split(self):
        self.assertIn('L. 1000-1',spans('L. 1000-1\n2° suite'))
        self.assertEqual(['L1000-1','R1234-12-3'],matches('L. 1000 - 1 et R. 1234-12-3'))

    def test_similar_displays_differences_not_automatic_equivalence(self):
        # Distinct six-grams make the near-duplicate test robust to repeated-token alignment.
        text=' '.join('condition'+str(i) for i in range(90))
        a=article('a','L1000-1',text);b=article('b','L1000-2',text.replace('condition45','exception45'))
        s,d=fixture(('x',a,a['text']),('y',b,b['text']))
        hit=next(x for x in inventory(s,d,min_words=20)['candidates'] if x['kind']=='similar_article')
        self.assertIn({'left':'condition45','right':'exception45'},hit['differences'])

if __name__=='__main__':unittest.main()
