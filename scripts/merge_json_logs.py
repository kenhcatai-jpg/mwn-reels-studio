"""Merge backed-up local JSON logs into origin/main versions without losing records."""

from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path
from typing import Any

IDENTITY_KEYS = ("post_id", "episode", "video_id", "id", "article_url", "video_url", "url")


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
                merged[idx] = {
                    **base_item,
                    **{k: v for k, v in local_item.items() if v is not None},
                }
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
            if key in merged and isinstance(merged[key], list) and isinstance(local_val, list):
                merged[key] = _merge_lists(merged[key], local_val)
            else:
                merged[key] = local_val
        return merged
    return local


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
