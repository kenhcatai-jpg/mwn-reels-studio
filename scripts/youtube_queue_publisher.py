#!/usr/bin/env python3
"""
Unified Google Drive (MWN_YouTube_Queue) -> Dual-Platform Publisher:
- 16:9 Longform -> YouTube (@mwnwire / UC4FHLKLesqWHcQuDCQ_b9fw) + 16:9 thumbnail + YouTube Comment #1.
- 9:16 Shorts -> YouTube Shorts (@mwnwire) + Facebook Reels MWN Dispatch (mwnd / acc2)
  with mandatory 9:16 thumbnail/cover on both platforms and verified mwnwire.live Comment #1.

Features:
- Natural jitter (0-1800s) unless --skip-jitter or --dry-run is passed.
- Scans MWN_YouTube_Queue for subfolders containing _READY.txt (ignoring
  secrets.json, briefing_state.json, BROLL_Pool, and BGM_Library).
- Supports single .mp4 or multi-part *.part001, *.part002... binary merge with
  strict SHA-256 and total_bytes verification against manifest.json / meta.json.
- Enforces hard YouTube channel_id guard (UC4FHLKLesqWHcQuDCQ_b9fw) and clean FB captions (0 URLs).
- Deletes the Drive episode subfolder ONLY when all required steps succeed.
- Writes structured JSON to stdout and Markdown to $GITHUB_STEP_SUMMARY.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import random
import re
import shutil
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
from composio_auth import (  # noqa: E402
    get_posted_log_path,
    resolve_composio_key,
    resolve_live_page_id,
)
from drive_queue_common import (  # noqa: E402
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
    post_first_comment_verified,
    publish_reel_via_composio,
    resolve_platform_thumbnails,
    sanitize_caption,
    scan_ready_episodes,
    select_thumbnail_file,
    sort_part_files,
    upload_fb_reel_thumbnail,
    upload_mp4_to_release,
    upsert_posted_reel_record,
    utc_now_iso,
    verify_drive_account,
    write_step_summary,
)
from ops_rules import get_comment_paused_account_groups, get_paused_account_groups  # noqa: E402

EXPECTED_YT_CHANNEL_ID = "UC4FHLKLesqWHcQuDCQ_b9fw"
MWND_CHANNEL_KEY = "mwnd"
MWND_UTM_SOURCE = "fb_mwnd"
MWND_UTM_MEDIUM = "comment1"
MWND_UTM_CAMPAIGN = "mwn_dispatch"
MWN_REQUIRED_DOMAIN = "mwnwire.live"
URL_RE = re.compile(r"https?://[^\s]+", re.IGNORECASE)

YOUTUBE_OAUTH_TOKEN_URL = "https://www.googleapis.com/oauth2/v4/token"

IGNORED_QUEUE_NAMES = {"secrets.json", "briefing_state.json", "BROLL_Pool", "BGM_Library"}
UPLOAD_CHUNK_SIZE = 8 * 1024 * 1024  # 8 MiB
MAX_THUMBNAIL_BYTES = 2 * 1024 * 1024  # 2 MiB YouTube limit


def emit_json_result(payload: dict[str, Any]) -> None:
    print("=== YOUTUBE_QUEUE_PUBLISHER_RESULT_JSON ===")
    print(json.dumps(payload, indent=2, ensure_ascii=False))
    print("=== END_RESULT_JSON ===")


def format_success_summary(payload: dict[str, Any]) -> str:
    published = payload.get("published")
    if isinstance(published, list) and len(published) > 1:
        lines = [
            f"### MWN Queue Publisher — Success ({len(published)} episodes)",
            f"- **Jitter (s):** `{payload.get('jitter_seconds')}`",
            f"- **Timestamp (UTC):** `{payload.get('timestamp')}`",
            "",
        ]
        for item in published:
            lines.extend([
                f"#### `{item.get('episode')}` (`{item.get('format')}`)",
                f"- **YouTube Video ID:** `{item.get('video_id') or 'N/A'}` | **Privacy:** `{item.get('privacy_status') or 'N/A'}` | **YT Thumb:** `{item.get('yt_thumbnail_ok')}`",
                f"- **Watch URL:** {item.get('watch_url') or 'N/A'}",
            ])
            if item.get("format") == "9:16":
                lines.append(
                    f"- **FB MWN Dispatch:** `post_id={item.get('fb_post_id') or 'N/A'}` | **FB Thumb:** `{item.get('fb_thumbnail_ok')}` | **FB Comment ID:** `{item.get('fb_comment_id') or 'N/A'}`"
                )
            lines.append(f"- **Drive Folder Deleted:** `{item.get('drive_deleted')}`")
            if item.get("related_video_id"):
                lines.append(
                    f"- **Attach Related Video (`{item.get('related_video_id')}`):** {item.get('studio_url')}"
                )
            lines.append("")
        return "\n".join(lines)
    lines = [
        "### MWN Queue Publisher — Success",
        f"- **Episode:** `{payload.get('episode')}` (`{payload.get('format') or '16:9'}`)",
        f"- **Channel:** `{payload.get('channel') or '@mwnwire'}`",
        f"- **YouTube Video ID:** `{payload.get('video_id') or 'N/A'}`",
        f"- **Privacy:** `{payload.get('privacy_status') or 'N/A'}`",
        f"- **Studio URL:** {payload.get('studio_url') or 'N/A'}",
        f"- **Watch URL:** {payload.get('watch_url') or 'N/A'}",
        f"- **Thumbnail:** `{payload.get('thumbnail_file')}` (YT OK: `{payload.get('yt_thumbnail_ok')}`)",
        f"- **First Comment ID (YT):** `{payload.get('comment_id') or 'skipped'}`",
    ]
    if payload.get("format") == "9:16":
        lines.extend([
            f"- **FB MWN Dispatch Post ID:** `{payload.get('fb_post_id') or 'N/A'}`",
            f"- **FB Thumbnail OK:** `{payload.get('fb_thumbnail_ok')}`",
            f"- **FB Comment #1 ID:** `{payload.get('fb_comment_id') or 'N/A'}` (has_link: `{payload.get('fb_comment_has_link')}`)",
            f"- **Article URL:** {payload.get('article_url') or 'N/A'}",
        ])
    lines.extend([
        f"- **Drive Folder Deleted:** `{payload.get('drive_deleted')}`",
        f"- **Jitter (s):** `{payload.get('jitter_seconds')}`",
        f"- **Timestamp (UTC):** `{payload.get('timestamp')}`",
    ])
    if payload.get("related_video_id"):
        lines.append(
            f"- **Attach Related Video (`{payload.get('related_video_id')}`):** {payload.get('studio_url')}"
        )
    return "\n".join(lines)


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


def format_dry_run_summary(payload: dict[str, Any]) -> str:
    slots = payload.get("published") or [payload]
    lines = [
        f"### MWN Queue Publisher — Dry Run OK ({len(slots)} slot(s))",
        f"- **Timestamp (UTC):** `{payload.get('timestamp')}`",
        "",
    ]
    for item in slots:
        lines.extend([
            f"#### `{item.get('episode')}` (`{item.get('format')}`)",
            f"- **MP4 Size:** `{item.get('mp4_size')}` bytes | **SHA-256:** `{item.get('sha256')}`",
            f"- **Thumbnail:** `{item.get('thumbnail_file')}` | **Privacy:** `{item.get('effective_privacy_status')}`",
            f"- **Already Published:** YT=`{item.get('already_yt_published')}`, FB=`{item.get('already_fb_published')}`",
        ])
        if item.get("format") == "9:16" and isinstance(item.get("fb_payload_preview"), dict):
            fbp = item["fb_payload_preview"]
            lines.append(f"- **FB MWN Dispatch Article:** {fbp.get('article_url')}")
        lines.append("")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Episode Assembly & Verification
# ---------------------------------------------------------------------------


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


def parse_meta_json(raw_bytes: bytes, manifest: dict[str, Any] | None = None) -> dict[str, Any]:
    meta = json.loads(raw_bytes.decode("utf-8-sig"))
    manifest = manifest or {}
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
    category = str(meta.get("category") or "").strip()
    category_id = str(meta.get("category_id") or meta.get("categoryId") or "25").strip() or "25"
    default_language = str(meta.get("default_language") or meta.get("defaultLanguage") or "en-US").strip() or "en-US"
    default_audio_language = (
        str(meta.get("default_audio_language") or meta.get("defaultAudioLanguage") or "en-US").strip() or "en-US"
    )
    raw_synth = meta.get("contains_synthetic_media")
    if raw_synth is None:
        raw_synth = meta.get("containsSyntheticMedia")
    if isinstance(raw_synth, bool):
        contains_synthetic_media = raw_synth
    elif isinstance(raw_synth, str):
        contains_synthetic_media = raw_synth.strip().lower() in ("true", "1", "yes")
    else:
        contains_synthetic_media = False
    related_video_id = str(meta.get("related_video_id") or meta.get("relatedVideoId") or "").strip() or None
    expected_sha256 = str(
        manifest.get("sha256")
        or meta.get("sha256")
        or meta.get("video_sha256")
        or meta.get("mp4_sha256")
        or meta.get("file_sha256")
        or ""
    ).strip().lower()
    raw_expected_bytes = manifest.get("total_bytes") if manifest.get("total_bytes") is not None else meta.get("total_bytes")
    expected_bytes = int(raw_expected_bytes) if raw_expected_bytes is not None else None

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

    first_comment = str(meta.get("first_comment") or meta.get("pinned_comment") or "").strip()
    include_elesurvivor = meta.get("include_elesurvivor")

    fb_obj = meta.get("facebook") if isinstance(meta.get("facebook"), dict) else {}
    fb_title = str(fb_obj.get("title") or meta.get("fb_title") or "").strip()
    fb_caption = str(fb_obj.get("caption") or meta.get("fb_caption") or meta.get("caption") or "").strip()
    fb_first_comment = str(
        fb_obj.get("first_comment")
        or fb_obj.get("pinned_comment")
        or meta.get("fb_first_comment")
        or ""
    ).strip()

    raw_article_url = str(
        fb_obj.get("article_url")
        or meta.get("article_url")
        or meta.get("story_url")
        or ""
    ).strip()
    if not raw_article_url:
        for cand_text in (fb_first_comment, first_comment, description):
            for match_url in URL_RE.findall(cand_text or ""):
                cleaned_u = re.sub(r"[.,!?;:]+$", "", match_url)
                if MWN_REQUIRED_DOMAIN in urllib.parse.urlparse(cleaned_u).netloc.lower():
                    raw_article_url = cleaned_u
                    break
            if raw_article_url:
                break
    if not raw_article_url:
        raw_article_url = extract_first_url(fb_first_comment) or extract_first_url(first_comment)

    return {
        "title": title[:100],
        "description": description[:5000],
        "tags": tags,
        "category": category,
        "category_id": category_id,
        "expected_sha256": expected_sha256,
        "expected_bytes": expected_bytes,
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
        "first_comment": first_comment,
        "include_elesurvivor": include_elesurvivor,
        "default_language": default_language,
        "default_audio_language": default_audio_language,
        "contains_synthetic_media": contains_synthetic_media,
        "related_video_id": related_video_id,
        "fb_title": fb_title,
        "fb_caption": fb_caption,
        "fb_first_comment": fb_first_comment,
        "article_url": raw_article_url,
    }


EMERGENCY_GEAR_RE = re.compile(
    r"\b(storm|tornado|hurricane|flood|blackout|outage|power\s*grid|grid|utility|wildfire|"
    r"blizzard|freeze|ice\s*storm|heatwave|emergency|severe\s*weather|earthquake|preparedness|"
    r"readiness|72-?hour|backup\s*power|survival|winter\s*storm|cold\s*snap)\b",
    re.IGNORECASE,
)


def _derive_episode_code(meta: dict[str, Any], episode_name: str) -> str:
    ep_code = str(meta.get("episode") or "").strip()
    if ep_code:
        return ep_code
    name = (episode_name or "").strip()
    if not name:
        return ""
    m = re.search(r"(?:^|_)((?:SH|EP)\d+)(?:_|$)", name, flags=re.IGNORECASE)
    if m:
        return m.group(1).upper()
    if re.match(r"^\d{4}-\d{2}-\d{2}(?:[_\-\s]|$)", name):
        return name
    return name.split("_")[0].strip() or name


def _load_episode_manifest(
    session: requests.Session,
    drive_auth: dict[str, str],
    files: list[dict[str, Any]],
) -> dict[str, Any]:
    manifest_file = next((f for f in files if (f.get("name") or "").lower() == "manifest.json"), None)
    if not manifest_file:
        return {}
    return json.loads(drive_download_bytes(session, drive_auth, manifest_file["id"]).decode("utf-8-sig"))


def _derive_utm_campaign(meta: dict[str, Any], episode_name: str) -> str:
    camp = str(meta.get("utm_campaign") or "").strip()
    if camp:
        return re.sub(r"[^A-Za-z0-9._-]+", "_", camp).strip("_") or "mwn_yt"
    ep = _derive_episode_code(meta, episode_name)
    if ep:
        return re.sub(r"[^A-Za-z0-9._-]+", "_", ep.lower()).strip("_") or "mwn_yt"
    return "mwn_yt"


def resolve_parent_watch_url(
    parent_episode: str | None,
    registry_path: Path = Path("data/youtube_episodes.json"),
) -> str | None:
    if not parent_episode or not registry_path.exists():
        return None
    target = parent_episode.strip().lower()
    if not target:
        return None
    try:
        data = json.loads(registry_path.read_text(encoding="utf-8"))
    except Exception:
        return None
    for item in (data.get("episodes") or []):
        if not isinstance(item, dict) or not item.get("video_id"):
            continue
        if str(item.get("episode") or "").strip().lower() == target:
            return str(item.get("watch_url") or f"https://youtu.be/{item['video_id']}").strip()
    return None


def enrich_youtube_description(
    meta: dict[str, Any],
    episode_name: str,
    registry_path: Path = Path("data/youtube_episodes.json"),
) -> tuple[str, str | None]:
    """Ensure standardized UTM footer links for 16:9 Longform, or URL-free Shorts description for 9:16."""
    desc = str(meta.get("description") or "").strip()
    fmt = meta.get("format") or "16:9"
    medium = "youtube_shorts" if fmt == "9:16" else "youtube_longform"
    campaign = _derive_utm_campaign(meta, episode_name)
    meta["utm_campaign"] = campaign

    parent_watch_url = None
    if fmt == "9:16":
        if meta.get("parent_episode"):
            parent_watch_url = resolve_parent_watch_url(meta.get("parent_episode"), registry_path=registry_path)
        if not parent_watch_url and meta.get("related_video_id"):
            parent_watch_url = f"https://youtu.be/{meta['related_video_id']}"

        # YouTube Shorts policy: strip ALL URLs and omit header/footer/UTM links;
        # keep only clean editorial/debate text + #Shorts.
        cleaned_lines: list[str] = []
        for ln in desc.splitlines():
            had_url = bool(URL_RE.search(ln))
            ln_clean = URL_RE.sub("", ln)
            ln_clean = re.sub(r"[ \t]{2,}", " ", ln_clean).strip()
            if had_url and (not ln_clean or re.match(r"^.{1,80}[:\-–—|]$", ln_clean)):
                continue
            cleaned_lines.append(ln_clean)
        desc = "\n".join(cleaned_lines)
        desc = re.sub(r"(?im)^(?:full breakdown|read more|source)\s*:?\s*$", "", desc)
        desc = re.sub(r"(?ims)\n*---\s*\nMeridian World News \(MWN\) Resources:\s*$", "", desc)
        desc = re.sub(r"\n{3,}", "\n\n", desc).strip()
        if "#shorts" not in desc.lower():
            desc = f"{desc}\n\n#Shorts".strip() if desc else "#Shorts"
        meta["description"] = desc[:5000]
        return meta["description"], parent_watch_url

    utm_qs = f"utm_source=youtube&utm_medium={urllib.parse.quote(medium)}&utm_campaign={urllib.parse.quote(campaign)}"
    alerts_url = f"https://mwnwire.live/alerts.html?{utm_qs}"
    home_url = f"https://mwnwire.live/?{utm_qs}"
    newsletter_url = f"https://mwnwire.live/?{utm_qs}#mwn-newsletter-box"
    elesurvivor_url = f"https://elesurvivor.com/?{utm_qs}"

    header_lines: list[str] = []
    footer_lines: list[str] = []
    desc_lower = desc.lower()

    if parent_watch_url and parent_watch_url.lower() not in desc_lower:
        header_lines.append(f"Full Briefing (Longform): {parent_watch_url}")
    if "mwnwire.live/alerts" not in desc_lower:
        header_lines.append(f"Free Live U.S. Weather Alerts & 72h Blackout Tool: {alerts_url}")
    if "mwnwire.live/?" not in desc_lower and "mwnwire.live\n" not in desc_lower and "https://mwnwire.live/" not in desc_lower:
        footer_lines.append(f"Full U.S. & World Briefings: {home_url}")
    if "#mwn-newsletter-box" not in desc_lower and "newsletter" not in desc_lower:
        footer_lines.append(f"7:00 AM U.S. Morning Briefing Newsletter: {newsletter_url}")

    haystack = " ".join([
        str(meta.get("title") or ""),
        str(meta.get("topic_arc") or ""),
        " ".join(meta.get("tags") or []),
        desc,
    ])
    should_include_gear = (
        meta.get("include_elesurvivor") is True
        or (meta.get("include_elesurvivor") is not False and bool(EMERGENCY_GEAR_RE.search(haystack)))
    )
    if should_include_gear and "elesurvivor.com" not in desc_lower:
        header_lines.append(f"Backup Power & Storm Gear (EleSurvivor — FTC Partner Link): {elesurvivor_url}")

    header_block = ("\n".join(header_lines) + "\n\n") if header_lines else ""
    footer_block = ("\n\n---\nMeridian World News (MWN) Resources:\n" + "\n".join(footer_lines)) if footer_lines else ""
    if header_block or footer_block:
        overhead = len(header_block) + len(footer_block)
        if len(desc) + overhead <= 5000:
            desc = (header_block + desc + footer_block).strip()
        else:
            max_base = max(0, 5000 - overhead - 3)
            desc = (header_block + desc[:max_base].rstrip() + "..." + footer_block)[:5000]

    meta["description"] = desc[:5000]
    return meta["description"], parent_watch_url


def build_first_comment_text(
    meta: dict[str, Any],
    episode_name: str,
    parent_watch_url: str | None = None,
) -> str:
    fmt = meta.get("format") or "16:9"
    if fmt == "9:16":
        return ""
    custom = str(meta.get("first_comment") or "").strip()
    if custom:
        return custom[:1000]
    medium = "youtube_longform_comment"
    campaign = _derive_utm_campaign(meta, episode_name)
    utm_qs = f"utm_source=youtube&utm_medium={urllib.parse.quote(medium)}&utm_campaign={urllib.parse.quote(campaign)}"
    alerts_url = f"https://mwnwire.live/alerts.html?{utm_qs}"
    newsletter_url = f"https://mwnwire.live/?{utm_qs}#mwn-newsletter-box"

    haystack = " ".join([
        str(meta.get("title") or ""),
        str(meta.get("topic_arc") or ""),
    ])
    if EMERGENCY_GEAR_RE.search(haystack):
        prompt_q = "How prepared is your state's power grid if a 72-hour outage hits this week — drop your state below."
    else:
        prompt_q = "What is the biggest impact you are seeing in your state right now — share your perspective below."

    return (
        f"{prompt_q}\n\n"
        f"Free live U.S. severe weather alerts & offline 72-hour blackout tool: {alerts_url}\n"
        f"Free 7:00 AM U.S. Morning Briefing: {newsletter_url}"
    )


def select_ready_slots(
    session: requests.Session,
    drive_auth: dict[str, str],
    ready_episodes: list[tuple[dict[str, Any], list[dict[str, Any]]]],
    max_longform: int = 1,
    max_shorts: int = 1,
    format_filter: str = "all",
    platform: str = "both",
    dry_run: bool = False,
) -> tuple[list[tuple[dict[str, Any], list[dict[str, Any]], dict[str, Any]]], list[str]]:
    """Select up to max_longform (16:9) and max_shorts (9:16) pending/partial episodes; clean completed duplicates."""
    selected: list[tuple[dict[str, Any], list[dict[str, Any]], dict[str, Any]]] = []
    cleaned_duplicates: list[str] = []
    longform_count = 0
    shorts_count = 0
    want_longform = format_filter in ("all", "16:9") and max_longform > 0 and platform in ("both", "yt")
    want_shorts = format_filter in ("all", "9:16") and max_shorts > 0

    for folder, files in ready_episodes:
        if (not want_longform or longform_count >= max_longform) and (not want_shorts or shorts_count >= max_shorts):
            break
        meta_file = next((f for f in files if (f.get("name") or "").lower() in ("meta.json", "metadata.json")), None)
        if not meta_file:
            print(f"[WARN] Skipping folder '{folder.get('name')}' — missing meta.json / metadata.json")
            continue
        try:
            manifest = _load_episode_manifest(session, drive_auth, files)
            meta = parse_meta_json(drive_download_bytes(session, drive_auth, meta_file["id"]), manifest=manifest)
        except Exception as exc:
            print(f"[WARN] Skipping folder '{folder.get('name')}' — invalid meta.json: {exc}")
            continue

        fmt = meta.get("format") or "16:9"
        ep_name = str(folder.get("name") or folder["id"])
        ep_folder_id = str(folder["id"])
        existing = find_existing_published_episode(ep_name, ep_folder_id, meta)
        if existing and is_episode_fully_complete(existing, fmt, platform=platform):
            if not dry_run and is_episode_fully_complete(existing, fmt, platform="both"):
                try:
                    drive_delete_folder(session, drive_auth, ep_folder_id)
                    print(f"[DRIVE] Auto-cleaned already-completed duplicate folder: {ep_name} ({ep_folder_id})")
                except Exception as cleanup_exc:
                    print(f"[WARN] Could not delete already-published Drive folder '{ep_name}': {cleanup_exc}")
            else:
                print(f"[IDEMPOTENCY] Skipping already-completed episode '{ep_name}'")
            cleaned_duplicates.append(ep_name)
            continue

        if fmt == "9:16":
            if want_shorts and shorts_count < max_shorts:
                selected.append((folder, files, meta))
                shorts_count += 1
        else:
            if want_longform and longform_count < max_longform:
                selected.append((folder, files, meta))
                longform_count += 1

    return selected, cleaned_duplicates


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
    ep_code = _derive_episode_code(meta, episode_name)
    norm_sha = str(meta.get("expected_sha256") or meta.get("sha256") or "").strip().lower()
    for item in episodes:
        if not isinstance(item, dict):
            continue
        has_any_pub = bool(item.get("video_id") or item.get("yt_published") or item.get("fb_published") or item.get("fb_post_id"))
        if not has_any_pub:
            continue
        if episode_folder_id and item.get("episode_folder_id") == episode_folder_id:
            return item
        if norm_sha and str(item.get("sha256") or "").strip().lower() == norm_sha:
            return item
        if ep_code and item.get("episode") == ep_code:
            if item.get("fb_published") or item.get("privacy_status") in ("public", "private"):
                return item
    return None


def is_episode_fully_complete(rec: dict[str, Any] | None, ep_format: str, platform: str = "both") -> bool:
    """Return True only when all required platform steps, thumbnails, and mandatory FB comment link succeeded."""
    if not isinstance(rec, dict):
        return False
    has_yt_vid = bool(rec.get("video_id"))
    yt_thumb_ok = bool(rec.get("yt_thumbnail_ok", True if (has_yt_vid and "yt_thumbnail_ok" not in rec) else False))
    yt_ok = has_yt_vid and yt_thumb_ok

    if ep_format != "9:16":
        return (platform in ("both", "yt")) and yt_ok

    fb_ok = bool(
        rec.get("fb_published")
        and rec.get("fb_post_id")
        and rec.get("fb_thumbnail_ok")
        and rec.get("fb_comment_id")
        and rec.get("fb_comment_has_link")
    )
    if platform == "both":
        return yt_ok and fb_ok
    if platform == "yt":
        return yt_ok
    if platform == "fb":
        return fb_ok
    return False


def record_published_episode(
    video_id: str | None,
    episode_name: str,
    meta: dict[str, Any],
    channel: str,
    registry_path: Path = Path("data/youtube_episodes.json"),
    episode_folder_id: str = "",
    comment_id: str | None = None,
    extra_fields: dict[str, Any] | None = None,
) -> dict[str, Any]:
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

    ep_code = _derive_episode_code(meta, episode_name)
    now_iso = utc_now_iso()

    idx = next(
        (
            i for i, item in enumerate(episodes)
            if isinstance(item, dict)
            and (
                (video_id and item.get("video_id") == video_id)
                or (episode_folder_id and item.get("episode_folder_id") == episode_folder_id)
                or (ep_code and item.get("episode") == ep_code)
            )
        ),
        None,
    )
    existing = dict(episodes[idx]) if idx is not None and isinstance(episodes[idx], dict) else {}
    eff_video_id = video_id or existing.get("video_id")

    record = dict(existing)
    record.update({
        "video_id": eff_video_id,
        "yt_published": bool(eff_video_id),
        "episode": ep_code,
        "episode_folder_id": episode_folder_id or existing.get("episode_folder_id") or None,
        "format": meta.get("format") or existing.get("format") or "16:9",
        "parent_episode": meta.get("parent_episode") or existing.get("parent_episode"),
        "related_video_id": meta.get("related_video_id") or existing.get("related_video_id"),
        "published_at": meta.get("_effective_publish_at") or existing.get("published_at") or now_iso,
        "uploaded_at": existing.get("uploaded_at") or now_iso,
        "title": meta.get("title") or existing.get("title") or "",
        "topic_arc": meta.get("topic_arc") or existing.get("topic_arc") or "",
        "intro_style": meta.get("intro_style") or existing.get("intro_style") or "",
        "stat_card_position": meta.get("stat_card_position") or existing.get("stat_card_position") or "",
        "utm_campaign": meta.get("utm_campaign") or existing.get("utm_campaign") or "",
        "duration_seconds": meta.get("duration_seconds") if meta.get("duration_seconds") is not None else existing.get("duration_seconds"),
        "resolution": meta.get("resolution") or existing.get("resolution") or "",
        "privacy_status": meta.get("privacy_status") or existing.get("privacy_status") or "public",
        "channel": channel or existing.get("channel") or "@mwnwire",
        "watch_url": f"https://youtu.be/{eff_video_id}" if eff_video_id else existing.get("watch_url"),
        "first_comment_id": comment_id if comment_id is not None else existing.get("first_comment_id"),
        "sha256": meta.get("sha256") or meta.get("expected_sha256") or existing.get("sha256"),
        "bytes": meta.get("bytes") if meta.get("bytes") is not None else existing.get("bytes"),
    })
    if extra_fields:
        for k, v in extra_fields.items():
            if v is not None or k not in record:
                record[k] = v

    if idx is not None:
        episodes[idx] = record
    else:
        episodes.append(record)

    data["updated_at"] = now_iso
    data["channel_handle"] = "@mwnwire"
    data["channel_id"] = EXPECTED_YT_CHANNEL_ID
    data["episodes"] = episodes
    registry_path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return record


def download_and_prepare_episode(
    session: requests.Session,
    access_token: Any,
    files: list[dict[str, Any]],
    work_dir: Path,
    preloaded_meta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if preloaded_meta is not None:
        meta = dict(preloaded_meta)
    else:
        meta_file = next((f for f in files if (f.get("name") or "").lower() in ("meta.json", "metadata.json")), None)
        if not meta_file:
            raise RuntimeError("Missing meta.json / metadata.json in episode folder.")
        manifest = _load_episode_manifest(session, access_token, files)
        meta = parse_meta_json(drive_download_bytes(session, access_token, meta_file["id"]), manifest=manifest)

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
    mp4_size = mp4_path.stat().st_size
    if meta.get("expected_bytes") is not None and int(meta["expected_bytes"]) != mp4_size:
        raise RuntimeError(
            f"Byte-size mismatch! expected={meta['expected_bytes']} actual={mp4_size}. "
            "Leaving Google Drive folder untouched."
        )
    meta["sha256"] = actual_sha256
    meta["bytes"] = mp4_size
    print(f"[VERIFY] SHA-256 & size OK ({mp4_size} bytes): {actual_sha256}")

    thumb_plan = resolve_platform_thumbnails(files)
    thumb_file = thumb_plan["yt_thumb_file"]
    if not thumb_file:
        raise RuntimeError("Missing required thumbnail image (thumbnail.jpg or *_thumbnail.jpg) in episode folder.")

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
        "thumb_plan": thumb_plan,
    }


# ---------------------------------------------------------------------------
# Composio MCP + YouTube Resumable Upload Helpers
# ---------------------------------------------------------------------------


def get_youtube_access_token(session: requests.Session) -> str:
    client_id = os.environ.get("YOUTUBE_CLIENT_ID", "").strip()
    client_secret = os.environ.get("YOUTUBE_CLIENT_SECRET", "").strip()
    refresh_token = os.environ.get("YOUTUBE_REFRESH_TOKEN", "").strip()
    if not (client_id and client_secret and refresh_token):
        raise RuntimeError(
            "Missing YouTube OAuth2 credentials (YOUTUBE_CLIENT_ID, YOUTUBE_CLIENT_SECRET, YOUTUBE_REFRESH_TOKEN)."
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
    if resp.status_code >= 400:
        raise RuntimeError(f"YouTube OAuth2 token refresh failed ({resp.status_code}): {resp.text[:500]}")
    tok = str(resp.json().get("access_token") or "").strip()
    if not tok:
        raise RuntimeError(f"YouTube OAuth2 response missing access_token: {resp.text[:500]}")
    return tok


def get_youtube_client(session: requests.Session, comp_key: str) -> dict[str, str]:
    if (
        os.environ.get("YOUTUBE_CLIENT_ID", "").strip()
        and os.environ.get("YOUTUBE_CLIENT_SECRET", "").strip()
        and os.environ.get("YOUTUBE_REFRESH_TOKEN", "").strip()
    ):
        print("[YOUTUBE][AUTH] Using direct Google OAuth2")
        return {"mode": "oauth", "token": get_youtube_access_token(session)}
    if comp_key:
        print("[YOUTUBE][AUTH] Falling back to Composio proxy")
        return {"mode": "composio", "comp_key": comp_key}
    raise RuntimeError(
        "Missing YouTube credentials. Provide YOUTUBE_CLIENT_ID / YOUTUBE_CLIENT_SECRET / "
        "YOUTUBE_REFRESH_TOKEN, or COMPOSIO_API_KEY (with active youtube connection)."
    )


def resolve_youtube_account(session: requests.Session, yt_auth: dict[str, str]) -> dict[str, str]:
    account: dict[str, str] | None = None
    if yt_auth["mode"] == "oauth":
        resp = session.get(
            "https://www.googleapis.com/youtube/v3/channels",
            params={"part": "snippet", "mine": "true"},
            headers={"Authorization": f"Bearer {yt_auth['token']}", "Accept": "application/json"},
            timeout=30,
        )
        if resp.status_code >= 400:
            raise RuntimeError(f"YouTube channels.list failed ({resp.status_code}): {resp.text[:500]}")
        items = resp.json().get("items") or []
        if not items:
            raise RuntimeError("No YouTube channel found for direct OAuth2 credentials.")
        ch = items[0]
        snippet = ch.get("snippet") or {}
        account = {
            "id": "google_oauth",
            "is_default": "True",
            "channel_id": str(ch.get("id") or ""),
            "channel_title": str(snippet.get("title") or ""),
            "custom_url": str(snippet.get("customUrl") or ""),
        }
    else:
        resp = composio_mcp_call(
            session,
            yt_auth["comp_key"],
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
                    account = item
                    break
            if account is None:
                raise RuntimeError(
                    f"YOUTUBE_COMPOSIO_ACCOUNT='{override_id}' not found among active accounts: {json.dumps(summarized)}"
                )
        elif len(summarized) == 1:
            account = summarized[0]
        else:
            matches = [
                item for item in summarized
                if item["channel_id"] == EXPECTED_YT_CHANNEL_ID
                or item["custom_url"].lower() == "@mwnwire"
                or item["channel_title"].lower() == "meridian world news"
            ]
            if len(matches) == 1:
                account = matches[0]
            else:
                print("[YOUTUBE] Multiple active YouTube accounts found; cannot disambiguate safely:")
                print(json.dumps(summarized, indent=2, ensure_ascii=False))
                raise RuntimeError(
                    "Multiple active YouTube accounts in Composio and @mwnwire could not be uniquely matched. "
                    f"Set YOUTUBE_COMPOSIO_ACCOUNT to one of: {[m['id'] for m in summarized]}"
                )

    if account.get("channel_id") != EXPECTED_YT_CHANNEL_ID:
        raise RuntimeError(
            f"YouTube channel mismatch! Expected {EXPECTED_YT_CHANNEL_ID} (@mwnwire), "
            f"got {account.get('channel_id')} ({account.get('channel_title')} / {account.get('custom_url')}). "
            "Aborting to prevent cross-posting."
        )
    return account


def _get_header_ci(headers: dict[str, Any], name: str) -> str:
    target = name.lower()
    for k, v in (headers or {}).items():
        if str(k).lower() == target:
            return str(v)
    return ""


def upload_youtube_video_resumable(
    session: requests.Session,
    yt_auth: dict[str, str],
    mp4_path: Path,
    meta: dict[str, Any],
    privacy_status: str = "public",
) -> str:
    file_size = mp4_path.stat().st_size
    effective_privacy, publish_at_iso = resolve_youtube_schedule(meta, privacy_status)
    contains_synthetic_media = bool(meta.get("contains_synthetic_media", False))
    default_lang = str(meta.get("default_language") or "en-US").strip() or "en-US"
    default_audio_lang = str(meta.get("default_audio_language") or "en-US").strip() or "en-US"
    category_id = str(meta.get("category_id") or "25").strip() or "25"

    status_body: dict[str, Any] = {
        "privacyStatus": effective_privacy,
        "selfDeclaredMadeForKids": False,
        "containsSyntheticMedia": contains_synthetic_media,
    }
    if publish_at_iso:
        status_body["publishAt"] = publish_at_iso
        print(f"[YOUTUBE] Scheduled publish enabled: privacyStatus=private, publishAt={publish_at_iso}")
    meta["_effective_privacy_status"] = effective_privacy
    meta["_effective_publish_at"] = publish_at_iso

    print(
        f"[YOUTUBE] Upload metadata: categoryId={category_id}, "
        f"defaultLanguage={default_lang}, defaultAudioLanguage={default_audio_lang}, "
        f"containsSyntheticMedia={contains_synthetic_media}"
    )

    video_body = {
        "snippet": {
            "title": meta["title"],
            "description": meta["description"],
            "tags": meta["tags"],
            "categoryId": category_id,
            "defaultLanguage": default_lang,
            "defaultAudioLanguage": default_audio_lang,
        },
        "status": status_body,
    }
    init_endpoint = "https://www.googleapis.com/upload/youtube/v3/videos?uploadType=resumable&part=snippet,status"
    if yt_auth["mode"] == "oauth":
        init_http = session.post(
            init_endpoint,
            headers={
                "Authorization": f"Bearer {yt_auth['token']}",
                "X-Upload-Content-Length": str(file_size),
                "X-Upload-Content-Type": "video/mp4",
                "Content-Type": "application/json; charset=UTF-8",
            },
            json=video_body,
            timeout=60,
        )
        status_code = init_http.status_code
        upload_url = _get_header_ci(dict(init_http.headers), "location")
        if status_code not in (200, 201) or not upload_url:
            raise RuntimeError(
                f"YouTube resumable video init failed (status={status_code}): {init_http.text[:1000]}"
            )
    else:
        init_resp = composio_mcp_call(
            session,
            yt_auth["comp_key"],
            "COMPOSIO_PROXY_EXECUTE",
            {
                "toolkit_slug": "youtube",
                "method": "POST",
                "endpoint": init_endpoint,
                "parameters": [
                    {"name": "X-Upload-Content-Length", "type": "header", "value": str(file_size)},
                    {"name": "X-Upload-Content-Type", "type": "header", "value": "video/mp4"},
                    {"name": "Content-Type", "type": "header", "value": "application/json; charset=UTF-8"},
                ],
                "body": video_body,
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
    yt_auth: dict[str, str],
    video_id: str,
    thumb_path: Path,
    thumb_mime: str,
) -> None:
    thumb_bytes = thumb_path.read_bytes()
    thumb_endpoint = f"https://www.googleapis.com/upload/youtube/v3/thumbnails/set?videoId={video_id}&uploadType=resumable"
    if yt_auth["mode"] == "oauth":
        init_http = session.post(
            thumb_endpoint,
            headers={
                "Authorization": f"Bearer {yt_auth['token']}",
                "X-Upload-Content-Length": str(len(thumb_bytes)),
                "X-Upload-Content-Type": thumb_mime,
            },
            timeout=60,
        )
        status_code = init_http.status_code
        upload_url = _get_header_ci(dict(init_http.headers), "location")
        if status_code not in (200, 201) or not upload_url:
            raise RuntimeError(
                f"YouTube thumbnail resumable init failed (status={status_code}): {init_http.text[:1000]}"
            )
    else:
        init_resp = composio_mcp_call(
            session,
            yt_auth["comp_key"],
            "COMPOSIO_PROXY_EXECUTE",
            {
                "toolkit_slug": "youtube",
                "method": "POST",
                "endpoint": thumb_endpoint,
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


def wait_for_youtube_video_processed(
    session: requests.Session,
    yt_auth: dict[str, Any],
    video_id: str,
    max_wait_sec: int = 180,
    poll_sec: int = 10,
    settle_sec: int = 15,
) -> str:
    """Wait until YouTube finishes transcoding the uploaded video before setting custom thumbnail."""
    deadline = time.time() + max_wait_sec
    endpoint = f"https://www.googleapis.com/youtube/v3/videos?part=status,processingDetails&id={urllib.parse.quote(video_id)}"
    while time.time() < deadline:
        try:
            items = []
            if yt_auth["mode"] == "oauth":
                resp = session.get(
                    "https://www.googleapis.com/youtube/v3/videos",
                    params={"part": "status,processingDetails", "id": video_id},
                    headers={"Authorization": f"Bearer {yt_auth['token']}", "Accept": "application/json"},
                    timeout=20,
                )
                if resp.status_code == 200:
                    items = resp.json().get("items") or []
            else:
                res = composio_mcp_call(
                    session,
                    yt_auth["comp_key"],
                    "COMPOSIO_PROXY_EXECUTE",
                    {"toolkit_slug": "youtube", "method": "GET", "endpoint": endpoint},
                )
                pdata = res.get("data") or {}
                if pdata.get("status") == 200:
                    items = (pdata.get("data") or {}).get("items") or []
            if items:
                item = items[0]
                proc_status = str(item.get("processingDetails", {}).get("processingStatus") or "")
                upload_status = str(item.get("status", {}).get("uploadStatus") or "")
                if proc_status == "succeeded" or upload_status == "processed":
                    print(
                        f"[YT PROCESS] video_id={video_id} ready "
                        f"(upload={upload_status}, processing={proc_status}); settling {settle_sec}s..."
                    )
                    time.sleep(settle_sec)
                    return "processed"
                if proc_status in ("failed", "terminated"):
                    print(f"[YT PROCESS WARN] video_id={video_id} processing={proc_status}; continuing anyway")
                    return proc_status
        except Exception as exc:
            print(f"[YT PROCESS WARN] poll error for {video_id}: {exc}")
        time.sleep(poll_sec)
    print(f"[YT PROCESS WARN] video_id={video_id} still processing after {max_wait_sec}s; proceeding")
    return "timeout"


def upload_youtube_thumbnail_verified(
    session: requests.Session,
    yt_auth: dict[str, Any],
    video_id: str,
    thumb_path: Path,
    thumb_mime: str,
) -> None:
    """Upload YouTube thumbnail and retry once if Shorts vertical thumbnail (sardefault/oardefault) is not generated."""
    upload_youtube_thumbnail_resumable(session, yt_auth, video_id, thumb_path, thumb_mime)
    time.sleep(10)
    for variant in ("sardefault.jpg", "oardefault.jpg"):
        try:
            if session.head(f"https://i.ytimg.com/vi/{video_id}/{variant}", timeout=10).status_code == 200:
                return
        except Exception:
            pass
    print("[YT THUMBNAIL] Vertical Shorts thumb (sardefault/oardefault) not ready yet; retrying thumbnails.set in 20s...")
    time.sleep(20)
    upload_youtube_thumbnail_resumable(session, yt_auth, video_id, thumb_path, thumb_mime)


def resolve_mwnd_facebook(channels: dict[str, Any]) -> tuple[str, str, dict[str, Any]]:
    """Resolve and verify MWN Dispatch ('mwnd') Facebook page_id and acc2 Composio key."""
    ch_cfg = channels.get(MWND_CHANNEL_KEY)
    if not isinstance(ch_cfg, dict) or ch_cfg.get("enabled") is False:
        raise RuntimeError("Channel 'mwnd' (MWN Dispatch) is missing or disabled in channels.json")
    comp_key = resolve_composio_key(ch_cfg)
    if not comp_key:
        raise RuntimeError(
            f"Missing Composio key for 'mwnd' ({ch_cfg.get('composio_key_env', 'COMPOSIO_API_KEY_ACC2')})"
        )
    page_id = resolve_live_page_id(comp_key, ch_cfg)
    if not page_id:
        raise RuntimeError("Could not resolve Facebook page_id for 'mwnd' (MWN Dispatch) via COMPOSIO_API_KEY_ACC2")
    print(f"[FB] Verified MWN Dispatch ('mwnd') page_id={page_id}")
    return page_id, comp_key, ch_cfg


def _is_mwnwire_url(url: str) -> bool:
    if not url:
        return False
    parsed = urllib.parse.urlparse(url)
    host = parsed.netloc.lower().split(":")[0]
    return parsed.scheme in ("http", "https") and (host == MWN_REQUIRED_DOMAIN or host.endswith(f".{MWN_REQUIRED_DOMAIN}"))


def build_mwnd_fb_payload(meta: dict[str, Any], episode_name: str) -> dict[str, str]:
    """Build clean FB Reel payload (0 URLs in caption) + mandatory mwnwire.live Comment #1 with UTM."""
    raw_title = str(meta.get("fb_title") or meta.get("title") or episode_name).strip()
    fb_title = re.sub(r"(?:\s*#shorts\b)+\s*$", "", raw_title, flags=re.IGNORECASE).strip()[:255] or episode_name[:255]

    raw_caption = str(meta.get("fb_caption") or "").strip()
    if not raw_caption:
        base_desc = str(meta.get("description") or "").strip()
        clean_lines = [
            ln.strip() for ln in base_desc.splitlines()
            if ln.strip() and not URL_RE.search(ln) and not ln.strip().startswith("---")
        ]
        if clean_lines:
            raw_caption = "\n".join(clean_lines[:4])
        else:
            raw_caption = fb_title
    fb_caption = sanitize_caption(raw_caption)
    if not fb_caption:
        fb_caption = sanitize_caption(fb_title)
    if URL_RE.search(fb_caption):
        raise RuntimeError(f"Facebook Reel caption must not contain URLs: {fb_caption[:200]}")

    raw_article_url = str(meta.get("article_url") or "").strip()
    if not _is_mwnwire_url(raw_article_url):
        raise RuntimeError(
            f"9:16 Short '{episode_name}' requires a valid {MWN_REQUIRED_DOMAIN} 'article_url' "
            f"for mandatory MWN Dispatch Comment #1 (got: '{raw_article_url or 'empty'}')."
        )
    utm_url = build_fb_utm_url(
        raw_article_url,
        MWND_CHANNEL_KEY,
        MWND_UTM_MEDIUM,
        episode_name or MWND_UTM_CAMPAIGN,
        overwrite=True,
    )

    raw_comment = str(meta.get("fb_first_comment") or "").strip()
    if raw_comment:
        cleaned_comment = sanitize_caption(raw_comment).rstrip()
        if cleaned_comment.endswith(":"):
            fb_comment = f"{cleaned_comment} {utm_url}"
        elif cleaned_comment:
            fb_comment = f"{cleaned_comment}\n\n{utm_url}"
        else:
            fb_comment = f"Read the full report and live updates here: {utm_url}"
    else:
        fb_comment = f"Read the full report and live updates here: {utm_url}"

    if utm_url not in fb_comment:
        raise RuntimeError("Constructed Facebook Comment #1 is missing the required UTM article URL.")

    return {
        "title": fb_title,
        "caption": fb_caption,
        "article_url": utm_url,
        "comment": fb_comment,
    }


