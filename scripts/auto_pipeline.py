#!/usr/bin/env python3
"""
End-to-End 3-Channel US News Reels Auto-Publisher (AI-Written + Kokoro 3 Voices + FFmpeg + Composio).
Supports multi-key Gemini rotation via GEMINI_API_KEYS (comma-separated) or GEMINI_API_KEY
to write completely distinct scripts, captions & first comments per channel.
"""
import argparse, json, os, random, re, subprocess, time, urllib.error, urllib.parse, urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

try:
    from cleanup_storage import prune_timestamped_records
except ImportError:
    def prune_timestamped_records(items, **_kwargs):
        return items[-1000:] if isinstance(items, list) else items

UA = "Mozilla/5.0 (compatible; Google-Agent; +https://developers.google.com/crawling/docs/crawlers-fetchers/google-agent)"
SITE_BASE = "https://mwnwire.live"
COMP_URL = "https://connect.composio.dev/mcp"
REPO_SLUG = "kenhcatai-jpg/mwn-reels-studio"
RELEASE_TAG = "reels-media"

RAW_KEYS = os.environ.get("GEMINI_API_KEYS", "") or os.environ.get("GEMINI_API_KEY", "")
GEMINI_KEYS = list(dict.fromkeys(k.strip() for k in RAW_KEYS.split(",") if k.strip()))
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-3-flash-preview")
GEMINI_MODELS = list(dict.fromkeys([GEMINI_MODEL, "gemini-3.5-flash-lite"]))
KEY_IDX = {m: 0 for m in GEMINI_MODELS}


def extract_gemini_text(data: dict) -> str:
    cand = (data.get("candidates") or [{}])[0]
    parts = cand.get("content", {}).get("parts") or []
    return " ".join(
        p.get("text", "").strip() for p in parts if not p.get("thought") and p.get("text")
    ).strip()


def is_composio_success(resp: dict) -> bool:
    if not isinstance(resp, dict):
        return False
    if resp.get("successful") is True:
        return True
    inner = resp
    try:
        txt = resp.get("result", {}).get("content", [{}])[0].get("text")
        if isinstance(txt, str) and txt.strip():
            inner = json.loads(txt)
    except Exception:
        pass
    try:
        return bool((inner.get("data", {}).get("results") or [{}])[0].get("response", {}).get("successful") is True)
    except Exception:
        return False


def with_utm(url: str, source: str, medium: str, campaign: str, content: str = "") -> str:
    if not url or not url.startswith(SITE_BASE):
        return url
    params = {"utm_source": source, "utm_medium": medium, "utm_campaign": campaign}
    if content:
        params["utm_content"] = content
    sep = "&" if "?" in url else "?"
    return f"{url}{sep}{urllib.parse.urlencode(params)}"


_STUB_HEADLINE_RE = re.compile(
    r"^(here['’]s the latest|live updates?|what we know|breaking news)\b",
    re.I,
)
_UNSAFE_TOPIC_RES = [
    re.compile(r"\b(firing squad|execution|executions|executed|behead\w*|decapitat\w*|lynch\w*)\b", re.I),
    re.compile(r"\b(massacre|mass shooting|school shooting|active shooter|gunm[ae]n|shootout|stabbing|stabbed|slaughter\w*|bloodbath)\b", re.I),
    re.compile(r"\b(kidnap\w*|hostage\w*|abduct\w*|terroris\w*|suicide\w*|self[- ]harm|overdose)\b", re.I),
    re.compile(r"\b(rape|raped|sexual assault|child abuse|pedophil\w*|traffick\w*)\b", re.I),
    re.compile(r"\b(tortur\w*|mutilat\w*|corpse|dead bodies|bodies found|brutal murder|homicide|manslaughter|serial killer)\b", re.I),
]


def normalize_title(title: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (title or "").lower()).strip()


def is_safe_story(story: dict, report: dict | None = None) -> tuple[bool, str]:
    title = (story.get("title") or "").strip()
    if len(title) < 25 or _STUB_HEADLINE_RE.match(title):
        return False, "stub/clickbait headline"
    blob = f"{title} {story.get('summary') or ''}"
    for rx in _UNSAFE_TOPIC_RES:
        m = rx.search(blob)
        if m:
            return False, f"unsafe/violent topic ({m.group(0)})"
    return True, ""


def fetch_json(url: str):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=20) as r:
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
            return json.loads(line[6:])
    return {"raw": raw}


def upload_mp4_to_release(mp4_path: Path) -> str:
    chk = subprocess.run(["gh", "release", "view", RELEASE_TAG, "--repo", REPO_SLUG], capture_output=True, text=True)
    if chk.returncode != 0:
        subprocess.run(
            ["gh", "release", "create", RELEASE_TAG, "--repo", REPO_SLUG, "--title", "Auto Reels Media", "--notes", "Automated rendered Reels storage"],
            check=True,
        )
    subprocess.run(
        ["gh", "release", "upload", RELEASE_TAG, str(mp4_path), "--repo", REPO_SLUG, "--clobber"],
        check=True,
    )
    return f"https://github.com/{REPO_SLUG}/releases/download/{RELEASE_TAG}/{mp4_path.name}"


def cleanup_old_release_assets(max_age_hours: int = 24) -> None:
    """Deletes .mp4 assets older than max_age_hours from the auto-reels-media GitHub Release."""
    try:
        res = subprocess.run(
            ["gh", "release", "view", RELEASE_TAG, "--repo", REPO_SLUG, "--json", "assets"],
            capture_output=True, text=True, timeout=20,
        )
        if res.returncode != 0 or not res.stdout.strip():
            return
        assets = json.loads(res.stdout).get("assets", [])
        now_ts = time.time()
        deleted = 0
        for a in assets:
            name = a.get("name", "")
            created = a.get("createdAt", "")
            if not name.endswith(".mp4") or not created:
                continue
            try:
                dt = datetime.fromisoformat(created.replace("Z", "+00:00"))
                if (now_ts - dt.timestamp()) > max_age_hours * 3600:
                    subprocess.run(
                        ["gh", "release", "delete-asset", RELEASE_TAG, name, "--repo", REPO_SLUG, "--yes"],
                        capture_output=True, text=True, timeout=15,
                    )
                    deleted += 1
            except Exception:
                pass
        if deleted:
            print(f"[CLEANUP] Deleted {deleted} old .mp4 release asset(s) (> {max_age_hours}h).")
    except Exception as e:
        print(f"[CLEANUP WARN] {e}")


PACING_OPTIONS = {
    "fast_flash": ("FAST FLASH (13-16s total)", "1 ultra-short punchy sentence per scene (8-14 words max).", [3.2, 3.4, 3.8, 2.2]),
    "standard_news": ("STANDARD NEWS (18-22s total)", "1 crisp spoken sentence per scene (14-20 words).", [4.2, 4.5, 5.0, 2.8]),
    "deep_teaser": ("DEEP TEASER (24-30s total)", "2 tight analytical sentences on scenes 2 & 3 (22-30 words) to build tension before the cliffhanger.", [4.5, 6.2, 6.8, 3.2]),
}

OUTRO_OPTIONS = {
    "debate_cliffhanger": "Debate Cliffhanger: end with a sharp 2-sided question inviting viewers to weigh in and read the full breakdown on mwnwire.live.",
    "missing_detail": "Missing-Detail Tease: tell viewers the biggest twist or full timeline is waiting in the full report at mwnwire.live.",
    "first_comment_pointer": "First-Comment Pointer: point viewers naturally to the link in the first comment to read the full story.",
    "household_impact": "Household-Impact Hook: tease what this means next for everyday Americans and direct them to mwnwire.live.",
    "short_punchy_stop": "Short Punchy Stop: end with ONE blunt 7-10 word question that sparks debate (do NOT say 'Read the full report').",
    "insider_follow_up": "Insider Follow-Up: say the key documents/numbers we couldn't fit in this clip are up now on mwnwire.live.",
}

COMMENT_STYLE_OPTIONS = {
    "binary_debate": (
        "Binary Debate",
        "Ask ONE short, punchy 2-sided debate question for everyday American readers, then include the exact article URL naturally.",
        "{article_url}\n\nWhich side are you on here?",
    ),
    "stat_provoke": (
        "Stat Provoke",
        "Lead with ONE surprising or provocative concrete number/figure from the story, ask a quick opinion question, and include the exact article URL.",
        "{article_url}\n\nLook at the numbers in this report—does that seem sustainable to you?",
    ),
    "personal_impact": (
        "Personal Impact",
        "Ask directly how this hits everyday American households, wallets, bills, or daily life, and include the exact article URL.",
        "{article_url}\n\nHow is this hitting your household budget or daily life right now?",
    ),
    "curiosity_gap": (
        "Curiosity Gap",
        "Tease ONE concrete important detail, document, or twist not fully told in the clip, and include the exact article URL.",
        "{article_url}\n\nThere's one key detail we couldn't fit into the clip—check the full breakdown above.",
    ),
}


