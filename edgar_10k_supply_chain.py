"""Phase 2 Industry Enricher: SEC 10-K Directed Supply-Chain Collector (customer -> supplier).

Extracts ASC 280 major-customer concentration disclosures (>=10% revenue) from historical
SEC 10-K / 10-K/A filings for verified CIKs in StockMixer stock pools (NASDAQ/SP500/NYSE).

Design guarantees:
  - Strictly read-only toward formal crawler JSONs (`data/US`, `data/GLOBAL`) and crawler state.
  - Reuses verified `data_enriched/edgar_8k/<market>/cik_resolution.jsonl` and `.runtime/edgar_8k/cache`.
  - Strict PIT timestamps: every directed edge carries `filing_date` and `accepted_at` (US/Eastern).
  - Zero ticker hallucination: customer entities are matched ONLY against verified universe CIKs
    with explicit verbatim `evidence_quote` + numeric percentage check.
  - Fully toggleable and reversible via `phase2_enrichment.edgar_10k_supply_chain` in `config.yaml`.
"""
import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import gzip
import hashlib
import json
import re
import sys
import threading
import time
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent
COLLECTOR_VERSION = "edgar_10k_supply_chain_v1"
FORMS_10K = ("10-K", "10-K/A")
EASTERN = ZoneInfo("America/New_York")

# Minimal legal entity endings only (never strip distinguishing business nouns like Bancorp/Brands/Stores!)
CORP_SUFFIX_RE = re.compile(
    r"(?:,?\s+(?:inc\.?|incorporated|corp\.?|corporation|co\.?|company|ltd\.?|limited|"
    r"plc|llc|l\.l\.c\.|lp|l\.p\.|n\.v\.|s\.a\.|ag|se))+\s*$",
    re.I,
)

# Generic English words that must NOT be matched as standalone single-word customer aliases
AMBIGUOUS_SINGLE_WORDS = frozenset({
    "apple", "target", "coach", "gap", "visa", "ford", "next", "box", "square", "snap",
    "unity", "shell", "chase", "ally", "block", "core", "crown", "delta", "direct",
    "dish", "dollar", "duke", "eagle", "east", "first", "five", "flex", "focus",
    "fossil", "fox", "frontier", "general", "giant", "global", "gold", "grace", "grant",
    "great", "green", "guess", "hall", "health", "heart", "help", "henry", "high",
    "home", "hope", "horizon", "hub", "ideal", "impact", "index", "info", "insight",
    "integrated", "inter", "iron", "island", "jack", "jet", "john", "joint", "key",
    "king", "knight", "land", "large", "leader", "legacy", "level", "liberty", "life",
    "light", "line", "link", "live", "logic", "long", "low", "main", "major", "market",
    "marsh", "master", "matrix", "max", "media", "medical", "merit", "metro", "micro",
    "mid", "miller", "mobile", "modern", "monarch", "money", "moody", "morgan", "motor",
    "national", "natural", "net", "network", "new", "noble", "north", "northern",
    "nova", "ocean", "office", "oil", "old", "omni", "one", "open", "oracle", "orange",
    "origin", "pacific", "park", "partner", "path", "peak", "people", "pet", "phoenix",
    "pilot", "pioneer", "planet", "plus", "point", "pool", "port", "post", "power",
    "premier", "price", "prime", "pro", "progress", "public", "pulse", "pure", "quest",
    "quick", "range", "rapid", "ray", "real", "red", "regal", "region", "republic",
    "resource", "retail", "rich", "right", "river", "road", "rock", "ross", "royal",
    "safe", "sage", "sally", "sand", "scale", "scott", "sea", "search", "select",
    "service", "seven", "share", "shield", "shop", "signal", "silver", "simple",
    "sky", "smart", "smith", "solar", "solid", "sonic", "sound", "source", "south",
    "southern", "spark", "spectra", "speed", "spirit", "spring", "standard", "star",
    "state", "steel", "step", "sterling", "stone", "store", "storm", "strategic",
    "stream", "summit", "sun", "super", "sure", "swift", "switch", "symbol", "sync",
    "synergy", "system", "table", "team", "tech", "terra", "texas", "third", "three",
    "tide", "time", "titan", "total", "tower", "trade", "trans", "tree", "trend",
    "tri", "trinity", "triple", "true", "trust", "two", "ultra", "union", "united",
    "universal", "urban", "value", "vector", "venture", "veritas", "vertex", "view",
    "virgin", "vision", "vista", "vital", "wave", "way", "wealth", "web", "well",
    "west", "western", "white", "wide", "will", "wing", "wise", "wood", "work",
    "world", "worth", "zenith", "zero", "zone",
})

