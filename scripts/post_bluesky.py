#!/usr/bin/env python3
"""
Automated Self-Optimizing Bluesky News Publisher & Top-3 Analyzer for MWN (V3).
- Anti-garbage / thin-article / 48h event-dedup filters.
- Bluesky Trending Topics boost + concrete-entity/freshness candidate scoring.
- Authentic U.S. wire-desk journalist voice (mandatory proper noun/number in sentence 1,
  1-2 niche Custom Feed hashtags, zero generic bot tags, clean fallback without "What's your take?").
- Clean utm_source=bsky link card + optional context reply with richtext facets on Trending/Readiness matches.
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
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-3.8-flash")
GEMINI_MODELS = list(dict.fromkeys([GEMINI_MODEL, "gemini-3.8-flash", "gemini-3.6-flash", "gemini-3.5-flash-lite"]))
KEY_IDX = {m: 0 for m in GEMINI_MODELS}

BANNED_TAGS = {
    "breakingnews", "usnews", "worldnews", "news", "uspolitics", "politics",
    "businessnews", "technews", "sportsnews", "breaking", "update", "updates",
}

NICHE_TAG_HINTS = {
    "US & Canada": "#USPol, #Congress, #USSenate, #SCOTUS, #WhiteHouse, #Immigration",
    "World": "#Geopolitics, #Ukraine, #China, #MiddleEast, #NATO",
    "Business": "#Economy, #Fed, #Tariffs, #Inflation, #Markets, #WallStreet",
    "Personal Finance": "#PersonalFinance, #Economy, #Inflation, #Fed, #Housing",
    "Innovation": "#AI, #Tech, #Semiconductors, #Cybersecurity, #Space, #Biotech",
    "Earth": "#Weather, #USGrid, #Climate, #Wildfire, #Energy",
    "Readiness": "#Preparedness, #PowerOutage, #USGrid, #Weather",
    "Culture": "#Media, #Hollywood, #Streaming",
    "Sport": "#NFL, #NBA, #MLB, #Olympics",
}

KEYWORD_TAG_RULES: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\b(?:supreme court|scotus|justices?|high court)\b", re.IGNORECASE), "#SCOTUS"),
    (re.compile(r"\b(?:u\.s\. senate|senate|senator|sen\.)\b", re.IGNORECASE), "#USSenate"),
    (re.compile(r"\b(?:congress|lawmakers?|house bill|capitol hill|rep\.)\b", re.IGNORECASE), "#Congress"),
    (re.compile(r"\b(?:white house|trump|biden|executive order|oval office)\b", re.IGNORECASE), "#WhiteHouse"),
    (re.compile(r"\b(?:immigration|border|visa|deportation|asylum)\b", re.IGNORECASE), "#Immigration"),
    (re.compile(r"\b(?:election|democrats?|republicans?|gop|ballot|campaign|pentagon|doj|ftc|fcc|fda|epa)\b", re.IGNORECASE), "#USPol"),
    (re.compile(r"\b(?:federal reserve|\bfed\b|powell|interest rates?|rate cut|rate hike|central bank)\b", re.IGNORECASE), "#Fed"),
    (re.compile(r"\b(?:tariffs?|import duty|trade war|customs)\b", re.IGNORECASE), "#Tariffs"),
    (re.compile(r"\b(?:inflation|cpi|consumer prices?|cost of living|grocery prices?)\b", re.IGNORECASE), "#Inflation"),
    (re.compile(r"\b(?:wall street|s&p|nasdaq|dow|stocks?|equities|bond yields?|treasury)\b", re.IGNORECASE), "#WallStreet"),
    (re.compile(r"\b(?:mortgage|rent|housing|homebuyer|electric bill|utility bill|credit card|bnpl|loan|savings|401k)\b", re.IGNORECASE), "#PersonalFinance"),
    (re.compile(r"\b(?:economy|gdp|jobs|unemployment|recession|manufacturing|retail sales|markets?)\b", re.IGNORECASE), "#Economy"),
    (re.compile(r"\b(?:semiconductors?|chips?|chipmaker|nvidia|tsmc|amd|intel|foundry)\b", re.IGNORECASE), "#Semiconductors"),
    (re.compile(r"\b(?:cybersecurity|cyberattack|ransomware|hack|breach|malware|zero-day)\b", re.IGNORECASE), "#Cybersecurity"),
    (re.compile(r"\b(?:\bai\b|artificial intelligence|openai|anthropic|claude|llm|chatgpt|data centers?|gpu)\b", re.IGNORECASE), "#AI"),
    (re.compile(r"\b(?:nasa|spacex|rocket|orbit|satellite)\b", re.IGNORECASE), "#Space"),
    (re.compile(r"\b(?:biotech|clinical trial|vaccine|gene therapy|pharma)\b", re.IGNORECASE), "#Biotech"),
    (re.compile(r"\b(?:tech|software|apple|google|microsoft|meta|amazon|antitrust)\b", re.IGNORECASE), "#Tech"),
    (re.compile(r"\b(?:power outage|blackout|grid|ercot|pjm|transformer|transmission|electricity|utilit(?:y|ies))\b", re.IGNORECASE), "#USGrid"),
    (re.compile(r"\b(?:outage|blackout|boil water|backup power|generator)\b", re.IGNORECASE), "#PowerOutage"),
    (re.compile(r"\b(?:preparedness|72-hour|emergency kit|evacuation|checklist|readiness)\b", re.IGNORECASE), "#Preparedness"),
    (re.compile(r"\b(?:wildfire|fire weather|red flag)\b", re.IGNORECASE), "#Wildfire"),
    (re.compile(r"\b(?:storm|hurricane|tornado|blizzard|cold snap|heatwave|flood|nws|weather|snow|freeze)\b", re.IGNORECASE), "#Weather"),
    (re.compile(r"\b(?:energy|oil|gas|solar|nuclear|pipeline|lng|opec)\b", re.IGNORECASE), "#Energy"),
    (re.compile(r"\b(?:climate|emissions|carbon)\b", re.IGNORECASE), "#Climate"),
    (re.compile(r"\b(?:ukraine|kyiv|zelensky|russia|putin|moscow)\b", re.IGNORECASE), "#Ukraine"),
    (re.compile(r"\b(?:china|beijing|taiwan|xi jinping)\b", re.IGNORECASE), "#China"),
    (re.compile(r"\b(?:middle east|israel|gaza|iran|syria|lebanon|red sea)\b", re.IGNORECASE), "#MiddleEast"),
    (re.compile(r"\b(?:nato|alliance)\b", re.IGNORECASE), "#NATO"),
    (re.compile(r"\b(?:sanctions|diplomacy|summit|g20|g7|europe|eu|uk|britain|japan|geopolitics)\b", re.IGNORECASE), "#Geopolitics"),
    (re.compile(r"\b(?:nfl|super bowl|quarterback)\b", re.IGNORECASE), "#NFL"),
    (re.compile(r"\b(?:nba|basketball)\b", re.IGNORECASE), "#NBA"),
    (re.compile(r"\b(?:mlb|baseball)\b", re.IGNORECASE), "#MLB"),
    (re.compile(r"\bolympics\b", re.IGNORECASE), "#Olympics"),
    (re.compile(r"\b(?:hollywood|box office|film|movie|oscar)\b", re.IGNORECASE), "#Hollywood"),
    (re.compile(r"\b(?:streaming|netflix|disney\+|spotify)\b", re.IGNORECASE), "#Streaming"),
    (re.compile(r"\b(?:media|journalism|podcast)\b", re.IGNORECASE), "#Media"),
)

CATEGORY_DEFAULT_TAGS: dict[str, tuple[str, ...]] = {
    "US & Canada": ("#USPol", "#Congress"),
    "World": ("#Geopolitics", "#Ukraine"),
    "Business": ("#Economy", "#Fed"),
    "Personal Finance": ("#PersonalFinance", "#Economy"),
    "Innovation": ("#AI", "#Tech"),
    "Earth": ("#Weather", "#USGrid"),
    "Readiness": ("#Preparedness", "#USGrid"),
    "Culture": ("#Media", "#Streaming"),
    "Sport": ("#NFL", "#NBA"),
}

ABBREV_PROTECT_RE = re.compile(
    r"(?<!\w)(?:"
    r"(?i:U\.S\.|U\.K\.|E\.U\.|D\.C\.|U\.N\.|e\.g\.|i\.e\.|a\.m\.|p\.m\.|vs\.)"
    r"|(?:Sen|Rep|Gov|Pres|Gen|Col|Lt|Sgt|Dr|Mr|Mrs|Ms|Prof|Rev|St|Mt|Ft|Ave|Blvd|Rd|Inc|Corp|Co|Ltd|No|Vol|Jan|Feb|Mar|Apr|Aug|Sept|Sep|Oct|Nov|Dec)\."
    r")"
)

STYLES = {
    "wire_sharp": "Open with the sharpest concrete figure, named player, or unexpected shift—creating an information gap that makes readers want the full context without summarizing the whole article.",
    "stakes_brief": "Lead with the key number, ruling, or policy clash and name the main player explicitly, hinting at who stands to win or lose without giving away the full breakdown.",
    "household_impact": "Hook with the named development and the concrete stake for U.S. households, wallets, or power grids—teasing the practical impact without spoiling all the details.",
    "tension_point": "Spotlight the sharpest contradiction, catch, or turning point with a named entity or figure, leaving the deeper 'why' and next moves for the link card.",
}

LINK_CARD_CTAS = (
    "Full breakdown + state impact below 👇",
    "What changes next — details in the report 👇",
    "Key figures and what happens next below 👇",
    "Full report and key takeaways below 👇",
    "Details and household impact in the report below 👇",
)

CTA_HINT_RE = re.compile(
    r"(?:👇|⬇️|\bin the report\b|\bfull breakdown\b|\bfull report\b|\bdetails below\b|\bread more\b|\bstate impact below\b|\bsee below\b)",
    re.IGNORECASE,
)

NEWS_OUTLET_NAMES = (
    r"The New York Times|New York Times|NYT|"
    r"CBS News|CBS|NPR|BBC News|BBC Business|BBC|"
    r"The Guardian|Guardian US Environment|Guardian US|Guardian|"
    r"The Register|Register|Reuters|Associated Press|AP|"
    r"CNN|NBC News|NBC|ABC News|ABC|Fox News|"
    r"The Washington Post|Washington Post|The Wall Street Journal|Wall Street Journal|WSJ|"
    r"Bloomberg|Politico|Axios|CNBC|Financial Times|FT|"
    r"USA Today|The Atlantic|The Hill|Ars Technica|TechCrunch|The Verge|Wired|ProPublica"
)

THIRD_PARTY_OPENER_RE = re.compile(
    rf"^(?:"
    rf"(?:According to\s+(?:a\s+|an\s+|the\s+)?(?:new\s+)?(?:report\s+(?:from|by)\s+)?)?(?:{NEWS_OUTLET_NAMES})\s+"
    rf"(?:reports|reported|says|said|reveals|revealed|notes|noted|writes|wrote|found|finds)(?:\s+that)?[:,]?\s+"
    rf"|According to\s+(?:a\s+|an\s+|the\s+)?(?:new\s+)?(?:report\s+(?:from|by)\s+)?(?:{NEWS_OUTLET_NAMES})[:,]?\s+"
    rf")",
    re.IGNORECASE,
)

SECTION_HEADING_RE = re.compile(
    r"^(?:what happened|why it matters(?:\s+for.*)?|key takeaways(?:\s*&.*)?|"
    r"practical checklist|the big picture|bottom line|what['’]?s next|what comes next|"
    r"how it works|background|overview|summary|timeline|context)[:.!?\s]*$",
    re.IGNORECASE,
)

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


def build_reply_facets(text: str, did: str = "", handle: str = "mwnwire.live") -> list[dict]:
    """Build mention, link, and hashtag facets with UTF-8 byte offsets for Bluesky replies."""
    if not text:
        return []
    facets: list[dict] = []
    if did:
        mention_handles = [handle] if handle else ["mwnwire.live"]
        if "mwnwire.live" not in [h.lower() for h in mention_handles]:
            mention_handles.append("mwnwire.live")
        mention_pat = "|".join(re.escape(h) for h in mention_handles if h)
        for m in re.finditer(rf"(?<!\w)@(?:{mention_pat})(?![A-Za-z0-9_.-])", text, re.IGNORECASE):
            facets.append({
                "index": {
                    "byteStart": len(text[:m.start()].encode("utf-8")),
                    "byteEnd": len(text[:m.end()].encode("utf-8")),
                },
                "features": [{"$type": "app.bsky.richtext.facet#mention", "did": did}],
            })

    for m in re.finditer(r"(?<!@)(?<!\w)(?:https?://)?mwnwire\.live(?:/[A-Za-z0-9\-._~/?#=&%+]*)?", text, re.IGNORECASE):
        raw_link = m.group(0)
        trimmed = raw_link.rstrip(".,;:!?)'\"")
        if not trimmed:
            continue
        uri = trimmed if trimmed.lower().startswith(("http://", "https://")) else f"https://{trimmed}"
        start = m.start()
        end = start + len(trimmed)
        facets.append({
            "index": {
                "byteStart": len(text[:start].encode("utf-8")),
                "byteEnd": len(text[:end].encode("utf-8")),
            },
            "features": [{"$type": "app.bsky.richtext.facet#link", "uri": uri}],
        })

    facets.extend(build_hashtag_facets(text))
    facets.sort(key=lambda f: f["index"]["byteStart"])
    return facets


def split_sentences(text: str) -> list[str]:
    """Split prose into sentences without breaking common abbreviations or decimals."""
    if not text or not text.strip():
        return []
    protected = ABBREV_PROTECT_RE.sub(lambda m: m.group(0).replace(".", "<DOT>"), text.strip())
    protected = re.sub(r"(\d)\.(\d)", r"\1<DOT>\2", protected)
    parts = re.split(r"(?<=[.!?])\s+", protected)
    return [p.replace("<DOT>", ".").strip() for p in parts if p.strip()]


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


def count_graphemes(text: str) -> int:
    """Estimate Unicode extended grapheme cluster count without third-party packages."""
    if not text:
        return 0
    import unicodedata

    count = 0
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        count += 1
        i += 1
        # Regional indicator pairs (flags)
        if 0x1F1E6 <= ord(ch) <= 0x1F1FF and i < n and 0x1F1E6 <= ord(text[i]) <= 0x1F1FF:
            i += 1
        while i < n:
            nxt = text[i]
            cat = unicodedata.category(nxt)
            if cat in ("Mn", "Mc", "Me") or nxt in ("\u200d", "\ufe0e", "\ufe0f") or 0x1F3FB <= ord(nxt) <= 0x1F3FF:
                i += 1
                if nxt == "\u200d" and i < n:
                    # Consume joined character after ZWJ
                    i += 1
                continue
            break
    return count


def strip_markdown(text: str) -> str:
    """Strip Markdown headings, emphasis, code ticks, bullets, and links while keeping #hashtags."""
    if not text:
        return ""
    s = str(text).replace("\r\n", "\n").replace("\r", "\n")
    # Remove Markdown images and unwrap Markdown links [label](url) -> label
    s = re.sub(r"!\[([^\]]*)\]\([^)]+\)", r"\1", s)
    s = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", s)
    # Remove inline code backticks and fenced code markers
    s = re.sub(r"```[a-zA-Z0-9_-]*\n?", "", s)
    s = s.replace("`", "")

    cleaned_lines: list[str] = []
    for raw_line in s.split("\n"):
        line = raw_line.strip()
        if not line:
            continue
        # Strip Markdown heading prefixes (#, ##, ###...) at line start without touching #Hashtag
        line = re.sub(r"^#{1,6}(?:\s+|$)", "", line)
        # Strip any mid-line heading markers followed by whitespace
        line = re.sub(r"(?<!\S)#{1,6}\s+", "", line)
        # Strip blockquote and bullet/numbered list prefixes
        line = re.sub(r"^>+\s*", "", line)
        line = re.sub(r"^(?:[-*•●▪]+|\d+[.)])\s+", "", line)
        # Strip bold/italic markers
        line = re.sub(r"\*\*([^*]+?)\*\*", r"\1", line)
        line = re.sub(r"__([^_]+?)__", r"\1", line)
        line = re.sub(r"(?<!\w)\*([^*\n]+?)\*(?!\w)", r"\1", line)
        line = re.sub(r"(?<!\w)_([^_\n]+?)_(?!\w)", r"\1", line)
        line = line.replace("**", "").replace("__", "").replace("*", "")
        line = re.sub(r"[ \t]{2,}", " ", line).strip()
        # Drop lines that are only leftover punctuation/heading dividers
        if not line or re.fullmatch(r"[#*\-_•●▪:|~`.\s]+", line):
            continue
        cleaned_lines.append(line)

    return " ".join(cleaned_lines).strip()


