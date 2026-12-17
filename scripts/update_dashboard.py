#!/usr/bin/env python3
"""
3x/Day Live Facebook Fanpage Reach, Views, Engagement & Follower Collector (via Composio MCP).
Uses the verified Meta Graph API v26.0 / Composio parameter schemas:
- FACEBOOK_GET_PAGE_INSIGHTS(metrics="page_follows,page_media_view,page_post_engagements,page_video_views")
- FACEBOOK_GET_POST_INSIGHTS(metrics="post_media_view,post_total_media_view_unique") per recent post/Reel
- FACEBOOK_GET_POST_REACTIONS + FACEBOOK_GET_COMMENTS (excluding own-page comments)
"""
import json, os, sys, urllib.request
from datetime import datetime, timezone, timedelta
from pathlib import Path

from composio_auth import load_all_posted_reels, resolve_composio_key, resolve_live_page_id
try:
    from ops_rules import get_paused_account_groups
except Exception:
    try:
        from scripts.ops_rules import get_paused_account_groups
    except Exception:
        def get_paused_account_groups(rules=None, today_iso=None):
            return set()

UA = "Mozilla/5.0 (compatible; Google-Agent; +https://developers.google.com/crawling/docs/crawlers-fetchers/google-agent)"
COMP_URL = "https://connect.composio.dev/mcp"
VN_TZ = timezone(timedelta(hours=7))

EXTRA_DASHBOARD_PAGES = {
    "sd": {
        "name": "Stateside Dispatch",
        "page_id": "1494306517102766",
        "url": "https://www.facebook.com/profile.php?id=61597294921875",
        "state_file": "data/sd_posted.json",
    }
}


def mcp_exec(comp_key: str, tool_slug: str, arguments: dict):
    payload = json.dumps({
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": "COMPOSIO_MULTI_EXECUTE_TOOL", "arguments": {"tools": [{"tool_slug": tool_slug, "arguments": arguments}]}}
    }).encode("utf-8")
    req = urllib.request.Request(COMP_URL, data=payload, method="POST", headers={
        "x-consumer-api-key": comp_key,
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
        "User-Agent": UA,
    })
    with urllib.request.urlopen(req, timeout=30) as r:
        raw = r.read().decode("utf-8", errors="ignore")
    for line in raw.splitlines():
        if line.startswith("data: "):
            d = json.loads(line[6:])
            return json.loads(d["result"]["content"][0]["text"])
    return {}


def _extract_val(v) -> int:
    if isinstance(v, (int, float)):
        return int(v)
    if isinstance(v, dict):
        return sum(int(x) for x in v.values() if isinstance(x, (int, float)))
    return 0


def parse_insights_map(resp: dict, use_sum: bool = False) -> dict[str, int]:
    out = {}
    try:
        items = resp["data"]["results"][0]["response"]["data"].get("data", [])
        for it in items:
            name = it.get("name", "")
            vals = it.get("values", [])
            if not name or not vals:
                continue
            nums = [_extract_val(x.get("value", 0)) for x in vals]
            if use_sum:
                out[name] = sum(nums)
            else:
                # Check last 2 daily buckets so UTC rollover doesn't zero out today's live metric
                out[name] = max(nums[-2:]) if nums else 0
    except Exception as exc:
        print(f"[WARN] parse_insights_map failed: {exc}", file=sys.stderr)
    return out


def parse_vn_date(ts: str) -> str:
    s = str(ts or "").strip()
    if not s:
        return ""
    try:
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        elif len(s) >= 5 and s[-5] in ("+", "-") and s[-3] != ":":
            s = s[:-2] + ":" + s[-2:]
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(VN_TZ).strftime("%Y-%m-%d")
    except Exception:
        return ""


