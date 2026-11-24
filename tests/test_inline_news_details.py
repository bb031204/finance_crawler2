import copy
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from finance_agent.core import digest
from news_details import attach_details,validate_details,validate_audit_details
from record_files import Dataset,LEGACY_ANALYSIS_FIELDS,TITLE_FIELDS,FIELDS
from record_time import with_time_information


class InlineNewsTests(unittest.TestCase):
    def fixture(self):
        text='The Federal Reserve raised interest rates to address inflation.'
        note={'market':'US','impact_scope':['market'],'market_scope':['US_EQUITY'],'industries':[],
              'industry_impacts':[],'scope_evidence':[{'scope':'US_EQUITY','evidence_quote':text,'rationale':'US monetary policy affects market funding costs.','confidence':.9}],
              'classification_contract':'dictionary-scope-replacement-1'}
        row=with_time_information({'source_id':'fixture','url':'https://example.test/news','title':None,
            '时间':'2016-01-01','分类':'policy','关键词':['policy'],'主要内容':text,
            '股票实体':[],'涉及行业':[],'影响范围':['market']},available_at='2026-11-19T00:00:00+00:00')
        page={'text':text,'title_origin':'missing'}
        model=SimpleNamespace(cfg=SimpleNamespace(model='fixture'),model_digest='pinned',inferred_by_source={})
        return row,note,page,model

    def test_new_json_has_codes_scopes_evidence_and_summary_without_title(self):
        row,note,page,model=self.fixture();new=attach_details(row,note,page,model)
        self.assertEqual(set(new),FIELDS);self.assertEqual(new['主要内容'],page['text'])
        self.assertIsNone(new['title']);self.assertEqual(new['market_information']['market_scope'],['US_EQUITY'])
        self.assertEqual(new['market_information']['scope_evidence'][0]['evidence_quote'],page['text'])
        Dataset.validate('US',new)

    def test_tampering_is_rejected(self):
        row,note,page,model=self.fixture();new=attach_details(row,note,page,model)
        new['market_information']['market_scope']=[]
        with self.assertRaisesRegex(ValueError,'checksum'):validate_details(new)

    def test_selected_industry_without_dictionary_identity_is_rejected(self):
        row,note,page,model=self.fixture();note['industries']=[{'name':'banks','industry_key':'invented'}]
        with self.assertRaisesRegex(ValueError,'canonical dictionary'):attach_details(row,note,page,model)

    def test_inline_metadata_cannot_promote_historical_membership(self):
        row,note,page,model=self.fixture();new=attach_details(row,note,page,model)
        detail=new['market_information'];detail['historical_security_membership_verified']=True
        detail['payload_sha256']=digest({k:v for k,v in detail.items() if k!='payload_sha256'})
        with self.assertRaisesRegex(ValueError,'historical stock'):validate_details(new)

    def test_audit_binding_and_market_conflict_are_checked(self):
        row,note,page,model=self.fixture();new=attach_details(row,note,page,model)
        audit=dict(note,canonical_market='US',source_body_hash=digest(page['text'].encode()),entity_details=[],events=[],impact_scope_evidence=[],industry_dictionary=None)
        self.assertTrue(validate_audit_details(new,audit))
        audit['canonical_market']='GLOBAL'
        with self.assertRaisesRegex(ValueError,'market mismatch'):validate_audit_details(new,audit)

    def test_old_eleven_field_json_remains_accepted_unchanged(self):
        row,_,_,_=self.fixture();before=copy.deepcopy(row)
        self.assertEqual(set(row),TITLE_FIELDS);Dataset.validate('US',row)
        self.assertEqual(row,before)


if __name__=='__main__':unittest.main(verbosity=2)
