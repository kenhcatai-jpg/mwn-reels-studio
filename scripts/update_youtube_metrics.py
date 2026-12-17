#!/usr/bin/env python3
"""
2x/Day YouTube (@mwnwire) & GA4 Attribution Collector for MWN.

Collects:
  1. Channel 28-day overview: total subscribers, 28d views, 28d watch hours,
     avg view duration/percentage, likes, comments, subscribers gained/lost.
  2. Per-video metrics (16:9 & 9:16 Shorts): merged from data/youtube_episodes.json,
     YouTube Analytics API v2, YouTube Data API v3 (with RSS fallback on 403 quota),
     30s retention via elapsedVideoTimeRatio, and optional data/youtube_studio_overrides.json
     (for Impressions/CTR which YouTube Analytics API v2 does not expose).
  3. GA4 YouTube -> mwnwire.live & mwnwire.live/alerts attribution (28d overview +
     per-episode utm_campaign sessions/users).

Outputs data/youtube_metrics.json (publicly consumed by mwnwire.live/dashboard.html).
"""
from __future__ import annotations

import argparse
import json
import os
import re
import time
import urllib.parse
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

import requests

CHANNEL_ID = "UC4FHLKLesqWHcQuDCQ_b9fw"
UPLOADS_PLAYLIST_ID = "UU4FHLKLesqWHcQuDCQ_b9fw"
CHANNEL_HANDLE = "@mwnwire"
CHANNEL_TITLE = "Meridian World News"
CHANNEL_URL = "https://www.youtube.com/@mwnwire"
VN_TZ = timezone(timedelta(hours=7))
COMPOSIO_MCP_URL = "https://connect.composio.dev/mcp"
EPISODE_RE = re.compile(r"\b((?:EP|SH)\d{2,4})\b", re.IGNORECASE)
UTM_CAMPAIGN_RE = re.compile(r"utm_campaign=([A-Za-z0-9._-]+)")
ISO_DUR_RE = re.compile(r"^PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?$", re.IGNORECASE)


def _now_vn_iso() -> str:
    return datetime.now(VN_TZ).isoformat(timespec="seconds")


def parse_iso8601_duration(raw: str | None) -> float | None:
    if not raw:
        return None
    m = ISO_DUR_RE.match(raw.strip())
    if not m:
        return None
    h = int(m.group(1) or 0)
    mins = int(m.group(2) or 0)
    secs = int(m.group(3) or 0)
    return float(h * 3600 + mins * 60 + secs)


def load_json_safe(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def composio_proxy_get(
    session: requests.Session,
    comp_key: str,
    endpoint: str,
    max_retries: int = 4,
) -> tuple[int, dict[str, Any]]:
    payload = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {
            "name": "COMPOSIO_PROXY_EXECUTE",
            "arguments": {
                "toolkit_slug": "youtube",
                "method": "GET",
                "endpoint": endpoint,
            },
        },
    }
    headers = {
        "x-consumer-api-key": comp_key,
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
        "User-Agent": "MWN-YouTube-Metrics/1.0",
    }
    for attempt in range(max_retries):
        resp = session.post(COMPOSIO_MCP_URL, json=payload, headers=headers, timeout=45)
        if resp.status_code >= 500 and attempt < max_retries - 1:
            wait_s = min(30, 5 * (attempt + 1))
            print(f"[YT] Composio HTTP {resp.status_code}, retrying in {wait_s}s...")
            time.sleep(wait_s)
            continue
        if resp.status_code >= 400:
            return resp.status_code, {"error": resp.text[:400]}

        raw = resp.text
        parsed: dict[str, Any] | None = None
        for line in raw.splitlines():
            if line.startswith("data: "):
                parsed = json.loads(line[6:])
                break
        if parsed is None:
            parsed = resp.json()
        try:
            txt = parsed.get("result", {}).get("content", [{}])[0].get("text")
            if isinstance(txt, str) and txt.strip():
                parsed = json.loads(txt)
        except Exception:
            pass

        proxy_data = parsed.get("data") or {}
        status = int(proxy_data.get("status") or 0)
        body = proxy_data.get("data") or {}
        if status == 429 and attempt < max_retries - 1:
            wait_s = min(60, 8 * (attempt + 1))
            print(f"[YT] Rate limit (429), sleeping {wait_s}s before retry...")
            time.sleep(wait_s)
            continue
        return status, body if isinstance(body, dict) else {"raw": body}
    return 429, {"error": "rate_limit_exhausted"}


def fetch_public_subscriber_count(session: requests.Session, channel_url: str = CHANNEL_URL) -> int | None:
    try:
        r = session.get(
            channel_url,
            headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"},
            timeout=15,
        )
        if r.status_code != 200:
            return None
        m = re.search(r'"subscriberCountText":\s*\{\s*"simpleText":\s*"([^"]+)"', r.text)
        if not m:
            return None
        txt = m.group(1).lower().replace(",", "").replace("subscribers", "").replace("subscriber", "").strip()
        mult = 1
        if txt.endswith("k"):
            mult = 1000
            txt = txt[:-1]
        elif txt.endswith("m"):
            mult = 1_000_000
            txt = txt[:-1]
        return int(round(float(txt) * mult))
    except Exception:
        return None


def fetch_public_rss_videos(session: requests.Session, channel_id: str = CHANNEL_ID) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    try:
        r = session.get(
            f"https://www.youtube.com/feeds/videos.xml?channel_id={channel_id}",
            headers={"User-Agent": "MWN-YouTube-Metrics/1.0"},
            timeout=15,
        )
        if r.status_code != 200:
            return out
        entries = re.findall(
            r"<entry>(.*?)</entry>",
            r.text,
            re.S,
        )
        for ent in entries:
            vid_m = re.search(r"<yt:videoId>([^<]+)</yt:videoId>", ent)
            title_m = re.search(r"<title>([^<]+)</title>", ent)
            pub_m = re.search(r"<published>([^<]+)</published>", ent)
            desc_m = re.search(r"<media:description>(.*?)</media:description>", ent, re.S)
            if not vid_m:
                continue
            vid = vid_m.group(1).strip()
            out[vid] = {
                "video_id": vid,
                "title": title_m.group(1).strip() if title_m else "",
                "published_at": pub_m.group(1).strip() if pub_m else "",
                "description": desc_m.group(1).strip() if desc_m else "",
                "watch_url": f"https://youtu.be/{vid}",
            }
    except Exception:
        pass
    return out


