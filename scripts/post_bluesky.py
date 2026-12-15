#!/usr/bin/env python3
"""
Automated Self-Optimizing Bluesky News Publisher & Top-3 Analyzer for MWN (V3).
- Anti-garbage / thin-article / 48h event-dedup filters.
- Bluesky Trending Topics boost + concrete-entity/freshness candidate scoring.
- Authentic U.S. wire-desk journalist voice (mandatory proper noun/number in sentence 1,
  0-1 niche hashtag, zero generic bot tags, clean fallback without "What's your take?").
- Clean utm_source=bsky link card + optional context reply on Trending matches.
- Public-API --analyze with lazy Pillow import & engagement threshold.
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
from datetime import datetime, timedelta, timezone
from pathlib import Path

UA = "Mozilla/5.0 (compatible; Google-Agent; +https://developers.google.com/crawling/docs/crawlers-fetchers/google-agent)"
SITE_BASE = "https://mwnwire.live"
BSKY_PDS = "https://bsky.social/xrpc"
BSKY_PUBLIC_API = "https://public.api.bsky.app/xrpc"
GEMINI_KEYS = list(dict.fromkeys(
    k.strip() for k in (os.environ.get("GEMINI_API_KEYS", "") or os.environ.get("GEMINI_API_KEY", "")).split(",") if k.strip()
))
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-3-flash-preview")
GEMINI_MODELS = list(dict.fromkeys([GEMINI_MODEL, "gemini-2.5-flash", "gemini-2.5-flash-lite"]))
KEY_IDX = {m: 0 for m in GEMINI_MODELS}

BANNED_TAGS = {
    "breakingnews", "usnews", "worldnews", "news", "uspolitics", "politics",
    "businessnews", "technews", "sportsnews", "breaking", "update", "updates",
}

NICHE_TAG_HINTS = {
    "US & Canada": "#USSenate, #Congress, #SCOTUS, #WhiteHouse, #Immigration",
    "World": "#Ukraine, #MiddleEast, #China, #NATO, #Geopolitics",
    "Business": "#Fed, #WallStreet, #Inflation, #Markets, #Tariffs",
    "Innovation": "#AI, #Semiconductors, #Cybersecurity, #Space, #Biotech",
    "Earth": "#USGrid, #Weather, #Climate, #Wildfire, #Energy",
    "Readiness": "#USGrid, #PowerOutage, #Preparedness, #Weather",
    "Culture": "#Media, #Hollywood, #Streaming",
    "Sport": "#NFL, #NBA, #MLB, #Olympics",
}

STYLES = {
    "wire_sharp": "Open sentence 1 with the exact named person, institution, or number and what just happened, like an AP or Politico desk reporter. Add 1 crisp sentence on the immediate stakes or political/economic fallout.",
    "stakes_brief": "Lead sentence 1 with the concrete figure, ruling, or policy shift while naming the key player explicitly. Follow with 1 tight sentence on who wins, loses, or faces the consequences.",
    "household_impact": "Start sentence 1 with the exact named event, company, or agency and connect it directly to everyday American wallets, safety, or privacy in plain spoken English. Optionally end with 1 natural, specific question.",
    "tension_point": "State the exact named development in sentence 1, then surface the sharpest contradiction or overlooked catch in sentence 2 so readers want the full report on the link card.",
}

LIVEBLOG_TITLE_RE = re.compile(
    r"\b(here['’]?s the latest|live updates?|latest updates?|what to know|watch live|"
    r"as it happened|morning briefing|evening briefing|in photos|photo gallery|daily quiz)\b",
    re.IGNORECASE,
)
LIVEBLOG_URL_RE = re.compile(r"/(live|live-updates|podcasts|video)/", re.IGNORECASE)

STOPWORDS = {
    "the", "and", "for", "with", "that", "this", "from", "into", "over", "after",
    "about", "more", "than", "have", "has", "had", "been", "were", "was", "are",
    "will", "would", "could", "should", "what", "when", "where", "which", "their",
    "there", "they", "them", "amid", "says", "said", "tells", "told", "new", "york",
    "times", "report", "reports", "heres", "latest", "updates", "live", "news",
    "just", "now", "how", "why", "who", "its", "his", "her", "our", "out", "off",
    "all", "but", "not", "can", "may", "one", "two", "three", "year", "years",
    "day", "days", "week", "month", "first", "last", "next", "make", "makes",
    "made", "take", "takes", "took", "keep", "keeps", "push", "pushes", "set",
}


def extract_gemini_text(data: dict) -> str:
    cand = (data.get("candidates") or [{}])[0]
    parts = cand.get("content", {}).get("parts") or []
    return " ".join(
        p.get("text", "").strip() for p in parts if not p.get("thought") and p.get("text")
    ).strip()


def http_json(url: str, data: dict | None = None, headers: dict | None = None, method: str | None = None, timeout: int = 25):
    hdrs = {"User-Agent": UA, "Accept": "application/json"}
    if headers:
        hdrs.update(headers)
    body = None
    if data is not None:
        body = json.dumps(data).encode("utf-8")
        hdrs["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=body, method=method or ("POST" if data is not None else "GET"), headers=hdrs)
    with urllib.request.urlopen(req, timeout=timeout) as r:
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
        from PIL import Image  # Lazy import so --analyze / --dry-run work without Pillow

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


def extract_content_tokens(text: str) -> set[str]:
    words = re.findall(r"[a-z0-9]{3,}", (text or "").lower())
    return {w for w in words if w not in STOPWORDS}


def extract_proper_nouns(text: str) -> set[str]:
    if not text:
        return set()
    # Match capitalized words (including acronyms like F-16, AI, GOP, US)
    candidates = re.findall(r"\b[A-Z][A-Za-z0-9.\-]{2,}\b", text)
    out = set()
    for c in candidates:
        clean = c.strip(".,:;!?'\"").lower()
        if len(clean) >= 4 and clean not in STOPWORDS:
            out.add(clean)
    return out


def slug_tokens(url: str) -> set[str]:
    path = urllib.parse.urlparse(url or "").path
    return extract_content_tokens(re.sub(r"[-_/]+", " ", path))


def is_garbage_or_thin(story: dict, report: dict) -> tuple[bool, str]:
    title = (story.get("title") or "").strip()
    url = (story.get("url") or "").strip()
    if len(title) < 28 or len(title.split()) < 5:
        return True, f"short_title({len(title)}c)"
    if LIVEBLOG_TITLE_RE.search(title):
        return True, "liveblog_title"
    if LIVEBLOG_URL_RE.search(url):
        return True, "liveblog_url"
    paragraphs = [p.strip() for p in (report.get("paragraphs") or []) if p and p.strip()]
    total_chars = sum(len(p) for p in paragraphs)
    if len(paragraphs) < 3 or total_chars < 600:
        return True, f"thin_body({len(paragraphs)}p,{total_chars}c)"
    return False, ""


def is_duplicate_event(story: dict, posted: list[dict], hours: int = 48) -> tuple[bool, str]:
    url = (story.get("url") or "").strip()
    if any((p.get("story_url") or "").strip() == url for p in posted):
        return True, "exact_url"

    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(hours=hours)
    recent_posts = []
    for p in posted[-30:]:
        ts_raw = p.get("posted_at") or ""
        try:
            ts = datetime.fromisoformat(ts_raw.replace("Z", "+00:00"))
            if ts >= cutoff:
                recent_posts.append(p)
        except Exception:
            recent_posts.append(p)
    if not recent_posts:
        recent_posts = posted[-20:]

    cur_tokens = extract_content_tokens(story.get("title", "")) | slug_tokens(url)
    cur_nouns = extract_proper_nouns(story.get("title", ""))

    for prev in recent_posts:
        prev_title = prev.get("title") or ""
        prev_url = prev.get("story_url") or ""
        prev_tokens = extract_content_tokens(prev_title) | slug_tokens(prev_url)
        prev_nouns = extract_proper_nouns(prev_title)

        if cur_tokens and prev_tokens:
            overlap = len(cur_tokens & prev_tokens)
            union = len(cur_tokens | prev_tokens)
            jacc = overlap / union if union else 0.0
            if jacc >= 0.35 or overlap >= 4:
                return True, f"similar_topic(jacc={jacc:.2f},ov={overlap})"

        noun_ov = len(cur_nouns & prev_nouns)
        if noun_ov >= 2:
            return True, f"same_entities({','.join(sorted(cur_nouns & prev_nouns))})"

    return False, ""


def fetch_bsky_trending() -> list[dict]:
    try:
        res = http_json(f"{BSKY_PUBLIC_API}/app.bsky.unspecced.getTrendingTopics?limit=15", timeout=10)
        topics = res.get("topics") or []
        parsed = []
        for t in topics:
            label = (t.get("topic") or t.get("displayName") or "").strip()
            desc = (t.get("description") or "").strip()
            if label:
                parsed.append({
                    "topic": label,
                    "description": desc,
                    "tokens": extract_content_tokens(f"{label} {desc}"),
                })
        return parsed
    except Exception as e:
        print(f"[BSKY] Trending fetch skipped: {e}")
        return []


def score_story(
    story: dict,
    report: dict,
    rank_idx: int,
    trending: list[dict],
    top_cats: list[str],
    ga4_cat_weights: dict[str, float] | None = None,
) -> tuple[float, int, str]:
    title = story.get("title") or ""
    summary = story.get("summary") or ""
    story_tokens = extract_content_tokens(f"{title} {summary}")
    title_nouns = extract_proper_nouns(title)

    score = max(0.0, 6.0 - rank_idx * 0.35)
    best_trend_ov = 0
    matched_topic = ""
    for t in trending:
        ov_tokens = story_tokens & t["tokens"]
        ov = len(ov_tokens)
        if ov > best_trend_ov:
            best_trend_ov = ov
            matched_topic = t["topic"]

    if best_trend_ov >= 2:
        score += 6.0
    elif best_trend_ov == 1 and any(tok in title_nouns for tok in story_tokens):
        score += 2.5

    if re.search(r"(\$\d+|\d+%|\b\d{2,}\b)", title) or len(title_nouns) >= 2:
        score += 2.0

    cat = story.get("category") or ""
    if cat in top_cats:
        score += 1.5

    # Closed-loop GA4 engagement & conversion multiplier boost
    if ga4_cat_weights and cat in ga4_cat_weights:
        w = float(ga4_cat_weights.get(cat, 1.0))
        score += max(-0.5, min(2.5, (w - 1.0) * 3.5))

    return round(score, 2), best_trend_ov, matched_topic


def sanitize_hashtags(text: str) -> str:
    kept_niche: list[str] = []

    def _repl(m: re.Match) -> str:
        tag = m.group(1)
        if tag.lower() in BANNED_TAGS:
            return ""
        if not kept_niche:
            kept_niche.append(f"#{tag}")
            return f"#{tag}"
        return ""

    cleaned = re.sub(r"(?<!\w)#([A-Za-z0-9_]+)", _repl, text)
    cleaned = re.sub(r"[ \t]{2,}", " ", cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()
    return cleaned


def build_clean_fallback(story: dict, report: dict) -> str:
    title = (story.get("title") or "").strip().rstrip(".")
    paras = [p.strip() for p in (report.get("paragraphs") or []) if p and p.strip()]
    first_sent = ""
    if paras:
        m = re.split(r"(?<=[.!?])\s+", paras[0])
        first_sent = m[0].strip() if m else ""
    if first_sent and first_sent.lower()[:25] != title.lower()[:25] and len(title) + len(first_sent) + 2 <= 275:
        return f"{title}. {first_sent}"
    return f"{title}."[:275]


def ai_write_bsky_post(story: dict, report: dict, style_key: str, top_hooks: list[str]) -> str:
    fallback = build_clean_fallback(story, report)
    if not GEMINI_KEYS:
        print("[WARN] No GEMINI_API_KEYS configured; using clean journalist fallback.")
        return fallback

    cat = story.get("category", "World")
    niche_hint = NICHE_TAG_HINTS.get(cat, "#Geopolitics, #Markets, #AI")
    sys_prompt = (
        "You are an experienced U.S. wire-desk journalist (AP / Reuters / Politico) writing a Bluesky post.\n"
        f"Style formula: {STYLES[style_key]}\n"
        + (f"Recent high-performing Bluesky hooks on this account: {top_hooks[:3]}\n" if top_hooks else "")
        + "STRICT NEWSROOM RULES:\n"
        "1. MANDATORY NAMED ENTITIES IN SENTENCE 1: Sentence 1 MUST explicitly name the key person, institution, company, or concrete number from the story (e.g., 'Chuck Schumer', 'Nvidia', 'Senate', '$4.2B'). NEVER replace a real name with vague phrasing like 'a veteran lawmaker', 'a major tech giant', or 'a top official'.\n"
        "2. AUTHENTIC JOURNALIST VOICE: Write crisp, natural American newsroom prose. Zero AI clichés ('delve', 'pivotal', 'underscore', 'landscape', 'sparks debate', 'remains to be seen'). NEVER write 'What's your take?'.\n"
        "3. OPEN LOOP: Give the sharpest concrete fact and immediate stake so readers click the attached 1200x630 Link Card.\n"
        "4. LENGTH: Strictly <= 260 characters total (do NOT include URLs).\n"
        f"5. HASHTAGS (0 OR 1 MAX): Use 0 hashtags by default, or at most 1 specific niche hashtag at the very end ONLY if it genuinely fits (e.g., {niche_hint}). NEVER use generic bot hashtags (#BreakingNews, #USNews, #WorldNews, #USPolitics, #News).\n"
        "6. Return ONLY plain text."
    )
    body_txt = "\n".join(report.get("paragraphs", [])) or story.get("summary", "")
    user_txt = f"Category: {cat}\nTitle: {story['title']}\nArticle:\n{body_txt[:1200]}"
    title_nouns = extract_proper_nouns(story.get("title", ""))

    for model in GEMINI_MODELS:
        gen_cfg: dict = {"temperature": 0.65, "maxOutputTokens": 1024}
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
                res = http_json(url, payload, timeout=20)
                txt = extract_gemini_text(res).strip('"').strip()
                txt = re.sub(r"https?://\S+", "", txt).strip()
                txt = sanitize_hashtags(txt)

                if len(txt) > 290:
                    cut = txt[:290]
                    last_end = max(cut.rfind("?"), cut.rfind("!"), cut.rfind("."))
                    if last_end >= 50:
                        txt = cut[:last_end + 1].strip()
                    else:
                        txt = cut.rsplit(" ", 1)[0].rstrip(",;:- ") + "."

                if len(txt) < 50 or txt[-1] not in ".?!…" and not re.search(r"#[A-Za-z0-9_]+$", txt):
                    print(f"[WARN] Gemini output rejected (fragment): {txt!r}")
                    continue

                if title_nouns and not any(n in txt.lower() for n in title_nouns):
                    print(f"[WARN] Gemini output missed title proper nouns {sorted(title_nouns)[:3]}; retrying...")
                    continue

                return txt
            except urllib.error.HTTPError as e:
                err_body = ""
                try:
                    err_body = e.read().decode("utf-8", errors="ignore")[:180]
                except Exception:
                    pass
                print(f"[WARN] Gemini HTTPError model={model} key_idx={idx} code={e.code}: {err_body}")
                KEY_IDX[model] = idx + 1
                continue
            except Exception as e:
                print(f"[WARN] Gemini error model={model} key_idx={idx}: {e}")
                KEY_IDX[model] = idx + 1
                continue

    print("[WARN] All Gemini attempts failed; using clean journalist fallback.")
    return fallback


def analyze_top3(identifier: str):
    posted_path = Path("data/bsky_posted.json")
    posted = json.loads(posted_path.read_text(encoding="utf-8")) if posted_path.exists() else []
    if not posted:
        print("[BSKY ANALYZE] No Bluesky posts yet.")
        return

    handle = (identifier or "").strip() or "mwnwire.live"
    followers_count = 0
    posts_count = 0
    try:
        prof = http_json(f"{BSKY_PUBLIC_API}/app.bsky.actor.getProfile?actor={urllib.parse.quote(handle)}")
        followers_count = int(prof.get("followersCount", 0))
        posts_count = int(prof.get("postsCount", 0))
    except Exception as e:
        print(f"[WARN] getProfile failed for {handle}: {e}")

    recent = [p for p in posted[-40:] if p.get("uri")]
    scored = []
    for i in range(0, len(recent), 25):
        chunk = recent[i:i + 25]
        qs = "&".join(f"uris={urllib.parse.quote(p['uri'], safe='')}" for p in chunk)
        res = http_json(f"{BSKY_PUBLIC_API}/app.bsky.feed.getPosts?{qs}")
        by_uri = {x["uri"]: x for x in res.get("posts", [])}
        for p in chunk:
            if p["uri"] not in by_uri:
                continue  # Skip deleted posts
            st = by_uri[p["uri"]]
            likes = int(st.get("likeCount", 0))
            replies = int(st.get("replyCount", 0))
            reposts = int(st.get("repostCount", 0))
            quotes = int(st.get("quoteCount", 0))
            score = likes + replies * 5 + reposts * 4 + quotes * 6
            scored.append({**p, "likes": likes, "replies": replies, "reposts": reposts, "quotes": quotes, "score": score})

    strat_path = Path("data/bsky_strategy.json")
    prev_strat = json.loads(strat_path.read_text(encoding="utf-8")) if strat_path.exists() else {}
    hist = list(prev_strat.get("followers_history") or [])
    hist.append({
        "at": datetime.now(timezone.utc).isoformat(),
        "followers": followers_count,
        "posts": posts_count,
    })

    if not scored:
        print("[BSKY ANALYZE] No live Bluesky posts found.")
        return

    scored.sort(key=lambda x: x["score"], reverse=True)
    learnable = [x for x in scored if "What's your take?" not in (x.get("text") or "")]
    top3 = (learnable or scored)[:3]

    top_style = "wire_sharp"
    top_cats = ["US & Canada", "Innovation", "Business"]
    top_hooks: list[str] = []
    learning_status = "waiting_for_min_engagement_score_3"

    if learnable and learnable[0]["score"] >= 3:
        cand_style = Counter(x.get("style", "wire_sharp") for x in top3).most_common(1)[0][0]
        if cand_style in STYLES:
            top_style = cand_style
        top_cats = [c for c, _ in Counter(x.get("category", "US & Canada") for x in top3).most_common(2)]
        top_hooks = [x.get("text", "").splitlines()[0][:140] for x in top3 if x.get("text") and x["score"] >= 3]
        learning_status = "active"

    strat = {
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "learning_status": learning_status,
        "followers_count": followers_count,
        "posts_count": posts_count,
        "followers_history": hist[-30:],
        "top_style": top_style,
        "top_categories": top_cats,
        "top_hooks": top_hooks,
        "top3": [
            {
                "title": t["title"],
                "style": t.get("style"),
                "category": t.get("category"),
                "score": t["score"],
                "likes": t["likes"],
                "reposts": t["reposts"],
                "replies": t["replies"],
            }
            for t in top3
        ],
    }
    strat_path.write_text(json.dumps(strat, indent=2, ensure_ascii=False), encoding="utf-8")
    print(
        f"[BSKY ANALYZE] Done. followers={followers_count} | status={learning_status} | "
        f"style={top_style} | top_cats={top_cats} | top_score={top3[0]['score']}"
    )


def build_bsky_utm_url(url: str, category: str = "", style_key: str = "") -> str:
    if not url or not url.startswith(SITE_BASE):
        return url or SITE_BASE
    cat_slug = re.sub(r"[^a-z0-9]+", "_", (category or "general").lower()).strip("_") or "general"
    style_slug = re.sub(r"[^a-z0-9]+", "_", (style_key or "default").lower()).strip("_") or "default"
    params = {
        "utm_source": "bsky",
        "utm_medium": "social",
        "utm_campaign": f"bsky_{cat_slug}",
        "utm_content": style_slug,
    }
    sep = "&" if "?" in url else "?"
    return f"{url}{sep}{urllib.parse.urlencode(params)}"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--analyze", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--jitter-max-sec", type=int, default=0)
    args = ap.parse_args()

    handle = os.environ.get("BSKY_HANDLE", "").strip() or "mwnwire.live"
    app_pw = os.environ.get("BSKY_APP_PASSWORD", "").strip()

    if args.analyze:
        analyze_top3(handle)
        return

    if not args.dry_run and (not os.environ.get("BSKY_HANDLE", "").strip() or not app_pw):
        raise SystemExit("BSKY_HANDLE and BSKY_APP_PASSWORD are required")

    if args.jitter_max_sec > 0 and not args.dry_run:
        w = random.randint(0, args.jitter_max_sec)
        print(f"[BSKY] Natural jitter sleep {w}s...")
        time.sleep(w)

    news = http_json(f"{SITE_BASE}/data/news.json")
    reports = http_json(f"{SITE_BASE}/data/articles.json")
    slugs = http_json(f"{SITE_BASE}/data/slugs.json")

    posted_path = Path("data/bsky_posted.json")
    try:
        posted = json.loads(posted_path.read_text(encoding="utf-8")) if posted_path.exists() else []
        if not isinstance(posted, list):
            posted = []
    except Exception:
        posted = []
    strat_path = Path("data/bsky_strategy.json")
    try:
        strat = json.loads(strat_path.read_text(encoding="utf-8")) if strat_path.exists() else {}
        if not isinstance(strat, dict):
            strat = {}
    except Exception:
        strat = {}
    weights_path = Path("data/topic_weights.json")
    topic_weights = {}
    if weights_path.exists():
        try:
            topic_weights = json.loads(weights_path.read_text(encoding="utf-8-sig"))
        except Exception:
            topic_weights = {}
    ga4_cat_weights = topic_weights.get("category_weights") or {}

    trending = fetch_bsky_trending()
    top_cats = list(dict.fromkeys((strat.get("top_categories") or []) + (topic_weights.get("bluesky_priority") or ["US & Canada", "Innovation", "Business"])))[:4]

    candidates = []
    skipped_counts: Counter = Counter()
    for idx, a in enumerate(news.get("articles", [])[:35]):
        url = a.get("url", "")
        if url not in reports or not a.get("image"):
            continue
        rep = reports[url]
        bad, reason = is_garbage_or_thin(a, rep)
        if bad:
            skipped_counts[reason.split("(")[0]] += 1
            continue
        dup, dup_reason = is_duplicate_event(a, posted, hours=48)
        if dup:
            skipped_counts[dup_reason.split("(")[0]] += 1
            continue
        sc, trend_ov, matched_topic = score_story(a, rep, idx, trending, top_cats, ga4_cat_weights)
        candidates.append((sc, trend_ov, matched_topic, a, rep))

    if skipped_counts:
        print(f"[BSKY] Filtered out: {dict(skipped_counts)}")
    if not candidates:
        print("[BSKY] No fresh quality articles right now.")
        return

    candidates.sort(key=lambda x: x[0], reverse=True)
    if len(candidates) >= 2 and (candidates[0][0] - candidates[1][0]) <= 1.5 and random.random() < 0.25:
        chosen = candidates[1]
    else:
        chosen = candidates[0]

    sc, trend_ov, matched_topic, story, report = chosen
    top_style = strat.get("top_style")
    style_key = top_style if (top_style in STYLES and random.random() < 0.55) else random.choice(list(STYLES.keys()))
    raw_article_url = f"{SITE_BASE}/{slugs[story['url']]}" if story["url"] in slugs else SITE_BASE
    article_url = build_bsky_utm_url(raw_article_url, story.get("category", "World"), style_key)
    post_text = ai_write_bsky_post(story, report, style_key, strat.get("top_hooks") or [])
    print(f"[BSKY] Selected (score={sc}, trend_ov={trend_ov}, topic={matched_topic!r}): {story['title'][:75]} | style={style_key}")
    print(f"[BSKY] URL: {article_url}")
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
    root_uri = res.get("uri", "")
    root_cid = res.get("cid", "")
    print(f"[BSKY PUBLISHED] uri={root_uri}")

    # Optional context reply on strong Trending matches OR Readiness/Earth alerts to drive PWA retention
    if root_uri and root_cid and (trend_ov >= 2 or story.get("category") in ("Readiness", "Earth")):
        paras = [p.strip() for p in (report.get("paragraphs") or []) if p and p.strip()]
        try:
            if story.get("category") in ("Readiness", "Earth"):
                reply_text = "Track live NWS severe weather alerts by ZIP & run the offline 72-hour blackout checklist at mwnwire.live/alerts.html"
            elif len(paras) >= 2:
                ctx_sent = re.split(r"(?<=[.!?])\s+", paras[1])[0].strip()
                if len(ctx_sent) > 180:
                    ctx_sent = ctx_sent[:177].rsplit(" ", 1)[0].rstrip(",;:- ") + "."
                reply_text = f"{ctx_sent} Follow @mwnwire.live for live updates."[:240]
            else:
                reply_text = ""
            if reply_text:
                time.sleep(15)
                http_json(
                    f"{BSKY_PDS}/com.atproto.repo.createRecord",
                    {
                        "repo": did,
                        "collection": "app.bsky.feed.post",
                        "record": {
                            "$type": "app.bsky.feed.post",
                            "text": reply_text,
                            "reply": {
                                "root": {"uri": root_uri, "cid": root_cid},
                                "parent": {"uri": root_uri, "cid": root_cid},
                            },
                            "langs": ["en"],
                            "createdAt": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
                        },
                    },
                    headers={"Authorization": f"Bearer {jwt}"},
                )
                print("[BSKY REPLY] Context / Alerts follow-up posted.")
        except Exception as e:
            print(f"[WARN] Context reply skipped: {e}")

    posted.append({
        "uri": root_uri,
        "cid": root_cid,
        "story_url": story["url"],
        "article_url": article_url,
        "title": story["title"],
        "category": story.get("category", "World"),
        "style": style_key,
        "text": post_text,
        "posted_at": datetime.now(timezone.utc).isoformat(),
    })
    try:
        from cleanup_storage import prune_timestamped_records
        posted = prune_timestamped_records(posted, ts_keys=("posted_at",), retention_days=90, max_items=1000)
    except Exception:
        posted = posted[-1000:]
    posted_path.parent.mkdir(parents=True, exist_ok=True)
    posted_path.write_text(json.dumps(posted, indent=2, ensure_ascii=False), encoding="utf-8")


if __name__ == "__main__":
    main()
