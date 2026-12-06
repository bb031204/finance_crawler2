"""Targeted EDGAR 8-K collection for a StockMixer stock pool, without any LLM.

resolve  stock -> CIK. Candidates come from SEC's current ticker table and from
         filer names in SEC's quarterly master indexes inside the window (the
         names as they were then, so delisted/renamed issuers are found). A CIK is
         accepted only if the issuer filed inside the window AND either SEC's
         issuer name / a window former name matches the pool name or both sources
         agree. More than one passing CIK is a reported conflict, never guessed.
collect  8-K and 8-K/A inside the window from data.sec.gov submissions (recent +
         history files) with Item codes. For each accession the index page gives
         the SEC "Accepted" time (US/Eastern, second precision) and documents; the
         press-release exhibit (EX-99.x) is preferred, else the main 8-K from its
         first Item heading. Only a bounded lead excerpt is kept for offline
         FinBERT encoding.

Outputs are a separate dataset (data_enriched/edgar_8k/<name>/); the formal news
JSON, crawler state/queue and audit files are not touched. Usage:

  python -X utf8 -B edgar_8k.py resolve --pool <stock_company_mapping.csv> --dataset NASDAQ \
      --start 2013-01-02 --end 2017-12-08 --output data_enriched/edgar_8k/NASDAQ_2013_2017
  python -X utf8 -B edgar_8k.py collect --output data_enriched/edgar_8k/NASDAQ_2013_2017
"""
import argparse
import csv
import json
import re
import sys
import threading
import time
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent
COLLECTOR_VERSION = "edgar_8k_v1"
EXCERPT_CHARS = 2000
NAME_MATCH = 0.6
FORMS = ("8-K", "8-K/A")
EASTERN = ZoneInfo("America/New_York")
STOP = {"inc", "incorporated", "corp", "corporation", "co", "company", "ltd", "limited", "plc", "llc", "lp",
        "sa", "nv", "ag", "se", "holdings", "holding", "group", "the", "class", "common", "stock", "shares",
        "ordinary", "ads", "adr", "new", "de", "del", "com", "intl", "international"}
ITEM_HEADING = re.compile(r"\bItem\s+\d\.\d{2}\b", re.I)


# ---------- pure helpers (unit tested) ----------

def name_tokens(name):
    text = re.sub(r"&", " and ", str(name or "").lower())
    text = re.sub(r"[^a-z0-9 ]", " ", text.replace("'", ""))
    return {token for token in text.split() if token not in STOP}


def name_score(left, right):
    a, b = name_tokens(left), name_tokens(right)
    if not a or not b:
        return 0.0
    return 1.0 if a == b else len(a & b) / len(a | b)


def window_names(submissions, start, end):
    """Issuer names in use during the window.

    The current SEC name counts only if it took effect before the window ended
    (it starts when the latest former name stopped); a later rename (e.g. a
    ticker/name taken over in 2022) must not match a 2013-2017 company.
    """
    former = submissions.get("formerNames") or []
    names = []
    current_from = max((str(item.get("to") or "")[:10] for item in former), default="")
    if not current_from or current_from <= end:
        names.append(submissions.get("name") or "")
    for item in former:
        left, right = str(item.get("from") or "")[:10], str(item.get("to") or "")[:10]
        if (not right or right >= start) and (not left or left <= end):
            names.append(item.get("name") or "")
    return [n for n in names if n]


def has_window_filing(submissions, start, end):
    recent = submissions.get("filings", {}).get("recent", {})
    if any(start <= day <= end for day in recent.get("filingDate", [])):
        return True
    return any((item.get("filingFrom") or "9999") <= end and (item.get("filingTo") or "0000") >= start
               for item in submissions.get("filings", {}).get("files", []))


