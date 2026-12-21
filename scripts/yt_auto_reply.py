#!/usr/bin/env python3
"""Selective, zero-link YouTube comment auto-reply engine for @mwnwire and @FoldedWorldv1.

Safety & Quality Guardrails:
- Reuses existing YouTube Data API OAuth2 refresh credentials configured in GitHub Actions:
  - @mwnwire (UC4FHLKLesqWHcQuDCQ_b9fw): YOUTUBE_CLIENT_ID / YOUTUBE_CLIENT_SECRET / YOUTUBE_REFRESH_TOKEN
  - @FoldedWorldv1 (UCNnfExCxLPsuV4cZ_C5Emog): YOUTUBE_CLIENT_ID / YOUTUBE_CLIENT_SECRET / YOUTUBE_REFRESH_TOKEN_FW
- Verifies OAuth scope (`https://www.googleapis.com/auth/youtube.force-ssl` required for
  `commentThreads.list` + `comments.insert`) and channel ownership (`channels.list?mine=true`)
  before scanning or replying.
- Strict multi-layer comment filter: skips own channel / pinned comments, already-replied
  threads (API + data/yt_replied_comments.json), comments > 72h old, spam/promo/URLs,
  low-effort (< 5 real words, emojis, 'first', 'nice', 'good video', 'lol'), and abusive/troll comments.
- Allows ONLY genuine viewer questions, substantive opinions, debate takes, or topic-specific
  remarks (>= 5 real words) relevant to the video.
- Strict pacing: max 1 reply per thread, max 6 replies per channel per 24h, max 2 replies per run
  with a natural 15-60s delay between replies.
- Zero-link natural reply gate: 1-2 sentences (<= 220 chars), no URLs/domains/hashtags,
  no generic bot templates, no repeated openers from the last 10 replies, and strict
  brand hygiene for @FoldedWorldv1 (never mentions MWN / mwnwire / BREAKING).
"""

from __future__ import annotations

import argparse
import json
import os
import random
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

try:
    from ops_rules import load_ops_rules
except Exception:  # pragma: no cover
    def load_ops_rules(*args: Any, **kwargs: Any) -> dict[str, Any]:
        return {}


UA = "MWN-YouTube-AutoReply/1.0"
OAUTH_TOKEN_URL = "https://oauth2.googleapis.com/token"
OAUTH_TOKENINFO_URL = "https://oauth2.googleapis.com/tokeninfo"
YT_API_BASE = "https://www.googleapis.com/youtube/v3"
REQUIRED_YT_SCOPE = "https://www.googleapis.com/auth/youtube.force-ssl"

DEFAULT_STATE_PATH = Path("data/yt_replied_comments.json")

MAX_COMMENT_AGE_HOURS = 72.0
MIN_REAL_WORDS = 5
MAX_REPLIES_PER_THREAD = 1
MAX_REPLIES_PER_CHANNEL_24H = 6
MAX_REPLIES_PER_RUN = 2
MIN_REPLY_DELAY_SEC = 15
MAX_REPLY_DELAY_SEC = 60
MIN_REPLY_CHARS = 20
MAX_REPLY_CHARS = 220
MAX_GENERATION_ATTEMPTS = 3
MAX_LOG_ITEMS = 1000

YOUTUBE_CHANNELS: dict[str, dict[str, Any]] = {
    "mwnwire": {
        "channel_id": "UC4FHLKLesqWHcQuDCQ_b9fw",
        "handle": "@mwnwire",
        "brand_name": "Meridian World News",
        "refresh_token_env": "YOUTUBE_REFRESH_TOKEN",
        "episodes_log_path": Path("data/youtube_episodes.json"),
        "is_satellite": False,
    },
    "folded_world": {
        "channel_id": "UCNnfExCxLPsuV4cZ_C5Emog",
        "handle": "@FoldedWorldv1",
        "brand_name": "Folded World",
        "refresh_token_env": "YOUTUBE_REFRESH_TOKEN_FW",
        "episodes_log_path": Path("data/folded_world_episodes.json"),
        "is_satellite": True,
    },
}

DEFAULT_SATELLITE_FORBIDDEN_TERMS = (
    "MWN",
    "Meridian World News",
    "mwnwire",
    "BREAKING",
    "NEWS FLASH",
    "LIVE ALERT",
)

GEMINI_MODELS = ("gemini-3.8-flash", "gemini-3.6-flash", "gemini-3.5-flash-lite")

REPLY_STYLES: dict[str, tuple[str, str]] = {
    "concrete_context": (
        "Concrete Context",
        "Address the viewer's point directly with one concrete fact, timeline detail, or mechanism "
        "from the video title/description in 1-2 short declarative sentences. No question mark.",
    ),
    "direct_take": (
        "Direct Editorial Take",
        "Give a sharp, plainspoken 1-2 sentence response directly answering what the viewer raised. "
        "No filler opening, no question mark.",
    ),
    "two_sides": (
        "Two Sides",
        "Briefly clarify the core tradeoff or second perspective in 1-2 calm, neutral declarative sentences. "
        "No question mark.",
    ),
    "followup_question": (
        "Natural Follow-Up",
        "Respond directly to the viewer's point in 1 crisp sentence, then add ONE short specific "
        "follow-up question tied to the topic. Never use 'Do you think...?' or 'What's your take?'.",
    ),
}
QUESTION_STYLE_IDS = {"followup_question"}
STATEMENT_STYLE_IDS = ("concrete_context", "direct_take", "two_sides")

URL_OR_DOMAIN_RE = re.compile(
    r"(?:https?://|www\.|\bhttps?\b|\bt\.me/|\bwa\.me/|\bbit\.ly/|\btinyurl\.com/|\byoutu\.be/|"
    r"\b[a-z0-9-]{2,}\.(?:com|live|org|net|io|gov|edu|co|us|me|ly|tv|info|biz|xyz|gg|ru|uk)\b)",
    re.IGNORECASE,
)

SPAM_PROMO_RE = re.compile(
    r"(?:"
    r"\bsub\s*4\s*sub\b|\bsub\s+for\s+sub\b|\bf4f\b|\bl4l\b|"
    r"\bcheck\s+(?:out\s+)?my\s+(?:channel|page|profile|video|bio)\b|"
    r"\bvisit\s+my\s+(?:channel|page|profile)\b|"
    r"\bsubscribe\s+to\s+my\b|\blink\s+in\s+(?:my\s+)?bio\b|"
    r"\bwhatsapp\b|\btelegram\b|\bcrypto\b|\bbitcoin\b|\bforex\b|\bairdrop\b|\bmemecoin\b|"
    r"\binvest\s+now\b|\bdm\s+me\b|\bdm\s+for\b|\bpromo(?:\s+code)?\b|\bdiscount\s+code\b|"
    r"\bcashapp\b|\bvenmo\b|\bonlyfans\b|\bfree\s+money\b|\bmake\s+money\b|\bpassive\s+income\b|"
    r"\bguaranteed\s+profit\b|\bsignal\s+group\b|\btrading\s+bot\b|\bclick\s+(?:here|my\s+profile)\b"
    r")",
    re.IGNORECASE,
)

