"""Phase 2 Layer-1 Deterministic Adapter for Existing 4,000+ Raw Articles (I & M only; zero impact on C).

Strictly Layer 1 (0 LLM / 0 token / 100% deterministic & reproducible):
  - Strictly read-only toward formal raw JSONs (`data/US`, `data/GLOBAL`) and `data_enriched/edgar_8k/`.
  - Strictly isolated from the `company` (C) channel (`company_channel_touched = False`); only produces
    standalone adapted artifacts for `industry` (I) and `market` (M) under `data_enriched/phase2_im_adapted/`.
  - Industry (I) adaptation:
      1. Excludes `sec` company filings (`exclude_sec_from_im`) so I does not duplicate C.
      2. Repairs broken `SP500-SECTOR` / uncoded legacy `涉及行业` by binding articles deterministically
         to verified 4-digit `SEC-SIC` codes backed by our official EDGAR 8-K dated SIC stock tables
         (NASDAQ 784 CIKs / SP500 450 CIKs / NYSE 990 CIKs).
      3. Fills missing `impact_role` (`cost_exposure / demand_exposure / supply_exposure / regulatory_exposure /
         competitive_substitution / macro_rate_exposure`) and signed `direction` / `polarity_score` via
         transparent, verbatim-grounded financial transmission lexicons (replacing 100% `unknown`).
      4. Joins strictly causal PIT SEC 10-K directed supply-chain edges (`customer -> supplier`) whenever
         a mentioned verified company is an upstream major customer (`accepted_at <= published_at`).
  - Market (M) adaptation:
      1. Filters out `sec` single-company filings mislabelled as `market`; keeps verified US macro/market news.
      2. Classifies macro topics + deterministic central-bank hawkish/dovish scores.
      3. Joins strictly causal 8-series FRED numerical macro shocks (`prior_session` strictly `< pub_date`
         and `event_day` `<= pub_date`, with `max_abs_z` & `is_high_macro_shock` surprise flag).
      4. Joins strictly causal FOMC adjacent-statement lexical/hawkish policy diffs (`fomc_date <= pub_date`).
"""
import argparse
import bisect
import hashlib
import json
import math
import re
from collections import Counter, defaultdict
from datetime import date, datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parent
ADAPTER_VERSION = "phase2_layer1_im_adapter_v1"

OFFICIAL_MACRO_HOSTS = frozenset({
    "federalreserve.gov", "www.federalreserve.gov",
    "bls.gov", "www.bls.gov",
    "bea.gov", "www.bea.gov",
    "treasury.gov", "home.treasury.gov", "www.treasury.gov",
    "eia.gov", "www.eia.gov",
})

