#!/usr/bin/env python3
"""
Closed-Loop Topic & Channel Optimizer (GA4 + GoatCounter + Bluesky).
Reads:
  - data/ga4_metrics.json
  - data/web_health.json
  - data/bsky_strategy.json
Outputs:
  - data/topic_weights.json
Consumed by:
  - scripts/publish_pinterest.py (removed)
  - scripts/post_bluesky.py (GA4 conversion & engagement topic boost)
  - https://mwnwire.live/dashboard.html (Auto-Optimization Winners card)
"""
from __future__ import annotations

import json
import math
import re
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

UA = "Mozilla/5.0 (compatible; Google-Agent; +https://developers.google.com/crawling/docs/crawlers-fetchers/google-agent)"
SITE_BASE = "https://mwnwire.live"
VN_TZ = timezone(timedelta(hours=7))

ALL_CATEGORIES = [
    "Readiness",
    "Earth",
    "Personal Finance",
    "Economy",
    "Markets",
    "Business",
    "US & Canada",
    "Innovation",
    "World",
    "Culture",
    "Sport",
]

KEYWORD_CAT_RULES = [
    ("Readiness", re.compile(r"(blackout|power-outage|grid|72-hour|survival|generator|emergency-water|go-bag|preparedness|alerts)", re.I)),
    ("Earth", re.compile(r"(storm|hurricane|tornado|blizzard|wildfire|flood|weather|freeze|heatwave|earthquake|climate)", re.I)),
    ("Personal Finance", re.compile(r"(mortgage|401k|retirement|credit-card|credit-score|student-loan|social-security|tax-refund|tax-bracket|household-budget|savings-rate|personal-finance|insurance-rate)", re.I)),
    ("Economy", re.compile(r"(gdp|cpi|inflation|fed|federal-reserve|interest-rate|rate-cut|unemployment|jobs-report|tariff|recession|treasury-yield|economy)", re.I)),
    ("Markets", re.compile(r"(stock|stocks|s-p-500|sp500|dow-jones|nasdaq|wall-street|equity|bond-yield|bitcoin|crypto|oil-price|gold-price|market-rally)", re.I)),
    ("Business", re.compile(r"(market|oil|bank|tesla|merger|earnings|layoff|revenue|startup|corporate)", re.I)),
    ("US & Canada", re.compile(r"(trump|senate|congress|scotus|supreme-court|white-house|pentagon|fbi|us-|washington|texas|california|florida)", re.I)),
    ("Innovation", re.compile(r"(ai|chatgpt|claude|nvidia|cyber|space|spacex|chip|semiconductor|tech|apple|google|openai)", re.I)),
    ("Sport", re.compile(r"(nfl|nba|mlb|pitcher|olympic|soccer|football|baseball|basketball|ufc|golf)", re.I)),
    ("Culture", re.compile(r"(star|actor|movie|film|book|music|streaming|hollywood|chef|tv|chicago-med)", re.I)),
]

