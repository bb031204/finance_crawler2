"""Regression tests for crawler efficiency and error-reduction optimizations."""
import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx
import lxml.html as lh

from collection_scheduling import retry_unchanged, set_retry_guard
from edgar_8k import Edgar, RateLimiter, read_jsonl
from finance_agent.core import digest, dump
from finance_agent.safety import FetchError, _DNS_CACHE, public_url
from market_relations import ground_relations
from market_scope import evidence_pack, validate_pack
from qwen_agent import ContentNote, Qwen, READ_PROMPT
from raw_cleanup import cleanup_transients
from sec_documents import filing_documents
from simple_crawler import Crawler, load_config
from test_preflight_pipeline import OfflineQwen, PageSources, content
from test_simple_crawler import candidate, config
from web_sources import Sources, read_html


class CrawlerOptimizationTests(unittest.TestCase):
    def setUp(self):
        parent = Path(__file__).resolve().parents[1] / ".runtime/test_crawler_optimizations"
        parent.mkdir(parents=True, exist_ok=True)
        self.tmp = tempfile.TemporaryDirectory(dir=parent)
        self.root = Path(self.tmp.name)
        self.cfg = config()

    def tearDown(self):
        self.tmp.cleanup()

    def test_edgar_read_jsonl_handles_unicode_nel_and_ls(self):
        path = self.root / "sample.jsonl"
        row = {"accession": "0001-15-000001", "lead_excerpt": "Line one\x85Line two\u2028Line three"}
        path.write_text(json.dumps(row, ensure_ascii=False) + "\n", encoding="utf-8")
        loaded = read_jsonl(path)
        self.assertEqual(loaded, [row])

    def test_edgar_get_retries_transient_but_not_404(self):
        edgar = Edgar(0.1, max_retries=3)
        try:
            calls = []
            class FakeSources:
                def sec_get(self, url):
                    calls.append(url)
                    if len(calls) < 3:
                        raise FetchError("network_error", "ConnectError")
                    return b"ok", {"url": url}
                def close(self): pass
            edgar._local.sources = FakeSources()
            with patch("edgar_8k.time.sleep"):
                raw, _ = edgar.get("https://data.sec.gov/test")
            self.assertEqual(raw, b"ok")
            self.assertEqual(len(calls), 3)

            calls404 = []
            class Fake404:
                def sec_get(self, url):
                    calls404.append(url)
                    raise FetchError("not_found", "HTTP 404")
                def close(self): pass
            edgar._local.sources = Fake404()
            with self.assertRaises(FetchError):
                edgar.get("https://www.sec.gov/missing")
            self.assertEqual(len(calls404), 1)
        finally:
            edgar.close()

    def test_rate_limiter_spaces_concurrent_acquires(self):
        limiter = RateLimiter(0.05)
        stamps = []
        lock = threading.Lock()
        def worker():
            limiter.acquire()
            with lock:
                stamps.append(time.monotonic())
        threads = [threading.Thread(target=worker) for _ in range(4)]
        for t in threads: t.start()
        for t in threads: t.join()
        stamps.sort()
        self.assertGreaterEqual(stamps[-1] - stamps[0], 0.12)

    def test_semantic_v2_schema_avoids_oneof_bloat_while_preserving_constraints(self):
        import shutil
        project_root = Path(__file__).resolve().parents[1]
        cfg = load_config(root=project_root)
        dict_dir = cfg.market_information.industry_dictionary.directory
        shutil.copytree(project_root / dict_dir, self.root / dict_dir)
        (self.root / "prompts").mkdir(parents=True, exist_ok=True)
        shutil.copy2(project_root / "prompts/industry_dictionary.md", self.root / "prompts/industry_dictionary.md")
        captured = []
        def handler(request):
            if request.url.path == "/api/tags":
                return httpx.Response(200, json={"models": [{"name": cfg.ollama.model, "digest": "synthetic"}]})
            body = json.loads(request.content.decode("utf-8"))
            captured.append(body["format"])
            return httpx.Response(200, json={"message": {"content": json.dumps(content())}})
        q = Qwen(cfg.ollama, self.root, httpx.Client(base_url="http://localhost", transport=httpx.MockTransport(handler)),
                 industry_settings=cfg.market_information.industry_dictionary)
        try:
            text = "Semiconductor demand increased across the economy while chip prices rose. " * 25
            page = {"url": "https://example.com/a", "title": "Chip demand", "text": text, "origin_market": "US"}
            ctx = q.read_context(page, cfg.monitoring, "datePublished=2016-05-01")
            q.ask("正文整理", READ_PROMPT, dict(ctx, text=text), ContentNote)
            self.assertEqual(len(captured), 1)
            fmt = captured[0]
            impact_def = fmt["$defs"]["IndustryImpactNote"]
            self.assertNotIn("oneOf", impact_def)
            self.assertIn("enum", impact_def["properties"]["industry_key"])
            self.assertIn("enum", impact_def["properties"]["quote"])
            self.assertIn("enum", impact_def["properties"]["industry_scope_quote"])
            self.assertLess(len(json.dumps(fmt, ensure_ascii=False)), 40_000)
        finally:
            q.close()

    def test_whitespace_diff_quote_is_aligned_and_passes_evidence_pack(self):
        source = "The Federal Reserve raised the target range by 25 basis points."
        # Missing space between "25" and "basis" passes compact() but previously failed evidence_pack().
        note = {"events": [{"event_type": "monetary_fiscal", "subject": "The Federal Reserve",
                            "quote": "The Federal Reserve raised the target range by 25basis points.",
                            "evidence_type": "explicit"}]}
        grounded = ground_relations(note, source)
        self.assertEqual(len(grounded["events"]), 1)
        self.assertEqual(grounded["events"][0]["quote"], source)
        row = {"source_id": "a", "url": "https://example.com/a", "时间": "2017-01-01", "主要内容": source}
        audit = dict(record_hash=digest(row), source_body_hash=digest(source.encode("utf-8")), events=grounded["events"])
        pack = evidence_pack(row, audit, source)
        self.assertTrue(validate_pack(pack, row, audit))

        # Fabricated quote is still strictly rejected.
        bad = ground_relations({"events": [{"event_type": "monetary_fiscal", "quote": "Invented sentence not in source.",
                                            "evidence_type": "explicit"}]}, source)
        self.assertEqual(bad["events"], [])

    def test_gov_banner_stripped_and_publisher_dates_bound(self):
        fed_html = (
            b'<html><body><section class="usa-banner">An official website of the United States Government</section>'
            b'<main><p>Release Date: May 4, 2022</p><p>The Federal Reserve raised rates.</p></main></body></html>'
        )
        page = read_html(fed_html, "https://www.federalreserve.gov/monetarypolicy/fomcminutes20220504.htm", False)
        self.assertNotIn("An official website of the United States Government", page["text"])
        self.assertIn("datePublished=May 4, 2022", page["date_context"])

        ustr_html = (
            b'<html><body><main><span class="date-display-single">January 12, 2017</span>'
            b'<p>USTR filed a WTO complaint regarding aluminum subsidies.</p></main></body></html>'
        )
        upage = read_html(ustr_html, "https://ustr.gov/about-us/press-releases/2017/january/test", False)
        self.assertIn("datePublished=January 12, 2017", upage["date_context"])

    def test_sec_binary_exhibits_and_binary_content_type_filtered(self):
        index = lh.fromstring(
            '<table class="tableFile">'
            '<tr><td>1</td><td>Main</td><td><a href="/Archives/edgar/data/1/0001/d8k.htm">d8k.htm</a></td><td>8-K</td></tr>'
            '<tr><td>2</td><td>Excel data</td><td><a href="/Archives/edgar/data/1/0001/data.xlsx">data.xlsx</a></td><td>EX-99.1</td></tr>'
            '<tr><td>3</td><td>Press release</td><td><a href="/Archives/edgar/data/1/0001/pr.htm">pr.htm</a></td><td>EX-99.2</td></tr>'
            '</table>'
        )
        main, exhibits = filing_documents(index, "8-K")
        self.assertEqual(main.href, "/Archives/edgar/data/1/0001/d8k.htm")
        self.assertEqual([e.href for e in exhibits], ["/Archives/edgar/data/1/0001/pr.htm"])

        sources = Sources(self.cfg, self.root)
        try:
            with self.assertRaisesRegex(ValueError, "非文本响应类型"):
                sources.page_from_bytes(b"\x00\x01\x02binary", "https://example.com/file", "US", "application/octet-stream")
        finally:
            sources.close()

    def test_publication_unconfirmed_sets_retry_guard_and_pauses_repeat(self):
        c = Crawler(self.cfg, self.root, PageSources("Annual Report 2021"), OfflineQwen(self.cfg.ollama, self.root))
        try:
            row = candidate("nodate")
            c.queue(row)
            first = c.run(resume=True)
            self.assertEqual(first["preflight_deferred"], 1)
            identity = next(iter(c.state["pending"]))
            self.assertTrue(retry_unchanged(self.root, c.state["pending"][identity], self.cfg, c.model))
            second = c.run(resume=True)
            self.assertEqual(second["considered"], 0)
            self.assertEqual(second["retry_paused_reasons"], {"publication": 1})
        finally:
            c.close()

    def test_cleanup_transients_skips_legacy_error_rescan_when_already_sanitized(self):
        err_file = self.root / ".runtime/simple/model_errors" / ("a" * 64 + "_0.json")
        dump(err_file, {"purpose": "正文整理", "error": "ok", "response_hash": "x", "at": "2026-11-24T00:00:00+00:00"})
        from datetime import datetime, timedelta, timezone
        t0 = datetime(2026, 11, 25, 0, 0, tzinfo=timezone.utc)
        cleanup_transients(self.root, ttl_hours=24, clock=t0, due_only=False, state={})
        # Second sweep past 300s should not open model_errors files again.
        with patch.object(Path, "glob", wraps=Path.glob) as spy:
            cleanup_transients(self.root, ttl_hours=24, clock=t0 + timedelta(minutes=10), due_only=True, state={})
            # Ensure model_errors directory was not globbed on due_only sweep.
            globbed_dirs = [call.args[0] if call.args else None for call in spy.call_args_list]
            self.assertNotIn(self.root / ".runtime/simple/model_errors", globbed_dirs)

    def test_dns_cache_avoids_repeated_lookups(self):
        _DNS_CACHE.clear()
        calls = []
        def fake_getaddrinfo(host, port, type=None):
            calls.append((host, port))
            return [(2, 1, 6, "", ("93.184.216.34", port))]
        with patch("finance_agent.safety.socket.getaddrinfo", side_effect=fake_getaddrinfo):
            public_url("https://example.com/a")
            public_url("https://example.com/b")
        self.assertEqual(len(calls), 1)
        _DNS_CACHE.clear()


if __name__ == "__main__":
    unittest.main()