ABUSE_TROLL_RE = re.compile(
    r"\b(?:"
    r"fuck|fucking|fucked|fucker|shit|bullshit|shithead|bitch|asshole|bastard|cunt|dickhead|"
    r"dumbass|jackass|dipshit|idiot|moron|imbecile|scumbag|loser|clown|retard|retarded|"
    r"stfu|gtfo|kys|kill\s+yourself|burn\s+in\s+hell|you\s+suck|shut\s+up|"
    r"trash\s+channel|garbage\s+channel|scam\s+channel|clickbait\s+trash|fake\s+news\s+bot|"
    r"propaganda\s+bot|paid\s+shill|libtard|magat|trumptard|demrat|aatankwadi|saale"
    r")\b",
    re.IGNORECASE,
)

GENERIC_BAIT_RE = re.compile(
    r"(?:"
    r"\bwho(?:'s|s|\s+is|\s+else\s+is)\s+watching\b|"
    r"\banyone\s+(?:else\s+)?watching\s+(?:this|in)\b|"
    r"\bnotification\s+squad\b|\bearly\s+squad\b|\bfirst\s+comment\b|"
    r"\bbefore\s+\d+\s+views\b|\bunder\s+\d+\s+views\b"
    r")",
    re.IGNORECASE,
)

GENERIC_PRAISE_FILLER_WORDS = {
    "a", "an", "and", "awesome", "amazing", "best", "bro", "channel", "comment",
    "content", "cool", "day", "early", "ever", "everyone", "fire", "first",
    "for", "good", "great", "guys", "here", "hi", "hello", "hey", "i", "in",
    "interesting", "is", "it", "keep", "like", "liked", "lmao", "lmfao", "lol",
    "love", "loved", "man", "much", "my", "nice", "of", "ok", "okay", "omg",
    "really", "so", "subscribe", "subscribed", "super", "thank", "thanks",
    "that", "the", "this", "to", "today", "top", "true", "up", "very",
    "video", "videos", "watch", "watching", "well", "with", "work", "wow",
    "yeah", "yes", "you", "your",
}

STOPWORDS = {
    "about", "after", "also", "and", "are", "been", "being", "but", "can", "could",
    "did", "does", "doing", "done", "each", "even", "for", "from", "get", "getting",
    "had", "has", "have", "having", "her", "here", "him", "his", "how", "into",
    "its", "just", "like", "many", "more", "most", "much", "not", "now", "one",
    "only", "other", "our", "out", "over", "said", "same", "say", "says", "see",
    "she", "should", "some", "still", "such", "than", "that", "the", "their",
    "them", "then", "there", "these", "they", "this", "those", "through", "too",
    "two", "under", "until", "very", "was", "way", "were", "what", "when", "where",
    "which", "while", "who", "why", "will", "with", "would", "you", "your",
}

DOMAIN_SIGNAL_RE = re.compile(
    r"\b(?:"
    r"grid|power|blackout|outage|transformer|transformers|substation|substations|utility|utilities|electric|electrical|electricity|"
    r"rate|rates|bill|bills|inflation|tariff|tariffs|fed|federal|reserve|interest|mortgage|"
    r"housing|rent|wage|wages|tax|taxes|debt|budget|economy|economic|market|markets|stock|"
    r"chip|chips|semiconductor|semiconductors|nvidia|tesla|spacex|apple|google|meta|amazon|"
    r"ai|data\s*center|energy|nuclear|solar|wind|gas|oil|battery|batteries|backup|generator|"
    r"steel|copper|bottleneck|shortage|infrastructure|pipeline|refinery|port|shipping|"
    r"storm|hurricane|tornado|wildfire|flood|freeze|winter|weather|climate|water|drought|"
    r"senate|congress|court|law|rule|policy|ban|merger|antitrust|doj|ftc|sec|fda|epa|"
    r"supply|chain|export|import|trade|china|europe|taiwan|russia|ukraine|cost|costs|price|prices|"
    r"insurance|healthcare|medicaid|social\s+security|jobs|worker|workers|layoffs|factory|factories|manufacturing|"
    r"state|states|texas|california|florida|new\s+york|illinois|ohio|virginia|holiday|retail|consumer"
    r")\b",
    re.IGNORECASE,
)

QUESTION_LEAD_RE = re.compile(
    r"^(?:why|how|what|when|where|who|which|does|do|did|is|are|was|were|will|would|could|should|can)\b",
    re.IGNORECASE,
)

BANNED_BOT_TEMPLATES = (
    "thanks for watching",
    "thank you for watching",
    "thanks for commenting",
    "thanks for your comment",
    "thanks for sharing",
    "thank you for sharing",
    "appreciate your thoughts",
    "appreciate your input",
    "appreciate you watching",
    "great point",
    "that's a great point",
    "thats a great point",
    "valid point",
    "interesting perspective",
    "well said",
    "couldn't agree more",
    "couldnt agree more",
    "food for thought",
    "time will tell",
    "remains to be seen",
    "subscribe for more",
    "don't forget to subscribe",
    "dont forget to subscribe",
    "check out our",
    "check out my",
    "do you think",
    "do you believe",
    "what are your thoughts",
    "what's your take",
    "whats your take",
    "let us know what you think",
    "curious to hear your thoughts",
    "delve",
    "tapestry",
    "underscore",
    "underscores",
    "testament",
    "stark reminder",
    "raises important questions",
)

ABBREV_PROTECT_RE = re.compile(
    r"\b(?:U\.S|U\.K|E\.U|D\.C|Dr|Mr|Ms|Mrs|Sen|Rep|Gov|Pres|Gen|vs|e\.g|i\.e|a\.m|p\.m|Inc|Corp|Co|No|St|Jan|Feb|Aug|Sept|Oct|Nov|Dec)\.",
    re.IGNORECASE,
)


def parse_iso_utc(raw: Any) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    s = raw.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        return None


