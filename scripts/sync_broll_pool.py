#!/usr/bin/env python3
"""
Automated Rolling B-Roll Pool Sync for MWN Reels Studio.

Maintains a clean, pre-vetted B-roll pool on Google Drive inside
MWN_YouTube_Queue/BROLL_Pool with 5 subfolders:
  - weather (target 20)
  - grid_blackout (target 20)
  - tech_ai (target 15)
  - us_policy_city (target 25)
  - noaa_nasa_live (1 daily NOAA GOES-19 CONUS GeoColor + up to 8 NASA assets)

Steps per run:
1. Authenticate to Google Drive using GDRIVE_* OAuth2 credentials.
2. Locate or create BROLL_Pool and its 5 category subfolders.
3. Read briefing_state.json (for used_media_files / rejected_broll_clips) and
   existing pool_manifest.json (to preserve metadata).
4. Delete any files in BROLL_Pool whose ID or media_id/name appears in
   used_media_files or rejected_broll_clips.
5. Refresh noaa_goes19_conus_latest.jpg and replenish deficits round-robin
   up to --max-new-clips (default 20).
6. Write/overwrite pool_manifest.json in BROLL_Pool and emit structured summary.
"""

from __future__ import annotations

import argparse
import base64
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.parse
from datetime import datetime, timezone
from typing import Any

import requests
from PIL import Image

GDRIVE_FILES_URL = "https://www.googleapis.com/drive/v3/files"
GDRIVE_UPLOAD_URL = "https://www.googleapis.com/upload/drive/v3/files"
GDRIVE_ABOUT_URL = "https://www.googleapis.com/drive/v3/about"
OAUTH_TOKEN_URL = "https://oauth2.googleapis.com/token"
COMPOSIO_MCP_URL = "https://connect.composio.dev/mcp"
FOLDER_MIME = "application/vnd.google-apps.folder"

UA = "Mozilla/5.0 (compatible; MWN-Broll-Pool-Sync/1.0)"
RAW_DOWNLOAD_MAX_BYTES = 60 * 1024 * 1024  # 60 MB
MAX_UPLOAD_BYTES = 9 * 1024 * 1024         # 9.0 MB
CLEANUP_MAX_MP4_BYTES = int(9.5 * 1024 * 1024)  # 9.5 MB
MIN_VIDEO_BYTES = 50 * 1024        # 50 KB
MIN_IMAGE_BYTES = 20 * 1024        # 20 KB
MIN_WIDTH_PX = 1080

CATEGORIES = [
    "weather",
    "grid_blackout",
    "tech_ai",
    "us_policy_city",
    "us_figures_gov",
    "daily_breaking",
    "noaa_nasa_live",
]

CATEGORY_TARGETS = {
    "weather": 20,
    "grid_blackout": 20,
    "tech_ai": 15,
    "us_policy_city": 25,
    "us_figures_gov": 20,
    "daily_breaking": 10,
    "noaa_nasa_live": 8,  # NASA assets (excludes daily noaa_goes19_conus_latest.jpg)
}

US_POLICY_SOURCE_ORDER = ["dvids", "pexels", "coverr", "archive", "pixabay"]
US_POLICY_MAX_PER_SOURCE = 6

CATEGORY_QUERIES = {
    "weather": [
        "dark storm clouds",
        "lightning storm night",
        "heavy rain street night",
        "flood water storm",
        "blizzard snow storm",
        "hurricane dark sky",
    ],
    "grid_blackout": [
        "power lines sunset dark",
        "electrical substation",
        "city skyline night",
        "flashlight dark candle",
        "power plant night",
        "electric tower storm",
    ],
    "tech_ai": [
        "server room dark",
        "data center",
        "network cables server",
        "microchip circuit closeup",
        "fiber optic telecom",
        "computer hardware dark",
    ],
    "us_policy_city": [
        "washington capitol building",
        "white house washington dc",
        "us supreme court building",
        "press conference podium microphones",
        "pentagon briefing washington",
        "courtroom gavel law",
        "voting ballot box election",
        "wall street stock exchange",
        "us dollar bills economy",
        "american flag government building",
        "american city skyline night",
        "highway traffic night",
    ],
    "us_figures_gov": [
        "President Donald Trump",
        "Donald Trump",
        "White House",
        "U.S. Capitol",
        "Pentagon press briefing",
        "Supreme Court Washington",
        "Federal Reserve",
    ],
    "daily_breaking": [],
    "noaa_nasa_live": [
        "Earth at Night",
        "hurricane from ISS",
        "storm from space ISS",
        "El Nino climate",
        "North America city lights night",
    ],
}

REJECT_KEYWORDS = {
    "cartoon", "animation", "animated", "anime", "illustration", "clipart",
    "drawing", "comic", "vector", "beach", "vacation", "sunny", "sunshine",
    "bikini", "tropical", "resort", "party", "wedding", "flower", "butterfly",
    "rainbow", "kids", "puppy", "kitten",
}

POLITICAL_CATEGORIES = {"us_policy_city", "us_figures_gov"}

POLITICAL_REQUIRED_KEYWORDS = (
    "trump", "white house", "capitol", "congress", "senate", "house",
    "federal reserve", "supreme court", "tariff", "economy", "washington",
    "president", "briefing", "hearing",
)

POLITICAL_OFFTOPIC_KEYWORDS = (
    "nasa", "eclipse", "moon", "exoplanet", "three gorges",
    "italian", "italy", "football", "baseball", "pitcher",
)

LOC_US_FIGURES_QUERIES = [
    ("White House Washington", ("white house",)),
    ("United States Capitol", ("capitol",)),
    ("Supreme Court Building Washington", ("supreme court",)),
    ("Federal Reserve Building Washington", ("federal reserve",)),
]

DVIDS_US_FIGURES_QUERY_RULES: dict[str, tuple[str, ...]] = {
    "president donald trump": ("trump", "potus"),
    "donald trump": ("trump", "potus"),
    "white house": ("white house",),
    "u.s. capitol": ("capitol",),
    "pentagon press briefing": ("pentagon",),
    "supreme court washington": ("supreme court",),
    "federal reserve": ("federal reserve",),
}

MWN_NEWS_JSON_URL = "https://mwnwire.live/data/news.json"
DAILY_BREAKING_CATEGORIES = {"us & canada", "business", "innovation", "readiness"}
DAILY_BREAKING_MAX_AGE_SECONDS = 24 * 3600
DAILY_BREAKING_STOPWORDS = {
    "the", "and", "for", "that", "this", "with", "from", "how", "what", "why",
    "who", "when", "where", "are", "was", "were", "has", "have", "had", "may",
    "can", "will", "could", "would", "should", "about", "into", "over", "after",
    "before", "under", "their", "your", "our", "all", "not", "but", "its", "out",
    "new", "one", "two", "year", "years", "day", "days", "here", "says", "said",
    "amid", "more", "most", "some", "things", "retort", "hosts", "look", "alike",
    "couldn", "stay", "peaks", "prepare", "biggest", "sunday", "monday",
    "tuesday", "wednesday", "thursday", "friday", "saturday", "untold",
    "untrue", "uncool", "paused", "work", "derailed",
}

BOOST_KEYWORDS = {
    "dark", "night", "storm", "rain", "lightning", "clouds", "dramatic",
    "thunder", "fog", "dusk", "twilight", "moody", "heavy", "blackout",
    "server", "skyline", "highway", "aerial", "urban",
    "capitol", "washington", "flag", "courthouse", "government",
    "finance", "economy", "podium", "congress", "pentagon", "briefing",
}

NOAA_LATEST_FILENAME = "noaa_goes19_conus_latest.jpg"
FILENAME_RE = re.compile(
    r"^(pixabay|coverr|pexels|dvids|archive|nasa|loc)_(video|image)_([A-Za-z0-9_-]+)_("
    + "|".join(CATEGORIES)
    + r")\.(mp4|jpg|jpeg|png)$",
    re.IGNORECASE,
)


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _parse_iso_utc(ts: str) -> datetime | None:
    raw = (ts or "").strip()
    if not raw:
        return None
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        return None


def write_step_summary(markdown_text: str) -> None:
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY", "").strip()
    if not summary_path:
        return
    try:
        with open(summary_path, "a", encoding="utf-8") as f:
            f.write(markdown_text.rstrip() + "\n\n")
    except Exception as exc:
        print(f"[WARN] Could not write GITHUB_STEP_SUMMARY: {exc}", file=sys.stderr)


# ---------------------------------------------------------------------------
# Google Drive OAuth2 + API v3 Helpers (aligned with youtube_queue_publisher.py)
# ---------------------------------------------------------------------------

def _parse_token_json(raw: str) -> dict[str, Any]:
    raw = raw.strip()
    if not raw:
        return {}
    if not raw.startswith("{"):
        try:
            raw = base64.b64decode(raw).decode("utf-8")
        except Exception:
            pass
    return json.loads(raw)


def get_gdrive_access_token(session: requests.Session) -> str:
    token_json_raw = os.environ.get("GDRIVE_TOKEN_JSON", "").strip()
    client_id = os.environ.get("GDRIVE_CLIENT_ID", "").strip()
    client_secret = os.environ.get("GDRIVE_CLIENT_SECRET", "").strip()
    refresh_token = os.environ.get("GDRIVE_REFRESH_TOKEN", "").strip()
    token_uri = OAUTH_TOKEN_URL

    if token_json_raw:
        data = _parse_token_json(token_json_raw)
        refresh_token = str(data.get("refresh_token") or refresh_token).strip()
        client_id = str(data.get("client_id") or client_id).strip()
        client_secret = str(data.get("client_secret") or client_secret).strip()
        token_uri = str(data.get("token_uri") or token_uri).strip()

    if not (refresh_token and client_id and client_secret):
        raise RuntimeError(
            "Missing Google Drive OAuth2 credentials. Configure GDRIVE_TOKEN_JSON "
            "or GDRIVE_CLIENT_ID / GDRIVE_CLIENT_SECRET / GDRIVE_REFRESH_TOKEN."
        )

    resp = session.post(
        token_uri,
        data={
            "client_id": client_id,
            "client_secret": client_secret,
            "refresh_token": refresh_token,
            "grant_type": "refresh_token",
        },
        timeout=30,
    )
    if resp.status_code != 200:
        raise RuntimeError(f"Google OAuth2 token refresh failed ({resp.status_code}): {resp.text[:500]}")
    tok = resp.json().get("access_token")
    if not tok:
        raise RuntimeError(f"Google OAuth2 response missing access_token: {resp.text[:500]}")
    return str(tok)


