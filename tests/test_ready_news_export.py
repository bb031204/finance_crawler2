import json,tempfile,unittest
from pathlib import Path
from types import SimpleNamespace
from finance_agent.core import digest,dump
from record_time import with_time_information
from market_scope import evidence_pack
from news_details import attach_details
from export_ready_news import freeze_ready


class ReadyExportTests(unittest.TestCase):
    def fixture(self,root,market='GLOBAL'):
        text='The Federal Reserve raised interest rates to address inflation.'
        row=with_time_information({'source_id':'fixture','url':'https://example.test/news','title':'Original headline',
            '时间':'2016-01-01','分类':'policy','关键词':['policy'],'主要内容':text,
            '股票实体':[],'涉及行业':[],'影响范围':['market']},available_at='2026-11-19T00:00:00+00:00')
        note={'market':market,'impact_scope':['market'],'market_scope':['US_EQUITY'],'industries':[],
              'industry_impacts':[],'scope_evidence':[{'scope':'US_EQUITY','evidence_quote':text,'rationale':'US monetary policy affects financial markets.','confidence':.9}],
              'classification_contract':'dictionary-scope-replacement-1'}
        model=SimpleNamespace(cfg=SimpleNamespace(model='fixture'),model_digest='fixed',inferred_by_source={})
        row=attach_details(row,note,{'text':text},model)
        audit=dict(note,canonical_market=market,record_hash=digest(row),source_body_hash=digest(text.encode()),
            language='en',source_published_at=row['时间'],schema_version='1.1',model_digest='fixed',model='fixture',
            entity_details=[],events=[],impact_scope_evidence=[],industry_dictionary=None)
        pack=evidence_pack(row,audit,text)
        pp=root/'.runtime/simple/evidence/fixture.json';dump(pp,pack)
        audit['evidence_pack']={'path':str(pp.relative_to(root)),'sha256':digest(pp.read_bytes()),'schema_version':pack['schema_version']}
        dump(root/'.runtime/simple/audit/fixture.json',audit)
        for directory in ('US','GLOBAL') if market=='GLOBAL' else ('US',):dump(root/'data'/directory/'fixture.json',row)
        return row

    def test_export_is_offline_preserves_title_and_creates_identical_global_view(self):
        with tempfile.TemporaryDirectory() as s:
            root=Path(s).resolve();row=self.fixture(root);before=(root/'data/US/fixture.json').read_bytes()
            report=freeze_ready(root,root/'data_enriched/export')
            self.assertEqual(report['completed'],1);self.assertEqual(report['network_requests'],0)
            self.assertEqual((root/'data/US/fixture.json').read_bytes(),before)
            out=root/'data_enriched/export'
            self.assertEqual(json.loads((out/'adapted/data/US/fixture.json').read_text()),row)
            self.assertEqual((out/'adapted/data/US/fixture.json').read_bytes(),(out/'adapted/data/GLOBAL/fixture.json').read_bytes())
            self.assertTrue(json.loads((out/'acceptance.json').read_text())['passed'])

    def test_export_refuses_evidence_tampering(self):
        with tempfile.TemporaryDirectory() as s:
            root=Path(s).resolve();self.fixture(root)
            (root/'.runtime/simple/evidence/fixture.json').write_text('{}',encoding='utf-8')
            with self.assertRaises(ValueError):freeze_ready(root,root/'data_enriched/export')

    def test_export_refuses_reusing_output(self):
        with tempfile.TemporaryDirectory() as s:
            root=Path(s).resolve();self.fixture(root);out=root/'data_enriched/export';out.mkdir(parents=True)
            with self.assertRaisesRegex(ValueError,'new output'):freeze_ready(root,out)


if __name__=='__main__':unittest.main(verbosity=2)
