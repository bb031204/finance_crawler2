import json,tempfile,unittest
from pathlib import Path
import httpx
from qwen_agent import Qwen,ContentNote,READ_PROMPT,OutputError,tokens
from efficiency_metrics import record_batch
from history_discovery import broad_historical_discover,history_context
from simple_crawler import Crawler
import test_simple_crawler as fixtures
import test_preflight_pipeline as preflight


class QualityEfficiencyTests(unittest.TestCase):
    def setUp(self):
        folder=Path(__file__).resolve().parents[1]/'.runtime/test_quality_efficiency';folder.mkdir(parents=True,exist_ok=True)
        self.tmp=tempfile.TemporaryDirectory(dir=folder);self.root=Path(self.tmp.name);self.cfg=fixtures.config()
        self.cfg.ollama.num_ctx=8192;self.cfg.ollama.num_predict=1400;self.cfg.ollama.max_repair_predict=3000
    def tearDown(self):self.tmp.cleanup()
    def model(self,handler):
        requests=[]
        def respond(request):
            payload=json.loads(request.content);requests.append(payload)
            return httpx.Response(200,json=handler(payload,len(requests)))
        q=Qwen(self.cfg.ollama,self.root,httpx.Client(base_url='http://localhost',transport=httpx.MockTransport(respond)))
        q.model_digest='offline';return q,requests
    def truncated(self):return {'done_reason':'length','eval_count':1400,'message':{'content':'{"content":'}}
    def full(self):return {'done_reason':'stop','eval_count':650,'message':{'content':json.dumps(preflight.content())}}

    def test_truncated_retry_increases_budget_and_preserves_schema(self):
        q,requests=self.model(lambda p,n:self.truncated() if n==1 else self.full())
        try:
            value=q.ask('正文整理',READ_PROMPT,{'text':'Financial facts','output_language':'en'},ContentNote)
            self.assertTrue(value['useful']);self.assertEqual([r['options']['num_predict'] for r in requests],[1400,3000])
            self.assertEqual(requests[0]['format'],requests[1]['format'])
            self.assertEqual(requests[1]['format']['properties']['securities']['maxItems'],32)
            self.assertEqual(q.usage_by_purpose['正文整理']['length_stops'],1)
            self.assertEqual(q.usage_by_purpose['正文整理']['requests'],2)
            cached=json.loads(next((self.root/'.runtime/simple/model_cache').glob('*.json')).read_text(encoding='utf-8'))
            self.assertEqual(cached['generation_num_predict'],3000)
        finally:q.close()

    def test_expansion_never_exceeds_complete_repair_context(self):
        self.cfg.ollama.num_ctx=4096
        q,requests=self.model(lambda p,n:self.truncated() if n==1 else self.full())
        try:
            q.ask('正文整理',READ_PROMPT,{'text':'Financial facts'},ContentNote)
            self.assertLess(requests[1]['options']['num_predict'],3000)
            for request in requests:
                total=sum(tokens(m['content']) for m in request['messages'])+request['options']['num_predict']+350
                self.assertLessEqual(total,4096)
        finally:q.close()

    def test_budget_repair_never_bypasses_fact_validator(self):
        q,requests=self.model(lambda p,n:self.truncated() if n==1 else self.full())
        def reject(value):raise ValueError('数字缺少同单位原文证据')
        try:
            with self.assertRaises(OutputError):q.ask('正文整理',READ_PROMPT,{'text':'Financial facts'},ContentNote,reject)
            self.assertFalse(list((self.root/'.runtime/simple/model_cache').glob('*.json')))
        finally:q.close()

    def test_repeated_length_stops_are_never_cached_as_complete(self):
        q,requests=self.model(lambda *_:self.truncated())
        try:
            with self.assertRaises(OutputError) as exc:q.ask('正文整理',READ_PROMPT,{'text':'Financial facts'},ContentNote)
            self.assertEqual(exc.exception.code,'output_length');self.assertEqual(len(requests),2)
            self.assertFalse(list((self.root/'.runtime/simple/model_cache').glob('*.json')))
        finally:q.close()

    def test_changed_repair_policy_cannot_reuse_old_cache(self):
        q,requests=self.model(lambda *_:self.full())
        try:
            q.ask('正文整理',READ_PROMPT,{'text':'Financial facts'},ContentNote)
            self.cfg.ollama.max_repair_predict=2500
            q.ask('正文整理',READ_PROMPT,{'text':'Financial facts'},ContentNote)
            self.assertEqual(len(requests),2)
        finally:q.close()

    def test_batch_metrics_separate_new_and_updates_and_exclude_text(self):
        report={'saved':3,'new_json':2,'updated_json':1,'content':'PRIVATE ARTICLE','response':'PRIVATE RESPONSE',
                'item_results':[{'outcome':'deferred','reason_code':'numeric_validation','article':'PRIVATE TEXT'}]}
        row=record_batch(self.root,report,1,'test-run')
        self.assertEqual((row['saved'],row['new_json'],row['updated_json']),(3,2,1))
        record_batch(self.root,report,2,'test-run')
        text=(self.root/'logs/throughput_batches.jsonl').read_text(encoding='utf-8')
        self.assertNotIn('PRIVATE',text);self.assertEqual(len(text.splitlines()),2)
        self.assertEqual(row['reason_counts'],{'numeric_validation':1})


    def quota_crawler(self,status):
        self.cfg.search.strategy='broad';self.cfg.search.date_window_days=0
        self.cfg.search.undated_fallback=False;self.cfg.monitoring.directions=['Banking']
        self.cfg.collection.max_queries_per_cycle=1
        class Sources(fixtures.FakeSources):
            blocked=True;searches=0
            def search(self,*args,**kwargs):
                self.searches+=1
                if self.blocked:raise ValueError('Tavily请求失败 HTTP '+str(status))
                return []
        class Model(fixtures.FakeQwen):
            def coverage_plan(self,*args):return [{'market':'CN','direction':'Banking','query':'Banking facts'}]
        return Crawler(self.cfg,self.root,Sources(),Model())

    def test_plan_limit_keeps_query_and_resumes_same_stage_when_service_recovers(self):
        c=self.quota_crawler(432)
        try:
            report={'searched':0,'found':0,'queries':[],'errors':[]}
            broad_historical_discover(c,report,*c.window())
            self.assertEqual(report['discovery']['pause_reason'],'search_quota_exceeded')
            _,_,state=history_context(c,*c.window())
            self.assertEqual(state['active'],{'index':0,'stage':'dated'})
            self.assertNotIn('0',state['done']);self.assertEqual(state['failed']['0']['attempts'],0)
            self.assertEqual(c.sources.searches,1)
            c.sources.blocked=False
            resumed={'searched':0,'found':0,'queries':[],'errors':[]}
            broad_historical_discover(c,resumed,*c.window())
            self.assertIn('0',state['done']);self.assertNotIn('0',state['failed'])
            self.assertEqual(c.sources.searches,2)
        finally:c.close()

    def test_pay_as_you_go_limit_stops_after_one_request_without_marking_query_done(self):
        c=self.quota_crawler(433)
        try:
            report={'searched':0,'found':0,'queries':[],'errors':[]}
            broad_historical_discover(c,report,*c.window())
            self.assertEqual(report['discovery']['pause_reason'],'search_quota_exceeded')
            self.assertEqual(c.sources.searches,1)
            _,_,state=history_context(c,*c.window())
            self.assertFalse(state['done']);self.assertEqual(state['cursor'],0)
        finally:c.close()


if __name__=='__main__':unittest.main()
