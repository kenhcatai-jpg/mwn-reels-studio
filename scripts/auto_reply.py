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

REPLY_STYLE_OPTIONS = {
    "flip_question": (
        "Flip Question",
        "Briefly acknowledge the reader's point in a few natural words, then ask ONE crisp follow-up question back so they want to reply again.",
    ),
    "two_sides": (
        "Two Sides",
        "Lightly raise the opposing or alternative angle in a neutral, non-partisan way, then ask which side they lean toward.",
    ),
    "fact_nudge": (
        "Fact Nudge",
        "Add ONE small concrete detail or context from the story (never invent facts); you may subtly mention the full report is in the first comment, but NEVER include any URL, link, or domain name.",
    ),
    "short_human": (
        "Short Human",
        "Write ONE ultra-short, natural sentence (<= 110 characters) like a real American newsroom editor—casual, sharp, zero filler.",
    ),
}

BANNED_AI_REPLY_PATTERNS = (
    "thanks for sharing",
    "thank you for sharing",
    "great point",
    "that's a great point",
    "valid point",
    "interesting perspective",
    "thanks for commenting",
    "thanks for your comment",
    "appreciate your thoughts",
    "appreciate your input",
    "well said",
    "couldn't agree more",
    "delve",
    "tapestry",
    "pivotal",
    "underscore",
)

FORBIDDEN_URL_TOKENS = ("http://", "https://", "www.", "mwnwire.live", "elesurvivor.com")


def load_winning_strategy() -> dict:
    p = Path("data/winning_strategy.json")
    if not p.exists():
        return {}
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return {}


def get_channel_reply_strategy(strategy: dict, ck: str) -> dict:
    glob = strategy.get("global") or strategy
    by_ch = (strategy.get("by_channel") or {}).get(ck) or {}
    merged = dict(glob)
    for k in ("top_reply_style", "top_replies", "avoid_replies"):
        if by_ch.get(k):
            merged[k] = by_ch[k]
    return merged


def pick_reply_style(ch_strat: dict) -> str:
    valid = list(REPLY_STYLE_OPTIONS.keys())
    top = ch_strat.get("top_reply_style")
    if top in REPLY_STYLE_OPTIONS and random.random() < 0.70:
        return top
    pool = [k for k in valid if k != top] or valid
    return random.choice(pool)


def is_valid_human_reply(txt: str) -> bool:
    low = (txt or "").lower()
    if any(tok in low for tok in FORBIDDEN_URL_TOKENS):
        return False
    if any(pat in low for pat in BANNED_AI_REPLY_PATTERNS):
        return False
    return True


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


def ai_write_reply(
    platform: str,
    brand_name: str,
    story_title: str,
    reader_comment: str,
    reply_style: str = "flip_question",
    story_context: str = "",
    top_replies: list | None = None,
    avoid_replies: list | None = None,
) -> str | None:
    if not GEMINI_KEYS:
        print("[AI WARN] No Gemini API keys configured.")
        return None
    style_label, style_rule = REPLY_STYLE_OPTIONS.get(reply_style, REPLY_STYLE_OPTIONS["flip_question"])
    max_len = 130 if reply_style == "short_human" else 220
    sys_prompt = (
        f"You are a calm, sharp social media editor at {brand_name}, an independent American digital newsroom on {platform}.\n"
        "Write a brief, natural reply directly answering a reader's comment under our news post.\n"
        f"REQUIRED REPLY STYLE ({style_label}): {style_rule}\n"
        + (f"Recent replies on this channel that sparked viewer reply-backs (match this natural energy, NEVER copy verbatim): {top_replies[:3]}\n" if top_replies else "")
        + (f"Replies that got ZERO engagement (AVOID this tone): {avoid_replies[:2]}\n" if avoid_replies else "")
        + "STRICT RULES:\n"
        "- 1 to 2 short sentences maximum (<= 175 characters total; <= 110 chars for Short Human).\n"
        "- Sound like a real, thoughtful human journalist—NEVER use AI clichés ('Thanks for sharing!', 'Great point!', 'Interesting perspective!', 'Well said!').\n"
        "- NEVER include URLs, links, domain names, hashtags, or sales pitches.\n"
        "- NEVER argue aggressively or take partisan sides on controversial politics; stay journalistic and curious.\n"
        "- Return ONLY plain text."
    )
    user_txt = f"Our story: {story_title}\n" + (f"Story context: {story_context[:260]}\n" if story_context else "") + f"Reader comment: {reader_comment[:400]}"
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
                if len(txt) > max_len:
                    pos = max(txt[:max_len].rfind("."), txt[:max_len].rfind("?"), txt[:max_len].rfind("!"))
                    if pos >= 14:
                        txt = txt[: pos + 1]
                if 12 <= len(txt) <= max_len and is_valid_human_reply(txt):
                    if txt[-1] not in ".?!":
                        txt += "."
                    return txt
                print(f"[AI WARN] model={model} key#{idx + 1} rejected_output finishReason={fr} len={len(txt)} preview={txt[:60]!r}")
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