EVERGREEN_ASSETS = [
    {
        "id": "guide_72h_blackout",
        "kind": "guide",
        "category": "Readiness",
        "title": "Best 72-Hour Blackout & Power Outage Kit for U.S. Households",
        "summary": "Practical 72-hour power outage checklist: emergency phone power, vehicle jump-start recovery, and safe off-grid water boiling.",
        "path": "/guides/best-72-hour-blackout-power-outage-kit.html",
        "image": "https://cdn.shopify.com/s/files/1/0975/4899/2809/files/341a07d5-0daf-4ae9-92dd-3ffe4dac94c8.png?v=1795704919",
    },
    {
        "id": "guide_water_storage",
        "kind": "guide",
        "category": "Readiness",
        "title": "Emergency Water Filtration & Storage Guide (3-Day to 2-Week Plan)",
        "summary": "How much drinking water a family really needs for blackouts and boil-water notices—plus off-grid boiling gear.",
        "path": "/guides/emergency-water-filtration-storage-guide.html",
        "image": "https://cdn.shopify.com/s/files/1/0975/4899/2809/files/Edit-this-exact-image-Keep-everything-i.png?v=1795704252",
    },
    {
        "id": "guide_power_bank",
        "kind": "guide",
        "category": "Readiness",
        "title": "Emergency Power Bank & Off-Grid Charging Guide for U.S. Outages",
        "summary": "How to size portable battery reserves and 4-in-1 vehicle jump starters so phones and NOAA radios never die during blackouts.",
        "path": "/guides/solar-power-bank-emergency-charging-guide.html",
        "image": "https://cdn.shopify.com/s/files/1/0975/4899/2809/files/AE744687-BCF4-407F-8175-F20CCB475E58.jpg?v=1795703221",
    },
    {
        "id": "guide_hurricane_gobag",
        "kind": "guide",
        "category": "Earth",
        "title": "Hurricane & Severe Storm Evacuation Go-Bag Checklist (72-Hour Plan)",
        "summary": "Pre-landfall evacuation checklist covering vehicle recovery, waterproof documents, backup USB power, and post-storm cooking.",
        "path": "/guides/hurricane-severe-storm-evacuation-go-bag-checklist.html",
        "image": "https://cdn.shopify.com/s/files/1/0975/4899/2809/files/RR_PDPCallouts_HighcountryCookSystems_Product.jpg?v=1795757228",
    },
    {
        "id": "guide_winter_freeze",
        "kind": "guide",
        "category": "Earth",
        "title": "Winter Freeze & Ice Storm Home Survival Kit (Sub-Zero Blackout Guide)",
        "summary": "Prepare your home and car for ice-storm blackouts: single warm-room setup, cold-weather battery reserves, and safe boiling gear.",
        "path": "/guides/winter-freeze-ice-storm-home-survival-kit.html",
        "image": "https://cdn.shopify.com/s/files/1/0975/4899/2809/files/Edit-this-exact-image-Keep-everything-i.png?v=1795704252",
    },
    {
        "id": "state_tx_alerts",
        "kind": "state_alert",
        "category": "Earth",
        "title": "Texas (TX) Live Severe Weather Alerts & ERCOT 72-Hour Blackout Tool",
        "summary": "Check live NWS warnings for Texas, ERCOT grid readiness tips, and run our free offline 72-hour household calculator.",
        "path": "/alerts/texas.html",
        "image": "https://mwnwire.live/brand/mwn-cover.jpg",
    },
    {
        "id": "state_fl_alerts",
        "kind": "state_alert",
        "category": "Earth",
        "title": "Florida (FL) Live Hurricane & Severe Weather Alerts + 72h Checklist",
        "summary": "Live National Weather Service alerts for Florida plus an offline 72-hour hurricane water, power, and evacuation planner.",
        "path": "/alerts/florida.html",
        "image": "https://mwnwire.live/brand/mwn-cover.jpg",
    },
    {
        "id": "state_ca_alerts",
        "kind": "state_alert",
        "category": "Readiness",
        "title": "California (CA) Live Alerts & PSPS Wildfire Power Shutoff Checklist",
        "summary": "Live NWS alerts for California, CAISO/PSPS blackout preparation, and an offline 72-hour household readiness calculator.",
        "path": "/alerts/california.html",
        "image": "https://mwnwire.live/brand/mwn-cover.jpg",
    },
]


def load_json(path: Path, default):
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except Exception:
        return default


def fetch_slug_categories() -> dict[str, str]:
    """Fetch live /data/news.json and /data/slugs.json to map /articles/<slug>.html -> category."""
    mapping: dict[str, str] = {}
    try:
        req_n = urllib.request.Request(f"{SITE_BASE}/data/news.json", headers={"User-Agent": UA})
        req_s = urllib.request.Request(f"{SITE_BASE}/data/slugs.json", headers={"User-Agent": UA})
        with urllib.request.urlopen(req_n, timeout=15) as r:
            news = json.loads(r.read().decode("utf-8"))
        with urllib.request.urlopen(req_s, timeout=15) as r:
            slugs = json.loads(r.read().decode("utf-8"))
        cat_by_url = {a.get("url"): a.get("category") for a in news.get("articles", []) if a.get("url")}
        for url, rel_slug in slugs.items():
            cat = cat_by_url.get(url)
            if cat and rel_slug:
                mapping["/" + rel_slug.lstrip("/")] = cat
    except Exception:
        pass
    return mapping


