#!/usr/bin/env python3
"""Dynamic Google Drive BGM_Library selector for MWN Reels Studio.

Lists `mwn_yt_bgm_*.mp3` files in the configured Drive folder, activates only
when at least `GDRIVE_BGM_MIN_TRACKS` (default 6) tracks are available so a
6-channel run never shares a track, and downloads only the 1 selected track
per channel with LRU anti-repeat rotation based on `data/posted_reels.json`.
"""

from __future__ import annotations

import base64
import json
import os
import re
import zlib
from pathlib import Path
from typing import Any

import requests

GDRIVE_FILES_URL = "https://www.googleapis.com/drive/v3/files"
GDRIVE_ABOUT_URL = "https://www.googleapis.com/drive/v3/about"
OAUTH_TOKEN_URL = "https://oauth2.googleapis.com/token"

MIN_DRIVE_BGM_TRACKS = int(os.environ.get("GDRIVE_BGM_MIN_TRACKS", "6") or "6")
DRIVE_BGM_NAME_RE = re.compile(r"^mwn_yt_bgm_.*\.mp3$", re.IGNORECASE)

DRIVE_BGM_SUFFIX_MOODS: dict[str, tuple[str, ...]] = {
    "_severe_weather.mp3": ("tension_weather",),
    "_grid_readiness.mp3": ("tension_weather", "investigative"),
    "_breaking_policy.mp3": ("breaking_news", "investigative"),
    "_tech_economy.mp3": ("tech_economy",),
    "_shorts_hook.mp3": ("general_briefing", "breaking_news"),
}


def classify_drive_bgm_moods(filename: str) -> tuple[str, ...]:
    low = (filename or "").strip().lower()
    for suffix, moods in DRIVE_BGM_SUFFIX_MOODS.items():
        if low.endswith(suffix):
            return moods
    return ("general_briefing",)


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
        raise RuntimeError("Missing Google Drive OAuth2 credentials")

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
        raise RuntimeError(f"Google OAuth2 token refresh failed ({resp.status_code}): {resp.text[:300]}")
    tok = str(resp.json().get("access_token") or "").strip()
    if not tok:
        raise RuntimeError("Google OAuth2 response missing access_token")
    return tok


def verify_drive_email(session: requests.Session, access_token: str) -> str:
    expected = os.environ.get("GDRIVE_EXPECTED_EMAIL", "").strip()
    if not expected:
        return ""
    resp = session.get(
        GDRIVE_ABOUT_URL,
        params={"fields": "user(emailAddress)"},
        headers={"Authorization": f"Bearer {access_token}"},
        timeout=30,
    )
    if resp.status_code != 200:
        raise RuntimeError(f"Drive about.get failed ({resp.status_code}): {resp.text[:300]}")
    email = str(((resp.json().get("user") or {}).get("emailAddress")) or "").strip()
    if email.lower() != expected.lower():
        raise RuntimeError(f"Drive account mismatch: expected {expected}, got {email}")
    return email


def _drive_list_files(session: requests.Session, access_token: str, q: str) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    page_token: str | None = None
    headers = {"Authorization": f"Bearer {access_token}"}
    while True:
        params: dict[str, Any] = {
            "q": q,
            "fields": "nextPageToken,files(id,name,mimeType,size)",
            "pageSize": 1000,
            "supportsAllDrives": "true",
            "includeItemsFromAllDrives": "true",
        }
        if page_token:
            params["pageToken"] = page_token
        resp = session.get(GDRIVE_FILES_URL, params=params, headers=headers, timeout=30)
        if resp.status_code != 200:
            raise RuntimeError(f"Drive files.list failed ({resp.status_code}): {resp.text[:300]}")
        data = resp.json()
        items.extend(data.get("files") or [])
        page_token = data.get("nextPageToken")
        if not page_token:
            break
    return items


def resolve_bgm_folder_id(session: requests.Session, access_token: str) -> str:
    folder_id = os.environ.get("GDRIVE_BGM_FOLDER_ID", "").strip()
    if folder_id:
        return folder_id
    folder_name = os.environ.get("GDRIVE_BGM_FOLDER_NAME", "BGM_Library").strip() or "BGM_Library"
    safe_name = folder_name.replace("'", "\\'")
    q = f"name = '{safe_name}' and mimeType = 'application/vnd.google-apps.folder' and trashed = false"
    matches = _drive_list_files(session, access_token, q)
    if not matches:
        raise RuntimeError(f"Google Drive folder '{folder_name}' not found")
    return str(matches[0]["id"])


def list_drive_bgm_tracks(session: requests.Session, access_token: str, folder_id: str) -> list[dict[str, Any]]:
    q = f"'{folder_id}' in parents and trashed = false"
    raw_files = _drive_list_files(session, access_token, q)
    tracks: list[dict[str, Any]] = []
    for item in raw_files:
        if item.get("mimeType") == "application/vnd.google-apps.folder":
            continue
        name = str(item.get("name") or "").strip()
        if not DRIVE_BGM_NAME_RE.match(name):
            continue
        tracks.append({
            "id": str(item["id"]),
            "name": name,
            "size": int(item.get("size") or 0),
            "moods": classify_drive_bgm_moods(name),
        })
    tracks.sort(key=lambda t: t["name"].lower())
    return tracks