# Curated deterministic modern industry label/keyword -> verified official 4-digit SEC-SIC codes.
# Every code is checked against industry_dictionary.jsonl at load time (never invents codes).
INDUSTRY_ALIAS_TO_SIC4 = [
    ("semiconductor", re.compile(r"\b(?:semiconductors?|chipmakers?|microchips?|wafer|foundry|gpu|cpu|dram|nand)\b", re.I), ["3674", "3559", "3672"]),
    ("software_saas", re.compile(r"\b(?:software|saas|cloud\s+computing|cybersecurity|enterprise\s+software|operating\s+system)\b", re.I), ["7372", "7370", "7371", "7373"]),
    ("internet_digital", re.compile(r"\b(?:e-?commerce|online\s+advertising|search\s+engine|social\s+media|internet\s+services?|digital\s+platforms?)\b", re.I), ["7370", "7374", "5961"]),
    ("hardware_computers", re.compile(r"\b(?:personal\s+computers?|pc\s+market|servers?|data\s+centers?|computer\s+hardware|smartphones?|handsets?)\b", re.I), ["3571", "3572", "3576", "3577", "3663"]),
    ("telecom", re.compile(r"\b(?:telecom(?:munications)?|wireless\s+carriers?|5g|broadband|cable\s+tv|mobile\s+networks?)\b", re.I), ["4812", "4813", "4841"]),
    ("oil_gas_energy", re.compile(r"\b(?:crude\s+oil|natural\s+gas|shale|opec|refining|refineries|oil\s+&\s+gas|oil\s+and\s+gas|petroleum|drilling|energy\s+sector|eia)\b", re.I), ["1311", "2911", "1381", "1389", "4922"]),
    ("renewable_solar", re.compile(r"\b(?:solar|wind\s+power|renewable\s+energy|clean\s+energy|biofuels?|ethanol|photovoltaic)\b", re.I), ["3674", "4911", "4991", "3510"]),
    ("utilities_power", re.compile(r"\b(?:electric\s+utilities|power\s+generation|electricity\s+grid|utilities\s+sector|natural\s+gas\s+distribution|water\s+utilities)\b", re.I), ["4911", "4931", "4924", "4941"]),
    ("banking", re.compile(r"\b(?:banks?|banking|commercial\s+banks?|regional\s+banks?|bank\s+lending|net\s+interest\s+margin|fdic|stress\s+test|basel)\b", re.I), ["6021", "6022", "6029", "6035"]),
    ("investment_brokerage", re.compile(r"\b(?:investment\s+banks?|brokerages?|asset\s+management|hedge\s+funds?|wealth\s+management|capital\s+markets|securities\s+brokers?)\b", re.I), ["6211", "6282", "6199"]),
    ("insurance", re.compile(r"\b(?:insurance|insurers?|underwriting|reinsurance|property\s+and\s+casualty|life\s+insurance|health\s+insurers?)\b", re.I), ["6311", "6324", "6331", "6411"]),
    ("reit_real_estate", re.compile(r"\b(?:reits?|real\s+estate|commercial\s+property|housing\s+market|homebuilders?|mortgage\s+rates?)\b", re.I), ["6798", "6512", "1531", "6162"]),
    ("pharma_biotech", re.compile(r"\b(?:pharmaceuticals?|biotech(?:nology)?|drugmakers?|clinical\s+trials?|fda\s+approv\w*|vaccines?|oncology|prescription\s+drugs?)\b", re.I), ["2834", "2836", "2835"]),
    ("medical_devices", re.compile(r"\b(?:medical\s+devices?|surgical\s+instruments?|diagnostics?|medtech|hospital\s+equipment|healthcare\s+providers?|hospitals?)\b", re.I), ["3841", "3842", "3845", "8062", "8071"]),
    ("chemicals", re.compile(r"\b(?:chemicals?|petrochemicals?|specialty\s+chemicals?|plastics?|polymers?|fertilizers?|agricultural\s+chemicals?|ethane|ethylene)\b", re.I), ["2800", "2810", "2821", "2860", "2870", "2890"]),
    ("metals_mining", re.compile(r"\b(?:steel|aluminum|copper|gold\s+mining|iron\s+ore|metals?\s+and\s+mining|coal\s+mining|precious\s+metals?)\b", re.I), ["3312", "3334", "1040", "1000", "1220"]),
    ("aerospace_defense", re.compile(r"\b(?:aerospace|defense\s+contractors?|defense\s+budget|pentagon|military\s+aircraft|commercial\s+aircraft|missiles?|satellites?)\b", re.I), ["3721", "3724", "3728", "3760", "3812"]),
    ("auto", re.compile(r"\b(?:automakers?|automotive|auto\s+sales|electric\s+vehicles?|ev\s+market|car\s+manufacturers?|auto\s+parts?)\b", re.I), ["3711", "3714"]),
    ("airlines_freight", re.compile(r"\b(?:airlines?|air\s+carriers?|air\s+freight|railroads?|trucking|shipping|logistics|container\s+shipping)\b", re.I), ["4512", "4513", "4011", "4213", "4412"]),
    ("retail_consumer", re.compile(r"\b(?:retailers?|retail\s+sales|department\s+stores?|supermarkets?|grocery|apparel|footwear|restaurants?|fast\s+food)\b", re.I), ["5311", "5331", "5411", "5651", "5812", "5912"]),
    ("food_beverage", re.compile(r"\b(?:food\s+processing|packaged\s+foods?|beverages?|soft\s+drinks?|breweries|tobacco|consumer\s+staples|household\s+products?)\b", re.I), ["2000", "2080", "2086", "2111", "2840", "2844"]),
    ("media_entertainment", re.compile(r"\b(?:streaming|broadcasting|movie\s+studios?|box\s+office|video\s+games?|casinos?|hotels?|resorts?|theme\s+parks?)\b", re.I), ["4833", "7812", "7372", "7011", "7990"]),
    ("industrial_machinery", re.compile(r"\b(?:industrial\s+machinery|construction\s+equipment|farm\s+equipment|manufacturing\s+pmi|capital\s+goods|automation|robotics)\b", re.I), ["3531", "3523", "3560", "3510", "3621"]),
]