READINESS_KEYWORDS = (
    "storm", "flood", "blackout", "grid", "outage", "hurricane", "wildfire",
    "winter", "emergency", "earthquake", "readiness", "preparedness",
    "power", "tornado", "blizzard", "heatwave", "freeze", "backup",
)

READINESS_RE = re.compile(
    r"\b("
    r"storms?|floods?|flooding|blackouts?|power grid|grid|outages?|hurricanes?|"
    r"wildfires?|winter storm|blizzards?|heatwave|heat wave|deep freeze|ice storm|"
    r"tornado(?:es)?|earthquakes?|emergency|readiness|preparedness|"
    r"backup power|substation|utility|power lines|generator"
    r")\b",
    re.IGNORECASE,
)

US_GEO_RE = re.compile(
    r"\b("
    r"u\.s\.a?|united states|america|americans?|canada|canadian|north america|"
    r"washington|white house|congress|senate|federal|fema|noaa|nws|"
    r"ercot|nerc|ferc|epa|doe|midwest|northeast|southeast|southwest|"
    r"pacific northwest|gulf coast|east coast|west coast|new england|"
    r"great lakes|appalachia|new york|los angeles|chicago|houston|phoenix|"
    r"dallas|miami|atlanta|seattle|denver|boston|detroit|philadelphia|"
    r"alabama|alaska|arizona|arkansas|california|colorado|connecticut|"
    r"delaware|florida|georgia|hawaii|idaho|illinois|indiana|iowa|kansas|"
    r"kentucky|louisiana|maine|maryland|massachusetts|michigan|minnesota|"
    r"mississippi|missouri|montana|nebraska|nevada|new hampshire|new jersey|"
    r"new mexico|north carolina|north dakota|ohio|oklahoma|oregon|"
    r"pennsylvania|rhode island|south carolina|south dakota|tennessee|"
    r"texas|utah|vermont|virginia|west virginia|wisconsin|wyoming"
    r")\b",
    re.IGNORECASE,
)

AGW_TOPIC_RE = re.compile(
    r"\b("
    r"storms?|floods?|flooding|blackouts?|power grid|grid|outages?|hurricanes?|"
    r"wildfires?|winter storm|blizzards?|heatwave|heat wave|deep freeze|ice storm|"
    r"tornado(?:es)?|earthquakes?|emergency|readiness|preparedness|"
    r"backup power|substation|utility|utility bill|power lines|generator|"
    r"nuclear|solar|wind power|transmission|transformer|electricity|"
    r"water main|pipeline|dam|evacuation|drought|severe weather|"
    r"weather watch|weather warning"
    r")\b",
    re.IGNORECASE,
)

NON_CORE_URL_RE = re.compile(
    r"/(sports?|entertainment|celebrity|culture|lifestyle|mlb|nfl|nba|nhl)/",
    re.IGNORECASE,
)

NON_CORE_RE = re.compile(
    r"\b("
    r"mlb|nfl|nba|nhl|mls|ncaa|ufc|pga|fifa|olympics?|"
    r"baseball|football|basketball|hockey|soccer|tennis|golf|"
    r"pitcher|pitchers|quarterback|coach|playoffs?|world series|super bowl|"
    r"guardians|yankees|dodgers|lakers|cowboys|celtics|gambling conspiracy|"
    r"celebrity|oscars?|grammys?|box office|hollywood|album|concert|"
    r"actor|actress|singer|reality tv|red carpet"
    r")\b",
    re.IGNORECASE,
)

FOREIGN_LOCAL_RE = re.compile(
    r"\b("
    r"nepal|kathmandu|india|pakistan|bangladesh|vietnam|thailand|indonesia|"
    r"philippines|malaysia|australia|new zealand|u\.k\.|uk|britain|british|"
    r"england|scotland|wales|london|cornwall|yorkshire|manchester|france|"
    r"germany|spain|italy|poland|greece|kenya|nigeria|south africa|brazil|"
    r"argentina|chile|japan|korea"
    r")\b",
    re.IGNORECASE,
)

BBC_UK_VIDEO_RE = re.compile(r"bbc\.(co\.uk|com)/news/(uk|videos)/", re.IGNORECASE)

AGW_WILDLIFE_RE = re.compile(
    r"\b(otter|otters|wildlife return|bird species|zoo|conservation|fossil|dinosaur|penguin|whale|dolphin|panda|beaver|reintroduced)\b",
    re.IGNORECASE,
)


def is_readiness_story(story: dict) -> bool:
    cat = (story.get("category") or "").strip()
    if cat == "Readiness":
        return True
    title_summary = f"{story.get('title', '')} {story.get('summary', '')}".strip()
    if FOREIGN_LOCAL_RE.search(title_summary) and not US_GEO_RE.search(title_summary):
        return False
    return bool(READINESS_RE.search(title_summary) and US_GEO_RE.search(title_summary))


def passes_channel_hard_filter(ck: str, story: dict, report: dict | None = None) -> tuple[bool, str]:
    """Deterministic 2-layer filter before AI gatekeeping and for ai_queue items."""
    url = (story.get("url") or "").strip()
    cat = (story.get("category") or "").strip()
    title_summary = f"{story.get('title', '')} {story.get('summary', '')}".strip()
    full_blob = " ".join([title_summary, " ".join((report or {}).get("paragraphs", [])[:2])])

    if ck in ("agw", "atw", "mwnd", "usfd"):
        if cat in {"Sport", "Sports", "Culture", "Entertainment", "Lifestyle"}:
            return False, "excluded_category"
        if NON_CORE_URL_RE.search(url) or NON_CORE_RE.search(title_summary):
            return False, "non_core_topic"

    if ck == "agw":
        if AGW_WILDLIFE_RE.search(title_summary) and not re.search(
            r"\b(blackout|outage|power grid|hurricane|tornado|wildfire)\b", title_summary, re.IGNORECASE
        ):
            return False, "agw_wildlife_non_grid"
        has_us_geo = bool(US_GEO_RE.search(full_blob))
        has_title_us_geo = bool(US_GEO_RE.search(title_summary))
        if (FOREIGN_LOCAL_RE.search(title_summary) or BBC_UK_VIDEO_RE.search(url)) and not has_title_us_geo:
            return False, "agw_foreign_local"
        if not has_us_geo and cat != "Readiness":
            return False, "agw_missing_us_geo"
        if not AGW_TOPIC_RE.search(title_summary) and cat != "Readiness":
            return False, "agw_missing_grid_weather_topic"

    return True, "ok"


def sanitize_reel_caption(caption: str, fallback_headline: str = "", cat_tag: str = "USNews") -> str:
    """Enforces 1-2 debate sentences + max 2-3 clean hashtags, with zero URLs or domain names."""
    raw = caption or ""
    raw_tags = re.findall(r"#[A-Za-z0-9_]+", raw)
    clean_tags: list[str] = []
    seen_tags: set[str] = set()
    for tag in raw_tags:
        low = tag.lower()
        if "mwnwire" in low or "elesurvivor" in low or low in seen_tags:
            continue
        seen_tags.add(low)
        clean_tags.append(tag)
        if len(clean_tags) >= 3:
            break

    clean_cat = re.sub(r"[^A-Za-z0-9_]", "", cat_tag or "") or "USNews"
    for default_tag in (f"#{clean_cat}", "#USNews", "#BreakingNews"):
        if len(clean_tags) >= 3:
            break
        if len(clean_tags) >= 2 and default_tag.lower() != f"#{clean_cat}".lower():
            break
        if default_tag.lower() not in seen_tags:
            seen_tags.add(default_tag.lower())
            clean_tags.append(default_tag)

    body = re.sub(r"#[A-Za-z0-9_]+", " ", raw)
    # Strip leftover CTA clauses that reference domains
    body = re.sub(
        r"(?i)\b(?:read\s+the\s+full\s+report|full\s+(?:report|briefing|readiness\s+briefing|tech\s+breakdown|60-second\s+market\s+briefing))\s+(?:at|on)\b[^.!?\n]*",
        " ",
        body,
    )
    body = re.sub(r"(?i)(?:[·•|\-—]\s*)?\bgear\s*:\s*[^.!?\n]*", " ", body)
    # Strip all URLs and domain names (.com, .live, etc.)
    body = re.sub(r"(?i)https?://\S+|www\.\S+", " ", body)
    body = re.sub(
        r"(?i)\b(?:mwnwire\.live|elesurvivor\.com|[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.(?:com|live|net|org|io|co|us|gov|edu|news))\b(?:/\S*)?",
        " ",
        body,
    )
    body = re.sub(r"(?i)\b(?:mwnwire|elesurvivor)\b", " ", body)
    body = re.sub(r"[·•|]+", " ", body)
    body = re.sub(r"[ \t]+", " ", body)
    body = re.sub(r"\n{2,}", "\n", body).strip()

    # Keep at most 2 concise sentences
    chunks = [s.strip() for s in re.split(r"(?<=[.!?])\s+|\n+", body) if s.strip()]
    kept: list[str] = []
    for ch_s in chunks:
        if len(ch_s) < 4:
            continue
        kept.append(ch_s)
        if len(kept) >= 2:
            break
    final_body = " ".join(kept).strip()

    if len(final_body) < 10:
        fb = re.sub(r"(?i)https?://\S+|www\.\S+", " ", fallback_headline or "")
        fb = re.sub(
            r"(?i)\b(?:mwnwire\.live|elesurvivor\.com|[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.(?:com|live|net|org|io|co|us|gov|edu|news))\b(?:/\S*)?",
            " ",
            fb,
        )
        fb = re.sub(r"\s+", " ", fb).strip(" .:-—")
        final_body = f"{fb}. What's your take?" if fb else "What's your take on this?"

    return f"{final_body}\n\n{' '.join(clean_tags[:3])}"


