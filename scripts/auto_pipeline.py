#!/usr/bin/env python3
"""
End-to-End 3-Channel US News Reels Auto-Publisher (AI-Written + Kokoro 3 Voices + FFmpeg + Composio).
Supports multi-key Gemini rotation via GEMINI_API_KEYS (comma-separated) or GEMINI_API_KEY
to write completely distinct scripts, captions & first comments per channel.
"""
import argparse, json, os, random, re, subprocess, sys, time, urllib.error, urllib.parse, urllib.request, zlib
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from composio_auth import get_posted_log_path, load_all_posted_reels, resolve_composio_key, resolve_live_page_id
from ops_rules import get_comment_paused_account_groups, get_paused_account_groups, load_ops_rules, should_run_in_current_slot

OPS_RULES = load_ops_rules()

try:
    from bgm_drive import DriveBGMResolver
except ImportError:
    from scripts.bgm_drive import DriveBGMResolver

try:
    from render_reel import classify_audio_mood, select_bgm_track
except ImportError:
    from scripts.render_reel import classify_audio_mood, select_bgm_track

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
GEMINI_MODELS = list(dict.fromkeys([GEMINI_MODEL, "gemini-2.5-flash", "gemini-2.5-flash-lite"]))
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

_REELS_SENSITIVE_BLOCK_RE = re.compile(
    r"\b("
    r"church(?:es)?|pastor|priest|clergy|prayer|praying|bible|biblical|quran|koran|mosque|synagogue|sermon|"
    r"christian(?:ity|s)?|catholic(?:s|ism)?|evangelical(?:s)?|muslim(?:s)?|islam(?:ic)?|judaism|hindu(?:ism)?|"
    r"religious\s+(?:freedom|liberty|exemption|dispute|ruling|rights?)|ten commandments|"
    r"abortion|pro-life|pro-choice|white supremac\w*|neo-nazi|extremist\s+militia|"
    r"stolen election|rigged election|election fraud|insurrection|qanon|antifa|proud boys|culture war"
    r")\b",
    re.I,
)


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
    m_rel = _REELS_SENSITIVE_BLOCK_RE.search(blob)
    if m_rel:
        return False, f"reels_sensitive_policy ({m_rel.group(0)})"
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
    with urllib.request.urlopen(req, timeout=180) as r:
        raw = r.read().decode("utf-8", errors="ignore")
    for line in raw.splitlines():
        if line.startswith("data: "):
            return json.loads(line[6:])
    if raw.strip().startswith("{"):
        try:
            return json.loads(raw)
        except Exception:
            pass
    return {"raw": raw}


def _extract_publish_result(pub) -> tuple[str, str]:
    """Extract (post_id, err_detail) from Composio FACEBOOK_PUBLISH_PAGE_REEL response."""
    if not isinstance(pub, dict):
        return "", str(pub)[:1200]
    inner = pub
    try:
        content = pub.get("result", {}).get("content", [])
        if isinstance(content, list) and content and isinstance(content[0], dict) and "text" in content[0]:
            inner = json.loads(content[0]["text"])
    except Exception:
        inner = pub

    post_id = ""
    try:
        results = inner.get("data", {}).get("results", [])
        if isinstance(results, list) and results:
            pdata = results[0].get("response", {}).get("data", {})
            if isinstance(pdata, dict):
                post_id = str(pdata.get("id") or pdata.get("video_id") or pdata.get("post_id") or "")
    except Exception:
        pass

    if post_id:
        return post_id, ""

    err_obj = None
    try:
        results = inner.get("data", {}).get("results", [])
        if isinstance(results, list) and results:
            r0 = results[0]
            if isinstance(r0, dict):
                err_obj = {"error": r0.get("error"), "response": r0.get("response")}
            else:
                err_obj = r0
    except Exception:
        pass
    if not err_obj:
        err_obj = inner.get("error") or inner.get("message") or inner
    try:
        err_detail = json.dumps(err_obj, ensure_ascii=False)
    except Exception:
        err_detail = str(err_obj)
    return "", err_detail[:1600]


def upload_mp4_to_release(mp4_path: Path) -> str:
    chk = subprocess.run(["gh", "release", "view", RELEASE_TAG, "--repo", REPO_SLUG], capture_output=True, text=True, timeout=60)
    if chk.returncode != 0:
        subprocess.run(
            ["gh", "release", "create", RELEASE_TAG, "--repo", REPO_SLUG, "--title", "Auto Reels Media", "--notes", "Automated rendered Reels storage"],
            check=True,
            timeout=60,
        )
    subprocess.run(
        ["gh", "release", "upload", RELEASE_TAG, str(mp4_path), "--repo", REPO_SLUG, "--clobber"],
        check=True,
        timeout=300,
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
    "fast_flash": ("FAST FLASH (24-28s, 5 scenes)", "Hook 8-12 words; Context/Evidence/Points 11-14 words each; Outro 10-13 words.", [3.5, 5.2, 5.2, 5.8, 4.5]),
    "standard_news": ("STANDARD NEWS (28-32s, 6 scenes)", "Hook 8-12 words; Context/Evidence/Points/Angle 12-15 words each; Outro 10-14 words.", [3.8, 5.2, 5.2, 5.8, 4.8, 4.5]),
    "deep_teaser": ("DEEP TEASER (31-35s, 6 scenes)", "Hook 9-13 words; Context/Evidence/Points/Angle 13-17 words each; Outro 11-15 words.", [4.0, 5.5, 5.5, 6.0, 5.2, 4.8]),
}

OUTRO_OPTIONS = {
    "debate_cliffhanger": "Debate Cliffhanger: end with a sharp 2-sided question inviting viewers to weigh in and share their take.",
    "missing_detail": "Missing-Detail Tease: tell viewers the biggest twist or full timeline is waiting in the full breakdown.",
    "first_comment_pointer": "First-Comment Pointer: point viewers naturally to the link in the first comment to read the full story.",
    "household_impact": "Household-Impact Hook: tease what this means next for everyday Americans and ask how it hits their household.",
    "short_punchy_stop": "Short Punchy Stop: end with ONE blunt 7-10 word question that sparks debate (do NOT say 'Read the full report').",
    "insider_follow_up": "Insider Follow-Up: say the key documents and numbers we couldn't fit in this clip are waiting in the full breakdown.",
}

