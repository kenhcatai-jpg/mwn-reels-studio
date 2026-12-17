#!/usr/bin/env python3
"""Post deferred Comment #1 for scheduled Cluster 3 (Acc3) Facebook Reels after they go live."""
import argparse
import json
import os
import random
import sys
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

try:
    from ops_rules import get_comment_paused_account_groups
except ImportError:
    from scripts.ops_rules import get_comment_paused_account_groups

COMP_URL = "https://connect.composio.dev/mcp"
UA = "Mozilla/5.0 (compatible; MWN-Acc3-DeferredComment/1.0)"
POSTED_LOG = Path(__file__).resolve().parent.parent / "data" / "posted_reels_acc3.json"


def mcp_exec(comp_key: str, tool_slug: str, arguments: dict):
    payload = json.dumps({
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {
            "name": "COMPOSIO_MULTI_EXECUTE_TOOL",
            "arguments": {"tools": [{"tool_slug": tool_slug, "arguments": arguments}]},
        },
    }).encode("utf-8")
    req = urllib.request.Request(
        COMP_URL,
        data=payload,
        method="POST",
        headers={
            "x-consumer-api-key": comp_key,
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "User-Agent": UA,
        },
    )
    with urllib.request.urlopen(req, timeout=90) as r:
        raw = r.read().decode("utf-8", errors="ignore")
    for line in raw.splitlines():
        if line.startswith("data: "):
            return json.loads(line[6:])
    if raw.strip().startswith("{"):
        try:
            return json.loads(raw)
        except Exception:
            pass
    return {"raw": raw}


def is_composio_success(resp: dict) -> bool:
    if not isinstance(resp, dict):
        return False
    if resp.get("successful") is True:
        return True
    inner = resp
    try:
        txt = resp.get("result", {}).get("content", [{}])[0].get("text")
        if isinstance(txt, str) and txt.strip():
            inner = json.loads(txt)
    except Exception:
        pass
    try:
        return bool((inner.get("data", {}).get("results") or [{}])[0].get("response", {}).get("successful") is True)
    except Exception:
        return False


def compact_error(resp) -> str:
    if not isinstance(resp, dict):
        return str(resp)[:500]
    inner = resp
    try:
        txt = resp.get("result", {}).get("content", [{}])[0].get("text")
        if isinstance(txt, str) and txt.strip():
            inner = json.loads(txt)
    except Exception:
        pass
    try:
        results = inner.get("data", {}).get("results", [])
        if isinstance(results, list) and results:
            r0 = results[0]
            if isinstance(r0, dict):
                return json.dumps({"error": r0.get("error"), "response": r0.get("response")}, ensure_ascii=False)[:500]
    except Exception:
        pass
    return json.dumps(inner, ensure_ascii=False)[:500]


def parse_iso_ts(val: str) -> float | None:
    if not val or not isinstance(val, str):
        return None
    try:
        return datetime.fromisoformat(val.replace("Z", "+00:00").replace("+0000", "+00:00")).timestamp()
    except Exception:
        return None


def resolve_composite_id(comp_key: str, ck: str, page_id: str, pid: str, ref_ts: float) -> str:
    try:
        gp = mcp_exec(comp_key, "FACEBOOK_GET_PAGE_POSTS", {"page_id": page_id, "limit": 5})
        gtxt = gp.get("result", {}).get("content", [{}])[0].get("text", "")
        gposts = json.loads(gtxt)["data"]["results"][0]["response"]["data"].get("data", [])
        for gp_item in gposts:
            gpid = str(gp_item.get("id", ""))
            ct_ts = parse_iso_ts(gp_item.get("created_time", ""))
            if gpid.startswith(f"{page_id}_") and ct_ts is not None:
                if abs(ct_ts - ref_ts) < 5400:
                    print(f"[{ck.upper()}] Resolved author composite object_id={gpid}")
                    return gpid
    except Exception as e:
        print(f"[{ck.upper()}] [COMPOSITE ID WARN] {e}")
    return pid


