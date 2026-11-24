import unittest
from market_scope import ground_market


class GeneralScopeBridgeTests(unittest.TestCase):
    def test_model_general_market_quote_can_supply_unique_typed_scope(self):
        quote='The Federal Reserve raised interest rates.'
        note={'impact_scope':['market'],'impact_scope_evidence':[{'scope':'market','quote':quote,
              'rationale':'US monetary policy changes affect financing conditions.','confidence':.9}],
              'market_scope':[],'scope_evidence':[],'content':quote}
        result=ground_market(note,quote)
        self.assertEqual(result['market_scope'],['US_EQUITY'])
        self.assertIn('typed_scope_from_general_quote',result['relation_quality_flags'])

    def test_company_event_and_invented_quote_cannot_be_promoted(self):
        for scope,quote,source in [('company','The Federal Reserve raised interest rates.','The Federal Reserve raised interest rates.'),
                                   ('market','The Federal Reserve raised interest rates.','Company revenue increased.')]:
            note={'impact_scope':[scope],'impact_scope_evidence':[{'scope':scope,'quote':quote,
                  'rationale':'The event affects financing conditions.','confidence':.9}],'market_scope':[],'scope_evidence':[]}
            self.assertEqual(ground_market(note,source)['market_scope'],[])

    def test_no_broad_scope_in_the_general_quote_stays_unmatched(self):
        text='Example Company reported higher quarterly profit.'
        note={'impact_scope':['market'],'impact_scope_evidence':[{'scope':'market','quote':text,
              'rationale':'The company released financial results.','confidence':.99}],'market_scope':[],'scope_evidence':[]}
        self.assertEqual(ground_market(note,text)['market_scope'],[])


if __name__=='__main__':unittest.main(verbosity=2)
