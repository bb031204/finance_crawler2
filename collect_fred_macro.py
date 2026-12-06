"""Phase 2 Market Enricher: FRED Daily Numerical Macro Shocks & FOMC Adjacent Policy Diff.

Two zero-fee, official-source market-channel enrichers (100% config-reversible via config.yaml):
  1. FRED Daily Numerical Macro Shocks (`collect_fred_macro`):
     Downloads official Federal Reserve Bank of St. Louis daily CSV series (DGS2, DGS10, T10Y2Y,
     T10YIE, BAMLH0A0HYM2, VIXCLS, DCOILWTICO, DTWEXBGS) and computes strictly causal daily
     changes (rate_diff / log_diff) plus strictly causal trailing z-scores (mean/std computed
     strictly from past observations [t-W, t-1], zero lookahead).
  2. FOMC Adjacent Statement Policy Diff (`build_fomc_policy_diff`):
     Reads already-collected official `.gov` FOMC statements (`official_events.jsonl`), computes
     strictly causal statement-over-statement lexical diff (Jaccard change, added/removed ratio)
     and central-bank hawkish-dovish net shift (with optional local Ollama qwen3:8b judge).

Strictly read-only toward formal crawler JSONs (`data/US`, `data/GLOBAL`) and crawler state.
"""
import argparse
import csv
import hashlib
import io
import json
import math
import re
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent
COLLECTOR_VERSION = "phase2_macro_enricher_v1"
FRED_CSV_URL = "https://fred.stlouisfed.org/graph/fredgraph.csv?id={series_id}&cosd={start}&coed={end}"
HEADERS = {
    "User-Agent": "StockMixer-LLM Academic Research (contact: research@example.com)",
    "Accept": "text/csv,text/plain,*/*",
}

# Curated Federal Reserve monetary policy lexicon (strictly deterministic, zero lookahead)
HAWKISH_PHRASES = (
    "inflation remains elevated", "elevated inflation", "inflation pressures",
    "inflationary pressures", "upside risks to inflation", "strongly committed to returning inflation",
    "raise the target range", "increase the target range", "increases in the target range",
    "further firming", "policy firming", "tightening", "tighter financial",
    "reducing its holdings", "reduce its holdings", "balance sheet runoff",
    "strong job gains", "robust job gains", "labor market is extremely tight",
    "tight labor market", "overheating", "above 2 percent", "well above 2 percent",
    "ongoing increases", "rapidly", "higher for longer",
)
DOVISH_PHRASES = (
    "lower the target range", "reduce the target range", "cut the target range",
    "accommodative", "highly accommodative", "full range of tools",
    "support the u.s. economy", "support the flow of credit",
    "downside risks", "muted inflation", "inflation running below",
    "below 2 percent", "below its longer-run objective", "persistently below",
    "patient", "gradual", "subdued", "weakness", "slowed", "slowing",
    "pandemic", "coronavirus", "public health crisis", "purchase treasury securities",
    "asset purchases", "quantitative easing", "economic disruption",
    "uncertain", "significant risks", "modest", "moderated",
)
SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+")
WORD_RE = re.compile(r"[a-z]{2,}")


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _write_json(path: Path, value: dict):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def parse_fred_csv(csv_text: str) -> dict[str, float]:
    """Parse FRED CSV text into {YYYY-MM-DD: float}, dropping missing '.' rows."""
    out = {}
    reader = csv.reader(io.StringIO(csv_text.strip()))
    header = next(reader, None)
    if not header or len(header) < 2:
        raise ValueError("Invalid FRED CSV response (missing header)")
    for row in reader:
        if len(row) < 2:
            continue
        day = row[0].strip()
        val_s = row[1].strip()
        if not day or val_s in ("", ".", "NA", "NaN"):
            continue
        try:
            val = float(val_s)
        except ValueError:
            continue
        if math.isfinite(val):
            out[day] = val
    return out


