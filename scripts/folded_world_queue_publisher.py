#!/usr/bin/env python3
"""
Dual-Platform Queue Publisher for Folded World (Google Drive FoldedWorld_Queue ->
Facebook Reels [fw / acc2 / COMPOSIO_API_KEY_ACC2] + YouTube Shorts [@FoldedWorldv1]).

Features:
- Pre-flight verification of Google Drive, Facebook Folded World page_id (acc2), and
  YouTube channel_id == UCNnfExCxLPsuV4cZ_C5Emog (via YOUTUBE_REFRESH_TOKEN_FW).
- FIFO scan of FoldedWorld_Queue subfolders containing _READY.txt.
- Binary merge of *.part001, *.part002... (or single .mp4) with strict SHA-256 &
  total_bytes verification against manifest.json (fallback metadata.json / meta.json).
- Idempotent dual-platform publishing with state persisted in data/folded_world_episodes.json
  and data/posted_reels_acc2.json.
- Deletes Drive episode subfolder when Facebook succeeds and YouTube either succeeds or is
  skipped due to daily cap (yt_skipped_cap=True for --platform both).
"""

from __future__ import annotations

import argparse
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
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import requests

sys.path.insert(0, str(Path(__file__).resolve().parent))
from composio_auth import (  # noqa: E402
    get_posted_log_path,
    resolve_composio_key,
    resolve_live_page_id,
)
from drive_queue_common import (  # noqa: E402
    append_json_record,
    check_url_http_200,
    cleanup_old_release_assets,
    composio_mcp_call,
    build_fb_utm_url,
    drive_delete_folder,
    drive_download_bytes,
    drive_list_files,
    drive_stream_to_file,
    ensure_utm,
    extract_first_url,
    find_queue_folder_id,
    get_gdrive_client,
    post_first_comment,
    publish_reel_via_composio,
    resolve_platform_thumbnails,
    sanitize_caption,
    scan_ready_episodes,
    select_ig_thumbnail_file,
    select_thumbnail_file,
    sort_part_files,
    upload_fb_reel_thumbnail,
    upload_mp4_to_release,
    utc_now_iso,
    verify_drive_account,
    write_step_summary,
)
from followup_comment2 import is_channel_in_nolink_warmup  # noqa: E402
from ops_rules import (  # noqa: E402
    get_comment_paused_account_groups,
    get_fw_youtube_shorts_pacing,
    get_paused_account_groups,
    is_fb_disabled,
    load_ops_rules,
)
from youtube_queue_publisher import (  # noqa: E402
    MAX_THUMBNAIL_BYTES,
    post_youtube_first_comment,
    upload_youtube_thumbnail_resumable,
    upload_youtube_thumbnail_verified,
    upload_youtube_video_resumable,
    wait_for_youtube_video_processed,
)

DEFAULT_QUEUE_FOLDER_ID = "1Q0Bdk3myxe9DgOc2H-gR86SMsfuEGHxg"
EXPECTED_YT_CHANNEL_ID = "UCNnfExCxLPsuV4cZ_C5Emog"
EPISODES_LOG_PATH = Path("data/folded_world_episodes.json")
YOUTUBE_METRICS_PATH = Path("data/youtube_metrics.json")
IG_COVERS_DIR = Path("data/ig_covers")
IG_MAX_COVER_BYTES = 8 * 1024 * 1024  # 8 MB Instagram cover limit
REPO_SLUG = "kenhcatai-jpg/mwn-reels-studio"
URL_RE = re.compile(r"https?://[^\s]+", re.IGNORECASE)
MWNWIRE_DOMAIN_RE = re.compile(r"\b(?:www\.)?mwnwire\.live(?:/[^\s)]*)?", re.IGNORECASE)
RAW_FW_EPISODE_TITLE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}_FW_")
YT_TITLE_MAX_CHARS = 65
FB_CAPTION_MIN_CHARS = 20
YOUTUBE_OAUTH_TOKEN_URL = "https://oauth2.googleapis.com/token"
VN_TZ = timezone(timedelta(hours=7))
DEFAULT_FW_SLOTS_VN = ("00:30", "06:30", "20:00")


def ensure_jpeg_bytes(raw_bytes: bytes, src_filename: str) -> bytes:
    """Return JPEG bytes directly if already JPEG, otherwise convert via ffmpeg."""
    if raw_bytes.startswith(b"\xff\xd8\xff"):
        return raw_bytes
    with tempfile.TemporaryDirectory(prefix="fw_ig_jpg_") as tmpdir:
        tmp = Path(tmpdir)
        in_ext = Path(src_filename).suffix or ".png"
        in_path = tmp / f"input{in_ext}"
        out_path = tmp / "output.jpg"
        in_path.write_bytes(raw_bytes)
        proc = subprocess.run(
            ["ffmpeg", "-y", "-i", str(in_path), "-q:v", "2", str(out_path)],
            capture_output=True,
            text=True,
            timeout=60,
        )
        if proc.returncode != 0 or not out_path.exists():
            raise RuntimeError(f"FFmpeg JPEG conversion failed for {src_filename}: {proc.stderr[-300:]}")
        return out_path.read_bytes()


def stage_ig_cover_image(
    ep_name: str,
    raw_bytes: bytes,
    src_filename: str,
    covers_dir: Path = IG_COVERS_DIR,
) -> tuple[Path, str, str]:
    """Stage IG cover JPEG in repo data/ig_covers/<episode>/<filename> and return (path, raw_url, filename)."""
    jpg_bytes = ensure_jpeg_bytes(raw_bytes, src_filename)
    if not jpg_bytes or len(jpg_bytes) > IG_MAX_COVER_BYTES:
        raise RuntimeError(
            f"IG cover '{src_filename}' invalid size: {len(jpg_bytes)} bytes (must be 1..{IG_MAX_COVER_BYTES})"
        )
    safe_ep = re.sub(r"[^A-Za-z0-9_.-]+", "_", ep_name).strip("_") or "episode"
    out_name = "thumbnail_ig.jpg" if "thumbnail_ig" in src_filename.lower() else "thumbnail.jpg"
    out_dir = covers_dir / safe_ep
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / out_name
    out_path.write_bytes(jpg_bytes)
    public_url = (
        f"https://raw.githubusercontent.com/{REPO_SLUG}/main/"
        f"data/ig_covers/{urllib.parse.quote(safe_ep)}/{urllib.parse.quote(out_name)}"
    )
    return out_path, public_url, out_name


def emit_json_result(payload: dict[str, Any]) -> None:
    print("=== FOLDED_WORLD_QUEUE_RESULT_JSON ===")
    print(json.dumps(payload, indent=2, ensure_ascii=False))
    print("=== END_RESULT_JSON ===")


def get_fw_youtube_auth(session: requests.Session) -> tuple[dict[str, str], dict[str, str]]:
    client_id = os.environ.get("YOUTUBE_CLIENT_ID", "").strip()
    client_secret = os.environ.get("YOUTUBE_CLIENT_SECRET", "").strip()
    refresh_token = os.environ.get("YOUTUBE_REFRESH_TOKEN_FW", "").strip()
    if not (client_id and client_secret and refresh_token):
        raise RuntimeError(
            "Missing YouTube OAuth2 credentials for Folded World "
            "(YOUTUBE_CLIENT_ID, YOUTUBE_CLIENT_SECRET, YOUTUBE_REFRESH_TOKEN_FW)."
        )
    resp = session.post(
        YOUTUBE_OAUTH_TOKEN_URL,
        data={
            "client_id": client_id,
            "client_secret": client_secret,
            "refresh_token": refresh_token,
            "grant_type": "refresh_token",
        },
        timeout=30,
    )
    if resp.status_code != 200:
        raise RuntimeError(f"YouTube OAuth2 token refresh failed ({resp.status_code}): {resp.text[:500]}")
    tok = str(resp.json().get("access_token") or "").strip()
    if not tok:
        raise RuntimeError("YouTube OAuth2 response missing access_token")

    ch_resp = session.get(
        "https://www.googleapis.com/youtube/v3/channels",
        params={"part": "snippet", "mine": "true"},
        headers={"Authorization": f"Bearer {tok}", "Accept": "application/json"},
        timeout=30,
    )
    if ch_resp.status_code != 200:
        raise RuntimeError(f"YouTube channels.list failed ({ch_resp.status_code}): {ch_resp.text[:500]}")
    items = ch_resp.json().get("items") or []
    if not items:
        raise RuntimeError("No YouTube channel found for YOUTUBE_REFRESH_TOKEN_FW.")
    ch = items[0]
    ch_id = str(ch.get("id") or "").strip()
    snippet = ch.get("snippet") or {}
    ch_title = str(snippet.get("title") or "").strip()
    custom_url = str(snippet.get("customUrl") or "").strip()
    if ch_id != EXPECTED_YT_CHANNEL_ID:
        raise RuntimeError(
            f"YouTube channel mismatch! Expected {EXPECTED_YT_CHANNEL_ID} (@FoldedWorldv1), "
            f"got {ch_id} ({ch_title} / {custom_url}). Aborting to prevent cross-posting."
        )
    print(f"[YT] Verified channel: {ch_title} ({ch_id} / {custom_url})")
    return {"mode": "oauth", "token": tok}, {
        "channel_id": ch_id,
        "channel_title": ch_title,
        "custom_url": custom_url,
    }


def resolve_fw_facebook(channels: dict[str, Any]) -> tuple[str, str, dict[str, Any]]:
    ch_cfg = channels.get("fw") or {}
    if not ch_cfg:
        raise RuntimeError("Missing 'fw' channel configuration in channels.json")
    comp_key = resolve_composio_key(ch_cfg)
    if not comp_key:
        raise RuntimeError(f"Missing Composio key for 'fw' ({ch_cfg.get('composio_key_env', 'COMPOSIO_API_KEY_ACC2')})")
    page_id = resolve_live_page_id(comp_key, ch_cfg)
    if not page_id:
        raise RuntimeError("Could not resolve Facebook page_id for Folded World ('fw') via COMPOSIO_API_KEY_ACC2")
    print(f"[FB] Verified Folded World page_id={page_id}")
    return page_id, comp_key, ch_cfg


def load_episodes_log(path: Path = EPISODES_LOG_PATH) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
        return [x for x in loaded if isinstance(x, dict)] if isinstance(loaded, list) else []
    except Exception:
        return []


