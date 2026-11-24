import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
import httpx
from pydantic import ValidationError
from test_simple_crawler import config, FakeSources, FakeQwen, candidate
from test_broad_discovery import WideModel, WideSources
from simple_crawler import Crawler, Collection, Search
from search_rotation import rotating_domains
from web_sources import Sources, read_html, usable_page_cache
from finance_agent.safety import FetchError


class SourceExpansionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_group_rotation_covers_sites_without_duplicates(self):
        domains = ['a.test', 'b.test', 'c.test', 'd.test', 'a.test']
        self.assertEqual(rotating_domains(domains, 0, 3), domains[:3])
        self.assertEqual(rotating_domains(domains, 1, 3), ['d.test','a.test','b.test'])
        self.assertEqual(rotating_domains(domains, 0, 10), domains[:4])
        self.assertEqual(rotating_domains([], 0, 3), [])
        self.assertEqual(rotating_domains(domains, 5, 3, False), domains[:4])

    def test_legacy_width_and_config_bounds(self):
        self.assertEqual(Search().domains_per_query, 1)
        self.assertEqual(Collection().screen_in_read_max_chunks, 1)
        for field,value in [('domains_per_query',0),('domains_per_query',11)]:
            with self.assertRaises(ValidationError):Search.model_validate({field:value})
        with self.assertRaises(ValidationError):Collection.model_validate({'screen_in_read_max_chunks':4})

    def test_monthly_search_uses_group_and_restarts_without_replay(self):
        cfg=config();cfg.search.strategy='broad';cfg.search.undated_fallback=False
        from pydantic import SecretStr
        cfg.search.api_key=SecretStr('offline')
        cfg.collection.start_date='2016-01-01';cfg.collection.end_date='2016-02-29'
        cfg.monitoring.directions=['banking'];cfg.search.history_refinement_passes=1
        cfg.search.domains_per_query=3
        cfg.search.market_domains={'CN':['a.example.com','b.example.com','c.example.com','d.example.com']}
        cfg.collection.max_queries_per_cycle=2
        first=Crawler(cfg,self.root,WideSources(cfg,empty=True),WideModel())
        r=first.collect();first.close()
        monthly=[q for q in r['queries'] if q['phase']=='window']
        self.assertEqual(monthly[0]['domains'],cfg.search.market_domains['CN'][:3])
        second=Crawler(cfg,self.root,WideSources(cfg,empty=True),WideModel())
        try:
            s=second.collect()
            self.assertEqual(s['queries'][0]['domains'],['d.example.com','a.example.com','b.example.com'])
            self.assertNotEqual(s['queries'][0]['range'],monthly[0]['range'])
        finally:second.close()

    def test_two_chunks_can_skip_screen_but_body_still_controls_rejection(self):
        class Model(FakeQwen):
            def screen(self,*args):raise AssertionError('Redundant screen was called')
            def preflight(self,page,*args):
                return {'status':'ready','publication':{'time':'2026-11-02'},'page':page,'chunks':['first','second']}
            def summarize(self,page,monitoring,prepared=None):
                self.calls+=1
                return {'useful':False,'reason':'No substantive financial content'}
        cfg=config();cfg.collection.screen_in_read_max_chunks=2
        c=Crawler(cfg,self.root,FakeSources(),Model())
        try:
            c.queue(candidate());r=c.collect(resume=True)
            self.assertEqual(r['saved'],0);self.assertEqual(r['screen_calls_avoided'],1)
            self.assertEqual(r['model_calls'],1);self.assertFalse(c.dataset.rows)
        finally:c.close()

    def test_rss_is_fair_deduplicated_and_survives_one_failure(self):
        cfg=config();cfg.search.rss_feeds=['https://example.com/bad','https://example.com/a','https://example.com/b']
        s=Sources(cfg,self.root)
        def get(url,**kwargs):
            if url.endswith('/bad'):raise FetchError('network_error','fixture')
            urls=['https://example.com/shared','https://example.com/a2'] if url.endswith('/a') else ['https://example.com/b1','https://example.com/shared']
            return ('<rss><channel>'+''.join('<item><link>'+u+'</link><title>Original</title></item>' for u in urls)+'</channel></rss>').encode(),{}
        s.http.get=get
        try:
            rows=s.rss('CN',3)
            self.assertEqual([x['url'] for x in rows],['https://example.com/shared','https://example.com/b1','https://example.com/a2'])
        finally:s.close()

    def test_atom_self_link_is_not_mistaken_for_article(self):
        cfg=config();cfg.search.rss_feeds=['https://example.com/feed']
        s=Sources(cfg,self.root)
        s.http.get=lambda *a,**k:(b'<feed xmlns="http://www.w3.org/2005/Atom"><entry><link rel="self" href="/api/one"/><link rel="alternate" href="/article/one"/><title>Original</title></entry></feed>',{})
        try:self.assertEqual(s.rss('CN',3)[0]['url'],'https://example.com/article/one')
        finally:s.close()

    def test_rss_does_not_silently_succeed_if_all_feeds_fail(self):
        cfg=config();cfg.search.rss_feeds=['https://example.com/feed']
        s=Sources(cfg,self.root)
        def fail(*a,**k):raise FetchError('network_error','fixture')
        s.http.get=fail
        try:
            with self.assertRaisesRegex(ValueError,'RSS'):s.rss('CN',3)
        finally:s.close()

    def test_eia_detail_binds_own_title_date_and_body(self):
        url='https://www.eia.gov/todayinenergy/detail.php?id=12071'
        raw=b'<html><head><title>EIA website</title></head><body><header><h1>EIA logo</h1></header><div class="tie-article"><span class="date">July 12, 2013</span><h1>Oil production and investment</h1><p>Oil production increased and infrastructure investment expanded.</p></div><div>Unrelated sidebar story</div><aside><span class="date">November 21, 2026</span>Later recommendations</aside></body></html>'
        page=read_html(raw,url,True)
        self.assertEqual(page['source_title'],'Oil production and investment')
        self.assertEqual(page['date_context'],'datePublished=July 12, 2013')
        self.assertNotIn('Later recommendations',page['text'])
        self.assertNotIn('Unrelated sidebar story',page['text'])
        page['url']=url
        self.assertTrue(usable_page_cache(page,url))
        page.pop('publisher_binding')
        self.assertFalse(usable_page_cache(page,url))

    def test_eia_listing_does_not_borrow_a_listed_articles_date(self):
        raw=b'<html><div class="tie-article"><span class="date">July 12, 2013</span><h1>Listed story</h1><p>Listed story summary.</p></div></html>'
        page=read_html(raw,'https://www.eia.gov/todayinenergy/',False)
        self.assertNotIn('datePublished=',page['date_context'])
        self.assertNotIn('publisher_binding',page)

    def test_eia_ambiguous_date_is_not_promoted(self):
        raw=b'<html><div class="tie-article"><span class="date">July 12, 2013</span><span class="date">July 13, 2013</span><h1>Story</h1><p>Oil production increased.</p></div></html>'
        page=read_html(raw,'https://www.eia.gov/todayinenergy/detail.php?id=1',False)
        self.assertNotIn('datePublished=',page['date_context'])


if __name__=='__main__':unittest.main()
