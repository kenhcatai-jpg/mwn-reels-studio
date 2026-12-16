#!/usr/bin/env python3
"""
GA4 Data API Collector for MWN (Dual Pipeline with GoatCounter).
Pulls 7-day behavioral & conversion metrics by:
  1) pagePath: screenPageViews, engagedSessions, averageSessionDuration,
     scroll, click (outbound to elesurvivor.com), generate_lead / newsletter_signup
  2) sessionSource + sessionMedium: engagedSessions, eventCount, conversions
     for tracked UTM channels (fb_mwn, fb_atw, fb_msp, fb_sd, fb_am, fb_sr, fb_ed, fb_mwnd, fb_fw, fb_ss, fb_cc, fb_hg, fb_pc, bsky, telegram, instagram, youtube, yt_fw)

Graceful fallback: never raises on missing credentials, 24-48h GA4 lag (0 rows),
or transient API errors.
"""
import argparse
import json
import os
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

VN_TZ = timezone(timedelta(hours=7))
TRACKED_UTM_CHANNELS = (
    "fb_mwn",
    "fb_atw",
    "fb_msp",
    "fb_sd",
    "fb_am",
    "fb_sr",
    "fb_ed",
    "fb_mwnd",
    "fb_fw",
    "fb_ss",
    "fb_cc",
    "fb_hg",
    "fb_pc",
    "bsky",
    "telegram",
    "instagram",
    "youtube",
    "yt_fw",
)


def _now_vn_iso() -> str:
    return datetime.now(VN_TZ).isoformat(timespec="seconds")


def empty_ga4_payload(status: str = "not_configured", error: str | None = None, days: int = 7) -> dict:
    payload = {
        "updated_at": _now_vn_iso(),
        "source": "ga4_data_api",
        "window_days": days,
        "status": status,
        "has_data": False,
        "summary": {
            "total_views": 0,
            "total_sessions": 0,
            "total_engaged_sessions": 0,
            "avg_session_duration_sec": 0.0,
            "scroll_events": 0,
            "outbound_clicks": 0,
            "elesurvivor_clicks": 0,
            "lead_events": 0,
            "pwa_install_clicks": 0,
            "pwa_app_installed": 0,
            "pwa_return_sessions": 0,
            "deep_read_pages": 0,
            "quick_bounce_pages": 0,
        },
        "pages": [],
        "pwa_metrics": {
            "install_clicks": 0,
            "app_installed": 0,
            "return_sessions": 0,
            "standalone_opens": 0,
            "top_articles": [],
            "by_category": {},
            "by_desk": {},
        },
        "utm_channels": {
            ch: {
                "sessions": 0,
                "engaged_sessions": 0,
                "avg_duration_sec": 0.0,
                "event_count": 0,
                "conversions": 0,
                "custom_conversions": 0,
                "elesurvivor_clicks": 0,
                "newsletter_signups": 0,
                "pwa_install_clicks": 0,
                "alerts_state_changes": 0,
            }
            for ch in TRACKED_UTM_CHANNELS
        },
        "utm_rows": [],
        "us_states": [],
    }
    if error:
        payload["error"] = error[:300]
    return payload


def _match_tracked_channel(source: str, medium: str) -> str | None:
    s = (source or "").strip().lower()
    m = (medium or "").strip().lower()
    if (
        s == "yt_fw"
        or s.startswith("yt_fw_")
        or "yt_fw" in s
        or "youtube_fw" in s
        or "foldedworldv1" in s
        or (("youtube" in s or "youtu.be" in s or s in ("yt", "yt_shorts", "youtube_shorts")) and ("folded" in s or "folded" in m))
    ):
        return "yt_fw"
    if s in TRACKED_UTM_CHANNELS:
        return s
    ordered_channels = sorted(TRACKED_UTM_CHANNELS, key=len, reverse=True)
    for ch in ordered_channels:
        if s.startswith(f"{ch}_"):
            return ch
    for ch in ordered_channels:
        if ch in s:
            return ch
    if "bluesky" in s or "bsky" in s:
        return "bsky"
    if s in ("telegram", "tg", "mwn_tg", "t.me") or s.startswith("tg_") or "telegram" in s or "t.me" in s or "mwn_tg" in s or "telegram" in m:
        return "telegram"
    if s in ("instagram", "ig", "l.instagram.com", "m.instagram.com") or s.startswith("ig_") or "instagram" in s or "instagram" in m:
        return "instagram"
    if "stateside" in s or ("facebook" in s and "stateside" in m):
        return "fb_sd"
    if "atlas" in s or ("facebook" in s and "atlas" in m):
        return "fb_am"
    if "stormline" in s or ("facebook" in s and "stormline" in m):
        return "fb_sr"
    if "everyday" in s or "dollar" in s or ("facebook" in s and ("everyday" in m or "dollar" in m)):
        return "fb_ed"
    if "mwndispatch" in s or "mwn_dispatch" in s or "mwn dispatch" in s or ("facebook" in s and "mwnd" in m):
        return "fb_mwnd"
    if "foldedworld" in s or "folded_world" in s or "folded world" in s or ("facebook" in s and "folded" in m):
        return "fb_fw"
    if "silicon" in s or ("facebook" in s and "silicon" in m):
        return "fb_ss"
    if "clearcents" in s or "clear cents" in s or ("facebook" in s and "clear" in m):
        return "fb_cc"
    if "homegrid" in s or "home grid" in s or ("facebook" in s and "homegrid" in m):
        return "fb_hg"
    if "plaincontext" in s or "plain context" in s or ("facebook" in s and "plain" in m):
        return "fb_pc"
    if "youtube" in s or "youtu.be" in s or s in ("yt", "yt_shorts", "youtube_shorts"):
        return "youtube"
    return None


