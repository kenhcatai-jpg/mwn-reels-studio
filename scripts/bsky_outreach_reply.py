#!/usr/bin/env python3
"""
Bluesky Natural Outreach Reply Engine for MWN (@mwnwire.live).

Safety & Anti-Spam Guardrails:
- Randomized natural daily volume of 2 to 5 replies per U.S. Eastern day (seeded per day)
  distributed probabilistically across U.S. active-hour slots (07:00-23:59 ET) with jitter.
- Hard ceiling of 5 replies per rolling 24 hours and minimum 2.5-hour spacing between replies.
- Strict 7-day cooldown per author DID and handle; never reply to the same post/thread twice or own handle/DID.
- Target fresh English posts (< 3h old) via app.bsky.feed.searchPosts with real engagement
  (likeCount >= 15 or repostCount >= 5), excluding drama, insults, giveaways, and spam.
- 6 genuinely distinct human reply angles with non-repeating rotation and last-10 DO-NOT-REPEAT
  prompt conditioning, plus hard programmatic anti-AI / zero-link validator (retry up to 2x,
  else skip — never post a robotic fallback).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import random
import re
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

try:
    from zoneinfo import ZoneInfo

    US_TZ: Any = ZoneInfo("America/New_York")
except Exception:
    US_TZ = timezone(timedelta(hours=-5))

UA = "Mozilla/5.0 (compatible; Google-Agent; +https://developers.google.com/crawling/docs/crawlers-fetchers/google-agent)"
SITE_BASE = "https://mwnwire.live"
BSKY_PDS = "https://bsky.social/xrpc"
BSKY_PUBLIC_API = "https://public.api.bsky.app/xrpc"
WHATS_HOT_FEED_URI = "at://did:plc:z72i7hdynmk6r22z27h6tvur/app.bsky.feed.generator/whats-hot"

OUTREACH_LOG_PATH = Path("data/bsky_outreach_log.json")
OWN_HANDLES = {"mwnwire.live", "www.mwnwire.live"}

DAILY_MIN_REPLIES = 2
DAILY_MAX_REPLIES = 5
MAX_REPLIES_24H = 5
MIN_COOLDOWN_HOURS = 2.5
AUTHOR_COOLDOWN_DAYS = 7
OUTREACH_JITTER_MAX_SEC = 180
US_ACTIVE_START_HOUR = 7
US_ACTIVE_END_HOUR = 24
# 6 daily UTC cron slots from bluesky-6x-daily.yml grouped by America/New_York day
US_SLOT_UTC_OFFSETS = (
    (0, 12, 30),
    (0, 15, 30),
    (0, 18, 30),
    (0, 21, 30),
    (1, 0, 30),
    (1, 3, 30),
)
MAX_POST_AGE_HOURS = 3.0
MIN_LIKE_COUNT = 15
MIN_REPOST_COUNT = 5
MIN_GRAPHEMES = 55
MAX_GRAPHEMES = 210
MAX_GENERATION_ATTEMPTS = 3

GEMINI_KEYS = list(dict.fromkeys(
    k.strip()
    for k in (os.environ.get("GEMINI_API_KEYS", "") or os.environ.get("GEMINI_API_KEY", "")).split(",")
    if k.strip()
))
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-3.8-flash")
GEMINI_MODELS = list(dict.fromkeys([GEMINI_MODEL, "gemini-3.8-flash", "gemini-3.6-flash", "gemini-3.5-flash-lite"]))
KEY_IDX = {m: 0 for m in GEMINI_MODELS}

SEARCH_QUERIES = (
    "power grid",
    "Federal Reserve",
    "electricity prices",
    "tariffs",
    "Senate bill",
    "Supreme Court",
    "data center",
    "semiconductors",
    "severe weather",
    "inflation",
    "mortgage rates",
    "wildfire",
)

# 6 genuinely distinct human reply angles (>= 5 required) so consecutive replies never share cadence.
VOICE_ANGLES: dict[str, dict[str, Any]] = {
    "concrete_stat": {
        "label": "Overlooked Concrete Stat",
        "is_question": False,
        "instruction": (
            "Add one overlooked concrete figure, date, or specific agency/state detail from the verified news "
            "context below that sharpens the discussion. Sound like a well-read reader dropping a quick fact, "
            "not a reporter writing a headline. Declarative sentence(s) only, no question mark."
        ),
    },
    "dry_observation": {
        "label": "Understated Dry Observation",
        "is_question": False,
        "instruction": (
            "Make one understated, slightly dry, plainspoken human observation about how this actually plays out "
            "in practice or the quiet catch buried in it. Stay calm and grounded, never preachy or snarky. "
            "Declarative sentence(s) only, no question mark."
        ),
    },
    "pointed_question": {
        "label": "Short Pointed Question",
        "is_question": True,
        "instruction": (
            "Ask ONE short, pointed, genuinely curious follow-up question about a specific mechanism, timeline, "
            "or who ends up eating the cost. Never use generic openers or 'What do you think?' / 'Do you believe?'. "
            "End with a single question mark."
        ),
    },
    "household_ripple": {
        "label": "Everyday Household Ripple",
        "is_question": False,
        "instruction": (
            "Point out the concrete everyday ripple effect for an ordinary household, commuter, utility customer, "
            "or small business owner. Keep it tangible and specific rather than abstract macro commentary. "
            "Declarative sentence(s) only, no question mark."
        ),
    },
    "timeline_contrast": {
        "label": "Brief Timeline Contrast",
        "is_question": False,
        "instruction": (
            "Offer a brief, grounded contrast with how this looked a year or two ago, or with the last policy/market "
            "cycle, in 1-2 conversational sentences. Avoid textbook phrasing. Declarative sentence(s) only, no question mark."
        ),
    },
    "local_bottleneck": {
        "label": "Practical Ground-Level Bottleneck",
        "is_question": False,
        "instruction": (
            "Note the practical real-world bottleneck on the ground (permitting, grid capacity, local budgets, "
            "supply lead times, or enforcement) that usually decides whether this works. Plain conversational prose, "
            "declarative sentence(s) only, no question mark."
        ),
    },
}

QUESTION_STYLE_IDS = {k for k, v in VOICE_ANGLES.items() if v.get("is_question")}

FORBIDDEN_PROMO_SUBSTRINGS = (
    "http",
    "www",
    ".live",
    ".com",
    ".org",
    ".net",
    ".io",
    ".gov",
    "mwnwire",
    "elesurvivor",
    "follow",
    "subscribe",
    "read more",
    "check out",
    "link in bio",
    "click here",
)

DOMAIN_OR_URL_RE = re.compile(
    r"(?:https?://|www\.|\b[a-z0-9-]{2,}\.(?:com|org|net|io|live|gov|edu|news|tv|info|biz|substack|bsky\.social)\b)",
    re.IGNORECASE,
)

BANNED_AI_CLICHES = (
    "great point",
    "spot on",
    "so true",
    "well said",
    "this is huge",
    "crucial",
    "underscores",
    "underscore",
    "highlights the",
    "delve",
    "landscape",
    "tapestry",
    "worth noting",
    "in today",
    "game-changer",
    "game changer",
    "navigating",
    "moreover",
    "furthermore",
    "testament",
    "resonate",
    "stark reminder",
    "raises important questions",
    "remains to be seen",
    "not just",
    "it is not about",
    "it's not about",
    "its not about",
    "thanks for sharing",
    "interesting perspective",
    "couldn't agree more",
    "food for thought",
    "time will tell",
    "what do you think",
    "what's your take",
    "whats your take",
    "do you think",
    "do you believe",
)

TOXIC_OR_SPAM_RE = re.compile(
    r"\b(?:"
    r"giveaway|retweet to win|repost to win|follow and repost|follow back|f4f|l4l|"
    r"airdrop|memecoin|pump\.fun|cashapp|venmo|onlyfans|dm me|link in bio|"
    r"whatsapp|telegram|promo code|discount code|"
    r"idiot|moron|imbecile|scumbag|loser|clown|dumbass|jackass|dipshit|"
    r"libtard|magat|trumptard|demrat|groomer|kill yourself|kys|stfu|gtfo|burn in hell|"
    r"am i the asshole|aita|cheated on me"
    r")\b"
    r"|my (?:ex|boyfriend|girlfriend|husband|wife|fiance|fianc[eé]e)\b",
    re.IGNORECASE,
)

NEWS_SIGNAL_RE = re.compile(
    r"\b(?:"
    r"grid|power|outage|utility|utilities|electric|electricity|energy|solar|nuclear|gas|oil|"
    r"fed|federal reserve|inflation|tariff|tariffs|rates|mortgage|housing|rent|jobs|wages|gdp|treasury|bond|"
    r"senate|congress|white house|u\.s\. house|house bill|house committee|house speaker|supreme court|scotus|bill|legislation|regulator|fda|epa|fcc|ftc|sec|"
    r"ai|chip|chips|semiconductor|semiconductors|nvidia|data center|cyber|hack|breach|"
    r"storm|weather|nws|hurricane|tornado|flood|wildfire|drought|heatwave|freeze|blackout|"
    r"texas|california|florida|new york|midwest|u\.s\.|united states|american|economy|market|manufacturer|manufacturers"
    r")\b",
    re.IGNORECASE,
)

ABBREV_PROTECT_RE = re.compile(
    r"\b(?:U\.S|U\.K|E\.U|D\.C|Dr|Mr|Ms|Mrs|Sen|Rep|Gov|Pres|Gen|vs|e\.g|i\.e|a\.m|p\.m|Inc|Corp|Co|No|St|Jan|Feb|Aug|Sept|Oct|Nov|Dec)\.",
    re.IGNORECASE,
)

DRY_RUN_FALLBACK_POSTS = [
    {
        "uri": "at://did:plc:samplegrid0001/app.bsky.feed.post/dryrun01",
        "cid": "bafyreibdryrun01",
        "likeCount": 42,
        "repostCount": 11,
        "author": {"did": "did:plc:samplegrid0001", "handle": "gridwatcher.example"},
        "record": {
            "text": "Regional grid operators keep warning that winter peak demand and data center load are colliding faster than new transmission lines get permitted.",
            "langs": ["en"],
            "createdAt": "",
        },
    },
    {
        "uri": "at://did:plc:sampleecon0002/app.bsky.feed.post/dryrun02",
        "cid": "bafyreibdryrun02",
        "likeCount": 31,
        "repostCount": 8,
        "author": {"did": "did:plc:sampleecon0002", "handle": "macrodesk.example"},
        "record": {
            "text": "Small manufacturers say tariff pass-through is showing up in component quotes months before it ever hits headline CPI numbers.",
            "langs": ["en"],
            "createdAt": "",
        },
    },
]

STOPWORDS = {
    "the", "and", "for", "with", "that", "this", "from", "into", "over", "after",
    "about", "more", "than", "have", "has", "had", "been", "were", "was", "are",
    "will", "would", "could", "should", "what", "when", "where", "which", "their",
    "there", "they", "them", "says", "said", "just", "now", "how", "why", "who",
    "its", "his", "her", "our", "out", "all", "but", "not", "can", "may", "one",
    "two", "new", "year", "years", "day", "days", "week", "month", "first", "last",
}


def count_graphemes(text: str) -> int:
    """Estimate Unicode extended grapheme cluster count without external dependencies."""
    if not text:
        return 0
    count = 0
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        count += 1
        i += 1
        if 0x1F1E6 <= ord(ch) <= 0x1F1FF and i < n and 0x1F1E6 <= ord(text[i]) <= 0x1F1FF:
            i += 1
        while i < n:
            nxt = text[i]
            cat = unicodedata.category(nxt)
            if cat in ("Mn", "Mc", "Me") or nxt in ("\u200d", "\ufe0e", "\ufe0f") or 0x1F3FB <= ord(nxt) <= 0x1F3FF:
                i += 1
                if nxt == "\u200d" and i < n:
                    i += 1
                continue
            break
    return count


def contains_emoji(text: str) -> bool:
    """Return True if text contains emoji, pictographs, variation selectors, or flag pairs."""
    for ch in text or "":
        cp = ord(ch)
        if (
            0x1F1E6 <= cp <= 0x1F1FF
            or 0x1F300 <= cp <= 0x1FAFF
            or 0x2600 <= cp <= 0x27BF
            or 0x2300 <= cp <= 0x23FF
            or cp in (0xFE0F, 0x200D, 0x20E3)
        ):
            return True
    return False


def parse_iso_ts(val: Any) -> datetime | None:
    if not isinstance(val, str) or not val.strip():
        return None
    raw = val.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        return None


def http_json(
    url: str,
    data: dict | None = None,
    headers: dict | None = None,
    method: str | None = None,
    timeout: int = 25,
) -> dict:
    hdrs = {"User-Agent": UA, "Accept": "application/json"}
    if headers:
        hdrs.update(headers)
    body = None
    if data is not None:
        body = json.dumps(data).encode("utf-8")
        hdrs["Content-Type"] = "application/json"
    req = urllib.request.Request(
        url,
        data=body,
        method=method or ("POST" if data is not None else "GET"),
        headers=hdrs,
    )
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def bsky_login(identifier: str, app_password: str) -> dict:
    return http_json(
        f"{BSKY_PDS}/com.atproto.server.createSession",
        {"identifier": identifier, "password": app_password},
    )


def extract_gemini_text(data: dict) -> str:
    cand = (data.get("candidates") or [{}])[0]
    parts = cand.get("content", {}).get("parts") or []
    return " ".join(
        p.get("text", "").strip() for p in parts if not p.get("thought") and p.get("text")
    ).strip()


def load_outreach_log(path: Path = OUTREACH_LOG_PATH) -> list[dict]:
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        return [item for item in data if isinstance(item, dict)] if isinstance(data, list) else []
    except Exception:
        return []


def save_outreach_log(entries: list[dict], path: Path = OUTREACH_LOG_PATH) -> None:
    try:
        from cleanup_storage import prune_timestamped_records
        entries = prune_timestamped_records(entries, ts_keys=("posted_at",), retention_days=90, max_items=500)
    except Exception:
        entries = entries[-500:]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(entries, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def get_daily_outreach_target(et_date_str: str) -> int:
    """Return deterministic randomized daily reply target in [2, 5] for a U.S. Eastern date."""
    digest = hashlib.sha256(f"mwn-bsky-outreach-v2:{et_date_str}".encode("utf-8")).hexdigest()
    rng = random.Random(int(digest[:16], 16))
    return rng.randint(DAILY_MIN_REPLIES, DAILY_MAX_REPLIES)


def count_replies_on_et_date(log_entries: list[dict], et_date: date) -> int:
    """Count logged outreach replies posted on the given America/New_York calendar date."""
    total = 0
    for entry in log_entries:
        if not isinstance(entry, dict):
            continue
        ts = parse_iso_ts(entry.get("posted_at"))
        if ts is not None and ts.astimezone(US_TZ).date() == et_date:
            total += 1
    return total


def remaining_us_slots_today(now_utc: datetime) -> int:
    """Count remaining scheduled outreach slots (including current slot window) for today's ET date."""
    now_et = now_utc.astimezone(US_TZ)
    et_date = now_et.date()
    grace_cutoff = now_et - timedelta(minutes=45)
    remaining = 0
    for day_off, hh, mm in US_SLOT_UTC_OFFSETS:
        slot_utc = datetime(
            et_date.year, et_date.month, et_date.day, hh, mm, tzinfo=timezone.utc
        ) + timedelta(days=day_off)
        if slot_utc.astimezone(US_TZ) >= grace_cutoff:
            remaining += 1
    return max(1, remaining)