def process_facebook(comp_key: str, seen: set[str], mark_seen, dry_run: bool, strategy: dict | None = None) -> int:
    strategy = strategy or {}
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
        pid = str(item.get("post_id") or "").strip()
        comp_id = str(item.get("composite_id") or item.get("object_id") or "").strip()
        read_ids = list(dict.fromkeys(x for x in (comp_id, pid) if x))
        ck = item.get("channel", "mwn")
        if ck not in channels:
            continue
        page_id = str(item.get("page_id") or channels.get(ck, {}).get("page_id", ""))
        brand = channels.get(ck, {}).get("name", "Meridian World News")
        if not read_ids or not page_id:
            continue
        scanned_reels += 1
        ptok = page_tokens.get(page_id, "")
        comments = []
        fetched = False
        if ptok:
            for obj_id in read_ids:
                try:
                    q = urllib.parse.urlencode({
                        "fields": "id,from,message,created_time,comments.limit(10){from}",
                        "limit": "50",
                        "access_token": ptok,
                    })
                    g_res = http_json(f"https://graph.facebook.com/v21.0/{obj_id}/comments?{q}")
                    comments = g_res.get("data", [])
                    fetched = True
                    break
                except Exception as ge:
                    print(f"[FB GRAPH READ WARN] {brand} id={obj_id}: {str(ge)[:140]}")
        if not fetched:
            for obj_id in read_ids:
                try:
                    res = mcp_exec(comp_key, "FACEBOOK_GET_COMMENTS", {"object_id": obj_id})
                    res0 = (res.get("data", {}).get("results") or [{}])[0]
                    resp = res0.get("response") or {}
                    if resp.get("successful") is True:
                        comments = (resp.get("data") or {}).get("data", [])
                        fetched = True
                        break
                    if scanned_reels == 1:
                        err_msg = str(resp.get("error") or res.get("error") or "")[:180]
                        print(f"[FB MCP READ INFO] first_reel={obj_id} successful={resp.get('successful')} error={err_msg}")
                except Exception as ce:
                    print(f"[FB MCP READ WARN] {brand} id={obj_id}: {str(ce)[:140]}")
        if not fetched:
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
                "channel": ck,
                "post_id": pid,
                "page_id": page_id,
                "brand": brand,
                "title": item.get("title", ""),
                "story_context": item.get("hook_narration") or item.get("hook") or "",
                "msg": msg,
            })

    eff_prob = adaptive_reply_prob(len(candidates))
    print(f"[FB SCAN] scanned_reels={scanned_reels} eligible_comments={len(candidates)} reply_rate={int(eff_prob * 100)}%")

    replied_cnt = 0
    for cand in candidates:
        if replied_cnt >= MAX_REPLIES_PER_RUN:
            break
        cid = cand["cid"]
        ck = cand["channel"]
        pid = cand["post_id"]
        brand = cand["brand"]
        page_id = cand["page_id"]
        msg = cand["msg"]
        if random.random() > eff_prob:
            print(f"[FB SKIP {int(eff_prob * 100)}%] {brand}: {msg[:60]}")
            mark_seen(cid)
            continue
        ch_strat = get_channel_reply_strategy(strategy, ck)
        r_style = pick_reply_style(ch_strat)
        reply_txt = ai_write_reply(
            "Facebook", brand, cand["title"], msg,
            reply_style=r_style,
            story_context=cand.get("story_context", ""),
            top_replies=ch_strat.get("top_replies"),
            avoid_replies=ch_strat.get("avoid_replies"),
        )
        if not reply_txt:
            print(f"[FB AI SKIP] {brand}: {msg[:60]}")
            continue
        print(f"[FB REPLY:{r_style}] {brand} -> {reply_txt}")
        ok = dry_run
        reply_id = ""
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
                    reply_id = str(gres.get("id") or "")
                    ok = bool(reply_id)
                    print(f"[FB NESTED REPLY SENT] {brand} cid={cid} -> ok={ok} reply_id={reply_id}")
                except Exception as ge:
                    print(f"[FB GRAPH REPLY WARN] {brand} cid={cid}: {str(ge)[:140]}")
            if not ok:
                bare_cid = cid.split("_")[-1] if "_" in cid else cid
                r_res = mcp_exec(comp_key, "FACEBOOK_CREATE_COMMENT", {"object_id": bare_cid, "message": reply_txt})
                ok = is_composio_success(r_res)
                try:
                    reply_id = str((r_res.get("data", {}).get("results") or [{}])[0].get("response", {}).get("data", {}).get("id") or "")
                except Exception:
                    reply_id = ""
                print(f"[FB FALLBACK NESTED REPLY] {brand} bare_cid={bare_cid} -> ok={ok} reply_id={reply_id}")
        if ok:
            mark_seen(cid, {
                "platform": "facebook",
                "channel": ck,
                "page_id": page_id,
                "post_id": pid,
                "reply_style": r_style,
                "reply_text": reply_txt,
                "reply_id": reply_id,
            })
            replied_cnt += 1
    return replied_cnt