def decide(candidates, evidence, pool_name):
    """candidates: {cik: set(sources)}; evidence: {cik: {'window': bool, 'names': [...]}}."""
    checks = {}
    for cik, sources in candidates.items():
        info = evidence.get(cik) or {}
        score = max((name_score(pool_name, n) for n in info.get("names", [])), default=0.0) if pool_name else 0.0
        agree = len(sources) >= 2
        checks[cik] = {"sources": sorted(sources), "name_score": round(score, 3), "sources_agree": agree,
                       "window_filing": bool(info.get("window")), "sec_names": info.get("names", [])[:4],
                       "passed": bool(info.get("window")) and (score >= NAME_MATCH or agree)}
    passing = [cik for cik, check in checks.items() if check["passed"]]
    corroborated = [cik for cik in passing if checks[cik]["sources_agree"]]
    if len(passing) > 1 and len(corroborated) == 1:
        # Only one passing CIK is backed by both independent sources; the others
        # matched a looser name alone (e.g. a holding shell or a merged predecessor).
        passing, tie_break = corroborated, True
    else:
        tie_break = False
    if len(passing) == 1:
        status = "verified"
        reason = "sources_agree_tiebreak" if tie_break else "name_match" if checks[passing[0]]["name_score"] >= NAME_MATCH else "sources_agree"
    elif len(passing) > 1:
        status, reason = "conflict", "multiple_ciks_pass"
    elif not candidates:
        status, reason = "unresolved", "no_candidate"
    elif not any(check["window_filing"] for check in checks.values()):
        status, reason = "unresolved", "no_filing_in_window"
    else:
        status, reason = "unresolved", "name_mismatch"
    return {"status": status, "reason": reason, "cik": passing[0] if len(passing) == 1 else None, "checks": checks}


def submission_rows(columns, cik, start, end, forms=FORMS):
    count = len(columns.get("accessionNumber", []))
    for key in ("filingDate", "form"):
        if len(columns.get(key, [])) != count:
            raise ValueError("SEC submissions columns have inconsistent lengths")
    rows = []
    for i in range(count):
        if columns["form"][i] in forms and start <= columns["filingDate"][i] <= end:
            pick = lambda key: (columns.get(key) or [None] * count)[i]
            items = [x.strip() for x in str(pick("items") or "").split(",") if x.strip()]
            rows.append({"cik": cik, "accession": columns["accessionNumber"][i], "form": columns["form"][i],
                         "filing_date": columns["filingDate"][i], "items": items,
                         "submissions_acceptance_raw": pick("acceptanceDateTime"),
                         "primary_document": pick("primaryDocument") or ""})
    return rows


def index_url(cik, accession):
    """Canonical accession index page (the short '<cik>/<accession>-index.html' form can 404)."""
    return f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/{accession.replace('-', '')}/{accession}-index.htm"


PRESS = re.compile(r"press\s+release|news\s+release|earnings\s+release|announc", re.I)
NEWS_ITEMS = {"2.02", "7.01", "8.01"}
STATEMENT_LEAD = re.compile(r"auditors?['’]?\s+report|report of independent|financial statements|pro forma|consent of independent", re.I)


def choose_document(main, exhibits, items):
    """Press-release exhibit if labelled so; an unlabelled EX-99 only for news-type Items; else main 8-K."""
    ex99 = [doc for doc in exhibits if doc.kind.upper().startswith("EX-99")]
    labelled = next((doc for doc in ex99 if PRESS.search(doc.description or "")), None)
    if labelled:
        return labelled, False
    if ex99 and NEWS_ITEMS & set(items) and not re.search(r"financial statements|auditor|pro forma|consent", ex99[0].description or "", re.I):
        return ex99[0], False
    return main, True


def accepted_consistent(accepted_iso, raw):
    """Cross-check index Accepted (Eastern) with submissions acceptanceDateTime (UTC 'Z')."""
    if not raw:
        return None
    try:
        other = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except ValueError:
        return None
    return datetime.fromisoformat(accepted_iso) == other


def accepted_eastern(value):
    """SEC index 'Accepted' (e.g. 2017-02-01 16:05:12) is US/Eastern local time."""
    moment = datetime.strptime(value.strip(), "%Y-%m-%d %H:%M:%S").replace(tzinfo=EASTERN)
    return moment.isoformat()


def index_sic(tree):
    """First filer's SIC on an accession index page, e.g. 'SIC: 3674'; None if absent."""
    for block in tree.xpath("//*[contains(concat(' ',normalize-space(@class),' '),' identInfo ')]"):
        found = re.search(r"SIC\s*:\s*(\d{4})", " ".join(block.itertext()))
        if found:
            return found[1]
    return None