def check_rate_limits(log_entries: list[dict], now_utc: datetime) -> tuple[bool, str]:
    """Enforce max 5 replies per 24h and minimum 2.5h spacing between replies."""
    recent_24h = 0
    latest_ts: datetime | None = None
    for entry in log_entries:
        if not isinstance(entry, dict):
            continue
        ts = parse_iso_ts(entry.get("posted_at"))
        if ts is None:
            continue
        age_sec = (now_utc - ts).total_seconds()
        if age_sec < -300:
            continue
        if age_sec < 24 * 3600:
            recent_24h += 1
        if latest_ts is None or ts > latest_ts:
            latest_ts = ts

    if recent_24h >= MAX_REPLIES_24H:
        return False, f"daily_cap_reached({recent_24h}/{MAX_REPLIES_24H})"
    if latest_ts is not None:
        elapsed_hours = (now_utc - latest_ts).total_seconds() / 3600.0
        if elapsed_hours < MIN_COOLDOWN_HOURS:
            return False, f"cooldown_active({elapsed_hours:.2f}h<{MIN_COOLDOWN_HOURS}h)"
    return True, "ok"


def should_run_outreach_slot(
    log_entries: list[dict],
    now_utc: datetime,
    force_run: bool = False,
    rng: random.Random | None = None,
) -> tuple[bool, str]:
    """Gate slot on 24h/2.5h hard caps, U.S. waking hours, and randomized 2-5/day pacing."""
    allowed, limit_reason = check_rate_limits(log_entries, now_utc)
    if not allowed:
        return False, limit_reason

    now_et = now_utc.astimezone(US_TZ)
    if not force_run and not (US_ACTIVE_START_HOUR <= now_et.hour < US_ACTIVE_END_HOUR):
        return False, f"outside_us_active_hours({now_et.strftime('%H:%M')})"

    et_date = now_et.date()
    daily_target = get_daily_outreach_target(et_date.isoformat())
    replies_today = count_replies_on_et_date(log_entries, et_date)

    if not force_run and replies_today >= daily_target:
        return False, f"daily_target_reached({replies_today}/{daily_target})"
    if force_run:
        return True, f"forced(today={replies_today},target={daily_target})"

    rem_slots = remaining_us_slots_today(now_utc)
    needed = max(0, daily_target - replies_today)
    run_prob = min(1.0, needed / rem_slots)
    r = rng or random
    if r.random() > run_prob:
        return (
            False,
            f"randomized_pacing_skip(prob={run_prob:.2f},today={replies_today}/{daily_target},rem={rem_slots})",
        )
    return True, f"ok(prob={run_prob:.2f},today={replies_today}/{daily_target},rem={rem_slots})"


