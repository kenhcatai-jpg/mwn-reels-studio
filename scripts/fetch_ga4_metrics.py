#!/usr/bin/env python3
"""
GA4 Data API Collector for MWN (Dual Pipeline with GoatCounter).
Pulls 7-day behavioral & conversion metrics by:
  1) pagePath: screenPageViews, engagedSessions, averageSessionDuration,
     scroll, click (outbound to elesurvivor.com), generate_lead / newsletter_signup
  2) sessionSource + sessionMedium: engagedSessions, eventCount, conversions
     for tracked UTM channels (fb_mwn, fb_usfd, fb_atw, fb_agw, fb_mwnd, fb_sd, bsky, pinterest)

Graceful fallback: never raises on missing credentials, 24-48h GA4 lag (0 rows),
or transient API errors.
"""
import argparse
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

VN_TZ = timezone(timedelta(hours=7))
TRACKED_UTM_CHANNELS = (
    "fb_mwn",
    "fb_usfd",
    "fb_atw",
    "fb_agw",
    "fb_mwnd",
    "fb_sd",
    "bsky",
    "pinterest",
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
            "deep_read_pages": 0,
            "quick_bounce_pages": 0,
        },
        "pages": [],
        "utm_channels": {ch: {"sessions": 0, "engaged_sessions": 0, "avg_duration_sec": 0.0, "event_count": 0, "conversions": 0} for ch in TRACKED_UTM_CHANNELS},
        "utm_rows": [],
    }
    if error:
        payload["error"] = error[:300]
    return payload


def _match_tracked_channel(source: str, medium: str) -> str | None:
    s = (source or "").strip().lower()
    m = (medium or "").strip().lower()
    for ch in TRACKED_UTM_CHANNELS:
        if s == ch or s.startswith(f"{ch}_") or ch in s:
            return ch
    if "bluesky" in s or "bsky" in s:
        return "bsky"
    if "pinterest" in s or "pin" in s or "mwn_pin" in s:
        return "pinterest"
    if "stateside" in s or ("facebook" in s and "stateside" in m):
        return "fb_sd"
    return None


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
            }

        # 1B. Event counts per pagePath (scroll, click, generate_lead, newsletter_signup)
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
                },
            )
            if ev_name == "scroll":
                entry["scroll_events"] += ev_count
            elif ev_name == "click":
                entry["outbound_clicks"] += ev_count
            elif ev_name in ("generate_lead", "newsletter_signup"):
                entry["lead_events"] += ev_count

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
                    pages_map[path]["elesurvivor_clicks"] += cnt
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
            ch: {"sessions": 0, "engaged_sessions": 0, "avg_duration_sec": 0.0, "event_count": 0, "conversions": 0}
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

        has_data = bool(pages or utm_rows)
        tot_views = sum(p["screen_page_views"] for p in pages)
        tot_sess = sum(p["sessions"] for p in pages)
        tot_eng = sum(p["engaged_sessions"] for p in pages)
        weighted_dur = (
            round(sum(p["average_session_duration"] * max(p["sessions"], 1) for p in pages) / max(sum(max(p["sessions"], 1) for p in pages), 1), 2)
            if pages
            else 0.0
        )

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
                "deep_read_pages": sum(1 for p in pages if p["average_session_duration"] >= 30.0),
                "quick_bounce_pages": sum(1 for p in pages if p["screen_page_views"] >= 3 and p["average_session_duration"] < 5.0 and p["engaged_sessions"] == 0),
            },
            "pages": pages,
            "utm_channels": utm_channels,
            "utm_rows": sorted(utm_rows, key=lambda x: (x["engaged_sessions"], x["sessions"]), reverse=True)[:50],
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


def compute_dual_web_bonus(
    path_or_url: str,
    channel_key: str,
    web_health: dict,
    ga4_metrics: dict,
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
