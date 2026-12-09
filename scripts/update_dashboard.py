#!/usr/bin/env python3
"""
3x/Day Live Facebook Fanpage Reach, Views, Engagement & Follower Collector (via Composio MCP).
Uses the verified Meta Graph API v26.0 / Composio parameter schemas:
- FACEBOOK_GET_PAGE_INSIGHTS(metrics="page_follows,page_media_view,page_post_engagements,page_video_views")
- FACEBOOK_GET_POST_INSIGHTS(metrics="post_media_view,post_total_media_view_unique") per recent post/Reel
- FACEBOOK_GET_POST_REACTIONS + FACEBOOK_GET_COMMENTS (excluding own-page comments)
"""
import json, os, urllib.request
from datetime import datetime, timezone, timedelta
from pathlib import Path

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
    except Exception:
        pass
    return out


def main():
    comp_key = os.environ.get("COMPOSIO_API_KEY", "").strip()
    if not comp_key:
        raise SystemExit("COMPOSIO_API_KEY is required")

    channels = json.loads(Path("channels.json").read_text(encoding="utf-8"))
    hist_path = Path("data/metrics_history.json")
    hist = json.loads(hist_path.read_text(encoding="utf-8")) if hist_path.exists() else {"updated_at": "", "pages": [], "daily": []}
    posted_path = Path("data/posted_reels.json")
    posted_reels = json.loads(posted_path.read_text(encoding="utf-8")) if posted_path.exists() else []

    now_vn = datetime.now(VN_TZ)
    today_str = now_vn.strftime("%Y-%m-%d")

    monitored_pages = dict(channels)
    for ek, ev in EXTRA_DASHBOARD_PAGES.items():
        if ek not in monitored_pages:
            monitored_pages[ek] = ev

    pages_out = []
    total_reach_today = 0
    total_views_today = 0
    total_eng_today = 0
    total_followers = 0

    for ck, ch in monitored_pages.items():
        pid = ch["page_id"]
        followers = 0
        reach = 0
        views = 0
        eng = 0

        # 1. Page details (followers/fans)
        try:
            det = mcp_exec(comp_key, "FACEBOOK_GET_PAGE_DETAILS", {"page_id": pid})
            ddata = det["data"]["results"][0]["response"]["data"]
            followers = max(followers, int(ddata.get("followers_count") or ddata.get("fan_count") or 0))
        except Exception:
            pass

        # 2. Page-level Insights using exact comma-separated `metrics` string
        try:
            ins = mcp_exec(comp_key, "FACEBOOK_GET_PAGE_INSIGHTS", {
                "page_id": pid,
                "metrics": "page_follows,page_media_view,page_post_engagements,page_video_views",
                "period": "day",
            })
            imap = parse_insights_map(ins)
            followers = max(followers, imap.get("page_follows", 0))
            views = max(views, imap.get("page_media_view", 0), imap.get("page_video_views", 0))
            eng = max(eng, imap.get("page_post_engagements", 0))
        except Exception:
            pass

        # 3. Per-post/Reel real views, unique reach, reactions & comments (works even on brand-new Pages!)
        post_ids = []
        try:
            posts = mcp_exec(comp_key, "FACEBOOK_GET_PAGE_POSTS", {"page_id": pid, "limit": 15})
            pdata = posts["data"]["results"][0]["response"]["data"].get("data", [])
            for p in pdata:
                if p.get("id"):
                    post_ids.append(str(p["id"]))
        except Exception:
            pdata = []

        state_file = ch.get("state_file")
        if state_file and Path(state_file).exists():
            try:
                sobj = json.loads(Path(state_file).read_text(encoding="utf-8"))
                local_cnt = len(sobj.get("posts", [])) if isinstance(sobj, dict) else len(sobj)
            except Exception:
                local_cnt = 0
        else:
            local_cnt = len([r for r in posted_reels if r.get("channel") == ck])
        post_cnt = max(len(pdata), local_cnt)
        agg_views = 0
        agg_reach = 0
        agg_eng = 0

        for obj_id in post_ids[:10]:
            post_reactions = 0
            try:
                pi = mcp_exec(comp_key, "FACEBOOK_GET_POST_INSIGHTS", {
                    "post_id": obj_id,
                    "metrics": "post_media_view,post_total_media_view_unique,post_reactions_by_type_total",
                    "period": "lifetime",
                })
                pmap = parse_insights_map(pi)
                pv = pmap.get("post_media_view", 0)
                pr = pmap.get("post_total_media_view_unique", 0)
                post_reactions = pmap.get("post_reactions_by_type_total", 0)
                agg_views += pv
                agg_reach += (pr if pr > 0 else pv)
            except Exception:
                pass
            if post_reactions > 0:
                agg_eng += post_reactions
            else:
                try:
                    r1 = mcp_exec(comp_key, "FACEBOOK_GET_POST_REACTIONS", {"post_id": obj_id})
                    agg_eng += len(r1["data"]["results"][0]["response"]["data"].get("data", []))
                except Exception:
                    pass
            try:
                r2 = mcp_exec(comp_key, "FACEBOOK_GET_COMMENTS", {"object_id": obj_id})
                c_list = r2["data"]["results"][0]["response"]["data"].get("data", [])
                real_c = [c for c in c_list if str((c.get("from") or {}).get("id", "")) != str(pid)]
                agg_eng += len(real_c)
            except Exception:
                pass

        views = max(views, agg_views)
        reach = max(reach, agg_reach)
        eng = max(eng, agg_eng)
        if views < reach:
            views = reach
        if reach == 0 and views > 0:
            reach = views

        pages_out.append({
            "channel": ck,
            "name": ch["name"],
            "page_id": pid,
            "url": ch.get("url") or f"https://www.facebook.com/{pid}",
            "reach": reach,
            "views": views,
            "engagement": eng,
            "followers": followers,
            "posts_recent": post_cnt,
        })
        total_reach_today += reach
        total_views_today += views
        total_eng_today += eng
        total_followers += followers
        print(f"[PAGE] {ch['name']} ({pid}): reach={reach} views={views} eng={eng} followers={followers} posts={post_cnt}")

    # Upsert today's snapshot into daily history (keep max values if multiple runs occur on the same day)
    prev_today = next((d for d in hist.get("daily", []) if d.get("date") == today_str), None)
    if prev_today:
        total_reach_today = max(total_reach_today, int(prev_today.get("reach", 0)))
        total_views_today = max(total_views_today, int(prev_today.get("views", 0)))
        total_eng_today = max(total_eng_today, int(prev_today.get("engagement", 0)))
        total_followers = max(total_followers, int(prev_today.get("followers", 0)))

    daily = [d for d in hist.get("daily", []) if d.get("date") != today_str]
    daily.append({
        "date": today_str,
        "reach": total_reach_today,
        "views": total_views_today,
        "engagement": total_eng_today,
        "followers": total_followers,
        "by_page": {p["page_id"]: {"reach": p["reach"], "views": p["views"], "engagement": p["engagement"], "followers": p["followers"]} for p in pages_out},
    })
    daily.sort(key=lambda x: x["date"])
    try:
        from cleanup_storage import prune_timestamped_records
        daily = prune_timestamped_records(daily, ts_keys=("date",), retention_days=90, max_items=1000)
    except Exception:
        daily = daily[-180:]

    out = {
        "updated_at": now_vn.isoformat(timespec="seconds"),
        "pages": pages_out,
        "daily": daily,
    }
    hist_path.parent.mkdir(parents=True, exist_ok=True)
    hist_path.write_text(json.dumps(out, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"Saved live metrics to {hist_path} ({len(daily)} day(s) tracked).")


if __name__ == "__main__":
    main()