def is_eligible_target_history(
    post_uri: str,
    author_did: str,
    author_handle: str,
    own_did: str,
    own_handles: set[str],
    log_entries: list[dict],
    now_utc: datetime,
    root_uri: str = "",
) -> tuple[bool, str]:
    """Enforce never-reply-twice (post/thread), never-reply-self, and strict 7-day per-author DID/handle cooldown."""
    norm_handle = (author_handle or "").strip().lower().lstrip("@")
    if own_did and author_did == own_did:
        return False, "own_did"
    if norm_handle and norm_handle in {h.lower().lstrip("@") for h in own_handles if h}:
        return False, "own_handle"
    if not post_uri or not author_did:
        return False, "missing_uri_or_did"

    cooldown_sec = AUTHOR_COOLDOWN_DAYS * 86400
    for entry in log_entries:
        if not isinstance(entry, dict):
            continue
        entry_post_uri = entry.get("post_uri")
        entry_root_uri = entry.get("root_uri")
        if entry_post_uri == post_uri or (root_uri and root_uri in (entry_post_uri, entry_root_uri)):
            return False, "already_replied_post"
        entry_handle = str(entry.get("author_handle") or "").strip().lower().lstrip("@")
        same_author = entry.get("author_did") == author_did or (bool(norm_handle) and entry_handle == norm_handle)
        if same_author:
            ts = parse_iso_ts(entry.get("posted_at"))
            if ts is None or (now_utc - ts).total_seconds() < cooldown_sec:
                return False, "author_7d_cooldown"
    return True, "ok"