def collect_reel_video_ids(
    posted_reels: list | None,
    pid: str,
    channel_key: str = "",
) -> set[str]:
    """Collect bare video/reel IDs from posted_reels that are not 1220/1221 feed post IDs."""
    video_ids: set[str] = set()
    if not posted_reels:
        return video_ids
    pid_str = str(pid or "")
    for r in posted_reels:
        if not isinstance(r, dict):
            continue
        if str(r.get("page_id") or "") != pid_str and not (channel_key and r.get("channel") == channel_key):
            continue
        raw_id = str(r.get("post_id") or "").strip()
        if not raw_id:
            continue
        suffix = raw_id.split("_")[-1]
        if suffix and not suffix.startswith(("1220", "1221")):
            video_ids.add(suffix)
    return video_ids


def purge_duplicate_reel_aliases(
    pstate: dict,
    reel_video_ids: set[str],
    api_ids: set[str] | None = None,
) -> list[str]:
    """Remove duplicate reel video_id aliases when real feed post IDs are present."""
    if not isinstance(pstate, dict) or not reel_video_ids:
        return []
    latest_map = pstate.get("latest_lifetime") or {}
    prev_map = pstate.get("prev_day_lifetime") or {}
    has_real_feed_ids = bool(api_ids) or any(
        oid.split("_")[-1].startswith(("1220", "1221"))
        for oid in latest_map
    )
    if not has_real_feed_ids:
        return []

    kept_api_ids = api_ids or set()
    removed: list[str] = []
    for oid in list(latest_map.keys()):
        suffix = oid.split("_")[-1]
        if suffix in reel_video_ids and not suffix.startswith(("1220", "1221")) and oid not in kept_api_ids:
            latest_map.pop(oid, None)
            prev_map.pop(oid, None)
            removed.append(oid)
    for oid in list(prev_map.keys()):
        suffix = oid.split("_")[-1]
        if suffix in reel_video_ids and not suffix.startswith(("1220", "1221")) and oid not in kept_api_ids:
            prev_map.pop(oid, None)
            if oid not in removed:
                removed.append(oid)
    return removed


def fetch_page_posts(
    comp_key: str,
    pid: str,
    page_name: str,
    existing_latest: dict,
    posted_reels: list | None = None,
    channel_key: str = "",
    out_api_ids: set[str] | None = None,
) -> list[tuple[str, str]]:
    merged: list[tuple[str, str]] = []
    seen_ids: set[str] = set()
    seen_suffixes: set[str] = set()

    def _add_item(oid: str, cdate: str) -> None:
        if not oid or oid in seen_ids:
            return
        seen_ids.add(oid)
        seen_suffixes.add(oid.split("_")[-1])
        merged.append((oid, cdate))

    for lim in (25, 15, 10):
        try:
            posts = mcp_exec(comp_key, "FACEBOOK_GET_PAGE_POSTS", {
                "page_id": pid,
                "limit": lim,
                "fields": "id,created_time",
            })
            res = (posts.get("data") or {}).get("results", [{}])[0]
            resp = res.get("response") or {}
            pdata = (resp.get("data") or {}).get("data") if isinstance(resp.get("data"), dict) else None
            if isinstance(pdata, list) and len(pdata) > 0:
                for p in pdata:
                    if isinstance(p, dict) and p.get("id"):
                        _add_item(str(p["id"]), parse_vn_date(p.get("created_time", "")))
                if merged:
                    break
            print(
                f"[WARN] {page_name} ({pid}) FACEBOOK_GET_PAGE_POSTS limit={lim} returned no full data "
                f"(keys={list(resp.keys()) if isinstance(resp, dict) else type(resp).__name__}, err={res.get('error')})"
            )
        except Exception as e:
            print(f"[WARN] {page_name} ({pid}) FACEBOOK_GET_PAGE_POSTS limit={lim} failed: {type(e).__name__}: {e}")

    api_ids = set(seen_ids)
    if out_api_ids is not None:
        out_api_ids.update(api_ids)
    api_count = len(api_ids)
    reel_video_ids = collect_reel_video_ids(posted_reels, pid, channel_key)

    if len(merged) < 30 and existing_latest:
        sorted_oids = sorted(
            existing_latest.keys(),
            key=lambda oid: (
                str((existing_latest[oid] or {}).get("last_seen", "")),
                str((existing_latest[oid] or {}).get("created_date", "")),
            ),
            reverse=True,
        )
        added_snap = 0
        for oid in sorted_oids:
            if len(merged) >= 30:
                break
            if api_count > 0 and oid.split("_")[-1] in reel_video_ids and oid not in api_ids:
                continue
            if oid not in seen_ids:
                _add_item(oid, str((existing_latest[oid] or {}).get("created_date", "")))
                added_snap += 1
        if api_count == 0 and added_snap > 0:
            print(f"[WARN] {page_name} ({pid}): falling back to {added_snap} cached post_ids from post_snapshots.json")

    if api_count == 0 and not merged and posted_reels:
        matching = [
            r for r in posted_reels
            if isinstance(r, dict) and (str(r.get("page_id") or "") == str(pid) or (channel_key and r.get("channel") == channel_key))
        ]
        matching.sort(key=lambda r: str(r.get("posted_at") or ""), reverse=True)
        added_reels = 0
        for r in matching:
            if len(merged) >= 30:
                break
            raw_id = str(r.get("post_id") or "").strip()
            if not raw_id or raw_id in seen_suffixes:
                continue
            oid = raw_id if "_" in raw_id else f"{pid}_{raw_id}"
            if oid not in seen_ids:
                _add_item(oid, parse_vn_date(r.get("posted_at", "")))
                added_reels += 1
        if added_reels > 0:
            print(f"[WARN] {page_name} ({pid}): supplemented {added_reels} post_ids from posted_reels.json")

    return merged[:30]


