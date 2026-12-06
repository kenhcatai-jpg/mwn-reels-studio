#!/usr/bin/env python3
"""
Selective Human-Like Newsroom Auto-Reply Engine for MWN (All 5 Facebook Fanpages + Bluesky).
- Scans real reader comments directly on each Reel's video ID (post_id) across all 5 Fanpages
  using each Page's own live Graph API token (with Composio fallback).
- Sends TRUE nested replies directly under each reader's comment using each Page's own live Graph API token
  (fetched in memory from FACEBOOK_LIST_MANAGED_PAGES) so every reply appears under the exact Author Page.
- Adaptive selective reply rate: 100% when comment volume is small (<=3), 55-75% for 4-8, 25-45% for >8.
- Generates calm, concise 1-2 sentence U.S. newsroom replies via gemini-3-flash-preview (key rotation).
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
GEMINI_KEYS = list(dict.fromkeys(k.strip() for k in (os.environ.get("GEMINI_API_KEYS", "") or os.environ.get("GEMINI_API_KEY", "")).split(",") if k.strip()))
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-3-flash-preview")
GEMINI_MODELS = list(dict.fromkeys([GEMINI_MODEL, "gemini-3.5-flash-lite"]))
KEY_IDX = {m: 0 for m in GEMINI_MODELS}

OWN_PAGE_IDS = (
    {str(v.get("page_id", "")) for v in json.loads(Path("channels.json").read_text(encoding="utf-8")).values() if v.get("page_id")}
    if Path("channels.json").exists()
    else {"1531460410046280", "1484406524758332", "1375529128986682", "1489084377623417", "1382397188299767"}
)
MAX_REPLIES_PER_RUN = 6


def is_composio_success(resp: dict) -> bool:
    if not isinstance(resp, dict):
        return False
    if resp.get("successful") is True:
        return True
    try:
        return bool((resp.get("data", {}).get("results") or [{}])[0].get("response", {}).get("successful") is True)
    except Exception:
        return False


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
            if d.get("error"):
                print(f"[MCP RPC WARN] {tool_slug}: {str(d.get('error'))[:180]}")
                return d
            return json.loads(d["result"]["content"][0]["text"])
    try:
        d = json.loads(raw)
        if d.get("error"):
            print(f"[MCP RPC WARN] {tool_slug}: {str(d.get('error'))[:180]}")
            return d
        if "result" in d:
            return json.loads(d["result"]["content"][0]["text"])
        return d
    except Exception:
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
    if not GEMINI_KEYS:
        print("[AI WARN] No Gemini API keys configured.")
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
    for model in GEMINI_MODELS:
        gen_cfg: dict = {"temperature": 0.72, "maxOutputTokens": 512}
        if "gemini-3-flash" in model:
            gen_cfg["thinkingConfig"] = {"thinkingLevel": "MINIMAL"}
        payload = {
            "systemInstruction": {"parts": [{"text": sys_prompt}]},
            "contents": [{"role": "user", "parts": [{"text": user_txt}]}],
            "generationConfig": gen_cfg,
        }
        start_idx = KEY_IDX.get(model, 0)
        for idx in range(start_idx, len(GEMINI_KEYS)):
            key = GEMINI_KEYS[idx]
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={key}"
            try:
                res = http_json(url, payload)
                cand = (res.get("candidates") or [{}])[0]
                fr = cand.get("finishReason", "NONE")
                parts = cand.get("content", {}).get("parts") or []
                txt = " ".join(
                    p.get("text", "").strip() for p in parts if not p.get("thought") and p.get("text")
                ).strip().strip('"').strip()
                txt = " ".join(txt.split())
                if len(txt) > 240:
                    pos = max(txt[:240].rfind("."), txt[:240].rfind("?"), txt[:240].rfind("!"))
                    if pos >= 14:
                        txt = txt[: pos + 1]
                if 15 <= len(txt) <= 240:
                    if txt[-1] not in ".?!":
                        txt += "."
                    return txt
                print(f"[AI WARN] model={model} key#{idx + 1} invalid_output finishReason={fr} len={len(txt)} preview={txt[:60]!r}")
            except urllib.error.HTTPError as e:
                body = e.read().decode("utf-8", errors="ignore")[:180].replace("\n", " ")
                print(f"[AI WARN] model={model} key#{idx + 1} HTTP {e.code}: {body}")
                if e.code in (429, 403, 400, 404, 500, 503):
                    KEY_IDX[model] = idx + 1
                    continue
            except Exception as e:
                print(f"[AI WARN] model={model} key#{idx + 1} exc={e}")
                continue
    return None


def adaptive_reply_prob(candidate_count: int) -> float:
    if candidate_count <= 3:
        return 1.0
    if candidate_count <= 8:
        return random.uniform(0.55, 0.75)
    return random.uniform(0.25, 0.45)


def process_facebook(comp_key: str, seen: set[str], mark_seen, dry_run: bool) -> int:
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
            resp_data = {}
            for attempt in range(1, 4):
                mp = mcp_exec(comp_key, "FACEBOOK_LIST_MANAGED_PAGES", args_mp)
                res0 = (mp.get("data", {}).get("results") or [{}])[0]
                resp = res0.get("response") or {}
                resp_data = resp.get("data") or {}
                if resp_data.get("data") or after_cursor is not None:
                    break
                err_msg = str(resp.get("error") or mp.get("error") or "")[:200]
                print(f"[AUTO-REPLY WARN] list_pages empty attempt={attempt} top_keys={list(mp.keys())} successful={resp.get('successful')} error={err_msg}")
                if attempt < 3:
                    time.sleep(3)
            for p in resp_data.get("data", []):
                if p.get("id") and p.get("access_token"):
                    page_tokens[str(p["id"])] = str(p["access_token"])
            paging = resp_data.get("paging") or {}
            next_after = (paging.get("cursors") or {}).get("after")
            if not paging.get("next") or not next_after or next_after == after_cursor:
                break
            after_cursor = next_after
    except Exception as e:
        print(f"[AUTO-REPLY WARN] Failed to list managed pages: {str(e)[:140]}")

    matched_channels = sum(1 for v in channels.values() if str(v.get("page_id", "")) in page_tokens)
    print(f"[AUTO-REPLY] Matched page tokens: {matched_channels}/{len(channels)}")

    scanned_reels = 0
    candidates = []
    for item in posted[-60:]:
        pid = str(item.get("post_id") or "")
        ck = item.get("channel", "mwn")
        if ck not in channels:
            continue
        page_id = str(item.get("page_id") or channels.get(ck, {}).get("page_id", ""))
        brand = channels.get(ck, {}).get("name", "Meridian World News")
        if not pid or not page_id:
            continue
        scanned_reels += 1
        ptok = page_tokens.get(page_id, "")
        comments = []
        fetched = False
        if ptok:
            try:
                q = urllib.parse.urlencode({
                    "fields": "id,from,message,created_time,comments.limit(10){from}",
                    "limit": "50",
                    "access_token": ptok,
                })
                g_res = http_json(f"https://graph.facebook.com/v21.0/{pid}/comments?{q}")
                comments = g_res.get("data", [])
                fetched = True
            except Exception as ge:
                print(f"[FB GRAPH READ WARN] {brand} pid={pid}: {str(ge)[:140]}")
        if not fetched:
            try:
                res = mcp_exec(comp_key, "FACEBOOK_GET_COMMENTS", {"object_id": pid})
                res0 = (res.get("data", {}).get("results") or [{}])[0]
                resp = res0.get("response") or {}
                comments = (resp.get("data") or {}).get("data", [])
                if not comments and scanned_reels == 1:
                    err_msg = str(resp.get("error") or res.get("error") or "")[:180]
                    print(f"[FB MCP READ INFO] first_reel={pid} successful={resp.get('successful')} error={err_msg}")
            except Exception as ce:
                print(f"[FB MCP READ WARN] {brand} pid={pid}: {str(ce)[:140]}")
                continue

        for c in comments:
            cid = str(c.get("id", ""))
            if not cid or cid in seen:
                continue
            author_id = str((c.get("from") or {}).get("id", ""))
            if author_id in OWN_PAGE_IDS:
                continue
            existing_replies = (c.get("comments") or {}).get("data", [])
            if any(str((r.get("from") or {}).get("id", "")) in OWN_PAGE_IDS for r in existing_replies):
                mark_seen(cid)
                continue
            msg = c.get("message", "")
            if not is_worthy_comment(msg):
                mark_seen(cid)
                continue
            candidates.append({
                "cid": cid,
                "page_id": page_id,
                "brand": brand,
                "title": item.get("title", ""),
                "msg": msg,
            })

    eff_prob = adaptive_reply_prob(len(candidates))
    print(f"[FB SCAN] scanned_reels={scanned_reels} eligible_comments={len(candidates)} reply_rate={int(eff_prob * 100)}%")

    replied_cnt = 0
    for cand in candidates:
        if replied_cnt >= MAX_REPLIES_PER_RUN:
            break
        cid = cand["cid"]
        brand = cand["brand"]
        page_id = cand["page_id"]
        msg = cand["msg"]
        if random.random() > eff_prob:
            print(f"[FB SKIP {int(eff_prob * 100)}%] {brand}: {msg[:60]}")
            mark_seen(cid)
            continue
        reply_txt = ai_write_reply("Facebook", brand, cand["title"], msg)
        if not reply_txt:
            print(f"[FB AI SKIP] {brand}: {msg[:60]}")
            continue
        print(f"[FB REPLY] {brand} -> {reply_txt}")
        ok = dry_run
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
                ok = is_composio_success(r_res)
                print(f"[FB FALLBACK NESTED REPLY] {brand} bare_cid={bare_cid} -> ok={ok}")
        if ok:
            mark_seen(cid)
            replied_cnt += 1
    return replied_cnt


def process_bluesky(handle: str, app_pw: str, seen: set[str], mark_seen, dry_run: bool) -> int:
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

    candidates = []
    for n in notifs:
        if n.get("reason") != "reply":
            continue
        uri = n.get("uri", "")
        cid = n.get("cid", "")
        author_did = (n.get("author") or {}).get("did", "")
        if not uri or uri in seen:
            continue
        if author_did == my_did:
            continue
        rec = n.get("record") or {}
        msg = rec.get("text", "")
        if not is_worthy_comment(msg):
            mark_seen(uri)
            continue
        candidates.append({"uri": uri, "cid": cid, "rec": rec, "msg": msg})

    eff_prob = adaptive_reply_prob(len(candidates))
    print(f"[BSKY SCAN] eligible_comments={len(candidates)} reply_rate={int(eff_prob * 100)}%")

    replied_cnt = 0
    for cand in candidates:
        if replied_cnt >= MAX_REPLIES_PER_RUN:
            break
        uri = cand["uri"]
        cid = cand["cid"]
        rec = cand["rec"]
        msg = cand["msg"]
        if random.random() > eff_prob:
            print(f"[BSKY SKIP {int(eff_prob * 100)}%] {msg[:60]}")
            mark_seen(uri)
            continue
        reply_txt = ai_write_reply("Bluesky", "Meridian World News", "MWN News Story", msg)
        if not reply_txt:
            print(f"[BSKY AI SKIP] {msg[:60]}")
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
        mark_seen(uri)
        replied_cnt += 1
    return replied_cnt


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    print(f"[AUTO-REPLY] Loaded Gemini keys: {len(GEMINI_KEYS)}, models: {GEMINI_MODELS}")

    state_path = Path("data/replied_comments.json")
    seen_list = json.loads(state_path.read_text(encoding="utf-8")) if state_path.exists() else []
    seen = set(seen_list)
    dirty = [False]

    def mark_seen(item_id: str):
        if item_id and item_id not in seen:
            seen.add(item_id)
            seen_list.append(item_id)
            dirty[0] = True

    total = 0
    comp_key = os.environ.get("COMPOSIO_API_KEY", "").strip()
    if comp_key:
        total += process_facebook(comp_key, seen, mark_seen, args.dry_run)

    b_handle = os.environ.get("BSKY_HANDLE", "").strip()
    b_pw = os.environ.get("BSKY_APP_PASSWORD", "").strip()
    if b_handle and b_pw:
        total += process_bluesky(b_handle, b_pw, seen, mark_seen, args.dry_run)

    if not args.dry_run and dirty[0]:
        state_path.parent.mkdir(parents=True, exist_ok=True)
        state_path.write_text(json.dumps(seen_list[-2000:], indent=2) + "\n", encoding="utf-8")
    print(f"[AUTO-REPLY] Finished. Sent {total} natural newsroom replies.")


if __name__ == "__main__":
    main()