def _extract_google_error_reason(body: Any) -> str:
    if not isinstance(body, dict):
        return ""
    err = body.get("error")
    if isinstance(err, dict):
        errs = err.get("errors")
        if isinstance(errs, list) and errs and isinstance(errs[0], dict):
            reason = str(errs[0].get("reason") or "").strip()
            msg = str(errs[0].get("message") or err.get("message") or "").strip()
            if reason and msg:
                return f"{reason}: {msg[:140]}"
            return reason or msg[:140]
        msg = str(err.get("message") or "").strip()
        if msg:
            return msg[:140]
    return ""


def get_youtube_oauth_access_token(
    session: requests.Session,
    refresh_token_env: str = "YOUTUBE_REFRESH_TOKEN",
) -> tuple[str | None, str | None]:
    cid = os.environ.get("YOUTUBE_CLIENT_ID", "").strip()
    csec = os.environ.get("YOUTUBE_CLIENT_SECRET", "").strip()
    rtok = os.environ.get(refresh_token_env, "").strip()
    if not (cid and csec and rtok):
        return None, "not_configured"
    try:
        r = session.post(
            "https://oauth2.googleapis.com/token",
            data={
                "client_id": cid,
                "client_secret": csec,
                "refresh_token": rtok,
                "grant_type": "refresh_token",
            },
            timeout=20,
        )
        if r.status_code != 200:
            return None, f"oauth_refresh_http_{r.status_code}"
        tok = str(r.json().get("access_token") or "").strip()
        if not tok:
            return None, "oauth_no_access_token"
        return tok, None
    except Exception as exc:
        return None, f"oauth_error:{type(exc).__name__}"


def fetch_data_api_videos(
    session: requests.Session,
    comp_key: str,
    yt_api_key: str,
    extra_video_ids: set[str] | None = None,
    channel_id: str = CHANNEL_ID,
    uploads_playlist_id: str = UPLOADS_PLAYLIST_ID,
    refresh_token_env: str = "YOUTUBE_REFRESH_TOKEN",
) -> tuple[bool, int | None, dict[str, dict[str, Any]], str, str]:
    """Try YouTube Data API v3 for channel subscribers and uploads list.

    Priority: direct YouTube OAuth -> YOUTUBE_API_KEY -> Composio proxy.
    """
    subs_total: int | None = None
    videos: dict[str, dict[str, Any]] = {}

    oauth_token, oauth_err = get_youtube_oauth_access_token(session, refresh_token_env=refresh_token_env)
    if oauth_err and oauth_err != "not_configured":
        print(f"[YT] Direct YouTube OAuth refresh failed: {oauth_err}")

    backends: list[tuple[str, Any]] = []
    if oauth_token:
        def _get_oauth(ep: str) -> tuple[int, dict[str, Any]]:
            r = session.get(ep, headers={"Authorization": f"Bearer {oauth_token}"}, timeout=20)
            try:
                return r.status_code, r.json()
            except Exception:
                return r.status_code, {}
        backends.append(("oauth", _get_oauth))
    if yt_api_key:
        def _get_apikey(ep: str) -> tuple[int, dict[str, Any]]:
            sep = "&" if "?" in ep else "?"
            url = f"{ep}{sep}key={urllib.parse.quote(yt_api_key)}"
            r = session.get(url, timeout=20)
            try:
                return r.status_code, r.json()
            except Exception:
                return r.status_code, {}
        backends.append(("api_key", _get_apikey))
    if comp_key:
        backends.append(("composio", lambda ep: composio_proxy_get(session, comp_key, ep)))

    if not backends:
        return False, None, {}, "not_configured", "none"

    active_mode = "none"
    _get = None
    ch_body: dict[str, Any] = {}
    last_err_status = "not_configured"
    for mode, getter in backends:
        ch_ep = (
            f"https://www.googleapis.com/youtube/v3/channels?part=statistics&id={channel_id}"
            if mode == "api_key"
            else "https://www.googleapis.com/youtube/v3/channels?part=statistics&mine=true"
        )
        st, body = getter(ch_ep)
        if st == 200:
            active_mode = mode
            _get = getter
            ch_body = body
            break
        reason = _extract_google_error_reason(body)
        last_err_status = f"http_{st}:{reason.split(':', 1)[0]}" if reason else f"http_{st}"
        print(f"[YT] Data API ({mode}) /channels HTTP {st}" + (f" -> {reason}" if reason else ""))

    if _get is None:
        return False, None, {}, last_err_status, "none"

    items = ch_body.get("items") or []
    if items and isinstance(items[0], dict):
        stats = items[0].get("statistics") or {}
        if stats.get("subscriberCount") is not None:
            subs_total = int(stats["subscriberCount"])

    vid_ids: list[str] = []
    seen_vids: set[str] = set()
    page_token: str | None = None
    for _ in range(20):  # up to 1,000 uploads
        pl_ep = f"https://www.googleapis.com/youtube/v3/playlistItems?part=contentDetails&playlistId={uploads_playlist_id}&maxResults=50"
        if page_token:
            pl_ep += f"&pageToken={urllib.parse.quote(page_token)}"
        pl_st, pl_body = _get(pl_ep)
        if pl_st != 200:
            reason = _extract_google_error_reason(pl_body)
            print(f"[YT] Data API ({active_mode}) /playlistItems HTTP {pl_st}" + (f" -> {reason}" if reason else ""))
            if not vid_ids and not extra_video_ids:
                return True, subs_total, videos, f"playlist_http_{pl_st}", active_mode
            break
        for it in (pl_body.get("items") or []):
            if not isinstance(it, dict):
                continue
            vid = str((it.get("contentDetails") or {}).get("videoId") or "").strip()
            if vid and vid not in seen_vids:
                seen_vids.add(vid)
                vid_ids.append(vid)
        next_tok = str(pl_body.get("nextPageToken") or "").strip()
        if not next_tok or next_tok == page_token:
            break
        page_token = next_tok

    for extra_vid in sorted(extra_video_ids or ()):
        if extra_vid and extra_vid not in seen_vids:
            seen_vids.add(extra_vid)
            vid_ids.append(extra_vid)

    if not vid_ids:
        return True, subs_total, videos, "ok", active_mode

    for i in range(0, len(vid_ids), 50):
        batch = ",".join(vid_ids[i : i + 50])
        vst, vbody = _get(
            f"https://www.googleapis.com/youtube/v3/videos?part=snippet,contentDetails,statistics,status&id={batch}"
        )
        if vst != 200:
            reason = _extract_google_error_reason(vbody)
            print(f"[YT] Data API ({active_mode}) /videos HTTP {vst}" + (f" -> {reason}" if reason else ""))
            break
        for it in vbody.get("items") or []:
            vid = str(it.get("id") or "").strip()
            if not vid:
                continue
            snip = it.get("snippet") or {}
            cdet = it.get("contentDetails") or {}
            stat = it.get("statistics") or {}
            vstatus = it.get("status") or {}
            videos[vid] = {
                "video_id": vid,
                "title": str(snip.get("title") or "").strip(),
                "description": str(snip.get("description") or "").strip(),
                "published_at": str(snip.get("publishedAt") or "").strip(),
                "duration_seconds": parse_iso8601_duration(cdet.get("duration")),
                "privacy_status": str(vstatus.get("privacyStatus") or "").strip(),
                "views": int(stat.get("viewCount") or 0),
                "likes": int(stat.get("likeCount") or 0),
                "comments": int(stat.get("commentCount") or 0),
                "watch_url": f"https://youtu.be/{vid}",
            }
    return True, subs_total, videos, "ok", active_mode


