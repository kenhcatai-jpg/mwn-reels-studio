#!/usr/bin/env python3
"""
Stateside Dispatch — Isolated Photo-Post Pipeline
Completely independent from the 5-page Reels, Bluesky, and Pinterest pipelines.
Uses only Python standard library.
"""

from __future__ import annotations

import argparse
import io
import json
import os
import random
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

try:
    from PIL import Image, ImageDraw, ImageFont
    HAS_PIL = True
except ImportError:
    HAS_PIL = False

try:
    from zoneinfo import ZoneInfo

    VN_TZ = ZoneInfo("Asia/Ho_Chi_Minh")
except Exception:
    VN_TZ = timezone(timedelta(hours=7))

PAGE_NAME = "Stateside Dispatch"
PAGE_ID = "1494306517102766"  # Real Graph API Page ID
PROFILE_URL_ID = "61597294921875"  # New Pages Experience profile URL ID (reference only)
LAUNCH_DATE = "2026-12-08"
DAY7_TARGET_WEBSITE = "https://mwnwire.live"
DAY7_TARGET_EMAILS = ["contact@mwnwire.live"]

SITE_BASE = "https://mwnwire.live"
COMP_URL = "https://connect.composio.dev/mcp"
GRAPH_BASE = "https://graph.facebook.com/v21.0"
UA = "StatesideDispatchBot/1.0 (+https://www.facebook.com/61597294921875)"

GEMINI_MODELS = ("gemini-3-flash-preview", "gemini-2.5-flash")
TOPICS = ("economy", "weather", "infrastructure", "us_news")
HOOK_STYLES = ("question", "stat", "contrast")

UTM_PARAMS = {
    "utm_source": "fb_sd",
    "utm_medium": "social",
    "utm_campaign": "sd",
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
}

US_LIFE_CATEGORY_WEIGHTS = {
    "Readiness": 3.0,
    "Business": 2.9,
    "Earth": 2.6,
    "US & Canada": 2.4,
    "Innovation": 1.2,
    "World": 0.4,
}

EXCLUDED_CATEGORIES = {"Sport", "Sports", "Culture", "Entertainment", "Lifestyle"}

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

