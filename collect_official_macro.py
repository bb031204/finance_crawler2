"""Collect official US macro first-release events (2013-2022) for StockMixer-LLM M4.

Sources (strictly matching news_fusion/official_events.py EVENT_HOSTS):
  - federalreserve.gov: fomc_statement, fomc_minutes
  - bls.gov:            cpi, employment_situation
  - bea.gov:            gdp, personal_income_outlays

Read-only toward formal crawler JSONs (`data/US`, `data/GLOBAL`) and crawler state.
Writes a standalone versioned JSONL + manifest under `data_enriched/official_events/`.
"""
import argparse
import hashlib
import json
import re
import sys
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import lxml.html as lh
import requests

ROOT = Path(__file__).resolve().parent
EASTERN = ZoneInfo("America/New_York")
USER_AGENT = "StockMixer-LLM Academic Research (contact: research@example.com)"
HEADERS = {
    "User-Agent": USER_AGENT,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}
EXCERPT_CHARS = 2000

MONTHS = (
    "January|February|March|April|May|June|July|August|September|October|November|December"
)
MONTH_MAP = {
    name.lower(): idx
    for idx, name in enumerate(
        [
            "January", "February", "March", "April", "May", "June",
            "July", "August", "September", "October", "November", "December",
        ],
        start=1,
    )
}


def sha256_text(val: str) -> str:
    return hashlib.sha256(val.encode("utf-8")).hexdigest()


def clean_ws(val: str) -> str:
    return re.sub(r"\s+", " ", val.replace("\xa0", " ")).strip()


def truncate_excerpt(text: str, limit: int = EXCERPT_CHARS) -> str:
    text = clean_ws(text)
    if len(text) <= limit:
        return text
    cut = text.rfind(". ", int(limit * 0.6), limit)
    return text[: cut + 1] if cut > 0 else text[:limit].rstrip()


def make_eastern_iso(year: int, month: int, day: int, hour: int, minute: int) -> str:
    dt = datetime(year, month, day, hour, minute, 0, tzinfo=EASTERN)
    return dt.isoformat()


def parse_12h_time(hour_str: str, min_str: str, ampm: str):
    h = int(hour_str)
    m = int(min_str)
    ap = ampm.lower().replace(".", "").strip()
    if ap == "pm" and h != 12:
        h += 12
    elif ap == "am" and h == 12:
        h = 0
    return h, m


class CachedFetcher:
    def __init__(self, cache_dir: Path, delay_per_host: float = 0.25):
        self.cache_dir = Path(cache_dir)
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.delay = delay_per_host
        self._last_host = {}

    def _cache_path(self, url: str) -> Path:
        h = hashlib.sha256(url.encode("utf-8")).hexdigest()
        return self.cache_dir / f"{h[:2]}" / f"{h}.json"

    def get(self, url: str, retries: int = 3) -> tuple[str, str]:
        cpath = self._cache_path(url)
        if cpath.exists():
            obj = json.loads(cpath.read_text(encoding="utf-8"))
            return obj["html"], obj["fetched_at"]

        host = re.sub(r"^https?://([^/]+).*", r"\1", url)
        last = self._last_host.get(host, 0.0)
        wait = self.delay - (time.monotonic() - last)
        if wait > 0:
            time.sleep(wait)

        last_err = None
        for attempt in range(retries):
            try:
                self._last_host[host] = time.monotonic()
                resp = requests.get(url, headers=HEADERS, timeout=25)
                if resp.status_code == 200:
                    fetched_at = datetime.now(timezone.utc).isoformat()
                    cpath.parent.mkdir(parents=True, exist_ok=True)
                    tmp = cpath.with_suffix(".tmp")
                    tmp.write_text(
                        json.dumps({"url": url, "fetched_at": fetched_at, "html": resp.text}),
                        encoding="utf-8",
                    )
                    tmp.replace(cpath)
                    return resp.text, fetched_at
                last_err = f"HTTP {resp.status_code}"
                if resp.status_code in (404, 410):
                    break
                time.sleep(1.5 * (attempt + 1))
            except Exception as exc:
                last_err = str(exc)
                time.sleep(1.5 * (attempt + 1))
        raise RuntimeError(f"Failed to fetch {url}: {last_err}")


