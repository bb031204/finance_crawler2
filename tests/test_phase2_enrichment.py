"""Unit tests for Phase 2 config-reversible upstream enrichers (10-K supply chain, FRED shocks, FOMC diff)."""
import copy
import json
import tempfile
import unittest
from pathlib import Path

from collect_fred_macro import (
    compute_causal_shocks,
    compute_fomc_statement_diffs,
    parse_fred_csv,
    run_fomc_diff_from_config,
    run_fred_from_config,
)
from adapt_4k_phase2_im import (
    infer_industry_role_and_direction,
    resolve_article_sic4,
    run_from_config as run_adapt_4k_from_config,
)
from edgar_10k_supply_chain import (
    extract_10k_visible_text,
    extract_customer_paragraphs,
    load_verified_universe,
    match_customers_in_paragraph,
    run_from_config as run_supply_chain_from_config,
)
from interface_schema import Phase2EnrichmentConfig
from simple_crawler import Config, control_config_digest, load_config


def _base_config_dict():
    return {
        "monitoring": {"markets": ["US"], "directions": "all"},
        "collection": {"mode": "historical", "start_date": "2013-01-01", "end_date": "2017-12-08"},
        "search": {
            "discovery_mode": "search",
            "provider": "tavily",
            "website_mode": "restricted",
            "market_domains": {"US": ["sec.gov", "cnbc.com"]},
        },
        "ollama": {"base_url": "http://localhost:11434", "model": "qwen3:8b"},
        "fetch": {},
        "output_dir": "data",
    }


class Phase2ConfigRollbackTests(unittest.TestCase):
    def test_disabled_phase2_preserves_legacy_control_digest(self):
        legacy = Config.model_validate(_base_config_dict())
        with_disabled = copy.deepcopy(_base_config_dict())
        with_disabled["phase2_enrichment"] = {"enabled": False}
        cfg_disabled = Config.model_validate(with_disabled)
        self.assertEqual(control_config_digest(legacy), control_config_digest(cfg_disabled))

    def test_disabled_phase2_is_strict_noop(self):
        cfg = Config.model_validate(_base_config_dict())
        self.assertFalse(cfg.phase2_enrichment.enabled)
        self.assertEqual(run_fred_from_config(cfg)["status"], "disabled")
        self.assertEqual(run_fomc_diff_from_config(cfg)["status"], "disabled")
        self.assertEqual(run_supply_chain_from_config(cfg)["status"], "disabled")
        self.assertEqual(run_adapt_4k_from_config(cfg)["status"], "disabled")

    def test_repo_config_yaml_validates_and_rolls_back_cleanly(self):
        import yaml
        cfg = load_config()
        self.assertIsInstance(cfg.phase2_enrichment, Phase2EnrichmentConfig)
        self.assertTrue(cfg.phase2_enrichment.enabled)
        # Flip phase2_enrichment.enabled -> False in raw YAML and verify clean rollback
        raw = yaml.safe_load((Path(__file__).resolve().parents[1] / "config.yaml").read_text(encoding="utf-8-sig"))
        raw["phase2_enrichment"]["enabled"] = False
        rolled_back = Config.model_validate(raw)
        self.assertEqual(run_fred_from_config(rolled_back)["status"], "disabled")
        self.assertEqual(run_fomc_diff_from_config(rolled_back)["status"], "disabled")
        self.assertEqual(run_supply_chain_from_config(rolled_back)["status"], "disabled")
        self.assertEqual(run_adapt_4k_from_config(rolled_back)["status"], "disabled")
        # Also verify digest matches a config with phase2_enrichment completely removed
        raw_removed = copy.deepcopy(raw)
        raw_removed.pop("phase2_enrichment")
        self.assertEqual(control_config_digest(rolled_back), control_config_digest(Config.model_validate(raw_removed)))