US_GEO_RE = re.compile(
    r"\b("
    r"u\.s\.a?|united states|america|americans?|stateside|washington|"
    r"white house|congress|senate|federal|fema|noaa|nws|ercot|nerc|ferc|"
    r"epa|faa|doe|cdc|fda|fbi|irs|fed|federal reserve|wall street|"
    r"midwest|northeast|southeast|southwest|pacific northwest|gulf coast|"
    r"east coast|west coast|new england|great lakes|appalachia|"
    r"new york|los angeles|chicago|houston|phoenix|dallas|miami|atlanta|"
    r"seattle|denver|boston|detroit|philadelphia|"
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

TOPIC_KEYWORDS = {
    "economy": (
        "economy", "jobs", "inflation", "fed", "federal reserve", "interest rate",
        "mortgage", "housing", "grocery", "prices", "tariff", "wage", "payroll",
        "tax", "medicare", "social security", "bank", "retail", "consumer", "cost",
    ),
    "weather": (
        "storm", "hurricane", "tornado", "flood", "blizzard", "heatwave", "wildfire",
        "drought", "snow", "winter", "freeze", "weather", "noaa", "nws", "climate",
        "rainfall", "wind", "evacuation",
    ),
    "infrastructure": (
        "power grid", "blackout", "outage", "utility", "electric", "water", "bridge",
        "highway", "rail", "faa", "airport", "transit", "pipeline", "broadband",
        "readiness", "emergency", "dam", "substation", "energy",
    ),
    "us_news": (
        "u.s.", "united states", "american", "congress", "senate",
        "white house", "supreme court", "governor", "fbi",
        "cdc", "fda", "epa", "border", "pentagon", "federal", "fema", "irs", "homeland",
    ),
}


def now_vn() -> datetime:
    return datetime.now(VN_TZ)


def now_utc_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def load_sd_channel_config() -> dict:
    try:
        cfg_path = Path("channels.json")
        if cfg_path.exists():
            data = json.loads(cfg_path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("sd"), dict):
                return data["sd"]
    except Exception:
        pass
    return {}


def get_day_plan(vn_date_str: str) -> dict:
    """Return warmup schedule limits for a given VN date (YYYY-MM-DD)."""
    d_cur = date.fromisoformat(vn_date_str)
    d_launch = date.fromisoformat(LAUNCH_DATE)
    day_num = (d_cur - d_launch).days + 1
    if day_num <= 5:
        return {"day_num": day_num, "max_posts": 1, "max_links": 0, "auto_reply": False, "link_slots": ()}
    return {"day_num": day_num, "max_posts": 1, "max_links": 1, "auto_reply": True, "link_slots": (1,)}


CHECKLIST_TEMPLATES = [
    {
        "id": "blackout_72h",
        "kicker": "POWER OUTAGE READINESS",
        "title": "72-HOUR BLACKOUT CHECKLIST",
        "subtitle": "Essential steps for U.S. households before the grid goes down.",
        "items": [
            ("Power & Lighting", "Headlamps, lanterns, and charged power banks (no candles)."),
            ("Water Reserve", "1 gallon per person per day for at least 3 days."),
            ("Shelf-Stable Food", "3-day supply of no-cook meals + manual can opener."),
            ("Fridge Seal Rule", "Keep fridge closed (4h safe) & full freezer (48h safe)."),
            ("Backup Heat & Cool", "Thermal blankets, layers, or battery-operated fans."),
            ("Cash & Contacts", "Small bills ($100-$200) and printed emergency numbers."),
        ],
    },
    {
        "id": "winter_car_kit",
        "kicker": "WINTER TRAVEL SAFETY",
        "title": "WINTER CAR EMERGENCY KIT",
        "subtitle": "Keep these 6 items in your trunk before freezing weather hits.",
        "items": [
            ("Warmth & Blankets", "Wool blankets, extra gloves, hats, and hand warmers."),
            ("Traction & Digging", "Folding snow shovel, ice scraper, and sand or kitty litter."),
            ("Battery & Jump", "Portable jump starter, jumper cables, and USB car charger."),
            ("Hydration & Snacks", "Bottled water and high-calorie energy bars or nuts."),
            ("Visibility Gear", "Bright flashlight, extra batteries, and reflective triangles."),
            ("Fuel Rule", "Never let your gas tank drop below half in winter."),
        ],
    },
    {
        "id": "storm_tornado_prep",
        "kicker": "SEVERE WEATHER ALERT",
        "title": "STORM & TORNADO PREP",
        "subtitle": "Prepare your family in 10 minutes before severe weather arrives.",
        "items": [
            ("NOAA Weather Radio", "Battery-backed NOAA radio + Wireless Emergency Alerts ON."),
            ("Safe Room Plan", "Basement or lowest interior room away from windows."),
            ("Shoes & Helmets", "Keep sturdy shoes and bike helmets in your shelter spot."),
            ("Document Pouch", "IDs, insurance, and deeds sealed in a waterproof bag."),
            ("Full Charge", "Charge all phones, medical devices, and battery packs early."),
            ("Pet Grab-Bag", "Leash, carrier, 3-day pet food, and vaccination records."),
        ],
    },
    {
        "id": "extreme_heat_grid",
        "kicker": "HEATWAVE & GRID STRESS",
        "title": "EXTREME HEAT & GRID SURVIVAL",
        "subtitle": "Stay safe when triple-digit heat strains local power grids.",
        "items": [
            ("Pre-Cool Early", "Cool home before 2 PM peak demand; close blinds & curtains."),
            ("Electrolytes & Water", "Drink water steadily before feeling thirsty; add electrolytes."),
            ("Wet-Towel Cooling", "Use damp cloths on neck/wrists and stay on lowest floor."),
            ("Check Neighbors", "Check elderly relatives, infants, and outdoor pets often."),
            ("Generator Safety", "Never run portable generators indoors or in garages."),
            ("Ice-Pack Cooler", "Keep frozen water jugs ready to extend fridge cooling."),
        ],
    },
    {
        "id": "water_outage_guide",
        "kicker": "UTILITY DISRUPTION",
        "title": "EMERGENCY WATER STORAGE GUIDE",
        "subtitle": "How to secure safe drinking and sanitation water at home.",
        "items": [
            ("3-Day Baseline", "Store 1 gallon per person per day (drinking + hygiene)."),
            ("Bathtub Fill", "Fill clean bathtubs before storms for toilet flushing."),
            ("Purification Backup", "Keep unscented household bleach or a gravity water filter."),
            ("Main Shutoff Valve", "Know where your home's main water shutoff valve is located."),
            ("Save Wash Water", "Stock paper plates and wipes to conserve clean water."),
            ("6-Month Rotation", "Label storage jugs with dates and rotate every 6 months."),
        ],
    },
    {
        "id": "flash_flood_gobag",
        "kicker": "FLOOD EVACUATION",
        "title": "FLASH FLOOD GO-BAG CHECKLIST",
        "subtitle": "Fast-pack essentials when local officials issue flood warnings.",
        "items": [
            ("Turn Around Rule", "Never drive or walk through flooded roads (6 in. sweeps cars)."),
            ("72h Meds & IDs", "3-day prescription meds, glasses, and copies of key IDs."),
            ("Waterproof Pouch", "Seal phones, chargers, and emergency cash in zip bags."),
            ("High-Ground Plan", "Agree on a high-ground family meetup point in advance."),
            ("Move Vehicles Early", "Relocate cars to higher ground before flood watches peak."),
            ("Unplug Low Outlets", "Unplug ground-level electronics if water threatens."),
        ],
    },
    {
        "id": "wildfire_smoke_prep",
        "kicker": "AIR QUALITY & FIRE",
        "title": "WILDFIRE SMOKE & HOME PREP",
        "subtitle": "Protect indoor air and prep for rapid evacuation orders.",
        "items": [
            ("MERV-13 Filtration", "Run HVAC on recirculate with a MERV-13 filter or box-fan filter."),
            ("Seal Drafts", "Close windows, fireplace dampers, and fresh-air intake vents."),
            ("N95 Masks Ready", "Keep fitted N95/KN95 masks for any unavoidable outdoor trips."),
            ("Car Recirculate", "Set vehicle A/C to recirculate cabin air while driving."),
            ("5-Foot Ember Zone", "Clear dry leaves, mulch, and firewood 5+ ft from siding."),
            ("Go-Bag by Door", "Keep shoes, N95s, water, and keys packed by the exit."),
        ],
    },
    {
        "id": "generator_co_safety",
        "kicker": "CARBON MONOXIDE ALERT",
        "title": "GENERATOR & CO SAFETY RULES",
        "subtitle": "Prevent silent carbon monoxide hazards during power outages.",
        "items": [
            ("20-Foot Rule", "Run generators 20+ feet away from doors, windows, and vents."),
            ("Never in Garages", "Never operate inside a garage, even with the door open."),
            ("Battery CO Alarms", "Install battery-backed CO detectors on every floor of your home."),
            ("Cool Before Refuel", "Turn off and cool the generator before adding gasoline."),
            ("Outdoor Cords Only", "Use heavy-duty, outdoor-rated extension cords (no daisy chains)."),
            ("Safe Fuel Storage", "Store fuel in approved safety cans away from living spaces."),
        ],
    },
    {
        "id": "first_aid_meds_kit",
        "kicker": "MEDICAL READINESS",
        "title": "FAMILY FIRST-AID & MEDS BACKUP",
        "subtitle": "Build a reliable home medical kit before pharmacies close.",
        "items": [
            ("7-Day Prescriptions", "Keep a 7-day backup of daily prescriptions when possible."),
            ("Insulated Cooler", "Keep ice packs & an insulated bag for insulin or cold meds."),
            ("Trauma Basics", "Stock gauze pads, trauma shears, antiseptic wipes, and tape."),
            ("OTC Essentials", "Pain relievers, antihistamines, thermometer, and oral rehydration."),
            ("Medical Info Card", "Printed list of allergies, dosages, and doctor contacts."),
            ("Semi-Annual Check", "Check kit expiration dates every spring and fall."),
        ],
    },
    {
        "id": "family_comms_plan",
        "kicker": "COMMUNICATIONS PREP",
        "title": "FAMILY EMERGENCY COMMS PLAN",
        "subtitle": "Stay connected when cell towers overload or power fails.",
        "items": [
            ("Out-of-State Contact", "Pick one out-of-state relative as a central check-in point."),
            ("Text Over Call", "Send SMS texts first — they use less bandwidth than voice calls."),
            ("Paper Phone List", "Carry a laminated card with key family & utility numbers."),
            ("Two Meetup Spots", "Choose one spot near home and one outside your neighborhood."),
            ("Offline Maps", "Download offline state & local maps on every family phone."),
            ("Whistle & Power", "Pack a loud whistle and charged power bank in every go-bag."),
        ],
    },
]


def should_attach_link(plan: dict, posts_today_count: int, links_today_count: int, link_prob: float = 0.30) -> bool:
    """Decide whether the next post today should receive a First Comment link."""
    next_slot = posts_today_count + 1
    if next_slot not in plan["link_slots"] or links_today_count >= plan["max_links"]:
        return False
    return random.random() < max(0.0, min(1.0, float(link_prob)))


def build_sd_linkless_comment(title: str, topic: str = "") -> str:
    """Build a clean, 0%-URL discussion Comment #1 for Stateside Dispatch."""
    clean_title = re.sub(r"https?://\S+", "", title or "")
    clean_title = re.sub(r"\b(MWN|Meridian World News|mwnwire\.live|elesurvivor\.com)\b", "", clean_title, flags=re.IGNORECASE)
    clean_title = re.sub(r"(?i)\b(BREAKING(?:\s+NEWS)?|ALERT\s+DESK)\b\s*[:\-—]*\s*", "", clean_title)
    clean_title = re.sub(r"\s+", " ", clean_title).strip(" .,:;-—")[:95]
    templates = [
        f"How prepared is your household for something like {clean_title or 'this'}? Drop your thoughts below.",
        f"Are you seeing similar conditions or prep steps in your state around {clean_title or 'this update'}?",
        f"What's the biggest gap most families overlook when {clean_title or 'an outage or storm hits'}?",
    ]
    return random.choice(templates)


def load_state(path: Path) -> dict:
    if path.exists():
        return json.loads(path.read_text(encoding="utf-8"))
    return {
        "schema_version": 1,
        "page_name": PAGE_NAME,
        "page_id": PAGE_ID,
        "profile_url_id": PROFILE_URL_ID,
        "launch_date_vn": LAUNCH_DATE,
        "meta": {
            "day7_profile_updated": False,
            "day7_profile_updated_at": None,
            "day7_profile_last_alert_vn_date": None,
            "day7_reminder_sent": False,
            "day7_reminder_at": None,
            "last_metrics_sync_at": None,
            "last_auto_reply_at": None,
        },
        "learning": {
            "enabled": False,
            "qualified_posts": 0,
            "min_qualified_posts": 5,
            "min_engagement": 3,
            "top_topic": None,
            "top_hook_style": None,
            "topic_stats": {},
            "hook_stats": {},
            "updated_at": None,
        },
        "replied_comment_ids": [],
        "posts": [],
    }


def save_state(path: Path, state: dict) -> None:
    try:
        from cleanup_storage import prune_id_list, prune_timestamped_records
        if isinstance(state.get("posts"), list):
            state["posts"] = prune_timestamped_records(
                state["posts"], ts_keys=("posted_at", "posted_ts"), retention_days=90, max_items=1000
            )
        if isinstance(state.get("replied_comment_ids"), list):
            state["replied_comment_ids"] = prune_id_list(state["replied_comment_ids"], max_items=1000)
    except Exception:
        pass
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def http_json(
    url: str,
    data: dict | None = None,
    form_data: dict | None = None,
    headers: dict | None = None,
    method: str | None = None,
    timeout: int = 25,
) -> dict:
    hdrs = {"User-Agent": UA, "Accept": "application/json"}
    if headers:
        hdrs.update(headers)
    body = None
    if form_data is not None:
        body = urllib.parse.urlencode(form_data).encode("utf-8")
        hdrs["Content-Type"] = "application/x-www-form-urlencoded"
    elif data is not None:
        body = json.dumps(data).encode("utf-8")
        hdrs["Content-Type"] = "application/json"
    req = urllib.request.Request(
        url,
        data=body,
        method=method or ("POST" if body is not None else "GET"),
        headers=hdrs,
    )
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def mcp_exec(comp_key: str, tool_slug: str, arguments: dict) -> dict:
    payload = json.dumps({
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {
            "name": "COMPOSIO_MULTI_EXECUTE_TOOL",
            "arguments": {
                "tools": [{"tool_slug": tool_slug, "arguments": arguments}],
                "sync_response_to_workbench": False,
            },
        },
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
    with urllib.request.urlopen(req, timeout=30) as r:
        raw = r.read().decode("utf-8", errors="ignore")
    for line in raw.splitlines():
        if line.startswith("data: "):
            d = json.loads(line[6:])
            if d.get("error"):
                return d
            return json.loads(d["result"]["content"][0]["text"])
    try:
        d = json.loads(raw)
        if d.get("error"):
            return d
        if "result" in d:
            return json.loads(d["result"]["content"][0]["text"])
        return d
    except Exception:
        return {}


def is_composio_success(res: dict) -> bool:
    if not isinstance(res, dict) or not res.get("successful"):
        return False
    results = (res.get("data") or {}).get("results") or []
    if not results:
        return False
    return bool((results[0].get("response") or {}).get("successful"))


def get_page_token(comp_key: str) -> tuple[str, dict]:
    """Fetch live Page access_token in memory via Composio. Never logs or persists token."""
    after_cursor = None
    for _ in range(5):
        args_mp: dict = {"fields": "id,name,category,access_token", "limit": 100}
        if after_cursor:
            args_mp["after"] = after_cursor
        mp = mcp_exec(comp_key, "FACEBOOK_LIST_MANAGED_PAGES", args_mp)
        res0 = (mp.get("data", {}).get("results") or [{}])[0]
        resp_data = (res0.get("response") or {}).get("data") or {}
        pages = resp_data.get("data") or []
        for p in pages:
            pid = str(p.get("id", ""))
            pname = str(p.get("name", ""))
            if pid == PAGE_ID or pname.strip().lower() == PAGE_NAME.lower():
                tok = str(p.get("access_token") or "")
                info = {"id": pid, "name": pname, "category": p.get("category", "")}
                return tok, info
        paging = resp_data.get("paging") or {}
        next_after = (paging.get("cursors") or {}).get("after")
        if not paging.get("next") or not next_after or next_after == after_cursor:
            break
        after_cursor = next_after
    raise RuntimeError(f"Page '{PAGE_NAME}' (id={PAGE_ID}) not found in Composio managed pages.")


def _notify_day7_event(msg: str, summary_title: str, dry_run: bool, is_warning: bool = False) -> None:
    print("\n" + "=" * 72)
    print(msg)
    print("=" * 72 + "\n")
    if os.getenv("GITHUB_ACTIONS") == "true":
        level = "warning" if is_warning else "notice"
        print(f"::{level}::{msg}")
        summary_path = os.getenv("GITHUB_STEP_SUMMARY")
        if summary_path:
            try:
                with open(summary_path, "a", encoding="utf-8") as sf:
                    sf.write(f"\n### {summary_title}\n- {msg}\n")
            except Exception:
                pass

    tg_token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    tg_chat = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    if tg_token and tg_chat and not dry_run:
        try:
            http_json(
                f"https://api.telegram.org/bot{tg_token}/sendMessage",
                data={"chat_id": tg_chat, "text": msg},
                timeout=15,
            )
            print("[DAY7] Telegram notification sent.")
        except Exception as e:
            print(f"[DAY7 WARN] Telegram send failed: {str(e)[:140]}")


def _read_page_profile_fields(page_token: str) -> tuple[bool, dict, str]:
    qs = urllib.parse.urlencode({"fields": "id,name,website,emails", "access_token": page_token})
    url = f"https://graph.facebook.com/v22.0/{PAGE_ID}?{qs}"
    try:
        req = urllib.request.Request(url, headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=20) as resp:
            return True, json.loads(resp.read().decode("utf-8")), ""
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", errors="replace")[:300]
        return False, {}, f"HTTP {e.code}: {body}"
    except Exception as e:
        return False, {}, str(e)[:200]


def _profile_fields_match(data: dict) -> bool:
    website = str(data.get("website") or "").strip().rstrip("/").lower()
    emails = {str(e).strip().lower() for e in (data.get("emails") or [])}
    return website in {"https://mwnwire.live", "http://mwnwire.live", "mwnwire.live"} and "contact@mwnwire.live" in emails


def maybe_update_day7_profile(
    state: dict,
    comp_key: str,
    page_token: str,
    day_num: int,
    vn_date: str,
    dry_run: bool,
) -> None:
    # OPSEC: Disabled to avoid linking Stateside Dispatch's Page Intro (website/email) to mwnwire.live.
    return
    meta = state.setdefault("meta", {})
    if day_num < 7 or meta.get("day7_profile_updated"):
        return

    if dry_run:
        print(
            f"[SD][DRY-RUN] Day {day_num} >= 7 & day7_profile_updated=False: "
            f"would update Page {PAGE_ID} website={DAY7_TARGET_WEBSITE}, emails={DAY7_TARGET_EMAILS} "
            f"via FACEBOOK_UPDATE_PAGE_SETTINGS and verify with GET /{PAGE_ID}?fields=website,emails."
        )
        return

    err_parts: list[str] = []
    ok = False
    try:
        res = mcp_exec(
            comp_key,
            "FACEBOOK_UPDATE_PAGE_SETTINGS",
            {
                "page_id": PAGE_ID,
                "website": DAY7_TARGET_WEBSITE,
                "emails": DAY7_TARGET_EMAILS,
            },
        )
        res0 = (res.get("data", {}).get("results") or [{}])[0]
        resp = res0.get("response") or {}
        ok = bool(resp.get("successful"))
        if not ok:
            err_parts.append(f"Composio: {str(resp.get('error') or res.get('error') or 'unsuccessful')[:200]}")
    except Exception as e:
        err_parts.append(f"Composio exc: {str(e)[:200]}")

    if not ok:
        try:
            form = urllib.parse.urlencode(
                {
                    "website": DAY7_TARGET_WEBSITE,
                    "emails": json.dumps(DAY7_TARGET_EMAILS),
                    "access_token": page_token,
                }
            ).encode("utf-8")
            req = urllib.request.Request(
                f"https://graph.facebook.com/v22.0/{PAGE_ID}",
                data=form,
                method="POST",
                headers={"Content-Type": "application/x-www-form-urlencoded", "User-Agent": UA},
            )
            with urllib.request.urlopen(req, timeout=20) as resp:
                fb_res = json.loads(resp.read().decode("utf-8"))
                ok = bool(fb_res.get("success", True))
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", errors="replace")
            try:
                err_obj = (json.loads(body) or {}).get("error") or {}
                err_parts.append(
                    f"Graph HTTP {e.code} code={err_obj.get('code')} subcode={err_obj.get('error_subcode')}: {str(err_obj.get('message', ''))[:160]}"
                )
            except Exception:
                err_parts.append(f"Graph HTTP {e.code}: {body[:160]}")
        except Exception as e:
            err_parts.append(f"Graph exc: {str(e)[:160]}")

    v_ok, v_data, v_err = _read_page_profile_fields(page_token)
    if v_ok and _profile_fields_match(v_data):
        now_iso = now_utc_iso()
        meta["day7_profile_updated"] = True
        meta["day7_profile_updated_at"] = now_iso
        meta["day7_reminder_sent"] = True
        meta["day7_reminder_at"] = now_iso
        msg = (
            f"[DAY {day_num} AUTO-UPDATE OK] Stateside Dispatch ({PAGE_ID}) verified on Facebook: "
            f"website={v_data.get('website')}, emails={v_data.get('emails')}."
        )
        _notify_day7_event(msg, "Day 7 Profile Auto-Updated", dry_run=False, is_warning=False)
        return

    meta["day7_profile_updated"] = False
    if v_err:
        err_parts.append(f"Verify GET: {v_err}")
    elif not _profile_fields_match(v_data):
        err_parts.append(f"Verify mismatch: website={v_data.get('website')}, emails={v_data.get('emails')}")
    err_summary = " | ".join(err_parts) or "Unknown error"

    if meta.get("day7_profile_last_alert_vn_date") != vn_date:
        msg = (
            f"[DAY {day_num} AUTO-UPDATE FAILED] Stateside Dispatch ({PROFILE_URL_ID} / Graph ID {PAGE_ID}) "
            f"could not update website ({DAY7_TARGET_WEBSITE}) & email ({DAY7_TARGET_EMAILS[0]}). "
            f"Error: {err_summary}. Please update manually on Facebook."
        )
        _notify_day7_event(msg, "Day 7 Profile Update Failed (Manual Action Needed)", dry_run=False, is_warning=True)
        meta["day7_profile_last_alert_vn_date"] = vn_date
    else:
        print(f"[DAY7 WARN] Auto-update still failing ({err_summary}); daily alert already sent for {vn_date}.")


def build_utm_url(article_url: str, topic: str = "", hook_style: str = "") -> str:
    params = dict(UTM_PARAMS)
    parts = [re.sub(r"[^a-z0-9]+", "_", x.lower()).strip("_") for x in (topic, hook_style) if x]
    content = "_".join(p for p in parts if p)
    if content:
        params["utm_content"] = content
    sep = "&" if "?" in article_url else "?"
    return f"{article_url}{sep}{urllib.parse.urlencode(params)}"


def title_keywords(title: str) -> set[str]:
    words = re.findall(r"[a-z0-9]{3,}", (title or "").lower())
    return {w for w in words if w not in STOPWORDS}


def is_duplicate_story(article: dict, posts: list[dict], hours: int = 72) -> bool:
    url = article.get("url", "")
    new_kw = title_keywords(article.get("title", ""))
    cutoff = time.time() - hours * 3600
    for p in posts:
        if p.get("source_url") == url:
            return True
        ts = p.get("posted_ts", 0)
        if ts and ts < cutoff:
            continue
        old_kw = title_keywords(p.get("title", ""))
        if new_kw and old_kw:
            overlap = len(new_kw & old_kw) / max(1, min(len(new_kw), len(old_kw)))
            if overlap >= 0.55:
                return True
    return False


def score_topics(article: dict, report: dict) -> tuple[str, int]:
    """Return (best_topic, total_keyword_hits) using word-boundary matching."""
    cat = (article.get("category") or "").strip()
    blob = " ".join([
        article.get("title", ""),
        article.get("summary", ""),
        " ".join(report.get("paragraphs", [])[:2]),
    ]).lower()

    kw_scores = {t: 0 for t in TOPICS}
    for t, kws in TOPIC_KEYWORDS.items():
        for kw in kws:
            if re.search(rf"(?<!\w){re.escape(kw)}(?!\w)", blob):
                kw_scores[t] += 1

    total_kw_hits = sum(kw_scores.values())
    scores = dict(kw_scores)
    if cat == "Business":
        scores["economy"] += 1
    elif cat == "Earth":
        scores["weather"] += 1
    elif cat == "Readiness":
        scores["infrastructure"] += 1
    elif cat == "US & Canada":
        scores["us_news"] += 1

    best = max(TOPICS, key=lambda t: scores[t])
    return (best if scores[best] > 0 else "us_news"), total_kw_hits


def classify_topic(article: dict, report: dict) -> str:
    topic, _ = score_topics(article, report)
    return topic


def passes_editorial_filter(article: dict, report: dict) -> tuple[bool, str]:
    """2-layer filter: Layer 1 (US geo + core topic hits), Layer 2 (sports/entertainment/foreign local)."""
    url = (article.get("url") or "").strip()
    cat = (article.get("category") or "").strip()
    title = (article.get("title") or "").strip()
    summary = (article.get("summary") or "").strip()
    title_summary = f"{title} {summary}".strip()
    full_blob = " ".join([title_summary, " ".join((report or {}).get("paragraphs", [])[:2])])

    if cat in EXCLUDED_CATEGORIES:
        return False, "excluded_category"
    if NON_CORE_URL_RE.search(url) or NON_CORE_RE.search(title_summary):
        return False, "non_core_topic"

    has_us_geo = bool(US_GEO_RE.search(full_blob))
    has_title_us_geo = bool(US_GEO_RE.search(title_summary))
    if FOREIGN_LOCAL_RE.search(title_summary) and not has_title_us_geo:
        return False, "foreign_local"
    if not has_us_geo and cat != "Readiness":
        return False, "missing_us_geo"

    _, kw_hits = score_topics(article, report)
    if kw_hits < 1:
        return False, "zero_topic_hits"
    return True, "ok"


def pick_hook_style(state: dict, day_num: int) -> tuple[str, str | None]:
    """Return (hook_style, preferred_topic_or_None) respecting the 70/30 gate."""
    learning = state.get("learning") or {}
    enabled = bool(learning.get("enabled")) and day_num >= 7
    if enabled:
        top_topic = learning.get("top_topic")
        top_hook = learning.get("top_hook_style")
        if random.random() < 0.70 and top_hook in HOOK_STYLES:
            return top_hook, top_topic if top_topic in TOPICS else None
        other_hooks = [h for h in HOOK_STYLES if h != top_hook]
        return random.choice(other_hooks), None

    recent_hooks = [p.get("hook_style") for p in (state.get("posts") or [])[-6:]]
    counts = {h: recent_hooks.count(h) for h in HOOK_STYLES}
    min_c = min(counts.values())
    pool = [h for h in HOOK_STYLES if counts[h] == min_c]
    return random.choice(pool), None


def select_article(state: dict, day_num: int) -> tuple[dict, dict, str, str, str] | None:
    """Fetch mwnwire.live feeds and select the best clean US-life article."""
    news = http_json(f"{SITE_BASE}/data/news.json")
    reports = http_json(f"{SITE_BASE}/data/articles.json")
    slugs = http_json(f"{SITE_BASE}/data/slugs.json")

    hook_style, preferred_topic = pick_hook_style(state, day_num)
    posts = state.get("posts") or []
    reels_sd_posts = []
    try:
        reels_raw = json.loads(Path("data/posted_reels.json").read_text(encoding="utf-8"))
        if isinstance(reels_raw, list):
            reels_sd_posts = [
                {"source_url": r.get("story_url", ""), "title": r.get("title", ""), "posted_ts": time.time()}
                for r in reels_raw
                if isinstance(r, dict) and r.get("channel") == "sd"
            ]
    except Exception:
        pass
    try:
        from fetch_ga4_metrics import load_dual_web_signals, compute_dual_web_bonus
        _wh, _ga4 = load_dual_web_signals()
    except Exception:
        _wh, _ga4 = {}, {}
        compute_dual_web_bonus = None
    candidates = []

    for idx, art in enumerate(news.get("articles", [])[:80]):
        url = art.get("url", "")
        cat = (art.get("category") or "").strip()
        title = (art.get("title") or "").strip()
        img = (art.get("image") or "").strip()
        if not url or url not in reports or url not in slugs:
            continue
        if not img.startswith("http"):
            continue
        if cat in EXCLUDED_CATEGORIES:
            continue
        if LIVEBLOG_TITLE_RE.search(title) or LIVEBLOG_URL_RE.search(url):
            continue
        rep = reports[url]
        paras = rep.get("paragraphs") or []
        if len(paras) < 2:
            continue
        if is_duplicate_story(art, posts, hours=72):
            continue
        if is_duplicate_story(art, reels_sd_posts, hours=24):
            continue
        ok, _ = passes_editorial_filter(art, rep)
        if not ok:
            continue

        topic, kw_hits = score_topics(art, rep)
        score = US_LIFE_CATEGORY_WEIGHTS.get(cat, 0.5)
        score += min(kw_hits, 4) * 0.6
        score += max(0.0, 2.0 - idx * 0.05)
        if preferred_topic and topic == preferred_topic:
            score += 1.8
        if compute_dual_web_bonus is not None:
            pwa_reasons: list[str] = []
            score += compute_dual_web_bonus(
                slugs[url], "fb_sd", _wh, _ga4, category=cat, desk=rep.get("byline", ""), reasons_out=pwa_reasons
            )
            if pwa_reasons:
                print(f"[SD][LEARN][PWA-BOOST] {title[:60]}: {'; '.join(pwa_reasons)}")
        candidates.append((score, art, rep, slugs[url], topic))

    if not candidates:
        return None
    candidates.sort(key=lambda x: x[0], reverse=True)
    _, art, rep, slug_path, topic = candidates[0]
    article_url = f"{SITE_BASE}/{slug_path.lstrip('/')}"
    return art, rep, article_url, topic, hook_style


def sanitize_caption(text: str) -> str:
    clean = re.sub(r"https?://\S+", "", text or "")
    clean = re.sub(r"\b(MWN|Meridian World News|mwnwire\.live|elesurvivor\.com)\b", "our desk", clean, flags=re.IGNORECASE)
    clean = re.sub(r"(?i)^(?:⚠️\s*)?(?:BREAKING(?:\s+NEWS)?|ALERT)\s*[:\-—]\s*", "", clean.strip())
    lines = [ln.strip() for ln in clean.splitlines() if ln.strip()]
    if len(lines) > 4:
        lines = lines[:4]
    out = "\n".join(lines).strip()
    if out and not out.endswith("?"):
        out = out.rstrip(".!") + "\nHow is this playing out in your state?"
    return out


def gemini_keys_from_env() -> list[str]:
    raw = os.getenv("GEMINI_API_KEYS", "") + "," + os.getenv("GEMINI_API_KEY", "")
    return [k.strip() for k in raw.split(",") if k.strip()]


def call_gemini(sys_prompt: str, user_prompt: str, max_tokens: int = 360) -> str | None:
    keys = gemini_keys_from_env()
    if not keys:
        return None
    for model in GEMINI_MODELS:
        for key in keys:
            cfg: dict = {"temperature": 0.65, "maxOutputTokens": max_tokens}
            if "gemini-3-flash" in model:
                cfg["thinkingConfig"] = {"thinkingLevel": "MINIMAL"}
            payload = {
                "systemInstruction": {"parts": [{"text": sys_prompt}]},
                "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
                "generationConfig": cfg,
            }
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={key}"
            try:
                res = http_json(url, data=payload, timeout=25)
                parts = ((res.get("candidates") or [{}])[0].get("content") or {}).get("parts") or []
                txt = " ".join(p.get("text", "").strip() for p in parts if not p.get("thought") and p.get("text")).strip()
                if txt:
                    return txt
            except Exception:
                continue
    return None


def generate_caption(art: dict, rep: dict, topic: str, hook_style: str) -> str:
    hook_guides = {
        "question": "Open line 1 with a sharp, grounded question tied directly to the headline.",
        "stat": "Open line 1 with the most concrete figure, dollar amount, or measurable fact from the story.",
        "contrast": "Open line 1 with the sharpest tension or contrast between official expectations and reality.",
    }
    sys_prompt = (
        "You are a senior newsroom editor at Stateside Dispatch, an independent American newspaper wire.\n"
        "Write a crisp 3-4 line Facebook photo-post caption.\n"
        f"HOOK STYLE ({hook_style}): {hook_guides[hook_style]}\n"
        "STRICT RULES:\n"
        "- Exactly 3 to 4 short lines.\n"
        "- Neutral, factual American newspaper tone.\n"
        "- NEVER mention 'MWN', 'Meridian World News', or 'mwnwire.live'.\n"
        "- NEVER include any URL or link.\n"
        "- End the final line with 1 short open-ended question inviting readers to share their state or local perspective.\n"
        "- Return plain text only."
    )
    paras = " ".join((rep.get("paragraphs") or [])[:3])
    user_prompt = (
        f"Topic: {topic}\n"
        f"Headline: {art.get('title', '')}\n"
        f"Summary: {art.get('summary', '')}\n"
        f"Details: {paras[:700]}"
    )
    ai_txt = call_gemini(sys_prompt, user_prompt, max_tokens=320)
    if ai_txt:
        return sanitize_caption(ai_txt)

    # Deterministic fallback if Gemini is unavailable
    title = (art.get("title") or "").strip()
    summary = (art.get("summary") or (rep.get("paragraphs") or [""])[0]).strip()
    fallback = f"{title}\n{summary[:180].rstrip('.')}.\nWhat are you seeing on the ground in your state?"
    return sanitize_caption(fallback)


def download_image_as_jpeg_bytes(image_url: str, timeout: int = 25) -> bytes:
    """Download remote image (including .webp) and convert to RGB JPEG bytes."""
    req = urllib.request.Request(image_url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read()
    with Image.open(io.BytesIO(raw)) as im:
        rgb = im.convert("RGB")
        buf = io.BytesIO()
        rgb.save(buf, format="JPEG", quality=88, optimize=True)
        return buf.getvalue()


def publish_photo_post(page_token: str, image_url: str, caption: str) -> tuple[str, str]:
    if HAS_PIL:
        jpg_bytes = download_image_as_jpeg_bytes(image_url)
        return publish_photo_bytes(page_token, jpg_bytes, caption, filename="news_photo.jpg")
    res = http_json(
        f"{GRAPH_BASE}/{PAGE_ID}/photos",
        form_data={
            "url": image_url,
            "caption": caption,
            "published": "true",
            "access_token": page_token,
        },
        timeout=35,
    )
    photo_id = str(res.get("id") or "")
    composite_id = str(res.get("post_id") or "")
    if not composite_id:
        try:
            q = urllib.parse.urlencode({"fields": "id,created_time", "limit": "3", "access_token": page_token})
            posts_res = http_json(f"{GRAPH_BASE}/{PAGE_ID}/posts?{q}", timeout=20)
            for item in posts_res.get("data", []):
                gid = str(item.get("id") or "")
                if gid.startswith(f"{PAGE_ID}_"):
                    composite_id = gid
                    break
        except Exception:
            pass
    return photo_id, composite_id


def _load_card_font(size: int, bold: bool = True):
    candidates = (
        [
            "/usr/share/fonts/truetype/inter/Inter-Bold.ttf",
            "/usr/share/fonts/opentype/inter/Inter-Bold.otf",
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
            "C:/Windows/Fonts/arialbd.ttf",
        ]
        if bold
        else [
            "/usr/share/fonts/truetype/inter/Inter-Regular.ttf",
            "/usr/share/fonts/opentype/inter/Inter-Regular.otf",
            "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
            "C:/Windows/Fonts/arial.ttf",
        ]
    )
    for c in candidates:
        if os.path.exists(c):
            return ImageFont.truetype(c, size)
    return ImageFont.load_default()


def _wrap_card_lines(draw, text: str, font, max_w: int, max_lines: int = 2) -> list[str]:
    words = (text or "").split()
    lines: list[str] = []
    cur = ""
    for w in words:
        cand = f"{cur} {w}".strip()
        if draw.textlength(cand, font=font) <= max_w:
            cur = cand
        else:
            if cur:
                lines.append(cur)
            cur = w
    if cur:
        lines.append(cur)
    if len(lines) > max_lines:
        lines = lines[:max_lines]
        while len(lines[-1]) > 3 and draw.textlength(lines[-1] + "…", font=font) > max_w:
            lines[-1] = lines[-1][:-1].rstrip()
        lines[-1] += "…"
    return lines


def pick_checklist_template(state: dict) -> dict:
    cutoff = time.time() - 14 * 86400
    recent_ids = {
        p.get("checklist_id")
        for p in (state.get("posts") or [])
        if p.get("checklist_id") and float(p.get("posted_ts") or 0) >= cutoff
    }
    avail = [t for t in CHECKLIST_TEMPLATES if t["id"] not in recent_ids]
    return random.choice(avail or CHECKLIST_TEMPLATES)


def render_checklist_card(tpl: dict, out_path: Path) -> Path:
    if not HAS_PIL:
        raise RuntimeError("Pillow is not installed")
    w, h = 1080, 1350
    bg = (12, 20, 16)
    card_bg = (21, 33, 27)
    emerald = (16, 185, 129)
    amber = (245, 158, 11)
    white = (248, 250, 252)
    muted = (148, 163, 184)

    img = Image.new("RGB", (w, h), bg)
    draw = ImageDraw.Draw(img)

    # Top accent bar & subtle corner brackets
    draw.rectangle([0, 0, w, 10], fill=emerald)
    draw.rectangle([54, 48, 54 + 280, 92], fill=amber, outline=amber)
    f_kicker = _load_card_font(22, True)
    draw.text((70, 57), tpl["kicker"][:26], font=f_kicker, fill=(12, 20, 16))

    draw.text((w - 290, 56), "STATESIDE DISPATCH", font=_load_card_font(20, True), fill=emerald)

    f_title = _load_card_font(48, True)
    title_lines = _wrap_card_lines(draw, tpl["title"], f_title, w - 108, max_lines=2)
    y = 118
    for ln in title_lines:
        draw.text((54, y), ln, font=f_title, fill=white)
        y += 56

    f_sub = _load_card_font(25, False)
    sub_lines = _wrap_card_lines(draw, tpl["subtitle"], f_sub, w - 108, max_lines=2)
    y += 6
    for ln in sub_lines:
        draw.text((54, y), ln, font=f_sub, fill=muted)
        y += 34

    y = max(y + 24, 285)
    f_item_title = _load_card_font(27, True)
    f_item_desc = _load_card_font(22, False)
    f_num = _load_card_font(24, True)

    for idx, (label, desc) in enumerate(tpl["items"][:6], start=1):
        box_h = 148
        draw.rounded_rectangle([54, y, w - 54, y + box_h], radius=18, fill=card_bg, outline=(34, 54, 44), width=2)
        cx, cy = 98, y + 48
        draw.ellipse([cx - 22, cy - 22, cx + 22, cy + 22], fill=emerald)
        draw.text((cx - 8, cy - 14), str(idx), font=f_num, fill=(12, 20, 16))
        draw.text((140, y + 20), label, font=f_item_title, fill=white)
        d_lines = _wrap_card_lines(draw, desc, f_item_desc, w - 220, max_lines=2)
        dy = y + 60
        for dln in d_lines:
            draw.text((140, dy), dln, font=f_item_desc, fill=(203, 213, 225))
            dy += 30
        y += box_h + 16

    draw.line([(54, h - 78), (w - 54, h - 78)], fill=(34, 54, 44), width=2)
    draw.text((54, h - 56), "SAVE & SHARE THIS CHECKLIST  ·  U.S. FAMILY READINESS", font=_load_card_font(21, True), fill=amber)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    img.save(out_path, "JPEG", quality=92)
    return out_path


def generate_checklist_caption(tpl: dict) -> str:
    sys_prompt = (
        "You are a senior editor at Stateside Dispatch, an independent American readiness wire.\n"
        "Write a crisp 3-line Facebook caption for a practical survival/readiness checklist infographic.\n"
        "STRICT RULES:\n"
        "- Exactly 3 short lines.\n"
        "- Encourage readers to save or share the checklist with family.\n"
        "- NEVER mention 'MWN', 'Meridian World News', or 'mwnwire.live'.\n"
        "- NEVER include any URL or link.\n"
        "- End line 3 with 1 short open-ended question.\n"
        "- Return plain text only."
    )
    user_prompt = f"Checklist: {tpl['title']}\nSummary: {tpl['subtitle']}"
    ai_txt = call_gemini(sys_prompt, user_prompt, max_tokens=220)
    if ai_txt:
        return sanitize_caption(ai_txt)
    return sanitize_caption(
        f"{tpl['title']}: {tpl['subtitle']}\n"
        "Save this card to your phone or share it with family before the next storm.\n"
        "Which item is missing from most home kits?"
    )


def publish_photo_bytes(page_token: str, img_bytes: bytes, caption: str, filename: str = "photo.jpg") -> tuple[str, str]:
    boundary = f"----SDPhotoBoundary{uuid.uuid4().hex}"
    fields = {
        "caption": caption,
        "published": "true",
        "access_token": page_token,
    }
    chunks: list[bytes] = []
    for k, v in fields.items():
        chunks.append(f"--{boundary}\r\nContent-Disposition: form-data; name=\"{k}\"\r\n\r\n{v}\r\n".encode("utf-8"))
    chunks.append(
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"source\"; filename=\"{filename}\"\r\n"
        f"Content-Type: image/jpeg\r\n\r\n".encode("utf-8") + img_bytes + b"\r\n"
    )
    chunks.append(f"--{boundary}--\r\n".encode("utf-8"))
    body = b"".join(chunks)

    req = urllib.request.Request(
        f"{GRAPH_BASE}/{PAGE_ID}/photos",
        data=body,
        method="POST",
        headers={
            "Content-Type": f"multipart/form-data; boundary={boundary}",
            "User-Agent": UA,
        },
    )
    with urllib.request.urlopen(req, timeout=45) as r:
        res = json.loads(r.read().decode("utf-8"))
    photo_id = str(res.get("id") or "")
    composite_id = str(res.get("post_id") or "")
    if not composite_id:
        try:
            q = urllib.parse.urlencode({"fields": "id,created_time", "limit": "3", "access_token": page_token})
            posts_res = http_json(f"{GRAPH_BASE}/{PAGE_ID}/posts?{q}", timeout=20)
            for item in posts_res.get("data", []):
                gid = str(item.get("id") or "")
                if gid.startswith(f"{PAGE_ID}_"):
                    composite_id = gid
                    break
        except Exception:
            pass
    return photo_id, composite_id


def publish_photo_file(page_token: str, image_path: Path, caption: str) -> tuple[str, str]:
    img_bytes = image_path.read_bytes()
    filename = image_path.name
    if image_path.suffix.lower() not in (".jpg", ".jpeg") and HAS_PIL:
        with Image.open(io.BytesIO(img_bytes)) as im:
            buf = io.BytesIO()
            im.convert("RGB").save(buf, format="JPEG", quality=88, optimize=True)
            img_bytes = buf.getvalue()
        filename = f"{image_path.stem}.jpg"
    return publish_photo_bytes(page_token, img_bytes, caption, filename=filename)


def post_first_comment(page_token: str, comp_key: str, composite_id: str, post_id: str, message: str) -> bool:
    targets = [x for x in dict.fromkeys((composite_id, post_id)) if x]
    for wait_s in (0, 20, 30):
        if wait_s:
            time.sleep(wait_s)
        for obj_id in targets:
            try:
                res = http_json(
                    f"{GRAPH_BASE}/{obj_id}/comments",
                    form_data={"message": message, "access_token": page_token},
                    timeout=20,
                )
                if res.get("id"):
                    print(f"[SD] First comment posted on {obj_id}")
                    return True
            except Exception:
                pass
        for obj_id in targets:
            cres = mcp_exec(
                comp_key,
                "FACEBOOK_CREATE_COMMENT",
                {"page_id": PAGE_ID, "object_id": obj_id, "message": message},
            )
            if is_composio_success(cres):
                print(f"[SD] First comment posted via Composio on {obj_id}")
                return True
    return False


def sync_metrics_and_learning(state: dict, page_token: str, day_num: int, dry_run: bool) -> int:
    """Sync reactions/comments/shares for posts 24-72h old and recompute 70/30 learning."""
    now_ts = time.time()
    updated = 0
    for p in state.get("posts", []):
        posted_ts = p.get("posted_ts", 0)
        if not posted_ts:
            continue
        age_h = (now_ts - posted_ts) / 3600.0
        if age_h < 24.0 or age_h > 72.0:
            continue
        metrics = p.setdefault("metrics", {"reactions": 0, "comments": 0, "shares": 0, "engagement": 0, "checks": 0, "checked_at": None})
        checks = int(metrics.get("checks", 0))
        if checks >= 2:
            continue
        if dry_run:
            continue

        read_ids = [x for x in dict.fromkeys((p.get("composite_id"), p.get("post_id"))) if x]
        for obj_id in read_ids:
            try:
                q = urllib.parse.urlencode({
                    "fields": "reactions.summary(true),comments.summary(true),shares",
                    "access_token": page_token,
                })
                g = http_json(f"{GRAPH_BASE}/{obj_id}?{q}", timeout=20)
                rx = int(((g.get("reactions") or {}).get("summary") or {}).get("total_count", 0))
                cm = int(((g.get("comments") or {}).get("summary") or {}).get("total_count", 0))
                sh = int((g.get("shares") or {}).get("count", 0))
                metrics["reactions"] = rx
                metrics["comments"] = cm
                metrics["shares"] = sh
                metrics["engagement"] = rx + cm + sh
                metrics["checks"] = checks + 1
                metrics["checked_at"] = now_utc_iso()
                updated += 1
                break
            except Exception:
                continue

    # Recompute safe 70/30 learning gate
    try:
        from fetch_ga4_metrics import load_dual_web_signals, compute_dual_web_bonus
        _wh, _ga4 = load_dual_web_signals()
    except Exception:
        _wh, _ga4 = {}, {}
        compute_dual_web_bonus = None

    posts = state.get("posts", [])
    qualified = sum(1 for p in posts if (p.get("metrics") or {}).get("engagement", 0) >= 3)
    topic_totals: dict[str, list[float]] = {}
    hook_totals: dict[str, list[float]] = {}
    pwa_boost_reasons: list[str] = []
    for p in posts:
        m = p.get("metrics") or {}
        if m.get("checks", 0) <= 0:
            continue
        eng = float(m.get("engagement", 0))
        if compute_dual_web_bonus is not None:
            reasons: list[str] = []
            eng += compute_dual_web_bonus(
                p.get("article_url", ""),
                "fb_sd",
                _wh,
                _ga4,
                category=p.get("category", ""),
                desk=p.get("desk", ""),
                reasons_out=reasons,
            )
            for r in reasons:
                if r not in pwa_boost_reasons:
                    pwa_boost_reasons.append(r)
        t = p.get("topic")
        h = p.get("hook_style")
        if t in TOPICS:
            topic_totals.setdefault(t, []).append(eng)
        if h in HOOK_STYLES:
            hook_totals.setdefault(h, []).append(eng)

    topic_stats = {k: round(sum(v) / len(v), 2) for k, v in topic_totals.items() if v}
    hook_stats = {k: round(sum(v) / len(v), 2) for k, v in hook_totals.items() if v}
    top_topic = max(topic_stats, key=topic_stats.get) if topic_stats else None
    top_hook = max(hook_stats, key=hook_stats.get) if hook_stats else None

    state["learning"] = {
        "enabled": (day_num >= 7) and (qualified >= 5),
        "qualified_posts": qualified,
        "min_qualified_posts": 5,
        "min_engagement": 3,
        "top_topic": top_topic,
        "top_hook_style": top_hook,
        "topic_stats": topic_stats,
        "hook_stats": hook_stats,
        "pwa_boost_reasons": pwa_boost_reasons[:20],
        "updated_at": now_utc_iso(),
    }
    if not dry_run:
        state.setdefault("meta", {})["last_metrics_sync_at"] = now_utc_iso()
    return updated


def run_sd_auto_reply(state: dict, page_token: str, day_num: int, dry_run: bool) -> int:
    """Auto-reply strictly gated to Day 6+ with neutral Stateside Dispatch voice."""
    if day_num < 6:
        print(f"[SD AUTO-REPLY] Disabled on Day {day_num} (enabled from Day 6+).")
        return 0
    if dry_run:
        print("[SD AUTO-REPLY] Dry-run: skipped live comment replies.")
        return 0

    replied_ids = set(state.get("replied_comment_ids") or [])
    replied_now = 0
    for p in (state.get("posts") or [])[-15:]:
        if replied_now >= 3:
            break
        read_ids = [x for x in dict.fromkeys((p.get("composite_id"), p.get("post_id"))) if x]
        comments = []
        for obj_id in read_ids:
            try:
                q = urllib.parse.urlencode({"fields": "id,from,message,created_time", "limit": "25", "access_token": page_token})
                comments = http_json(f"{GRAPH_BASE}/{obj_id}/comments?{q}", timeout=20).get("data", [])
                break
            except Exception:
                continue
        for c in comments:
            if replied_now >= 3:
                break
            cid = str(c.get("id") or "")
            from_id = str((c.get("from") or {}).get("id") or "")
            msg = (c.get("message") or "").strip()
            if not cid or cid in replied_ids or from_id == PAGE_ID:
                continue
            low = msg.lower()
            if len(msg) < 12 or "http://" in low or "https://" in low or "whatsapp" in low or "telegram" in low:
                continue
            reply_txt = call_gemini(
                "You are a neutral, concise editor at Stateside Dispatch. Reply in 1-2 short sentences (<160 chars). "
                "No URLs, no 'MWN', no AI clichés ('Great point!', 'Thanks for sharing!').",
                f"Story: {p.get('title', '')}\nReader comment: {msg[:300]}",
                max_tokens=120,
            )
            if not reply_txt:
                continue
            reply_txt = re.sub(r"https?://\S+", "", reply_txt).strip()[:180]
            try:
                http_json(
                    f"{GRAPH_BASE}/{cid}/comments",
                    form_data={"message": reply_txt, "access_token": page_token},
                    timeout=20,
                )
                replied_ids.add(cid)
                replied_now += 1
            except Exception:
                continue

    state["replied_comment_ids"] = list(replied_ids)[-500:]
    state.setdefault("meta", {})["last_auto_reply_at"] = now_utc_iso()
    return replied_now


def main() -> int:
    sd_cfg = load_sd_channel_config()
    default_delay_min = int(sd_cfg.get("comment_delay_min_sec") or 300)
    default_delay_max = int(sd_cfg.get("comment_delay_max_sec") or 600)
    sd_link_prob = float(sd_cfg.get("warmup_link_comment_prob", 0.30))

    parser = argparse.ArgumentParser(description="Stateside Dispatch isolated photo pipeline")
    parser.add_argument("--dry-run", action="store_true", help="Verify connection, day plan, and article selection without posting")
    parser.add_argument("--immediate", action="store_true", help="Skip pre-post random jitter")
    parser.add_argument("--jitter-min-sec", type=int, default=300)
    parser.add_argument("--jitter-max-sec", type=int, default=900)
    parser.add_argument("--comment-delay-min-sec", type=int, default=default_delay_min)
    parser.add_argument("--comment-delay-max-sec", type=int, default=default_delay_max)
    parser.add_argument("--mode", choices=("full", "post", "metrics", "auto_reply"), default="full")
    parser.add_argument("--date-override", default="", help="Override VN date (YYYY-MM-DD) for testing")
    parser.add_argument("--force-checklist", action="store_true", help="Force Infographic/Checklist card for this post")
    args = parser.parse_args()

    comp_key = os.getenv("COMPOSIO_API_KEY", "").strip()
    if not comp_key:
        print("[ERROR] COMPOSIO_API_KEY is not set.", file=sys.stderr)
        return 1

    vn_date = args.date_override.strip() or now_vn().strftime("%Y-%m-%d")
    plan = get_day_plan(vn_date)
    day_num = plan["day_num"]

    state_path = Path("data/sd_posted.json")
    state = load_state(state_path)

    page_token, page_info = get_page_token(comp_key)
    print(f"[SD] Connected via Composio: {page_info['name']} | graph_page_id={page_info['id']} | profile_url_id={PROFILE_URL_ID}")
    print(f"[SD] VN Date={vn_date} | Day {day_num} | max_posts={plan['max_posts']} | max_links={plan['max_links']} | auto_reply={plan['auto_reply']}")

    # OPSEC: Day 7 website/email intro auto-update disabled.

    if args.mode in ("full", "metrics"):
        synced = sync_metrics_and_learning(state, page_token, day_num, args.dry_run)
        print(f"[SD] Metrics synced={synced} | learning_enabled={state['learning']['enabled']} | qualified={state['learning']['qualified_posts']}/5")

    if args.mode in ("full", "auto_reply"):
        replied = run_sd_auto_reply(state, page_token, day_num, args.dry_run)
        if day_num >= 6:
            print(f"[SD] Auto-reply sent={replied}")

    if args.mode in ("full", "post"):
        posts_today = [p for p in state.get("posts", []) if p.get("vn_date") == vn_date]
        links_today = sum(1 for p in posts_today if p.get("has_link"))
        if len(posts_today) >= plan["max_posts"]:
            print(f"[SD] Daily quota reached ({len(posts_today)}/{plan['max_posts']}). Skipping post.")
        elif HAS_PIL and (args.force_checklist or (len(posts_today) == 1 and plan["max_posts"] >= 3)):
            tpl = pick_checklist_template(state)
            card_path = Path("tmp") / f"sd_checklist_{tpl['id']}.jpg"
            render_checklist_card(tpl, card_path)
            caption = generate_checklist_caption(tpl)
            print(f"[SD] Selected Infographic/Checklist: {tpl['title']} ({tpl['id']}) | attach_link=False (link-free warmup slot)")
            print(f"[SD] Card path: {card_path}")
            print(f"[SD] Caption preview:\n{caption}")

            if not args.dry_run:
                if not args.immediate and args.jitter_max_sec > 0:
                    j = random.randint(max(0, args.jitter_min_sec), max(args.jitter_min_sec, args.jitter_max_sec))
                    print(f"[SD] Pre-post jitter: sleeping {j}s...")
                    time.sleep(j)

                photo_id, composite_id = publish_photo_file(page_token, card_path, caption)
                print(f"[SD] Published checklist card: photo_id={photo_id} composite_id={composite_id}")
                comment_msg = build_sd_linkless_comment(tpl["title"], topic="infrastructure")
                delay_s = random.randint(max(0, args.comment_delay_min_sec), max(args.comment_delay_min_sec, args.comment_delay_max_sec))
                print(f"[SD] Waiting {delay_s}s before clean linkless First Comment...")
                time.sleep(delay_s)
                comment_posted = post_first_comment(page_token, comp_key, composite_id, photo_id, comment_msg)
                state.setdefault("posts", []).append({
                    "vn_date": vn_date,
                    "day_num": day_num,
                    "posted_at": now_utc_iso(),
                    "posted_ts": int(time.time()),
                    "post_id": photo_id,
                    "composite_id": composite_id,
                    "post_format": "checklist_infographic",
                    "checklist_id": tpl["id"],
                    "source_url": "",
                    "article_url": "",
                    "title": tpl["title"],
                    "category": "Readiness",
                    "topic": "infrastructure",
                    "hook_style": "stat",
                    "has_link": False,
                    "linkless_trust_comment": True,
                    "comment_posted": comment_posted,
                    "first_comment_text": comment_msg,
                    "metrics": {"reactions": 0, "comments": 0, "shares": 0, "engagement": 0, "checks": 0, "checked_at": None},
                })
                state["posts"] = state["posts"][-600:]
                try:
                    card_path.unlink(missing_ok=True)
                except Exception:
                    pass
        else:
            picked = select_article(state, day_num)
            if not picked:
                print("[SD] No eligible US-life article found right now.")
            else:
                art, rep, article_url, topic, hook_style = picked
                attach_link = should_attach_link(plan, len(posts_today), links_today, link_prob=sd_link_prob)
                caption = generate_caption(art, rep, topic, hook_style)
                comment_url = build_utm_url(article_url, topic=topic, hook_style=hook_style) if attach_link else None
                if comment_url and (not comment_url.startswith(SITE_BASE) or "elesurvivor.com" in comment_url.lower()):
                    comment_url = None
                    attach_link = False

                print(f"[SD] Selected: {art.get('title')} ({art.get('category')}) | topic={topic} | hook={hook_style} | attach_link={attach_link}")
                print(f"[SD] Image: {art.get('image')}")
                print(f"[SD] Caption preview:\n{caption}")
                if comment_url:
                    print(f"[SD] First comment URL: {comment_url}")

                if not args.dry_run:
                    if not args.immediate and args.jitter_max_sec > 0:
                        j = random.randint(max(0, args.jitter_min_sec), max(args.jitter_min_sec, args.jitter_max_sec))
                        print(f"[SD] Pre-post jitter: sleeping {j}s...")
                        time.sleep(j)

                    photo_id, composite_id = publish_photo_post(page_token, art["image"], caption)
                    print(f"[SD] Published photo post: photo_id={photo_id} composite_id={composite_id}")

                    comment_posted = False
                    comment_msg = ""
                    delay_s = random.randint(max(0, args.comment_delay_min_sec), max(args.comment_delay_min_sec, args.comment_delay_max_sec))
                    if attach_link and comment_url:
                        print(f"[SD] Waiting {delay_s}s before First Comment (with mwnwire.live link)...")
                        time.sleep(delay_s)
                        comment_msg = f"Full report: {comment_url}"
                        comment_posted = post_first_comment(page_token, comp_key, composite_id, photo_id, comment_msg)
                    else:
                        print(f"[SD] Waiting {delay_s}s before clean linkless First Comment...")
                        time.sleep(delay_s)
                        comment_msg = build_sd_linkless_comment(art.get("title", ""), topic=topic)
                        comment_posted = post_first_comment(page_token, comp_key, composite_id, photo_id, comment_msg)

                    state.setdefault("posts", []).append({
                        "vn_date": vn_date,
                        "day_num": day_num,
                        "posted_at": now_utc_iso(),
                        "posted_ts": int(time.time()),
                        "post_id": photo_id,
                        "composite_id": composite_id,
                        "post_format": "news_photo",
                        "source_url": art.get("url"),
                        "article_url": article_url,
                        "title": art.get("title"),
                        "category": art.get("category"),
                        "topic": topic,
                        "hook_style": hook_style,
                        "has_link": bool(attach_link),
                        "linkless_trust_comment": (not attach_link),
                        "comment_posted": comment_posted,
                        "first_comment_text": comment_msg,
                        "metrics": {"reactions": 0, "comments": 0, "shares": 0, "engagement": 0, "checks": 0, "checked_at": None},
                    })
                    state["posts"] = state["posts"][-600:]

    if not args.dry_run:
        save_state(state_path, state)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