def visible_text(raw):
    import lxml.html as lh
    from web_sources import decode_html
    tree = lh.fromstring(decode_html(raw).encode("utf-8", errors="replace"))
    for node in tree.xpath("//script|//style|//head|//*[contains(translate(@style,'NONE','none'),'display:none')]"):
        node.drop_tree()
    for node in tree.xpath("//br|//p|//div|//tr|//li|//h1|//h2|//h3|//h4|//table"):
        node.tail = "\n" + (node.tail or "")
    text = tree.text_content().replace("\xa0", " ")
    lines = [re.sub(r"[ \t\r\f\v]+", " ", line).strip() for line in text.split("\n")]
    return "\n".join(line for line in lines if line)


def lead_excerpt(text, main_document):
    """Bounded lead: main 8-K starts at its first Item heading (skips the cover page)."""
    if main_document:
        found = ITEM_HEADING.search(text)
        if not found:
            return None, "no_item_heading"
        text = text[found.start():]
    else:
        # Drop leading page-header tokens: sequence number, file name, "EXHIBIT 99.1" (repeated).
        text = text.strip()
        while True:
            stripped = re.sub(r"^(?:\d{1,3}\s+(?=\S+\.(?:htm|html|txt)\b)|\S+\.(?:htm|html|txt)\b\s*|(?:Exhibit|EX-)\s*99(?:\.\d+)?\s*)",
                              "", text, flags=re.I)
            if stripped == text:
                break
            text = stripped
    text = re.sub(r"\s*\n\s*", " ", text).strip()
    if len(text) < 80:
        return None, "too_short"
    if len(text) > EXCERPT_CHARS:
        cut = text.rfind(". ", int(EXCERPT_CHARS * 0.6), EXCERPT_CHARS)
        text = text[:cut + 1] if cut > 0 else text[:EXCERPT_CHARS]
    return text, "ok"


# ---------- I/O ----------

def digest_bytes(value):
    import hashlib
    return hashlib.sha256(value).hexdigest()


def write_json(path, value):
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def read_jsonl(path):
    if not path.exists():
        return []
    # Iterate by '\n' rather than str.splitlines(), which splits on U+0085 (NEL) / U+2028 inside JSON strings.
    with path.open(encoding="utf-8") as stream:
        return [json.loads(line) for line in stream if line.strip()]


class RateLimiter:
    """Thread-safe global spacing so concurrent workers stay under SEC's 10 req/s limit."""
    def __init__(self, interval):
        self.interval = float(interval)
        self._lock = threading.Lock()
        self._next_at = 0.0

    def acquire(self):
        with self._lock:
            now_mono = time.monotonic()
            wait = max(0.0, self._next_at - now_mono)
            self._next_at = max(now_mono, self._next_at) + self.interval
        if wait > 0:
            time.sleep(wait)