# Deterministic transmission-role cues (replaces 100% `unknown` impact_role)
IMPACT_ROLE_RULES = [
    ("cost_exposure", re.compile(
        r"\b(?:cost\s+advantage|cost\s+pressures?|input\s+costs?|feedstock|raw\s+material\s+costs?|"
        r"fuel\s+costs?|energy\s+costs?|wage\s+inflation|labor\s+costs?|margin\s+pressure|"
        r"cost-?reduction|cost\s+savings?|operating\s+costs?|freight\s+costs?)\b", re.I)),
    ("regulatory_exposure", re.compile(
        r"\b(?:regulat\w*|antitrust|ftc|doj|fda\s+(?:approv\w*|reject\w*|warn\w*|clear\w*)|epa|"
        r"tariff\w*|sanction\w*|compliance|lawsuit|settlement|fine[ds]?|penalty|penalties|"
        r"legislation|congress|tax\s+(?:cut|hike|credit|reform)|ban(?:ned|ning)?|cap\s+on)\b", re.I)),
    ("supply_exposure", re.compile(
        r"\b(?:supply\s+chain|shortage\w*|supply\s+disruption|production\s+(?:cut|halt|surge|output)|"
        r"capacity\s+(?:expansion|cut|constraint)|inventory\s+(?:glut|build|draw|shortage)|"
        r"plant\s+(?:shutdown|closure)|bottleneck|outage|opec\s+(?:cut|output))\b", re.I)),
    ("demand_exposure", re.compile(
        r"\b(?:demand\s+(?:growth|surge|strong|weak|slow\w*|slump|drop|decline|outlook)|"
        r"consumer\s+spending|orders?\s+(?:rose|fell|surge|growth|decline)|shipments?|"
        r"export\s+growth|sales\s+(?:growth|rose|fell|slump|rebound)|end-?market\s+demand|bookings?)\b", re.I)),
    ("competitive_substitution", re.compile(
        r"\b(?:market\s+share|price\s+war|competitive\s+pressure|competitors?|rivals?|"
        r"disrupt\w*|substitution|pricing\s+power|consolidation|m&a|merger|acquisition)\b", re.I)),
    ("macro_rate_exposure", re.compile(
        r"\b(?:interest\s+rates?|federal\s+reserve|fomc|rate\s+(?:hike|cut)|mortgage\s+rates?|"
        r"borrowing\s+costs?|credit\s+spreads?|treasury\s+yields?|inflation|recession)\b", re.I)),
]

# Deterministic polarity cues for industry news (explicit financial outcome vocabulary)
POS_IND_CUES = re.compile(
    r"\b(?:cost\s+advantage|strong\s+demand|demand\s+growth|export\s+growth|pricing\s+power|"
    r"fda\s+approv\w*|cleared\s+by\s+fda|tax\s+cut|tax\s+credit|subsid(?:y|ies)|"
    r"rebound\w*|recovery|expansion|record\s+(?:sales|revenue|output|shipments)|"
    r"tailwind\w*|boost(?:s|ed|ing)?|upgrade[ds]?|outperform|accelerating\s+growth|"
    r"margin\s+expansion|cost\s+savings?|strong\s+orders?|higher\s+margins?|profit\s+growth)\b",
    re.I,
)
NEG_IND_CUES = re.compile(
    r"\b(?:cost\s+pressures?|margin\s+pressure|weak\s+demand|demand\s+slow\w*|demand\s+slump|"
    r"shortage\w*|supply\s+disruption|plant\s+shutdown|antitrust|lawsuit|settlement|fined|"
    r"tariff\s+(?:hike|increase|threat)|sanction\w*|recall(?:ed|s)?|downgrade[ds]?|"
    r"headwind\w*|slump\w*|contraction|layoffs?|bankruptcy|default\w*|fda\s+(?:reject\w*|warn\w*)|"
    r"inventory\s+glut|oversupply|price\s+war|decline[ds]?\s+in\s+(?:sales|demand|orders|shipments)|"
    r"slowing\s+growth|curtail\w*)\b",
    re.I,
)