def _make_fallback_page_entry(ck: str, ch: dict, pid: str, prev_p: dict) -> dict:
    return {
        "channel": ck,
        "account_group": ch.get("account_group", "acc1"),
        "name": ch["name"],
        "page_id": pid,
        "url": ch.get("url") or (f"https://www.facebook.com/{pid}" if pid else ""),
        "reach": int(prev_p.get("daily_reach", prev_p.get("reach", 0))),
        "views": int(prev_p.get("daily_views", prev_p.get("views", 0))),
        "engagement": int(prev_p.get("daily_engagement", prev_p.get("engagement", 0))),
        "daily_reach": int(prev_p.get("daily_reach", prev_p.get("reach", 0))),
        "daily_views": int(prev_p.get("daily_views", prev_p.get("views", 0))),
        "daily_engagement": int(prev_p.get("daily_engagement", prev_p.get("engagement", 0))),
        "lifetime_reach": int(prev_p.get("lifetime_reach", prev_p.get("reach", 0))),
        "lifetime_views": int(prev_p.get("lifetime_views", prev_p.get("views", 0))),
        "lifetime_engagement": int(prev_p.get("lifetime_engagement", prev_p.get("engagement", 0))),
        "followers": int(prev_p.get("followers", 0)),
        "posts_recent": int(prev_p.get("posts_recent", 0)),
        "posts_tracked": int(prev_p.get("posts_tracked", 0)),
    }


def _mcp_has_error(resp: dict) -> bool:
    if not isinstance(resp, dict) or not resp:
        return True
    try:
        res = (resp.get("data") or {}).get("results", [{}])[0]
        if res.get("successful") is False or res.get("error"):
            return True
    except Exception:
        return True
    return False