def download_drive_bgm_track(session: requests.Session, access_token: str, file_id: str, dest_path: Path) -> Path:
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = dest_path.with_suffix(".mp3.part")
    url = f"{GDRIVE_FILES_URL}/{file_id}"
    headers = {"Authorization": f"Bearer {access_token}"}
    with session.get(
        url,
        params={"alt": "media", "supportsAllDrives": "true"},
        headers=headers,
        stream=True,
        timeout=60,
    ) as resp:
        if resp.status_code != 200:
            raise RuntimeError(f"Drive download failed ({resp.status_code}): {resp.text[:300]}")
        with open(tmp_path, "wb") as f:
            for chunk in resp.iter_content(chunk_size=1024 * 1024):
                if chunk:
                    f.write(chunk)
    if not tmp_path.exists() or tmp_path.stat().st_size < 50_000:
        tmp_path.unlink(missing_ok=True)
        raise RuntimeError(f"Downloaded BGM file too small or missing: {dest_path.name}")
    tmp_path.replace(dest_path)
    return dest_path


def pick_drive_bgm_track(
    tracks: list[dict[str, Any]],
    mood: str,
    channel_key: str,
    posted_history: list[dict[str, Any]],
    used_this_run: set[str],
    variation_seed: str = "",
    min_tracks: int = MIN_DRIVE_BGM_TRACKS,
) -> dict[str, Any] | None:
    if len(tracks) < min_tracks:
        return None
    available = [t for t in tracks if t["name"] not in used_this_run]
    if not available:
        return None

    matched = [t for t in available if mood in t["moods"]]
    candidates = matched if matched else available

    last_global: dict[str, int] = {}
    last_channel: dict[str, int] = {}
    use_count: dict[str, int] = {}
    ck = (channel_key or "").strip().lower()
    for idx, item in enumerate(posted_history or []):
        fname = str(item.get("bgm_file") or "").strip()
        if not fname:
            continue
        last_global[fname] = idx
        use_count[fname] = use_count.get(fname, 0) + 1
        if str(item.get("channel") or "").strip().lower() == ck:
            last_channel[fname] = idx

    def _sort_key(track: dict[str, Any]) -> tuple[int, int, int, int]:
        name = track["name"]
        tie = zlib.crc32(f"{variation_seed}:{name}".encode("utf-8")) & 0xFFFFFFFF
        return (
            last_global.get(name, -1),
            last_channel.get(name, -1),
            use_count.get(name, 0),
            tie,
        )

    candidates.sort(key=_sort_key)
    return candidates[0]


class DriveBGMResolver:
    def __init__(
        self,
        *,
        active: bool,
        session: requests.Session | None = None,
        access_token: str = "",
        tracks: list[dict[str, Any]] | None = None,
        min_tracks: int = MIN_DRIVE_BGM_TRACKS,
    ) -> None:
        self.active = active
        self.session = session
        self.access_token = access_token
        self.tracks = tracks or []
        self.min_tracks = min_tracks
        self.used_this_run: set[str] = set()

    @classmethod
    def inactive(cls, reason: str = "") -> "DriveBGMResolver":
        if reason:
            print(f"[BGM DRIVE] Inactive ({reason}) -> using local assets/bgm")
        return cls(active=False)

    @classmethod
    def from_env(cls, min_tracks: int | None = None) -> "DriveBGMResolver":
        threshold = min_tracks if min_tracks is not None else MIN_DRIVE_BGM_TRACKS
        has_oauth = bool(
            os.environ.get("GDRIVE_TOKEN_JSON", "").strip()
            or os.environ.get("GDRIVE_REFRESH_TOKEN", "").strip()
        )
        if not has_oauth:
            print("[BGM DRIVE] Fallback to local assets/bgm (no GDrive OAuth env configured)")
            return cls(active=False, min_tracks=threshold)

        session = requests.Session()
        try:
            access_token = get_gdrive_access_token(session)
            verify_drive_email(session, access_token)
            folder_id = resolve_bgm_folder_id(session, access_token)
            tracks = list_drive_bgm_tracks(session, access_token, folder_id)
        except Exception as exc:
            print(f"[BGM DRIVE] Fallback to local assets/bgm (Drive init failed: {exc})")
            return cls(active=False, min_tracks=threshold)

        if len(tracks) < threshold:
            print(
                f"[BGM DRIVE] Found {len(tracks)}/{threshold} mwn_yt_bgm_*.mp3 in BGM_Library "
                "-> fallback to local assets/bgm"
            )
            return cls(active=False, tracks=tracks, min_tracks=threshold)

        print(f"[BGM DRIVE] Active with {len(tracks)} tracks from BGM_Library (>= {threshold} threshold)")
        return cls(
            active=True,
            session=session,
            access_token=access_token,
            tracks=tracks,
            min_tracks=threshold,
        )

    def resolve_for_channel(
        self,
        channel_key: str,
        seed_text: str,
        variation_seed: str,
        posted_history: list[dict[str, Any]],
        out_dir: Path,
        mood: str,
    ) -> tuple[Path | None, str]:
        if not self.active or self.session is None or not self.access_token:
            return None, "local"
        chosen = pick_drive_bgm_track(
            self.tracks,
            mood=mood,
            channel_key=channel_key,
            posted_history=posted_history,
            used_this_run=self.used_this_run,
            variation_seed=variation_seed or f"{channel_key}:{seed_text}",
            min_tracks=self.min_tracks,
        )
        if not chosen:
            return None, "local"

        dest_path = out_dir / chosen["name"]
        try:
            download_drive_bgm_track(self.session, self.access_token, chosen["id"], dest_path)
        except Exception as exc:
            print(f"[BGM DRIVE] Download failed for {chosen['name']} ({exc}) -> fallback to local assets/bgm")
            return None, "local"

        self.used_this_run.add(chosen["name"])
        return dest_path, "gdrive"