def infer_category(page_path: str, slug_cat_map: dict[str, str]) -> str:
    p = (page_path or "").split("?")[0].strip()
    if p in slug_cat_map:
        return slug_cat_map[p]
    if p.startswith("/alerts") or p.startswith("/guides") or p.startswith("/readiness"):
        return "Readiness"
    for cat, rx in KEYWORD_CAT_RULES:
        if rx.search(p):
            return cat
    return "World"


def fetch_noindex_paths() -> set[str]:
    """Fetch /data/articles.json and /data/slugs.json to identify noindex article paths."""
    paths: set[str] = set()
    try:
        req_a = urllib.request.Request(f"{SITE_BASE}/data/articles.json", headers={"User-Agent": UA})
        req_s = urllib.request.Request(f"{SITE_BASE}/data/slugs.json", headers={"User-Agent": UA})
        with urllib.request.urlopen(req_a, timeout=15) as r:
            articles = json.loads(r.read().decode("utf-8"))
        with urllib.request.urlopen(req_s, timeout=15) as r:
            slugs = json.loads(r.read().decode("utf-8"))
        if isinstance(articles, dict) and isinstance(slugs, dict):
            for url, rel_slug in slugs.items():
                rep = articles.get(url)
                if isinstance(rep, dict) and rep.get("noindex") and rel_slug:
                    paths.add("/" + str(rel_slug).lstrip("/"))
    except Exception:
        pass
    return paths


BUSINESS_VALUE_MULTIPLIERS: dict[str, float] = {
    "Readiness": 1.25,
    "Personal Finance": 1.25,
    "Earth": 1.08,
    "Business": 1.05,
    "Economy": 1.05,
    "US & Canada": 1.00,
    "Markets": 1.00,
    "Innovation": 0.98,
    "World": 0.85,
    "Culture": 0.80,
    "Sport": 0.80,
}


