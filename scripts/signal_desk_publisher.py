#!/usr/bin/env python3
"""
Signal Desk (sigd / Composio Cluster 3 / acc3) Automated v7 Publishing Pipeline.

Features:
- Fail-closed Cluster 3 auth (`COMPOSIO_API_KEY_ACC3` -> connection `facebook_hummer-okee`,
  verified Fanpage `Signal Desk`, `page_id=1590059920848200`).
- Cross-channel topic deduplication against MWN Dispatch (`mwnd` / `@mwnwire`),
  Folded World (`fw` / `@FoldedWorldv1`), and Signal Desk's own history via
  URL (UTM-stripped), normalized title, and 72-hour topic keyword overlap.
- Supports Drive Queue (`SignalDesk_Queue` when `_READY.txt` episode is staged)
  and autonomous v7 High-Tempo Viral Investigative Shorts generation (Kokoro TTS
  + B-roll + `render_reel.py` + GitHub Release media + Composio Reel publish).
- Persists state in `data/signal_desk_episodes.json` and `data/posted_reels_acc3.json`.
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
import urllib.parse
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import requests

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from composio_auth import (  # noqa: E402
    get_posted_log_path,
    inspect_composio_cluster,
    resolve_composio_key,
    resolve_live_page_id,
)
from drive_queue_common import (  # noqa: E402
    append_json_record,
    check_url_http_200,
    cleanup_old_release_assets,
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
from ops_rules import (  # noqa: E402
    get_comment_paused_account_groups,
    get_paused_account_groups,
    load_ops_rules,
)

CHANNEL_KEY = "sigd"
EXPECTED_PAGE_ID = "1590059920848200"
EXPECTED_ACCOUNT_GROUP = "acc3"
EPISODES_LOG_PATH = Path("data/signal_desk_episodes.json")
DEFAULT_QUEUE_FOLDER_NAME = "SignalDesk_Queue"
JITTER_MAX_SECONDS = 2700
SITE_BASE = "https://mwnwire.live"
URL_RE = re.compile(r"https?://[^\s]+", re.IGNORECASE)


def compute_jitter_seconds(max_seconds: int = JITTER_MAX_SECONDS) -> int:
    """Return random natural posting delay in [0, max_seconds] (default 0-45m = 0..2700s)."""
    return random.randint(0, max(0, int(max_seconds)))

_ASCII_REPLACEMENTS = {
    "\u2014": "-",
    "\u2013": "-",
    "\u2018": "'",
    "\u2019": "'",
    "\u201c": '"',
    "\u201d": '"',
    "\u2026": "...",
    "\u2022": "|",
    "\u00a0": " ",
}


def sanitize_ascii_text(text: str) -> str:
    if not text:
        return ""
    out = str(text)
    for src, dst in _ASCII_REPLACEMENTS.items():
        out = out.replace(src, dst)
    return out


def _strip_url_tracking(raw_url: str) -> str:
    u = str(raw_url or "").strip()
    if not u:
        return ""
    try:
        parsed = urllib.parse.urlsplit(u)
        if not parsed.scheme or not parsed.netloc:
            return u.lower()
        q_items = [
            (k, v)
            for k, v in urllib.parse.parse_qsl(parsed.query, keep_blank_values=False)
            if not k.lower().startswith("utm_")
        ]
        clean_q = urllib.parse.urlencode(q_items)
        return urllib.parse.urlunsplit(
            (parsed.scheme.lower(), parsed.netloc.lower(), parsed.path.rstrip("/"), clean_q, "")
        )
    except Exception:
        return u.lower()


def _norm_title(title: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", str(title or "").lower()).strip()


_TOPIC_STOPWORDS = {
    "the", "and", "for", "with", "that", "this", "from", "into", "over", "after",
    "amid", "says", "said", "will", "new", "more", "than", "about", "what", "when",
    "where", "why", "how", "who", "are", "was", "were", "has", "have", "had",
    "its", "their", "his", "her", "you", "your", "out", "now", "just", "here",
    "report", "reports", "update", "updates", "breaking", "news", "latest",
    "american", "americans", "united", "states",
}


def _topic_keywords(title: str) -> set[str]:
    tokens = re.findall(r"[a-z0-9]{3,}", str(title or "").lower())
    return {t for t in tokens if t not in _TOPIC_STOPWORDS}


def _parse_iso_dt(raw: Any) -> datetime | None:
    s = str(raw or "").strip()
    if not s:
        return None
    try:
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        elif len(s) >= 5 and s[-5] in ("+", "-") and s[-3] != ":":
            s = s[:-2] + ":" + s[-2:]
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        return None


def _load_json_safe(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except Exception:
        return default


def build_cross_channel_dedup_index(
    data_dir: Path = Path("data"),
    cross_cluster_hours: float = 72.0,
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    """
    Build dedup index across Signal Desk's own history plus MWN Dispatch (mwnd)
    and Folded World (fw) episodes/posts so Signal Desk never duplicates their topics.
    """
    now_utc = now_utc or datetime.now(timezone.utc)
    cutoff = now_utc - timedelta(hours=cross_cluster_hours)

    own_urls: set[str] = set()
    own_titles: set[str] = set()
    own_episodes: set[str] = set()
    own_recent_kw: list[tuple[str, set[str]]] = []

    flagship_all_urls: set[str] = set()
    flagship_all_titles: set[str] = set()
    flagship_recent_kw: list[tuple[str, str, set[str]]] = []

    def _add_own(rec: dict[str, Any]) -> None:
        ep = str(rec.get("episode") or "").strip().lower()
        if ep:
            own_episodes.add(ep)
        for uk in ("story_url", "article_url", "url"):
            cu = _strip_url_tracking(str(rec.get(uk) or ""))
            if cu:
                own_urls.add(cu)
        for tk in ("title", "fb_title", "hook"):
            nt = _norm_title(str(rec.get(tk) or ""))
            if nt:
                own_titles.add(nt)
        dt = _parse_iso_dt(rec.get("published_at") or rec.get("fb_published_at") or rec.get("posted_at"))
        if dt and dt >= cutoff:
            kw = _topic_keywords(str(rec.get("title") or rec.get("fb_title") or ""))
            if len(kw) >= 2:
                own_recent_kw.append((str(rec.get("title") or ""), kw))

    def _add_flagship(source_label: str, rec: dict[str, Any]) -> None:
        for uk in ("story_url", "article_url", "url"):
            cu = _strip_url_tracking(str(rec.get(uk) or ""))
            if cu and cu != SITE_BASE:
                flagship_all_urls.add(cu)
        titles_found: list[str] = []
        for tk in ("title", "fb_title", "yt_title", "hook"):
            raw_t = str(rec.get(tk) or "").strip()
            nt = _norm_title(raw_t)
            if nt:
                flagship_all_titles.add(nt)
                titles_found.append(raw_t)
        dt = _parse_iso_dt(
            rec.get("published_at")
            or rec.get("fb_published_at")
            or rec.get("uploaded_at")
            or rec.get("posted_at")
        )
        if dt and dt >= cutoff and titles_found:
            kw = _topic_keywords(titles_found[0])
            if len(kw) >= 2:
                flagship_recent_kw.append((source_label, titles_found[0], kw))

    sd_eps = _load_json_safe(data_dir / "signal_desk_episodes.json", [])
    if isinstance(sd_eps, list):
        for rec in sd_eps:
            if isinstance(rec, dict) and (rec.get("fb_published") or rec.get("fb_post_id")):
                _add_own(rec)

    acc3_posts = _load_json_safe(data_dir / "posted_reels_acc3.json", [])
    if isinstance(acc3_posts, list):
        for rec in acc3_posts:
            if isinstance(rec, dict) and str(rec.get("channel") or "").strip().lower() == CHANNEL_KEY:
                _add_own(rec)

    yt_obj = _load_json_safe(data_dir / "youtube_episodes.json", {})
    yt_eps = yt_obj.get("episodes", []) if isinstance(yt_obj, dict) else (yt_obj if isinstance(yt_obj, list) else [])
    for rec in yt_eps:
        if isinstance(rec, dict):
            _add_flagship("mwnd/yt", rec)

    fw_eps = _load_json_safe(data_dir / "folded_world_episodes.json", [])
    if isinstance(fw_eps, list):
        for rec in fw_eps:
            if isinstance(rec, dict):
                _add_flagship("fw", rec)

    acc2_posts = _load_json_safe(data_dir / "posted_reels_acc2.json", [])
    if isinstance(acc2_posts, list):
        for rec in acc2_posts:
            if isinstance(rec, dict):
                ch_k = str(rec.get("channel") or "").strip().lower()
                if ch_k in ("mwnd", "fw"):
                    _add_flagship(ch_k, rec)

    return {
        "own_urls": own_urls,
        "own_titles": own_titles,
        "own_episodes": own_episodes,
        "own_recent_kw": own_recent_kw,
        "flagship_all_urls": flagship_all_urls,
        "flagship_all_titles": flagship_all_titles,
        "flagship_recent_kw": flagship_recent_kw,
    }


def is_topic_blocked_by_flagships(
    title: str,
    story_url: str = "",
    article_url: str = "",
    dedup_index: dict[str, Any] | None = None,
    episode: str = "",
    check_flagship_urls: bool = True,
) -> tuple[bool, str]:
    """Return (True, reason) if episode/topic duplicates Signal Desk, MWN Dispatch, or Folded World."""
    idx = dedup_index or {}
    if episode and episode.strip().lower() in idx.get("own_episodes", set()):
        return True, f"already_published_episode:{episode}"

    for raw_u in (story_url, article_url):
        cu = _strip_url_tracking(raw_u)
        if not cu or cu == SITE_BASE:
            continue
        if cu in idx.get("own_urls", set()):
            return True, "already_published_on_signal_desk_url"
        if check_flagship_urls and cu in idx.get("flagship_all_urls", set()):
            return True, "duplicate_url_mwnd_or_fw"

    nt = _norm_title(title)
    if nt:
        if nt in idx.get("own_titles", set()):
            return True, "already_published_on_signal_desk_title"
        if nt in idx.get("flagship_all_titles", set()):
            return True, "duplicate_title_mwnd_or_fw"

    cand_kw = _topic_keywords(title)
    if len(cand_kw) >= 2:
        for prev_title, prev_kw in idx.get("own_recent_kw", []):
            common = cand_kw & prev_kw
            ov = len(common) / max(1, min(len(cand_kw), len(prev_kw)))
            jac = len(common) / max(1, len(cand_kw | prev_kw))
            if len(common) >= 2 and (ov >= 0.45 or jac >= 0.30):
                return True, f"signal_desk_72h_topic_dup:{','.join(sorted(common)[:4])}"
        for src_label, prev_title, prev_kw in idx.get("flagship_recent_kw", []):
            common = cand_kw & prev_kw
            ov = len(common) / max(1, min(len(cand_kw), len(prev_kw)))
            jac = len(common) / max(1, len(cand_kw | prev_kw))
            if len(common) >= 2 and (ov >= 0.45 or jac >= 0.30):
                return True, f"cross_channel_72h_topic_dup({src_label}):{','.join(sorted(common)[:4])}"

    return False, "ok"


def build_v7_investigative_script(
    story: dict[str, Any],
    report: dict[str, Any],
    ch: dict[str, Any],
    ai_script: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """
    Build a v7 High-Tempo Viral Investigative Shorts 6-beat script:
    - Fast 2.2-4.2s micro-beats (cold-open dollar/filing hook, context, paper trail, 3 red flags, stakes, outro).
    - Strict ASCII sanitization and zero MWN/Meridian World News branding.
    """
    title = sanitize_ascii_text(str(story.get("title") or "").strip())
    summary = sanitize_ascii_text(str(story.get("summary") or "").strip())
    paras = [sanitize_ascii_text(str(p).strip()) for p in (report.get("paragraphs") or []) if str(p).strip()]
    p0 = paras[0] if paras else (summary or title)
    p1 = paras[1] if len(paras) > 1 else (summary or p0)

    if ai_script and isinstance(ai_script.get("scenes"), list) and len(ai_script["scenes"]) >= 4:
        scenes_out: list[dict[str, Any]] = []
        tempo_durs = [2.6, 3.8, 4.0, 4.4, 3.6, 3.2]
        for idx, sc in enumerate(ai_script["scenes"][:6]):
            sc_copy = dict(sc)
            for tk in ("kicker", "headline", "heading", "fact", "quote", "callout", "angle_text", "narration"):
                if tk in sc_copy and isinstance(sc_copy[tk], str):
                    sc_copy[tk] = sanitize_ascii_text(sc_copy[tk])
            if isinstance(sc_copy.get("points"), list):
                sc_copy["points"] = [sanitize_ascii_text(str(pt)) for pt in sc_copy["points"][:3]]
            if idx == 0:
                sc_copy["kicker"] = ch.get("default_kicker", "SIGNAL DESK")
            sc_copy["duration"] = min(float(sc_copy.get("duration") or tempo_durs[idx]), tempo_durs[idx])
            scenes_out.append(sc_copy)
        return {
            **ai_script,
            "channel": CHANNEL_KEY,
            "engine_standard": "v7_high_tempo_viral_investigative_shorts",
            "title": title,
            "source": sanitize_ascii_text(str(story.get("source") or "Public Filing")),
            "image": str(story.get("image") or ""),
            "scenes": scenes_out,
        }

    def _clip_words(txt: str, max_words: int) -> str:
        words = txt.split()
        return " ".join(words[:max_words])

    pts = [
        _clip_words(p0, 9) or "Records flag sudden cost shift",
        _clip_words(p1, 9) or "Filings reveal overlooked household exposure",
        "Next deadline decides who pays the bill",
    ]
    return {
        "channel": CHANNEL_KEY,
        "engine_standard": "v7_high_tempo_viral_investigative_shorts",
        "variant": "timeline_chronicle",
        "pacing": "fast_flash",
        "outro_style": "insider_follow_up",
        "source": sanitize_ascii_text(str(story.get("source") or "Public Records")),
        "title": title,
        "image": str(story.get("image") or ""),
        "scenes": [
            {
                "type": "hook",
                "duration": 2.6,
                "kicker": ch.get("default_kicker", "SIGNAL DESK"),
                "headline": title[:78],
                "narration": _clip_words(p0, 14) or title[:100],
            },
            {
                "type": "context",
                "duration": 3.8,
                "heading": "THE FILING",
                "fact": (summary or p0)[:115],
                "narration": _clip_words(summary or p0, 15),
            },
            {
                "type": "evidence",
                "duration": 4.0,
                "quote": p1[:145],
                "callout": "LOOK AT THE FINE PRINT",
                "narration": _clip_words(p1, 16),
            },
            {
                "type": "points",
                "duration": 4.4,
                "heading": "THREE RED FLAGS",
                "points": pts,
                "narration": "Three numbers inside this record explain why households are watching closely.",
            },
            {
                "type": "angle",
                "duration": 3.6,
                "heading": "WHO PAYS NEXT",
                "angle_text": "Regulators and consumers now face the fallout.",
                "narration": "Now regulators and everyday families are watching who absorbs the cost next.",
            },
            {
                "type": "outro",
                "duration": 3.2,
                "narration": "Follow Signal Desk and check the pinned breakdown for the full paper trail.",
            },
        ],
    }


def resolve_signal_desk_channel(comp_key: str, channels: dict[str, Any]) -> tuple[str, dict[str, Any], dict[str, Any]]:
    ch = channels.get(CHANNEL_KEY)
    if not isinstance(ch, dict) or ch.get("enabled", True) is False:
        raise RuntimeError("Channel 'sigd' (Signal Desk) is missing or disabled in channels.json")
    if str(ch.get("account_group") or "").strip().lower() != EXPECTED_ACCOUNT_GROUP:
        raise RuntimeError("Channel 'sigd' must belong to account_group 'acc3'")
    if not comp_key:
        raise RuntimeError("Missing COMPOSIO_API_KEY_ACC3 for Signal Desk (acc3)")

    inspection = inspect_composio_cluster(comp_key, target_name="Signal Desk")
    tmatch = inspection.get("target_match") or {}
    pid = str(tmatch.get("id") or resolve_live_page_id(comp_key, ch) or "").strip()
    if not pid:
        raise RuntimeError("Could not resolve live Signal Desk page_id on Composio Cluster 3")
    if pid != str(ch.get("page_id") or EXPECTED_PAGE_ID).strip():
        raise RuntimeError(f"Signal Desk page_id mismatch: expected {ch.get('page_id')}, got {pid}")
    if tmatch and tmatch.get("token_health_ok") is False:
        raise RuntimeError(f"Signal Desk token health check failed: {tmatch.get('detail_error', 'unknown')}")
    return pid, ch, inspection


def _emit_result(payload: dict[str, Any]) -> None:
    print("=== SIGNAL_DESK_PUBLISHER_RESULT_JSON ===")
    print(json.dumps(payload, indent=2, ensure_ascii=False))
    print("=== END_RESULT_JSON ===")


def _run_drive_queue_slot(
    session: requests.Session,
    comp_key: str,
    page_id: str,
    ch: dict[str, Any],
    dedup_index: dict[str, Any],
    args: argparse.Namespace,
) -> dict[str, Any] | None:
    """Publish one _READY.txt episode from Drive SignalDesk_Queue if configured and present."""
    folder_id = os.environ.get("GDRIVE_SIGNAL_DESK_QUEUE_FOLDER_ID", "").strip()
    gdrive_comp_key = os.environ.get("GDRIVE_COMPOSIO_API_KEY", "").strip()
    has_oauth = bool(os.environ.get("GDRIVE_TOKEN_JSON", "").strip() or os.environ.get("GDRIVE_REFRESH_TOKEN", "").strip())
    if not folder_id and not has_oauth and not gdrive_comp_key:
        return None
    try:
        drive_auth = get_gdrive_client(session, gdrive_comp_key)
        verify_drive_account(session, drive_auth)
        if not folder_id:
            folder_id = find_queue_folder_id(session, drive_auth, DEFAULT_QUEUE_FOLDER_NAME, "")
        if not folder_id:
            print(f"[SIGD DRIVE INFO] No '{DEFAULT_QUEUE_FOLDER_NAME}' folder on Drive yet; falling back to v7 investigative engine.")
            return None
        ready_items, _pending = scan_ready_episodes(session, drive_auth, folder_id)
    except Exception as exc:
        if args.mode == "queue":
            raise
        print(f"[SIGD DRIVE INFO] Queue unavailable ({exc}); falling back to v7 investigative engine.")
        return None

    for item, files in ready_items:
        ep_name = str(item.get("name") or "").strip()
        by_name = {f.get("name", ""): f for f in files}
        meta_file = by_name.get("meta.json") or by_name.get("metadata.json")
        if not meta_file:
            continue
        meta = json.loads(drive_download_bytes(session, drive_auth, meta_file["id"]).decode("utf-8-sig"))
        title = str(meta.get("fb_title") or meta.get("title") or ep_name).strip()
        art_url = str(meta.get("article_url") or meta.get("story_url") or "").strip()
        blocked, reason = is_topic_blocked_by_flagships(
            title,
            art_url,
            art_url,
            dedup_index,
            episode=ep_name,
            check_flagship_urls=False,
        )
        if blocked:
            print(f"[SIGD DEDUP SKIP] Drive episode '{ep_name}' skipped: {reason}")
            continue

        manifest_file = by_name.get("manifest.json")
        manifest = json.loads(drive_download_bytes(session, drive_auth, manifest_file["id"]).decode("utf-8-sig")) if manifest_file else {}
        mp4_files = [f for f in files if str(f.get("name", "")).lower().endswith(".mp4")]
        part_files = sort_part_files(files)
        if not mp4_files and not part_files:
            continue

        with tempfile.TemporaryDirectory(prefix="sigd_q_") as tmpdir:
            tmp = Path(tmpdir)
            out_mp4 = tmp / f"{ep_name}.mp4"
            hasher = hashlib.sha256()
            actual_bytes = 0
            with out_mp4.open("wb") as fh:
                if part_files:
                    for pf in part_files:
                        actual_bytes += drive_stream_to_file(session, drive_auth, pf["id"], fh, hasher=hasher)
                else:
                    actual_bytes += drive_stream_to_file(session, drive_auth, mp4_files[0]["id"], fh, hasher=hasher)

            actual_sha = hasher.hexdigest().lower()
            exp_sha = str(manifest.get("sha256") or meta.get("sha256") or "").strip().lower()
            if exp_sha and actual_sha != exp_sha:
                raise RuntimeError(f"SHA-256 mismatch for {ep_name}: {actual_sha} != {exp_sha}")

            caption = sanitize_ascii_text(str(meta.get("fb_caption") or meta.get("caption") or title).strip())
            thumb_file = select_thumbnail_file(files)
            if args.dry_run:
                return {
                    "status": "dry_run_ok",
                    "mode": "drive_queue",
                    "episode": ep_name,
                    "title": title,
                    "bytes": actual_bytes,
                    "sha256": actual_sha,
                    "dedup_status": reason,
                }

            video_url = upload_mp4_to_release(out_mp4)
            post_id = publish_reel_via_composio(session, comp_key, page_id, video_url, title, caption, mp4_path=out_mp4)
            fb_thumb_ok = False
            if thumb_file:
                t_path = tmp / thumb_file["name"]
                with t_path.open("wb") as tfh:
                    drive_stream_to_file(session, drive_auth, thumb_file["id"], tfh)
                t_res = upload_fb_reel_thumbnail(session, comp_key, page_id, post_id, t_path)
                fb_thumb_ok = bool(t_res.get("ok"))

            utm_art = ensure_utm(art_url, "fb_sigd", "reels_comment", "signal_desk") if art_url else ""
            raw_c1 = str(meta.get("fb_first_comment") or meta.get("first_comment") or "").strip()
            comment_id = ""
            if raw_c1:
                if utm_art:
                    check_url_http_200(session, utm_art)
                req_sub = "mwnwire.live" if "mwnwire.live" in raw_c1 else ""
                comment_id = post_first_comment_verified(
                    session, comp_key, page_id, post_id, raw_c1, required_substring=req_sub
                )

            now_iso = utc_now_iso()
            ep_rec = {
                "episode": ep_name,
                "channel": CHANNEL_KEY,
                "account_group": EXPECTED_ACCOUNT_GROUP,
                "page_id": page_id,
                "engine_standard": "v7_high_tempo_viral_investigative_shorts",
                "source": "signal_desk_drive_queue",
                "title": title,
                "article_url": utm_art or art_url,
                "sha256": actual_sha,
                "bytes": actual_bytes,
                "fb_published": True,
                "fb_post_id": post_id,
                "fb_video_url": video_url,
                "fb_thumbnail_ok": fb_thumb_ok,
                "fb_comment_id": comment_id or None,
                "published_at": now_iso,
                "fb_published_at": now_iso,
            }
            append_json_record(EPISODES_LOG_PATH, ep_rec)
            upsert_posted_reel_record(
                get_posted_log_path(EXPECTED_ACCOUNT_GROUP, Path("data")),
                {
                    "channel": CHANNEL_KEY,
                    "page_id": page_id,
                    "post_id": post_id,
                    "account_group": EXPECTED_ACCOUNT_GROUP,
                    "video_url": video_url,
                    "story_url": art_url,
                    "article_url": utm_art or art_url,
                    "title": title,
                    "first_comment_text": raw_c1,
                    "comment_id": comment_id,
                    "has_link": bool(comment_id and utm_art),
                    "posted_at": now_iso,
                    "source": "signal_desk_drive_queue",
                },
            )
            drive_delete_folder(session, drive_auth, item["id"])
            cleanup_old_release_assets(max_age_hours=24)
            return {"status": "published", "mode": "drive_queue", **ep_rec}
    return None


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)

    ap = argparse.ArgumentParser(description="Signal Desk (Acc3) Automated v7 Publishing Pipeline")
    ap.add_argument("--dry-run", action="store_true", help="Verify Cluster 3 auth, dedup, and v7 story selection without publishing")
    ap.add_argument("--verify-only", action="store_true", help="Verify Cluster 3 Composio connection and Signal Desk health only")
    ap.add_argument("--skip-jitter", action="store_true", help="Skip 0-45m natural jitter before publishing")
    ap.add_argument("--mode", choices=["auto", "queue", "v7"], default="auto")
    args = ap.parse_args()

    ops_rules = load_ops_rules()
    paused_groups = get_paused_account_groups(ops_rules)
    if EXPECTED_ACCOUNT_GROUP in paused_groups and not args.dry_run and not args.verify_only:
        print("[OPS_RULES] Cluster 3 (acc3) is paused in ops_rules.json — exiting cleanly.")
        _emit_result({"status": "paused", "channel": CHANNEL_KEY, "account_group": EXPECTED_ACCOUNT_GROUP, "timestamp": utc_now_iso()})
        return 0

    channels = json.loads(Path("channels.json").read_text(encoding="utf-8"))
    ch = channels.get(CHANNEL_KEY) or {}
    comp_key = resolve_composio_key(ch)

    if args.verify_only or (args.dry_run and not comp_key):
        if not comp_key:
            print("[DRY-RUN WARN] COMPOSIO_API_KEY_ACC3 unset locally; validating static config & cross-channel dedup.")
            dedup_idx = build_cross_channel_dedup_index(Path("data"))
            payload = {
                "status": "dry_run_offline_ok",
                "channel": CHANNEL_KEY,
                "page_id": str(ch.get("page_id") or EXPECTED_PAGE_ID),
                "account_group": EXPECTED_ACCOUNT_GROUP,
                "dedup_counts": {
                    "own_urls": len(dedup_idx["own_urls"]),
                    "flagship_urls": len(dedup_idx["flagship_all_urls"]),
                    "flagship_recent_kw": len(dedup_idx["flagship_recent_kw"]),
                },
                "timestamp": utc_now_iso(),
            }
            _emit_result(payload)
            return 0

    page_id, ch, inspection = resolve_signal_desk_channel(comp_key, channels)
    print(f"[SIGD AUTH OK] Signal Desk page_id={page_id} connections={len(inspection.get('connections', []))} token_health_ok=True")

    if args.verify_only:
        _emit_result({
            "status": "verified",
            "channel": CHANNEL_KEY,
            "page_id": page_id,
            "account_group": EXPECTED_ACCOUNT_GROUP,
            "inspection": inspection,
            "timestamp": utc_now_iso(),
        })
        return 0

    cross_hours = float((ops_rules.get("facebook_reels_policy") or {}).get("cross_cluster_dedup_hours", 72))
    dedup_index = build_cross_channel_dedup_index(Path("data"), cross_cluster_hours=cross_hours)

    import auto_pipeline as ap_mod

    posted_acc3 = _load_json_safe(get_posted_log_path(EXPECTED_ACCOUNT_GROUP, Path("data")), [])
    warmup = ap_mod.get_warmup_state(ch, posted_acc3, CHANNEL_KEY, live_pid=page_id, cluster_channels=[CHANNEL_KEY], ignore_slot_schedule=True)
    if warmup["skip"] and not args.dry_run:
        reason = warmup.get("skip_reason") or "daily_quota_reached"
        print(f"[SIGD WARMUP] Skipping today ({reason}): {warmup['recent_24h']}/{warmup['max_daily_posts']}")
        _emit_result({"status": "skipped_quota", "reason": reason, "channel": CHANNEL_KEY, "page_id": page_id, "timestamp": utc_now_iso()})
        return 0

    if not args.dry_run and not args.skip_jitter:
        wait_s = compute_jitter_seconds()
        print(f"[SIGD JITTER] Waiting {wait_s}s ({wait_s / 60.0:.1f}m) within 0-45m natural U.S. prime-time window...")
        if wait_s > 0:
            time.sleep(wait_s)

    session = requests.Session()
    if args.mode in ("auto", "queue"):
        q_res = _run_drive_queue_slot(session, comp_key, page_id, ch, dedup_index, args)
        if q_res is not None:
            _emit_result(q_res)
            write_step_summary(f"### Signal Desk ({q_res.get('status')})\n- Mode: Drive Queue\n- Episode: `{q_res.get('episode')}`")
            return 0
        if args.mode == "queue":
            print("[SIGD QUEUE] No eligible _READY.txt episode in SignalDesk_Queue.")
            _emit_result({"status": "idle_no_ready_episode", "channel": CHANNEL_KEY, "page_id": page_id, "timestamp": utc_now_iso()})
            return 0

    # Autonomous v7 High-Tempo Viral Investigative Shorts Engine
    news = ap_mod.fetch_json(f"{SITE_BASE}/data/news.json")
    reports = ap_mod.fetch_json(f"{SITE_BASE}/data/articles.json")
    slugs = ap_mod.fetch_json(f"{SITE_BASE}/data/slugs.json")

    candidates: list[dict[str, Any]] = []
    blocked_counts: dict[str, int] = {}
    for a in news.get("articles", []):
        u = (a.get("url") or "").strip()
        if u not in reports or not a.get("image"):
            continue
        ok_safe, _ = ap_mod.is_safe_story(a, reports.get(u))
        if not ok_safe:
            continue
        art_u = f"{SITE_BASE}/{slugs.get(u, '')}" if u in slugs else ""
        is_dup, dup_reason = is_topic_blocked_by_flagships(a.get("title", ""), u, art_u, dedup_index)
        if is_dup:
            key_r = dup_reason.split(":", 1)[0]
            blocked_counts[key_r] = blocked_counts.get(key_r, 0) + 1
            continue
        candidates.append(a)

    print(
        f"[SIGD POOL] Eligible unique investigative candidates={len(candidates)} "
        f"(deduped against mwnd/fw/sigd: {blocked_counts})"
    )
    if not candidates:
        print("[SIGD SKIP] No non-duplicate story available after cross-channel dedup.")
        _emit_result({
            "status": "skipped_no_unique_story",
            "channel": CHANNEL_KEY,
            "page_id": page_id,
            "blocked_counts": blocked_counts,
            "timestamp": utc_now_iso(),
        })
        return 0

    pref_cats = set(ch.get("preferred_categories") or [])
    ranked = sorted(candidates, key=lambda x: (0 if x.get("category") in pref_cats else 1))[:18]
    story = ap_mod.ai_pick_niche_story(ch, ranked, reports=reports) if ch.get("niche_rule") else None
    if story == "REJECTED":
        print("[SIGD SKIP] No candidate passed strict investigative niche_rule.")
        _emit_result({"status": "skipped_niche_rejected", "channel": CHANNEL_KEY, "page_id": page_id, "timestamp": utc_now_iso()})
        return 0
    if story is None:
        story = ranked[0]

    report = reports[story["url"]]
    raw_article_url = f"{SITE_BASE}/{slugs.get(story['url'], '')}" if story["url"] in slugs else SITE_BASE
    article_url = ensure_utm(raw_article_url, "fb_sigd", "reels_comment", "signal_desk")
    ai_pkg = ap_mod.ai_write_reel_package(
        ch,
        CHANNEL_KEY,
        story,
        report,
        article_url,
        "Question Hook",
        "Curiosity Gap",
        allow_gear_promo=False,
    )
    if ai_pkg:
        script = build_v7_investigative_script(story, report, ch, ai_script=ai_pkg["script"])
        caption = ai_pkg["caption"]
        first_comment = ai_pkg["first_comment"]
    else:
        script = build_v7_investigative_script(story, report, ch, ai_script=None)
        caption = f"{story['title']}\n\nWatch the 60-second investigative breakdown. #SignalDesk #USNews #Investigation"
        first_comment = f"Full documents & reporting from this breakdown:\n{article_url}"

    cat_tag = re.sub(r"[^A-Za-z0-9]", "", str(story.get("category") or "")) or "Investigation"
    script = ap_mod.sanitize_script_branding(script, ch, CHANNEL_KEY, is_emergency=False)
    caption = sanitize_ascii_text(
        ap_mod.sanitize_reel_caption(caption, fallback_headline=story.get("title", ""), cat_tag=cat_tag, channel_key=CHANNEL_KEY)
    )
    first_comment = ap_mod.sanitize_first_comment(first_comment, article_url, allow_gear=False)

    if args.dry_run:
        payload = {
            "status": "dry_run_ok",
            "mode": "v7_investigative_engine",
            "channel": CHANNEL_KEY,
            "page_id": page_id,
            "connection_id": (inspection.get("connections") or [{}])[0].get("accounts", [{}])[0].get("connection_id", ""),
            "selected_title": story.get("title"),
            "selected_story_url": story.get("url"),
            "article_url": article_url,
            "scenes_count": len(script.get("scenes") or []),
            "blocked_counts": blocked_counts,
            "warmup_stage": warmup.get("stage"),
            "timestamp": utc_now_iso(),
        }
        _emit_result(payload)
        write_step_summary(
            f"### Signal Desk Dry Run OK\n- **Page ID:** `{page_id}`\n- **Candidate:** {story.get('title')}\n- **Dedup Filtered:** `{blocked_counts}`"
        )
        return 0

    out_dir = Path("out")
    out_dir.mkdir(exist_ok=True)
    script_path = out_dir / f"{CHANNEL_KEY}_v7_script.json"
    script_path.write_text(json.dumps(script, indent=2, ensure_ascii=False), encoding="utf-8")

    subprocess.run(
        [
            "python3", "scripts/tts_kokoro.py", "--download-models",
            "--script", str(script_path),
            "--voice", str(ch.get("kokoro_voice", "am_michael")),
            "--speed", str(float(ch.get("kokoro_speed", 1.12))),
            "--fixed-speed",
            "--out-dir", str(out_dir),
        ],
        check=True,
        timeout=300,
    )
    wav_path = out_dir / f"{CHANNEL_KEY}_narration.wav"
    timings = json.loads((out_dir / f"{CHANNEL_KEY}_timings.json").read_text(encoding="utf-8"))
    for sc, tm in zip(script["scenes"], timings["scenes"]):
        sc["duration"] = tm["duration"]
        if "speech_offset" in tm:
            sc["speech_offset"] = tm["speech_offset"]
        if "speech_duration" in tm:
            sc["speech_duration"] = tm["speech_duration"]
    script_path.write_text(json.dumps(script, indent=2, ensure_ascii=False), encoding="utf-8")

    broll_base = out_dir / f"{CHANNEL_KEY}_broll.mp4"
    for old_c in out_dir.glob(f"{CHANNEL_KEY}_broll_*.mp4"):
        old_c.unlink(missing_ok=True)
    subprocess.run(
        [
            "python3", "scripts/fetch_broll.py",
            "--channel", CHANNEL_KEY,
            "--headline", story["title"],
            "--out", str(broll_base),
            "--count", "6",
        ],
        check=False,
        timeout=180,
    )
    clips = sorted(p for p in out_dir.glob(f"{CHANNEL_KEY}_broll_*.mp4") if p.stat().st_size > 180_000)

    ep_code = f"SDV7_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S')}"
    mp4_path = out_dir / f"{CHANNEL_KEY}_{ep_code}.mp4"
    preview_path = out_dir / f"{CHANNEL_KEY}_{ep_code}_thumb.jpg"
    render_cmd = [
        "python3", "scripts/render_reel.py",
        "--channel", CHANNEL_KEY,
        "--script", str(script_path),
        "--audio", str(wav_path),
        "--out", str(mp4_path),
        "--preview", str(preview_path),
    ]
    if clips:
        render_cmd += ["--broll-list", ",".join(str(c) for c in clips)]
    subprocess.run(render_cmd, check=True, timeout=300)

    video_url = upload_mp4_to_release(mp4_path)
    post_id = publish_reel_via_composio(session, comp_key, page_id, video_url, story["title"][:255], caption, mp4_path=mp4_path)
    fb_thumb_ok = False
    if preview_path.exists():
        t_res = upload_fb_reel_thumbnail(session, comp_key, page_id, post_id, preview_path)
        fb_thumb_ok = bool(t_res.get("ok"))

    comment_paused = EXPECTED_ACCOUNT_GROUP in get_comment_paused_account_groups(ops_rules)
    comment_id = ""
    has_link = False
    if not comment_paused:
        link_prob = float(warmup.get("link_comment_prob", ch.get("link_comment_prob", 0.15)))
        if random.random() < link_prob and check_url_http_200(article_url):
            comment_id = post_first_comment_verified(session, comp_key, page_id, post_id, first_comment, required_substring="mwnwire.live")
            has_link = bool(comment_id)

    now_iso = utc_now_iso()
    ep_rec = {
        "episode": ep_code,
        "channel": CHANNEL_KEY,
        "account_group": EXPECTED_ACCOUNT_GROUP,
        "page_id": page_id,
        "engine_standard": "v7_high_tempo_viral_investigative_shorts",
        "source": "signal_desk_v7_auto",
        "title": story["title"],
        "story_url": story["url"],
        "article_url": article_url,
        "fb_published": True,
        "fb_post_id": post_id,
        "fb_video_url": video_url,
        "fb_thumbnail_ok": fb_thumb_ok,
        "fb_comment_id": comment_id or None,
        "published_at": now_iso,
        "fb_published_at": now_iso,
    }
    append_json_record(EPISODES_LOG_PATH, ep_rec)
    upsert_posted_reel_record(
        get_posted_log_path(EXPECTED_ACCOUNT_GROUP, Path("data")),
        {
            "channel": CHANNEL_KEY,
            "page_id": page_id,
            "post_id": post_id,
            "account_group": EXPECTED_ACCOUNT_GROUP,
            "video_url": video_url,
            "story_url": story["url"],
            "article_url": article_url,
            "title": story["title"],
            "category": story.get("category", ""),
            "variant": script.get("variant", "v7_investigative"),
            "first_comment_text": first_comment if has_link else "",
            "comment_id": comment_id,
            "has_link": has_link,
            "posted_at": now_iso,
            "source": "signal_desk_v7_auto",
        },
    )
    cleanup_old_release_assets(max_age_hours=24)
    _emit_result({"status": "published", "mode": "v7_investigative_engine", **ep_rec})
    write_step_summary(f"### Signal Desk v7 Published\n- **Episode:** `{ep_code}`\n- **FB Post ID:** `{post_id}`\n- **Title:** {story['title']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
