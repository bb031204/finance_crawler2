import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
import httpx
from qwen_agent import Qwen, Decision, ModelServiceError, OutputError
from simple_crawler import Crawler
from test_simple_crawler import config, candidate, FakeSources, FakeQwen
from run_summary import error_reason


class ModelServiceRetryTests(unittest.TestCase):
    def setUp(self):
        parent=Path(__file__).resolve().parents[1]/'.runtime/test_model_service_retry'
        parent.mkdir(parents=True,exist_ok=True)
        self.tmp=tempfile.TemporaryDirectory(dir=parent)
        self.root=Path(self.tmp.name)
        self.cfg=config()
        self.cfg.ollama.service_retry_base_seconds=0
        self.cfg.ollama.service_auto_recover=False  # Existing cases exercise explicit stop mode.
    def tearDown(self):
        self.tmp.cleanup()

    def model(self, handler):
        client=httpx.Client(base_url='http://localhost',transport=httpx.MockTransport(handler))
        model=Qwen(self.cfg.ollama,self.root,client)
        model.model_digest='offline-service-test'
        self.addCleanup(model.close)
        return model

    def test_500_then_success_retries_identical_payload(self):
        requests=[]
        def handle(request):
            requests.append(json.loads(request.content))
            if len(requests)<3:return httpx.Response(500,json={'error':'test'})
            return httpx.Response(200,json={'message':{'content':json.dumps({'action':'fetch','reason':'valid'})}})
        model=self.model(handle)
        with patch('qwen_agent.time.sleep') as sleep:
            model.ask('test','offline',{},Decision)
        self.assertEqual(model.calls,3)
        self.assertEqual(requests[0],requests[1]);self.assertEqual(requests[1],requests[2])
        self.assertEqual(sleep.call_count,2)
        self.assertFalse(list((self.root/'.runtime/simple/model_errors').glob('*')))

    def test_transport_exhaustion_stays_service_error(self):
        def handle(request):raise httpx.ReadTimeout('private request body',request=request)
        model=self.model(handle)
        with self.assertRaises(ModelServiceError) as error:model.ask('test','offline',{},Decision)
        self.assertEqual(model.calls,3)
        self.assertEqual(error_reason(error.exception,'summarize'),'model_service_error')
        self.assertNotIn('private request body',str(error.exception))

    def test_nonretryable_status_stops_immediately(self):
        model=self.model(lambda request:httpx.Response(400,json={'error':'test'}))
        with self.assertRaises(ModelServiceError) as error:model.ask('test','offline',{},Decision)
        self.assertFalse(error.exception.retryable);self.assertEqual(model.calls,1)

    def test_retry_after_and_inference_budget_are_bounded(self):
        model=self.model(lambda request:httpx.Response(429,headers={'Retry-After':'999'}))
        model.cfg.max_calls_per_cycle=2
        with patch('qwen_agent.time.sleep') as sleep, self.assertRaises(ModelServiceError):
            model.ask('test','offline',{},Decision)
        self.assertEqual(model.calls,2);sleep.assert_called_once_with(30)

    def test_output_repair_keeps_separate_two_attempt_limit(self):
        model=self.model(lambda request:httpx.Response(200,json={'message':{'content':'invalid'}}))
        with self.assertRaises(OutputError):model.ask('test','offline',{},Decision)
        self.assertEqual(model.calls,2)

    def test_error_envelope_is_not_an_article_validation_failure(self):
        model=self.model(lambda request:httpx.Response(200,json={'error':'private diagnostic'}))
        with self.assertRaises(ModelServiceError) as error:model.ask('test','offline',{},Decision)
        self.assertEqual(model.calls,3);self.assertNotIn('private diagnostic',str(error.exception))

    def test_model_check_retries_without_using_inference_budget(self):
        calls=[]
        def handle(request):
            calls.append(request)
            if len(calls)==1:raise httpx.ConnectError('offline',request=request)
            return httpx.Response(200,json={'models':[{'name':'qwen3:8b','digest':'offline'}]})
        model=self.model(handle)
        model.model_digest=None
        self.assertTrue(model.check()['ready']);self.assertEqual(model.calls,0)
        self.assertEqual(len(calls),2)

    def test_missing_model_is_a_configuration_service_failure(self):
        model=self.model(lambda request:httpx.Response(200,json={'models':[]}))
        model.model_digest=None
        with self.assertRaises(ModelServiceError) as error:model.ask('test','offline',{},Decision)
        self.assertFalse(error.exception.retryable);self.assertEqual(model.calls,0)

    def test_service_pause_keeps_candidates_and_failure_count(self):
        class Unavailable(FakeQwen):
            def screen(self, row, monitoring):raise ModelServiceError('offline unavailable')
        model=Unavailable();crawler=Crawler(self.cfg,self.root,FakeSources(),model)
        self.addCleanup(crawler.close)
        crawler.queue(candidate('first'));crawler.queue(candidate('second'))
        first_id=next(iter(crawler.state['pending']))
        crawler.state['pending'][first_id]['failure_attempts']=2
        report=crawler.collect(resume=True)
        self.assertTrue(report['service_pause']);self.assertEqual(report['batches'],1)
        self.assertEqual(len(crawler.state['pending']),2);self.assertFalse(crawler.state['deferred'])
        self.assertEqual(crawler.state['pending'][first_id]['failure_attempts'],2)
        self.assertEqual(report['errors'][0]['reason_code'],'model_service_error')
        crawler.model=FakeQwen()
        self.assertEqual(crawler.collect(resume=True)['saved'],2)

    def test_planning_outage_preserves_history_and_does_not_consume_search(self):
        from pydantic import SecretStr
        from test_broad_discovery import WideModel,WideSources
        class Unavailable(WideModel):
            def coverage_plan(self,*args):raise ModelServiceError('offline planning unavailable')
            def plan(self,*args):raise ModelServiceError('offline planning unavailable')
        for mode in ['historical_broad','realtime_broad','focused']:
            with self.subTest(mode=mode):
                cfg=self.cfg.model_copy(deep=True)
                cfg.monitoring.directions=['Banking']
                cfg.collection.max_queries_per_cycle=1
                cfg.search.strategy='focused' if mode=='focused' else 'broad'
                cfg.search.api_key=SecretStr('offline-fixture')
                cfg.search.undated_fallback=False
                if mode=='realtime_broad':
                    cfg.collection.mode='realtime';cfg.collection.start_date=None;cfg.collection.end_date=None
                root=self.root/mode;root.mkdir()
                sources=WideSources(cfg,empty=True)
                crawler=Crawler(cfg,root,sources,Unavailable())
                try:
                    crawler.queue(candidate('existing'))
                    report=crawler.collect()
                    self.assertTrue(report['service_pause'])
                    self.assertEqual(report['considered'],0);self.assertEqual(report['searched'],0)
                    self.assertEqual(len(sources.requests),0);self.assertEqual(len(crawler.state['pending']),1)
                    if mode!='focused':
                        progress=next(iter(crawler.state['discovery'].values()))
                        self.assertEqual(progress['cursor'],0);self.assertFalse(progress.get('failed'))
                    if mode=='historical_broad':
                        self.assertEqual(progress['active']['index'],0)
                        crawler.model=WideModel()
                        recovered=crawler.collect()
                        self.assertEqual(recovered['searched'],1);self.assertEqual(recovered['saved'],1)
                        self.assertFalse(recovered['service_pause'])
                finally:crawler.close()



