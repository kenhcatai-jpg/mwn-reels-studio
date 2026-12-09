#!/usr/bin/env python3
"""
Automated Google Drive (MWN_YouTube_Queue on kenhcat.ai) -> Composio YouTube
Publisher (@mwnwire / Meridian World News).

Features:
- Natural jitter (300-1500s) unless --skip-jitter is passed.
- Scans MWN_YouTube_Queue for subfolders containing _READY.txt (ignoring
  secrets.json and briefing_state.json).
- Supports single .mp4 or multi-part *.part001, *.part002... binary merge with
  strict SHA-256 verification against meta.json.
- Uploads video as 'public' and sets custom thumbnail via Composio YouTube API.
- Deletes the Drive episode subfolder ONLY when both video and thumbnail succeed.
- Writes structured JSON to stdout and Markdown to $GITHUB_STEP_SUMMARY.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import random
import re
import sys
import tempfile
import time
import traceback
import urllib.parse
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import requests

GDRIVE_FILES_URL = "https://www.googleapis.com/drive/v3/files"
GDRIVE_ABOUT_URL = "https://www.googleapis.com/drive/v3/about"
OAUTH_TOKEN_URL = "https://oauth2.googleapis.com/token"
COMPOSIO_MCP_URL = "https://connect.composio.dev/mcp"

IGNORED_QUEUE_NAMES = {"secrets.json", "briefing_state.json"}
PART_RE = re.compile(r"\.part(\d+)$", re.IGNORECASE)
UPLOAD_CHUNK_SIZE = 8 * 1024 * 1024  # 8 MiB
DRIVE_CHUNK_SIZE = 4 * 1024 * 1024   # 4 MiB
MAX_THUMBNAIL_BYTES = 2 * 1024 * 1024  # 2 MiB YouTube limit


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def write_step_summary(markdown_text: str) -> None:
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY", "").strip()
    if not summary_path:
        return
    try:
        with open(summary_path, "a", encoding="utf-8") as f:
            f.write(markdown_text.rstrip() + "\n\n")
    except Exception as exc:
        print(f"[WARN] Could not write GITHUB_STEP_SUMMARY: {exc}", file=sys.stderr)


def emit_json_result(payload: dict[str, Any]) -> None:
    print("=== YOUTUBE_QUEUE_PUBLISHER_RESULT_JSON ===")
    print(json.dumps(payload, indent=2, ensure_ascii=False))
    print("=== END_RESULT_JSON ===")


def format_success_summary(payload: dict[str, Any]) -> str:
    return "\n".join([
        "### YouTube Queue Publisher — Success",
        f"- **Episode:** `{payload.get('episode')}`",
        f"- **Channel:** `{payload.get('channel')}`",
        f"- **Video ID:** `{payload.get('video_id')}`",
        f"- **Privacy:** `{payload.get('privacy_status')}`",
        f"- **Studio URL:** {payload.get('studio_url')}",
        f"- **Watch URL:** {payload.get('watch_url')}",
        f"- **Thumbnail:** `{payload.get('thumbnail_file')}`",
        f"- **Drive Folder Deleted:** `{payload.get('drive_deleted')}`",
        f"- **Jitter (s):** `{payload.get('jitter_seconds')}`",
        f"- **Timestamp (UTC):** `{payload.get('timestamp')}`",
    ])


def format_failure_summary(payload: dict[str, Any]) -> str:
    tb = (payload.get("traceback") or "").strip()
    return "\n".join([
        "### YouTube Queue Publisher — Failed",
        f"- **Episode:** `{payload.get('episode') or 'N/A'}`",
        f"- **Step Failed:** `{payload.get('step_failed')}`",
        f"- **Error:** `{payload.get('error_message')}`",
        f"- **Drive Folder Deleted:** `{payload.get('drive_deleted')}`",
        f"- **Jitter (s):** `{payload.get('jitter_seconds')}`",
        f"- **Timestamp (UTC):** `{payload.get('timestamp')}`",
        "",
        "<details><summary>Traceback</summary>",
        "",
        "```text",
        tb[-3000:],
        "```",
        "</details>",
    ])


# ---------------------------------------------------------------------------
# Google Drive OAuth2 + API v3 Helpers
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
            "(OAuth2 token JSON of kenhcat.ai containing refresh_token, client_id, client_secret) "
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
    return tok


def drive_headers(access_token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {access_token}"}


def get_gdrive_client(session: requests.Session, comp_key: str) -> dict[str, str]:
    has_oauth = bool(
        os.environ.get("GDRIVE_TOKEN_JSON", "").strip()
        or os.environ.get("GDRIVE_REFRESH_TOKEN", "").strip()
    )
    if has_oauth:
        return {"mode": "oauth", "token": get_gdrive_access_token(session)}
    if comp_key:
        return {"mode": "composio", "comp_key": comp_key}
    raise RuntimeError(
        "Missing Google Drive credentials. Provide COMPOSIO_API_KEY (with active googledrive connection) "
        "or GDRIVE_TOKEN_JSON."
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
    print(f"[DRIVE] Authenticated as: {email or user.get('displayName', 'unknown')}")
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
            resp = session.get(GDRIVE_FILES_URL, params=params, headers=drive_headers(drive_auth["token"]), timeout=30)
            if resp.status_code != 200:
                raise RuntimeError(f"Drive files.list failed ({resp.status_code}): {resp.text[:500]}")
            data = resp.json()
        items.extend(data.get("files") or [])
        page_token = data.get("nextPageToken")
        if not page_token:
            break
    return items


def find_queue_folder_id(session: requests.Session, drive_auth: dict[str, str], folder_name: str, folder_id: str) -> str:
    if folder_id:
        return folder_id
    safe_name = folder_name.replace("'", "\\'")
    q = f"name = '{safe_name}' and mimeType = 'application/vnd.google-apps.folder' and trashed = false"
    matches = drive_list_files(session, drive_auth, q=q, order_by="createdTime asc")
    if not matches:
        raise RuntimeError(f"Google Drive folder '{folder_name}' not found.")
    if len(matches) > 1:
        print(f"[DRIVE] Found {len(matches)} folders named '{folder_name}', using oldest: {matches[0]['id']}")
    return str(matches[0]["id"])


def scan_ready_episodes(
    session: requests.Session,
    drive_auth: dict[str, str],
    queue_folder_id: str,
) -> tuple[list[tuple[dict[str, Any], list[dict[str, Any]]]], list[str]]:
    children = drive_list_files(
        session,
        drive_auth,
        q=f"'{queue_folder_id}' in parents and trashed = false",
        order_by="createdTime asc",
    )
    subfolders = [
        item for item in children
        if item.get("name", "").lower() not in IGNORED_QUEUE_NAMES
        and item.get("mimeType") == "application/vnd.google-apps.folder"
    ]
    subfolders.sort(key=lambda x: (x.get("createdTime") or "", x.get("name") or ""))

    ready: list[tuple[dict[str, Any], list[dict[str, Any]]]] = []
    pending_without_ready: list[str] = []
    for folder in subfolders:
        files = drive_list_files(
            session,
            drive_auth,
            q=f"'{folder['id']}' in parents and trashed = false",
        )
        has_ready = any(f.get("name") == "_READY.txt" for f in files)
        if has_ready:
            ready.append((folder, files))
        else:
            pending_without_ready.append(str(folder.get("name") or folder.get("id")))
    return ready, pending_without_ready


def _composio_drive_download_url(session: requests.Session, comp_key: str, file_id: str) -> str:
    res = composio_mcp_call(
        session,
        comp_key,
        "COMPOSIO_MULTI_EXECUTE_TOOL",
        {"tools": [{"tool_slug": "GOOGLEDRIVE_DOWNLOAD_FILE", "arguments": {"fileId": file_id}}]},
    )
    results = (res.get("data") or {}).get("results") or []
    if not results:
        raise RuntimeError(f"Composio GOOGLEDRIVE_DOWNLOAD_FILE returned no results for {file_id}: {json.dumps(res, ensure_ascii=False)[:500]}")
    r0 = results[0].get("response") or {}
    if not r0.get("successful"):
        raise RuntimeError(f"Composio GOOGLEDRIVE_DOWNLOAD_FILE failed for {file_id}: {json.dumps(r0, ensure_ascii=False)[:500]}")
    s3url = ((r0.get("data") or {}).get("downloaded_file_content") or {}).get("s3url")
    if not s3url:
        raise RuntimeError(f"Composio GOOGLEDRIVE_DOWNLOAD_FILE missing s3url for {file_id}: {json.dumps(r0, ensure_ascii=False)[:500]}")
    return str(s3url)


def drive_download_bytes(session: requests.Session, drive_auth: dict[str, str], file_id: str) -> bytes:
    if drive_auth["mode"] == "composio":
        s3url = _composio_drive_download_url(session, drive_auth["comp_key"], file_id)
        resp = session.get(s3url, timeout=120)
        if resp.status_code != 200:
            raise RuntimeError(f"Composio Drive S3 download failed for {file_id} ({resp.status_code}): {resp.text[:400]}")
        return resp.content
    url = f"{GDRIVE_FILES_URL}/{file_id}"
    resp = session.get(
        url,
        params={"alt": "media", "supportsAllDrives": "true"},
        headers=drive_headers(drive_auth["token"]),
        timeout=60,
    )
    if resp.status_code != 200:
        raise RuntimeError(f"Drive download failed for {file_id} ({resp.status_code}): {resp.text[:400]}")
    return resp.content


def drive_stream_to_file(
    session: requests.Session,
    drive_auth: dict[str, str],
    file_id: str,
    out_file,
    hasher: hashlib._Hash | None = None,
) -> int:
    total = 0
    if drive_auth["mode"] == "composio":
        s3url = _composio_drive_download_url(session, drive_auth["comp_key"], file_id)
        req_ctx = session.get(s3url, stream=True, timeout=180)
    else:
        url = f"{GDRIVE_FILES_URL}/{file_id}"
        req_ctx = session.get(
            url,
            params={"alt": "media", "supportsAllDrives": "true"},
            headers=drive_headers(drive_auth["token"]),
            stream=True,
            timeout=120,
        )
    with req_ctx as resp:
        if resp.status_code != 200:
            raise RuntimeError(f"Drive stream download failed for {file_id} ({resp.status_code}): {resp.text[:400]}")
        for chunk in resp.iter_content(chunk_size=DRIVE_CHUNK_SIZE):
            if chunk:
                out_file.write(chunk)
                if hasher is not None:
                    hasher.update(chunk)
                total += len(chunk)
    return total


def drive_delete_folder(session: requests.Session, drive_auth: dict[str, str], folder_id: str) -> None:
    if drive_auth["mode"] == "composio":
        res = composio_mcp_call(
            session,
            drive_auth["comp_key"],
            "COMPOSIO_PROXY_EXECUTE",
            {
                "toolkit_slug": "googledrive",
                "method": "DELETE",
                "endpoint": f"{GDRIVE_FILES_URL}/{folder_id}?supportsAllDrives=true",
            },
        )
        proxy_data = res.get("data") or {}
        if not res.get("successful") or proxy_data.get("status") not in (200, 204):
            raise RuntimeError(f"Composio Drive delete folder failed for {folder_id}: {json.dumps(res, ensure_ascii=False)[:500]}")
        return
    url = f"{GDRIVE_FILES_URL}/{folder_id}"
    resp = session.delete(
        url,
        params={"supportsAllDrives": "true"},
        headers=drive_headers(drive_auth["token"]),
        timeout=30,
    )
    if resp.status_code not in (200, 204):
        raise RuntimeError(f"Drive delete folder failed for {folder_id} ({resp.status_code}): {resp.text[:400]}")


# ---------------------------------------------------------------------------
# Episode Assembly & Verification
# ---------------------------------------------------------------------------

def sort_part_files(files: list[dict[str, Any]]) -> list[dict[str, Any]]:
    matched: list[tuple[int, dict[str, Any]]] = []
    for f in files:
        m = PART_RE.search(f.get("name") or "")
        if m:
            matched.append((int(m.group(1)), f))
    matched.sort(key=lambda pair: pair[0])
    return [pair[1] for pair in matched]


def select_thumbnail_file(files: list[dict[str, Any]]) -> dict[str, Any] | None:
    candidates = [
        f for f in files
        if f.get("mimeType") != "application/vnd.google-apps.folder"
    ]
    patterns = [
        lambda n: n.endswith("_thumbnail.jpg") or n == "thumbnail.jpg",
        lambda n: n.endswith("_thumbnail.jpeg") or n == "thumbnail.jpeg",
        lambda n: n.endswith("_thumbnail.png") or n == "thumbnail.png",
    ]
    for pred in patterns:
        for f in candidates:
            if pred((f.get("name") or "").lower()):
                return f
    return None


def _infer_format(meta: dict[str, Any], episode: str, resolution: str) -> str:
    fmt = str(meta.get("format") or "").strip().lower()
    if "9:16" in fmt or "short" in fmt or "vertical" in fmt:
        return "9:16"
    if "16:9" in fmt or "long" in fmt or "horizontal" in fmt:
        return "16:9"
    m = re.match(r"^\s*(\d+)\s*x\s*(\d+)\s*$", resolution or "", re.IGNORECASE)
    if m and int(m.group(1)) < int(m.group(2)):
        return "9:16"
    if episode.upper().startswith("SH"):
        return "9:16"
    return "16:9"


def parse_meta_json(raw_bytes: bytes) -> dict[str, Any]:
    meta = json.loads(raw_bytes.decode("utf-8-sig"))
    title = str(meta.get("title") or "").strip()
    if not title:
        raise RuntimeError("meta.json is missing required non-empty 'title'")
    description = str(meta.get("description") or "").strip()
    raw_tags = meta.get("tags") or []
    if isinstance(raw_tags, str):
        tags = [t.strip() for t in raw_tags.split(",") if t.strip()]
    elif isinstance(raw_tags, list):
        tags = [str(t).strip() for t in raw_tags if str(t).strip()]
    else:
        tags = []
    category_id = str(meta.get("category_id") or meta.get("categoryId") or "25").strip()
    expected_sha256 = str(
        meta.get("sha256")
        or meta.get("video_sha256")
        or meta.get("mp4_sha256")
        or meta.get("file_sha256")
        or ""
    ).strip().lower()

    episode = str(meta.get("episode") or meta.get("episode_id") or "").strip()
    date_str = str(meta.get("date") or "").strip()
    scheduled_publish_at = str(meta.get("scheduled_publish_at") or meta.get("publish_at") or "").strip()
    privacy_status = str(meta.get("privacy_status") or "public").strip()
    resolution = str(meta.get("resolution") or "").strip()
    raw_dur = meta.get("duration_seconds")
    duration_seconds = float(raw_dur) if isinstance(raw_dur, (int, float)) else None
    fmt = _infer_format(meta, episode, resolution)
    parent_episode = (
        str(
            meta.get("parent_episode")
            or meta.get("source_episode")
            or meta.get("related_episode")
            or meta.get("longform_episode")
            or ""
        ).strip()
        or None
    )
    rule_70_30 = meta.get("rule_70_30_variation") if isinstance(meta.get("rule_70_30_variation"), dict) else {}
    topic_arc = str(meta.get("topic_arc") or meta.get("topic") or rule_70_30.get("topic_arc") or "").strip()
    intro_style = str(meta.get("intro_style") or rule_70_30.get("intro_style") or "").strip()
    stat_card_position = str(meta.get("stat_card_position") or rule_70_30.get("stat_card_position") or "").strip()
    utm_campaign = str(meta.get("utm_campaign") or "").strip()
    if not utm_campaign:
        m_utm = re.search(r"utm_campaign=([A-Za-z0-9._-]+)", description)
        if m_utm:
            utm_campaign = m_utm.group(1)

    return {
        "title": title[:100],
        "description": description[:5000],
        "tags": tags,
        "category_id": category_id,
        "expected_sha256": expected_sha256,
        "episode": episode,
        "date": date_str,
        "scheduled_publish_at": scheduled_publish_at,
        "privacy_status": privacy_status,
        "resolution": resolution,
        "duration_seconds": duration_seconds,
        "format": fmt,
        "parent_episode": parent_episode,
        "topic_arc": topic_arc,
        "intro_style": intro_style,
        "stat_card_position": stat_card_position,
        "utm_campaign": utm_campaign,
    }


def resolve_youtube_schedule(meta: dict[str, Any], requested_privacy: str = "public") -> tuple[str, str | None]:
    """Return (effective_privacy_status, publish_at_iso_or_none).

    YouTube Data API v3 requires privacyStatus='private' when setting a future publishAt.
    """
    raw_sched = str(meta.get("scheduled_publish_at") or "").strip()
    if not raw_sched or requested_privacy != "public":
        return requested_privacy, None
    try:
        dt = datetime.fromisoformat(raw_sched.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        dt_utc = dt.astimezone(timezone.utc)
        if dt_utc > datetime.now(timezone.utc) + timedelta(seconds=60):
            return "private", dt_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
    except Exception:
        pass
    return requested_privacy, None


def find_existing_published_episode(
    episode_name: str,
    episode_folder_id: str,
    meta: dict[str, Any],
    registry_path: Path = Path("data/youtube_episodes.json"),
) -> dict[str, Any] | None:
    if meta.get("allow_reupload") is True or not registry_path.exists():
        return None
    try:
        data = json.loads(registry_path.read_text(encoding="utf-8"))
    except Exception:
        return None
    episodes = data.get("episodes") if isinstance(data, dict) else None
    if not isinstance(episodes, list):
        return None
    ep_code = (meta.get("episode") or "").strip()
    if not ep_code and episode_name:
        ep_code = episode_name.split("_")[0].strip()
    for item in episodes:
        if not isinstance(item, dict) or not item.get("video_id"):
            continue
        if episode_folder_id and item.get("episode_folder_id") == episode_folder_id:
            return item
        if ep_code and item.get("episode") == ep_code and item.get("privacy_status") in ("public", "private"):
            return item
    return None


def record_published_episode(
    video_id: str,
    episode_name: str,
    meta: dict[str, Any],
    channel: str,
    registry_path: Path = Path("data/youtube_episodes.json"),
    episode_folder_id: str = "",
) -> None:
    registry_path.parent.mkdir(parents=True, exist_ok=True)
    if registry_path.exists():
        try:
            data = json.loads(registry_path.read_text(encoding="utf-8"))
        except Exception:
            data = {}
    else:
        data = {}
    if not isinstance(data, dict):
        data = {}
    episodes = data.get("episodes") if isinstance(data.get("episodes"), list) else []

    ep_code = (meta.get("episode") or "").strip()
    if not ep_code and episode_name:
        ep_code = episode_name.split("_")[0].strip()

    now_iso = utc_now_iso()
    record = {
        "video_id": video_id,
        "episode": ep_code,
        "episode_folder_id": episode_folder_id or None,
        "format": meta.get("format") or "16:9",
        "parent_episode": meta.get("parent_episode"),
        "published_at": meta.get("_effective_publish_at") or now_iso,
        "uploaded_at": now_iso,
        "title": meta.get("title") or "",
        "topic_arc": meta.get("topic_arc") or "",
        "intro_style": meta.get("intro_style") or "",
        "stat_card_position": meta.get("stat_card_position") or "",
        "utm_campaign": meta.get("utm_campaign") or "",
        "duration_seconds": meta.get("duration_seconds"),
        "resolution": meta.get("resolution") or "",
        "privacy_status": meta.get("privacy_status") or "public",
        "channel": channel,
        "watch_url": f"https://youtu.be/{video_id}",
    }

    idx = next(
        (
            i for i, item in enumerate(episodes)
            if isinstance(item, dict) and item.get("video_id") == video_id
        ),
        None,
    )
    if idx is not None:
        episodes[idx] = record
    else:
        episodes.append(record)

    data["updated_at"] = now_iso
    data["channel_handle"] = "@mwnwire"
    data["episodes"] = episodes
    registry_path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")


def download_and_prepare_episode(
    session: requests.Session,
    access_token: str,
    files: list[dict[str, Any]],
    work_dir: Path,
) -> dict[str, Any]:
    meta_file = next((f for f in files if (f.get("name") or "").lower() == "meta.json"), None)
    if not meta_file:
        raise RuntimeError("Missing meta.json in episode folder.")
    meta = parse_meta_json(drive_download_bytes(session, access_token, meta_file["id"]))

    part_files = sort_part_files(files)
    mp4_path = work_dir / "episode.mp4"
    hasher = hashlib.sha256()

    if part_files:
        print(f"[ASSEMBLE] Merging {len(part_files)} part files in order...")
        with open(mp4_path, "wb") as out_f:
            for pf in part_files:
                print(f"  - Downloading {pf['name']} ({pf.get('size', '?')} bytes)")
                drive_stream_to_file(session, access_token, pf["id"], out_f, hasher=hasher)
        if not meta["expected_sha256"]:
            raise RuntimeError("Merged part files require 'sha256' in meta.json for integrity verification.")
    else:
        mp4_files = [
            f for f in files
            if (f.get("name") or "").lower().endswith(".mp4")
            and f.get("mimeType") != "application/vnd.google-apps.folder"
        ]
        if len(mp4_files) != 1:
            raise RuntimeError(f"Expected 1 .mp4 file or *.partNNN files, found {len(mp4_files)} .mp4 files.")
        single_mp4 = mp4_files[0]
        print(f"[ASSEMBLE] Downloading single MP4: {single_mp4['name']} ({single_mp4.get('size', '?')} bytes)")
        with open(mp4_path, "wb") as out_f:
            drive_stream_to_file(session, access_token, single_mp4["id"], out_f, hasher=hasher)

    actual_sha256 = hasher.hexdigest().lower()
    if meta["expected_sha256"] and actual_sha256 != meta["expected_sha256"]:
        raise RuntimeError(
            f"SHA-256 mismatch! expected={meta['expected_sha256']} actual={actual_sha256}. "
            "Leaving Google Drive folder untouched."
        )
    print(f"[VERIFY] SHA-256 verified: {actual_sha256}")

    thumb_file = select_thumbnail_file(files)
    thumb_name = None
    thumb_path = None
    thumb_mime = None
    if not thumb_file:
        if meta.get("format") == "9:16":
            print("[THUMBNAIL] No custom thumbnail found for 9:16 Short; proceeding without custom thumbnail.")
        else:
            raise RuntimeError("Missing thumbnail image (*_thumbnail.jpg or thumbnail.jpg) in episode folder.")
    else:
        thumb_name = thumb_file["name"]
        thumb_path = work_dir / thumb_name
        thumb_bytes = drive_download_bytes(session, access_token, thumb_file["id"])
        if not thumb_bytes or len(thumb_bytes) > MAX_THUMBNAIL_BYTES:
            raise RuntimeError(
                f"Thumbnail '{thumb_name}' invalid size ({len(thumb_bytes)} bytes, max {MAX_THUMBNAIL_BYTES})."
            )
        thumb_path.write_bytes(thumb_bytes)
        thumb_mime = "image/png" if thumb_name.lower().endswith(".png") else "image/jpeg"

    return {
        "meta": meta,
        "mp4_path": mp4_path,
        "mp4_size": mp4_path.stat().st_size,
        "sha256": actual_sha256,
        "thumb_path": thumb_path,
        "thumb_name": thumb_name,
        "thumb_mime": thumb_mime,
    }


# ---------------------------------------------------------------------------
# Composio MCP + YouTube Resumable Upload Helpers
# ---------------------------------------------------------------------------

def composio_mcp_call(session: requests.Session, comp_key: str, tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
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
            "User-Agent": "MWN-YouTube-Queue-Publisher",
        },
        timeout=120,
    )
    if resp.status_code >= 400:
        raise RuntimeError(f"Composio MCP HTTP {resp.status_code}: {resp.text[:500]}")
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
            return json.loads(txt)
    except Exception:
        pass
    return parsed


def resolve_youtube_account(session: requests.Session, comp_key: str) -> dict[str, str]:
    resp = composio_mcp_call(
        session,
        comp_key,
        "COMPOSIO_MANAGE_CONNECTIONS",
        {"toolkits": [{"name": "youtube", "action": "list"}]},
    )
    accounts = (
        resp.get("data", {})
        .get("results", {})
        .get("youtube", {})
        .get("accounts", [])
    )
    active = [a for a in accounts if isinstance(a, dict) and str(a.get("status", "")).lower() == "active"]
    if not active:
        raise RuntimeError(f"No active YouTube connection in Composio: {json.dumps(resp)[:500]}")

    summarized: list[dict[str, str]] = []
    for acc in active:
        items = (acc.get("user_info") or {}).get("items") or []
        ch = items[0] if items and isinstance(items[0], dict) else {}
        snippet = ch.get("snippet") or {}
        summarized.append({
            "id": str(acc.get("id") or ""),
            "is_default": str(bool(acc.get("is_default"))),
            "channel_id": str(ch.get("id") or ""),
            "channel_title": str(snippet.get("title") or ""),
            "custom_url": str(snippet.get("customUrl") or ""),
        })

    override_id = os.environ.get("YOUTUBE_COMPOSIO_ACCOUNT", "").strip()
    if override_id:
        for item in summarized:
            if item["id"] == override_id:
                return item
        raise RuntimeError(
            f"YOUTUBE_COMPOSIO_ACCOUNT='{override_id}' not found among active accounts: {json.dumps(summarized)}"
        )

    if len(summarized) == 1:
        return summarized[0]

    matches = [
        item for item in summarized
        if item["custom_url"].lower() == "@mwnwire"
        or item["channel_title"].lower() == "meridian world news"
    ]
    if len(matches) == 1:
        return matches[0]

    print("[YOUTUBE] Multiple active YouTube accounts found; cannot disambiguate safely:")
    print(json.dumps(summarized, indent=2, ensure_ascii=False))
    raise RuntimeError(
        "Multiple active YouTube accounts in Composio and @mwnwire could not be uniquely matched. "
        f"Set YOUTUBE_COMPOSIO_ACCOUNT to one of: {[m['id'] for m in summarized]}"
    )


def _get_header_ci(headers: dict[str, Any], name: str) -> str:
    target = name.lower()
    for k, v in (headers or {}).items():
        if str(k).lower() == target:
            return str(v)
    return ""


def upload_youtube_video_resumable(
    session: requests.Session,
    comp_key: str,
    mp4_path: Path,
    meta: dict[str, Any],
    privacy_status: str = "public",
) -> str:
    file_size = mp4_path.stat().st_size
    effective_privacy, publish_at_iso = resolve_youtube_schedule(meta, privacy_status)
    status_body: dict[str, Any] = {
        "privacyStatus": effective_privacy,
        "selfDeclaredMadeForKids": False,
    }
    if publish_at_iso:
        status_body["publishAt"] = publish_at_iso
        print(f"[YOUTUBE] Scheduled publish enabled: privacyStatus=private, publishAt={publish_at_iso}")
    meta["_effective_privacy_status"] = effective_privacy
    meta["_effective_publish_at"] = publish_at_iso

    init_resp = composio_mcp_call(
        session,
        comp_key,
        "COMPOSIO_PROXY_EXECUTE",
        {
            "toolkit_slug": "youtube",
            "method": "POST",
            "endpoint": "https://www.googleapis.com/upload/youtube/v3/videos?uploadType=resumable&part=snippet,status",
            "parameters": [
                {"name": "X-Upload-Content-Length", "type": "header", "value": str(file_size)},
                {"name": "X-Upload-Content-Type", "type": "header", "value": "video/mp4"},
                {"name": "Content-Type", "type": "header", "value": "application/json; charset=UTF-8"},
            ],
            "body": {
                "snippet": {
                    "title": meta["title"],
                    "description": meta["description"],
                    "tags": meta["tags"],
                    "categoryId": meta["category_id"],
                },
                "status": status_body,
            },
        },
    )
    proxy_data = init_resp.get("data") or {}
    status_code = proxy_data.get("status")
    upload_url = _get_header_ci(proxy_data.get("headers") or {}, "location")
    if status_code not in (200, 201) or not upload_url:
        raise RuntimeError(
            f"YouTube resumable video init failed (status={status_code}): "
            f"{json.dumps(init_resp, ensure_ascii=False)[:1000]}"
        )

    print(f"[YOUTUBE] Resumable upload session started ({file_size} bytes). Uploading chunks...")
    offset = 0
    with open(mp4_path, "rb") as f:
        while offset < file_size:
            f.seek(offset)
            chunk = f.read(UPLOAD_CHUNK_SIZE)
            if not chunk:
                break
            end = offset + len(chunk) - 1
            headers = {
                "Content-Length": str(len(chunk)),
                "Content-Range": f"bytes {offset}-{end}/{file_size}",
                "Content-Type": "video/mp4",
            }
            for attempt in range(1, 4):
                resp = session.put(upload_url, data=chunk, headers=headers, timeout=300)
                if resp.status_code in (200, 201):
                    video_id = str(resp.json().get("id") or "").strip()
                    if not video_id:
                        raise RuntimeError(f"YouTube upload completed but missing video id: {resp.text[:500]}")
                    return video_id
                if resp.status_code == 308:
                    offset = end + 1
                    break
                if resp.status_code >= 500 and attempt < 3:
                    time.sleep(attempt * 5)
                    continue
                raise RuntimeError(
                    f"YouTube chunk upload failed at byte {offset} ({resp.status_code}): {resp.text[:500]}"
                )

    raise RuntimeError("YouTube resumable upload loop exited without receiving a video_id.")


def upload_youtube_thumbnail_resumable(
    session: requests.Session,
    comp_key: str,
    video_id: str,
    thumb_path: Path,
    thumb_mime: str,
) -> None:
    thumb_bytes = thumb_path.read_bytes()
    init_resp = composio_mcp_call(
        session,
        comp_key,
        "COMPOSIO_PROXY_EXECUTE",
        {
            "toolkit_slug": "youtube",
            "method": "POST",
            "endpoint": f"https://www.googleapis.com/upload/youtube/v3/thumbnails/set?videoId={video_id}&uploadType=resumable",
            "parameters": [
                {"name": "X-Upload-Content-Length", "type": "header", "value": str(len(thumb_bytes))},
                {"name": "X-Upload-Content-Type", "type": "header", "value": thumb_mime},
            ],
        },
    )
    proxy_data = init_resp.get("data") or {}
    status_code = proxy_data.get("status")
    upload_url = _get_header_ci(proxy_data.get("headers") or {}, "location")
    if status_code not in (200, 201) or not upload_url:
        raise RuntimeError(
            f"YouTube thumbnail resumable init failed (status={status_code}): "
            f"{json.dumps(init_resp, ensure_ascii=False)[:1000]}"
        )

    put_resp = session.put(
        upload_url,
        data=thumb_bytes,
        headers={
            "Content-Type": thumb_mime,
            "Content-Length": str(len(thumb_bytes)),
        },
        timeout=60,
    )
    if put_resp.status_code not in (200, 201):
        raise RuntimeError(f"YouTube thumbnail upload failed ({put_resp.status_code}): {put_resp.text[:500]}")


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main() -> int:
    ap = argparse.ArgumentParser(description="Publish ready episodes from Google Drive MWN_YouTube_Queue to YouTube via Composio.")
    ap.add_argument("--skip-jitter", action="store_true", help="Run immediately without random 300-1500s delay.")
    ap.add_argument("--jitter-min-sec", type=int, default=300)
    ap.add_argument("--jitter-max-sec", type=int, default=1500)
    ap.add_argument("--queue-folder-name", default=os.environ.get("GDRIVE_QUEUE_FOLDER_NAME", "MWN_YouTube_Queue"))
    ap.add_argument("--queue-folder-id", default=os.environ.get("GDRIVE_QUEUE_FOLDER_ID", ""))
    ap.add_argument("--privacy-status", choices=["public", "unlisted"], default=(os.environ.get("YOUTUBE_PRIVACY_STATUS") or "public").strip().lower(), help="YouTube video privacy status (default: public; use unlisted for manual review).")
    ap.add_argument("--dry-run", action="store_true", help="Assemble and verify locally without uploading or deleting.")
    args = ap.parse_args()

    current_step = "jitter"
    jitter_seconds = 0
    episode_name = ""

    try:
        if not args.skip_jitter and args.jitter_max_sec > 0:
            jitter_seconds = random.randint(args.jitter_min_sec, args.jitter_max_sec)
            print(f"[JITTER] Sleeping {jitter_seconds}s before processing...")
            time.sleep(jitter_seconds)
        else:
            print("[JITTER] Skipped (jitter_seconds=0).")

        session = requests.Session()
        comp_key = (os.environ.get("YOUTUBE_COMPOSIO_API_KEY") or os.environ.get("COMPOSIO_API_KEY") or "").strip()

        current_step = "gdrive_auth"
        drive_auth = get_gdrive_client(session, comp_key)
        drive_email = verify_drive_account(session, drive_auth)

        current_step = "gdrive_scan"
        queue_id = find_queue_folder_id(session, drive_auth, args.queue_folder_name, args.queue_folder_id)
        ready_episodes, pending_without_ready = scan_ready_episodes(session, drive_auth, queue_id)
        if not ready_episodes:
            print(f"[QUEUE] No _READY.txt found in '{args.queue_folder_name}'. Pending subfolders without _READY.txt: {pending_without_ready} (no Telegram alert; visible to 6x/day audit).")
            payload = {
                "status": "no_ready_episodes",
                "drive_email": drive_email,
                "queue_folder": args.queue_folder_name,
                "ready_count": 0,
                "pending_folders_without_ready": pending_without_ready,
                "schedule_status": "active_daily_16h_vn_from_2026-12-10",
                "telegram_notified": False,
                "jitter_seconds": jitter_seconds,
                "timestamp": utc_now_iso(),
            }
            emit_json_result(payload)
            pending_str = ", ".join(f"`{name}`" for name in pending_without_ready) if pending_without_ready else "_none_"
            write_step_summary(
                "\n".join([
                    "### YouTube Queue Publisher — Idle (No `_READY.txt`)",
                    f"- **Drive Account:** `{drive_email}`",
                    f"- **Queue Folder:** `{args.queue_folder_name}`",
                    f"- **Pending Subfolders (missing `_READY.txt`):** {pending_str}",
                    "- **Schedule:** Daily `16:00 Asia/Ho_Chi_Minh` (active from Thu `10/12/2026`, random jitter 300–1500s)",
                    "- **Notifications:** No Telegram alert (logged cleanly for 6x/day audit inspection)",
                    f"- **Jitter (s):** `{jitter_seconds}`",
                    f"- **Timestamp (UTC):** `{payload['timestamp']}`",
                ])
            )
            return 0

        folder, files = ready_episodes[0]
        episode_name = str(folder.get("name") or folder.get("id"))
        episode_folder_id = str(folder["id"])
        print(f"[QUEUE] Processing episode: {episode_name} (id={episode_folder_id})")

        with tempfile.TemporaryDirectory(prefix="mwn_yt_") as tmp:
            work_dir = Path(tmp)

            current_step = "download_and_merge"
            prepared = download_and_prepare_episode(session, drive_auth, files, work_dir)

            existing = find_existing_published_episode(episode_name, episode_folder_id, prepared["meta"])
            if existing:
                print(
                    f"[IDEMPOTENCY] Episode '{episode_name}' already published as "
                    f"video_id={existing['video_id']}. Skipping duplicate upload."
                )
                drive_deleted = False
                if not args.dry_run:
                    try:
                        drive_delete_folder(session, drive_auth, episode_folder_id)
                        drive_deleted = True
                        print(f"[DRIVE] Cleaned up already-published folder: {episode_name} ({episode_folder_id})")
                    except Exception as cleanup_exc:
                        print(f"[WARN] Could not delete already-published Drive folder: {cleanup_exc}")
                payload = {
                    "status": "skipped_already_published",
                    "episode": episode_name,
                    "episode_folder_id": episode_folder_id,
                    "video_id": existing["video_id"],
                    "watch_url": existing.get("watch_url") or f"https://youtu.be/{existing['video_id']}",
                    "drive_deleted": drive_deleted,
                    "jitter_seconds": jitter_seconds,
                    "timestamp": utc_now_iso(),
                }
                emit_json_result(payload)
                return 0

            if args.dry_run:
                eff_priv, eff_pub = resolve_youtube_schedule(prepared["meta"], args.privacy_status)
                payload = {
                    "status": "dry_run_ok",
                    "episode": episode_name,
                    "episode_folder_id": episode_folder_id,
                    "sha256": prepared["sha256"],
                    "mp4_size": prepared["mp4_size"],
                    "thumbnail_file": prepared["thumb_name"],
                    "effective_privacy_status": eff_priv,
                    "effective_publish_at": eff_pub,
                    "drive_deleted": False,
                    "jitter_seconds": jitter_seconds,
                    "timestamp": utc_now_iso(),
                }
                emit_json_result(payload)
                return 0

            current_step = "resolve_youtube_account"
            if not comp_key:
                raise RuntimeError("Missing COMPOSIO_API_KEY (or YOUTUBE_COMPOSIO_API_KEY).")
            yt_account = resolve_youtube_account(session, comp_key)
            print(
                f"[YOUTUBE] Selected account: {yt_account['id']} "
                f"({yt_account['channel_title']} / {yt_account['custom_url']})"
            )

            current_step = "upload_youtube_video"
            privacy_status = args.privacy_status
            video_id = upload_youtube_video_resumable(
                session, comp_key, prepared["mp4_path"], prepared["meta"], privacy_status=privacy_status
            )
            eff_privacy = prepared["meta"].get("_effective_privacy_status") or privacy_status
            eff_publish_at = prepared["meta"].get("_effective_publish_at")
            print(f"[YOUTUBE] Video uploaded ({eff_privacy}, publishAt={eff_publish_at}): video_id={video_id}")

            # Record immediately after video upload so partial failures never cause duplicate uploads
            channel_label = yt_account.get("custom_url") or yt_account.get("channel_title") or yt_account["id"]
            prepared["meta"]["privacy_status"] = eff_privacy
            record_published_episode(
                video_id,
                episode_name,
                prepared["meta"],
                channel_label,
                episode_folder_id=episode_folder_id,
            )
            print(f"[REGISTRY] Recorded {video_id} in data/youtube_episodes.json")

            thumbnail_error = None
            if prepared["thumb_path"] and prepared["thumb_mime"]:
                current_step = "upload_youtube_thumbnail"
                try:
                    upload_youtube_thumbnail_resumable(
                        session, comp_key, video_id, prepared["thumb_path"], prepared["thumb_mime"]
                    )
                    print(f"[YOUTUBE] Thumbnail uploaded for video_id={video_id}")
                except Exception as thumb_exc:
                    thumbnail_error = str(thumb_exc)
                    print(f"[WARN] Thumbnail upload failed after video uploaded (non-fatal): {thumbnail_error}")

        current_step = "gdrive_cleanup"
        drive_delete_folder(session, drive_auth, episode_folder_id)
        print(f"[DRIVE] Deleted episode folder: {episode_name} ({episode_folder_id})")

        payload = {
            "status": "success",
            "episode": episode_name,
            "episode_folder_id": episode_folder_id,
            "video_id": video_id,
            "studio_url": f"https://studio.youtube.com/video/{video_id}/edit",
            "watch_url": f"https://youtu.be/{video_id}",
            "privacy_status": eff_privacy,
            "publish_at": eff_publish_at,
            "channel": yt_account.get("custom_url") or yt_account.get("channel_title") or yt_account["id"],
            "thumbnail_file": prepared["thumb_name"],
            "thumbnail_error": thumbnail_error,
            "drive_deleted": True,
            "jitter_seconds": jitter_seconds,
            "timestamp": utc_now_iso(),
        }
        emit_json_result(payload)
        write_step_summary(format_success_summary(payload))
        return 0

    except Exception as exc:
        tb_str = traceback.format_exc()
        err_payload = {
            "status": "error",
            "episode": episode_name,
            "step_failed": current_step,
            "error_message": str(exc),
            "traceback": tb_str,
            "drive_deleted": False,
            "jitter_seconds": jitter_seconds,
            "timestamp": utc_now_iso(),
        }
        emit_json_result(err_payload)
        write_step_summary(format_failure_summary(err_payload))
        return 1


if __name__ == "__main__":
    sys.exit(main())
