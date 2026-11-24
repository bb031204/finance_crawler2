import json,tempfile,unittest,zipfile
from pathlib import Path
from finance_agent.core import digest,dump,now
from market_scope import evidence_pack
from news_details import validate_details
from offline_enrichment.retrace_news import publish,load

class SemanticPackageTests(unittest.TestCase):
 def test_semantic_export_has_inline_metadata_and_global_mirror(self):
  with tempfile.TemporaryDirectory() as s:
   root=Path(s);out=root/'batch';out.mkdir();stamp=now();source='A material global policy announcement was published.'
   row={'source_id':'one','url':'https://example.test/one','title':'Source heading','时间':'2017-01-01',
    '分类':'policy','关键词':[],'主要内容':source,'股票实体':[],'涉及行业':[],'影响范围':[],
    '时间信息':{'feature_available_at':stamp}}
   original=root/'data/US/one.json';dump(original,row)
   pin=__import__('hashlib').sha256(original.read_bytes()).hexdigest()
   jobs={'one':{'row':row,'inputs':[{'path':'data/US/one.json','sha256':pin}]}}
   audit={'record_hash':digest(row),'source_body_hash':digest(source.encode()),'canonical_market':'GLOBAL',
    'industries':[],'industry_impacts':[],'events':[],'scope_evidence':[],'impact_scope_evidence':[],
    'market_scope':[],'impact_scope':[],'classification_contract':'dictionary-scope-replacement-1','relation_quality_flags':[]}
   dump(out/'evidence/one.json',evidence_pack(row,audit,source))
   dump(out/'analysis/one.json',{'source_id':'one','status':'completed','feature_available_at':stamp,
    'source_record_hash':digest(row),'audit':audit,'source_trace':{'status':'original_refetched'}})
   dump(out/'run.json',{});dump(out/'input_index.json',{'one':jobs['one']['inputs']})
   with zipfile.ZipFile(out/'raw_news.zip','w') as z:z.writestr('one.json',json.dumps(row));z.writestr('originals/data/US/one.json',original.read_bytes())
   with zipfile.ZipFile(out/'source_code.zip','w') as z:z.writestr('fixture.py','# synthetic fixture')
   publish(root,out,jobs,{'grounding_policy':'semantic_evidence_v2'},'model')
   after=load(out/'adapted/data/US/one.json');validate_details(after)
   self.assertEqual(after,load(out/'adapted/data/GLOBAL/one.json'))
   self.assertEqual(load(original),row)
   self.assertEqual(load(out/'adapted/evidence/one.json')['record_hash'],digest(after))
   self.assertEqual(load(out/'adapted/audit/one.json')['record_hash'],digest(after))

if __name__=='__main__':unittest.main()