def drive_headers(access_token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {access_token}"}


def _get_header_ci(headers: dict[str, Any], key: str) -> str:
    low = key.lower()
    for k, v in (headers or {}).items():
        if str(k).lower() == low:
            return str(v)
    return ""


def composio_mcp_call(
    session: requests.Session,
    comp_key: str,
    tool_name: str,
    arguments: dict[str, Any],
) -> dict[str, Any]:
    payload = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": tool_name, "arguments": arguments},
    }
    resp = session.post(
        COMPOSIO_MCP_URL,
        json=payload,
        headers={
            "x-consumer-api-key": comp_key,
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "User-Agent": "MWN-Broll-Pool-Sync",
        },
        timeout=120,
    )
    if resp.status_code >= 400:
        raise RuntimeError(f"Composio MCP HTTP {resp.status_code}: {resp.text[:500]}")
    parsed: dict[str, Any] | None = None
    for line in resp.text.splitlines():
        if line.startswith("data: "):
            parsed = json.loads(line[6:])
            break
    if parsed is None:
        parsed = resp.json()
    try:
        txt = parsed.get("result", {}).get("content", [{}])[0].get("text")
        if isinstance(txt, str) and txt.strip():
            return json.loads(txt)
    except Exception:
        pass
    return parsed


def get_gdrive_client(session: requests.Session) -> dict[str, str]:
    has_oauth = bool(
        os.environ.get("GDRIVE_TOKEN_JSON", "").strip()
        or os.environ.get("GDRIVE_REFRESH_TOKEN", "").strip()
    )
    comp_key = os.environ.get("COMPOSIO_API_KEY", "").strip()
    if has_oauth:
        return {"mode": "oauth", "token": get_gdrive_access_token(session)}
    if comp_key:
        return {"mode": "composio", "comp_key": comp_key}
    raise RuntimeError(
        "Missing Google Drive credentials. Provide COMPOSIO_API_KEY (with active googledrive connection) "
        "or GDRIVE_TOKEN_JSON / GDRIVE_REFRESH_TOKEN."
    )


def verify_drive_account(session: requests.Session, drive_auth: dict[str, str]) -> str:
    if drive_auth["mode"] == "composio":
        res = composio_mcp_call(
            session,
            drive_auth["comp_key"],
            "COMPOSIO_PROXY_EXECUTE",
            {
                "toolkit_slug": "googledrive",
                "method": "GET",
                "endpoint": f"{GDRIVE_ABOUT_URL}?fields=user(emailAddress,displayName)",
            },
        )
        proxy_data = res.get("data") or {}
        if not res.get("successful") or proxy_data.get("status") != 200:
            raise RuntimeError(f"Composio Drive about.get failed: {json.dumps(res, ensure_ascii=False)[:500]}")
        user = (proxy_data.get("data") or {}).get("user") or {}
    else:
        resp = session.get(
            GDRIVE_ABOUT_URL,
            params={"fields": "user(emailAddress,displayName)"},
            headers=drive_headers(drive_auth["token"]),
            timeout=30,
        )
        if resp.status_code != 200:
            raise RuntimeError(f"Drive about.get failed ({resp.status_code}): {resp.text[:400]}")
        user = resp.json().get("user") or {}

    email = str(user.get("emailAddress") or "").strip()
    expected = os.environ.get("GDRIVE_EXPECTED_EMAIL", "").strip()
    if expected and email.lower() != expected.lower():
        raise RuntimeError(f"Drive account mismatch: expected {expected}, got {email}")
    print(f"[DRIVE] Authenticated as: {email or user.get('displayName', 'unknown')} (mode={drive_auth['mode']})")
    return email


def drive_list_files(
    session: requests.Session,
    drive_auth: dict[str, str],
    q: str,
    fields: str = "nextPageToken,files(id,name,mimeType,size,createdTime,modifiedTime)",
    order_by: str | None = None,
) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    page_token: str | None = None
    while True:
        params: dict[str, Any] = {
            "q": q,
            "fields": fields,
            "pageSize": 1000,
            "supportsAllDrives": "true",
            "includeItemsFromAllDrives": "true",
        }
        if order_by:
            params["orderBy"] = order_by
        if page_token:
            params["pageToken"] = page_token
        if drive_auth["mode"] == "composio":
            ep = f"{GDRIVE_FILES_URL}?{urllib.parse.urlencode(params)}"
            res = composio_mcp_call(
                session,
                drive_auth["comp_key"],
                "COMPOSIO_PROXY_EXECUTE",
                {"toolkit_slug": "googledrive", "method": "GET", "endpoint": ep},
            )
            proxy_data = res.get("data") or {}
            if not res.get("successful") or proxy_data.get("status") != 200:
                raise RuntimeError(f"Composio Drive files.list failed: {json.dumps(res, ensure_ascii=False)[:500]}")
            data = proxy_data.get("data") or {}
        else:
            resp = session.get(
                GDRIVE_FILES_URL,
                params=params,
                headers=drive_headers(drive_auth["token"]),
                timeout=30,
            )
            if resp.status_code != 200:
                raise RuntimeError(f"Drive files.list failed ({resp.status_code}): {resp.text[:500]}")
            data = resp.json()
        items.extend(data.get("files") or [])
        page_token = data.get("nextPageToken")
        if not page_token:
            break
    return items


def find_queue_folder_id(session: requests.Session, drive_auth: dict[str, str]) -> str:
    folder_id = os.environ.get("GDRIVE_QUEUE_FOLDER_ID", "").strip()
    if folder_id:
        return folder_id
    q = f"name = 'MWN_YouTube_Queue' and mimeType = '{FOLDER_MIME}' and trashed = false"
    matches = drive_list_files(session, drive_auth, q=q, order_by="createdTime asc")
    if not matches:
        raise RuntimeError("Google Drive folder 'MWN_YouTube_Queue' not found.")
    return str(matches[0]["id"])


def drive_find_or_create_folder(
    session: requests.Session,
    drive_auth: dict[str, str],
    name: str,
    parent_id: str,
) -> str:
    safe_name = name.replace("'", "\\'")
    q = (
        f"name = '{safe_name}' and '{parent_id}' in parents "
        f"and mimeType = '{FOLDER_MIME}' and trashed = false"
    )
    matches = drive_list_files(session, drive_auth, q=q, order_by="createdTime asc")
    if matches:
        return str(matches[0]["id"])

    body = {"name": name, "mimeType": FOLDER_MIME, "parents": [parent_id]}
    if drive_auth["mode"] == "composio":
        res = composio_mcp_call(
            session,
            drive_auth["comp_key"],
            "COMPOSIO_PROXY_EXECUTE",
            {
                "toolkit_slug": "googledrive",
                "method": "POST",
                "endpoint": f"{GDRIVE_FILES_URL}?supportsAllDrives=true&fields=id,name",
                "parameters": [{"name": "Content-Type", "type": "header", "value": "application/json; charset=UTF-8"}],
                "body": body,
            },
        )
        proxy_data = res.get("data") or {}
        if not res.get("successful") or proxy_data.get("status") not in (200, 201):
            raise RuntimeError(f"Composio Drive create folder '{name}' failed: {json.dumps(res, ensure_ascii=False)[:400]}")
        created = proxy_data.get("data") or {}
    else:
        resp = session.post(
            GDRIVE_FILES_URL,
            params={"supportsAllDrives": "true", "fields": "id,name"},
            headers={**drive_headers(drive_auth["token"]), "Content-Type": "application/json"},
            json=body,
            timeout=30,
        )
        if resp.status_code not in (200, 201):
            raise RuntimeError(f"Drive create folder '{name}' failed ({resp.status_code}): {resp.text[:400]}")
        created = resp.json()
    print(f"[DRIVE] Created folder '{name}' ({created['id']})")
    return str(created["id"])


def drive_download_bytes(session: requests.Session, drive_auth: dict[str, str], file_id: str) -> bytes:
    if drive_auth["mode"] == "composio":
        res = composio_mcp_call(
            session,
            drive_auth["comp_key"],
            "COMPOSIO_MULTI_EXECUTE_TOOL",
            {"tools": [{"tool_slug": "GOOGLEDRIVE_DOWNLOAD_FILE", "arguments": {"fileId": file_id}}]},
        )
        results = (res.get("data") or {}).get("results") or []
        r0 = (results[0].get("response") or {}) if results else {}
        s3url = ((r0.get("data") or {}).get("downloaded_file_content") or {}).get("s3url")
        if not s3url:
            raise RuntimeError(f"Composio GOOGLEDRIVE_DOWNLOAD_FILE failed for {file_id}: {json.dumps(res, ensure_ascii=False)[:400]}")
        resp = session.get(str(s3url), timeout=120)
        if resp.status_code != 200:
            raise RuntimeError(f"Composio Drive S3 download failed for {file_id} ({resp.status_code})")
        return resp.content

    resp = session.get(
        f"{GDRIVE_FILES_URL}/{file_id}",
        params={"alt": "media", "supportsAllDrives": "true"},
        headers=drive_headers(drive_auth["token"]),
        timeout=60,
    )
    if resp.status_code != 200:
        raise RuntimeError(f"Drive download failed for {file_id} ({resp.status_code}): {resp.text[:400]}")
    return resp.content


def drive_delete_file(session: requests.Session, drive_auth: dict[str, str], file_id: str) -> None:
    if drive_auth["mode"] == "composio":
        res = composio_mcp_call(
            session,
            drive_auth["comp_key"],
            "COMPOSIO_PROXY_EXECUTE",
            {
                "toolkit_slug": "googledrive",
                "method": "DELETE",
                "endpoint": f"{GDRIVE_FILES_URL}/{file_id}?supportsAllDrives=true",
            },
        )
        proxy_data = res.get("data") or {}
        if not res.get("successful") or proxy_data.get("status") not in (200, 204, 404):
            raise RuntimeError(f"Composio Drive delete failed for {file_id}: {json.dumps(res, ensure_ascii=False)[:400]}")
        return

    resp = session.delete(
        f"{GDRIVE_FILES_URL}/{file_id}",
        params={"supportsAllDrives": "true"},
        headers=drive_headers(drive_auth["token"]),
        timeout=30,
    )
    if resp.status_code not in (200, 204, 404):
        raise RuntimeError(f"Drive delete failed for {file_id} ({resp.status_code}): {resp.text[:400]}")