def process_bluesky(handle: str, app_pw: str, seen: set[str], mark_seen, dry_run: bool, strategy: dict | None = None) -> int:
    strategy = strategy or {}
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
        ch_strat = get_channel_reply_strategy(strategy, "bluesky")
        r_style = pick_reply_style(ch_strat)
        reply_txt = ai_write_reply(
            "Bluesky", "Meridian World News", "MWN News Story", msg,
            reply_style=r_style,
            top_replies=ch_strat.get("top_replies"),
            avoid_replies=ch_strat.get("avoid_replies"),
        )
        if not reply_txt:
            print(f"[BSKY AI SKIP] {msg[:60]}")
            continue
        print(f"[BSKY REPLY:{r_style}] -> {reply_txt}")
        reply_id = ""
        if not dry_run:
            time.sleep(random.randint(8, 30))
            root_ref = (rec.get("reply") or {}).get("root") or {"uri": uri, "cid": cid}
            parent_ref = {"uri": uri, "cid": cid}
            bsky_res = http_json(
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
            reply_id = str((bsky_res or {}).get("uri") or "")
        mark_seen(uri, {
            "platform": "bluesky",
            "channel": "bluesky",
            "post_id": str((rec.get("reply") or {}).get("root", {}).get("uri") or ""),
            "reply_style": r_style,
            "reply_text": reply_txt,
            "reply_id": reply_id,
        })
        replied_cnt += 1
    return replied_cnt


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    print(f"[AUTO-REPLY] Loaded Gemini keys: {len(GEMINI_KEYS)}, models: {GEMINI_MODELS}")

    state_path = Path("data/replied_comments.json")
    seen_list = json.loads(state_path.read_text(encoding="utf-8")) if state_path.exists() else []
    seen = {
        (item if isinstance(item, str) else str(item.get("comment_id") or ""))
        for item in seen_list
        if (item if isinstance(item, str) else item.get("comment_id"))
    }
    dirty = [False]

    def mark_seen(item_id: str, meta: dict | None = None):
        if item_id and item_id not in seen:
            seen.add(item_id)
            if meta:
                seen_list.append({
                    "comment_id": item_id,
                    "platform": meta.get("platform", "facebook"),
                    "channel": meta.get("channel", ""),
                    "page_id": meta.get("page_id", ""),
                    "post_id": meta.get("post_id", ""),
                    "reply_style": meta.get("reply_style", ""),
                    "reply_text": meta.get("reply_text", ""),
                    "reply_id": meta.get("reply_id", ""),
                    "replied_at": datetime.now(timezone.utc).isoformat(),
                })
            else:
                seen_list.append(item_id)
            dirty[0] = True

    strategy = load_winning_strategy()
    total = 0
    comp_key = os.environ.get("COMPOSIO_API_KEY", "").strip()
    if comp_key:
        total += process_facebook(comp_key, seen, mark_seen, args.dry_run, strategy)

    b_handle = os.environ.get("BSKY_HANDLE", "").strip()
    b_pw = os.environ.get("BSKY_APP_PASSWORD", "").strip()
    if b_handle and b_pw:
        total += process_bluesky(b_handle, b_pw, seen, mark_seen, args.dry_run, strategy)

    if not args.dry_run and dirty[0]:
        try:
            from cleanup_storage import prune_id_list
            seen_list = prune_id_list(seen_list, max_items=1000)
        except Exception:
            seen_list = seen_list[-1000:]
        state_path.parent.mkdir(parents=True, exist_ok=True)
        state_path.write_text(json.dumps(seen_list, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"[AUTO-REPLY] Finished. Sent {total} natural newsroom replies.")


if __name__ == "__main__":
    main()
