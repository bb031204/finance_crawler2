import copy,json,tempfile,unittest
from pathlib import Path
from unittest.mock import patch
from finance_agent.core import dump
from retrieval_guard import project_context_leak,repair_cached_pair
from qwen_agent import normalize_query,parse_query_groups
from simple_crawler import Crawler
from collection_scheduling import set_retry_guard,retry_unchanged
from history_discovery import broad_historical_discover,history_context
from record_files import Dataset,source_id
from record_quality import verified_record
import test_simple_crawler as fixtures


class RetrievalStorageTests(unittest.TestCase):
    def setUp(self):
        folder=Path(__file__).resolve().parents[1]/'.runtime/test_retrieval_storage';folder.mkdir(parents=True,exist_ok=True)
        self.tmp=tempfile.TemporaryDirectory(dir=folder);self.root=Path(self.tmp.name);self.cfg=fixtures.config()
    def tearDown(self):self.tmp.cleanup()
    def crawler(self,model=None,sources=None):return Crawler(self.cfg,self.root,sources or fixtures.FakeSources(),model or fixtures.FakeQwen())

    def test_project_purpose_is_rejected_but_real_ai_business_queries_survive(self):
        for query in ['US保险行业政策变化对市场文本编码的影响','Banking market text encoding','StockMixer banking results']:
            with self.assertRaises(ValueError):normalize_query(query,self.cfg.monitoring)
        for query in ['US insurance premium regulation','保险行业投资与并购变化','Qwen Alibaba cloud revenue','AI stock forecasting software earnings']:
            self.assertEqual(normalize_query(query,self.cfg.monitoring),query)

    def test_explicit_user_focus_can_include_project_names(self):
        self.cfg.monitoring.include_keywords=['StockMixer']
        self.assertEqual(normalize_query('StockMixer research adoption',self.cfg.monitoring),'StockMixer research adoption')

    def test_one_bad_query_does_not_regenerate_valid_sibling(self):
        value={'groups':[{'direction':'Banking','market':'CN','queries':['Banking market text encoding','Banking dividends']} ]}
        parsed=parse_query_groups(value,{('Banking','CN')},self.cfg.monitoring)
        self.assertEqual(parsed['groups'][0]['queries'],['Banking dividends'])

    def test_cached_repair_only_touches_needed_pair_and_never_completed_jobs(self):
        rows=[{'direction':'Banking','market':'CN','query':'Banking market text encoding'},
              {'direction':'Banking','market':'CN','query':'Banking earnings'},
              {'direction':'Insurance','market':'CN','query':'Insurance market text encoding'}]
        progress={'done':{'0':{'year':2013}},'cursor':1};before=copy.deepcopy(progress['done'])
        result=repair_cached_pair(rows,'Banking','CN',self.cfg.monitoring,progress,1)
        self.assertEqual(result,rows[1:]);self.assertEqual(progress['done'],before);self.assertEqual(progress['cursor'],1)
        self.assertEqual(progress['query_repairs'][0]['reason'],'project_context_leak')
        self.assertNotIn('Banking market text encoding',json.dumps(progress['query_repairs']))

    def test_historical_cached_bad_query_is_replanned_before_http_search(self):
        self.cfg.search.strategy='broad';self.cfg.search.date_window_days=0;self.cfg.search.undated_fallback=False
        self.cfg.monitoring.directions=['Banking'];self.cfg.collection.max_queries_per_cycle=1
        class Sources(fixtures.FakeSources):
            def __init__(self):super().__init__();self.queries=[]
            def search(self,query,*args,**kwargs):self.queries.append(query);return []
        class Model(fixtures.FakeQwen):
            def plan(self,*args):return [{'market':'CN','query':'Banking dividends'}]
        c=self.crawler(Model(),Sources())
        try:
            _,_,progress=history_context(c,*c.window())
            progress['plans']['0']=[{'direction':'Banking','market':'CN','query':'Banking market text encoding'}]
            report={'searched':0,'found':0,'queries':[],'errors':[]}
            broad_historical_discover(c,report,*c.window())
            self.assertEqual(len(c.sources.queries),1);self.assertIn('Banking dividends',c.sources.queries[0])
            self.assertFalse(project_context_leak(c.sources.queries[0],self.cfg.monitoring));self.assertIn('0',progress['done'])
        finally:c.close()

    def test_same_scope_rediscovery_preserves_earliest_time_and_internal_retry_state(self):
        c=self.crawler();item=fixtures.candidate();c.queue(item);uid=source_id(item['url'])
        fields={'retry_guard':{'kind':'model','fingerprint':'waiting'},'failure_attempts':2,'estimated_read_chunks':48,
                'page_path':'.runtime/simple/pages/bound.json','service_failures':1}
        c.state['pending'][uid].update(copy.deepcopy(fields));first=c.state['pending'][uid]['first_seen_at']
        try:
            fresh=dict(fixtures.candidate(),title='Updated discovery title');c.queue(fresh)
            saved=c.state['pending'][uid]
            self.assertEqual({k:saved[k] for k in fields},fields);self.assertEqual(saved['first_seen_at'],first)
            self.assertEqual(saved['title'],'Updated discovery title')
            saved['retry_guard']['fingerprint']='changed';self.assertEqual(fields['retry_guard']['fingerprint'],'waiting')
        finally:c.close()

    def test_different_scope_does_not_inherit_previous_retry_hold(self):
        c=self.crawler();item=fixtures.candidate();c.queue(item);uid=source_id(item['url'])
        c.state['pending'][uid]['retry_guard']={'kind':'model','fingerprint':'old'}
        try:
            c.queue(dict(fixtures.candidate(),collection_scope='different_scope'))
            self.assertNotIn('retry_guard',c.state['pending'][uid])
        finally:c.close()

    def test_genuinely_changed_cached_evidence_still_unlocks_retry_after_rediscovery(self):
        c=self.crawler();item=fixtures.candidate();c.queue(item);uid=source_id(item['url']);candidate=c.state['pending'][uid]
        path=self.root/'.runtime/simple/pages'/(uid+'.json');dump(path,{'text':'old source'})
        set_retry_guard(self.root,candidate,self.cfg,c.model,'model_error','output failed')
        try:
            c.queue(fixtures.candidate());candidate=c.state['pending'][uid]
            self.assertTrue(retry_unchanged(self.root,candidate,self.cfg,c.model))
            dump(path,{'text':'changed source evidence with different bytes'})
            self.assertFalse(retry_unchanged(self.root,candidate,self.cfg,c.model))
        finally:c.close()

    def test_compact_journal_keeps_formal_json_pretty_and_global_mirrors_verified(self):
        self.cfg.data_interface.compact_transaction_journal=True
        class GlobalModel(fixtures.FakeQwen):
            def summarize(self,*args,**kwargs):result=super().summarize(*args,**kwargs);result['market']='GLOBAL';return result
        c=self.crawler(GlobalModel());c.queue(fixtures.candidate());captured=[]
        def writer(path,value,**kwargs):
            result=dump(path,value,**kwargs)
            if Path(path)==c.dataset.outbox:captured.append((kwargs,Path(path).read_text(encoding='utf-8'),copy.deepcopy(value)))
            return result
        try:
            with patch('record_files.dump',side_effect=writer):result=c.collect(resume=True)
            self.assertEqual(result['saved'],1);self.assertTrue(captured)
            self.assertTrue(all(opts.get('compact') is True and json.loads(text)==value for opts,text,value in captured))
            uid=next(iter(c.dataset.rows));row=c.dataset.rows[uid][1]
            self.assertEqual(len(c.dataset.replicas[uid]),3);self.assertTrue(verified_record(self.root,row))
            for file in c.dataset.replicas[uid].values():
                text=file.read_text(encoding='utf-8');self.assertTrue(text.startswith('{\n  '));self.assertEqual(json.loads(text),row)
        finally:c.close()

    def test_compact_journal_remains_recoverable_after_interrupted_mirror_write(self):
        self.cfg.data_interface.compact_transaction_journal=True
        c=self.crawler();c.queue(fixtures.candidate());failed=[False]
        def writer(path,value,**kwargs):
            if Path(path).parent==self.root/'data/CN' and not failed[0]:failed[0]=True;raise OSError('offline interrupted write')
            return dump(path,value,**kwargs)
        try:
            with patch('record_files.dump',side_effect=writer):c.run(resume=True)
            self.assertTrue(c.dataset.outbox.exists())
            recovered=Dataset(self.root,'data',compact_journal=True)
            self.assertEqual(len(recovered.rows),1);self.assertFalse(recovered.outbox.exists());self.assertTrue(recovered.compact_journal)
        finally:c.close()


if __name__=='__main__':unittest.main()