def save_episode_record(record: dict[str, Any], path: Path = EPISODES_LOG_PATH) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    items = load_episodes_log(path)
    ep_name = record.get("episode")
    folder_id = record.get("episode_folder_id")
    idx = next(
        (
            i
            for i, it in enumerate(items)
            if (ep_name and it.get("episode") == ep_name)
            or (folder_id and it.get("episode_folder_id") == folder_id)
        ),
        None,
    )
    if idx is not None:
        items[idx] = record
    else:
        items.append(record)
    items = items[-1000:]
    path.write_text(json.dumps(items, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def resolve_episode_integrity(
    manifest: dict[str, Any] | None,
    meta: dict[str, Any] | None,
    parts: list[dict[str, Any]] | None = None,
    ep_name: str = "",
) -> dict[str, Any]:
    """Resolve expected SHA-256, byte size, and part specs from manifest/metadata (v1 & v2).

    Fail-closed: requires either expected_sha256 or a positive expected_bytes value, and
    validates Drive part count/filenames against manifest declarations when present.
    """
    m = manifest if isinstance(manifest, dict) else {}
    mt = meta if isinstance(meta, dict) else {}
    vf = mt.get("video_file") if isinstance(mt.get("video_file"), dict) else {}
    vo = mt.get("video") if isinstance(mt.get("video"), dict) else {}
    label = f"Episode '{ep_name}' " if ep_name else "Episode "

    expected_sha256 = str(
        m.get("sha256")
        or m.get("total_sha256")
        or mt.get("sha256")
        or mt.get("total_sha256")
        or mt.get("video_sha256")
        or mt.get("mp4_sha256")
        or mt.get("file_sha256")
        or vf.get("sha256")
        or vf.get("total_sha256")
        or vo.get("sha256")
        or vo.get("total_sha256")
        or ""
    ).strip().lower()

    raw_expected_bytes = next(
        (
            v
            for v in (
                m.get("total_bytes"),
                m.get("total_size"),
                m.get("total_size_bytes"),
                m.get("size_bytes"),
                m.get("size"),
                mt.get("total_bytes"),
                mt.get("total_size"),
                mt.get("total_size_bytes"),
                mt.get("mp4_bytes"),
                mt.get("file_size_bytes"),
                mt.get("size_bytes"),
                vf.get("size_bytes"),
                vf.get("total_bytes"),
                vf.get("total_size"),
                vf.get("total_size_bytes"),
                vf.get("size"),
                vo.get("size_bytes"),
                vo.get("total_bytes"),
                vo.get("total_size"),
                vo.get("total_size_bytes"),
                vo.get("size"),
            )
            if v not in (None, "") and not isinstance(v, bool)
        ),
        None,
    )
    expected_bytes: int | None = None
    if raw_expected_bytes is not None:
        try:
            parsed_bytes = int(raw_expected_bytes)
        except (TypeError, ValueError) as exc:
            raise RuntimeError(f"{label}has invalid expected byte size: {raw_expected_bytes!r}") from exc
        if parsed_bytes <= 0:
            raise RuntimeError(f"{label}has non-positive expected byte size: {parsed_bytes}")
        expected_bytes = parsed_bytes

    declared_part_names: list[str] = []
    expected_part_count: int | None = None
    raw_parts = m.get("parts")
    if isinstance(raw_parts, list) and raw_parts:
        expected_part_count = len(raw_parts)
        for item in raw_parts:
            if isinstance(item, str) and item.strip():
                declared_part_names.append(item.strip())
            elif isinstance(item, dict):
                pname = str(item.get("filename") or item.get("name") or "").strip()
                if pname:
                    declared_part_names.append(pname)
    elif m.get("part_count") not in (None, "") and not isinstance(m.get("part_count"), bool):
        try:
            expected_part_count = int(m["part_count"])
        except (TypeError, ValueError) as exc:
            raise RuntimeError(f"{label}has invalid manifest part_count: {m.get('part_count')!r}") from exc

    if parts is not None:
        if expected_part_count is not None and len(parts) != expected_part_count:
            raise RuntimeError(
                f"{label}part count mismatch: manifest declares {expected_part_count}, found {len(parts)} on Drive"
            )
        if declared_part_names and len(declared_part_names) == expected_part_count:
            actual_names = {str(p.get("name") or "").strip() for p in parts}
            if actual_names != set(declared_part_names):
                raise RuntimeError(
                    f"{label}part filenames mismatch: manifest={sorted(declared_part_names)}, drive={sorted(actual_names)}"
                )

    if not expected_sha256 and expected_bytes is None:
        raise RuntimeError(
            f"{label}missing both 'sha256' and positive 'total_bytes'/'total_size' in manifest.json / metadata.json"
        )

    return {
        "expected_sha256": expected_sha256,
        "expected_bytes": expected_bytes,
        "expected_part_count": expected_part_count,
        "declared_part_names": declared_part_names,
    }


def find_existing_episode(
    items: list[dict[str, Any]],
    ep_name: str,
    folder_id: str,
    sha256: str = "",
) -> dict[str, Any] | None:
    norm_sha = (sha256 or "").strip().lower()
    for it in items:
        if (
            (folder_id and it.get("episode_folder_id") == folder_id)
            or (ep_name and it.get("episode") == ep_name)
            or (norm_sha and str(it.get("sha256") or "").strip().lower() == norm_sha)
        ):
            return dict(it)
    return None


def build_fb_comment(
    fb_meta: dict[str, Any],
    root_meta: dict[str, Any],
    in_warmup: bool,
    episode_slug: str = "",
) -> tuple[str, str, bool]:
    raw_comment = str(
        fb_meta.get("first_comment")
        or fb_meta.get("pinned_comment")
        or root_meta.get("first_comment")
        or root_meta.get("pinned_comment")
        or ""
    ).strip()
    raw_url = str(fb_meta.get("article_url") or root_meta.get("article_url") or extract_first_url(raw_comment)).strip()

    if in_warmup:
        nolink_custom = str(fb_meta.get("nolink_comment") or root_meta.get("nolink_comment") or "").strip()
        if nolink_custom:
            return sanitize_caption(nolink_custom), "", False
        stripped = sanitize_caption(raw_comment)
        if not stripped or stripped.endswith(":"):
            return "", "", False
        return stripped, "", False

    if not raw_url:
        return sanitize_caption(raw_comment), "", False

    ep_slug = episode_slug or str(fb_meta.get("episode") or root_meta.get("episode") or "fw").strip()
    utm_url = build_fb_utm_url(raw_url, "fw", "comment1", ep_slug, overwrite=True)
    if raw_comment and raw_url in raw_comment:
        comment_text = raw_comment.replace(raw_url, utm_url)
    elif raw_comment:
        comment_text = f"{raw_comment}\n\n{utm_url}"
    else:
        comment_text = f"Read the full breakdown: {utm_url}"
    return comment_text.strip(), utm_url, True


def validate_and_clean_yt_title(raw_title: str, ep_name: str = "") -> str:
    """Validate YouTube Shorts title (no ep_name fallback, no raw FW filename, no #Shorts suffix, <=65 chars)."""
    title = str(raw_title or "").strip()
    if not title:
        raise ValueError(
            f"Missing YouTube title for episode '{ep_name}': youtube.title / root title is required."
        )
    if RAW_FW_EPISODE_TITLE_RE.match(title):
        raise ValueError(
            f"Invalid raw filename YouTube title '{title}' for episode '{ep_name}': human editorial title required."
        )
    title = re.sub(r"(?:\s*#shorts\b)+\s*$", "", title, flags=re.IGNORECASE).strip()
    if not title:
        raise ValueError(f"YouTube title became empty after removing #Shorts for episode '{ep_name}'.")
    if RAW_FW_EPISODE_TITLE_RE.match(title):
        raise ValueError(
            f"Invalid raw filename YouTube title '{title}' for episode '{ep_name}': human editorial title required."
        )
    if len(title) > YT_TITLE_MAX_CHARS:
        clipped = title[:YT_TITLE_MAX_CHARS]
        if " " in clipped:
            clipped = clipped.rsplit(" ", 1)[0]
        title = clipped.rstrip(" ,;:-–—").strip() or title[:YT_TITLE_MAX_CHARS].strip()
    return title


def sanitize_yt_shorts_description(raw_desc: str) -> str:
    """Strip all http(s) URLs and bare mwnwire.live mentions from YouTube Shorts descriptions."""
    desc = str(raw_desc or "").strip()
    cleaned_lines: list[str] = []
    for ln in desc.splitlines():
        had_blocked = bool(URL_RE.search(ln) or MWNWIRE_DOMAIN_RE.search(ln))
        ln_clean = re.sub(
            r"(?i)(?:read\s+the\s+|full\s+)?(?:breakdown|story|article)\s+(?:on|at)\s+(?:https?://)?(?:www\.)?mwnwire\.live[^\n.]*\.?",
            "",
            ln,
        )
        ln_clean = URL_RE.sub("", ln_clean)
        ln_clean = MWNWIRE_DOMAIN_RE.sub("", ln_clean)
        if had_blocked:
            ln_clean = re.sub(r"(?i)\(\s*link\s+in\s+bio\s*\)\.?", "", ln_clean)
        ln_clean = re.sub(r"[ \t]{2,}", " ", ln_clean).strip()
        if had_blocked and (not ln_clean or re.match(r"^.{0,80}[:\-–—|]$", ln_clean)):
            continue
        cleaned_lines.append(ln_clean)

    desc = "\n".join(cleaned_lines)
    desc = re.sub(r"(?im)^(?:full breakdown|read more|source)\s*:?\s*$", "", desc)
    desc = re.sub(r"\n{3,}", "\n\n", desc).strip()
    if "#shorts" not in desc.lower():
        desc = f"{desc}\n\n#Shorts".strip() if desc else "#Shorts"
    return desc[:5000]


def _parse_iso_utc(ts_val: Any) -> datetime | None:
    raw = str(ts_val or "").strip()
    if not raw:
        return None
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def compute_fw_avg_views_per_short(
    metrics_path: Path = YOUTUBE_METRICS_PATH,
    channel_key: str = "folded_world",
) -> tuple[float, int]:
    """Read average views per Short from data/youtube_metrics.json channels.folded_world."""
    if not metrics_path.is_file():
        return 0.0, 0
    try:
        data = json.loads(metrics_path.read_text(encoding="utf-8"))
    except Exception:
        return 0.0, 0
    channels = data.get("channels") if isinstance(data, dict) else None
    fw = channels.get(channel_key) if isinstance(channels, dict) else None
    if not isinstance(fw, dict):
        return 0.0, 0
    videos = fw.get("videos")
    if not isinstance(videos, list):
        return 0.0, 0
    shorts = [
        v for v in videos
        if isinstance(v, dict) and str(v.get("format") or "9:16").strip() == "9:16"
    ]
    if not shorts:
        return 0.0, 0
    total_views = sum(max(0, int(v.get("views") or 0)) for v in shorts)
    return total_views / len(shorts), len(shorts)


def count_recent_fw_yt_uploads(
    episodes: list[dict[str, Any]],
    now_utc: datetime | None = None,
    window_hours: int = 24,
) -> int:
    """Count published YouTube Shorts on @FoldedWorldv1 within the rolling window_hours."""
    now = now_utc or datetime.now(timezone.utc)
    cutoff = now - timedelta(hours=max(1, int(window_hours)))
    count = 0
    for ep in episodes:
        if not isinstance(ep, dict) or not ep.get("yt_published"):
            continue
        ts = _parse_iso_utc(ep.get("yt_published_at") or ep.get("published_at"))
        if ts is not None and cutoff <= ts <= now + timedelta(minutes=5):
            count += 1
    return count


def _slot_to_minutes(slot_str: str) -> int:
    parts = str(slot_str or "").strip().split(":")
    if len(parts) != 2:
        raise ValueError(f"Invalid HH:MM slot format: {slot_str!r}")
    return int(parts[0]) * 60 + int(parts[1])


def resolve_fw_slot_vn(
    now_vn: datetime,
    slots_vn: list[str] | tuple[str, ...] = DEFAULT_FW_SLOTS_VN,
) -> tuple[str, int]:
    ordered = sorted([str(s).strip() for s in slots_vn if str(s).strip()], key=_slot_to_minutes)
    if not ordered:
        ordered = list(DEFAULT_FW_SLOTS_VN)
    now_mins = now_vn.hour * 60 + now_vn.minute
    best_idx = min(range(len(ordered)), key=lambda i: abs(now_mins - _slot_to_minutes(ordered[i])))
    return ordered[best_idx], best_idx


def select_fw_yt_daily_slots(
    vn_date_iso: str,
    slots_vn: list[str] | tuple[str, ...],
    active_cap: int,
    seed_salt: str = "fw-yt-spam-recovery-v1",
    random_slot_mode: bool = True,
) -> list[str]:
    ordered = sorted([str(s).strip() for s in slots_vn if str(s).strip()], key=_slot_to_minutes)
    if active_cap <= 0 or not ordered:
        return []
    if not random_slot_mode or active_cap >= len(ordered):
        return ordered
    seed_int = int(hashlib.sha256(f"{seed_salt}:{vn_date_iso}".encode("utf-8")).hexdigest()[:16], 16)
    rng = random.Random(seed_int)
    chosen = set(rng.sample(ordered, k=active_cap))
    return [s for s in ordered if s in chosen]


def count_fw_yt_uploads_on_vn_date(
    episodes: list[dict[str, Any]],
    vn_date_iso: str,
) -> int:
    count = 0
    for ep in episodes:
        if not isinstance(ep, dict) or not ep.get("yt_published"):
            continue
        ts = _parse_iso_utc(ep.get("yt_published_at") or ep.get("published_at"))
        if ts is not None and ts.astimezone(VN_TZ).date().isoformat() == vn_date_iso:
            count += 1
    return count


def get_hours_since_last_fw_yt_upload(
    episodes: list[dict[str, Any]],
    now_utc: datetime | None = None,
) -> float | None:
    now = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
    latest_ts: datetime | None = None
    for ep in episodes:
        if not isinstance(ep, dict) or not ep.get("yt_published"):
            continue
        ts = _parse_iso_utc(ep.get("yt_published_at") or ep.get("published_at"))
        if ts is not None and ts <= now + timedelta(minutes=5):
            if latest_ts is None or ts > latest_ts:
                latest_ts = ts
    if latest_ts is None:
        return None
    return max(0.0, (now - latest_ts).total_seconds() / 3600.0)


def resolve_fw_yt_ramp_stage(pacing: dict[str, Any], vn_date_iso: str) -> dict[str, Any]:
    start_iso = str(pacing.get("ramp_start_date") or "2026-12-18").strip()
    day_number = max(1, (date.fromisoformat(vn_date_iso) - date.fromisoformat(start_iso)).days + 1)
    week_number = ((day_number - 1) // 7) + 1
    ramp_schedule = pacing.get("ramp_schedule") or []
    matched = None
    for st in ramp_schedule:
        if not isinstance(st, dict):
            continue
        min_d = int(st.get("min_day") or 1)
        max_d = int(st.get("max_day") or 9999)
        if min_d <= day_number <= max_d:
            matched = st
            break
    if matched is None and ramp_schedule:
        last_item = ramp_schedule[-1]
        if isinstance(last_item, dict):
            matched = last_item
    matched = matched or {}
    return {
        "ramp_start_date": start_iso,
        "day_number": day_number,
        "week_number": int(matched.get("week") or week_number),
        "active_cap": int(matched.get("max_daily_shorts") or 1),
        "min_gap_hours": float(matched.get("min_gap_hours") or 0),
        "stage": str(matched.get("stage") or f"week{week_number}"),
    }


def compute_fw_jitter_seconds(
    skip_jitter: bool,
    rules: dict[str, Any] | None = None,
    *,
    extra_yt: bool = False,
) -> int:
    if skip_jitter:
        return 0
    pacing = get_fw_youtube_shorts_pacing(rules)
    if extra_yt:
        raw_lo = pacing.get("yt_extra_jitter_min_sec")
        raw_hi = pacing.get("yt_extra_jitter_max_sec")
        lo = 0 if raw_lo is None else max(0, int(raw_lo))
        hi = 1800 if raw_hi is None else max(0, int(raw_hi))
    else:
        raw_lo = pacing.get("jitter_min_sec")
        raw_hi = pacing.get("jitter_max_sec")
        lo = 0 if raw_lo is None else max(0, int(raw_lo))
        hi = 1800 if raw_hi is None else max(0, int(raw_hi))
    if hi <= 0:
        return 0
    return random.randint(min(lo, hi), max(lo, hi))


def evaluate_fw_yt_daily_cap(
    episodes: list[dict[str, Any]],
    rules: dict[str, Any] | None = None,
    metrics_path: Path | None = None,
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    """Enforce 3-week anti-spam recovery ramp (1->2->3 Shorts/day) with random 3-slot pacing on @FoldedWorldv1."""
    pacing = get_fw_youtube_shorts_pacing(rules)
    default_cap = int(pacing.get("default_daily_cap") or 1)
    scaled_cap = int(pacing.get("scaled_daily_cap") or 3)
    threshold = float(pacing.get("scale_min_avg_views_per_short") or 300)
    window_hours = int(pacing.get("window_hours") or 24)
    channel_key = str(pacing.get("metrics_channel_key") or "folded_world")
    m_path = metrics_path or Path(str(pacing.get("metrics_path") or YOUTUBE_METRICS_PATH))

    avg_views, shorts_count = compute_fw_avg_views_per_short(m_path, channel_key=channel_key)
    now = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
    now_vn = now.astimezone(VN_TZ)
    vn_date_iso = now_vn.date().isoformat()

    ramp_schedule = pacing.get("ramp_schedule")
    if isinstance(ramp_schedule, list) and ramp_schedule:
        stage_info = resolve_fw_yt_ramp_stage(pacing, vn_date_iso)
        active_cap = stage_info["active_cap"]
        min_gap_hours = stage_info["min_gap_hours"]
        slots_vn = sorted(
            [str(s).strip() for s in (pacing.get("slots_vn") or DEFAULT_FW_SLOTS_VN) if str(s).strip()],
            key=_slot_to_minutes,
        )
        random_slot_mode = bool(pacing.get("random_slot_mode", True))
        seed_salt = str(pacing.get("slot_seed_salt") or "fw-yt-spam-recovery-v1")
        current_slot_vn, current_slot_idx = resolve_fw_slot_vn(now_vn, slots_vn)
        selected_slots_vn = select_fw_yt_daily_slots(
            vn_date_iso,
            slots_vn,
            active_cap,
            seed_salt=seed_salt,
            random_slot_mode=random_slot_mode,
        )
        recent_uploads = count_fw_yt_uploads_on_vn_date(episodes, vn_date_iso)
        hours_since_last_yt = get_hours_since_last_fw_yt_upload(episodes, now_utc=now)
        remaining_quota = max(0, active_cap - recent_uploads)

        if remaining_quota <= 0:
            allowed = False
            slot_decision = "daily_cap_reached"
            block_reason = f"daily_cap_{active_cap}_reached"
        elif min_gap_hours > 0 and hours_since_last_yt is not None and hours_since_last_yt < min_gap_hours:
            allowed = False
            slot_decision = "min_gap_blocked"
            gap_label = int(min_gap_hours) if float(min_gap_hours).is_integer() else min_gap_hours
            block_reason = f"min_gap_{gap_label}h_not_met"
        elif current_slot_vn in selected_slots_vn:
            allowed = True
            slot_decision = "selected_slot"
            block_reason = ""
        else:
            future_selected = sum(
                1 for i, s in enumerate(slots_vn) if i > current_slot_idx and s in selected_slots_vn
            )
            if future_selected < remaining_quota:
                allowed = True
                slot_decision = "catchup_missed_slot"
                block_reason = ""
            else:
                allowed = False
                slot_decision = "unselected_slot"
                block_reason = f"slot_not_selected_{current_slot_vn}"

        return {
            "allowed": allowed,
            "recent_uploads": recent_uploads,
            "active_cap": active_cap,
            "default_cap": default_cap,
            "scaled_cap": scaled_cap,
            "avg_views_per_short": round(avg_views, 2),
            "shorts_sampled": shorts_count,
            "scale_threshold": threshold,
            "window_hours": window_hours,
            "stage": stage_info["stage"],
            "week_number": stage_info["week_number"],
            "day_number": stage_info["day_number"],
            "ramp_start_date": stage_info["ramp_start_date"],
            "vn_date": vn_date_iso,
            "current_slot_vn": current_slot_vn,
            "selected_slots_vn": selected_slots_vn,
            "slot_decision": slot_decision,
            "block_reason": block_reason,
            "min_gap_hours": min_gap_hours,
            "hours_since_last_yt": round(hours_since_last_yt, 2) if hours_since_last_yt is not None else None,
        }

    active_cap = scaled_cap if avg_views > threshold else default_cap
    recent_uploads = count_recent_fw_yt_uploads(episodes, now_utc=now, window_hours=window_hours)
    allowed = recent_uploads < active_cap
    return {
        "allowed": allowed,
        "recent_uploads": recent_uploads,
        "active_cap": active_cap,
        "default_cap": default_cap,
        "scaled_cap": scaled_cap,
        "avg_views_per_short": round(avg_views, 2),
        "shorts_sampled": shorts_count,
        "scale_threshold": threshold,
        "window_hours": window_hours,
        "stage": "legacy_cap",
        "week_number": None,
        "day_number": None,
        "ramp_start_date": None,
        "vn_date": vn_date_iso,
        "current_slot_vn": None,
        "selected_slots_vn": [],
        "slot_decision": "legacy_cap",
        "block_reason": "" if allowed else f"daily_cap_{active_cap}_reached",
        "min_gap_hours": 0,
        "hours_since_last_yt": None,
    }


def build_yt_meta(
    yt_meta: dict[str, Any],
    root_meta: dict[str, Any],
    ep_name: str,
    article_url: str,
) -> dict[str, Any]:
    raw_title = str(yt_meta.get("title") or root_meta.get("title") or "").strip()
    title = validate_and_clean_yt_title(raw_title, ep_name=ep_name)
    desc = sanitize_yt_shorts_description(
        str(yt_meta.get("description") or root_meta.get("description") or "")
    )

    raw_tags = yt_meta.get("tags") or root_meta.get("tags") or ["FoldedWorld", "Shorts", "PaperExplainer"]
    if isinstance(raw_tags, str):
        tags = [t.strip() for t in raw_tags.split(",") if t.strip()]
    elif isinstance(raw_tags, list):
        tags = [str(t).strip() for t in raw_tags if str(t).strip()]
    else:
        tags = []

    raw_synth = yt_meta.get("contains_synthetic_media", root_meta.get("contains_synthetic_media", True))
    contains_synth = raw_synth if isinstance(raw_synth, bool) else str(raw_synth).lower() in ("true", "1", "yes")

    return {
        "title": title,
        "description": desc,
        "tags": tags,
        "category_id": str(yt_meta.get("category_id") or yt_meta.get("categoryId") or "25"),
        "default_language": str(yt_meta.get("default_language") or "en-US"),
        "default_audio_language": str(yt_meta.get("default_audio_language") or "en-US"),
        "contains_synthetic_media": contains_synth,
        "scheduled_publish_at": str(yt_meta.get("scheduled_publish_at") or root_meta.get("scheduled_publish_at") or ""),
        "first_comment": "",
    }


def mark_yt_skipped_cap(
    rec: dict[str, Any],
    yt_pacing: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Mark an episode record as permanently skipped on YouTube due to daily cap/slot pacing (no backfill)."""
    active_cap = int((yt_pacing or {}).get("active_cap") or 1)
    reason = str((yt_pacing or {}).get("block_reason") or f"daily_cap_{active_cap}_reached")
    rec["yt_published"] = False
    rec["yt_skipped_cap"] = True
    rec["yt_skipped_reason"] = reason
    return rec


def is_episode_drive_cleanup_ready(
    rec: dict[str, Any] | None,
    *,
    fb_disabled: bool = False,
) -> bool:
    """Return True when required platforms succeeded (YT+IG when FB disabled; otherwise FB + YT/yt_skipped_cap)."""
    if not isinstance(rec, dict):
        return False
    if fb_disabled:
        ig_staged = bool(str(rec.get("fb_video_url") or "").strip())
        return bool(rec.get("yt_published")) and ig_staged
    return bool(rec.get("fb_published")) and (
        bool(rec.get("yt_published")) or bool(rec.get("yt_skipped_cap"))
    )


def apply_yt_cap_skip_after_fb(
    rec: dict[str, Any],
    platform: str,
    yt_cap_reached: bool,
    yt_pacing: dict[str, Any] | None = None,
) -> bool:
    """When platform=='both', yt_cap_reached is True, and FB succeeded, mark yt_skipped_cap=True and return True."""
    if platform == "both" and yt_cap_reached and bool(rec.get("fb_published")) and not rec.get("yt_published"):
        mark_yt_skipped_cap(rec, yt_pacing)
        return True
    return False


def build_fb_meta(
    fb_meta: dict[str, Any],
    yt_raw_meta: dict[str, Any],
    root_meta: dict[str, Any],
    ep_name: str,
) -> dict[str, str]:
    """Validate and build Folded World Facebook Reel title and caption (no empty caption or raw slug title)."""
    fb_caption = sanitize_caption(str(fb_meta.get("caption") or root_meta.get("caption") or ""))
    if len(fb_caption) < FB_CAPTION_MIN_CHARS:
        raise ValueError(
            f"Episode missing non-empty facebook.caption (got {len(fb_caption)} chars for '{ep_name}')"
        )

    raw_fb_title = str(
        fb_meta.get("title") or yt_raw_meta.get("title") or root_meta.get("title") or ""
    ).strip()
    fb_title = re.sub(r"(?:\s*#shorts\b)+\s*$", "", raw_fb_title, flags=re.IGNORECASE).strip()
    if not fb_title or RAW_FW_EPISODE_TITLE_RE.match(fb_title):
        raise ValueError(
            f"Episode '{ep_name}' missing valid human facebook.title (got {fb_title!r})"
        )

    return {
        "title": fb_title[:255],
        "caption": fb_caption,
    }


def inspect_fb_reel_schema_thumb_params(session: requests.Session, comp_key: str) -> dict[str, Any]:
    try:
        res = composio_mcp_call(
            session,
            comp_key,
            "COMPOSIO_GET_TOOL_SCHEMAS",
            {"tool_slugs": ["FACEBOOK_PUBLISH_PAGE_REEL"]},
        )
        raw = json.dumps(res, ensure_ascii=False)
        hits = sorted(set(re.findall(r'"([A-Za-z0-9_]*(?:thumb|cover|image)[A-Za-z0-9_]*)"', raw, flags=re.IGNORECASE)))
        return {"thumb_like_keys": hits, "raw_preview": raw[:600]}
    except Exception as exc:
        return {"error": str(exc)[:300]}


def run_test_thumbnail_latest(session: requests.Session) -> int:
    episodes = load_episodes_log(EPISODES_LOG_PATH)
    if not episodes:
        raise RuntimeError("No episodes found in data/folded_world_episodes.json")
    latest = episodes[-1]
    yt_video_id = str(latest.get("yt_video_id") or "").strip()
    fb_post_id = str(latest.get("fb_post_id") or "").strip()
    fb_video_url = str(latest.get("fb_video_url") or "").strip()

    channels = json.loads(Path("channels.json").read_text(encoding="utf-8"))
    with tempfile.TemporaryDirectory(prefix="fw_thumb_test_") as tmpdir:
        thumb_path = Path(tmpdir) / "thumb_9x16.jpg"
        ff_ok = False
        if fb_video_url:
            try:
                proc = subprocess.run(
                    ["ffmpeg", "-y", "-ss", "2", "-i", fb_video_url, "-vframes", "1", "-q:v", "3", str(thumb_path)],
                    capture_output=True,
                    text=True,
                    timeout=90,
                )
                ff_ok = proc.returncode == 0 and thumb_path.exists() and thumb_path.stat().st_size > 1000
            except Exception:
                ff_ok = False
        if not ff_ok:
            thumb_path.write_bytes(
                bytes.fromhex(
                    "ffd8ffe000104a46494600010101004800480000ffdb0043000302020302020303030304030304050805050404050a070706080c0a0c0c0b0a0b0b0d0e12100d0e110e0b0b1016101113141515150c0f171816141812141514ffc0000b080001000101011100ffc40014000100000000000000000000000000000009ffc40014100100000000000000000000000000000000ffda0008010100003f00d2cf20ffd9"
                )
            )
        thumb_bytes_len = thumb_path.stat().st_size
        print(f"[TEST THUMB] Generated {thumb_path.name} ({thumb_bytes_len} bytes, ffmpeg={ff_ok})")

        yt_result: dict[str, Any] = {"ok": False}
        try:
            yt_auth, yt_info = get_fw_youtube_auth(session)
            upload_youtube_thumbnail_resumable(session, yt_auth, yt_video_id, thumb_path, "image/jpeg")
            yt_result = {"ok": True, "video_id": yt_video_id, "channel_id": yt_info.get("channel_id")}
        except Exception as exc:
            yt_result = {"ok": False, "video_id": yt_video_id, "error": str(exc)[:800]}

        fb_result: dict[str, Any] = {"ok": False}
        if is_fb_disabled(ch_cfg=channels.get("fw")):
            fb_result = {"ok": True, "skipped": True, "reason": "fb_disabled"}
            print("[FB THUMBNAIL] Skipped (fb_disabled=true)")
        else:
            try:
                fb_page_id, fb_comp_key, _ = resolve_fw_facebook(channels)
                schema_info = inspect_fb_reel_schema_thumb_params(session, fb_comp_key)
                up_res = upload_fb_reel_thumbnail(session, fb_comp_key, fb_page_id, fb_post_id, thumb_path, "image/jpeg")
                fb_result = {**up_res, "page_id": fb_page_id, "post_id": fb_post_id, "reel_schema": schema_info}
            except Exception as exc:
                fb_result = {"ok": False, "post_id": fb_post_id, "error": str(exc)[:800]}

        out = {
            "episode": latest.get("episode"),
            "thumb_bytes": thumb_bytes_len,
            "ffmpeg_used": ff_ok,
            "youtube": yt_result,
            "facebook": fb_result,
        }
        print("=== FOLDED_WORLD_THUMBNAIL_TEST_JSON ===")
        print(json.dumps(out, indent=2, ensure_ascii=False))
        print("=== END_THUMBNAIL_TEST_JSON ===")
        return 0


def run_apply_drive_thumbnail(
    session: requests.Session,
    file_id: str,
    yt_video_id: str,
    fb_post_id: str,
    delete_on_both_ok: bool = True,
    queue_folder_id: str = "",
) -> int:
    """Download a cover image from Google Drive, apply to YouTube + Facebook, and delete from Drive on dual success."""
    is_http_url = file_id.startswith(("http://", "https://"))
    if is_http_url:
        r = session.get(file_id, timeout=30)
        r.raise_for_status()
        thumb_bytes = r.content
        delete_on_both_ok = False
    else:
        comp_drive = os.environ.get("GDRIVE_COMPOSIO_API_KEY", "").strip()
        drive_auth = get_gdrive_client(session, comp_drive)
        verify_drive_account(session, drive_auth)

        if "." in file_id:
            orig_name = file_id
            safe_name = orig_name.replace("'", "\\'")
            folder_id = queue_folder_id or os.environ.get("GDRIVE_FOLDEDWORLD_QUEUE_FOLDER_ID") or DEFAULT_QUEUE_FOLDER_ID
            found = drive_list_files(
                session,
                drive_auth,
                f"'{folder_id}' in parents and name = '{safe_name}' and trashed = false",
                order_by="modifiedTime desc",
            )
            if not found:
                found = drive_list_files(
                    session,
                    drive_auth,
                    f"name = '{safe_name}' and trashed = false",
                    order_by="modifiedTime desc",
                )
            if not found:
                raise RuntimeError(f"Drive thumbnail file '{orig_name}' not found in FoldedWorld_Queue ({folder_id})")
            file_id = str(found[0]["id"])
            print(f"[APPLY THUMB] Resolved '{orig_name}' -> file_id={file_id}")

        thumb_bytes = drive_download_bytes(session, drive_auth, file_id)
    if not thumb_bytes or len(thumb_bytes) > MAX_THUMBNAIL_BYTES:
        raise RuntimeError(
            f"Drive thumbnail '{file_id}' invalid size: {len(thumb_bytes)} bytes (must be 1..{MAX_THUMBNAIL_BYTES})"
        )
    if thumb_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
        thumb_mime, thumb_name = "image/png", "thumbnail.png"
    else:
        thumb_mime, thumb_name = "image/jpeg", "thumbnail.jpg"

    channels = json.loads(Path("channels.json").read_text(encoding="utf-8"))
    with tempfile.TemporaryDirectory(prefix="fw_apply_thumb_") as tmpdir:
        thumb_path = Path(tmpdir) / thumb_name
        thumb_path.write_bytes(thumb_bytes)
        print(f"[APPLY THUMB] Downloaded {file_id} -> {thumb_name} ({len(thumb_bytes)} bytes, {thumb_mime})")

        yt_result: dict[str, Any] = {"ok": False, "video_id": yt_video_id}
        try:
            yt_auth, yt_info = get_fw_youtube_auth(session)
            upload_youtube_thumbnail_resumable(session, yt_auth, yt_video_id, thumb_path, thumb_mime)
            yt_result = {"ok": True, "video_id": yt_video_id, "channel_id": yt_info.get("channel_id")}
            print(f"[YT THUMBNAIL] Updated video_id={yt_video_id}")
        except Exception as exc:
            yt_result = {"ok": False, "video_id": yt_video_id, "error": str(exc)[:800]}
            print(f"[YT THUMBNAIL ERROR] {yt_result['error']}")

        fb_result: dict[str, Any] = {"ok": False, "post_id": fb_post_id}
        if is_fb_disabled(ch_cfg=channels.get("fw")) or fb_post_id.strip().lower() == "skip":
            fb_result = {"ok": True, "skipped": True, "post_id": fb_post_id or "skip", "reason": "fb_disabled"}
            print("[FB THUMBNAIL] Skipped (fb_disabled=true or fb_post_id=skip)")
        else:
            try:
                fb_page_id, fb_comp_key, _ = resolve_fw_facebook(channels)
                up_res = upload_fb_reel_thumbnail(session, fb_comp_key, fb_page_id, fb_post_id, thumb_path, thumb_mime)
                fb_result = {**up_res, "page_id": fb_page_id, "post_id": fb_post_id}
                if fb_result.get("ok"):
                    print(f"[FB THUMBNAIL] Updated post_id={fb_post_id} (status={fb_result.get('status')})")
                else:
                    print(f"[FB THUMBNAIL ERROR] {fb_result}")
            except Exception as exc:
                fb_result = {"ok": False, "post_id": fb_post_id, "error": str(exc)[:800]}
                print(f"[FB THUMBNAIL ERROR] {fb_result['error']}")

    drive_deleted = False
    drive_delete_error = ""
    if delete_on_both_ok and yt_result.get("ok") and fb_result.get("ok"):
        try:
            drive_delete_folder(session, drive_auth, file_id)
            drive_deleted = True
            print(f"[DRIVE] Deleted thumbnail file '{file_id}' after dual-platform success")
        except Exception as exc:
            drive_delete_error = str(exc)[:500]
            print(f"[DRIVE DELETE ERROR] {drive_delete_error}")

    episodes = load_episodes_log(EPISODES_LOG_PATH)
    for it in episodes:
        if (yt_video_id and it.get("yt_video_id") == yt_video_id) or (fb_post_id and it.get("fb_post_id") == fb_post_id):
            it["yt_thumbnail_ok"] = bool(yt_result.get("ok"))
            if not fb_result.get("skipped"):
                it["fb_thumbnail_ok"] = bool(fb_result.get("ok"))
            it["thumbnail_updated_at"] = utc_now_iso()
            if not is_http_url:
                it["thumbnail_drive_file_id"] = file_id
            save_episode_record(it, EPISODES_LOG_PATH)
            break

    out = {
        "status": "ok" if (yt_result.get("ok") and fb_result.get("ok") and (not delete_on_both_ok or drive_deleted)) else "partial_or_failed",
        "drive_file_id": file_id,
        "thumb_bytes": len(thumb_bytes),
        "thumb_mime": thumb_mime,
        "youtube": yt_result,
        "facebook": fb_result,
        "drive_deleted": drive_deleted,
        **({"drive_delete_error": drive_delete_error} if drive_delete_error else {}),
        "timestamp": utc_now_iso(),
    }
    emit_json_result(out)
    write_step_summary(
        f"### Folded World — Apply Drive Thumbnail\n"
        f"- **Drive File ID:** `{file_id}` ({len(thumb_bytes)} bytes, `{thumb_mime}`)\n"
        f"- **YouTube (`{yt_video_id}`):** `{'OK' if yt_result.get('ok') else 'FAIL'}`\n"
        f"- **Facebook (`{fb_post_id}`):** `{'OK' if fb_result.get('ok') else 'FAIL'}`\n"
        f"- **Drive Deleted:** `{drive_deleted}`"
    )
    return 0 if (yt_result.get("ok") and fb_result.get("ok") and (not delete_on_both_ok or drive_deleted)) else 1


def run_fix_fb_comment(session: requests.Session, target_post_id: str) -> int:
    channels = json.loads(Path("channels.json").read_text(encoding="utf-8"))
    fw_cfg = channels.get("fw") or {}
    if is_fb_disabled(ch_cfg=fw_cfg):
        print("[OPS_RULES] Facebook commenting is disabled (fb_disabled=true) — skipping fix-fb-comment.")
        emit_json_result({"status": "disabled", "platform": "fb", "timestamp": utc_now_iso()})
        return 0
    comp_key = resolve_composio_key(fw_cfg)
    page_id = resolve_live_page_id(comp_key, fw_cfg) if comp_key else ""
    if not comp_key or not page_id:
        raise RuntimeError("Missing Composio key or live page_id for fw")

    episodes = load_episodes_log(EPISODES_LOG_PATH)
    if not episodes:
        raise RuntimeError("No episodes found in data/folded_world_episodes.json")
    if target_post_id.lower() in {"", "latest"}:
        ep = episodes[-1]
    else:
        matches = [item for item in episodes if str(item.get("fb_post_id") or "").strip() == target_post_id]
        if not matches:
            raise RuntimeError(f"Episode with fb_post_id={target_post_id} not found in data/folded_world_episodes.json")
        ep = matches[-1]

    post_id = str(ep.get("fb_post_id") or "").strip()
    old_comment_id = str(ep.get("fb_comment_id") or "").strip()
    raw_url = str(ep.get("article_url") or "").strip()
    if not post_id or not raw_url:
        raise RuntimeError(f"Episode {ep.get('episode')} missing fb_post_id or article_url")

    utm_url = build_fb_utm_url(raw_url, "fw", "comment1", str(ep.get("episode") or "fw"), overwrite=True)
    if session.get(utm_url, timeout=20, allow_redirects=True).status_code != 200:
        raise RuntimeError(f"Article URL did not return HTTP 200: {utm_url}")

    posted_log_path = get_posted_log_path("acc2", Path("data"))
    posted_records = json.loads(posted_log_path.read_text(encoding="utf-8")) if posted_log_path.exists() else []
    matched_record = None
    for rec in posted_records:
        if isinstance(rec, dict) and str(rec.get("post_id") or "").strip() == post_id:
            matched_record = rec

    existing_text = str(
        (matched_record or {}).get("first_comment_text") or "Full financial breakdown and reporting context here:"
    ).strip()
    if utm_url in existing_text:
        new_message = existing_text
    elif existing_text.endswith(":"):
        new_message = f"{existing_text} {utm_url}"
    else:
        new_message = f"{existing_text}\n\n{utm_url}"

    pages_res = composio_mcp_call(
        session,
        comp_key,
        "COMPOSIO_MULTI_EXECUTE_TOOL",
        {"tools": [{"tool_slug": "FACEBOOK_LIST_MANAGED_PAGES", "arguments": {}}]},
    )
    raw_pages = (((pages_res.get("data") or {}).get("results") or [{}])[0].get("response") or {}).get("data") or {}
    pages = raw_pages.get("data") or [] if isinstance(raw_pages, dict) else (raw_pages if isinstance(raw_pages, list) else [])
    page_token = ""
    for p in pages:
        if str(p.get("id") or "").strip() == page_id:
            page_token = str(p.get("access_token") or "").strip()
            break
    if not page_token:
        raise RuntimeError(f"Could not resolve Page Access Token for page_id={page_id}")

    mode = "reposted"
    final_comment_id = ""
    if old_comment_id:
        edit_resp = session.post(
            f"https://graph.facebook.com/v22.0/{old_comment_id}",
            data={"message": new_message, "access_token": page_token},
            timeout=30,
        )
        if edit_resp.status_code == 200:
            mode = "edited"
            final_comment_id = old_comment_id
        else:
            session.delete(
                f"https://graph.facebook.com/v22.0/{old_comment_id}",
                params={"access_token": page_token},
                timeout=30,
            )

    if not final_comment_id:
        post_resp = session.post(
            f"https://graph.facebook.com/v22.0/{post_id}/comments",
            data={"message": new_message, "access_token": page_token},
            timeout=30,
        )
        if post_resp.status_code != 200:
            raise RuntimeError(f"Facebook comment repost failed ({post_resp.status_code}): {post_resp.text[:300]}")
        final_comment_id = str(post_resp.json().get("id") or "").strip()

    verify_resp = session.get(
        f"https://graph.facebook.com/v22.0/{final_comment_id}",
        params={"fields": "id,message", "access_token": page_token},
        timeout=30,
    )
    if verify_resp.status_code != 200:
        raise RuntimeError(f"Facebook comment verify failed ({verify_resp.status_code}): {verify_resp.text[:300]}")
    verified_message = str(verify_resp.json().get("message") or "")
    if utm_url not in verified_message:
        raise RuntimeError(f"Verified comment missing UTM URL: {verified_message}")

    ep["fb_comment_id"] = final_comment_id
    ep["article_url"] = utm_url
    save_episode_record(ep, EPISODES_LOG_PATH)

    if matched_record is not None:
        matched_record["article_url"] = utm_url
        matched_record["first_comment_text"] = new_message
        matched_record["has_link"] = True
        posted_log_path.write_text(json.dumps(posted_records, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    out = {
        "status": "ok",
        "mode": mode,
        "post_id": post_id,
        "comment_id": final_comment_id,
        "verified_message": verified_message,
        "timestamp": utc_now_iso(),
    }
    emit_json_result(out)
    write_step_summary(
        f"### Folded World — Fix Facebook Comment #1\n"
        f"- **Mode:** `{mode}`\n"
        f"- **Post ID:** `{post_id}`\n"
        f"- **Comment ID:** `{final_comment_id}`\n"
        f"- **Verified Message:** {verified_message}"
    )
    return 0


def run_fix_yt_meta(
    session: requests.Session,
    video_id: str,
    new_title: str,
    new_description: str,
) -> int:
    """Update live YouTube Shorts title & description on @FoldedWorldv1 and sync episodes log."""
    clean_title = validate_and_clean_yt_title(new_title, ep_name=video_id)
    clean_desc = sanitize_yt_shorts_description(new_description)
    if URL_RE.search(clean_desc) or MWNWIRE_DOMAIN_RE.search(clean_desc):
        raise ValueError("Sanitized YouTube description still contains a blocked URL or domain.")

    yt_auth, yt_info = get_fw_youtube_auth(session)
    headers = {"Authorization": f"Bearer {yt_auth['token']}", "Accept": "application/json"}
    get_resp = session.get(
        "https://www.googleapis.com/youtube/v3/videos",
        params={"part": "snippet,status", "id": video_id},
        headers=headers,
        timeout=30,
    )
    if get_resp.status_code != 200:
        raise RuntimeError(f"YouTube videos.list failed ({get_resp.status_code}): {get_resp.text[:500]}")
    items = get_resp.json().get("items") or []
    if not items:
        raise RuntimeError(f"YouTube video_id={video_id} not found on @FoldedWorldv1")
    cur_snippet = items[0].get("snippet") or {}
    before_title = str(cur_snippet.get("title") or "")
    before_desc = str(cur_snippet.get("description") or "")

    updated_snippet: dict[str, Any] = {
        "title": clean_title,
        "description": clean_desc,
        "categoryId": str(cur_snippet.get("categoryId") or "25"),
        "defaultLanguage": str(cur_snippet.get("defaultLanguage") or "en-US"),
        "defaultAudioLanguage": str(cur_snippet.get("defaultAudioLanguage") or "en-US"),
    }
    if cur_snippet.get("tags") is not None:
        updated_snippet["tags"] = cur_snippet["tags"]

    put_resp = session.put(
        "https://www.googleapis.com/youtube/v3/videos",
        params={"part": "snippet"},
        headers={**headers, "Content-Type": "application/json; charset=UTF-8"},
        json={"id": video_id, "snippet": updated_snippet},
        timeout=30,
    )
    if put_resp.status_code != 200:
        raise RuntimeError(f"YouTube videos.update failed ({put_resp.status_code}): {put_resp.text[:500]}")

    put_snippet = (put_resp.json().get("snippet") or {}) if put_resp.text.strip() else {}
    live_title = str(put_snippet.get("title") or "")
    live_desc = str(put_snippet.get("description") or "")

    for attempt in range(4):
        verify_resp = session.get(
            "https://www.googleapis.com/youtube/v3/videos",
            params={"part": "snippet", "id": video_id},
            headers=headers,
            timeout=30,
        )
        if verify_resp.status_code == 200:
            ver_items = verify_resp.json().get("items") or []
            ver_snippet = (ver_items[0].get("snippet") or {}) if ver_items else {}
            cand_title = str(ver_snippet.get("title") or "")
            cand_desc = str(ver_snippet.get("description") or "")
            if cand_title == clean_title and not URL_RE.search(cand_desc) and not MWNWIRE_DOMAIN_RE.search(cand_desc):
                live_title = cand_title
                live_desc = cand_desc
                break
        if attempt < 3:
            time.sleep(2)

    if live_title != clean_title or URL_RE.search(live_desc) or MWNWIRE_DOMAIN_RE.search(live_desc):
        raise RuntimeError(
            f"Live verification failed for {video_id}: title={live_title!r}, desc={live_desc!r}"
        )

    episodes = load_episodes_log(EPISODES_LOG_PATH)
    for ep in episodes:
        if str(ep.get("yt_video_id") or "").strip() == video_id:
            ep["yt_title"] = live_title
            save_episode_record(ep, EPISODES_LOG_PATH)
            break

    out = {
        "status": "ok",
        "channel_id": yt_info.get("channel_id"),
        "video_id": video_id,
        "before_title": before_title,
        "before_description": before_desc,
        "live_title": live_title,
        "live_description": live_desc,
        "timestamp": utc_now_iso(),
    }
    emit_json_result(out)
    write_step_summary(
        f"### Folded World — Fix YouTube Metadata\n"
        f"- **Video ID:** `{video_id}`\n"
        f"- **Title:** `{live_title}`\n"
        f"- **URLs / mwnwire.live:** `0`"
    )
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="Dual-platform Folded World Queue Publisher (FB Reels + YT Shorts).")
    ap.add_argument("--queue-folder-name", default="FoldedWorld_Queue")
    ap.add_argument("--queue-folder-id", default=os.environ.get("GDRIVE_FOLDEDWORLD_QUEUE_FOLDER_ID") or DEFAULT_QUEUE_FOLDER_ID)
    ap.add_argument("--platform", choices=["both", "fb", "yt"], default="both")
    ap.add_argument("--privacy-status", choices=["public", "unlisted", "private"], default="public")
    ap.add_argument("--skip-jitter", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--test-thumbnail-latest", action="store_true", help="Test 9:16 thumbnail update on latest EP01")
    ap.add_argument("--apply-drive-thumb-file-id", default="", help="Download Drive file ID and apply as thumbnail to YT + FB")
    ap.add_argument("--thumb-yt-video-id", default="", help="Target YouTube video ID for --apply-drive-thumb-file-id")
    ap.add_argument("--thumb-fb-post-id", default="", help="Target Facebook post ID for --apply-drive-thumb-file-id")
    ap.add_argument("--keep-drive-thumb", action="store_true", help="Do not delete Drive thumbnail file after success")
    ap.add_argument("--fix-fb-comment-post-id", default="", help="Fix/update FB Comment #1 with article link for post_id (or 'latest')")
    ap.add_argument("--fix-yt-meta-video-id", default="", help="Update live YouTube video title & description on @FoldedWorldv1")
    ap.add_argument("--fix-yt-meta-title", default="", help="New clean YouTube title for --fix-yt-meta-video-id")
    ap.add_argument("--fix-yt-meta-desc", default="", help="New URL-free YouTube description for --fix-yt-meta-video-id")
    args = ap.parse_args()

    session = requests.Session()
    if args.fix_yt_meta_video_id.strip():
        return run_fix_yt_meta(
            session,
            args.fix_yt_meta_video_id.strip(),
            args.fix_yt_meta_title,
            args.fix_yt_meta_desc,
        )
    if args.fix_fb_comment_post_id.strip():
        return run_fix_fb_comment(session, args.fix_fb_comment_post_id.strip())
    if args.test_thumbnail_latest:
        return run_test_thumbnail_latest(session)
    if args.apply_drive_thumb_file_id.strip():
        yt_id = args.thumb_yt_video_id.strip()
        fb_id = args.thumb_fb_post_id.strip()
        if not yt_id or not fb_id:
            episodes = load_episodes_log(EPISODES_LOG_PATH)
            if not episodes:
                raise RuntimeError("No episodes found in data/folded_world_episodes.json to resolve missing IDs")
            latest = episodes[-1]
            yt_id = yt_id or str(latest.get("yt_video_id") or "").strip()
            fb_id = fb_id or str(latest.get("fb_post_id") or "").strip()
        return run_apply_drive_thumbnail(
            session,
            args.apply_drive_thumb_file_id.strip(),
            yt_id,
            fb_id,
            delete_on_both_ok=not args.keep_drive_thumb,
            queue_folder_id=args.queue_folder_id,
        )
    ops_rules = load_ops_rules()
    channels = json.loads(Path("channels.json").read_text(encoding="utf-8"))
    fw_cfg = channels.get("fw") or {}
    fw_group = str(fw_cfg.get("account_group") or "acc2").strip().lower()
    fb_disabled = is_fb_disabled(ops_rules, ch_cfg=fw_cfg)
    fb_ops_paused = fb_disabled or (fw_group in get_paused_account_groups(ops_rules))
    fb_comment_paused = fb_disabled or (fw_group in get_comment_paused_account_groups(ops_rules))
    if args.platform == "fb" and fb_ops_paused:
        reason_lbl = "disabled" if fb_disabled else "paused"
        print(f"[OPS_RULES] Account group '{fw_group}' (fw) Facebook is {reason_lbl} — skipping Folded World FB publish.")
        emit_json_result({"status": reason_lbl, "platform": "fb", "account_group": fw_group, "timestamp": utc_now_iso()})
        write_step_summary(f"### Folded World Queue — Facebook {reason_lbl.title()}\n- `{fw_group}` Facebook is {reason_lbl} in `ops_rules.json`.")
        return 0
    if args.platform == "both" and fb_ops_paused:
        reason_lbl = "disabled" if fb_disabled else "paused"
        print(f"[OPS_RULES] Account group '{fw_group}' (fw) Facebook is {reason_lbl} — skipping Facebook; YouTube @FoldedWorldv1 & Instagram @mwnwire staging remain enabled.")

    # Pre-flight auth checks (OAuth GDrive first; fall back to dedicated GDRIVE_COMPOSIO_API_KEY, Drive-only)
    comp_drive = os.environ.get("GDRIVE_COMPOSIO_API_KEY", "").strip()
    drive_auth = get_gdrive_client(session, comp_drive)
    verify_drive_account(session, drive_auth)

    fb_page_id = ""
    fb_comp_key = ""
    if args.platform in ("both", "fb") and not fb_ops_paused:
        fb_page_id, fb_comp_key, _ = resolve_fw_facebook(channels)

    yt_auth: dict[str, str] = {}
    yt_info: dict[str, str] = {}
    if args.platform in ("both", "yt"):
        yt_auth, yt_info = get_fw_youtube_auth(session)

    q_folder_id = find_queue_folder_id(session, drive_auth, args.queue_folder_name, args.queue_folder_id)
    if not q_folder_id:
        payload = {
            "status": "idle",
            "reason": f"Queue folder '{args.queue_folder_name}' not found on Drive.",
            "verified_fb_page_id": fb_page_id or None,
            "verified_yt_channel_id": yt_info.get("channel_id") if yt_info else None,
            "timestamp": utc_now_iso(),
        }
        emit_json_result(payload)
        write_step_summary("### Folded World Queue — Idle\n- Queue folder not found on Drive.")
        return 0

    ready_list, pending_without_ready = scan_ready_episodes(session, drive_auth, q_folder_id)
    if not ready_list:
        payload = {
            "status": "idle",
            "reason": "No _READY.txt episodes found.",
            "pending_without_ready": pending_without_ready,
            "verified_fb_page_id": fb_page_id or None,
            "verified_yt_channel_id": yt_info.get("channel_id") if yt_info else None,
            "timestamp": utc_now_iso(),
        }
        emit_json_result(payload)
        write_step_summary(
            "### Folded World Queue — Idle\n"
            f"- **Verified FB `page_id`:** `{fb_page_id or 'skipped'}`\n"
            f"- **Verified YT `channel_id`:** `{yt_info.get('channel_id', 'skipped')}`\n"
            f"- **Pending without `_READY.txt`:** {', '.join(pending_without_ready) if pending_without_ready else 'none'}"
        )
        return 0

    episodes = load_episodes_log(EPISODES_LOG_PATH)
    yt_pacing: dict[str, Any] | None = None
    yt_cap_reached = False
    if args.platform in ("both", "yt"):
        yt_pacing = evaluate_fw_yt_daily_cap(episodes)
        yt_cap_reached = not bool(yt_pacing["allowed"])
        if yt_cap_reached:
            action_note = (
                "Extra YT Shorts uploads will be skipped after FB publish (yt_skipped_cap=True)."
                if (args.platform == "both" and not fb_ops_paused)
                else "Extra YT Shorts uploads will be deferred."
            )
            print(
                f"[YT PACING] Pacing blocked on @FoldedWorldv1: "
                f"stage={yt_pacing.get('stage')} (W{yt_pacing.get('week_number')}/D{yt_pacing.get('day_number')}), "
                f"{yt_pacing['recent_uploads']}/{yt_pacing['active_cap']} Shorts on {yt_pacing.get('vn_date')}, "
                f"slot={yt_pacing.get('current_slot_vn')} in {yt_pacing.get('selected_slots_vn')}, "
                f"reason={yt_pacing.get('block_reason') or yt_pacing.get('slot_decision')}, "
                f"hours_since_last={yt_pacing.get('hours_since_last_yt')}. {action_note}"
            )
            if args.platform == "yt":
                payload = {
                    "status": "deferred",
                    "reason": f"YouTube Shorts pacing blocked on @FoldedWorldv1 ({yt_pacing.get('block_reason') or 'cap'}).",
                    "yt_pacing": yt_pacing,
                    "verified_yt_channel_id": yt_info.get("channel_id") if yt_info else None,
                    "timestamp": utc_now_iso(),
                }
                emit_json_result(payload)
                write_step_summary(
                    "### Folded World Queue — YouTube Deferred (Pacing)\n"
                    f"- **Stage:** `{yt_pacing.get('stage')}` (Week `{yt_pacing.get('week_number')}`, Day `{yt_pacing.get('day_number')}`)\n"
                    f"- **Quota:** `{yt_pacing['recent_uploads']}/{yt_pacing['active_cap']}` on `{yt_pacing.get('vn_date')}`\n"
                    f"- **Slots:** current `{yt_pacing.get('current_slot_vn')}` | selected `{yt_pacing.get('selected_slots_vn')}`\n"
                    f"- **Reason:** `{yt_pacing.get('block_reason')}`"
                )
                return 0
        else:
            print(
                f"[YT PACING] @FoldedWorldv1 quota OK: "
                f"stage={yt_pacing.get('stage')} (W{yt_pacing.get('week_number')}/D{yt_pacing.get('day_number')}), "
                f"{yt_pacing['recent_uploads']}/{yt_pacing['active_cap']} Shorts on {yt_pacing.get('vn_date')}, "
                f"slot={yt_pacing.get('current_slot_vn')} in {yt_pacing.get('selected_slots_vn')} "
                f"({yt_pacing.get('slot_decision')})."
            )

    selected: tuple[dict[str, Any], list[dict[str, Any]]] | None = None
    cleaned_duplicates: list[str] = []
    deferred_yt_episodes: list[str] = []
    for cand_folder, cand_files in ready_list:
        cand_name = str(cand_folder.get("name") or cand_folder["id"])
        cand_id = str(cand_folder["id"])
        existing = find_existing_episode(episodes, cand_name, cand_id)
        need_fb = (args.platform in ("both", "fb")) and (not fb_ops_paused) and (not bool(existing and existing.get("fb_published")))
        already_yt_done = bool(existing and (existing.get("yt_published") or existing.get("yt_skipped_cap")))
        need_yt_raw = args.platform in ("both", "yt") and not already_yt_done
        need_yt = need_yt_raw and (not yt_cap_reached)
        if not need_fb and not need_yt:
            if need_yt_raw and yt_cap_reached:
                if args.platform == "both" and (not fb_ops_paused) and existing and existing.get("fb_published"):
                    mark_yt_skipped_cap(existing, yt_pacing)
                    if not args.dry_run:
                        save_episode_record(existing, EPISODES_LOG_PATH)
                        try:
                            drive_delete_folder(session, drive_auth, cand_id)
                            print(
                                f"[DRIVE] Auto-cleaned cap-skipped folder '{cand_name}' ({cand_id}) "
                                f"({existing['yt_skipped_reason']})"
                            )
                        except Exception as exc:
                            print(f"[DRIVE WARN] Could not delete cap-skipped folder '{cand_name}' ({cand_id}): {exc}")
                    cleaned_duplicates.append(cand_name)
                    continue
                print(
                    f"[YT PACING] Deferring '{cand_name}' ({cand_id}): "
                    f"YT daily cap reached ({yt_pacing['recent_uploads']}/{yt_pacing['active_cap']})."
                )
                deferred_yt_episodes.append(cand_name)
                continue
            if not args.dry_run and is_episode_drive_cleanup_ready(existing, fb_disabled=fb_disabled):
                try:
                    drive_delete_folder(session, drive_auth, cand_id)
                    print(f"[DRIVE] Auto-cleaned duplicate already-published folder '{cand_name}' ({cand_id})")
                except Exception as exc:
                    print(f"[DRIVE WARN] Could not delete duplicate folder '{cand_name}' ({cand_id}): {exc}")
            else:
                print(f"[QUEUE] Skipping already-published duplicate '{cand_name}' ({cand_id})")
            cleaned_duplicates.append(cand_name)
            continue
        selected = (cand_folder, cand_files)
        break

    if selected is None:
        if deferred_yt_episodes:
            payload = {
                "status": "deferred",
                "reason": "Ready episode(s) already published on FB; waiting for @FoldedWorldv1 daily YT Shorts cap window.",
                "deferred_yt_episodes": deferred_yt_episodes,
                "yt_pacing": yt_pacing,
                "cleaned_duplicates": cleaned_duplicates,
                "pending_without_ready": pending_without_ready,
                "verified_fb_page_id": fb_page_id or None,
                "verified_yt_channel_id": yt_info.get("channel_id") if yt_info else None,
                "timestamp": utc_now_iso(),
            }
            emit_json_result(payload)
            write_step_summary(
                "### Folded World Queue — Deferred (YT Daily Cap)\n"
                f"- **Deferred episodes:** {', '.join(deferred_yt_episodes)}\n"
                f"- **YT Pacing:** `{yt_pacing['recent_uploads']}/{yt_pacing['active_cap']}` in rolling `{yt_pacing['window_hours']}h`"
            )
            return 0
        payload = {
            "status": "idle",
            "reason": "All _READY.txt episodes were already published (duplicates skipped/cleaned).",
            "cleaned_duplicates": cleaned_duplicates,
            "pending_without_ready": pending_without_ready,
            "verified_fb_page_id": fb_page_id or None,
            "verified_yt_channel_id": yt_info.get("channel_id") if yt_info else None,
            "timestamp": utc_now_iso(),
        }
        emit_json_result(payload)
        write_step_summary(
            "### Folded World Queue — Idle (Duplicates Cleaned)\n"
            f"- **Cleaned/skipped duplicates:** {', '.join(cleaned_duplicates) if cleaned_duplicates else 'none'}\n"
            f"- **Pending without `_READY.txt`:** {', '.join(pending_without_ready) if pending_without_ready else 'none'}"
        )
        return 0

    folder, files = selected
    ep_name = str(folder.get("name") or folder["id"])
    folder_id = str(folder["id"])
    print(f"[QUEUE] Processing episode: {ep_name} ({folder_id})")

    manifest_file = next((f for f in files if (f.get("name") or "").lower() == "manifest.json"), None)
    manifest = (
        json.loads(drive_download_bytes(session, drive_auth, manifest_file["id"]).decode("utf-8-sig"))
        if manifest_file
        else {}
    )
    meta_file = next((f for f in files if (f.get("name") or "").lower() in ("metadata.json", "meta.json")), None)
    if not meta_file:
        raise RuntimeError(f"Episode '{ep_name}' is missing metadata.json / meta.json")
    meta = json.loads(drive_download_bytes(session, drive_auth, meta_file["id"]).decode("utf-8-sig"))

    parts = sort_part_files(files)
    single_mp4 = next((f for f in files if (f.get("name") or "").lower().endswith(".mp4")), None)
    if not parts and not single_mp4:
        raise RuntimeError(f"Episode '{ep_name}' has no *.partNNN or .mp4 files")

    integrity = resolve_episode_integrity(manifest, meta, parts=parts, ep_name=ep_name)
    expected_sha256 = integrity["expected_sha256"]
    expected_bytes = integrity["expected_bytes"]

    fb_meta = meta.get("facebook") if isinstance(meta.get("facebook"), dict) else meta
    yt_raw_meta = meta.get("youtube") if isinstance(meta.get("youtube"), dict) else meta

    in_warmup = is_channel_in_nolink_warmup("fw", {}, channels, datetime.now(timezone.utc))
    yt_article_url = str(yt_raw_meta.get("article_url") or meta.get("article_url") or fb_meta.get("article_url") or "").strip()
    yt_meta = build_yt_meta(yt_raw_meta, meta, ep_name, yt_article_url)
    try:
        fb_payload = build_fb_meta(fb_meta, yt_raw_meta, meta, ep_name)
        fb_caption = fb_payload["caption"]
        fb_title = fb_payload["title"]
    except ValueError:
        if not fb_ops_paused:
            raise
        fb_title = yt_meta["title"]
        fb_caption = sanitize_caption(str(fb_meta.get("caption") or meta.get("caption") or meta.get("summary") or ""))
    ep_summary = str(meta.get("summary") or fb_meta.get("summary") or yt_raw_meta.get("summary") or "").strip()
    fb_comment, fb_article_url, fb_has_link = build_fb_comment(fb_meta, meta, in_warmup, episode_slug=ep_name)
    yt_article_url = str(yt_raw_meta.get("article_url") or meta.get("article_url") or fb_article_url).strip()

    rec = find_existing_episode(episodes, ep_name, folder_id, sha256=expected_sha256) or {
        "episode": ep_name,
        "episode_folder_id": folder_id,
        "fb_published": False,
        "yt_published": False,
        "fb_post_id": None,
        "fb_comment_id": None,
        "yt_video_id": None,
        "yt_comment_id": None,
        "article_url": yt_article_url or fb_article_url,
        "sha256": expected_sha256,
        "bytes": 0,
        "published_at": None,
    }
    rec["fb_title"] = fb_title
    rec["fb_caption"] = fb_caption
    if ep_summary:
        rec["summary"] = ep_summary
    sha_need_fb = (args.platform in ("both", "fb")) and (not fb_ops_paused) and (not bool(rec.get("fb_published")))
    sha_need_yt = (args.platform in ("both", "yt")) and (not bool(rec.get("yt_published") or rec.get("yt_skipped_cap")))
    if not sha_need_fb and not sha_need_yt:
        print(f"[QUEUE] Skipping SHA-256 duplicate '{ep_name}' ({expected_sha256[:12]}): already published.")
        if not args.dry_run and is_episode_drive_cleanup_ready(rec, fb_disabled=fb_disabled):
            try:
                drive_delete_folder(session, drive_auth, folder_id)
                print(f"[DRIVE] Auto-cleaned SHA-256 duplicate folder '{ep_name}' ({folder_id})")
            except Exception as exc:
                print(f"[DRIVE WARN] Could not delete duplicate folder '{ep_name}': {exc}")
        emit_json_result({
            "status": "idle",
            "reason": f"Episode '{ep_name}' matches already-published sha256 {expected_sha256[:12]}.",
            "timestamp": utc_now_iso(),
        })
        return 0

    with tempfile.TemporaryDirectory(prefix="fw_queue_") as tmpdir:
        tmp_path = Path(tmpdir)
        out_mp4 = tmp_path / f"{re.sub(r'[^A-Za-z0-9_.-]+', '_', ep_name)}.mp4"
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
        if expected_sha256 and actual_sha256 != expected_sha256:
            raise RuntimeError(f"SHA-256 mismatch for '{ep_name}': expected {expected_sha256}, got {actual_sha256}")
        if expected_bytes is not None and int(expected_bytes) != total_bytes:
            raise RuntimeError(f"Byte-size mismatch for '{ep_name}': expected {expected_bytes}, got {total_bytes}")
        if total_bytes <= 0:
            raise RuntimeError(f"Downloaded empty MP4 for '{ep_name}'")
        if expected_sha256:
            print(f"[VERIFY] SHA-256 OK ({total_bytes} bytes): {actual_sha256}")
        else:
            print(f"[VERIFY] Byte-size OK ({total_bytes} bytes; computed sha256={actual_sha256[:12]})")
            dup_rec = find_existing_episode(episodes, "", "", sha256=actual_sha256)
            if dup_rec is not None:
                dup_need_fb = (args.platform in ("both", "fb")) and (not fb_ops_paused) and (not bool(dup_rec.get("fb_published")))
                dup_need_yt = (args.platform in ("both", "yt")) and (not bool(dup_rec.get("yt_published") or dup_rec.get("yt_skipped_cap")))
                if not dup_need_fb and not dup_need_yt:
                    print(f"[QUEUE] Skipping post-download SHA-256 duplicate '{ep_name}' ({actual_sha256[:12]}): already published.")
                    if not args.dry_run and is_episode_drive_cleanup_ready(dup_rec, fb_disabled=fb_disabled):
                        try:
                            drive_delete_folder(session, drive_auth, folder_id)
                            print(f"[DRIVE] Auto-cleaned SHA-256 duplicate folder '{ep_name}' ({folder_id})")
                        except Exception as exc:
                            print(f"[DRIVE WARN] Could not delete duplicate folder '{ep_name}': {exc}")
                    emit_json_result({
                        "status": "idle",
                        "reason": f"Episode '{ep_name}' matches already-published sha256 {actual_sha256[:12]}.",
                        "timestamp": utc_now_iso(),
                    })
                    return 0
        rec["sha256"] = actual_sha256
        rec["bytes"] = total_bytes

        thumb_plan = resolve_platform_thumbnails(files)
        thumb_path: Path | None = None
        thumb_mime = "image/jpeg"
        thumb_file = thumb_plan["fb_thumb_file"]
        if thumb_file:
            try:
                t_bytes = drive_download_bytes(session, drive_auth, thumb_file["id"])
                if 0 < len(t_bytes) <= MAX_THUMBNAIL_BYTES:
                    thumb_path = tmp_path / thumb_file["name"]
                    thumb_path.write_bytes(t_bytes)
                    thumb_mime = "image/png" if thumb_file["name"].lower().endswith(".png") else "image/jpeg"
                    print(f"[FB/YT] Using cover: {thumb_file['name']} ({len(t_bytes)} bytes)")
                else:
                    print(f"[THUMBNAIL WARN] Skipping '{thumb_file['name']}': size {len(t_bytes)} exceeds {MAX_THUMBNAIL_BYTES}")
            except Exception as exc:
                print(f"[THUMBNAIL WARN] Could not download thumbnail: {exc}")

        ig_cover_bytes: bytes | None = None
        ig_cover_src_name = ""
        ig_thumb_file = thumb_plan["ig_thumb_file"]
        if thumb_plan["ig_source"] == "dedicated" and ig_thumb_file:
            try:
                ig_bytes = drive_download_bytes(session, drive_auth, ig_thumb_file["id"])
                if 0 < len(ig_bytes) <= IG_MAX_COVER_BYTES:
                    ig_cover_bytes = ig_bytes
                    ig_cover_src_name = str(ig_thumb_file.get("name") or "thumbnail_ig.jpg")
                    print(f"[IG] Using dedicated cover: {ig_cover_src_name} ({len(ig_bytes)} bytes)")
                else:
                    print(f"[IG THUMBNAIL WARN] Skipping '{ig_thumb_file['name']}': size {len(ig_bytes)} exceeds {IG_MAX_COVER_BYTES}")
            except Exception as exc:
                print(f"[IG THUMBNAIL WARN] Could not download dedicated IG cover: {exc}")
            if ig_cover_bytes is None and thumb_path and thumb_path.exists():
                ig_cover_bytes = thumb_path.read_bytes()
                ig_cover_src_name = thumb_path.name
                print(f"[IG] Fallback cover: {ig_cover_src_name} (dedicated cover unavailable)")
        elif thumb_plan["ig_source"] == "fallback" and thumb_path and thumb_path.exists():
            ig_cover_bytes = thumb_path.read_bytes()
            ig_cover_src_name = thumb_path.name
            print(f"[IG] Fallback cover: {ig_cover_src_name}")
        else:
            print("[IG] No cover image found in Drive folder")

        if ig_cover_bytes is not None and not args.dry_run:
            try:
                _, ig_cover_url, ig_used_name = stage_ig_cover_image(ep_name, ig_cover_bytes, ig_cover_src_name)
                rec["ig_thumbnail_used"] = ig_used_name
                rec["ig_cover_url"] = ig_cover_url
                print(f"[IG] Staged cover URL: {ig_cover_url}")
            except Exception as exc:
                print(f"[IG THUMBNAIL WARN] Could not stage IG cover: {exc}")

        if args.dry_run:
            payload = {
                "status": "dry_run_ok",
                "episode": ep_name,
                "bytes": total_bytes,
                "sha256": actual_sha256,
                "verified_fb_page_id": fb_page_id or None,
                "verified_yt_channel_id": yt_info.get("channel_id") if yt_info else None,
                "fb_in_warmup": in_warmup,
                "fb_ops_paused": fb_ops_paused,
                "fb_comment_paused": fb_comment_paused,
                "fb_already_published": bool(rec.get("fb_published")),
                "yt_already_published": bool(rec.get("yt_published")),
                "yt_deferred_by_cap": yt_cap_reached,
                "yt_pacing": yt_pacing,
                "fb_yt_thumbnail": thumb_file["name"] if thumb_file else None,
                "ig_cover_source": thumb_plan["ig_source"],
                "ig_thumbnail_used": thumb_plan["ig_thumbnail_used"],
                "timestamp": utc_now_iso(),
            }
            emit_json_result(payload)
            write_step_summary(
                f"### Folded World Queue — Dry Run OK\n"
                f"- **Episode:** `{ep_name}` ({total_bytes} bytes)\n"
                f"- **SHA-256:** `{actual_sha256}`\n"
                f"- **FB `page_id`:** `{fb_page_id or 'skipped'}` | **YT `channel_id`:** `{yt_info.get('channel_id', 'skipped')}`"
            )
            return 0

        jitter_sec = compute_fw_jitter_seconds(args.skip_jitter, extra_yt=False)
        if jitter_sec > 0:
            print(f"[JITTER] Sleeping {jitter_sec}s (~{jitter_sec / 60:.1f} min) before publishing...")
            time.sleep(jitter_sec)

        fb_error: str | None = None
        yt_error: str | None = None
        fb_published_this_run = False

        # 1. Facebook Reels (fw / acc2)
        if args.platform in ("both", "fb") and not fb_ops_paused and not rec.get("fb_published"):
            try:
                if fb_has_link and fb_article_url:
                    check_url_http_200(session, fb_article_url)
                cleanup_old_release_assets(max_age_hours=24)
                video_url = upload_mp4_to_release(out_mp4)
                print(f"[FB UPLOAD] Release asset URL: {video_url}")
                rec["fb_video_url"] = video_url
                save_episode_record(rec, EPISODES_LOG_PATH)
                post_id = publish_reel_via_composio(
                    session, fb_comp_key, fb_page_id, video_url, fb_title, fb_caption, mp4_path=out_mp4
                )
                print(f"[FB PUBLISHED] post_id={post_id}")

                now_iso = utc_now_iso()
                rec["fb_published"] = True
                fb_published_this_run = True
                rec["fb_post_id"] = post_id
                rec["fb_video_url"] = video_url
                rec["fb_published_at"] = now_iso
                rec["published_at"] = rec.get("published_at") or now_iso
                save_episode_record(rec, EPISODES_LOG_PATH)

                acc2_log_path = get_posted_log_path("acc2", Path("data"))
                append_json_record(
                    acc2_log_path,
                    {
                        "channel": "fw",
                        "page_id": fb_page_id,
                        "post_id": post_id,
                        "account_group": "acc2",
                        "video_url": video_url,
                        "article_url": fb_article_url,
                        "title": fb_title,
                        "first_comment_text": "",
                        "has_link": False,
                        "source": "folded_world_queue",
                        "posted_at": now_iso,
                    },
                )

                fb_thumb_ok = False
                if thumb_path and thumb_path.exists():
                    try:
                        fb_t_res = upload_fb_reel_thumbnail(session, fb_comp_key, fb_page_id, post_id, thumb_path, thumb_mime)
                        fb_thumb_ok = bool(fb_t_res.get("ok"))
                        if fb_thumb_ok:
                            print(f"[FB THUMBNAIL] Uploaded {thumb_path.name}")
                        else:
                            print(f"[FB THUMBNAIL WARN] Non-fatal thumbnail error: {fb_t_res}")
                    except Exception as exc:
                        print(f"[FB THUMBNAIL WARN] Non-fatal thumbnail error: {exc}")
                rec["fb_thumbnail_ok"] = fb_thumb_ok
                save_episode_record(rec, EPISODES_LOG_PATH)

                comment_id = ""
                if fb_comment and fb_comment_paused:
                    print(f"[OPS_RULES] Comments paused for '{fw_group}'; skipping FB first comment for post_id={post_id}.")
                    fb_comment = ""
                    fb_has_link = False
                elif fb_comment:
                    try:
                        comment_delay = 30 if args.skip_jitter else random.randint(180, 300)
                        print(f"[FB COMMENT] Waiting {comment_delay}s (warmup={in_warmup}, has_link={fb_has_link})...")
                        time.sleep(comment_delay)
                        comment_id = post_first_comment(session, fb_comp_key, fb_page_id, post_id, fb_comment)
                        print(f"[FB COMMENT] Posted comment_id={comment_id or 'unknown'}")
                        rec["fb_comment_id"] = comment_id or None
                        save_episode_record(rec, EPISODES_LOG_PATH)
                        if acc2_log_path.exists():
                            acc2_items = json.loads(acc2_log_path.read_text(encoding="utf-8"))
                            if isinstance(acc2_items, list):
                                for item in reversed(acc2_items):
                                    if isinstance(item, dict) and str(item.get("post_id") or "") == str(post_id):
                                        item["first_comment_text"] = fb_comment
                                        item["has_link"] = bool(fb_has_link)
                                        break
                                acc2_log_path.write_text(json.dumps(acc2_items, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
                    except Exception as c_exc:
                        print(f"[FB COMMENT WARN] Non-fatal comment error after publish (post_id={post_id}): {c_exc}")
            except Exception as exc:
                fb_error = str(exc)
                print(f"[FB ERROR] {fb_error}", file=sys.stderr)
                traceback.print_exc()
        elif args.platform in ("both", "fb") and fb_ops_paused:
            print(f"[OPS_RULES] Facebook publishing skipped for '{fw_group}' (paused in ops_rules.json).")
        elif args.platform in ("both", "fb"):
            print(f"[FB SKIP] Already published in prior run (post_id={rec.get('fb_post_id')})")

        # 2. YouTube Shorts (@FoldedWorldv1)
        yt_deferred = False
        yt_skipped_cap = False
        if args.platform in ("both", "yt") and not rec.get("yt_published"):
            if yt_cap_reached:
                if (not fb_ops_paused) and apply_yt_cap_skip_after_fb(rec, args.platform, yt_cap_reached, yt_pacing):
                    yt_skipped_cap = True
                    save_episode_record(rec, EPISODES_LOG_PATH)
                    print(
                        f"[YT PACING] Skipping YouTube Shorts backfill for '{ep_name}' "
                        f"({rec.get('yt_skipped_reason')}): Facebook published; marking yt_skipped_cap=True "
                        "and cleaning Drive folder."
                    )
                else:
                    yt_deferred = True
                    print(
                        f"[YT PACING] Deferring YouTube Shorts upload for '{ep_name}': "
                        f"stage={yt_pacing.get('stage')}, {yt_pacing['recent_uploads']}/{yt_pacing['active_cap']} "
                        f"on {yt_pacing.get('vn_date')}, slot={yt_pacing.get('current_slot_vn')} in "
                        f"{yt_pacing.get('selected_slots_vn')}, reason={yt_pacing.get('block_reason')}. "
                        "Drive folder retained for next YT slot."
                    )
            else:
                try:
                    if fb_published_this_run:
                        yt_extra_jitter = compute_fw_jitter_seconds(args.skip_jitter, extra_yt=True)
                        if yt_extra_jitter > 0:
                            print(f"[YT JITTER] Sleeping {yt_extra_jitter}s (~{yt_extra_jitter / 60:.1f} min) before YouTube Shorts upload...")
                            time.sleep(yt_extra_jitter)
                    yt_video_id = upload_youtube_video_resumable(
                        session, yt_auth, out_mp4, yt_meta, privacy_status=args.privacy_status
                    )
                    print(f"[YT PUBLISHED] video_id={yt_video_id} (https://youtu.be/{yt_video_id})")

                    now_iso = utc_now_iso()
                    rec["yt_published"] = True
                    rec["yt_published_at"] = now_iso
                    rec["yt_video_id"] = yt_video_id
                    rec["yt_watch_url"] = f"https://youtu.be/{yt_video_id}"
                    rec["yt_comment_id"] = None
                    rec["yt_title"] = yt_meta["title"]
                    rec["utm_campaign"] = "folded_world"
                    rec["format"] = "9:16"
                    rec["published_at"] = rec.get("published_at") or now_iso
                    save_episode_record(rec, EPISODES_LOG_PATH)

                    yt_thumb_ok = False
                    if thumb_path and thumb_path.exists():
                        try:
                            wait_for_youtube_video_processed(session, yt_auth, yt_video_id)
                            upload_youtube_thumbnail_verified(session, yt_auth, yt_video_id, thumb_path, thumb_mime)
                            yt_thumb_ok = True
                            print(f"[YT THUMBNAIL] Uploaded {thumb_path.name}")
                        except Exception as exc:
                            print(f"[YT THUMBNAIL WARN] Non-fatal thumbnail error: {exc}")
                    rec["yt_thumbnail_ok"] = yt_thumb_ok

                    if yt_meta.get("first_comment"):
                        print("[YT COMMENT] Skipping first comment on YouTube Shorts (disabled by policy).")

                    save_episode_record(rec, EPISODES_LOG_PATH)

                    if not rec.get("fb_video_url"):
                        try:
                            cleanup_old_release_assets(max_age_hours=24)
                            rec["fb_video_url"] = upload_mp4_to_release(out_mp4)
                            save_episode_record(rec, EPISODES_LOG_PATH)
                            print(f"[IG STAGE] Staged release asset URL for @mwnwire IG: {rec['fb_video_url']}")
                        except Exception as rel_exc:
                            print(f"[IG STAGE WARN] Non-fatal release asset staging error: {rel_exc}")
                except Exception as exc:
                    yt_error = str(exc)
                    print(f"[YT ERROR] {yt_error}", file=sys.stderr)
                    traceback.print_exc()
        elif args.platform in ("both", "yt"):
            print(f"[YT SKIP] Already published in prior run (video_id={rec.get('yt_video_id')})")

        drive_deleted = False
        if is_episode_drive_cleanup_ready(rec, fb_disabled=fb_disabled):
            drive_delete_folder(session, drive_auth, folder_id)
            drive_deleted = True
            print(f"[DRIVE] Permanently deleted episode folder '{ep_name}' ({folder_id})")
            for dup_folder, _ in ready_list:
                dup_id = str(dup_folder.get("id") or "")
                dup_name = str(dup_folder.get("name") or "")
                if dup_id and dup_id != folder_id and dup_name == ep_name:
                    try:
                        drive_delete_folder(session, drive_auth, dup_id)
                        print(f"[DRIVE] Permanently deleted duplicate sibling folder '{dup_name}' ({dup_id})")
                    except Exception as dup_exc:
                        print(f"[DRIVE WARN] Could not delete duplicate sibling '{dup_name}' ({dup_id}): {dup_exc}")

        has_error = bool(fb_error or yt_error)
        status = (
            ("partial_failure" if (rec.get("fb_published") or rec.get("yt_published")) else "failed")
            if has_error
            else "published"
        )
        payload = {
            "status": status,
            "episode": ep_name,
            "fb_published": bool(rec.get("fb_published")),
            "fb_post_id": rec.get("fb_post_id"),
            "fb_error": fb_error,
            "yt_published": bool(rec.get("yt_published")),
            "yt_video_id": rec.get("yt_video_id"),
            "yt_deferred": yt_deferred,
            "yt_skipped_cap": yt_skipped_cap,
            "yt_skipped_reason": rec.get("yt_skipped_reason"),
            "yt_pacing": yt_pacing,
            "yt_error": yt_error,
            "drive_deleted": drive_deleted,
            "timestamp": utc_now_iso(),
        }
        emit_json_result(payload)
        write_step_summary(
            f"### Folded World Queue — {status}\n"
            f"- **Episode:** `{ep_name}`\n"
            f"- **Facebook (`fw`):** `post_id={rec.get('fb_post_id')}`"
            + (f" (error: `{fb_error}`)" if fb_error else "")
            + f"\n- **YouTube (`@FoldedWorldv1`):** `video_id={rec.get('yt_video_id')}`"
            + (" (skipped by daily cap; Drive cleaned)" if yt_skipped_cap else "")
            + (" (deferred by daily cap)" if yt_deferred else "")
            + (f" (error: `{yt_error}`)" if yt_error else "")
            + f"\n- **Drive Deleted:** `{drive_deleted}`"
        )
        return 1 if has_error else 0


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
        write_step_summary(f"### Folded World Queue — Failed\n- **Error:** `{exc}`")
        sys.exit(1)