def drive_upload_file(
    session: requests.Session,
    drive_auth: dict[str, str],
    name: str,
    parent_id: str,
    data_bytes: bytes,
    mime_type: str,
    existing_file_id: str | None = None,
) -> dict[str, Any]:
    metadata: dict[str, Any] = {"name": name}
    if not existing_file_id:
        metadata["parents"] = [parent_id]

    if drive_auth["mode"] == "composio":
        method = "PATCH" if existing_file_id else "POST"
        base_ep = f"{GDRIVE_UPLOAD_URL}/{existing_file_id}" if existing_file_id else GDRIVE_UPLOAD_URL
        endpoint = f"{base_ep}?uploadType=resumable&supportsAllDrives=true&fields=id,name,size,modifiedTime"
        init_res = composio_mcp_call(
            session,
            drive_auth["comp_key"],
            "COMPOSIO_PROXY_EXECUTE",
            {
                "toolkit_slug": "googledrive",
                "method": method,
                "endpoint": endpoint,
                "parameters": [
                    {"name": "Content-Type", "type": "header", "value": "application/json; charset=UTF-8"},
                    {"name": "X-Upload-Content-Length", "type": "header", "value": str(len(data_bytes))},
                    {"name": "X-Upload-Content-Type", "type": "header", "value": mime_type},
                ],
                "body": metadata,
            },
        )
        proxy_data = init_res.get("data") or {}
        status_code = proxy_data.get("status")
        upload_url = _get_header_ci(proxy_data.get("headers") or {}, "location")
        if status_code not in (200, 201) or not upload_url:
            raise RuntimeError(
                f"Composio Drive resumable init failed for '{name}' (status={status_code}): "
                f"{json.dumps(init_res, ensure_ascii=False)[:500]}"
            )
        put_resp = session.put(
            upload_url,
            headers={"Content-Type": mime_type, "Content-Length": str(len(data_bytes))},
            data=data_bytes,
            timeout=180,
        )
        if put_resp.status_code not in (200, 201):
            raise RuntimeError(f"Drive resumable upload '{name}' failed ({put_resp.status_code}): {put_resp.text[:400]}")
        return put_resp.json()

    boundary = "===MWN_BROLL_BOUNDARY_948271==="
    meta_part = json.dumps(metadata, ensure_ascii=False).encode("utf-8")
    body = (
        f"--{boundary}\r\n"
        f"Content-Type: application/json; charset=UTF-8\r\n\r\n"
    ).encode("utf-8") + meta_part + (
        f"\r\n--{boundary}\r\n"
        f"Content-Type: {mime_type}\r\n\r\n"
    ).encode("utf-8") + data_bytes + f"\r\n--{boundary}--\r\n".encode("utf-8")

    headers = {
        **drive_headers(drive_auth["token"]),
        "Content-Type": f"multipart/related; boundary={boundary}",
    }
    params = {
        "uploadType": "multipart",
        "supportsAllDrives": "true",
        "fields": "id,name,size,modifiedTime",
    }

    if existing_file_id:
        resp = session.patch(f"{GDRIVE_UPLOAD_URL}/{existing_file_id}", params=params, headers=headers, data=body, timeout=180)
    else:
        resp = session.post(GDRIVE_UPLOAD_URL, params=params, headers=headers, data=body, timeout=180)

    if resp.status_code not in (200, 201):
        raise RuntimeError(f"Drive upload '{name}' failed ({resp.status_code}): {resp.text[:400]}")
    return resp.json()


# ---------------------------------------------------------------------------
# State, Manifest & Cleanup Helpers
# ---------------------------------------------------------------------------

def _extract_blocked_tokens(state: dict[str, Any]) -> set[str]:
    tokens: set[str] = set()
    for field in ("used_media_files", "rejected_broll_clips"):
        entries = state.get(field) or []
        if not isinstance(entries, list):
            continue
        for item in entries:
            if isinstance(item, str):
                val = item.strip().lower()
                if val:
                    tokens.add(val)
                    tokens.add(val.rsplit(".", 1)[0])
            elif isinstance(item, dict):
                for key in ("file_id", "id", "media_id", "name", "filename"):
                    val = str(item.get(key) or "").strip().lower()
                    if val:
                        tokens.add(val)
                        if key in ("name", "filename"):
                            tokens.add(val.rsplit(".", 1)[0])
                src = str(item.get("source") or "").strip().lower()
                mid = str(item.get("media_id") or "").strip().lower()
                if src and mid:
                    tokens.add(f"{src}_{mid}")
    return tokens


def load_briefing_state(session: requests.Session, access_token: str, queue_folder_id: str) -> set[str]:
    q = f"name = 'briefing_state.json' and '{queue_folder_id}' in parents and trashed = false"
    files = drive_list_files(session, access_token, q=q, order_by="modifiedTime desc")
    if not files:
        print("[STATE] briefing_state.json not found; starting with empty blocklist.")
        return set()
    try:
        raw = drive_download_bytes(session, access_token, str(files[0]["id"]))
        state = json.loads(raw.decode("utf-8"))
        tokens = _extract_blocked_tokens(state if isinstance(state, dict) else {})
        print(f"[STATE] Loaded briefing_state.json ({len(tokens)} blocked tokens).")
        return tokens
    except Exception as exc:
        print(f"[WARN] Could not parse briefing_state.json: {exc}")
        return set()


def load_existing_manifest(
    session: requests.Session,
    access_token: str,
    pool_folder_id: str,
) -> tuple[str | None, dict[str, dict[str, Any]]]:
    q = f"name = 'pool_manifest.json' and '{pool_folder_id}' in parents and trashed = false"
    files = drive_list_files(session, access_token, q=q, order_by="modifiedTime desc")
    if not files:
        return None, {}
    manifest_id = str(files[0]["id"])
    try:
        raw = drive_download_bytes(session, access_token, manifest_id)
        data = json.loads(raw.decode("utf-8"))
        by_file_id: dict[str, dict[str, Any]] = {}
        for entry in data.get("files") or []:
            if isinstance(entry, dict) and entry.get("file_id"):
                by_file_id[str(entry["file_id"])] = entry
        return manifest_id, by_file_id
    except Exception as exc:
        print(f"[WARN] Could not parse existing pool_manifest.json: {exc}")
        return manifest_id, {}


def parse_broll_filename(name: str, fallback_category: str) -> tuple[str, str, str]:
    low = name.strip()
    if low.lower() == NOAA_LATEST_FILENAME:
        return "noaa", "goes19_conus_latest", "noaa_nasa_live"
    m = FILENAME_RE.match(low)
    if m:
        return m.group(1).lower(), m.group(3), m.group(4).lower()
    stem = low.rsplit(".", 1)[0]
    parts = stem.split("_")
    src = parts[0].lower() if parts else "unknown"
    mid = parts[2] if len(parts) >= 3 else stem
    return src, mid, fallback_category


def is_blocked_file(file_obj: dict[str, Any], source: str, media_id: str, blocked_tokens: set[str]) -> bool:
    if not blocked_tokens:
        return False
    fid = str(file_obj.get("id") or "").strip().lower()
    name = str(file_obj.get("name") or "").strip().lower()
    stem = name.rsplit(".", 1)[0]
    checks = {fid, name, stem, media_id.lower(), f"{source}_{media_id}".lower()}
    return any(c and c in blocked_tokens for c in checks)


# ---------------------------------------------------------------------------
# Media Source Fetchers & Editorial Filters
# ---------------------------------------------------------------------------

def _score_editorial_text(text: str) -> tuple[bool, int]:
    words = set(re.findall(r"[a-z0-9]+", (text or "").lower()))
    if words & REJECT_KEYWORDS:
        return False, -100
    score = len(words & BOOST_KEYWORDS)
    return True, score


def _normalize_title_key(title: str) -> str:
    cleaned = re.sub(r"[^a-z0-9]+", " ", (title or "").lower()).strip()
    return re.sub(r"\s+", " ", cleaned)


def _contains_term(text_low: str, term: str) -> bool:
    return bool(re.search(r"\b" + re.escape(term.lower()) + r"\b", text_low))


def _is_valid_political_archive_text(text: str) -> bool:
    low = (text or "").lower()
    if any(_contains_term(low, bad) for bad in POLITICAL_OFFTOPIC_KEYWORDS):
        return False
    return any(_contains_term(low, good) for good in POLITICAL_REQUIRED_KEYWORDS)


def _probe_video_meta(file_path: str) -> tuple[int, int, float]:
    if not shutil.which("ffprobe"):
        return 0, 0, 0.0
    try:
        proc = subprocess.run(
            [
                "ffprobe", "-v", "error",
                "-select_streams", "v:0",
                "-show_entries", "stream=width,height:format=duration",
                "-of", "json", file_path,
            ],
            capture_output=True,
            text=True,
            timeout=20,
        )
        if proc.returncode != 0:
            return 0, 0, 0.0
        data = json.loads(proc.stdout or "{}")
        streams = data.get("streams") or []
        w = int(streams[0].get("width") or 0) if streams else 0
        h = int(streams[0].get("height") or 0) if streams else 0
        dur = float((data.get("format") or {}).get("duration") or 0.0)
        return w, h, dur
    except Exception:
        return 0, 0, 0.0


def compress_or_trim_video_to_limit(
    raw_bytes: bytes,
    max_bytes: int = MAX_UPLOAD_BYTES,
    duration_hint: float = 0.0,
) -> bytes | None:
    if not raw_bytes:
        return None
    with tempfile.TemporaryDirectory() as tmpdir:
        in_path = os.path.join(tmpdir, "input.mp4")
        with open(in_path, "wb") as f:
            f.write(raw_bytes)
        _, _, probed_dur = _probe_video_meta(in_path)
        actual_dur = probed_dur if probed_dur > 0 else float(duration_hint or 0.0)

        if len(raw_bytes) <= max_bytes and actual_dur <= 14.0:
            return raw_bytes

        if not shutil.which("ffmpeg"):
            return raw_bytes if len(raw_bytes) <= max_bytes else None

        passes = [
            (12, "scale='trunc(min(1920,iw)/2)*2':-2", "3800k", "4500k", "6000k", "out1.mp4"),
            (8, "scale='trunc(min(1280,iw)/2)*2':-2", "2600k", "3200k", "4500k", "out2.mp4"),
        ]
        for dur_limit, vf_scale, bv, maxrate, bufsize, out_name in passes:
            out_path = os.path.join(tmpdir, out_name)
            cmd = [
                "ffmpeg", "-y", "-i", in_path,
                "-t", str(dur_limit), "-an",
                "-vf", vf_scale,
                "-c:v", "libx264", "-preset", "veryfast",
                "-b:v", bv, "-maxrate", maxrate, "-bufsize", bufsize,
                "-pix_fmt", "yuv420p", "-movflags", "+faststart",
                out_path,
            ]
            try:
                proc = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
            except Exception:
                continue
            if proc.returncode == 0 and os.path.exists(out_path):
                with open(out_path, "rb") as f:
                    out_bytes = f.read()
                if MIN_VIDEO_BYTES <= len(out_bytes) <= max_bytes:
                    return out_bytes
    return None


