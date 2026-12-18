#!/usr/bin/env python3
"""
3x/Day Live Website Health, SEO & Traffic Analytics Collector for MWN.
1. Always checks live technical & SEO health of https://mwnwire.live/
   (HTTP status, TTFB ms, sitemap URLs, robots.txt, feed.xml, published articles, EleSurvivor CTA).
2. Pulls REAL visitor traffic (daily visits/pageviews, Organic Search vs Social vs Direct vs Referral,
   Mobile vs Desktop vs Tablet, Countries/Geo, Top Pages) when connected to:
   - GoatCounter API (GOATCOUNTER_SITE + GOATCOUNTER_TOKEN), OR
   - Google Analytics 4 Data API (GA4_PROPERTY_ID + GA4_SERVICE_ACCOUNT_JSON).
Outputs data/web_health.json consumed by https://mwnwire.live/dashboard.html.
"""
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

try:
    from ops_rules import get_comment_paused_account_groups, get_paused_account_groups
except Exception:
    try:
        from scripts.ops_rules import get_comment_paused_account_groups, get_paused_account_groups
    except Exception:
        def get_paused_account_groups(rules=None, today_iso=None):
            return set()

        def get_comment_paused_account_groups(rules=None, today_iso=None):
            return set()

UA = "Mozilla/5.0 (compatible; Google-Agent; +https://developers.google.com/crawling/docs/crawlers-fetchers/google-agent)"
SITE_URL = "https://mwnwire.live"
VN_TZ = timezone(timedelta(hours=7))

SEARCH_EXACT = (
    "google", "bing", "duckduckgo", "yahoo", "ecosia", "yandex", "baidu", "brave", "brave search", "google search"
)
SEARCH_DOMAINS = (
    "google.", "bing.", "duckduckgo.", "yahoo.", "ecosia.", "yandex.", "baidu.", "search.brave.", "ask.com", "aol."
)
SOCIAL_DOMAINS = (
    "facebook.", "fb.com", "m.facebook.", "l.facebook.", "lm.facebook.", "instagram.", "t.co", "twitter.", "x.com",
    "bsky.app", "bsky.social", "bluesky", "reddit.", "tiktok.", "youtube.", "youtu.be", "linkedin.", "t.me", "telegram.", "threads.net"
)
SOCIAL_EXACT = (
    "facebook", "instagram", "twitter", "x", "bluesky", "bsky", "reddit", "tiktok", "youtube", "linkedin", "telegram", "mwn_tg", "threads"
)


def http_get(url: str, headers: dict | None = None, timeout: int = 20):
    hdrs = {"User-Agent": UA}
    if headers:
        hdrs.update(headers)
    req = urllib.request.Request(url, headers=hdrs)
    t0 = time.perf_counter()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8", errors="ignore")
            ms = int((time.perf_counter() - t0) * 1000)
            return resp.status, ms, body
    except urllib.error.HTTPError as e:
        ms = int((time.perf_counter() - t0) * 1000)
        try:
            err_body = e.read().decode("utf-8", errors="ignore")
        except Exception:
            err_body = str(e)
        return e.code, ms, err_body or str(e)
    except Exception as e:
        ms = int((time.perf_counter() - t0) * 1000)
        return 0, ms, str(e)


def classify_channel(referrer: str) -> str:
    ref = (referrer or "").strip().lower()
    if not ref or ref in ("direct", "(direct)", "(none)", "-", "none"):
        return "Direct"
    if ref in SEARCH_EXACT or ref.startswith("google "):
        return "Organic Search"
    for d in SEARCH_DOMAINS:
        if d in ref:
            return "Organic Search"
    if ref in SOCIAL_EXACT or ref.startswith("fb_") or ref.startswith("pin_"):
        return "Social (Facebook/MXH)"
    for d in SOCIAL_DOMAINS:
        if d in ref:
            return "Social (Facebook/MXH)"
    return "Referral"


def check_site_health() -> dict:
    home_code, home_ms, home_html = http_get(f"{SITE_URL}/")
    sm_code, sm_ms, sm_xml = http_get(f"{SITE_URL}/sitemap.xml")
    rb_code, rb_ms, rb_txt = http_get(f"{SITE_URL}/robots.txt")
    fd_code, fd_ms, fd_xml = http_get(f"{SITE_URL}/feed.xml")
    art_code, _, art_raw = http_get(f"{SITE_URL}/data/articles.json")

    sitemap_urls = len(re.findall(r"<loc>", sm_xml)) if sm_code == 200 else 0
    rss_items = len(re.findall(r"<item>", fd_xml)) if fd_code == 200 else 0
    has_gsc = "google-site-verification" in home_html if home_code == 200 else False
    has_elesurvivor = "elesurvivor.com" in home_html.lower() if home_code == 200 else False
    has_analytics_js = "analytics.js" in home_html if home_code == 200 else False

    articles_count = 0
    if art_code == 200:
        try:
            art_obj = json.loads(art_raw)
            if isinstance(art_obj, dict):
                articles_count = len(art_obj.get("articles", art_obj))
            elif isinstance(art_obj, list):
                articles_count = len(art_obj)
        except Exception:
            pass

    checks = [
        {"name": "Trang chủ (HTTPS)", "url": f"{SITE_URL}/", "status": home_code, "ok": home_code == 200, "ms": home_ms},
        {"name": "Sitemap SEO (sitemap.xml)", "url": f"{SITE_URL}/sitemap.xml", "status": sm_code, "ok": sm_code == 200 and sitemap_urls > 0, "ms": sm_ms, "detail": f"{sitemap_urls} URL"},
        {"name": "Robots.txt", "url": f"{SITE_URL}/robots.txt", "status": rb_code, "ok": rb_code == 200, "ms": rb_ms},
        {"name": "RSS Feed (feed.xml)", "url": f"{SITE_URL}/feed.xml", "status": fd_code, "ok": fd_code == 200 and rss_items > 0, "ms": fd_ms, "detail": f"{rss_items} mục"},
        {"name": "Xác minh Google Search Console", "url": f"{SITE_URL}/", "status": 200 if has_gsc else 0, "ok": has_gsc, "ms": 0, "detail": "Đã gắn thẻ" if has_gsc else "Chưa thấy"},
        {"name": "Link cửa hàng EleSurvivor", "url": "https://elesurvivor.com/", "status": 200 if has_elesurvivor else 0, "ok": has_elesurvivor, "ms": 0, "detail": "Hoạt động" if has_elesurvivor else "Thiếu link"},
    ]

    score = int(round((sum(1 for c in checks if c["ok"]) / len(checks)) * 100))
    return {
        "site_url": SITE_URL,
        "status_code": home_code,
        "ttfb_ms": home_ms,
        "seo_score": score,
        "published_articles": articles_count,
        "sitemap_urls": sitemap_urls,
        "rss_items": rss_items,
        "has_analytics_loader": has_analytics_js,
        "checks": checks,
    }


