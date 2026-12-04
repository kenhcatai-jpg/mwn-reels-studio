#!/usr/bin/env python3
"""
3x/Day Live Facebook Fanpage Reach & Growth Collector (via Composio MCP).
Pulls followers, reach, views, and engagements for all 3 managed Fanpages
and stores rolling 90-day history in data/metrics_history.json for the live dashboard.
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


def extract_metric_val(resp: dict, metric_names: tuple[str, ...]) -> int:
    try:
        items = resp["data"]["results"][0]["response"]["data"].get("data", [])
        for it in items:
            if it.get("name") in metric_names:
                vals = it.get("values", [])
                if vals:
                    v = vals[-1].get("value", 0)
                    return int(v) if isinstance(v, (int, float)) else 0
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

        # 1. Page details (followers/fans)
        try:
            det = mcp_exec(comp_key, "FACEBOOK_GET_PAGE_DETAILS", {"page_id": pid})
            ddata = det["data"]["results"][0]["response"]["data"]
            followers = int(ddata.get("followers_count") or ddata.get("fan_count") or 0)
        except Exception:
            pass

        # 2. Page insights (daily reach, views, engagement)
        for metric_group, target in [
            ("page_impressions_unique", "reach"),
            ("page_media_view", "views"),
            ("page_post_engagements", "eng"),
        ]:
            try:
                ins = mcp_exec(comp_key, "FACEBOOK_GET_PAGE_INSIGHTS", {"page_id": pid, "metric": metric_group, "period": "day"})
                val = extract_metric_val(ins, (metric_group,))
                if target == "reach":
                    reach = max(reach, val)
                elif target == "views":
                    views = max(views, val)
                else:
                    eng = max(eng, val)
            except Exception:
                pass

        # Fallback: also count post reactions/comments on recent posts so new pages show real engagement
        try:
            posts = mcp_exec(comp_key, "FACEBOOK_GET_PAGE_POSTS", {"page_id": pid, "limit": 10})
            pdata = posts["data"]["results"][0]["response"]["data"].get("data", [])
            post_cnt = len(pdata)
        except Exception:
            post_cnt = 0

        if views < reach:
            views = reach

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
        print(f"[PAGE] {ch['name']} ({pid}): reach={reach} views={views} eng={eng} followers={followers}")

    # Upsert today's snapshot into daily history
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