def http_json(
    url: str,
    *,
    data: dict[str, Any] | None = None,
    form_data: dict[str, str] | None = None,
    headers: dict[str, str] | None = None,
    method: str | None = None,
    timeout: int = 25,
    opener: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    hdrs: dict[str, str] = {"User-Agent": UA, "Accept": "application/json"}
    if headers:
        hdrs.update(headers)
    body: bytes | None = None
    if form_data is not None:
        body = urllib.parse.urlencode(form_data).encode("utf-8")
        hdrs.setdefault("Content-Type", "application/x-www-form-urlencoded")
    elif data is not None:
        body = json.dumps(data).encode("utf-8")
        hdrs.setdefault("Content-Type", "application/json; charset=UTF-8")

    req_method = method or ("POST" if body is not None else "GET")
    req = urllib.request.Request(url, data=body, method=req_method, headers=hdrs)
    open_fn = opener or urllib.request.urlopen
    with open_fn(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8", errors="replace")
    return json.loads(raw) if raw.strip() else {}


def refresh_youtube_access_token(
    client_id: str,
    client_secret: str,
    refresh_token: str,
    *,
    opener: Callable[..., Any] | None = None,
) -> str:
    """Exchange OAuth2 refresh_token for a fresh Google access token."""
    if not (client_id.strip() and client_secret.strip() and refresh_token.strip()):
        raise RuntimeError("Missing YouTube OAuth2 client/refresh credentials.")
    res = http_json(
        OAUTH_TOKEN_URL,
        form_data={
            "client_id": client_id.strip(),
            "client_secret": client_secret.strip(),
            "refresh_token": refresh_token.strip(),
            "grant_type": "refresh_token",
        },
        opener=opener,
    )
    tok = str(res.get("access_token") or "").strip()
    if not tok:
        raise RuntimeError(f"YouTube OAuth2 token refresh missing access_token: {str(res)[:200]}")
    return tok


def check_token_scopes(
    access_token: str,
    *,
    required_scope: str = REQUIRED_YT_SCOPE,
    opener: Callable[..., Any] | None = None,
) -> tuple[bool, list[str], str]:
    """Check granted OAuth scopes via tokeninfo; return (has_required_scope, scopes, note)."""
    url = f"{OAUTH_TOKENINFO_URL}?{urllib.parse.urlencode({'access_token': access_token})}"
    try:
        info = http_json(url, opener=opener)
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")[:200]
        return False, [], f"tokeninfo HTTP {exc.code}: {body}"
    except Exception as exc:
        return False, [], f"tokeninfo error: {exc}"

    raw_scope = str(info.get("scope") or "").strip()
    scopes = [s for s in raw_scope.split() if s]
    if required_scope in scopes:
        return True, scopes, "ok"
    return (
        False,
        scopes,
        f"missing_required_scope:{required_scope} (granted={scopes or ['none']})",
    )


def verify_youtube_channel(
    access_token: str,
    expected_channel_id: str,
    *,
    opener: Callable[..., Any] | None = None,
) -> dict[str, str]:
    """Verify authorized YouTube channel matches expected_channel_id (fail-closed guard)."""
    url = f"{YT_API_BASE}/channels?part=snippet,contentDetails&mine=true"
    res = http_json(
        url,
        headers={"Authorization": f"Bearer {access_token}"},
        opener=opener,
    )
    items = res.get("items") or []
    if not items:
        raise RuntimeError("No YouTube channel returned by channels.list(mine=true).")
    ch = items[0]
    ch_id = str(ch.get("id") or "").strip()
    snip = ch.get("snippet") or {}
    rel = ((ch.get("contentDetails") or {}).get("relatedPlaylists") or {})
    uploads_id = str(rel.get("uploads") or "").strip()
    title = str(snip.get("title") or "").strip()
    custom_url = str(snip.get("customUrl") or "").strip()
    if expected_channel_id and ch_id != expected_channel_id:
        raise RuntimeError(
            f"Channel mismatch! Expected {expected_channel_id}, got {ch_id} ({title} / {custom_url})."
        )
    return {
        "channel_id": ch_id,
        "title": title,
        "custom_url": custom_url,
        "uploads_playlist_id": uploads_id,
    }


def load_replied_log(path: Path = DEFAULT_STATE_PATH) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
    except Exception:
        return []
    if isinstance(raw, list):
        return [item for item in raw if isinstance(item, dict)]
    if isinstance(raw, dict) and isinstance(raw.get("replies"), list):
        return [item for item in raw["replies"] if isinstance(item, dict)]
    return []


def save_replied_log(records: list[dict[str, Any]], path: Path = DEFAULT_STATE_PATH) -> None:
    trimmed = records[-MAX_LOG_ITEMS:] if len(records) > MAX_LOG_ITEMS else records
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(trimmed, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def count_channel_replies_24h(
    records: list[dict[str, Any]],
    channel_key: str,
    now_utc: datetime | None = None,
) -> int:
    ref = now_utc or datetime.now(timezone.utc)
    cutoff = ref - timedelta(hours=24)
    cnt = 0
    ck_norm = channel_key.strip().lower()
    for rec in records:
        if not isinstance(rec, dict):
            continue
        if str(rec.get("channel_key") or "").strip().lower() != ck_norm:
            continue
        status = str(rec.get("status") or "replied").strip().lower()
        if status not in ("", "replied"):
            continue
        ts = parse_iso_utc(rec.get("replied_at"))
        if ts is not None and cutoff <= ts <= ref + timedelta(minutes=5):
            cnt += 1
    return cnt


def extract_recent_channel_replies(
    records: list[dict[str, Any]],
    channel_key: str,
    limit: int = 10,
) -> tuple[list[str], list[str]]:
    texts: list[str] = []
    styles: list[str] = []
    ck_norm = channel_key.strip().lower()
    for rec in records:
        if not isinstance(rec, dict):
            continue
        if str(rec.get("channel_key") or "").strip().lower() != ck_norm:
            continue
        txt = str(rec.get("reply_text") or "").strip()
        if txt:
            texts.append(txt)
        st = str(rec.get("reply_style") or "").strip()
        if st:
            styles.append(st)
    return texts[-limit:], styles[-limit:]


def load_local_video_context(channel_key: str) -> dict[str, dict[str, str]]:
    """Build video_id -> {title, description} map from local episode logs."""
    out: dict[str, dict[str, str]] = {}
    cfg = YOUTUBE_CHANNELS.get(channel_key, {})
    ep_path = cfg.get("episodes_log_path")
    if isinstance(ep_path, Path) and ep_path.exists():
        try:
            data = json.loads(ep_path.read_text(encoding="utf-8-sig"))
            items = data.get("episodes", []) if isinstance(data, dict) else (data if isinstance(data, list) else [])
            for item in items:
                if not isinstance(item, dict):
                    continue
                vid = str(item.get("video_id") or item.get("yt_video_id") or "").strip()
                if not vid:
                    continue
                title = str(item.get("title") or item.get("yt_title") or "").strip()
                desc = str(item.get("topic_arc") or item.get("summary") or item.get("description") or "").strip()
                out[vid] = {"title": title, "description": desc}
        except Exception:
            pass
    return out


def fetch_video_metadata_map(
    access_token: str,
    video_ids: list[str],
    channel_key: str,
    *,
    opener: Callable[..., Any] | None = None,
) -> dict[str, dict[str, str]]:
    """Merge local video context with live YouTube videos.list snippet title + description."""
    ctx_map = load_local_video_context(channel_key)
    unique_ids = [vid for vid in dict.fromkeys(v.strip() for v in video_ids if v and v.strip())]
    for i in range(0, len(unique_ids), 50):
        batch = unique_ids[i : i + 50]
        qs = urllib.parse.urlencode({"part": "snippet", "id": ",".join(batch)})
        try:
            res = http_json(
                f"{YT_API_BASE}/videos?{qs}",
                headers={"Authorization": f"Bearer {access_token}"},
                opener=opener,
            )
            for item in res.get("items") or []:
                vid = str(item.get("id") or "").strip()
                snip = item.get("snippet") or {}
                if vid:
                    prev = ctx_map.get(vid, {})
                    ctx_map[vid] = {
                        "title": str(snip.get("title") or prev.get("title") or "").strip(),
                        "description": str(snip.get("description") or prev.get("description") or "").strip(),
                    }
        except Exception as exc:
            print(f"[YT META WARN] videos.list batch failed ({channel_key}): {str(exc)[:160]}")
    return ctx_map


def fetch_channel_comment_threads(
    access_token: str,
    channel_id: str,
    *,
    uploads_playlist_id: str = "",
    max_results: int = 50,
    opener: Callable[..., Any] | None = None,
) -> list[dict[str, Any]]:
    """Fetch recent comment threads across a channel via commentThreads.list."""
    qs = urllib.parse.urlencode({
        "part": "snippet,replies",
        "allThreadsRelatedToChannelId": channel_id,
        "order": "time",
        "maxResults": str(min(100, max(1, max_results))),
        "textFormat": "plainText",
    })
    try:
        res = http_json(
            f"{YT_API_BASE}/commentThreads?{qs}",
            headers={"Authorization": f"Bearer {access_token}"},
            opener=opener,
        )
        return [it for it in (res.get("items") or []) if isinstance(it, dict)]
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")[:240]
        if exc.code not in (400, 403, 404) or not uploads_playlist_id:
            raise RuntimeError(f"commentThreads.list HTTP {exc.code}: {body}") from exc
        print(f"[YT WARN] allThreadsRelatedToChannelId HTTP {exc.code}; falling back to uploads playlist")

    pl_qs = urllib.parse.urlencode({
        "part": "contentDetails",
        "playlistId": uploads_playlist_id,
        "maxResults": "10",
    })
    pl_res = http_json(
        f"{YT_API_BASE}/playlistItems?{pl_qs}",
        headers={"Authorization": f"Bearer {access_token}"},
        opener=opener,
    )
    threads: list[dict[str, Any]] = []
    for pl_item in pl_res.get("items") or []:
        vid = str(((pl_item.get("contentDetails") or {}).get("videoId")) or "").strip()
        if not vid:
            continue
        v_qs = urllib.parse.urlencode({
            "part": "snippet,replies",
            "videoId": vid,
            "order": "time",
            "maxResults": "20",
            "textFormat": "plainText",
        })
        try:
            v_res = http_json(
                f"{YT_API_BASE}/commentThreads?{v_qs}",
                headers={"Authorization": f"Bearer {access_token}"},
                opener=opener,
            )
            threads.extend(it for it in (v_res.get("items") or []) if isinstance(it, dict))
        except urllib.error.HTTPError as v_exc:
            if v_exc.code in (403, 404):
                continue
            raise
    return threads


def fetch_thread_replies(
    access_token: str,
    parent_comment_id: str,
    *,
    opener: Callable[..., Any] | None = None,
) -> list[dict[str, Any]]:
    """Fetch full replies for a top-level comment when inline replies may be truncated."""
    qs = urllib.parse.urlencode({
        "part": "snippet",
        "parentId": parent_comment_id,
        "maxResults": "50",
        "textFormat": "plainText",
    })
    res = http_json(
        f"{YT_API_BASE}/comments?{qs}",
        headers={"Authorization": f"Bearer {access_token}"},
        opener=opener,
    )
    return [it for it in (res.get("items") or []) if isinstance(it, dict)]


def post_youtube_comment_reply(
    access_token: str,
    parent_comment_id: str,
    reply_text: str,
    *,
    opener: Callable[..., Any] | None = None,
) -> str:
    """Post a nested comment reply via YouTube Data API v3 comments.insert."""
    body = {
        "snippet": {
            "parentId": parent_comment_id,
            "textOriginal": reply_text,
        }
    }
    try:
        res = http_json(
            f"{YT_API_BASE}/comments?part=snippet",
            data=body,
            headers={"Authorization": f"Bearer {access_token}"},
            opener=opener,
        )
    except urllib.error.HTTPError as exc:
        err_txt = exc.read().decode("utf-8", errors="replace")[:400]
        raise RuntimeError(f"YouTube comments.insert failed (HTTP {exc.code}): {err_txt}") from exc
    return str(res.get("id") or "").strip() or "posted"


def extract_real_words(text: str) -> list[str]:
    """Extract genuine alphabetic/alphanumeric words, stripping @mentions and punctuation."""
    cleaned = re.sub(r"@[A-Za-z0-9._-]+", " ", text or "")
    cleaned = re.sub(r"\bU\.S\.", "US", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\bU\.K\.", "UK", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\bD\.C\.", "DC", cleaned, flags=re.IGNORECASE)
    tokens = re.findall(r"[A-Za-z0-9']+", cleaned)
    real: list[str] = []
    for tok in tokens:
        stripped = tok.strip("'")
        if not stripped:
            continue
        if not any("a" <= ch.lower() <= "z" for ch in stripped):
            continue
        if len(stripped) == 1 and stripped.lower() not in ("i", "a"):
            continue
        real.append(stripped)
    return real


def _content_tokens(text: str) -> set[str]:
    words = extract_real_words(text)
    return {
        w.lower()
        for w in words
        if len(w) >= 4 and w.lower() not in STOPWORDS and w.lower() not in GENERIC_PRAISE_FILLER_WORDS
    }


def evaluate_comment_eligibility(
    thread: dict[str, Any],
    *,
    own_channel_id: str,
    own_handle: str = "",
    own_brand_name: str = "",
    seen_comment_ids: set[str] | None = None,
    seen_thread_ids: set[str] | None = None,
    video_title: str = "",
    video_description: str = "",
    now_utc: datetime | None = None,
    extra_replies: list[dict[str, Any]] | None = None,
) -> tuple[bool, str]:
    """Multi-layer strict filter for YouTube top-level comment threads."""
    if not isinstance(thread, dict):
        return False, "invalid_thread"
    snippet = thread.get("snippet") or {}
    if snippet.get("canReply") is False:
        return False, "replies_disabled"
    if snippet.get("isPublic") is False:
        return False, "not_public"

    thread_id = str(thread.get("id") or "").strip()
    top = snippet.get("topLevelComment") or {}
    comment_id = str(top.get("id") or thread_id).strip()
    top_snip = top.get("snippet") or {}
    if not comment_id or not thread_id:
        return False, "missing_id"

    if snippet.get("isPinned") is True or top_snip.get("isPinned") is True:
        return False, "pinned_comment"

    if seen_comment_ids and comment_id in seen_comment_ids:
        return False, "already_logged_comment"
    if seen_thread_ids and thread_id in seen_thread_ids:
        return False, "already_logged_thread"

    author_cid = str((top_snip.get("authorChannelId") or {}).get("value") or "").strip()
    author_name = str(top_snip.get("authorDisplayName") or "").strip().lower()
    if own_channel_id and author_cid == own_channel_id:
        return False, "own_channel_comment"
    own_names = {
        n.strip().lower().lstrip("@")
        for n in (own_handle, own_brand_name)
        if n and n.strip()
    }
    if author_name and author_name.lstrip("@") in own_names:
        return False, "own_channel_name"

    inline_replies = (thread.get("replies") or {}).get("comments") or []
    all_replies = list(inline_replies) + list(extra_replies or [])
    for rep in all_replies:
        r_snip = (rep.get("snippet") or {}) if isinstance(rep, dict) else {}
        r_cid = str((r_snip.get("authorChannelId") or {}).get("value") or "").strip()
        r_name = str(r_snip.get("authorDisplayName") or "").strip().lower().lstrip("@")
        if (own_channel_id and r_cid == own_channel_id) or (r_name and r_name in own_names):
            return False, "already_replied_by_owner"

    ref_now = now_utc or datetime.now(timezone.utc)
    published_dt = parse_iso_utc(top_snip.get("publishedAt"))
    if published_dt is None:
        return False, "missing_timestamp"
    age_hours = (ref_now - published_dt).total_seconds() / 3600.0
    if age_hours < -0.5:
        return False, "future_timestamp"
    if age_hours > MAX_COMMENT_AGE_HOURS:
        return False, f"older_than_72h({age_hours:.1f}h)"

    text = str(top_snip.get("textOriginal") or top_snip.get("textDisplay") or "").strip()
    if not text:
        return False, "empty_text"

    if URL_OR_DOMAIN_RE.search(text):
        return False, "spam_url_or_domain"
    if SPAM_PROMO_RE.search(text):
        return False, "spam_promo_scam"
    if ABUSE_TROLL_RE.search(text):
        return False, "abusive_or_troll"
    if GENERIC_BAIT_RE.search(text):
        return False, "low_effort_generic_bait"

    words = extract_real_words(text)
    if len(words) < MIN_REAL_WORDS:
        return False, f"low_effort_too_short({len(words)}<{MIN_REAL_WORDS})"

    lower_words = [w.lower() for w in words]
    non_filler = [w for w in lower_words if w not in GENERIC_PRAISE_FILLER_WORDS]
    if len(non_filler) < 2:
        return False, "low_effort_generic_praise"

    # Require substantive relevance or genuine viewer question/opinion
    has_question = "?" in text or bool(QUESTION_LEAD_RE.search(text.strip()))
    comment_toks = _content_tokens(text)
    video_toks = _content_tokens(f"{video_title} {video_description[:600]}")
    topic_overlap = len(comment_toks & video_toks)
    has_domain_signal = bool(DOMAIN_SIGNAL_RE.search(text))

    if video_toks:
        if topic_overlap == 0 and not has_question and not has_domain_signal:
            return False, "off_topic_or_low_substance"
    else:
        if not has_question and not has_domain_signal and len(comment_toks) < 3:
            return False, "low_substance_no_video_context"

    return True, "ok"


def _opener_key(text: str) -> str:
    words = re.findall(r"[a-z0-9']+", (text or "").lower())
    return " ".join(words[:2])


def _split_sentences(text: str) -> list[str]:
    protected = ABBREV_PROTECT_RE.sub(lambda m: m.group(0).replace(".", "<DOT>"), text.strip())
    protected = re.sub(r"(\d)\.(\d)", r"\1<DOT>\2", protected)
    raw_parts = re.split(r"(?<=[.!?])\s+", protected)
    return [p.replace("<DOT>", ".").strip() for p in raw_parts if p.strip()]


def validate_yt_reply(
    text: str,
    *,
    channel_key: str = "",
    style_id: str = "",
    recent_replies: list[str] | None = None,
) -> tuple[bool, str]:
    """Hard programmatic zero-link, anti-template, anti-repetition gate for YouTube replies."""
    raw = (text or "").strip()
    if not raw:
        return False, "empty"
    if "\n" in raw or "\r" in raw:
        return False, "multiline_not_allowed"
    if len(raw) < MIN_REPLY_CHARS:
        return False, f"too_short({len(raw)}<{MIN_REPLY_CHARS})"
    if len(raw) > MAX_REPLY_CHARS:
        return False, f"too_long({len(raw)}>{MAX_REPLY_CHARS})"
    if "#" in raw:
        return False, "contains_hashtag"

    low = raw.lower()
    if URL_OR_DOMAIN_RE.search(low) or "http" in low or "www" in low:
        return False, "contains_url_or_domain"
    for tpl in BANNED_BOT_TEMPLATES:
        if tpl in low:
            return False, f"banned_bot_template:{tpl}"

    sentences = _split_sentences(raw)
    if not (1 <= len(sentences) <= 2):
        return False, f"sentence_count({len(sentences)})"

    if style_id in QUESTION_STYLE_IDS:
        if raw.count("?") != 1 or not raw.endswith("?"):
            return False, "question_style_requires_single_trailing_question"
    elif style_id:
        if "?" in raw:
            return False, "statement_style_forbids_question_mark"
    elif raw.count("?") > 1:
        return False, "too_many_questions"

    cfg = YOUTUBE_CHANNELS.get(channel_key, {})
    if cfg.get("is_satellite"):
        ops = load_ops_rules()
        forbidden = tuple(
            str(t).strip()
            for t in ((ops.get("brand_hygiene") or {}).get("satellite_forbidden_terms") or DEFAULT_SATELLITE_FORBIDDEN_TERMS)
            if str(t).strip()
        )
        for term in forbidden:
            if re.search(rf"(?<![a-z0-9]){re.escape(term)}(?![a-z0-9])", raw, re.IGNORECASE):
                return False, f"brand_hygiene_violation:{term}"

    if recent_replies:
        cur_opener = _opener_key(raw)
        cur_norm = " ".join(re.findall(r"[a-z0-9']+", low))
        for prev in recent_replies[-10:]:
            if not prev:
                continue
            if cur_opener and _opener_key(prev) == cur_opener:
                return False, f"repeated_opener:{cur_opener}"
            prev_norm = " ".join(re.findall(r"[a-z0-9']+", prev.lower()))
            if cur_norm and cur_norm == prev_norm:
                return False, "exact_duplicate_reply"

    return True, "ok"


def choose_reply_style(
    recent_replies: list[str] | None = None,
    recent_styles: list[str] | None = None,
    rng: random.Random | None = None,
) -> str:
    r = rng or random
    recent_texts = [str(t or "") for t in (recent_replies or [])[-2:]]
    recent_had_question = any("?" in t for t in recent_texts)
    last_style = (recent_styles or [""])[-1] if recent_styles else ""

    if not recent_had_question and r.random() < 0.22:
        return "followup_question"
    pool = [s for s in STATEMENT_STYLE_IDS if s != last_style] or list(STATEMENT_STYLE_IDS)
    return r.choice(pool)


def _apply_gemini_gen_cfg(gen_cfg: dict[str, Any], model: str) -> dict[str, Any]:
    if model.startswith("gemini-4-") or "3.8" in model:
        gen_cfg["thinkingConfig"] = {"thinkingLevel": "LOW"}
        if model.startswith("gemini-4-"):
            gen_cfg.pop("temperature", None)
    elif "3.6" in model or "3.5-flash-lite" in model:
        gen_cfg["thinkingConfig"] = {"thinkingLevel": "MINIMAL"}
    return gen_cfg


def _get_gemini_keys() -> list[str]:
    raw = os.environ.get("GEMINI_API_KEYS", "") or os.environ.get("GEMINI_API_KEY", "")
    return list(dict.fromkeys(k.strip() for k in raw.split(",") if k.strip()))


def generate_yt_reply(
    *,
    channel_key: str,
    video_title: str,
    video_description: str,
    viewer_comment: str,
    style_id: str,
    recent_replies: list[str] | None = None,
    opener: Callable[..., Any] | None = None,
) -> str | None:
    """Generate and strictly validate a zero-link YouTube reply via Gemini."""
    keys = _get_gemini_keys()
    if not keys:
        print(f"[YT AI SKIP] No GEMINI_API_KEYS configured ({channel_key}).")
        return None

    cfg = YOUTUBE_CHANNELS.get(channel_key, YOUTUBE_CHANNELS["mwnwire"])
    brand_name = str(cfg["brand_name"])
    is_sat = bool(cfg.get("is_satellite"))
    style_label, style_rule = REPLY_STYLES.get(style_id, REPLY_STYLES["concrete_context"])

    ops = load_ops_rules()
    reply_voice = str((ops.get("gemini_prompt_directives") or {}).get("reply_voice") or "").strip()

    if is_sat:
        persona = (
            f"You are the creator behind {brand_name}, a concise 60-second U.S. politics, tech, "
            "and economy paper-explainer channel on YouTube."
        )
        hygiene_line = (
            "- BRAND HYGIENE: Strictly match Folded World's identity; NEVER mention MWN, "
            "Meridian World News, mwnwire, or BREAKING.\n"
        )
    else:
        persona = (
            f"You are a senior U.S. newsroom editor at {brand_name} ({cfg['handle']}) "
            "replying to a viewer in the YouTube comments."
        )
        hygiene_line = ""

    last_openers = [r for r in (recent_replies or [])[-10:] if r]
    avoid_block = (
        "- DO NOT reuse or closely echo any opening from our last replies: "
        + " | ".join(repr(r[:60]) for r in last_openers)
        + "\n"
        if last_openers
        else ""
    )

    sys_prompt = (
        f"{persona}\n"
        + (f"Reply Voice Directive: {reply_voice}\n" if reply_voice else "")
        + f"REQUIRED STYLE ({style_label}): {style_rule}\n"
        + "HARD CONSTRAINTS:\n"
        + hygiene_line
        + "- 1 to 2 crisp sentences maximum, strictly <= 220 characters total.\n"
        + "- Directly answer or engage with the viewer's specific point using concrete context from the video; never invent statistics or years not in the video context.\n"
        + "- NEVER include any URL, link, domain (.com, .live, .org, http, www), or hashtag (#).\n"
        + "- NEVER use bot templates ('Thanks for watching!', 'Great point!', 'Interesting perspective!', 'Subscribe for more').\n"
        + avoid_block
        + "- Return ONLY plain text."
    )

    desc_excerpt = " ".join((video_description or "").split())[:420]
    user_txt = (
        f"Video title: {video_title or 'YouTube Video'}\n"
        + (f"Video context: {desc_excerpt}\n" if desc_excerpt else "")
        + f"Viewer comment: {viewer_comment[:400]}"
    )

    gemini_model_env = os.environ.get("GEMINI_MODEL", "gemini-3.8-flash").strip()
    models = list(dict.fromkeys([gemini_model_env, *GEMINI_MODELS]))

    for attempt in range(1, MAX_GENERATION_ATTEMPTS + 1):
        for model in models:
            gen_cfg = _apply_gemini_gen_cfg({"temperature": 0.78, "maxOutputTokens": 512}, model)
            payload = {
                "systemInstruction": {"parts": [{"text": sys_prompt}]},
                "contents": [{"role": "user", "parts": [{"text": user_txt}]}],
                "generationConfig": gen_cfg,
            }
            for idx, key in enumerate(keys):
                url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={key}"
                try:
                    res = http_json(url, data=payload, opener=opener)
                    cand = (res.get("candidates") or [{}])[0]
                    parts = (cand.get("content") or {}).get("parts") or []
                    txt = " ".join(
                        p.get("text", "").strip() for p in parts if not p.get("thought") and p.get("text")
                    ).strip().strip('"').strip()
                    txt = " ".join(txt.split())
                    if len(txt) > MAX_REPLY_CHARS:
                        cut = max(
                            txt[:MAX_REPLY_CHARS].rfind("."),
                            txt[:MAX_REPLY_CHARS].rfind("?"),
                            txt[:MAX_REPLY_CHARS].rfind("!"),
                        )
                        if cut >= MIN_REPLY_CHARS:
                            txt = txt[: cut + 1]
                    if txt and txt[-1] not in ".?!":
                        if len(txt) < MAX_REPLY_CHARS:
                            txt += "."
                    ok, reason = validate_yt_reply(
                        txt,
                        channel_key=channel_key,
                        style_id=style_id,
                        recent_replies=recent_replies,
                    )
                    if ok:
                        return txt
                    print(
                        f"[YT AI REJECT attempt={attempt}] model={model} key#{idx + 1} "
                        f"reason={reason} text={txt[:70]!r}"
                    )
                except urllib.error.HTTPError as exc:
                    body = exc.read().decode("utf-8", errors="replace")[:160].replace("\n", " ")
                    print(f"[YT AI WARN] model={model} key#{idx + 1} HTTP {exc.code}: {body}")
                    if exc.code in (400, 403, 404, 429, 500, 503):
                        continue
                except Exception as exc:
                    print(f"[YT AI WARN] model={model} key#{idx + 1} exc={exc}")
                    if isinstance(exc, (TimeoutError, urllib.error.URLError)):
                        break
                    continue
    return None


def run_youtube_auto_reply(
    *,
    target_channels: list[str] | None = None,
    state_path: Path = DEFAULT_STATE_PATH,
    dry_run: bool = False,
    skip_delay: bool = False,
    now_utc: datetime | None = None,
    opener: Callable[..., Any] | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    reply_generator: Callable[..., str | None] | None = None,
    rng: random.Random | None = None,
) -> dict[str, Any]:
    """Scan eligible YouTube comments across configured channels and post up to 2 selective replies."""
    ref_now = now_utc or datetime.now(timezone.utc)
    rand = rng or random
    gen_fn = reply_generator or generate_yt_reply

    client_id = os.environ.get("YOUTUBE_CLIENT_ID", "").strip()
    client_secret = os.environ.get("YOUTUBE_CLIENT_SECRET", "").strip()

    records = load_replied_log(state_path)
    seen_comment_ids = {str(r.get("comment_id") or "").strip() for r in records if r.get("comment_id")}
    seen_thread_ids = {str(r.get("thread_id") or "").strip() for r in records if r.get("thread_id")}

    channels_to_scan = target_channels or list(YOUTUBE_CHANNELS.keys())
    channel_errors = 0
    channels_succeeded = 0
    channel_reports: dict[str, dict[str, Any]] = {}
    candidates: list[dict[str, Any]] = []
    channel_tokens: dict[str, str] = {}

    if not (client_id and client_secret):
        msg = "Missing YOUTUBE_CLIENT_ID or YOUTUBE_CLIENT_SECRET."
        print(f"[YT AUTH ERROR] {msg}")
        return {
            "status": "failed" if not dry_run else "skipped_no_client_creds",
            "error": msg,
            "replied_count": 0,
            "channels_succeeded": 0,
            "channel_errors": len(channels_to_scan),
            "channel_reports": {},
        }

    for ck in channels_to_scan:
        cfg = YOUTUBE_CHANNELS.get(ck)
        if not cfg:
            print(f"[YT WARN] Unknown channel key: {ck}")
            continue
        rtok_env = str(cfg["refresh_token_env"])
        refresh_tok = os.environ.get(rtok_env, "").strip()
        if not refresh_tok:
            print(f"[YT SKIP] {cfg['handle']} ({ck}): {rtok_env} not set.")
            channel_reports[ck] = {"status": "skipped_missing_token", "env": rtok_env}
            continue

        used_24h = count_channel_replies_24h(records, ck, now_utc=ref_now)
        remaining_24h = max(0, MAX_REPLIES_PER_CHANNEL_24H - used_24h)
        if remaining_24h <= 0 and not dry_run:
            print(f"[YT CAP] {cfg['handle']}: 24h cap reached ({used_24h}/{MAX_REPLIES_PER_CHANNEL_24H}).")
            channels_succeeded += 1
            channel_reports[ck] = {
                "status": "daily_cap_reached",
                "used_24h": used_24h,
                "cap_24h": MAX_REPLIES_PER_CHANNEL_24H,
            }
            continue

        try:
            access_tok = refresh_youtube_access_token(
                client_id, client_secret, refresh_tok, opener=opener
            )
            has_scope, scopes, scope_note = check_token_scopes(access_tok, opener=opener)
            print(f"[YT AUTH] {cfg['handle']} tokeninfo scopes={scopes} status={scope_note}")
            if not has_scope:
                raise RuntimeError(
                    f"Insufficient OAuth scope for {cfg['handle']}: {scope_note}. "
                    f"Re-authorize with '{REQUIRED_YT_SCOPE}' for commentThreads.list + comments.insert."
                )

            ch_info = verify_youtube_channel(access_tok, str(cfg["channel_id"]), opener=opener)
            channel_tokens[ck] = access_tok
            print(
                f"[YT VERIFIED] {cfg['handle']} -> {ch_info['title']} "
                f"({ch_info['channel_id']}) | 24h_used={used_24h}/{MAX_REPLIES_PER_CHANNEL_24H}"
            )

            threads = fetch_channel_comment_threads(
                access_tok,
                str(cfg["channel_id"]),
                uploads_playlist_id=ch_info.get("uploads_playlist_id", ""),
                max_results=50,
                opener=opener,
            )
            vids = [
                str(((t.get("snippet") or {}).get("videoId")) or "").strip()
                for t in threads
            ]
            video_ctx = fetch_video_metadata_map(access_tok, vids, ck, opener=opener)

            ch_eligible = 0
            skip_reasons: dict[str, int] = {}
            for th in threads:
                th_snip = th.get("snippet") or {}
                vid = str(th_snip.get("videoId") or "").strip()
                v_info = video_ctx.get(vid, {})
                v_title = v_info.get("title", "")
                v_desc = v_info.get("description", "")

                ok, reason = evaluate_comment_eligibility(
                    th,
                    own_channel_id=str(cfg["channel_id"]),
                    own_handle=str(cfg["handle"]),
                    own_brand_name=str(cfg["brand_name"]),
                    seen_comment_ids=seen_comment_ids,
                    seen_thread_ids=seen_thread_ids,
                    video_title=v_title,
                    video_description=v_desc,
                    now_utc=ref_now,
                )
                if not ok:
                    skip_reasons[reason] = skip_reasons.get(reason, 0) + 1
                    continue

                # Double-check full replies via comments.list if inline replies were truncated
                total_replies = int(th_snip.get("totalReplyCount") or 0)
                inline_replies = (th.get("replies") or {}).get("comments") or []
                top = th_snip.get("topLevelComment") or {}
                cid = str(top.get("id") or th.get("id") or "").strip()
                if total_replies > len(inline_replies):
                    extra = fetch_thread_replies(access_tok, cid, opener=opener)
                    ok2, reason2 = evaluate_comment_eligibility(
                        th,
                        own_channel_id=str(cfg["channel_id"]),
                        own_handle=str(cfg["handle"]),
                        own_brand_name=str(cfg["brand_name"]),
                        seen_comment_ids=seen_comment_ids,
                        seen_thread_ids=seen_thread_ids,
                        video_title=v_title,
                        video_description=v_desc,
                        now_utc=ref_now,
                        extra_replies=extra,
                    )
                    if not ok2:
                        skip_reasons[reason2] = skip_reasons.get(reason2, 0) + 1
                        continue

                top_snip = top.get("snippet") or {}
                pub_dt = parse_iso_utc(top_snip.get("publishedAt")) or ref_now
                ch_eligible += 1
                candidates.append({
                    "channel_key": ck,
                    "channel_id": str(cfg["channel_id"]),
                    "handle": str(cfg["handle"]),
                    "thread_id": str(th.get("id") or "").strip(),
                    "comment_id": cid,
                    "video_id": vid,
                    "video_title": v_title,
                    "video_description": v_desc,
                    "author_channel_id": str((top_snip.get("authorChannelId") or {}).get("value") or ""),
                    "author_name": str(top_snip.get("authorDisplayName") or ""),
                    "comment_text": str(top_snip.get("textOriginal") or top_snip.get("textDisplay") or "").strip(),
                    "published_at": pub_dt,
                })

            channels_succeeded += 1
            channel_reports[ck] = {
                "status": "ok",
                "threads_scanned": len(threads),
                "eligible": ch_eligible,
                "used_24h": used_24h,
                "remaining_24h": remaining_24h,
                "skip_reasons": skip_reasons,
                "scopes": scopes,
            }
            print(
                f"[YT SCAN] {cfg['handle']}: threads={len(threads)} eligible={ch_eligible} "
                f"skips={skip_reasons}"
            )
        except Exception as exc:
            channel_errors += 1
            err_msg = str(exc)[:300]
            print(f"[YT ERROR] {cfg['handle']} ({ck}): {err_msg}")
            channel_reports[ck] = {"status": "error", "error": err_msg}

    # Sort newest eligible comments first and enforce strict pacing
    candidates.sort(key=lambda c: c["published_at"], reverse=True)

    replied_in_run = 0
    replied_threads_run: set[str] = set()
    dirty = False

    for cand in candidates:
        if replied_in_run >= MAX_REPLIES_PER_RUN:
            break
        ck = cand["channel_key"]
        th_id = cand["thread_id"]
        cid = cand["comment_id"]

        if th_id in replied_threads_run or th_id in seen_thread_ids or cid in seen_comment_ids:
            continue
        if count_channel_replies_24h(records, ck, now_utc=ref_now) >= MAX_REPLIES_PER_CHANNEL_24H and not dry_run:
            continue

        recent_texts, recent_styles = extract_recent_channel_replies(records, ck, limit=10)
        style_id = choose_reply_style(recent_replies=recent_texts, recent_styles=recent_styles, rng=rand)
        reply_txt = gen_fn(
            channel_key=ck,
            video_title=cand["video_title"],
            video_description=cand["video_description"],
            viewer_comment=cand["comment_text"],
            style_id=style_id,
            recent_replies=recent_texts,
            opener=opener,
        )
        if not reply_txt:
            print(f"[YT AI SKIP] {cand['handle']} cid={cid}: generation/validation skipped")
            continue

        ok_val, val_reason = validate_yt_reply(
            reply_txt,
            channel_key=ck,
            style_id=style_id,
            recent_replies=recent_texts,
        )
        if not ok_val:
            print(f"[YT VALIDATE REJECT] {cand['handle']} cid={cid}: {val_reason}")
            continue

        print(
            f"[YT REPLY:{style_id}] {cand['handle']} video={cand['video_id']} "
            f"comment={cand['comment_text'][:60]!r} -> {reply_txt!r}"
        )

        if dry_run:
            replied_threads_run.add(th_id)
            replied_in_run += 1
            continue

        if replied_in_run > 0 and not skip_delay:
            delay = rand.randint(MIN_REPLY_DELAY_SEC, MAX_REPLY_DELAY_SEC)
            print(f"[YT PACING] Sleeping {delay}s before next reply...")
            sleep_fn(delay)

        try:
            reply_id = post_youtube_comment_reply(
                channel_tokens[ck],
                cid,
                reply_txt,
                opener=opener,
            )
        except Exception as exc:
            channel_errors += 1
            print(f"[YT POST ERROR] {cand['handle']} cid={cid}: {str(exc)[:240]}")
            continue

        rec = {
            "comment_id": cid,
            "thread_id": th_id,
            "video_id": cand["video_id"],
            "video_title": cand["video_title"],
            "channel_key": ck,
            "channel_id": cand["channel_id"],
            "channel_handle": cand["handle"],
            "author_channel_id": cand["author_channel_id"],
            "author_name": cand["author_name"],
            "comment_text": cand["comment_text"][:400],
            "reply_id": reply_id,
            "reply_text": reply_txt,
            "reply_style": style_id,
            "status": "replied",
            "replied_at": ref_now.isoformat(),
        }
        records.append(rec)
        seen_comment_ids.add(cid)
        seen_thread_ids.add(th_id)
        replied_threads_run.add(th_id)
        replied_in_run += 1
        dirty = True

    if not dry_run and dirty:
        save_replied_log(records, state_path)

    status = "ok"
    if channels_succeeded == 0 and channel_errors > 0:
        status = "failed"
    return {
        "status": status,
        "dry_run": dry_run,
        "replied_count": replied_in_run,
        "candidates_found": len(candidates),
        "channels_succeeded": channels_succeeded,
        "channel_errors": channel_errors,
        "channel_reports": channel_reports,
    }


def _ensure_utf8_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        if stream is not None and hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


def main(argv: list[str] | None = None) -> int:
    _ensure_utf8_stdio()
    ap = argparse.ArgumentParser(description="Selective, zero-link YouTube comment auto-reply engine")
    ap.add_argument("--dry-run", action="store_true", help="Scan & validate without posting comments or saving state")
    ap.add_argument(
        "--channel",
        choices=("all", *YOUTUBE_CHANNELS.keys()),
        default="all",
        help="Target channel key (default: all)",
    )
    ap.add_argument("--skip-delay", action="store_true", help="Skip 15-60s pacing sleep between replies")
    args = ap.parse_args(argv)

    targets = list(YOUTUBE_CHANNELS.keys()) if args.channel == "all" else [args.channel]
    summary = run_youtube_auto_reply(
        target_channels=targets,
        dry_run=args.dry_run,
        skip_delay=args.skip_delay,
    )
    print(f"[YT AUTO-REPLY RESULT] {json.dumps(summary, ensure_ascii=False)}")
    if summary["channels_succeeded"] == 0 and summary["channel_errors"] > 0:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