def is_fb_referrer(name: str) -> bool:
    ref = (name or "").strip().lower()
    return ("facebook" in ref) or ref.startswith("fb_")


def is_goatcounter_event(item: dict) -> bool:
    """Return True if a GoatCounter /stats/hits item is a custom event rather than a real pageview."""
    if not isinstance(item, dict):
        return False
    if item.get("event") is True:
        return True
    raw_path = (item.get("path") or "").strip()
    if not raw_path:
        return True
    clean_path = raw_path.lower().lstrip("/")
    if (
        clean_path.startswith("event/")
        or clean_path.startswith("pwa_install_click/")
        or clean_path == "pwa_install_click"
        or clean_path.startswith("elesurvivor")
        or not raw_path.startswith("/")
    ):
        return True
    return False


def fetch_goatcounter(site: str, token: str, days: int = 90) -> dict | None:
    """Pull real analytics from GoatCounter REST API v0."""
    site = site.strip().replace("https://", "").replace("http://", "").split(".")[0]
    base = f"https://{site}.goatcounter.com/api/v0"
    end_dt = datetime.now(timezone.utc)
    start_dt = end_dt - timedelta(days=days)
    qs = urllib.parse.urlencode({
        "start": start_dt.strftime("%Y-%m-%d"),
        "end": (end_dt + timedelta(days=1)).strftime("%Y-%m-%d"),
    })
    hdrs = {"Authorization": f"Bearer {token}", "Content-Type": "application/json", "Accept": "application/json"}

    req_count = 0

    def gc_request(url: str, label: str, max_retries: int = 3) -> dict:
        nonlocal req_count
        if req_count > 0:
            time.sleep(0.6)
        req_count += 1
        for attempt in range(max_retries):
            code, _, body = http_get(url, headers=hdrs, timeout=25)
            if code == 200:
                return json.loads(body)
            if code == 429 and attempt < max_retries - 1:
                wait_s = 1.5 * (attempt + 1)
                print(f"[WEB] GoatCounter {label} HTTP 429, retrying in {wait_s:.1f}s")
                time.sleep(wait_s)
                continue
            if code in (0, 500, 502, 503, 504) and attempt < max_retries - 1:
                wait_s = 1.0 * (attempt + 1)
                print(f"[WEB] GoatCounter {label} HTTP {code}, retrying in {wait_s:.1f}s")
                time.sleep(wait_s)
                continue
            raise RuntimeError(f"GoatCounter {label} HTTP {code}: {body[:200]}")
        raise RuntimeError(f"GoatCounter {label} failed after {max_retries} retries")

    def gc_get(path: str, extra: str = ""):
        url = f"{base}{path}?{qs}" + (f"&{extra}" if extra else "")
        return gc_request(url, path)

    tot_res = gc_get("/stats/total")
    hits_res = gc_get("/stats/hits", "limit=100&daily=true")
    refs_res = gc_get("/stats/toprefs", "limit=30")
    loc_res = gc_get("/stats/locations", "limit=20")
    size_res = gc_get("/stats/sizes", "limit=10")

    # Top Pages + per-day real pageviews (excluding GoatCounter events) from /stats/hits
    top_pages = []
    pv_by_day: dict[str, int] = {}
    ev_by_day: dict[str, int] = {}
    for h in hits_res.get("hits", []):
        if is_goatcounter_event(h):
            for st in h.get("stats", []):
                d = (st.get("day") or "")[:10]
                if d:
                    ev_by_day[d] = ev_by_day.get(d, 0) + (
                        int(st.get("daily", 0)) or sum(int(x) for x in (st.get("hourly") or []))
                    )
            continue
        path = (h.get("path") or "/").strip()
        title = h.get("title") or path
        count = int(h.get("count", 0))
        top_pages.append({
            "path": path,
            "title": title,
            "views": count,
            "url": f"{SITE_URL}{path}" if path.startswith("/") else SITE_URL,
        })
        for st in h.get("stats", []):
            d = (st.get("day") or "")[:10]
            if d:
                pv_by_day[d] = pv_by_day.get(d, 0) + (
                    int(st.get("daily", 0)) or sum(int(x) for x in (st.get("hourly") or []))
                )

    # Daily real visits & pageviews (subtracting GoatCounter events from /stats/total)
    daily = []
    for st in tot_res.get("stats", []):
        d = (st.get("day") or "")[:10]
        if not d:
            continue
        raw_total = int(st.get("daily", 0)) or sum(int(x) for x in (st.get("hourly") or []))
        ev_cnt = ev_by_day.get(d, 0)
        real_pvs = pv_by_day.get(d, 0)
        vis = max(0, raw_total - ev_cnt)
        if vis == 0 and real_pvs > 0:
            vis = real_pvs
        pvs = max(vis, real_pvs)
        daily.append({"date": d, "visits": vis, "pageviews": pvs})
    daily.sort(key=lambda x: x["date"])

    # Channels & Referrers
    chan_map = {"Organic Search": 0, "Social (Facebook/MXH)": 0, "Direct": 0, "Referral": 0}
    top_refs = []
    for r in refs_res.get("stats", []):
        name = r.get("name") or "Direct"
        cnt = int(r.get("count", 0))
        ch = classify_channel(name)
        chan_map[ch] = chan_map.get(ch, 0) + cnt
        top_refs.append({"source": name, "channel": ch, "visits": cnt})

    # Devices from /stats/sizes (phone, tablet, desktop, desktophd)
    dev_map = {"Điện thoại (Mobile)": 0, "Máy tính (Desktop)": 0, "Máy tính bảng (Tablet)": 0}
    for s in size_res.get("stats", []):
        sid = (s.get("id") or "").lower()
        cnt = int(s.get("count", 0))
        if sid == "phone":
            dev_map["Điện thoại (Mobile)"] += cnt
        elif sid == "tablet":
            dev_map["Máy tính bảng (Tablet)"] += cnt
        elif sid in ("desktop", "desktophd"):
            dev_map["Máy tính (Desktop)"] += cnt

    # Locations
    countries = []
    for loc in loc_res.get("stats", []):
        countries.append({
            "code": loc.get("id", ""),
            "name": loc.get("name") or loc.get("id") or "Unknown",
            "visits": int(loc.get("count", 0)),
        })

    # Facebook-only daily referrals (last 7 days)
    fb_daily = []
    for offset in range(6, -1, -1):
        day_dt = (end_dt - timedelta(days=offset)).date()
        day_str = day_dt.strftime("%Y-%m-%d")
        next_day_str = (day_dt + timedelta(days=1)).strftime("%Y-%m-%d")
        fb_visits = 0
        try:
            day_qs = urllib.parse.urlencode({"start": day_str, "end": next_day_str, "limit": 50})
            day_refs = gc_request(f"{base}/stats/toprefs?{day_qs}", f"/stats/toprefs {day_str}")
            for r in day_refs.get("stats", []):
                if is_fb_referrer(r.get("name") or ""):
                    fb_visits += int(r.get("count", 0))
            fb_daily.append({"date": day_str, "visits": fb_visits})
        except Exception as e:
            print(f"[WEB] GoatCounter fb_daily {day_str} error: {e}")

    return {
        "provider": f"GoatCounter ({site}.goatcounter.com)",
        "daily": daily,
        "fb_daily": fb_daily,
        "channels": [{"name": k, "visits": v} for k, v in chan_map.items() if v > 0],
        "referrers": top_refs[:12],
        "devices": [{"name": k, "visits": v} for k, v in dev_map.items() if v > 0],
        "countries": countries[:12],
        "top_pages": sorted(top_pages, key=lambda x: x["views"], reverse=True)[:12],
    }