def _load_mwn_article_catalog() -> dict[str, dict]:
    """Fetch mwnwire.live article metadata to resolve slug, title, category, and desk by path."""
    catalog: dict[str, dict] = {}
    base = "https://mwnwire.live"

    def _get_json(url: str):
        req = urllib.request.Request(url, headers={"User-Agent": "MWN-GA4-Collector/1.0"})
        with urllib.request.urlopen(req, timeout=12) as resp:
            return json.loads(resp.read().decode("utf-8", errors="ignore"))

    try:
        news_data = _get_json(f"{base}/data/news.json")
        slugs_data = _get_json(f"{base}/data/slugs.json")
        articles_data = _get_json(f"{base}/data/articles.json")
    except Exception:
        return catalog

    news_list = news_data.get("articles", []) if isinstance(news_data, dict) else []
    slug_map = slugs_data if isinstance(slugs_data, dict) else {}
    rep_map = articles_data if isinstance(articles_data, dict) else {}

    for item in news_list:
        if not isinstance(item, dict):
            continue
        url = (item.get("url") or "").strip()
        slug_path = (slug_map.get(url) or "").strip()
        if not slug_path:
            continue
        norm_path = _normalize_page_path(slug_path)
        slug_name = norm_path.split("/")[-1].removesuffix(".html")
        rep = rep_map.get(url) if isinstance(rep_map.get(url), dict) else {}
        desk = (rep.get("byline") or "").strip() or f"MWN {(item.get('category') or 'News').strip()} Desk"
        catalog[norm_path] = {
            "slug": slug_name,
            "title": (item.get("title") or "").strip(),
            "category": (item.get("category") or "General").strip(),
            "desk": desk,
        }
    return catalog