def is_eligible_candidate_post(post: dict, now_utc: datetime) -> tuple[bool, str]:
    """Filter app.bsky.feed.searchPosts items for fresh, high-signal English U.S. news/policy/tech/weather posts."""
    if not isinstance(post, dict):
        return False, "invalid_post"
    rec = post.get("record")
    if not isinstance(rec, dict):
        return False, "missing_record"
    if rec.get("reply"):
        return False, "is_reply"

    text = str(rec.get("text") or "").strip()
    if len(text) < 45:
        return False, "too_short"

    langs = rec.get("langs")
    if isinstance(langs, list) and langs:
        if not any(str(lg).lower().startswith("en") for lg in langs):
            return False, "non_english_lang"
    else:
        ascii_letters = sum(1 for ch in text if "a" <= ch.lower() <= "z")
        if ascii_letters < max(20, int(len(text) * 0.55)):
            return False, "non_english_heuristic"

    created = parse_iso_ts(rec.get("createdAt")) or parse_iso_ts(post.get("indexedAt"))
    if created is None:
        return False, "missing_timestamp"
    age_hours = (now_utc - created).total_seconds() / 3600.0
    if age_hours < -0.1 or age_hours >= MAX_POST_AGE_HOURS:
        return False, f"stale_or_future({age_hours:.2f}h)"

    likes = int(post.get("likeCount") or 0)
    reposts = int(post.get("repostCount") or 0)
    if likes < MIN_LIKE_COUNT and reposts < MIN_REPOST_COUNT:
        return False, f"low_engagement(likes={likes},reposts={reposts})"

    if text.count("#") > 3 or len(re.findall(r"https?://", text, re.IGNORECASE)) > 2:
        return False, "promo_or_hashtag_spam"
    if TOXIC_OR_SPAM_RE.search(text):
        return False, "toxic_drama_or_spam"
    if not NEWS_SIGNAL_RE.search(text):
        return False, "off_topic_no_news_signal"

    return True, "ok"