def _ensure_image_under_limit(
    raw_bytes: bytes,
    max_bytes: int = MAX_UPLOAD_BYTES,
) -> tuple[bytes | None, int, int]:
    try:
        with Image.open(io.BytesIO(raw_bytes)) as img:
            w, h = img.size
            if len(raw_bytes) <= max_bytes:
                return raw_bytes, w, h
            rgb = img.convert("RGB")
            if w > 2560:
                new_h = max(1, int(round(h * (2560.0 / w))))
                rgb = rgb.resize((2560, new_h), Image.Resampling.LANCZOS)
                w, h = rgb.size
            for q in (88, 80, 75):
                buf = io.BytesIO()
                rgb.save(buf, format="JPEG", quality=q, optimize=True)
                out = buf.getvalue()
                if len(out) <= max_bytes:
                    return out, w, h
    except Exception:
        return None, 0, 0
    return None, 0, 0


def _download_capped(
    session: requests.Session,
    url: str,
    max_bytes: int = RAW_DOWNLOAD_MAX_BYTES,
    min_bytes: int = MIN_VIDEO_BYTES,
) -> bytes | None:
    try:
        with session.get(url, headers={"User-Agent": UA}, stream=True, timeout=90) as resp:
            if resp.status_code != 200:
                return None
            clen = resp.headers.get("Content-Length")
            if clen and clen.isdigit() and int(clen) > max_bytes:
                return None
            chunks: list[bytes] = []
            total = 0
            for chunk in resp.iter_content(chunk_size=131072):
                if not chunk:
                    continue
                total += len(chunk)
                if total > max_bytes:
                    return None
                chunks.append(chunk)
            if total < min_bytes:
                return None
            return b"".join(chunks)
    except Exception:
        return None


def fetch_pixabay_candidates(session: requests.Session, category: str) -> list[dict[str, Any]]:
    key = os.environ.get("PIXABAY_API_KEY", "").strip()
    if not key:
        return []
    seen_ids: set[str] = set()
    candidates: list[dict[str, Any]] = []
    for query in CATEGORY_QUERIES[category]:
        try:
            url = (
                f"https://pixabay.com/api/videos/?key={urllib.parse.quote(key)}"
                f"&q={urllib.parse.quote(query)}&per_page=15&safesearch=true"
            )
            resp = session.get(url, headers={"User-Agent": UA}, timeout=20)
            if resp.status_code != 200:
                continue
            hits = resp.json().get("hits") or []
            for h in hits:
                mid = str(h.get("id") or "").strip()
                if not mid or mid in seen_ids:
                    continue
                tags = str(h.get("tags") or "")
                ok, score = _score_editorial_text(tags)
                if not ok:
                    continue
                videos = h.get("videos") or {}
                chosen = None
                for tier in ("large", "medium"):
                    v = videos.get(tier) or {}
                    w = int(v.get("width") or 0)
                    sz = int(v.get("size") or 0)
                    if v.get("url") and w >= MIN_WIDTH_PX and (sz == 0 or sz <= RAW_DOWNLOAD_MAX_BYTES):
                        chosen = v
                        break
                if not chosen:
                    continue
                seen_ids.add(mid)
                candidates.append({
                    "source": "pixabay",
                    "media_id": mid,
                    "ext": "mp4",
                    "mime_type": "video/mp4",
                    "url": chosen["url"],
                    "width": int(chosen.get("width") or 0),
                    "height": int(chosen.get("height") or 0),
                    "duration": int(h.get("duration") or 0),
                    "title": tags[:140] or query,
                    "score": score,
                })
        except Exception as exc:
            print(f"[WARN] Pixabay query '{query}' failed: {exc}")
    candidates.sort(key=lambda c: (-c["score"], -c["width"]))
    return candidates


def fetch_coverr_candidates(session: requests.Session, category: str) -> list[dict[str, Any]]:
    key = os.environ.get("COVERR_API_KEY", "").strip()
    if not key:
        return []
    seen_ids: set[str] = set()
    candidates: list[dict[str, Any]] = []
    for query in CATEGORY_QUERIES[category]:
        try:
            url = (
                f"https://api.coverr.co/videos?api_key={urllib.parse.quote(key)}"
                f"&query={urllib.parse.quote(query)}&urls=true&page_size=15"
            )
            resp = session.get(url, headers={"User-Agent": UA}, timeout=20)
            if resp.status_code != 200:
                continue
            data = resp.json()
            hits = data.get("hits") or data.get("videos") or []
            for h in hits:
                mid = str(h.get("id") or "").strip()
                if not mid or mid in seen_ids:
                    continue
                urls = h.get("urls") or {}
                mp4 = urls.get("mp4") or urls.get("mp4_download") or ""
                if not mp4:
                    continue
                w = int(h.get("max_width") or h.get("width") or 0)
                ht = int(h.get("max_height") or h.get("height") or 0)
                if w and w < MIN_WIDTH_PX:
                    continue
                raw_tags = h.get("tags")
                tags_str = ", ".join(str(t) for t in raw_tags) if isinstance(raw_tags, list) else str(raw_tags or "")
                title = str(h.get("title") or tags_str or query).strip()
                ok, score = _score_editorial_text(f"{title} {tags_str}")
                if not ok:
                    continue
                seen_ids.add(mid)
                candidates.append({
                    "source": "coverr",
                    "media_id": mid,
                    "ext": "mp4",
                    "mime_type": "video/mp4",
                    "url": mp4,
                    "width": w,
                    "height": ht,
                    "duration": int(h.get("duration") or 0),
                    "title": title[:140],
                    "score": score,
                })
        except Exception as exc:
            print(f"[WARN] Coverr query '{query}' failed: {type(exc).__name__}")
    candidates.sort(key=lambda c: (-c["score"], -c["width"]))
    return candidates


def fetch_pexels_candidates(session: requests.Session, category: str) -> list[dict[str, Any]]:
    key = os.environ.get("PEXELS_API_KEY", "").strip()
    if not key:
        return []
    seen_ids: set[str] = set()
    candidates: list[dict[str, Any]] = []
    for query in CATEGORY_QUERIES[category]:
        try:
            url = f"https://api.pexels.com/videos/search?per_page=10&query={urllib.parse.quote(query)}"
            resp = session.get(url, headers={"Authorization": key, "User-Agent": UA}, timeout=20)
            if resp.status_code != 200:
                continue
            for v in resp.json().get("videos") or []:
                mid = re.sub(r"[^A-Za-z0-9_-]", "", str(v.get("id") or "").strip())
                if not mid or mid in seen_ids:
                    continue
                slug = str(v.get("url") or "").strip("/").split("/")[-1].replace("-", " ")
                title = f"{slug} {query}".strip()
                ok, score = _score_editorial_text(title)
                if not ok:
                    continue
                vfiles = [
                    vf for vf in (v.get("video_files") or [])
                    if vf.get("file_type") == "video/mp4"
                    and vf.get("link")
                    and int(vf.get("width") or 0) >= MIN_WIDTH_PX
                    and (int(vf.get("size") or 0) == 0 or int(vf.get("size") or 0) <= RAW_DOWNLOAD_MAX_BYTES)
                ]
                if not vfiles:
                    continue
                vfiles.sort(
                    key=lambda vf: (
                        0 if int(vf.get("width") or 0) <= 1920 else 1,
                        int(vf.get("width") or 0) * int(vf.get("height") or 0),
                    )
                )
                chosen = vfiles[0]
                seen_ids.add(mid)
                candidates.append({
                    "source": "pexels",
                    "media_id": mid,
                    "ext": "mp4",
                    "mime_type": "video/mp4",
                    "url": chosen["link"],
                    "width": int(chosen.get("width") or 0),
                    "height": int(chosen.get("height") or 0),
                    "duration": int(v.get("duration") or 0),
                    "title": (slug or query)[:140],
                    "score": score,
                })
        except Exception as exc:
            print(f"[WARN] Pexels query '{query}' failed: {type(exc).__name__}")
    candidates.sort(key=lambda c: (-c["score"], -c["width"]))
    return candidates


def fetch_dvids_candidates(session: requests.Session, category: str) -> list[dict[str, Any]]:
    key = os.environ.get("DVIDS_API_KEY", "").strip()
    if not key:
        return []
    seen_ids: set[str] = set()
    title_counts: dict[str, int] = {}
    candidates: list[dict[str, Any]] = []
    is_figures = category == "us_figures_gov"
    for query in CATEGORY_QUERIES[category]:
        if len(candidates) >= 24:
            break
        try:
            max_res = 20 if is_figures else 10
            url = (
                f"https://api.dvidshub.net/search?type=video"
                f"&q={urllib.parse.quote(query)}&max_results={max_res}&api_key={urllib.parse.quote(key)}"
            )
            resp = session.get(url, headers={"User-Agent": UA}, timeout=15)
            if resp.status_code != 200:
                continue
            results = resp.json().get("results") or []
            results.sort(key=lambda r: (0 if 0 < float(r.get("duration") or 0) <= 120 else 1, float(r.get("duration") or 9999)))
            added_for_query = 0
            required_terms = DVIDS_US_FIGURES_QUERY_RULES.get(query.lower(), ()) if is_figures else ()
            for it in results[: (16 if is_figures else 6)]:
                if is_figures and added_for_query >= 3:
                    break
                raw_id = str(it.get("id") or "").strip()
                mid = re.sub(r"[^A-Za-z0-9_-]", "", raw_id)
                if not mid or mid in seen_ids:
                    continue
                title = str(it.get("title") or query).strip()
                desc = str(it.get("short_description") or "").strip()
                blob = f"{title} {desc}"
                ok, score = _score_editorial_text(blob if is_figures else f"{title} {query}")
                if not ok:
                    continue
                if is_figures:
                    low_blob = blob.lower()
                    if any(_contains_term(low_blob, bad) for bad in POLITICAL_OFFTOPIC_KEYWORDS):
                        continue
                    if required_terms and not any(_contains_term(low_blob, req) for req in required_terms):
                        continue
                    tkey = _normalize_title_key(title)
                    if tkey and title_counts.get(tkey, 0) >= 1:
                        continue
                files = it.get("files") if isinstance(it.get("files"), list) else []
                if not files and raw_id:
                    try:
                        aurl = f"https://api.dvidshub.net/asset?id={urllib.parse.quote(raw_id)}&api_key={urllib.parse.quote(key)}"
                        aresp = session.get(aurl, headers={"User-Agent": UA}, timeout=12)
                        if aresp.status_code == 200:
                            adata = aresp.json().get("results") or {}
                            if isinstance(adata, dict) and isinstance(adata.get("files"), list):
                                files = adata["files"]
                    except Exception:
                        files = []
                valid_files: list[tuple[int, int, str, int]] = []
                for f in files:
                    u = str(f.get("url") or f.get("src") or "")
                    w = int(f.get("width") or 0)
                    h = int(f.get("height") or 0)
                    sz = int(f.get("size") or 0)
                    if ".mp4" in u.lower() and (w == 0 or w >= 720) and (sz == 0 or MIN_VIDEO_BYTES <= sz <= RAW_DOWNLOAD_MAX_BYTES):
                        valid_files.append((1 if w >= MIN_WIDTH_PX else 0, w, u, h))
                if not valid_files:
                    continue
                valid_files.sort(key=lambda x: (-x[0], -x[1]))
                _, chosen_w, chosen_url, chosen_h = valid_files[0]
                seen_ids.add(mid)
                if is_figures:
                    tkey = _normalize_title_key(title)
                    if tkey:
                        title_counts[tkey] = title_counts.get(tkey, 0) + 1
                    added_for_query += 1
                candidates.append({
                    "source": "dvids",
                    "media_type": "video",
                    "media_id": mid,
                    "ext": "mp4",
                    "mime_type": "video/mp4",
                    "url": chosen_url,
                    "width": chosen_w,
                    "height": chosen_h,
                    "duration": int(float(it.get("duration") or 0)),
                    "title": title[:140],
                    "score": score,
                })
        except Exception as exc:
            print(f"[WARN] DVIDS video query '{query}' failed: {type(exc).__name__}")
    candidates.sort(key=lambda c: (-c["score"], -c["width"]))
    return candidates


