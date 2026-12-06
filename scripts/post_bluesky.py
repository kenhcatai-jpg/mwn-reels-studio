#!/usr/bin/env python3
"""
Automated Self-Optimizing Bluesky News Publisher & Top-3 Analyzer for MWN (V2 — Custom Feeds + Discover Optimized).
- Targets Bluesky's 3 real distribution layers:
  1. Custom Feeds (0-follower goldmine): explicitly preserves concrete U.S. entity/topic keywords + 3 clickable hashtag facets.
  2. Discover Feed (reply-driven): ends every post with a crisp 1-line debate/reply question to spark early replies in 30-60m.
  3. Native 1200x630 External Link Card: zero external-link penalty on Bluesky, clicks straight to https://mwnwire.live/articles/...
- Run with --analyze every 3 days to score real likes/replies/reposts/quotes (reply-weighted for Discover)
  and automatically update data/bsky_strategy.json.
"""
import argparse
import io
import json
import os
import random
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from PIL import Image

UA = "Mozilla/5.0 (compatible; Google-Agent; +https://developers.google.com/crawling/docs/crawlers-fetchers/google-agent)"
SITE_BASE = "https://mwnwire.live"
BSKY_PDS = "https://bsky.social/xrpc"
GEMINI_KEYS = list(dict.fromkeys(k.strip() for k in (os.environ.get("GEMINI_API_KEYS", "") or os.environ.get("GEMINI_API_KEY", "")).split(",") if k.strip()))
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-3-flash-preview")
GEMINI_MODELS = list(dict.fromkeys([GEMINI_MODEL, "gemini-3.5-flash-lite"]))
KEY_IDX = {m: 0 for m in GEMINI_MODELS}


def extract_gemini_text(data: dict) -> str:
    cand = (data.get("candidates") or [{}])[0]
    parts = cand.get("content", {}).get("parts") or []
    return " ".join(
        p.get("text", "").strip() for p in parts if not p.get("thought") and p.get("text")
    ).strip()

# 3 high-signal hashtags per category to enter Bluesky Custom News Feeds
CAT_TAGS = {
    "US & Canada": ["#USNews", "#BreakingNews", "#USPolitics"],
    "World": ["#WorldNews", "#BreakingNews", "#Geopolitics"],
    "Business": ["#Markets", "#USEconomy", "#BusinessNews"],
    "Innovation": ["#TechNews", "#AI", "#SiliconValley"],
    "Earth": ["#Weather", "#USGrid", "#Preparedness"],
    "Culture": ["#Culture", "#Media", "#Entertainment"],
    "Sport": ["#Sports", "#SportsNews", "#BreakingNews"],
}

STYLES = {
    "keyword_debate": "State the core breaking fact with exact concrete keywords/names (no vague clickbait), then end with 1 sharp debate question to trigger replies.",
    "stat_reply": "Lead with the sharpest concrete figure or stake from the story, leave the deeper twist for the link card, and end with a 2-sided question.",
    "wallet_impact": "Explain in 1 crisp sentence how this hits everyday Americans (wallet, privacy, or safety), then ask readers how they are reacting.",
    "contrast_check": "Contrast the official headline vs. the overlooked catch, keeping exact entity keywords clear, and close with a blunt question for replies.",
}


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


def bsky_login(identifier: str, app_password: str) -> dict:
    return http_json(f"{BSKY_PDS}/com.atproto.server.createSession", {
        "identifier": identifier,
        "password": app_password,
    })


def upload_thumb_blob(jwt: str, img_url: str) -> dict | None:
    if not img_url or not img_url.startswith("http"):
        return None
    try:
        req = urllib.request.Request(img_url, headers={"User-Agent": UA})
        raw = urllib.request.urlopen(req, timeout=15).read()
        im = Image.open(io.BytesIO(raw)).convert("RGB")
        im.thumbnail((1200, 630), Image.Resampling.LANCZOS)
        buf = io.BytesIO()
        im.save(buf, format="JPEG", quality=82, optimize=True)
        jpg = buf.getvalue()
        if len(jpg) > 950_000:
            buf = io.BytesIO()
            im.save(buf, format="JPEG", quality=68, optimize=True)
            jpg = buf.getvalue()
        up_req = urllib.request.Request(
            f"{BSKY_PDS}/com.atproto.repo.uploadBlob",
            data=jpg,
            method="POST",
            headers={"Authorization": f"Bearer {jwt}", "Content-Type": "image/jpeg", "User-Agent": UA},
        )
        with urllib.request.urlopen(up_req, timeout=20) as r:
            return json.loads(r.read().decode("utf-8")).get("blob")
    except Exception as e:
        print(f"[WARN] Thumb upload skipped: {e}")
        return None


def build_hashtag_facets(text: str) -> list[dict]:
    facets = []
    for m in re.finditer(r"(?<!\w)#([A-Za-z0-9_]+)", text):
        byte_start = len(text[:m.start()].encode("utf-8"))
        byte_end = len(text[:m.end()].encode("utf-8"))
        facets.append({
            "index": {"byteStart": byte_start, "byteEnd": byte_end},
            "features": [{"$type": "app.bsky.richtext.facet#tag", "tag": m.group(1)}],
        })
    return facets