def is_heading_only(text: str, raw_text: str = "") -> bool:
    """Return True when text is empty or purely a section heading rather than prose."""
    raw = (raw_text or text or "").strip()
    cleaned = strip_markdown(text).strip()
    if not cleaned:
        return True
    raw_lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
    if len(raw_lines) == 1 and re.match(r"^#{1,6}(?:\s+|$)", raw_lines[0]):
        if cleaned[-1] not in ".!?" or len(cleaned.split()) <= 10:
            return True
    if SECTION_HEADING_RE.match(cleaned):
        return True
    if len(cleaned.split()) <= 4 and cleaned[-1] not in ".!?":
        return True
    return False


def strip_third_party_attribution(text: str) -> str:
    """Remove leading '<Outlet> reports...' / 'According to <Outlet>...' wrappers."""
    cleaned = (text or "").strip()
    while cleaned:
        m = THIRD_PARTY_OPENER_RE.match(cleaned)
        if not m:
            break
        rest = cleaned[m.end():].lstrip(" ,:-—")
        if not rest:
            return ""
        cleaned = rest[0].upper() + rest[1:] if rest[0].islower() else rest
    cleaned = re.sub(
        rf",?\s*according to\s+(?:a\s+|an\s+|the\s+)?(?:new\s+)?(?:report\s+(?:from|by)\s+)?(?:{NEWS_OUTLET_NAMES})\s*([.!?])?$",
        r"\1",
        cleaned,
        flags=re.IGNORECASE,
    ).strip()
    return cleaned