def compute_causal_shocks(obs: dict[str, float], kind: str, zscore_window: int = 60):
    """Compute strictly causal daily shocks and trailing z-scores for one FRED series.

    For each observation day t_i:
      - change[i]:
          * rate_diff: val[i] - val[i-1] (in native series units, e.g. percentage points)
          * log_diff:  ln(val[i] / val[i-1]) when both > 0
          * level:     val[i]
      - zscore[i]: (change[i] - mean(change[i-W : i])) / std(change[i-W : i])
        Uses STRICTLY PAST changes [i-W .. i-1] (minimum 10 past observations) so day t_i
        never leaks into its own normalization denominator!
    """
    days = sorted(obs.keys())
    rows = {}
    changes = []
    prev_val = None
    prev_day = None
    for d in days:
        v = obs[d]
        chg = None
        if kind == "level":
            chg = v
        elif prev_val is not None:
            if kind == "rate_diff":
                chg = v - prev_val
            elif kind == "log_diff":
                if v > 0 and prev_val > 0:
                    chg = math.log(v / prev_val)
            else:
                raise ValueError(f"Unsupported FRED series kind: {kind}")

        z = None
        if chg is not None and len(changes) >= min(10, zscore_window):
            hist = changes[-zscore_window:]
            mean = sum(hist) / len(hist)
            var = sum((x - mean) ** 2 for x in hist) / len(hist)
            std = math.sqrt(var)
            if std > 1e-12:
                z = (chg - mean) / std
            else:
                z = 0.0

        rows[d] = {
            "level": round(v, 6),
            "change": round(chg, 6) if chg is not None else None,
            "zscore": round(z, 6) if z is not None else None,
            "prev_obs_date": prev_day,
        }
        if chg is not None:
            changes.append(chg)
        prev_val = v
        prev_day = d
    return rows


def _download_fred_series(series_id: str, start: str, end: str, cache_dir: Path, timeout: int, proxy_url: str | None):
    cpath = cache_dir / f"{series_id}_{start}_{end}.csv"
    if cpath.is_file():
        return cpath.read_text(encoding="utf-8"), True
    url = FRED_CSV_URL.format(series_id=series_id, start=start, end=end)
    proxies = {"http": proxy_url, "https": proxy_url} if proxy_url else None
    last_err = None
    for attempt in range(3):
        try:
            resp = requests.get(url, headers=HEADERS, timeout=timeout, proxies=proxies)
            if resp.status_code == 200 and "observation_date" in resp.text[:80].lower() or "date" in resp.text[:40].lower():
                cache_dir.mkdir(parents=True, exist_ok=True)
                tmp = cpath.with_suffix(".tmp")
                tmp.write_text(resp.text, encoding="utf-8")
                tmp.replace(cpath)
                return resp.text, False
            last_err = f"HTTP {resp.status_code}: {resp.text[:120]}"
        except Exception as exc:
            last_err = str(exc)
        time.sleep(1.5 * (attempt + 1))
    raise RuntimeError(f"Failed to download FRED series {series_id}: {last_err}")