def make_record(
    source_id: str,
    event_type: str,
    title: str,
    body: str,
    source_url: str,
    published_at: str,
    fetched_at: str,
) -> dict:
    title = clean_ws(title)
    body = truncate_excerpt(body)
    return {
        "source_id": source_id,
        "source_type": "official_macro_release",
        "event_type": event_type,
        "title": title,
        "text": body,
        "source_url": source_url,
        "published_at": published_at,
        "fetched_at": fetched_at,
        "content_sha256": sha256_text(body),
        "first_release": True,
        "publication_time_basis": "official_page_timestamp",
    }


# ---------------- 1. FEDERAL RESERVE: FOMC STATEMENTS & MINUTES ----------------

def collect_fomc(fetcher: CachedFetcher, start_date: str, end_date: str) -> tuple[list[dict], list[str]]:
    index_urls = [
        f"https://www.federalreserve.gov/monetarypolicy/fomchistorical{y}.htm"
        for y in range(2013, 2021)
    ] + ["https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm"]

    stmt_urls = {}   # yyyymmdd -> url
    minutes_meta = {}  # yyyymmdd -> (url, release_date_iso)

    for idx_url in index_urls:
        html, _ = fetcher.get(idx_url)
        # Primary policy statements: monetaryYYYYMMDDa.htm
        for m in re.finditer(r'href="(/newsevents/pressreleases/monetary(\d{8})a\.htm)"', html, re.I):
            ymd = m.group(2)
            day_iso = f"{ymd[:4]}-{ymd[4:6]}-{ymd[6:8]}"
            if start_date <= day_iso <= end_date:
                stmt_urls.setdefault(ymd, "https://www.federalreserve.gov" + m.group(1))

        # Minutes + exact release date nearby: "(Released Month DD, YYYY)"
        for m in re.finditer(r'href="(/monetarypolicy/fomcminutes(\d{8})\.htm)"', html, re.I):
            ymd = m.group(2)
            window = html[max(0, m.start() - 250) : m.end() + 250]
            rel_m = re.search(
                rf"\(Released\s+({MONTHS})\s+(\d{{1,2}}),\s*(\d{{4}})\)",
                re.sub(r"<[^>]+>", " ", window),
                re.I,
            )
            if not rel_m:
                continue
            r_month = MONTH_MAP[rel_m.group(1).lower()]
            r_day = int(rel_m.group(2))
            r_year = int(rel_m.group(3))
            rel_iso = f"{r_year:04d}-{r_month:02d}-{r_day:02d}"
            if start_date <= rel_iso <= end_date:
                minutes_meta.setdefault(ymd, ("https://www.federalreserve.gov" + m.group(1), rel_iso))

    # Fetch all needed minutes pages first (also provides exact statement release time for 2013-2015 statements!)
    records = []
    warnings = []
    minutes_stmt_time = {}  # meeting_ymd -> (hour, minute)

    # Also grab minutes for any 2013-2015 meeting even if minutes released in early 2016 etc.
    extra_min_ymds = set(minutes_meta.keys()) | {y for y in stmt_urls if y[:4] <= "2015"}
    minutes_html_cache = {}
    for ymd in sorted(extra_min_ymds):
        url = minutes_meta[ymd][0] if ymd in minutes_meta else f"https://www.federalreserve.gov/monetarypolicy/fomcminutes{ymd}.htm"
        try:
            m_html, m_fetched = fetcher.get(url)
            minutes_html_cache[ymd] = (url, m_html, m_fetched)
            # Parse exact statement release time recorded in official minutes, e.g. "released at 2:15 p.m.:" or "for release at 2:00 p.m.:"
            tm = re.search(
                r"(?:released|release)\s+at\s+(\d{1,2}):(\d{2})\s*(a\.m\.|p\.m\.)",
                m_html,
                re.I,
            )
            if tm:
                minutes_stmt_time[ymd] = parse_12h_time(tm.group(1), tm.group(2), tm.group(3))
        except Exception as exc:
            if ymd in minutes_meta:
                warnings.append(f"fomc_minutes {ymd}: {exc}")

    # Parse FOMC Statements
    for ymd, url in sorted(stmt_urls.items()):
        try:
            html, fetched_at = fetcher.get(url)
            tree = lh.fromstring(html.encode("utf-8", errors="replace"))
            art_nodes = tree.xpath("//div[@id='article']")
            art = art_nodes[0] if art_nodes else tree
            title_nodes = art.xpath(".//h3[contains(@class,'title')]|.//h2|.//h3")
            title = clean_ws(" ".join(title_nodes[0].itertext())) if title_nodes else "Federal Reserve issues FOMC statement"
            if len(title) < 8:
                title = f"Federal Reserve issues FOMC statement ({ymd[:4]}-{ymd[4:6]}-{ymd[6:8]})"

            raw_text = art.text_content()
            # Look for explicit page time: "For release at 2:00 p.m. EST/EDT"
            tm = re.search(
                r"For\s+release\s+at\s+(\d{1,2}):(\d{2})\s*(a\.m\.|p\.m\.)",
                raw_text,
                re.I,
            )
            if tm:
                hh, mm = parse_12h_time(tm.group(1), tm.group(2), tm.group(3))
            elif ymd in minutes_stmt_time:
                hh, mm = minutes_stmt_time[ymd]
            else:
                warnings.append(f"fomc_statement {ymd} skipped: no official time-of-day on page or minutes")
                continue

            paras = []
            for p in art.xpath(".//div[contains(@class,'col-xs-12') and contains(@class,'col-md-8')][last()]//p|.//p"):
                pt = clean_ws(" ".join(p.itertext()))
                if not pt or len(pt) < 35:
                    continue
                low = pt.lower()
                if any(
                    bad in low
                    for bad in (
                        "for release at", "for immediate release", "for media inquiries",
                        "implementation note issued", "last update:", "board of governors of the federal reserve",
                    )
                ):
                    continue
                if pt not in paras:
                    paras.append(pt)
            body = " ".join(paras)
            if len(body) < 80:
                warnings.append(f"fomc_statement {ymd} skipped: body too short ({len(body)})")
                continue

            pub_iso = make_eastern_iso(int(ymd[:4]), int(ymd[4:6]), int(ymd[6:8]), hh, mm)
            sid = f"official:fomc_statement:{ymd[:4]}-{ymd[4:6]}-{ymd[6:8]}"
            records.append(make_record(sid, "fomc_statement", title, body, url, pub_iso, fetched_at))
        except Exception as exc:
            warnings.append(f"fomc_statement {ymd}: {exc}")

    # Parse FOMC Minutes (keyed by ACTUAL release date!)
    for ymd, (url, rel_iso) in sorted(minutes_meta.items()):
        if ymd not in minutes_html_cache:
            continue
        try:
            _, html, fetched_at = minutes_html_cache[ymd]
            tree = lh.fromstring(html.encode("utf-8", errors="replace"))
            art_nodes = tree.xpath("//div[@id='article']")
            art = art_nodes[0] if art_nodes else tree
            paras = [clean_ws(" ".join(p.itertext())) for p in art.xpath(".//p")]
            paras = [p for p in paras if len(p) >= 40]
            # Start from Participants' Views (core policy signal) if present, else Staff Review
            start_idx = 0
            for marker in ("participants' views on current", "participants’ views on current", "staff review of the economic situation"):
                found = next((i for i, p in enumerate(paras) if marker in p.lower()), None)
                if found is not None:
                    start_idx = found
                    break
            body = " ".join(paras[start_idx : start_idx + 12])
            if len(body) < 80:
                warnings.append(f"fomc_minutes {ymd} ({rel_iso}) skipped: body too short")
                continue
            y, mo, da = (int(x) for x in rel_iso.split("-"))
            # FOMC minutes official scheduled release time is 2:00 p.m. Eastern on release date
            pub_iso = make_eastern_iso(y, mo, da, 14, 0)
            title = f"Minutes of the Federal Open Market Committee (Meeting {ymd[:4]}-{ymd[4:6]}-{ymd[6:8]}, Released {rel_iso})"
            sid = f"official:fomc_minutes:{rel_iso}"
            records.append(make_record(sid, "fomc_minutes", title, body, url, pub_iso, fetched_at))
        except Exception as exc:
            warnings.append(f"fomc_minutes {ymd}: {exc}")

    return records, warnings