# High-frequency unambiguous major-buyer brand aliases mapped to canonical SEC core tokens.
# Each alias is ONLY activated if a verified universe CIK actually owns that exact canonical name.
KNOWN_BRAND_ALIASES = {
    "wal mart": ["walmart", "wal-mart", "wal-mart stores", "walmart inc"],
    "walmart": ["walmart", "wal-mart", "wal-mart stores", "walmart inc"],
    "apple": ["apple inc", "apple computer"],
    "amazon com": ["amazon.com", "amazon"],
    "at t": ["at&t", "at&t inc", "at&t mobility"],
    "verizon communications": ["verizon", "verizon wireless"],
    "home depot": ["home depot", "the home depot"],
    "target": ["target corp", "target corporation", "target stores"],
    "best buy": ["best buy", "best buy co"],
    "costco wholesale": ["costco", "costco wholesale"],
    "lowes": ["lowe's", "lowes"],
    "walgreens boots alliance": ["walgreens", "walgreen co"],
    "walgreen": ["walgreens", "walgreen co"],
    "cvs health": ["cvs", "cvs health", "cvs caremark"],
    "cvs caremark": ["cvs", "cvs health", "cvs caremark"],
    "mckesson": ["mckesson", "mckesson corporation"],
    "cardinal health": ["cardinal health"],
    "amerisourcebergen": ["amerisourcebergen", "cencora"],
    "general motors": ["general motors", "gm"],
    "ford motor": ["ford motor", "ford motor company"],
    "boeing": ["boeing", "the boeing company"],
    "lockheed martin": ["lockheed martin"],
    "northrop grumman": ["northrop grumman"],
    "raytheon": ["raytheon"],
    "general dynamics": ["general dynamics"],
    "general electric": ["general electric"],
    "hewlett packard": ["hewlett-packard", "hewlett packard", "hp inc"],
    "hp": ["hewlett-packard", "hewlett packard", "hp inc"],
    "international business machines": ["ibm", "international business machines"],
    "microsoft": ["microsoft", "microsoft corporation"],
    "cisco": ["cisco", "cisco systems"],
    "intel": ["intel", "intel corporation"],
    "alphabet": ["google", "google inc", "alphabet inc"],
    "google": ["google", "google inc", "alphabet inc"],
    "meta platforms": ["facebook", "meta platforms"],
    "facebook": ["facebook", "facebook inc"],
    "comcast": ["comcast", "comcast corporation"],
    "walt disney": ["walt disney", "disney"],
    "kroger": ["kroger", "the kroger co"],
    "exxon mobil": ["exxonmobil", "exxon mobil"],
    "chevron": ["chevron", "chevron corporation"],
    "conocophillips": ["conocophillips"],
    "unitedhealth": ["unitedhealth", "unitedhealthcare"],
    "pfizer": ["pfizer"],
    "johnson johnson": ["johnson & johnson"],
    "procter gamble": ["procter & gamble"],
    "coca cola": ["coca-cola", "the coca-cola company"],
    "pepsico": ["pepsico"],
    "nike": ["nike"],
    "nvidia": ["nvidia"],
    "qualcomm": ["qualcomm"],
    "broadcom": ["broadcom"],
    "texas instruments": ["texas instruments"],
    "honeywell": ["honeywell"],
    "caterpillar": ["caterpillar"],
    "deere": ["john deere", "deere & company"],
    "fedex": ["fedex"],
    "united parcel": ["united parcel service"],
    "t mobile us": ["t-mobile", "t-mobile us"],
    "sprint": ["sprint", "sprint nextel"],
    "dish network": ["dish network"],
    "charter communications": ["charter communications"],
    "jpmorgan chase": ["jpmorgan", "jpmorgan chase", "jp morgan"],
    "bank of america": ["bank of america"],
    "wells fargo": ["wells fargo"],
    "citigroup": ["citigroup"],
    "goldman sachs": ["goldman sachs"],
    "morgan stanley": ["morgan stanley"],
    "berkshire hathaway": ["berkshire hathaway"],
    "dell": ["dell inc", "dell technologies"],
    "oracle": ["oracle corporation", "oracle corp"],
    "salesforce": ["salesforce", "salesforce.com"],
    "netflix": ["netflix"],
    "tesla": ["tesla motors", "tesla inc", "tesla"],
    "sony": ["sony", "sony corporation", "sony interactive entertainment"],
    "starbucks": ["starbucks"],
    "mcdonalds": ["mcdonald's", "mcdonalds"],
    "express scripts": ["express scripts"],
    "cigna": ["cigna", "cigna corporation"],
    "anthem": ["anthem inc", "elevance health"],
    "humana": ["humana", "humana inc"],
    "hca healthcare": ["hca healthcare", "hca inc"],
    "hca": ["hca healthcare", "hca inc"],
    "sysco": ["sysco", "sysco corporation"],
    "dollar general": ["dollar general"],
    "dollar tree": ["dollar tree"],
    "tjx": ["tjx", "tjx companies"],
    "macys": ["macy's", "macys"],
    "kohls": ["kohl's", "kohls"],
    "nordstrom": ["nordstrom"],
    "autozone": ["autozone"],
    "oreilly automotive": ["o'reilly automotive", "o'reilly"],
    "advance auto parts": ["advance auto parts"],
    "delta air lines": ["delta air lines"],
    "united airlines": ["united airlines", "united continental"],
    "united continental": ["united airlines", "united continental"],
    "american airlines": ["american airlines"],
    "southwest airlines": ["southwest airlines"],
    "phillips 66": ["phillips 66"],
    "valero energy": ["valero", "valero energy"],
    "marathon petroleum": ["marathon petroleum"],
    "duke energy": ["duke energy"],
    "nextera energy": ["nextera energy", "florida power & light"],
    "abbvie": ["abbvie"],
    "merck": ["merck & co"],
    "eli lilly": ["eli lilly"],
    "bristol myers squibb": ["bristol-myers squibb", "bristol myers squibb"],
    "amgen": ["amgen"],
    "medtronic": ["medtronic"],
    "thermo fisher scientific": ["thermo fisher", "thermo fisher scientific"],
    "3m": ["3m company"],
    "applied materials": ["applied materials"],
    "micron technology": ["micron technology"],
    "western digital": ["western digital"],
    "seagate technology": ["seagate"],
    "hewlett packard enterprise": ["hewlett packard enterprise", "hewlett-packard enterprise", "hpe"],
    "mondelez": ["mondelez"],
    "kraft heinz": ["kraft heinz"],
    "general mills": ["general mills"],
    "kellogg": ["kellogg"],
    "tyson foods": ["tyson foods"],
    "yum brands": ["yum! brands", "yum brands"],
    "paccar": ["paccar"],
    "cummins": ["cummins"],
    "whirlpool": ["whirlpool"],
    "lennar": ["lennar"],
    "d r horton": ["d.r. horton", "dr horton"],
    "dr horton": ["d.r. horton", "dr horton"],
    "sherwin williams": ["sherwin-williams", "sherwin williams"],
    "w w grainger": ["grainger", "w.w. grainger"],
    "fastenal": ["fastenal"],
    "state street": ["state street"],
    "blackrock": ["blackrock"],
    "charles schwab": ["charles schwab"],
    "visa": ["visa inc"],
    "mastercard": ["mastercard"],
    "paypal": ["paypal"],
    "american express": ["american express"],
}

