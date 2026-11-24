import copy,json,tempfile,unittest
from pathlib import Path
import httpx
from qwen_agent import Qwen,ContentNote
from test_simple_crawler import config
from industry_dictionary import IndustryDictionary
from market_relations import ground_relations

ROOT=Path(__file__).resolve().parents[1]


class InlineClaimPipelineTests(unittest.TestCase):
    def test_valid_industry_survives_grounding_and_cached_model_schema(self):
        quote='The auto manufacturing industry faces an industry-wide import tariff.'
        raw={'useful':True,'market':'US','category':'policy','industry':'Auto Manufacturing','securities':[],
            'industries':[{'industry_key':'TRSR:23a7de58be4c7b0d','name':'Auto Manufacturing','basis':'explicit','quote':quote}],
            'impact_scope':['industry'],'keywords':['auto'],'content':quote,'reason':'Sector policy',
            'industry_impacts':[{'industry_key':'TRSR:23a7de58be4c7b0d','industry_name_original':'Auto Manufacturing',
                'event_index':None,'impact_role':'cost_exposure','direction':'negative_conditional',
                'mechanism':'Import tariffs raise costs across the manufacturing industry.','horizon':'short',
                'evidence_type':'inferred','confidence':.9,'quote':quote,'industry_scope_quote':quote}]}
        calls=[]
        def serve(request):
            if request.method=='GET':return httpx.Response(200,json={'models':[{'name':'qwen3:8b','digest':'fixture-model'}]})
            calls.append(request)
            return httpx.Response(200,json={'message':{'content':json.dumps(raw)},'done_reason':'stop'})
        with tempfile.TemporaryDirectory() as name:
            root=Path(name).resolve();client=httpx.Client(transport=httpx.MockTransport(serve),base_url='http://localhost')
            settings=config().ollama;settings.num_ctx=8192;settings.num_predict=1500
            q=Qwen(settings,root,http=client)
            q.industry_dictionary=IndustryDictionary(ROOT/'industry_data');q.industry_dictionary_policy='Select offered keys only.'
            q.industry_min_confidence=.75
            payload={'text':quote,'source_id':'fixture','industry_dictionary_candidates':[{'key':'TRSR:23a7de58be4c7b0d','name':'Auto Manufacturing'}]}
            first=q.ask('正文整理','Extract a supported industry impact.',payload,ContentNote)
            self.assertNotIn('dictionary_sha256',first['industry_impacts'][0])
            grounded=ground_relations(copy.deepcopy(first),quote)
            self.assertEqual(len(grounded['industry_impacts']),1)
            second=q.ask('正文整理','Extract a supported industry impact.',payload,ContentNote)
            self.assertEqual(first['industry_impacts'],second['industry_impacts']);self.assertEqual(len(calls),1)
            q.close()


if __name__=='__main__':unittest.main(verbosity=2)