def fetch_ga4_metrics(property_id: str | None = None, sa_json: str | None = None, days: int = 7) -> dict:
    prop_id = (property_id or os.environ.get("GA4_PROPERTY_ID", "")).strip()
    sa_raw = (sa_json or os.environ.get("GA4_SERVICE_ACCOUNT_JSON", "")).strip()
    if not prop_id or not sa_raw:
        return empty_ga4_payload(status="not_configured", days=days)

    try:
        from google.analytics.data_v1beta import BetaAnalyticsDataClient
        from google.analytics.data_v1beta.types import DateRange, Dimension, Metric, RunReportRequest
        from google.oauth2 import service_account
    except Exception as e:
        return empty_ga4_payload(status="error_fallback", error=f"google-analytics-data import failed: {e}", days=days)

    try:
        sa_info = json.loads(sa_raw)
        creds = service_account.Credentials.from_service_account_info(
            sa_info,
            scopes=["https://www.googleapis.com/auth/analytics.readonly"],
        )
        client = BetaAnalyticsDataClient(credentials=creds)
        prop_name = f"properties/{prop_id}"
        date_range = [DateRange(start_date=f"{days}daysAgo", end_date="today")]

        # 1A. Article-level traffic & engagement by pagePath
        req_pages = RunReportRequest(
            property=prop_name,
            dimensions=[Dimension(name="pagePath")],
            metrics=[
                Metric(name="screenPageViews"),
                Metric(name="engagedSessions"),
                Metric(name="averageSessionDuration"),
                Metric(name="sessions"),
            ],
            date_ranges=date_range,
            limit=200,
        )
        resp_pages = client.run_report(req_pages)

        pages_map: dict[str, dict] = {}
        for row in resp_pages.rows:
            path = row.dimension_values[0].value or "/"
            views = int(float(row.metric_values[0].value or 0))
            engaged = int(float(row.metric_values[1].value or 0))
            avg_dur = round(float(row.metric_values[2].value or 0.0), 2)
            sessions = int(float(row.metric_values[3].value or 0))
            pages_map[path] = {
                "page_path": path,
                "screen_page_views": views,
                "sessions": sessions,
                "engaged_sessions": engaged,
                "average_session_duration": avg_dur,
                "scroll_events": 0,
                "outbound_clicks": 0,
                "elesurvivor_clicks": 0,
                "lead_events": 0,
                "pwa_install_clicks": 0,
                "pwa_app_installed": 0,
            }

        # 1B. Event counts per pagePath (scroll, deep_read_scroll, click, elesurvivor_click, generate_lead, newsletter_signup)
        default_scroll_by_path: dict[str, int] = {}
        deep_scroll_by_path: dict[str, int] = {}
        custom_ele_by_path: dict[str, int] = {}
        domain_ele_by_path: dict[str, int] = {}
        gen_lead_by_path: dict[str, int] = {}
        nl_signup_by_path: dict[str, int] = {}
        pwa_standalone_open_from_pages = 0

        req_events = RunReportRequest(
            property=prop_name,
            dimensions=[Dimension(name="pagePath"), Dimension(name="eventName")],
            metrics=[Metric(name="eventCount")],
            date_ranges=date_range,
            limit=500,
        )
        resp_events = client.run_report(req_events)
        for row in resp_events.rows:
            path = row.dimension_values[0].value or "/"
            ev_name = (row.dimension_values[1].value or "").strip().lower()
            ev_count = int(float(row.metric_values[0].value or 0))
            entry = pages_map.setdefault(
                path,
                {
                    "page_path": path,
                    "screen_page_views": 0,
                    "sessions": 0,
                    "engaged_sessions": 0,
                    "average_session_duration": 0.0,
                    "scroll_events": 0,
                    "outbound_clicks": 0,
                    "elesurvivor_clicks": 0,
                    "lead_events": 0,
                    "pwa_install_clicks": 0,
                    "pwa_app_installed": 0,
                },
            )
            if ev_name == "scroll":
                default_scroll_by_path[path] = default_scroll_by_path.get(path, 0) + ev_count
            elif ev_name == "deep_read_scroll":
                deep_scroll_by_path[path] = deep_scroll_by_path.get(path, 0) + ev_count
            elif ev_name == "click":
                entry["outbound_clicks"] += ev_count
            elif ev_name == "elesurvivor_click":
                custom_ele_by_path[path] = custom_ele_by_path.get(path, 0) + ev_count
            elif ev_name == "generate_lead":
                gen_lead_by_path[path] = gen_lead_by_path.get(path, 0) + ev_count
            elif ev_name == "newsletter_signup":
                nl_signup_by_path[path] = nl_signup_by_path.get(path, 0) + ev_count
            elif ev_name == "pwa_install_click":
                entry["pwa_install_clicks"] += ev_count
            elif ev_name == "pwa_app_installed":
                entry["pwa_app_installed"] += ev_count
            elif ev_name == "pwa_standalone_open":
                pwa_standalone_open_from_pages += ev_count

        # 1C. Optional outbound linkDomain breakdown for elesurvivor.com
        try:
            req_links = RunReportRequest(
                property=prop_name,
                dimensions=[Dimension(name="pagePath"), Dimension(name="linkDomain")],
                metrics=[Metric(name="eventCount")],
                date_ranges=date_range,
                limit=300,
            )
            resp_links = client.run_report(req_links)
            for row in resp_links.rows:
                path = row.dimension_values[0].value or "/"
                domain = (row.dimension_values[1].value or "").strip().lower()
                cnt = int(float(row.metric_values[0].value or 0))
                if "elesurvivor.com" in domain and path in pages_map:
                    domain_ele_by_path[path] = domain_ele_by_path.get(path, 0) + cnt
        except Exception as e:
            print(f"[GA4] linkDomain query warning: {e}")

        for path, entry in pages_map.items():
            entry["scroll_events"] = max(
                default_scroll_by_path.get(path, 0),
                deep_scroll_by_path.get(path, 0),
            )
            entry["elesurvivor_clicks"] = max(
                custom_ele_by_path.get(path, 0),
                domain_ele_by_path.get(path, 0),
            )
            entry["lead_events"] = max(
                gen_lead_by_path.get(path, 0),
                nl_signup_by_path.get(path, 0),
            )

        # 1D. Optional pageTitle breakdown for PWA install events
        page_titles: dict[str, str] = {}
        try:
            req_pwa_titles = RunReportRequest(
                property=prop_name,
                dimensions=[Dimension(name="pagePath"), Dimension(name="pageTitle"), Dimension(name="eventName")],
                metrics=[Metric(name="eventCount")],
                date_ranges=date_range,
                limit=500,
            )
            resp_pwa_titles = client.run_report(req_pwa_titles)
            for row in resp_pwa_titles.rows:
                path = row.dimension_values[0].value or "/"
                title = (row.dimension_values[1].value or "").strip()
                ev_name = (row.dimension_values[2].value or "").strip().lower()
                if ev_name in ("pwa_install_click", "pwa_app_installed") and title and path not in page_titles:
                    page_titles[path] = title
        except Exception:
            pass

        pages = sorted(
            pages_map.values(),
            key=lambda x: (x["engaged_sessions"], x["screen_page_views"]),
            reverse=True,
        )

        # 2. UTM Channel breakdown (sessionSource, sessionMedium)
        utm_metrics = ["sessions", "engagedSessions", "averageSessionDuration", "eventCount", "conversions"]
        try:
            req_utm = RunReportRequest(
                property=prop_name,
                dimensions=[Dimension(name="sessionSource"), Dimension(name="sessionMedium")],
                metrics=[Metric(name=m) for m in utm_metrics],
                date_ranges=date_range,
                limit=200,
            )
            resp_utm = client.run_report(req_utm)
            has_conversions = True
        except Exception:
            utm_metrics = ["sessions", "engagedSessions", "averageSessionDuration", "eventCount"]
            req_utm = RunReportRequest(
                property=prop_name,
                dimensions=[Dimension(name="sessionSource"), Dimension(name="sessionMedium")],
                metrics=[Metric(name=m) for m in utm_metrics],
                date_ranges=date_range,
                limit=200,
            )
            resp_utm = client.run_report(req_utm)
            has_conversions = False

        utm_channels = {
            ch: {
                "sessions": 0,
                "engaged_sessions": 0,
                "avg_duration_sec": 0.0,
                "event_count": 0,
                "conversions": 0,
                "custom_conversions": 0,
                "elesurvivor_clicks": 0,
                "newsletter_signups": 0,
                "pwa_install_clicks": 0,
                "alerts_state_changes": 0,
            }
            for ch in TRACKED_UTM_CHANNELS
        }
        utm_dur_acc: dict[str, list[tuple[float, int]]] = {ch: [] for ch in TRACKED_UTM_CHANNELS}
        utm_rows: list[dict] = []

        for row in resp_utm.rows:
            src = row.dimension_values[0].value or "(direct)"
            med = row.dimension_values[1].value or "(none)"
            sess = int(float(row.metric_values[0].value or 0))
            eng = int(float(row.metric_values[1].value or 0))
            dur = round(float(row.metric_values[2].value or 0.0), 2)
            ev = int(float(row.metric_values[3].value or 0))
            conv = int(float(row.metric_values[4].value or 0)) if has_conversions else 0

            utm_rows.append(
                {
                    "source": src,
                    "medium": med,
                    "sessions": sess,
                    "engaged_sessions": eng,
                    "avg_duration_sec": dur,
                    "event_count": ev,
                    "conversions": conv,
                }
            )
            matched = _match_tracked_channel(src, med)
            if matched:
                c = utm_channels[matched]
                c["sessions"] += sess
                c["engaged_sessions"] += eng
                c["event_count"] += ev
                c["conversions"] += conv
                if sess > 0:
                    utm_dur_acc[matched].append((dur, sess))

        for ch, pairs in utm_dur_acc.items():
            tot_s = sum(s for _, s in pairs)
            if tot_s > 0:
                utm_channels[ch]["avg_duration_sec"] = round(sum(d * s for d, s in pairs) / tot_s, 2)

        # 2B. Custom conversion events per sessionSource (elesurvivor_click, newsletter_signup, pwa_install_click, alerts_state_change)
        pwa_standalone_open_from_src = 0
        try:
            req_src_ev = RunReportRequest(
                property=prop_name,
                dimensions=[Dimension(name="sessionSource"), Dimension(name="sessionMedium"), Dimension(name="eventName")],
                metrics=[Metric(name="eventCount")],
                date_ranges=date_range,
                limit=500,
            )
            resp_src_ev = client.run_report(req_src_ev)
            gen_lead_by_ch: dict[str, int] = {}
            nl_signup_by_ch: dict[str, int] = {}
            for row in resp_src_ev.rows:
                src = row.dimension_values[0].value or ""
                med = row.dimension_values[1].value or ""
                ev_name = (row.dimension_values[2].value or "").strip().lower()
                cnt = int(float(row.metric_values[0].value or 0))
                if ev_name == "pwa_standalone_open" and cnt > 0:
                    pwa_standalone_open_from_src += cnt
                matched = _match_tracked_channel(src, med)
                if not matched or cnt <= 0:
                    continue
                c = utm_channels[matched]
                if ev_name == "elesurvivor_click":
                    c["elesurvivor_clicks"] += cnt
                elif ev_name == "generate_lead":
                    gen_lead_by_ch[matched] = gen_lead_by_ch.get(matched, 0) + cnt
                elif ev_name == "newsletter_signup":
                    nl_signup_by_ch[matched] = nl_signup_by_ch.get(matched, 0) + cnt
                elif ev_name in ("pwa_install_click", "pwa_app_installed"):
                    c["pwa_install_clicks"] += cnt
                elif ev_name == "alerts_state_change":
                    c["alerts_state_changes"] += cnt
            for ch_key, c in utm_channels.items():
                c["newsletter_signups"] = max(
                    gen_lead_by_ch.get(ch_key, 0),
                    nl_signup_by_ch.get(ch_key, 0),
                )
                c["custom_conversions"] = (
                    c["elesurvivor_clicks"] + c["newsletter_signups"] + c["pwa_install_clicks"]
                )
        except Exception as e:
            print(f"[GA4] sessionSource x eventName query warning: {e}")

        # 2C. Top U.S. states by sessions & engagedSessions
        us_states: list[dict] = []
        try:
            req_states = RunReportRequest(
                property=prop_name,
                dimensions=[Dimension(name="country"), Dimension(name="region")],
                metrics=[Metric(name="sessions"), Metric(name="engagedSessions")],
                date_ranges=date_range,
                limit=200,
            )
            resp_states = client.run_report(req_states)
            for row in resp_states.rows:
                country = (row.dimension_values[0].value or "").strip()
                region = (row.dimension_values[1].value or "").strip()
                if country.lower() != "united states" or not region or region == "(not set)":
                    continue
                sess = int(float(row.metric_values[0].value or 0))
                eng = int(float(row.metric_values[1].value or 0))
                if sess > 0:
                    us_states.append({"state": region, "sessions": sess, "engaged_sessions": eng})
            us_states.sort(key=lambda x: (x["sessions"], x["engaged_sessions"]), reverse=True)
            us_states = us_states[:15]
        except Exception as e:
            print(f"[GA4] US region query warning: {e}")

        pwa_standalone_open_total = 0
        try:
            req_ev_totals = RunReportRequest(
                property=prop_name,
                dimensions=[Dimension(name="eventName")],
                metrics=[Metric(name="eventCount")],
                date_ranges=date_range,
                limit=100,
            )
            resp_ev_totals = client.run_report(req_ev_totals)
            for row in resp_ev_totals.rows:
                ev_name = (row.dimension_values[0].value or "").strip().lower()
                if ev_name == "pwa_standalone_open":
                    pwa_standalone_open_total += int(float(row.metric_values[0].value or 0))
        except Exception as e:
            print(f"[GA4] eventName totals query warning: {e}")

        pwa_source_sessions = sum(
            int(r.get("sessions") or 0)
            for r in utm_rows
            if (r.get("source") or "").strip().lower() == "pwa"
        )
        pwa_standalone_open_events = max(
            pwa_standalone_open_from_pages,
            pwa_standalone_open_from_src,
            pwa_standalone_open_total,
        )
        pwa_return_sessions = max(pwa_source_sessions, pwa_standalone_open_events)

        catalog = _load_mwn_article_catalog()
        pwa_articles: list[dict] = []
        pwa_by_category: dict[str, dict] = {}
        pwa_by_desk: dict[str, dict] = {}

        for p in pages:
            clicks = int(p.get("pwa_install_clicks") or 0)
            installed = int(p.get("pwa_app_installed") or 0)
            if clicks <= 0 and installed <= 0:
                continue
            raw_path = p.get("page_path", "/")
            norm_path = _normalize_page_path(raw_path)
            meta = catalog.get(norm_path) or {}
            slug_name = meta.get("slug") or (norm_path.split("/")[-1].removesuffix(".html") if norm_path.startswith("/articles/") else "")
            title = meta.get("title") or page_titles.get(raw_path) or raw_path
            cat = meta.get("category") or ("Alerts & Tool" if norm_path == "/alerts.html" else "General")
            desk = meta.get("desk") or (f"MWN {cat} Desk" if cat not in ("General", "Alerts & Tool") else "MWN Wire")

            pwa_articles.append({
                "page_path": raw_path,
                "slug": slug_name,
                "title": title,
                "category": cat,
                "desk": desk,
                "install_clicks": clicks,
                "app_installed": installed,
                "url": f"https://mwnwire.live{raw_path}" if raw_path.startswith("/") else f"https://mwnwire.live/{raw_path}",
            })
            c_bucket = pwa_by_category.setdefault(cat, {"install_clicks": 0, "app_installed": 0, "articles": 0})
            c_bucket["install_clicks"] += clicks
            c_bucket["app_installed"] += installed
            c_bucket["articles"] += 1

            d_bucket = pwa_by_desk.setdefault(desk, {"install_clicks": 0, "app_installed": 0, "articles": 0})
            d_bucket["install_clicks"] += clicks
            d_bucket["app_installed"] += installed
            d_bucket["articles"] += 1

        pwa_articles.sort(key=lambda x: (x["install_clicks"], x["app_installed"]), reverse=True)
        pwa_install_clicks_total = sum(p.get("pwa_install_clicks", 0) for p in pages)
        pwa_app_installed_total = sum(p.get("pwa_app_installed", 0) for p in pages)
        pwa_metrics = {
            "install_clicks": pwa_install_clicks_total,
            "app_installed": pwa_app_installed_total,
            "return_sessions": pwa_return_sessions,
            "standalone_opens": pwa_standalone_open_events,
            "top_articles": pwa_articles[:20],
            "by_category": pwa_by_category,
            "by_desk": pwa_by_desk,
        }

        has_data = bool(pages or utm_rows)
        tot_views = sum(p["screen_page_views"] for p in pages)
        tot_sess = sum(p["sessions"] for p in pages)
        tot_eng = sum(p["engaged_sessions"] for p in pages)
        weighted_dur = (
            round(sum(p["average_session_duration"] * max(p["sessions"], 1) for p in pages) / max(sum(max(p["sessions"], 1) for p in pages), 1), 2)
            if pages
            else 0.0
        )
        try:
            req_totals = RunReportRequest(
                property=prop_name,
                dimensions=[],
                metrics=[
                    Metric(name="screenPageViews"),
                    Metric(name="sessions"),
                    Metric(name="engagedSessions"),
                    Metric(name="averageSessionDuration"),
                ],
                date_ranges=date_range,
                limit=1,
            )
            resp_totals = client.run_report(req_totals)
            if resp_totals.rows:
                trow = resp_totals.rows[0]
                tot_views = int(float(trow.metric_values[0].value or tot_views))
                tot_sess = int(float(trow.metric_values[1].value or tot_sess))
                tot_eng = int(float(trow.metric_values[2].value or tot_eng))
                weighted_dur = round(float(trow.metric_values[3].value or weighted_dur), 2)
        except Exception as e:
            print(f"[GA4] Property totals query warning (using page sums): {e}")

        return {
            "updated_at": _now_vn_iso(),
            "source": "ga4_data_api",
            "window_days": days,
            "status": "ok" if has_data else "pending_data",
            "has_data": has_data,
            "summary": {
                "total_views": tot_views,
                "total_sessions": tot_sess,
                "total_engaged_sessions": tot_eng,
                "avg_session_duration_sec": weighted_dur,
                "scroll_events": sum(p["scroll_events"] for p in pages),
                "outbound_clicks": sum(p["outbound_clicks"] for p in pages),
                "elesurvivor_clicks": sum(p["elesurvivor_clicks"] for p in pages),
                "lead_events": sum(p["lead_events"] for p in pages),
                "pwa_install_clicks": pwa_install_clicks_total,
                "pwa_app_installed": pwa_app_installed_total,
                "pwa_return_sessions": pwa_return_sessions,
                "deep_read_pages": sum(1 for p in pages if p["average_session_duration"] >= 30.0),
                "quick_bounce_pages": sum(1 for p in pages if p["screen_page_views"] >= 3 and p["average_session_duration"] < 5.0 and p["engaged_sessions"] == 0),
            },
            "pages": pages,
            "pwa_metrics": pwa_metrics,
            "utm_channels": utm_channels,
            "utm_rows": sorted(utm_rows, key=lambda x: (x["engaged_sessions"], x["sessions"]), reverse=True)[:50],
            "us_states": us_states,
        }
    except Exception as e:
        return empty_ga4_payload(status="error_fallback", error=str(e), days=days)