class Edgar:
    RETRYABLE_STATUSES = {"network_error", "rate_limited"}

    def __init__(self, interval, max_retries=3):
        from simple_crawler import load_config
        self.cfg = load_config()
        if not 0.1 <= interval <= 5:
            raise ValueError("--interval must be 0.1..5 seconds (SEC allows at most 10 requests/second)")
        self.interval = interval
        self.max_retries = max(1, int(max_retries))
        self.limiter = RateLimiter(interval)
        self._local = threading.local()
        self._clients = []
        self._clients_lock = threading.Lock()
        self._req_lock = threading.Lock()
        self.cache = ROOT / ".runtime/edgar_8k/cache"
        self.cache.mkdir(parents=True, exist_ok=True)
        self.requests = 0

    def _sources(self):
        sources = getattr(self._local, "sources", None)
        if sources is None:
            from web_sources import Sources
            sources = Sources(self.cfg, ROOT)
            # Global RateLimiter enforces the cross-thread SEC spacing.
            sources.http.min_interval_seconds = 0.0
            self._local.sources = sources
            with self._clients_lock:
                self._clients.append(sources)
        return sources

    def close(self):
        with self._clients_lock:
            clients, self._clients = self._clients, []
        for sources in clients:
            try:
                sources.close()
            except Exception:
                pass

    def get(self, url):
        import httpx
        from finance_agent.safety import FetchError
        sources = self._sources()
        for attempt in range(self.max_retries):
            self.limiter.acquire()
            with self._req_lock:
                self.requests += 1
            try:
                raw, info = sources.sec_get(url)
                return raw, info
            except FetchError as error:
                if error.status not in self.RETRYABLE_STATUSES or attempt + 1 >= self.max_retries:
                    raise
                retry_after = 0.0
                raw_after = str((error.info or {}).get("retry_after") or "").strip()
                if raw_after.isdigit():
                    retry_after = min(30.0, float(raw_after))
                delay = min(30.0, max(retry_after, 1.5 * (2 ** attempt)))
                time.sleep(delay)
            except httpx.HTTPError:
                if attempt + 1 >= self.max_retries:
                    raise
                time.sleep(min(30.0, 1.5 * (2 ** attempt)))

    def json_cached(self, url, name):
        path = self.cache / name
        if path.is_file():
            return json.loads(path.read_text(encoding="utf-8"))
        raw, _ = self.get(url)
        value = json.loads(raw)
        tmp = path.with_name(f"{path.name}.{threading.get_ident()}.tmp")
        tmp.write_text(json.dumps(value), encoding="utf-8")
        tmp.replace(path)
        return value

    def submissions(self, cik):
        return self.json_cached(f"https://data.sec.gov/submissions/CIK{cik}.json", f"CIK{cik}.json")

    def window_filer_names(self, start, end):
        """Normalized filer-name key -> CIKs from SEC quarterly master indexes in the window.

        Only periodic/current reports (8-K, 10-K, 10-Q incl. amendments) are used, so
        the names belong to operating issuers active in the window.
        """
        from sec_discovery import quarter_jobs, parse_master
        names = defaultdict(set)
        for job in quarter_jobs(start, end):
            name = f"names_{job['year']}Q{job['quarter']}.json"
            path = self.cache / name
            if path.is_file():
                part = json.loads(path.read_text(encoding="utf-8"))
            else:
                raw, _ = self.get(job["url"])
                part = defaultdict(list)
                for row in parse_master(raw):
                    if start <= row["filing_date"] <= end and row["form"].removesuffix("/A") in {"8-K", "10-K", "10-Q"}:
                        key = " ".join(sorted(name_tokens(row["company"])))
                        if key and row["cik"] not in part[key]:
                            part[key].append(row["cik"])
                path.write_text(json.dumps(part), encoding="utf-8")
                print(f"[resolve] SEC index {job['year']}Q{job['quarter']} | {len(part)} filer names", flush=True)
            for key, ciks in part.items():
                names[key].update(ciks)
        return names


def code_sha():
    return digest_bytes(Path(__file__).read_bytes())


def output_dir(value):
    from finance_agent.core import bounded
    path = bounded(ROOT / value, ROOT)
    if not str(path).startswith(str(ROOT / "data_enriched" / "edgar_8k")):
        raise ValueError("--output must be under data_enriched/edgar_8k/")
    return path