def _opener_key(text: str) -> str:
    words = re.findall(r"[a-z0-9']+", (text or "").lower())
    return " ".join(words[:2])


def _split_sentences(text: str) -> list[str]:
    protected = ABBREV_PROTECT_RE.sub(lambda m: m.group(0).replace(".", "<DOT>"), text.strip())
    protected = re.sub(r"(\d)\.(\d)", r"\1<DOT>\2", protected)
    raw_parts = re.split(r"(?<=[.!?])\s+", protected)
    return [p.replace("<DOT>", ".").strip() for p in raw_parts if p.strip()]


def validate_outreach_reply(
    text: str,
    style_id: str,
    recent_replies: list[str] | None = None,
) -> tuple[bool, str]:
    """Hard programmatic anti-AI, zero-promo, and naturalness gate."""
    raw = (text or "").strip()
    if not raw:
        return False, "empty"
    if "\n" in raw or "\r" in raw:
        return False, "multiline_not_allowed"

    g_len = count_graphemes(raw)
    if g_len < MIN_GRAPHEMES:
        return False, f"too_short({g_len}<{MIN_GRAPHEMES})"
    if g_len > MAX_GRAPHEMES:
        return False, f"too_long({g_len}>{MAX_GRAPHEMES})"

    if "#" in raw:
        return False, "contains_hashtag"
    if contains_emoji(raw):
        return False, "contains_emoji"

    low = raw.lower()
    for tok in FORBIDDEN_PROMO_SUBSTRINGS:
        if tok in low:
            return False, f"forbidden_promo:{tok}"
    if DOMAIN_OR_URL_RE.search(low):
        return False, "forbidden_url_or_domain"

    for cliche in BANNED_AI_CLICHES:
        if cliche in low:
            return False, f"ai_cliche:{cliche}"

    if "\u2014" in raw or "--" in raw or "\u2013" in raw:
        return False, "anti_ai_dash"
    if ";" in raw:
        return False, "anti_ai_semicolon"
    if re.search(r":(?:\s|$)", raw):
        return False, "anti_ai_colon_header"
    if re.match(r"^(?:[-*\u2022]|\d+[.)])\s", raw):
        return False, "bullet_point"
    if any(mk in raw for mk in ("**", "__", "`", "##")):
        return False, "markdown_syntax"

    sentences = _split_sentences(raw)
    if not (1 <= len(sentences) <= 2):
        return False, f"sentence_count({len(sentences)})"

    if style_id in QUESTION_STYLE_IDS:
        if raw.count("?") != 1 or not raw.endswith("?"):
            return False, "question_style_requires_single_trailing_question"
    else:
        if "?" in raw:
            return False, "non_question_style_forbids_question_mark"

    if recent_replies:
        cur_opener = _opener_key(raw)
        if cur_opener and any(_opener_key(prev) == cur_opener for prev in recent_replies[-10:] if prev):
            return False, f"repeated_opener:{cur_opener}"

    return True, "ok"


def choose_next_style(
    log_entries: list[dict],
    has_news_match: bool = False,
    rng: random.Random | None = None,
) -> str:
    """Rotate across 5+ genuinely different angles without repeating consecutive styles or question cadence."""
    r = rng or random
    recent_entries = [e for e in log_entries if isinstance(e, dict)][-10:]
    last_style = str(recent_entries[-1].get("style_id") or "") if recent_entries else ""
    recent_styles = [str(e.get("style_id") or "") for e in recent_entries[-4:]]
    recent_texts = [str(e.get("reply_text") or "") for e in recent_entries[-2:]]
    recent_had_question = any("?" in t for t in recent_texts)

    eligible = [
        k for k in VOICE_ANGLES
        if k != last_style
        and (has_news_match or k != "concrete_stat")
        and not (recent_had_question and k in QUESTION_STYLE_IDS)
    ]
    if not eligible:
        eligible = [k for k in VOICE_ANGLES if k != last_style] or list(VOICE_ANGLES.keys())

    fresh_pool = [k for k in eligible if k not in recent_styles[-3:]]
    return r.choice(fresh_pool or eligible)