def extract_clean_paragraphs(report: dict) -> list[str]:
    """Return non-heading prose paragraphs with Markdown stripped."""
    cleaned: list[str] = []
    for raw_para in (report.get("paragraphs") or []):
        if not raw_para or not str(raw_para).strip():
            continue
        kept_lines: list[str] = []
        for raw_line in str(raw_para).splitlines():
            raw_ln = raw_line.strip()
            if not raw_ln:
                continue
            if re.match(r"^#{1,6}(?:\s+|$)", raw_ln):
                continue
            plain = strip_markdown(raw_ln)
            if not plain or is_heading_only(plain, raw_ln):
                continue
            kept_lines.append(plain)
        joined = " ".join(kept_lines).strip()
        if joined and not is_heading_only(joined, str(raw_para)):
            cleaned.append(joined)
    return cleaned


def sanitize_hashtags(text: str, max_tags: int = 2) -> str:
    kept_niche: list[str] = []
    seen_lower: set[str] = set()

    def _repl(m: re.Match) -> str:
        tag = m.group(1)
        low = tag.lower()
        if low in BANNED_TAGS or low in seen_lower:
            return ""
        if len(kept_niche) < max_tags:
            seen_lower.add(low)
            kept_niche.append(f"#{tag}")
            return f"#{tag}"
        return ""

    cleaned = re.sub(r"(?<!\w)#([A-Za-z0-9_]+)", _repl, text)
    cleaned = re.sub(r"[ \t]{2,}", " ", cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()
    return cleaned


def select_bsky_niche_tags(
    text: str,
    category: str = "",
    max_tags: int = 2,
    existing_tags: list[str] | None = None,
) -> list[str]:
    """Deterministically pick 1-2 high-signal Custom Feed hashtags from keywords + category."""
    if max_tags <= 0:
        return []
    seen_lower = {t.lstrip("#").lower() for t in (existing_tags or []) if t}
    chosen: list[str] = []
    src = text or ""

    for pattern, tag in KEYWORD_TAG_RULES:
        low = tag.lstrip("#").lower()
        if low in BANNED_TAGS or low in seen_lower:
            continue
        if pattern.search(src):
            seen_lower.add(low)
            chosen.append(tag)
            if len(chosen) >= max_tags:
                return chosen

    for tag in CATEGORY_DEFAULT_TAGS.get(category, ("#Geopolitics", "#Economy")):
        low = tag.lstrip("#").lower()
        if low in BANNED_TAGS or low in seen_lower:
            continue
        seen_lower.add(low)
        chosen.append(tag)
        if len(chosen) >= max_tags:
            return chosen

    return chosen


def pick_link_card_cta(category: str = "", style_key: str = "") -> str:
    if category in ("Readiness", "Earth"):
        return LINK_CARD_CTAS[0]
    idx = sum(ord(c) for c in f"{category}:{style_key}") % len(LINK_CARD_CTAS)
    return LINK_CARD_CTAS[idx]


def _trim_hook_to_budget(hook: str, max_g: int) -> str:
    hook = hook.strip()
    if count_graphemes(hook) <= max_g:
        return hook
    cut = hook[:max_g]
    while cut and count_graphemes(cut) > max_g:
        cut = cut[:-1]
    masked = ABBREV_PROTECT_RE.sub(lambda m: m.group(0).replace(".", "\x00"), cut)
    masked = re.sub(r"(\d)\.(\d)", "\\1\x00\\2", masked)
    last_end = max(masked.rfind("?"), masked.rfind("!"), masked.rfind("."))
    if last_end >= 40:
        return cut[:last_end + 1].strip()
    trimmed = cut.rsplit(" ", 1)[0].rstrip(",;:- ")
    return (trimmed + ".") if trimmed else cut.strip()


def format_bsky_post_text(raw_text: str, category: str = "", style_key: str = "", max_graphemes: int = 290) -> str:
    """Sanitize Markdown, strip third-party attribution, ensure CTA + 1-2 niche tags, and cap <= 300 graphemes."""
    kept_lines: list[str] = []
    for ln in str(raw_text or "").replace("\r\n", "\n").replace("\r", "\n").splitlines():
        s_ln = ln.strip()
        if not s_ln:
            continue
        if re.match(r"^#[A-Za-z0-9_]+(?:\s+#[A-Za-z0-9_]+)*$", s_ln):
            kept_lines.append(s_ln)
            continue
        if re.match(r"^#{1,6}(?:\s+|$)", s_ln) and is_heading_only(s_ln, s_ln):
            continue
        cleaned_ln = strip_markdown(s_ln)
        if not cleaned_ln or is_heading_only(cleaned_ln, s_ln):
            continue
        kept_lines.append(cleaned_ln)
    txt = " ".join(kept_lines).strip()
    txt = re.sub(r"https?://\S+", "", txt).strip()
    txt = strip_third_party_attribution(txt)
    txt = sanitize_hashtags(txt, max_tags=2)
    if not txt:
        return ""

    trailing_tags: list[str] = []
    tag_m = re.search(r"(?:\s+#[A-Za-z0-9_]+)+\s*$", txt)
    if tag_m:
        trailing_tags = re.findall(r"#[A-Za-z0-9_]+", tag_m.group(0))
        body = txt[:tag_m.start()].strip()
    else:
        body = txt

    if body and body[-1] not in ".?!…👇⬇️":
        body += "."

    inline_tags = re.findall(r"(?<!\w)#[A-Za-z0-9_]+", body)
    combined_existing = inline_tags + trailing_tags
    needed_extra = max(0, 2 - len(combined_existing))
    extra_tags = select_bsky_niche_tags(body, category=category, max_tags=needed_extra, existing_tags=combined_existing)
    planned_tags = (trailing_tags + extra_tags)[:2]
    planned_reserve = sum(count_graphemes(t) + 1 for t in planned_tags)

    if not CTA_HINT_RE.search(body):
        cta = pick_link_card_cta(category, style_key)
        reserve = count_graphemes(cta) + 1 + planned_reserve
        hook_budget = max(55, max_graphemes - reserve)
        body = _trim_hook_to_budget(body, hook_budget)
        out = f"{body} {cta}"
    else:
        out = _trim_hook_to_budget(body, max(55, max_graphemes - planned_reserve))

    surviving_tags = re.findall(r"(?<!\w)#[A-Za-z0-9_]+", out)
    surviving_lower = {t.lower() for t in surviving_tags}
    append_candidates = [t for t in planned_tags if t.lower() not in surviving_lower]
    if not surviving_tags and not append_candidates:
        append_candidates = select_bsky_niche_tags(out, category=category, max_tags=2)

    max_append = max(0, 2 - len(surviving_tags))
    for idx, t in enumerate(append_candidates[:max_append]):
        if count_graphemes(f"{out} {t}") <= max_graphemes:
            out = f"{out} {t}"
        elif idx == 0 and not surviving_tags:
            # Guarantee at least 1 niche tag even if the hook barely fit max_graphemes
            tight_budget = max(55, max_graphemes - count_graphemes(t) - 1)
            out = f"{_trim_hook_to_budget(out, tight_budget)} {t}"

    if count_graphemes(out) > 300:
        out = _trim_hook_to_budget(out, 295)
    return out.strip()


def build_clean_fallback(story: dict, report: dict, style_key: str = "wire_sharp") -> str:
    title = strip_third_party_attribution(strip_markdown(story.get("title") or "")).rstrip(".")
    clean_paras = extract_clean_paragraphs(report)
    first_sent = ""
    if clean_paras:
        sents = split_sentences(clean_paras[0])
        first_sent = strip_third_party_attribution(sents[0].strip()) if sents else ""
    if first_sent and first_sent.lower()[:25] != title.lower()[:25] and not is_heading_only(first_sent):
        raw_hook = f"{title}. {first_sent}"
    else:
        raw_hook = f"{title}."
    return format_bsky_post_text(raw_hook, category=story.get("category", "World"), style_key=style_key)


def ai_write_bsky_post(story: dict, report: dict, style_key: str, top_hooks: list[str]) -> str:
    cat = story.get("category", "World")
    fallback = build_clean_fallback(story, report, style_key=style_key)
    if not GEMINI_KEYS:
        print("[WARN] No GEMINI_API_KEYS configured; using clean journalist fallback.")
        return fallback

    niche_hint = NICHE_TAG_HINTS.get(cat, "#Geopolitics, #Markets, #AI")
    sys_prompt = (
        "You are an experienced U.S. wire-desk journalist writing a high-CTR Bluesky hook for MWN.\n"
        f"Style formula: {STYLES[style_key]}\n"
        + (f"Recent high-performing Bluesky hooks on this account: {top_hooks[:3]}\n" if top_hooks else "")
        + "STRICT NEWSROOM RULES:\n"
        "1. CURIOSITY GAP + KEY FIGURE/TENSION (DO NOT GIVE AWAY EVERYTHING): Write 1–2 crisp sentences stating the conflict, unexpected number, or immediate stakes WITHOUT summarizing the full breakdown, so readers click the attached 1200x630 Link Card.\n"
        "2. NO THIRD-PARTY OUTLET OPENERS: NEVER begin with or attribute to another publisher (e.g., NEVER write 'The New York Times reports...', 'CBS News reports...', 'NPR reports...', 'BBC reports...', 'The Guardian reports...', or 'According to...'). Present the facts directly as an MWN wire hook.\n"
        "3. MANDATORY NAMED ENTITIES IN SENTENCE 1: Sentence 1 MUST explicitly name the key person, institution, company, or concrete number from the story (e.g., 'Chuck Schumer', 'Nvidia', 'Senate', '$4.2B'). NEVER use vague phrasing like 'a veteran lawmaker' or 'a major tech giant'.\n"
        "4. LINK-CARD POINTER: End with a short, natural pointer to the card below (e.g., 'Full breakdown + state impact below 👇' or 'What changes next — details in the report 👇'). NEVER include URLs.\n"
        "5. AUTHENTIC VOICE & ZERO MARKDOWN: Plain text only — zero Markdown (`#`, `##`, `**`, `*`, bullets). Zero AI clichés ('delve', 'pivotal', 'underscore', 'landscape', 'sparks debate', 'remains to be seen', 'What's your take?').\n"
        "6. LENGTH & HASHTAGS: Strictly <= 265 characters for the body+CTA so 1–2 niche hashtags fit comfortably under 300 graphemes. ALWAYS include 1–2 high-signal Bluesky Custom Feed hashtags at the very end matching the story (e.g., " + niche_hint + "). NEVER use generic spam tags (#BreakingNews, #USNews, #WorldNews, #USPolitics, #News, #Update)."
    )
    clean_paras = extract_clean_paragraphs(report)
    body_txt = "\n".join(clean_paras) or strip_third_party_attribution(strip_markdown(story.get("summary", "")))
    user_txt = f"Category: {cat}\nTitle: {strip_markdown(story.get('title', ''))}\nArticle:\n{body_txt[:1200]}"
    title_nouns = extract_proper_nouns(story.get("title", ""))

    for model in GEMINI_MODELS:
        gen_cfg: dict = {"temperature": 0.65, "maxOutputTokens": 1536}
        if model.startswith("gemini-4-") or "3.8" in model:
            gen_cfg["thinkingConfig"] = {"thinkingLevel": "LOW"}
            if model.startswith("gemini-4-"):
                gen_cfg.pop("temperature", None)
        elif "3.6" in model or "3.5-flash-lite" in model:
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
                raw_txt = extract_gemini_text(res).strip('"').strip()
                txt = format_bsky_post_text(raw_txt, category=cat, style_key=style_key)

                if len(txt) < 40 or is_heading_only(txt) or count_graphemes(txt) > 300:
                    print(f"[WARN] Gemini output rejected: {txt!r}")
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
    learnable = [
        x for x in scored
        if "What's your take?" not in (x.get("text") or "")
        and not THIRD_PARTY_OPENER_RE.match((x.get("text") or "").strip())
    ]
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


def build_context_reply(story: dict, report: dict) -> str:
    """Build a clean, markdown-free context self-reply or return '' to skip."""
    if story.get("category") in ("Readiness", "Earth"):
        return "Track live NWS severe weather alerts by ZIP & run the offline 72-hour blackout checklist at mwnwire.live/alerts.html"

    title_prefix = strip_markdown(story.get("title") or "").lower()[:28]
    clean_paras = extract_clean_paragraphs(report)
    candidates: list[str] = []
    if len(clean_paras) >= 2:
        candidates.append(clean_paras[1])
    candidates.extend(clean_paras[2:])
    if clean_paras:
        candidates.append(clean_paras[0])
    for fallback_field in (report.get("card_summary"), story.get("summary")):
        if fallback_field:
            candidates.append(str(fallback_field))

    for raw_cand in candidates:
        cleaned = strip_third_party_attribution(strip_markdown(raw_cand))
        cleaned = re.sub(r"https?://\S+", "", cleaned).strip()
        if not cleaned:
            continue
        for sent in split_sentences(cleaned):
            sent = strip_third_party_attribution(strip_markdown(sent)).strip()
            if not sent or is_heading_only(sent):
                continue
            if sent.lower().startswith("for related coverage,") or sent.lower().startswith("readers preparing for"):
                continue
            if len(sent) < 25 or len(sent.split()) < 5:
                continue
            if title_prefix and sent.lower()[:28] == title_prefix and len(clean_paras) >= 2:
                continue
            if len(sent) > 180:
                sent = sent[:177].rsplit(" ", 1)[0].rstrip(",;:- ") + "."
            if sent[-1] not in ".?!…":
                sent += "."
            reply = f"{sent} Follow @mwnwire.live for live updates."
            if count_graphemes(reply) > 240:
                max_sent = 240 - len(" Follow @mwnwire.live for live updates.")
                sent = sent[:max_sent].rsplit(" ", 1)[0].rstrip(",;:- ") + "."
                reply = f"{sent} Follow @mwnwire.live for live updates."
            return reply

    return ""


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
    clean_desc_src = strip_third_party_attribution(
        strip_markdown(story.get("summary") or (extract_clean_paragraphs(report) or [""])[0])
    )
    ext_embed = {
        "$type": "app.bsky.embed.external",
        "external": {
            "uri": article_url,
            "title": strip_markdown(story["title"])[:120],
            "description": clean_desc_src[:240],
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
        try:
            reply_text = build_context_reply(story, report)
            if reply_text:
                time.sleep(15)
                reply_record: dict = {
                    "$type": "app.bsky.feed.post",
                    "text": reply_text,
                    "reply": {
                        "root": {"uri": root_uri, "cid": root_cid},
                        "parent": {"uri": root_uri, "cid": root_cid},
                    },
                    "langs": ["en"],
                    "createdAt": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
                }
                reply_facets = build_reply_facets(reply_text, did=did, handle=handle)
                if reply_facets:
                    reply_record["facets"] = reply_facets
                http_json(
                    f"{BSKY_PDS}/com.atproto.repo.createRecord",
                    {
                        "repo": did,
                        "collection": "app.bsky.feed.post",
                        "record": reply_record,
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