def save_ga4_metrics(payload: dict, out_path: Path = Path("data/ga4_metrics.json")) -> Path:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    if payload.get("status") == "error_fallback" and out_path.exists():
        try:
            prev = json.loads(out_path.read_text(encoding="utf-8"))
            if prev.get("has_data"):
                prev["last_error"] = payload.get("error", "")
                prev["last_checked_at"] = payload.get("updated_at", _now_vn_iso())
                out_path.write_text(json.dumps(prev, indent=2, ensure_ascii=False), encoding="utf-8")
                return out_path
        except Exception:
            pass
    out_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    return out_path


def load_dual_web_signals(
    web_health_path: Path = Path("data/web_health.json"),
    ga4_path: Path = Path("data/ga4_metrics.json"),
) -> tuple[dict, dict]:
    """Load GoatCounter (web_health.json) and GA4 (ga4_metrics.json) with graceful fallback."""
    web_health: dict = {}
    ga4_metrics: dict = {}
    try:
        if web_health_path.exists():
            web_health = json.loads(web_health_path.read_text(encoding="utf-8"))
    except Exception:
        web_health = {}
    try:
        if ga4_path.exists():
            ga4_metrics = json.loads(ga4_path.read_text(encoding="utf-8"))
    except Exception:
        ga4_metrics = {}
    return web_health, ga4_metrics


