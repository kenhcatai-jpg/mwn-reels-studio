#!/usr/bin/env python3
"""
Selective Human-Like Newsroom Auto-Reply Engine for MWN (3 Active Facebook Fanpages + Bluesky + Instagram @mwnwire).
- Scans real reader comments directly on each Reel's video ID (post_id) across active Fanpages
  using each Page's own live Graph API token (with Composio fallback).
- Sends TRUE nested replies directly under each reader's comment using each Page's own live Graph API token
  (fetched in memory from FACEBOOK_LIST_MANAGED_PAGES) so every reply appears under the exact Author Page.
- Scans recent Instagram Reels on @mwnwire via Composio, filters spam/emoji-only/own comments,
  and replies selectively (capped at 4/day) with zero URLs in comments.
- Adaptive selective reply rate: 100% when comment volume is small (<=3), 55-75% for 4-8, 25-45% for >8.
- Generates calm, concise 1-2 sentence U.S. newsroom replies via gemini-3.8-flash (fallback 3.6-flash / 3.5-flash-lite).
"""
import argparse
import json
import os
import random
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

from composio_auth import load_all_posted_reels, resolve_composio_key, resolve_live_page_id
try:
    from ops_rules import get_comment_paused_account_groups, get_paused_account_groups, is_fb_disabled, load_ops_rules
except Exception as _ops_exc:
    print(f"[OPS_RULES ERROR] Failed to import ops_rules ({_ops_exc}); failing closed on acc1.")

    def get_comment_paused_account_groups(*args, **kwargs):
        return {"acc1"}

    def get_paused_account_groups(*args, **kwargs):
        return {"acc1"}

    def is_fb_disabled(*args, **kwargs):
        return True

    def load_ops_rules(*args, **kwargs):
        return {}

OPS_RULES = load_ops_rules()
REPLY_VOICE_DIRECTIVE = str((OPS_RULES.get("gemini_prompt_directives") or {}).get("reply_voice") or "").strip()
FLAGSHIP_CHANNEL = str((OPS_RULES.get("brand_hygiene") or {}).get("flagship_channel") or "").strip().lower()
FLAGSHIP_CHANNELS = ({FLAGSHIP_CHANNEL} if FLAGSHIP_CHANNEL else set()) | {
    str(c).strip().lower()
    for c in ((OPS_RULES.get("brand_hygiene") or {}).get("flagship_channels") or [])
    if str(c).strip()
}
SATELLITE_FORBIDDEN_TERMS = tuple(
    str(t).strip()
    for t in ((OPS_RULES.get("brand_hygiene") or {}).get("satellite_forbidden_terms") or [])
    if str(t).strip()
)

UA = "Mozilla/5.0 (compatible; Google-Agent; +https://developers.google.com/crawling/docs/crawlers-fetchers/google-agent)"
COMP_URL = "https://connect.composio.dev/mcp"
BSKY_PDS = "https://bsky.social/xrpc"
GEMINI_KEYS = list(dict.fromkeys(k.strip() for k in (os.environ.get("GEMINI_API_KEYS", "") or os.environ.get("GEMINI_API_KEY", "")).split(",") if k.strip()))
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-3.8-flash")
GEMINI_MODELS = list(dict.fromkeys([GEMINI_MODEL, "gemini-3.8-flash", "gemini-3.6-flash", "gemini-3.5-flash-lite"]))
KEY_IDX = {m: 0 for m in GEMINI_MODELS}


def _apply_gemini_gen_cfg(gen_cfg: dict, model: str) -> dict:
    """Tune thinkingConfig and sampling params for Gemini 4 / 3.8 / 3.6 / 3.5-lite."""
    if model.startswith("gemini-4-") or "3.8" in model:
        gen_cfg["thinkingConfig"] = {"thinkingLevel": "LOW"}
        if model.startswith("gemini-4-"):
            gen_cfg.pop("temperature", None)
    elif "3.6" in model or "3.5-flash-lite" in model:
        gen_cfg["thinkingConfig"] = {"thinkingLevel": "MINIMAL"}
    return gen_cfg

OWN_PAGE_IDS = (
    {str(v.get("page_id", "")) for v in json.loads(Path("channels.json").read_text(encoding="utf-8")).values() if v.get("page_id")}
    if Path("channels.json").exists()
    else {"1509029975620907", "1590059920848200", "1579920025201191"}
)
MAX_REPLIES_PER_RUN = 6

REPLY_STYLE_OPTIONS = {
    "short_human": (
        "Short Human",
        "Write ONE ultra-short, natural declarative sentence (<= 110 characters) like a real American newsroom editor typing a quick reaction—casual, sharp, zero filler, NO question mark.",
    ),
    "fact_nudge": (
        "Fact Nudge",
        "Add ONE small concrete detail, number, or context from the story (never invent facts) in 1-2 plain declarative sentences. NO question mark. You may occasionally note the full report is in the first comment, NEVER any URL, link, or domain name.",
    ),
    "two_sides": (
        "Two Sides",
        "Briefly note the core tension or the other side of the story in 1-2 calm, neutral declarative sentences—just a crisp editorial observation, NO question mark and do NOT ask which side they lean toward.",
    ),
    "flip_question": (
        "Flip Question",
        "React briefly and naturally, then ask ONE casual, specific follow-up question—NEVER use 'Do you think', 'Do you believe', 'What's your take', or the robotic '[Validation]. Do you think [X]?' formula.",
    ),
}

