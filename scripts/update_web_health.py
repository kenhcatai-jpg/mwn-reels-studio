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


def fetch_ga4(property_id: str, sa_json_str: str, days: int = 90) -> dict | None:
    """Pull real analytics from Google Analytics 4 Data API using service account credentials."""
    try:
        from google.oauth2 import service_account
        from google.auth.transport.requests import Request
    except ImportError:
        print("[GA4] google-auth not installed; skipping GA4 fetch.")
        return None

    info = json.loads(sa_json_str)
    creds = service_account.Credentials.from_service_account_info(
        info, scopes=["https://www.googleapis.com/auth/analytics.readonly"]
    )
    creds.refresh(Request())
    token = creds.token
    url = f"https://analyticsdata.googleapis.com/v1beta/properties/{property_id}:runReport"

    def run_report(dims: list[str], metrics: list[str], limit: int = 100):
        payload = json.dumps({
            "dateRanges": [{"startDate": f"{days}daysAgo", "endDate": "today"}],
            "dimensions": [{"name": d} for d in dims],
            "metrics": [{"name": m} for m in metrics],
            "limit": limit,
        }).encode("utf-8")
        req = urllib.request.Request(url, data=payload, method="POST", headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "User-Agent": UA,
        })
        with urllib.request.urlopen(req, timeout=25) as r:
            return json.loads(r.read().decode("utf-8"))

    # 1. Daily
    r_daily = run_report(["date"], ["sessions", "screenPageViews"], limit=180)
    daily = []
    for row in r_daily.get("rows", []):
        raw_d = row["dimensionValues"][0]["value"]
        d_fmt = f"{raw_d[:4]}-{raw_d[4:6]}-{raw_d[6:8]}"
        daily.append({
            "date": d_fmt,
            "visits": int(row["metricValues"][0]["value"]),
            "pageviews": int(row["metricValues"][1]["value"]),
        })
    daily.sort(key=lambda x: x["date"])

    # 2. Channels
    r_chan = run_report(["sessionDefaultChannelGroup"], ["sessions"], limit=20)
    channels = [
        {"name": row["dimensionValues"][0]["value"], "visits": int(row["metricValues"][0]["value"])}
        for row in r_chan.get("rows", [])
    ]

    # 3. Referrers (Source)
    r_ref = run_report(["sessionSource", "sessionDefaultChannelGroup"], ["sessions"], limit=15)
    referrers = [
        {
            "source": row["dimensionValues"][0]["value"],
            "channel": row["dimensionValues"][1]["value"],
            "visits": int(row["metricValues"][0]["value"]),
        }
        for row in r_ref.get("rows", [])
    ]

    # 4. Devices
    dev_labels = {"mobile": "Điện thoại (Mobile)", "desktop": "Máy tính (Desktop)", "tablet": "Máy tính bảng (Tablet)"}
    r_dev = run_report(["deviceCategory"], ["sessions"], limit=10)
    devices = [
        {
            "name": dev_labels.get(row["dimensionValues"][0]["value"].lower(), row["dimensionValues"][0]["value"]),
            "visits": int(row["metricValues"][0]["value"]),
        }
        for row in r_dev.get("rows", [])
    ]

    # 5. Countries
    r_geo = run_report(["country"], ["sessions"], limit=15)
    countries = [
        {"code": "", "name": row["dimensionValues"][0]["value"], "visits": int(row["metricValues"][0]["value"])}
        for row in r_geo.get("rows", [])
    ]

    # 6. Top Pages
    r_pages = run_report(["pagePath", "pageTitle"], ["screenPageViews"], limit=15)
    top_pages = [
        {
            "path": row["dimensionValues"][0]["value"],
            "title": row["dimensionValues"][1]["value"] or row["dimensionValues"][0]["value"],
            "views": int(row["metricValues"][0]["value"]),
            "url": f"{SITE_URL}{row['dimensionValues'][0]['value']}",
        }
        for row in r_pages.get("rows", [])
    ]

    return {
        "provider": f"Google Analytics 4 (Property {property_id})",
        "daily": daily,
        "channels": channels,
        "referrers": referrers,
        "devices": devices,
        "countries": countries,
        "top_pages": top_pages,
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

    specs = [
        ("web_health", "Web & SEO (2h)", "web_health.json", "dict", ("updated_at",), 4.0, 8.0, True),
        ("ga4_metrics", "GA4 Quality", "ga4_metrics.json", "dict", ("updated_at", "last_checked_at"), 12.0, 24.0, True),
        ("fb_metrics", "FB 10 Pages (3x/d)", "metrics_history.json", "dict", ("updated_at",), 12.0, 24.0, True),
        ("youtube", "YouTube (@mwnwire)", "youtube_metrics.json", "dict", ("updated_at",), 18.0, 36.0, False),
        ("strategy", "Strategy Loop", "winning_strategy.json", "dict", ("updated_at",), 56.0, 72.0, False),
        ("bluesky", "Bluesky", "bsky_posted.json", "list", ("posted_at",), 18.0, 36.0, False),
        ("instagram", "Instagram (@mwnwire)", "ig_posted.json", "list", ("posted_at",), 24.0, 48.0, False),
        ("telegram", "Telegram (@mwnwire)", "tg_posted.json", "list", ("posted_at",), 18.0, 36.0, False),
        ("followup_c2", "FB Comment #2", "followup_c2_log.json", "posted_list", ("posted_c2_at",), 48.0, 96.0, False),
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
                if key == "bluesky":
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
        if age_h <= ok_h:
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

    return {
        "updated_at": now_vn.isoformat(timespec="seconds"),
        "overall_status": overall,
        "social_counts": social_counts,
        "telegram": telegram_summary,
        "pipelines": pipelines,
    }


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

    ops_path = Path("data/ops_summary.json")
    ops_payload = build_ops_summary(Path("data"))
    ops_path.write_text(json.dumps(ops_payload, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"[OPS] Saved {ops_path}: overall={ops_payload['overall_status']} | pipelines={len(ops_payload['pipelines'])}")


if __name__ == "__main__":
    main()