class AutomaticServiceRecoveryTests(unittest.TestCase):
    setUp=ModelServiceRetryTests.setUp
    tearDown=ModelServiceRetryTests.tearDown
    # Reuse service-request checks; inherited stop-mode tests remain valid.
    def auto_crawler(self, model, sources=None):
        self.cfg.ollama.service_auto_recover=True
        self.cfg.ollama.service_recovery_interval_seconds=1
        self.cfg.ollama.service_recovery_max_attempts=2
        crawler=Crawler(self.cfg,self.root,sources or FakeSources(),model)
        self.addCleanup(crawler.close)
        return crawler

    def test_temporary_outage_retries_candidate_and_finishes(self):
        class Once(FakeQwen):
            failed=False;checks=0
            def screen(self,row,monitoring):
                if not self.failed:
                    self.failed=True
                    raise ModelServiceError('offline temporary outage')
                return super().screen(row,monitoring)
            def check(self):self.checks+=1;return {'ready':True}
        model=Once();crawler=self.auto_crawler(model)
        crawler.queue(candidate('first'))
        identity=next(iter(crawler.state['pending']))
        crawler.state['pending'][identity]['failure_attempts']=2
        with patch('simple_crawler.time.sleep'):
            report=crawler.collect(resume=True)
        self.assertEqual(report['saved'],1)
        self.assertEqual(report['pending'],0)
        self.assertFalse(report['service_pause'])
        self.assertEqual(report['service_interruptions'],1)
        self.assertEqual(report['service_recovery']['checks'],1)
        self.assertEqual(report['summary']['deferred_records'],0)
        self.assertEqual(crawler.sources.fetched,1)  # Compatible body cache reused.
        self.assertEqual(model.checks,1)
        self.assertFalse(crawler.state['deferred'])

    def test_healthy_tags_persistent_generation_failure_is_bounded(self):
        class Broken(FakeQwen):
            checks=0
            def screen(self,*args):raise ModelServiceError('offline persistent generation 500')
            def check(self):self.checks+=1;return {'ready':True}
        model=Broken();crawler=self.auto_crawler(model)
        crawler.queue(candidate('first'))
        identity=next(iter(crawler.state['pending']))
        crawler.state['pending'][identity]['failure_attempts']=2
        with patch('simple_crawler.time.sleep'):
            report=crawler.collect(resume=True)
        self.assertEqual(report['batches'],3)
        self.assertEqual(model.checks,2)
        self.assertTrue(report['service_pause'])
        self.assertEqual(report['exit_reason'],'model_service_unavailable')
        self.assertEqual(crawler.state['pending'][identity]['failure_attempts'],2)
        self.assertFalse(crawler.state['deferred'])

    def test_model_list_outage_waits_then_recovers(self):
        class OfflineThenReady(FakeQwen):
            failed=False;checks=0
            def screen(self,*args):
                if not self.failed:self.failed=True;raise ModelServiceError('offline')
                return super().screen(*args)
            def check(self):
                self.checks+=1
                if self.checks==1:raise ModelServiceError('offline list')
                return {'ready':True}
        model=OfflineThenReady();crawler=self.auto_crawler(model)
        crawler.queue(candidate())
        with patch('simple_crawler.time.sleep'):
            report=crawler.collect(resume=True)
        self.assertEqual(report['saved'],1)
        self.assertEqual(report['service_recovery']['checks'],2)
        self.assertFalse(report['service_pause'])

    def test_service_never_returns_does_not_attempt_other_candidates(self):
        class Offline(FakeQwen):
            screens=0;checks=0
            def screen(self,*args):self.screens+=1;raise ModelServiceError('offline')
            def check(self):self.checks+=1;raise ModelServiceError('offline list')
        model=Offline();crawler=self.auto_crawler(model)
        crawler.queue(candidate('first'));crawler.queue(candidate('second'))
        with patch('simple_crawler.time.sleep'):
            report=crawler.collect(resume=True)
        self.assertEqual(model.screens,1)
        self.assertEqual(model.checks,2)
        self.assertEqual(report['pending'],2)

    def test_once_and_nonretryable_do_not_wait(self):
        for once,retryable in [(True,True),(False,False)]:
            with self.subTest(once=once,retryable=retryable):
                root=self.root/str(once);root.mkdir()
                class Broken(FakeQwen):
                    def screen(self,*args):raise ModelServiceError('offline config',retryable)
                    def check(self):raise AssertionError('must not check')
                cfg=self.cfg.model_copy(deep=True);cfg.ollama.service_auto_recover=True
                crawler=Crawler(cfg,root,FakeSources(),Broken())
                try:
                    crawler.queue(candidate())
                    with patch('simple_crawler.time.sleep') as sleep:
                        report=crawler.collect(resume=True,one_batch=once)
                    self.assertTrue(report['service_pause']);sleep.assert_not_called()
                    self.assertEqual(report['batches'],1)
                finally:crawler.close()

    def test_planning_recovers_without_replaying_search(self):
        from pydantic import SecretStr
        from test_broad_discovery import WideModel,WideSources
        class Once(WideModel):
            failed=False
            def coverage_plan(self,*args):
                if not self.failed:self.failed=True;raise ModelServiceError('offline planning')
                return super().coverage_plan(*args)
            def check(self):return {'ready':True}
        self.cfg.monitoring.directions=['Banking']
        self.cfg.collection.max_queries_per_cycle=1
        self.cfg.search.strategy='broad'
        self.cfg.search.api_key=SecretStr('offline-fixture')
        self.cfg.search.undated_fallback=False
        sources=WideSources(self.cfg,empty=True)
        crawler=self.auto_crawler(Once(),sources)
        with patch('simple_crawler.time.sleep'):
            report=crawler.collect()
        self.assertFalse(report['service_pause'])
        self.assertEqual(report['searched'],1)
        self.assertEqual(len(sources.requests),1)
        self.assertEqual(report['service_interruptions'],1)

    def test_pause_during_recovery_does_not_mark_failed_candidate_complete(self):
        from crawler_control import RunControl,PauseRequested
        class Broken(FakeQwen):
            def screen(self,*args):raise ModelServiceError('offline')
        crawler=self.auto_crawler(Broken());crawler.queue(candidate())
        identity=next(iter(crawler.state['pending']))
        options=dict(resume=True,reprocess_saved=False,force=False,once=False)
        with RunControl(self.root,self.root/'config.yaml','offline',options) as control:
            crawler.attach_control(control)
            with patch.object(control,'wait',side_effect=PauseRequested):
                with self.assertRaises(PauseRequested):crawler.collect(resume=True)
            self.assertNotIn(identity,control.progress['seen'])
            self.assertNotIn(identity,crawler._progress.finished_ids if crawler._progress else set())
            control.status='paused'
        with RunControl(self.root,self.root/'config.yaml','offline',options,True) as control:
            crawler.model=FakeQwen();crawler.attach_control(control)
            report=crawler.collect(resume=True)
            self.assertEqual(report['saved'],1)

    def test_cli_service_stop_is_nonzero_and_failed(self):
        import simple_crawler
        class Broken(FakeQwen):
            def screen(self,*args):raise ModelServiceError('offline')
        crawler=Crawler(self.cfg,self.root,FakeSources(),Broken())
        crawler.queue(candidate())
        with patch.object(simple_crawler,'ROOT',self.root),patch.object(simple_crawler,'load_config',return_value=self.cfg),patch.object(simple_crawler,'Crawler',return_value=crawler):
            result=simple_crawler.main(['--resume'])
        self.assertEqual(result,2)
        control=json.loads((self.root/'.runtime/control/run.json').read_text(encoding='utf-8'))
        self.assertEqual(control['status'],'failed')
        self.assertEqual(control['progress']['seen'],[])

    def test_default_recovery_is_backward_compatible_with_pause_digest(self):
        from simple_crawler import control_config_digest
        from finance_agent.core import digest
        cfg=self.cfg.model_copy(deep=True)
        cfg.ollama.service_auto_recover=True
        legacy=cfg.model_dump(mode='json')
        legacy['search'].pop('history_refinement_passes',None)
        for key in ('service_auto_recover','service_recovery_interval_seconds','service_recovery_max_attempts'):
            legacy['ollama'].pop(key)
        self.assertEqual(control_config_digest(cfg),digest(legacy))

    def test_recovery_settings_do_not_unlock_old_evidence_guards(self):
        from collection_scheduling import retry_condition
        crawler=self.auto_crawler(FakeQwen())
        row=candidate()
        for kind in ('model','work_budget'):
            before=retry_condition(self.root,row,self.cfg,crawler.model,kind)
            changed=self.cfg.model_copy(deep=True)
            changed.ollama.service_auto_recover=False
            changed.ollama.service_recovery_max_attempts=7
            changed.ollama.service_recovery_interval_seconds=12
            after=retry_condition(self.root,row,changed,crawler.model,kind)
            self.assertEqual(before['fingerprint'],after['fingerprint'])

    def test_real_qwen_http_path_recovers_and_reuses_original_request(self):
        requests=[];checks=[]
        def handle(request):
            if request.method=='GET':
                checks.append(request.url.path)
                return httpx.Response(200,json={'models':[{'name':'qwen3:8b','digest':'offline-service-test'}]})
            requests.append(request.content)
            if len(requests)<=3:return httpx.Response(500,json={'error':'offline runner'})
            return httpx.Response(200,json={'message':{'content':json.dumps({'action':'fetch','reason':'offline valid'})}})
        class ScreenModel(Qwen):
            preflight=None
            missing=False
            summarize=FakeQwen.summarize
        client=httpx.Client(base_url='http://localhost',transport=httpx.MockTransport(handle))
        model=ScreenModel(self.cfg.ollama,self.root,client)
        model.model_digest='offline-service-test'
        crawler=self.auto_crawler(model);crawler.queue(candidate())
        with patch('simple_crawler.time.sleep'):
            report=crawler.collect(resume=True)
        self.assertEqual(report['saved'],1)
        self.assertFalse(report['service_pause'])
        self.assertEqual(len(requests),4)
        self.assertTrue(all(body==requests[0] for body in requests))
        self.assertEqual(checks,['/api/tags'])

if __name__=='__main__':
    unittest.main()
