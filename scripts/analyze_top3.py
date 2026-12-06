#!/usr/bin/env python3
"""
3-Day Self-Optimizing Top-3 Reels Analyzer.
Pulls reactions & comments from Composio MCP for Reels published in the past 7 days,
ranks the Top 3 performers, updates data/winning_strategy.json to favor the winning
caption & comment structures, and writes reports/top3_latest.md.
"""
import argparse, json, os, urllib.request
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

UA = "Mozilla/5.0 (compatible; Google-Agent; +https://developers.google.com/crawling/docs/crawlers-fetchers/google-agent)"
COMP_URL = "https://connect.composio.dev/mcp"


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
            return json.loads(line[6:])
    return {}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    posted_path = Path("data/posted_reels.json")
    posted = json.loads(posted_path.read_text(encoding="utf-8")) if posted_path.exists() else []
    active_channels = set(json.loads(Path("channels.json").read_text(encoding="utf-8")).keys()) if Path("channels.json").exists() else set()
    comp_key = os.environ.get("COMPOSIO_API_KEY", "").strip()

    if not posted:
        print("No posted Reels logged yet in data/posted_reels.json — waiting for first 3 days of posts.")
        return

    scored = []
    for p in posted[-40:]:
        if active_channels and p.get("channel") not in active_channels:
            continue
        pid = p.get("composite_id") or p.get("post_id")
        page_id = str(p.get("page_id", ""))
        views, likes, comments = 0, 0, 0
        if pid and comp_key and not args.dry_run:
            try:
                rv = mcp_exec(comp_key, "FACEBOOK_GET_POST_INSIGHTS", {"post_id": pid, "metrics": "post_media_view", "period": "lifetime"})
                dv = json.loads(rv["result"]["content"][0]["text"])
                for it in dv["data"]["results"][0]["response"]["data"].get("data", []):
                    if it.get("name") == "post_media_view" and it.get("values"):
                        views = int(it["values"][-1].get("value", 0) or 0)
            except Exception:
                pass
            try:
                r1 = mcp_exec(comp_key, "FACEBOOK_GET_POST_REACTIONS", {"post_id": pid})
                d1 = json.loads(r1["result"]["content"][0]["text"])
                likes = len(d1["data"]["results"][0]["response"]["data"].get("data", []))
            except Exception:
                pass
            try:
                r2 = mcp_exec(comp_key, "FACEBOOK_GET_COMMENTS", {"object_id": pid})
                d2 = json.loads(r2["result"]["content"][0]["text"])
                clist = d2["data"]["results"][0]["response"]["data"].get("data", [])
                comments = len([c for c in clist if str((c.get("from") or {}).get("id", "")) != page_id])
            except Exception:
                pass
        score = views + likes * 5 + comments * 15
        scored.append({**p, "views": views, "likes": likes, "comments": comments, "score": score})

    if not scored:
        print("No active-channel posted Reels to analyze.")
        return

    scored.sort(key=lambda x: x["score"], reverse=True)
    top3 = scored[:3]

    cap_winner = Counter(x.get("caption_style", "breaking") for x in top3).most_common(1)[0][0]
    com_winner = Counter(x.get("comment_style", "direct_link") for x in top3).most_common(1)[0][0]
    var_winner = Counter(x.get("variant", "breaking_explainer") for x in top3).most_common(1)[0][0]
    top_hooks = [x.get("hook") or x.get("title", "") for x in top3 if (x.get("hook") or x.get("title"))]

    strat_path = Path("data/winning_strategy.json")
    strat = json.loads(strat_path.read_text(encoding="utf-8"))
    strat["updated_at"] = datetime.now(timezone.utc).isoformat()
    strat["top_caption_style"] = cap_winner
    strat["top_comment_style"] = com_winner
    strat["top_variant"] = var_winner
    strat["top_hooks"] = top_hooks
    strat["top3"] = [{"channel": t.get("channel"), "title": t.get("title"), "variant": t.get("variant", "breaking_explainer"), "hook": t.get("hook", ""), "score": t["score"], "likes": t["likes"], "comments": t["comments"]} for t in top3]
    if not args.dry_run:
        strat_path.write_text(json.dumps(strat, indent=2, ensure_ascii=False), encoding="utf-8")

    lines = [
        f"# Top 3 Reels Optimization Report ({datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')})",
        "",
        f"- **Winning Caption Style:** `{cap_winner}`",
        f"- **Winning First-Comment Style:** `{com_winner}`",
        "",
        "## Top 3 Performing Reels",
    ]
    for i, t in enumerate(top3, 1):
        lines.append(f"{i}. **[{t['channel'].upper()}] {t['title']}** — Score: {t['score']} (Likes: {t['likes']}, Comments: {t['comments']}) | Caption: `{t['caption_style']}` | Comment: `{t['comment_style']}`")
    Path("reports").mkdir(exist_ok=True)
    Path("reports/top3_latest.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"Top-3 analysis done. Winners -> caption={cap_winner}, comment={com_winner}")


if __name__ == "__main__":
    main()