QUESTION_REPLY_STYLES = {"flip_question"}
STATEMENT_REPLY_STYLES = ("short_human", "fact_nudge", "two_sides")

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
    "do you think",
    "do you believe",
    "do you view this",
    "do you feel",
    "does knowing",
    "what are your thoughts",
    "what's your take",
    "whats your take",
    "curious to hear your thoughts",
    "let us know what you think",
    "point of contention",
    "skepticism is common",
    "bold prediction",
    "major shift in how",
    "web of influence",
    "it truly is",
    "common concern",
    "food for thought",
    "time will tell",
    "remains to be seen",
)

FORBIDDEN_URL_TOKENS = ("http://", "https://", "www.", "mwnwire.live", "elesurvivor.com")

TARGET_IG_USERNAME = "mwnwire"
TARGET_IG_USER_ID = "29548820724745424"
IG_MAX_REELS_SCAN = 10
IG_MAX_REPLIES_PER_DAY = 8
IG_MAX_REPLIES_PER_RUN = 3
IG_URL_DOMAIN_RE = re.compile(
    r"(https?://|www\.|\b[a-z0-9-]+\.(?:com|net|org|live|io|gov|edu|co|us|me|ly)\b)",
    re.IGNORECASE,
)
IG_SPAM_KEYWORDS = (
    "whatsapp", "telegram", "crypto", "forex", "invest now", "dm me", "dm for",
    "check my bio", "link in bio", "follow me", "follow back", "f4f", "l4l",
    "promo", "promote", "collab", "make money", "cashapp", "venmo", "onlyfans",
    "click my profile", "burn in hell", "kill yourself", "aatankwadi", "saale",
)
IG_REPLY_STYLE_OPTIONS = {
    "short_human": (
        "Short Human",
        "Write ONE ultra-short, natural declarative sentence (<= 120 characters) like a real American newsroom editor typing a quick reaction—casual, sharp, zero filler, NO question mark.",
    ),
    "fact_nudge": (
        "Fact Nudge",
        "Add ONE small concrete detail, number, or context from the story (never invent facts) in 1-2 plain declarative sentences. NO question mark. NEVER include any URL, link, or domain name.",
    ),
    "two_sides": (
        "Two Sides",
        "Briefly note the core tension or the other side of the story in 1-2 calm, neutral declarative sentences—just a crisp editorial observation, NO question mark and do NOT ask which side they lean toward.",
    ),
    "flip_question": (
        "Flip Question",
        "React briefly and naturally, then ask ONE casual, specific follow-up question—NEVER use 'Do you think', 'Do you believe', 'What's your take', or the robotic '[Validation]. Do you think [X]?' formula.",
    ),
}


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


def extract_recent_reply_history(seen_list: list | None, platform: str, channel: str = "", limit: int = 6) -> tuple[list[str], list[str]]:
    texts: list[str] = []
    styles: list[str] = []
    if not seen_list:
        return texts, styles
    for item in seen_list:
        if not isinstance(item, dict):
            continue
        if str(item.get("platform") or "").lower() != platform.lower():
            continue
        if channel and str(item.get("channel") or "").lower() != channel.lower():
            continue
        txt = str(item.get("reply_text") or "").strip()
        if txt:
            texts.append(txt)
        st = str(item.get("reply_style") or "").strip()
        if st:
            styles.append(st)
    return texts[-limit:], styles[-limit:]


def pick_reply_style(
    ch_strat: dict,
    recent_replies: list[str] | None = None,
    recent_styles: list[str] | None = None,
) -> str:
    recent_texts = [str(r or "") for r in (recent_replies or [])[-2:]]
    recent_had_question = any("?" in r for r in recent_texts)
    last_style = (recent_styles or [""])[-1] if recent_styles else ""

    if not recent_had_question and random.random() < 0.18:
        return "flip_question"

    top = ch_strat.get("top_reply_style")
    non_repeating = [k for k in STATEMENT_REPLY_STYLES if k != last_style] or list(STATEMENT_REPLY_STYLES)
    if top in STATEMENT_REPLY_STYLES and top != last_style and random.random() < 0.55:
        return top
    return random.choice(non_repeating)