def _extract_tokens(text: str) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9]{3,}", (text or "").lower()) if w not in STOPWORDS}


def fetch_mwn_news_articles() -> list[dict]:
    try:
        data = http_json(f"{SITE_BASE}/data/news.json", timeout=12)
        arts = data.get("articles") or []
        return [a for a in arts[:40] if isinstance(a, dict)]
    except Exception as e:
        print(f"[BSKY OUTREACH] news.json fetch skipped: {e}")
        return []


def match_news_context(post_text: str, articles: list[dict]) -> dict | None:
    post_toks = _extract_tokens(post_text)
    if not post_toks or not articles:
        return None
    best_art: dict | None = None
    best_ov = 0
    for art in articles:
        title = str(art.get("title") or "")
        summary = str(art.get("summary") or "")
        art_toks = _extract_tokens(f"{title} {summary}")
        ov = len(post_toks & art_toks)
        if ov > best_ov:
            best_ov = ov
            best_art = art
    return best_art if best_ov >= 2 else None


def build_search_queries(articles: list[dict]) -> list[str]:
    queries = list(SEARCH_QUERIES)
    random.shuffle(queries)
    dynamic: list[str] = []
    for art in articles[:12]:
        cat = str(art.get("category") or "")
        if cat not in ("US & Canada", "Business", "Innovation", "Earth", "Readiness"):
            continue
        title = str(art.get("title") or "")
        nouns = re.findall(r"\b[A-Z][a-z]{3,}\b", title)
        if len(nouns) >= 2:
            q = f"{nouns[0]} {nouns[1]}"
            if q not in queries and q not in dynamic:
                dynamic.append(q)
    return (dynamic[:2] + queries)[:6]


def search_candidate_posts(
    jwt: str | None,
    queries: list[str],
    now_utc: datetime,
    allow_dry_run_fallback: bool = False,
) -> list[dict]:
    """Query app.bsky.feed.searchPosts (authenticated PDS when available; safe dry-run fallback otherwise)."""
    since_iso = (now_utc - timedelta(hours=MAX_POST_AGE_HOURS)).isoformat().replace("+00:00", "Z")
    headers = {"Authorization": f"Bearer {jwt}"} if jwt else None
    base = BSKY_PDS if jwt else BSKY_PUBLIC_API
    seen_uris: set[str] = set()
    posts: list[dict] = []

    for q in queries:
        qs = urllib.parse.urlencode({
            "q": q,
            "sort": "top",
            "lang": "en",
            "since": since_iso,
            "limit": 20,
        })
        try:
            res = http_json(f"{base}/app.bsky.feed.searchPosts?{qs}", headers=headers, timeout=15)
            for p in res.get("posts") or []:
                uri = p.get("uri")
                if uri and uri not in seen_uris:
                    seen_uris.add(uri)
                    posts.append(p)
        except Exception as e:
            print(f"[BSKY SEARCH WARN] query={q!r}: {e}")

    if not posts and allow_dry_run_fallback:
        try:
            qs = urllib.parse.urlencode({"feed": WHATS_HOT_FEED_URI, "limit": 40})
            res = http_json(f"{BSKY_PUBLIC_API}/app.bsky.feed.getFeed?{qs}", timeout=15)
            for item in res.get("feed") or []:
                if isinstance(item, dict) and isinstance(item.get("post"), dict) and not item.get("reason"):
                    p = item["post"]
                    uri = p.get("uri")
                    if uri and uri not in seen_uris:
                        seen_uris.add(uri)
                        posts.append(p)
        except Exception as e:
            print(f"[BSKY DRY-RUN FEED WARN] {e}")

    return posts


