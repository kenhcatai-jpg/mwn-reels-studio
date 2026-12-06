#!/usr/bin/env python3
"""
Selective Human-Like Newsroom Auto-Reply Engine for MWN (All 5 Facebook Fanpages + Bluesky).
- Scans real reader comments directly on each Reel's video ID (post_id) across all 5 Fanpages.
- Sends TRUE nested replies directly under each reader's comment using each Page's own live Graph API token
  (fetched in memory from FACEBOOK_LIST_MANAGED_PAGES) so every reply appears under the exact Author Page.
- Selective random reply rate: 20% to 40% per run; filters out spam, links, and toxic/profanity comments.
- Generates calm, concise 1-2 sentence U.S. newsroom replies via gemini-3-flash-preview (4-key rotation).
"""
import argparse
import json
import os
import random
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

UA = "Mozilla/5.0 (compatible; Google-Agent; +https://developers.google.com/crawling/docs/crawlers-fetchers/google-agent)"
COMP_URL = "https://connect.composio.dev/mcp"
BSKY_PDS = "https://bsky.social/xrpc"
GEMINI_KEYS = [k.strip() for k in (os.environ.get("GEMINI_API_KEYS", "") or os.environ.get("GEMINI_API_KEY", "")).split(",") if k.strip()]
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-3-flash-preview")
KEY_IDX = [0]

OWN_PAGE_IDS = (
    {str(v.get("page_id", "")) for v in json.loads(Path("channels.json").read_text(encoding="utf-8")).values() if v.get("page_id")}
    if Path("channels.json").exists()
    else {"1531460410046280", "1401313029732748", "1484406524758332", "1375529128986682", "1489084377623417"}
)
MAX_REPLIES_PER_RUN = 6