def resolve(args):
    out = output_dir(args.output)
    out.mkdir(parents=True, exist_ok=True)
    date.fromisoformat(args.start); date.fromisoformat(args.end)
    with open(args.pool, encoding="utf-8-sig", newline="") as stream:
        pool = [row for row in csv.DictReader(stream) if row["dataset"] == args.dataset]
    if not pool:
        raise ValueError("No pool rows for dataset " + args.dataset)
    pool = pool[:args.limit] if args.limit else pool
    edgar = Edgar(args.interval)
    try:
        table = edgar.json_cached("https://www.sec.gov/files/company_tickers_exchange.json", "company_tickers_exchange.json")
        fields = table["fields"]
        by_ticker = defaultdict(set)
        for row in table["data"]:
            by_ticker[str(row[fields.index("ticker")]).upper().replace(".", "-")].add(str(int(row[fields.index("cik")])).zfill(10))
        by_name = edgar.window_filer_names(args.start, args.end)
        results, evidence = [], {}
        for number, row in enumerate(pool, 1):
            candidates = defaultdict(set)
            for cik in by_ticker.get(row["ticker"].upper().replace(".", "-"), ()):
                candidates[cik].add("sec_current_ticker")
            key = " ".join(sorted(name_tokens(row.get("company_name") or "")))
            for cik in by_name.get(key, ()) if key else ():
                candidates[cik].add("sec_window_filer_name")
            for cik in candidates:
                if cik not in evidence:
                    try:
                        data = edgar.submissions(cik)
                        evidence[cik] = {"window": has_window_filing(data, args.start, args.end),
                                         "names": window_names(data, args.start, args.end),
                                         "sic": str(data.get("sic") or "") or None,
                                         "sic_description": data.get("sicDescription") or None}
                    except Exception as error:
                        evidence[cik] = {"window": False, "names": [], "error": str(error)[:160]}
            decision = decide(candidates, evidence, row.get("company_name") or "")
            results.append({"dataset": row["dataset"], "array_index": int(row["array_index"]), "stock_uid": row["stock_uid"],
                            "ticker": row["ticker"], "pool_company_name": row.get("company_name") or None,
                            "wikidata_id": row.get("dataset_wikidata_id") or None, **decision,
                            # Current SEC SIC of the verified issuer (not a dated observation; see filings_8k sic).
                            "current_sec_sic": evidence.get(decision["cik"], {}).get("sic") if decision["cik"] else None,
                            "current_sec_sic_description": evidence.get(decision["cik"], {}).get("sic_description") if decision["cik"] else None})
            if number % 50 == 0:
                print(f"[resolve] {number}/{len(pool)} | SEC requests {edgar.requests}", flush=True)
    finally:
        edgar.close()
    path = out / "cik_resolution.jsonl"
    path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in results), encoding="utf-8")
    status = Counter(r["status"] for r in results)
    manifest = {"kind": "edgar_8k_cik_resolution", "collector_version": COLLECTOR_VERSION, "code_sha256": code_sha(),
                "created_at": datetime.now(timezone.utc).isoformat(), "dataset": args.dataset, "window": [args.start, args.end],
                "pool_file": str(Path(args.pool).resolve()), "pool_sha256": digest_bytes(Path(args.pool).read_bytes()),
                "pool_rows": len(results), "status": dict(status), "reasons": dict(Counter(r["reason"] for r in results)),
                "verified_unique_ciks": len({r["cik"] for r in results if r["cik"]}),
                "rules": {"name_match_min_jaccard": NAME_MATCH,
                          "accept": "filed in window AND (SEC name/window former-name match OR current ticker and window filer name agree)",
                          "sec_ticker_table": "current table; ticker reuse is caught by the name/window checks",
                          "window_filer_names": "SEC quarterly master indexes, 8-K/10-K/10-Q filers in the window, exact normalized name"},
                "files": {"cik_resolution.jsonl": digest_bytes(path.read_bytes())}}
    write_json(out / "resolution_manifest.json", manifest)
    print(json.dumps({k: manifest[k] for k in ("pool_rows", "status", "reasons", "verified_unique_ciks")}, ensure_ascii=False))


