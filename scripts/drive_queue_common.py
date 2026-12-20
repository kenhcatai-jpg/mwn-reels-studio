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
import tempfile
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
    timeout: int = 120,
    retries: int = 1,
    retry_backoff_sec: float = 5.0,
) -> dict[str, Any]:
    payload = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": tool_name, "arguments": arguments},
    }
    max_attempts = max(1, int(retries))
    resp: requests.Response | None = None
    for attempt in range(1, max_attempts + 1):
        delay = max(0.0, float(retry_backoff_sec)) * attempt
        try:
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
        except (requests.exceptions.Timeout, requests.exceptions.ConnectionError) as exc:
            if attempt < max_attempts:
                print(
                    f"[COMPOSIO RETRY] {tool_name} transient error "
                    f"(attempt {attempt}/{max_attempts}): {exc}; retrying in {delay:.1f}s..."
                )
                if delay > 0:
                    time.sleep(delay)
                continue
            raise
        if resp.status_code in (429, 500, 502, 503, 504) and attempt < max_attempts:
            print(
                f"[COMPOSIO RETRY] {tool_name} HTTP {resp.status_code} "
                f"(attempt {attempt}/{max_attempts}); retrying in {delay:.1f}s..."
            )
            if delay > 0:
                time.sleep(delay)
            continue
        break
    assert resp is not None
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
            retries=3,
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
                retries=3,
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
    ignored_names: set[str] | None = None,
) -> tuple[list[tuple[dict[str, Any], list[dict[str, Any]]]], list[str]]:
    children = drive_list_files(
        session,
        drive_auth,
        q=f"'{queue_folder_id}' in parents and trashed = false",
        order_by="createdTime asc",
    )
    ignored_lower = {
        name.lower() for name in (ignored_names if ignored_names is not None else IGNORED_QUEUE_NAMES)
    }
    subfolders = [
        item for item in children
        if item.get("name", "").lower() not in ignored_lower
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
        timeout=180,
        retries=3,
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
        for attempt in (1, 2):
            try:
                s3url = _composio_drive_download_url(session, drive_auth["comp_key"], file_id)
                resp = session.get(s3url, timeout=120)
            except (requests.exceptions.Timeout, requests.exceptions.ConnectionError) as exc:
                if attempt < 2:
                    print(f"[DRIVE RETRY] S3 download transient error for {file_id}: {exc}; retrying in 3.0s...")
                    time.sleep(3.0)
                    continue
                raise
            if resp.status_code in (429, 500, 502, 503, 504) and attempt < 2:
                print(f"[DRIVE RETRY] S3 download HTTP {resp.status_code} for {file_id}; retrying in 3.0s...")
                time.sleep(3.0)
                continue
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


def _transient_stream_exceptions() -> tuple[type[BaseException], ...]:
    exc_mod = getattr(requests, "exceptions", None)
    if exc_mod is None:
        return ()
    classes: list[type[BaseException]] = []
    for name in ("ReadTimeout", "ConnectTimeout", "ChunkedEncodingError", "ConnectionError"):
        cls = getattr(exc_mod, name, None)
        if isinstance(cls, type) and issubclass(cls, BaseException):
            classes.append(cls)
    return tuple(classes)


def drive_stream_to_file(
    session: requests.Session,
    drive_auth: dict[str, str],
    file_id: str,
    out_file,
    hasher: hashlib._Hash | None = None,
    *,
    retries: int = 3,
    retry_backoffs: tuple[float, ...] = (5.0, 12.0),
) -> int:
    max_attempts = max(1, int(retries))
    transient_excs = _transient_stream_exceptions()

    for attempt in range(1, max_attempts + 1):
        delay = (
            float(retry_backoffs[min(attempt - 1, len(retry_backoffs) - 1)])
            if retry_backoffs
            else 0.0
        )
        with tempfile.TemporaryDirectory(prefix="gdrive_stream_") as tmpdir:
            part_path = Path(tmpdir) / f"attempt_{attempt}.part"
            try:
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
                    if 500 <= resp.status_code < 600 and attempt < max_attempts:
                        print(
                            f"[DRIVE STREAM RETRY] HTTP {resp.status_code} for {file_id} "
                            f"(attempt {attempt}/{max_attempts}); retrying in {delay:.1f}s..."
                        )
                        if delay > 0:
                            time.sleep(delay)
                        continue
                    if resp.status_code != 200:
                        try:
                            err_body = resp.text[:300]
                        except Exception:
                            err_body = ""
                        raise RuntimeError(f"Drive stream download failed ({resp.status_code}): {err_body}")

                    with part_path.open("wb") as part_f:
                        for chunk in resp.iter_content(chunk_size=DRIVE_CHUNK_SIZE):
                            if chunk:
                                part_f.write(chunk)
            except transient_excs as exc:
                if attempt < max_attempts:
                    print(
                        f"[DRIVE STREAM RETRY] Transient error for {file_id} "
                        f"(attempt {attempt}/{max_attempts}): {exc}; retrying in {delay:.1f}s..."
                    )
                    if delay > 0:
                        time.sleep(delay)
                    continue
                raise

            total = 0
            with part_path.open("rb") as part_f:
                while True:
                    chunk = part_f.read(DRIVE_CHUNK_SIZE)
                    if not chunk:
                        break
                    out_file.write(chunk)
                    if hasher is not None:
                        hasher.update(chunk)
                    total += len(chunk)
            return total

    raise RuntimeError(f"Drive stream download failed after {max_attempts} attempts for {file_id}")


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


def select_ig_thumbnail_file(files: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Select dedicated Instagram cover image (thumbnail_ig.*) from Drive episode files."""
    candidates = [
        f for f in files
        if f.get("mimeType") != "application/vnd.google-apps.folder"
    ]
    patterns = [
        lambda n: n == "thumbnail_ig.jpg" or n.endswith("_thumbnail_ig.jpg"),
        lambda n: n == "thumbnail_ig.jpeg" or n.endswith("_thumbnail_ig.jpeg"),
        lambda n: n == "thumbnail_ig.png" or n.endswith("_thumbnail_ig.png"),
    ]
    for pred in patterns:
        for f in candidates:
            if pred((f.get("name") or "").lower()):
                return f
    return None


def resolve_platform_thumbnails(files: list[dict[str, Any]]) -> dict[str, Any]:
    """Resolve platform-specific cover files: IG prefers thumbnail_ig.*, FB/YT use thumbnail.*."""
    default_thumb = select_thumbnail_file(files)
    ig_dedicated = select_ig_thumbnail_file(files)
    if ig_dedicated:
        ig_thumb_file = ig_dedicated
        ig_source = "dedicated"
        ig_thumbnail_used = str(ig_dedicated.get("name") or "thumbnail_ig.jpg")
    elif default_thumb:
        ig_thumb_file = default_thumb
        ig_source = "fallback"
        ig_thumbnail_used = str(default_thumb.get("name") or "thumbnail.jpg")
    else:
        ig_thumb_file = None
        ig_source = "none"
        ig_thumbnail_used = None
    return {
        "fb_thumb_file": default_thumb,
        "yt_thumb_file": default_thumb,
        "ig_thumb_file": ig_thumb_file,
        "ig_source": ig_source,
        "ig_thumbnail_used": ig_thumbnail_used,
    }


from utm_utils import build_fb_utm_url, ensure_utm, normalize_utm_slug


def extract_first_url(text: str) -> str:
    m = URL_RE.search(text or "")
    return re.sub(r"[.,!?;:]+$", "", m.group(0)) if m else ""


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


def _normalize_match_text(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (text or "").lower()).strip()


def _find_recent_fb_reel(
    session: requests.Session,
    page_token: str,
    page_id: str,
    title: str,
    caption: str,
    max_age_sec: int = 900,
) -> str:
    """Check recent Page Reels to recover post_id if Composio timed out after Meta published."""
    try:
        resp = session.get(
            f"https://graph.facebook.com/v22.0/{page_id}/video_reels",
            params={"fields": "id,description,created_time", "limit": 5, "access_token": page_token},
            timeout=30,
        )
        if resp.status_code != 200:
            return ""
        items = (resp.json() or {}).get("data") or []
        now_ts = time.time()
        cap_norm = _normalize_match_text(caption)[:50]
        title_norm = _normalize_match_text(title)
        for item in items:
            if not isinstance(item, dict) or not item.get("id"):
                continue
            raw_ct = str(item.get("created_time") or "").strip()
            if raw_ct:
                try:
                    ct_iso = raw_ct.replace("Z", "+00:00")
                    if len(ct_iso) >= 5 and ct_iso[-5] in ("+", "-") and ct_iso[-3] != ":":
                        ct_iso = f"{ct_iso[:-2]}:{ct_iso[-2:]}"
                    ct_ts = datetime.fromisoformat(ct_iso).astimezone(timezone.utc).timestamp()
                    if (now_ts - ct_ts) > max_age_sec:
                        continue
                except Exception:
                    pass
            desc_norm = _normalize_match_text(str(item.get("description") or ""))
            if (len(cap_norm) >= 20 and cap_norm in desc_norm) or (len(title_norm) >= 15 and title_norm in desc_norm):
                return str(item["id"])
    except Exception:
        return ""
    return ""


def publish_reel_via_graph_api(
    session: requests.Session,
    page_token: str,
    page_id: str,
    video_url: str,
    title: str,
    caption: str,
    mp4_path: Path | None = None,
    attempts: int = 2,
) -> str:
    """Publish a Facebook Page Reel directly via Meta Graph API v22.0 3-step upload."""
    clean_caption = str(caption or "").strip()
    if not clean_caption:
        raise ValueError("Refusing to publish Facebook Reel via Graph API with empty description/caption")
    last_exc: Exception | None = None
    for attempt in range(1, max(1, attempts) + 1):
        try:
            start_resp = session.post(
                f"https://graph.facebook.com/v22.0/{page_id}/video_reels",
                data={"upload_phase": "start", "access_token": page_token},
                timeout=60,
            )
            if not (200 <= start_resp.status_code < 300):
                raise RuntimeError(f"Graph video_reels start HTTP {start_resp.status_code}: {start_resp.text[:400]}")
            start_data = start_resp.json()
            video_id = str(start_data.get("video_id") or "").strip()
            if not video_id:
                raise RuntimeError(f"Graph video_reels start missing video_id: {start_resp.text[:400]}")
            upload_url = str(start_data.get("upload_url") or f"https://rupload.facebook.com/video-upload/v22.0/{video_id}").strip()

            if mp4_path is not None and mp4_path.exists():
                file_size = mp4_path.stat().st_size
                with open(mp4_path, "rb") as fh:
                    up_resp = session.post(
                        upload_url,
                        headers={
                            "Authorization": f"OAuth {page_token}",
                            "offset": "0",
                            "file_size": str(file_size),
                            "Content-Type": "application/octet-stream",
                        },
                        data=fh,
                        timeout=300,
                    )
            else:
                up_resp = session.post(
                    upload_url,
                    headers={
                        "Authorization": f"OAuth {page_token}",
                        "file_url": video_url,
                    },
                    timeout=300,
                )
            if not (200 <= up_resp.status_code < 300):
                raise RuntimeError(f"Graph video_reels upload HTTP {up_resp.status_code}: {up_resp.text[:400]}")
            try:
                up_json = up_resp.json()
                if isinstance(up_json, dict) and up_json.get("success") is False:
                    raise RuntimeError(f"Graph video_reels upload returned success=false: {up_resp.text[:400]}")
            except ValueError:
                pass

            finish_resp = session.post(
                f"https://graph.facebook.com/v22.0/{page_id}/video_reels",
                data={
                    "access_token": page_token,
                    "video_id": video_id,
                    "upload_phase": "finish",
                    "video_state": "PUBLISHED",
                    "title": (title or "MWN Reel")[:255],
                    "description": clean_caption,
                },
                timeout=120,
            )
            if not (200 <= finish_resp.status_code < 300):
                raise RuntimeError(f"Graph video_reels finish HTTP {finish_resp.status_code}: {finish_resp.text[:400]}")
            return video_id
        except Exception as exc:
            last_exc = exc
            if attempt < attempts:
                print(f"[FB WARN] Graph API Reel attempt {attempt}/{attempts} failed ({exc}); retrying in 10s...")
                time.sleep(10)
    raise RuntimeError(f"Graph API Reel publish failed after {attempts} attempts: {last_exc}")


def publish_reel_via_composio(
    session: requests.Session,
    comp_key: str,
    page_id: str,
    video_url: str,
    title: str,
    caption: str,
    mp4_path: Path | None = None,
) -> str:
    clean_caption = str(caption or "").strip()
    if not clean_caption:
        raise ValueError("Refusing to publish Facebook Reel with empty description/caption")
    try:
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
                            "description": clean_caption,
                            "video_state": "PUBLISHED",
                        },
                    }
                ]
            },
            timeout=300,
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
    except Exception as exc:
        print(f"[FB WARN] Composio FACEBOOK_PUBLISH_PAGE_REEL failed ({exc}); checking page for silent publish before Graph API fallback...")
        page_token = get_fb_page_access_token(session, comp_key, page_id)
        if not page_token:
            raise
        existing_id = _find_recent_fb_reel(session, page_token, page_id, title, caption)
        if existing_id:
            print(f"[FB RECOVERED] Found silently published Reel post_id={existing_id}")
            return existing_id
        return publish_reel_via_graph_api(
            session,
            page_token,
            page_id,
            video_url,
            title,
            clean_caption,
            mp4_path=mp4_path,
        )


def get_fb_page_access_token(
    session: requests.Session,
    comp_key: str,
    page_id: str,
) -> str:
    """Resolve Page Access Token for page_id via Composio Facebook connection."""
    try:
        acc_resp = composio_mcp_call(
            session,
            comp_key,
            "COMPOSIO_PROXY_EXECUTE",
            {
                "toolkit_slug": "facebook",
                "method": "GET",
                "endpoint": "https://graph.facebook.com/v22.0/me/accounts?fields=id,name,access_token",
            },
            retries=2,
        )
        pdata = (acc_resp.get("data") or {}).get("data") or acc_resp.get("data") or {}
        if isinstance(pdata, dict):
            rows = pdata.get("data") or []
        elif isinstance(pdata, list):
            rows = pdata
        else:
            rows = []
        for row in rows:
            if isinstance(row, dict) and str(row.get("id") or "").strip() == str(page_id).strip():
                tok = str(row.get("access_token") or "").strip()
                if tok:
                    return tok
    except Exception:
        pass

    try:
        pages_res = composio_mcp_call(
            session,
            comp_key,
            "COMPOSIO_MULTI_EXECUTE_TOOL",
            {"tools": [{"tool_slug": "FACEBOOK_LIST_MANAGED_PAGES", "arguments": {"fields": "id,name,access_token", "limit": 100}}]},
            retries=2,
        )
        raw_pages = (((pages_res.get("data") or {}).get("results") or [{}])[0].get("response") or {}).get("data") or {}
        rows = raw_pages.get("data") or [] if isinstance(raw_pages, dict) else (raw_pages if isinstance(raw_pages, list) else [])
        for row in rows:
            if isinstance(row, dict) and str(row.get("id") or "").strip() == str(page_id).strip():
                tok = str(row.get("access_token") or "").strip()
                if tok:
                    return tok
    except Exception:
        pass
    return ""


def upload_fb_reel_thumbnail(
    session: requests.Session,
    comp_key: str,
    page_id: str,
    post_id: str,
    thumb_path: Path,
    thumb_mime: str = "image/jpeg",
) -> dict[str, Any]:
    """Attempt to set a custom thumbnail on a Facebook Reel via Graph API."""
    thumb_bytes = thumb_path.read_bytes()
    attempts: list[dict[str, Any]] = []

    try:
        page_token = get_fb_page_access_token(session, comp_key, page_id)
        if page_token:
            resp = session.post(
                f"https://graph.facebook.com/v22.0/{post_id}/thumbnails",
                data={"is_preferred": "true", "access_token": page_token},
                files={"source": (thumb_path.name, thumb_bytes, thumb_mime)},
                timeout=60,
            )
            if 200 <= resp.status_code < 300:
                return {"ok": True, "method": "graph_multipart", "status": resp.status_code, "detail": resp.text[:400]}
            attempts.append({"method": "graph_multipart", "status": resp.status_code, "detail": resp.text[:500]})
        else:
            attempts.append({"method": "graph_multipart", "detail": "page_access_token not returned by /me/accounts"})
    except Exception as exc:
        attempts.append({"method": "graph_multipart", "detail": str(exc)[:400]})

    try:
        proxy_resp = composio_mcp_call(
            session,
            comp_key,
            "COMPOSIO_PROXY_EXECUTE",
            {
                "toolkit_slug": "facebook",
                "method": "POST",
                "endpoint": f"https://graph.facebook.com/v22.0/{post_id}/thumbnails",
                "parameters": [{"name": "is_preferred", "type": "query", "value": "true"}],
            },
        )
        p_status = (proxy_resp.get("data") or {}).get("status")
        if isinstance(p_status, int) and 200 <= p_status < 300:
            return {"ok": True, "method": "composio_proxy", "status": p_status, "detail": json.dumps(proxy_resp, ensure_ascii=False)[:400]}
        attempts.append({"method": "composio_proxy", "status": p_status, "detail": json.dumps(proxy_resp, ensure_ascii=False)[:500]})
    except Exception as exc:
        attempts.append({"method": "composio_proxy", "detail": str(exc)[:400]})

    return {"ok": False, "attempts": attempts}


def _resolve_fb_target_object_id(
    session: requests.Session,
    comp_key: str,
    page_id: str,
    post_id: str,
) -> str:
    target_obj_id = post_id
    try:
        gp = composio_mcp_call(
            session,
            comp_key,
            "COMPOSIO_MULTI_EXECUTE_TOOL",
            {"tools": [{"tool_slug": "FACEBOOK_GET_PAGE_POSTS", "arguments": {"page_id": page_id, "limit": 5}}]},
            retries=2,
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
    return target_obj_id


def post_first_comment(
    session: requests.Session,
    comp_key: str,
    page_id: str,
    post_id: str,
    message: str,
) -> str:
    target_obj_id = _resolve_fb_target_object_id(session, comp_key, page_id, post_id)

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


def post_first_comment_verified(
    session: requests.Session,
    comp_key: str,
    page_id: str,
    post_id: str,
    message: str,
    required_substring: str = "",
) -> str:
    """Post Facebook Comment #1 as the Page, fallback to direct Graph API if needed, and verify."""
    cid = ""
    try:
        cid = post_first_comment(session, comp_key, page_id, post_id, message)
    except Exception as exc:
        print(f"[WARN] Composio FACEBOOK_CREATE_COMMENT failed, trying Graph API fallback: {exc}")

    page_token = get_fb_page_access_token(session, comp_key, page_id)
    if not cid:
        if not page_token:
            raise RuntimeError(f"Facebook Comment #1 failed on post_id={post_id}: empty comment_id and no Page Access Token.")
        target_obj_id = _resolve_fb_target_object_id(session, comp_key, page_id, post_id)
        candidates = [target_obj_id] if target_obj_id == post_id else [target_obj_id, post_id]
        last_err = ""
        for obj_id in candidates:
            resp = session.post(
                f"https://graph.facebook.com/v22.0/{obj_id}/comments",
                data={"message": message, "access_token": page_token},
                timeout=30,
            )
            if resp.status_code == 200:
                cid = str(resp.json().get("id") or "").strip()
                if cid:
                    break
            last_err = f"HTTP {resp.status_code}: {resp.text[:400]}"
        if not cid:
            raise RuntimeError(f"Facebook Comment #1 failed on post_id={post_id}: {last_err}")

    if page_token and required_substring:
        verify_resp = session.get(
            f"https://graph.facebook.com/v22.0/{cid}",
            params={"fields": "id,message", "access_token": page_token},
            timeout=30,
        )
        if verify_resp.status_code != 200:
            raise RuntimeError(
                f"Facebook Comment #1 verification failed for comment_id={cid} "
                f"({verify_resp.status_code}): {verify_resp.text[:300]}"
            )
        verified_msg = str(verify_resp.json().get("message") or "")
        if required_substring not in verified_msg:
            raise RuntimeError(
                f"Verified Facebook Comment #1 ({cid}) missing required link '{required_substring}': {verified_msg[:300]}"
            )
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


def upsert_posted_reel_record(path: Path, record: dict[str, Any], max_items: int = 1000) -> None:
    """Insert or update a posted reel record keyed by (channel, post_id) to avoid duplicates on retry."""
    path.parent.mkdir(parents=True, exist_ok=True)
    items: list[dict[str, Any]] = []
    if path.exists():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(loaded, list):
                items = [x for x in loaded if isinstance(x, dict)]
        except Exception:
            items = []
    post_id = str(record.get("post_id") or "").strip()
    channel = str(record.get("channel") or "").strip()
    idx = next(
        (
            i for i, it in enumerate(items)
            if post_id and str(it.get("post_id") or "").strip() == post_id
            and (not channel or str(it.get("channel") or "").strip() == channel)
        ),
        None,
    )
    if idx is not None:
        merged = dict(items[idx])
        for k, v in record.items():
            if v is not None:
                merged[k] = v
        items[idx] = merged
    else:
        items.append(record)
    if len(items) > max_items:
        items = items[-max_items:]
    path.write_text(json.dumps(items, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