def _parse_any_iso_utc(raw: str | None) -> datetime | None:
    if not raw:
        return None
    s = str(raw).strip()
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        pass
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            dt = datetime.strptime(s[:19], fmt).replace(tzinfo=VN_TZ)
            return dt.astimezone(timezone.utc)
        except Exception:
            continue
    return None


def fetch_telegram_member_count(chat_id: str = "@mwnwire") -> int | None:
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        return None
    try:
        url = f"https://api.telegram.org/bot{token}/getChatMemberCount?chat_id={urllib.parse.quote(chat_id)}"
        req = urllib.request.Request(url, headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=12) as r:
            data = json.loads(r.read().decode("utf-8"))
        if data.get("ok") and isinstance(data.get("result"), int):
            return data["result"]
    except Exception as e:
        print(f"[TG WARN] getChatMemberCount failed: {e}")
    return None


def build_ops_summary(data_dir: Path = Path("data"), now_utc: datetime | None = None) -> dict:
    """Summarize freshness & activity of key MWN automation pipelines for dashboard.html."""
    now_utc = now_utc or datetime.now(timezone.utc)
    now_vn = now_utc.astimezone(VN_TZ)

    paused_groups: set[str] = set()
    comment_paused_groups: set[str] = set()
    ops_data: dict = {}
    ops_path = data_dir / "ops_rules.json"
    if ops_path.exists():
        try:
            loaded_ops = json.loads(ops_path.read_text(encoding="utf-8"))
            if isinstance(loaded_ops, dict):
                ops_data = loaded_ops
                today_vn_iso = now_utc.astimezone(VN_TZ).strftime("%Y-%m-%d")
                paused_groups = get_paused_account_groups(rules=ops_data, today_iso=today_vn_iso)
                comment_paused_groups = get_comment_paused_account_groups(rules=ops_data, today_iso=today_vn_iso)
        except Exception:
            pass

    fb_page_count = 3
    ch_data: dict = {}
    ch_path = data_dir.parent / "channels.json"
    if ch_path.exists():
        try:
            loaded_ch = json.loads(ch_path.read_text(encoding="utf-8"))
            if isinstance(loaded_ch, dict):
                ch_data = loaded_ch
                fb_page_count = sum(
                    1
                    for v in ch_data.values()
                    if isinstance(v, dict)
                    and v.get("enabled", True) is not False
                    and str(v.get("account_group") or "acc1").strip().lower() not in paused_groups
                )
        except Exception:
            pass

    fb_metrics_label = f"FB {fb_page_count} Flagships (3x/d)" if fb_page_count <= 3 else f"FB {fb_page_count} Pages (3x/d)"
    specs = [
        ("web_health", "Web & SEO (2h)", "web_health.json", "dict", ("updated_at",), 4.0, 8.0, True),
        ("ga4_metrics", "GA4 Quality", "ga4_metrics.json", "dict", ("updated_at", "last_checked_at"), 12.0, 24.0, True),
        ("fb_metrics", fb_metrics_label, "metrics_history.json", "dict", ("updated_at",), 12.0, 24.0, True),
        ("mwn_dispatch", "MWN Dispatch (FB)", "posted_reels_acc2.json", "list", ("posted_at",), 26.0, 48.0, True),
        ("folded_world", "Folded World (FB+YT)", "folded_world_episodes.json", "list", ("published_at", "fb_published_at"), 26.0, 48.0, True),
        ("signal_desk", "Signal Desk (FB Acc3)", "signal_desk_episodes.json", "list", ("published_at", "fb_published_at"), 26.0, 48.0, True),
        ("geogrid", "GeoGrid (FB Acc3)", "geogrid_episodes.json", "list", ("published_at", "fb_published_at"), 26.0, 48.0, True),
        ("youtube", "YouTube (@mwnwire + @FoldedWorldv1)", "youtube_metrics.json", "dict", ("updated_at",), 18.0, 36.0, False),
        ("strategy", "Strategy Loop", "winning_strategy.json", "dict", ("updated_at",), 56.0, 72.0, False),
        ("bluesky", "Bluesky (@mwnwire.live)", "bsky_posted.json", "list", ("posted_at",), 18.0, 36.0, False),
        ("instagram", "Instagram (@mwnwire)", "ig_posted.json", "list", ("posted_at",), 24.0, 48.0, False),
        ("telegram", "Telegram (@mwnwire)", "tg_posted.json", "list", ("posted_at",), 18.0, 36.0, False),
        ("followup_c2", "FB Comment #2", "followup_c2_log.json", "posted_list", ("posted_c2_at",), 168.0, 336.0, False),
    ]

    tg_members = fetch_telegram_member_count("@mwnwire")
    telegram_summary = {
        "channel": "@mwnwire",
        "members": tg_members,
        "posts_24h": 0,
        "posts_7d": 0,
        "detail": f"{tg_members} thành viên · 0 bài/24h · 0 bài/7d" if tg_members is not None else "0 bài/24h · 0 bài/7d",
    }

    pipelines = []
    social_counts = {
        "mwnd_24h": 0, "mwnd_7d": 0,
        "folded_world_24h": 0, "folded_world_7d": 0,
        "signal_desk_24h": 0, "signal_desk_7d": 0,
        "geogrid_24h": 0, "geogrid_7d": 0,
        "bsky_24h": 0, "bsky_7d": 0,
        "instagram_24h": 0, "instagram_7d": 0,
        "telegram_members": tg_members, "telegram_24h": 0, "telegram_7d": 0,
        "c2_7d": 0,
    }
    cutoff_24h = now_utc - timedelta(hours=24)
    cutoff_7d = now_utc - timedelta(days=7)

    for key, label, filename, kind, ts_keys, ok_h, warn_h, critical in specs:
        fp = data_dir / filename
        if not fp.exists():
            pipelines.append({
                "key": key,
                "label": label,
                "file": filename,
                "status": "missing",
                "critical": critical,
                "updated_at": None,
                "age_hours": None,
                "detail": "Chưa có file",
            })
            continue

        latest_dt = None
        detail = ""
        try:
            raw_obj = json.loads(fp.read_text(encoding="utf-8-sig"))
            if kind == "dict" and isinstance(raw_obj, dict):
                for tk in ts_keys:
                    latest_dt = _parse_any_iso_utc(raw_obj.get(tk))
                    if latest_dt:
                        break
                if key == "web_health":
                    h = raw_obj.get("health") or {}
                    detail = f"HTTP {h.get('status_code', '?')} · SEO {h.get('seo_score', 0)}%"
                elif key == "ga4_metrics":
                    detail = str(raw_obj.get("status") or "ok")
            else:
                items = raw_obj if isinstance(raw_obj, list) else (raw_obj.get("posted") or [] if isinstance(raw_obj, dict) else [])
                if key == "mwn_dispatch":
                    items = [
                        it for it in items
                        if isinstance(it, dict) and str(it.get("channel") or "").strip().lower() == "mwnd"
                    ]
                c24 = 0
                c7 = 0
                for it in items:
                    if not isinstance(it, dict):
                        continue
                    dt = None
                    for tk in ts_keys:
                        dt = _parse_any_iso_utc(it.get(tk))
                        if dt:
                            break
                    if dt:
                        if latest_dt is None or dt > latest_dt:
                            latest_dt = dt
                        if dt >= cutoff_24h:
                            c24 += 1
                        if dt >= cutoff_7d:
                            c7 += 1
                if key == "mwn_dispatch":
                    social_counts["mwnd_24h"] = c24
                    social_counts["mwnd_7d"] = c7
                    detail = f"{c24} reel/24h · {c7} reel/7d"
                elif key == "folded_world":
                    social_counts["folded_world_24h"] = c24
                    social_counts["folded_world_7d"] = c7
                    detail = f"{c24} tập/24h · {c7} tập/7d"
                elif key == "signal_desk":
                    social_counts["signal_desk_24h"] = c24
                    social_counts["signal_desk_7d"] = c7
                    detail = f"{c24} tập/24h · {c7} tập/7d"
                    if not items:
                        detail = "Sẵn sàng · 0 tập (3x/ngày: 21:00, 01:45, 09:15 VN)"
                elif key == "geogrid":
                    social_counts["geogrid_24h"] = c24
                    social_counts["geogrid_7d"] = c7
                    detail = f"{c24} tập/24h · {c7} tập/7d"
                    if not items:
                        detail = "Sẵn sàng · 0 tập (2x/ngày: 07:30, 20:30 VN)"
                elif key == "bluesky":
                    social_counts["bsky_24h"] = c24
                    social_counts["bsky_7d"] = c7
                    detail = f"{c24} bài/24h · {c7} bài/7d"
                elif key == "instagram":
                    social_counts["instagram_24h"] = c24
                    social_counts["instagram_7d"] = c7
                    detail = f"{c24} reel/24h · {c7} reel/7d"
                elif key == "telegram":
                    social_counts["telegram_24h"] = c24
                    social_counts["telegram_7d"] = c7
                    social_counts["telegram_members"] = tg_members
                    detail = f"{tg_members} thành viên · {c24} bài/24h · {c7} bài/7d" if tg_members is not None else f"{c24} bài/24h · {c7} bài/7d"
                    telegram_summary["posts_24h"] = c24
                    telegram_summary["posts_7d"] = c7
                    telegram_summary["detail"] = detail
                elif key == "followup_c2":
                    social_counts["c2_7d"] = c7
                    detail = f"{c7} C2/7d"
        except Exception as e:
            pipelines.append({
                "key": key,
                "label": label,
                "file": filename,
                "status": "stale",
                "critical": critical,
                "updated_at": None,
                "age_hours": None,
                "detail": f"JSON err: {str(e)[:40]}",
            })
            continue

        if latest_dt is None:
            latest_dt = datetime.fromtimestamp(fp.stat().st_mtime, tz=timezone.utc)

        age_h = round(max(0.0, (now_utc - latest_dt).total_seconds() / 3600.0), 1)
        if key == "instagram" and "instagram" in paused_groups and age_h > ok_h:
            st = "paused"
        elif key in ("mwn_dispatch", "folded_world") and "acc2" in paused_groups and age_h > ok_h:
            st = "paused"
        elif key == "signal_desk" and "acc3" in paused_groups and age_h > ok_h:
            st = "paused"
        elif key == "signal_desk" and social_counts["signal_desk_7d"] == 0 and age_h <= ok_h:
            st = "ok"
        elif key == "geogrid" and "acc3" in paused_groups and age_h > ok_h:
            st = "paused"
        elif key == "geogrid" and social_counts["geogrid_7d"] == 0 and age_h <= ok_h:
            st = "ok"
        elif key == "followup_c2" and {"acc1", "acc2", "acc3"}.issubset(comment_paused_groups) and age_h > ok_h:
            st = "paused"
        elif age_h <= ok_h:
            st = "ok"
        elif age_h <= warn_h:
            st = "warn"
        else:
            st = "stale"

        entry = {
            "key": key,
            "label": label,
            "file": filename,
            "status": st,
            "critical": critical,
            "updated_at": latest_dt.astimezone(VN_TZ).isoformat(timespec="seconds"),
            "age_hours": age_h,
            "detail": detail or f"{age_h}h trước",
        }
        if key == "telegram":
            entry["members"] = tg_members
            entry["posts_24h"] = social_counts["telegram_24h"]
            entry["posts_7d"] = social_counts["telegram_7d"]
        pipelines.append(entry)

    if any(p["critical"] and p["status"] in ("stale", "missing") for p in pipelines):
        overall = "stale"
    elif any(p["status"] in ("warn", "stale", "missing") for p in pipelines):
        overall = "warn"
    else:
        overall = "ok"

    daily_schedule = build_daily_schedule_summary(
        now_utc=now_utc,
        ops_data=ops_data,
        channels_data=ch_data,
        pipelines=pipelines,
        social_counts=social_counts,
        paused_groups=paused_groups,
    )

    return {
        "updated_at": now_vn.isoformat(timespec="seconds"),
        "overall_status": overall,
        "paused_groups": sorted(paused_groups),
        "social_counts": social_counts,
        "telegram": telegram_summary,
        "pipelines": pipelines,
        "daily_schedule": daily_schedule,
    }