def _fetch_one_filing(edgar, cik, company_name, company_stocks, filing):
    from lxml import html as lh
    from sec_discovery import filing_identity
    from sec_documents import filing_documents, accession_document_url
    from record_files import source_id
    crawler_url = filing_identity(cik, filing["accession"])  # crawler dedup identity
    page_url = index_url(cik, filing["accession"])
    raw, _ = edgar.get(page_url)
    tree = lh.fromstring(raw)
    def labeled(label):
        values = tree.xpath("//*[contains(concat(' ',normalize-space(@class),' '),' infoHead ')]"
                            "[normalize-space(.)=$label]/following-sibling::*[1]", label=label)
        return " ".join(values[0].itertext()).strip() if values else ""
    if labeled("Filing Date") != filing["filing_date"]:
        raise ValueError("index filing date differs from submissions")
    accepted = accepted_eastern(labeled("Accepted"))
    sic = index_sic(tree)
    main, exhibits = filing_documents(tree, filing["form"])
    chosen, is_main = choose_document(main, exhibits, filing["items"])
    url = accession_document_url(page_url, chosen.href, cik, filing["accession"])
    if not url.lower().endswith((".htm", ".html", ".txt")):
        raise ValueError("unsupported document type: " + url.rsplit(".", 1)[-1])
    body, _ = edgar.get(url)
    text = visible_text(body)
    excerpt, excerpt_status = lead_excerpt(text, is_main)
    if not is_main and excerpt and STATEMENT_LEAD.search(excerpt[:200]):
        excerpt, excerpt_status = None, "exhibit_is_financial_statement"
    if excerpt is None and not is_main:  # fall back to the main 8-K
        chosen, is_main = main, True
        url = accession_document_url(page_url, main.href, cik, filing["accession"])
        body, _ = edgar.get(url)
        text = visible_text(body)
        excerpt, excerpt_status = lead_excerpt(text, True)
    return {"schema": COLLECTOR_VERSION, "source_id": source_id(crawler_url), "url": crawler_url,
            "index_page": page_url, "cik": cik,
            "company": company_name, "stocks": company_stocks, "form": filing["form"],
            "accession": filing["accession"], "filing_date": filing["filing_date"],
            "accepted_at": accepted, "accepted_basis": "sec_index_accepted_us_eastern",
            "submissions_acceptance_raw": filing["submissions_acceptance_raw"],
            "acceptance_consistent": accepted_consistent(accepted, filing["submissions_acceptance_raw"]),
            "items": filing["items"],
            "index_sic": sic, "index_sic_basis": "filer SIC shown on this accession index page (dated observation)",
            "document": {"url": url, "type": chosen.kind, "description": chosen.description,
                         "main_8k": is_main, "raw_sha256": digest_bytes(body),
                         "text_sha256": digest_bytes(text.encode("utf-8"))},
            "lead_excerpt": excerpt, "excerpt_status": excerpt_status,
            "excerpt_policy": f"first Item heading (main 8-K) or exhibit start; <= {EXCERPT_CHARS} chars",
            "fetched_at": datetime.now(timezone.utc).isoformat()}