def _normalize_page_path(path_or_url: str) -> str:
    s = (path_or_url or "").strip()
    if not s:
        return "/"
    if s.startswith("http://") or s.startswith("https://"):
        from urllib.parse import urlparse
        s = urlparse(s).path or "/"
    if not s.startswith("/"):
        s = "/" + s
    return s.rstrip("/") or "/"


def compute_pwa_conversion_bonus(
    path_or_url: str,
    ga4_metrics: dict,
    category: str = "",
    desk: str = "",
) -> tuple[float, list[str]]:
    """
    High-intent PWA conversion bonus with anti-noise minimum thresholds:
      - Article level: requires >= 3 install clicks or >= 2 app_installed events
      - Category level: requires >= 5 install clicks across >= 2 articles
      - Desk voice level: requires >= 5 install clicks across >= 2 articles
    Returns (bonus, explicit_reasons). Never raises.
    """
    if not (ga4_metrics or {}).get("has_data"):
        return 0.0, []

    bonus = 0.0
    reasons: list[str] = []
    norm_path = _normalize_page_path(path_or_url)
    pwa = (ga4_metrics or {}).get("pwa_metrics") or {}

    # 1. Article-level high-intent conversion bonus
    art_clicks = 0
    art_installed = 0
    for gp in (ga4_metrics or {}).get("pages") or []:
        if _normalize_page_path(gp.get("page_path", "")) == norm_path:
            art_clicks = int(gp.get("pwa_install_clicks") or 0)
            art_installed = int(gp.get("pwa_app_installed") or 0)
            break
    if art_clicks >= 3 or art_installed >= 2:
        pts = min(min(art_clicks, 15) * 0.6 + min(art_installed, 10) * 1.2, 6.0)
        bonus += pts
        reasons.append(f"pwa_install_click(article={norm_path}: clicks={art_clicks}, installed={art_installed}, +{pts:.2f})")

    # 2. Category-level high-intent conversion bonus
    cat_key = (category or "").strip()
    if cat_key:
        cat_bucket = (pwa.get("by_category") or {}).get(cat_key) or {}
        cat_clicks = int(cat_bucket.get("install_clicks") or 0)
        cat_articles = int(cat_bucket.get("articles") or 0)
        if cat_clicks >= 5 and cat_articles >= 2:
            pts = min((cat_clicks - 4) * 0.25, 2.0)
            bonus += pts
            reasons.append(f"pwa_install_click(category={cat_key}: clicks={cat_clicks}, articles={cat_articles}, +{pts:.2f})")

    # 3. Desk-voice-level high-intent conversion bonus
    desk_key = (desk or "").strip()
    if desk_key:
        desk_bucket = (pwa.get("by_desk") or {}).get(desk_key) or {}
        desk_clicks = int(desk_bucket.get("install_clicks") or 0)
        desk_articles = int(desk_bucket.get("articles") or 0)
        if desk_clicks >= 5 and desk_articles >= 2:
            pts = min((desk_clicks - 4) * 0.20, 1.5)
            bonus += pts
            reasons.append(f"pwa_install_click(desk={desk_key}: clicks={desk_clicks}, articles={desk_articles}, +{pts:.2f})")

    return round(bonus, 3), reasons