def fetch_dvids_image_candidates(session: requests.Session, category: str) -> list[dict[str, Any]]:
    key = os.environ.get("DVIDS_API_KEY", "").strip()
    if not key:
        return []
    seen_ids: set[str] = set()
    title_counts: dict[str, int] = {}
    candidates: list[dict[str, Any]] = []
    is_figures = category == "us_figures_gov"
    for query in CATEGORY_QUERIES[category]:
        if len(candidates) >= 24:
            break
        try:
            max_res = 20 if is_figures else 6
            url = (
                f"https://api.dvidshub.net/search?type=image"
                f"&q={urllib.parse.quote(query)}&max_results={max_res}&api_key={urllib.parse.quote(key)}"
            )
            resp = session.get(url, headers={"User-Agent": UA}, timeout=15)
            if resp.status_code != 200:
                continue
            results = resp.json().get("results") or []
            added_for_query = 0
            required_terms = DVIDS_US_FIGURES_QUERY_RULES.get(query.lower(), ()) if is_figures else ()
            for it in results[: (16 if is_figures else 4)]:
                if is_figures and added_for_query >= 3:
                    break
                raw_id = str(it.get("id") or "").strip()
                mid = re.sub(r"[^A-Za-z0-9_-]", "", raw_id)
                if not mid or mid in seen_ids:
                    continue
                title = str(it.get("title") or query).strip()
                desc = str(it.get("short_description") or "").strip()
                blob = f"{title} {desc}"
                ok, score = _score_editorial_text(blob if is_figures else f"{title} {query}")
                if not ok:
                    continue
                if is_figures:
                    low_blob = blob.lower()
                    if any(_contains_term(low_blob, bad) for bad in POLITICAL_OFFTOPIC_KEYWORDS):
                        continue
                    if required_terms and not any(_contains_term(low_blob, req) for req in required_terms):
                        continue
                    tkey = _normalize_title_key(title)
                    if tkey and title_counts.get(tkey, 0) >= 1:
                        continue
                img_url = ""
                w = int(it.get("width") or 0)
                h = int(it.get("height") or 0)
                if raw_id:
                    try:
                        aurl = f"https://api.dvidshub.net/asset?id={urllib.parse.quote(raw_id)}&api_key={urllib.parse.quote(key)}"
                        aresp = session.get(aurl, headers={"User-Agent": UA}, timeout=12)
                        if aresp.status_code == 200:
                            adata = aresp.json().get("results") or {}
                            if isinstance(adata, dict):
                                img_url = str(adata.get("image") or "").strip()
                                dims = adata.get("dimensions") or {}
                                if isinstance(dims, dict):
                                    w = int(dims.get("width") or w)
                                    h = int(dims.get("height") or h)
                    except Exception:
                        img_url = ""
                if not img_url:
                    continue
                seen_ids.add(mid)
                if is_figures:
                    tkey = _normalize_title_key(title)
                    if tkey:
                        title_counts[tkey] = title_counts.get(tkey, 0) + 1
                    added_for_query += 1
                candidates.append({
                    "source": "dvids",
                    "media_type": "image",
                    "media_id": mid,
                    "ext": "jpg",
                    "mime_type": "image/jpeg",
                    "url": img_url,
                    "width": w,
                    "height": h,
                    "duration": 0,
                    "title": title[:140],
                    "score": score + 1,
                })
        except Exception as exc:
            print(f"[WARN] DVIDS image query '{query}' failed: {type(exc).__name__}")
    candidates.sort(key=lambda c: (-c["score"], -c["width"]))
    return candidates


def fetch_internet_archive_candidates(session: requests.Session, category: str) -> list[dict[str, Any]]:
    seen_ids: set[str] = set()
    seen_titles: set[str] = set()
    candidates: list[dict[str, Any]] = []
    is_political = category in POLITICAL_CATEGORIES
    col_clause = "collection:(cspan OR whitehouse OR uscongress OR fedflix OR FedFlix) AND mediatype:movies"
    pol_title_clause = (
        '(title:(trump OR "white house" OR capitol OR congress OR senate OR house '
        'OR "federal reserve" OR "supreme court" OR tariff OR economy OR washington '
        'OR president OR briefing OR hearing))'
    )
    for query in CATEGORY_QUERIES[category]:
        if len(candidates) >= 16:
            break
        terms = [w for w in re.findall(r"[A-Za-z0-9]{3,}", query or "")][:4]
        if not terms:
            terms = ["america", "government"]
        if is_political:
            q_variants = [
                f'{col_clause} AND format:"MPEG4" AND {pol_title_clause} AND ({" OR ".join(terms)})',
                f'{col_clause} AND format:"MPEG4" AND {pol_title_clause}',
            ]
        else:
            q_variants = [
                f'mediatype:movies AND format:"MPEG4" AND (collection:FedFlix OR collection:usnationalarchives OR collection:nasa OR collection:noaa) AND ({" OR ".join(terms)})',
                f'mediatype:movies AND format:"MPEG4" AND (subject:"United States" OR subject:government OR subject:Washington) AND year:[2015 TO 2030] AND ({" OR ".join(terms)})',
            ]
        try:
            docs: list[dict[str, Any]] = []
            for q_expr in q_variants:
                url = (
                    "https://archive.org/advancedsearch.php?q=" + urllib.parse.quote(q_expr)
                    + "&fl[]=identifier&fl[]=title&fl[]=description&fl[]=year&rows=15&sort[]=downloads+desc&output=json"
                )
                resp = session.get(url, headers={"User-Agent": UA}, timeout=15)
                if resp.status_code != 200:
                    continue
                docs = (resp.json().get("response") or {}).get("docs") or []
                if docs:
                    break
            for d in docs[:10]:
                ident = str(d.get("identifier") or "").strip()
                mid = re.sub(r"[^A-Za-z0-9_-]", "", ident)[:64]
                if not ident or not mid or mid in seen_ids:
                    continue
                title = str(d.get("title") or "").strip()
                raw_desc = d.get("description") or ""
                if isinstance(raw_desc, list):
                    desc = " ".join(str(x) for x in raw_desc)
                else:
                    desc = str(raw_desc)
                meta_text = f"{title} {desc}".strip()
                if is_political:
                    if not _is_valid_political_archive_text(meta_text):
                        continue
                    tkey = _normalize_title_key(title)
                    if tkey and tkey in seen_titles:
                        continue
                ok, score = _score_editorial_text(meta_text if is_political else f"{title} {query}")
                if not ok:
                    continue
                try:
                    murl = f"https://archive.org/metadata/{urllib.parse.quote(ident)}/files"
                    mresp = session.get(murl, headers={"User-Agent": UA}, timeout=12)
                    if mresp.status_code != 200:
                        continue
                    files = mresp.json().get("result") or []
                except Exception:
                    continue
                mp4_choices: list[tuple[int, int, str, int, int, int]] = []
                for f in files:
                    name = str(f.get("name") or "")
                    if not name.lower().endswith(".mp4") or name.lower().endswith("_512kb.mp4"):
                        continue
                    w = int(f.get("width") or 0)
                    h = int(f.get("height") or 0)
                    sz = int(f.get("size") or 0)
                    dur = int(float(f.get("length") or 0))
                    if (w == 0 or w >= 720) and (sz == 0 or MIN_VIDEO_BYTES <= sz <= RAW_DOWNLOAD_MAX_BYTES):
                        mp4_choices.append((1 if w >= MIN_WIDTH_PX else 0, sz or 99999999, name, w, h, dur))
                if mp4_choices:
                    mp4_choices.sort(key=lambda x: (-x[0], x[1]))
                    _, _, best_name, w, h, dur = mp4_choices[0]
                    seen_ids.add(mid)
                    if is_political:
                        tkey = _normalize_title_key(title)
                        if tkey:
                            seen_titles.add(tkey)
                    candidates.append({
                        "source": "archive",
                        "media_type": "video",
                        "media_id": mid,
                        "ext": "mp4",
                        "mime_type": "video/mp4",
                        "url": f"https://archive.org/download/{urllib.parse.quote(ident)}/{urllib.parse.quote(best_name)}",
                        "width": w,
                        "height": h,
                        "duration": dur,
                        "title": (title or query)[:140],
                        "score": score,
                    })
        except Exception as exc:
            print(f"[WARN] Internet Archive query '{query}' failed: {type(exc).__name__}")
    candidates.sort(key=lambda c: (-c["score"], -c["width"]))
    return candidates