def collect(args):
    out = output_dir(args.output)
    resolution = json.loads((out / "resolution_manifest.json").read_text(encoding="utf-8"))
    start, end = resolution["window"]
    stocks = defaultdict(list)
    for row in read_jsonl(out / "cik_resolution.jsonl"):
        if row["status"] == "verified":
            stocks[row["cik"]].append({k: row[k] for k in ("dataset", "array_index", "stock_uid", "ticker")})
    rows_path, errors_path = out / "filings_8k.jsonl", out / "errors.jsonl"
    done = {r["accession"] for r in read_jsonl(rows_path)}
    permanent_404 = set()
    if not getattr(args, "retry_errors", False):
        permanent_404 = {e.get("accession") for e in read_jsonl(errors_path)
                         if e.get("accession") and e.get("error") == "HTTP 404"} - done
    workers = max(1, min(8, int(getattr(args, "workers", 4) or 1)))
    edgar = Edgar(args.interval)
    written = failed = skipped_404 = 0
    try:
        ciks = sorted(stocks)[:args.limit_companies] if args.limit_companies else sorted(stocks)
        pool = ThreadPoolExecutor(max_workers=workers) if workers > 1 else None
        try:
            for position, cik in enumerate(ciks, 1):
                try:
                    data = edgar.submissions(cik)
                    filings = submission_rows(data["filings"]["recent"], cik, start, end)
                    for item in data["filings"].get("files", []):
                        if (item.get("filingFrom") or "9999") <= end and (item.get("filingTo") or "0000") >= start:
                            history = edgar.json_cached("https://data.sec.gov/submissions/" + item["name"], item["name"])
                            filings += submission_rows(history, cik, start, end)
                except Exception as error:
                    failed += 1
                    with errors_path.open("a", encoding="utf-8") as stream:
                        stream.write(json.dumps({"cik": cik, "accession": "", "stage": "submissions",
                                                 "error_type": type(error).__name__, "error": str(error)[:200],
                                                 "at": datetime.now(timezone.utc).isoformat()}) + "\n")
                    print(f"[collect] company {position}/{len(ciks)} | submissions error: {error}", flush=True)
                    continue
                pending = []
                for filing in filings:
                    if filing["accession"] in done:
                        continue
                    if filing["accession"] in permanent_404:
                        skipped_404 += 1
                        continue
                    pending.append(filing)
                if args.limit_filings:
                    remaining = max(0, args.limit_filings - (written + failed))
                    pending = pending[:remaining]
                company_name = data.get("name")
                company_stocks = stocks[cik]
                def run_item(filing):
                    try:
                        return filing, _fetch_one_filing(edgar, cik, company_name, company_stocks, filing), None
                    except Exception as error:
                        return filing, None, error
                results = list(pool.map(run_item, pending)) if (pool is not None and len(pending) > 1) else [run_item(f) for f in pending]
                if results:
                    row_lines, err_lines = [], []
                    for filing, record, error in results:
                        if error is None:
                            row_lines.append(json.dumps(record, ensure_ascii=False) + "\n")
                            done.add(filing["accession"]); written += 1
                        else:
                            failed += 1
                            err_lines.append(json.dumps({"cik": cik, "accession": filing["accession"], "error_type": type(error).__name__,
                                                         "error": str(error)[:200], "at": datetime.now(timezone.utc).isoformat()}) + "\n")
                    if row_lines:
                        with rows_path.open("a", encoding="utf-8") as stream:
                            stream.writelines(row_lines)
                    if err_lines:
                        with errors_path.open("a", encoding="utf-8") as stream:
                            stream.writelines(err_lines)
                print(f"[collect] company {position}/{len(ciks)} | written {written} | failed {failed} | skipped_404 {skipped_404} | SEC requests {edgar.requests}", flush=True)
                if args.limit_filings and written + failed >= args.limit_filings:
                    break
        finally:
            if pool is not None:
                pool.shutdown(wait=True)
    finally:
        edgar.close()
    rows = read_jsonl(rows_path)
    years = Counter(r["filing_date"][:4] for r in rows)
    items = Counter(item for r in rows for item in r["items"])
    manifest = {"kind": "edgar_8k_filings", "collector_version": COLLECTOR_VERSION, "code_sha256": code_sha(),
                "updated_at": datetime.now(timezone.utc).isoformat(), "window": [start, end], "dataset": resolution["dataset"],
                "verified_ciks": len(stocks), "filings": len(rows),
                # Accessions whose latest attempt failed and that have no saved row (retried on the next run).
                "errors": len({e["accession"] for e in read_jsonl(errors_path)} - {r["accession"] for r in rows}),
                "error_types": dict(Counter(e["error"][:60] for e in read_jsonl(errors_path)
                                            if e["accession"] not in {r["accession"] for r in rows}).most_common(8)),
                "with_excerpt": sum(bool(r["lead_excerpt"]) for r in rows),
                "press_release_exhibit": sum(not r["document"]["main_8k"] for r in rows),
                "years": dict(sorted(years.items())), "top_items": dict(items.most_common(15)),
                "time_basis": "accepted_at is the SEC acceptance time (US/Eastern); use it as availability for both retrospective and PIT runs",
                "files": {name: digest_bytes((out / name).read_bytes()) for name in ("filings_8k.jsonl", "errors.jsonl") if (out / name).exists()}}
    write_json(out / "filings_manifest.json", manifest)
    print(json.dumps({k: manifest[k] for k in ("verified_ciks", "filings", "errors", "with_excerpt", "press_release_exhibit", "years")}, ensure_ascii=False))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    one = commands.add_parser("resolve")
    one.add_argument("--pool", required=True); one.add_argument("--dataset", required=True, choices=("NASDAQ", "NYSE", "SP500"))
    one.add_argument("--start", required=True); one.add_argument("--end", required=True)
    one.add_argument("--output", required=True); one.add_argument("--limit", type=int, default=0)
    one.add_argument("--interval", type=float, default=0.25)
    two = commands.add_parser("collect")
    two.add_argument("--output", required=True); two.add_argument("--limit-companies", type=int, default=0)
    two.add_argument("--limit-filings", type=int, default=0); two.add_argument("--interval", type=float, default=0.15)
    two.add_argument("--workers", type=int, default=4); two.add_argument("--retry-errors", action="store_true")
    args = parser.parse_args(argv)
    (resolve if args.command == "resolve" else collect)(args)


if __name__ == "__main__":
    try:
        main()
    except (ValueError, OSError, KeyError) as error:
        sys.exit("edgar_8k stopped: " + str(error))