def _next_slot_vn(now_utc: datetime, slots_vn: list[str]) -> tuple[str, str]:
    now_vn = now_utc.astimezone(VN_TZ)
    candidates: list[datetime] = []
    for slot in slots_vn:
        try:
            hh_s, mm_s = slot.split(":", 1)
            hh, mm = int(hh_s), int(mm_s)
        except Exception:
            continue
        for day_off in (0, 1):
            d = (now_vn + timedelta(days=day_off)).replace(hour=hh, minute=mm, second=0, microsecond=0)
            if d > now_vn:
                candidates.append(d)
                break
    if not candidates:
        return "", ""
    nxt = min(candidates)
    return nxt.isoformat(timespec="seconds"), nxt.astimezone(timezone.utc).isoformat(timespec="seconds")


def build_daily_schedule_summary(
    *,
    now_utc: datetime,
    ops_data: dict,
    channels_data: dict,
    pipelines: list[dict],
    social_counts: dict,
    paused_groups: set[str],
    live_cluster_health: dict | None = None,
) -> list[dict]:
    """Build unified daily cron schedule & cluster health rows for the Daily Schedule Dashboard."""
    by_pipe = {p.get("key"): p for p in pipelines if isinstance(p, dict)}
    clusters = ops_data.get("clusters") if isinstance(ops_data.get("clusters"), dict) else {}
    live_map = live_cluster_health if isinstance(live_cluster_health, dict) else {}

    sigd_cfg = channels_data.get("sigd") if isinstance(channels_data.get("sigd"), dict) else {}
    geogrid_cfg = channels_data.get("geogrid") if isinstance(channels_data.get("geogrid"), dict) else {}
    mwnd_cfg = channels_data.get("mwnd") if isinstance(channels_data.get("mwnd"), dict) else {}
    fw_cfg = channels_data.get("fw") if isinstance(channels_data.get("fw"), dict) else {}

    acc2_meta = clusters.get("acc2") if isinstance(clusters.get("acc2"), dict) else {}
    acc3_meta = clusters.get("acc3") if isinstance(clusters.get("acc3"), dict) else {}
    ig_meta = clusters.get("instagram") if isinstance(clusters.get("instagram"), dict) else {}

    acc3_live = live_map.get("acc3") if isinstance(live_map.get("acc3"), dict) else {}
    acc3_geogrid_live = live_map.get("acc3_geogrid") if isinstance(live_map.get("acc3_geogrid"), dict) else acc3_live

    specs = [
        {
            "key": "mwn_dispatch",
            "channel": "mwnd",
            "name": mwnd_cfg.get("name") or "MWN Dispatch",
            "platform": "FB Reels + YT Shorts",
            "cluster": "acc2",
            "composio_key_env": "COMPOSIO_API_KEY_ACC2",
            "connection_id": str(acc2_meta.get("connection_id") or "acc2_oauth"),
            "page_id": str(mwnd_cfg.get("page_id") or "1655842717605731"),
            "engine_standard": "MWN_YouTube_Queue (9:16)",
            "cron_job_id": "9037938",
            "workflow": "youtube_queue_publisher.yml",
            "slots_vn": ["03:00", "08:00", "22:00"],
            "jitter_window": "0-30m",
            "schedule_label_vn": "03:00, 08:00, 22:00 VN (3x/ngày · jitter 0–30m)",
            "schedule_label_us": "15:00, 20:00, 10:00 ET",
            "posts_24h": social_counts.get("mwnd_24h", 0),
            "posts_7d": social_counts.get("mwnd_7d", 0),
            "cluster_status": "paused" if "acc2" in paused_groups else str(acc2_meta.get("status") or "active"),
            "token_health": "ok" if "acc2" not in paused_groups else "paused",
        },
        {
            "key": "folded_world",
            "channel": "fw",
            "name": fw_cfg.get("name") or "Folded World",
            "platform": "FB Reels + YT @FoldedWorldv1",
            "cluster": "acc2",
            "composio_key_env": "COMPOSIO_API_KEY_ACC2",
            "connection_id": str(acc2_meta.get("connection_id") or "acc2_oauth"),
            "page_id": str(fw_cfg.get("page_id") or "1509029975620907"),
            "engine_standard": "2.5D Papercraft Queue",
            "cron_job_id": "9073077 / 9073078",
            "workflow": "folded-world-queue.yml",
            "slots_vn": ["00:30", "06:30", "20:00"],
            "jitter_window": "0-30m",
            "schedule_label_vn": "00:30, 06:30, 20:00 VN (FB 3x/ngày · YT ramp 1→2→3/ngày random 3 khung · jitter 0–30m)",
            "schedule_label_us": "12:30, 18:30, 08:00 ET",
            "posts_24h": social_counts.get("folded_world_24h", 0),
            "posts_7d": social_counts.get("folded_world_7d", 0),
            "cluster_status": "paused" if "acc2" in paused_groups else str(acc2_meta.get("status") or "active"),
            "token_health": "ok" if "acc2" not in paused_groups else "paused",
        },
        {
            "key": "signal_desk",
            "channel": "sigd",
            "name": sigd_cfg.get("name") or "Signal Desk",
            "platform": "FB Reels (Cluster 3)",
            "cluster": "acc3",
            "composio_key_env": "COMPOSIO_API_KEY_ACC3",
            "connection_id": str(
                acc3_live.get("connection_id")
                or sigd_cfg.get("composio_connection_id")
                or acc3_meta.get("connection_id")
                or "facebook_hummer-okee"
            ),
            "page_id": str(sigd_cfg.get("page_id") or "1590059920848200"),
            "engine_standard": "v7 High-Tempo Investigative Shorts",
            "cron_job_id": "9104582 / 9104774 / 9104779",
            "workflow": "signal-desk-daily.yml",
            "slots_vn": ["01:45", "09:15", "21:00"],
            "jitter_window": "0-45m",
            "gemini_build_slots_vn": ["19:00", "23:45", "07:15"],
            "schedule_label_vn": "21:00, 01:45, 09:15 VN (3x/ngày · jitter 0–45m)",
            "schedule_label_us": "09:00, 13:45, 21:15 ET · 06:00, 10:45, 18:15 PT",
            "posts_24h": social_counts.get("signal_desk_24h", 0),
            "posts_7d": social_counts.get("signal_desk_7d", 0),
            "cluster_status": "paused" if "acc3" in paused_groups else str(acc3_meta.get("status") or "active"),
            "token_health": (
                "ok"
                if acc3_live.get("token_health_ok") is True
                else ("error" if acc3_live.get("token_health_ok") is False else ("paused" if "acc3" in paused_groups else "active"))
            ),
        },
        {
            "key": "geogrid",
            "channel": "geogrid",
            "name": geogrid_cfg.get("name") or "GeoGrid",
            "platform": "FB Reels (Cluster 3)",
            "cluster": "acc3",
            "composio_key_env": "COMPOSIO_API_KEY_ACC3",
            "connection_id": str(
                acc3_geogrid_live.get("connection_id")
                or geogrid_cfg.get("composio_connection_id")
                or acc3_meta.get("connection_id")
                or "facebook_hummer-okee"
            ),
            "page_id": str(geogrid_cfg.get("page_id") or "1579920025201191"),
            "engine_standard": "v3 Diegetic 3D Map Shorts",
            "cron_job_id": "9110329 / 9110330",
            "workflow": "geogrid-daily.yml",
            "slots_vn": ["07:30", "20:30"],
            "gemini_build_slots_vn": ["04:30", "17:30"],
            "schedule_label_vn": "07:30, 20:30 VN (2x/ngày · Drive Queue)",
            "schedule_label_us": "19:30, 08:30 EST",
            "posts_24h": social_counts.get("geogrid_24h", 0),
            "posts_7d": social_counts.get("geogrid_7d", 0),
            "cluster_status": "paused" if "acc3" in paused_groups else str(acc3_meta.get("status") or "active"),
            "token_health": (
                "ok"
                if acc3_geogrid_live.get("token_health_ok") is True
                else ("error" if acc3_geogrid_live.get("token_health_ok") is False else ("paused" if "acc3" in paused_groups else "active"))
            ),
        },
        {
            "key": "instagram",
            "channel": "instagram",
            "name": "Instagram (@mwnwire)",
            "platform": "IG Reels",
            "cluster": "instagram",
            "composio_key_env": "COMPOSIO_API_KEY",
            "connection_id": "ig_independent_oauth",
            "page_id": str(ig_meta.get("username") or "mwnwire"),
            "engine_standard": "Synced FW/MWND Reels",
            "cron_job_id": "9045388",
            "workflow": "instagram-2x-daily.yml",
            "slots_vn": ["01:30", "07:30", "21:30"],
            "schedule_label_vn": "01:30, 07:30, 21:30 VN (3x/ngày)",
            "schedule_label_us": "13:30, 19:30, 09:30 ET",
            "posts_24h": social_counts.get("instagram_24h", 0),
            "posts_7d": social_counts.get("instagram_7d", 0),
            "cluster_status": "paused" if "instagram" in paused_groups else str(ig_meta.get("status") or "active"),
            "token_health": "ok" if "instagram" not in paused_groups else "paused",
        },
        {
            "key": "bluesky",
            "channel": "bsky",
            "name": "Bluesky (@mwnwire.live)",
            "platform": "AT Protocol Link Cards",
            "cluster": "bluesky",
            "composio_key_env": "BSKY_APP_PASSWORD",
            "connection_id": "bsky.social",
            "page_id": "mwnwire.live",
            "engine_standard": "6x Daily Link Cards",
            "cron_job_id": "9017643",
            "workflow": "bluesky-6x-daily.yml",
            "slots_vn": ["01:30", "04:30", "07:30", "10:30", "19:30", "22:30"],
            "schedule_label_vn": "01:30..22:30 VN (6x/ngày)",
            "schedule_label_us": "6x US cycle",
            "posts_24h": social_counts.get("bsky_24h", 0),
            "posts_7d": social_counts.get("bsky_7d", 0),
            "cluster_status": "active",
            "token_health": "ok",
        },
    ]

    rows: list[dict] = []
    for sp in specs:
        pipe = by_pipe.get(sp["key"], {})
        next_vn, next_utc = _next_slot_vn(now_utc, sp["slots_vn"])
        rows.append({
            **sp,
            "next_run_vn": next_vn,
            "next_run_utc": next_utc,
            "last_run_at": pipe.get("updated_at"),
            "last_run_status": pipe.get("status", "unknown"),
            "last_run_detail": pipe.get("detail", ""),
        })
    return rows