def fetch_loc_image_candidates(session: requests.Session) -> list[dict[str, Any]]:
    seen_ids: set[str] = set()
    seen_titles: set[str] = set()
    candidates: list[dict[str, Any]] = []
    for query, req_terms in LOC_US_FIGURES_QUERIES:
        try:
            resp = session.get(
                "https://www.loc.gov/photos/",
                params={"fo": "json", "q": query, "c": 12},
                headers={"User-Agent": UA, "Accept": "application/json"},
                timeout=20,
            )
            if resp.status_code != 200:
                print(f"[WARN] LoC query '{query}' returned HTTP {resp.status_code}")
                continue
            results = resp.json().get("results") or []
            for item in results:
                raw_url_id = str(item.get("id") or "").strip().rstrip("/")
                raw_id = raw_url_id.split("/")[-1] if raw_url_id else ""
                safe_id = re.sub(r"[^A-Za-z0-9_-]", "", raw_id)[:48]
                if not safe_id or safe_id in seen_ids:
                    continue
                title = str(item.get("title") or "").strip()
                low_title = title.lower()
                if any(_contains_term(low_title, bad) for bad in POLITICAL_OFFTOPIC_KEYWORDS):
                    continue
                if not any(_contains_term(low_title, req) for req in req_terms):
                    continue
                ok, score = _score_editorial_text(title)
                if not ok:
                    continue
                tkey = _normalize_title_key(title)
                if tkey and tkey in seen_titles:
                    continue
                img_urls = item.get("image_url") or []
                if isinstance(img_urls, str):
                    img_urls = [img_urls]
                best_url = ""
                for u in reversed(img_urls):
                    us = str(u or "").strip()
                    if not us or "_150px" in us:
                        continue
                    if us.startswith("//"):
                        us = "https:" + us
                    if ".jpg" in us.lower() or ".jpeg" in us.lower() or "pct:100" in us or "full/full" in us:
                        best_url = us
                        break
                if not best_url:
                    continue
                seen_ids.add(safe_id)
                if tkey:
                    seen_titles.add(tkey)
                candidates.append({
                    "source": "loc",
                    "media_type": "image",
                    "media_id": safe_id,
                    "ext": "jpg",
                    "mime_type": "image/jpeg",
                    "url": best_url,
                    "width": 0,
                    "height": 0,
                    "duration": 0,
                    "title": title[:140],
                    "score": score + 1,
                })
        except Exception as exc:
            print(f"[WARN] LoC query '{query}' failed: {type(exc).__name__}")
    candidates.sort(key=lambda c: -c["score"])
    return candidates


def fetch_nasa_candidates(session: requests.Session) -> list[dict[str, Any]]:
    seen_ids: set[str] = set()
    candidates: list[dict[str, Any]] = []
    for query in CATEGORY_QUERIES["noaa_nasa_live"]:
        for media_type in ("image", "video"):
            try:
                url = (
                    "https://images-api.nasa.gov/search"
                    f"?media_type={media_type}&q={urllib.parse.quote(query)}"
                )
                resp = session.get(url, headers={"User-Agent": UA}, timeout=20)
                if resp.status_code != 200:
                    continue
                items = (resp.json().get("collection") or {}).get("items") or []
                for it in items[:8]:
                    data_list = it.get("data") or []
                    meta = data_list[0] if data_list else {}
                    raw_id = str(meta.get("nasa_id") or "").strip()
                    safe_id = re.sub(r"[^A-Za-z0-9_-]", "", raw_id)
                    if not safe_id or safe_id in seen_ids:
                        continue
                    href = it.get("href")
                    if not href:
                        continue
                    aresp = session.get(href, headers={"User-Agent": UA}, timeout=15)
                    if aresp.status_code != 200:
                        continue
                    assets = aresp.json()
                    if not isinstance(assets, list):
                        continue
                    chosen_url = ""
                    if media_type == "image":
                        for suffix in ("~large.jpg", "~orig.jpg", "~medium.jpg"):
                            chosen_url = next((u for u in assets if isinstance(u, str) and u.lower().endswith(suffix)), "")
                            if chosen_url:
                                break
                    else:
                        for suffix in ("~medium.mp4", "~small.mp4", "~orig.mp4"):
                            chosen_url = next((u for u in assets if isinstance(u, str) and u.lower().endswith(suffix)), "")
                            if chosen_url:
                                break
                    if not chosen_url:
                        continue
                    seen_ids.add(safe_id)
                    candidates.append({
                        "source": "nasa",
                        "media_type": media_type,
                        "media_id": safe_id,
                        "ext": "jpg" if media_type == "image" else "mp4",
                        "mime_type": "image/jpeg" if media_type == "image" else "video/mp4",
                        "url": chosen_url.replace("http://", "https://"),
                        "width": 0,
                        "height": 0,
                        "duration": 0,
                        "title": str(meta.get("title") or query).strip()[:140],
                        "score": 1,
                    })
            except Exception as exc:
                print(f"[WARN] NASA query '{query}' ({media_type}) failed: {exc}")
    return candidates


def refresh_noaa_goes19_latest(
    session: requests.Session,
    access_token: str,
    folder_id: str,
    existing_files: list[dict[str, Any]],
) -> dict[str, Any] | None:
    raw_bytes: bytes | None = None
    used_sat = ""
    for sat in ("GOES19", "GOES16"):
        url = f"https://cdn.star.nesdis.noaa.gov/{sat}/ABI/CONUS/GEOCOLOR/latest.jpg"
        raw_bytes = _download_capped(session, url, max_bytes=RAW_DOWNLOAD_MAX_BYTES, min_bytes=MIN_IMAGE_BYTES)
        if raw_bytes:
            used_sat = sat
            break
    if not raw_bytes:
        print("[WARN] Could not download NOAA GOES-19/16 CONUS GeoColor latest.jpg")
        return None

    raw_bytes, width, height = _ensure_image_under_limit(raw_bytes, MAX_UPLOAD_BYTES)
    if not raw_bytes:
        print("[WARN] Invalid or oversized NOAA GOES image")
        return None

    matches = [f for f in existing_files if str(f.get("name") or "").lower() == NOAA_LATEST_FILENAME]
    existing_id = str(matches[0]["id"]) if matches else None
    for dup in matches[1:]:
        drive_delete_file(session, access_token, str(dup["id"]))

    uploaded = drive_upload_file(
        session,
        access_token,
        name=NOAA_LATEST_FILENAME,
        parent_id=folder_id,
        data_bytes=raw_bytes,
        mime_type="image/jpeg",
        existing_file_id=existing_id,
    )
    print(f"[NOAA] Refreshed {NOAA_LATEST_FILENAME} ({used_sat}, {width}x{height}, {len(raw_bytes)} bytes)")
    fid = str(uploaded["id"])
    return {
        "file_id": fid,
        "drive_id": fid,
        "name": NOAA_LATEST_FILENAME,
        "category": "noaa_nasa_live",
        "source": "noaa",
        "media_id": "goes19_conus_latest",
        "size_bytes": len(raw_bytes),
        "width": width,
        "height": height,
        "duration": 0,
        "title": f"NOAA {used_sat} CONUS GeoColor Latest",
        "updated_at": utc_now_iso(),
    }


def fetch_mwn_breaking_news(session: requests.Session, limit: int = 8) -> list[dict[str, Any]]:
    try:
        resp = session.get(MWN_NEWS_JSON_URL, headers={"User-Agent": UA}, timeout=20)
        if resp.status_code != 200:
            print(f"[WARN] Could not fetch MWN news.json (HTTP {resp.status_code})")
            return []
        data = resp.json()
        articles = data if isinstance(data, list) else (data.get("articles") or data.get("items") or [])
    except Exception as exc:
        print(f"[WARN] Could not fetch MWN news.json: {type(exc).__name__}")
        return []

    filtered: list[dict[str, Any]] = []
    for a in articles:
        if not isinstance(a, dict):
            continue
        cat = str(a.get("category") or "").strip()
        title = str(a.get("title") or "").strip()
        if cat.lower() in DAILY_BREAKING_CATEGORIES and title:
            filtered.append(a)
    filtered.sort(key=lambda a: str(a.get("published_at") or ""), reverse=True)

    seen_titles: set[str] = set()
    out: list[dict[str, Any]] = []
    for a in filtered:
        tkey = _normalize_title_key(str(a.get("title") or ""))
        if not tkey or tkey in seen_titles:
            continue
        seen_titles.add(tkey)
        out.append(a)
        if len(out) >= limit:
            break
    return out