def ai_generate_outreach_reply(
    post_text: str,
    author_handle: str,
    style_id: str,
    recent_replies: list[str],
    news_match: dict | None = None,
) -> str | None:
    if not GEMINI_KEYS:
        print("[BSKY OUTREACH WARN] No GEMINI_API_KEYS configured; skipping.")
        return None

    angle = VOICE_ANGLES[style_id]
    recent_block = ""
    if recent_replies:
        bullets = "\n".join(f"- {r}" for r in recent_replies[-10:])
        recent_block = (
            "LAST 10 SENT REPLIES — DO NOT REPEAT ANY OF THESE OPENERS, PHRASING, OR SENTENCE CADENCE:\n"
            f"{bullets}\n\n"
        )

    news_block = ""
    if news_match:
        title = str(news_match.get("title") or "").strip()
        summary = str(news_match.get("summary") or "").strip()[:320]
        news_block = (
            "OPTIONAL VERIFIED FACT CONTEXT (only use a concrete detail if directly relevant; NEVER cite MWN or include any link/domain):\n"
            f"Title: {title}\nSummary: {summary}\n\n"
        )

    sys_prompt = (
        "You are a sharp, plainspoken American reader replying casually to a post on Bluesky.\n"
        f"REQUIRED ANGLE ({angle['label']}): {angle['instruction']}\n\n"
        + recent_block
        + "HARD CONSTRAINTS (ANY VIOLATION REJECTS THE REPLY):\n"
        "- Length: strictly 55 to 210 characters total, 1 to 2 short natural sentences on a single line.\n"
        "- Zero links, zero domains (.com, .live, .org, http, www), zero hashtags (#), zero emojis, zero self-promotion or follow/subscribe asks.\n"
        "- Sound completely human: NEVER use AI clichés ('great point', 'spot on', 'so true', 'well said', 'crucial', 'underscores', 'highlights the', 'delve', 'landscape', 'tapestry', 'worth noting', 'in today', 'game-changer', 'navigating', 'moreover', 'furthermore', 'testament', 'resonate', 'stark reminder', 'raises important questions', 'remains to be seen', 'not just', 'it is not about').\n"
        "- Plain punctuation ONLY: NO em-dashes (—), NO en-dashes (–), NO double hyphens (--), NO semicolons (;), NO colons (:), NO bullet lists, NO markdown.\n"
        "- Never invent statistics or facts not grounded in the post or verified context.\n"
        "- Return ONLY the reply text."
    )

    feedback = ""
    for attempt in range(MAX_GENERATION_ATTEMPTS):
        user_txt = (
            f"Author: @{author_handle}\n"
            f"Post: {post_text[:500]}\n\n"
            + news_block
            + (f"Previous draft rejected ({feedback}). Write a fresher, cleaner human reply." if feedback else "")
        )
        temp = min(0.95, 0.78 + attempt * 0.06)
        generated_raw = None

        for model in GEMINI_MODELS:
            gen_cfg: dict[str, Any] = {"temperature": temp, "maxOutputTokens": 1024}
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
                    txt = extract_gemini_text(res).strip().strip('"').strip()
                    if txt:
                        generated_raw = txt
                        break
                except urllib.error.HTTPError as e:
                    KEY_IDX[model] = idx + 1
                    print(f"[BSKY OUTREACH WARN] Gemini HTTP {e.code} model={model} key_idx={idx}")
                except Exception as e:
                    KEY_IDX[model] = idx + 1
                    print(f"[BSKY OUTREACH WARN] Gemini error model={model} key_idx={idx}: {e}")
                    if isinstance(e, (TimeoutError, urllib.error.URLError)):
                        break
            if generated_raw:
                break

        if not generated_raw:
            return None

        ok, reason = validate_outreach_reply(generated_raw, style_id=style_id, recent_replies=recent_replies)
        if ok:
            return generated_raw
        feedback = reason
        print(f"[BSKY OUTREACH REJECT attempt={attempt + 1}] style={style_id} reason={reason} text={generated_raw!r}")

    return None