def post_youtube_first_comment(
    session: requests.Session,
    yt_auth: dict[str, str],
    video_id: str,
    comment_text: str,
) -> str:
    """Post a top-level first comment on a published video via YouTube Data API v3 commentThreads.insert."""
    comment_body = {
        "snippet": {
            "videoId": video_id,
            "topLevelComment": {
                "snippet": {
                    "textOriginal": comment_text,
                }
            },
        }
    }
    comment_endpoint = "https://www.googleapis.com/youtube/v3/commentThreads?part=snippet"
    if yt_auth["mode"] == "oauth":
        http_resp = session.post(
            comment_endpoint,
            headers={
                "Authorization": f"Bearer {yt_auth['token']}",
                "Content-Type": "application/json; charset=UTF-8",
            },
            json=comment_body,
            timeout=30,
        )
        if http_resp.status_code not in (200, 201):
            raise RuntimeError(
                f"YouTube commentThreads.insert failed (status={http_resp.status_code}): {http_resp.text[:800]}"
            )
        body = http_resp.json()
    else:
        resp = composio_mcp_call(
            session,
            yt_auth["comp_key"],
            "COMPOSIO_PROXY_EXECUTE",
            {
                "toolkit_slug": "youtube",
                "method": "POST",
                "endpoint": comment_endpoint,
                "parameters": [
                    {"name": "Content-Type", "type": "header", "value": "application/json; charset=UTF-8"},
                ],
                "body": comment_body,
            },
        )
        proxy_data = resp.get("data") or {}
        status_code = proxy_data.get("status")
        body = proxy_data.get("data") or {}
        if status_code not in (200, 201):
            raise RuntimeError(
                f"YouTube commentThreads.insert failed (status={status_code}): "
                f"{json.dumps(resp, ensure_ascii=False)[:800]}"
            )
    comment_id = str(body.get("id") or "").strip()
    return comment_id or "posted"


