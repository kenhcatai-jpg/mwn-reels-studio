#!/usr/bin/env python3
"""
GeoGrid (geogrid / Composio Cluster 3 / acc3) Drive Queue Publishing Pipeline.

Features:
- Fail-closed Cluster 3 auth (`COMPOSIO_API_KEY_ACC3` -> connection `facebook_hummer-okee`,
  verified Fanpage `GeoGrid`, `page_id=1579920025201191`).
- 72-hour cross-channel article & topic deduplication against YouTube (`@mwnwire`),
  Folded World (`fw`), Signal Desk (`sigd`), and GeoGrid's own history.
- 100% Drive Queue (`GeoGrid_Queue` when `_READY.txt` episode is staged);
  reassembles chunked MP4 parts per `manifest.json` with strict per-part and full-file
  SHA-256 verification, strips any URLs from caption, publishes FB Reel with thumbnail,
  immediately posts Comment #1 containing UTM-tagged `article_url`, logs into
  `data/geogrid_episodes.json` & `data/posted_reels_acc3.json`, and deletes/archives
  the processed Drive folder so it is never double-posted.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import random
import sys
import tempfile
import time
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
    GDRIVE_FILES_URL,
    append_json_record,
    check_url_http_200,
    build_fb_utm_url,
    cleanup_old_release_assets,
    composio_mcp_call,
    drive_delete_folder,
    drive_download_bytes,
    drive_stream_to_file,
    ensure_utm,
    extract_first_url,
    find_queue_folder_id,
    get_gdrive_client,
    post_first_comment_verified,
    publish_reel_via_composio,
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
from ops_rules import (  # noqa: E402
    get_paused_account_groups,
    is_fb_disabled,
    load_ops_rules,
)
from signal_desk_publisher import (  # noqa: E402
    SITE_BASE,
    _load_json_safe,
    _norm_title,
    _parse_iso_dt,
    _strip_url_tracking,
    _topic_keywords,
    count_posts_today_vn,
    has_disjoint_geo_entities,
    resolve_max_daily_posts,
    sanitize_ascii_text,
)

CHANNEL_KEY = "geogrid"
EXPECTED_PAGE_ID = "1579920025201191"
EXPECTED_ACCOUNT_GROUP = "acc3"
EPISODES_LOG_PATH = Path("data/geogrid_episodes.json")
DEFAULT_QUEUE_FOLDER_NAME = "GeoGrid_Queue"
DEFAULT_QUEUE_FOLDER_ID = "1TQK9bUdz3iFukA2hkYrTPOnL7XxNWYk5"
JITTER_MAX_SECONDS = 0


def build_geogrid_dedup_index(
    data_dir: Path = Path("data"),
    cross_cluster_hours: float = 72.0,
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    """
    Build dedup index across GeoGrid's own history (all-time episode/URL/title)
    and 72-hour cross-channel window against YouTube (`@mwnwire`), `fw`, and `sigd`.
    """
    now_utc = now_utc or datetime.now(timezone.utc)
    cutoff = now_utc - timedelta(hours=cross_cluster_hours)

    own_urls: set[str] = set()
    own_titles: set[str] = set()
    own_episodes: set[str] = set()
    own_recent_kw: list[tuple[str, set[str]]] = []

    cross_recent_urls: dict[str, str] = {}
    cross_recent_titles: dict[str, str] = {}
    cross_recent_kw: list[tuple[str, str, set[str]]] = []

    def _add_own(rec: dict[str, Any]) -> None:
        ep = str(rec.get("episode") or "").strip().lower()
        if ep:
            own_episodes.add(ep)
        for uk in ("story_url", "article_url", "url"):
            cu = _strip_url_tracking(str(rec.get(uk) or ""))
            if cu and cu != SITE_BASE:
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

    def _add_cross_72h(source_label: str, rec: dict[str, Any]) -> None:
        dt = _parse_iso_dt(
            rec.get("published_at")
            or rec.get("fb_published_at")
            or rec.get("uploaded_at")
            or rec.get("posted_at")
        )
        if not dt or dt < cutoff:
            return
        for uk in ("story_url", "article_url", "url"):
            cu = _strip_url_tracking(str(rec.get(uk) or ""))
            if cu and cu != SITE_BASE:
                cross_recent_urls.setdefault(cu, source_label)
        titles_found: list[str] = []
        for tk in ("title", "fb_title", "yt_title", "hook"):
            raw_t = str(rec.get(tk) or "").strip()
            nt = _norm_title(raw_t)
            if nt:
                cross_recent_titles.setdefault(nt, source_label)
                titles_found.append(raw_t)
        if titles_found:
            kw = _topic_keywords(titles_found[0])
            if len(kw) >= 2:
                cross_recent_kw.append((source_label, titles_found[0], kw))

    gg_eps = _load_json_safe(data_dir / "geogrid_episodes.json", [])
    if isinstance(gg_eps, list):
        for rec in gg_eps:
            if isinstance(rec, dict) and (rec.get("fb_published") or rec.get("fb_post_id")):
                _add_own(rec)

    acc3_posts = _load_json_safe(data_dir / "posted_reels_acc3.json", [])
    if isinstance(acc3_posts, list):
        for rec in acc3_posts:
            if not isinstance(rec, dict):
                continue
            ch_k = str(rec.get("channel") or "").strip().lower()
            if ch_k == CHANNEL_KEY:
                _add_own(rec)
            elif ch_k == "sigd":
                _add_cross_72h("sigd", rec)

    sd_eps = _load_json_safe(data_dir / "signal_desk_episodes.json", [])
    if isinstance(sd_eps, list):
        for rec in sd_eps:
            if isinstance(rec, dict) and (rec.get("fb_published") or rec.get("fb_post_id")):
                _add_cross_72h("sigd", rec)

    yt_obj = _load_json_safe(data_dir / "youtube_episodes.json", {})
    yt_eps = yt_obj.get("episodes", []) if isinstance(yt_obj, dict) else (yt_obj if isinstance(yt_obj, list) else [])
    for rec in yt_eps:
        if isinstance(rec, dict):
            _add_cross_72h("mwnd", rec)

    fw_eps = _load_json_safe(data_dir / "folded_world_episodes.json", [])
    if isinstance(fw_eps, list):
        for rec in fw_eps:
            if isinstance(rec, dict):
                _add_cross_72h("fw", rec)

    acc2_posts = _load_json_safe(data_dir / "posted_reels_acc2.json", [])
    if isinstance(acc2_posts, list):
        for rec in acc2_posts:
            if isinstance(rec, dict):
                ch_k = str(rec.get("channel") or "").strip().lower()
                if ch_k in ("mwnd", "fw"):
                    _add_cross_72h(ch_k, rec)

    return {
        "own_urls": own_urls,
        "own_titles": own_titles,
        "own_episodes": own_episodes,
        "own_recent_kw": own_recent_kw,
        "cross_recent_urls": cross_recent_urls,
        "cross_recent_titles": cross_recent_titles,
        "cross_recent_kw": cross_recent_kw,
    }


def is_geogrid_topic_blocked(
    title: str,
    story_url: str = "",
    article_url: str = "",
    dedup_index: dict[str, Any] | None = None,
    episode: str = "",
) -> tuple[bool, str]:
    """Return (True, reason) if episode/topic duplicates GeoGrid or 72h YouTube (@mwnwire)/fw/sigd."""
    idx = dedup_index or {}
    if episode and episode.strip().lower() in idx.get("own_episodes", set()):
        return True, f"already_published_episode:{episode}"

    cross_urls = idx.get("cross_recent_urls") or {}
    for raw_u in (story_url, article_url):
        cu = _strip_url_tracking(raw_u)
        if not cu or cu == SITE_BASE:
            continue
        if cu in idx.get("own_urls", set()):
            return True, "already_published_on_geogrid_url"
        if cu in cross_urls:
            return True, f"cross_channel_72h_url_dup({cross_urls[cu]})"

    nt = _norm_title(title)
    cross_titles = idx.get("cross_recent_titles") or {}
    if nt:
        if nt in idx.get("own_titles", set()):
            return True, "already_published_on_geogrid_title"
        if nt in cross_titles:
            return True, f"cross_channel_72h_title_dup({cross_titles[nt]})"

    cand_kw = _topic_keywords(title)
    if len(cand_kw) >= 2:
        for prev_title, prev_kw in idx.get("own_recent_kw", []):
            if has_disjoint_geo_entities(title, prev_title):
                continue
            common = cand_kw & prev_kw
            ov = len(common) / max(1, min(len(cand_kw), len(prev_kw)))
            jac = len(common) / max(1, len(cand_kw | prev_kw))
            if len(common) >= 2 and (ov >= 0.45 or jac >= 0.30):
                return True, f"geogrid_72h_topic_dup:{','.join(sorted(common)[:4])}"
        for src_label, prev_title, prev_kw in idx.get("cross_recent_kw", []):
            if has_disjoint_geo_entities(title, prev_title):
                continue
            common = cand_kw & prev_kw
            ov = len(common) / max(1, min(len(cand_kw), len(prev_kw)))
            jac = len(common) / max(1, len(cand_kw | prev_kw))
            if len(common) >= 2 and (ov >= 0.45 or jac >= 0.30):
                return True, f"cross_channel_72h_topic_dup({src_label}):{','.join(sorted(common)[:4])}"

    return False, "ok"


def resolve_geogrid_channel(comp_key: str, channels: dict[str, Any]) -> tuple[str, dict[str, Any], dict[str, Any]]:
    ch = channels.get(CHANNEL_KEY)
    if not isinstance(ch, dict) or ch.get("enabled", True) is False:
        raise RuntimeError("Channel 'geogrid' (GeoGrid) is missing or disabled in channels.json")
    if str(ch.get("account_group") or "").strip().lower() != EXPECTED_ACCOUNT_GROUP:
        raise RuntimeError("Channel 'geogrid' must belong to account_group 'acc3'")
    if not comp_key:
        raise RuntimeError("Missing COMPOSIO_API_KEY_ACC3 for GeoGrid (acc3)")

    inspection = inspect_composio_cluster(comp_key, target_name="GeoGrid")
    tmatch = inspection.get("target_match") or {}
    pid = str(tmatch.get("id") or resolve_live_page_id(comp_key, ch) or "").strip()
    if not pid:
        raise RuntimeError("Could not resolve live GeoGrid page_id on Composio Cluster 3")
    expected_pid = str(ch.get("page_id") or EXPECTED_PAGE_ID).strip()
    if pid != expected_pid:
        raise RuntimeError(f"GeoGrid page_id mismatch: expected {expected_pid}, got {pid}")
    if tmatch and tmatch.get("token_health_ok") is False:
        raise RuntimeError(f"GeoGrid token health check failed: {tmatch.get('detail_error', 'unknown')}")
    return pid, ch, inspection


def build_geogrid_first_comment(raw_comment: str, utm_article_url: str) -> str:
    c1 = str(raw_comment or "").strip()
    utm = str(utm_article_url or "").strip()
    if not utm:
        return c1
    if utm in c1:
        return c1
    bare = _strip_url_tracking(utm)
    if bare and bare in c1:
        # Replace bare URL (without UTM) if present so Comment #1 always carries UTM tracking
        for token in c1.split():
            if _strip_url_tracking(token) == bare:
                return c1.replace(token, utm, 1)
    if c1:
        return f"{c1}\n\nRead more: {utm}"
    return f"Full report: {utm}"


def _archive_or_delete_drive_folder(
    session: requests.Session,
    drive_auth: dict[str, str],
    folder_id: str,
    files: list[dict[str, Any]],
) -> str:
    """Delete processed Drive episode folder; fallback to trashing or removing _READY.txt."""
    try:
        drive_delete_folder(session, drive_auth, folder_id)
        return "deleted"
    except Exception as del_exc:
        print(f"[GEOGRID DRIVE WARN] drive_delete_folder failed ({del_exc}); attempting trash fallback...")
    if drive_auth.get("mode") == "oauth":
        resp = session.patch(
            f"{GDRIVE_FILES_URL}/{folder_id}",
            params={"supportsAllDrives": "true"},
            headers={"Authorization": f"Bearer {drive_auth['token']}", "Content-Type": "application/json"},
            json={"trashed": True},
            timeout=30,
        )
        if 200 <= resp.status_code < 300:
            return "trashed"
    else:
        res = composio_mcp_call(
            session,
            drive_auth["comp_key"],
            "COMPOSIO_PROXY_EXECUTE",
            {
                "toolkit_slug": "googledrive",
                "method": "PATCH",
                "endpoint": f"{GDRIVE_FILES_URL}/{folder_id}?supportsAllDrives=true",
                "body": {"trashed": True},
            },
        )
        if res.get("successful"):
            return "trashed"
    for f in files:
        if (f.get("name") or "").strip().lower() in {"_ready.txt", "_ready"}:
            drive_delete_folder(session, drive_auth, f["id"])
            return "ready_marker_removed"
    raise RuntimeError(f"Failed to archive/delete Drive folder {folder_id}")


def _emit_result(payload: dict[str, Any]) -> None:
    print("=== GEOGRID_PUBLISHER_RESULT_JSON ===")
    print(json.dumps(payload, indent=2, ensure_ascii=False))
    print("=== END_RESULT_JSON ===")


def resolve_manifest_part_spec(part_spec: Any) -> tuple[str, str, int | None]:
    """Extract (filename, sha256, size_bytes) from a manifest part entry supporting legacy and v2 schemas."""
    if isinstance(part_spec, str):
        return part_spec.strip(), "", None
    if not isinstance(part_spec, dict):
        return "", "", None
    pname = str(part_spec.get("name") or part_spec.get("filename") or part_spec.get("file") or "").strip()
    exp_p_sha = str(part_spec.get("sha256") or "").strip().lower()
    raw_p_size = part_spec.get("size") if part_spec.get("size") is not None else part_spec.get("size_bytes")
    exp_p_size = int(raw_p_size) if raw_p_size is not None else None
    return pname, exp_p_sha, exp_p_size


def resolve_manifest_totals(
    manifest: dict[str, Any],
    meta: dict[str, Any],
    ep_name: str,
) -> tuple[str, str, int | None]:
    """Extract (out_filename, expected_sha256, expected_size_bytes) supporting legacy and v2 manifest schemas."""
    m = manifest if isinstance(manifest, dict) else {}
    mt = meta if isinstance(meta, dict) else {}
    out_filename = str(
        m.get("filename")
        or m.get("target_filename")
        or m.get("original_filename")
        or mt.get("video_filename")
        or f"{ep_name}.mp4"
    ).strip()
    exp_sha = str(m.get("sha256") or m.get("total_sha256") or mt.get("sha256") or "").strip().lower()
    raw_size = m.get("size") if m.get("size") is not None else m.get("total_size_bytes")
    exp_size = int(raw_size) if raw_size is not None else None
    return out_filename, exp_sha, exp_size


def _run_drive_queue_slot(
    session: requests.Session,
    comp_key: str,
    page_id: str,
    ch: dict[str, Any],
    dedup_index: dict[str, Any],
    args: argparse.Namespace,
) -> dict[str, Any] | None:
    """Publish one _READY.txt episode from Drive GeoGrid_Queue if configured and present."""
    folder_id = os.environ.get("GDRIVE_GEOGRID_QUEUE_FOLDER_ID", "").strip()
    gdrive_comp_key = os.environ.get("GDRIVE_COMPOSIO_API_KEY", "").strip()
    has_oauth = bool(os.environ.get("GDRIVE_TOKEN_JSON", "").strip() or os.environ.get("GDRIVE_REFRESH_TOKEN", "").strip())
    if not folder_id and not has_oauth and not gdrive_comp_key:
        return None
    drive_auth = get_gdrive_client(session, gdrive_comp_key)
    verify_drive_account(session, drive_auth)
    if not folder_id:
        folder_id = find_queue_folder_id(session, drive_auth, DEFAULT_QUEUE_FOLDER_NAME, DEFAULT_QUEUE_FOLDER_ID)
    if not folder_id:
        print(f"[GEOGRID DRIVE INFO] No '{DEFAULT_QUEUE_FOLDER_NAME}' folder on Drive yet; skipping cleanly.")
        return None

    target_folder = str(getattr(args, "target_folder", "") or "").strip()
    allow_repost = bool(getattr(args, "allow_repost", False))

    ready_items, _pending = scan_ready_episodes(session, drive_auth, folder_id)
    for item, files in ready_items:
        ep_name = str(item.get("name") or "").strip()
        item_id = str(item.get("id") or "").strip()
        if target_folder and ep_name != target_folder and item_id != target_folder:
            continue
        if ep_name.lower().startswith(("_archive", "_posted")):
            continue
        if any((f.get("name") or "").strip().lower() in {"_posted.txt", "_posted"} for f in files):
            print(f"[GEOGRID DRIVE SKIP] Folder '{ep_name}' already has _POSTED marker.")
            continue

        by_name = {f.get("name", ""): f for f in files}
        meta_file = by_name.get("metadata.json") or by_name.get("meta.json")
        if not meta_file:
            print(f"[GEOGRID DRIVE SKIP] Folder '{ep_name}' missing metadata.json.")
            continue
        meta = json.loads(drive_download_bytes(session, drive_auth, meta_file["id"]).decode("utf-8-sig"))
        ep_id = str(meta.get("episode_id") or ep_name).strip()
        title = str(meta.get("fb_title") or meta.get("title") or ep_id).strip()
        art_url = str(meta.get("article_url") or meta.get("story_url") or "").strip()

        blocked, reason = is_geogrid_topic_blocked(
            title,
            story_url=art_url,
            article_url=art_url,
            dedup_index=dedup_index,
            episode=ep_id,
        )
        if not blocked and ep_id != ep_name:
            blocked, reason = is_geogrid_topic_blocked(
                title,
                story_url=art_url,
                article_url=art_url,
                dedup_index=dedup_index,
                episode=ep_name,
            )
        if blocked:
            if allow_repost:
                print(f"[GEOGRID DEDUP OVERRIDE] allow_repost=True for '{ep_name}' (bypassed: {reason})")
                reason = f"override_allow_repost({reason})"
            else:
                print(f"[GEOGRID DEDUP SKIP] Drive episode '{ep_name}' skipped: {reason}")
                continue

        manifest_file = by_name.get("manifest.json")
        manifest = json.loads(drive_download_bytes(session, drive_auth, manifest_file["id"]).decode("utf-8-sig")) if manifest_file else {}
        manifest_parts = manifest.get("parts") if isinstance(manifest.get("parts"), list) else []
        mp4_files = [f for f in files if str(f.get("name", "")).lower().endswith(".mp4")]
        part_files = sort_part_files(files)
        if not mp4_files and not part_files and not manifest_parts:
            print(f"[GEOGRID DRIVE SKIP] Folder '{ep_name}' has no MP4 or part files.")
            continue

        with tempfile.TemporaryDirectory(prefix="geogrid_q_") as tmpdir:
            tmp = Path(tmpdir)
            out_filename, exp_sha, exp_size = resolve_manifest_totals(manifest, meta, ep_name)
            out_mp4 = tmp / out_filename
            hasher = hashlib.sha256()
            actual_bytes = 0

            with out_mp4.open("wb") as fh:
                if manifest_parts:
                    for part_spec in manifest_parts:
                        pname, exp_p_sha, exp_p_size = resolve_manifest_part_spec(part_spec)
                        pf = by_name.get(pname)
                        if not pf:
                            raise RuntimeError(f"Missing manifest part '{pname}' in Drive folder '{ep_name}'")
                        part_hasher = hashlib.sha256()
                        part_path = tmp / pname
                        with part_path.open("wb") as pfh:
                            p_bytes = drive_stream_to_file(session, drive_auth, pf["id"], pfh, hasher=part_hasher)
                        p_sha = part_hasher.hexdigest().lower()
                        if exp_p_sha and p_sha != exp_p_sha:
                            raise RuntimeError(f"Part SHA-256 mismatch for {pname}: {p_sha} != {exp_p_sha}")
                        if exp_p_size is not None and p_bytes != int(exp_p_size):
                            raise RuntimeError(f"Part size mismatch for {pname}: {p_bytes} != {exp_p_size}")
                        part_bytes = part_path.read_bytes()
                        fh.write(part_bytes)
                        hasher.update(part_bytes)
                        actual_bytes += p_bytes
                        part_path.unlink(missing_ok=True)
                elif part_files:
                    for pf in part_files:
                        actual_bytes += drive_stream_to_file(session, drive_auth, pf["id"], fh, hasher=hasher)
                else:
                    actual_bytes += drive_stream_to_file(session, drive_auth, mp4_files[0]["id"], fh, hasher=hasher)

            actual_sha = hasher.hexdigest().lower()
            if exp_sha and actual_sha != exp_sha:
                raise RuntimeError(f"SHA-256 mismatch for {ep_name}: {actual_sha} != {exp_sha}")
            if exp_size is not None and actual_bytes != int(exp_size):
                raise RuntimeError(f"Size mismatch for {ep_name}: {actual_bytes} != {exp_size}")

            raw_caption = sanitize_ascii_text(str(meta.get("fb_caption") or meta.get("caption") or title).strip())
            caption = sanitize_caption(raw_caption)
            if not caption:
                raise ValueError(f"Refusing to publish GeoGrid Reel '{ep_name}' with empty caption")

            thumb_file = select_thumbnail_file(files)
            raw_c1 = str(meta.get("fb_first_comment") or meta.get("first_comment") or "").strip()
            if not art_url and raw_c1:
                art_url = extract_first_url(raw_c1)
            utm_art = build_fb_utm_url(art_url, CHANNEL_KEY, "comment1", ep_id or ep_name, overwrite=True) if art_url else ""
            final_c1 = build_geogrid_first_comment(raw_c1, utm_art)

            if args.dry_run:
                return {
                    "status": "dry_run_ok",
                    "mode": "drive_queue",
                    "channel": CHANNEL_KEY,
                    "episode": ep_id,
                    "folder_name": ep_name,
                    "title": title,
                    "bytes": actual_bytes,
                    "sha256": actual_sha,
                    "dedup_status": reason,
                    "article_url": utm_art,
                    "has_thumbnail": bool(thumb_file),
                    "has_first_comment": bool(final_c1),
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

            comment_id = ""
            if final_c1:
                if utm_art:
                    check_url_http_200(session, utm_art)
                req_sub = "mwnwire.live" if "mwnwire.live" in final_c1 else ""
                comment_id = post_first_comment_verified(
                    session, comp_key, page_id, post_id, final_c1, required_substring=req_sub
                )

            now_iso = utc_now_iso()
            reel_url = f"https://www.facebook.com/reel/{post_id}"
            ep_rec = {
                "episode": ep_id,
                "folder_name": ep_name,
                "channel": CHANNEL_KEY,
                "account_group": EXPECTED_ACCOUNT_GROUP,
                "page_id": page_id,
                "engine_standard": str(
                    meta.get("format") or meta.get("engine_version") or "v3_diegetic_3d_map_shorts"
                ),
                "source": "geogrid_drive_queue",
                "title": title,
                "article_url": utm_art or art_url,
                "sha256": actual_sha,
                "bytes": actual_bytes,
                "fb_published": True,
                "fb_post_id": post_id,
                "fb_reel_url": reel_url,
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
                    "reel_url": reel_url,
                    "story_url": art_url,
                    "article_url": utm_art or art_url,
                    "title": title,
                    "first_comment_text": final_c1,
                    "comment_id": comment_id,
                    "has_link": bool(comment_id and utm_art),
                    "posted_at": now_iso,
                    "source": "geogrid_drive_queue",
                },
            )
            archive_action = _archive_or_delete_drive_folder(session, drive_auth, item["id"], files)
            cleanup_old_release_assets(max_age_hours=24)
            return {
                "status": "published",
                "mode": "drive_queue",
                "drive_archive_action": archive_action,
                **ep_rec,
            }
    if target_folder:
        raise RuntimeError(f"Target Drive folder '{target_folder}' was not found ready/publishable in {DEFAULT_QUEUE_FOLDER_NAME}")
    return None


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)

    ap = argparse.ArgumentParser(description="GeoGrid (Acc3) Drive Queue Publishing Pipeline")
    ap.add_argument("--dry-run", action="store_true", help="Verify Cluster 3 auth, dedup, and Drive Queue without publishing")
    ap.add_argument("--verify-only", action="store_true", help="Verify Cluster 3 Composio connection and GeoGrid health only")
    ap.add_argument("--skip-jitter", action="store_true", help="Skip optional jitter before publishing")
    ap.add_argument("--target-folder", default="", help="Optional Drive subfolder name or ID to publish exclusively")
    ap.add_argument("--allow-repost", action="store_true", help="Allow re-publishing an episode/topic already in dedup logs (remakes only)")
    ap.add_argument("--bypass-quota", action="store_true", help="Bypass daily VN post quota check (for immediate remake publish)")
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
            dedup_idx = build_geogrid_dedup_index(Path("data"))
            payload = {
                "status": "dry_run_offline_ok",
                "channel": CHANNEL_KEY,
                "page_id": str(ch.get("page_id") or EXPECTED_PAGE_ID),
                "account_group": EXPECTED_ACCOUNT_GROUP,
                "dedup_counts": {
                    "own_urls": len(dedup_idx["own_urls"]),
                    "cross_recent_urls": len(dedup_idx["cross_recent_urls"]),
                    "cross_recent_kw": len(dedup_idx["cross_recent_kw"]),
                },
                "timestamp": utc_now_iso(),
            }
            _emit_result(payload)
            return 0

    page_id, ch, inspection = resolve_geogrid_channel(comp_key, channels)
    print(f"[GEOGRID AUTH OK] GeoGrid page_id={page_id} connections={len(inspection.get('connections', []))} token_health_ok=True")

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
    dedup_index = build_geogrid_dedup_index(Path("data"), cross_cluster_hours=cross_hours)

    posted_acc3 = _load_json_safe(get_posted_log_path(EXPECTED_ACCOUNT_GROUP, Path("data")), [])
    posts_today = count_posts_today_vn(posted_acc3, CHANNEL_KEY)
    max_daily = resolve_max_daily_posts(ch, default=2)
    if posts_today >= max_daily and not args.dry_run and not args.bypass_quota:
        print(f"[GEOGRID QUOTA] Skipping today (daily_quota_reached): {posts_today}/{max_daily} (VN day)")
        _emit_result({"status": "skipped_quota", "reason": "daily_quota_reached", "channel": CHANNEL_KEY, "page_id": page_id, "timestamp": utc_now_iso()})
        return 0
    if posts_today >= max_daily and args.bypass_quota:
        print(f"[GEOGRID QUOTA OVERRIDE] bypass_quota=True ({posts_today}/{max_daily} VN day)")

    if not args.dry_run and not args.skip_jitter and JITTER_MAX_SECONDS > 0:
        wait_s = random.randint(0, JITTER_MAX_SECONDS)
        if wait_s > 0:
            time.sleep(wait_s)

    session = requests.Session()
    q_res = _run_drive_queue_slot(session, comp_key, page_id, ch, dedup_index, args)
    if q_res is not None:
        _emit_result(q_res)
        write_step_summary(
            f"### GeoGrid ({q_res.get('status')})\n"
            f"- Mode: Drive Queue\n"
            f"- Episode: `{q_res.get('episode')}`\n"
            f"- Post ID: `{q_res.get('fb_post_id', '')}`\n"
            f"- Reel URL: {q_res.get('fb_reel_url', '')}\n"
            f"- Comment #1 ID: `{q_res.get('fb_comment_id', '')}`"
        )
        return 0

    print("[GEOGRID QUEUE] No eligible _READY.txt episode in GeoGrid_Queue; skipping cleanly (100% Drive Queue).")
    _emit_result({
        "status": "idle_no_ready_episode",
        "mode": "drive_queue",
        "channel": CHANNEL_KEY,
        "page_id": page_id,
        "timestamp": utc_now_iso(),
    })
    write_step_summary("### GeoGrid (Idle)\n- Mode: 100% Drive Queue\n- Result: No eligible `_READY.txt` episode in `GeoGrid_Queue`; skipped cleanly.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