def compute_weights(
    ga4: dict,
    web_health: dict,
    bsky_strat: dict,
    slug_cat_map: dict[str, str] | None = None,
    noindex_paths: set[str] | None = None,
) -> dict:
    slug_cat_map = slug_cat_map or {}
    noindex_set = noindex_paths or set()
    cat_stats = {
        c: {
            "page_count": 0,
            "sessions": 0,
            "engaged_sessions": 0,
            "avg_duration_sec": 0.0,
            "duration_weighted_sum": 0.0,
            "elesurvivor_clicks": 0,
            "lead_events": 0,
            "pwa_install_clicks": 0,
            "scroll_events": 0,
            "raw_score": 0.0,
            "norm_score": 0.0,
        }
        for c in ALL_CATEGORIES
    }

    pages = ga4.get("pages") or []
    top_converting_pages = []
    for pg in pages:
        path = str(pg.get("page_path") or "").strip()
        if not path or path == "/" or path == "/dashboard.html" or path in noindex_set:
            continue
        cat = infer_category(path, slug_cat_map)
        if cat not in cat_stats:
            cat = "World"
        st = cat_stats[cat]
        st["page_count"] += 1
        sess = int(pg.get("sessions") or 0)
        eng = int(pg.get("engaged_sessions") or 0)
        dur = float(pg.get("average_session_duration") or 0.0)
        ele = int(pg.get("elesurvivor_clicks") or 0)
        lead = int(pg.get("lead_events") or 0)
        pwa = int(pg.get("pwa_install_clicks") or 0)
        scr = int(pg.get("scroll_events") or 0)

        st["sessions"] += sess
        st["engaged_sessions"] += eng
        st["duration_weighted_sum"] += dur * max(1, sess)
        st["elesurvivor_clicks"] += ele
        st["lead_events"] += lead
        st["pwa_install_clicks"] += pwa
        st["scroll_events"] += scr

        page_score = (
            eng * 2.0
            + min(dur, 300.0) / 60.0
            + scr * 1.5
            + pwa * 8.0
            + lead * 10.0
            + ele * 12.0
        )
        st["raw_score"] += page_score
        top_converting_pages.append({
            "page_path": path,
            "category": cat,
            "sessions": sess,
            "engaged_sessions": eng,
            "avg_duration_sec": round(dur, 1),
            "conversions": ele + lead + pwa,
            "score": round(page_score, 2),
        })

    # Fold Bluesky top_categories as a light secondary boost (+1.5)
    bsky_top_cats = bsky_strat.get("top_categories") or []
    for c in bsky_top_cats:
        if c in cat_stats:
            cat_stats[c]["raw_score"] += 1.5

    # Normalize category multipliers by per-page average * volume factor to [0.90, 1.60]
    for st in cat_stats.values():
        pc = int(st.get("page_count") or 0)
        if pc > 0:
            avg_page_score = st["raw_score"] / pc
            vol_factor = 0.70 + 0.30 * min(1.0, math.log1p(pc) / 2.5)
            st["norm_score"] = round(avg_page_score * vol_factor, 2)
        else:
            st["norm_score"] = 0.0

    max_norm = max((v["norm_score"] for v in cat_stats.values()), default=0.0)
    category_weights = {}
    category_breakdown = []
    for cat in ALL_CATEGORIES:
        st = cat_stats[cat]
        avg_d = round(st["duration_weighted_sum"] / st["sessions"], 1) if st["sessions"] > 0 else 0.0
        if max_norm > 0:
            norm = st["norm_score"] / max_norm
            raw_mult = 0.90 + norm * 0.70  # 0.90 -> 1.60
        else:
            raw_mult = 1.15 if cat in ("Readiness", "Earth", "Personal Finance", "Economy", "Business") else 1.0
        mult = round(max(0.75, min(1.60, raw_mult * BUSINESS_VALUE_MULTIPLIERS.get(cat, 1.0))), 2)
        category_weights[cat] = mult
        category_breakdown.append({
            "category": cat,
            "weight": mult,
            "page_count": st["page_count"],
            "sessions": st["sessions"],
            "engaged_sessions": st["engaged_sessions"],
            "avg_duration_sec": avg_d,
            "conversions": st["elesurvivor_clicks"] + st["lead_events"] + st["pwa_install_clicks"],
            "norm_score": st["norm_score"],
            "score": round(st["raw_score"], 2),
        })

    category_breakdown.sort(key=lambda x: (x["weight"], x["norm_score"], x["score"]), reverse=True)
    top_converting_pages.sort(key=lambda x: (x["conversions"], x["score"]), reverse=True)

    # Channel referrer summary from web_health
    refs = (web_health.get("traffic") or {}).get("referrers") or []
    channel_signals = {"facebook": 0, "bluesky": 0, "youtube": 0, "search": 0}
    for r in refs:
        src = str(r.get("source") or "").lower()
        vis = int(r.get("visits") or 0)
        if "facebook" in src or src.startswith("fb_"):
            channel_signals["facebook"] += vis
        elif "bsky" in src or "bluesky" in src:
            channel_signals["bluesky"] += vis
        elif "youtube" in src or "youtu" in src:
            channel_signals["youtube"] += vis
        elif any(k in src for k in ("google", "bing", "duckduckgo", "yahoo")):
            channel_signals["search"] += vis

    bsky_boost_cats = [x["category"] for x in category_breakdown[:3]]

    return {
        "updated_at": datetime.now(VN_TZ).isoformat(timespec="seconds"),
        "ga4_window_days": int(ga4.get("window_days") or 7),
        "ga4_has_data": bool(ga4.get("has_data")),
        "category_weights": category_weights,
        "category_breakdown": category_breakdown,
        "bluesky_priority": bsky_boost_cats,
        "channel_signals": channel_signals,
        "top_pages": top_converting_pages[:8],
        "evergreen_rotation": EVERGREEN_ASSETS,
    }


def main():
    ga4 = load_json(Path("data/ga4_metrics.json"), {})
    web_health = load_json(Path("data/web_health.json"), {})
    bsky_strat = load_json(Path("data/bsky_strategy.json"), {})
    slug_cat_map = fetch_slug_categories()
    noindex_paths = fetch_noindex_paths()

    result = compute_weights(ga4, web_health, bsky_strat, slug_cat_map, noindex_paths=noindex_paths)
    out_path = Path("data/topic_weights.json")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(result, indent=2, ensure_ascii=False), encoding="utf-8")
    print(
        f"[OPTIMIZER] Wrote {out_path} "
        f"| bluesky_priority={result['bluesky_priority']} | evergreen_assets={len(result['evergreen_rotation'])}"
    )


if __name__ == "__main__":
    main()
