#!/usr/bin/env python3
"""Deletes old first-comments on the 3 latest Reels (1 per Fanpage) and re-posts them
as the exact Author Page using the composite {page_id}_{post_id} and a clean URL."""
import json, os, re, time, urllib.request
from datetime import datetime
from pathlib import Path

UA = "Mozilla/5.0 (compatible; Google-Agent; +https://developers.google.com/crawling/docs/crawlers-fetchers/google-agent)"
COMP_URL = "https://connect.composio.dev/mcp"
OWN_PAGE_IDS = (
    {str(v.get("page_id", "")) for v in json.loads(Path("channels.json").read_text(encoding="utf-8")).values() if v.get("page_id")}
    if Path("channels.json").exists()
    else {"1531460410046280", "1484406524758332", "1375529128986682", "1489084377623417", "1460361837166267"}
)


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
    with urllib.request.urlopen(req, timeout=40) as r:
        raw = r.read().decode("utf-8", errors="ignore")
    for line in raw.splitlines():
        if line.startswith("data: "):
            d = json.loads(line[6:])
            return json.loads(d["result"]["content"][0]["text"])
    return {}


def main():
    comp_key = os.environ.get("COMPOSIO_API_KEY", "").strip()
    if not comp_key:
        raise SystemExit("COMPOSIO_API_KEY required")

    posted = json.loads(Path("data/posted_reels.json").read_text(encoding="utf-8"))
    # Latest 1 Reel per active channel from the most recent batch
    latest_by_ch = {}
    channels_cfg = json.loads(Path("channels.json").read_text(encoding="utf-8")) if Path("channels.json").exists() else {}
    active_channels = {k for k, v in channels_cfg.items() if v.get("enabled", True) is not False}
    target_channels = len(active_channels) if active_channels else 4
    for p in reversed(posted):
        ck = p.get("channel")
        if active_channels and ck not in active_channels:
            continue
        if ck and ck not in latest_by_ch and p.get("post_id"):
            latest_by_ch[ck] = p
        if len(latest_by_ch) >= target_channels:
            break

    for ck, item in latest_by_ch.items():
        page_id = str(item["page_id"])
        post_id = str(item["post_id"])
        article_url = item.get("article_url") or "https://mwnwire.live/"
        print(f"\n=== [{ck.upper()}] page={page_id} post={post_id} | {item.get('title', '')[:60]} ===")

        # 1. Resolve composite {page_id}_{story_id} for the latest post on this Page
        composite_id = post_id
        try:
            gp = mcp_exec(comp_key, "FACEBOOK_GET_PAGE_POSTS", {"page_id": page_id, "limit": 5})
            gposts = gp["data"]["results"][0]["response"]["data"].get("data", [])
            for gp_item in gposts:
                gpid = str(gp_item.get("id", ""))
                ct = gp_item.get("created_time", "")
                if gpid.startswith(f"{page_id}_") and ct:
                    age_sec = abs(time.time() - datetime.fromisoformat(ct.replace("Z", "+00:00").replace("+0000", "+00:00")).timestamp())
                    if age_sec < 10800:  # within 3 hours
                        composite_id = gpid
                        print(f"  Resolved composite_id={composite_id} (age={int(age_sec)}s)")
                        break
        except Exception as e:
            print(f"  [WARN] resolve composite: {e}")

        # 2. Fetch existing comments on both post_id and composite_id, delete our own page comments
        saved_msg = ""
        seen_cids = set()
        for oid in dict.fromkeys([post_id, composite_id]):
            try:
                cr = mcp_exec(comp_key, "FACEBOOK_GET_COMMENTS", {"object_id": oid})
                clist = cr["data"]["results"][0]["response"]["data"].get("data", [])
                for c in clist:
                    cid = str(c.get("id", ""))
                    if not cid or cid in seen_cids:
                        continue
                    seen_cids.add(cid)
                    from_id = str((c.get("from") or {}).get("id", ""))
                    msg = (c.get("message") or "").strip()
                    if from_id in OWN_PAGE_IDS or "mwnwire.live" in msg:
                        if not saved_msg and "mwnwire.live" in msg:
                            saved_msg = msg
                        del_page = from_id if from_id in OWN_PAGE_IDS else page_id
                        dres = mcp_exec(comp_key, "FACEBOOK_DELETE_COMMENT", {"comment_id": cid, "page_id": del_page})
                        ok = '"successful":true' in str(dres) or dres.get("successful") is True
                        print(f"  Deleted comment {cid} (from={from_id}) -> ok={ok}")
                        if not ok:
                            dres2 = mcp_exec(comp_key, "FACEBOOK_DELETE_COMMENT", {"comment_id": cid})
                            print(f"  Retry delete {cid} -> {str(dres2)[:160]}")
            except Exception as e:
                print(f"  [WARN] comments on {oid}: {e}")

        # 3. Clean URL punctuation and re-post as exact Author Page
        if saved_msg:
            clean_msg = re.sub(r"(https?://[^\s]+?)[.,!?;:]+(?=\s|$)", r"\1", saved_msg).strip()
        else:
            clean_msg = f"Read the full report here:\n{article_url}\n\nWhat is your take on this?"

        time.sleep(3)
        target_id = composite_id
        cres = mcp_exec(comp_key, "FACEBOOK_CREATE_COMMENT", {"page_id": page_id, "object_id": target_id, "message": clean_msg})
        ok = '"successful":true' in str(cres) or cres.get("successful") is True
        if not ok and target_id != post_id:
            target_id = post_id
            cres = mcp_exec(comp_key, "FACEBOOK_CREATE_COMMENT", {"page_id": page_id, "object_id": target_id, "message": clean_msg})
            ok = '"successful":true' in str(cres) or cres.get("successful") is True
        print(f"  Re-posted comment on {target_id} as page {page_id} -> ok={ok}")


if __name__ == "__main__":
    main()