def _ya_rows_to_dicts(body: dict[str, Any]) -> list[dict[str, Any]]:
    headers = [h.get("name") for h in (body.get("columnHeaders") or [])]
    rows = body.get("rows") or []
    out: list[dict[str, Any]] = []
    for row in rows:
        if isinstance(row, list) and len(row) == len(headers):
            out.append(dict(zip(headers, row)))
    return out


def _make_oauth_getter(
    session: requests.Session,
    oauth_token: str,
) -> Callable[[str], tuple[int, dict[str, Any]]]:
    def _get_oauth(ep: str) -> tuple[int, dict[str, Any]]:
        r = session.get(ep, headers={"Authorization": f"Bearer {oauth_token}"}, timeout=20)
        try:
            return r.status_code, r.json()
        except Exception:
            return r.status_code, {}

    return _get_oauth


def fetch_youtube_analytics(
    session: requests.Session,
    comp_key: str,
    start_28d: str,
    end_date: str,
    oauth_token: str | None = None,
) -> dict[str, Any]:
    result: dict[str, Any] = {
        "connected": False,
        "status": "not_configured",
        "auth_mode": "none",
        "overview": {},
        "daily_28d": [],
        "by_video": {},
    }
    backends: list[tuple[str, Callable[[str], tuple[int, dict[str, Any]]]]] = []
    if oauth_token:
        backends.append(("oauth", _make_oauth_getter(session, oauth_token)))
    if comp_key:
        backends.append(("composio", lambda ep: composio_proxy_get(session, comp_key, ep)))
    if not backends:
        return result

    # 1. 28-day channel totals
    ep_tot = (
        f"https://youtubeanalytics.googleapis.com/v2/reports?ids=channel==MINE"
        f"&startDate={start_28d}&endDate={end_date}"
        f"&metrics=views,estimatedMinutesWatched,averageViewDuration,averageViewPercentage,likes,comments,subscribersGained,subscribersLost"
    )
    active_mode = "none"
    _get: Callable[[str], tuple[int, dict[str, Any]]] | None = None
    b1: dict[str, Any] = {}
    last_err = "not_configured"
    for mode, getter in backends:
        st1, body1 = getter(ep_tot)
        if st1 == 200:
            active_mode = mode
            _get = getter
            b1 = body1
            break
        reason = _extract_google_error_reason(body1)
        last_err = f"http_{st1}:{reason.split(':', 1)[0]}" if reason else f"http_{st1}"
        print(f"[YT] Analytics ({mode}) HTTP {st1}" + (f" -> {reason}" if reason else ""))

    if _get is None:
        result["status"] = last_err
        return result

    result["connected"] = True
    result["status"] = "ok"
    result["auth_mode"] = active_mode
    tot_rows = _ya_rows_to_dicts(b1)
    if tot_rows:
        r0 = tot_rows[0]
        mins = int(r0.get("estimatedMinutesWatched") or 0)
        result["overview"] = {
            "views_28d": int(r0.get("views") or 0),
            "watch_minutes_28d": mins,
            "watch_hours_28d": round(mins / 60.0, 2),
            "avg_view_duration_sec_28d": int(r0.get("averageViewDuration") or 0),
            "avg_view_percentage_28d": round(float(r0.get("averageViewPercentage") or 0.0), 2),
            "likes_28d": int(r0.get("likes") or 0),
            "comments_28d": int(r0.get("comments") or 0),
            "subscribers_gained_28d": int(r0.get("subscribersGained") or 0),
            "subscribers_lost_28d": int(r0.get("subscribersLost") or 0),
        }

    inter_call_sleep = 1.5 if active_mode == "composio" else 0.2
    time.sleep(inter_call_sleep)

    # 2. 28-day daily series
    ep_day = (
        f"https://youtubeanalytics.googleapis.com/v2/reports?ids=channel==MINE"
        f"&startDate={start_28d}&endDate={end_date}&dimensions=day"
        f"&metrics=views,estimatedMinutesWatched,subscribersGained&sort=day"
    )
    st2, b2 = _get(ep_day)
    if st2 == 200:
        for r in _ya_rows_to_dicts(b2):
            mins = int(r.get("estimatedMinutesWatched") or 0)
            result["daily_28d"].append({
                "date": str(r.get("day") or ""),
                "views": int(r.get("views") or 0),
                "watch_hours": round(mins / 60.0, 2),
                "subscribers_gained": int(r.get("subscribersGained") or 0),
            })

    time.sleep(inter_call_sleep)

    # 3. Per-video metrics (all-time)
    ep_vid = (
        f"https://youtubeanalytics.googleapis.com/v2/reports?ids=channel==MINE"
        f"&startDate=2025-01-01&endDate={end_date}&dimensions=video"
        f"&metrics=views,estimatedMinutesWatched,averageViewDuration,averageViewPercentage,likes,comments,subscribersGained"
        f"&sort=-views&maxResults=100"
    )
    st3, b3 = _get(ep_vid)
    if st3 == 200:
        for r in _ya_rows_to_dicts(b3):
            vid = str(r.get("video") or "").strip()
            if not vid:
                continue
            mins = int(r.get("estimatedMinutesWatched") or 0)
            result["by_video"][vid] = {
                "views": int(r.get("views") or 0),
                "watch_hours": round(mins / 60.0, 2),
                "avg_view_duration_sec": int(r.get("averageViewDuration") or 0),
                "avg_view_percentage": round(float(r.get("averageViewPercentage") or 0.0), 2),
                "likes": int(r.get("likes") or 0),
                "comments": int(r.get("comments") or 0),
                "subscribers_gained": int(r.get("subscribersGained") or 0),
            }

    return result