def is_valid_human_reply(txt: str, channel_key: str = "", reply_style: str = "") -> bool:
    raw = txt or ""
    low = raw.lower()
    if raw.count("?") > 1:
        return False
    if reply_style and reply_style not in QUESTION_REPLY_STYLES and "?" in raw:
        return False
    if any(tok in low for tok in FORBIDDEN_URL_TOKENS):
        return False
    if any(pat in low for pat in BANNED_AI_REPLY_PATTERNS):
        return False
    if channel_key and channel_key.lower() not in FLAGSHIP_CHANNELS:
        for term in SATELLITE_FORBIDDEN_TERMS:
            if re.search(rf"(?<![a-z0-9]){re.escape(term)}(?![a-z0-9])", raw, re.IGNORECASE):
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
    with urllib.request.urlopen(req, timeout=60) as r:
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
    reply_style: str = "short_human",
    story_context: str = "",
    top_replies: list | None = None,
    avoid_replies: list | None = None,
    channel_key: str = "",
) -> str | None:
    if not GEMINI_KEYS:
        print("[AI WARN] No Gemini API keys configured.")
        return None
    style_label, style_rule = REPLY_STYLE_OPTIONS.get(reply_style, REPLY_STYLE_OPTIONS["short_human"])
    max_len = 130 if reply_style == "short_human" else 220
    effective_top_replies = (
        [r for r in (top_replies or []) if "?" not in str(r)]
        if reply_style not in QUESTION_REPLY_STYLES
        else (top_replies or [])
    )
    style_enforcement = (
        "- STATEMENT ONLY: Do NOT ask any question and do NOT include '?' anywhere. End with a period.\n"
        if reply_style not in QUESTION_REPLY_STYLES
        else "- Keep any question casual, natural, and specific—NEVER use 'Do you think...?', 'Do you believe...?', 'What's your take?', or '[Generic validation]. Do you think [X]?'.\n"
    )
    hygiene_rule = (
        f"- BRAND HYGIENE: Strictly match {brand_name}'s identity; NEVER mention any of these forbidden terms: {', '.join(SATELLITE_FORBIDDEN_TERMS)}.\n"
        if (channel_key and channel_key.lower() != FLAGSHIP_CHANNEL and SATELLITE_FORBIDDEN_TERMS)
        else ""
    )
    persona_line = (
        f"You are a concise, friendly creator at {brand_name}, a 60-second U.S. politics, tech, and economy paper-explainer channel on {platform}.\n"
        if channel_key and channel_key.lower() == "fw"
        else f"You are a calm, sharp social media editor at {brand_name}, an independent American digital newsroom on {platform}.\n"
    )
    sys_prompt = (
        persona_line
        + (f"Reply Voice Directive: {REPLY_VOICE_DIRECTIVE}\n" if REPLY_VOICE_DIRECTIVE else "")
        + "Write a brief, natural reply directly answering a reader's comment under our news post.\n"
        + f"REQUIRED REPLY STYLE ({style_label}): {style_rule}\n"
        + (f"Recent replies on this channel that sparked viewer reply-backs (match this natural energy, NEVER copy verbatim): {effective_top_replies[:3]}\n" if effective_top_replies else "")
        + (f"Replies that got ZERO engagement (AVOID this tone): {avoid_replies[:2]}\n" if avoid_replies else "")
        + "STRICT RULES:\n"
        + hygiene_rule
        + style_enforcement
        + "- Vary your openings and cadence like a real human—do NOT follow a '[Generic acknowledgment]. [Formal question?]' template; jump straight into the point, fact, or quick reaction.\n"
        + "- 1 to 2 short sentences maximum (<= 175 characters total; <= 110 chars for Short Human).\n"
        "- Sound like a real, thoughtful human journalist—NEVER use AI clichés ('Thanks for sharing!', 'Great point!', 'Interesting perspective!', 'Well said!').\n"
        "- NEVER include URLs, links, domain names, hashtags, or sales pitches.\n"
        "- NEVER argue aggressively or take partisan sides on controversial politics; stay journalistic and curious.\n"
        "- Return ONLY plain text."
    )
    user_txt = f"Our story: {story_title}\n" + (f"Story context: {story_context[:260]}\n" if story_context else "") + f"Reader comment: {reader_comment[:400]}"
    for model in GEMINI_MODELS:
        gen_cfg = _apply_gemini_gen_cfg({"temperature": 0.82, "maxOutputTokens": 1024}, model)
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
                if 12 <= len(txt) <= max_len and is_valid_human_reply(txt, channel_key=channel_key, reply_style=reply_style):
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
                if isinstance(e, (TimeoutError, urllib.error.URLError)):
                    break
                continue
    return None


def adaptive_reply_prob(candidate_count: int) -> float:
    if candidate_count <= 3:
        return 1.0
    if candidate_count <= 8:
        return random.uniform(0.55, 0.75)
    return random.uniform(0.25, 0.45)


