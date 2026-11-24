import copy,json,unittest
from pathlib import Path
from industry_dictionary import IndustryDictionary
from market_scope import ground_market,constrain_market_schema
from market_relations import ground_relations
from interface_schema import MarketScopeEvidence
from offline_enrichment.retrace_news import schema,validate_result

ROOT=Path(__file__).resolve().parents[1]
POLICY='semantic_evidence_v2'

class SemanticScopeTests(unittest.TestCase):
    def note(self,scope,quote):
        return {'impact_scope':[scope],'impact_scope_evidence':[{'scope':scope,'quote':quote,
            'rationale':'The source describes an event affecting the specified economic group.','confidence':.9}],
            'content':quote,'industries':[],'industry_impacts':[],'scope_evidence':[],'market_scope':[]}

    def test_semantic_market_does_not_require_us_keyword_in_each_sentence(self):
        quote='Consumer prices rose across the economy.';note=self.note('market',quote)
        note.update(market_scope=['US_EQUITY'],scope_evidence=[{'scope':'US_EQUITY','evidence_quote':quote,
            'rationale':'The national inflation release affects monetary and financing conditions.','confidence':.9}])
        self.assertEqual(ground_market(copy.deepcopy(note),quote)['market_scope'],[])
        result=ground_market(copy.deepcopy(note),quote,policy=POLICY)
        self.assertEqual(result['market_scope'],['US_EQUITY']);self.assertEqual(result['scope_evidence'][0]['grounding_policy'],POLICY)

    def test_market_requires_model_general_scope_and_real_quote(self):
        quote='Consumer prices rose across the economy.';note=self.note('company',quote)
        note.update(market_scope=['US_EQUITY'],scope_evidence=[{'scope':'US_EQUITY','evidence_quote':quote,
            'rationale':'The national inflation release affects financing conditions.','confidence':.9}])
        self.assertEqual(ground_market(copy.deepcopy(note),quote,policy=POLICY)['market_scope'],[])
        note=self.note('market','An invented sentence that is absent.')
        note.update(market_scope=['US_EQUITY'],scope_evidence=[{'scope':'US_EQUITY','evidence_quote':quote,'rationale':'National conditions affect financial markets.','confidence':.9}])
        self.assertEqual(ground_market(note,quote,policy=POLICY)['market_scope'],[])

    def test_exchange_scope_needs_actual_venue_evidence(self):
        quote='Consumer prices rose across the economy.';note=self.note('market',quote)
        note.update(market_scope=['NASDAQ_LISTED'],scope_evidence=[{'scope':'NASDAQ_LISTED','evidence_quote':quote,
            'rationale':'A broad rule would affect all listed securities.','confidence':.9}])
        self.assertEqual(ground_market(note,quote,policy=POLICY)['market_scope'],[])

    def test_semantic_industry_uses_offered_code_and_scope_evidence(self):
        quote='Chip demand weakened while prices declined.';d=IndustryDictionary(ROOT/'industry_data')
        note=self.note('industry',quote)
        note['industry_impacts']=[{'industry_key':'SEC-SIC:3674','industry_name_original':'chips',
            'quote':quote,'industry_scope_quote':quote,'confidence':.9,'mechanism':'Weaker orders reduce producer selling prices.',
            'evidence_type':'inferred'}]
        out=d.ground(copy.deepcopy(note),quote,[{'key':'SEC-SIC:3674'}],policy=POLICY)
        self.assertTrue(out['industry_impacts'][0]['propagation_approved'])
        self.assertEqual(out['industry_impacts'][0]['industry_code'],'3674')
        self.assertFalse(d.ground(copy.deepcopy(note),quote,[{'key':'SEC-SIC:3674'}])['industry_impacts'])
        self.assertFalse(d.ground(copy.deepcopy(note),quote,[{'key':'SEC-SIC:3669'}],policy=POLICY)['industry_impacts'])

    def test_company_only_cannot_self_approve_peer_propagation(self):
        quote='Example Company announced a new chip product.';d=IndustryDictionary(ROOT/'industry_data')
        note=self.note('company',quote)
        note['industry_impacts']=[{'industry_key':'SEC-SIC:3674','industry_name_original':'Semiconductors',
            'quote':quote,'industry_scope_quote':quote,'confidence':.99,'mechanism':'A company has announced its own new product.'}]
        out=d.ground(note,quote,[{'key':'SEC-SIC:3674'}],policy=POLICY)
        self.assertFalse(any(r.get('propagation_approved') for r in out['industry_impacts']))

    def test_retrace_schema_does_not_veto_non_keyword_source(self):
        text='Chip demand weakened while prices declined.'
        old=schema(['SEC-SIC:3674'],text);new=schema(['SEC-SIC:3674'],text,POLICY)
        self.assertEqual(old['properties']['articles']['items']['properties']['industry_impacts'].get('maxItems'),0)
        self.assertNotEqual(new['properties']['articles']['items']['properties']['industry_impacts'].get('maxItems'),0)
        self.assertEqual(new['properties']['articles']['items']['properties']['market_scope']['items']['enum'],['US_EQUITY'])

    def test_semantic_recall_is_not_blocked_by_missing_keywords(self):
        d=IndustryDictionary(ROOT/'industry_data')
        rows=d.candidates('Unusual wording without a classification label.',24,['SEC-SIC','TRSR-INDUSTRY','SP500-SECTOR'],semantic_anchor_count=11)
        self.assertEqual(sum(r['standard']=='SP500-SECTOR' for r in rows),11)
        self.assertLessEqual(len(rows),24)
        self.assertTrue(all(r['key'] in d.by_key for r in rows))

if __name__=='__main__':unittest.main()