def main():
    channels = json.loads(Path("channels.json").read_text(encoding="utf-8"))
    hist_path = Path("data/metrics_history.json")
    hist = json.loads(hist_path.read_text(encoding="utf-8")) if hist_path.exists() else {"updated_at": "", "pages": [], "daily": []}
    posted_reels = load_all_posted_reels(Path("data"))
    page_id_cache: dict = {}

    now_vn = datetime.now(VN_TZ)
    today_str = now_vn.strftime("%Y-%m-%d")
    cutoff_14d = (now_vn - timedelta(days=14)).strftime("%Y-%m-%d")

    snap_path = Path("data/post_snapshots.json")
    if snap_path.exists():
        try:
            snap = json.loads(snap_path.read_text(encoding="utf-8"))
        except Exception:
            snap = {"updated_at": "", "baseline_date": "", "pages": {}}
    else:
        snap = {"updated_at": "", "baseline_date": "", "pages": {}}

    prev_baseline = str(snap.get("baseline_date") or "").strip()
    is_bootstrap = not prev_baseline
    is_rollover = bool(prev_baseline) and prev_baseline != today_str

    if is_rollover:
        for _pid, pstate in (snap.get("pages") or {}).items():
            latest_map = pstate.get("latest_lifetime") or {}
            pstate["prev_day_lifetime"] = {
                oid: dict(vals) for oid, vals in latest_map.items() if isinstance(vals, dict)
            }
            if len(latest_map) > 60:
                sorted_oids = sorted(
                    latest_map.keys(),
                    key=lambda oid: (
                        str((latest_map[oid] or {}).get("last_seen", "")),
                        str((latest_map[oid] or {}).get("created_date", "")),
                    ),
                    reverse=True,
                )
                keep = set(sorted_oids[:60])
                for oid in sorted_oids[60:]:
                    last_seen = str((latest_map[oid] or {}).get("last_seen", ""))
                    if last_seen >= cutoff_14d:
                        keep.add(oid)
                pstate["latest_lifetime"] = {oid: latest_map[oid] for oid in keep if oid in latest_map}
                pstate["prev_day_lifetime"] = {
                    oid: pstate["prev_day_lifetime"][oid]
                    for oid in keep
                    if oid in pstate["prev_day_lifetime"]
                }
        snap["baseline_date"] = today_str
    elif is_bootstrap:
        snap["baseline_date"] = today_str

    prev_today = next((d for d in hist.get("daily", []) if d.get("date") == today_str), None)
    prev_today_by_page = (prev_today.get("by_page") or {}) if prev_today else {}
    prev_pages_by_pid = {
        str(p.get("page_id")): p for p in hist.get("pages", []) if isinstance(p, dict) and p.get("page_id")
    }

    paused_groups = get_paused_account_groups(today_iso=today_str)
    monitored_pages = dict(channels)
    for ek, ev in EXTRA_DASHBOARD_PAGES.items():
        if ek not in monitored_pages:
            monitored_pages[ek] = ev

    pages_out = []

    for ck, ch in monitored_pages.items():
        if ch.get("enabled", True) is False:
            continue
        ch_grp = str(ch.get("account_group") or "acc1").strip().lower()
        if ch_grp in paused_groups:
            continue
        comp_key = resolve_composio_key(ch)
        pid = resolve_live_page_id(comp_key, ch, page_id_cache) if comp_key else str(ch.get("page_id") or "")
        prev_p = (
            prev_today_by_page.get(pid or f"pending_{ck}")
            or prev_pages_by_pid.get(pid)
            or next((p for p in prev_pages_by_pid.values() if p.get("channel") == ck), {})
        )
        if not comp_key or not pid:
            reason = f"missing {ch.get('composio_key_env', 'COMPOSIO_API_KEY')}" if not comp_key else "unresolved page_id"
            print(f"[WARN] Skipping live fetch for {ch['name']} ({ck}): {reason}")
            pages_out.append(_make_fallback_page_entry(ck, ch, pid, prev_p))
            continue

        try:
            followers = 0
            reach = 0
            views = 0
            eng = 0
            details_ok = False
            insights_ok = False

            # 1. Page details (followers/fans)
            try:
                det = mcp_exec(comp_key, "FACEBOOK_GET_PAGE_DETAILS", {"page_id": pid})
                if not _mcp_has_error(det):
                    ddata = det["data"]["results"][0]["response"]["data"]
                    followers = max(followers, int(ddata.get("followers_count") or ddata.get("fan_count") or 0))
                    details_ok = True
                else:
                    print(f"[WARN] {ch['name']} ({pid}) FACEBOOK_GET_PAGE_DETAILS returned error/empty")
            except Exception as e:
                print(f"[WARN] {ch['name']} ({pid}) FACEBOOK_GET_PAGE_DETAILS failed: {type(e).__name__}: {e}")

            # 2. Page-level Insights using exact comma-separated `metrics` string
            try:
                ins = mcp_exec(comp_key, "FACEBOOK_GET_PAGE_INSIGHTS", {
                    "page_id": pid,
                    "metrics": "page_follows,page_media_view,page_post_engagements,page_video_views",
                    "period": "day",
                })
                if not _mcp_has_error(ins):
                    imap = parse_insights_map(ins)
                    followers = max(followers, imap.get("page_follows", 0))
                    views = max(views, imap.get("page_media_view", 0), imap.get("page_video_views", 0))
                    eng = max(eng, imap.get("page_post_engagements", 0))
                    insights_ok = True
                else:
                    print(f"[WARN] {ch['name']} ({pid}) FACEBOOK_GET_PAGE_INSIGHTS returned error/empty")
            except Exception as e:
                print(f"[WARN] {ch['name']} ({pid}) FACEBOOK_GET_PAGE_INSIGHTS failed: {type(e).__name__}: {e}")

            # 3. Per-post/Reel real views, unique reach, reactions & comments (works even on brand-new Pages!)
            pstate = snap.setdefault("pages", {}).setdefault(pid, {
                "channel": ck,
                "name": ch["name"],
                "prev_day_lifetime": {},
                "latest_lifetime": {},
            })
            pstate["channel"] = ck
            pstate["name"] = ch["name"]
            prev_map = pstate.setdefault("prev_day_lifetime", {})
            latest_map = pstate.setdefault("latest_lifetime", {})

            api_ids: set[str] = set()
            post_items = fetch_page_posts(
                comp_key, pid, ch["name"], latest_map,
                posted_reels=posted_reels, channel_key=ck,
                out_api_ids=api_ids,
            )
            purged = purge_duplicate_reel_aliases(
                pstate,
                collect_reel_video_ids(posted_reels, pid, ck),
                api_ids,
            )
            if purged:
                print(f"[DEDUP] {ch['name']} ({pid}): purged {len(purged)} duplicate reel alias(es) from post_snapshots")

            state_file = ch.get("state_file")
            if state_file and Path(state_file).exists():
                try:
                    sobj = json.loads(Path(state_file).read_text(encoding="utf-8"))
                    local_cnt = len(sobj.get("posts", [])) if isinstance(sobj, dict) else len(sobj)
                except Exception:
                    local_cnt = 0
            else:
                local_cnt = len([r for r in posted_reels if r.get("channel") == ck])
            post_cnt = max(len(post_items), local_cnt)

            consec_post_err = 0
            for obj_id, created_date in post_items:
                post_reactions = 0
                pv = 0
                pr = 0
                real_c_cnt = 0
                post_ok = False
                try:
                    pi = mcp_exec(comp_key, "FACEBOOK_GET_POST_INSIGHTS", {
                        "post_id": obj_id,
                        "metrics": "post_media_view,post_total_media_view_unique,post_reactions_by_type_total",
                        "period": "lifetime",
                    })
                    if not _mcp_has_error(pi):
                        pmap = parse_insights_map(pi)
                        pv = pmap.get("post_media_view", 0)
                        pr = pmap.get("post_total_media_view_unique", 0)
                        post_reactions = pmap.get("post_reactions_by_type_total", 0)
                        post_ok = True
                except Exception as exc:
                    print(f"[WARN] {ch['name']} ({pid}) post insights failed for {obj_id}: {exc}", file=sys.stderr)
                if post_ok:
                    consec_post_err = 0
                else:
                    consec_post_err += 1
                    if (consec_post_err >= 3 and not details_ok and not insights_ok) or consec_post_err >= 5:
                        print(
                            f"[WARN] {ch['name']} ({pid}) appears API-restricted/unavailable "
                            f"after {consec_post_err} consecutive post errors; skipping remaining posts cleanly."
                        )
                        break

                if post_reactions <= 0:
                    try:
                        r1 = mcp_exec(comp_key, "FACEBOOK_GET_POST_REACTIONS", {"post_id": obj_id})
                        post_reactions = len(r1["data"]["results"][0]["response"]["data"].get("data", []))
                    except Exception as exc:
                        print(f"[WARN] {ch['name']} ({pid}) post reactions failed for {obj_id}: {exc}", file=sys.stderr)
                try:
                    r2 = mcp_exec(comp_key, "FACEBOOK_GET_COMMENTS", {"object_id": obj_id})
                    c_list = r2["data"]["results"][0]["response"]["data"].get("data", [])
                    real_c = [c for c in c_list if str((c.get("from") or {}).get("id", "")) != str(pid)]
                    real_c_cnt = len(real_c)
                except Exception as exc:
                    print(f"[WARN] {ch['name']} ({pid}) post comments failed for {obj_id}: {exc}", file=sys.stderr)

                fetched_reach = pr if pr > 0 else pv
                fetched_views = max(pv, fetched_reach)
                fetched_eng = post_reactions + real_c_cnt

                old_latest = latest_map.get(obj_id) or {}
                cur_reach = max(fetched_reach, int(old_latest.get("reach", 0)))
                cur_views = max(fetched_views, int(old_latest.get("views", 0)), cur_reach)
                cur_eng = max(fetched_eng, int(old_latest.get("engagement", 0)))
                cdate = created_date or str(old_latest.get("created_date", ""))

                latest_map[obj_id] = {
                    "reach": cur_reach,
                    "views": cur_views,
                    "engagement": cur_eng,
                    "created_date": cdate,
                    "last_seen": today_str,
                }

                if obj_id not in prev_map:
                    if cdate == today_str:
                        prev_map[obj_id] = {
                            "reach": 0,
                            "views": 0,
                            "engagement": 0,
                            "created_date": cdate,
                        }
                    else:
                        prev_map[obj_id] = {
                            "reach": cur_reach,
                            "views": cur_views,
                            "engagement": cur_eng,
                            "created_date": cdate,
                        }

            daily_reach = 0
            daily_views = 0
            daily_eng = 0
            for obj_id, cur in latest_map.items():
                prev = prev_map.get(obj_id) or {"reach": 0, "views": 0, "engagement": 0}
                d_r = max(0, int(cur.get("reach", 0)) - int(prev.get("reach", 0)))
                d_v = max(0, int(cur.get("views", 0)) - int(prev.get("views", 0)))
                d_e = max(0, int(cur.get("engagement", 0)) - int(prev.get("engagement", 0)))
                d_v = max(d_v, d_r)
                daily_reach += d_r
                daily_views += d_v
                daily_eng += d_e

            active_oids = [oid for oid, _ in post_items]
            if not active_oids:
                active_oids = sorted(
                    latest_map.keys(),
                    key=lambda oid: (
                        str((latest_map[oid] or {}).get("last_seen", "")),
                        str((latest_map[oid] or {}).get("created_date", "")),
                    ),
                    reverse=True,
                )[:30]

            prev_lr = int(prev_p.get("lifetime_reach", prev_p.get("reach", 0)))
            prev_lv = int(prev_p.get("lifetime_views", prev_p.get("views", 0)))
            prev_le = int(prev_p.get("lifetime_engagement", prev_p.get("engagement", 0)))
            if latest_map:
                lifetime_reach = sum(int((latest_map.get(oid) or {}).get("reach", 0)) for oid in active_oids)
                lifetime_views = sum(int((latest_map.get(oid) or {}).get("views", 0)) for oid in active_oids)
                lifetime_eng = sum(int((latest_map.get(oid) or {}).get("engagement", 0)) for oid in active_oids)
                if lifetime_reach == 0 and prev_lr > 0:
                    lifetime_reach = prev_lr
                if lifetime_views == 0 and prev_lv > 0:
                    lifetime_views = prev_lv
                if lifetime_eng == 0 and prev_le > 0:
                    lifetime_eng = prev_le
                lifetime_views = max(lifetime_views, lifetime_reach)
            else:
                lifetime_reach = prev_lr
                lifetime_views = prev_lv
                lifetime_eng = prev_le
                lifetime_views = max(lifetime_views, lifetime_reach)

            prev_page_fol = max(
                int((prev_today_by_page.get(pid) or {}).get("followers", 0)),
                int((prev_pages_by_pid.get(pid) or {}).get("followers", 0)),
                int(prev_p.get("followers", 0)),
            )
            followers = max(followers, prev_page_fol)

            pages_out.append({
                "channel": ck,
                "account_group": ch.get("account_group", "acc1"),
                "name": ch["name"],
                "page_id": pid,
                "url": ch.get("url") or f"https://www.facebook.com/{pid}",
                "reach": daily_reach,
                "views": daily_views,
                "engagement": daily_eng,
                "daily_reach": daily_reach,
                "daily_views": daily_views,
                "daily_engagement": daily_eng,
                "lifetime_reach": lifetime_reach,
                "lifetime_views": lifetime_views,
                "lifetime_engagement": lifetime_eng,
                "followers": followers,
                "posts_recent": post_cnt,
                "posts_tracked": len(post_items),
            })
            print(
                f"[PAGE] {ch['name']} ({pid}): daily_reach={daily_reach} daily_views={daily_views} daily_eng={daily_eng} "
                f"| lifetime30_reach={lifetime_reach} views={lifetime_views} eng={lifetime_eng} "
                f"| followers={followers} posts={len(post_items)}/{post_cnt}"
            )
        except Exception as e:
            print(f"[WARN] Skipping live fetch for {ch['name']} ({ck}) due to API error/restriction: {type(e).__name__}: {e}")
            pages_out.append(_make_fallback_page_entry(ck, ch, pid, prev_p))

    # Exact day totals from sum(by_page) — no max() override at the aggregate level
    total_daily_reach = sum(p["daily_reach"] for p in pages_out)
    total_daily_views = sum(p["daily_views"] for p in pages_out)
    total_daily_eng = sum(p["daily_engagement"] for p in pages_out)
    total_lifetime_reach = sum(p["lifetime_reach"] for p in pages_out)
    total_lifetime_views = sum(p["lifetime_views"] for p in pages_out)
    total_lifetime_eng = sum(p["lifetime_engagement"] for p in pages_out)
    total_followers = sum(p["followers"] for p in pages_out)

    daily = [d for d in hist.get("daily", []) if d.get("date") != today_str]
    daily.append({
        "date": today_str,
        "metric_mode": "daily_delta",
        "reach": total_daily_reach,
        "views": total_daily_views,
        "engagement": total_daily_eng,
        "daily_reach": total_daily_reach,
        "daily_views": total_daily_views,
        "daily_engagement": total_daily_eng,
        "lifetime_reach": total_lifetime_reach,
        "lifetime_views": total_lifetime_views,
        "lifetime_engagement": total_lifetime_eng,
        "followers": total_followers,
            "by_page": {
            (p["page_id"] or f"pending_{p['channel']}"): {
                "reach": p["daily_reach"],
                "views": p["daily_views"],
                "engagement": p["daily_engagement"],
                "daily_reach": p["daily_reach"],
                "daily_views": p["daily_views"],
                "daily_engagement": p["daily_engagement"],
                "lifetime_reach": p["lifetime_reach"],
                "lifetime_views": p["lifetime_views"],
                "lifetime_engagement": p["lifetime_engagement"],
                "followers": p["followers"],
            }
            for p in pages_out
        },
    })
    daily.sort(key=lambda x: x["date"])
    try:
        from cleanup_storage import prune_timestamped_records
        daily = prune_timestamped_records(daily, ts_keys=("date",), retention_days=90, max_items=1000)
    except Exception:
        daily = daily[-180:]

    out = {
        "updated_at": now_vn.isoformat(timespec="seconds"),
        "metric_mode": "daily_delta",
        "pages": pages_out,
        "daily": daily,
    }
    hist_path.parent.mkdir(parents=True, exist_ok=True)
    hist_path.write_text(json.dumps(out, indent=2, ensure_ascii=False), encoding="utf-8")

    snap["updated_at"] = now_vn.isoformat(timespec="seconds")
    snap_path.parent.mkdir(parents=True, exist_ok=True)
    snap_path.write_text(json.dumps(snap, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"Saved live metrics to {hist_path} and post snapshots to {snap_path} ({len(daily)} day(s) tracked).")


if __name__ == "__main__":
    main()