# ---------------- 2. BLS: CPI & EMPLOYMENT SITUATION ----------------

def collect_bls(fetcher: CachedFetcher, start_date: str, end_date: str) -> tuple[list[dict], list[str]]:
    sources = [
        ("cpi", "https://www.bls.gov/bls/news-release/cpi.htm", "cpi"),
        ("employment_situation", "https://www.bls.gov/bls/news-release/empsit.htm", "empsit"),
    ]
    records = []
    warnings = []
    for event_type, idx_url, prefix in sources:
        html, _ = fetcher.get(idx_url)
        found = {}
        for m in re.finditer(rf'href="([^"]*news\.release/archives/{prefix}_(\d{{2}})(\d{{2}})(\d{{4}})\.htm)"', html, re.I):
            href, mm_s, dd_s, yyyy_s = m.group(1), m.group(2), m.group(3), m.group(4)
            day_iso = f"{yyyy_s}-{mm_s}-{dd_s}"
            if start_date <= day_iso <= end_date:
                full_url = href if href.startswith("http") else ("https://www.bls.gov" + (href if href.startswith("/") else "/" + href))
                found[day_iso] = full_url

        for day_iso, url in sorted(found.items()):
            try:
                p_html, fetched_at = fetcher.get(url)
                tree = lh.fromstring(p_html.encode("utf-8", errors="replace"))
                # BLS archived releases put the press release inside <pre> or main body
                pres = tree.xpath("//pre")
                raw = "\n".join(pre.text_content() for pre in pres) if pres else tree.text_content()
                if len(raw.strip()) < 200:
                    raw = tree.text_content()
                lines = [clean_ws(line) for line in raw.splitlines()]
                lines = [l for l in lines if l]
                joined = "\n".join(lines)

                # Verify exact official timestamp on page: "8:30 a.m. (EST|EDT|ET) [Weekday,] Month DD, YYYY"
                tm = re.search(
                    rf"(\d{{1,2}}):(\d{{2}})\s*(a\.m\.|p\.m\.)\s*\((?:EST|EDT|ET)\)\s*(?:[A-Za-z]+,\s*)?({MONTHS})\s+(\d{{1,2}}),\s*(\d{{4}})",
                    joined,
                    re.I,
                )
                if not tm:
                    warnings.append(f"bls {event_type} {day_iso} skipped: no official timestamp found")
                    continue
                hh, mi = parse_12h_time(tm.group(1), tm.group(2), tm.group(3))
                mo = MONTH_MAP[tm.group(4).lower()]
                da = int(tm.group(5))
                yr = int(tm.group(6))
                parsed_iso = f"{yr:04d}-{mo:02d}-{da:02d}"
                if parsed_iso != day_iso:
                    warnings.append(f"bls {event_type} {day_iso}: page date {parsed_iso} != url date; using page date")
                    day_iso = parsed_iso

                # Extract title & lead narrative after PressOffice@bls.gov / headline
                title_pat = r"(?:CONSUMER PRICE INDEX|Consumer Price Index)\s*[-–—]+\s*[^\n]+" if event_type == "cpi" else r"(?:THE EMPLOYMENT SITUATION|The Employment Situation)\s*[-–—]+\s*[^\n]+"
                title_m = re.search(title_pat, joined)
                if title_m:
                    title = clean_ws(title_m.group(0))
                    after = joined[title_m.end():]
                else:
                    title = f"BLS {event_type.replace('_', ' ').title()} ({day_iso})"
                    after = joined[tm.end():]

                # Cut before dense statistical tables or boilerplate schedule notes
                for stop_pat in (
                    r"\nTable\s+[A1]\b",
                    r"\nChart\s+1\b",
                    r"\nTechnical Note\b",
                    r"\nThe (?:Consumer Price Index|Employment Situation) for [A-Za-z]+ \d{4} is scheduled",
                    r"\n_{5,}",
                ):
                    sm = re.search(stop_pat, after, re.I)
                    if sm and sm.start() > 150:
                        after = after[: sm.start()]

                body = clean_ws(after)
                if len(body) < 80:
                    warnings.append(f"bls {event_type} {day_iso} skipped: body too short")
                    continue
                pub_iso = make_eastern_iso(yr, mo, da, hh, mi)
                sid = f"official:{event_type}:{day_iso}"
                records.append(make_record(sid, event_type, title, body, url, pub_iso, fetched_at))
            except Exception as exc:
                warnings.append(f"bls {event_type} {day_iso}: {exc}")

    return records, warnings