def collect_fred_macro(root: Path, fred_cfg, proxy_url: str | None = None):
    """Collect configured FRED daily series, compute strictly causal shocks, and write versioned outputs."""
    out_dir = (root / fred_cfg.output_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    cache_dir = root / ".runtime/fred_macro/cache"
    effective_proxy = proxy_url if fred_cfg.use_proxy else None

    per_series_shocks = {}
    series_stats = {}
    all_dates = set()

    for s in fred_cfg.series:
        csv_text, from_cache = _download_fred_series(
            s.id, fred_cfg.start_date, fred_cfg.end_date, cache_dir, fred_cfg.timeout_seconds, effective_proxy
        )
        obs = parse_fred_csv(csv_text)
        obs = {d: v for d, v in obs.items() if fred_cfg.start_date <= d <= fred_cfg.end_date}
        if not obs:
            raise RuntimeError(f"FRED series {s.id} returned 0 observations inside [{fred_cfg.start_date}, {fred_cfg.end_date}]")
        shocks = compute_causal_shocks(obs, s.kind, zscore_window=fred_cfg.zscore_window_days)
        per_series_shocks[s.name] = shocks
        all_dates.update(shocks.keys())
        dates_sorted = sorted(shocks.keys())
        non_null_z = sum(1 for v in shocks.values() if v["zscore"] is not None)
        series_stats[s.name] = {
            "fred_id": s.id,
            "kind": s.kind,
            "observations": len(shocks),
            "zscore_valid": non_null_z,
            "first_date": dates_sorted[0] if dates_sorted else None,
            "last_date": dates_sorted[-1] if dates_sorted else None,
            "from_cache": from_cache,
        }
        print(
            f"[FRED] {s.id:14s} ({s.name:24s}) | obs={len(shocks):4d} z_valid={non_null_z:4d} "
            f"range={series_stats[s.name]['first_date']}..{series_stats[s.name]['last_date']} cached={from_cache}",
            flush=True,
        )

    ordered_dates = sorted(all_dates)
    jsonl_path = out_dir / "fred_macro_daily.jsonl"
    csv_path = out_dir / "fred_macro_daily.csv"

    series_names = [s.name for s in fred_cfg.series]
    csv_cols = ["date"]
    for nm in series_names:
        csv_cols.extend([f"{nm}_level", f"{nm}_change", f"{nm}_zscore", f"{nm}_available"])

    with jsonl_path.open("w", encoding="utf-8") as jf, csv_path.open("w", encoding="utf-8", newline="") as cf:
        writer = csv.DictWriter(cf, fieldnames=csv_cols)
        writer.writeheader()
        for d in ordered_dates:
            rec = {"date": d, "series": {}}
            flat = {"date": d}
            for nm in series_names:
                item = per_series_shocks[nm].get(d)
                if item is not None:
                    rec["series"][nm] = {**item, "available": 1}
                    flat[f"{nm}_level"] = item["level"]
                    flat[f"{nm}_change"] = "" if item["change"] is None else item["change"]
                    flat[f"{nm}_zscore"] = "" if item["zscore"] is None else item["zscore"]
                    flat[f"{nm}_available"] = 1
                else:
                    rec["series"][nm] = {"level": None, "change": None, "zscore": None, "prev_obs_date": None, "available": 0}
                    flat[f"{nm}_level"] = ""
                    flat[f"{nm}_change"] = ""
                    flat[f"{nm}_zscore"] = ""
                    flat[f"{nm}_available"] = 0
            jf.write(json.dumps(rec, ensure_ascii=False) + "\n")
            writer.writerow(flat)

    manifest = {
        "schema_version": "fred_macro_shocks_v1",
        "collector_version": COLLECTOR_VERSION,
        "code_sha256": _sha256_bytes(Path(__file__).read_bytes()),
        "created_at": datetime.now(timezone.utc).isoformat(),
        "window": [fred_cfg.start_date, fred_cfg.end_date],
        "zscore_window_days": fred_cfg.zscore_window_days,
        "zscore_causality": "strictly_past_[t-W, t-1]",
        "total_observation_dates": len(ordered_dates),
        "series": series_stats,
        "files": {
            jsonl_path.name: _sha256_bytes(jsonl_path.read_bytes()),
            csv_path.name: _sha256_bytes(csv_path.read_bytes()),
        },
    }
    _write_json(out_dir / "manifest.json", manifest)
    return manifest


# ---------- FOMC Adjacent Statement Policy Diff ----------

def _score_hawkish_dovish(text: str):
    low = re.sub(r"\s+", " ", (text or "").lower())
    hawk_hits = [p for p in HAWKISH_PHRASES if p in low]
    dove_hits = [p for p in DOVISH_PHRASES if p in low]
    total = len(hawk_hits) + len(dove_hits)
    net = (len(hawk_hits) - len(dove_hits)) / total if total > 0 else 0.0
    return {
        "hawkish_hits": len(hawk_hits),
        "dovish_hits": len(dove_hits),
        "net_hawkish": round(net, 6),
        "matched_hawkish": hawk_hits[:8],
        "matched_dovish": dove_hits[:8],
    }


def _norm_sentences(text: str) -> list[str]:
    clean = re.sub(r"\s+", " ", (text or "")).strip()
    if not clean:
        return []
    return [s.strip() for s in SENTENCE_SPLIT_RE.split(clean) if len(s.strip()) >= 15]


def compute_fomc_statement_diffs(statements: list[dict], ollama_cfg=None, use_local_qwen: bool = False):
    """Compute strictly causal statement-over-statement lexical & hawkish-dovish diffs."""
    ordered = sorted(statements, key=lambda r: (str(r.get("published_at") or ""), str(r.get("event_id") or "")))
    rows = []
    prev_text = None
    prev_words = None
    prev_sents = None
    prev_score = None
    prev_pub = None

    for idx, stmt in enumerate(ordered):
        text = str(stmt.get("summary") or stmt.get("text") or "").strip()
        words = set(WORD_RE.findall(text.lower()))
        sents = _norm_sentences(text)
        sent_set = {s.lower() for s in sents}
        score = _score_hawkish_dovish(text)

        if prev_text is None:
            jaccard_change = 0.0
            added_ratio = 0.0
            removed_ratio = 0.0
            delta_net_hawkish = 0.0
            added_net_hawkish = score["net_hawkish"]
            added_sents = []
            removed_sents = []
        else:
            union = words | prev_words
            inter = words & prev_words
            jaccard_change = 1.0 - (len(inter) / len(union)) if union else 0.0
            added_sents = [s for s in sents if s.lower() not in prev_sents]
            removed_sents = [s for s in prev_sents if s not in sent_set]
            added_ratio = len(added_sents) / max(len(sents), 1)
            removed_ratio = len(removed_sents) / max(len(prev_sents), 1)
            delta_net_hawkish = score["net_hawkish"] - prev_score["net_hawkish"]
            added_score = _score_hawkish_dovish(" ".join(added_sents))
            removed_score = _score_hawkish_dovish(" ".join(removed_sents))
            added_net_hawkish = added_score["net_hawkish"] - removed_score["net_hawkish"]

        qwen_shift = None
        if use_local_qwen and ollama_cfg is not None and prev_text is not None:
            qwen_shift = _qwen_judge_fomc_shift(ollama_cfg, prev_pub, stmt.get("published_at"), added_sents, removed_sents)

        rows.append({
            "seq_index": idx,
            "event_id": stmt.get("event_id") or stmt.get("source_id"),
            "published_at": stmt.get("published_at"),
            "prev_published_at": prev_pub,
            "url": stmt.get("url"),
            "word_count": len(words),
            "jaccard_change": round(jaccard_change, 6),
            "added_sentence_ratio": round(added_ratio, 6),
            "removed_sentence_ratio": round(removed_ratio, 6),
            "hawkish_hits": score["hawkish_hits"],
            "dovish_hits": score["dovish_hits"],
            "net_hawkish": score["net_hawkish"],
            "delta_net_hawkish": round(delta_net_hawkish, 6),
            "added_minus_removed_hawkish": round(added_net_hawkish, 6),
            "matched_hawkish": score["matched_hawkish"],
            "matched_dovish": score["matched_dovish"],
            "added_sentences_preview": added_sents[:3],
            "qwen_shift": qwen_shift,
        })
        prev_text = text
        prev_words = words
        prev_sents = sent_set
        prev_score = score
        prev_pub = stmt.get("published_at")
    return rows


def _qwen_judge_fomc_shift(ollama_cfg, prev_pub, curr_pub, added_sents, removed_sents):
    """Optional local Ollama qwen3:8b hawkish/dovish diff judge (temperature=0, bounded input)."""
    prompt = (
        "Compare the newly ADDED vs REMOVED sentences in the Federal Reserve FOMC statement "
        f"({prev_pub} -> {curr_pub}). Return ONLY JSON: "
        '{"shift_score": float in [-1.0, 1.0] where +1=strongly more hawkish and -1=strongly more dovish, '
        '"label": "hawkish_shift"|"dovish_shift"|"unchanged", "rationale": "<=120 chars"}. /no_think\n'
        f"ADDED: {' | '.join(added_sents[:5])[:1200]}\n"
        f"REMOVED: {' | '.join(removed_sents[:5])[:1200]}"
    )
    try:
        resp = requests.post(
            f"{ollama_cfg.base_url.rstrip('/')}/api/generate",
            json={
                "model": ollama_cfg.model,
                "prompt": prompt,
                "stream": False,
                "format": "json",
                "options": {"temperature": 0.0, "seed": 1234, "num_predict": 256},
            },
            timeout=min(60, int(ollama_cfg.timeout_seconds)),
        )
        if resp.status_code == 200:
            body = json.loads(resp.json().get("response", "{}"))
            sc = float(body.get("shift_score", 0.0))
            if -1.0 <= sc <= 1.0 and body.get("label") in ("hawkish_shift", "dovish_shift", "unchanged"):
                return {"shift_score": round(sc, 4), "label": body["label"], "rationale": str(body.get("rationale", ""))[:160]}
    except Exception:
        return None
    return None


def build_fomc_policy_diff(root: Path, fomc_cfg, ollama_cfg=None):
    """Build strictly causal FOMC adjacent-statement diff dataset from official_events.jsonl."""
    src_path = (root / fomc_cfg.official_events_path).resolve()
    if not src_path.is_file():
        raise FileNotFoundError(f"Official events file not found: {src_path}")
    out_dir = (root / fomc_cfg.output_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    statements = []
    with src_path.open(encoding="utf-8") as f:
        for line in f:
            if not line.strip():
                continue
            r = json.loads(line)
            if r.get("event_type") == "fomc_statement":
                statements.append(r)

    diffs = compute_fomc_statement_diffs(statements, ollama_cfg=ollama_cfg, use_local_qwen=fomc_cfg.use_local_qwen)
    out_jsonl = out_dir / "fomc_policy_diff.jsonl"
    out_jsonl.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in diffs), encoding="utf-8")

    top_hawk = sorted(diffs[1:], key=lambda x: x["delta_net_hawkish"], reverse=True)[:3]
    top_dove = sorted(diffs[1:], key=lambda x: x["delta_net_hawkish"])[:3]
    manifest = {
        "schema_version": "fomc_policy_diff_v1",
        "collector_version": COLLECTOR_VERSION,
        "code_sha256": _sha256_bytes(Path(__file__).read_bytes()),
        "created_at": datetime.now(timezone.utc).isoformat(),
        "source_official_events": str(src_path),
        "source_sha256": _sha256_bytes(src_path.read_bytes()),
        "fomc_statements": len(diffs),
        "date_range": [diffs[0]["published_at"][:10], diffs[-1]["published_at"][:10]] if diffs else [],
        "use_local_qwen": fomc_cfg.use_local_qwen,
        "top_hawkish_shifts": [{"date": r["published_at"][:10], "delta_net_hawkish": r["delta_net_hawkish"], "jaccard_change": r["jaccard_change"]} for r in top_hawk],
        "top_dovish_shifts": [{"date": r["published_at"][:10], "delta_net_hawkish": r["delta_net_hawkish"], "jaccard_change": r["jaccard_change"]} for r in top_dove],
        "files": {out_jsonl.name: _sha256_bytes(out_jsonl.read_bytes())},
    }
    _write_json(out_dir / "manifest.json", manifest)
    print(
        f"[FOMC DIFF] statements={len(diffs)} range={manifest['date_range']} "
        f"top_hawk={manifest['top_hawkish_shifts'][:2]} top_dove={manifest['top_dovish_shifts'][:2]}",
        flush=True,
    )
    return manifest


