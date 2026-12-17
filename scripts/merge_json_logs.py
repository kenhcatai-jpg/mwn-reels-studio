"""Merge backed-up local JSON logs into origin/main versions without losing records."""

from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path
from typing import Any

IDENTITY_KEYS = (
    "post_id", "ig_media_id", "message_id", "comment_id",
    "post_uri", "reply_uri",
    "episode", "video_id", "asset_name", "id",
    "article_url", "video_url", "url",
)

DEFERRED_STATUS_RANK = {
    "": 0, "pending": 1, "retrying": 2,
    "skipped": 3, "failed": 3, "failed_permanent": 3, "expired": 3, "posted": 4,
}
GENERIC_STATUS_RANK = {
    "": 0, "pending": 1, "queued": 1, "ready": 2, "processing": 2,
    "scheduled": 3, "skipped": 3, "failed": 3, "expired": 3, "posted": 4, "published": 4, "done": 4,
}
BOOL_OR_KEYS = {
    "comment_posted", "first_comment_posted", "c2_posted",
    "fb_published", "yt_published", "published", "done",
    "yt_thumbnail_ok", "fb_thumbnail_ok", "fb_comment_has_link",
}
PRESERVE_NONEMPTY_KEYS = {
    "composite_id", "comment_id", "fb_comment_id", "deferred_comment_posted_at",
    "telegram_url", "ig_media_id", "post_id", "fb_post_id",
}


def _merge_record_dicts(base_item: dict, local_item: dict) -> dict:
    merged = dict(base_item)
    for k, local_val in local_item.items():
        if local_val is None:
            continue
        base_val = merged.get(k)
        if k in BOOL_OR_KEYS:
            merged[k] = bool(base_val) or bool(local_val)
        elif k in PRESERVE_NONEMPTY_KEYS:
            if str(local_val).strip() or not str(base_val or "").strip():
                merged[k] = local_val
        elif k == "deferred_comment_status":
            b_rank = DEFERRED_STATUS_RANK.get(str(base_val or "").strip().lower(), 0)
            l_rank = DEFERRED_STATUS_RANK.get(str(local_val or "").strip().lower(), 0)
            if l_rank >= b_rank:
                merged[k] = local_val
        elif k == "status":
            b_str = str(base_val or "").strip().lower()
            l_str = str(local_val or "").strip().lower()
            if b_str in GENERIC_STATUS_RANK and l_str in GENERIC_STATUS_RANK:
                if GENERIC_STATUS_RANK[l_str] >= GENERIC_STATUS_RANK[b_str]:
                    merged[k] = local_val
            else:
                merged[k] = local_val
        else:
            merged[k] = local_val
    return merged


def _item_key(item: Any) -> str:
    if isinstance(item, dict):
        for key in IDENTITY_KEYS:
            val = item.get(key)
            if val is not None and str(val).strip():
                return f"{key}:{val}"
    return "raw:" + json.dumps(item, sort_keys=True, ensure_ascii=False)


def _merge_lists(base_list: list[Any], local_list: list[Any]) -> list[Any]:
    merged: list[Any] = list(base_list)
    index_by_key: dict[str, int] = {_item_key(item): idx for idx, item in enumerate(merged)}
    for local_item in local_list:
        key = _item_key(local_item)
        if key in index_by_key:
            idx = index_by_key[key]
            base_item = merged[idx]
            if isinstance(base_item, dict) and isinstance(local_item, dict):
                merged[idx] = _merge_record_dicts(base_item, local_item)
            else:
                merged[idx] = local_item
        else:
            index_by_key[key] = len(merged)
            merged.append(local_item)
    return merged


def _merge_json(base: Any, local: Any) -> Any:
    if isinstance(base, list) and isinstance(local, list):
        return _merge_lists(base, local)
    if isinstance(base, dict) and isinstance(local, dict):
        merged = dict(base)
        for key, local_val in local.items():
            if local_val is None and key in merged and merged[key] is not None:
                continue
            if key in merged and isinstance(merged[key], list) and isinstance(local_val, list):
                merged[key] = _merge_lists(merged[key], local_val)
            elif key in merged and isinstance(merged[key], dict) and isinstance(local_val, dict):
                merged[key] = _merge_json(merged[key], local_val)
            else:
                merged[key] = local_val
        return merged
    return local


def _load_published_story_urls() -> set[str]:
    urls: set[str] = set()
    for rel in ("data/posted_reels.json", "data/posted_reels_acc2.json", "data/posted_reels_acc3.json"):
        p = Path(rel)
        if not p.exists():
            continue
        try:
            items = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            continue
        if isinstance(items, list):
            for it in items:
                if isinstance(it, dict):
                    for k in ("story_url", "article_url", "url"):
                        v = str(it.get(k) or "").strip()
                        if v:
                            urls.add(v)
    return urls


def _is_published_queue_item(item: Any, published_urls: set[str]) -> bool:
    return isinstance(item, dict) and any(
        str(item.get(k) or "").strip() in published_urls
        for k in ("story_url", "article_url", "url")
    )


def merge_file(backup_dir: Path, rel_path: str) -> None:
    backup_file = backup_dir / rel_path
    if not backup_file.exists():
        return

    target_file = Path(rel_path)
    if not target_file.exists():
        target_file.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(backup_file, target_file)
        return

    local_data = json.loads(backup_file.read_text(encoding="utf-8"))
    base_data = json.loads(target_file.read_text(encoding="utf-8"))
    if Path(rel_path).name == "ai_queue.json":
        published_urls = _load_published_story_urls()
        if isinstance(local_data, list):
            merged: Any = [it for it in local_data if not _is_published_queue_item(it, published_urls)]
        elif isinstance(local_data, dict):
            merged = {}
            if isinstance(base_data, dict):
                for ch, base_val in base_data.items():
                    if ch in local_data:
                        continue
                    if isinstance(base_val, list):
                        merged[ch] = [it for it in base_val if not _is_published_queue_item(it, published_urls)]
                    else:
                        merged[ch] = base_val
            for ch, local_val in local_data.items():
                if isinstance(local_val, list):
                    merged[ch] = [it for it in local_val if not _is_published_queue_item(it, published_urls)]
                else:
                    merged[ch] = local_val
        else:
            merged = _merge_json(base_data, local_data)
    else:
        merged = _merge_json(base_data, local_data)
    target_file.write_text(json.dumps(merged, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def main(argv: list[str]) -> int:
    if len(argv) < 3:
        print("Usage: merge_json_logs.py <backup_dir> <rel_path_1> [<rel_path_2> ...]", file=sys.stderr)
        return 2
    backup_dir = Path(argv[1])
    for rel_path in argv[2:]:
        merge_file(backup_dir, rel_path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