def sanitize_first_comment(comment: str, article_url: str, allow_gear: bool) -> str:
    """Cleans URLs in first comment and restricts elesurvivor.com to readiness-approved posts."""
    cleaned = re.sub(r"(https?://[^\s]+?)[.,!?;:]+(?=\s|$)", r"\1", (comment or "")).strip()
    if not allow_gear:
        cleaned = re.sub(
            r"(?i)\s*(?:[·•|\-—]\s*)?(?:gear\s*:\s*)?(?:https?://)?(?:www\.)?elesurvivor\.com\S*",
            "",
            cleaned,
        )
        lines = [ln.strip() for ln in cleaned.splitlines() if "elesurvivor" not in ln.lower()]
        cleaned = "\n".join(ln for ln in lines if ln).strip()
    if article_url and article_url not in cleaned:
        cleaned = f"{article_url}\n\n{cleaned}".strip() if cleaned else article_url
    return cleaned


def ai_write_reel_package(ch: dict, channel_key: str, story: dict, report: dict, article_url: str, cap_style: str, com_style: str, top_hooks: list | None = None, allow_gear_promo: bool = False, avoid_hooks: list | None = None, top_pacing: str | None = None, top_outro: str | None = None, top_first_comments: list | None = None, avoid_first_comments: list | None = None) -> dict | None:
    """Uses Gemini with multi-key rotation to write a fresh, channel-unique 4-scene Reel script + caption + first comment."""
    if not GEMINI_KEYS or all(KEY_IDX.get(m, 0) >= len(GEMINI_KEYS) for m in GEMINI_MODELS):
        return None

    if top_pacing in PACING_OPTIONS and random.random() < 0.70:
        pacing_key = top_pacing
    else:
        pacing_key = random.choice(list(PACING_OPTIONS.keys()))
    if top_outro in OUTRO_OPTIONS and random.random() < 0.70:
        outro_key = top_outro
    else:
        outro_key = random.choice(list(OUTRO_OPTIONS.keys()))
    pacing_name, pacing_rule, scene_durs = PACING_OPTIONS[pacing_key]
    outro_style = OUTRO_OPTIONS[outro_key]

    com_label, com_rule, _ = COMMENT_STYLE_OPTIONS.get(com_style, COMMENT_STYLE_OPTIONS["binary_debate"])
    sys_prompt = (
        "You are a viral U.S. short-form news producer creating a 9:16 vertical Reel script in English.\n"
        f"Channel: {ch['name']} | Style: {ch['writing_style']}\n"
        f"Pacing & Length Target: {pacing_name} — {pacing_rule}\n"
        f"Ending / Outro Style (MUST follow this exact angle so no two Reels end the same way): {outro_style}\n"
        "CURIOSITY GAP RULE (CRITICAL): Do NOT spoil or summarize the entire article! Give the sharpest hook and 1-2 concrete stakes, then intentionally leave an open loop / unanswered consequence so viewers feel compelled to click mwnwire.live to read the full details.\n"
        f"Winning Caption Formula to follow: {cap_style}\n"
        "FACEBOOK REEL CAPTION RULE (CRITICAL):\n"
        "- Caption MUST be ONLY 1-2 short debate-sparking sentences + 2-3 clean hashtags (max 3).\n"
        "- STRICTLY FORBIDDEN in caption: any URL (http://, https://, www.), any domain name (.com, .live, .net, .org, mwnwire.live, elesurvivor.com). Facebook throttles reach when captions contain URLs or domains.\n"
        "- ALL links (article_url, and elesurvivor.com ONLY when explicitly allowed by First-Comment Gear Rule) go ONLY in first_comment.\n"
        f"First-Comment Style ({com_label}): {com_rule} Keep it 1-2 short natural lines—NEVER use stiff robotic phrases like 'Read the full report & join the reader debate here' or 'Vote in the replies: YES or NO?'.\n"
        + (f"Recent Top-Performing 3s Hooks to learn rhythm from: {top_hooks[:3]}\n" if top_hooks else "")
        + (f"Low-Retention Hooks to AVOID repeating: {avoid_hooks[:2]}\n" if avoid_hooks else "")
        + (f"Recent Top-Performing First Comments on this channel (learn the conversational tone & hook rhythm, NEVER copy verbatim): {top_first_comments[:3]}\n" if top_first_comments else "")
        + (f"Low-Engagement First Comments to AVOID repeating: {avoid_first_comments[:2]}\n" if avoid_first_comments else "")
        + ("MWN DAILY 60-SECOND HOOK RULE: Open hook_narration within the first 5 words with a concrete dollar figure, percentage, rate, or direct American household wallet impact (e.g., 'Your mortgage rate just shifted...', 'A $X billion move just hit...'). Keep a crisp 60-second Bloomberg/Morning Brew cadence and include \"bottom_line\": \"<= 52 char wallet takeaway\" in JSON.\n" if channel_key == "mwnd" else "")
        + ("First-Comment Gear Rule: Since this story is about weather/outages/readiness, you may add ONE brief natural mention of https://elesurvivor.com/ AFTER the exact article URL.\n" if allow_gear_promo else "First-Comment Gear Rule: Do NOT promote elesurvivor.com in this comment—link ONLY the exact article URL plus a natural reader debate question.\n")
        + "STRICT RULES:\n"
        "- Never invent facts, quotes, or numbers not in the article.\n"
        "- Keep headlines, narration, and captions journalistic, non-sensational, and compliant with Facebook Community Standards (no graphic violence, no clickbait deception, no incitement).\n"
        "- Write crisp, spoken-word American English narration (1 short punchy sentence per scene, <= 22 words).\n"
        "- Avoid AI clichés (no 'delve', 'tapestry', 'pivotal', 'underscore', 'landscape').\n"
        "- Return ONLY valid JSON with keys:\n"
        '  {"main_subject": "exact full name of main person/leader/entity in story", "secondary_visual": "2-4 word concrete Wikipedia photo query for a second real subject/place/building/object in the story (different from main_subject)", "kicker": "3-4 words uppercase", "headline": "punchy <= 75 chars", '
        '"hook_narration": "...", "quote": "key 1-sentence excerpt <= 140 chars", '
        '"callout": "3-5 words", "evidence_narration": "...", '
        '"points_heading": "3-4 words uppercase", "points": ["point 1 <= 65 chars", "point 2", "point 3"], '
        '"points_narration": "...", "outro_narration": "...", '
        '"caption": "1-2 short debate-sparking sentences + 2-3 clean hashtags (NO URLs, NO .com/.live domains, NO mwnwire.live or elesurvivor.com)", '
        '"first_comment": "natural comment including the exact article URL"}'
    )
    body_txt = "\n".join(report.get("paragraphs", [])) or story.get("summary", "")
    user_txt = (
        f"Title: {story['title']}\nCategory: {story['category']}\nSource: {story['source']}\n"
        f"Article URL to put in first_comment: {article_url}\n"
        f"Article Text:\n{body_txt[:1500]}"
    )
    for model in GEMINI_MODELS:
        gen_cfg: dict = {"temperature": 0.75, "responseMimeType": "application/json"}
        if "gemini-3-flash" in model:
            gen_cfg["thinkingConfig"] = {"thinkingLevel": "MINIMAL"}
        payload = json.dumps({
            "systemInstruction": {"parts": [{"text": sys_prompt}]},
            "contents": [{"role": "user", "parts": [{"text": user_txt}]}],
            "generationConfig": gen_cfg,
        }).encode("utf-8")

        start_idx = KEY_IDX.get(model, 0)
        for idx in range(start_idx, len(GEMINI_KEYS)):
            key = GEMINI_KEYS[idx]
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={key}"
            req = urllib.request.Request(url, data=payload, method="POST", headers={"Content-Type": "application/json", "User-Agent": UA})
            try:
                with urllib.request.urlopen(req, timeout=30) as r:
                    data = json.loads(r.read().decode("utf-8"))
                parsed = json.loads(extract_gemini_text(data))
                script = {
                    "channel": channel_key,
                    "source": story["source"],
                    "title": story.get("title", ""),
                    "main_subject": parsed.get("main_subject", ""),
                    "secondary_visual": parsed.get("secondary_visual", ""),
                    "bottom_line": parsed.get("bottom_line", ""),
                    "image": story.get("image", ""),
                    "scenes": [
                        {"type": "hook", "duration": scene_durs[0], "kicker": parsed["kicker"], "headline": parsed["headline"][:84], "narration": parsed["hook_narration"]},
                        {"type": "evidence", "duration": scene_durs[1], "quote": parsed["quote"][:165], "callout": parsed["callout"], "narration": parsed["evidence_narration"]},
                        {"type": "points", "duration": scene_durs[2], "heading": parsed["points_heading"], "points": parsed["points"][:3], "narration": parsed["points_narration"]},
                        {"type": "outro", "duration": scene_durs[3], "narration": parsed["outro_narration"]},
                    ],
                }
                cat_tag = re.sub(r"[^A-Za-z0-9]", "", story.get("category", "")) or "USNews"
                clean_cap = sanitize_reel_caption(parsed["caption"], fallback_headline=story.get("title", ""), cat_tag=cat_tag)
                clean_com = sanitize_first_comment(parsed["first_comment"], article_url, allow_gear_promo)
                return {"script": script, "caption": clean_cap, "first_comment": clean_com, "pacing": pacing_key, "outro_style": outro_key}
            except urllib.error.HTTPError as e:
                if e.code in (429, 403):
                    print(f"[ROTATE] {model} key #{idx + 1} hit HTTP {e.code}, switching...")
                    KEY_IDX[model] = idx + 1
                    continue
                print(f"[WARN] Gemini HTTP {e.code}")
                break
            except Exception as e:
                print(f"[WARN] Gemini parse failed ({model}): {e}")
                break
    return None