def run_outreach(
    dry_run: bool = False,
    samples: int = 2,
    force_run: bool = False,
    immediate: bool = False,
    jitter_max_sec: int = OUTREACH_JITTER_MAX_SEC,
) -> list[dict]:
    now_utc = datetime.now(timezone.utc)
    log_entries = load_outreach_log(OUTREACH_LOG_PATH)

    if not dry_run:
        allowed, slot_reason = should_run_outreach_slot(log_entries, now_utc, force_run=force_run)
        if not allowed:
            print(f"[BSKY OUTREACH SKIP] {slot_reason}")
            return []
        print(f"[BSKY OUTREACH SLOT] {slot_reason}")
        if not immediate and jitter_max_sec > 0:
            jitter_sec = random.randint(0, int(jitter_max_sec))
            if jitter_sec > 0:
                print(f"[BSKY OUTREACH JITTER] Waiting {jitter_sec}s for natural timing...")
                time.sleep(jitter_sec)
                now_utc = datetime.now(timezone.utc)

    handle = os.environ.get("BSKY_HANDLE", "").strip()
    app_pw = os.environ.get("BSKY_APP_PASSWORD", "").strip()
    own_handles = set(OWN_HANDLES)
    if handle:
        own_handles.add(handle.lower().lstrip("@"))

    jwt = None
    own_did = ""
    if handle and app_pw:
        try:
            sess = bsky_login(handle, app_pw)
            jwt = sess.get("accessJwt")
            own_did = str(sess.get("did") or "")
        except Exception as e:
            if not dry_run:
                print(f"[BSKY OUTREACH WARN] Login failed: {e}")
                return []
            print(f"[BSKY OUTREACH DRY-RUN] Login unavailable ({e}); continuing unauthenticated.")
    elif not dry_run:
        print("[BSKY OUTREACH SKIP] BSKY_HANDLE or BSKY_APP_PASSWORD unset.")
        return []

    articles = fetch_mwn_news_articles()
    queries = build_search_queries(articles)
    raw_posts = search_candidate_posts(jwt, queries, now_utc, allow_dry_run_fallback=dry_run)

    eligible_posts: list[dict] = []
    for p in raw_posts:
        author = p.get("author") or {}
        rec = p.get("record") or {}
        p_uri = str(p.get("uri") or "")
        root_uri = str(((rec.get("reply") or {}).get("root") or {}).get("uri") or "")
        a_did = str(author.get("did") or "")
        a_handle = str(author.get("handle") or "")
        hist_ok, _ = is_eligible_target_history(
            p_uri, a_did, a_handle, own_did, own_handles, log_entries, now_utc, root_uri=root_uri
        )
        if not hist_ok:
            continue
        post_ok, _ = is_eligible_candidate_post(p, now_utc)
        if post_ok:
            eligible_posts.append(p)

    if dry_run and len(eligible_posts) < samples:
        for idx, fp in enumerate(DRY_RUN_FALLBACK_POSTS):
            clone = json.loads(json.dumps(fp))
            clone["record"]["createdAt"] = (now_utc - timedelta(minutes=35 + idx * 20)).isoformat().replace("+00:00", "Z")
            if all(ep.get("uri") != clone["uri"] for ep in eligible_posts):
                eligible_posts.append(clone)

    eligible_posts.sort(
        key=lambda p: int(p.get("likeCount") or 0) + 3 * int(p.get("repostCount") or 0),
        reverse=True,
    )

    if not eligible_posts:
        print("[BSKY OUTREACH] No qualifying fresh English posts matched filters.")
        return []

    target_count = max(1, samples) if dry_run else 1
    results: list[dict] = []
    working_log = list(log_entries)

    for post in eligible_posts:
        if len(results) >= target_count:
            break
        author = post.get("author") or {}
        post_uri = str(post.get("uri") or "")
        post_cid = str(post.get("cid") or "")
        author_did = str(author.get("did") or "")
        author_handle = str(author.get("handle") or "unknown")
        post_text = str((post.get("record") or {}).get("text") or "").strip()

        news_match = match_news_context(post_text, articles)
        style_id = choose_next_style(working_log, has_news_match=bool(news_match))
        recent_replies = [str(e.get("reply_text") or "") for e in working_log[-10:] if e.get("reply_text")]

        reply_text = ai_generate_outreach_reply(
            post_text=post_text,
            author_handle=author_handle,
            style_id=style_id,
            recent_replies=recent_replies,
            news_match=news_match,
        )
        if not reply_text:
            continue

        reply_uri = ""
        if not dry_run and jwt and own_did:
            time.sleep(random.randint(6, 20))
            rec = post.get("record") or {}
            root_ref = (rec.get("reply") or {}).get("root") or {"uri": post_uri, "cid": post_cid}
            parent_ref = {"uri": post_uri, "cid": post_cid}
            res = http_json(
                f"{BSKY_PDS}/com.atproto.repo.createRecord",
                {
                    "repo": own_did,
                    "collection": "app.bsky.feed.post",
                    "record": {
                        "$type": "app.bsky.feed.post",
                        "text": reply_text,
                        "reply": {"root": root_ref, "parent": parent_ref},
                        "langs": ["en"],
                        "createdAt": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
                    },
                },
                headers={"Authorization": f"Bearer {jwt}"},
            )
            reply_uri = str((res or {}).get("uri") or "")

        entry = {
            "post_uri": post_uri,
            "root_uri": str(((post.get("record") or {}).get("reply") or {}).get("root", {}).get("uri") or post_uri),
            "author_did": author_did,
            "author_handle": author_handle,
            "style_id": style_id,
            "reply_text": reply_text,
            "reply_uri": reply_uri,
            "posted_at": datetime.now(timezone.utc).isoformat(),
        }
        working_log.append(entry)
        results.append(entry)
        print(f"[BSKY OUTREACH {'DRY-RUN' if dry_run else 'POSTED'}] style={style_id} @{author_handle}")
        print(f"  Target: {post_text[:140]}")
        print(f"  Reply ({count_graphemes(reply_text)}g): {reply_text}")

    if not dry_run and results:
        save_outreach_log(working_log, OUTREACH_LOG_PATH)

    return results


def main() -> int:
    ap = argparse.ArgumentParser(description="Natural Bluesky outreach reply engine (2-5/day)")
    ap.add_argument("--dry-run", action="store_true", help="Generate sample outreach replies without posting or writing log.")
    ap.add_argument("--samples", type=int, default=2, help="Number of sample replies to generate in --dry-run mode.")
    ap.add_argument("--force-run", action="store_true", help="Bypass daily target/pacing skip (24h & 2.5h safety caps still enforced).")
    ap.add_argument("--immediate", action="store_true", help="Skip pre-search random jitter delay.")
    ap.add_argument("--jitter-max-sec", type=int, default=OUTREACH_JITTER_MAX_SEC, help="Max random pre-search jitter in seconds (default 180).")
    args = ap.parse_args()

    run_outreach(
        dry_run=args.dry_run,
        samples=args.samples,
        force_run=args.force_run,
        immediate=args.immediate,
        jitter_max_sec=max(0, args.jitter_max_sec),
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