class FredMacroCausalityTests(unittest.TestCase):
    def test_parse_fred_csv_skips_missing_dots(self):
        text = "observation_date,DGS2\n2020-01-02,1.58\n2020-01-03,.\n2020-01-06,1.54\n"
        obs = parse_fred_csv(text)
        self.assertEqual(obs, {"2020-01-02": 1.58, "2020-01-06": 1.54})

    def test_causal_shocks_are_invariant_to_future_observations(self):
        obs_a = {f"2020-01-{d:02d}": 1.5 + 0.02 * ((-1) ** d) * d for d in range(1, 25)}
        obs_b = dict(obs_a)
        obs_b["2020-01-25"] = 99.0  # extreme future outlier
        obs_b["2020-01-26"] = 0.01
        sh_a = compute_causal_shocks(obs_a, "rate_diff", zscore_window=10)
        sh_b = compute_causal_shocks(obs_b, "rate_diff", zscore_window=10)
        for day in obs_a:
            self.assertEqual(sh_a[day], sh_b[day])
        self.assertIsNotNone(sh_a["2020-01-20"]["zscore"])


class FomcPolicyDiffTests(unittest.TestCase):
    def test_fomc_diff_causal_and_directionally_accurate(self):
        s1 = {
            "event_id": "e1",
            "published_at": "2020-03-15T17:00:00-04:00",
            "summary": "The coronavirus outbreak has harmed communities. The Committee decided to lower the target range and use its full range of tools to support the U.S. economy.",
        }
        s2 = {
            "event_id": "e2",
            "published_at": "2022-03-16T14:00:00-04:00",
            "summary": "Inflation remains elevated with strong job gains. The Committee decided to raise the target range and anticipates ongoing increases in the target range.",
        }
        s3 = {
            "event_id": "e3",
            "published_at": "2022-05-04T14:00:00-04:00",
            "summary": "Inflation remains elevated. The Committee decided to raise the target range and begin reducing its holdings of Treasury securities.",
        }
        d12 = compute_fomc_statement_diffs([s1, s2])
        d123 = compute_fomc_statement_diffs([s1, s2, s3])
        self.assertEqual(d12[0], d123[0])
        self.assertEqual(d12[1], d123[1])  # strict causality: adding s3 does not change s2
        self.assertLess(d12[0]["net_hawkish"], 0.0)
        self.assertGreater(d12[1]["net_hawkish"], 0.0)
        self.assertGreater(d12[1]["delta_net_hawkish"], 0.5)
        self.assertGreater(d12[1]["jaccard_change"], 0.5)