def process_facebook(comp_key: str, seen: set[str], mark_seen, dry_run: bool, strategy: dict | None = None, seen_list: list | None = None) -> int:
    if is_fb_disabled():
        print("[AUTO-REPLY] Facebook disabled in ops_rules.json — skipping process_facebook.")
        return 0
    strategy = strategy or {}
    channels_path = Path("channels.json")
    if not channels_path.exists():
        return 0
    posted = load_all_posted_reels(Path("data"))
    if not posted:
        return 0
    channels = json.loads(channels_path.read_text(encoding="utf-8"))

    paused_groups = get_comment_paused_account_groups()
    if paused_groups:
        print(f"[AUTO-REPLY] Skipping paused clusters: {sorted(paused_groups)}")

    # Fetch live per-Page access tokens separately per Composio key (cluster isolation)
    page_tokens = {}
    unique_keys = []
    for ch_cfg in channels.values():
        if ch_cfg.get("enabled", True) is False:
            continue
        ch_grp = str(ch_cfg.get("account_group") or "acc1").strip().lower()
        if ch_grp in paused_groups:
            continue
        k = resolve_composio_key(ch_cfg)
        if k and k not in unique_keys:
            unique_keys.append(k)
    for use_key in unique_keys:
        try:
            after_cursor = None
            for _ in range(10):
                args_mp = {"fields": "id,access_token", "limit": 100}
                if after_cursor:
                    args_mp["after"] = after_cursor
                resp_data = {}
                for attempt in range(1, 4):
                    mp = mcp_exec(use_key, "FACEBOOK_LIST_MANAGED_PAGES", args_mp)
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
            print(f"[AUTO-REPLY WARN] could not fetch page tokens: {str(e)[:200]}")

    active_channels = {
        k: v for k, v in channels.items()
        if v.get("enabled", True) is not False
        and str(v.get("account_group") or "acc1").strip().lower() not in paused_groups
    }
    matched_channels = sum(1 for v in active_channels.values() if str(v.get("page_id", "")) in page_tokens)
    print(f"[AUTO-REPLY] Matched page tokens: {matched_channels}/{len(active_channels)}")

    scanned_reels = 0
    candidates = []
    page_id_cache: dict = {}
    active_posted = [
        item for item in posted
        if str(item.get("channel") or "mwn") in active_channels
    ]
    for item in active_posted[-80:]:
        pid = str(item.get("post_id") or "").strip()
        comp_id = str(item.get("composite_id") or item.get("object_id") or "").strip()
        read_ids = list(dict.fromkeys(x for x in (comp_id, pid) if x))
        ck = item.get("channel", "mwn")
        if ck not in channels or channels[ck].get("enabled", True) is False:
            continue
        ch_cfg = channels.get(ck, {})
        ch_grp = str(ch_cfg.get("account_group") or "acc1").strip().lower()
        if ch_grp in paused_groups:
            continue
        ch_comp_key = resolve_composio_key(ch_cfg)
        if not ch_comp_key:
            continue
        page_id = str(item.get("page_id") or resolve_live_page_id(ch_comp_key, ch_cfg, page_id_cache))
        brand = ch_cfg.get("name", "Meridian World News")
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
                    res = mcp_exec(ch_comp_key, "FACEBOOK_GET_COMMENTS", {"object_id": obj_id})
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
    ch_recent_cache: dict[str, tuple[list[str], list[str]]] = {}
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
        if ck not in ch_recent_cache:
            ch_recent_cache[ck] = extract_recent_reply_history(seen_list, "facebook", channel=ck)
        recent_texts, recent_styles = ch_recent_cache[ck]
        ch_strat = get_channel_reply_strategy(strategy, ck)
        r_style = pick_reply_style(ch_strat, recent_replies=recent_texts, recent_styles=recent_styles)
        reply_txt = ai_write_reply(
            "Facebook", brand, cand["title"], msg,
            reply_style=r_style,
            story_context=cand.get("story_context", ""),
            top_replies=ch_strat.get("top_replies"),
            avoid_replies=ch_strat.get("avoid_replies"),
            channel_key=ck,
        )
        if not reply_txt:
            print(f"[FB AI SKIP] {brand}: {msg[:60]}")
            continue
        recent_texts.append(reply_txt)
        recent_styles.append(r_style)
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
                ch_key = resolve_composio_key(channels.get(ck, {}))
                if not ch_key:
                    continue
                try:
                    r_res = mcp_exec(ch_key, "FACEBOOK_CREATE_COMMENT", {"object_id": bare_cid, "message": reply_txt})
                    ok = is_composio_success(r_res)
                    try:
                        reply_id = str((r_res.get("data", {}).get("results") or [{}])[0].get("response", {}).get("data", {}).get("id") or "")
                    except Exception:
                        reply_id = ""
                    print(f"[FB FALLBACK NESTED REPLY] {brand} bare_cid={bare_cid} -> ok={ok} reply_id={reply_id}")
                except Exception as ce:
                    ok = False
                    reply_id = ""
                    print(f"[FB FALLBACK NESTED REPLY WARN] {brand} bare_cid={bare_cid}: {str(ce)[:140]}")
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


def process_bluesky(handle: str, app_pw: str, seen: set[str], mark_seen, dry_run: bool, strategy: dict | None = None, seen_list: list | None = None) -> int:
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
    recent_texts, recent_styles = extract_recent_reply_history(seen_list, "bluesky", channel="bluesky")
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
        r_style = pick_reply_style(ch_strat, recent_replies=recent_texts, recent_styles=recent_styles)
        reply_txt = ai_write_reply(
            "Bluesky", "Meridian World News", "MWN News Story", msg,
            reply_style=r_style,
            top_replies=ch_strat.get("top_replies"),
            avoid_replies=ch_strat.get("avoid_replies"),
        )
        if not reply_txt:
            print(f"[BSKY AI SKIP] {msg[:60]}")
            continue
        recent_texts.append(reply_txt)
        recent_styles.append(r_style)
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