def extract_dynamic_queries(news_items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    rules: list[tuple[str, str, list[str]]] = [
        (r"\btrump\b", "President Donald Trump", ["dvids_image", "dvids_video", "loc_image", "archive", "pexels", "pixabay"]),
        (r"\bwhite house\b", "White House Washington", ["dvids_image", "loc_image", "dvids_video", "archive", "pexels", "pixabay"]),
        (r"\bsupreme court\b", "Supreme Court Washington", ["loc_image", "dvids_image", "dvids_video", "archive", "pexels", "pixabay"]),
        (r"\bpentagon\b|\bdefense department\b|\bmilitary\b", "Pentagon Washington briefing", ["dvids_image", "dvids_video", "archive", "pexels", "pixabay"]),
        (r"\bcapitol\b|\bcongress\b|\bsenate\b|\blawmaker", "United States Capitol Congress", ["archive", "dvids_image", "dvids_video", "loc_image", "pexels", "pixabay"]),
        (r"\bfederal reserve\b|\bpowell\b|\binterest rate", "Federal Reserve Washington", ["loc_image", "dvids_image", "archive", "pexels", "pixabay"]),
        (r"\btariff|\btrade war\b|\bsanction", "cargo ship port trade", ["archive", "pexels", "coverr", "pixabay", "dvids_video"]),
        (r"\bblackout\b|\bpower outage|\belectrical grid\b|\bgrid strain\b|\bpjm\b", "power lines night blackout", ["pexels", "coverr", "pixabay", "dvids_video"]),
        (r"\bwinter\b|\bblizzard\b|\bsnow\b|\bstorm\b|\bfreeze\b", "winter snow storm night", ["pexels", "coverr", "pixabay", "dvids_video"]),
        (r"\bnvidia\b|\bjensen huang\b|\bsemiconductor\b|\bchip\b|\bgpu\b", "microchip circuit server", ["pexels", "coverr", "pixabay"]),
        (r"\bcyberattack|\bhack|\bransomware\b|\bcyber\b", "cybersecurity server dark", ["pexels", "coverr", "pixabay"]),
        (r"\bai\b|\ba\.i\.|\bartificial intelligence\b|\bopenai\b|\bgoogle\b|\bdata center\b|\bstartup\b", "server room data technology", ["pexels", "coverr", "pixabay"]),
        (r"\boil\b|\bcrude\b|\bgasoline\b|\bopec\b|\brefinery\b", "oil refinery energy", ["pexels", "coverr", "pixabay"]),
        (r"\bmeteor\b|\beclipse\b|\bspace\b|\brocket\b|\bcomet\b", "night sky stars meteor", ["pexels", "coverr", "pixabay"]),
        (r"\bwall street\b|\bstock\b|\binflation\b|\bmarket\b|\bbank\b|\beconomy\b|\brecession\b", "wall street finance city", ["pexels", "coverr", "pixabay"]),
    ]
    specs: list[dict[str, Any]] = []
    for item in news_items:
        title = str(item.get("title") or "").strip()
        cat = str(item.get("category") or "").strip()
        if not title:
            continue
        low = title.lower()
        chosen_query = ""
        chosen_prio: list[str] = ["pexels", "coverr", "pixabay", "dvids_video", "dvids_image"]
        for pat, q_str, prio in rules:
            if re.search(pat, low):
                chosen_query = q_str
                chosen_prio = list(prio)
                break
        if not chosen_query:
            words = [w.lower() for w in re.findall(r"[A-Za-z]{3,}", title)]
            kept: list[str] = []
            for w in words:
                if w in DAILY_BREAKING_STOPWORDS or w in kept:
                    continue
                kept.append(w)
                if len(kept) >= 4:
                    break
            if len(kept) < 2:
                kept.extend(["city", "news"])
            chosen_query = " ".join(kept[:4])
        specs.append({
            "headline": title,
            "news_category": cat,
            "query": chosen_query,
            "source_priority": chosen_prio,
        })
    return specs


def _fetch_candidates_for_source(
    session: requests.Session,
    source_key: str,
    query: str,
    limit: int = 3,
) -> list[dict[str, Any]]:
    orig_queries = CATEGORY_QUERIES.get("daily_breaking", [])
    CATEGORY_QUERIES["daily_breaking"] = [query]
    try:
        if source_key == "pixabay":
            return fetch_pixabay_candidates(session, "daily_breaking")[:limit]
        if source_key == "pexels":
            return fetch_pexels_candidates(session, "daily_breaking")[:limit]
        if source_key == "coverr":
            return fetch_coverr_candidates(session, "daily_breaking")[:limit]
        if source_key == "dvids_video":
            return fetch_dvids_candidates(session, "daily_breaking")[:limit]
        if source_key == "dvids_image":
            return fetch_dvids_image_candidates(session, "daily_breaking")[:limit]
        if source_key == "archive":
            CATEGORY_QUERIES["us_policy_city_tmp"] = [query]
            # Use political archive filter via us_policy_city category rules
            orig_pol = POLITICAL_CATEGORIES
            try:
                res = fetch_internet_archive_candidates(session, "us_policy_city")
                return res[:limit]
            finally:
                CATEGORY_QUERIES.pop("us_policy_city_tmp", None)
        if source_key == "loc_image":
            all_loc = fetch_loc_image_candidates(session)
            q_terms = [t for t in re.findall(r"[a-z]{3,}", query.lower()) if t not in {"washington", "building"}]
            matched = [c for c in all_loc if any(t in c.get("title", "").lower() for t in q_terms)]
            return (matched or all_loc)[:limit]
    finally:
        CATEGORY_QUERIES["daily_breaking"] = orig_queries
    return []


def build_daily_breaking_candidates(session: requests.Session) -> list[dict[str, Any]]:
    news_items = fetch_mwn_breaking_news(session, limit=8)
    specs = extract_dynamic_queries(news_items)
    print(f"[DAILY_BREAKING] Extracted {len(specs)} dynamic queries from {len(news_items)} headlines:")
    per_headline: list[list[dict[str, Any]]] = []
    for spec in specs:
        print(f"  - query={spec['query']!r} | headline={spec['headline'][:90]!r}")
        found: list[dict[str, Any]] = []
        seen_local: set[str] = set()
        for src_key in spec["source_priority"]:
            if len(found) >= 3:
                break
            cands = _fetch_candidates_for_source(session, src_key, spec["query"], limit=3)
            for c in cands:
                k = f"{c['source']}_{c.get('media_type', 'video')}_{c['media_id']}"
                if k in seen_local:
                    continue
                seen_local.add(k)
                c_copy = dict(c)
                c_copy["matched_headline"] = spec["headline"]
                found.append(c_copy)
                if len(found) >= 3:
                    break
        if not found:
            fallback_q = " ".join(spec["query"].split()[:2]) or "city skyline night"
            for c in _fetch_candidates_for_source(session, "pixabay", fallback_q, limit=2):
                c_copy = dict(c)
                c_copy["matched_headline"] = spec["headline"]
                found.append(c_copy)
        if found:
            per_headline.append(found)

    interleaved: list[dict[str, Any]] = []
    seen_keys: set[str] = set()
    max_len = max((len(p) for p in per_headline), default=0)
    for i in range(max_len):
        for p in per_headline:
            if i < len(p):
                c = p[i]
                k = f"{c['source']}_{c.get('media_type', 'video')}_{c['media_id']}"
                if k not in seen_keys:
                    seen_keys.add(k)
                    interleaved.append(c)
    print(f"[CANDIDATES] daily_breaking: total={len(interleaved)} across {len(per_headline)} headlines")
    return interleaved


def build_category_candidates(session: requests.Session, category: str) -> Any:
    if category == "noaa_nasa_live":
        return fetch_nasa_candidates(session)
    if category == "daily_breaking":
        return build_daily_breaking_candidates(session)
    if category == "us_figures_gov":
        loc_img = fetch_loc_image_candidates(session)
        d_img = fetch_dvids_image_candidates(session, category)
        d_vid = fetch_dvids_candidates(session, category)
        arch = fetch_internet_archive_candidates(session, category)
        print(
            f"[CANDIDATES] {category}: dvids_image={len(d_img)} dvids_video={len(d_vid)} "
            f"loc_image={len(loc_img)} archive={len(arch)}"
        )
        pools = [p for p in (loc_img, d_img, d_vid, arch) if p]
        interleaved: list[dict[str, Any]] = []
        seen_keys: set[str] = set()
        max_len = max((len(p) for p in pools), default=0)
        for i in range(max_len):
            for p in pools:
                if i < len(p):
                    c = p[i]
                    k = f"{c['source']}_{c.get('media_type', 'video')}_{c['media_id']}"
                    if k not in seen_keys:
                        seen_keys.add(k)
                        interleaved.append(c)
        return interleaved

    pex = fetch_pexels_candidates(session, category)
    pix = fetch_pixabay_candidates(session, category)
    cov = fetch_coverr_candidates(session, category)
    dvids = fetch_dvids_candidates(session, category) if category in ("us_policy_city", "weather", "grid_blackout") else []
    arch = fetch_internet_archive_candidates(session, category) if category == "us_policy_city" else []
    print(
        f"[CANDIDATES] {category}: pexels={len(pex)} pixabay={len(pix)} "
        f"coverr={len(cov)} dvids={len(dvids)} archive={len(arch)}"
    )
    if category == "us_policy_city":
        return {
            "mode": "per_source",
            "queues": {
                "dvids": dvids,
                "pexels": pex,
                "coverr": cov,
                "archive": arch,
                "pixabay": pix,
            },
            "cursor": 0,
        }
    pools = [p for p in (pex, pix, cov, dvids, arch) if p]
    interleaved = []
    max_len = max((len(p) for p in pools), default=0)
    for i in range(max_len):
        for p in pools:
            if i < len(p):
                interleaved.append(p[i])
    return interleaved


# ---------------------------------------------------------------------------
# Main Sync Orchestration
# ---------------------------------------------------------------------------

def main() -> int:
    parser = argparse.ArgumentParser(description="Sync Rolling B-Roll Pool on Google Drive")
    parser.add_argument("--max-new-clips", type=int, default=35, help="Max new clips to upload per run (default: 35)")
    args = parser.parse_args()
    max_new_clips = max(0, args.max_new_clips)

    session = requests.Session()
    drive_auth = get_gdrive_client(session)
    verify_drive_account(session, drive_auth)
    queue_folder_id = find_queue_folder_id(session, drive_auth)

    pool_folder_id = drive_find_or_create_folder(session, drive_auth, "BROLL_Pool", queue_folder_id)
    subfolder_ids = {
        cat: drive_find_or_create_folder(session, drive_auth, cat, pool_folder_id)
        for cat in CATEGORIES
    }

    blocked_tokens = load_briefing_state(session, drive_auth, queue_folder_id)
    manifest_id, old_manifest_by_id = load_existing_manifest(session, drive_auth, pool_folder_id)

    deleted_files: list[str] = []
    deleted_oversized_files: list[str] = []
    deleted_offtopic_archive_files: list[str] = []
    deleted_expired_daily_files: list[str] = []
    now_utc = datetime.now(timezone.utc)
    surviving_by_cat: dict[str, list[dict[str, Any]]] = {cat: [] for cat in CATEGORIES}
    existing_keys: set[str] = set()
    noaa_existing_files: list[dict[str, Any]] = []

    for cat in CATEGORIES:
        files = drive_list_files(
            session,
            drive_auth,
            q=f"'{subfolder_ids[cat]}' in parents and mimeType != '{FOLDER_MIME}' and trashed = false",
        )
        for f in files:
            fid = str(f["id"])
            fname = str(f.get("name") or "")
            if cat == "noaa_nasa_live" and fname.lower() == NOAA_LATEST_FILENAME:
                noaa_existing_files.append(f)
                continue
            src, mid, parsed_cat = parse_broll_filename(fname, cat)
            old_meta = old_manifest_by_id.get(fid) or {}
            fsize = int(f.get("size") or old_meta.get("size_bytes") or 0)
            if fname.lower().endswith(".mp4") and fsize > CLEANUP_MAX_MP4_BYTES:
                drive_delete_file(session, drive_auth, fid)
                deleted_files.append(fname)
                deleted_oversized_files.append(fname)
                print(f"[CLEANUP] Deleted oversized MP4 (>9.5MB): {fname} ({fsize} bytes, {fid})")
                continue
            if is_blocked_file(f, src, mid, blocked_tokens):
                drive_delete_file(session, drive_auth, fid)
                deleted_files.append(fname)
                print(f"[CLEANUP] Deleted blocked clip: {fname} ({fid})")
                continue
            if cat in POLITICAL_CATEGORIES and src == "archive":
                check_text = f"{fname} {old_meta.get('title') or ''}"
                if not _is_valid_political_archive_text(check_text):
                    drive_delete_file(session, drive_auth, fid)
                    deleted_files.append(fname)
                    deleted_offtopic_archive_files.append(fname)
                    print(f"[CLEANUP] Deleted off-topic archive clip: {fname} (title={old_meta.get('title')!r}, {fid})")
                    continue

            if cat == "daily_breaking":
                ts_str = str(f.get("modifiedTime") or f.get("createdTime") or old_meta.get("updated_at") or "")
                dt = _parse_iso_utc(ts_str)
                if dt is None or (now_utc - dt).total_seconds() > DAILY_BREAKING_MAX_AGE_SECONDS:
                    drive_delete_file(session, drive_auth, fid)
                    deleted_files.append(fname)
                    deleted_expired_daily_files.append(fname)
                    print(f"[CLEANUP] Deleted expired daily_breaking file (>24h): {fname} ({fid})")
                    continue

            surviving_entry: dict[str, Any] = {
                "file_id": fid,
                "drive_id": fid,
                "name": fname,
                "category": parsed_cat,
                "source": src,
                "media_id": mid,
                "size_bytes": fsize,
                "width": int(old_meta.get("width") or 0),
                "height": int(old_meta.get("height") or 0),
                "duration": int(old_meta.get("duration") or 0),
                "title": str(old_meta.get("title") or ""),
                "updated_at": str(f.get("modifiedTime") or old_meta.get("updated_at") or utc_now_iso()),
            }
            if old_meta.get("matched_headline"):
                surviving_entry["matched_headline"] = str(old_meta["matched_headline"])
            surviving_by_cat[cat].append(surviving_entry)
            existing_keys.add(fname.lower())
            existing_keys.add(f"{src}_{mid}".lower())

    noaa_latest_entry = refresh_noaa_goes19_latest(
        session, drive_auth, subfolder_ids["noaa_nasa_live"], noaa_existing_files
    )

    # Balanced round-robin replenishment
    candidate_cache: dict[str, Any] = {}
    us_figures_title_counts: dict[str, int] = {}
    for item in surviving_by_cat["us_figures_gov"]:
        tkey = _normalize_title_key(str(item.get("title") or ""))
        if tkey:
            us_figures_title_counts[tkey] = us_figures_title_counts.get(tkey, 0) + 1
    daily_headline_counts: dict[str, int] = {}
    for item in surviving_by_cat["daily_breaking"]:
        hkey = _normalize_title_key(str(item.get("matched_headline") or ""))
        if hkey:
            daily_headline_counts[hkey] = daily_headline_counts.get(hkey, 0) + 1
    added_by_cat: dict[str, int] = {cat: 0 for cat in CATEGORIES}
    added_by_source: dict[str, int] = {}
    total_added = 0

    def _deficit(cat: str) -> int:
        return max(0, CATEGORY_TARGETS[cat] - len(surviving_by_cat[cat]))

    def _pop_next_candidate(cat: str) -> dict[str, Any] | None:
        pool = candidate_cache[cat]
        if isinstance(pool, list):
            return pool.pop(0) if pool else None
        queues: dict[str, list[dict[str, Any]]] = pool["queues"]
        src_counts: dict[str, int] = {}
        for item in surviving_by_cat[cat]:
            s = str(item.get("source") or "").lower()
            src_counts[s] = src_counts.get(s, 0) + 1
        n_sources = len(US_POLICY_SOURCE_ORDER)
        for cap_pass in (US_POLICY_MAX_PER_SOURCE, 10):
            for offset in range(n_sources):
                idx = (pool["cursor"] + offset) % n_sources
                src_name = US_POLICY_SOURCE_ORDER[idx]
                if cap_pass > US_POLICY_MAX_PER_SOURCE and src_name == "pixabay":
                    continue
                if src_counts.get(src_name, 0) >= cap_pass:
                    continue
                q = queues.get(src_name) or []
                if q:
                    pool["cursor"] = (idx + 1) % n_sources
                    return q.pop(0)
        return None

    while total_added < max_new_clips:
        progressed = False
        for cat in CATEGORIES:
            if total_added >= max_new_clips:
                break
            if _deficit(cat) <= 0:
                continue
            if cat not in candidate_cache:
                candidate_cache[cat] = build_category_candidates(session, cat)

            while True:
                cand = _pop_next_candidate(cat)
                if not cand:
                    break
                src = cand["source"]
                mid = cand["media_id"]
                mtype = cand.get("media_type") or "video"
                fname = f"{src}_{mtype}_{mid}_{cat}.{cand['ext']}"
                key_pair = f"{src}_{mid}".lower()
                if fname.lower() in existing_keys or key_pair in existing_keys:
                    continue
                if mid.lower() in blocked_tokens or key_pair in blocked_tokens:
                    continue
                if cat == "us_figures_gov":
                    tkey = _normalize_title_key(str(cand.get("title") or ""))
                    if tkey and us_figures_title_counts.get(tkey, 0) >= 2:
                        continue
                if cat == "daily_breaking":
                    hkey = _normalize_title_key(str(cand.get("matched_headline") or ""))
                    if hkey and daily_headline_counts.get(hkey, 0) >= 2:
                        continue

                min_b = MIN_IMAGE_BYTES if cand["ext"] == "jpg" else MIN_VIDEO_BYTES
                data_bytes = _download_capped(session, cand["url"], RAW_DOWNLOAD_MAX_BYTES, min_b)
                if not data_bytes:
                    continue

                w = int(cand.get("width") or 0)
                h = int(cand.get("height") or 0)
                if cand["ext"] == "jpg":
                    data_bytes, w, h = _ensure_image_under_limit(data_bytes, MAX_UPLOAD_BYTES)
                    if not data_bytes:
                        continue
                    dim_ok = max(w, h) >= MIN_WIDTH_PX if cat == "us_figures_gov" else w >= MIN_WIDTH_PX
                    if not dim_ok:
                        continue
                else:
                    data_bytes = compress_or_trim_video_to_limit(
                        data_bytes,
                        max_bytes=MAX_UPLOAD_BYTES,
                        duration_hint=float(cand.get("duration") or 0),
                    )
                    if not data_bytes or len(data_bytes) > MAX_UPLOAD_BYTES:
                        continue

                uploaded = drive_upload_file(
                    session,
                    drive_auth,
                    name=fname,
                    parent_id=subfolder_ids[cat],
                    data_bytes=data_bytes,
                    mime_type=cand["mime_type"],
                )
                fid = str(uploaded["id"])
                entry = {
                    "file_id": fid,
                    "drive_id": fid,
                    "name": fname,
                    "category": cat,
                    "source": src,
                    "media_id": mid,
                    "size_bytes": len(data_bytes),
                    "width": w,
                    "height": h,
                    "duration": int(cand.get("duration") or 0),
                    "title": str(cand.get("title") or ""),
                    "updated_at": str(uploaded.get("modifiedTime") or utc_now_iso()),
                }
                if cand.get("matched_headline"):
                    entry["matched_headline"] = str(cand["matched_headline"])
                surviving_by_cat[cat].append(entry)
                if cat == "us_figures_gov":
                    tkey = _normalize_title_key(str(cand.get("title") or ""))
                    if tkey:
                        us_figures_title_counts[tkey] = us_figures_title_counts.get(tkey, 0) + 1
                if cat == "daily_breaking":
                    hkey = _normalize_title_key(str(cand.get("matched_headline") or ""))
                    if hkey:
                        daily_headline_counts[hkey] = daily_headline_counts.get(hkey, 0) + 1
                existing_keys.add(fname.lower())
                existing_keys.add(key_pair)
                added_by_cat[cat] += 1
                added_by_source[src] = added_by_source.get(src, 0) + 1
                total_added += 1
                progressed = True
                print(f"[ADDED] {cat}/{fname} ({len(data_bytes)} bytes)")
                break
        if not progressed:
            break

    all_files: list[dict[str, Any]] = []
    for cat in CATEGORIES:
        all_files.extend(surviving_by_cat[cat])
    if noaa_latest_entry:
        all_files.append(noaa_latest_entry)

    counts_by_cat = {
        cat: len(surviving_by_cat[cat]) + (1 if (cat == "noaa_nasa_live" and noaa_latest_entry) else 0)
        for cat in CATEGORIES
    }

    manifest_payload = {
        "updated_at": utc_now_iso(),
        "pool_folder_id": pool_folder_id,
        "subfolders": subfolder_ids,
        "counts_by_category": counts_by_cat,
        "total_files": len(all_files),
        "files": all_files,
    }
    manifest_bytes = json.dumps(manifest_payload, indent=2, ensure_ascii=False).encode("utf-8")
    drive_upload_file(
        session,
        drive_auth,
        name="pool_manifest.json",
        parent_id=pool_folder_id,
        data_bytes=manifest_bytes,
        mime_type="application/json",
        existing_file_id=manifest_id,
    )

    counts_by_cat_and_source: dict[str, dict[str, int]] = {}
    for cat in CATEGORIES:
        smap: dict[str, int] = {}
        for item in surviving_by_cat[cat]:
            s = str(item.get("source") or "unknown")
            smap[s] = smap.get(s, 0) + 1
        if cat == "noaa_nasa_live" and noaa_latest_entry:
            smap["noaa"] = smap.get("noaa", 0) + 1
        counts_by_cat_and_source[cat] = smap
    max_file_size_bytes = max((int(f.get("size_bytes") or 0) for f in all_files), default=0)

    result = {
        "pool_folder_id": pool_folder_id,
        "subfolders": subfolder_ids,
        "deleted_count": len(deleted_files),
        "deleted_oversized_count": len(deleted_oversized_files),
        "deleted_offtopic_archive_count": len(deleted_offtopic_archive_files),
        "deleted_expired_daily_count": len(deleted_expired_daily_files),
        "deleted_files": deleted_files,
        "noaa_latest_refreshed": bool(noaa_latest_entry),
        "added_by_category": added_by_cat,
        "added_by_source": added_by_source,
        "total_added": total_added,
        "counts_by_category": counts_by_cat,
        "counts_by_category_and_source": counts_by_cat_and_source,
        "max_file_size_bytes": max_file_size_bytes,
        "daily_breaking_items": [
            {
                "name": f.get("name", ""),
                "source": f.get("source", ""),
                "size_bytes": f.get("size_bytes", 0),
                "matched_headline": f.get("matched_headline", ""),
            }
            for f in surviving_by_cat["daily_breaking"]
        ],
        "total_files": len(all_files),
        "timestamp": utc_now_iso(),
    }

    print("=== SYNC_BROLL_POOL_RESULT_JSON ===")
    print(json.dumps(result, indent=2, ensure_ascii=False))
    print("=== END_RESULT_JSON ===")

    md_lines = [
        "### Rolling B-Roll Pool Sync",
        f"- **BROLL_Pool Folder ID:** `{pool_folder_id}`",
        f"- **New Clips Added:** `{total_added}` (NOAA latest refreshed: `{bool(noaa_latest_entry)}`)",
        f"- **Blocked Clips Deleted:** `{len(deleted_files)}`",
        f"- **Total Pool Files:** `{len(all_files)}`",
        "",
        "| Category | Added | Total |",
        "| --- | ---: | ---: |",
    ]
    for cat in CATEGORIES:
        md_lines.append(f"| `{cat}` | {added_by_cat[cat]} | {counts_by_cat[cat]} |")
    write_step_summary("\n".join(md_lines))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
