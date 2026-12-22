#!/usr/bin/env python3
"""
Signal Desk (sigd / Composio Cluster 3 / acc3) Drive Queue Publishing Pipeline.

Features:
- Fail-closed Cluster 3 auth (`COMPOSIO_API_KEY_ACC3` -> connection `facebook_hummer-okee`,
  verified Fanpage `Signal Desk`, `page_id=1590059920848200`).
- Cross-channel topic deduplication against YouTube (`@mwnwire`),
  Folded World (`fw` / `@FoldedWorldv1`), and Signal Desk's own history via
  URL (UTM-stripped), normalized title, and 72-hour topic keyword overlap.
- 100% Drive Queue (`SignalDesk_Queue` when `_READY.txt` episode is staged);
  if the queue is empty or only has duplicates, exits cleanly without B-roll fallback.
- Persists state in `data/signal_desk_episodes.json` and `data/posted_reels_acc3.json`.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import random
import re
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
    build_fb_utm_url,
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
    is_channel_link_comments_paused,
    is_fb_disabled,
    load_ops_rules,
)

CHANNEL_KEY = "sigd"
EXPECTED_PAGE_ID = "1590059920848200"
EXPECTED_ACCOUNT_GROUP = "acc3"
EPISODES_LOG_PATH = Path("data/signal_desk_episodes.json")
DEFAULT_QUEUE_FOLDER_NAME = "SignalDesk_Queue"
JITTER_MAX_SECONDS = 2700
SITE_BASE = "https://mwnwire.live"
SIGD_UTM_SOURCE = "fb_sigd"
SIGD_UTM_MEDIUM = "comment1"
SIGD_UTM_CAMPAIGN = "signal_desk"
URL_RE = re.compile(r"https?://[^\s]+", re.IGNORECASE)
VN_TZ = timezone(timedelta(hours=7))


def normalize_sigd_url(raw_url: str, episode_slug: str = "") -> str:
    """Force Signal Desk article URLs to canonical utm_source=fb_sigd&utm_medium=comment1&utm_campaign=<episode_slug>."""
    u = str(raw_url or "").strip()
    if not u:
        return ""
    return build_fb_utm_url(u, "sigd", SIGD_UTM_MEDIUM, episode_slug or SIGD_UTM_CAMPAIGN, overwrite=True)


def normalize_sigd_comment_and_url(
    art_url: str,
    raw_comment: str,
    episode_slug: str = "",
) -> tuple[str, str]:
    """Normalize Signal Desk article_url and all URLs inside fb_first_comment to fb_sigd UTM params."""
    base_url = str(art_url or "").strip() or extract_first_url(raw_comment)
    utm_art = normalize_sigd_url(base_url, episode_slug=episode_slug) if base_url else ""
    comment = str(raw_comment or "").strip()
    if not comment:
        return utm_art, ""

    def _replace_url(match: re.Match[str]) -> str:
        raw_found = match.group(0)
        trimmed = re.sub(r"[.,!?;:]+$", "", raw_found)
        trailing = raw_found[len(trimmed):]
        return normalize_sigd_url(trimmed, episode_slug=episode_slug) + trailing

    if URL_RE.search(comment):
        normalized_comment = URL_RE.sub(_replace_url, comment)
    elif utm_art:
        normalized_comment = f"{comment} {utm_art}" if comment.endswith(":") else f"{comment}\n\n{utm_art}"
    else:
        normalized_comment = comment
    return utm_art, normalized_comment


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
    "1st", "2nd", "3rd", "4th", "5th", "first", "second", "third",
}


def _topic_keywords(title: str) -> set[str]:
    tokens = re.findall(r"[a-z0-9]{3,}", str(title or "").lower())
    return {t for t in tokens if t not in _TOPIC_STOPWORDS}


_GEO_ENTITY_ALIASES: dict[str, set[str]] = {
    "ecb_eu": {
        "ecb", "euro", "eurozone", "europe", "european", "lagarde", "brussels",
        "germany", "german", "france", "french", "italy", "italian", "spain", "spanish",
    },
    "japan": {"japan", "japanese", "boj", "yen", "tokyo", "ueda"},
    "uk": {"boe", "britain", "british", "pound", "sterling", "london", "england"},
    "china": {"china", "chinese", "pboc", "yuan", "rmb", "beijing", "shanghai"},
    "canada": {"canada", "canadian", "boc", "ottawa", "loonie"},
    "australia": {"australia", "australian", "rba", "sydney", "canberra"},
    "switzerland": {"switzerland", "swiss", "snb", "franc", "zurich"},
    "india": {"india", "indian", "rbi", "rupee", "delhi", "mumbai"},
    "russia": {"russia", "russian", "moscow", "kremlin", "ruble"},
    "iran": {"iran", "iranian", "tehran", "hormuz"},
    "israel": {"israel", "israeli", "telaviv", "jerusalem"},
    "saudi_opec": {"saudi", "riyadh", "opec"},
    "korea": {"korea", "korean", "seoul", "bok", "won"},
    "taiwan": {"taiwan", "taiwanese", "taipei", "tsmc"},
    "mexico": {"mexico", "mexican", "banxico", "peso"},
    "brazil": {"brazil", "brazilian", "brasilia"},
    "fed_us": {"fed", "fomc", "powell"},
}


def _extract_geo_entities(title: str) -> set[str]:
    tokens = set(re.findall(r"[a-z0-9]+", str(title or "").lower()))
    if not tokens:
        return set()
    return {entity for entity, aliases in _GEO_ENTITY_ALIASES.items() if tokens & aliases}


def has_disjoint_geo_entities(title_a: str, title_b: str) -> bool:
    """Return True when both titles name distinct non-overlapping geo/central-bank entities."""
    ent_a = _extract_geo_entities(title_a)
    ent_b = _extract_geo_entities(title_b)
    return bool(ent_a and ent_b and ent_a.isdisjoint(ent_b))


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
    Build dedup index across Signal Desk's own history plus YouTube (@mwnwire)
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
    """Return (True, reason) if episode/topic duplicates Signal Desk, YouTube (@mwnwire), or Folded World."""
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
            if has_disjoint_geo_entities(title, prev_title):
                continue
            common = cand_kw & prev_kw
            ov = len(common) / max(1, min(len(cand_kw), len(prev_kw)))
            jac = len(common) / max(1, len(cand_kw | prev_kw))
            if len(common) >= 2 and (ov >= 0.45 or jac >= 0.30):
                return True, f"signal_desk_72h_topic_dup:{','.join(sorted(common)[:4])}"
        for src_label, prev_title, prev_kw in idx.get("flagship_recent_kw", []):
            if has_disjoint_geo_entities(title, prev_title):
                continue
            common = cand_kw & prev_kw
            ov = len(common) / max(1, min(len(cand_kw), len(prev_kw)))
            jac = len(common) / max(1, len(cand_kw | prev_kw))
            if len(common) >= 2 and (ov >= 0.45 or jac >= 0.30):
                return True, f"cross_channel_72h_topic_dup({src_label}):{','.join(sorted(common)[:4])}"

    return False, "ok"


def count_recent_posts_24h(
    posted_items: list[dict[str, Any]],
    channel_key: str,
    now_utc: datetime | None = None,
) -> int:
    """Count posts published for `channel_key` within the trailing 24 hours."""
    now_dt = now_utc or datetime.now(timezone.utc)
    cutoff = now_dt - timedelta(hours=24)
    cnt = 0
    for item in posted_items or []:
        if not isinstance(item, dict):
            continue
        if str(item.get("channel") or "").strip().lower() != channel_key.strip().lower():
            continue
        dt = _parse_iso_dt(item.get("posted_at") or item.get("published_at") or item.get("fb_published_at"))
        if dt and dt >= cutoff:
            cnt += 1
    return cnt


def count_posts_today_vn(
    posted_items: list[dict[str, Any]],
    channel_key: str,
    now_utc: datetime | None = None,
) -> int:
    """Count posts published for `channel_key` on the current Vietnam (UTC+7) calendar date."""
    now_dt = (now_utc or datetime.now(timezone.utc)).astimezone(VN_TZ)
    today_vn = now_dt.date()
    cnt = 0
    for item in posted_items or []:
        if not isinstance(item, dict):
            continue
        if str(item.get("channel") or "").strip().lower() != channel_key.strip().lower():
            continue
        dt = _parse_iso_dt(item.get("posted_at") or item.get("published_at") or item.get("fb_published_at"))
        if dt and dt.astimezone(VN_TZ).date() == today_vn:
            cnt += 1
    return cnt


def resolve_max_daily_posts(ch: dict[str, Any], default: int = 3) -> int:
    """Determine daily post cap from channel ramp_schedule without auto_pipeline."""
    ramp = ch.get("ramp_schedule")
    if isinstance(ramp, list) and ramp:
        launch_raw = str(ch.get("launch_date") or "").strip()
        if launch_raw:
            try:
                launch_dt = datetime.strptime(launch_raw, "%Y-%m-%d").date()
                today_vn = (datetime.now(timezone.utc) + timedelta(hours=7)).date()
                day_num = max(1, (today_vn - launch_dt).days + 1)
                for stage in ramp:
                    if not isinstance(stage, dict):
                        continue
                    lo = int(stage.get("min_day") or 1)
                    hi = int(stage.get("max_day") or 9999)
                    if lo <= day_num <= hi:
                        return int(stage.get("max_daily_posts") or default)
            except Exception:
                pass
    return int(ch.get("max_daily_posts") or default)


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
    ops_rules: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Publish one _READY.txt episode from Drive SignalDesk_Queue if configured and present."""
    folder_id = os.environ.get("GDRIVE_SIGNAL_DESK_QUEUE_FOLDER_ID", "").strip()
    gdrive_comp_key = os.environ.get("GDRIVE_COMPOSIO_API_KEY", "").strip()
    has_oauth = bool(os.environ.get("GDRIVE_TOKEN_JSON", "").strip() or os.environ.get("GDRIVE_REFRESH_TOKEN", "").strip())
    if not folder_id and not has_oauth and not gdrive_comp_key:
        return None
    drive_auth = get_gdrive_client(session, gdrive_comp_key)
    verify_drive_account(session, drive_auth)
    if not folder_id:
        folder_id = find_queue_folder_id(session, drive_auth, DEFAULT_QUEUE_FOLDER_NAME, "")
    if not folder_id:
        print(f"[SIGD DRIVE INFO] No '{DEFAULT_QUEUE_FOLDER_NAME}' folder on Drive yet; skipping cleanly.")
        return None
    ready_items, _pending = scan_ready_episodes(session, drive_auth, folder_id)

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
            exp_sha = str(manifest.get("sha256") or manifest.get("total_sha256") or meta.get("sha256") or "").strip().lower()
            if exp_sha and actual_sha != exp_sha:
                raise RuntimeError(f"SHA-256 mismatch for {ep_name}: {actual_sha} != {exp_sha}")

            caption = sanitize_ascii_text(str(meta.get("fb_caption") or meta.get("caption") or title).strip())
            thumb_file = select_thumbnail_file(files)
            link_comments_paused = is_channel_link_comments_paused(
                CHANNEL_KEY,
                ch_cfg=ch,
                rules=ops_rules,
            )
            if args.dry_run:
                return {
                    "status": "dry_run_ok",
                    "mode": "drive_queue",
                    "episode": ep_name,
                    "title": title,
                    "bytes": actual_bytes,
                    "sha256": actual_sha,
                    "dedup_status": reason,
                    "link_comments_paused": link_comments_paused,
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

            raw_c1 = str(meta.get("fb_first_comment") or meta.get("first_comment") or "").strip()
            utm_art, normalized_c1 = normalize_sigd_comment_and_url(
                art_url,
                raw_c1,
                episode_slug=str(meta.get("episode") or ep_name),
            )
            comment_id = ""
            logged_c1 = ""
            if link_comments_paused:
                paused_map = (
                    ((ops_rules or {}).get("clusters") or {})
                    .get(EXPECTED_ACCOUNT_GROUP, {})
                    .get("channel_link_comments_paused_until", {})
                )
                until_note = str(
                    ch.get("link_comments_paused_until")
                    or (paused_map.get(CHANNEL_KEY) if isinstance(paused_map, dict) else "")
                    or "configured gate"
                ).strip()
                print(
                    f"[SIGD LINK SAFETY GATE] External-link Comment #1 paused through {until_note} UTC; "
                    "skipping Comment #1 while keeping organic Reel active."
                )
            elif normalized_c1:
                if utm_art:
                    check_url_http_200(session, utm_art)
                req_sub = "mwnwire.live" if "mwnwire.live" in normalized_c1 else ""
                comment_id = post_first_comment_verified(
                    session, comp_key, page_id, post_id, normalized_c1, required_substring=req_sub
                )
                logged_c1 = normalized_c1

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
                "fb_comment_paused": bool(link_comments_paused),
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
                    "first_comment_text": logged_c1,
                    "comment_id": comment_id,
                    "has_link": bool(comment_id and utm_art and not link_comments_paused),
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

    ap = argparse.ArgumentParser(description="Signal Desk (Acc3) Drive Queue Publishing Pipeline")
    ap.add_argument("--dry-run", action="store_true", help="Verify Cluster 3 auth, dedup, and Drive Queue without publishing")
    ap.add_argument("--verify-only", action="store_true", help="Verify Cluster 3 Composio connection and Signal Desk health only")
    ap.add_argument("--skip-jitter", action="store_true", help="Skip 0-45m natural jitter before publishing")
    ap.add_argument("--mode", choices=["queue", "auto"], default="queue")
    args = ap.parse_args()

    ops_rules = load_ops_rules()
    channels = json.loads(Path("channels.json").read_text(encoding="utf-8"))
    ch = channels.get(CHANNEL_KEY) or {}
    paused_groups = get_paused_account_groups(ops_rules)
    fb_disabled = is_fb_disabled(ops_rules, ch_cfg=ch)
    if (fb_disabled or EXPECTED_ACCOUNT_GROUP in paused_groups) and not args.dry_run and not args.verify_only:
        reason = "disabled" if fb_disabled else "paused"
        print(f"[OPS_RULES] Cluster 3 (acc3 / {CHANNEL_KEY}) Facebook is {reason} — exiting cleanly.")
        _emit_result({"status": reason, "channel": CHANNEL_KEY, "account_group": EXPECTED_ACCOUNT_GROUP, "timestamp": utc_now_iso()})
        return 0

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

    posted_acc3 = _load_json_safe(get_posted_log_path(EXPECTED_ACCOUNT_GROUP, Path("data")), [])
    posts_today = count_posts_today_vn(posted_acc3, CHANNEL_KEY)
    max_daily = resolve_max_daily_posts(ch, default=3)
    if posts_today >= max_daily and not args.dry_run:
        print(f"[SIGD QUOTA] Skipping today (daily_quota_reached): {posts_today}/{max_daily} (VN day)")
        _emit_result({"status": "skipped_quota", "reason": "daily_quota_reached", "channel": CHANNEL_KEY, "page_id": page_id, "timestamp": utc_now_iso()})
        return 0

    if not args.dry_run and not args.skip_jitter:
        wait_s = compute_jitter_seconds()
        print(f"[SIGD JITTER] Waiting {wait_s}s ({wait_s / 60.0:.1f}m) within 0-45m natural U.S. prime-time window...")
        if wait_s > 0:
            time.sleep(wait_s)

    session = requests.Session()
    q_res = _run_drive_queue_slot(session, comp_key, page_id, ch, dedup_index, args, ops_rules=ops_rules)
    if q_res is not None:
        _emit_result(q_res)
        write_step_summary(f"### Signal Desk ({q_res.get('status')})\n- Mode: Drive Queue\n- Episode: `{q_res.get('episode')}`")
        return 0

    print("[SIGD QUEUE] No eligible _READY.txt episode in SignalDesk_Queue; skipping cleanly (100% Drive Queue).")
    _emit_result({
        "status": "idle_no_ready_episode",
        "mode": "drive_queue",
        "channel": CHANNEL_KEY,
        "page_id": page_id,
        "timestamp": utc_now_iso(),
    })
    write_step_summary("### Signal Desk (Idle)\n- Mode: 100% Drive Queue\n- Result: No eligible `_READY.txt` episode in `SignalDesk_Queue`; skipped cleanly.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