def compute_dual_web_bonus(
    path_or_url: str,
    channel_key: str,
    web_health: dict,
    ga4_metrics: dict,
    category: str = "",
    desk: str = "",
    reasons_out: list[str] | None = None,
) -> float:
    """
    Blend GoatCounter fast hourly click signal with GA4 deep engagement & conversion quality.
    Returns a bounded bonus (or small quick-bounce penalty). Never raises.
    """
    bonus = 0.0
    norm_path = _normalize_page_path(path_or_url)

    # 1. Fast signal: GoatCounter top_pages & referrers
    traffic = (web_health or {}).get("traffic") or {}
    for p in traffic.get("top_pages") or []:
        if _normalize_page_path(p.get("path", "")) == norm_path:
            views = int(p.get("views") or 0)
            bonus += min(views / 20.0, 1.0)
            break

    ch_low = (channel_key or "").strip().lower()
    if ch_low:
        for r in traffic.get("referrers") or []:
            src = (r.get("source") or "").strip().lower()
            if ch_low in src:
                bonus += min(int(r.get("visits") or 0) / 30.0, 0.5)
                break

    # 2. Deep signal: GA4 (only when has_data is True)
    if (ga4_metrics or {}).get("has_data"):
        for gp in ga4_metrics.get("pages") or []:
            if _normalize_page_path(gp.get("page_path", "")) == norm_path:
                eng = int(gp.get("engaged_sessions") or 0)
                dur = float(gp.get("average_session_duration") or 0.0)
                views = int(gp.get("screen_page_views") or 0)
                ele = int(gp.get("elesurvivor_clicks") or 0)
                leads = int(gp.get("lead_events") or 0)

                bonus += min(eng, 20) * 0.12
                if dur >= 60.0:
                    bonus += 2.5
                elif dur >= 30.0:
                    bonus += 1.5
                elif views >= 3 and dur < 5.0 and eng == 0:
                    bonus -= 1.0

                bonus += min(ele, 10) * 1.2
                bonus += min(leads, 10) * 2.0
                break

        utm_ch = (ga4_metrics.get("utm_channels") or {}).get(ch_low) or {}
        ch_eng = int(utm_ch.get("engaged_sessions") or 0)
        ch_conv = int(utm_ch.get("conversions") or 0)
        if ch_eng > 0:
            bonus += min(ch_eng, 25) * 0.04
        if ch_conv > 0:
            bonus += min(ch_conv, 10) * 0.3

        pwa_bonus, pwa_reasons = compute_pwa_conversion_bonus(
            path_or_url, ga4_metrics, category=category, desk=desk
        )
        if pwa_bonus > 0:
            bonus += pwa_bonus
            if reasons_out is not None:
                reasons_out.extend(pwa_reasons)

    return round(bonus, 3)


def main():
    parser = argparse.ArgumentParser(description="Fetch GA4 behavioral & UTM conversion metrics.")
    parser.add_argument("--days", type=int, default=7)
    parser.add_argument("--dry-run", action="store_true", help="Fetch and print summary without writing data/ga4_metrics.json")
    args = parser.parse_args()

    payload = fetch_ga4_metrics(days=args.days)
    print(
        f"[GA4] status={payload['status']} | has_data={payload['has_data']} | "
        f"pages={len(payload['pages'])} | utm_rows={len(payload['utm_rows'])} | "
        f"engaged={payload['summary']['total_engaged_sessions']} | "
        f"avg_dur={payload['summary']['avg_session_duration_sec']}s | "
        f"elesurvivor={payload['summary']['elesurvivor_clicks']} | leads={payload['summary']['lead_events']}"
    )
    if payload.get("error"):
        print(f"[GA4] fallback note: {payload['error']}")
    if not args.dry_run:
        out = save_ga4_metrics(payload)
        print(f"[GA4] Saved {out}")


if __name__ == "__main__":
    main()