def fetch_video_retention_30s(
    session: requests.Session,
    comp_key: str,
    video_id: str,
    duration_seconds: float | None,
    end_date: str,
    oauth_token: str | None = None,
) -> float | None:
    if (not comp_key and not oauth_token) or duration_seconds is None or duration_seconds < 30.0:
        return None
    target_ratio = 30.0 / duration_seconds
    ep = (
        f"https://youtubeanalytics.googleapis.com/v2/reports?ids=channel==MINE"
        f"&startDate=2025-01-01&endDate={end_date}&dimensions=elapsedVideoTimeRatio"
        f"&metrics=audienceWatchRatio&filters={urllib.parse.quote(f'video=={video_id}')}"
        f"&sort=elapsedVideoTimeRatio"
    )
    st, body = 0, {}
    if oauth_token:
        st, body = _make_oauth_getter(session, oauth_token)(ep)
    if st != 200 and comp_key:
        st, body = composio_proxy_get(session, comp_key, ep, max_retries=2)
    if st != 200:
        return None
    pts: list[tuple[float, float]] = []
    for r in _ya_rows_to_dicts(body):
        try:
            pts.append((float(r["elapsedVideoTimeRatio"]), float(r["audienceWatchRatio"])))
        except Exception:
            continue
    if not pts:
        return None
    pts.sort(key=lambda x: x[0])
    if target_ratio <= pts[0][0]:
        return round(pts[0][1] * 100.0, 1)
    if target_ratio >= pts[-1][0]:
        return round(pts[-1][1] * 100.0, 1)
    for (x0, y0), (x1, y1) in zip(pts, pts[1:]):
        if x0 <= target_ratio <= x1:
            if x1 == x0:
                return round(y0 * 100.0, 1)
            interp = y0 + (y1 - y0) * ((target_ratio - x0) / (x1 - x0))
            return round(interp * 100.0, 1)
    return None


def _is_youtube_source(src: str) -> bool:
    s = (src or "").strip().lower()
    return ("youtube" in s) or ("youtu.be" in s) or s in ("yt", "yt_shorts", "youtube_shorts") or s.startswith("yt_")


def _is_alerts_path(path: str) -> bool:
    p = (path or "").strip().lower().rstrip("/")
    return p in ("/alerts", "/alerts.html") or p.startswith("/alerts/")


def fetch_ga4_youtube_attribution(prop_id: str, sa_raw: str) -> dict[str, Any]:
    out: dict[str, Any] = {
        "connected": False,
        "status": "not_configured",
        "overview": {
            "web_visits_28d": 0,
            "web_users_28d": 0,
            "web_engaged_28d": 0,
            "alerts_visits_28d": 0,
            "alerts_users_28d": 0,
            "alerts_pageviews_28d": 0,
        },
        "campaigns": {},
        "campaign_list": [],
    }
    if not prop_id or not sa_raw:
        return out

    try:
        from google.analytics.data_v1beta import BetaAnalyticsDataClient
        from google.analytics.data_v1beta.types import DateRange, Dimension, Metric, RunReportRequest
        from google.oauth2 import service_account
    except Exception as e:
        out["status"] = f"import_error: {e}"
        return out

    try:
        creds = service_account.Credentials.from_service_account_info(
            json.loads(sa_raw),
            scopes=["https://www.googleapis.com/auth/analytics.readonly"],
        )
        client = BetaAnalyticsDataClient(credentials=creds)
        prop_name = f"properties/{prop_id}"
        dr_28d = [DateRange(start_date="28daysAgo", end_date="today")]
        dr_365d = [DateRange(start_date="365daysAgo", end_date="today")]

        # A. 28d YouTube -> mwnwire.live
        r_web = client.run_report(RunReportRequest(
            property=prop_name,
            dimensions=[Dimension(name="sessionSource")],
            metrics=[Metric(name="sessions"), Metric(name="totalUsers"), Metric(name="engagedSessions")],
            date_ranges=dr_28d,
            limit=200,
        ))
        for row in r_web.rows:
            if _is_youtube_source(row.dimension_values[0].value):
                out["overview"]["web_visits_28d"] += int(float(row.metric_values[0].value or 0))
                out["overview"]["web_users_28d"] += int(float(row.metric_values[1].value or 0))
                out["overview"]["web_engaged_28d"] += int(float(row.metric_values[2].value or 0))

        # B. 28d YouTube -> mwnwire.live/alerts
        r_alerts = client.run_report(RunReportRequest(
            property=prop_name,
            dimensions=[Dimension(name="sessionSource"), Dimension(name="pagePath")],
            metrics=[Metric(name="sessions"), Metric(name="totalUsers"), Metric(name="screenPageViews")],
            date_ranges=dr_28d,
            limit=500,
        ))
        for row in r_alerts.rows:
            if _is_youtube_source(row.dimension_values[0].value) and _is_alerts_path(row.dimension_values[1].value):
                out["overview"]["alerts_visits_28d"] += int(float(row.metric_values[0].value or 0))
                out["overview"]["alerts_users_28d"] += int(float(row.metric_values[1].value or 0))
                out["overview"]["alerts_pageviews_28d"] += int(float(row.metric_values[2].value or 0))

        # C1. 365d Per-Campaign YouTube -> Web
        campaigns: dict[str, dict[str, Any]] = {}
        r_camp = client.run_report(RunReportRequest(
            property=prop_name,
            dimensions=[Dimension(name="sessionSource"), Dimension(name="sessionCampaignName")],
            metrics=[Metric(name="sessions"), Metric(name="totalUsers"), Metric(name="engagedSessions")],
            date_ranges=dr_365d,
            limit=500,
        ))
        for row in r_camp.rows:
            src = row.dimension_values[0].value or ""
            camp = (row.dimension_values[1].value or "").strip()
            if not _is_youtube_source(src) or not camp or camp in ("(not set)", "(direct)"):
                continue
            key = camp.lower()
            bucket = campaigns.setdefault(key, {
                "campaign": camp,
                "sessions": 0,
                "users": 0,
                "engaged_sessions": 0,
                "alerts_sessions": 0,
            })
            bucket["sessions"] += int(float(row.metric_values[0].value or 0))
            bucket["users"] += int(float(row.metric_values[1].value or 0))
            bucket["engaged_sessions"] += int(float(row.metric_values[2].value or 0))

        # C2. 365d Per-Campaign YouTube -> /alerts
        r_camp_alerts = client.run_report(RunReportRequest(
            property=prop_name,
            dimensions=[Dimension(name="sessionSource"), Dimension(name="sessionCampaignName"), Dimension(name="pagePath")],
            metrics=[Metric(name="sessions")],
            date_ranges=dr_365d,
            limit=500,
        ))
        for row in r_camp_alerts.rows:
            src = row.dimension_values[0].value or ""
            camp = (row.dimension_values[1].value or "").strip()
            path = row.dimension_values[2].value or ""
            if not _is_youtube_source(src) or not _is_alerts_path(path) or not camp:
                continue
            key = camp.lower()
            if key in campaigns:
                campaigns[key]["alerts_sessions"] += int(float(row.metric_values[0].value or 0))

        out["connected"] = True
        out["status"] = "ok"
        out["campaigns"] = campaigns
        out["campaign_list"] = sorted(campaigns.values(), key=lambda x: x["sessions"], reverse=True)
    except Exception as e:
        out["status"] = f"error: {str(e)[:200]}"
    return out