def ai_write_bsky_post(story: dict, report: dict, style_key: str, top_hooks: list[str]) -> str:
    tags = CAT_TAGS.get(story.get("category", "World"), ["#USNews", "#BreakingNews", "#WorldNews"])
    tag_str = " ".join(tags[:3])
    fallback = f"{story['title'][:175]} — What's your take?\n\n{tag_str}"
    if not GEMINI_KEYS:
        return fallback

    sys_prompt = (
        "You are a sharp U.S. breaking news editor writing a Bluesky post optimized for Bluesky Custom Feeds & Discover.\n"
        f"Style formula: {STYLES[style_key]}\n"
        + (f"Recent top-performing Bluesky hooks on this account: {top_hooks[:3]}\n" if top_hooks else "")
        + "BLUESKY REACH RULES (CRITICAL):\n"
        "1. EXPLICIT KEYWORDS FOR CUSTOM FEEDS: Never write vague clickbait. Explicitly include the key proper nouns/topic keywords from the story (e.g., Nvidia, Congress, Winter Storm, US Grid, Fed, Strait of Hormuz) so Bluesky keyword Feeds surface the post to non-followers.\n"
        "2. REPLY-SPARKING ENDING FOR DISCOVER: ALWAYS end with 1 short, specific question (8-14 words) that naturally invites Americans to reply and debate.\n"
        "3. OPEN LOOP: Do NOT summarize the entire article—give the sharpest stake so readers click the attached 1200x630 Link Card.\n"
        "4. LENGTH: Strictly <= 215 characters total (do NOT include URLs or hashtags—hashtags are appended automatically).\n"
        "5. VOICE: Crisp, human American newsroom prose. Zero AI clichés ('delve', 'pivotal', 'underscore', 'landscape'). Never invent facts or quotes.\n"
        "6. Return ONLY plain text."
    )
    body_txt = "\n".join(report.get("paragraphs", [])) or story.get("summary", "")
    user_txt = f"Category: {story['category']}\nTitle: {story['title']}\nArticle:\n{body_txt[:1000]}"
    for model in GEMINI_MODELS:
        gen_cfg: dict = {"temperature": 0.75, "maxOutputTokens": 1024}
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
                txt = extract_gemini_text(res).strip('"').strip()
                txt = re.sub(r"https?://\S+", "", txt).strip()
                txt = re.sub(r"#\w+", "", txt).strip()
                max_body = 294 - len(tag_str) - 2
                if len(txt) > max_body:
                    cut = txt[:max_body]
                    last_end = max(cut.rfind("?"), cut.rfind("!"), cut.rfind("."))
                    if last_end >= 45:
                        txt = cut[:last_end + 1].strip()
                    else:
                        txt = cut.rsplit(" ", 1)[0].rstrip(",;:- ") + "."
                # Reject truncated fragments (e.g., < 45 chars or missing terminal punctuation)
                if len(txt) < 45 or txt[-1] not in ".?!…":
                    return fallback
                return f"{txt}\n\n{tag_str}"
            except urllib.error.HTTPError as e:
                if e.code in (429, 403):
                    KEY_IDX[model] = idx + 1
                    continue
                break
            except Exception:
                break
    return fallback