# Sentences discussing gross margin / inventory / tax / geographic breakdowns without customer revenue share
NON_CUSTOMER_SENT_RE = re.compile(
    r"\b(?:gross\s+margin|operating\s+margin|effective\s+tax\s+rate|income\s+tax|"
    r"windows\s*\d+|android|ios|operating\s+system)\b",
    re.I,
)

CUSTOMER_CUE_RE = re.compile(
    r"\b(?:major\s+customers?|significant\s+customers?|largest\s+customers?|"
    r"customer\s+concentration|concentration\s+of\s+(?:credit\s+risk|customers?|revenue|sales)|"
    r"single\s+customer|one\s+customer|two\s+customers|three\s+customers|"
    r"accounted\s+for|represented|comprised|constituted)\b",
    re.I,
)
REVENUE_CUE_RE = re.compile(
    r"\b(?:revenues?|net\s+sales|total\s+sales|gross\s+sales|consolidated\s+sales|"
    r"product\s+sales|accounts?\s+receivable|trade\s+receivables?)\b",
    re.I,
)
CUSTOMER_WORD_RE = re.compile(
    r"\b(?:customers?|distributors?|retailers?|oem|oems|purchasers?|buyers?|clients?|"
    r"wholesalers?|carriers?|resellers?|accounted\s+for)\b",
    re.I,
)
PCT_RE = re.compile(r"(?<!\d)(\d{1,2}(?:\.\d{1,2})?|100(?:\.0{1,2})?)\s*(?:%|percent\b)", re.I)
GOVT_CUSTOMER_RE = re.compile(
    r"\b(?:u\.?\s*s\.?\s+government|united\s+states\s+government|department\s+of\s+defense|"
    r"federal\s+government|medicare|medicaid|u\.?\s*s\.?\s+navy|u\.?\s*s\.?\s+army|u\.?\s*s\.?\s+air\s+force)\b",
    re.I,
)
UNNAMED_CUSTOMER_RE = re.compile(
    r"\b(?:customer\s+[A-F1-5]\b|one\s+customer|two\s+customers|three\s+customers|"
    r"a\s+single\s+customer|our\s+largest\s+customer|no\s+(?:single\s+)?customer)\b",
    re.I,
)
NO_CUSTOMER_RE = re.compile(
    r"\bno\s+(?:other\s+)?(?:single\s+|individual\s+|one\s+)?customer\s+(?:accounted|represented|exceeded|comprised)\b",
    re.I,
)
TABLE_INTRO_RE = re.compile(
    r"(?:\b(?:following\s+table|table\s+below|summarizes|sets\s+forth|below\s+table)\b|:\s*$)",
    re.I,
)
TABLE_STOP_RE = re.compile(
    r"^(?:note\s+\d+|item\s+\d+|the\s+following\s+table\b|total\b|see\s+note\b)",
    re.I,
)
TABLE_SKIP_ROW_RE = re.compile(
    r"^(?:total|all\s+other|other\s+customers|other\s+countries|united\s+states|less\s+than|\*)",
    re.I,
)
SENT_SPLIT_RE = re.compile(r"(?<!\bInc)(?<!\bCorp)(?<!\bCo)(?<!\bLtd)(?<=[.!?])\s+(?=[A-Z0-9\"“])")


def extract_10k_visible_text(raw: bytes) -> str:
    """Fast lxml visible-text extractor for 10-K HTML/iXBRL that preserves spaces between table cells."""
    import lxml.html as lh
    from web_sources import decode_html

    tree = lh.fromstring(decode_html(raw).encode("utf-8", errors="replace"))
    for node in tree.xpath(
        "//script|//style|//head|//*[name()='ix:header']|"
        "//*[contains(translate(@style,'NONE','none'),'display:none')]"
    ):
        node.drop_tree()
    for node in tree.xpath("//td|//th|//span"):
        node.tail = " " + (node.tail or "")
    for node in tree.xpath("//br|//p|//div|//tr|//li|//h1|//h2|//h3|//h4|//table"):
        node.tail = "\n" + (node.tail or "")
    text = tree.text_content().replace("\xa0", " ")
    lines = [re.sub(r"[ \t\r\f\v]+", " ", line).strip() for line in text.split("\n")]
    return "\n".join(line for line in lines if line)


def _norm_core(name: str) -> str:
    s = re.sub(r"['’`]", "", str(name or "").lower())
    s = re.sub(r"&", " and ", s)
    s = CORP_SUFFIX_RE.sub("", s)
    s = re.sub(r"[^a-z0-9]+", " ", s).strip()
    s = re.sub(r"^the\s+", "", s)
    return s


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
    with path.open(encoding="utf-8") as stream:
        return [json.loads(line) for line in stream if line.strip()]