def main():
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(line_buffering=True)
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(line_buffering=True)

    ap = argparse.ArgumentParser(description="Post deferred Comment #1 for scheduled Acc3 Reels")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--max-age-hours", type=float, default=24.0)
    ap.add_argument("--channel", default="", help="Optional single channel filter (e.g. ss)")
    ap.add_argument("--force-acc3-comment", action="store_true", help="Override acc3 comments_paused guard")
    args = ap.parse_args()

    force_acc3 = args.force_acc3_comment or (
        os.environ.get("FORCE_ACC3_COMMENT", "").strip().lower() in ("1", "true", "yes")
    )
    if not force_acc3 and "acc3" in get_comment_paused_account_groups():
        print("[PAUSED] Acc3 comments paused in ops_rules.json — exiting cleanly.")
        return

    comp_key = os.environ.get("COMPOSIO_API_KEY_ACC3", "").strip()
    if not comp_key and not args.dry_run:
        print("[AUTH ERROR] Missing COMPOSIO_API_KEY_ACC3")
        sys.exit(1)

    if not POSTED_LOG.exists():
        print(f"[SKIP] {POSTED_LOG} not found")
        return

    channels_path = Path(__file__).resolve().parent.parent / "channels.json"
    channels_cfg = json.loads(channels_path.read_text(encoding="utf-8")) if channels_path.exists() else {}

    posted = json.loads(POSTED_LOG.read_text(encoding="utf-8"))
    if not isinstance(posted, list):
        print("[ERROR] posted_reels_acc3.json is not a list")
        sys.exit(1)

    now = time.time()
    max_age_sec = args.max_age_hours * 3600.0
    ch_filter = args.channel.strip().lower()

    checked = 0
    due_count = 0
    posted_count = 0
    failed_count = 0
    pending_count = 0
    dirty = False

    pending_indices = [
        idx for idx, rec in enumerate(posted)
        if isinstance(rec, dict) and rec.get("deferred_comment_status") == "pending"
    ]

    for pos, idx in enumerate(pending_indices):
        rec = posted[idx]
        ck = str(rec.get("channel") or "").lower()
        if ch_filter and ck != ch_filter:
            continue
        if (channels_cfg and ck not in channels_cfg) or (channels_cfg.get(ck) or {}).get("enabled", True) is False:
            rec["deferred_comment_status"] = "skipped"
            dirty = True
            print(f"[{ck.upper()}] [SKIP] Channel removed or disabled in channels.json (post_id={rec.get('post_id')})")
            continue
        checked += 1

        cmsg = (rec.get("first_comment_text") or "").strip()
        page_id = str(rec.get("page_id") or "").strip()
        pid = str(rec.get("post_id") or "").strip()
        if not cmsg or not page_id or not pid:
            rec["deferred_comment_status"] = "skipped"
            dirty = True
            continue

        sched_ts = parse_iso_ts(rec.get("scheduled_publish_time", ""))
        due_ts = parse_iso_ts(rec.get("deferred_comment_due_at", ""))
        if due_ts is None:
            due_ts = (sched_ts + 300.0) if sched_ts is not None else (parse_iso_ts(rec.get("posted_at", "")) or now)

        if now < due_ts:
            rem_min = (due_ts - now) / 60.0
            pending_count += 1
            print(f"[{ck.upper()}] Not due yet ({rem_min:.1f}m remaining, post_id={pid})")
            continue

        if (now - due_ts) > max_age_sec:
            rec["deferred_comment_status"] = "expired"
            dirty = True
            print(f"[{ck.upper()}] Expired deferred comment (post_id={pid})")
            continue

        due_count += 1
        if args.dry_run:
            print(f"[{ck.upper()}] [DRY-RUN] Would post Comment #1 on post_id={pid} (has_link={rec.get('has_link')})")
            continue

        ref_ts = sched_ts or due_ts
        target_obj_id = resolve_composite_id(comp_key, ck, page_id, pid, ref_ts)
        if target_obj_id != pid:
            rec["composite_id"] = target_obj_id

        ok = False
        last_err = ""
        for attempt_idx, wait_s in enumerate((0, 20)):
            if wait_s:
                time.sleep(wait_s)
            try:
                cres = mcp_exec(
                    comp_key,
                    "FACEBOOK_CREATE_COMMENT",
                    {"page_id": page_id, "object_id": target_obj_id, "message": cmsg},
                )
                if is_composio_success(cres):
                    ok = True
                    break
                last_err = compact_error(cres)
            except Exception as exc:
                last_err = f"{type(exc).__name__}: {exc}"[:500]
            if attempt_idx == 0 and target_obj_id != pid:
                target_obj_id = pid

        if ok:
            rec["deferred_comment_status"] = "posted"
            rec["deferred_comment_posted_at"] = datetime.now(timezone.utc).isoformat()
            posted_count += 1
            dirty = True
            print(f"[{ck.upper()}] [COMMENT OK] posted deferred Comment #1 ({target_obj_id})")
        else:
            attempts = int(rec.get("deferred_comment_attempts") or 0) + 1
            rec["deferred_comment_attempts"] = attempts
            rec["deferred_comment_last_error"] = last_err
            if attempts >= 3:
                rec["deferred_comment_status"] = "failed"
                failed_count += 1
            else:
                pending_count += 1
            dirty = True
            print(f"[{ck.upper()}] [COMMENT FAIL] attempt={attempts} post_id={pid} err={last_err}")

        if pos < len(pending_indices) - 1:
            time.sleep(random.randint(15, 45))

    if dirty and not args.dry_run:
        POSTED_LOG.write_text(json.dumps(posted, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    print(f"[SUMMARY] checked={checked} due={due_count} posted={posted_count} failed={failed_count} pending={pending_count}")


if __name__ == "__main__":
    main()