def _load_fw_episodes_as_registry(path: Path) -> dict[str, dict[str, Any]]:
    raw = load_json_safe(path, [])
    reg: dict[str, dict[str, Any]] = {}
    if not isinstance(raw, list):
        return reg
    for it in raw:
        if not isinstance(it, dict):
            continue
        vid = str(it.get("yt_video_id") or "").strip()
        if not vid:
            continue
        reg[vid] = {
            "video_id": vid,
            "episode": str(it.get("episode") or "").strip(),
            "format": str(it.get("format") or "9:16"),
            "published_at": str(it.get("published_at") or ""),
            "title": str(it.get("yt_title") or it.get("episode") or ""),
            "watch_url": str(it.get("yt_watch_url") or f"https://youtu.be/{vid}"),
            "privacy_status": "public",
            "utm_campaign": str(it.get("utm_campaign") or "folded_world"),
        }
    return reg


def collect_folded_world_channel(
    session: requests.Session,
    prev_fw: dict[str, Any],
    ga4: dict[str, Any],
    start_28d: str,
    yt_api_key: str,
    end_date: str = "",
) -> dict[str, Any]:
    fw_id = "UCNnfExCxLPsuV4cZ_C5Emog"
    fw_uploads = "UUNnfExCxLPsuV4cZ_C5Emog"
    fw_handle = "@FoldedWorldv1"
    fw_title = "Folded World"
    fw_url = f"https://www.youtube.com/channel/{fw_id}"
    if not end_date:
        end_date = datetime.now(timezone.utc).date().strftime("%Y-%m-%d")

    reg_by_vid = _load_fw_episodes_as_registry(Path("data/folded_world_episodes.json"))
    prev_videos = {
        v.get("video_id"): v
        for v in (prev_fw.get("videos") or [])
        if isinstance(v, dict) and v.get("video_id")
    }
    extra_vids = set(reg_by_vid.keys()) | set(prev_videos.keys())

    data_ok, subs_total, data_videos, data_status, data_auth_mode = fetch_data_api_videos(
        session,
        comp_key="",
        yt_api_key=yt_api_key,
        extra_video_ids=extra_vids,
        channel_id=fw_id,
        uploads_playlist_id=fw_uploads,
        refresh_token_env="YOUTUBE_REFRESH_TOKEN_FW",
    )
    if subs_total is None:
        subs_total = fetch_public_subscriber_count(session, channel_url=fw_url)
    if subs_total is None:
        subs_total = int((prev_fw.get("overview") or {}).get("subscribers_total") or 0)

    rss_videos = {} if data_videos else fetch_public_rss_videos(session, channel_id=fw_id)

    fw_oauth_token, fw_oauth_err = get_youtube_oauth_access_token(
        session, refresh_token_env="YOUTUBE_REFRESH_TOKEN_FW"
    )
    if fw_oauth_err and fw_oauth_err != "not_configured":
        print(f"[YT] Folded World OAuth refresh failed for analytics: {fw_oauth_err}")

    ya = fetch_youtube_analytics(
        session,
        comp_key="",
        start_28d=start_28d,
        end_date=end_date,
        oauth_token=fw_oauth_token,
    )
    if not ya["connected"]:
        if fw_oauth_err and ya["status"] == "not_configured":
            ya["status"] = fw_oauth_err
        if prev_fw.get("overview"):
            ya_overview = {
                k: (prev_fw["overview"].get(k) or 0)
                for k in (
                    "views_28d", "watch_minutes_28d", "watch_hours_28d",
                    "avg_view_duration_sec_28d", "avg_view_percentage_28d",
                    "likes_28d", "comments_28d", "subscribers_gained_28d", "subscribers_lost_28d",
                )
            }
            daily_28d = prev_fw.get("daily_28d") or []
        else:
            ya_overview = {}
            daily_28d = []
    else:
        ya_overview = ya["overview"]
        daily_28d = ya["daily_28d"]

    ga4_camp_map = ga4.get("campaigns") or {}
    fw_campaigns = [
        c for c in (ga4.get("campaign_list") or [])
        if isinstance(c, dict) and str(c.get("campaign") or "").lower().startswith("folded_world")
    ]
    fw_web_visits = sum(int(c.get("sessions") or 0) for c in fw_campaigns)
    fw_web_users = sum(int(c.get("users") or 0) for c in fw_campaigns)
    fw_alerts_visits = sum(int(c.get("alerts_sessions") or 0) for c in fw_campaigns)

    all_vids = (
        set(reg_by_vid.keys())
        | set(ya["by_video"].keys())
        | set(data_videos.keys())
        | set(rss_videos.keys())
        | set(prev_videos.keys())
    )
    merged_videos: list[dict[str, Any]] = []
    retention_calls = 0
    for vid in all_vids:
        reg = reg_by_vid.get(vid) or {}
        dv = data_videos.get(vid) or rss_videos.get(vid) or {}
        pv = prev_videos.get(vid) or {}
        yv = ya["by_video"].get(vid) or {}

        dur = dv.get("duration_seconds") if dv.get("duration_seconds") is not None else pv.get("duration_seconds")
        ya_views = int(yv.get("views") or 0) if yv else 0
        da_views = int(dv.get("views") or 0) if dv.get("views") is not None else 0
        pv_views = int(pv.get("views") or 0) if (not yv and dv.get("views") is None) else 0
        views = max(ya_views, da_views, pv_views)

        retention_30s = None
        if ya["connected"] and views > 0 and dur is not None and float(dur) >= 30.0 and retention_calls < 20:
            time.sleep(0.2)
            retention_30s = fetch_video_retention_30s(
                session, "", vid, float(dur), end_date, oauth_token=fw_oauth_token
            )
            retention_calls += 1
        if retention_30s is None:
            retention_30s = pv.get("retention_30s_pct")

        utm_camp = reg.get("utm_campaign") or pv.get("utm_campaign") or "folded_world"
        camp_stats = ga4_camp_map.get(utm_camp.lower(), {})
        merged_videos.append({
            "video_id": vid,
            "episode": reg.get("episode") or pv.get("episode") or "",
            "format": reg.get("format") or pv.get("format") or "9:16",
            "published_at": reg.get("published_at") or dv.get("published_at") or pv.get("published_at") or "",
            "title": reg.get("title") or dv.get("title") or pv.get("title") or "",
            "watch_url": reg.get("watch_url") or dv.get("watch_url") or f"https://youtu.be/{vid}",
            "privacy_status": dv.get("privacy_status") or reg.get("privacy_status") or pv.get("privacy_status") or "public",
            "duration_seconds": dur,
            "utm_campaign": utm_camp,
            "views": int(views or 0),
            "watch_hours": float(yv.get("watch_hours") if yv else (pv.get("watch_hours") or 0.0)),
            "avg_view_duration_sec": int(yv.get("avg_view_duration_sec") if yv else (pv.get("avg_view_duration_sec") or 0)),
            "avg_view_percentage": float(yv.get("avg_view_percentage") if yv else (pv.get("avg_view_percentage") or 0.0)),
            "retention_30s_pct": retention_30s,
            "likes": max(
                int(yv.get("likes") or 0) if yv else 0,
                int(dv.get("likes") or 0) if dv.get("likes") is not None else 0,
                int(pv.get("likes") or 0) if (not yv and dv.get("likes") is None) else 0,
            ),
            "comments": max(
                int(yv.get("comments") or 0) if yv else 0,
                int(dv.get("comments") or 0) if dv.get("comments") is not None else 0,
                int(pv.get("comments") or 0) if (not yv and dv.get("comments") is None) else 0,
            ),
            "subscribers_gained": int(yv.get("subscribers_gained") if yv else (pv.get("subscribers_gained") or 0)),
            "web_visits": int(camp_stats.get("sessions") or 0),
            "web_users": int(camp_stats.get("users") or 0),
            "alerts_visits": int(camp_stats.get("alerts_sessions") or 0),
        })
    merged_videos.sort(key=lambda x: x.get("published_at") or "", reverse=True)

    views_28d = sum(int(v.get("views") or 0) for v in merged_videos if (v.get("published_at") or "")[:10] >= start_28d)
    likes_28d = sum(int(v.get("likes") or 0) for v in merged_videos if (v.get("published_at") or "")[:10] >= start_28d)
    comments_28d = sum(int(v.get("comments") or 0) for v in merged_videos if (v.get("published_at") or "")[:10] >= start_28d)

    return {
        "channel": {
            "id": fw_id,
            "handle": fw_handle,
            "title": fw_title,
            "url": fw_url,
        },
        "sources": {
            "youtube_analytics": {
                "connected": ya["connected"],
                "status": ya["status"],
                "auth_mode": ya.get("auth_mode", "oauth"),
            },
            "youtube_data_api": {"connected": data_ok, "status": data_status, "auth_mode": data_auth_mode},
            "ga4": {"connected": ga4["connected"], "status": ga4["status"]},
        },
        "overview": {
            "subscribers_total": subs_total,
            "subscribers_gained_28d": int(ya_overview.get("subscribers_gained_28d") or 0),
            "subscribers_lost_28d": int(ya_overview.get("subscribers_lost_28d") or 0),
            "views_28d": max(int(ya_overview.get("views_28d") or 0), views_28d),
            "watch_hours_28d": float(ya_overview.get("watch_hours_28d") or 0.0),
            "watch_minutes_28d": int(ya_overview.get("watch_minutes_28d") or 0),
            "avg_view_duration_sec_28d": int(ya_overview.get("avg_view_duration_sec_28d") or 0),
            "avg_view_percentage_28d": float(ya_overview.get("avg_view_percentage_28d") or 0.0),
            "likes_28d": max(int(ya_overview.get("likes_28d") or 0), likes_28d),
            "comments_28d": max(int(ya_overview.get("comments_28d") or 0), comments_28d),
            "web_visits_28d": fw_web_visits,
            "web_users_28d": fw_web_users,
            "web_engaged_28d": fw_web_visits,
            "alerts_visits_28d": fw_alerts_visits,
            "alerts_users_28d": 0,
            "alerts_pageviews_28d": 0,
        },
        "daily_28d": daily_28d,
        "videos": merged_videos,
        "ga4_youtube_campaigns": fw_campaigns,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="Collect YouTube (@mwnwire) & GA4 metrics into data/youtube_metrics.json")
    ap.add_argument("--dry-run", action="store_true", help="Print summary without writing data/youtube_metrics.json")
    args = ap.parse_args()

    now_vn = datetime.now(VN_TZ)
    today_utc = datetime.now(timezone.utc).date()
    end_date = today_utc.strftime("%Y-%m-%d")
    start_28d = (today_utc - timedelta(days=28)).strftime("%Y-%m-%d")

    out_path = Path("data/youtube_metrics.json")
    prev = load_json_safe(out_path, {})
    prev_videos = {
        v.get("video_id"): v
        for v in (prev.get("videos") or [])
        if isinstance(v, dict) and v.get("video_id")
    }
    episodes_reg = load_json_safe(Path("data/youtube_episodes.json"), {})
    overrides = load_json_safe(Path("data/youtube_studio_overrides.json"), {})

    comp_key = (os.environ.get("YOUTUBE_COMPOSIO_API_KEY") or os.environ.get("COMPOSIO_API_KEY") or "").strip()
    yt_api_key = os.environ.get("YOUTUBE_API_KEY", "").strip()
    ga4_prop = os.environ.get("GA4_PROPERTY_ID", "").strip()
    ga4_sa = os.environ.get("GA4_SERVICE_ACCOUNT_JSON", "").strip()

    reg_by_vid = {
        e["video_id"]: e
        for e in (episodes_reg.get("episodes") or [])
        if isinstance(e, dict) and e.get("video_id")
    }

    session = requests.Session()

    # 1. YouTube Data API v3 (or RSS/public fallback)
    extra_vids = set(reg_by_vid.keys()) | set(prev_videos.keys())
    data_ok, subs_total, data_videos, data_status, data_auth_mode = fetch_data_api_videos(
        session, comp_key, yt_api_key, extra_video_ids=extra_vids
    )
    if subs_total is None:
        subs_total = fetch_public_subscriber_count(session)
    if subs_total is None:
        subs_total = int((prev.get("overview") or {}).get("subscribers_total") or 0)

    rss_videos = {} if data_videos else fetch_public_rss_videos(session)

    # 2. YouTube Analytics API v2
    ya = fetch_youtube_analytics(session, comp_key, start_28d, end_date)
    if not ya["connected"] and prev.get("overview"):
        ya_overview = {
            k: (prev["overview"].get(k) or 0)
            for k in (
                "views_28d", "watch_minutes_28d", "watch_hours_28d",
                "avg_view_duration_sec_28d", "avg_view_percentage_28d",
                "likes_28d", "comments_28d", "subscribers_gained_28d", "subscribers_lost_28d",
            )
        }
        daily_28d = prev.get("daily_28d") or []
    else:
        ya_overview = ya["overview"]
        daily_28d = ya["daily_28d"]

    # 3. GA4 YouTube -> Web
    ga4 = fetch_ga4_youtube_attribution(ga4_prop, ga4_sa)
    if not ga4["connected"] and prev.get("overview"):
        ga4_overview = {
            k: (prev["overview"].get(k) or 0)
            for k in (
                "web_visits_28d", "web_users_28d", "web_engaged_28d",
                "alerts_visits_28d", "alerts_users_28d", "alerts_pageviews_28d",
            )
        }
        ga4_campaigns = prev.get("ga4_youtube_campaigns") or []
        ga4_camp_map = {c["campaign"].lower(): c for c in ga4_campaigns if isinstance(c, dict) and c.get("campaign")}
    else:
        ga4_overview = ga4["overview"]
        ga4_campaigns = ga4["campaign_list"]
        ga4_camp_map = ga4["campaigns"]

    all_vids = set(reg_by_vid.keys()) | set(ya["by_video"].keys()) | set(data_videos.keys()) | set(rss_videos.keys()) | set(prev_videos.keys())

    merged_videos: list[dict[str, Any]] = []
    retention_calls = 0
    for vid in all_vids:
        reg = reg_by_vid.get(vid) or {}
        dv = data_videos.get(vid) or rss_videos.get(vid) or {}
        pv = prev_videos.get(vid) or {}
        yv = ya["by_video"].get(vid) or {}

        title = reg.get("title") or dv.get("title") or pv.get("title") or ""
        desc = dv.get("description") or ""
        ep = reg.get("episode") or pv.get("episode") or ""
        if not ep:
            m_ep = EPISODE_RE.search(f"{title} {desc}")
            if m_ep:
                ep = m_ep.group(1).upper()

        dur = reg.get("duration_seconds")
        if dur is None:
            dur = dv.get("duration_seconds")
        if dur is None:
            dur = pv.get("duration_seconds")

        fmt = reg.get("format") or pv.get("format") or ""
        if not fmt:
            if ep.upper().startswith("SH") or "#shorts" in f"{title} {desc}".lower() or (dur is not None and dur <= 60):
                fmt = "9:16"
            else:
                fmt = "16:9"

        utm_camp = reg.get("utm_campaign") or pv.get("utm_campaign") or ""
        if not utm_camp and desc:
            m_utm = UTM_CAMPAIGN_RE.search(desc)
            if m_utm:
                utm_camp = m_utm.group(1)

        ov = overrides.get(vid) or (overrides.get(ep) if ep else None) or {}
        impressions = ov.get("impressions") if ov.get("impressions") is not None else pv.get("impressions")
        ctr_pct = ov.get("ctr_pct") if ov.get("ctr_pct") is not None else pv.get("ctr_pct")

        ya_views = int(yv.get("views") or 0) if yv else 0
        da_views = int(dv.get("views") or 0) if dv.get("views") is not None else 0
        pv_views = int(pv.get("views") or 0) if (not yv and dv.get("views") is None) else 0
        views = max(ya_views, da_views, pv_views)
        retention_30s = ov.get("retention_30s_pct")
        if retention_30s is None and ya["connected"] and views > 0 and dur is not None and dur >= 30.0 and retention_calls < 20:
            time.sleep(1.2)
            retention_30s = fetch_video_retention_30s(session, comp_key, vid, float(dur), end_date)
            retention_calls += 1
        if retention_30s is None:
            retention_30s = pv.get("retention_30s_pct")

        # Match GA4 campaign
        camp_stats = ga4_camp_map.get(utm_camp.lower(), {}) if utm_camp else {}
        if not camp_stats and ep:
            ep_low = ep.lower()
            for ck, cv in ga4_camp_map.items():
                if ck == ep_low or ck.startswith(f"{ep_low}_"):
                    camp_stats = cv
                    break

        merged_videos.append({
            "video_id": vid,
            "episode": ep,
            "format": fmt,
            "parent_episode": reg.get("parent_episode") or pv.get("parent_episode"),
            "published_at": reg.get("published_at") or dv.get("published_at") or pv.get("published_at") or "",
            "title": title,
            "watch_url": reg.get("watch_url") or dv.get("watch_url") or f"https://youtu.be/{vid}",
            "privacy_status": dv.get("privacy_status") or reg.get("privacy_status") or pv.get("privacy_status") or "unlisted",
            "duration_seconds": dur,
            "topic_arc": reg.get("topic_arc") or pv.get("topic_arc") or "",
            "intro_style": reg.get("intro_style") or pv.get("intro_style") or "",
            "stat_card_position": reg.get("stat_card_position") or pv.get("stat_card_position") or "",
            "utm_campaign": utm_camp,
            "impressions": impressions,
            "ctr_pct": ctr_pct,
            "views": int(views or 0),
            "watch_hours": float(yv.get("watch_hours") if yv else (pv.get("watch_hours") or 0.0)),
            "avg_view_duration_sec": int(yv.get("avg_view_duration_sec") if yv else (pv.get("avg_view_duration_sec") or 0)),
            "avg_view_percentage": float(yv.get("avg_view_percentage") if yv else (pv.get("avg_view_percentage") or 0.0)),
            "retention_30s_pct": retention_30s,
            "likes": max(
                int(yv.get("likes") or 0) if yv else 0,
                int(dv.get("likes") or 0) if dv.get("likes") is not None else 0,
                int(pv.get("likes") or 0) if (not yv and dv.get("likes") is None) else 0,
            ),
            "comments": max(
                int(yv.get("comments") or 0) if yv else 0,
                int(dv.get("comments") or 0) if dv.get("comments") is not None else 0,
                int(pv.get("comments") or 0) if (not yv and dv.get("comments") is None) else 0,
            ),
            "subscribers_gained": int(yv.get("subscribers_gained") if yv else (pv.get("subscribers_gained") or 0)),
            "web_visits": int(camp_stats.get("sessions") or 0),
            "web_users": int(camp_stats.get("users") or 0),
            "alerts_visits": int(camp_stats.get("alerts_sessions") or 0),
        })

    merged_videos.sort(key=lambda x: x.get("published_at") or "", reverse=True)

    recent_28d_views = sum(
        int(v.get("views") or 0)
        for v in merged_videos
        if (v.get("published_at") or "")[:10] >= start_28d
    )
    recent_28d_likes = sum(
        int(v.get("likes") or 0)
        for v in merged_videos
        if (v.get("published_at") or "")[:10] >= start_28d
    )
    recent_28d_comments = sum(
        int(v.get("comments") or 0)
        for v in merged_videos
        if (v.get("published_at") or "")[:10] >= start_28d
    )

    prev_fw = (prev.get("channels") or {}).get("folded_world") or {}
    fw_payload = collect_folded_world_channel(
        session, prev_fw, ga4, start_28d, yt_api_key, end_date=end_date
    )

    payload = {
        "updated_at": now_vn.isoformat(timespec="seconds"),
        "channel": {
            "id": CHANNEL_ID,
            "handle": CHANNEL_HANDLE,
            "title": CHANNEL_TITLE,
            "url": CHANNEL_URL,
        },
        "window_days": 28,
        "sources": {
            "youtube_analytics": {"connected": ya["connected"], "status": ya["status"]},
            "youtube_data_api": {"connected": data_ok, "status": data_status, "auth_mode": data_auth_mode},
            "ga4": {"connected": ga4["connected"], "status": ga4["status"]},
        },
        "impressions_api_available": False,
        "impressions_note": "YouTube Analytics API v2 không cấp Impressions/CTR công khai; hiển thị từ data/youtube_studio_overrides.json nếu có.",
        "overview": {
            "subscribers_total": subs_total,
            "subscribers_gained_28d": int(ya_overview.get("subscribers_gained_28d") or 0),
            "subscribers_lost_28d": int(ya_overview.get("subscribers_lost_28d") or 0),
            "views_28d": max(int(ya_overview.get("views_28d") or 0), recent_28d_views),
            "watch_hours_28d": float(ya_overview.get("watch_hours_28d") or 0.0),
            "watch_minutes_28d": int(ya_overview.get("watch_minutes_28d") or 0),
            "avg_view_duration_sec_28d": int(ya_overview.get("avg_view_duration_sec_28d") or 0),
            "avg_view_percentage_28d": float(ya_overview.get("avg_view_percentage_28d") or 0.0),
            "likes_28d": max(int(ya_overview.get("likes_28d") or 0), recent_28d_likes),
            "comments_28d": max(int(ya_overview.get("comments_28d") or 0), recent_28d_comments),
            "web_visits_28d": int(ga4_overview.get("web_visits_28d") or 0),
            "web_users_28d": int(ga4_overview.get("web_users_28d") or 0),
            "web_engaged_28d": int(ga4_overview.get("web_engaged_28d") or 0),
            "alerts_visits_28d": int(ga4_overview.get("alerts_visits_28d") or 0),
            "alerts_users_28d": int(ga4_overview.get("alerts_users_28d") or 0),
            "alerts_pageviews_28d": int(ga4_overview.get("alerts_pageviews_28d") or 0),
        },
        "daily_28d": daily_28d,
        "videos": merged_videos,
        "ga4_youtube_campaigns": ga4_campaigns,
        "channels": {
            "mwnwire": {
                "channel": {
                    "id": CHANNEL_ID,
                    "handle": CHANNEL_HANDLE,
                    "title": CHANNEL_TITLE,
                    "url": CHANNEL_URL,
                },
                "sources": {
                    "youtube_analytics": {"connected": ya["connected"], "status": ya["status"]},
                    "youtube_data_api": {"connected": data_ok, "status": data_status, "auth_mode": data_auth_mode},
                    "ga4": {"connected": ga4["connected"], "status": ga4["status"]},
                },
                "overview": {
                    "subscribers_total": subs_total,
                    "subscribers_gained_28d": int(ya_overview.get("subscribers_gained_28d") or 0),
                    "subscribers_lost_28d": int(ya_overview.get("subscribers_lost_28d") or 0),
                    "views_28d": max(int(ya_overview.get("views_28d") or 0), recent_28d_views),
                    "watch_hours_28d": float(ya_overview.get("watch_hours_28d") or 0.0),
                    "watch_minutes_28d": int(ya_overview.get("watch_minutes_28d") or 0),
                    "avg_view_duration_sec_28d": int(ya_overview.get("avg_view_duration_sec_28d") or 0),
                    "avg_view_percentage_28d": float(ya_overview.get("avg_view_percentage_28d") or 0.0),
                    "likes_28d": max(int(ya_overview.get("likes_28d") or 0), recent_28d_likes),
                    "comments_28d": max(int(ya_overview.get("comments_28d") or 0), recent_28d_comments),
                    "web_visits_28d": int(ga4_overview.get("web_visits_28d") or 0),
                    "web_users_28d": int(ga4_overview.get("web_users_28d") or 0),
                    "web_engaged_28d": int(ga4_overview.get("web_engaged_28d") or 0),
                    "alerts_visits_28d": int(ga4_overview.get("alerts_visits_28d") or 0),
                    "alerts_users_28d": int(ga4_overview.get("alerts_users_28d") or 0),
                    "alerts_pageviews_28d": int(ga4_overview.get("alerts_pageviews_28d") or 0),
                },
                "daily_28d": daily_28d,
                "videos": merged_videos,
                "ga4_youtube_campaigns": ga4_campaigns,
            },
            "folded_world": fw_payload,
        },
    }

    print(
        f"[YT] subs={subs_total} | views_28d={payload['overview']['views_28d']} | "
        f"watch_h={payload['overview']['watch_hours_28d']} | web_28d={payload['overview']['web_visits_28d']} | "
        f"alerts_28d={payload['overview']['alerts_visits_28d']} | videos={len(merged_videos)} | "
        f"fw_subs={fw_payload['overview']['subscribers_total']} | fw_videos={len(fw_payload['videos'])} | "
        f"fw_ya={fw_payload['sources']['youtube_analytics']['status']} | "
        f"fw_avd={fw_payload['overview']['avg_view_duration_sec_28d']}s"
    )
    if not args.dry_run:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
        print(f"[YT] Saved {out_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