def load_verified_universe(resolution_root: Path, window_overrides: dict):
    """Build verified universe of CIK -> company records & deterministic name matchers across all pools."""
    by_cik = {}
    by_dataset = defaultdict(list)

    for ds, win in window_overrides.items():
        rdir = win.resolution_dir if hasattr(win, "resolution_dir") else win["resolution_dir"]
        rpath = resolution_root / rdir / "cik_resolution.jsonl"
        if not rpath.is_file():
            continue
        for row in _read_jsonl(rpath):
            if row.get("status") != "verified" or not row.get("cik"):
                continue
            cik = str(row["cik"]).zfill(10)
            entry = {
                "dataset": row["dataset"],
                "stock_uid": row["stock_uid"],
                "ticker": row["ticker"],
                "array_index": row["array_index"],
                "cik": cik,
                "pool_company_name": row.get("pool_company_name") or "",
                "sec_names": (row.get("checks") or {}).get(cik, {}).get("sec_names") or [],
            }
            by_dataset[ds].append(entry)
            rec = by_cik.setdefault(cik, {
                "cik": cik,
                "tickers": set(),
                "stock_uids": set(),
                "datasets": set(),
                "names": set(),
            })
            rec["tickers"].add(row["ticker"])
            rec["stock_uids"].add(row["stock_uid"])
            rec["datasets"].add(row["dataset"])
            if entry["pool_company_name"]:
                rec["names"].add(entry["pool_company_name"])
            for sn in entry["sec_names"]:
                if sn:
                    rec["names"].add(sn)

    phrase_to_ciks = defaultdict(set)
    # Track phrases that came from explicit KNOWN_BRAND_ALIASES (allowed as 1-word capitalized matches)
    curated_single_words = set()
    for cik, rec in by_cik.items():
        for raw_name in rec["names"]:
            clean_full = re.sub(r"\s+", " ", raw_name).strip()
            if len(clean_full) >= 6 and len(clean_full.split()) >= 2:
                phrase_to_ciks[clean_full.lower()].add(cik)
            core = _norm_core(raw_name)
            if not core:
                continue
            tokens = core.split()
            # Keep multi-word legal cores (>=2 words, >=7 chars); NEVER generate generic 1-word aliases from arbitrary names!
            if len(tokens) >= 2 and len(core) >= 7:
                phrase_to_ciks[core].add(cik)
            # Activate curated unambiguous major-buyer brand aliases ONLY for verified CIK owners
            core_no_and = re.sub(r"\band\b", "", core)
            core_no_and = re.sub(r"\s+", " ", core_no_and).strip()
            # Also strip trailing broad words ONLY when looking up KNOWN_BRAND_ALIASES keys
            core_brand = re.sub(
                r"\s+(?:holdings?|group|stores|brands|systems|technologies|technology|motors?|communications?)$",
                "",
                core_no_and,
            ).strip()
            for key in (core, core_no_and, core_brand):
                if key in KNOWN_BRAND_ALIASES:
                    for alias in KNOWN_BRAND_ALIASES[key]:
                        al = alias.lower()
                        phrase_to_ciks[al].add(cik)
                        if len(al.split()) == 1:
                            curated_single_words.add(al)

    compiled = []
    for phrase, ciks in phrase_to_ciks.items():
        if len(ciks) != 1:
            continue
        cik = next(iter(ciks))
        if len(phrase) <= 3:
            pat = re.compile(r"(?<![A-Za-z0-9])" + re.escape(phrase.upper()) + r"(?![A-Za-z0-9])")
        elif phrase in curated_single_words:
            # Single-word curated brands MUST be capitalized in 10-K text (blocks lowercase English false matches)
            cap = phrase[0].upper() + re.escape(phrase[1:])
            pat = re.compile(r"(?<![A-Za-z0-9])(?:" + cap + r"|" + re.escape(phrase.upper()) + r")(?![A-Za-z0-9])")
        else:
            esc = re.escape(phrase).replace(r"\ ", r"[\s\-]+")
            pat = re.compile(r"(?<![A-Za-z0-9])" + esc + r"(?![A-Za-z0-9])", re.I)
        compiled.append((phrase, cik, pat))
    compiled.sort(key=lambda x: (-len(x[0]), x[0]))
    return by_cik, dict(by_dataset), compiled


def _strip_negative_customer_sentences(para: str) -> str:
    kept = [s for s in SENT_SPLIT_RE.split(para) if s.strip() and not NO_CUSTOMER_RE.search(s)]
    return " ".join(kept).strip()


def extract_customer_paragraphs(visible_text_str: str, min_revenue_pct: float = 10.0):
    """Extract candidate major-customer concentration paragraphs AND following table blocks from 10-K text."""
    lines = [ln.strip() for ln in visible_text_str.split("\n") if ln.strip()]
    # Preserve natural block breaks (headings/tables) while keeping compact multi-line paragraphs intact
    paragraphs = []  # list of (para_text, end_line_idx)
    buf = []
    buf_len = 0
    for li, ln in enumerate(lines):
        is_heading = len(ln) < 70 and (ln.endswith(":") or (not ln.endswith(".") and ln.istitle()))
        if buf and (is_heading or buf_len + len(ln) > 900 or len(ln) > 120):
            paragraphs.append((" ".join(buf), li - 1))
            buf, buf_len = [ln], len(ln)
        else:
            buf.append(ln)
            buf_len += len(ln) + 1
    if buf:
        paragraphs.append((" ".join(buf), len(lines) - 1))

    hits = []
    seen = set()
    for raw_para, end_li in paragraphs:
        if len(raw_para) < 40:
            continue
        para = _strip_negative_customer_sentences(raw_para)
        if len(para) < 35:
            continue
        if not CUSTOMER_WORD_RE.search(para):
            continue
        if not REVENUE_CUE_RE.search(para):
            continue
        if not CUSTOMER_CUE_RE.search(para):
            continue
        # Capture short table rows immediately following a major-customer table introducer
        table_lines = []
        if TABLE_INTRO_RE.search(para):
            t_chars = 0
            for nxt in lines[end_li + 1 : end_li + 16]:
                if len(nxt) > 160 or TABLE_STOP_RE.match(nxt):
                    if table_lines and TABLE_STOP_RE.match(nxt):
                        break
                    if len(nxt) > 160:
                        break
                table_lines.append(nxt)
                t_chars += len(nxt) + 1
                if t_chars > 900:
                    break
        combined = para + ("\n" + "\n".join(table_lines) if table_lines else "")
        pcts = [float(m.group(1)) for m in PCT_RE.finditer(combined)]
        qualifying = [p for p in pcts if min_revenue_pct <= p <= 100.0]
        if not qualifying:
            continue
        key = hashlib.sha256(combined.encode("utf-8")).hexdigest()[:16]
        if key in seen:
            continue
        seen.add(key)
        hits.append({
            "paragraph": para,
            "table_lines": table_lines,
            "qualifying_pcts": qualifying,
            "is_receivable_only": bool(
                re.search(r"\breceivable", para, re.I)
                and not re.search(r"\b(?:revenue|net\s+sales|total\s+sales|gross\s+sales|consolidated\s+sales|product\s+sales)\b", para, re.I)
            ),
            "govt_customer": bool(GOVT_CUSTOMER_RE.search(combined)),
            "unnamed_customer": bool(UNNAMED_CUSTOMER_RE.search(combined)),
        })
    return hits