# ---------------- 3. BEA: GDP & PERSONAL INCOME AND OUTLAYS ----------------

def collect_bea(fetcher: CachedFetcher, start_date: str, end_date: str) -> tuple[list[dict], list[str]]:
    products = [
        ("gdp", 451, lambda slug: ("gross-domestic-product" in slug or slug.startswith("gdp-")) and "by-industry" not in slug and "by-state" not in slug and "by-county" not in slug and "by-metro" not in slug and "territories" not in slug),
        ("personal_income_outlays", 476, lambda slug: "personal-income-and-outlays" in slug),
    ]
    records = []
    warnings = []
    seen_sids = set()

    for event_type, prod_id, slug_ok in products:
        candidate_urls = []
        seen_urls = set()
        for page in range(0, 20):
            idx_url = f"https://www.bea.gov/news/archive?field_related_product_target_id={prod_id}&page={page}"
            html, _ = fetcher.get(idx_url)
            links = re.findall(r'href="(/news/(\d{4})/([^"]+))"', html)
            if not links:
                break
            years = [int(y) for _, y, _ in links]
            for rel, yr_s, slug in links:
                yr = int(yr_s)
                if 2013 <= yr <= 2022 and slug_ok(slug.lower()):
                    full = "https://www.bea.gov" + rel
                    if full not in seen_urls:
                        seen_urls.add(full)
                        candidate_urls.append(full)
            if max(years) < 2013:
                break

        for url in sorted(candidate_urls):
            try:
                p_html, fetched_at = fetcher.get(url)
                tree = lh.fromstring(p_html.encode("utf-8", errors="replace"))
                main_nodes = tree.xpath("//main|//article")
                node = main_nodes[0] if main_nodes else tree
                lines = [clean_ws(l) for l in node.text_content().splitlines()]
                lines = [l for l in lines if l]
                joined = "\n".join(lines)

                # Official embargo/release timestamp: "EMBARGOED UNTIL RELEASE AT 8:30 A.M. EDT/EST, [Weekday,] Month DD, YYYY"
                tm = re.search(
                    rf"(?:EMBARGOED UNTIL RELEASE AT|FOR RELEASE(?: AT)?)\s+(\d{{1,2}}):(\d{{2}})\s*(A\.M\.|P\.M\.)\s*(?:EST|EDT|ET)[,\s]+(?:[A-Za-z]+,\s*)?({MONTHS})\s+(\d{{1,2}}),\s*(\d{{4}})",
                    joined,
                    re.I,
                )
                if not tm:
                    # Alternate BEA format: "Month DD, YYYY ... 8:30 a.m."
                    tm2 = re.search(
                        rf"(\d{{1,2}}):(\d{{2}})\s*(A\.M\.|P\.M\.)\s*(?:EST|EDT|ET).*?({MONTHS})\s+(\d{{1,2}}),\s*(\d{{4}})",
                        joined[:2000],
                        re.I | re.S,
                    )
                    if not tm2:
                        warnings.append(f"bea {event_type} {url} skipped: no official timestamp")
                        continue
                    tm = tm2

                hh, mi = parse_12h_time(tm.group(1), tm.group(2), tm.group(3))
                mo = MONTH_MAP[tm.group(4).lower()]
                da = int(tm.group(5))
                yr = int(tm.group(6))
                day_iso = f"{yr:04d}-{mo:02d}-{da:02d}"
                if not (start_date <= day_iso <= end_date):
                    continue

                h1 = node.xpath(".//h1")
                title = clean_ws(" ".join(h1[0].itertext())) if h1 else f"BEA {event_type} ({day_iso})"
                if len(title) < 8:
                    title = f"BEA {event_type.replace('_', ' ').title()} ({day_iso})"

                # Extract narrative after the timestamp & BEA release number
                after = joined[tm.end():]
                # Skip BEA XX-XX code & repeated title & superseded banner
                clean_lines = []
                for line in after.splitlines():
                    low = line.lower()
                    if any(
                        skip in low
                        for skip in (
                            "these data have been superseded",
                            "technical:",
                            "media:",
                            "next release:",
                            "back to top",
                            "was this page helpful",
                            "bureau of economic analysis",
                        )
                    ) and len(clean_lines) == 0:
                        if "bureau of economic analysis" in low and len(line) > 80:
                            pass
                        else:
                            continue
                    if re.fullmatch(r"BEA\s+\d{2}-\d{2}", line, re.I):
                        continue
                    if low == title.lower():
                        continue
                    if re.match(r"^(?:Table\s+\d|Next release|Technical Note|Additional Information)\b", line, re.I) and len(clean_lines) >= 2:
                        break
                    if len(line) >= 35:
                        clean_lines.append(line)
                    if sum(len(x) for x in clean_lines) >= EXCERPT_CHARS + 300:
                        break

                body = clean_ws(" ".join(clean_lines))
                if len(body) < 80:
                    warnings.append(f"bea {event_type} {day_iso} ({url}) skipped: body too short")
                    continue

                pub_iso = make_eastern_iso(yr, mo, da, hh, mi)
                sid = f"official:{event_type}:{day_iso}"
                if sid in seen_sids:
                    warnings.append(f"bea duplicate {sid} from {url} skipped")
                    continue
                seen_sids.add(sid)
                records.append(make_record(sid, event_type, title, body, url, pub_iso, fetched_at))
            except Exception as exc:
                warnings.append(f"bea {event_type} {url}: {exc}")

    return records, warnings


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--start", default="2013-01-01")
    parser.add_argument("--end", default="2022-05-31")
    parser.add_argument(
        "--output",
        type=Path,
        default=ROOT / "data_enriched" / "official_events" / "US_macro_2013_2022",
    )
    parser.add_argument(
        "--cache",
        type=Path,
        default=ROOT / ".runtime" / "official_macro_cache",
    )
    args = parser.parse_args()

    fetcher = CachedFetcher(args.cache, delay_per_host=0.20)
    all_records = []
    all_warnings = []

    for label, fn in (
        ("FOMC", collect_fomc),
        ("BLS", collect_bls),
        ("BEA", collect_bea),
    ):
        t0 = time.monotonic()
        recs, warns = fn(fetcher, args.start, args.end)
        print(
            f"[{label}] collected={len(recs)} warnings={len(warns)} elapsed={time.monotonic() - t0:.1f}s",
            flush=True,
        )
        for w in warns[:10]:
            print(f"  WARN: {w}", flush=True)
        if len(warns) > 10:
            print(f"  ... ({len(warns) - 10} more warnings)", flush=True)
        all_records.extend(recs)
        all_warnings.extend(warns)

    # Deduplicate & sort deterministically
    by_sid = {}
    for r in all_records:
        by_sid.setdefault(r["source_id"], r)
    ordered = sorted(by_sid.values(), key=lambda r: (r["published_at"], r["source_id"]))

    out_dir = args.output.resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    jsonl_path = out_dir / "official_events.jsonl"
    jsonl_path.write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in ordered) + "\n",
        encoding="utf-8",
    )
    counts = dict(sorted(Counter(r["event_type"] for r in ordered).items()))
    summary = {
        "collector": "collect_official_macro_v1",
        "window": [args.start, args.end],
        "created_at": datetime.now(timezone.utc).isoformat(),
        "total_events": len(ordered),
        "event_types": counts,
        "date_range": [ordered[0]["published_at"], ordered[-1]["published_at"]] if ordered else None,
        "warnings_count": len(all_warnings),
        "warnings_sample": all_warnings[:30],
    }
    (out_dir / "collection_summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(json.dumps(summary, ensure_ascii=False, indent=2), flush=True)


if __name__ == "__main__":
    main()