def mcp_call_raw(comp_key: str, tool_name: str, arguments: dict, timeout: int = 60) -> dict:
    payload = json.dumps({
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": tool_name, "arguments": arguments},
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
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read().decode("utf-8", errors="ignore")
    for line in raw.splitlines():
        if line.startswith("data: "):
            return json.loads(line[6:])
    try:
        return json.loads(raw)
    except Exception:
        return {"raw": raw}


def unwrap_mcp_text(resp: dict) -> dict:
    if not isinstance(resp, dict):
        return {}
    try:
        txt = resp.get("result", {}).get("content", [{}])[0].get("text")
        if isinstance(txt, str) and txt.strip():
            return json.loads(txt)
    except Exception:
        pass
    return resp


def mcp_exec_account(comp_key: str, tool_slug: str, arguments: dict, account: str = "", timeout: int = 60) -> dict:
    item = {"tool_slug": tool_slug, "arguments": arguments}
    if account:
        item["account"] = account
    return mcp_call_raw(
        comp_key,
        "COMPOSIO_MULTI_EXECUTE_TOOL",
        {"sync_response_to_workbench": False, "tools": [item]},
        timeout=timeout,
    )


def extract_composio_result(resp: dict) -> tuple[bool, dict, str]:
    inner = unwrap_mcp_text(resp)
    results = inner.get("data", {}).get("results") or []
    first = results[0] if results else {}
    tool_resp = first.get("response") or {}
    ok = bool(
        tool_resp.get("successful") is True
        or (first.get("successful") is True and not first.get("error"))
        or (inner.get("successful") is True and not inner.get("error") and tool_resp.get("data"))
    )
    err = (
        tool_resp.get("error")
        or first.get("error")
        or inner.get("error")
        or json.dumps(inner)[:400]
    )
    return ok, (tool_resp.get("data") or {}), str(err)


def is_ig_missing_object_error(msg: str) -> bool:
    low = (msg or "").lower()
    return (
        "does not exist" in low
        or '"error_subcode":33' in low
        or '"error_subcode": 33' in low
        or "subcode 33" in low
    )


def is_ig_permission_error(msg: str) -> bool:
    if is_ig_missing_object_error(msg):
        return False
    low = (msg or "").lower()
    return any(
        k in low
        for k in (
            "instagram_manage_comments",
            "permission",
            "(#10)",
            "(#200)",
            "code 10",
            "code 200",
            "oauth",
            "missing scope",
            "not authorized",
            "403",
        )
    )


def resolve_instagram_account(comp_key: str) -> tuple[str, str, str]:
    resp = mcp_call_raw(
        comp_key,
        "COMPOSIO_MANAGE_CONNECTIONS",
        {"toolkits": [{"name": "instagram", "action": "list"}]},
    )
    inner = unwrap_mcp_text(resp)
    accounts = (
        inner.get("data", {})
        .get("results", {})
        .get("instagram", {})
        .get("accounts", [])
    )
    active = [a for a in accounts if isinstance(a, dict) and str(a.get("status", "")).lower() == "active"]
    if not active:
        raise RuntimeError(f"No active Instagram connection in Composio: {json.dumps(inner)[:300]}")

    chosen = None
    for acc in active:
        u = acc.get("user_info") or {}
        if (
            (u.get("username") or "").lower() == TARGET_IG_USERNAME.lower()
            or str(u.get("id") or "") == TARGET_IG_USER_ID
        ):
            chosen = acc
            break
    if not chosen:
        chosen = next((a for a in active if a.get("is_default")), active[0])

    account_id = str(chosen["id"])
    uinfo = chosen.get("user_info") or {}
    ig_user_id = str(uinfo.get("id") or TARGET_IG_USER_ID)
    username = str(uinfo.get("username") or TARGET_IG_USERNAME)

    info_resp = mcp_exec_account(comp_key, "INSTAGRAM_GET_USER_INFO", {"ig_user_id": "me"}, account=account_id)
    ok, data, err = extract_composio_result(info_resp)
    if ok and isinstance(data, dict):
        ig_user_id = str(data.get("id") or data.get("user_id") or ig_user_id)
        username = str(data.get("username") or username)
    else:
        print(f"[IG WARN] INSTAGRAM_GET_USER_INFO fallback to connection metadata ({err[:140]})")

    return account_id, ig_user_id, username


def is_worthy_ig_comment(text: str) -> bool:
    t = (text or "").strip()
    if not t:
        return False
    low = t.lower()
    if IG_URL_DOMAIN_RE.search(low):
        return False
    if any(w in low for w in IG_SPAM_KEYWORDS):
        return False
    # Strip @mentions and non-alphanumeric characters to reject 1-2 emoji-only or tag-only comments
    no_mentions = re.sub(r"@[a-zA-Z0-9._]+", " ", t)
    words = re.findall(r"[a-zA-Z0-9']+", no_mentions)
    alnum_len = sum(len(w) for w in words)
    if alnum_len < 8:
        return False
    if len(words) < 2 and not (len(words) == 1 and len(words[0]) >= 10 and "?" in no_mentions):
        return False
    return True


def is_valid_ig_reply(txt: str, reply_style: str = "") -> bool:
    if not txt or len(txt) < 12 or len(txt) > 280:
        return False
    if txt.isupper():
        return False
    if IG_URL_DOMAIN_RE.search(txt):
        return False
    return is_valid_human_reply(txt, reply_style=reply_style)


def count_ig_replies_today(seen_list: list) -> int:
    today_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    cnt = 0
    for item in seen_list:
        if not isinstance(item, dict):
            continue
        cid = str(item.get("comment_id") or "")
        if item.get("platform") != "instagram" and not cid.startswith("ig:"):
            continue
        replied_at = str(item.get("replied_at") or "")
        if replied_at.startswith(today_utc):
            cnt += 1
    return cnt


def ai_write_ig_reply(
    story_title: str,
    reader_comment: str,
    reply_style: str = "short_human",
    story_context: str = "",
    top_replies: list | None = None,
    avoid_replies: list | None = None,
) -> str | None:
    if not GEMINI_KEYS:
        print("[AI WARN] No Gemini API keys configured.")
        return None
    style_label, style_rule = IG_REPLY_STYLE_OPTIONS.get(reply_style, IG_REPLY_STYLE_OPTIONS["short_human"])
    max_len = 120 if reply_style == "short_human" else 200
    effective_top_replies = (
        [r for r in (top_replies or []) if "?" not in str(r)]
        if reply_style not in QUESTION_REPLY_STYLES
        else (top_replies or [])
    )
    style_enforcement = (
        "- STATEMENT ONLY: Do NOT ask any question and do NOT include '?' anywhere. End with a period.\n"
        if reply_style not in QUESTION_REPLY_STYLES
        else "- Keep any question casual, natural, and specific—NEVER use 'Do you think...?', 'Do you believe...?', 'What's your take?', or '[Generic validation]. Do you think [X]?'.\n"
    )
    sys_prompt = (
        "You are a calm, sharp American newsroom editor at Meridian World News (@mwnwire) on Instagram.\n"
        + (f"Reply Voice Directive: {REPLY_VOICE_DIRECTIVE}\n" if REPLY_VOICE_DIRECTIVE else "")
        + "Write a brief, natural reply directly answering a reader's comment under our Instagram Reel.\n"
        + f"REQUIRED REPLY STYLE ({style_label}): {style_rule}\n"
        + (f"Recent Instagram replies that sparked viewer reply-backs/likes (match this natural energy, NEVER copy verbatim): {effective_top_replies[:3]}\n" if effective_top_replies else "")
        + (f"Instagram replies that got ZERO engagement (AVOID this tone): {avoid_replies[:2]}\n" if avoid_replies else "")
        + "STRICT RULES:\n"
        + style_enforcement
        + "- Vary your openings and cadence like a real human—do NOT follow a '[Generic acknowledgment]. [Formal question?]' template; jump straight into the point, fact, or quick reaction.\n"
        + "- 1 to 2 short English sentences maximum (<= 200 characters total; <= 120 chars for Short Human).\n"
        "- Directly address the reader's question or point.\n"
        "- Sound like a real human journalist—NEVER use AI clichés ('Thanks for sharing!', 'Great point!', 'Interesting perspective!', 'Well said!').\n"
        "- ABSOLUTELY NEVER include any URL, link, domain name, hashtag, or all-caps text.\n"
        "- ONLY if the reader explicitly asks where to read more, asks for the full story, source, link, or tracker, gently end with: \"Full report and live 50-state tracker are in our bio link.\" Otherwise do NOT mention the bio link.\n"
        "- Return ONLY plain text."
    )
    user_txt = (
        f"Our Reel: {story_title or 'MWN U.S. News Update'}\n"
        + (f"Context: {story_context[:240]}\n" if story_context else "")
        + f"Reader comment: {reader_comment[:400]}"
    )
    for model in GEMINI_MODELS:
        gen_cfg = _apply_gemini_gen_cfg({"temperature": 0.82, "maxOutputTokens": 1024}, model)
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
                parts = cand.get("content", {}).get("parts") or []
                txt = " ".join(
                    p.get("text", "").strip() for p in parts if not p.get("thought") and p.get("text")
                ).strip().strip('"').strip()
                txt = " ".join(txt.split())
                if len(txt) > max_len:
                    pos = max(txt[:max_len].rfind("."), txt[:max_len].rfind("?"), txt[:max_len].rfind("!"))
                    if pos >= 14:
                        txt = txt[: pos + 1]
                if txt and txt[-1] not in ".?!":
                    txt += "."
                if is_valid_ig_reply(txt, reply_style=reply_style):
                    return txt
                print(f"[IG AI WARN] model={model} key#{idx + 1} rejected_output len={len(txt)} preview={txt[:60]!r}")
            except urllib.error.HTTPError as e:
                body = e.read().decode("utf-8", errors="ignore")[:180].replace("\n", " ")
                print(f"[IG AI WARN] model={model} key#{idx + 1} HTTP {e.code}: {body}")
                if e.code in (429, 403, 400, 404, 500, 503):
                    KEY_IDX[model] = idx + 1
                    continue
            except Exception as e:
                print(f"[IG AI WARN] model={model} key#{idx + 1} exc={e}")
                continue
    return None


def process_instagram(comp_key: str, seen: set[str], seen_list: list, mark_seen, dry_run: bool, strategy: dict | None = None) -> int:
    strategy = strategy or {}
    try:
        used_today = count_ig_replies_today(seen_list)
        remaining_today = max(0, IG_MAX_REPLIES_PER_DAY - used_today)
        if remaining_today <= 0 and not dry_run:
            print(f"[IG] Daily reply cap reached ({used_today}/{IG_MAX_REPLIES_PER_DAY}). Skipping.")
            return 0

        account_id, ig_user_id, own_username = resolve_instagram_account(comp_key)
        print(f"[IG] Connected @{own_username} (account={account_id}, ig_user_id={ig_user_id}, today={used_today}/{IG_MAX_REPLIES_PER_DAY})")

        # Build up to IG_MAX_REELS_SCAN (10) recent Reels from data/ig_posted.json + live IG media endpoint
        reels: list[dict] = []
        seen_media_ids: set[str] = set()
        ig_posted_path = Path("data/ig_posted.json")
        if ig_posted_path.exists():
            try:
                ig_posted = json.loads(ig_posted_path.read_text(encoding="utf-8-sig"))
                for item in reversed(ig_posted):
                    mid = str(item.get("ig_media_id") or "").strip()
                    if mid and mid not in seen_media_ids:
                        seen_media_ids.add(mid)
                        reels.append({
                            "id": mid,
                            "title": item.get("title") or "",
                            "caption": item.get("caption") or "",
                        })
                        if len(reels) >= IG_MAX_REELS_SCAN:
                            break
            except Exception as e:
                print(f"[IG WARN] Could not read data/ig_posted.json: {str(e)[:120]}")

        if len(reels) < IG_MAX_REELS_SCAN:
            m_resp = mcp_exec_account(
                comp_key,
                "INSTAGRAM_GET_IG_USER_MEDIA",
                {
                    "ig_user_id": ig_user_id,
                    "fields": "id,caption,media_type,media_product_type,timestamp,username,comments_count",
                    "limit": 15,
                },
                account=account_id,
            )
            mok, mdata, merr = extract_composio_result(m_resp)
            if mok:
                media_items = mdata.get("data") or []
                for m in media_items:
                    mid = str(m.get("id") or "").strip()
                    if not mid or mid in seen_media_ids:
                        continue
                    mtype = str(m.get("media_type") or "").upper()
                    mprod = str(m.get("media_product_type") or "").upper()
                    if mprod and mprod != "REELS" and mtype != "VIDEO":
                        continue
                    seen_media_ids.add(mid)
                    cap = str(m.get("caption") or "")
                    reels.append({
                        "id": mid,
                        "title": cap.splitlines()[0][:120] if cap else "",
                        "caption": cap,
                    })
                    if len(reels) >= IG_MAX_REELS_SCAN:
                        break
            else:
                if is_ig_permission_error(merr):
                    print(f"[IG PERMISSION WARN] Cannot list @mwnwire media: {merr[:200]}")
                    return 0
                print(f"[IG WARN] INSTAGRAM_GET_IG_USER_MEDIA failed: {merr[:180]}")

        if not reels:
            print("[IG] No recent Reels found to scan.")
            return 0

        scanned_reels = 0
        candidates: list[dict] = []
        for reel in reels[:IG_MAX_REELS_SCAN]:
            mid = reel["id"]
            scanned_reels += 1
            c_resp = mcp_exec_account(
                comp_key,
                "INSTAGRAM_GET_IG_MEDIA_COMMENTS",
                {
                    "ig_media_id": mid,
                    "fields": "id,text,username,timestamp,like_count,from,hidden,parent_id,replies{id,text,username,from}",
                    "limit": 50,
                },
                account=account_id,
            )
            cok, cdata, cerr = extract_composio_result(c_resp)
            if not cok and not is_ig_permission_error(cerr) and not is_ig_missing_object_error(cerr):
                # Retry without nested replies field in case Graph API rejects it
                c_resp = mcp_exec_account(
                    comp_key,
                    "INSTAGRAM_GET_IG_MEDIA_COMMENTS",
                    {
                        "ig_media_id": mid,
                        "fields": "id,text,username,timestamp,like_count,from,hidden,parent_id",
                        "limit": 50,
                    },
                    account=account_id,
                )
                cok, cdata, cerr = extract_composio_result(c_resp)

            if not cok:
                if is_ig_missing_object_error(cerr):
                    print(f"[IG SKIP] Media {mid} does not exist or was deleted (code 100/33) — continuing scan.")
                    continue
                if is_ig_permission_error(cerr):
                    print(f"[IG PERMISSION WARN] Cannot read comments (missing instagram_manage_comments?): {cerr[:220]}")
                    return 0
                print(f"[IG WARN] Failed to read comments for media={mid}: {cerr[:180]}")
                continue

            comments = cdata.get("data") or []
            for c in comments:
                cid = str(c.get("id") or "").strip()
                seen_key = f"ig:{cid}"
                if not cid or seen_key in seen:
                    continue
                if c.get("hidden") is True:
                    continue
                c_user = str(c.get("username") or (c.get("from") or {}).get("username") or "").strip()
                c_uid = str((c.get("from") or {}).get("id") or "").strip()
                if c_user.lower() == own_username.lower() or (c_uid and c_uid == ig_user_id):
                    continue
                existing_replies = (c.get("replies") or {}).get("data") or []
                if any(
                    str(r.get("username") or (r.get("from") or {}).get("username") or "").lower() == own_username.lower()
                    or (str((r.get("from") or {}).get("id") or "") == ig_user_id)
                    for r in existing_replies
                ):
                    mark_seen(seen_key)
                    continue
                msg = str(c.get("text") or "").strip()
                if not is_worthy_ig_comment(msg):
                    mark_seen(seen_key)
                    continue
                candidates.append({
                    "cid": cid,
                    "seen_key": seen_key,
                    "media_id": mid,
                    "title": reel.get("title") or "",
                    "story_context": reel.get("caption") or "",
                    "msg": msg,
                })

        eff_prob = adaptive_reply_prob(len(candidates))
        print(f"[IG SCAN] scanned_reels={scanned_reels} eligible_comments={len(candidates)} reply_rate={int(eff_prob * 100)}% daily_quota={used_today}/{IG_MAX_REPLIES_PER_DAY}")

        max_this_run = min(IG_MAX_REPLIES_PER_RUN, max(1, remaining_today) if dry_run else remaining_today)
        replied_cnt = 0
        ch_strat = get_channel_reply_strategy(strategy, "instagram")
        recent_texts, recent_styles = extract_recent_reply_history(seen_list, "instagram", channel="instagram")
        for cand in candidates:
            if replied_cnt >= max_this_run:
                break
            seen_key = cand["seen_key"]
            cid = cand["cid"]
            mid = cand["media_id"]
            msg = cand["msg"]
            if random.random() > eff_prob:
                print(f"[IG SKIP {int(eff_prob * 100)}%] {msg[:60]}")
                mark_seen(seen_key)
                continue
            r_style = pick_reply_style(ch_strat, recent_replies=recent_texts, recent_styles=recent_styles)
            reply_txt = ai_write_ig_reply(
                cand["title"],
                msg,
                reply_style=r_style,
                story_context=cand.get("story_context", ""),
                top_replies=ch_strat.get("top_replies"),
                avoid_replies=ch_strat.get("avoid_replies"),
            )
            if not reply_txt:
                print(f"[IG AI SKIP] {msg[:60]}")
                continue
            recent_texts.append(reply_txt)
            recent_styles.append(r_style)
            print(f"[IG REPLY:{r_style}] @{own_username} -> {reply_txt}")
            if dry_run:
                replied_cnt += 1
                continue

            time.sleep(random.randint(4, 10))
            r_resp = mcp_exec_account(
                comp_key,
                "INSTAGRAM_POST_IG_COMMENT_REPLIES",
                {"ig_comment_id": cid, "message": reply_txt},
                account=account_id,
            )
            rok, rdata, rerr = extract_composio_result(r_resp)
            if not rok:
                if is_ig_permission_error(rerr):
                    print(f"[IG PERMISSION WARN] Reply blocked (missing instagram_manage_comments?): {rerr[:220]}")
                    break
                print(f"[IG REPLY WARN] Failed to reply cid={cid}: {rerr[:180]}")
                continue
            reply_id = str(rdata.get("id") or "")
            mark_seen(seen_key, {
                "platform": "instagram",
                "channel": "instagram",
                "page_id": ig_user_id,
                "post_id": mid,
                "reply_style": r_style,
                "reply_text": reply_txt,
                "reply_id": reply_id,
            })
            replied_cnt += 1
        return replied_cnt
    except Exception as e:
        print(f"[IG WARN] Instagram auto-reply failed safely (FB/Bluesky unaffected): {str(e)[:220]}")
        return 0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--only", choices=("all", "fb", "bsky", "ig"), default="all")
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
    has_any_fb_key = any(
        os.environ.get(k, "").strip()
        for k in ("COMPOSIO_API_KEY", "COMPOSIO_API_KEY_ACC2", "COMPOSIO_API_KEY_ACC3")
    )
    if is_fb_disabled():
        if args.only in ("all", "fb"):
            print("[FB DISABLED] Skipping Facebook auto-reply (fb_disabled=true in ops_rules.json); Bluesky & Instagram remain active.")
    elif has_any_fb_key and args.only in ("all", "fb"):
        try:
            total += process_facebook(comp_key, seen, mark_seen, args.dry_run, strategy, seen_list=seen_list)
        except Exception as e:
            print(f"[FB WARN] Facebook auto-reply failed: {str(e)[:220]}")

    b_handle = os.environ.get("BSKY_HANDLE", "").strip()
    b_pw = os.environ.get("BSKY_APP_PASSWORD", "").strip()
    if b_handle and b_pw and args.only in ("all", "bsky"):
        try:
            total += process_bluesky(b_handle, b_pw, seen, mark_seen, args.dry_run, strategy, seen_list=seen_list)
        except Exception as e:
            print(f"[BSKY WARN] Bluesky auto-reply failed: {str(e)[:220]}")

    # NOTE: Instagram (@mwnwire) is NOT linked to Cluster 1 (acc1) Facebook / Meta Accounts Center;
    # it only shares the Composio workspace key (COMPOSIO_API_KEY, or optional IG_COMPOSIO_API_KEY).
    # Gate ONLY on clusters.instagram in ops_rules.json — NEVER on acc1.
    dedicated_ig_key = os.environ.get("IG_COMPOSIO_API_KEY", "").strip()
    force_ig = os.environ.get("FORCE_INSTAGRAM", "").strip().lower() in ("1", "true", "yes")
    ig_paused = "instagram" in (get_paused_account_groups() | get_comment_paused_account_groups())
    if ig_paused and not force_ig:
        ig_comp_key = ""
        if args.only in ("all", "ig"):
            print("[IG PAUSED] Skipping Instagram auto-reply because clusters.instagram is paused in ops_rules.json.")
    else:
        ig_comp_key = dedicated_ig_key or comp_key

    if ig_comp_key and args.only in ("all", "ig"):
        try:
            total += process_instagram(ig_comp_key, seen, seen_list, mark_seen, args.dry_run, strategy)
        except Exception as e:
            print(f"[IG ERROR] Unhandled Instagram auto-reply error (FB/Bluesky unaffected): {str(e)[:220]}")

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
