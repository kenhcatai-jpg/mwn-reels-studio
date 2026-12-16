#!/usr/bin/env python3
"""
Storage & History Auto-Cleanup for mwn-reels-studio.
- Prunes JSON history/log files older than retention_days (default: 90 days)
  or trims unbounded ID lists to max_items (default: 1000).
- NEVER deletes records within the last 90 days.
- Cleans local temporary files in out/ and tmp/ older than temp_max_age_days (default: 7 days).
- Cleans old .mp4 assets (> release_max_age_days, default: 7 days) on GitHub Release `reels-media`
  when GH_TOKEN and `gh` CLI are available.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path

DEFAULT_TS_KEYS = ("posted_at", "date", "at", "updated_at", "created_at", "posted_ts", "ts")
RELEASE_TAG = "reels-media"
REPO_SLUG = "kenhcatai-jpg/mwn-reels-studio"


def parse_record_timestamp(rec: dict, ts_keys: tuple[str, ...] = DEFAULT_TS_KEYS) -> float | None:
    """Parse ISO-8601 string, YYYY-MM-DD date, or unix timestamp from a record dict."""
    if not isinstance(rec, dict):
        return None
    for k in ts_keys:
        val = rec.get(k)
        if val is None or val == "":
            continue
        if isinstance(val, (int, float)):
            ts = float(val)
            if ts > 1e12:
                ts /= 1000.0
            return ts
        if isinstance(val, str):
            s = val.strip()
            if not s:
                continue
            try:
                if len(s) == 10 and s[4] == "-" and s[7] == "-":
                    dt = datetime.strptime(s, "%Y-%m-%d").replace(tzinfo=timezone.utc)
                    return dt.timestamp()
                dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                return dt.timestamp()
            except Exception:
                continue
    return None


def prune_timestamped_records(
    items: list,
    ts_keys: tuple[str, ...] = DEFAULT_TS_KEYS,
    retention_days: int = 90,
    max_items: int = 1000,
    now_ts: float | None = None,
) -> list:
    """
    Keep ALL records within the last `retention_days` days.
    Drop records strictly older than `retention_days`.
    For records without a parseable timestamp, keep up to `max_items` from the tail.
    """
    if not isinstance(items, list):
        return items
    now = now_ts if now_ts is not None else time.time()
    cutoff = now - retention_days * 86400.0

    kept: list = []
    unparsed: list = []
    for item in items:
        ts = parse_record_timestamp(item, ts_keys=ts_keys) if isinstance(item, dict) else None
        if ts is None:
            unparsed.append(item)
        elif ts >= cutoff:
            kept.append(item)

    if unparsed:
        room = max(0, max_items - len(kept))
        if room > 0:
            kept.extend(unparsed[-room:])
    return kept


def prune_id_list(items: list, max_items: int = 1000) -> list:
    """Deduplicate preserving latest order and keep at most `max_items` entries."""
    if not isinstance(items, list):
        return items
    seen: set = set()
    dedup_rev: list = []
    for item in reversed(items):
        key = item if isinstance(item, (str, int, float)) else json.dumps(item, sort_keys=True)
        if key not in seen:
            seen.add(key)
            dedup_rev.append(item)
    dedup_rev.reverse()
    if len(dedup_rev) > max_items:
        return dedup_rev[-max_items:]
    return dedup_rev


def _save_if_changed(path: Path, data, original_raw: str, dry_run: bool, indent: int = 2) -> bool:
    new_raw = json.dumps(data, indent=indent, ensure_ascii=False) + "\n"
    if new_raw == original_raw:
        return False
    if not dry_run:
        path.write_text(new_raw, encoding="utf-8")
    return True


def prune_json_targets(root: Path, retention_days: int, max_items: int, dry_run: bool) -> list[str]:
    reports: list[str] = []

    # 1. List-of-dicts JSON logs
    list_targets = [
        ("data/posted_reels.json", ("posted_at",)),
        ("data/posted_reels_acc2.json", ("posted_at",)),
        ("data/posted_reels_acc3.json", ("posted_at",)),
        ("data/bsky_posted.json", ("posted_at",)),
        ("data/tg_posted.json", ("posted_at",)),
        ("data/ig_posted.json", ("posted_at",)),
        ("data/pinterest_posted.json", ("posted_at", "created_at")),
        ("data/ig_source_queue.json", ("queued_at", "created_at", "posted_at")),
        ("data/folded_world_episodes.json", ("posted_at", "published_at", "updated_at", "created_at")),
        ("data/fb_graphicnovel_episodes.json", ("posted_at", "published_at", "updated_at", "created_at")),
    ]
    for rel, keys in list_targets:
        p = root / rel
        if not p.exists():
            continue
        raw = p.read_text(encoding="utf-8")
        data = json.loads(raw)
        if isinstance(data, list):
            pruned = prune_timestamped_records(data, ts_keys=keys, retention_days=retention_days, max_items=max_items)
            changed = _save_if_changed(p, pruned, raw, dry_run)
            reports.append(f"{rel}: {len(data)} -> {len(pruned)} (changed={changed})")

    # 2. data/replied_comments.json
    rc_path = root / "data/replied_comments.json"
    if rc_path.exists():
        raw = rc_path.read_text(encoding="utf-8")
        data = json.loads(raw)
        if isinstance(data, list):
            pruned = prune_id_list(data, max_items=max_items)
            changed = _save_if_changed(rc_path, pruned, raw, dry_run)
            reports.append(f"data/replied_comments.json: {len(data)} -> {len(pruned)} (changed={changed})")

    # 3. data/sd_posted.json (preserve all meta/learning/roadmap keys untouched)
    sd_path = root / "data/sd_posted.json"
    if sd_path.exists():
        raw = sd_path.read_text(encoding="utf-8")
        data = json.loads(raw)
        if isinstance(data, dict):
            posts_before = len(data.get("posts") or [])
            ids_before = len(data.get("replied_comment_ids") or [])
            if isinstance(data.get("posts"), list):
                data["posts"] = prune_timestamped_records(
                    data["posts"], ts_keys=("posted_at", "posted_ts"), retention_days=retention_days, max_items=max_items
                )
            if isinstance(data.get("replied_comment_ids"), list):
                data["replied_comment_ids"] = prune_id_list(data["replied_comment_ids"], max_items=max_items)
            changed = _save_if_changed(sd_path, data, raw, dry_run)
            reports.append(
                f"data/sd_posted.json: posts {posts_before}->{len(data.get('posts') or [])}, "
                f"replied_ids {ids_before}->{len(data.get('replied_comment_ids') or [])} (changed={changed})"
            )

    # 4. data/web_health.json
    wh_path = root / "data/web_health.json"
    if wh_path.exists():
        raw = wh_path.read_text(encoding="utf-8")
        data = json.loads(raw)
        if isinstance(data, dict):
            hh_before = len(data.get("health_history") or [])
            if isinstance(data.get("health_history"), list):
                data["health_history"] = prune_timestamped_records(
                    data["health_history"], ts_keys=("date",), retention_days=retention_days, max_items=max_items
                )
            traffic = data.get("traffic")
            if isinstance(traffic, dict):
                if isinstance(traffic.get("daily"), list):
                    traffic["daily"] = prune_timestamped_records(
                        traffic["daily"], ts_keys=("date",), retention_days=retention_days, max_items=max_items
                    )
                if isinstance(traffic.get("fb_daily"), list):
                    traffic["fb_daily"] = prune_timestamped_records(
                        traffic["fb_daily"], ts_keys=("date",), retention_days=retention_days, max_items=max_items
                    )
            changed = _save_if_changed(wh_path, data, raw, dry_run)
            reports.append(
                f"data/web_health.json: health_history {hh_before}->{len(data.get('health_history') or [])} (changed={changed})"
            )

    # 5. data/metrics_history.json
    mh_path = root / "data/metrics_history.json"
    if mh_path.exists():
        raw = mh_path.read_text(encoding="utf-8")
        data = json.loads(raw)
        if isinstance(data, dict) and isinstance(data.get("daily"), list):
            before = len(data["daily"])
            data["daily"] = prune_timestamped_records(
                data["daily"], ts_keys=("date",), retention_days=retention_days, max_items=max_items
            )
            changed = _save_if_changed(mh_path, data, raw, dry_run)
            reports.append(f"data/metrics_history.json: daily {before}->{len(data['daily'])} (changed={changed})")

    # 6. data/bsky_strategy.json
    bs_path = root / "data/bsky_strategy.json"
    if bs_path.exists():
        raw = bs_path.read_text(encoding="utf-8")
        data = json.loads(raw)
        if isinstance(data, dict) and isinstance(data.get("followers_history"), list):
            before = len(data["followers_history"])
            data["followers_history"] = prune_timestamped_records(
                data["followers_history"], ts_keys=("at",), retention_days=retention_days, max_items=max_items
            )
            changed = _save_if_changed(bs_path, data, raw, dry_run)
            reports.append(
                f"data/bsky_strategy.json: followers_history {before}->{len(data['followers_history'])} (changed={changed})"
            )

    # 7. data/ga4_metrics.json
    ga4_path = root / "data/ga4_metrics.json"
    if ga4_path.exists():
        raw = ga4_path.read_text(encoding="utf-8")
        data = json.loads(raw)
        if isinstance(data, dict):
            p_before = len(data.get("pages") or [])
            u_before = len(data.get("utm_rows") or [])
            if isinstance(data.get("pages"), list) and len(data["pages"]) > max_items:
                data["pages"] = data["pages"][:max_items]
            if isinstance(data.get("utm_rows"), list) and len(data["utm_rows"]) > max_items:
                data["utm_rows"] = data["utm_rows"][:max_items]
            changed = _save_if_changed(ga4_path, data, raw, dry_run)
            reports.append(
                f"data/ga4_metrics.json: pages {p_before}->{len(data.get('pages') or [])}, "
                f"utm_rows {u_before}->{len(data.get('utm_rows') or [])} (changed={changed})"
            )

    # 8. Dict-wrapped log arrays (followup_c2_log, youtube_episodes, youtube_metrics)
    dict_list_targets = [
        ("data/followup_c2_log.json", "posted", ("posted_at", "at", "created_at")),
        ("data/youtube_episodes.json", "episodes", ("posted_at", "published_at", "updated_at", "created_at")),
        ("data/youtube_metrics.json", "daily_28d", ("date",)),
    ]
    for rel, list_key, ts_keys in dict_list_targets:
        p = root / rel
        if not p.exists():
            continue
        raw = p.read_text(encoding="utf-8")
        data = json.loads(raw)
        if isinstance(data, dict) and isinstance(data.get(list_key), list):
            before = len(data[list_key])
            data[list_key] = prune_timestamped_records(
                data[list_key], ts_keys=ts_keys, retention_days=retention_days, max_items=max_items
            )
            changed = _save_if_changed(p, data, raw, dry_run)
            reports.append(f"{rel} ({list_key}): {before}->{len(data[list_key])} (changed={changed})")

    return reports


def _resolve_ig_cover_mtime(root: Path, f: Path, known_ts: dict[str, float]) -> float:
    name_low = f.name.lower()
    if name_low in known_ts:
        return known_ts[name_low]
    m = re.search(r"(20\d{2})[-_]?([01]\d)[-_]?([0-3]\d)", f.name)
    if m:
        try:
            dt = datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)), tzinfo=timezone.utc)
            return dt.timestamp()
        except ValueError:
            pass
    try:
        rel = f.relative_to(root).as_posix()
        proc = subprocess.run(
            ["git", "log", "-1", "--format=%ct", "--", rel],
            cwd=str(root),
            capture_output=True,
            text=True,
            timeout=15,
        )
        out = (proc.stdout or "").strip()
        if proc.returncode == 0 and out.isdigit():
            return float(int(out))
    except Exception:
        pass
    return f.stat().st_mtime


def cleanup_ig_covers(root: Path, max_age_days: int, dry_run: bool) -> str:
    covers_dir = root / "data" / "ig_covers"
    if not covers_dir.exists() or not covers_dir.is_dir():
        return "data/ig_covers/: absent"
    known_ts: dict[str, float] = {}
    for log_rel, ts_key in (("data/ig_posted.json", "posted_at"), ("data/folded_world_episodes.json", "published_at")):
        lp = root / log_rel
        if lp.exists():
            try:
                items = json.loads(lp.read_text(encoding="utf-8"))
                if isinstance(items, list):
                    for it in items:
                        if not isinstance(it, dict):
                            continue
                        ts = parse_record_timestamp(it, ts_keys=(ts_key,))
                        if ts is None:
                            continue
                        for k in ("ig_thumbnail_used", "cover_url"):
                            v = str(it.get(k) or "").strip()
                            if v:
                                known_ts[Path(v.split("?")[0]).name.lower()] = ts
            except Exception:
                pass

    cutoff = time.time() - max_age_days * 86400.0
    removed = 0
    for f in covers_dir.rglob("*"):
        if not f.is_file():
            continue
        try:
            if _resolve_ig_cover_mtime(root, f, known_ts) < cutoff:
                if not dry_run:
                    f.unlink(missing_ok=True)
                removed += 1
        except Exception:
            pass
    if not dry_run:
        for d in sorted(covers_dir.rglob("*"), reverse=True):
            if d.is_dir():
                try:
                    d.rmdir()
                except OSError:
                    pass
    return f"data/ig_covers/: {removed} file(s) older than {max_age_days}d"


def cleanup_temp_dirs(root: Path, temp_max_age_days: int, dry_run: bool) -> list[str]:
    reports: list[str] = []
    cutoff = time.time() - temp_max_age_days * 86400.0
    for dirname in ("out", "tmp"):
        d = root / dirname
        if not d.exists() or not d.is_dir():
            continue
        removed = 0
        for f in d.rglob("*"):
            if not f.is_file() or f.name.startswith("."):
                continue
            try:
                if f.stat().st_mtime < cutoff:
                    if not dry_run:
                        f.unlink(missing_ok=True)
                    removed += 1
            except Exception:
                pass
        reports.append(f"{dirname}/: {removed} file(s) older than {temp_max_age_days}d")
    return reports


def cleanup_release_assets(release_max_age_days: int, dry_run: bool) -> str:
    if not os.environ.get("GH_TOKEN") or not shutil.which("gh"):
        return "release/reels-media: skipped (GH_TOKEN or gh CLI not available)"
    try:
        res = subprocess.run(
            ["gh", "release", "view", RELEASE_TAG, "--repo", REPO_SLUG, "--json", "assets"],
            capture_output=True, text=True, timeout=20,
        )
        if res.returncode != 0 or not res.stdout.strip():
            return "release/reels-media: unable to list assets"
        assets = json.loads(res.stdout).get("assets", [])
        cutoff = time.time() - release_max_age_days * 86400.0
        old_names: list[str] = []
        for a in assets:
            name = a.get("name", "")
            created = a.get("createdAt", "")
            if not name.endswith(".mp4") or not created:
                continue
            try:
                dt = datetime.fromisoformat(created.replace("Z", "+00:00"))
                if dt.timestamp() < cutoff:
                    old_names.append(name)
            except Exception:
                continue
        if not dry_run:
            for name in old_names:
                subprocess.run(
                    ["gh", "release", "delete-asset", RELEASE_TAG, name, "--repo", REPO_SLUG, "--yes"],
                    capture_output=True, text=True, timeout=15,
                )
        return f"release/reels-media: {len(assets)} total, {len(old_names)} older than {release_max_age_days}d"
    except Exception as exc:
        return f"release/reels-media: error ({exc})"


def main() -> None:
    ap = argparse.ArgumentParser(description="Auto-prune >90d JSON history and >7d temp media.")
    ap.add_argument("--dry-run", action="store_true", help="Report what would be pruned without modifying files")
    ap.add_argument("--retention-days", type=int, default=90, help="Days of JSON history to retain (default: 90)")
    ap.add_argument("--max-items", type=int, default=1000, help="Max items for unbounded ID lists/unparsed items")
    ap.add_argument("--release-max-age-days", type=int, default=7, help="Max age in days for GitHub Release .mp4 assets")
    ap.add_argument("--temp-max-age-days", type=int, default=7, help="Max age in days for local out/ and tmp/ files")
    args = ap.parse_args()

    root = Path(__file__).resolve().parent.parent
    mode = "DRY-RUN" if args.dry_run else "APPLY"
    print(f"[CLEANUP:{mode}] retention={args.retention_days}d, max_items={args.max_items}")
    for line in prune_json_targets(root, args.retention_days, args.max_items, args.dry_run):
        print(f"  {line}")
    for line in cleanup_temp_dirs(root, args.temp_max_age_days, args.dry_run):
        print(f"  {line}")
    print(f"  {cleanup_ig_covers(root, args.temp_max_age_days, args.dry_run)}")
    print(f"  {cleanup_release_assets(args.release_max_age_days, args.dry_run)}")


if __name__ == "__main__":
    main()