def build_channel_script(channel_key: str, story: dict, report: dict) -> dict:
    paras = report.get("paragraphs", [])
    p0 = paras[0] if paras else (story.get("summary") or story["title"])
    p1 = paras[1] if len(paras) > 1 else story.get("summary") or p0
    pts = [p[:92].rsplit(" ", 1)[0] + "." for p in (paras[1:4] if len(paras) >= 4 else [p0, p1, story["title"]])]
    while len(pts) < 3:
        pts.append("Follow live updates and reader debate on MWN.")

    if channel_key == "mwn":
        kicker, heading, callout = "GLOBAL BRIEFING", "3 KEY TAKEAWAYS", "Why It Matters Globally"
        outro = "Read the full report at Meridian World News."
    elif channel_key == "agw":
        kicker, heading, callout = "GRID & STORM ALERT", "HOW TO PREPARE NOW", "Power & Weather Impact"
        outro = "Full readiness guide at mwnwire.live."
    elif channel_key == "atw":
        kicker, heading, callout = "AI & TECH FLASH", "WHAT CHANGES NEXT", "Impact on Jobs & Tech"
        outro = "Full tech breakdown at mwnwire.live."
    elif channel_key == "mwnd":
        kicker, heading, callout = "60S ECONOMY BRIEF", "3 WALLET TAKEAWAYS", "What It Means For You"
        outro = "Read the full market breakdown at mwnwire.live."
    else:
        kicker, heading, callout = "USFD DISPATCH ALERT", "3 THINGS TO WATCH NOW", "Readiness & Security Impact"
        outro = "Full briefing on MWN and backup gear at EleSurvivor."

    return {
        "channel": channel_key,
        "source": story["source"],
        "title": story.get("title", ""),
        "image": story.get("image", ""),
        "scenes": [
            {"type": "hook", "duration": 4.0, "kicker": kicker, "headline": story["title"][:84], "narration": p0[:160]},
            {"type": "evidence", "duration": 4.0, "quote": story.get("summary") or p0[:160], "callout": callout, "narration": p1[:160]},
            {"type": "points", "duration": 4.5, "heading": heading, "points": pts[:3], "narration": "Here are three key points everyone is watching on this story right now."},
            {"type": "outro", "duration": 2.5, "narration": outro}
        ]
    }



ALL_VARIANTS = ["breaking_explainer", "timeline_chronicle", "versus_conflict", "stat_flash"]
LAYOUT_VARIANTS = [
    "A_editorial_card",
    "B_fullbleed_kinetic",
    "C_dark_diagram",
    "D_split_nyt",
    "E_stat_flip",
]


def pick_dna_genome(channel_key: str, dna_store: dict, dna_log: list[dict]) -> tuple[str, dict, str]:
    """70% Exploit Champion DNA / 30% Explore Challenger/Mutant DNA for this channel."""
    genomes = dna_store.get("genomes") or {}
    ch_entry = (dna_store.get("by_channel") or {}).get(channel_key, {})
    champions = [g for g in (ch_entry.get("champions") or ["GEN_001", "GEN_002"]) if g in genomes]
    challengers = [g for g in (ch_entry.get("challengers") or ["GEN_003", "GEN_004", "GEN_005"]) if g in genomes]
    last_dna = next((r.get("dna_id", "") for r in reversed(dna_log) if r.get("channel") == channel_key), "")

    if champions and random.random() < 0.70:
        pool = [g for g in champions if g != last_dna] or champions
        chosen = pool[0] if random.random() < 0.75 else random.choice(pool)
        return chosen, (genomes.get(chosen) or {}).get("genes") or {}, "exploit_champion"

    pool = [g for g in challengers if g != last_dna] or challengers or [g for g in genomes if g not in champions]
    chosen = random.choice(pool) if pool else "GEN_001"
    return chosen, (genomes.get(chosen) or {}).get("genes") or {}, "explore_mutant"


def pick_layout_variant(channel_key: str, layout_scores: dict, posted: list[dict]) -> tuple[str, str]:
    """70% Exploit (best_layout for this channel) / 30% Explore (other layouts) with cold-start diversity."""
    ch_data = (layout_scores.get("by_channel") or {}).get(channel_key, {})
    best = ch_data.get("best_layout")
    total_samples = int(ch_data.get("total_samples") or 0)
    best_score = float(((ch_data.get("layouts") or {}).get(best or "", {})).get("avg_score") or 0.0)

    if best in LAYOUT_VARIANTS and total_samples >= 3 and best_score > 0:
        if random.random() < 0.70:
            return best, "exploit"
        others = [v for v in LAYOUT_VARIANTS if v != best]
        return random.choice(others), "explore"

    # Cold start: rotate diverse layouts avoiding the channel's most recent layout_variant
    last_lv = next((p.get("layout_variant", "") for p in reversed(posted) if p.get("channel") == channel_key), "")
    pool = [v for v in LAYOUT_VARIANTS if v != last_lv] or LAYOUT_VARIANTS
    return random.choice(pool), "explore_cold"

def pick_video_variant(story: dict, last_variant: str = "") -> str:
    h = (story.get("title", "") + " " + story.get("summary", "")).lower()
    if any(k in h for k in ("$", "000", "million", "billion", "jobs", "rate", "percent", "drop", "surge", "auction")):
        preferred = "stat_flash"
    elif any(k in h for k in ("hearing", "testimony", "investigation", "report", "judge", "detained", "after", "explosion")):
        preferred = "timeline_chronicle"
    elif any(k in h for k in ("trump", "china", "senate", "lawmakers", "clash", "defends", "vs", "tariff", "conflict", "ban")):
        preferred = "versus_conflict"
    else:
        preferred = "breaking_explainer"
    if preferred == last_variant:
        pool = [v for v in ALL_VARIANTS if v != last_variant]
        return random.choice(pool)
    return preferred

