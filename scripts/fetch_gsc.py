#!/usr/bin/env python3
"""
Google Search Console (webmasters v3) collector for MWN (https://mwnwire.live/).
Fetches 7d & 28d summary metrics (clicks, impressions, ctr, position),
up to 100 top queries, and up to 100 top pages into data/gsc_metrics.json
(dashboard.html renders a compact top-5 slice).

Graceful fallback: never raises on missing credentials, disabled API,
or pending GSC permission; writes structured status for dashboard.html.
"""
import argparse
import json
import os
import re
import urllib.parse
from datetime import datetime, timedelta, timezone
from pathlib import Path

SITE_URL = "https://mwnwire.live/"
SCOPES = ["https://www.googleapis.com/auth/webmasters.readonly"]
GSC_API_BASE = "https://searchconsole.googleapis.com/webmasters/v3/sites"
GSC_ROW_LIMIT = 100
DEFAULT_OUTPUT_PATH = Path("data/gsc_metrics.json")
VN_TZ = timezone(timedelta(hours=7))

_ENABLE_URL_RE = re.compile(
    r"https://console\.(?:developers\.)?google\.com/apis/api/searchconsole\.googleapis\.com/overview\?project=[^\s\"'<>]+"
)


def _now_vn_iso() -> str:
    return datetime.now(VN_TZ).isoformat(timespec="seconds")


def _empty_window(days: int, start_date: str = "", end_date: str = "") -> dict:
    return {
        "days": days,
        "start_date": start_date,
        "end_date": end_date,
        "clicks": 0,
        "impressions": 0,
        "ctr": 0.0,
        "position": 0.0,
        "top_queries": [],
        "top_pages": [],
    }


def _empty_payload(
    status: str = "not_configured",
    message: str = "",
    enable_api_url: str = "",
) -> dict:
    payload = {
        "updated_at": _now_vn_iso(),
        "site_url": SITE_URL,
        "source": "gsc_webmasters_v3",
        "status": status,
        "has_data": False,
        "message": message,
        "windows": {
            "7d": _empty_window(7),
            "28d": _empty_window(28),
        },
    }
    if enable_api_url:
        payload["enable_api_url"] = enable_api_url
    return payload


def _extract_path(page_url: str) -> str:
    raw = (page_url or "").strip()
    if not raw:
        return "/"
    parsed = urllib.parse.urlparse(raw)
    path = parsed.path or "/"
    if parsed.query:
        path = f"{path}?{parsed.query}"
    return path


def _query_gsc(
    requests_mod,
    access_token: str,
    start_date: str,
    end_date: str,
    dimensions: list[str],
    row_limit: int,
) -> tuple[int, dict]:
    encoded_site = urllib.parse.quote(SITE_URL, safe="")
    url = f"{GSC_API_BASE}/{encoded_site}/searchAnalytics/query"
    body: dict = {
        "startDate": start_date,
        "endDate": end_date,
        "rowLimit": row_limit,
        "dataState": "all",
    }
    if dimensions:
        body["dimensions"] = dimensions

    resp = requests_mod.post(
        url,
        headers={
            "Authorization": f"Bearer {access_token}",
            "Content-Type": "application/json",
        },
        json=body,
        timeout=20,
    )
    try:
        data = resp.json()
    except Exception:
        data = {"error": {"message": resp.text[:300]}}
    return resp.status_code, data


def _fetch_window(requests_mod, access_token: str, days: int) -> tuple[dict, tuple[int, dict] | None]:
    end_dt = datetime.now(timezone.utc).date()
    start_dt = end_dt - timedelta(days=days)
    start_str = start_dt.isoformat()
    end_str = end_dt.isoformat()
    win = _empty_window(days, start_str, end_str)

    # 1) Totals
    status, data = _query_gsc(requests_mod, access_token, start_str, end_str, [], 1)
    if status != 200:
        return win, (status, data)
    rows = data.get("rows") or []
    if rows:
        r0 = rows[0]
        win["clicks"] = int(r0.get("clicks") or 0)
        win["impressions"] = int(r0.get("impressions") or 0)
        win["ctr"] = round(float(r0.get("ctr") or 0.0) * 100.0, 2)
        win["position"] = round(float(r0.get("position") or 0.0), 1)

    # 2) Top 100 queries (dashboard keeps compact top 5 display)
    status_q, data_q = _query_gsc(requests_mod, access_token, start_str, end_str, ["query"], GSC_ROW_LIMIT)
    if status_q == 200:
        for r in data_q.get("rows") or []:
            keys = r.get("keys") or []
            q = str(keys[0] if keys else "").strip()
            if not q:
                continue
            win["top_queries"].append({
                "query": q,
                "clicks": int(r.get("clicks") or 0),
                "impressions": int(r.get("impressions") or 0),
                "ctr": round(float(r.get("ctr") or 0.0) * 100.0, 2),
                "position": round(float(r.get("position") or 0.0), 1),
            })

    # 3) Top 100 pages (dashboard keeps compact top 5 display)
    status_p, data_p = _query_gsc(requests_mod, access_token, start_str, end_str, ["page"], GSC_ROW_LIMIT)
    if status_p == 200:
        for r in data_p.get("rows") or []:
            keys = r.get("keys") or []
            page_url = str(keys[0] if keys else "").strip()
            if not page_url:
                continue
            win["top_pages"].append({
                "page": page_url,
                "path": _extract_path(page_url),
                "clicks": int(r.get("clicks") or 0),
                "impressions": int(r.get("impressions") or 0),
                "ctr": round(float(r.get("ctr") or 0.0) * 100.0, 2),
                "position": round(float(r.get("position") or 0.0), 1),
            })

    return win, None