class Edgar10KSupplyChainTests(unittest.TestCase):
    def test_directed_major_customer_extraction_and_self_exclusion(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "SP500_2016_2022").mkdir()
            rows = [
                {
                    "dataset": "SP500", "array_index": 0, "stock_uid": "SP500:AAPL", "ticker": "AAPL",
                    "pool_company_name": "Apple Inc.", "status": "verified", "cik": "0000320193",
                    "checks": {"0000320193": {"sec_names": ["APPLE INC"]}},
                },
                {
                    "dataset": "SP500", "array_index": 1, "stock_uid": "SP500:SWKS", "ticker": "SWKS",
                    "pool_company_name": "Skyworks Solutions, Inc.", "status": "verified", "cik": "0000004127",
                    "checks": {"0000004127": {"sec_names": ["SKYWORKS SOLUTIONS, INC."]}},
                },
                {
                    "dataset": "SP500", "array_index": 2, "stock_uid": "SP500:TGT", "ticker": "TGT",
                    "pool_company_name": "Target Corporation", "status": "verified", "cik": "0000027419",
                    "checks": {"0000027419": {"sec_names": ["TARGET CORP"]}},
                },
                {
                    "dataset": "SP500", "array_index": 3, "stock_uid": "SP500:CUBI", "ticker": "CUBI",
                    "pool_company_name": "Customers Bancorp, Inc.", "status": "verified", "cik": "0001488813",
                    "checks": {"0001488813": {"sec_names": ["CUSTOMERS BANCORP, INC."]}},
                },
                {
                    "dataset": "SP500", "array_index": 4, "stock_uid": "SP500:LB", "ticker": "LB",
                    "pool_company_name": "Limited Brands, Inc.", "status": "verified", "cik": "0000701985",
                    "checks": {"0000701985": {"sec_names": ["LIMITED BRANDS INC"]}},
                },
            ]
            (root / "SP500_2016_2022/cik_resolution.jsonl").write_text(
                "\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8"
            )
            by_cik, _, matchers = load_verified_universe(root, {"SP500": {"resolution_dir": "SP500_2016_2022"}})

            # 1) Real major-customer disclosure -> matches Apple Inc. with 44%, ignores "customers"/"limited"/"target"
            sample_10k = (
                "Major Customers\n"
                "During fiscal 2017, sales to Apple Inc. accounted for approximately 44% of our total net revenue while risk from other customers remained limited. "
                "Our target margin on product sales remained strong, and no single customer exceeded 5% in Europe.\n"
                "Concentration of Credit Risk\n"
                "No single customer accounted for more than 10% of our revenue in fiscal 2015."
            )
            paras = extract_customer_paragraphs(sample_10k, min_revenue_pct=10.0)
            self.assertEqual(len(paras), 1)  # "No single customer accounted..." is excluded
            matches = match_customers_in_paragraph(paras[0], "0000004127", matchers, by_cik, min_revenue_pct=10.0)
            self.assertEqual(len(matches), 1)
            self.assertEqual(matches[0]["customer_cik"], "0000320193")
            self.assertEqual(matches[0]["revenue_share_pct"], 44.0)
            # Generic English words MUST NOT trigger Customers Bancorp / Limited Brands / Target Corporation!
            matched_ciks = [m["customer_cik"] for m in matches]
            self.assertNotIn("0000027419", matched_ciks)
            self.assertNotIn("0001488813", matched_ciks)
            self.assertNotIn("0000701985", matched_ciks)

            # 2) Self-exclusion: Apple's own 10-K mentioning Apple Inc. must NOT create self-edge
            self_matches = match_customers_in_paragraph(paras[0], "0000320193", matchers, by_cik, min_revenue_pct=10.0)
            self.assertEqual(self_matches, [])

            # 3) Tabular major-customer HTML extraction (preserves spaces between <td> cells)
            html_table = (
                b"<html><body><p>The following table summarizes sales to major customers that accounted for "
                b"at least 10% of our consolidated net revenue for the respective years:</p>"
                b"<table><tr><th>Customer</th><th>2018</th><th>2017</th></tr>"
                b"<tr><td>Apple Inc.</td><td>38%</td><td>35%</td></tr>"
                b"<tr><td>Target Corporation</td><td>14%</td><td>12%</td></tr>"
                b"<tr><td>Total</td><td>52%</td><td>47%</td></tr></table></body></html>"
            )
            txt = extract_10k_visible_text(html_table)
            t_paras = extract_customer_paragraphs(txt, min_revenue_pct=10.0)
            self.assertEqual(len(t_paras), 1)
            t_matches = match_customers_in_paragraph(t_paras[0], "0000004127", matchers, by_cik, min_revenue_pct=10.0)
            by_t_cik = {m["customer_cik"]: m for m in t_matches}
            self.assertIn("0000320193", by_t_cik)
            self.assertIn("0000027419", by_t_cik)
            self.assertEqual(by_t_cik["0000320193"]["revenue_share_pct"], 38.0)
            self.assertEqual(by_t_cik["0000027419"]["revenue_share_pct"], 14.0)


class Legacy4kIMAdapterTests(unittest.TestCase):
    def test_role_direction_and_sic4_upgrade_from_coarse_sector(self):
        res = infer_industry_role_and_direction(
            "Affordable natural gas and ethane offer U.S. chemical producers a compelling cost advantage and export growth."
        )
        self.assertEqual(res["impact_role"], "cost_exposure")
        self.assertEqual(res["direction"], "positive_conditional")
        self.assertGreater(res["polarity_score"], 0.5)

        valid_sic4 = {"3674": "SEMICONDUCTORS & RELATED DEVICES", "3559": "SPECIAL INDUSTRY MACHINERY, NEC", "3672": "PRINTED CIRCUIT BOARDS"}
        row = {
            "title": "Semiconductor demand surges as chipmakers expand wafer capacity",
            "分类": "Technology",
            "涉及行业": [{"名称": "Semiconductors", "依据": "inferred"}],
            "主要内容": "Global semiconductor demand is rising sharply.",
            "market_information": {
                "industry_impacts": [{"industry_standard": "SP500-SECTOR", "industry_code": "222a36f3f602dee0"}]
            },
        }
        bindings = resolve_article_sic4(row, valid_sic4, prefer_sec_sic=True)
        codes = [b["sic4"] for b in bindings]
        self.assertIn("3674", codes)


if __name__ == "__main__":
    unittest.main(verbosity=2)
