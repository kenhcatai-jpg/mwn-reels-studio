#!/usr/bin/env python3
"""
Shared Google Drive queue, GitHub Release media hosting, and Composio Facebook
Reels helpers used by dedicated Drive-to-social queue publishers (e.g. Folded World).
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import subprocess
import sys
import time
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import requests

GDRIVE_FILES_URL = "https://www.googleapis.com/drive/v3/files"
GDRIVE_ABOUT_URL = "https://www.googleapis.com/drive/v3/about"
OAUTH_TOKEN_URL = "https://oauth2.googleapis.com/token"
COMPOSIO_MCP_URL = "https://connect.composio.dev/mcp"

REPO_SLUG = os.environ.get("GITHUB_REPOSITORY", "kenhcatai-jpg/mwn-reels-studio")
RELEASE_TAG = "auto-reels-media"
IGNORED_QUEUE_NAMES = {"secrets.json", "briefing_state.json"}
PART_RE = re.compile(r"\.part(\d+)$", re.IGNORECASE)
DRIVE_CHUNK_SIZE = 4 * 1024 * 1024  # 4 MiB
URL_RE = re.compile(r"https?://[^\s]+", re.IGNORECASE)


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


def composio_mcp_call(
    session: requests.Session,
    comp_key: str,
    tool_name: str,
    arguments: dict[str, Any],
    timeout: int = 60,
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
            "User-Agent": "MWN-Drive-Queue-Publisher/1.0",
        },
        timeout=timeout,
    )
    if resp.status_code != 200:
        raise RuntimeError(f"Composio MCP HTTP {resp.status_code}: {resp.text[:500]}")
    raw = resp.text
    for line in raw.splitlines():
        if line.startswith("data: "):
            outer = json.loads(line[6:])
            txt = ((outer.get("result") or {}).get("content") or [{}])[0].get("text", "{}")
            return json.loads(txt) if isinstance(txt, str) else txt
    outer = json.loads(raw)
    txt = ((outer.get("result") or {}).get("content") or [{}])[0].get("text", "{}")
    return json.loads(txt) if isinstance(txt, str) else txt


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
        raise RuntimeError("Missing Google Drive OAuth2 credentials (GDRIVE_TOKEN_JSON or GDRIVE_CLIENT_ID/SECRET/REFRESH_TOKEN).")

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
        raise RuntimeError("Google OAuth2 response missing access_token")
    return tok


def get_gdrive_client(session: requests.Session, comp_key: str) -> dict[str, str]:
    has_oauth = bool(
        os.environ.get("GDRIVE_TOKEN_JSON", "").strip()
        or os.environ.get("GDRIVE_REFRESH_TOKEN", "").strip()
    )
    if has_oauth:
        return {"mode": "oauth", "token": get_gdrive_access_token(session)}
    if comp_key:
        return {"mode": "composio", "comp_key": comp_key}
    raise RuntimeError("Missing Google Drive credentials.")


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
            raise RuntimeError(f"Composio Drive about.get failed: {json.dumps(res, ensure_ascii=False)[:400]}")
        user = (proxy_data.get("data") or {}).get("user") or {}
    else:
        resp = session.get(
            GDRIVE_ABOUT_URL,
            params={"fields": "user(emailAddress,displayName)"},
            headers={"Authorization": f"Bearer {drive_auth['token']}"},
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
                raise RuntimeError(f"Composio Drive files.list failed: {json.dumps(res, ensure_ascii=False)[:400]}")
            data = proxy_data.get("data") or {}
        else:
            resp = session.get(
                GDRIVE_FILES_URL,
                params=params,
                headers={"Authorization": f"Bearer {drive_auth['token']}"},
                timeout=30,
            )
            if resp.status_code != 200:
                raise RuntimeError(f"Drive files.list failed ({resp.status_code}): {resp.text[:400]}")
            data = resp.json()
        items.extend(data.get("files") or [])
        page_token = data.get("nextPageToken")
        if not page_token:
            break
    return items


def find_queue_folder_id(session: requests.Session, drive_auth: dict[str, str], folder_name: str, folder_id: str) -> str | None:
    if folder_id:
        return folder_id
    safe_name = folder_name.replace("'", "\\'")
    q = f"name = '{safe_name}' and mimeType = 'application/vnd.google-apps.folder' and trashed = false"
    matches = drive_list_files(session, drive_auth, q=q, order_by="createdTime asc")
    if not matches:
        return None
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
        if any((f.get("name") or "").strip().lower() in {"_ready.txt", "_ready"} for f in files):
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
        raise RuntimeError(f"Composio GOOGLEDRIVE_DOWNLOAD_FILE returned no results for {file_id}")
    r0 = results[0].get("response") or {}
    if not r0.get("successful"):
        raise RuntimeError(f"Composio GOOGLEDRIVE_DOWNLOAD_FILE failed for {file_id}")
    s3url = ((r0.get("data") or {}).get("downloaded_file_content") or {}).get("s3url")
    if not s3url:
        raise RuntimeError(f"Composio GOOGLEDRIVE_DOWNLOAD_FILE missing s3url for {file_id}")
    return str(s3url)


def drive_download_bytes(session: requests.Session, drive_auth: dict[str, str], file_id: str) -> bytes:
    if drive_auth["mode"] == "composio":
        s3url = _composio_drive_download_url(session, drive_auth["comp_key"], file_id)
        resp = session.get(s3url, timeout=120)
        if resp.status_code != 200:
            raise RuntimeError(f"Composio Drive S3 download failed ({resp.status_code})")
        return resp.content
    resp = session.get(
        f"{GDRIVE_FILES_URL}/{file_id}",
        params={"alt": "media", "supportsAllDrives": "true"},
        headers={"Authorization": f"Bearer {drive_auth['token']}"},
        timeout=60,
    )
    if resp.status_code != 200:
        raise RuntimeError(f"Drive download failed ({resp.status_code}): {resp.text[:300]}")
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
        req_ctx = session.get(
            f"{GDRIVE_FILES_URL}/{file_id}",
            params={"alt": "media", "supportsAllDrives": "true"},
            headers={"Authorization": f"Bearer {drive_auth['token']}"},
            stream=True,
            timeout=120,
        )
    with req_ctx as resp:
        if resp.status_code != 200:
            raise RuntimeError(f"Drive stream download failed ({resp.status_code}): {resp.text[:300]}")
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
            raise RuntimeError(f"Composio Drive delete folder failed for {folder_id}")
        return
    resp = session.delete(
        f"{GDRIVE_FILES_URL}/{folder_id}",
        params={"supportsAllDrives": "true"},
        headers={"Authorization": f"Bearer {drive_auth['token']}"},
        timeout=30,
    )
    if resp.status_code not in (200, 204):
        raise RuntimeError(f"Drive delete folder failed ({resp.status_code}): {resp.text[:300]}")


def sort_part_files(files: list[dict[str, Any]]) -> list[dict[str, Any]]:
    matched: list[tuple[int, dict[str, Any]]] = []
    for f in files:
        m = PART_RE.search(f.get("name") or "")
        if m:
            matched.append((int(m.group(1)), f))
    matched.sort(key=lambda pair: pair[0])
    return [pair[1] for pair in matched]


def sanitize_caption(caption: str) -> str:
    cleaned = URL_RE.sub("", caption or "")
    cleaned = re.sub(r"[ \t]+", " ", cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned.strip()


def check_url_http_200(session: requests.Session, url: str) -> None:
    if not url:
        return
    try:
        r = session.head(url, allow_redirects=True, timeout=15)
        if r.status_code >= 400:
            r = session.get(url, allow_redirects=True, timeout=15)
        print(f"[LINK CHECK] {url} -> HTTP {r.status_code}")
    except Exception as exc:
        print(f"[WARN] Link check failed for {url}: {exc}")


def upload_mp4_to_release(mp4_path: Path) -> str:
    chk = subprocess.run(["gh", "release", "view", RELEASE_TAG, "--repo", REPO_SLUG], capture_output=True, text=True, timeout=60)
    if chk.returncode != 0:
        subprocess.run(
            ["gh", "release", "create", RELEASE_TAG, "--repo", REPO_SLUG, "--title", "Auto Reels Media", "--notes", "Automated rendered Reels storage"],
            check=True,
            timeout=60,
        )
    subprocess.run(
        ["gh", "release", "upload", RELEASE_TAG, str(mp4_path), "--repo", REPO_SLUG, "--clobber"],
        check=True,
        timeout=300,
    )
    return f"https://github.com/{REPO_SLUG}/releases/download/{RELEASE_TAG}/{mp4_path.name}"


def cleanup_old_release_assets(max_age_hours: int = 24) -> None:
    try:
        res = subprocess.run(
            ["gh", "release", "view", RELEASE_TAG, "--repo", REPO_SLUG, "--json", "assets"],
            capture_output=True, text=True, timeout=20,
        )
        if res.returncode != 0 or not res.stdout.strip():
            return
        assets = json.loads(res.stdout).get("assets", [])
        now_ts = time.time()
        for a in assets:
            name = a.get("name", "")
            created = a.get("createdAt", "")
            if not name.endswith(".mp4") or not created:
                continue
            dt = datetime.fromisoformat(created.replace("Z", "+00:00"))
            if (now_ts - dt.timestamp()) > max_age_hours * 3600:
                subprocess.run(
                    ["gh", "release", "delete-asset", RELEASE_TAG, name, "--repo", REPO_SLUG, "--yes"],
                    capture_output=True, timeout=20,
                )
    except Exception as exc:
        print(f"[WARN] Release cleanup skipped: {exc}")


def publish_reel_via_composio(
    session: requests.Session,
    comp_key: str,
    page_id: str,
    video_url: str,
    title: str,
    caption: str,
) -> str:
    res = composio_mcp_call(
        session,
        comp_key,
        "COMPOSIO_MULTI_EXECUTE_TOOL",
        {
            "tools": [
                {
                    "tool_slug": "FACEBOOK_PUBLISH_PAGE_REEL",
                    "arguments": {
                        "page_id": page_id,
                        "file_url": video_url,
                        "title": (title or "MWN Reel")[:255],
                        "description": caption,
                        "video_state": "PUBLISHED",
                    },
                }
            ]
        },
        timeout=180,
    )
    results = (res.get("data") or {}).get("results") or []
    if not results:
        raise RuntimeError(f"FACEBOOK_PUBLISH_PAGE_REEL returned no results: {json.dumps(res, ensure_ascii=False)[:400]}")
    r0 = results[0].get("response") or {}
    pdata = r0.get("data") or {}
    post_id = str(pdata.get("id") or pdata.get("video_id") or "").strip()
    if not post_id:
        raise RuntimeError(f"FACEBOOK_PUBLISH_PAGE_REEL returned empty post_id: {json.dumps(r0, ensure_ascii=False)[:500]}")
    return post_id


def post_first_comment(
    session: requests.Session,
    comp_key: str,
    page_id: str,
    post_id: str,
    message: str,
) -> str:
    target_obj_id = post_id
    try:
        gp = composio_mcp_call(
            session,
            comp_key,
            "COMPOSIO_MULTI_EXECUTE_TOOL",
            {"tools": [{"tool_slug": "FACEBOOK_GET_PAGE_POSTS", "arguments": {"page_id": page_id, "limit": 3}}]},
        )
        rows = (((gp.get("data") or {}).get("results") or [{}])[0].get("response") or {}).get("data", {}).get("data") or []
        suffix = post_id.split("_")[-1]
        for p in rows:
            pid_row = str(p.get("id") or "")
            if pid_row == post_id or pid_row.endswith(f"_{suffix}"):
                target_obj_id = pid_row
                break
    except Exception as exc:
        print(f"[WARN] Could not resolve Page post object_id, using {post_id}: {exc}")

    cres = composio_mcp_call(
        session,
        comp_key,
        "COMPOSIO_MULTI_EXECUTE_TOOL",
        {
            "tools": [
                {
                    "tool_slug": "FACEBOOK_CREATE_COMMENT",
                    "arguments": {"page_id": page_id, "object_id": target_obj_id, "message": message},
                }
            ]
        },
    )
    c_r0 = ((cres.get("data") or {}).get("results") or [{}])[0].get("response") or {}
    cid = str((c_r0.get("data") or {}).get("id") or "").strip()
    if not cid:
        print(f"[WARN] FACEBOOK_CREATE_COMMENT response: {json.dumps(c_r0, ensure_ascii=False)[:400]}")
    return cid


def append_json_record(path: Path, record: dict[str, Any], max_items: int = 1000) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    items: list[dict[str, Any]] = []
    if path.exists():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(loaded, list):
                items = [x for x in loaded if isinstance(x, dict)]
        except Exception:
            items = []
    items.append(record)
    if len(items) > max_items:
        items = items[-max_items:]
    path.write_text(json.dumps(items, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