def collect_gsc_metrics(sa_json: str | None = None) -> dict:
    sa_raw = (sa_json or os.environ.get("GA4_SERVICE_ACCOUNT_JSON", "")).strip()
    if not sa_raw:
        print("[GSC] GA4_SERVICE_ACCOUNT_JSON not set; writing not_configured status.")
        return _empty_payload(
            status="not_configured",
            message="Chưa cấu hình secret GA4_SERVICE_ACCOUNT_JSON.",
        )

    try:
        import requests as requests_mod
        from google.auth.transport.requests import Request as GoogleAuthRequest
        from google.oauth2 import service_account
    except Exception as exc:
        print(f"[GSC] Missing auth/requests dependency: {exc}")
        return _empty_payload(
            status="error",
            message=f"Thiếu thư viện google-auth/requests: {str(exc)[:180]}",
        )

    try:
        sa_info = json.loads(sa_raw)
        client_email = str(sa_info.get("client_email") or "").strip()
        project_id = str(sa_info.get("project_id") or "").strip()
        if client_email:
            print(f"[GSC] client_email => {client_email}")
        if project_id:
            print(f"[GSC] project_id => {project_id}")

        creds = service_account.Credentials.from_service_account_info(sa_info, scopes=SCOPES)
        creds.refresh(GoogleAuthRequest())
        access_token = creds.token
        if not access_token:
            return _empty_payload(status="error", message="Không lấy được OAuth2 access token.")

        w7, err7 = _fetch_window(requests_mod, access_token, 7)
        if err7:
            code, err_body = err7
            err_text = json.dumps(err_body, ensure_ascii=False)
            if code == 403 and (
                "SERVICE_DISABLED" in err_text
                or "accessNotConfigured" in err_text
                or "has not been used in project" in err_text
            ):
                m = _ENABLE_URL_RE.search(err_text)
                enable_url = (
                    m.group(0)
                    if m
                    else f"https://console.developers.google.com/apis/api/searchconsole.googleapis.com/overview?project={project_id}"
                )
                print(f"[GSC] Search Console API is disabled. ENABLE_API_URL => {enable_url}")
                return _empty_payload(
                    status="api_disabled",
                    message="Google Search Console API chưa được bật trong Google Cloud Project.",
                    enable_api_url=enable_url,
                )
            if code == 403:
                print("[GSC] Permission pending: add client_email to Google Search Console Users and permissions.")
                return _empty_payload(
                    status="pending_permission",
                    message="Đang chờ cấp quyền đọc (Restricted/Full) cho Service Account trong Google Search Console.",
                )
            msg = str((err_body.get("error") or {}).get("message") or err_text)[:220]
            print(f"[GSC] API HTTP {code}: {msg}")
            return _empty_payload(status="error", message=f"GSC API HTTP {code}: {msg}")

        w28, _ = _fetch_window(requests_mod, access_token, 28)
        has_data = bool(w28["impressions"] > 0 or w7["impressions"] > 0)
        return {
            "updated_at": _now_vn_iso(),
            "site_url": SITE_URL,
            "source": "gsc_webmasters_v3",
            "status": "ok",
            "has_data": has_data,
            "message": "" if has_data else "Đã kết nối Search Console, đang chờ Google đổ dữ liệu hiển thị.",
            "windows": {
                "7d": w7,
                "28d": w28,
            },
        }
    except Exception as exc:
        err_msg = str(exc)[:220]
        print(f"[GSC] Unexpected error: {err_msg}")
        return _empty_payload(status="error", message=f"Lỗi thu thập GSC: {err_msg}")


def main() -> int:
    parser = argparse.ArgumentParser(description="Fetch Google Search Console metrics for MWN")
    parser.add_argument("--output", default=str(DEFAULT_OUTPUT_PATH), help="Output JSON path")
    args = parser.parse_args()

    payload = collect_gsc_metrics()
    out_path = Path(args.output)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"[GSC] Wrote {out_path} (status={payload.get('status')}, has_data={payload.get('has_data')})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