def http_json(url: str, data: dict | None = None, headers: dict | None = None, method: str | None = None):
    hdrs = {"User-Agent": UA, "Accept": "application/json"}
    if headers:
        hdrs.update(headers)
    body = None
    if data is not None:
        body = json.dumps(data).encode("utf-8")
        hdrs["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=body, method=method or ("POST" if data is not None else "GET"), headers=hdrs)
    with urllib.request.urlopen(req, timeout=25) as r:
        return json.loads(r.read().decode("utf-8"))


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


def is_worthy_comment(text: str) -> bool:
    t = (text or "").strip()
    low = t.lower()
    if len(t) < 12 or "http://" in low or "https://" in low:
        return False
    if "mwnwire.live" in low or "elesurvivor.com" in low:
        return False
    if any(w in low for w in ("whatsapp", "telegram", "crypto signal", "dm me for", "forex", "invest now", "burn in hell", "kill yourself", "aatankwadi", "saale")):
        return False
    return True


def ai_write_reply(platform: str, brand_name: str, story_title: str, reader_comment: str) -> str | None:
    if not GEMINI_KEYS or KEY_IDX[0] >= len(GEMINI_KEYS):
        return None
    sys_prompt = (
        f"You are a calm, sharp social media editor at {brand_name}, an independent American digital newsroom on {platform}.\n"
        "Write a brief, natural reply directly answering a reader's comment under our news post.\n"
        "STRICT RULES:\n"
        "- 1 to 2 short sentences maximum (<= 175 characters total).\n"
        "- Sound like a real, thoughtful human journalist—never robotic, never defensive, never sycophantic ('Great point!').\n"
        "- Engage directly with what the reader said, add a grounded perspective or gentle follow-up question.\n"
        "- NEVER include links, hashtags, or sales pitches.\n"
        "- NEVER argue aggressively or take partisan sides on controversial politics; stay journalistic and curious.\n"
        "- Return ONLY plain text."
    )
    user_txt = f"Our story: {story_title}\nReader comment: {reader_comment[:400]}"
    payload = {
        "systemInstruction": {"parts": [{"text": sys_prompt}]},
        "contents": [{"role": "user", "parts": [{"text": user_txt}]}],
        "generationConfig": {"temperature": 0.72, "maxOutputTokens": 1024},
    }
    while KEY_IDX[0] < len(GEMINI_KEYS):
        key = GEMINI_KEYS[KEY_IDX[0]]
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{GEMINI_MODEL}:generateContent?key={key}"
        try:
            res = http_json(url, payload)
            txt = res["candidates"][0]["content"]["parts"][0]["text"].strip().strip('"').strip()
            if 15 <= len(txt) <= 240 and txt[-1] in ".?!":
                return txt
            return None
        except urllib.error.HTTPError as e:
            if e.code in (429, 403):
                KEY_IDX[0] += 1
                continue
            return None
        except Exception:
            return None
    return None


def process_facebook(comp_key: str, seen: set[str], reply_prob: float, dry_run: bool) -> int:
    posted_path = Path("data/posted_reels.json")
    channels_path = Path("channels.json")
    if not posted_path.exists() or not channels_path.exists():
        return 0
    posted = json.loads(posted_path.read_text(encoding="utf-8"))
    channels = json.loads(channels_path.read_text(encoding="utf-8"))

    # Fetch live per-Page access tokens in memory (paginated across all managed pages)
    page_tokens = {}
    try:
        after_cursor = None
        for _ in range(10):
            args_mp = {"fields": "id,access_token", "limit": 100}
            if after_cursor:
                args_mp["after"] = after_cursor
            mp = mcp_exec(comp_key, "FACEBOOK_LIST_MANAGED_PAGES", args_mp)
            resp_data = mp.get("data", {}).get("results", [{}])[0].get("response", {}).get("data", {})
            for p in resp_data.get("data", []):
                if p.get("id") and p.get("access_token"):
                    page_tokens[str(p["id"])] = str(p["access_token"])
            paging = resp_data.get("paging") or {}
            next_after = (paging.get("cursors") or {}).get("after")
            if not paging.get("next") or not next_after or next_after == after_cursor:
                break
            after_cursor = next_after
    except Exception:
        pass

    replied_cnt = 0
    for item in posted[-20:]:
        if replied_cnt >= MAX_REPLIES_PER_RUN:
            break
        # On Facebook Reels, reader comments live on the bare Reel video ID (post_id)
        pid = str(item.get("post_id") or "")
        ck = item.get("channel", "mwn")
        page_id = str(item.get("page_id") or channels.get(ck, {}).get("page_id", ""))
        brand = channels.get(ck, {}).get("name", "Meridian World News")
        if not pid or not page_id:
            continue
        try:
            res = mcp_exec(comp_key, "FACEBOOK_GET_COMMENTS", {"object_id": pid})
            comments = res.get("data", {}).get("results", [{}])[0].get("response", {}).get("data", {}).get("data", [])
        except Exception:
            continue

        for c in comments:
            if replied_cnt >= MAX_REPLIES_PER_RUN:
                break
            cid = str(c.get("id", ""))
            if not cid or cid in seen:
                continue
            seen.add(cid)
            author_id = str((c.get("from") or {}).get("id", ""))
            msg = c.get("message", "")
            if author_id in OWN_PAGE_IDS or not is_worthy_comment(msg):
                continue
            # Selective 20-40% random reply roll
            if random.random() > reply_prob:
                print(f"[FB SKIP {int(reply_prob*100)}%] {brand}: {msg[:60]}")
                continue
            reply_txt = ai_write_reply("Facebook", brand, item.get("title", ""), msg)
            if not reply_txt:
                continue
            print(f"[FB REPLY] {brand} -> {reply_txt}")
            if not dry_run:
                time.sleep(random.randint(5, 18))
                ptok = page_tokens.get(page_id, "")
                ok = False
                if ptok:
                    try:
                        form = urllib.parse.urlencode({"message": reply_txt, "access_token": ptok}).encode("utf-8")
                        greq = urllib.request.Request(
                            f"https://graph.facebook.com/v21.0/{cid}/comments",
                            data=form,
                            method="POST",
                            headers={"User-Agent": UA},
                        )
                        with urllib.request.urlopen(greq, timeout=25) as gr:
                            gres = json.loads(gr.read().decode("utf-8"))
                        ok = bool(gres.get("id"))
                        print(f"[FB NESTED REPLY SENT] {brand} cid={cid} -> ok={ok} reply_id={gres.get('id', '')}")
                    except Exception as ge:
                        print(f"[FB GRAPH REPLY WARN] {brand} cid={cid}: {str(ge)[:140]}")
                if not ok:
                    bare_cid = cid.split("_")[-1] if "_" in cid else cid
                    r_res = mcp_exec(comp_key, "FACEBOOK_CREATE_COMMENT", {"object_id": bare_cid, "message": reply_txt})
                    ok = '"successful":true' in str(r_res) or r_res.get("successful") is True
                    print(f"[FB FALLBACK NESTED REPLY] {brand} bare_cid={bare_cid} -> ok={ok}")
            replied_cnt += 1
    return replied_cnt


def process_bluesky(handle: str, app_pw: str, seen: set[str], reply_prob: float, dry_run: bool) -> int:
    try:
        sess = http_json(f"{BSKY_PDS}/com.atproto.server.createSession", {"identifier": handle, "password": app_pw})
        jwt, my_did = sess["accessJwt"], sess["did"]
        notifs = http_json(
            f"{BSKY_PDS}/app.bsky.notification.listNotifications?limit=30",
            headers={"Authorization": f"Bearer {jwt}"},
        ).get("notifications", [])
    except Exception as e:
        print(f"[BSKY REPLY WARN] {e}")
        return 0

    replied_cnt = 0
    for n in notifs:
        if replied_cnt >= MAX_REPLIES_PER_RUN:
            break
        if n.get("reason") != "reply":
            continue
        uri = n.get("uri", "")
        cid = n.get("cid", "")
        author_did = (n.get("author") or {}).get("did", "")
        if not uri or uri in seen:
            continue
        seen.add(uri)
        if author_did == my_did:
            continue
        rec = n.get("record") or {}
        msg = rec.get("text", "")
        if not is_worthy_comment(msg):
            continue
        if random.random() > reply_prob:
            print(f"[BSKY SKIP {int(reply_prob*100)}%] {msg[:60]}")
            continue
        reply_txt = ai_write_reply("Bluesky", "Meridian World News", "MWN News Story", msg)
        if not reply_txt:
            continue
        print(f"[BSKY REPLY] -> {reply_txt}")
        if not dry_run:
            time.sleep(random.randint(8, 30))
            root_ref = (rec.get("reply") or {}).get("root") or {"uri": uri, "cid": cid}
            parent_ref = {"uri": uri, "cid": cid}
            http_json(
                f"{BSKY_PDS}/com.atproto.repo.createRecord",
                {
                    "repo": my_did,
                    "collection": "app.bsky.feed.post",
                    "record": {
                        "$type": "app.bsky.feed.post",
                        "text": reply_txt,
                        "reply": {"root": root_ref, "parent": parent_ref},
                        "langs": ["en"],
                        "createdAt": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
                    },
                },
                headers={"Authorization": f"Bearer {jwt}"},
            )
        replied_cnt += 1
    return replied_cnt


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    state_path = Path("data/replied_comments.json")
    seen_list = json.loads(state_path.read_text(encoding="utf-8")) if state_path.exists() else []
    seen = set(seen_list)

    reply_prob = random.uniform(0.20, 0.40)
    print(f"[AUTO-REPLY] Target selective reply rate this run: {int(reply_prob * 100)}%")

    total = 0
    comp_key = os.environ.get("COMPOSIO_API_KEY", "").strip()
    if comp_key:
        total += process_facebook(comp_key, seen, reply_prob, args.dry_run)

    b_handle = os.environ.get("BSKY_HANDLE", "").strip()
    b_pw = os.environ.get("BSKY_APP_PASSWORD", "").strip()
    if b_handle and b_pw:
        total += process_bluesky(b_handle, b_pw, seen, reply_prob, args.dry_run)

    if not args.dry_run:
        state_path.parent.mkdir(parents=True, exist_ok=True)
        state_path.write_text(json.dumps(list(seen)[-2000:], indent=2), encoding="utf-8")
    print(f"[AUTO-REPLY] Finished. Sent {total} natural newsroom replies.")


if __name__ == "__main__":
    main()