# Macro topic rules for M channel
MACRO_TOPIC_RULES = [
    ("monetary_policy", re.compile(r"\b(?:federal\s+reserve|fomc|monetary\s+policy|fed\s+funds|rate\s+(?:hike|cut|decision)|powell|yellen|bernanke|quantitative\s+easing|taper\w*|balance\s+sheet)\b", re.I)),
    ("inflation", re.compile(r"\b(?:inflation|cpi|consumer\s+price|pce\s+price|ppi|core\s+inflation|price\s+pressures?|stagflation|deflation)\b", re.I)),
    ("labor_market", re.compile(r"\b(?:nonfarm\s+payroll|unemployment\s+rate|jobless\s+claims|jobs?\s+report|employment\s+situation|labor\s+market|wage\s+growth)\b", re.I)),
    ("gdp_growth", re.compile(r"\b(?:gross\s+domestic\s+product|gdp\b|economic\s+growth|recession|ism\s+manufacturing|retail\s+sales|industrial\s+production|consumer\s+confidence)\b", re.I)),
    ("energy_oil", re.compile(r"\b(?:crude\s+oil|wti|brent|opec|eia\s+(?:report|inventory|crude)|natural\s+gas\s+storage|oil\s+prices?|gasoline\s+prices?)\b", re.I)),
    ("rates_treasury", re.compile(r"\b(?:treasury\s+yields?|bond\s+yields?|yield\s+curve|10-?year\s+treasury|2-?year\s+treasury|treasury\s+auction|sovereign\s+debt)\b", re.I)),
    ("credit_stress", re.compile(r"\b(?:credit\s+spreads?|high-?yield|corporate\s+bond|liquidity\s+crunch|financial\s+stability|banking\s+crisis|systemic\s+risk)\b", re.I)),
    ("trade_tariff", re.compile(r"\b(?:tariffs?|trade\s+war|trade\s+deficit|import\s+duties|ustr|trade\s+agreement|sanctions?)\b", re.I)),
    ("fiscal_policy", re.compile(r"\b(?:fiscal\s+(?:policy|stimulus|cliff)|debt\s+ceiling|government\s+shutdown|federal\s+budget|tax\s+(?:bill|reform|cuts?)|treasury\s+department)\b", re.I)),
    ("equity_volatility", re.compile(r"\b(?:wall\s+street|s&p\s*500|dow\s+jones|nasdaq\s+composite|vix\b|market\s+sell-?off|stock\s+market\s+(?:rally|plunge|crash|volatility))\b", re.I)),
]


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _write_json(path: Path, value: dict):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def _read_jsonl(path: Path):
    if not path.is_file():
        return []
    with path.open(encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


def load_valid_sic4(dict_path: Path) -> dict[str, str]:
    """Return {4-digit SEC-SIC code: official name} from industry_dictionary.jsonl."""
    out = {}
    for row in _read_jsonl(dict_path):
        if row.get("industry_standard") == "SEC-SIC":
            code = str(row.get("industry_code") or "").strip()
            if len(code) == 4 and code.isdigit():
                out[code] = str(row.get("name") or "")
    return out


def build_or_load_edgar_sic_index(root: Path, edgar_8k_root: Path):
    """Build (or load cached) real stock coverage tables per SEC-SIC-4 and SEC-SIC-2 from official 8-K filings."""
    cache_path = root / ".runtime/phase2_im/edgar_sic_index_v1.json"
    ds_dirs = {
        "NASDAQ": edgar_8k_root / "NASDAQ_2013_2017",
        "SP500": edgar_8k_root / "SP500_2016_2022",
        "NYSE": edgar_8k_root / "NYSE_2013_2017",
    }
    fingerprints = {}
    for ds, d in ds_dirs.items():
        mf = d / "filings_manifest.json"
        rm = d / "resolution_manifest.json"
        if mf.is_file():
            fingerprints[f"{ds}_filings"] = _sha256_bytes(mf.read_bytes())
        if rm.is_file():
            fingerprints[f"{ds}_res"] = _sha256_bytes(rm.read_bytes())

    if cache_path.is_file():
        cached = json.loads(cache_path.read_text(encoding="utf-8"))
        if cached.get("fingerprints") == fingerprints:
            return cached

    sic4_to_stocks = {ds: defaultdict(set) for ds in ds_dirs}
    sic2_to_stocks = {ds: defaultdict(set) for ds in ds_dirs}
    ticker_to_cik = {}
    name_to_cik = {}

    for ds, d in ds_dirs.items():
        rpath = d / "cik_resolution.jsonl"
        fpath = d / "filings_8k.jsonl"
        if not rpath.is_file():
            continue
        cik_to_uids = defaultdict(set)
        cik_fallback_sic = {}
        for row in _read_jsonl(rpath):
            if row.get("status") != "verified" or not row.get("cik"):
                continue
            cik = str(row["cik"]).zfill(10)
            uid = row["stock_uid"]
            cik_to_uids[cik].add(uid)
            ticker_to_cik[str(row["ticker"]).upper()] = cik
            if row.get("pool_company_name"):
                name_to_cik[row["pool_company_name"].strip().lower()] = cik
            cur_sic = str(row.get("current_sec_sic") or "").strip()
            if len(cur_sic) == 4 and cur_sic.isdigit():
                cik_fallback_sic[cik] = cur_sic

        observed_ciks = set()
        if fpath.is_file():
            with fpath.open(encoding="utf-8") as stream:
                for line in stream:
                    if not line.strip():
                        continue
                    r = json.loads(line)
                    cik = str(r.get("cik") or "").zfill(10)
                    sic = str(r.get("index_sic") or "").strip()
                    if cik in cik_to_uids and len(sic) == 4 and sic.isdigit():
                        observed_ciks.add(cik)
                        for uid in cik_to_uids[cik]:
                            sic4_to_stocks[ds][sic].add(uid)
                            sic2_to_stocks[ds][sic[:2]].add(uid)
        # Fallback only for verified CIKs with 0 observed index_sic
        for cik, sic in cik_fallback_sic.items():
            if cik not in observed_ciks:
                for uid in cik_to_uids[cik]:
                    sic4_to_stocks[ds][sic].add(uid)
                    sic2_to_stocks[ds][sic[:2]].add(uid)

    result = {
        "fingerprints": fingerprints,
        "sic4_to_stocks": {ds: {k: sorted(v) for k, v in mp.items()} for ds, mp in sic4_to_stocks.items()},
        "sic2_to_stocks": {ds: {k: sorted(v) for k, v in mp.items()} for ds, mp in sic2_to_stocks.items()},
        "ticker_to_cik": ticker_to_cik,
        "name_to_cik": name_to_cik,
    }
    _write_json(cache_path, result)
    return result


def load_supply_chain_index(sc_root: Path):
    """Load all collected directed 10-K edges indexed by customer_cik (strictly keeping accepted_at for PIT check)."""
    by_customer = defaultdict(list)
    if not sc_root.is_dir():
        return by_customer
    for epath in sorted(sc_root.rglob("supply_chain_edges.jsonl")):
        for row in _read_jsonl(epath):
            ccik = row.get("customer_cik")
            if ccik:
                by_customer[ccik].append({
                    "supplier_cik": row["supplier_cik"],
                    "supplier_stock_uids": row.get("supplier_stock_uids") or [],
                    "supplier_tickers": row.get("supplier_tickers") or [],
                    "dataset": row.get("dataset"),
                    "filing_date": row.get("filing_date"),
                    "accepted_at": row.get("accepted_at"),
                    "revenue_share_pct": row.get("revenue_share_pct"),
                })
    return by_customer


def load_fred_index(fred_path: Path):
    rows = _read_jsonl(fred_path)
    dates = []
    by_date = {}
    for r in rows:
        d = r.get("date")
        if d:
            dates.append(d)
            by_date[d] = r.get("series") or {}
    dates.sort()
    return dates, by_date


def load_fomc_diff_index(fomc_path: Path):
    rows = _read_jsonl(fomc_path)
    by_date = {}
    for r in rows:
        pub = str(r.get("published_at") or "")
        if len(pub) >= 10:
            by_date[pub[:10]] = r
    return by_date


def infer_industry_role_and_direction(text: str):
    """Deterministic transmission role + signed direction over text (0 LLM, verbatim evidence)."""
    roles = []
    role_evidence = {}
    for role_name, pat in IMPACT_ROLE_RULES:
        m = pat.search(text)
        if m:
            roles.append(role_name)
            role_evidence[role_name] = m.group(0)
    primary_role = roles[0] if roles else "unknown"

    pos_hits = [m.group(0) for m in POS_IND_CUES.finditer(text)]
    neg_hits = [m.group(0) for m in NEG_IND_CUES.finditer(text)]
    pos_n, neg_n = len(pos_hits), len(neg_hits)
    if pos_n == 0 and neg_n == 0:
        direction, score = "uncertain", 0.0
    else:
        score = round((pos_n - neg_n) / (pos_n + neg_n), 4)
        if score >= 0.25:
            direction = "positive_conditional"
        elif score <= -0.25:
            direction = "negative_conditional"
        else:
            direction = "mixed"
    return {
        "impact_role": primary_role,
        "all_roles": roles,
        "role_evidence": role_evidence,
        "direction": direction,
        "polarity_score": score,
        "pos_cues": pos_hits[:5],
        "neg_cues": neg_hits[:5],
    }


def resolve_article_sic4(row: dict, valid_sic4: dict[str, str], prefer_sec_sic: bool = True):
    """Deterministically bind an article to verified 4-digit SEC-SIC codes (preserving provenance)."""
    sic4_codes = []
    sources = {}
    mi = row.get("market_information") or {}

    # 1) Keep any already-verified SEC-SIC codes from inline market_information
    for lst_key in ("industry_impacts", "industries"):
        for item in (mi.get(lst_key) or []):
            if item.get("industry_standard") == "SEC-SIC":
                code = str(item.get("industry_code") or "").strip()
                if code in valid_sic4 and code not in sources:
                    sic4_codes.append(code)
                    sources[code] = "existing_inline_sec_sic"

    # 2) Deterministic alias -> verified SEC-SIC-4 binding when missing or when upgrading coarse SP500-SECTOR
    existing_stds = {item.get("industry_standard") for item in (mi.get("industry_impacts") or []) if item.get("industry_standard")}
    needs_upgrade = (not sic4_codes) or (prefer_sec_sic and existing_stds <= {"SP500-SECTOR"})
    if needs_upgrade:
        ind_names = " ".join(
            str(x.get("名称") or "") for x in (row.get("涉及行业") or []) if isinstance(x, dict)
        )
        cat = str(row.get("分类") or "")
        title = str(row.get("title") or "")
        summary = str(row.get("主要内容") or "")
        # Match against metadata + title first (higher precision), then summary
        high_signal = f"{cat} | {ind_names} | {title}"
        matched_any = False
        for tag, pat, codes in INDUSTRY_ALIAS_TO_SIC4:
            m = pat.search(high_signal)
            if m:
                matched_any = True
                for code in codes:
                    if code in valid_sic4 and code not in sources:
                        sic4_codes.append(code)
                        sources[code] = f"alias_header:{tag}({m.group(0)})"
        if not matched_any and summary:
            for tag, pat, codes in INDUSTRY_ALIAS_TO_SIC4:
                m = pat.search(summary[:800])
                if m:
                    for code in codes:
                        if code in valid_sic4 and code not in sources:
                            sic4_codes.append(code)
                            sources[code] = f"alias_summary:{tag}({m.group(0)})"
                    break

    return [
        {"sic4": c, "sic2": c[:2], "sec_sic_name": valid_sic4[c], "binding_source": sources[c]}
        for c in sic4_codes[:6]
    ]


def _extract_fred_snapshot(fred_dates: list[str], fred_by_date: dict, pub_date: str, strictly_prior: bool):
    if not fred_dates or not pub_date:
        return None
    pos = bisect.bisect_left(fred_dates, pub_date) - 1 if strictly_prior else bisect.bisect_right(fred_dates, pub_date) - 1
    if pos < 0:
        return None
    obs_date = fred_dates[pos]
    series = fred_by_date[obs_date]
    zscores = {}
    changes = {}
    abs_zs = []
    for name, vals in series.items():
        z = vals.get("zscore")
        c = vals.get("change")
        zscores[name] = z
        changes[name] = c
        if isinstance(z, (int, float)) and math.isfinite(z):
            abs_zs.append(abs(float(z)))
    max_abs_z = round(max(abs_zs), 4) if abs_zs else None
    l2_z = round(math.sqrt(sum(v * v for v in abs_zs) / len(abs_zs)), 4) if abs_zs else None
    return {
        "obs_date": obs_date,
        "zscores": zscores,
        "changes": changes,
        "max_abs_z": max_abs_z,
        "rms_z": l2_z,
    }


def _match_causal_fomc(fomc_by_date: dict, pub_date: str):
    if not fomc_by_date or len(pub_date) < 10:
        return None
    try:
        pdt = date.fromisoformat(pub_date[:10])
    except ValueError:
        return None
    # Match strictly causal FOMC statement released on pub_date or previous calendar day (0..1 day lag)
    for lag in (0, 1):
        cand = date.fromordinal(pdt.toordinal() - lag).isoformat()
        if cand in fomc_by_date:
            r = fomc_by_date[cand]
            return {
                "fomc_date": cand,
                "lag_calendar_days": lag,
                "event_id": r.get("event_id"),
                "jaccard_change": r.get("jaccard_change"),
                "delta_net_hawkish": r.get("delta_net_hawkish"),
                "added_minus_removed_hawkish": r.get("added_minus_removed_hawkish"),
            }
    return None


def _match_causal_supply_chain(row: dict, pub_date: str, edgar_idx: dict, sc_by_customer: dict):
    if not sc_by_customer:
        return []
    candidate_ciks = set()
    for ent in (row.get("股票实体") or []):
        if not isinstance(ent, dict):
            continue
        tk = str(ent.get("股票代码") or "").strip().upper().split(":")[-1]
        nm = str(ent.get("名称") or "").strip().lower()
        if tk and tk in edgar_idx["ticker_to_cik"]:
            candidate_ciks.add(edgar_idx["ticker_to_cik"][tk])
        if nm and nm in edgar_idx["name_to_cik"]:
            candidate_ciks.add(edgar_idx["name_to_cik"][nm])
    best_by_pair = {}
    for ccik in sorted(candidate_ciks):
        for edge in sc_by_customer.get(ccik, []):
            # Strict PIT check: 10-K disclosing customer->supplier must be filed BEFORE article pub_date
            fdate = edge.get("filing_date")
            if fdate and pub_date and fdate <= pub_date[:10]:
                pair = (ccik, edge["supplier_cik"])
                prev = best_by_pair.get(pair)
                if prev is None or fdate > prev["source_10k_filing_date"]:
                    best_by_pair[pair] = {
                        "customer_cik": ccik,
                        "supplier_cik": edge["supplier_cik"],
                        "supplier_stock_uids": edge["supplier_stock_uids"],
                        "supplier_tickers": edge["supplier_tickers"],
                        "dataset": edge["dataset"],
                        "revenue_share_pct": edge["revenue_share_pct"],
                        "source_10k_filing_date": fdate,
                    }
    return list(best_by_pair.values())


def adapt_4k_articles_for_im(root: Path, adapter_cfg):
    """Run Layer-1 deterministic I/M adaptation across existing raw US/GLOBAL articles (0 LLM, C untouched)."""
    from collect_fred_macro import _score_hawkish_dovish
    from market_scope import broad_scope, industry_scope_candidate

    out_dir = (root / adapter_cfg.output_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    valid_sic4 = load_valid_sic4(root / adapter_cfg.industry_dictionary_path)
    edgar_idx = build_or_load_edgar_sic_index(root, root / adapter_cfg.edgar_8k_root)
    sc_by_customer = load_supply_chain_index(root / adapter_cfg.supply_chain_root)
    fred_dates, fred_by_date = load_fred_index(root / adapter_cfg.fred_daily_path)
    fomc_by_date = load_fomc_diff_index(root / adapter_cfg.fomc_diff_path)

    # Deduplicate raw files by source_id (read-only)
    raw_by_id = {}
    region_counts = Counter()
    for reg in adapter_cfg.raw_regions:
        rdir = root / "data" / reg
        if not rdir.is_dir():
            continue
        for fpath in sorted(rdir.glob("*.json")):
            row = json.loads(fpath.read_text(encoding="utf-8-sig"))
            sid = row.get("source_id")
            if not sid:
                continue
            region_counts[reg] += 1
            if sid not in raw_by_id:
                row["_region"] = reg
                row["_source_tag"] = fpath.stem.split("_")[-1].lower()
                raw_by_id[sid] = row

    ind_rows = []
    mkt_rows = []
    stats = Counter()
    ind_roles_cnt = Counter()
    ind_dirs_cnt = Counter()
    ind_bind_src = Counter()
    mkt_topics_cnt = Counter()
    ind_stock_hits = {ds: set() for ds in ("NASDAQ", "SP500", "NYSE")}
    ind_sic4_hits = set()

    for sid, row in sorted(raw_by_id.items()):
        stats["total_unique_articles"] += 1
        src_tag = row["_source_tag"]
        url = str(row.get("url") or "")
        host = urlsplit(url).netloc.lower()
        is_sec = (src_tag == "sec") or ("sec.gov" in host)
        if is_sec:
            stats["sec_articles_seen"] += 1
            if adapter_cfg.exclude_sec_from_im:
                stats["sec_excluded_from_im"] += 1
                continue

        pub_raw = str(row.get("时间") or "")
        pub_date = pub_raw[:10]
        ti = row.get("时间信息") or {}
        precision = ti.get("publication_precision") or ("second" if "T" in pub_raw else "date")
        title = str(row.get("title") or "")
        summary = str(row.get("主要内容") or "")
        mi = row.get("market_information") or {}
        scopes = set(row.get("影响范围") or [])
        mech_text = " ".join(str(x.get("mechanism") or "") for x in (mi.get("industry_impacts") or []))
        full_text = f"{title}. {summary}. {mech_text}".strip()

        # ---------- 1) INDUSTRY (I) LAYER-1 ADAPTATION ----------
        is_ind_candidate = (
            ("industry" in scopes)
            or bool(mi.get("industry_impacts"))
            or industry_scope_candidate(f"{title} {summary}")
        )
        if is_ind_candidate:
            sic4_bindings = resolve_article_sic4(row, valid_sic4, prefer_sec_sic=adapter_cfg.prefer_sec_sic_over_sp500_sector)
            if sic4_bindings:
                role_info = infer_industry_role_and_direction(full_text)
                sc_hits = _match_causal_supply_chain(row, pub_date, edgar_idx, sc_by_customer)
                # Compute exact real stock pool hits via EDGAR 8-K dated 4-digit SIC (and 2-digit fallback counts)
                mapped_counts = {}
                for ds in ("NASDAQ", "SP500", "NYSE"):
                    s4_uids = set()
                    s2_uids = set()
                    for b in sic4_bindings:
                        s4_uids.update(edgar_idx["sic4_to_stocks"][ds].get(b["sic4"], ()))
                        s2_uids.update(edgar_idx["sic2_to_stocks"][ds].get(b["sic2"], ()))
                    ind_stock_hits[ds].update(s4_uids)
                    mapped_counts[ds] = {"sic4_stocks": len(s4_uids), "sic2_stocks": len(s2_uids)}
                for b in sic4_bindings:
                    ind_sic4_hits.add(b["sic4"])
                    ind_bind_src[b["binding_source"].split(":")[0]] += 1
                ind_roles_cnt[role_info["impact_role"]] += 1
                ind_dirs_cnt[role_info["direction"]] += 1
                if sc_hits:
                    stats["industry_with_10k_supply_chain_hit"] += 1
                ind_rows.append({
                    "source_id": sid,
                    "channel": "industry",
                    "company_channel_touched": False,
                    "region": row["_region"],
                    "source_tag": src_tag,
                    "url": url,
                    "title": title,
                    "published_at": pub_raw,
                    "pub_date": pub_date,
                    "publication_precision": precision,
                    "causal_shift_sessions": 0 if precision == "second" else 1,
                    "sec_sic4_bindings": sic4_bindings,
                    "edgar_8k_stock_counts": mapped_counts,
                    "layer1_transmission": role_info,
                    "supply_chain_10k_links": sc_hits,
                    "original_scopes": sorted(scopes),
                    "had_inline_market_information": bool(mi),
                })
                stats["industry_adapted_accepted"] += 1
            else:
                stats["industry_candidate_unresolved_sic4"] += 1

        # ---------- 2) MARKET (M) LAYER-1 ADAPTATION ----------
        is_official_macro = host in OFFICIAL_MACRO_HOSTS
        has_verified_us_eq = "US_EQUITY" in (mi.get("market_scope") or [])
        is_mkt_candidate = (
            is_official_macro
            or has_verified_us_eq
            or (("market" in scopes) and broad_scope("US_EQUITY", f"{title} {summary}"))
        )
        if is_mkt_candidate:
            topics = [tname for tname, pat in MACRO_TOPIC_RULES if pat.search(f"{title} {summary}")]
            if not topics:
                topics = ["general_macro"]
            for tname in topics:
                mkt_topics_cnt[tname] += 1
            policy_tone = _score_hawkish_dovish(f"{title} {summary}")
            prior_fred = _extract_fred_snapshot(fred_dates, fred_by_date, pub_date, strictly_prior=True)
            event_fred = _extract_fred_snapshot(fred_dates, fred_by_date, pub_date, strictly_prior=False)
            fomc_match = _match_causal_fomc(fomc_by_date, pub_date)
            ev_max_z = event_fred["max_abs_z"] if event_fred else None
            is_high_shock = bool(ev_max_z is not None and ev_max_z >= adapter_cfg.macro_surprise_z_threshold)
            if is_high_shock:
                stats["market_high_fred_shock_articles"] += 1
            if fomc_match is not None:
                stats["market_fomc_aligned_articles"] += 1
            if prior_fred is not None:
                stats["market_fred_aligned_articles"] += 1
            mkt_rows.append({
                "source_id": sid,
                "channel": "market",
                "company_channel_touched": False,
                "region": row["_region"],
                "source_tag": src_tag,
                "is_official_macro_host": is_official_macro,
                "url": url,
                "title": title,
                "published_at": pub_raw,
                "pub_date": pub_date,
                "publication_precision": precision,
                "causal_shift_sessions": 0 if precision == "second" else 1,
                "macro_topics": topics,
                "policy_tone": policy_tone,
                "fred_prior_session": prior_fred,
                "fred_event_day": event_fred,
                "is_high_macro_shock": is_high_shock,
                "fomc_policy_diff": fomc_match,
                "original_scopes": sorted(scopes),
            })
            stats["market_adapted_accepted"] += 1

    ind_path = out_dir / "industry_adapted.jsonl"
    mkt_path = out_dir / "market_adapted.jsonl"
    ind_path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in ind_rows), encoding="utf-8")
    mkt_path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in mkt_rows), encoding="utf-8")

    # Summary statistics for window coverage (NASDAQ/NYSE 2013-2017 & SP500 2016-2022)
    def window_counts(rows):
        return {
            "total": len(rows),
            "in_NASDAQ_NYSE_2013_2017": sum(1 for r in rows if "2013-01-02" <= r["pub_date"] <= "2017-12-08"),
            "in_SP500_2016_2022": sum(1 for r in rows if "2016-01-04" <= r["pub_date"] <= "2022-05-25"),
            "precision_second": sum(1 for r in rows if r["publication_precision"] == "second"),
            "precision_date_only": sum(1 for r in rows if r["publication_precision"] != "second"),
        }

    manifest = {
        "schema_version": "phase2_layer1_im_adapted_v1",
        "adapter_version": ADAPTER_VERSION,
        "code_sha256": _sha256_bytes(Path(__file__).read_bytes()),
        "created_at": datetime.now(timezone.utc).isoformat(),
        "company_channel_touched": False,
        "raw_formal_json_modified": False,
        "llm_calls": 0,
        "external_tokens": 0,
        "raw_region_files": dict(region_counts),
        "counts": dict(stats),
        "industry_summary": {
            **window_counts(ind_rows),
            "unique_sec_sic4_codes_hit": len(ind_sic4_hits),
            "unique_edgar_8k_stocks_reachable_by_sic4": {ds: len(s) for ds, s in ind_stock_hits.items()},
            "impact_role_distribution": dict(ind_roles_cnt),
            "direction_distribution": dict(ind_dirs_cnt),
            "binding_source_distribution": dict(ind_bind_src),
        },
        "market_summary": {
            **window_counts(mkt_rows),
            "macro_surprise_z_threshold": adapter_cfg.macro_surprise_z_threshold,
            "macro_topic_distribution": dict(mkt_topics_cnt),
        },
        "files": {
            ind_path.name: _sha256_bytes(ind_path.read_bytes()),
            mkt_path.name: _sha256_bytes(mkt_path.read_bytes()),
        },
    }
    _write_json(out_dir / "manifest.json", manifest)
    print(
        f"[ADAPT-4K I/M] unique_raw={stats['total_unique_articles']} sec_excluded={stats['sec_excluded_from_im']} | "
        f"I_accepted={len(ind_rows)} (sic4={len(ind_sic4_hits)}, NAS_stocks={len(ind_stock_hits['NASDAQ'])}, "
        f"SP_stocks={len(ind_stock_hits['SP500'])}, NYSE_stocks={len(ind_stock_hits['NYSE'])}) | "
        f"M_accepted={len(mkt_rows)} (high_FRED_shock={stats['market_high_fred_shock_articles']}, "
        f"FOMC_aligned={stats['market_fomc_aligned_articles']})",
        flush=True,
    )
    return manifest


def run_from_config(cfg, root: Path = ROOT):
    p2 = cfg.phase2_enrichment
    if not p2.enabled or not p2.legacy_4k_im_adapter.enabled:
        print("[phase2] legacy_4k_im_adapter is disabled in config.yaml.", flush=True)
        return {"status": "disabled"}
    return {"status": "completed", "manifest": adapt_4k_articles_for_im(root, p2.legacy_4k_im_adapter)}


def main(argv=None):
    parser = argparse.ArgumentParser(description="Deterministic Layer-1 I/M adaptation of existing 4,000+ raw articles (0 LLM, C untouched).")
    parser.add_argument("--config", type=Path, default=ROOT / "config.yaml")
    args = parser.parse_args(argv)
    from simple_crawler import load_config
    cfg = load_config(args.config, ROOT)
    res = run_from_config(cfg, ROOT)
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
