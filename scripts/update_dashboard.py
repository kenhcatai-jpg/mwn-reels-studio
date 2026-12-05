#!/usr/bin/env python3
"""
3x/Day Live Facebook Fanpage Reach, Views, Engagement & Follower Collector (via Composio MCP).
Combines Meta Page Details, modern Page Insights (with UTC rollover protection),
and per-post/Reel reactions + comments aggregation so even newly launched Pages report accurate metrics.
"""
import json, os, urllib.request
from datetime import datetime, timezone, timedelta
from pathlib import Path

UA = "Mozilla/5.0 (compatible; Google-Agent; +https://developers.google.com/crawling/docs/crawlers-fetchers/google-agent)"
COMP_URL = "https://connect.composio.dev/mcp"
VN_TZ = timezone(timedelta(hours=7))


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


def extract_metric_val(resp: dict, metric_names: tuple[str, ...]) -> int:
    try:
        items = resp["data"]["results"][0]["response"]["data"].get("data", [])
        for it in items:
            if it.get("name") in metric_names:
                vals = it.get("values", [])
                if vals:
                    # Check last 2 daily buckets so UTC rollover doesn't zero out today's live metric
                    recent = [_extract_val(x.get("value", 0)) for x in vals[-2:]]
                    return max(recent) if recent else 0
    except Exception:
        pass
    return 0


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

    pages_out = []
    total_reach_today = 0
    total_views_today = 0
    total_eng_today = 0
    total_followers = 0

    for ck, ch in channels.items():
        pid = ch["page_id"]
        followers = 0
        reach = 0
        views = 0
        eng = 0

        # 1. Page details (request explicit followers_count,fan_count first; fallback to default)
        for args in ({"page_id": pid, "fields": "id,name,followers_count,fan_count"}, {"page_id": pid}):
            try:
                det = mcp_exec(comp_key, "FACEBOOK_GET_PAGE_DETAILS", args)
                ddata = det["data"]["results"][0]["response"]["data"]
                fval = int(ddata.get("followers_count") or ddata.get("fan_count") or 0)
                if fval > followers:
                    followers = fval
                if followers > 0:
                    break
            except Exception:
                pass

        # 2. Modern Meta Page Insights (v19+ / v21+ metrics)
        for metric_name, target in [
            ("page_media_view", "views"),
            ("page_video_views", "views"),
            ("page_views_total", "reach"),
            ("page_impressions_unique", "reach"),
            ("page_post_engagements", "eng"),
            ("page_actions_post_reactions_total", "eng"),
        ]:
            try:
                ins = mcp_exec(comp_key, "FACEBOOK_GET_PAGE_INSIGHTS", {"page_id": pid, "metric": metric_name, "period": "day"})
                val = extract_metric_val(ins, (metric_name,))
                if target == "reach":
                    reach = max(reach, val)
                elif target == "views":
                    views = max(views, val)
                else:
                    eng = max(eng, val)
            except Exception:
                pass

        # 3. Recent posts + Reels real engagement fallback (reactions + comments)
        post_ids = []
        try:
            posts = mcp_exec(comp_key, "FACEBOOK_GET_PAGE_POSTS", {"page_id": pid, "limit": 15})
            pdata = posts["data"]["results"][0]["response"]["data"].get("data", [])
            for p in pdata:
                if p.get("id"):
                    post_ids.append(str(p["id"]))
        except Exception:
            pdata = []

        # Also include recent Reel IDs logged in data/posted_reels.json
        for r in reversed(posted_reels):
            if r.get("channel") == ck and r.get("post_id"):
                rid = str(r["post_id"])
                if rid not in post_ids:
                    post_ids.append(rid)

        post_cnt = max(len(pdata), len([r for r in posted_reels if r.get("channel") == ck]))
        agg_eng = 0
        for obj_id in post_ids[:8]:
            try:
                r1 = mcp_exec(comp_key, "FACEBOOK_GET_POST_REACTIONS", {"post_id": obj_id})
                agg_eng += len(r1["data"]["results"][0]["response"]["data"].get("data", []))
            except Exception:
                pass
            try:
                r2 = mcp_exec(comp_key, "FACEBOOK_GET_COMMENTS", {"object_id": obj_id})
                c_list = r2["data"]["results"][0]["response"]["data"].get("data", [])
                # Exclude the Page's own first-comment link so engagement reflects real reader activity
                real_c = [c for c in c_list if str((c.get("from") or {}).get("id", "")) != str(pid)]
                agg_eng += len(real_c)
            except Exception:
                pass

        if agg_eng > eng:
            eng = agg_eng
        if views < reach:
            views = reach
        if reach == 0 and views > 0:
            reach = views

        pages_out.append({
            "channel": ck,
            "name": ch["name"],
            "page_id": pid,
            "url": f"https://www.facebook.com/{pid}",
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