COMMENT_STYLE_OPTIONS = {
    "binary_debate": (
        "Binary Debate",
        "Tease ONE missing detail or direct impact on U.S. households, ask a sharp 2-sided question, and include the exact article URL (never repeat the Reel's opening line).",
        "The key detail left out of the clip could affect U.S. households next—where do you stand?\n{article_url}",
    ),
    "stat_provoke": (
        "Stat Provoke",
        "Lead with ONE concrete number or household cost impact not in the Reel's opening line, then include the exact article URL.",
        "The full numbers in this report hit closer to home than the headline shows—see the breakdown:\n{article_url}",
    ),
    "personal_impact": (
        "Personal Impact",
        "Highlight how this directly hits U.S. families, bills, or local readiness, and include the exact article URL (never repeat the Reel's opening line).",
        "See what this means for U.S. families, bills, and local readiness right now:\n{article_url}",
    ),
    "curiosity_gap": (
        "Curiosity Gap",
        "Tease ONE concrete unanswered detail, document, or twist not told in the clip, and include the exact article URL.",
        "One crucial detail didn't fit in the 30-second clip—read the full breakdown here:\n{article_url}",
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
    r"texas|utah|vermont|virginia|west virginia|wisconsin|wyoming|"
    r"pentagon|federal reserve|\bfed\b|wall street|irs|tsa|faa|fda|cdc|fbi|doj|"
    r"supreme court|capitol hill|homeland security|dhs|national guard|american households?|taxpayers?"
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
    r"argentina|chile|japan|korea|"
    r"gatwick|heathrow|nhs|westminster|downing street|eurozone|brussels|paris|berlin|rome|madrid|gbp"
    r")\b",
    re.IGNORECASE,
)

BBC_UK_VIDEO_RE = re.compile(r"bbc\.(co\.uk|com)/news/(uk|videos)/", re.IGNORECASE)

WILDLIFE_NON_WEATHER_RE = re.compile(
    r"\b(otter|otters|wildlife return|bird species|zoo|conservation|fossil|dinosaur|penguin|whale|dolphin|panda|beaver|reintroduced)\b",
    re.IGNORECASE,
)

US_STATE_SPECIFIC_RE = re.compile(
    r"\b("
    r"alabama|alaska|arizona|arkansas|california|colorado|connecticut|delaware|florida|georgia|"
    r"hawaii|idaho|illinois|indiana|iowa|kansas|kentucky|louisiana|maine|maryland|massachusetts|"
    r"michigan|minnesota|mississippi|missouri|montana|nebraska|nevada|new hampshire|new jersey|"
    r"new mexico|new york|north carolina|north dakota|ohio|oklahoma|oregon|pennsylvania|"
    r"rhode island|south carolina|south dakota|tennessee|texas|utah|vermont|virginia|"
    r"washington|west virginia|wisconsin|wyoming|ercot|pg&e|midwest|gulf coast|northeast|"
    r"southeast|pacific northwest|new england|appalachia|houston|dallas|miami|chicago|atlanta|"
    r"phoenix|seattle|denver|los angeles|boston|detroit|philadelphia"
    r")\b",
    re.IGNORECASE,
)

SD_TOPIC_RE = re.compile(
    r"\b("
    r"extreme weather|severe weather|storms?|hurricanes?|tornado(?:es)?|floods?|flooding|"
    r"blizzards?|heatwave|heat wave|deep freeze|ice storm|wildfires?|power outages?|outages?|"
    r"blackouts?|power grid|grid|utility|utility bills?|electric(?:ity)? bills?|power bills?|"
    r"power lines?|ercot|pjm|transformers?|electric rates?|rate hikes?|substation\w*|"
    r"emergency alerts?|fema|nws|noaa|evacuat\w*|"
    r"family safety|survival|preparedness|readiness|backup power|generators?|"
    r"carbon monoxide|shelters?|winter storm|water outage|heating outage|first aid"
    r")\b",
    re.IGNORECASE,
)

MSP_TOPIC_RE = re.compile(
    r"\b("
    r"econom(?:y|ic|ics)|inflation|prices?|markets?|stocks?|wall street|"
    r"fed(?:eral reserve)?|interest rates?|rate cuts?|rate hikes?|"
    r"jobs?|wages?|paychecks?|layoffs?|unemployment|hiring|"
    r"housing|mortgages?|rent|rents|real estate|"
    r"tax(?:es|payers?)?|tariffs?|trade|"
    r"grocer(?:y|ies)|utility bills?|electric(?:ity)? bills?|energy costs?|gas prices?|oil prices?|"
    r"credit|debt|loans?|retire(?:ment)?|401k|social security|"
    r"consumers?|banks?|banking|retail|recession|earnings|cost of living|household bills?"
    r")\b",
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

    if ck in ("atw", "msp", "sd", "am", "sr", "ed", "ss", "cc", "hg", "pc"):
        if cat in {"Sport", "Sports", "Culture", "Entertainment", "Lifestyle"}:
            return False, "excluded_category"
        if NON_CORE_URL_RE.search(url) or NON_CORE_RE.search(title_summary):
            return False, "non_core_topic"

    if ck == "sd":
        if WILDLIFE_NON_WEATHER_RE.search(title_summary) and not re.search(
            r"\b(blackout|outage|power grid|hurricane|tornado|wildfire|emergency|evacuat)\b", title_summary, re.IGNORECASE
        ):
            return False, "sd_wildlife_non_readiness"
        has_us_geo = bool(US_GEO_RE.search(full_blob))
        has_title_us_geo = bool(US_GEO_RE.search(title_summary))
        if (FOREIGN_LOCAL_RE.search(title_summary) or BBC_UK_VIDEO_RE.search(url)) and not has_title_us_geo:
            return False, "sd_foreign_local"
        if not has_us_geo and cat != "Readiness":
            return False, "sd_missing_us_geo"
        if not SD_TOPIC_RE.search(title_summary) and cat != "Readiness":
            return False, "sd_missing_readiness_topic"

    if ck == "msp":
        if cat not in {"Business", "Economy", "Markets", "Personal Finance"} and not MSP_TOPIC_RE.search(title_summary):
            return False, "msp_missing_finance_topic"

    if ck == "ed":
        if (FOREIGN_LOCAL_RE.search(title_summary) or BBC_UK_VIDEO_RE.search(url) or re.search(r"£\s*\d", title_summary)) and not US_GEO_RE.search(title_summary):
            return False, "ed_foreign_local"
        if re.search(r"\b(geopolitic\w*|sanction\w*|nato|diplomacy|red sea|hormuz|missile|airstrike|ceasefire|treaty|foreign minister|embassy|troops)\b", title_summary, re.I) and not re.search(r"\b(grocer\w*|mortgage|rent|401k|social security|paycheck|household|tax\w*|utility bill|cost of living|recall)\b", title_summary, re.I):
            return False, "ed_foreign_geopolitics_yield_am"
        if SR_TOPIC_RE.search(title_summary) and not re.search(r"\b(bill|rate hike|insurance|cost|price|mortgage|rent|grocer\w*|tax\w*|budget|household)\b", title_summary, re.I):
            return False, "ed_storm_grid_yield_sr"
        if not ED_TOPIC_RE.search(title_summary):
            return False, "ed_missing_wallet_topic"

    if ck == "cc":
        if (FOREIGN_LOCAL_RE.search(title_summary) or BBC_UK_VIDEO_RE.search(url) or re.search(r"£\s*\d", title_summary)) and not US_GEO_RE.search(title_summary):
            return False, "cc_foreign_local"
        if re.search(r"\b(geopolitic\w*|sanction\w*|nato|diplomacy|red sea|hormuz|missile|airstrike|ceasefire|treaty|foreign minister|embassy|troops)\b", title_summary, re.I) and not re.search(r"\b(grocer\w*|mortgage|rent|401k|social security|paycheck|household|tax\w*|utility bill|cost of living|recall)\b", title_summary, re.I):
            return False, "cc_foreign_geopolitics"
        if SR_TOPIC_RE.search(title_summary) and not re.search(r"\b(bill|rate hike|insurance|cost|price|mortgage|rent|grocer\w*|tax\w*|budget|household)\b", title_summary, re.I):
            return False, "cc_storm_grid_yield_hg"
        if not ED_TOPIC_RE.search(title_summary):
            return False, "cc_missing_wallet_topic"

    if ck == "ss":
        if not SS_TOPIC_RE.search(title_summary) and cat != "Innovation":
            return False, "ss_missing_tech_topic"

    if ck == "hg":
        if (FOREIGN_LOCAL_RE.search(title_summary) or BBC_UK_VIDEO_RE.search(url)) and not US_GEO_RE.search(title_summary):
            return False, "hg_foreign_local"
        if WILDLIFE_NON_WEATHER_RE.search(title_summary) and not re.search(
            r"\b(blackout|outage|power grid|hurricane|tornado|wildfire|emergency|evacuat)\b", title_summary, re.I
        ):
            return False, "hg_wildlife_non_weather"
        if not SR_TOPIC_RE.search(title_summary) and cat != "Readiness":
            return False, "hg_missing_grid_weather_topic"

    if ck == "am":
        if SR_TOPIC_RE.search(title_summary) and (
            not AM_TOPIC_RE.search(title_summary)
            or (
                US_STATE_SPECIFIC_RE.search(title_summary)
                and not re.search(
                    r"\b(geopolitic\w*|tariff\w*|sanction\w*|opec|central bank|imf|world bank|sovereign debt|currency|shipping|red sea|hormuz|nato|diplomacy|global economy)\b",
                    title_summary,
                    re.I,
                )
            )
        ):
            return False, "am_us_storm_grid_yield_sr"
        if not AM_TOPIC_RE.search(title_summary):
            return False, "am_missing_macro_topic"

    if ck == "sr":
        if (FOREIGN_LOCAL_RE.search(title_summary) or BBC_UK_VIDEO_RE.search(url)) and not US_GEO_RE.search(title_summary):
            return False, "sr_foreign_local"
        if re.search(r"\b(geopolitic\w*|sanction\w*|nato|diplomacy|red sea|hormuz|central bank|imf|world bank|tariff\w*)\b", title_summary, re.I) and not SR_TOPIC_RE.search(title_summary):
            return False, "sr_foreign_geopolitics_yield_am"
        if WILDLIFE_NON_WEATHER_RE.search(title_summary) and not re.search(
            r"\b(blackout|outage|power grid|hurricane|tornado|wildfire|emergency|evacuat)\b", title_summary, re.I
        ):
            return False, "sr_wildlife_non_weather"
        if not SR_TOPIC_RE.search(title_summary):
            return False, "sr_missing_storm_grid_topic"

    return True, "ok"


_TOPIC_STOPWORDS = {
    "the", "and", "for", "with", "that", "this", "from", "into", "over", "after",
    "amid", "says", "said", "will", "new", "more", "than", "about", "what", "when",
    "where", "why", "how", "who", "are", "was", "were", "has", "have", "had",
    "its", "their", "his", "her", "you", "your", "out", "now", "just", "here",
    "report", "reports", "update", "updates", "breaking", "news", "latest",
}


def extract_topic_keywords(title: str) -> set[str]:
    tokens = re.findall(r"[a-z0-9]{3,}", (title or "").lower())
    return {t for t in tokens if t not in _TOPIC_STOPWORDS}


def is_duplicate_topic_24h(
    ck: str,
    title: str,
    posted: list[dict],
    now_utc: datetime | None = None,
    cross_channel: bool = False,
    extra_posts: list[dict] | None = None,
) -> tuple[bool, str]:
    now_utc = now_utc or datetime.now(timezone.utc)
    cand_kw = extract_topic_keywords(title)
    if len(cand_kw) < 2:
        return False, ""
    pool = list(posted)
    if extra_posts:
        pool.extend(extra_posts)
    for item in pool:
        if not cross_channel and item.get("channel") != ck:
            continue
        ts_raw = item.get("posted_at") or item.get("timestamp") or ""
        ts: datetime | None = None
        if ts_raw:
            try:
                ts = datetime.fromisoformat(str(ts_raw).replace("Z", "+00:00"))
                if ts.tzinfo is None:
                    ts = ts.replace(tzinfo=timezone.utc)
            except Exception:
                ts = None
        elif item.get("posted_ts"):
            try:
                ts = datetime.fromtimestamp(float(item["posted_ts"]), tz=timezone.utc)
            except Exception:
                ts = None
        if not ts or not (0 <= (now_utc - ts).total_seconds() < 86400):
            continue
        prev_title = item.get("title") or ""
        prev_kw = extract_topic_keywords(prev_title)
        if not prev_kw:
            continue
        common = cand_kw & prev_kw
        overlap_coeff = len(common) / max(1, min(len(cand_kw), len(prev_kw)))
        jaccard = len(common) / max(1, len(cand_kw | prev_kw))
        if len(common) >= 2 and (overlap_coeff >= 0.45 or jaccard >= 0.30):
            src_ch = item.get("channel", "sd")
            prefix = f"24h_cross_page_topic_dup ({src_ch}:" if cross_channel else "24h_topic_dup ("
            return True, f"{prefix} {', '.join(sorted(common)[:4])})"
    return False, ""


_EMERGENCY_BREAKING_RE = re.compile(
    r"\b(tornado|hurricane|flash flood|tsunami|earthquake|wildfire|evacuat\w*|"
    r"state of emergency|mass outage|grid failure|blackout|missile strike|airstrike|"
    r"explosion|plane crash|fema|nws warning|severe weather warning|blizzard warning|ice storm warning)\b",
    re.I,
)

_SATELLITE_DEFAULT_TAGS = {
    "atw": ("#GlobalBrief", "#TechExplained"),
    "msp": ("#MoneyPulse", "#CostOfLiving"),
    "sd": ("#DailyStory", "#USReadiness"),
    "am": ("#AtlasMacro", "#GlobalEconomy"),
    "sr": ("#StormlineReady", "#SevereWeather"),
    "ed": ("#EverydayDollar", "#USCostOfLiving"),
    "ss": ("#SiliconShift", "#TechExplained"),
    "cc": ("#ClearCentsDaily", "#HouseholdFinance"),
    "hg": ("#HomeGridGuide", "#GridReadiness"),
    "pc": ("#PlainContext", "#60sExplainer"),
}

SS_TOPIC_RE = re.compile(
    r"\b(ai|artificial intelligence|llm|chatgpt|openai|anthropic|claude|gemini|nvidia|amd|intel|tsmc|semiconductor\w*|chip\w*|gpu\w*|data center\w*|cybersecurity|ransomware|hack\w*|breach|robot\w*|autonomous|quantum|cloud|software|apple|google|microsoft|meta|tesla|big tech|silicon)\b",
    re.I,
)

AM_TOPIC_RE = re.compile(
    r"\b(geopolitic\w*|tariff\w*|sanction\w*|trade war|opec|central bank|fed|ecb|imf|world bank|sovereign debt|currency|dollar|euro|yuan|oil|crude|shipping|red sea|hormuz|nato|diplomacy|supply chain|global economy|export|import|gdp|inflation)\b",
    re.I,
)
SR_TOPIC_RE = re.compile(
    r"\b(storm|hurricane|tornado|blizzard|flood|wildfire|heatwave|freeze|power outage|outages?|grid|blackout|blackouts?|utility bill\w*|electric(?:ity)? bill\w*|power bill\w*|power line\w*|ercot|pjm|transformer\w*|electric rate\w*|rate hike\w*|substation\w*|noaa|nws|fema|evacuat\w*|emergency|severe weather|wind advisory|ice storm|thunderstorm)\b",
    re.I,
)
ED_TOPIC_RE = re.compile(
    r"\b(cost of living|grocer\w*|supermarket|food price\w*|inflation|housing|mortgage\w*|rent\w*|interest rate\w*|rate cut\w*|rate hike\w*|\bfed\b|tax\w*|\birs\b|tax refund|utility bill\w*|electric(?:ity)? bill\w*|gas bill\w*|water bill\w*|insurance|paycheck\w*|wage\w*|salary|layoff\w*|jobs|retire\w*|social security|401k|\bira\b|pension|medicare|credit card\w*|debt|loan\w*|student loan\w*|auto loan\w*|consumer\w*|budget\w*|savings|bank fee\w*|recall\w*|\bfda\b|\bcpsc\b|\bnhtsa\b|household\w*)\b",
    re.I,
)


def is_true_emergency_story(story: dict) -> bool:
    blob = f"{story.get('title', '')} {story.get('summary', '')} {story.get('category', '')}"
    return bool(_EMERGENCY_BREAKING_RE.search(blob))


def _strip_mwn_text(text: str, ch_name: str = "") -> str:
    if not text:
        return ""
    out = re.sub(r"\bMeridian World News\b", ch_name, text, flags=re.I)
    out = re.sub(r"\bmwnwire\.live\S*", "", out, flags=re.I)
    out = re.sub(r"\bmwnwire\b", ch_name, out, flags=re.I)
    out = re.sub(r"M\s*\|\s*W\s*\|\s*N", "", out, flags=re.I)
    out = re.sub(r"\bMWN\b", "", out, flags=re.I)
    return re.sub(r"\s{2,}", " ", out).strip(" ·|-—")


def sanitize_script_branding(script: dict, ch: dict, channel_key: str, is_emergency: bool = False) -> dict:
    ck = (channel_key or "").strip().lower()
    ch_name = (ch or {}).get("name") or ""
    default_kicker = ((ch or {}).get("default_kicker") or (ch or {}).get("badge") or "DAILY BRIEF").upper()
    for sc in script.get("scenes") or []:
        if not isinstance(sc, dict):
            continue
        for k, v in list(sc.items()):
            if isinstance(v, str) and ck != "mwn":
                sc[k] = _strip_mwn_text(v, ch_name)
            elif isinstance(v, list) and ck != "mwn":
                sc[k] = [_strip_mwn_text(x, ch_name) if isinstance(x, str) else x for x in v]
        if "kicker" in sc:
            kv = str(sc.get("kicker") or "").strip().upper()
            if ck != "mwn":
                if not kv or re.search(r"\b(BREAKING|ALERT\s+DESK|NEWS\s+FLASH|LIVE\s+ALERT|URGENT\s+ALERT)\b", kv, re.I):
                    sc["kicker"] = default_kicker
            elif "BREAKING" in kv and not is_emergency:
                sc["kicker"] = default_kicker
        if "stat" in sc:
            sv = str(sc.get("stat") or "").strip().upper()
            if "BREAKING" in sv and not (ck == "mwn" and is_emergency):
                sc["stat"] = default_kicker if ck != "mwn" else "KEY STAT"
    return script


def sanitize_reel_caption(caption: str, fallback_headline: str = "", cat_tag: str = "USNews", channel_key: str = "mwn", is_emergency: bool = False) -> str:
    """Enforces 1-2 debate sentences + max 2-3 clean hashtags, with zero URLs or domain names."""
    ck = (channel_key or "mwn").strip().lower()
    raw = caption or ""
    raw_tags = re.findall(r"#[A-Za-z0-9_]+", raw)
    clean_tags: list[str] = []
    seen_tags: set[str] = set()
    for tag in raw_tags:
        low = tag.lower()
        if "mwnwire" in low or "elesurvivor" in low or low in seen_tags:
            continue
        if ck != "mwn" and ("mwn" in low or "meridian" in low or "breaking" in low):
            continue
        if ck == "mwn" and "breaking" in low and not is_emergency:
            tag = "#WorldNews"
            low = tag.lower()
            if low in seen_tags:
                continue
        seen_tags.add(low)
        clean_tags.append(tag)
        if len(clean_tags) >= 3:
            break

    clean_cat = re.sub(r"[^A-Za-z0-9_]", "", cat_tag or "") or "USNews"
    if ck in _SATELLITE_DEFAULT_TAGS:
        t1, t2 = _SATELLITE_DEFAULT_TAGS[ck]
        default_pool = (f"#{clean_cat}", t1, t2)
    elif ck == "mwn" and is_emergency:
        default_pool = (f"#{clean_cat}", "#USNews", "#BreakingNews")
    else:
        default_pool = (f"#{clean_cat}", "#WorldNews", "#USNews")

    for default_tag in default_pool:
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
    if ck != "mwn":
        body = _strip_mwn_text(body, "")
        body = re.sub(r"(?i)^(?:⚠️\s*)?(?:BREAKING(?:\s+NEWS)?|ALERT)\s*[:\-—]\s*", "", body.strip())
    elif not is_emergency:
        body = re.sub(r"(?i)^(?:⚠️\s*)?BREAKING(?:\s+NEWS)?\s*[:\-—]\s*", "", body.strip())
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


def resolve_comment_delay_sec(ch: dict | None = None) -> int:
    raw = os.environ.get("COMMENT1_DELAY_SEC", "").strip()
    if not raw:
        if ch and ch.get("comment_delay_min_sec") is not None and ch.get("comment_delay_max_sec") is not None:
            lo = int(ch["comment_delay_min_sec"])
            hi = int(ch["comment_delay_max_sec"])
            return random.randint(min(lo, hi), max(lo, hi))
        return random.randint(45, 180)
    m = re.match(r"^(\d+)\s*[-,]\s*(\d+)$", raw)
    if m:
        a, b = int(m.group(1)), int(m.group(2))
        return random.randint(min(a, b), max(a, b))
    try:
        return max(0, int(raw))
    except Exception:
        return random.randint(45, 180)


def should_use_linkless_trust_comment(story: dict, channel_key: str, outro_key: str = "") -> bool:
    ck = (channel_key or "").strip().lower()
    if ck in ("sd", "msp"):
        return False
    title = (story.get("title") or "").strip()
    ctx = f"{title} {story.get('summary', '')}".lower()
    if re.search(r"\b(alert|storm|hurricane|tornado|wildfire|blackout|outage|emergency|warning|evacuat|flood|grid)\b", ctx):
        return False
    h = zlib.crc32(f"{ck}:{title}".encode("utf-8")) % 100
    is_debate = (
        outro_key in ("debate_cliffhanger", "short_punchy_stop")
        or "?" in title
        or bool(re.search(r"\b(trump|biden|congress|senate|court|tariff|fed|ban|lawsuit|policy|voters|debate)\b", ctx))
    )
    return h < (15 if is_debate else 10)


def build_linkless_discussion_comment(first_comment: str, story: dict) -> str:
    txt = re.sub(r"https?://\S+", "", first_comment or "")
    txt = re.sub(r"\b(?:mwnwire\.live|elesurvivor\.com)\S*", "", txt, flags=re.I)
    txt = _strip_mwn_text(txt, "")
    txt = re.sub(r"(?i)\b(read\s+(?:the\s+)?full\s+(?:story|report|breakdown)|full\s+details|source\s+links?|backup\s+readiness\s+gear)\s*:?\s*", "", txt)
    txt = re.sub(r"\s+\n", "\n", txt)
    txt = re.sub(r"\n{2,}", "\n", txt).strip(" \n-:—|")
    if len(txt) >= 25 and "?" in txt:
        return txt[:280]
    title = re.sub(r"\s+", " ", (story.get("title") or "this update").strip())
    short_t = title[:95].rstrip(" .,:;-")
    return f"Where do you stand on {short_t}? Drop your take below."


def compute_tts_speed(base_speed: float, story: dict, variant: str = "") -> float:
    title = (story.get("title") or "").strip()
    ctx = f"{title} {story.get('category', '')}".lower()
    h = zlib.crc32(title.encode("utf-8"))
    if re.search(r"\b(breaking|alert|urgent|storm|warning|emergency|strike|crash|surge|flash)\b", ctx) or variant in ("stat_flash", "daily_60s_brief", "versus_conflict"):
        mult = (1.01, 1.02, 1.03, 1.04)[h % 4]
    elif re.search(r"\b(analysis|explainer|why|how|report|timeline|investigation|deep|history)\b", ctx) or variant in ("timeline_chronicle", "document_reveal"):
        mult = (0.97, 0.98, 0.99, 1.00)[h % 4]
    else:
        mult = (0.97, 0.985, 1.00, 1.015, 1.03, 1.04)[h % 6]
    return round(max(0.92, min(1.15, float(base_speed) * mult)), 3)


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
        seen_article = False

        def _keep_only_article(match: re.Match) -> str:
            nonlocal seen_article
            u = match.group(0).rstrip(".,!?;:")
            if article_url and u == article_url and not seen_article:
                seen_article = True
                return u
            return ""

        cleaned = re.sub(r"https?://\S+", _keep_only_article, cleaned)
        cleaned = re.sub(r"[ \t]{2,}", " ", cleaned)
        cleaned = "\n".join(ln.strip() for ln in cleaned.splitlines() if ln.strip()).strip()
    if article_url and article_url not in cleaned:
        cleaned = f"{article_url}\n\n{cleaned}".strip() if cleaned else article_url
    return cleaned


def ai_write_reel_package(ch: dict, channel_key: str, story: dict, report: dict, article_url: str, cap_style: str, com_style: str, top_hooks: list | None = None, allow_gear_promo: bool = False, avoid_hooks: list | None = None, top_pacing: str | None = None, top_outro: str | None = None, top_first_comments: list | None = None, avoid_first_comments: list | None = None, evolution_memory: dict | None = None) -> dict | None:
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
    is_emg = is_true_emergency_story(story)
    default_kicker = (ch.get("default_kicker") or ch.get("badge") or "DAILY BRIEF").upper()
    curiosity_rule = (
        "CURIOSITY GAP RULE (CRITICAL): Do NOT spoil or summarize the entire article! Give the sharpest hook and 1-2 concrete stakes, then intentionally leave an open loop / unanswered consequence so viewers feel compelled to click mwnwire.live to read the full details.\n"
        if channel_key == "mwn"
        else "CURIOSITY GAP RULE (CRITICAL): Do NOT spoil or summarize the entire article! Give the sharpest hook and 1-2 concrete stakes, then intentionally leave an open loop / unanswered consequence so viewers check the full breakdown in the first comment.\n"
    )
    satellite_creator_rule = (
        f"INDEPENDENT CREATOR BRANDING RULE (CRITICAL): You are writing for '{ch['name']}', an independent creator/explainer channel. NEVER mention 'MWN', 'Meridian World News', 'mwnwire.live', or 'M | W | N' anywhere in kicker, headline, narration, outro, or caption. NEVER use 'BREAKING', 'ALERT DESK', or TV-news alert labels — set kicker to '{default_kicker}' or a calm topic label.\n"
        if channel_key != "mwn"
        else (
            "BREAKING LABEL RULE: This story IS a genuine emergency — you may use 'BREAKING' in kicker if appropriate.\n"
            if is_emg
            else "BREAKING LABEL RULE: This story is NOT an emergency — DO NOT use 'BREAKING' in kicker or caption; use 'WORLD BRIEFING' or a calm topic label instead.\n"
        )
    )
    editorial_voice = str((OPS_RULES.get("gemini_prompt_directives") or {}).get("editorial_voice") or "").strip()
    sys_prompt = (
        "You are a viral U.S. short-form news producer creating a 9:16 vertical Reel script in English.\n"
        f"Channel: {ch['name']} | Style: {ch['writing_style']}\n"
        + (f"Editorial Voice Directive: {editorial_voice}\n" if editorial_voice else "")
        + f"Pacing & Length Target: {pacing_name} — {pacing_rule}\n"
        f"Ending / Outro Style (MUST follow this exact angle so no two Reels end the same way): {outro_style}\n"
        + curiosity_rule
        + satellite_creator_rule
        + f"Winning Caption Formula to follow: {cap_style}\n"
        "FACEBOOK REEL CAPTION RULE (CRITICAL):\n"
        "- Caption MUST be ONLY 1-2 short debate-sparking sentences + 2-3 clean hashtags (max 3).\n"
        "- STRICTLY FORBIDDEN in caption: any URL (http://, https://, www.), any domain name (.com, .live, .net, .org, mwnwire.live, elesurvivor.com). Facebook throttles reach when captions contain URLs or domains.\n"
        "- ALL links (article_url, and elesurvivor.com ONLY when explicitly allowed by First-Comment Gear Rule) go ONLY in first_comment.\n"
        f"First-Comment Style ({com_label}): {com_rule} Keep it 1-2 short natural lines that spotlight ONE missing detail or direct impact on U.S. households to drive clicks—NEVER repeat the Reel's hook_narration or headline verbatim, and NEVER use stiff robotic phrases like 'Read the full report & join the reader debate here'.\n"
        + ("STATESIDE DISPATCH RULE: NEVER mention 'MWN', 'Meridian World News', 'mwnwire.live', or 'elesurvivor.com' in caption or narration; focus on practical U.S. family safety and emergency survival takeaways.\n" if channel_key == "sd" else "")
        + (f"Recent Top-Performing 3s Hooks to learn rhythm from: {top_hooks[:3]}\n" if top_hooks else "")
        + (f"Low-Retention Hooks to AVOID repeating: {avoid_hooks[:2]}\n" if avoid_hooks else "")
        + (f"Recent Top-Performing First Comments on this channel (learn the conversational tone & hook rhythm, NEVER copy verbatim): {top_first_comments[:3]}\n" if top_first_comments else "")
        + (f"Low-Engagement First Comments to AVOID repeating: {avoid_first_comments[:2]}\n" if avoid_first_comments else "")
        + format_evolution_prompt_block(evolution_memory, channel_key)
        + ("MAIN STREET PULSE CREATOR RULE: Open hook_narration within the first 5 words with a concrete dollar figure, price, rate, or American household wallet impact (e.g., 'Your grocery bill just shifted...', 'A $X billion move just hit...'). Set kicker to one of 'MONEY PULSE', 'MARKET CHECK', or 'COST OF LIVING' (NEVER 'BREAKING', NEVER 'MWN' or 'mwnwire.live'), and include \"bottom_line\": \"<= 52 char wallet takeaway\" in JSON.\n" if channel_key == "msp" else "")
        + ("First-Comment Gear Rule: Since this story is about weather/outages/readiness, you may add ONE brief natural mention of https://elesurvivor.com/ AFTER the exact article URL.\n" if allow_gear_promo else "First-Comment Gear Rule: Do NOT promote elesurvivor.com in this comment—link ONLY the exact article URL plus a natural reader debate question.\n")
        + "STRICT RULES:\n"
        "- Never invent facts, quotes, or numbers not in the article.\n"
        "- Keep headlines, narration, and captions journalistic, non-sensational, and compliant with Facebook Community Standards (no graphic violence, no clickbait deception, no incitement).\n"
        "- Write crisp, spoken-word American English narration (1 short punchy sentence per scene, <= 22 words).\n"
        "- Avoid AI clichés (no 'delve', 'tapestry', 'pivotal', 'underscore', 'landscape').\n"
        "- Return ONLY valid JSON with keys:\n"
        '  {"main_subject": "exact full name of main person/leader/entity in story", "secondary_visual": "2-4 word concrete Wikipedia photo query for a second real subject/place/building/object in the story (different from main_subject)", "kicker": "3-4 words uppercase", "headline": "punchy <= 75 chars", '
        '"hook_narration": "...", "context_heading": "2-4 words uppercase", "context_fact": "crisp 1-sentence context <= 115 chars", "context_narration": "...", '
        '"quote": "key 1-sentence excerpt <= 140 chars", '
        '"callout": "3-5 words", "evidence_narration": "...", '
        '"points_heading": "3-4 words uppercase", "points": ["point 1 <= 65 chars", "point 2", "point 3"], '
        '"points_narration": "...", "angle_heading": "2-4 words uppercase", "angle_text": "next implication <= 110 chars", "angle_narration": "...", '
        '"cta_prompt": "Follow channel or comment prompt <= 52 chars", "outro_narration": "...", '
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
                if len(scene_durs) == 4:
                    scenes_list = [
                        {"type": "hook", "duration": scene_durs[0], "kicker": parsed["kicker"], "headline": parsed["headline"][:72], "narration": parsed["hook_narration"]},
                        {"type": "context", "duration": scene_durs[1], "heading": parsed.get("context_heading", "THE STAKES"), "fact": (parsed.get("context_fact") or parsed.get("quote", ""))[:110], "narration": parsed.get("context_narration") or parsed["evidence_narration"]},
                        {"type": "points", "duration": scene_durs[2], "heading": parsed["points_heading"], "points": [pt[:48] for pt in parsed["points"][:3]], "narration": parsed["points_narration"]},
                        {"type": "outro", "duration": scene_durs[3], "cta_prompt": (parsed.get("cta_prompt") or "Save this alert — drop your state below")[:56], "narration": parsed["outro_narration"]},
                    ]
                else:
                    scenes_list = [
                        {"type": "hook", "duration": scene_durs[0], "kicker": parsed["kicker"], "headline": parsed["headline"][:84], "narration": parsed["hook_narration"]},
                        {"type": "context", "duration": scene_durs[1], "heading": parsed.get("context_heading", "THE CONTEXT"), "fact": (parsed.get("context_fact") or parsed.get("quote", ""))[:130], "narration": parsed.get("context_narration") or parsed["evidence_narration"]},
                        {"type": "evidence", "duration": scene_durs[2], "quote": parsed["quote"][:165], "callout": parsed["callout"], "narration": parsed["evidence_narration"]},
                        {"type": "points", "duration": scene_durs[3], "heading": parsed["points_heading"], "points": parsed["points"][:3], "narration": parsed["points_narration"]},
                    ]
                    if len(scene_durs) >= 6:
                        scenes_list.append({
                            "type": "angle", "duration": scene_durs[4],
                            "heading": parsed.get("angle_heading", "WHAT HAPPENS NEXT"),
                            "angle_text": (parsed.get("angle_text") or parsed.get("callout") or "")[:120],
                            "narration": parsed.get("angle_narration") or parsed["outro_narration"],
                        })
                    scenes_list.append({
                        "type": "outro", "duration": scene_durs[-1],
                        "cta_prompt": (parsed.get("cta_prompt") or f"Follow {ch['name']} for live updates")[:64],
                        "narration": parsed["outro_narration"],
                    })
                script = {
                    "channel": channel_key,
                    "source": story["source"],
                    "title": story.get("title", ""),
                    "main_subject": parsed.get("main_subject", ""),
                    "secondary_visual": parsed.get("secondary_visual", ""),
                    "bottom_line": parsed.get("bottom_line", ""),
                    "image": story.get("image", ""),
                    "scenes": scenes_list,
                }
                cat_tag = re.sub(r"[^A-Za-z0-9]", "", story.get("category", "")) or "USNews"
                clean_cap = sanitize_reel_caption(parsed["caption"], fallback_headline=story.get("title", ""), cat_tag=cat_tag, channel_key=channel_key, is_emergency=is_emg)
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


def build_channel_script(channel_key: str, story: dict, report: dict, is_emergency: bool = False) -> dict:
    paras = report.get("paragraphs", [])
    p0 = paras[0] if paras else (story.get("summary") or story["title"])
    p1 = paras[1] if len(paras) > 1 else story.get("summary") or p0
    pts = [p[:92].rsplit(" ", 1)[0] + "." for p in (paras[1:4] if len(paras) >= 4 else [p0, p1, story["title"]])]
    while len(pts) < 3:
        pts.append("Follow live updates and reader debate on MWN." if channel_key == "mwn" else "Follow for daily explainers and practical takeaways.")

    if channel_key == "mwn":
        kicker = "BREAKING BRIEFING" if is_emergency else "WORLD BRIEFING"
        heading, callout = "3 KEY TAKEAWAYS", "Why It Matters Globally"
        outro = "Read the full report at Meridian World News."
    elif channel_key == "atw":
        kicker, heading, callout = "GLOBAL BRIEF", "WHAT CHANGES NEXT", "Impact on Jobs & Tech"
        outro = "Follow American Tech Wire for daily AI and tech explainers."
    elif channel_key == "msp":
        kicker = random.choice(["MONEY PULSE", "MARKET CHECK", "COST OF LIVING"])
        heading, callout = "3 WALLET TAKEAWAYS", "What It Means For Your Money"
        outro = "Follow Main Street Pulse for daily money and market checks."
    elif channel_key == "sd":
        kicker, heading, callout = "DAILY STORY", "FAMILY ACTION PLAN", "Practical Readiness Steps"
        outro = "Save this guide and follow Stateside Dispatch for daily stories."
    elif channel_key == "ss":
        kicker, heading, callout = "TECH SHIFT", "WHAT CHANGES NEXT", "Impact on Tech & Work"
        outro = "Save this brief and follow Silicon Shift for daily AI and tech explainers."
    elif channel_key == "cc":
        kicker, heading, callout = "MONEY BRIEF", "3 WALLET TAKEAWAYS", "What It Means For Your Budget"
        outro = "Save this breakdown and follow Clear Cents Daily for daily household money briefs."
    elif channel_key == "hg":
        kicker, heading, callout = "GRID GUIDE", "72-HOUR ACTION PLAN", "Practical Grid & Storm Steps"
        outro = "Save this guide and follow Home Grid Guide for grid and storm readiness updates."
    elif channel_key == "pc":
        kicker, heading, callout = "PLAIN CONTEXT", "3 THINGS TO KNOW", "The Bottom Line"
        outro = "Share this explainer and follow Plain Context for 60-second daily breakdowns."
    else:
        kicker, heading, callout = "DAILY BRIEF", "3 THINGS TO WATCH NOW", "Key Takeaways"
        outro = "Follow for daily explainers and practical updates."

    return {
        "channel": channel_key,
        "source": story["source"],
        "title": story.get("title", ""),
        "image": story.get("image", ""),
        "scenes": [
            {"type": "hook", "duration": 3.8, "kicker": kicker, "headline": story["title"][:84], "narration": p0[:130]},
            {"type": "context", "duration": 5.2, "heading": "THE CONTEXT", "fact": (story.get("summary") or p0)[:120], "narration": (story.get("summary") or p0)[:130]},
            {"type": "evidence", "duration": 5.2, "quote": story.get("summary") or p0[:160], "callout": callout, "narration": p1[:130]},
            {"type": "points", "duration": 5.8, "heading": heading, "points": pts[:3], "narration": "Here are three key points everyone is watching on this story right now."},
            {"type": "angle", "duration": 4.8, "heading": "WHAT HAPPENS NEXT", "angle_text": callout, "narration": "Officials and markets are now watching what comes next."},
            {"type": "outro", "duration": 4.5, "narration": outro}
        ]
    }



ALL_VARIANTS = ["breaking_explainer", "timeline_chronicle", "versus_conflict", "stat_flash"]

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
    """Transforms the 4-6 scene structure into one of 4 distinct visual formats so consecutive Reels never look identical."""
    scenes = script.get("scenes", [])
    by_type = {sc.get("type"): sc for sc in scenes}
    s0 = by_type.get("hook") or scenes[0]
    s_ctx = by_type.get("context")
    s1 = by_type.get("evidence") or (scenes[1] if len(scenes) > 1 else s0)
    s2 = by_type.get("points") or (scenes[2] if len(scenes) > 2 else s1)
    s_ang = by_type.get("angle")
    s3 = by_type.get("outro") or scenes[-1]
    if variant == "breaking_explainer":
        return script
    if variant == "daily_60s_brief":
        m = re.search(r"(\$[\d,.]+[MBKT]?|[\d,.]+\s*(?:%|BPS|JOBS|HOURS|DAYS))", story["title"] + " " + story.get("summary", ""), re.I)
        big_stat = m.group(1).upper() if m else ("MONEY PULSE" if script.get("channel") == "msp" else "60S BRIEF")
        new_scenes = [
            {"type": "daily_brief", "duration": s0["duration"], "kicker": s0.get("kicker", "MONEY PULSE" if script.get("channel") == "msp" else "60S ECONOMY BRIEF"), "stat": big_stat, "headline": s0["headline"], "bottom_line": script.get("bottom_line") or s1.get("callout", "What this means for your wallet"), "narration": s0["narration"]},
        ]
        if s_ctx:
            new_scenes.append(s_ctx)
        new_scenes.extend([s1, s2])
        if s_ang:
            new_scenes.append(s_ang)
        new_scenes.append(s3)
        return {**script, "variant": variant, "scenes": new_scenes}
    if variant == "stat_flash":
        m = re.search(r"(\$[\d,.]+[MBK]?|[\d,]+\s*(?:JOBS|HOURS|DAYS|%))", story["title"] + " " + story.get("summary", ""), re.I)
        big_stat = m.group(1).upper() if m else ("BREAKING" if (script.get("channel") == "mwn" and is_true_emergency_story(story)) else "KEY STAT")
        new_scenes = [
            {"type": "stat_hero", "duration": s0["duration"], "kicker": s0.get("kicker", "BY THE NUMBERS"), "stat": big_stat, "headline": s0["headline"], "narration": s0["narration"]},
        ]
        if s_ctx:
            new_scenes.append(s_ctx)
        new_scenes.extend([s1, s2])
        if s_ang:
            new_scenes.append(s_ang)
        new_scenes.append(s3)
        return {**script, "variant": variant, "scenes": new_scenes}
    if variant == "timeline_chronicle":
        pts = s2.get("points", ["Initial development breaks", "Key official response", "What happens next"])
        steps = [
            {"label": "STEP 01 · TRIGGER", "text": pts[0] if len(pts) > 0 else s0.get("headline", "")},
            {"label": "STEP 02 · FALLOUT", "text": pts[1] if len(pts) > 1 else s1.get("callout", "")},
            {"label": "STEP 03 · NEXT MOVE", "text": pts[2] if len(pts) > 2 else "Markets and officials respond"},
        ]
        new_scenes = [
            {"type": "question", "duration": s0["duration"], "headline": s0.get("headline", story.get("title", "")), "question": s0.get("headline", story.get("title", "")), "narration": s0["narration"]},
        ]
        if s_ctx:
            new_scenes.append(s_ctx)
        new_scenes.extend([
            {"type": "timeline", "duration": s2["duration"], "heading": "HOW IT UNFOLDED", "steps": steps, "narration": s2["narration"]},
            s1,
        ])
        if s_ang:
            new_scenes.append(s_ang)
        new_scenes.append(s3)
        return {**script, "variant": variant, "scenes": new_scenes}
    if variant == "versus_conflict":
        pts = s2.get("points", [])
        new_scenes = [s0]
        if s_ctx:
            new_scenes.append(s_ctx)
        new_scenes.extend([
            {"type": "versus", "duration": s1["duration"], "heading": "TWO SIDES OF THE CLASH",
             "side_a_title": "THE PUSH", "side_a_text": pts[0] if len(pts) > 0 else s1.get("quote", "")[:90],
             "side_b_title": "THE PUSHBACK", "side_b_text": pts[1] if len(pts) > 1 else s1.get("callout", "Growing scrutiny from critics"),
             "narration": s1["narration"]},
            {"type": "question", "duration": s2.get("duration", 4.5), "headline": "WHO WINS THIS STANDOFF?", "question": "WHO WINS THIS STANDOFF?", "narration": s2["narration"]},
        ])
        if s_ang:
            new_scenes.append(s_ang)
        new_scenes.append(s3)
        return {**script, "variant": variant, "scenes": new_scenes}
    return script


def ai_pick_niche_story(ch: dict, candidates: list[dict], top_categories: list | None = None, reports: dict | None = None, winning_topics: list[str] | None = None) -> dict | str | None:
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
        + (f"EVOLUTION TOPIC TIE-BREAKER: Among candidates that strictly pass the niche rule, give a light preference to topics matching: {winning_topics[:5]}.\n" if winning_topics else "")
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


_FEED_STOPWORDS = frozenset({
    "this", "that", "with", "from", "have", "will", "what", "when", "your",
    "about", "after", "into", "over", "says", "said", "more", "than", "they",
    "their", "been", "were", "could", "would", "should", "here", "there",
})


def fetch_recent_page_feed_texts(comp_key: str, page_id: str, limit: int = 15) -> list[str]:
    if not comp_key or not page_id:
        return []
    try:
        gp = mcp_exec(comp_key, "FACEBOOK_GET_PAGE_POSTS", {"page_id": page_id, "limit": limit})
        gtxt = gp.get("result", {}).get("content", [{}])[0].get("text", "")
        gposts = json.loads(gtxt)["data"]["results"][0]["response"]["data"].get("data", [])
        texts: list[str] = []
        for item in gposts:
            if not isinstance(item, dict):
                continue
            for k in ("message", "story"):
                val = str(item.get(k) or "").strip()
                if val:
                    texts.append(val)
        return texts
    except Exception as exc:
        print(f"  [LIVE FEED WARN] Could not fetch recent posts for page {page_id}: {exc}")
        return []


def is_in_live_page_feed(title: str, feed_texts: list[str]) -> bool:
    norm_title = normalize_title(title)
    if len(norm_title) < 12 or not feed_texts:
        return False
    title_words = {
        w for w in norm_title.split()
        if len(w) >= 4 and w not in _FEED_STOPWORDS
    }
    for msg in feed_texts:
        norm_msg = normalize_title(msg)
        if not norm_msg:
            continue
        if len(norm_title) >= 18 and norm_title in norm_msg:
            return True
        if len(title_words) >= 4:
            msg_words = {
                w for w in norm_msg.split()
                if len(w) >= 4 and w not in _FEED_STOPWORDS
            }
            if msg_words:
                overlap = len(title_words & msg_words) / len(title_words)
                if overlap >= 0.70 or (len(title_words) >= 6 and overlap >= 0.65):
                    return True
    return False


def commit_and_push_posted_log_ci(posted_path: Path, extra_paths: list[Path] | None = None) -> None:
    if os.environ.get("GITHUB_ACTIONS") != "true":
        return
    try:
        import shutil
        subprocess.run(["git", "config", "user.name", "github-actions[bot]"], check=False, timeout=30)
        subprocess.run(["git", "config", "user.email", "41898282+github-actions[bot]@users.noreply.github.com"], check=False, timeout=30)
        targets = [posted_path] + [p for p in (extra_paths or []) if p and p.exists()]
        rel_files = []
        backup_dir = Path("/tmp/local_json_backup_inc")
        shutil.rmtree(backup_dir, ignore_errors=True)
        for p in targets:
            if not p.exists():
                continue
            rel = str(p).replace("\\", "/")
            rel_files.append(rel)
            dst = backup_dir / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(p, dst)
            subprocess.run(["git", "add", rel], check=False, timeout=30)
        if not rel_files:
            return
        diff_res = subprocess.run(["git", "diff", "--cached", "--quiet"], check=False, timeout=30)
        if diff_res.returncode == 0:
            return
        msg = f"chore(reels): incremental log after publish ({datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')})"
        subprocess.run(["git", "commit", "-m", msg], check=True, timeout=60)
        for attempt in range(1, 4):
            pull_res = subprocess.run(["git", "pull", "--rebase", "--autostash", "origin", "main"], check=False, timeout=120)
            if pull_res.returncode == 0:
                push_res = subprocess.run(["git", "push", "origin", "main"], check=False, timeout=120)
                if push_res.returncode == 0:
                    print(f"  [LOG PUSH OK] Incrementally pushed {', '.join(rel_files)} to origin/main")
                    return
            subprocess.run(["git", "rebase", "--abort"], check=False, stderr=subprocess.DEVNULL, timeout=30)
            subprocess.run(["git", "fetch", "origin", "main"], check=False, timeout=120)
            subprocess.run(["git", "reset", "--hard", "origin/main"], check=False, timeout=60)
            subprocess.run(["python3", "scripts/merge_json_logs.py", str(backup_dir), *rel_files], check=False, timeout=60)
            for rel in rel_files:
                if Path(rel).exists():
                    subprocess.run(["git", "add", rel], check=False, timeout=30)
            if subprocess.run(["git", "diff", "--cached", "--quiet"], check=False, timeout=30).returncode != 0:
                subprocess.run(["git", "commit", "-m", msg], check=False, timeout=60)
            if subprocess.run(["git", "push", "origin", "main"], check=False, timeout=120).returncode == 0:
                print(f"  [LOG PUSH OK] Merged & incrementally pushed {', '.join(rel_files)} to origin/main")
                return
            time.sleep(attempt * 3)
        print("  [LOG PUSH WARN] Incremental push did not complete; workflow final step will retry.")
    except Exception as exc:
        print(f"  [LOG PUSH WARN] Incremental commit/push skipped: {exc}")


def build_broll_exclusions(
    all_posted: list[dict],
    channel_key: str,
    recent_posts_limit: int = 50,
    same_channel_first_limit: int = 15,
) -> tuple[list[str], list[str]]:
    sorted_posted = sorted(all_posted, key=lambda p: str(p.get("posted_at") or ""))
    same_ch_posts = [
        p for p in sorted_posted
        if p.get("channel") == channel_key and (p.get("broll_urls") or [])
    ]
    excl_first = list(dict.fromkeys(
        str(p["broll_urls"][0]).strip()
        for p in same_ch_posts[-same_channel_first_limit:]
        if p["broll_urls"][0] and str(p["broll_urls"][0]).strip()
    ))
    recent_posts = [p for p in sorted_posted if (p.get("broll_urls") or [])][-recent_posts_limit:]
    excl_all_list: list[str] = []
    seen: set[str] = set()
    for p in recent_posts:
        for u in (p.get("broll_urls") or []):
            us = str(u or "").strip()
            if us and us not in seen:
                seen.add(us)
                excl_all_list.append(us)
    for u in excl_first:
        if u not in seen:
            seen.add(u)
            excl_all_list.append(u)
    return excl_all_list, excl_first


def post_first_comment(comp_key: str, ck: str, page_id: str, pid: str, cmsg: str, orig_delay: int, posted: list, posted_path: Path):
    target_obj_id = pid
    try:
        gp = mcp_exec(comp_key, "FACEBOOK_GET_PAGE_POSTS", {"page_id": page_id, "limit": 5})
        gtxt = gp.get("result", {}).get("content", [{}])[0].get("text", "")
        gposts = json.loads(gtxt)["data"]["results"][0]["response"]["data"].get("data", [])
        assigned_cids = {str(r.get("composite_id") or "") for r in posted if r.get("post_id") != pid and r.get("composite_id")}
        matched_gpid = ""
        for gp_item in gposts:
            gpid = str(gp_item.get("id", ""))
            if gpid == f"{page_id}_{pid}":
                matched_gpid = gpid
                break
        if not matched_gpid:
            recent_matches = []
            for gp_item in gposts:
                gpid = str(gp_item.get("id", ""))
                ct = gp_item.get("created_time", "")
                if gpid.startswith(f"{page_id}_") and gpid not in assigned_cids and ct:
                    age_sec = abs(time.time() - datetime.fromisoformat(ct.replace("Z", "+00:00").replace("+0000", "+00:00")).timestamp())
                    if age_sec < 900:
                        recent_matches.append((age_sec, gpid))
            if recent_matches and (len(recent_matches) == 1 or len(gposts) == 1):
                recent_matches.sort(key=lambda x: x[0])
                matched_gpid = recent_matches[0][1]
        if matched_gpid:
            target_obj_id = matched_gpid
            disk_posted = _load_json_safe(posted_path, posted)
            if not isinstance(disk_posted, list):
                disk_posted = list(posted)
            for lst in (disk_posted, posted):
                for rec in reversed(lst):
                    if rec.get("post_id") == pid:
                        rec["composite_id"] = matched_gpid
                        break
            disk_posted = prune_timestamped_records(disk_posted, ts_keys=("posted_at",), retention_days=90, max_items=1000)
            posted_path.write_text(json.dumps(disk_posted, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
            print(f"[{ck.upper()}] Resolved author composite object_id={target_obj_id}")
    except Exception as e:
        print(f"[{ck.upper()}] [COMPOSITE ID WARN] {e}")

    abort_markers = (
        "400", "401", "403", "spam", "rate limit", "frequency",
        "restricted", "blocked", "temporarily",
        '"code": 368', '"code": 32', '"code": 4', '"code": 190', '"code": 200', '"code": 10',
    )
    for retry_wait in (0, 20, 30):
        if retry_wait:
            time.sleep(retry_wait)
        cres = mcp_exec(comp_key, "FACEBOOK_CREATE_COMMENT", {"page_id": page_id, "object_id": target_obj_id, "message": cmsg})
        if is_composio_success(cres):
            print(f"[{ck.upper()}] [COMMENT OK] posted as author ({target_obj_id}) after ~{orig_delay}s")
            return
        cres_low = json.dumps(cres, ensure_ascii=False).lower()
        if any(m in cres_low for m in abort_markers):
            print(f"[{ck.upper()}] [COMMENT ABORT] Permanent/anti-spam error — stopping retries to protect account: {cres_low[:260]}")
            return
        if target_obj_id != pid:
            target_obj_id = pid
        print(f"[{ck.upper()}] [COMMENT RETRY] waiting {retry_wait or 20}s...")


def flush_due_comments(pending_comments: list, default_comp_key: str, posted: list, posted_path: Path):
    if not pending_comments:
        return
    now = time.time()
    due = [item for item in pending_comments if item[0] <= now]
    if not due:
        return
    due.sort(key=lambda x: x[0])
    for item in due:
        pending_comments.remove(item)
        _, ck, page_id, pid, cmsg, orig_delay, item_comp_key = item
        use_key = item_comp_key or default_comp_key
        if not use_key:
            continue
        try:
            post_first_comment(use_key, ck, page_id, pid, cmsg, orig_delay, posted, posted_path)
        except Exception as exc:
            print(f"[{ck.upper()}] [COMMENT ERROR] {exc}")


def _compute_7d_avg_reach(ck: str, ch: dict, live_pid: str = "") -> tuple[float, int]:
    """Compute 7-day average reach/views per Reel from post_snapshots.json (fallback metrics_history.json)."""
    pid = str(live_pid or ch.get("page_id") or "").strip()
    cutoff = (datetime.now(timezone.utc) - timedelta(days=7)).strftime("%Y-%m-%d")
    snaps = _load_json_safe(Path("data/post_snapshots.json"), {})
    page_snap = (snaps.get("pages") or {}).get(pid) or {}
    latest = page_snap.get("latest_lifetime") or page_snap.get("latest") or {}
    vals: list[int] = []
    for _, meta in latest.items():
        if not isinstance(meta, dict):
            continue
        dt_str = str(meta.get("created_date") or meta.get("created_time") or meta.get("last_seen") or "")[:10]
        if dt_str and dt_str >= cutoff:
            v = max(int(meta.get("reach") or 0), int(meta.get("views") or 0))
            vals.append(v)
    if vals:
        return (sum(vals) / len(vals), len(vals))
    hist = _load_json_safe(Path("data/metrics_history.json"), {})
    for p in hist.get("pages") or []:
        if isinstance(p, dict) and (p.get("channel") == ck or str(p.get("page_id") or "") == pid):
            posts_tracked = max(1, int(p.get("posts_tracked") or 1))
            tot = max(int(p.get("lifetime_reach") or 0), int(p.get("lifetime_views") or 0))
            if tot > 0:
                return (tot / posts_tracked, posts_tracked)
    return (0.0, 0)


def _check_reach_protection(ck: str, ch: dict, live_pid: str = "", now_utc: datetime | None = None) -> tuple[bool, float, int, int]:
    """Return (triggered, avg_7d, sample_n, consecutive_low_days) per ops_rules reach_protection."""
    now_utc = now_utc or datetime.now(timezone.utc)
    rp = (OPS_RULES.get("facebook_reels_policy") or {}).get("reach_protection") or {}
    threshold = float(rp.get("low_reach_threshold_7d", 50))
    consec_trigger = max(1, int(rp.get("consecutive_low_days_trigger", 3)))

    avg_7d, sample_n = _compute_7d_avg_reach(ck, ch, live_pid=live_pid)
    if sample_n == 0 or avg_7d >= threshold:
        return (False, avg_7d, sample_n, 0)

    pid = str(live_pid or ch.get("page_id") or "").strip()
    low_days = 0

    snaps = _load_json_safe(Path("data/post_snapshots.json"), {})
    page_snap = (snaps.get("pages") or {}).get(pid) or {}
    latest = page_snap.get("latest_lifetime") or page_snap.get("latest") or {}
    dated_posts: list[tuple[str, int]] = []
    for meta in latest.values():
        if not isinstance(meta, dict):
            continue
        dt_str = str(meta.get("created_date") or meta.get("created_time") or meta.get("last_seen") or "")[:10]
        if len(dt_str) == 10:
            v = max(int(meta.get("reach") or 0), int(meta.get("views") or 0))
            dated_posts.append((dt_str, v))

    if dated_posts:
        for day_offset in range(consec_trigger):
            end_d = (now_utc - timedelta(days=day_offset)).date()
            start_d = end_d - timedelta(days=6)
            s_iso, e_iso = start_d.isoformat(), end_d.isoformat()
            vals = [v for dt_s, v in dated_posts if s_iso <= dt_s <= e_iso]
            if vals and (sum(vals) / len(vals)) < threshold:
                low_days += 1
            else:
                break
        return (low_days >= consec_trigger, avg_7d, sample_n, low_days)

    hist = _load_json_safe(Path("data/metrics_history.json"), {})
    daily_list = [d for d in (hist.get("daily") or []) if isinstance(d, dict) and d.get("date")]
    daily_list.sort(key=lambda d: str(d.get("date")), reverse=True)
    for entry in daily_list:
        by_page = entry.get("by_page") or {}
        if not isinstance(by_page, dict) or pid not in by_page:
            continue
        p_meta = by_page[pid] or {}
        day_val = max(int(p_meta.get("daily_reach") or p_meta.get("reach") or 0), int(p_meta.get("daily_views") or p_meta.get("views") or 0))
        if day_val < threshold:
            low_days += 1
            if low_days >= consec_trigger:
                break
        else:
            break
    return (low_days >= consec_trigger, avg_7d, sample_n, low_days)


def get_warmup_state(
    ch: dict,
    posted: list,
    ck: str,
    now_utc: datetime | None = None,
    live_pid: str = "",
    cluster_channels: list[str] | None = None,
    ignore_slot_schedule: bool = False,
) -> dict:
    """Computes daily post cap, comment delay, and outbound-link comment probability (supports ramp_schedule & legacy warmup)."""
    now_utc = now_utc or datetime.now(timezone.utc)
    if now_utc.tzinfo is None:
        now_utc = now_utc.replace(tzinfo=timezone.utc)
    rp = (OPS_RULES.get("facebook_reels_policy") or {}).get("reach_protection") or {}
    prot_max_daily = int(rp.get("protective_max_daily_posts", 2))
    prot_link_prob = float(rp.get("protective_link_comment_prob", 0.25))
    rp_triggered, rp_avg_7d, rp_n, rp_days = _check_reach_protection(ck, ch, live_pid=live_pid, now_utc=now_utc)

    ramp_schedule = ch.get("ramp_schedule")
    launch_date_str = str(ch.get("launch_date") or "").strip()
    if isinstance(ramp_schedule, list) and ramp_schedule and launch_date_str:
        use_vn_tz = str(ch.get("ramp_timezone") or "").strip().lower() in ("asia/ho_chi_minh", "vn", "utc+7")
        vn_tz = timezone(timedelta(hours=7))
        now_local = now_utc.astimezone(vn_tz) if use_vn_tz else now_utc
        today_local_str = now_local.strftime("%Y-%m-%d")
        try:
            launch_d = date.fromisoformat(launch_date_str)
            days_since_launch = (now_local.date() - launch_d).days
            day_index = max(1, days_since_launch + 1)
        except Exception:
            days_since_launch = 0
            day_index = 1
        stage = ramp_schedule[-1]
        for st in ramp_schedule:
            if int(st.get("min_day", 1)) <= day_index <= int(st.get("max_day", 9999)):
                stage = st
                break
        if use_vn_tz:
            recent_today = 0
            for item in posted:
                if item.get("channel") != ck:
                    continue
                ts_raw = str(item.get("posted_at") or "").strip()
                if not ts_raw:
                    continue
                try:
                    ts = datetime.fromisoformat(ts_raw.replace("Z", "+00:00"))
                    if ts.tzinfo is None:
                        ts = ts.replace(tzinfo=timezone.utc)
                    if ts.astimezone(vn_tz).strftime("%Y-%m-%d") == today_local_str:
                        recent_today += 1
                except Exception:
                    continue
        else:
            recent_today = sum(
                1 for item in posted
                if item.get("channel") == ck and str(item.get("posted_at") or "").startswith(today_local_str)
            )
        max_daily = int(stage.get("max_daily_posts") or 2)
        link_prob = float(stage.get("link_comment_prob", 0.15))
        min_7d = stage.get("min_7d_avg_reach")
        if min_7d is not None:
            avg_7d, sample_n = _compute_7d_avg_reach(ck, ch, live_pid=live_pid)
            if sample_n == 0 or avg_7d < float(min_7d):
                link_prob = float(stage.get("fallback_link_comment_prob", 0.45))
                print(
                    f"[RAMP][SAFETY-GATE] {ck.upper()} day={day_index}: 7d_avg_reach={avg_7d:.1f} < {min_7d} "
                    f"(n={sample_n}) -> holding link_comment_prob at {link_prob}"
                )
            else:
                print(
                    f"[RAMP] {ck.upper()} day={day_index} stage={stage.get('stage')}: "
                    f"max_daily={max_daily}, link_prob={link_prob}, 7d_avg_reach={avg_7d:.1f} (n={sample_n})"
                )
        else:
            print(
                f"[RAMP] {ck.upper()} day={day_index} stage={stage.get('stage')}: "
                f"max_daily={max_daily}, link_prob={link_prob}"
            )
        skip_rp_until = str(ch.get("skip_reach_protection_until") or "").strip()
        rp_grace = bool(skip_rp_until and today_local_str <= skip_rp_until)
        rp_applied = bool(rp_triggered and days_since_launch >= 7 and not rp_grace)
        if rp_applied:
            max_daily = min(max_daily, prot_max_daily)
            link_prob = min(link_prob, prot_link_prob)
            print(
                f"[REACH-PROTECTION] {ck.upper()} 7d_avg_reach={rp_avg_7d:.1f} (n={rp_n}, low_days={rp_days}) "
                f"-> capping max_daily_posts={max_daily}, link_comment_prob={link_prob}"
            )
        skip = recent_today >= max_daily
        skip_reason = "daily_quota_reached" if skip else ""
        if not skip and stage.get("random_slot_mode") is True and not ignore_slot_schedule:
            ch_grp = str(ch.get("account_group") or "acc1").strip().lower()
            allowed_hours = (
                ch.get("allowed_slots_vn")
                or ((OPS_RULES.get("clusters") or {}).get(ch_grp) or {}).get("allowed_slots_vn")
                or [0, 5, 8, 20]
            )
            grp_channels = (
                cluster_channels
                or ((OPS_RULES.get("clusters") or {}).get(ch_grp) or {}).get("channels")
                or [ck]
            )
            allowed_now, slot_info = should_run_in_current_slot(
                ck,
                today_local_str,
                now_utc,
                grp_channels,
                [int(h) for h in allowed_hours],
                max_daily,
                recent_today,
                group_key=ch_grp,
            )
            print(
                f"[SLOT-PLAN] {ck.upper()} vn_date={today_local_str} slot={slot_info['slot_idx']} "
                f"assigned={slot_info['assigned']} reason={slot_info['reason']}"
            )
            if not allowed_now:
                skip = True
                skip_reason = str(slot_info.get("reason") or "not_assigned_slot")
        return {
            "active": True,
            "ramp": True,
            "reach_protection": rp_applied,
            "day_index": day_index,
            "stage": str(stage.get("stage") or ""),
            "max_daily_posts": max_daily,
            "recent_24h": recent_today,
            "skip": skip,
            "skip_reason": skip_reason,
            "link_comment_prob": link_prob,
            "comment_delay_min_sec": int(stage.get("comment_delay_min_sec") or 300),
            "comment_delay_max_sec": int(stage.get("comment_delay_max_sec") or 600),
        }

    today_vn = now_utc.astimezone(timezone(timedelta(hours=7))).strftime("%Y-%m-%d")
    warmup_until = ch.get("warmup_until") or ""
    if not warmup_until or today_vn >= warmup_until:
        base_link_prob = float(ch.get("link_comment_prob", 1.0))
        days_since_launch = None
        if launch_date_str:
            try:
                days_since_launch = (now_utc.date() - date.fromisoformat(launch_date_str)).days
            except Exception:
                days_since_launch = 0
        post_warmup = days_since_launch is None or days_since_launch >= 7
        rp_applied = bool(rp_triggered and post_warmup)
        if rp_applied:
            today_utc_str = now_utc.strftime("%Y-%m-%d")
            recent_today = sum(
                1 for item in posted
                if item.get("channel") == ck and str(item.get("posted_at") or "").startswith(today_utc_str)
            )
            base_max_daily = ch.get("max_daily_posts")
            eff_max_daily = min(int(base_max_daily), prot_max_daily) if base_max_daily is not None else prot_max_daily
            eff_link_prob = min(base_link_prob, prot_link_prob)
            print(
                f"[REACH-PROTECTION] {ck.upper()} 7d_avg_reach={rp_avg_7d:.1f} (n={rp_n}, low_days={rp_days}) "
                f"-> capping max_daily_posts={eff_max_daily}, link_comment_prob={eff_link_prob}"
            )
            return {
                "active": True,
                "reach_protection": True,
                "max_daily_posts": eff_max_daily,
                "recent_24h": recent_today,
                "skip": recent_today >= eff_max_daily,
                "link_comment_prob": eff_link_prob,
            }
        return {
            "active": False,
            "reach_protection": False,
            "max_daily_posts": None,
            "recent_24h": 0,
            "skip": False,
            "link_comment_prob": base_link_prob,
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
        "reach_protection": False,
        "max_daily_posts": max_daily,
        "recent_24h": recent_24h,
        "skip": recent_24h >= max_daily,
        "link_comment_prob": link_prob,
    }


NICHE_PRIORITY_CHANNELS = ("atw", "msp", "sd", "am", "sr", "ed", "ss", "cc", "hg")
GENERAL_CHANNELS = ("mwn", "pc")


def order_channels_niche_first(ch_list: list[str], rng=None) -> list[str]:
    """Order channels so strict niche pages (atw, msp, sd, am, sr, ed) pick stories before broad pages (mwn).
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


def _load_json_safe(path: Path, default):
    if not path.exists():
        return default
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, type(default)) else default
    except Exception:
        return default


def load_evolution_memory(channel_key: str, path: Path = Path("data/evolution_memory.json")) -> dict:
    """Return active evolution memory for channel_key, or {} if missing / collecting_data."""
    data = _load_json_safe(path, {})
    if not isinstance(data, dict):
        return {}
    entry = (data.get("channels") or {}).get(channel_key)
    if isinstance(entry, dict) and entry.get("status") == "active":
        return entry
    return {}


def format_evolution_prompt_block(evo_mem: dict | None, channel_key: str) -> str:
    """Format a <=150-word self-learning prompt block from active evolution memory."""
    if not isinstance(evo_mem, dict) or evo_mem.get("status") != "active":
        return ""
    hygiene = OPS_RULES.get("brand_hygiene") or {}
    flagship = str(hygiene.get("flagship_channel") or "mwn").strip().lower()
    forbidden_terms = [str(t).strip() for t in (hygiene.get("satellite_forbidden_terms") or []) if str(t).strip()]
    is_sat = str(channel_key or "").strip().lower() != flagship

    def _clean(items: list) -> list[str]:
        out = []
        for x in items[:3]:
            s = str(x or "").strip()
            if is_sat and forbidden_terms:
                for term in forbidden_terms:
                    s = re.sub(rf"(?<![a-z0-9]){re.escape(term)}(?![a-z0-9])", " ", s, flags=re.IGNORECASE)
                s = re.sub(r"\s+", " ", s).strip()
            if s:
                out.append(s[:140])
        return out

    hooks = _clean(evo_mem.get("winning_hooks") or [])
    flops = _clean(evo_mem.get("losing_patterns") or [])
    if not hooks and not flops:
        return ""

    parts = ["EVOLUTION MEMORY (14d channel performance — obey ops_rules & brand hygiene; NEVER copy old phrases verbatim):"]
    if hooks:
        parts.append("Winning hook structures/angles (emulate rhythm only, write fresh wording): " + " | ".join(hooks))
    if flops:
        parts.append("Flop patterns to avoid: " + " | ".join(flops))
    block = "\n".join(parts)
    words = block.split()
    if len(words) > 150:
        block = " ".join(words[:150])
    return block + "\n"


def compute_evolution_topic_bonus(story: dict, winning_topics: list[str]) -> float:
    """Soft topic boost (0.0..3.0) for 80% Exploit mode after hard filters."""
    if not winning_topics:
        return 0.0
    haystack = f"{story.get('title', '')} {story.get('summary', '')} {story.get('category', '')}".lower()
    bonus = 0.0
    for tp in winning_topics:
        t = str(tp or "").strip().lower()
        if not t:
            continue
        if t in haystack:
            bonus += 1.5
        else:
            tokens = [tok for tok in re.findall(r"[a-z0-9]{4,}", t)]
            if tokens and all(tok in haystack for tok in tokens):
                bonus += 1.0
    return min(3.0, bonus)


def main():
    try:
        sys.stdout.reconfigure(line_buffering=True)
        sys.stderr.reconfigure(line_buffering=True)
    except Exception:
        pass
    publish_attempts = 0
    publish_successes = 0
    channel_errors = 0
    ap = argparse.ArgumentParser()
    ap.add_argument("--account-group", choices=["all", "acc1", "acc2", "acc3"], default="all")
    ap.add_argument("--channels", default="mwn,atw,msp,sd")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--jitter-max-sec", type=int, default=0)
    ap.add_argument("--page-stagger-min-sec", type=int, default=900)
    ap.add_argument("--page-stagger-max-sec", type=int, default=1500)
    ap.add_argument("--min-gap-hours", type=float, default=0.0)
    ap.add_argument("--schedule-delay-min", type=int, default=0, help="If > 0, publish Reels as SCHEDULED N minutes ahead (min 15 enforced)")
    ap.add_argument("--ignore-slot-schedule", action="store_true", help="Bypass per-day random slot filtering")
    args = ap.parse_args()

    channels = json.loads(Path("channels.json").read_text(encoding="utf-8"))
    raw_ch_list = [c.strip() for c in args.channels.split(",") if c.strip()]
    if args.account_group != "all":
        raw_ch_list = [c for c in raw_ch_list if channels.get(c, {}).get("account_group", "acc1") == args.account_group]

    effective_group = args.account_group
    if effective_group == "all" and raw_ch_list:
        if all(channels.get(c, {}).get("account_group", "acc1") == "acc3" for c in raw_ch_list):
            effective_group = "acc3"
        elif all(channels.get(c, {}).get("account_group", "acc1") == "acc2" for c in raw_ch_list):
            effective_group = "acc2"
    posted_path = get_posted_log_path(effective_group)
    posted = _load_json_safe(posted_path, [])
    all_posted = load_all_posted_reels()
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
    strategy = _load_json_safe(Path("data/winning_strategy.json"), {})
    queue_path = Path("data/ai_queue.json")
    ai_queue = _load_json_safe(queue_path, {})
    sd_photo_posts = (_load_json_safe(Path("data/sd_posted.json"), {}) or {}).get("posts") or []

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

    if effective_group == "acc3":
        comp_key = os.environ.get("COMPOSIO_API_KEY_ACC3", "").strip()
    elif effective_group == "acc2":
        comp_key = os.environ.get("COMPOSIO_API_KEY_ACC2", "").strip()
    else:
        comp_key = os.environ.get("COMPOSIO_API_KEY", "").strip()
    out_dir = Path("out")
    out_dir.mkdir(exist_ok=True)
    page_id_cache: dict = {}

    pending_comments = []
    global_posted_urls = {p.get("story_url", "").strip() for p in posted if p.get("post_id") and p.get("story_url")}
    global_posted_titles = {normalize_title(p.get("title", "")) for p in posted if p.get("post_id") and p.get("title")}
    used_urls_this_run = set()
    used_titles_this_run = set()
    used_variants_this_run = set()
    ALL_VARIANTS = ["breaking_explainer", "timeline_chronicle", "versus_conflict", "stat_flash"]
    force_acc1 = os.environ.get("FORCE_ACC1", "").strip().lower() in ("1", "true", "yes")
    paused_groups = get_paused_account_groups(OPS_RULES)
    comment_paused_groups = get_comment_paused_account_groups(OPS_RULES)
    if force_acc1:
        paused_groups.discard("acc1")
        comment_paused_groups.discard("acc1")

    ch_list = []
    for ck in raw_ch_list:
        if ck not in channels:
            print(f"[{ck.upper()}] [SKIP] Unknown channel in channels.json")
            continue
        if channels[ck].get("enabled", True) is False:
            print(f"[{ck.upper()}] [DISABLED] Skipping {ck.upper()} (enabled=false in channels.json)")
            continue
        ch_grp = str(channels[ck].get("account_group") or "acc1").strip().lower()
        if ch_grp in paused_groups and not args.dry_run:
            print(f"[{ck.upper()}] [PAUSED] Skipping {ck.upper()} (account_group={ch_grp} paused in ops_rules.json)")
            continue
        if channels[ck].get("pipeline_mode") in ("graphic_novel_queue", "folded_world_queue", "youtube_shorts_queue", "disabled"):
            print(f"[{ck.upper()}] [SKIP] Skipping {ck.upper()} (pipeline_mode={channels[ck].get('pipeline_mode')}; handled by dedicated queue publisher)")
            continue
        ch_list.append(ck)
    ch_list = order_channels_niche_first(ch_list)
    print(f"Channel allocation order (niche-first): {', '.join(c.upper() for c in ch_list)}")
    bgm_resolver = DriveBGMResolver.from_env() if not args.dry_run else DriveBGMResolver.inactive("dry_run")
    published_or_attempted_idx = 0
    for ci, ck in enumerate(ch_list):
        ch = channels[ck]
        ch_grp = str(ch.get("account_group") or "acc1").strip().lower()
        ch_comp_key = resolve_composio_key(ch)
        if not ch_comp_key and not args.dry_run:
            print(f"[{ck.upper()}] [AUTH ERROR] Missing secret {ch.get('composio_key_env', 'COMPOSIO_API_KEY')} for {ck}; skipping")
            continue
        live_pid = resolve_live_page_id(ch_comp_key, ch, page_id_cache) if ch_comp_key else str(ch.get("page_id") or "")
        if not live_pid and not args.dry_run:
            print(f"[{ck.upper()}] [PAGE_ID ERROR] Could not resolve live Graph API page_id for {ch.get('name', ck)}; skipping before render")
            continue
        grp_channels = ((OPS_RULES.get("clusters") or {}).get(ch_grp) or {}).get("channels")
        warmup = get_warmup_state(
            ch,
            posted,
            ck,
            live_pid=live_pid,
            cluster_channels=grp_channels,
            ignore_slot_schedule=(args.ignore_slot_schedule or force_acc1),
        )
        if warmup["skip"]:
            reason = warmup.get("skip_reason") or "daily_quota_reached"
            print(
                f"[{ck.upper()}] [WARMUP/RAMP] Skipping {ck.upper()} ({reason}): "
                f"{warmup['recent_24h']}/{warmup['max_daily_posts']} posts today"
            )
            continue
        if published_or_attempted_idx > 0 and args.page_stagger_max_sec > 0 and not args.dry_run:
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
        published_or_attempted_idx += 1
        try:
            live_feed_texts = (
                fetch_recent_page_feed_texts(ch_comp_key, live_pid, limit=15)
                if (not args.dry_run and ch_comp_key and live_pid)
                else []
            )
            if live_feed_texts:
                print(f"[{ck.upper()}] [LIVE FEED] Loaded {len(live_feed_texts)} recent feed texts for duplicate check")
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
                dup_ok, dup_reason = is_duplicate_topic_24h(
                    ck, c_title, posted, cross_channel=(ck == "sd"), extra_posts=(sd_photo_posts if ck == "sd" else None)
                )
                if dup_ok:
                    print(f"[{ck.upper()}] [SKIP AI_QUEUE] {c_title[:60]} ({dup_reason})")
                    if args.dry_run:
                        break
                    continue
                if is_in_live_page_feed(c_title, live_feed_texts):
                    print(f"[{ck.upper()}] [SKIP AI_QUEUE LIVE FEED] {c_title[:60]}")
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
                is_readiness = is_readiness_story({
                    "title": q_item.get("title", ""),
                    "summary": q_item.get("caption", ""),
                    "category": story.get("category", ""),
                })
                allow_gear = ck in ("sr", "sd", "hg") and is_readiness
                used_urls_this_run.add(story["url"])
                used_titles_this_run.add(normalize_title(story.get("title", "")))
                used_variants_this_run.add(variant)
                print(f"[{ck.upper()}] FROM AI QUEUE: {story['title'][:70]} | Variant: {variant}")
            else:
                sd_24h_urls = set()
                if ck == "sd" and sd_photo_posts:
                    now_ts = time.time()
                    sd_24h_urls = {
                        (p.get("source_url") or "").strip()
                        for p in sd_photo_posts
                        if p.get("source_url") and (now_ts - float(p.get("posted_ts") or 0)) < 86400
                    }
                my_dedup_group = ch.get("dedup_group", "cluster1")
                now_ts_dedup = time.time()
                same_cluster_urls = set()
                same_cluster_titles = set()
                other_cluster_72h_urls = set()
                other_cluster_72h_titles = set()
                other_cluster_all_urls = set()
                cross_cluster_dedup_hours = float(
                    (OPS_RULES.get("facebook_reels_policy") or {}).get("cross_cluster_dedup_hours", 72)
                )
                for p in all_posted:
                    if not p.get("post_id"):
                        continue
                    p_grp = channels.get(p.get("channel", ""), {}).get("dedup_group", "cluster1")
                    p_url = (p.get("story_url") or "").strip()
                    p_tit = normalize_title(p.get("title", ""))
                    if p_grp == my_dedup_group:
                        if p_url:
                            same_cluster_urls.add(p_url)
                        if p_tit:
                            same_cluster_titles.add(p_tit)
                    else:
                        if p_url:
                            other_cluster_all_urls.add(p_url)
                        try:
                            p_ts = datetime.fromisoformat(str(p.get("posted_at") or "").replace("Z", "+00:00")).timestamp()
                        except Exception:
                            p_ts = 0.0
                        if p_ts and (now_ts_dedup - p_ts) < cross_cluster_dedup_hours * 3600:
                            if p_url:
                                other_cluster_72h_urls.add(p_url)
                            if p_tit:
                                other_cluster_72h_titles.add(p_tit)

                blocked_urls = same_cluster_urls | other_cluster_72h_urls | used_urls_this_run | sd_24h_urls
                blocked_titles = same_cluster_titles | other_cluster_72h_titles | used_titles_this_run
                base_pool = [
                    a for a in safe_eligible
                    if a["url"] not in blocked_urls
                    and normalize_title(a.get("title", "")) not in blocked_titles
                    and not is_in_live_page_feed(a.get("title", ""), live_feed_texts)
                ]
                base_pool.sort(key=lambda a: 1 if a["url"] in other_cluster_all_urls else 0)
                if not base_pool:
                    print(f"[{ck.upper()}] [SKIP] No unique safe story available (zero-duplicate policy)")
                    continue
                filtered_pool = [
                    a for a in base_pool
                    if passes_channel_hard_filter(ck, a, reports.get(a["url"]))[0]
                    and (ck != "am" or AM_TOPIC_RE.search(f"{a.get('title', '')} {a.get('summary', '')}"))
                    and (ck != "sr" or SR_TOPIC_RE.search(f"{a.get('title', '')} {a.get('summary', '')}"))
                    and (ck != "ed" or ED_TOPIC_RE.search(f"{a.get('title', '')} {a.get('summary', '')}"))
                    and (ck != "ss" or SS_TOPIC_RE.search(f"{a.get('title', '')} {a.get('summary', '')}") or a.get("category") == "Innovation")
                    and (ck != "cc" or ED_TOPIC_RE.search(f"{a.get('title', '')} {a.get('summary', '')}"))
                    and (ck != "hg" or SR_TOPIC_RE.search(f"{a.get('title', '')} {a.get('summary', '')}") or a.get("category") == "Readiness")
                    and not is_duplicate_topic_24h(
                        ck, a.get("title", ""), posted, cross_channel=(ck in ("sd", "am", "sr", "ed", "ss", "cc", "hg", "pc")), extra_posts=(sd_photo_posts if ck == "sd" else None)
                    )[0]
                ]
                if not filtered_pool:
                    print(f"[{ck.upper()}] [SKIP] No story passed 2-layer hard filter — skipping channel")
                    continue
                pref_cats = ch.get("preferred_categories") or []
                top_cats = ch_strat.get("top_categories") or []
                evo_mem = load_evolution_memory(ck)
                evo_topics: list[str] = []
                if evo_mem and evo_mem.get("winning_topics"):
                    if random.random() < 0.20:
                        print(f"[{ck.upper()}] [EVOLUTION] Explore 20% — skipping winning_topics boost")
                    else:
                        evo_topics = [str(t).strip() for t in evo_mem.get("winning_topics", []) if str(t).strip()]
                        print(f"[{ck.upper()}] [EVOLUTION] Exploit 80% — active winning_topics={evo_topics}")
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
                        return sc + compute_evolution_topic_bonus(a, evo_topics)

                    _sort_bucket = lambda items: sorted(items, key=_score_item, reverse=True)
                    print(f"[LEARN] Dual-signal: GoatCounter={bool(_wh.get('analytics_connected'))}, GA4={_ga4.get('status', 'none')}")
                except Exception:
                    _sort_bucket = (lambda items: sorted(items, key=lambda a: compute_evolution_topic_bonus(a, evo_topics), reverse=True)) if evo_topics else (lambda items: items)
                cat_top = _sort_bucket([a for a in filtered_pool if a.get("category") in pref_cats and a.get("category") in top_cats])
                cat_rest = _sort_bucket([a for a in filtered_pool if a.get("category") in pref_cats and a.get("category") not in top_cats])
                other_top = _sort_bucket([a for a in filtered_pool if a.get("category") not in pref_cats and a.get("category") in top_cats])
                rest_pool = _sort_bucket([a for a in filtered_pool if a.get("category") not in pref_cats and a.get("category") not in top_cats])
                cat_first = cat_top + cat_rest
                ranked_candidates = (cat_first + other_top + rest_pool)[:18]
                story = ai_pick_niche_story(ch, ranked_candidates, top_cats, reports=reports, winning_topics=evo_topics) if ch.get("niche_rule") else None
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
                allow_gear = (ck in ("sr", "sd", "hg") and is_readiness and random.random() < 0.35)
                ai_pkg = ai_write_reel_package(
                    ch, ck, story, report, article_url, cap_name, com_name,
                    ch_strat.get("top_hook_narrations") or ch_strat.get("top_hooks"),
                    allow_gear,
                    avoid_hooks=ch_strat.get("avoid_hook_narrations"),
                    top_pacing=ch_strat.get("top_pacing"),
                    top_outro=ch_strat.get("top_outro_style"),
                    top_first_comments=ch_strat.get("top_first_comments"),
                    avoid_first_comments=ch_strat.get("avoid_first_comments"),
                    evolution_memory=evo_mem,
                )
                if ai_pkg:
                    script, caption, first_comment = ai_pkg["script"], ai_pkg["caption"], ai_pkg["first_comment"]
                    pacing_key = ai_pkg.get("pacing", "")
                    outro_key = ai_pkg.get("outro_style", "")
                    print(f"[{ck.upper()}] AI-WROTE: {script['scenes'][0]['headline']} (pacing={pacing_key}, outro={outro_key}, comment_style={com_name})")
                else:
                    script = build_channel_script(ck, story, report, is_emergency=is_true_emergency_story(story))
                    pacing_key, outro_key = "standard_news", ""
                    cat_tag = re.sub(r"[^A-Za-z0-9]", "", story["category"]) or "News"
                    caption = cap_tpl.format(headline=story["title"], summary=story.get("summary", ""), cat_tag=cat_tag)
                    first_comment = com_tpl.format(article_url=article_url)
                    if allow_gear and "elesurvivor.com" not in first_comment.lower():
                        first_comment = f"{first_comment}\nBackup readiness gear: https://elesurvivor.com/"
                    print(f"[{ck.upper()}] FALLBACK: {story['title'][:70]}")
                prev_v = next((p.get("video_variant", "") for p in reversed(posted) if p.get("channel") == ck), "")
                channel_variants = ALL_VARIANTS + ["daily_60s_brief"] if ck == "msp" else ALL_VARIANTS
                avail_v = [v for v in channel_variants if v not in used_variants_this_run and v != prev_v] or [v for v in channel_variants if v not in used_variants_this_run] or channel_variants
                top_v = ch_strat.get("top_variant")
                if ck == "msp" and "daily_60s_brief" in avail_v and random.random() < 0.55:
                    variant = "daily_60s_brief"
                elif top_v in avail_v and random.random() < 0.50:
                    variant = top_v
                else:
                    cand_v = pick_video_variant(story, prev_v)
                    variant = cand_v if cand_v in avail_v else random.choice(avail_v)
                used_variants_this_run.add(variant)
                script = adapt_script_to_variant(variant, script, story, report)
                print(f"  Variant: {variant}")
            cat_tag = re.sub(r"[^A-Za-z0-9]", "", story.get("category", "")) or "USNews"
            is_emg = is_true_emergency_story(story)
            script = sanitize_script_branding(script, ch, ck, is_emergency=is_emg)
            caption = sanitize_reel_caption(caption, fallback_headline=story.get("title", ""), cat_tag=cat_tag, channel_key=ck, is_emergency=is_emg)
            first_comment = sanitize_first_comment(first_comment, article_url, allow_gear)
            script_path = out_dir / f"{ck}_auto_script.json"
            script_path.write_text(json.dumps(script, indent=2, ensure_ascii=False), encoding="utf-8")

            if args.dry_run:
                continue

            eff_tts_speed = compute_tts_speed(float(ch["kokoro_speed"]), story, variant=script.get("variant", ""))
            print(f"  [TTS SPEED] base={ch['kokoro_speed']} -> effective={eff_tts_speed}")
            subprocess.run(["python3", "scripts/tts_kokoro.py", "--download-models", "--script", str(script_path),
                            "--voice", ch["kokoro_voice"], "--speed", str(eff_tts_speed), "--fixed-speed", "--out-dir", "out"], check=True, timeout=300)
            wav_path = out_dir / f"{ck}_narration.wav"
            timings = json.loads((out_dir / f"{ck}_timings.json").read_text(encoding="utf-8"))
            for sc, tm in zip(script["scenes"], timings["scenes"]):
                sc["duration"] = tm["duration"]
                if "speech_offset" in tm:
                    sc["speech_offset"] = tm["speech_offset"]
                if "speech_duration" in tm:
                    sc["speech_duration"] = tm["speech_duration"]
            duration_sec = round(sum(float(tm.get("duration", 0)) for tm in timings.get("scenes", [])), 2)
            script_path.write_text(json.dumps(script, indent=2, ensure_ascii=False), encoding="utf-8")

            mp4_path = out_dir / f"{ck}_{int(time.time())}.mp4"
            broll_base = out_dir / f"{ck}_broll.mp4"
            for old_c in out_dir.glob(f"{ck}_broll_*.mp4"):
                old_c.unlink(missing_ok=True)
            excl_all_broll, excl_first_broll = build_broll_exclusions(
                all_posted, ck, recent_posts_limit=50, same_channel_first_limit=15
            )
            excl_broll_path = out_dir / f"{ck}_exclude_broll.json"
            excl_first_broll_path = out_dir / f"{ck}_exclude_first_broll.json"
            meta_broll_path = out_dir / f"{ck}_chosen_broll.json"
            excl_broll_path.write_text(json.dumps(excl_all_broll), encoding="utf-8")
            excl_first_broll_path.write_text(json.dumps(excl_first_broll), encoding="utf-8")
            subprocess.run([
                "python3", "scripts/fetch_broll.py",
                "--channel", ck,
                "--headline", story["title"],
                "--out", str(broll_base),
                "--count", "6",
                "--exclude-urls", str(excl_broll_path),
                "--exclude-first-urls", str(excl_first_broll_path),
                "--meta-out", str(meta_broll_path),
            ], check=False, timeout=180)
            chosen_broll_urls = _load_json_safe(meta_broll_path, [])
            clips = sorted(p for p in out_dir.glob(f"{ck}_broll_*.mp4") if p.stat().st_size > 180_000)
            full_hl = script.get("title") or (script.get("scenes") or [{}])[0].get("headline", "") or story["title"]
            article_id = str(script.get("slug") or script.get("article_id") or script.get("id") or script.get("url") or "").strip()
            acct_salt = str(ch.get("account_group") or "acc1").strip().lower()
            seed_basis = f"{acct_salt}:{ck}:{article_id or full_hl or script_path.stem}"
            bgm_mood = classify_audio_mood(full_hl or script_path.stem, ck)
            cross_cluster_posted = load_all_posted_reels(Path("data"))
            seen_pids = {str(r.get("post_id") or "") for r in cross_cluster_posted if isinstance(r, dict) and r.get("post_id")}
            for r in posted:
                if isinstance(r, dict) and str(r.get("post_id") or "") not in seen_pids:
                    cross_cluster_posted.append(r)
            drive_bgm_path, bgm_source = bgm_resolver.resolve_for_channel(
                ck,
                full_hl or script_path.stem,
                seed_basis,
                cross_cluster_posted,
                out_dir,
                mood=bgm_mood,
            )
            render_cmd = ["python3", "scripts/render_reel.py", "--channel", ck, "--script", str(script_path),
                          "--audio", str(wav_path), "--out", str(mp4_path)]
            if drive_bgm_path is not None:
                render_cmd += ["--bgm-file", str(drive_bgm_path)]
                selected_bgm_file = drive_bgm_path.name
            else:
                bgm_mood, local_bgm_path = select_bgm_track(full_hl or script_path.stem, ck, variation_seed=seed_basis)
                selected_bgm_file = local_bgm_path.name
                bgm_source = "local"
            if clips:
                render_cmd += ["--broll-list", ",".join(str(c) for c in clips)]
            subprocess.run(render_cmd, check=True, timeout=300)

            if ch_comp_key and os.environ.get("GH_TOKEN"):
                video_url = upload_mp4_to_release(mp4_path)
                print(f"  [UPLOADED] {video_url}")
                publish_attempts += 1
                sched_delay_min = max(15, int(args.schedule_delay_min)) if args.schedule_delay_min and args.schedule_delay_min > 0 else 0
                fb_payload = {
                    "page_id": live_pid,
                    "file_url": video_url,
                    "title": story["title"][:255],
                    "description": caption,
                    "video_state": "PUBLISHED",
                }
                sched_ts = None
                if sched_delay_min > 0:
                    sched_ts = int(time.time()) + sched_delay_min * 60 + random.randint(0, 180)
                    fb_payload["video_state"] = "SCHEDULED"
                    fb_payload["scheduled_publish_time"] = sched_ts
                    print(f"  [PUBLISH MODE] {ck.upper()} SCHEDULED for {datetime.fromtimestamp(sched_ts, timezone.utc).isoformat()} (+~{sched_delay_min}m)")
                post_id = ""
                err_detail = ""
                try:
                    pub = mcp_exec(ch_comp_key, "FACEBOOK_PUBLISH_PAGE_REEL", fb_payload)
                    post_id, err_detail = _extract_publish_result(pub)
                except Exception as pub_exc:
                    err_detail = f"{type(pub_exc).__name__}: {pub_exc}"[:1600]

                if not post_id:
                    print(f"  [PUBLISH ERROR DETAIL] {ck.upper()}: {err_detail}")
                    no_retry_markers = (
                        "oauth", "token", "expired", "permission", "restricted",
                        "blocked", "spam", "policy", "401", "403",
                        "timeout", "timed out", "readtimeout", "gateway timeout", "504",
                        'code": 190', 'code": 200', 'code": 10',
                    )
                    if not any(m in err_detail.lower() for m in no_retry_markers):
                        print(f"  [PUBLISH RETRY] {ck.upper()} retrying once in 15s...")
                        time.sleep(15)
                        if sched_delay_min > 0:
                            sched_ts = int(time.time()) + sched_delay_min * 60 + random.randint(0, 180)
                            fb_payload["scheduled_publish_time"] = sched_ts
                        try:
                            pub = mcp_exec(ch_comp_key, "FACEBOOK_PUBLISH_PAGE_REEL", fb_payload)
                            post_id, err_detail = _extract_publish_result(pub)
                        except Exception as pub_exc:
                            err_detail = f"{type(pub_exc).__name__}: {pub_exc}"[:1600]
                        if not post_id:
                            print(f"  [PUBLISH ERROR DETAIL] {ck.upper()} (after retry): {err_detail}")

                if sched_ts:
                    print(f"  [SCHEDULED REEL] post_id={post_id} scheduled_at={datetime.fromtimestamp(sched_ts, timezone.utc).isoformat()}")
                else:
                    print(f"  [PUBLISHED REEL] post_id={post_id}")
                if post_id:
                    publish_successes += 1
                    clean_comment = ""
                    linkless_trust = False
                    link_skipped_warmup = False
                    has_link = False
                    link_prob = warmup["link_comment_prob"]
                    if warmup.get("ramp"):
                        d_lo = int(warmup.get("comment_delay_min_sec") or 300)
                        d_hi = int(warmup.get("comment_delay_max_sec") or 600)
                        delay_s = random.randint(min(d_lo, d_hi), max(d_lo, d_hi))
                    else:
                        delay_s = resolve_comment_delay_sec(ch)
                    ch_grp = str(ch.get("account_group") or "acc1").strip().lower()
                    if ch_grp in comment_paused_groups:
                        link_skipped_warmup = True
                        print(f"  [COMMENTS PAUSED] Skipping Comment #1 for {ck.upper()} (account_group={ch_grp} comments_paused in ops_rules.json)")
                    elif link_prob <= 0.0:
                        link_skipped_warmup = True
                        print(f"  [WARMUP CLEAN] Skipping automated Comment #1 for {ck.upper()} (prob={link_prob}) — zero self-comment spam")
                    elif (not warmup.get("ramp")) and should_use_linkless_trust_comment(story, ck, outro_key):
                        clean_comment = build_linkless_discussion_comment(first_comment, story)
                        target_ts = time.time() + delay_s
                        if sched_ts is None:
                            pending_comments.append((target_ts, ck, live_pid, post_id, clean_comment, delay_s, ch_comp_key))
                        linkless_trust = True
                        if sched_ts is None:
                            print(f"  [PAGE TRUST] Linkless discussion Comment #1 queued in {delay_s}s (~{delay_s/60:.1f}m)")
                    elif link_prob >= 1.0 or (link_prob > 0.0 and random.random() < link_prob):
                        comment_body = first_comment
                        use_alerts_tool = (
                            ck in ("sr", "hg")
                            or (ck == "sd" and (allow_gear or is_readiness))
                        )
                        if use_alerts_tool and random.random() < 0.50:
                            alerts_url = f"https://mwnwire.live/alerts.html?utm_source=fb_{ck}&utm_medium=reel_comment&utm_campaign={ck}"
                            alerts_cta = f"Check live storm & power alerts for your state: {alerts_url}"
                            if re.search(r"https?://(?:www\.)?mwnwire\.live/[^\s]+", comment_body):
                                comment_body = re.sub(
                                    r"(?i)(?:(?:read|full|check|see|more|details|story|report|guide|update)[^:\n]{0,30}:\s*)?https?://(?:www\.)?mwnwire\.live/[^\s]+",
                                    alerts_cta,
                                    comment_body,
                                    count=1,
                                )
                            else:
                                comment_body = f"{comment_body}\n{alerts_cta}".strip()
                            print(f"  [ALERTS CTA] Routed Comment #1 to /alerts.html for {ck.upper()}")
                        clean_comment = re.sub(r"(https?://[^\s]+?)[.,!?;:]+(?=\s|$)", r"\1", comment_body).strip()
                        target_ts = time.time() + delay_s
                        if sched_ts is None:
                            pending_comments.append((target_ts, ck, live_pid, post_id, clean_comment, delay_s, ch_comp_key))
                        has_link = True
                        if sched_ts is None:
                            print(f"  [COMMENT QUEUED] will post in {delay_s}s (~{delay_s/60:.1f}m) for natural timing")
                    else:
                        link_skipped_warmup = True
                        print(f"  [WARMUP CLEAN] Skipping automated Comment #1 for {ck.upper()} (prob={link_prob}) — zero self-comment spam")
                    deferred_due_at = ""
                    if sched_ts is not None and clean_comment:
                        deferred_due_at = datetime.fromtimestamp(sched_ts + delay_s, timezone.utc).isoformat()
                        print(f"  [DEFERRED COMMENT] Queued for {ck.upper()} after scheduled live time (due={deferred_due_at}, has_link={has_link}, prob={link_prob})")
                    _sc0 = (script.get("scenes") or [{}])[0]
                    _hook_txt = (
                        _sc0.get("headline")
                        or _sc0.get("question")
                        or _sc0.get("kicker")
                        or script.get("title")
                        or story.get("title")
                        or ""
                    ).strip()
                    new_post_rec = {
                        "channel": ck, "page_id": live_pid, "post_id": post_id,
                        "account_group": ch.get("account_group", "acc1"),
                        "broll_urls": chosen_broll_urls,
                        "video_url": video_url,
                        "story_url": story["url"], "article_url": article_url, "title": story["title"],
                        "category": story.get("category", ""),
                        "variant": script.get("variant", "breaking_explainer"),
                        "hook": _hook_txt,
                        "hook_narration": _sc0.get("narration", ""),
                        "duration_sec": duration_sec,
                        "pacing": pacing_key,
                        "outro_style": outro_key,
                        "caption_style": cap_name, "comment_style": com_name, "video_variant": variant,
                        "bgm_file": selected_bgm_file,
                        "bgm_source": bgm_source,
                        "bgm_mood": bgm_mood,
                        "first_comment_text": clean_comment,
                        "linkless_trust_comment": linkless_trust,
                        "has_link": has_link,
                        "link_skipped_warmup": link_skipped_warmup,
                        "video_state": fb_payload["video_state"],
                        "scheduled_publish_time": datetime.fromtimestamp(sched_ts, timezone.utc).isoformat() if sched_ts else "",
                        "deferred_comment_status": "pending" if (sched_ts is not None and clean_comment) else "",
                        "deferred_comment_due_at": deferred_due_at,
                        "posted_at": datetime.now(timezone.utc).isoformat()
                    }
                    posted.append(new_post_rec)
                    all_posted.append(new_post_rec)
                    posted = prune_timestamped_records(posted, ts_keys=("posted_at",), retention_days=90, max_items=1000)
                    posted_path.write_text(json.dumps(posted, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
                    commit_and_push_posted_log_ci(posted_path, [queue_path])
                    reloaded = _load_json_safe(posted_path, posted)
                    if isinstance(reloaded, list):
                        posted[:] = reloaded
                        known_pids = {str(r.get("post_id") or "") for r in all_posted if isinstance(r, dict)}
                        for r in reloaded:
                            if isinstance(r, dict) and str(r.get("post_id") or "") not in known_pids:
                                all_posted.append(r)
                                known_pids.add(str(r.get("post_id") or ""))
                else:
                    print(f"  [PUBLISH FAILED] {ck.upper()} returned empty post_id; skipping posted_reels.json log")

            # Clean up local intermediate render/audio/broll files for this channel
            if not args.dry_run:
                for tmp_f in (
                    mp4_path,
                    wav_path,
                    out_dir / f"{ck}_timings.json",
                    out_dir / f"{ck}_auto_script.json",
                    *([drive_bgm_path] if drive_bgm_path is not None else []),
                    *out_dir.glob(f"{ck}_broll_*.mp4"),
                ):
                    try:
                        tmp_f.unlink(missing_ok=True)
                    except Exception:
                        pass


        except Exception as exc:
            channel_errors += 1
            print(f"[{ck.upper()}] [CHANNEL ERROR] {exc}")
    if os.environ.get("GH_TOKEN") and not args.dry_run:
        cleanup_old_release_assets(max_age_hours=24)

    if pending_comments and not args.dry_run:
        pending_comments.sort(key=lambda x: x[0])
        for target_ts, ck, page_id, pid, cmsg, orig_delay, item_comp_key in pending_comments:
            use_key = item_comp_key or comp_key
            if not use_key:
                continue
            rem = target_ts - time.time()
            if rem > 0:
                print(f"[{ck.upper()}] Waiting {int(rem)}s before natural first comment...")
                time.sleep(rem)
            try:
                post_first_comment(use_key, ck, page_id, pid, cmsg, orig_delay, posted, posted_path)
            except Exception as exc:
                print(f"[{ck.upper()}] [COMMENT ERROR] {exc}")

    if not args.dry_run and publish_successes == 0 and (publish_attempts > 0 or channel_errors > 0):
        print(
            f"[PIPELINE FAILED] 0/{publish_attempts} attempted channels published successfully "
            f"(channel_errors={channel_errors})."
        )
        sys.exit(1)


if __name__ == "__main__":
    main()