def main():
    now_vn = datetime.now(VN_TZ)
    health = check_site_health()

    analytics = None
    ga4_prop = os.environ.get("GA4_PROPERTY_ID", "").strip()
    ga4_sa = os.environ.get("GA4_SERVICE_ACCOUNT_JSON", "").strip()
    gc_site = os.environ.get("GOATCOUNTER_SITE", "").strip()
    gc_token = os.environ.get("GOATCOUNTER_TOKEN", "").strip()

    if gc_site and gc_token:
        try:
            analytics = fetch_goatcounter(gc_site, gc_token)
            print(f"[WEB] Pulled GoatCounter analytics ({len(analytics['daily'])} days).")
        except Exception as e:
            print(f"[WEB] GoatCounter error: {e}")

    # Parallel GA4 Data API collection (behavioral & UTM conversion quality)
    ga4_summary_block = {
        "connected": False,
        "status": "not_configured",
        "has_data": False,
        "updated_at": now_vn.isoformat(timespec="seconds"),
        "summary": {},
        "top_quality_pages": [],
        "utm_channels": {},
        "us_states": [],
        "pwa_metrics": {
            "install_clicks": 0,
            "app_installed": 0,
            "return_sessions": 0,
            "top_articles": [],
            "by_category": {},
            "by_desk": {},
        },
    }
    if ga4_prop and ga4_sa:
        try:
            from fetch_ga4_metrics import fetch_ga4_metrics, save_ga4_metrics
            ga4_data = fetch_ga4_metrics(ga4_prop, ga4_sa, days=7)
            save_ga4_metrics(ga4_data, Path("data/ga4_metrics.json"))
            ga4_summary_block = {
                "connected": ga4_data.get("status") != "error_fallback",
                "status": ga4_data.get("status", "pending_data"),
                "has_data": bool(ga4_data.get("has_data")),
                "updated_at": ga4_data.get("updated_at", now_vn.isoformat(timespec="seconds")),
                "summary": ga4_data.get("summary", {}),
                "top_quality_pages": (ga4_data.get("pages") or [])[:10],
                "utm_channels": ga4_data.get("utm_channels", {}),
                "us_states": ga4_data.get("us_states", []),
                "pwa_metrics": ga4_data.get("pwa_metrics", {}),
            }
            print(f"[WEB] Pulled GA4 metrics: status={ga4_summary_block['status']}, pages={len(ga4_data.get('pages', []))}")
        except Exception as e:
            print(f"[WEB] GA4 fallback (using 100% GoatCounter): {e}")

    out_path = Path("data/web_health.json")
    prev = json.loads(out_path.read_text(encoding="utf-8")) if out_path.exists() else {}
    if analytics is not None:
        prev_fb = {
            item["date"]: int(item.get("visits", 0))
            for item in (prev.get("traffic", {}) or {}).get("fb_daily", [])
            if isinstance(item, dict) and item.get("date")
        }
        for item in analytics.get("fb_daily", []):
            if item.get("date"):
                prev_fb[item["date"]] = int(item.get("visits", 0))
        analytics["fb_daily"] = [
            {"date": d, "visits": prev_fb[d]} for d in sorted(prev_fb.keys())
        ][-90:]
    health_hist = [h for h in prev.get("health_history", []) if h.get("date") != now_vn.strftime("%Y-%m-%d")]
    health_hist.append({
        "date": now_vn.strftime("%Y-%m-%d"),
        "status_code": health["status_code"],
        "ttfb_ms": health["ttfb_ms"],
        "seo_score": health["seo_score"],
        "published_articles": health["published_articles"],
        "sitemap_urls": health["sitemap_urls"],
    })
    try:
        from cleanup_storage import prune_timestamped_records
        health_hist = prune_timestamped_records(
            sorted(health_hist, key=lambda x: x["date"]), ts_keys=("date",), retention_days=90, max_items=1000
        )
    except Exception:
        health_hist = sorted(health_hist, key=lambda x: x["date"])[-180:]

    prev_traffic = prev.get("traffic") if isinstance(prev.get("traffic"), dict) else None
    has_prev_traffic = bool(
        prev_traffic and (
            prev_traffic.get("daily")
            or (
                prev.get("analytics_connected")
                and any(prev_traffic.get(k) for k in ("daily", "fb_daily", "channels", "referrers", "top_pages"))
            )
        )
    )

    if analytics is not None:
        analytics_connected = True
        analytics_provider = (
            "GoatCounter (Realtime) + GA4 (Quality)"
            if ga4_summary_block.get("connected")
            else analytics["provider"]
        )
        traffic_out = analytics
    elif has_prev_traffic:
        analytics_connected = bool(prev.get("analytics_connected", True))
        analytics_provider = prev.get("analytics_provider") or prev_traffic.get("provider") or "GoatCounter"
        traffic_out = prev_traffic
        print("[WEB] Analytics skipped/failed; preserving previous traffic data in data/web_health.json.")
    else:
        analytics_connected = False
        analytics_provider = "Chưa kết nối (GA4 / GoatCounter)"
        traffic_out = {
            "daily": [],
            "fb_daily": [],
            "channels": [],
            "referrers": [],
            "devices": [],
            "countries": [],
            "top_pages": [],
        }

    payload = {
        "updated_at": now_vn.isoformat(timespec="seconds"),
        "analytics_connected": analytics_connected,
        "analytics_provider": analytics_provider,
        "health": health,
        "health_history": health_hist,
        "traffic": traffic_out,
        "ga4": ga4_summary_block,
    }
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"[WEB] Saved {out_path}: HTTP {health['status_code']} ({health['ttfb_ms']}ms), SEO={health['seo_score']}%, Articles={health['published_articles']}, Connected={payload['analytics_connected']}")

    live_cluster_health: dict = {}
    acc3_key = os.environ.get("COMPOSIO_API_KEY_ACC3", "").strip()
    if acc3_key:
        try:
            from composio_auth import inspect_composio_cluster
            insp = inspect_composio_cluster(acc3_key, target_name="Signal Desk")
            accts = (insp.get("connections") or [{}])[0].get("accounts") or []
            tmatch = insp.get("target_match") or {}
            live_cluster_health["acc3"] = {
                "checked_at": now_vn.isoformat(timespec="seconds"),
                "connection_id": str((accts[0] if accts else {}).get("connection_id") or "facebook_hummer-okee"),
                "connection_status": str((accts[0] if accts else {}).get("status") or ""),
                "page_id": str(tmatch.get("id") or "1590059920848200"),
                "token_health_ok": tmatch.get("token_health_ok"),
            }
            print(f"[CLUSTER3] Live health checked: page_id={live_cluster_health['acc3']['page_id']} token_ok={live_cluster_health['acc3']['token_health_ok']}")
            insp_gg = inspect_composio_cluster(acc3_key, target_name="GeoGrid")
            gg_match = insp_gg.get("target_match") or {}
            live_cluster_health["acc3_geogrid"] = {
                "checked_at": now_vn.isoformat(timespec="seconds"),
                "connection_id": live_cluster_health["acc3"]["connection_id"],
                "connection_status": live_cluster_health["acc3"]["connection_status"],
                "page_id": str(gg_match.get("id") or "1579920025201191"),
                "token_health_ok": gg_match.get("token_health_ok"),
            }
            print(f"[CLUSTER3] GeoGrid live health checked: page_id={live_cluster_health['acc3_geogrid']['page_id']} token_ok={live_cluster_health['acc3_geogrid']['token_health_ok']}")
        except Exception as exc:
            print(f"[CLUSTER3 WARN] Live health check skipped: {exc}")

    ops_path = Path("data/ops_summary.json")
    ops_payload = build_ops_summary(Path("data"))
    if live_cluster_health and isinstance(ops_payload.get("daily_schedule"), list):
        acc3_live = live_cluster_health.get("acc3") or {}
        gg_live = live_cluster_health.get("acc3_geogrid") or acc3_live
        for row in ops_payload["daily_schedule"]:
            if isinstance(row, dict) and row.get("cluster") == "acc3":
                row_live = gg_live if row.get("channel") == "geogrid" else acc3_live
                if row_live.get("connection_id"):
                    row["connection_id"] = row_live["connection_id"]
                if row_live.get("token_health_ok") is True:
                    row["token_health"] = "ok"
                elif row_live.get("token_health_ok") is False:
                    row["token_health"] = "error"
                row["live_health_checked_at"] = row_live.get("checked_at")
    ops_path.write_text(json.dumps(ops_payload, indent=2, ensure_ascii=False), encoding="utf-8")
    sched_path = Path("data/daily_schedule.json")
    sched_payload = {
        "updated_at": ops_payload["updated_at"],
        "overall_status": ops_payload["overall_status"],
        "clusters_health": live_cluster_health,
        "schedules": ops_payload.get("daily_schedule", []),
    }
    sched_path.write_text(json.dumps(sched_payload, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"[OPS] Saved {ops_path} & {sched_path}: overall={ops_payload['overall_status']} | pipelines={len(ops_payload['pipelines'])}")


if __name__ == "__main__":
    main()
