import copy,json,tempfile,unittest
from pathlib import Path
from unittest.mock import patch
from test_simple_crawler import config,FakeSources,FakeQwen,candidate
from simple_crawler import Crawler
import tests.test_inline_news_details as inline_tests
import tests.test_ready_news_export as export_tests
from news_details import attach_details,validate_audit_details
from finance_agent.core import digest,dump
from export_ready_news import freeze_ready


class CrawlerContractTests(unittest.TestCase):
    def test_requeue_keeps_earliest_observed_time_across_timezones(self):
        with tempfile.TemporaryDirectory() as tmp:
            c=Crawler(config(),Path(tmp),FakeSources(),FakeQwen())
            try:
                first=dict(candidate(),first_seen_at='2026-11-01T10:00:00+08:00');c.queue(first)
                c.queue(dict(candidate(),first_seen_at='2026-11-01T04:00:00+00:00'))
                self.assertEqual(next(iter(c.state['pending'].values()))['first_seen_at'],'2026-11-01T02:00:00+00:00')
            finally:c.close()

    def test_unknown_historical_first_seen_is_not_invented(self):
        with tempfile.TemporaryDirectory() as tmp:
            c=Crawler(config(),Path(tmp),FakeSources(),FakeQwen())
            try:
                first=candidate();c.queue(first)
                identity=next(iter(c.state['pending']));c.state['pending'][identity]['first_seen_at']=None
                c.queue(candidate());self.assertIsNone(c.state['pending'][identity]['first_seen_at'])
            finally:c.close()

    def test_inline_scope_and_contract_must_match_bound_audit(self):
        fixture=inline_tests.InlineNewsTests();row,note,page,model=fixture.fixture();row=attach_details(row,note,page,model)
        audit=dict(note,canonical_market='US',source_body_hash=digest(page['text'].encode()),entity_details=[],events=[],impact_scope_evidence=[],industry_dictionary=None)
        self.assertTrue(validate_audit_details(row,audit))
        for key,value in [('impact_scope',['company']),('classification_contract','obsolete')]:
            bad=copy.deepcopy(audit);bad[key]=value
            with self.assertRaisesRegex(ValueError,'mismatch'):validate_audit_details(row,bad)

    def test_export_refuses_news_appended_during_snapshot(self):
        import export_ready_news
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);export_tests.ReadyExportTests().fixture(root,market='US')
            original=export_ready_news.validate_audit_details
            def append(row,audit):
                result=original(row,audit)
                dump(root/'data/US/newly_arrived.json',{'source_id':'new'})
                return result
            with patch('export_ready_news.validate_audit_details',side_effect=append):
                with self.assertRaisesRegex(ValueError,'inventory changed'):freeze_ready(root,root/'data_enriched/out')
            self.assertFalse((root/'data_enriched/out').exists())


if __name__=='__main__':unittest.main()