def sync_short_to_ig_source_queue(
    session: requests.Session,
    mp4_path: Path,
    meta: dict[str, Any],
    episode_name: str,
) -> None:
    """Non-fatally upload a 9:16 Short to GitHub Release 'reels-media' and record metadata for Instagram."""
    if (meta.get("format") or "") != "9:16":
        return
    gh_tok = (os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN") or "").strip()
    if not gh_tok:
        print("[IG SYNC WARN] Missing GH_TOKEN/GITHUB_TOKEN; skipping reels-media upload.")
        return

    try:
        repo = os.environ.get("GITHUB_REPOSITORY", "kenhcatai-jpg/mwn-reels-studio").strip()
        ep_code = _derive_episode_code(meta, episode_name)
        ep_code = re.sub(r"[^A-Za-z0-9_-]+", "_", ep_code).strip("_") or "SH"
        date_tag = datetime.now(timezone.utc).strftime("%Y%m%d")
        asset_name = f"yt_sh_{ep_code}_{date_tag}.mp4"

        gh_headers = {
            "Authorization": f"Bearer {gh_tok}",
            "Accept": "application/vnd.github+json",
            "User-Agent": "MWN-YouTube-Queue-Publisher",
        }
        rel_url = f"https://api.github.com/repos/{repo}/releases/tags/reels-media"
        rel_resp = session.get(rel_url, headers=gh_headers, timeout=30)
        if rel_resp.status_code == 404:
            rel_resp = session.post(
                f"https://api.github.com/repos/{repo}/releases",
                headers=gh_headers,
                json={"tag_name": "reels-media", "name": "Reels Media", "body": "Automated Reels media storage"},
                timeout=30,
            )
        if rel_resp.status_code not in (200, 201):
            raise RuntimeError(f"Release lookup/create failed ({rel_resp.status_code}): {rel_resp.text[:300]}")
        rel_data = rel_resp.json()
        release_id = rel_data["id"]

        for existing_asset in rel_data.get("assets") or []:
            if existing_asset.get("name") == asset_name:
                del_resp = session.delete(
                    f"https://api.github.com/repos/{repo}/releases/assets/{existing_asset['id']}",
                    headers=gh_headers,
                    timeout=30,
                )
                if del_resp.status_code not in (200, 204):
                    print(f"[IG SYNC WARN] Could not delete existing asset {asset_name} ({del_resp.status_code})")

        upload_url = (
            f"https://uploads.github.com/repos/{repo}/releases/{release_id}/assets"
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
            "source": "youtube_shorts",
            "asset_name": asset_name,
            "video_url": f"https://github.com/{repo}/releases/download/reels-media/{asset_name}",
            "title": str(meta.get("title") or episode_name).strip(),
            "category": str(meta.get("category") or meta.get("topic_arc") or "US & Canada").strip(),
            "episode": ep_code,
            "article_url": str(meta.get("article_url") or "").strip(),
            "created_at": utc_now_iso(),
        }
        items = [x for x in items if x.get("asset_name") != asset_name]
        items.append(record)
        items = items[-200:]
        queue_path.write_text(json.dumps(items, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        print(f"[IG SYNC] Uploaded {asset_name} to reels-media and updated data/ig_source_queue.json")
    except Exception as exc:
        print(f"[IG SYNC WARN] Failed to sync Short to reels-media/ig_source_queue (non-fatal): {exc}")


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main() -> int:
    ap = argparse.ArgumentParser(description="Publish ready episodes from Google Drive MWN_YouTube_Queue to YouTube (@mwnwire) and Facebook Reels (MWN Dispatch).")
    ap.add_argument("--skip-jitter", action="store_true", help="Run immediately without random 0-1800s (0-30m) delay.")
    ap.add_argument("--jitter-min-sec", type=int, default=0)
    ap.add_argument("--jitter-max-sec", type=int, default=1800)
    ap.add_argument("--queue-folder-name", default=os.environ.get("GDRIVE_QUEUE_FOLDER_NAME", "MWN_YouTube_Queue"))
    ap.add_argument("--queue-folder-id", default=os.environ.get("GDRIVE_QUEUE_FOLDER_ID", ""))
    ap.add_argument("--platform", choices=["both", "yt", "fb"], default="both", help="Target platform(s) for 9:16 Shorts (16:9 always publishes to YouTube only).")
    ap.add_argument("--privacy-status", choices=["public", "unlisted", "private"], default=(os.environ.get("YOUTUBE_PRIVACY_STATUS") or "public").strip().lower(), help="YouTube video privacy status (default: public; use unlisted/private for manual review).")
    ap.add_argument("--format-filter", choices=["all", "16:9", "9:16"], default="all", help="Filter which format slots to publish (default: all = up to 1 Longform + 1 Short).")
    ap.add_argument("--max-longform", type=int, default=1, help="Max 16:9 Longform episodes to publish per run (default: 1).")
    ap.add_argument("--max-shorts", type=int, default=1, help="Max 9:16 Shorts episodes to publish per run (default: 1).")
    ap.add_argument("--skip-first-comment", action="store_true", help="Skip auto-posting the YouTube first comment (FB Comment #1 for 9:16 remains mandatory).")
    ap.add_argument("--dry-run", action="store_true", help="Verify auth, Drive queue, SHA-256, thumbnails & FB payload without uploading or deleting.")
    args = ap.parse_args()

    current_step = "init"
    jitter_seconds = 0
    episode_name = ""

    try:
        session = requests.Session()
        yt_comp_key = os.environ.get("YOUTUBE_COMPOSIO_API_KEY", "").strip()
        gdrive_comp_key = os.environ.get("GDRIVE_COMPOSIO_API_KEY", "").strip()

        channels_path = Path("channels.json")
        channels = json.loads(channels_path.read_text(encoding="utf-8")) if channels_path.exists() else {}
        mwnd_group = str((channels.get(MWND_CHANNEL_KEY) or {}).get("account_group") or "acc2").strip().lower()
        fb_ops_paused = mwnd_group in get_paused_account_groups()
        fb_comment_paused = mwnd_group in get_comment_paused_account_groups()

        if args.platform == "fb" and fb_ops_paused:
            print(f"[OPS_RULES] Account group '{mwnd_group}' (mwnd) is paused in ops_rules.json — skipping FB publish.")
            emit_json_result({
                "status": "paused",
                "platform": "fb",
                "account_group": mwnd_group,
                "timestamp": utc_now_iso(),
            })
            write_step_summary(f"### MWN Queue Publisher — Paused\n- `{mwnd_group}` (`mwnd`) is paused in `ops_rules.json`.")
            return 0

        current_step = "gdrive_auth"
        drive_auth = get_gdrive_client(session, gdrive_comp_key)
        drive_email = verify_drive_account(session, drive_auth)

        yt_auth: dict[str, str] | None = None
        yt_account: dict[str, str] | None = None
        if args.platform in ("both", "yt"):
            current_step = "resolve_youtube_account"
            yt_auth = get_youtube_client(session, yt_comp_key)
            yt_account = resolve_youtube_account(session, yt_auth)
            print(
                f"[YOUTUBE] Selected account: {yt_account['id']} "
                f"({yt_account['channel_title']} / {yt_account['custom_url']})"
            )

        fb_page_id = ""
        fb_comp_key = ""
        want_fb = args.platform in ("both", "fb") and args.format_filter in ("all", "9:16")
        if want_fb and not fb_ops_paused:
            current_step = "resolve_mwnd_facebook"
            fb_page_id, fb_comp_key, _ = resolve_mwnd_facebook(channels)
        elif want_fb and fb_ops_paused:
            print(f"[OPS_RULES] Account group '{mwnd_group}' (mwnd) is paused in ops_rules.json — FB step will be skipped.")

        current_step = "gdrive_scan"
        queue_id = find_queue_folder_id(session, drive_auth, args.queue_folder_name, args.queue_folder_id)
        if not queue_id:
            payload = {
                "status": "idle",
                "reason": f"Queue folder '{args.queue_folder_name}' not found on Drive.",
                "drive_email": drive_email,
                "verified_yt_channel": (yt_account or {}).get("custom_url") or (yt_account or {}).get("channel_id"),
                "verified_fb_page_id": fb_page_id or None,
                "timestamp": utc_now_iso(),
            }
            emit_json_result(payload)
            write_step_summary(f"### MWN Queue Publisher — Idle\n- Queue folder `{args.queue_folder_name}` not found on Drive.")
            return 0
        ready_episodes, pending_without_ready = scan_ready_episodes(
            session, drive_auth, queue_id, ignored_names=IGNORED_QUEUE_NAMES
        )
        selected_slots, cleaned_duplicates = select_ready_slots(
            session,
            drive_auth,
            ready_episodes,
            max_longform=args.max_longform,
            max_shorts=args.max_shorts,
            format_filter=args.format_filter,
            platform=args.platform,
            dry_run=args.dry_run,
        ) if ready_episodes else ([], [])

        if not selected_slots:
            print(f"[QUEUE] No pending _READY.txt episodes found in '{args.queue_folder_name}' (filter={args.format_filter}). Pending without _READY.txt: {pending_without_ready}.")
            payload = {
                "status": "dry_run_ok" if args.dry_run else "no_ready_episodes",
                "drive_email": drive_email,
                "queue_folder": args.queue_folder_name,
                "format_filter": args.format_filter,
                "platform": args.platform,
                "verified_yt_channel": (yt_account or {}).get("custom_url") or (yt_account or {}).get("channel_id"),
                "verified_fb_page_id": fb_page_id or None,
                "fb_ops_paused": fb_ops_paused,
                "fb_comment_paused": fb_comment_paused,
                "ready_count": len(ready_episodes),
                "cleaned_duplicates": cleaned_duplicates,
                "selected_count": 0,
                "pending_folders_without_ready": pending_without_ready,
                "jitter_seconds": 0,
                "timestamp": utc_now_iso(),
            }
            emit_json_result(payload)
            pending_str = ", ".join(f"`{name}`" for name in pending_without_ready) if pending_without_ready else "_none_"
            write_step_summary(
                "\n".join([
                    f"### MWN Queue Publisher — {'Dry Run OK (Queue Idle)' if args.dry_run else 'Idle (No Pending `_READY.txt`)'}",
                    f"- **Drive Account:** `{drive_email}`",
                    f"- **Verified YT Channel:** `{(yt_account or {}).get('custom_url') or 'skipped'}` (`{(yt_account or {}).get('channel_id') or ''}`)",
                    f"- **Verified FB `mwnd` Page ID:** `{fb_page_id or 'skipped'}`",
                    f"- **Queue Folder:** `{args.queue_folder_name}` (filter: `{args.format_filter}`, platform: `{args.platform}`)",
                    f"- **Pending Subfolders (missing `_READY.txt`):** {pending_str}",
                    f"- **Timestamp (UTC):** `{payload['timestamp']}`",
                ])
            )
            return 0

        if args.dry_run:
            print("[JITTER] Skipped (dry_run=true).")
        elif not args.skip_jitter and args.jitter_max_sec > 0:
            current_step = "jitter"
            jitter_seconds = random.randint(args.jitter_min_sec, args.jitter_max_sec)
            print(f"[JITTER] Sleeping {jitter_seconds}s (~{jitter_seconds / 60:.1f} min) before processing...")
            time.sleep(jitter_seconds)
        else:
            print("[JITTER] Skipped (jitter_seconds=0).")

        slot_results: list[dict[str, Any]] = []
        any_error = False

        for folder, files, preloaded_meta in selected_slots:
            episode_name = str(folder.get("name") or folder.get("id"))
            episode_folder_id = str(folder["id"])
            ep_format = preloaded_meta.get("format") or "16:9"
            print(f"[QUEUE] Processing {ep_format} episode: {episode_name} (id={episode_folder_id})")

            with tempfile.TemporaryDirectory(prefix="mwn_yt_") as tmp:
                work_dir = Path(tmp)

                current_step = "download_and_merge"
                prepared = download_and_prepare_episode(
                    session, drive_auth, files, work_dir, preloaded_meta=preloaded_meta
                )
                _, parent_watch_url = enrich_youtube_description(prepared["meta"], episode_name)
                first_comment_text = build_first_comment_text(
                    prepared["meta"], episode_name, parent_watch_url=parent_watch_url
                )
                fb_payload = build_mwnd_fb_payload(prepared["meta"], episode_name) if ep_format == "9:16" else None

                existing = find_existing_published_episode(episode_name, episode_folder_id, prepared["meta"])
                rec: dict[str, Any] = dict(existing) if isinstance(existing, dict) else {}

                if args.dry_run:
                    eff_priv, eff_pub = resolve_youtube_schedule(
                        prepared["meta"],
                        args.privacy_status if not (ep_format == "9:16" and args.platform == "both") else "public",
                    )
                    slot_results.append({
                        "status": "dry_run_ok",
                        "episode": episode_name,
                        "episode_folder_id": episode_folder_id,
                        "format": ep_format,
                        "sha256": prepared["sha256"],
                        "mp4_size": prepared["mp4_size"],
                        "thumbnail_file": prepared["thumb_name"],
                        "effective_privacy_status": eff_priv,
                        "effective_publish_at": eff_pub,
                        "utm_campaign": prepared["meta"].get("utm_campaign"),
                        "parent_watch_url": parent_watch_url,
                        "first_comment_preview": first_comment_text,
                        "fb_payload_preview": fb_payload,
                        "already_yt_published": bool(rec.get("video_id")),
                        "already_fb_published": bool(rec.get("fb_published")),
                        "drive_deleted": False,
                    })
                    continue

                yt_error: str | None = None
                fb_error: str | None = None
                comment_error: str | None = None
                channel_label = (
                    (yt_account or {}).get("custom_url")
                    or (yt_account or {}).get("channel_title")
                    or (yt_account or {}).get("id")
                    or "@mwnwire"
                )

                # 1. YouTube Upload + Thumbnail (+ Comment for 16:9)
                if args.platform in ("both", "yt"):
                    try:
                        video_id = str(rec.get("video_id") or "").strip()
                        if not video_id:
                            current_step = "upload_youtube_video"
                            if ep_format == "9:16" and args.platform == "both" and prepared["meta"].get("scheduled_publish_at"):
                                print("[YOUTUBE] Ignoring scheduled_publish_at for 9:16 dual-platform Short so YT & FB publish together.")
                                prepared["meta"]["scheduled_publish_at"] = ""
                            video_id = upload_youtube_video_resumable(
                                session, yt_auth, prepared["mp4_path"], prepared["meta"], privacy_status=args.privacy_status
                            )
                            eff_privacy = prepared["meta"].get("_effective_privacy_status") or args.privacy_status
                            eff_publish_at = prepared["meta"].get("_effective_publish_at")
                            print(f"[YOUTUBE] Video uploaded ({ep_format}, {eff_privacy}, publishAt={eff_publish_at}): video_id={video_id}")
                            prepared["meta"]["privacy_status"] = eff_privacy
                            rec = record_published_episode(
                                video_id,
                                episode_name,
                                prepared["meta"],
                                channel_label,
                                episode_folder_id=episode_folder_id,
                                extra_fields={"yt_thumbnail_ok": bool(rec.get("yt_thumbnail_ok", False))},
                            )
                            print(f"[REGISTRY] Recorded {video_id} in data/youtube_episodes.json")
                        else:
                            print(f"[YOUTUBE SKIP] Already uploaded as video_id={video_id}")

                        eff_privacy = str(rec.get("privacy_status") or args.privacy_status)
                        eff_publish_at = prepared["meta"].get("_effective_publish_at")
                        related_vid = prepared["meta"].get("related_video_id")
                        if ep_format == "9:16" and related_vid:
                            print(
                                f"[YOUTUBE][SHORTS RELATED VIDEO] Open Studio to attach related_video_id={related_vid}: "
                                f"https://studio.youtube.com/video/{video_id}/edit"
                            )

                        if not rec.get("yt_thumbnail_ok"):
                            current_step = "upload_youtube_thumbnail"
                            if ep_format == "9:16":
                                wait_for_youtube_video_processed(session, yt_auth, video_id)
                                upload_youtube_thumbnail_verified(
                                    session, yt_auth, video_id, prepared["thumb_path"], prepared["thumb_mime"]
                                )
                            else:
                                try:
                                    upload_youtube_thumbnail_resumable(
                                        session, yt_auth, video_id, prepared["thumb_path"], prepared["thumb_mime"]
                                    )
                                except Exception as first_thumb_exc:
                                    print(f"[YT THUMBNAIL] Retrying 16:9 thumbnail in 15s: {first_thumb_exc}")
                                    time.sleep(15)
                                    upload_youtube_thumbnail_resumable(
                                        session, yt_auth, video_id, prepared["thumb_path"], prepared["thumb_mime"]
                                    )
                            print(f"[YOUTUBE] Thumbnail verified/uploaded for video_id={video_id}")
                            rec = record_published_episode(
                                video_id,
                                episode_name,
                                prepared["meta"],
                                channel_label,
                                episode_folder_id=episode_folder_id,
                                extra_fields={"yt_thumbnail_ok": True},
                            )

                        if not args.skip_first_comment and first_comment_text and not rec.get("first_comment_id"):
                            if ep_format == "9:16":
                                print("[YOUTUBE] Skipping first comment on YouTube Shorts (9:16 comments disabled by policy).")
                            elif eff_privacy == "private":
                                print("[YOUTUBE] Skipping first comment on scheduled private video (YouTube blocks comments until public).")
                            else:
                                current_step = "post_first_comment"
                                try:
                                    yt_cmt_id = post_youtube_first_comment(session, yt_auth, video_id, first_comment_text)
                                    print(f"[YOUTUBE] First comment posted for video_id={video_id}: comment_id={yt_cmt_id}")
                                    rec = record_published_episode(
                                        video_id,
                                        episode_name,
                                        prepared["meta"],
                                        channel_label,
                                        episode_folder_id=episode_folder_id,
                                        comment_id=yt_cmt_id,
                                    )
                                except Exception as cmt_exc:
                                    comment_error = str(cmt_exc)
                                    print(f"[WARN] YT first comment failed (non-fatal): {comment_error}")
                    except Exception as exc:
                        yt_error = str(exc)
                        any_error = True
                        print(f"[YT ERROR] {yt_error}", file=sys.stderr)
                        traceback.print_exc()

                # 2. Facebook Reels (MWN Dispatch / mwnd / acc2) for 9:16
                if ep_format == "9:16" and args.platform in ("both", "fb"):
                    if fb_ops_paused:
                        fb_error = f"Account group '{mwnd_group}' (mwnd) paused in ops_rules.json"
                        any_error = True
                        print(f"[OPS_RULES] {fb_error}")
                    else:
                        try:
                            assert fb_payload is not None
                            fb_post_id = str(rec.get("fb_post_id") or "").strip()
                            fb_video_url = str(rec.get("fb_video_url") or "").strip()

                            if not (rec.get("fb_published") and fb_post_id):
                                current_step = "fb_publish_reel"
                                article_resp = session.head(fb_payload["article_url"], allow_redirects=True, timeout=20)
                                if article_resp.status_code >= 400:
                                    article_resp = session.get(fb_payload["article_url"], allow_redirects=True, timeout=20)
                                if article_resp.status_code >= 400:
                                    raise RuntimeError(
                                        f"Article URL did not return HTTP 200 ({article_resp.status_code}): {fb_payload['article_url']}"
                                    )
                                print(f"[FB LINK CHECK] {fb_payload['article_url']} -> HTTP {article_resp.status_code}")

                                cleanup_old_release_assets(max_age_hours=24)
                                ep_code_safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", _derive_episode_code(prepared["meta"], episode_name) or episode_name).strip("_") or "mwn_short"
                                date_tag = datetime.now(timezone.utc).strftime("%Y%m%d")
                                fb_mp4_path = work_dir / f"mwn_sh_{ep_code_safe}_{date_tag}.mp4"
                                shutil.copy2(prepared["mp4_path"], fb_mp4_path)
                                fb_video_url = upload_mp4_to_release(fb_mp4_path)
                                print(f"[FB UPLOAD] Release asset URL: {fb_video_url}")

                                fb_post_id = publish_reel_via_composio(
                                    session, fb_comp_key, fb_page_id, fb_video_url, fb_payload["title"], fb_payload["caption"]
                                )
                                print(f"[FB PUBLISHED] MWN Dispatch post_id={fb_post_id}")
                                now_iso = utc_now_iso()
                                rec = record_published_episode(
                                    rec.get("video_id"),
                                    episode_name,
                                    prepared["meta"],
                                    channel_label,
                                    episode_folder_id=episode_folder_id,
                                    extra_fields={
                                        "fb_published": True,
                                        "fb_post_id": fb_post_id,
                                        "fb_video_url": fb_video_url,
                                        "fb_thumbnail_ok": bool(rec.get("fb_thumbnail_ok", False)),
                                        "fb_comment_has_link": bool(rec.get("fb_comment_has_link", False)),
                                        "article_url": fb_payload["article_url"],
                                    },
                                )
                                upsert_posted_reel_record(
                                    get_posted_log_path(mwnd_group, Path("data")),
                                    {
                                        "channel": MWND_CHANNEL_KEY,
                                        "page_id": fb_page_id,
                                        "post_id": fb_post_id,
                                        "account_group": mwnd_group,
                                        "video_url": fb_video_url,
                                        "article_url": fb_payload["article_url"],
                                        "title": fb_payload["title"],
                                        "first_comment_text": "",
                                        "has_link": False,
                                        "source": "youtube_shorts_queue",
                                        "posted_at": now_iso,
                                    },
                                )
                            else:
                                print(f"[FB SKIP] Reel already published as post_id={fb_post_id}")

                            if fb_post_id and not rec.get("fb_thumbnail_ok"):
                                current_step = "fb_upload_thumbnail"
                                fb_t_res = upload_fb_reel_thumbnail(
                                    session, fb_comp_key, fb_page_id, fb_post_id, prepared["thumb_path"], prepared["thumb_mime"]
                                )
                                if not fb_t_res.get("ok"):
                                    raise RuntimeError(f"Facebook Reel 9:16 thumbnail upload failed: {json.dumps(fb_t_res, ensure_ascii=False)[:500]}")
                                print(f"[FB THUMBNAIL] Uploaded {prepared['thumb_name']} via {fb_t_res.get('method')}")
                                rec = record_published_episode(
                                    rec.get("video_id"),
                                    episode_name,
                                    prepared["meta"],
                                    channel_label,
                                    episode_folder_id=episode_folder_id,
                                    extra_fields={"fb_thumbnail_ok": True},
                                )

                            if fb_post_id and not (rec.get("fb_comment_id") and rec.get("fb_comment_has_link")):
                                if fb_comment_paused:
                                    raise RuntimeError(f"Comments paused for '{mwnd_group}' in ops_rules.json; cannot post mandatory FB Comment #1.")
                                current_step = "fb_post_comment"
                                comment_delay = 30 if args.skip_jitter else random.randint(180, 300)
                                print(f"[FB COMMENT] Waiting {comment_delay}s before posting mandatory Comment #1 with mwnwire.live link...")
                                time.sleep(comment_delay)
                                fb_cmt_id = post_first_comment_verified(
                                    session,
                                    fb_comp_key,
                                    fb_page_id,
                                    fb_post_id,
                                    fb_payload["comment"],
                                    required_substring=fb_payload["article_url"],
                                )
                                print(f"[FB COMMENT] Verified Comment #1 posted: comment_id={fb_cmt_id}")
                                rec = record_published_episode(
                                    rec.get("video_id"),
                                    episode_name,
                                    prepared["meta"],
                                    channel_label,
                                    episode_folder_id=episode_folder_id,
                                    extra_fields={
                                        "fb_comment_id": fb_cmt_id,
                                        "fb_comment_has_link": True,
                                        "article_url": fb_payload["article_url"],
                                    },
                                )
                                upsert_posted_reel_record(
                                    get_posted_log_path(mwnd_group, Path("data")),
                                    {
                                        "channel": MWND_CHANNEL_KEY,
                                        "page_id": fb_page_id,
                                        "post_id": fb_post_id,
                                        "account_group": mwnd_group,
                                        "video_url": fb_video_url,
                                        "article_url": fb_payload["article_url"],
                                        "title": fb_payload["title"],
                                        "first_comment_text": fb_payload["comment"],
                                        "has_link": True,
                                        "source": "youtube_shorts_queue",
                                        "posted_at": utc_now_iso(),
                                    },
                                )
                        except Exception as exc:
                            fb_error = str(exc)
                            any_error = True
                            print(f"[FB ERROR] {fb_error}", file=sys.stderr)
                            traceback.print_exc()

                # 3. Sync 9:16 Short to data/ig_source_queue.json (non-fatal)
                if ep_format == "9:16" and not rec.get("ig_synced"):
                    sync_short_to_ig_source_queue(session, prepared["mp4_path"], prepared["meta"], episode_name)
                    rec = record_published_episode(
                        rec.get("video_id"),
                        episode_name,
                        prepared["meta"],
                        channel_label,
                        episode_folder_id=episode_folder_id,
                        extra_fields={"ig_synced": True},
                    )

            # 4. Strict Drive cleanup ONLY when all required platforms + thumbnails + mandatory FB comment succeed
            drive_deleted = False
            ready_to_delete = is_episode_fully_complete(rec, ep_format, platform="both" if ep_format == "9:16" else "yt")
            if ready_to_delete and args.platform == "both":
                current_step = "gdrive_cleanup"
                drive_delete_folder(session, drive_auth, episode_folder_id)
                drive_deleted = True
                print(f"[DRIVE] Deleted episode folder after full verification: {episode_name} ({episode_folder_id})")
            elif ready_to_delete and args.platform != "both":
                print(f"[DRIVE] Keeping Drive folder '{episode_name}' (--platform={args.platform}, not 'both').")
            else:
                print(f"[DRIVE] Keeping Drive folder '{episode_name}' because one or more required steps did not complete.")

            vid_final = rec.get("video_id")
            slot_status = "success" if (not yt_error and not fb_error) else "partial_or_failed"
            slot_results.append({
                "status": slot_status,
                "episode": episode_name,
                "episode_folder_id": episode_folder_id,
                "format": ep_format,
                "video_id": vid_final,
                "studio_url": f"https://studio.youtube.com/video/{vid_final}/edit" if vid_final else None,
                "watch_url": f"https://youtu.be/{vid_final}" if vid_final else None,
                "privacy_status": rec.get("privacy_status"),
                "channel": channel_label,
                "thumbnail_file": prepared["thumb_name"],
                "yt_thumbnail_ok": bool(rec.get("yt_thumbnail_ok")),
                "yt_error": yt_error,
                "comment_id": rec.get("first_comment_id"),
                "comment_error": comment_error,
                "fb_published": bool(rec.get("fb_published")),
                "fb_post_id": rec.get("fb_post_id"),
                "fb_thumbnail_ok": bool(rec.get("fb_thumbnail_ok")),
                "fb_comment_id": rec.get("fb_comment_id"),
                "fb_comment_has_link": bool(rec.get("fb_comment_has_link")),
                "fb_error": fb_error,
                "article_url": rec.get("article_url"),
                "utm_campaign": prepared["meta"].get("utm_campaign"),
                "parent_watch_url": parent_watch_url,
                "related_video_id": prepared["meta"].get("related_video_id"),
                "drive_deleted": drive_deleted,
            })

        primary = slot_results[0]
        payload = dict(primary)
        payload["published"] = slot_results
        payload["published_count"] = len(slot_results)
        payload["cleaned_duplicates"] = cleaned_duplicates
        payload["jitter_seconds"] = jitter_seconds
        payload["timestamp"] = utc_now_iso()
        emit_json_result(payload)
        if args.dry_run:
            write_step_summary(format_dry_run_summary(payload))
        elif any(r.get("status") in ("success", "partial_or_failed") for r in slot_results):
            write_step_summary(format_success_summary(payload))
        return 1 if any_error else 0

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