def adapt_script_to_variant(variant: str, script: dict, story: dict, report: dict) -> dict:
    """Transforms the 4-scene structure into one of 4 distinct visual formats so consecutive Reels never look identical."""
    s0, s1, s2, s3 = script["scenes"][0], script["scenes"][1], script["scenes"][2], script["scenes"][3]
    if variant == "breaking_explainer":
        return script
    if variant == "daily_60s_brief":
        m = re.search(r"(\$[\d,.]+[MBKT]?|[\d,.]+\s*(?:%|BPS|JOBS|HOURS|DAYS))", story["title"] + " " + story.get("summary", ""), re.I)
        big_stat = m.group(1).upper() if m else "60S BRIEF"
        return {
            **script,
            "variant": variant,
            "scenes": [
                {"type": "daily_brief", "duration": s0["duration"], "kicker": s0.get("kicker", "60S ECONOMY BRIEF"), "stat": big_stat, "headline": s0["headline"], "bottom_line": script.get("bottom_line") or s1.get("callout", "What this means for your wallet"), "narration": s0["narration"]},
                s1,
                s2,
                s3,
            ],
        }
    if variant == "stat_flash":
        m = re.search(r"(\$[\d,.]+[MBK]?|[\d,]+\s*(?:JOBS|HOURS|DAYS|%))", story["title"] + " " + story.get("summary", ""), re.I)
        big_stat = m.group(1).upper() if m else "BREAKING"
        return {
            **script,
            "variant": variant,
            "scenes": [
                {"type": "stat_hero", "duration": s0["duration"], "kicker": s0.get("kicker", "BY THE NUMBERS"), "stat": big_stat, "headline": s0["headline"], "narration": s0["narration"]},
                s1,
                s2,
                s3,
            ],
        }
    if variant == "timeline_chronicle":
        pts = s2.get("points", ["Initial development breaks", "Key official response", "What happens next"])
        steps = [
            {"label": "STEP 01 · TRIGGER", "text": pts[0] if len(pts) > 0 else s0["headline"]},
            {"label": "STEP 02 · FALLOUT", "text": pts[1] if len(pts) > 1 else s1.get("callout", "")},
            {"label": "STEP 03 · NEXT MOVE", "text": pts[2] if len(pts) > 2 else "Markets and officials respond"},
        ]
        return {
            **script,
            "variant": variant,
            "scenes": [
                {"type": "question", "duration": s0["duration"], "question": s0["headline"], "narration": s0["narration"]},
                {"type": "timeline", "duration": s2["duration"], "heading": "HOW IT UNFOLDED", "steps": steps, "narration": s2["narration"]},
                s1,
                s3,
            ],
        }
    if variant == "versus_conflict":
        pts = s2.get("points", [])
        return {
            **script,
            "variant": variant,
            "scenes": [
                s0,
                {"type": "versus", "duration": s1["duration"], "heading": "TWO SIDES OF THE CLASH",
                 "side_a_title": "THE PUSH", "side_a_text": pts[0] if len(pts) > 0 else s1.get("quote", "")[:90],
                 "side_b_title": "THE PUSHBACK", "side_b_text": pts[1] if len(pts) > 1 else s1.get("callout", "Growing scrutiny from critics"),
                 "narration": s1["narration"]},
                {"type": "question", "duration": 3.5, "question": "WHO WINS THIS STANDOFF?", "narration": s2["narration"]},
                s3,
            ],
        }
    return script


def ai_pick_niche_story(ch: dict, candidates: list[dict], top_categories: list | None = None, reports: dict | None = None) -> dict | str | None:
    """Uses Gemini as a strict editorial gatekeeper (PASS/FAIL) to pick the best genuine niche story."""
    rule = ch.get("niche_rule", "")
    if not rule or not candidates or not GEMINI_KEYS:
        return None
    lines = []
    for i, c in enumerate(candidates[:18]):
        c_url = c.get("url", "")
        domain = urllib.parse.urlparse(c_url).netloc.replace("www.", "") or c.get("source", "")
        snippet = (c.get("summary") or "").strip()
        if len(snippet) < 80 and reports and c_url in reports:
            paras = reports[c_url].get("paragraphs") or []
            if paras:
                snippet = f"{snippet} {paras[0]}".strip()
        lines.append(f"[{i}] ({c.get('category', '')} | {domain}) {c.get('title', '')} — {snippet[:240]}")
    listing = "\n".join(lines)
    sys_prompt = (
        f"You are the strict editorial gatekeeper for '{ch['name']}'.\n"
        f"CHANNEL NICHE RULE: {rule}\n"
        + (f"RETENTION TIE-BREAKER: If multiple candidates strictly pass the niche rule, slightly prefer categories that recently achieved high viewer retention on this channel: {top_categories}.\n" if top_categories else "")
        + "Evaluate the numbered news candidates below. Pick the SINGLE best index that genuinely PASSES the niche rule.\n"
        "Never fall for wordplay (e.g., a politician named 'Waters' is NOT about water; 'powerful committee' is NOT about power grids).\n"
        "Reject (-1) any candidate involving graphic violence, executions, shootings, kidnappings, terrorism, suicide, or generic stub headlines.\n"
        'Return ONLY valid JSON: {"best_index": <int or -1 if none pass>, "reason": "brief reason"}'
    )
    for model in GEMINI_MODELS:
        gen_cfg: dict = {"temperature": 0.1, "responseMimeType": "application/json", "maxOutputTokens": 512}
        if "gemini-3-flash" in model:
            gen_cfg["thinkingConfig"] = {"thinkingLevel": "MINIMAL"}
        payload = json.dumps({
            "systemInstruction": {"parts": [{"text": sys_prompt}]},
            "contents": [{"role": "user", "parts": [{"text": listing}]}],
            "generationConfig": gen_cfg,
        }).encode("utf-8")
        start_idx = KEY_IDX.get(model, 0)
        for idx_k in range(start_idx, len(GEMINI_KEYS)):
            key = GEMINI_KEYS[idx_k]
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={key}"
            req = urllib.request.Request(url, data=payload, method="POST", headers={"Content-Type": "application/json", "User-Agent": UA})
            try:
                with urllib.request.urlopen(req, timeout=25) as r:
                    data = json.loads(r.read().decode("utf-8"))
                parsed = json.loads(extract_gemini_text(data))
                idx = int(parsed.get("best_index", -1))
                if 0 <= idx < len(candidates[:18]):
                    print(f"  [GEMINI GATEKEEPER PASS] {ch['name']} -> [{idx}] {candidates[idx]['title'][:65]} ({parsed.get('reason', '')})")
                    return candidates[idx]
                print(f"  [GEMINI GATEKEEPER REJECT] {ch['name']} -> no candidate passed ({parsed.get('reason', '')})")
                return "REJECTED"
            except urllib.error.HTTPError as e:
                if e.code in (429, 403):
                    KEY_IDX[model] = idx_k + 1
                    continue
                break
            except Exception:
                break
    return None


def get_channel_strategy(strategy: dict, ck: str) -> dict:
    glob = strategy.get("global") or strategy
    by_ch = (strategy.get("by_channel") or {}).get(ck) or {}
    if by_ch.get("sample_size", 0) >= 2:
        return {**glob, **{k: v for k, v in by_ch.items() if v}}
    merged = dict(glob)
    for k in ("top_comment_style", "top_first_comments", "avoid_first_comments"):
        if by_ch.get(k):
            merged[k] = by_ch[k]
    return merged


def pick_style(strategy: dict, ch_strat: dict, key: str, top_key: str) -> tuple[str, str]:
    styles = strategy[key]
    top = ch_strat.get(top_key)
    chosen = top if (top in styles and random.random() < 0.65) else random.choice(list(styles.keys()))
    return chosen, styles[chosen]


def pick_comment_style(ch_strat: dict) -> tuple[str, str]:
    valid_keys = list(COMMENT_STYLE_OPTIONS.keys())
    top = ch_strat.get("top_comment_style")
    if top in COMMENT_STYLE_OPTIONS and random.random() < 0.70:
        chosen = top
    else:
        pool = [k for k in valid_keys if k != top] or valid_keys
        chosen = random.choice(pool)
    return chosen, COMMENT_STYLE_OPTIONS[chosen][2]