def run_fred_from_config(cfg, root: Path = ROOT):
    p2 = cfg.phase2_enrichment
    if not p2.enabled or not p2.fred_macro_shocks.enabled:
        print("[phase2] fred_macro_shocks is disabled in config.yaml.", flush=True)
        return {"status": "disabled"}
    return {"status": "completed", "manifest": collect_fred_macro(root, p2.fred_macro_shocks, proxy_url=cfg.fetch.proxy_url)}


def run_fomc_diff_from_config(cfg, root: Path = ROOT):
    p2 = cfg.phase2_enrichment
    if not p2.enabled or not p2.fomc_policy_diff.enabled:
        print("[phase2] fomc_policy_diff is disabled in config.yaml.", flush=True)
        return {"status": "disabled"}
    return {"status": "completed", "manifest": build_fomc_policy_diff(root, p2.fomc_policy_diff, ollama_cfg=cfg.ollama)}


def main(argv=None):
    parser = argparse.ArgumentParser(description="Collect FRED daily macro shocks and FOMC adjacent policy diffs (Phase 2).")
    parser.add_argument("--config", type=Path, default=ROOT / "config.yaml")
    parser.add_argument("--only", choices=["fred", "fomc", "all"], default="all")
    args = parser.parse_args(argv)
    from simple_crawler import load_config
    cfg = load_config(args.config, ROOT)
    out = {}
    if args.only in ("fred", "all"):
        out["fred"] = run_fred_from_config(cfg, ROOT)
    if args.only in ("fomc", "all"):
        out["fomc_diff"] = run_fomc_diff_from_config(cfg, ROOT)
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
