#!/usr/bin/env python3
"""
Automated Google Drive (MWN_Facebook_GraphicNovel_Queue) -> Facebook Reels Publisher
for MWN Dispatch (10th Fanpage, acc2 / COMPOSIO_API_KEY_ACC2).

Features:
- Natural jitter (60-180s) unless --skip-jitter is passed.
- Scans MWN_Facebook_GraphicNovel_Queue for subfolders containing _READY.txt.
- Supports single .mp4 or multi-part *.part001, *.part002... binary merge with
  strict SHA-256 verification against meta.json.
- Strips any outbound links from Reel description and always posts the article link
  comment (pinned_comment / first_comment) as the first comment under the Page.
- Uploads .mp4 temporarily to GitHub Release 'auto-reels-media' (cleaning assets >24h).
- Deletes the Drive episode subfolder ONLY when post_id is confirmed published.
- Records history in data/fb_graphicnovel_episodes.json and data/posted_reels_acc2.json.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import random
import re
import subprocess
import sys
import tempfile
import time
import traceback
import urllib.parse
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import requests

sys.path.insert(0, str(Path(__file__).resolve().parent))
from composio_auth import get_posted_log_path, resolve_composio_key, resolve_live_page_id  # noqa: E402
from ops_rules import get_comment_paused_account_groups, get_paused_account_groups  # noqa: E402

GDRIVE_FILES_URL = "https://www.googleapis.com/drive/v3/files"
GDRIVE_ABOUT_URL = "https://www.googleapis.com/drive/v3/about"
OAUTH_TOKEN_URL = "https://oauth2.googleapis.com/token"
COMPOSIO_MCP_URL = "https://connect.composio.dev/mcp"

REPO_SLUG = os.environ.get("GITHUB_REPOSITORY", "kenhcatai-jpg/mwn-reels-studio")
RELEASE_TAG = "auto-reels-media"
IG_RELEASE_TAG = "reels-media"
EPISODES_LOG_PATH = Path("data/fb_graphicnovel_episodes.json")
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


def emit_json_result(payload: dict[str, Any]) -> None:
    print("=== FB_GRAPHICNOVEL_QUEUE_RESULT_JSON ===")
    print(json.dumps(payload, indent=2, ensure_ascii=False))
    print("=== END_RESULT_JSON ===")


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
            "User-Agent": "MWN-GraphicNovel-Publisher/1.0",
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


def resolve_target_channel(channels: dict[str, Any], target_page: str, override: str = "") -> tuple[str, dict[str, Any]]:
    needle = (override or target_page or "mwnd").strip()
    low = needle.lower()
    if low in channels:
        return low, channels[low]
    for ck, cfg in channels.items():
        if str(cfg.get("page_id") or "").strip() == needle:
            return ck, cfg
        if str(cfg.get("name") or "").strip().lower() == low:
            return ck, cfg
    if "mwnd" in channels:
        return "mwnd", channels["mwnd"]
    raise RuntimeError(f"Could not resolve target_page '{needle}' in channels.json")


def sanitize_caption(caption: str) -> str:
    cleaned = URL_RE.sub("", caption or "")
    cleaned = re.sub(r"[ \t]+", " ", cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned.strip()


def prepare_first_comment(raw_comment: str, channel_key: str) -> tuple[str, str]:
    txt = (raw_comment or "").strip()
    if not txt:
        raise RuntimeError("meta.json missing 'pinned_comment' / 'first_comment' — mandatory article link comment required.")
    m = URL_RE.search(txt)
    article_url = ""
    if m:
        article_url = re.sub(r"[.,!?;:]+$", "", m.group(0))
        if "mwnwire.live" in article_url.lower() and "utm_source=" not in article_url.lower():
            parsed = urllib.parse.urlparse(article_url)
            q = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
            q["utm_source"] = [f"fb_{channel_key}"]
            q["utm_medium"] = ["reel_comment"]
            q["utm_campaign"] = [channel_key]
            new_url = urllib.parse.urlunparse(parsed._replace(query=urllib.parse.urlencode(q, doseq=True)))
            txt = txt.replace(m.group(0), new_url)
            article_url = new_url
    return txt, article_url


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
                        "title": (title or "MWN Dispatch")[:255],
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


def load_json_records(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
        return [x for x in loaded if isinstance(x, dict)] if isinstance(loaded, list) else []
    except Exception:
        return []


def find_duplicate_episode(
    records: list[dict[str, Any]],
    ep_name: str,
    sha256: str = "",
) -> dict[str, Any] | None:
    ep_norm = ep_name.strip().lower()
    sha_norm = sha256.strip().lower()
    for rec in records:
        if not str(rec.get("post_id") or "").strip():
            continue
        rec_ep = str(rec.get("episode") or "").strip().lower()
        rec_sha = str(rec.get("sha256") or "").strip().lower()
        if (ep_norm and rec_ep == ep_norm) or (sha_norm and rec_sha == sha_norm):
            return rec
    return None


def update_episode_comment_id(path: Path, post_id: str, comment_id: str) -> None:
    if not post_id or not comment_id or not path.exists():
        return
    records = load_json_records(path)
    target_pid = str(post_id).strip()
    updated = False
    for rec in reversed(records):
        if str(rec.get("post_id") or "").strip() == target_pid:
            rec["comment_id"] = comment_id
            updated = True
            break
    if updated:
        path.write_text(json.dumps(records, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def sync_graphicnovel_to_ig_source_queue(
    session: requests.Session,
    mp4_path: Path,
    meta: dict[str, Any],
    ep_name: str,
    title: str,
) -> None:
    """Non-fatally upload a Graphic Novel Reel copy to GitHub Release 'reels-media' and record metadata for Instagram."""
    gh_tok = (os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN") or "").strip()
    if not gh_tok:
        print("[IG SYNC WARN] Missing GH_TOKEN/GITHUB_TOKEN; skipping reels-media upload.")
        return

    try:
        safe_folder = re.sub(r"[^A-Za-z0-9_.-]+", "_", ep_name).strip("_") or "episode"
        asset_name = f"gn_{safe_folder}.mp4"
        gh_headers = {
            "Authorization": f"Bearer {gh_tok}",
            "Accept": "application/vnd.github+json",
            "User-Agent": "MWN-GraphicNovel-Publisher/1.0",
        }
        rel_url = f"https://api.github.com/repos/{REPO_SLUG}/releases/tags/{IG_RELEASE_TAG}"
        rel_resp = session.get(rel_url, headers=gh_headers, timeout=30)
        if rel_resp.status_code == 404:
            rel_resp = session.post(
                f"https://api.github.com/repos/{REPO_SLUG}/releases",
                headers=gh_headers,
                json={"tag_name": IG_RELEASE_TAG, "name": "Reels Media", "body": "Automated Reels media storage"},
                timeout=30,
            )
        if rel_resp.status_code not in (200, 201):
            raise RuntimeError(f"Release lookup/create failed ({rel_resp.status_code}): {rel_resp.text[:300]}")
        rel_data = rel_resp.json()
        release_id = rel_data["id"]

        for existing_asset in rel_data.get("assets") or []:
            if existing_asset.get("name") == asset_name:
                del_resp = session.delete(
                    f"https://api.github.com/repos/{REPO_SLUG}/releases/assets/{existing_asset['id']}",
                    headers=gh_headers,
                    timeout=30,
                )
                if del_resp.status_code not in (200, 204):
                    print(f"[IG SYNC WARN] Could not delete existing asset {asset_name} ({del_resp.status_code})")

        upload_url = (
            f"https://uploads.github.com/repos/{REPO_SLUG}/releases/{release_id}/assets"
            f"?name={urllib.parse.quote(asset_name)}"
        )
        with open(mp4_path, "rb") as fh:
            up_resp = session.post(
                upload_url,
                headers={**gh_headers, "Content-Type": "video/mp4"},
                data=fh,
                timeout=300,
            )
        if up_resp.status_code not in (200, 201):
            raise RuntimeError(f"Release asset upload failed ({up_resp.status_code}): {up_resp.text[:300]}")

        queue_path = Path("data/ig_source_queue.json")
        queue_path.parent.mkdir(parents=True, exist_ok=True)
        items: list[dict[str, Any]] = []
        if queue_path.exists():
            try:
                loaded = json.loads(queue_path.read_text(encoding="utf-8"))
                if isinstance(loaded, list):
                    items = [x for x in loaded if isinstance(x, dict)]
            except Exception:
                items = []

        record = {
            "source": "graphic_novel",
            "asset_name": asset_name,
            "video_url": f"https://github.com/{REPO_SLUG}/releases/download/{IG_RELEASE_TAG}/{asset_name}",
            "title": title,
            "category": str(meta.get("category") or "US & Canada").strip(),
            "hook": str(meta.get("hook") or "").strip(),
            "episode": ep_name,
            "created_at": utc_now_iso(),
        }
        items = [x for x in items if x.get("asset_name") != asset_name]
        items.append(record)
        items = items[-200:]
        queue_path.write_text(json.dumps(items, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        print(f"[IG SYNC] Uploaded {asset_name} to {IG_RELEASE_TAG} and updated data/ig_source_queue.json")
    except Exception as exc:
        print(f"[IG SYNC WARN] Failed to sync GraphicNovel to {IG_RELEASE_TAG}/ig_source_queue (non-fatal): {exc}")


def main() -> int:
    ap = argparse.ArgumentParser(description="Publish ready Graphic Novel Reels from Google Drive to Facebook.")
    ap.add_argument("--queue-folder-name", default=os.environ.get("GDRIVE_FB_QUEUE_FOLDER_ID_NAME", "MWN_Facebook_GraphicNovel_Queue"))
    ap.add_argument("--queue-folder-id", default=os.environ.get("GDRIVE_FB_QUEUE_FOLDER_ID", ""))
    ap.add_argument("--skip-jitter", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--respect-schedule", action="store_true")
    ap.add_argument("--target-page-override", default="")
    args = ap.parse_args()

    session = requests.Session()
    channels = json.loads(Path("channels.json").read_text(encoding="utf-8"))
    # OAuth GDrive first; fall back to dedicated GDRIVE_COMPOSIO_API_KEY (Drive-only, never used for FB)
    comp_drive = os.environ.get("GDRIVE_COMPOSIO_API_KEY", "").strip()
    drive_auth = get_gdrive_client(session, comp_drive)
    verify_drive_account(session, drive_auth)

    q_folder_id = find_queue_folder_id(session, drive_auth, args.queue_folder_name, args.queue_folder_id)
    if not q_folder_id:
        payload = {
            "status": "idle",
            "reason": f"Queue folder '{args.queue_folder_name}' not found on Google Drive yet.",
            "timestamp": utc_now_iso(),
        }
        emit_json_result(payload)
        write_step_summary(f"### FB GraphicNovel Queue — Idle\n- Queue folder `{args.queue_folder_name}` not found on Drive yet.")
        return 0

    ready_list, pending_without_ready = scan_ready_episodes(session, drive_auth, q_folder_id)
    if not ready_list:
        payload = {
            "status": "idle",
            "reason": "No _READY.txt episodes found.",
            "pending_without_ready": pending_without_ready,
            "timestamp": utc_now_iso(),
        }
        emit_json_result(payload)
        write_step_summary(
            "### FB GraphicNovel Queue — Idle\n"
            f"- **Pending without `_READY.txt`:** {', '.join(pending_without_ready) if pending_without_ready else 'none'}"
        )
        return 0

    existing_episodes = load_json_records(EPISODES_LOG_PATH)
    selected: tuple[dict[str, Any], list[dict[str, Any]]] | None = None
    cleaned_duplicates: list[str] = []
    for cand_folder, cand_files in ready_list:
        cand_name = str(cand_folder.get("name") or cand_folder["id"])
        dup = find_duplicate_episode(existing_episodes, cand_name)
        if dup:
            print(f"[DEDUP] Skipping already-published episode '{cand_name}' (post_id={dup.get('post_id')})")
            if not args.dry_run:
                try:
                    drive_delete_folder(session, drive_auth, cand_folder["id"])
                    print(f"[DRIVE] Auto-cleaned duplicate folder '{cand_name}' ({cand_folder['id']})")
                except Exception as exc:
                    print(f"[DRIVE WARN] Could not delete duplicate folder '{cand_name}' ({cand_folder['id']}): {exc}")
            cleaned_duplicates.append(cand_name)
            continue
        selected = (cand_folder, cand_files)
        break

    if selected is None:
        payload = {
            "status": "idle",
            "reason": "All _READY.txt episodes were already published (duplicates skipped/cleaned).",
            "cleaned_duplicates": cleaned_duplicates,
            "pending_without_ready": pending_without_ready,
            "timestamp": utc_now_iso(),
        }
        emit_json_result(payload)
        write_step_summary(
            "### FB GraphicNovel Queue — Idle (Duplicates Cleaned)\n"
            f"- **Cleaned/skipped duplicates:** {', '.join(cleaned_duplicates) if cleaned_duplicates else 'none'}\n"
            f"- **Pending without `_READY.txt`:** {', '.join(pending_without_ready) if pending_without_ready else 'none'}"
        )
        return 0

    folder, files = selected
    ep_name = str(folder.get("name") or folder["id"])
    print(f"[QUEUE] Processing episode: {ep_name}")

    meta_file = next((f for f in files if (f.get("name") or "").lower() == "meta.json"), None)
    if not meta_file:
        raise RuntimeError(f"Episode '{ep_name}' is missing meta.json")

    meta = json.loads(drive_download_bytes(session, drive_auth, meta_file["id"]).decode("utf-8-sig"))
    platform = str(meta.get("platform") or "").strip().lower()
    if platform and "facebook" not in platform:
        raise RuntimeError(f"Episode '{ep_name}' has incompatible platform='{platform}'")

    if args.respect_schedule and meta.get("scheduled_publish_at"):
        sched_raw = str(meta["scheduled_publish_at"]).strip()
        try:
            sched_dt = datetime.fromisoformat(sched_raw.replace("Z", "+00:00"))
            if sched_dt.tzinfo is None:
                sched_dt = sched_dt.replace(tzinfo=timezone.utc)
            if sched_dt > datetime.now(timezone.utc) + timedelta(minutes=15):
                payload = {
                    "status": "deferred",
                    "episode": ep_name,
                    "scheduled_publish_at": sched_raw,
                    "timestamp": utc_now_iso(),
                }
                emit_json_result(payload)
                write_step_summary(f"### FB GraphicNovel Queue — Deferred\n- `{ep_name}` scheduled for `{sched_raw}`.")
                return 0
        except Exception as exc:
            print(f"[WARN] Could not parse scheduled_publish_at='{sched_raw}': {exc}")

    ch_key, ch_cfg = resolve_target_channel(channels, str(meta.get("target_page") or ""), args.target_page_override)
    account_group = str(ch_cfg.get("account_group") or "acc2").strip().lower()
    paused_groups = get_paused_account_groups()
    comment_paused_groups = get_comment_paused_account_groups()
    if account_group in paused_groups:
        print(f"[OPS_RULES] Account group '{account_group}' (channel '{ch_key}') is paused in ops_rules.json — skipping '{ep_name}'.")
        payload = {
            "status": "paused",
            "episode": ep_name,
            "channel": ch_key,
            "account_group": account_group,
            "timestamp": utc_now_iso(),
        }
        emit_json_result(payload)
        write_step_summary(
            f"### FB GraphicNovel Queue — Paused\n"
            f"- **Episode:** `{ep_name}` | **Channel:** `{ch_key}` (`{account_group}` paused in `ops_rules.json`)"
        )
        return 0

    comp_key = resolve_composio_key(ch_cfg)
    page_id = resolve_live_page_id(comp_key, ch_cfg)
    if not page_id or not comp_key:
        raise RuntimeError(f"Missing page_id or Composio key for channel '{ch_key}' ({ch_cfg.get('composio_key_env')})")

    caption = sanitize_caption(str(meta.get("caption") or ""))
    raw_comment = str(meta.get("pinned_comment") or meta.get("first_comment") or "")
    first_comment, article_url = prepare_first_comment(raw_comment, ch_key)
    check_url_http_200(session, article_url)

    parts = sort_part_files(files)
    single_mp4 = next((f for f in files if (f.get("name") or "").lower().endswith(".mp4")), None)
    if not parts and not single_mp4:
        raise RuntimeError(f"Episode '{ep_name}' has no *.partNNN or .mp4 files")

    if parts and meta.get("total_parts") is not None:
        expected_parts = int(meta["total_parts"])
        if len(parts) != expected_parts:
            raise RuntimeError(f"Part count mismatch for '{ep_name}': expected {expected_parts}, found {len(parts)}")

    expected_sha256 = str(meta.get("sha256") or "").strip().lower()
    if not expected_sha256:
        raise RuntimeError(f"Episode '{ep_name}' meta.json missing 'sha256'")

    dup_sha = find_duplicate_episode(existing_episodes, ep_name, expected_sha256)
    if dup_sha:
        print(
            f"[DEDUP] Skipping '{ep_name}': sha256={expected_sha256} already published "
            f"as '{dup_sha.get('episode')}' (post_id={dup_sha.get('post_id')})."
        )
        if not args.dry_run:
            try:
                drive_delete_folder(session, drive_auth, folder["id"])
                print(f"[DRIVE] Auto-cleaned duplicate folder '{ep_name}' ({folder['id']})")
            except Exception as exc:
                print(f"[DRIVE WARN] Could not delete duplicate folder '{ep_name}' ({folder['id']}): {exc}")
        payload = {
            "status": "duplicate_skipped",
            "episode": ep_name,
            "duplicate_of": dup_sha.get("episode"),
            "existing_post_id": dup_sha.get("post_id"),
            "sha256": expected_sha256,
            "timestamp": utc_now_iso(),
        }
        emit_json_result(payload)
        write_step_summary(
            f"### FB GraphicNovel Queue — Duplicate Skipped\n"
            f"- **Episode:** `{ep_name}` matches `{dup_sha.get('episode')}` (`post_id={dup_sha.get('post_id')}`)"
        )
        return 0

    with tempfile.TemporaryDirectory(prefix="fb_gn_") as tmpdir:
        out_mp4 = Path(tmpdir) / f"{re.sub(r'[^A-Za-z0-9_.-]+', '_', ep_name)}.mp4"
        hasher = hashlib.sha256()
        total_bytes = 0
        with open(out_mp4, "wb") as fh:
            if parts:
                print(f"[MERGE] Downloading & merging {len(parts)} part(s)...")
                for pf in parts:
                    total_bytes += drive_stream_to_file(session, drive_auth, pf["id"], fh, hasher=hasher)
            else:
                print(f"[DOWNLOAD] Streaming single mp4: {single_mp4['name']}")
                total_bytes += drive_stream_to_file(session, drive_auth, single_mp4["id"], fh, hasher=hasher)

        actual_sha256 = hasher.hexdigest().lower()
        if actual_sha256 != expected_sha256:
            raise RuntimeError(f"SHA-256 mismatch for '{ep_name}': expected {expected_sha256}, got {actual_sha256}")
        print(f"[VERIFY] SHA-256 OK ({total_bytes} bytes): {actual_sha256}")

        dup_actual = find_duplicate_episode(existing_episodes, ep_name, actual_sha256)
        if dup_actual:
            print(
                f"[DEDUP] Skipping '{ep_name}': verified sha256={actual_sha256} already published "
                f"as '{dup_actual.get('episode')}' (post_id={dup_actual.get('post_id')})."
            )
            if not args.dry_run:
                try:
                    drive_delete_folder(session, drive_auth, folder["id"])
                    print(f"[DRIVE] Auto-cleaned duplicate folder '{ep_name}' ({folder['id']})")
                except Exception as exc:
                    print(f"[DRIVE WARN] Could not delete duplicate folder '{ep_name}' ({folder['id']}): {exc}")
            payload = {
                "status": "duplicate_skipped",
                "episode": ep_name,
                "duplicate_of": dup_actual.get("episode"),
                "existing_post_id": dup_actual.get("post_id"),
                "sha256": actual_sha256,
                "timestamp": utc_now_iso(),
            }
            emit_json_result(payload)
            write_step_summary(
                f"### FB GraphicNovel Queue — Duplicate Skipped\n"
                f"- **Episode:** `{ep_name}` matches `{dup_actual.get('episode')}` (`post_id={dup_actual.get('post_id')}`)"
            )
            return 0

        if args.dry_run:
            payload = {
                "status": "dry_run_ok",
                "episode": ep_name,
                "channel": ch_key,
                "page_id": page_id,
                "bytes": total_bytes,
                "sha256": actual_sha256,
                "caption": caption,
                "first_comment": first_comment,
                "timestamp": utc_now_iso(),
            }
            emit_json_result(payload)
            write_step_summary(
                f"### FB GraphicNovel Queue — Dry Run OK\n"
                f"- **Episode:** `{ep_name}` -> `{ch_cfg['name']}` (`{page_id}`)\n"
                f"- **Size:** `{total_bytes}` bytes | **SHA-256:** `{actual_sha256}`"
            )
            return 0

        jitter_sec = 0 if args.skip_jitter else random.randint(60, 180)
        if jitter_sec > 0:
            print(f"[JITTER] Sleeping {jitter_sec}s before publishing...")
            time.sleep(jitter_sec)

        cleanup_old_release_assets(max_age_hours=24)
        video_url = upload_mp4_to_release(out_mp4)
        print(f"[UPLOAD] Release asset URL: {video_url}")

        title = str(meta.get("title") or ep_name).strip()
        post_id = publish_reel_via_composio(session, comp_key, page_id, video_url, title, caption)
        print(f"[PUBLISHED] post_id={post_id}")

        now_iso = utc_now_iso()
        comment_paused = account_group in comment_paused_groups
        posted_log_path = get_posted_log_path(account_group, Path("data"))
        append_json_record(
            EPISODES_LOG_PATH,
            {
                "episode": ep_name,
                "channel": ch_key,
                "page_id": page_id,
                "post_id": post_id,
                "comment_id": "",
                "video_url": video_url,
                "article_url": article_url,
                "caption": caption,
                "first_comment": "" if comment_paused else first_comment,
                "sha256": actual_sha256,
                "bytes": total_bytes,
                "published_at": now_iso,
            },
        )
        append_json_record(
            posted_log_path,
            {
                "channel": ch_key,
                "page_id": page_id,
                "post_id": post_id,
                "account_group": account_group,
                "video_url": video_url,
                "article_url": article_url,
                "title": title,
                "first_comment_text": "" if comment_paused else first_comment,
                "has_link": (not comment_paused) and bool(article_url),
                "source": "fb_graphicnovel_queue",
                "posted_at": now_iso,
            },
        )
        print(f"[STATE] Saved post_id={post_id} to {EPISODES_LOG_PATH} and {posted_log_path}")

        comment_id = ""
        comment_error = ""
        if comment_paused:
            print(f"[OPS_RULES] Comments paused for '{account_group}'; skipping first comment for post_id={post_id}.")
        else:
            comment_delay = 30 if args.skip_jitter else random.randint(180, 300)
            print(f"[COMMENT] Waiting {comment_delay}s before posting mandatory first comment...")
            time.sleep(comment_delay)
            try:
                comment_id = post_first_comment(session, comp_key, page_id, post_id, first_comment)
                print(f"[COMMENT] Posted comment_id={comment_id or 'unknown'}")
                if comment_id:
                    update_episode_comment_id(EPISODES_LOG_PATH, post_id, comment_id)
            except Exception as exc:
                comment_error = str(exc)
                print(
                    f"[WARN] First comment failed for post_id={post_id} "
                    f"(non-fatal; Reel published & state recorded): {exc}",
                    file=sys.stderr,
                )

        sync_graphicnovel_to_ig_source_queue(session, out_mp4, meta, ep_name, title)

        drive_delete_folder(session, drive_auth, folder["id"])
        print(f"[DRIVE] Deleted episode folder '{ep_name}' ({folder['id']})")

        payload = {
            "status": "published",
            "episode": ep_name,
            "channel": ch_key,
            "page_id": page_id,
            "post_id": post_id,
            "comment_id": comment_id,
            "comment_paused": comment_paused,
            "comment_error": comment_error or None,
            "video_url": video_url,
            "drive_deleted": True,
            "jitter_seconds": jitter_sec,
            "timestamp": now_iso,
        }
        emit_json_result(payload)
        write_step_summary(
            f"### FB GraphicNovel Queue — Published\n"
            f"- **Episode:** `{ep_name}` -> **{ch_cfg['name']}** (`{page_id}`)\n"
            f"- **Post ID:** `{post_id}` | **Comment ID:** `{comment_id or ('paused' if comment_paused else 'failed' if comment_error else 'posted')}`\n"
            f"- **Drive Deleted:** `True`"
        )
        return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        err_payload = {
            "status": "failed",
            "error_message": str(exc),
            "traceback": traceback.format_exc(),
            "timestamp": utc_now_iso(),
        }
        emit_json_result(err_payload)
        write_step_summary(f"### FB GraphicNovel Queue — Failed\n- **Error:** `{exc}`")
        sys.exit(1)