def post_first_comment(comp_key: str, ck: str, page_id: str, pid: str, cmsg: str, orig_delay: int, posted: list, posted_path: Path):
    target_obj_id = pid
    try:
        gp = mcp_exec(comp_key, "FACEBOOK_GET_PAGE_POSTS", {"page_id": page_id, "limit": 3})
        gtxt = gp.get("result", {}).get("content", [{}])[0].get("text", "")
        gposts = json.loads(gtxt)["data"]["results"][0]["response"]["data"].get("data", [])
        for gp_item in gposts:
            gpid = str(gp_item.get("id", ""))
            ct = gp_item.get("created_time", "")
            if gpid.startswith(f"{page_id}_") and ct:
                age_sec = abs(time.time() - datetime.fromisoformat(ct.replace("Z", "+00:00").replace("+0000", "+00:00")).timestamp())
                if age_sec < 3600:
                    target_obj_id = gpid
                    for rec in reversed(posted):
                        if rec.get("post_id") == pid:
                            rec["composite_id"] = gpid
                            break
                    posted = prune_timestamped_records(posted, ts_keys=("posted_at",), retention_days=90, max_items=1000)
                    posted_path.write_text(json.dumps(posted, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
                    dna_log.append({
                        "channel": ck,
                        "post_id": post_id,
                        "title": story["title"],
                        "dna_id": dna_id,
                        "dna_mode": dna_mode,
                        "genes": dna_genes,
                        "posted_at": datetime.now(timezone.utc).isoformat(),
                    })
                    dna_log_path.write_text(json.dumps(dna_log[-300:], indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
                    print(f"[{ck.upper()}] Resolved author composite object_id={target_obj_id}")
                    break
    except Exception as e:
        print(f"[{ck.upper()}] [COMPOSITE ID WARN] {e}")

    for retry_wait in (0, 20, 30):
        if retry_wait:
            time.sleep(retry_wait)
        cres = mcp_exec(comp_key, "FACEBOOK_CREATE_COMMENT", {"page_id": page_id, "object_id": target_obj_id, "message": cmsg})
        if is_composio_success(cres):
            print(f"[{ck.upper()}] [COMMENT OK] posted as author ({target_obj_id}) after ~{orig_delay}s")
            return
        if target_obj_id != pid:
            target_obj_id = pid
        print(f"[{ck.upper()}] [COMMENT RETRY] waiting {retry_wait or 20}s...")


def flush_due_comments(pending_comments: list, comp_key: str, posted: list, posted_path: Path):
    if not pending_comments or not comp_key:
        return
    now = time.time()
    due = [item for item in pending_comments if item[0] <= now]
    if not due:
        return
    due.sort(key=lambda x: x[0])
    for item in due:
        pending_comments.remove(item)
        _, ck, page_id, pid, cmsg, orig_delay = item
        try:
            post_first_comment(comp_key, ck, page_id, pid, cmsg, orig_delay, posted, posted_path)
        except Exception as exc:
            print(f"[{ck.upper()}] [COMMENT ERROR] {exc}")


def get_warmup_state(ch: dict, posted: list, ck: str, now_utc: datetime | None = None) -> dict:
    """Computes daily post cap and outbound-link comment probability for warming-up channels."""
    now_utc = now_utc or datetime.now(timezone.utc)
    today_vn = now_utc.astimezone(timezone(timedelta(hours=7))).strftime("%Y-%m-%d")
    warmup_until = ch.get("warmup_until") or ""
    if not warmup_until or today_vn >= warmup_until:
        return {
            "active": False,
            "max_daily_posts": None,
            "recent_24h": 0,
            "skip": False,
            "link_comment_prob": 1.0,
        }

    recent_24h = 0
    for item in posted:
        if item.get("channel") != ck:
            continue
        ts_raw = item.get("posted_at") or item.get("timestamp") or ""
        if not ts_raw:
            continue
        try:
            ts = datetime.fromisoformat(ts_raw.replace("Z", "+00:00"))
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=timezone.utc)
            if 0 <= (now_utc - ts).total_seconds() < 86400:
                recent_24h += 1
        except Exception:
            continue

    max_daily = int(ch.get("warmup_max_daily_posts") or 2)
    no_link_until = ch.get("warmup_no_link_until") or ""
    if no_link_until and today_vn < no_link_until:
        link_prob = 0.0
    else:
        link_prob = float(ch.get("warmup_link_comment_prob", 0.5))

    return {
        "active": True,
        "max_daily_posts": max_daily,
        "recent_24h": recent_24h,
        "skip": recent_24h >= max_daily,
        "link_comment_prob": link_prob,
    }


NICHE_PRIORITY_CHANNELS = ("agw", "atw", "mwnd")
GENERAL_CHANNELS = ("mwn", "usfd")


def order_channels_niche_first(ch_list: list[str], rng=None) -> list[str]:
    """Order channels so strict niche pages (agw, atw, mwnd) pick stories before broad pages (mwn, usfd).
    Shuffles within each tier to preserve natural posting cadence without letting broad pages steal niche stories.
    """
    r = rng if rng is not None else random
    niche = [c for c in ch_list if c in NICHE_PRIORITY_CHANNELS]
    other = [c for c in ch_list if c not in NICHE_PRIORITY_CHANNELS and c not in GENERAL_CHANNELS]
    general = [c for c in ch_list if c in GENERAL_CHANNELS]
    r.shuffle(niche)
    r.shuffle(other)
    r.shuffle(general)
    return niche + other + general


LAYOUT_VARIANTS = [
    "A_editorial_card",
    "B_fullbleed_kinetic",
    "C_dark_diagram",
    "D_split_nyt",
    "E_stat_flip",
]


def pick_dna_genome(channel_key: str, dna_store: dict, dna_log: list[dict]) -> tuple[str, dict, str]:
    """70% Exploit Champion DNA / 30% Explore Challenger/Mutant DNA for this channel."""
    genomes = dna_store.get("genomes") or {}
    ch_entry = (dna_store.get("by_channel") or {}).get(channel_key, {})
    champions = [g for g in (ch_entry.get("champions") or ["GEN_001", "GEN_002"]) if g in genomes]
    challengers = [g for g in (ch_entry.get("challengers") or ["GEN_003", "GEN_004", "GEN_005"]) if g in genomes]
    last_dna = next((r.get("dna_id", "") for r in reversed(dna_log) if r.get("channel") == channel_key), "")

    if champions and random.random() < 0.70:
        pool = [g for g in champions if g != last_dna] or champions
        chosen = pool[0] if random.random() < 0.75 else random.choice(pool)
        return chosen, (genomes.get(chosen) or {}).get("genes") or {}, "exploit_champion"

    pool = [g for g in challengers if g != last_dna] or challengers or [g for g in genomes if g not in champions]
    chosen = random.choice(pool) if pool else "GEN_001"
    return chosen, (genomes.get(chosen) or {}).get("genes") or {}, "explore_mutant"


def pick_layout_variant(channel_key: str, layout_scores: dict, posted: list[dict]) -> tuple[str, str]:
    """70% Exploit (best_layout for this channel) / 30% Explore (other layouts) with cold-start diversity."""
    ch_data = (layout_scores.get("by_channel") or {}).get(channel_key, {})
    best = ch_data.get("best_layout")
    total_samples = int(ch_data.get("total_samples") or 0)
    best_score = float(((ch_data.get("layouts") or {}).get(best or "", {})).get("avg_score") or 0.0)

    if best in LAYOUT_VARIANTS and total_samples >= 3 and best_score > 0:
        if random.random() < 0.70:
            return best, "exploit"
        others = [v for v in LAYOUT_VARIANTS if v != best]
        return random.choice(others), "explore"

    # Cold start: rotate diverse layouts avoiding the channel's most recent layout_variant
    last_lv = next((p.get("layout_variant", "") for p in reversed(posted) if p.get("channel") == channel_key), "")
    pool = [v for v in LAYOUT_VARIANTS if v != last_lv] or LAYOUT_VARIANTS
    return random.choice(pool), "explore_cold"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--channels", default="mwn,usfd,agw,atw,mwnd")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--jitter-max-sec", type=int, default=0)
    ap.add_argument("--page-stagger-min-sec", type=int, default=900)
    ap.add_argument("--page-stagger-max-sec", type=int, default=1500)
    ap.add_argument("--min-gap-hours", type=float, default=0.0)
    args = ap.parse_args()

    posted_path = Path("data/posted_reels.json")
    posted = json.loads(posted_path.read_text(encoding="utf-8")) if posted_path.exists() else []
    if args.min_gap_hours > 0 and not args.dry_run and posted:
        try:
            last_ts = max(datetime.fromisoformat(p["posted_at"].replace("Z", "+00:00")).timestamp() for p in posted[-6:] if p.get("posted_at"))
            age_h = (time.time() - last_ts) / 3600.0
            if age_h < args.min_gap_hours:
                print(f"[WATCHDOG] Batch already published {age_h:.2f}h ago (< {args.min_gap_hours}h) — skipping redundant catch-up run.")
                return
        except Exception:
            pass

    if args.jitter_max_sec > 0 and not args.dry_run:
        wait_s = random.randint(0, args.jitter_max_sec)
        print(f"Applying random US-peak jitter: sleeping {wait_s}s...")
        time.sleep(wait_s)

    channels = json.loads(Path("channels.json").read_text(encoding="utf-8"))
    strategy = json.loads(Path("data/winning_strategy.json").read_text(encoding="utf-8"))
    queue_path = Path("data/ai_queue.json")
    ai_queue = json.loads(queue_path.read_text(encoding="utf-8")) if queue_path.exists() else {}

    news = fetch_json(f"{SITE_BASE}/data/news.json")
    reports = fetch_json(f"{SITE_BASE}/data/articles.json")
    slugs = fetch_json(f"{SITE_BASE}/data/slugs.json")

    eligible = [a for a in news.get("articles", []) if a["url"] in reports and a.get("image")]
    safe_eligible = []
    skipped_unsafe = 0
    for a in eligible:
        ok, _ = is_safe_story(a, reports.get(a["url"]))
        if ok:
            safe_eligible.append(a)
        else:
            skipped_unsafe += 1
    print(f"Eligible full stories with real photos: {len(eligible)} (safe={len(safe_eligible)}, filtered={skipped_unsafe}) | Gemini keys loaded: {len(GEMINI_KEYS)}")

    comp_key = os.environ.get("COMPOSIO_API_KEY", "").strip()
    out_dir = Path("out")
    out_dir.mkdir(exist_ok=True)

    pending_comments = []
    global_posted_urls = {p.get("story_url", "").strip() for p in posted if p.get("post_id") and p.get("story_url")}
    global_posted_titles = {normalize_title(p.get("title", "")) for p in posted if p.get("post_id") and p.get("title")}
    used_urls_this_run = set()
    used_titles_this_run = set()
    used_variants_this_run = set()
    ALL_VARIANTS = ["breaking_explainer", "timeline_chronicle", "versus_conflict", "stat_flash"]
    ch_list = [c.strip() for c in args.channels.split(",") if c.strip()]
    ch_list = order_channels_niche_first(ch_list)
    print(f"Channel allocation order (niche-first): {', '.join(c.upper() for c in ch_list)}")
    for ci, ck in enumerate(ch_list):
        ch = channels[ck]
        warmup = get_warmup_state(ch, posted, ck)
        if warmup["skip"]:
            print(
                f"[{ck.upper()}] [WARMUP] Skipping {ck.upper()}: "
                f"{warmup['recent_24h']}/{warmup['max_daily_posts']} posts in last 24h "
                f"(warmup until {ch.get('warmup_until')})"
            )
            continue
        if ci > 0 and args.page_stagger_max_sec > 0 and not args.dry_run:
            lo = min(args.page_stagger_min_sec, args.page_stagger_max_sec)
            st_s = random.randint(max(0, lo), args.page_stagger_max_sec)
            print(f"Staggering next page by {st_s}s (~{st_s/60:.1f}m)...")
            wake_ts = time.time() + st_s
            while time.time() < wake_ts:
                flush_due_comments(pending_comments, comp_key, posted, posted_path)
                rem_sleep = wake_ts - time.time()
                if rem_sleep <= 0:
                    break
                time.sleep(min(20.0, rem_sleep))
        try:
            ch_strat = get_channel_strategy(strategy, ck)
            ch_q = ai_queue.get(ck, [])
            q_item = None
            while ch_q:
                cand = ch_q.pop(0) if not args.dry_run else ch_q[0]
                c_url = (cand.get("story_url") or "").strip()
                c_title = cand.get("title") or ""
                c_norm = normalize_title(c_title)
                safe_ok, _ = is_safe_story({"title": c_title, "summary": ""})
                hard_ok, hard_reason = passes_channel_hard_filter(
                    ck,
                    {"url": c_url, "title": c_title, "summary": cand.get("caption", ""), "category": cand.get("category", "")},
                    reports.get(c_url),
                )
                if not hard_ok:
                    print(f"[{ck.upper()}] [SKIP AI_QUEUE] {c_title[:60]} ({hard_reason})")
                    if args.dry_run:
                        break
                    continue
                if safe_ok and c_url not in (global_posted_urls | used_urls_this_run) and c_norm not in (global_posted_titles | used_titles_this_run):
                    q_item = cand
                    break
                if args.dry_run:
                    break
            if not args.dry_run and ck in ai_queue:
                queue_path.write_text(json.dumps(ai_queue, indent=2, ensure_ascii=False), encoding="utf-8")
            if q_item:
                story = {"url": q_item["story_url"], "title": q_item["title"], "source": q_item["script"]["source"], "image": q_item["script"].get("image", ""), "category": "News"}
                raw_article_url = q_item.get("article_url") or SITE_BASE
                script = q_item["script"]
                caption = q_item["caption"]
                first_comment = q_item["first_comment"]
                cap_name = q_item.get("caption_style", "ai_queue")
                com_name = q_item.get("comment_style", "ai_queue")
                variant = q_item.get("video_variant", "ai_custom")
                pacing_key = q_item.get("pacing", "")
                outro_key = q_item.get("outro_style", "")
                article_url = with_utm(raw_article_url, f"fb_{ck}", "reel_comment", ck, cap_name)
                if raw_article_url and raw_article_url in first_comment and "utm_source=" not in first_comment:
                    first_comment = first_comment.replace(raw_article_url, article_url)
                allow_gear = (
                    ck in ("usfd", "agw")
                    and is_readiness_story({"title": q_item.get("title", ""), "summary": q_item.get("caption", ""), "category": ""})
                )
                used_urls_this_run.add(story["url"])
                used_titles_this_run.add(normalize_title(story.get("title", "")))
                used_variants_this_run.add(variant)
                print(f"[{ck.upper()}] FROM AI QUEUE: {story['title'][:70]} | Variant: {variant}")
            else:
                blocked_urls = global_posted_urls | used_urls_this_run
                blocked_titles = global_posted_titles | used_titles_this_run
                base_pool = [
                    a for a in safe_eligible
                    if a["url"] not in blocked_urls and normalize_title(a.get("title", "")) not in blocked_titles
                ]
                if not base_pool:
                    print(f"[{ck.upper()}] [SKIP] No unique safe story available (zero-duplicate policy)")
                    continue
                filtered_pool = [
                    a for a in base_pool
                    if passes_channel_hard_filter(ck, a, reports.get(a["url"]))[0]
                ]
                if not filtered_pool:
                    print(f"[{ck.upper()}] [SKIP] No story passed 2-layer hard filter — skipping channel")
                    continue
                pref_cats = ch.get("preferred_categories") or []
                top_cats = ch_strat.get("top_categories") or []
                try:
                    from fetch_ga4_metrics import load_dual_web_signals, compute_dual_web_bonus
                    _wh, _ga4 = load_dual_web_signals()
                    def _score_item(a: dict) -> float:
                        reasons: list[str] = []
                        sc = compute_dual_web_bonus(
                            slugs.get(a.get("url", ""), ""),
                            f"fb_{ck}",
                            _wh,
                            _ga4,
                            category=a.get("category", ""),
                            desk=(reports.get(a.get("url", "")) or {}).get("byline", ""),
                            reasons_out=reasons,
                        )
                        if reasons:
                            print(f"[LEARN][PWA-BOOST] {(a.get('title') or '')[:60]}: {'; '.join(reasons)}")
                        return sc

                    _sort_bucket = lambda items: sorted(items, key=_score_item, reverse=True)
                    print(f"[LEARN] Dual-signal: GoatCounter={bool(_wh.get('analytics_connected'))}, GA4={_ga4.get('status', 'none')}")
                except Exception:
                    _sort_bucket = lambda items: items
                cat_top = _sort_bucket([a for a in filtered_pool if a.get("category") in pref_cats and a.get("category") in top_cats])
                cat_rest = _sort_bucket([a for a in filtered_pool if a.get("category") in pref_cats and a.get("category") not in top_cats])
                other_top = _sort_bucket([a for a in filtered_pool if a.get("category") not in pref_cats and a.get("category") in top_cats])
                rest_pool = _sort_bucket([a for a in filtered_pool if a.get("category") not in pref_cats and a.get("category") not in top_cats])
                cat_first = cat_top + cat_rest
                ranked_candidates = (cat_first + other_top + rest_pool)[:18]
                story = ai_pick_niche_story(ch, ranked_candidates, top_cats, reports=reports) if ch.get("niche_rule") else None
                if story == "REJECTED":
                    print(f"[{ck.upper()}] [SKIP] No story passed strict niche_rule — skipping channel")
                    continue
                if story is None:
                    if ch.get("niche_rule"):
                        print(f"[{ck.upper()}] [SKIP] AI gatekeeper unavailable (fail-closed for niche channel) — skipping")
                        continue
                    pool = cat_first if cat_first else (other_top + rest_pool)
                    story = random.choice(pool[:8])
                used_urls_this_run.add(story["url"])
                used_titles_this_run.add(normalize_title(story.get("title", "")))
                report = reports[story["url"]]
                article_url = f"{SITE_BASE}/{slugs.get(story['url'], '')}" if story["url"] in slugs else SITE_BASE
                cap_name, cap_tpl = pick_style(strategy, ch_strat, "caption_styles", "top_caption_style")
                com_name, com_tpl = pick_comment_style(ch_strat)
                article_url = with_utm(article_url, f"fb_{ck}", "reel_comment", ck, cap_name)
                is_readiness = is_readiness_story(story)
                allow_gear = (ck in ("usfd", "agw") and is_readiness and random.random() < 0.35)
                ai_pkg = ai_write_reel_package(
                    ch, ck, story, report, article_url, cap_name, com_name,
                    ch_strat.get("top_hook_narrations") or ch_strat.get("top_hooks"),
                    allow_gear,
                    avoid_hooks=ch_strat.get("avoid_hook_narrations"),
                    top_pacing=ch_strat.get("top_pacing"),
                    top_outro=ch_strat.get("top_outro_style"),
                    top_first_comments=ch_strat.get("top_first_comments"),
                    avoid_first_comments=ch_strat.get("avoid_first_comments"),
                )
                if ai_pkg:
                    script, caption, first_comment = ai_pkg["script"], ai_pkg["caption"], ai_pkg["first_comment"]
                    pacing_key = ai_pkg.get("pacing", "")
                    outro_key = ai_pkg.get("outro_style", "")
                    print(f"[{ck.upper()}] AI-WROTE: {script['scenes'][0]['headline']} (pacing={pacing_key}, outro={outro_key}, comment_style={com_name})")
                else:
                    script = build_channel_script(ck, story, report)
                    pacing_key, outro_key = "standard_news", ""
                    cat_tag = re.sub(r"[^A-Za-z0-9]", "", story["category"]) or "News"
                    caption = cap_tpl.format(headline=story["title"], summary=story.get("summary", ""), cat_tag=cat_tag)
                    first_comment = com_tpl.format(article_url=article_url)
                    if allow_gear and "elesurvivor.com" not in first_comment.lower():
                        first_comment = f"{first_comment}\nBackup readiness gear: https://elesurvivor.com/"
                    print(f"[{ck.upper()}] FALLBACK: {story['title'][:70]}")
                prev_v = next((p.get("video_variant", "") for p in reversed(posted) if p.get("channel") == ck), "")
                channel_variants = ALL_VARIANTS + ["daily_60s_brief"] if ck == "mwnd" else ALL_VARIANTS
                avail_v = [v for v in channel_variants if v not in used_variants_this_run and v != prev_v] or [v for v in channel_variants if v not in used_variants_this_run] or channel_variants
                top_v = ch_strat.get("top_variant")
                if ck == "mwnd" and "daily_60s_brief" in avail_v and random.random() < 0.55:
                    variant = "daily_60s_brief"
                elif top_v in avail_v and random.random() < 0.50:
                    variant = top_v
                else:
                    cand_v = pick_video_variant(story, prev_v)
                    variant = cand_v if cand_v in avail_v else random.choice(avail_v)
                used_variants_this_run.add(variant)
                script = adapt_script_to_variant(variant, script, story, report)
            layout_scores_path = Path("data/layout_scores.json")
            layout_scores = json.loads(layout_scores_path.read_text(encoding="utf-8")) if layout_scores_path.exists() else {}
            layout_variant, layout_mode = pick_layout_variant(ck, layout_scores, posted)
            dna_path = Path("data/layout_dna.json")
            dna_store = json.loads(dna_path.read_text(encoding="utf-8")) if dna_path.exists() else {}
            dna_log_path = Path("data/reel_dna_log.json")
            dna_log = json.loads(dna_log_path.read_text(encoding="utf-8")) if dna_log_path.exists() else []
            q_dna = (q_item or {}).get("dna_id", "") if q_item else ""
            if q_dna and q_dna in (dna_store.get("genomes") or {}):
                dna_id = q_dna
                dna_genes = (dna_store["genomes"][q_dna] or {}).get("genes") or {}
                dna_mode = "ai_queue_override"
            else:
                dna_id, dna_genes, dna_mode = pick_dna_genome(ck, dna_store, dna_log)
            script["layout_variant"] = layout_variant
            script["dna_id"] = dna_id
            print(f"  Variant: {variant} | Layout: {layout_variant} ({layout_mode}) | DNA: {dna_id} ({dna_mode})")
            cat_tag = re.sub(r"[^A-Za-z0-9]", "", story.get("category", "")) or "USNews"
            caption = sanitize_reel_caption(caption, fallback_headline=story.get("title", ""), cat_tag=cat_tag)
            first_comment = sanitize_first_comment(first_comment, article_url, allow_gear)
            script_path = out_dir / f"{ck}_auto_script.json"
            script_path.write_text(json.dumps(script, indent=2, ensure_ascii=False), encoding="utf-8")

            if args.dry_run:
                continue

            subprocess.run(["python3", "scripts/tts_kokoro.py", "--download-models", "--script", str(script_path),
                            "--voice", ch["kokoro_voice"], "--speed", str(ch["kokoro_speed"]), "--out-dir", "out"], check=True)
            wav_path = out_dir / f"{ck}_narration.wav"
            timings = json.loads((out_dir / f"{ck}_timings.json").read_text())
            for sc, tm in zip(script["scenes"], timings["scenes"]):
                sc["duration"] = tm["duration"]
            duration_sec = round(sum(float(tm.get("duration", 0)) for tm in timings.get("scenes", [])), 2)
            script_path.write_text(json.dumps(script, indent=2, ensure_ascii=False), encoding="utf-8")

            mp4_path = out_dir / f"{ck}_{int(time.time())}.mp4"
            broll_base = out_dir / f"{ck}_broll.mp4"
            for old_c in out_dir.glob(f"{ck}_broll_*.mp4"):
                old_c.unlink(missing_ok=True)
            subprocess.run(["python3", "scripts/fetch_broll.py", "--channel", ck, "--headline", story["title"], "--out", str(broll_base), "--count", "3"], check=False)
            clips = sorted(p for p in out_dir.glob(f"{ck}_broll_*.mp4") if p.stat().st_size > 180_000)
            render_cmd = ["python3", "scripts/render_reel.py", "--channel", ck, "--script", str(script_path),
                          "--layout-variant", layout_variant, "--dna-id", dna_id,
                          "--audio", str(wav_path), "--out", str(mp4_path)]
            if clips:
                render_cmd += ["--broll-list", ",".join(str(c) for c in clips)]
            subprocess.run(render_cmd, check=True)

            if comp_key and os.environ.get("GH_TOKEN"):
                video_url = upload_mp4_to_release(mp4_path)
                print(f"  [UPLOADED] {video_url}")
                pub = mcp_exec(comp_key, "FACEBOOK_PUBLISH_PAGE_REEL", {
                    "page_id": ch["page_id"],
                    "file_url": video_url,
                    "title": story["title"][:255],
                    "description": caption,
                    "video_state": "PUBLISHED",
                })
                post_id = ""
                try:
                    inner = json.loads(pub["result"]["content"][0]["text"])
                    pdata = inner["data"]["results"][0]["response"]["data"]
                    post_id = str(pdata.get("id") or pdata.get("video_id") or "")
                except Exception:
                    pass
                print(f"  [PUBLISHED REEL] post_id={post_id}")
                if post_id:
                    clean_comment = ""
                    link_prob = warmup["link_comment_prob"]
                    if link_prob >= 1.0 or (link_prob > 0.0 and random.random() < link_prob):
                        clean_comment = re.sub(r"(https?://[^\s]+?)[.,!?;:]+(?=\s|$)", r"\1", first_comment).strip()
                        delay_s = random.randint(10, 1800)  # Random 10 seconds to 30 minutes
                        target_ts = time.time() + delay_s
                        pending_comments.append((target_ts, ck, ch["page_id"], post_id, clean_comment, delay_s))
                        print(f"  [COMMENT QUEUED] will post in {delay_s}s (~{delay_s/60:.1f}m) for natural timing")
                    else:
                        print(f"  [WARMUP] Skipping first-comment outbound link for {ck.upper()} (prob={link_prob})")
                    posted.append({
                        "channel": ck, "page_id": ch["page_id"], "post_id": post_id,
                        "story_url": story["url"], "article_url": article_url, "title": story["title"],
                        "category": story.get("category", ""),
                        "variant": script.get("variant", "breaking_explainer"),
                        "hook": (script.get("scenes") or [{}])[0].get("headline", ""),
                        "hook_narration": (script.get("scenes") or [{}])[0].get("narration", ""),
                        "duration_sec": duration_sec,
                        "pacing": pacing_key,
                        "outro_style": outro_key,
                        "caption_style": cap_name, "comment_style": com_name, "video_variant": variant,
                        "layout_variant": layout_variant, "layout_mode": layout_mode,
                        "dna_id": dna_id, "dna_mode": dna_mode,
                        "first_comment_text": clean_comment,
                        "posted_at": datetime.now(timezone.utc).isoformat()
                    })
                    posted = prune_timestamped_records(posted, ts_keys=("posted_at",), retention_days=90, max_items=1000)
                    posted_path.write_text(json.dumps(posted, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
                    dna_log.append({
                        "channel": ck,
                        "post_id": post_id,
                        "title": story["title"],
                        "dna_id": dna_id,
                        "dna_mode": dna_mode,
                        "genes": dna_genes,
                        "posted_at": datetime.now(timezone.utc).isoformat(),
                    })
                    dna_log_path.write_text(json.dumps(dna_log[-300:], indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
                else:
                    print(f"  [PUBLISH FAILED] {ck.upper()} returned empty post_id; skipping posted_reels.json log")

            # Clean up local intermediate render/audio/broll files for this channel
            if not args.dry_run:
                for tmp_f in (
                    mp4_path,
                    wav_path,
                    out_dir / f"{ck}_timings.json",
                    out_dir / f"{ck}_auto_script.json",
                    *out_dir.glob(f"{ck}_broll_*.mp4"),
                ):
                    try:
                        tmp_f.unlink(missing_ok=True)
                    except Exception:
                        pass


        except Exception as exc:
            print(f"[{ck.upper()}] [CHANNEL ERROR] {exc}")
    if os.environ.get("GH_TOKEN") and not args.dry_run:
        cleanup_old_release_assets(max_age_hours=24)

    if pending_comments and comp_key and not args.dry_run:
        pending_comments.sort(key=lambda x: x[0])
        for target_ts, ck, page_id, pid, cmsg, orig_delay in pending_comments:
            rem = target_ts - time.time()
            if rem > 0:
                print(f"[{ck.upper()}] Waiting {int(rem)}s before natural first comment...")
                time.sleep(rem)
            try:
                post_first_comment(comp_key, ck, page_id, pid, cmsg, orig_delay, posted, posted_path)
            except Exception as exc:
                print(f"[{ck.upper()}] [COMMENT ERROR] {exc}")


if __name__ == "__main__":
    main()
