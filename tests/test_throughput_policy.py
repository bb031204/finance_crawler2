import json,tempfile,unittest
from pathlib import Path
from unittest.mock import Mock
import httpx
from throughput_policy import ArticleWorkBudget,article_budget,work_order,compact_schema
from collection_scheduling import bucket,retry_unchanged
from qwen_agent import Qwen,Decision
from simple_crawler import Crawler,Collection,Model
import test_simple_crawler as fixtures
import test_preflight_pipeline as preflight


class ThroughputTests(unittest.TestCase):
    def setUp(self):
        parent=Path(__file__).resolve().parents[1]/'.runtime/test_throughput';parent.mkdir(parents=True,exist_ok=True)
        self.tmp=tempfile.TemporaryDirectory(dir=parent);self.root=Path(self.tmp.name);self.cfg=fixtures.config()
    def tearDown(self):self.tmp.cleanup()

    def pending(self):
        rows={}
        for i in range(12):
            row=dict(fixtures.candidate('short'+str(i)),search_year=2016+i%3)
            rows['s'+str(i)]=row
        for i in range(4):
            row=dict(fixtures.candidate('long'+str(i)),sec_filing={'form':'10-K','filing_date':'2017-01-01'})
            rows['l'+str(i)]=row
        return rows

    def test_short_priority_preserves_all_work_and_reserved_long_turns(self):
        pending=self.pending();order=list(work_order(pending,{},4))
        self.assertEqual(len(order),len(pending));self.assertEqual({i for i,_,_ in order},set(pending))
        self.assertEqual([bucket(c)[3] for _,c,_ in order[:5]],['standard']*4+['long'])

    def test_long_reservation_survives_one_item_batches(self):
        pending=self.pending();state={};selected=[]
        for _ in range(5):
            identity,item,turn=next(work_order(pending,state,4));selected.append(bucket(item)[3])
            state['last_bucket']=turn;pending.pop(identity)
        self.assertEqual(selected,['standard']*4+['long'])

    def test_priority_years_are_served_first_without_dropping_work(self):
        from throughput_policy import prioritized_work_order
        pending=self.pending();order=list(prioritized_work_order(pending,{},4,[2017]))
        self.assertEqual({i for i,_,_ in order},set(pending));self.assertEqual(len(order),len(pending))
        years=[bucket(c)[0] for _,c,_ in order];first=sum(y=='2017' for y in years)
        self.assertEqual(set(years[:first]),{'2017'});self.assertNotIn('2017',years[first:])
        self.assertEqual([i for i,_,_ in prioritized_work_order(pending,{},4,[])],[i for i,_,_ in work_order(pending,{},4)])
        with self.assertRaises(ValueError):Collection(priority_years=[1800])
        self.assertEqual(Collection(priority_years=[2017,2013,2017]).priority_years,[2013,2017])

    def test_all_long_work_is_not_dropped(self):
        pending={i:c for i,c in self.pending().items() if bucket(c)[3]=='long'}
        self.assertEqual(len(list(work_order(pending,{},4))),4)

    def test_compact_schema_retains_field_names_required_and_constraints(self):
        original={'title':'Documentation','type':'object','required':['title'],
                  'properties':{'title':{'title':'Title','type':'string','minLength':8},
                                'count':{'type':'integer','minimum':2,'default':3}}}
        actual=compact_schema(original)
        self.assertIn('title',actual['properties']);self.assertEqual(actual['required'],['title'])
        self.assertEqual(actual['properties']['title'],{'type':'string','minLength':8})
        self.assertEqual(actual['properties']['count']['minimum'],2)
        self.assertIn('default',original['properties']['count'])

    def test_per_article_calls_hold_otherwise_valid_requests_without_poisoning_global_budget(self):
        requests=[]
        def respond(request):
            requests.append(request)
            return httpx.Response(200,json={'message':{'content':json.dumps({'action':'fetch','reason':'Financial news'})}})
        client=httpx.Client(base_url='http://localhost',transport=httpx.MockTransport(respond))
        q=Qwen(self.cfg.ollama,self.root,client);q.model_digest='offline'
        try:
            with article_budget(q,1):
                q.ask('screen','Rules',{'text':'one'},Decision)
                with self.assertRaises(ArticleWorkBudget):q.ask('screen','Rules',{'text':'two'},Decision)
            self.assertEqual(len(requests),1);self.assertEqual(q.calls,1)
            q.ask('screen','Rules',{'text':'three'},Decision)
            self.assertEqual(len(requests),2)
        finally:q.close()

    def test_service_retries_also_obey_article_cap(self):
        requests=[]
        def respond(request):requests.append(request);return httpx.Response(503,json={'error':'offline unavailable'})
        self.cfg.ollama.service_retry_base_seconds=0
        q=Qwen(self.cfg.ollama,self.root,httpx.Client(base_url='http://localhost',transport=httpx.MockTransport(respond)))
        q.model_digest='offline'
        try:
            with article_budget(q,1):
                with self.assertRaises(ArticleWorkBudget):q.ask('screen','Rules',{'text':'one'},Decision)
            self.assertEqual(len(requests),1)
        finally:q.close()

    def test_long_article_is_deferred_without_prose_or_failure_count_and_unlocks_on_budget_change(self):
        self.cfg.collection.max_read_chunks_per_article=4
        q=preflight.OfflineQwen(self.cfg.ollama,self.root)
        q.preflight=Mock(return_value={'status':'ready','chunks':['whole source chunk']*6,
            'publication':{'time':'2026-11-02'},'page':{},'context':{}})
        q.summarize=Mock(side_effect=AssertionError('Must not summarize a partial article'))
        c=Crawler(self.cfg,self.root,preflight.PageSources(),q)
        row=fixtures.candidate();c.queue(row);identity=fixtures.source_id(row['url'])
        try:
            result=c.run(resume=True)
            self.assertEqual(result['saved'],0);self.assertEqual(result['work_budget_deferred'],1)
            self.assertIn(identity,c.state['pending']);q.summarize.assert_not_called()
            self.assertNotIn('failure_attempts',c.state['pending'][identity])
            self.assertTrue(retry_unchanged(self.root,c.state['pending'][identity],self.cfg,q))
            second=c.run(resume=True);self.assertEqual(second['considered'],0)
            self.cfg.collection.max_read_chunks_per_article=8
            self.assertFalse(retry_unchanged(self.root,c.state['pending'][identity],self.cfg,q))
        finally:c.close()

    def test_discovery_interleaves_before_current_queue_is_drained(self):
        self.cfg.collection.discovery_interval_batches=2;self.cfg.collection.max_documents_per_cycle=1
        self.cfg.search.complete_history=True
        c=Crawler(self.cfg,self.root,fixtures.FakeSources(),fixtures.FakeQwen())
        discoveries=[]
        def discover(report,start,end):
            discoveries.append(1)
            report['discovery']={'complete':False,'paused':False,'tasks_remaining':1}
        c.search_discover=discover
        for i in range(6):c.queue(fixtures.candidate('queued'+str(i)))
        original=c.run;seen=[]
        def wrapped(**kwargs):
            seen.append((kwargs['resume'],len(c.active_pending())))
            result=original(**kwargs)
            result['discovery']={'complete':len(seen)>=3,'paused':False,'tasks_remaining':1 if len(seen)<3 else 0}
            return result
        c.run=wrapped
        try:
            c.collect()
            self.assertEqual([v[0] for v in seen[:3]],[False,True,False])
            self.assertGreater(seen[2][1],0)
            self.assertEqual(len(discoveries),2)
        finally:c.close()

    def test_new_controls_default_to_existing_behavior(self):
        cfg=Collection()
        self.assertEqual((cfg.max_read_chunks_per_article,cfg.max_model_calls_per_article,cfg.short_articles_per_long,cfg.discovery_interval_batches),(0,0,0,0))
        self.assertEqual(Model(num_predict=2200).num_predict,2200)


if __name__=='__main__':unittest.main()