def _nearest_pct(para: str, span_start: int, span_end: int, min_pct: float):
    best = None
    best_dist = 10**9
    for m in PCT_RE.finditer(para):
        val = float(m.group(1))
        if not (min_pct <= val <= 100.0):
            continue
        dist = min(abs(m.start() - span_end), abs(span_start - m.end()))
        if dist < best_dist:
            best_dist = dist
            best = val
    return best, best_dist


def _excerpt_around(para: str, start: int, end: int, limit: int = 380) -> str:
    if len(para) <= limit:
        return para
    mid = (start + end) // 2
    lo = max(0, mid - limit // 2)
    hi = min(len(para), lo + limit)
    lo = max(0, hi - limit)
    return para[lo:hi].strip()


def build_token_index(compiled_matchers: list):
    """Group compiled matchers by first alphanumeric token (lowercase) for ~50x faster matching."""
    idx = defaultdict(list)
    for item in compiled_matchers:
        phrase = item[0]
        toks = re.findall(r"[a-z0-9]+", phrase.lower())
        if toks:
            idx[toks[0]].append(item)
    return idx


def match_customers_in_paragraph(
    para_info: dict,
    supplier_cik: str,
    compiled_matchers: list,
    universe_by_cik: dict,
    min_revenue_pct: float = 10.0,
    token_index: dict | None = None,
):
    """Deterministically match verified universe customer CIKs inside sentences that express customer share."""
    para = para_info["paragraph"]
    sentences = [s.strip() for s in SENT_SPLIT_RE.split(para) if s.strip()]
    found_by_cik = {}
    for sent in sentences:
        if NON_CUSTOMER_SENT_RE.search(sent):
            continue
        # Require same-sentence customer share context
        sent_pcts = [float(m.group(1)) for m in PCT_RE.finditer(sent) if min_revenue_pct <= float(m.group(1)) <= 100.0]
        if not sent_pcts:
            continue
        if not (CUSTOMER_CUE_RE.search(sent) or REVENUE_CUE_RE.search(sent)):
            continue
        if token_index is not None:
            sent_tokens = set(re.findall(r"[a-z0-9]+", sent.lower()))
            candidates = []
            for tk in sent_tokens:
                if tk in token_index:
                    candidates.extend(token_index[tk])
            candidates.sort(key=lambda x: (-len(x[0]), x[0]))
        else:
            candidates = compiled_matchers
        for phrase, cik, pat in candidates:
            if cik == supplier_cik or cik in found_by_cik:
                continue
            m = pat.search(sent)
            if not m:
                continue
            pct, dist = _nearest_pct(sent, m.start(), m.end(), min_revenue_pct)
            if pct is None or dist > 260:
                continue
            rec = universe_by_cik[cik]
            found_by_cik[cik] = {
                "customer_cik": cik,
                "customer_tickers": sorted(rec["tickers"]),
                "customer_stock_uids": sorted(rec["stock_uids"]),
                "customer_datasets": sorted(rec["datasets"]),
                "customer_name_matched": m.group(0),
                "matched_alias": phrase,
                "revenue_share_pct": pct,
                "is_receivable_only": para_info["is_receivable_only"],
                "evidence_quote": _excerpt_around(sent, m.start(), m.end()),
                "extraction_method": "deterministic_10k_major_customer_v1",
            }
    # Also scan verified major-customer table rows attached to table-introducer paragraphs
    for trow in para_info.get("table_lines") or []:
        if TABLE_SKIP_ROW_RE.match(trow) or NON_CUSTOMER_SENT_RE.search(trow) or NO_CUSTOMER_RE.search(trow):
            continue
        row_pcts = [float(m.group(1)) for m in PCT_RE.finditer(trow) if min_revenue_pct <= float(m.group(1)) <= 100.0]
        if not row_pcts:
            continue
        if token_index is not None:
            rtokens = set(re.findall(r"[a-z0-9]+", trow.lower()))
            candidates = []
            for tk in rtokens:
                if tk in token_index:
                    candidates.extend(token_index[tk])
            candidates.sort(key=lambda x: (-len(x[0]), x[0]))
        else:
            candidates = compiled_matchers
        for phrase, cik, pat in candidates:
            if cik == supplier_cik or cik in found_by_cik:
                continue
            m = pat.search(trow)
            if not m:
                continue
            pct, dist = _nearest_pct(trow, m.start(), m.end(), min_revenue_pct)
            if pct is None or dist > 160:
                continue
            rec = universe_by_cik[cik]
            found_by_cik[cik] = {
                "customer_cik": cik,
                "customer_tickers": sorted(rec["tickers"]),
                "customer_stock_uids": sorted(rec["stock_uids"]),
                "customer_datasets": sorted(rec["datasets"]),
                "customer_name_matched": m.group(0),
                "matched_alias": phrase,
                "revenue_share_pct": pct,
                "is_receivable_only": para_info["is_receivable_only"],
                "evidence_quote": f"{para[:200]} | ROW: {trow[:160]}",
                "extraction_method": "deterministic_10k_major_customer_table_v1",
            }
    return list(found_by_cik.values())


def _normalize_accepted_iso(raw_acceptance: str, filing_date: str):
    """Convert SEC submissions acceptanceDateTime (UTC 'Z') to US/Eastern ISO string."""
    if raw_acceptance:
        try:
            dt = datetime.fromisoformat(str(raw_acceptance).replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(EASTERN).isoformat(), "second"
        except ValueError:
            pass
    return filing_date, "date"


def list_10k_filings(edgar, cik: str, start: str, end: str, max_filings: int = 10):
    """Return 10-K / 10-K/A filings for `cik` within [start, end], reading cached submissions + history files."""
    from edgar_8k import submission_rows

    sub = edgar.submissions(cik)
    rows = submission_rows(sub.get("filings", {}).get("recent", {}), cik, start, end, forms=FORMS_10K)
    for hist in sub.get("filings", {}).get("files", []):
        h_from = hist.get("filingFrom") or "0000"
        h_to = hist.get("filingTo") or "9999"
        if h_from <= end and h_to >= start:
            fname = hist["name"]
            hdata = edgar.json_cached(f"https://data.sec.gov/submissions/{fname}", fname)
            rows.extend(submission_rows(hdata, cik, start, end, forms=FORMS_10K))
    # Deduplicate by accession, newest/chronological order
    seen = {}
    for r in rows:
        seen[r["accession"]] = r
    ordered = sorted(seen.values(), key=lambda x: (x["filing_date"], x["accession"]))
    return ordered[:max_filings]


def _fetch_10k_html_cached(edgar, cache_dir: Path, cik: str, accession: str, primary_doc: str):
    """Fetch primary 10-K HTML with compact gzip disk caching under `.runtime/edgar_10k/cache/`."""
    acc_nodash = accession.replace("-", "")
    cpath_gz = cache_dir / f"{cik}_{acc_nodash}.htm.gz"
    cpath_raw = cache_dir / f"{cik}_{acc_nodash}.htm"
    if cpath_gz.is_file():
        return gzip.decompress(cpath_gz.read_bytes()), True
    if cpath_raw.is_file():
        return cpath_raw.read_bytes(), True
    if not primary_doc:
        return None, False
    # Strip any XBRL inline prefix like "ix?doc=/"
    doc = primary_doc.lstrip("/")
    url = f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/{acc_nodash}/{doc}"
    raw, _ = edgar.get(url)
    cache_dir.mkdir(parents=True, exist_ok=True)
    tmp = cache_dir / f"{cik}_{acc_nodash}.{threading.get_ident()}.tmp"
    tmp.write_bytes(gzip.compress(raw, compresslevel=5))
    tmp.replace(cpath_gz)
    return raw, False


def _qwen_disambiguate_customers(ollama_cfg, para: str, supplier_cik: str, universe_by_cik: dict, min_revenue_pct: float):
    """Optional local Ollama qwen3:8b disambiguation for major-customer paragraphs, strictly bounded to verified CIKs."""
    import requests
    words = {w for w in re.findall(r"[a-z]{4,}", para.lower()) if w not in AMBIGUOUS_SINGLE_WORDS}
    if not words:
        return []
    scored = []
    for cik, rec in universe_by_cik.items():
        if cik == supplier_cik:
            continue
        name_words = {w for nm in rec["names"] for w in re.findall(r"[a-z]{4,}", nm.lower()) if w not in AMBIGUOUS_SINGLE_WORDS}
        hit = len(words & name_words)
        if hit > 0:
            scored.append((-hit, cik, sorted(rec["names"])[0], sorted(rec["tickers"])[0]))
    if not scored:
        return []
    scored.sort()
    cands = scored[:12]
    allowed = {c[1]: c for c in cands}
    cand_lines = "\n".join(f"- {cik}: {nm} ({tk})" for _, cik, nm, tk in cands)
    prompt = (
        "Extract ONLY major customers explicitly named in the SEC 10-K excerpt that accounted for >= "
        f"{min_revenue_pct}% of revenue. Choose customer_cik STRICTLY from candidates (never invent a CIK/ticker). "
        'Return JSON: {"customers": [{"customer_cik": "...", "revenue_share_pct": float, "quote": "exact substring"}]}. /no_think\n'
        f"CANDIDATES:\n{cand_lines}\nEXCERPT:\n{para[:1200]}"
    )
    try:
        resp = requests.post(
            f"{ollama_cfg.base_url.rstrip('/')}/api/generate",
            json={
                "model": ollama_cfg.model,
                "prompt": prompt,
                "stream": False,
                "format": "json",
                "options": {"temperature": 0.0, "seed": 1234, "num_predict": 400},
            },
            timeout=min(60, int(ollama_cfg.timeout_seconds)),
        )
        if resp.status_code != 200:
            return []
        body = json.loads(resp.json().get("response", "{}"))
        out = []
        for item in body.get("customers") or []:
            cik = str(item.get("customer_cik") or "").zfill(10)
            quote = str(item.get("quote") or "").strip()
            pct = float(item.get("revenue_share_pct") or 0.0)
            if cik not in allowed or len(quote) < 6 or quote.lower() not in para.lower():
                continue
            if not (min_revenue_pct <= pct <= 100.0):
                continue
            rec = universe_by_cik[cik]
            out.append({
                "customer_cik": cik,
                "customer_tickers": sorted(rec["tickers"]),
                "customer_stock_uids": sorted(rec["stock_uids"]),
                "customer_datasets": sorted(rec["datasets"]),
                "customer_name_matched": allowed[cik][2],
                "matched_alias": "local_qwen_verified",
                "revenue_share_pct": pct,
                "is_receivable_only": False,
                "evidence_quote": quote[:380],
                "extraction_method": "local_qwen_verified_v1",
            })
        return out
    except Exception:
        return []


def collect_dataset_supply_chain(
    root: Path,
    sc_cfg,
    dataset: str,
    limit: int | None = None,
    ollama_cfg=None,
    workers: int = 4,
):
    """Collect directed 10-K major-customer edges for one dataset (resumable, thread-safe, config-driven)."""
    from edgar_8k import Edgar

    res_root = (root / sc_cfg.resolution_root).resolve()
    out_root = (root / sc_cfg.output_root).resolve()
    if dataset not in sc_cfg.window_overrides:
        raise ValueError(f"Dataset {dataset} not found in phase2_enrichment.edgar_10k_supply_chain.window_overrides")
    win = sc_cfg.window_overrides[dataset]
    out_dir = out_root / f"{dataset}_{win.start[:4]}_{win.end[:4]}"
    out_dir.mkdir(parents=True, exist_ok=True)
    cache_dir = root / ".runtime/edgar_10k/cache"
    cache_dir.mkdir(parents=True, exist_ok=True)

    universe_by_cik, by_dataset, compiled_matchers = load_verified_universe(res_root, sc_cfg.window_overrides)
    token_index = build_token_index(compiled_matchers)
    suppliers = by_dataset.get(dataset, [])
    # Deduplicate suppliers by CIK while keeping stock_uid list
    sup_by_cik = defaultdict(list)
    for s in suppliers:
        sup_by_cik[s["cik"]].append(s)
    cik_list = sorted(sup_by_cik.keys())
    if limit is not None and limit > 0:
        cik_list = cik_list[:limit]

    edges_path = out_dir / "supply_chain_edges.jsonl"
    snippets_path = out_dir / "customer_snippets.jsonl"
    errors_path = out_dir / "errors.jsonl"
    progress_path = out_dir / "processed_accessions.json"

    processed = set(json.loads(progress_path.read_text(encoding="utf-8"))) if progress_path.is_file() else set()
    new_edges = 0
    new_snippets = 0
    new_errors = 0
    filings_scanned = 0
    filings_skipped = 0

    edgar = Edgar(sc_cfg.interval_seconds, max_retries=sc_cfg.max_retries)
    # 2020-2022 iXBRL 10-Ks (esp. financials/utilities) can exceed 60MB; raise only for this local instance.
    if edgar.cfg.fetch.max_bytes < 150_000_000:
        edgar.cfg = edgar.cfg.model_copy(update={"fetch": edgar.cfg.fetch.model_copy(update={"max_bytes": 150_000_000})})

    def _process_one_cik(sup_cik: str):
        sup_rows = sup_by_cik[sup_cik]
        sup_uids = sorted({r["stock_uid"] for r in sup_rows})
        sup_tickers = sorted({r["ticker"] for r in sup_rows})
        sup_name = sup_rows[0]["pool_company_name"]
        cik_edges, cik_snips, cik_errs, cik_done = [], [], [], []
        scanned, skipped = 0, 0
        try:
            filings = list_10k_filings(edgar, sup_cik, win.start, win.end, max_filings=sc_cfg.max_filings_per_cik)
        except Exception as exc:
            cik_errs.append({"cik": sup_cik, "stage": "list_10k", "error": str(exc)[:240]})
            return cik_edges, cik_snips, cik_errs, cik_done, scanned, skipped

        for fl in filings:
            acc = fl["accession"]
            if acc in processed:
                skipped += 1
                continue
            try:
                raw, _ = _fetch_10k_html_cached(edgar, cache_dir, sup_cik, acc, fl["primary_document"])
                if not raw:
                    cik_done.append(acc)
                    continue
                text = extract_10k_visible_text(raw)
                paras = extract_customer_paragraphs(text, min_revenue_pct=sc_cfg.min_revenue_pct)
                accepted_at, precision = _normalize_accepted_iso(fl.get("submissions_acceptance_raw"), fl["filing_date"])
                scanned += 1
                matched_ciks_this_filing = set()
                for pinfo in paras:
                    matches = match_customers_in_paragraph(
                        pinfo, sup_cik, compiled_matchers, universe_by_cik,
                        min_revenue_pct=sc_cfg.min_revenue_pct, token_index=token_index,
                    )
                    if not matches and sc_cfg.use_local_qwen and ollama_cfg is not None and not pinfo["govt_customer"] and not pinfo["unnamed_customer"]:
                        matches = _qwen_disambiguate_customers(
                            ollama_cfg, pinfo["paragraph"], sup_cik, universe_by_cik, sc_cfg.min_revenue_pct
                        )
                    cik_snips.append({
                        "dataset": dataset,
                        "supplier_cik": sup_cik,
                        "supplier_stock_uids": sup_uids,
                        "supplier_tickers": sup_tickers,
                        "accession": acc,
                        "form": fl["form"],
                        "filing_date": fl["filing_date"],
                        "accepted_at": accepted_at,
                        "publication_precision": precision,
                        "qualifying_pcts": pinfo["qualifying_pcts"],
                        "is_receivable_only": pinfo["is_receivable_only"],
                        "govt_customer": pinfo["govt_customer"],
                        "unnamed_customer": pinfo["unnamed_customer"],
                        "matched_customer_ciks": [m["customer_cik"] for m in matches],
                        "paragraph_excerpt": (
                            pinfo["paragraph"][:320]
                            + (" | TABLE: " + " ; ".join(pinfo["table_lines"][:5])[:160] if pinfo.get("table_lines") else "")
                        ),
                    })
                    for m in matches:
                        if m["customer_cik"] in matched_ciks_this_filing:
                            continue
                        matched_ciks_this_filing.add(m["customer_cik"])
                        cik_edges.append({
                            "dataset": dataset,
                            "relation_type": "customer_to_supplier",
                            "direction": "customer_shock_propagates_to_supplier",
                            "supplier_cik": sup_cik,
                            "supplier_stock_uids": sup_uids,
                            "supplier_tickers": sup_tickers,
                            "supplier_name": sup_name,
                            "accession": acc,
                            "form": fl["form"],
                            "filing_date": fl["filing_date"],
                            "accepted_at": accepted_at,
                            "publication_precision": precision,
                            **m,
                        })
                cik_done.append(acc)
            except Exception as exc:
                cik_errs.append({"cik": sup_cik, "accession": acc, "stage": "parse_10k", "error": str(exc)[:240]})
        return cik_edges, cik_snips, cik_errs, cik_done, scanned, skipped

    t0 = time.time()
    n_workers = max(1, min(int(workers), len(cik_list) or 1))
    try:
        with edges_path.open("a", encoding="utf-8") as ef, \
             snippets_path.open("a", encoding="utf-8") as sf, \
             errors_path.open("a", encoding="utf-8") as errf:
            done_ciks = 0
            with ThreadPoolExecutor(max_workers=n_workers) as pool:
                futs = {pool.submit(_process_one_cik, cik): cik for cik in cik_list}
                for fut in as_completed(futs):
                    cik_edges, cik_snips, cik_errs, cik_done, sc_n, sk_n = fut.result()
                    for row in cik_edges:
                        ef.write(json.dumps(row, ensure_ascii=False) + "\n")
                    for row in cik_snips:
                        sf.write(json.dumps(row, ensure_ascii=False) + "\n")
                    for row in cik_errs:
                        errf.write(json.dumps(row, ensure_ascii=False) + "\n")
                    processed.update(cik_done)
                    new_edges += len(cik_edges)
                    new_snippets += len(cik_snips)
                    new_errors += len(cik_errs)
                    filings_scanned += sc_n
                    filings_skipped += sk_n
                    done_ciks += 1
                    if done_ciks % 10 == 0 or done_ciks == len(cik_list):
                        ef.flush(); sf.flush(); errf.flush()
                        _write_json(progress_path, sorted(processed))
                        elapsed = time.time() - t0
                        rate = done_ciks / max(elapsed, 0.1)
                        eta_min = (len(cik_list) - done_ciks) / max(rate, 1e-6) / 60.0
                        print(
                            f"[10-K {dataset}] {done_ciks}/{len(cik_list)} CIKs | scanned={filings_scanned} skipped={filings_skipped} "
                            f"snippets={new_snippets} edges={new_edges} errs={new_errors} sec_reqs={edgar.requests} "
                            f"elapsed={elapsed/60:.1f}m ETA={eta_min:.1f}m",
                            flush=True,
                        )
    finally:
        edgar.close()

    all_edges = _read_jsonl(edges_path)
    all_snippets = _read_jsonl(snippets_path)
    unique_suppliers = len({e["supplier_cik"] for e in all_edges})
    unique_customers = len({e["customer_cik"] for e in all_edges})
    unique_pairs = len({(e["customer_cik"], e["supplier_cik"]) for e in all_edges})
    top_customers = Counter(",".join(e["customer_tickers"]) for e in all_edges).most_common(10)
    manifest = {
        "schema_version": "edgar_10k_supply_chain_v1",
        "collector_version": COLLECTOR_VERSION,
        "code_sha256": _sha256_bytes(Path(__file__).read_bytes()),
        "created_at": datetime.now(timezone.utc).isoformat(),
        "dataset": dataset,
        "window": [win.start, win.end],
        "limit_ciks": limit,
        "ciks_attempted": len(cik_list),
        "processed_accessions": len(processed),
        "total_snippets": len(all_snippets),
        "total_edges": len(all_edges),
        "unique_supplier_ciks_with_edges": unique_suppliers,
        "unique_customer_ciks_matched": unique_customers,
        "unique_directed_pairs": unique_pairs,
        "top_customers": top_customers,
        "min_revenue_pct": sc_cfg.min_revenue_pct,
        "use_local_qwen": sc_cfg.use_local_qwen,
        "files": {
            p.name: _sha256_bytes(p.read_bytes())
            for p in (edges_path, snippets_path, errors_path)
            if p.is_file()
        },
    }
    _write_json(out_dir / "manifest.json", manifest)
    return manifest


def run_from_config(cfg, root: Path = ROOT, dataset: str | None = None, limit: int | None = None):
    p2 = cfg.phase2_enrichment
    if not p2.enabled or not p2.edgar_10k_supply_chain.enabled:
        print("[phase2] edgar_10k_supply_chain is disabled in config.yaml (set phase2_enrichment.enabled=true and edgar_10k_supply_chain.enabled=true to run).", flush=True)
        return {"status": "disabled"}
    sc = p2.edgar_10k_supply_chain
    targets = [dataset] if dataset else list(sc.datasets)
    results = {}
    for ds in targets:
        results[ds] = collect_dataset_supply_chain(root, sc, ds, limit=limit, ollama_cfg=cfg.ollama)
    return {"status": "completed", "datasets": results}


def main(argv=None):
    parser = argparse.ArgumentParser(description="Collect directed SEC 10-K major-customer supply-chain edges (Phase 2).")
    parser.add_argument("--config", type=Path, default=ROOT / "config.yaml")
    parser.add_argument("--dataset", choices=["NASDAQ", "SP500", "NYSE"], default=None)
    parser.add_argument("--limit", type=int, default=None, help="Cap verified CIKs per dataset (useful for fast smoke probe).")
    args = parser.parse_args(argv)
    from simple_crawler import load_config
    cfg = load_config(args.config, ROOT)
    res = run_from_config(cfg, ROOT, dataset=args.dataset, limit=args.limit)
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