def analyze_top3(identifier: str, app_password: str):
    posted_path = Path("data/bsky_posted.json")
    posted = json.loads(posted_path.read_text(encoding="utf-8")) if posted_path.exists() else []
    if not posted:
        print("[BSKY ANALYZE] No Bluesky posts yet.")
        return

    sess = bsky_login(identifier, app_password)
    jwt = sess["accessJwt"]
    recent = [p for p in posted[-40:] if p.get("uri")]
    scored = []
    for i in range(0, len(recent), 25):
        chunk = recent[i:i + 25]
        qs = "&".join(f"uris={urllib.parse.quote(p['uri'], safe='')}" for p in chunk)
        res = http_json(f"{BSKY_PDS}/app.bsky.feed.getPosts?{qs}", headers={"Authorization": f"Bearer {jwt}"})
        by_uri = {x["uri"]: x for x in res.get("posts", [])}
        for p in chunk:
            st = by_uri.get(p["uri"], {})
            likes = int(st.get("likeCount", 0))
            replies = int(st.get("replyCount", 0))
            reposts = int(st.get("repostCount", 0))
            quotes = int(st.get("quoteCount", 0))
            # Discover rewards replies & quotes heavily over passive likes
            score = likes + replies * 5 + reposts * 4 + quotes * 6
            scored.append({**p, "likes": likes, "replies": replies, "reposts": reposts, "quotes": quotes, "score": score})

    if not scored:
        print("[BSKY ANALYZE] No valid scored Bluesky posts.")
        return

    scored.sort(key=lambda x: x["score"], reverse=True)
    top3 = scored[:3]
    top_style = Counter(x.get("style", "keyword_debate") for x in top3).most_common(1)[0][0]
    top_cats = [c for c, _ in Counter(x.get("category", "US & Canada") for x in top3).most_common(2)]
    top_hooks = [x.get("text", "").splitlines()[0][:140] for x in top3 if x.get("text")]

    strat_path = Path("data/bsky_strategy.json")
    strat = {
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "top_style": top_style,
        "top_categories": top_cats,
        "top_hooks": top_hooks,
        "top3": [{"title": t["title"], "style": t.get("style"), "category": t.get("category"), "score": t["score"], "likes": t["likes"], "reposts": t["reposts"], "replies": t["replies"]} for t in top3],
    }
    strat_path.write_text(json.dumps(strat, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"[BSKY ANALYZE] Done. Winner style={top_style} | top_cats={top_cats} | top_score={top3[0]['score']}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--analyze", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--jitter-max-sec", type=int, default=0)
    args = ap.parse_args()

    handle = os.environ.get("BSKY_HANDLE", "").strip()
    app_pw = os.environ.get("BSKY_APP_PASSWORD", "").strip()
    if not handle or not app_pw:
        raise SystemExit("BSKY_HANDLE and BSKY_APP_PASSWORD are required")

    if args.analyze:
        analyze_top3(handle, app_pw)
        return

    if args.jitter_max_sec > 0 and not args.dry_run:
        w = random.randint(0, args.jitter_max_sec)
        print(f"[BSKY] Natural jitter sleep {w}s...")
        time.sleep(w)

    news = http_json(f"{SITE_BASE}/data/news.json")
    reports = http_json(f"{SITE_BASE}/data/articles.json")
    slugs = http_json(f"{SITE_BASE}/data/slugs.json")

    posted_path = Path("data/bsky_posted.json")
    posted = json.loads(posted_path.read_text(encoding="utf-8")) if posted_path.exists() else []
    strat_path = Path("data/bsky_strategy.json")
    strat = json.loads(strat_path.read_text(encoding="utf-8")) if strat_path.exists() else {}

    seen_urls = {p.get("story_url") for p in posted}
    eligible = [a for a in news.get("articles", []) if a["url"] in reports and a.get("image") and a["url"] not in seen_urls]
    if not eligible:
        print("[BSKY] No fresh unposted articles right now.")
        return

    top_cats = strat.get("top_categories") or []
    preferred = [a for a in eligible[:15] if a.get("category") in top_cats]
    story = random.choice(preferred[:5]) if (preferred and random.random() < 0.55) else eligible[0]
    report = reports[story["url"]]
    article_url = f"{SITE_BASE}/{slugs[story['url']]}" if story["url"] in slugs else SITE_BASE

    top_style = strat.get("top_style")
    style_key = top_style if (top_style in STYLES and random.random() < 0.55) else random.choice(list(STYLES.keys()))
    if article_url.startswith(SITE_BASE):
        sep = "&" if "?" in article_url else "?"
        article_url = f"{article_url}{sep}{urllib.parse.urlencode({'utm_source': 'bluesky', 'utm_medium': 'link_card', 'utm_campaign': 'mwn_bsky', 'utm_content': style_key})}"
    post_text = ai_write_bsky_post(story, report, style_key, strat.get("top_hooks") or [])
    print(f"[BSKY] Selected: {story['title'][:70]} | style={style_key} | url={article_url}")
    print(f"[BSKY] Post text:\n{post_text}")

    if args.dry_run:
        return

    sess = bsky_login(handle, app_pw)
    jwt, did = sess["accessJwt"], sess["did"]
    blob = upload_thumb_blob(jwt, story.get("image", ""))
    ext_embed = {
        "$type": "app.bsky.embed.external",
        "external": {
            "uri": article_url,
            "title": story["title"][:120],
            "description": (story.get("summary") or (report.get("paragraphs") or [""])[0])[:240],
        },
    }
    if blob:
        ext_embed["external"]["thumb"] = blob

    record = {
        "$type": "app.bsky.feed.post",
        "text": post_text,
        "facets": build_hashtag_facets(post_text),
        "embed": ext_embed,
        "langs": ["en"],
        "createdAt": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
    }
    res = http_json(
        f"{BSKY_PDS}/com.atproto.repo.createRecord",
        {"repo": did, "collection": "app.bsky.feed.post", "record": record},
        headers={"Authorization": f"Bearer {jwt}"},
    )
    print(f"[BSKY PUBLISHED] uri={res.get('uri')}")

    posted.append({
        "uri": res.get("uri", ""),
        "cid": res.get("cid", ""),
        "story_url": story["url"],
        "article_url": article_url,
        "title": story["title"],
        "category": story.get("category", "World"),
        "style": style_key,
        "text": post_text,
        "posted_at": datetime.now(timezone.utc).isoformat(),
    })
    posted_path.parent.mkdir(parents=True, exist_ok=True)
    posted_path.write_text(json.dumps(posted[-400:], indent=2, ensure_ascii=False), encoding="utf-8")


if __name__ == "__main__":
    main()