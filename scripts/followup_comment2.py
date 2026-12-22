#!/usr/bin/env python3
"""
Selective 6-12h Follow-up Comment #2 Engine for MWN Facebook Fanpages.

Anti-spam guardrails:
- NEVER posts Comment #2 on all articles.
- Only targets posts aged 6.0 to 12.0 hours (configurable) that have not yet received Comment #2.
- Post must qualify under at least one condition:
  (a) Topic is severe weather, power grid, outage, disaster, or emergency preparedness; OR
  (b) Post is in the top 1-2 highest-reach/engagement posts of the last 24h on that page (score >= 100).
- Hard cap: max 1-2 Comment #2s per page per UTC day (enforced at <= 2).
- Uses randomized natural copy variants (never repeating the last variant on the same page)
  linking to https://mwnwire.live/alerts.html?utm_source=fb_<page>&utm_medium=comment2&utm_campaign=<episode_slug>
"""
import argparse
import json
import os
import random
import re
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from composio_auth import load_all_posted_reels, resolve_composio_key, resolve_live_page_id
from utm_utils import build_fb_utm_url
try:
    from ops_rules import get_comment_paused_account_groups, is_channel_link_comments_paused, is_fb_disabled
except Exception as _ops_exc:
    print(f"[OPS_RULES ERROR] Failed to import ops_rules ({_ops_exc}); failing closed on acc1.")

    def get_comment_paused_account_groups(*args, **kwargs):
        return {"acc1"}

    def is_fb_disabled(*args, **kwargs):
        return True

    def is_channel_link_comments_paused(channel_key: str, ch_cfg: dict | None = None, rules: dict | None = None, now_utc: datetime | None = None) -> bool:
        if isinstance(ch_cfg, dict):
            until = str(ch_cfg.get("link_comments_paused_until") or "").strip()
            today_utc = (now_utc or datetime.now(timezone.utc)).strftime("%Y-%m-%d")
            if until and today_utc <= until:
                return True
        return False

UA = "Mozilla/5.0 (compatible; Google-Agent; +https://developers.google.com/crawling/docs/crawlers-fetchers/google-agent)"
COMP_URL = "https://connect.composio.dev/mcp"
ALERTS_BASE_URL = "https://mwnwire.live/alerts.html"
MAX_C2_PER_PAGE_PER_DAY = 2
MIN_TOP_ENGAGEMENT_SCORE = 100
MIN_C2_VIEWS = 100
MIN_C2_REAL_ENGAGEMENT = 0

EMERGENCY_CATEGORIES = {"earth", "readiness"}
EMERGENCY_RE = re.compile(
    r"\b(storm|storms|tornado|tornadoes|hurricane|hurricanes|flood|floods|flooding|flash flood|"
    r"blackout|blackouts|outage|outages|power grid|grid|utility|utilities|wildfire|wildfires|"
    r"blizzard|freeze|ice storm|heatwave|disaster|emergency|preparedness|earthquake|tsunami|"
    r"evacuation|72-hour|backup power|severe weather|winter weather)\b",
    re.I,
)

EMERGENCY_COPY_VARIANTS = [
    ("emg_1", "If you're in an area watching the radar or power lines tonight, our free offline storm & 72-hour blackout checklist is here: {url}"),
    ("emg_2", "Quick resource for anyone prepping backup power or water ahead of severe weather — live NWS state alerts + offline 72h calculator: {url}"),
    ("emg_3", "Grid outages hit fast when storms roll through. You can check live state weather alerts and save our offline blackout checklist here: {url}"),
    ("emg_4", "For folks asking how to plan water, food, and backup power for a 72-hour outage, we put together a free offline tool: {url}"),
    ("emg_5", "Worth bookmarking before the next storm: live U.S. weather alerts by state plus a 72-hour household readiness calculator: {url}"),
    ("emg_6", "If your local utility is warning about possible flickers or outages, keep our free offline 72-hour blackout guide handy: {url}"),
    ("emg_7", "Stay ahead of severe weather & grid disruptions — check live NWS alerts for your state and save the offline checklist: {url}"),
    ("emg_8", "Preparedness tip: save our free 72-hour water, power & storm alert tool to your phone so it still works if cell service drops: {url}"),
]

GENERAL_TOP_COPY_VARIANTS = [
    ("top_1", "By the way, if you want live U.S. severe weather alerts and a free 72-hour blackout checklist on your phone, check this out: {url}"),
    ("top_2", "For anyone following our U.S. coverage today, we also run a free live state weather alert & 72-hour readiness tool: {url}"),
    ("top_3", "Quick heads-up for regular readers: you can track live NWS alerts by state and save our offline 72-hour prep checklist here: {url}"),
    ("top_4", "If you're getting your household ready for storm & outage season, here's our free live alert + 72-hour blackout calculator: {url}"),
]

TELEGRAM_CHANNEL_URL = "https://t.me/mwnwire"
TELEGRAM_ROTATION_PROB = 0.22
TELEGRAM_COPY_VARIANTS = [
    ("tg_1", "Want faster U.S. breaking news, power grid updates & severe weather alerts without relying on social algorithms? Follow our free Telegram wire: {url}"),
    ("tg_2", "We post our top U.S. & world news briefings plus live severe weather and outage alerts directly on Telegram — free, no clutter: {url}"),
    ("tg_3", "If you prefer getting urgent U.S. headlines, grid watch updates, and storm warnings straight to your phone, join our free Telegram channel: {url}"),
]


US_STATE_PATTERNS: list[tuple[str, re.Pattern]] = [
    (code, re.compile(rf"\b(?:{pat})\b", re.I))
    for code, pat in [
        ("TX", r"texas|houston|dallas|austin|san antonio|ercot"),
        ("FL", r"florida|miami|tampa|orlando|jacksonville"),
        ("CA", r"california|los angeles|san francisco|san diego|sacramento|pg&e"),
        ("NY", r"new york|manhattan|brooklyn|buffalo|albany|nyc"),
        ("IL", r"illinois|chicago"),
        ("PA", r"pennsylvania|philadelphia|pittsburgh"),
        ("OH", r"ohio|columbus|cleveland|cincinnati"),
        ("GA", r"georgia|atlanta"),
        ("NC", r"north carolina|charlotte|raleigh"),
        ("MI", r"michigan|detroit"),
        ("NJ", r"new jersey|newark"),
        ("VA", r"virginia|richmond"),
        ("WA", r"washington state|seattle|spokane"),
        ("AZ", r"arizona|phoenix|tucson"),
        ("MA", r"massachusetts|boston"),
        ("TN", r"tennessee|nashville|memphis"),
        ("IN", r"indiana|indianapolis"),
        ("MO", r"missouri|st\.?\s*louis|kansas city"),
        ("MD", r"maryland|baltimore"),
        ("WI", r"wisconsin|milwaukee|madison"),
        ("CO", r"colorado|denver"),
        ("MN", r"minnesota|minneapolis|st\.?\s*paul"),
        ("SC", r"south carolina|charleston|columbia"),
        ("AL", r"alabama|birmingham|mobile"),
        ("LA", r"louisiana|new orleans|baton rouge"),
        ("KY", r"kentucky|louisville|lexington"),
        ("OR", r"oregon|portland"),
        ("OK", r"oklahoma|oklahoma city|tulsa"),
        ("CT", r"connecticut|hartford"),
        ("UT", r"utah|salt lake city"),
        ("IA", r"iowa|des moines"),
        ("NV", r"nevada|las vegas|reno"),
        ("AR", r"arkansas|little rock"),
        ("MS", r"mississippi|jackson"),
        ("KS", r"kansas|wichita|topeka"),
        ("NM", r"new mexico|albuquerque|santa fe"),
        ("NE", r"nebraska|omaha|lincoln"),
        ("ID", r"idaho|boise"),
        ("WV", r"west virginia|charleston"),
        ("HI", r"hawaii|honolulu|maui"),
        ("NH", r"new hampshire"),
        ("ME", r"maine|portland,?\s*me"),
        ("MT", r"montana"),
        ("RI", r"rhode island|providence"),
        ("DE", r"delaware|wilmington"),
        ("SD", r"south dakota|sioux falls"),
        ("ND", r"north dakota|fargo"),
        ("AK", r"alaska|anchorage"),
        ("VT", r"vermont|burlington"),
        ("WY", r"wyoming|cheyenne"),
        ("DC", r"washington,?\s*d\.?c\.?|district of columbia"),
    ]
]


def detect_us_state(text: str) -> str | None:
    if not text:
        return None
    for code, rx in US_STATE_PATTERNS:
        if rx.search(text):
            return code
    return None


def build_alerts_url(channel: str, state_code: str | None = None, episode_slug: str = "") -> str:
    state_part = f"state={state_code.upper()}&" if (state_code and re.fullmatch(r"[A-Za-z]{2}", state_code)) else ""
    base = f"{ALERTS_BASE_URL}?{state_part}".rstrip("?")
    return build_fb_utm_url(base, channel, "comment2", episode_slug or "alerts_c2", overwrite=True)


def parse_iso_dt(val: str | None) -> datetime | None:
    if not val:
        return None
    try:
        dt = datetime.fromisoformat(str(val).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        return None


def is_emergency_post(post: dict) -> bool:
    cat = str(post.get("category") or "").strip().lower()
    if cat in EMERGENCY_CATEGORIES:
        return True
    topic = str(post.get("topic") or "").strip().lower()
    if topic in {"weather", "grid", "outage", "disaster", "preparedness", "emergency"}:
        return True
    text = f"{post.get('title', '')} {post.get('hook', '')}"
    return bool(EMERGENCY_RE.search(text))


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
    if isinstance(inner, dict) and inner.get("successful") is True:
        return True
    try:
        return bool((inner.get("data", {}).get("results") or [{}])[0].get("response", {}).get("successful") is True)
    except Exception:
        return False


def _post_mcp(comp_key: str, name: str, arguments: dict) -> dict:
    payload = json.dumps({
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": name, "arguments": arguments},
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
    with urllib.request.urlopen(req, timeout=60) as r:
        raw = r.read().decode("utf-8", errors="ignore")
    for line in raw.splitlines():
        if line.startswith("data: "):
            return json.loads(line[6:])
    try:
        return json.loads(raw)
    except Exception:
        return {}


def mcp_exec(comp_key: str, tool_slug: str, arguments: dict) -> dict:
    res = _post_mcp(
        comp_key,
        "COMPOSIO_MULTI_EXECUTE_TOOL",
        {"tools": [{"tool_slug": tool_slug, "arguments": arguments}]},
    )
    txt = res.get("result", {}).get("content", [{}])[0].get("text")
    if isinstance(txt, str) and txt.strip():
        try:
            return json.loads(txt)
        except Exception:
            return res
    return res


def mcp_proxy_get(comp_key: str, endpoint: str, params: dict | None = None) -> dict:
    args: dict = {"toolkit_slug": "facebook", "method": "GET", "endpoint": endpoint}
    if params:
        args["parameters"] = [{"name": k, "value": str(v), "type": "query"} for k, v in params.items()]
    res = _post_mcp(comp_key, "COMPOSIO_PROXY_EXECUTE", args)
    txt = res.get("result", {}).get("content", [{}])[0].get("text", "{}")
    try:
        return json.loads(txt)
    except Exception:
        return {}


def _unwrap_proxy_data(res: dict):
    if not isinstance(res, dict) or res.get("error"):
        return None
    d = res.get("data", {})
    if isinstance(d, dict) and isinstance(d.get("data"), dict):
        return d["data"]
    return d


def _extract_insights_metrics(inner: dict | None) -> dict[str, int]:
    """Parse Graph insights array into views and reactions counts."""
    views = 0
    likes = 0
    arr = inner.get("data", []) if isinstance(inner, dict) else []
    if not isinstance(arr, list):
        return {"views": 0, "likes": 0}
    for item in arr:
        if not isinstance(item, dict):
            continue
        name = item.get("name")
        vals = item.get("values") or []
        val = vals[-1].get("value", 0) if vals else 0
        if name in ("post_media_view", "fb_reels_total_plays", "blue_reels_play_count") and not views:
            views = int(val or 0)
        elif name == "post_video_views" and not views:
            views = int(val or 0)
        elif name == "post_reactions_by_type_total" and isinstance(val, dict):
            likes = sum(int(v or 0) for v in val.values())
    return {"views": views, "likes": likes}


def fetch_post_engagement_stats(comp_key: str, post: dict) -> dict:
    """Fetches views, reactions/likes, comments, shares, and computes composite score."""
    stored = post.get("metrics") or {}
    if isinstance(stored, dict) and any(stored.get(k) for k in ("views", "likes", "reactions", "comments", "shares", "engagement")):
        views = int(stored.get("views") or 0)
        likes = int(stored.get("likes") or stored.get("reactions") or 0)
        comments = int(stored.get("comments") or 0)
        shares = int(stored.get("shares") or 0)
        real_engagement = max(likes + comments + shares, int(stored.get("engagement") or 0))
        score = views + likes * 5 + comments * 15 + shares * 10
        return {
            "views": views,
            "likes": likes,
            "comments": comments,
            "shares": shares,
            "real_engagement": real_engagement,
            "score": score,
        }

    if not comp_key:
        return {"views": 0, "likes": 0, "comments": 0, "shares": 0, "real_engagement": 0, "score": 0}

    views = likes = comments = shares = 0
    comp_id = str(post.get("composite_id") or "")
    post_id = str(post.get("post_id") or "")
    page_id = str(post.get("page_id") or "")

    if comp_id:
        try:
            r_post = mcp_proxy_get(
                comp_key,
                f"/{comp_id}/insights",
                {"metric": "post_media_view,post_video_views,post_reactions_by_type_total"},
            )
            parsed = _extract_insights_metrics(_unwrap_proxy_data(r_post))
            views = parsed["views"]
            likes = parsed["likes"]
        except Exception:
            pass

    if views == 0 and post_id:
        page_tok = ""
        if page_id:
            try:
                r_pt = mcp_proxy_get(comp_key, f"/{page_id}", {"fields": "access_token"})
                pt_inner = _unwrap_proxy_data(r_pt)
                if isinstance(pt_inner, dict):
                    page_tok = str(pt_inner.get("access_token") or "")
            except Exception:
                page_tok = ""
        try:
            v_params = {"metric": "fb_reels_total_plays,blue_reels_play_count"}
            if page_tok:
                v_params["access_token"] = page_tok
            r_vid = mcp_proxy_get(comp_key, f"/{post_id}/video_insights", v_params)
            parsed_vid = _extract_insights_metrics(_unwrap_proxy_data(r_vid))
            if parsed_vid["views"] > 0:
                views = parsed_vid["views"]
        except Exception:
            pass

    target_id = comp_id or post_id
    if views == 0 and target_id:
        try:
            r_pi = mcp_exec(
                comp_key,
                "FACEBOOK_GET_POST_INSIGHTS",
                {
                    "post_id": target_id,
                    "metrics": "post_media_view,post_reactions_by_type_total",
                    "period": "lifetime",
                },
            )
            pi_data = ((r_pi.get("data") or {}).get("results") or [{}])[0].get("response", {}).get("data")
            parsed_pi = _extract_insights_metrics(pi_data)
            if parsed_pi["views"] > 0:
                views = parsed_pi["views"]
            if likes == 0 and parsed_pi["likes"] > 0:
                likes = parsed_pi["likes"]
        except Exception:
            pass

    if likes == 0 and target_id:
        try:
            rr = mcp_exec(comp_key, "FACEBOOK_GET_POST_REACTIONS", {"post_id": target_id})
            rlist = rr["data"]["results"][0]["response"]["data"].get("data", [])
            likes = len(rlist)
        except Exception:
            pass

    if target_id:
        try:
            rc = mcp_exec(comp_key, "FACEBOOK_GET_COMMENTS", {"object_id": target_id})
            clist = rc["data"]["results"][0]["response"]["data"].get("data", [])
            comments = len([c for c in clist if str((c.get("from") or {}).get("id", "")) != page_id])
        except Exception:
            pass

    real_engagement = likes + comments + shares
    score = views + likes * 5 + comments * 15 + shares * 10
    return {
        "views": views,
        "likes": likes,
        "comments": comments,
        "shares": shares,
        "real_engagement": real_engagement,
        "score": score,
    }


def load_all_posts(data_dir: Path, channels_cfg: dict) -> list[dict]:
    posts: list[dict] = [
        r for r in load_all_posted_reels(data_dir)
        if r.get("post_id") and r.get("channel")
    ]

    for p in posts:
        ck = p.get("channel", "")
        if not p.get("page_id") and ck in channels_cfg:
            p["page_id"] = str(channels_cfg[ck].get("page_id") or "")
    return posts


def is_channel_in_nolink_warmup(ck: str, post: dict, channels_cfg: dict, now_utc: datetime) -> bool:
    ch = channels_cfg.get(ck) or {}
    if is_channel_link_comments_paused(ck, ch_cfg=ch, now_utc=now_utc):
        return True
    ramp = ch.get("ramp_schedule")
    if isinstance(ramp, dict):
        start_raw = str(ramp.get("start_date") or "").strip()
        warmup_days = int(ramp.get("nolink_warmup_days") or 0)
        if start_raw and warmup_days > 0:
            try:
                start_dt = datetime.strptime(start_raw, "%Y-%m-%d").date()
                today_vn_dt = now_utc.astimezone(timezone(timedelta(hours=7))).date()
                return (today_vn_dt - start_dt).days < warmup_days
            except Exception:
                pass
        return False
    if isinstance(ramp, list):
        launch_raw = str(ch.get("launch_date") or "").strip()
        if not launch_raw:
            return False
        try:
            launch_dt = datetime.strptime(launch_raw, "%Y-%m-%d").date()
            today_vn_dt = now_utc.astimezone(timezone(timedelta(hours=7))).date()
            day_num = max(1, (today_vn_dt - launch_dt).days + 1)
        except Exception:
            return False
        for stage_cfg in ramp:
            if not isinstance(stage_cfg, dict):
                continue
            lo = int(stage_cfg.get("min_day") or 1)
            hi = int(stage_cfg.get("max_day") or 9999)
            if lo <= day_num <= hi:
                if stage_cfg.get("allow_c2_during_stage") is True:
                    return False
                if day_num <= 7:
                    return True
                stage_name = str(stage_cfg.get("stage") or "").strip().lower()
                link_prob = float(stage_cfg.get("link_comment_prob") or 0.0)
                return stage_name == "warmup_d1_7" or link_prob <= 0.15
        return day_num <= 7
    if ramp:
        return False
    today_vn = now_utc.astimezone(timezone(timedelta(hours=7))).strftime("%Y-%m-%d")
    no_link_until = str(ch.get("warmup_no_link_until") or "").strip()
    if no_link_until and today_vn < no_link_until:
        return True
    warmup_until = str(ch.get("warmup_until") or "").strip()
    if warmup_until and today_vn < warmup_until:
        return True
    return False


def pick_copy_variant(
    channel: str,
    is_emg: bool,
    last_variant_by_channel: dict[str, str],
    state_code: str | None = None,
    episode_slug: str = "",
) -> tuple[str, str]:
    last_id = str(last_variant_by_channel.get(channel) or "")
    pool = EMERGENCY_COPY_VARIANTS if is_emg else GENERAL_TOP_COPY_VARIANTS
    candidates = [v for v in pool if v[0] != last_id] or pool
    vid, tpl = random.choice(candidates)
    url = build_alerts_url(channel, state_code=state_code, episode_slug=episode_slug)
    return vid, tpl.format(url=url)


def post_comment_with_fallback(comp_key: str, page_id: str, post: dict, message: str) -> tuple[bool, str]:
    targets = []
    if post.get("composite_id"):
        targets.append(str(post["composite_id"]))
    if post.get("post_id") and str(post["post_id"]) not in targets:
        targets.append(str(post["post_id"]))

    for tid in targets:
        for wait_s in (0, 20):
            if wait_s:
                time.sleep(wait_s)
            try:
                res = mcp_exec(
                    comp_key,
                    "FACEBOOK_CREATE_COMMENT",
                    {"page_id": page_id, "object_id": tid, "message": message},
                )
                if is_composio_success(res):
                    return True, tid
            except Exception as exc:
                print(f"[C2 WARN] FACEBOOK_CREATE_COMMENT failed for tid={tid}: {type(exc).__name__}: {str(exc)[:140]}")
    return False, targets[0] if targets else ""


def run_followup_c2(
    data_dir: Path,
    channels_cfg: dict,
    comp_key: str = "",
    dry_run: bool = False,
    min_age_hours: float = 6.0,
    max_age_hours: float = 12.0,
    max_per_page_day: int = 2,
    top_k: int = 2,
    min_top_score: int = MIN_TOP_ENGAGEMENT_SCORE,
    min_views: int = MIN_C2_VIEWS,
    min_real_engagement: int = MIN_C2_REAL_ENGAGEMENT,
    selected_channels: set[str] | None = None,
    now_utc: datetime | None = None,
) -> dict:
    now_utc = now_utc or datetime.now(timezone.utc)
    today_utc = now_utc.strftime("%Y-%m-%d")
    cap = max(1, min(MAX_C2_PER_PAGE_PER_DAY, int(max_per_page_day)))

    log_path = data_dir / "followup_c2_log.json"
    if log_path.exists():
        try:
            log_data = json.loads(log_path.read_text(encoding="utf-8"))
        except Exception:
            log_data = {"schema_version": 1, "posted": []}
    else:
        log_data = {"schema_version": 1, "posted": []}

    posted_log: list[dict] = list(log_data.get("posted") or [])
    already_c2_ids = {str(r.get("post_id")) for r in posted_log if r.get("post_id")}
    daily_counts: dict[str, int] = {}
    last_variant_by_channel: dict[str, str] = {}
    for r in posted_log:
        ck = str(r.get("channel") or "")
        if not ck:
            continue
        if r.get("variant_id"):
            last_variant_by_channel[ck] = str(r["variant_id"])
        dt = parse_iso_dt(r.get("posted_c2_at"))
        if dt and dt.strftime("%Y-%m-%d") == today_utc:
            daily_counts[ck] = daily_counts.get(ck, 0) + 1

    paused_groups = get_comment_paused_account_groups(now_utc=now_utc)

    all_posts = load_all_posts(data_dir, channels_cfg)
    posts_by_channel_24h: dict[str, list[dict]] = {}
    summary = {"checked": 0, "qualified": 0, "posted": 0, "skipped": {}, "actions": []}
    for p in all_posts:
        ck = str(p.get("channel") or "")
        if (channels_cfg and ck not in channels_cfg) or (channels_cfg.get(ck) or {}).get("enabled", True) is False:
            summary["skipped"][f"{ck}:disabled"] = summary["skipped"].get(f"{ck}:disabled", 0) + 1
            continue
        ch_grp = str((channels_cfg.get(ck) or {}).get("account_group") or "acc1").strip().lower()
        if ch_grp in paused_groups:
            summary["skipped"][f"{ck}:cluster_paused"] = summary["skipped"].get(f"{ck}:cluster_paused", 0) + 1
            continue
        if selected_channels and ck not in selected_channels:
            continue
        dt = parse_iso_dt(p.get("posted_at"))
        if not dt:
            continue
        age_h = (now_utc - dt).total_seconds() / 3600.0
        if 0.0 <= age_h <= 24.0:
            posts_by_channel_24h.setdefault(ck, []).append(p)

    for ck, ch_posts in sorted(posts_by_channel_24h.items()):
        if daily_counts.get(ck, 0) >= cap:
            summary["skipped"][f"{ck}:daily_cap"] = len(ch_posts)
            continue

        # Rank last-24h posts on this page for condition (b)
        scored: list[tuple[int, str]] = []
        stats_by_pid: dict[str, dict] = {}
        for p in ch_posts:
            pid_s = str(p.get("post_id"))
            ch_stat_key = resolve_composio_key(channels_cfg.get(ck))
            st = fetch_post_engagement_stats("" if dry_run else ch_stat_key, p)
            stats_by_pid[pid_s] = st
            scored.append((st["score"], pid_s))
        scored.sort(key=lambda x: x[0], reverse=True)
        top_ids = {pid for sc, pid in scored[:top_k] if sc >= min_top_score}

        # Process oldest-in-window first
        window_posts = []
        for p in ch_posts:
            dt = parse_iso_dt(p.get("posted_at"))
            if not dt:
                continue
            age_h = (now_utc - dt).total_seconds() / 3600.0
            if min_age_hours <= age_h <= max_age_hours:
                window_posts.append((age_h, p))
        window_posts.sort(key=lambda x: x[0], reverse=True)

        for age_h, p in window_posts:
            summary["checked"] += 1
            pid = str(p.get("post_id"))
            if pid in already_c2_ids:
                summary["skipped"]["already_c2"] = summary["skipped"].get("already_c2", 0) + 1
                continue
            if daily_counts.get(ck, 0) >= cap:
                summary["skipped"]["daily_cap"] = summary["skipped"].get("daily_cap", 0) + 1
                break
            if is_channel_in_nolink_warmup(ck, p, channels_cfg, now_utc):
                summary["skipped"]["warmup_no_link"] = summary["skipped"].get("warmup_no_link", 0) + 1
                continue

            st = stats_by_pid.get(pid, {"views": 0, "real_engagement": 0})
            if st["views"] < min_views or st["real_engagement"] < min_real_engagement:
                summary["skipped"]["below_engagement_floor"] = summary["skipped"].get("below_engagement_floor", 0) + 1
                continue

            emg = is_emergency_post(p)
            is_top = pid in top_ids
            if not (emg or is_top):
                summary["skipped"]["not_qualified"] = summary["skipped"].get("not_qualified", 0) + 1
                continue

            summary["qualified"] += 1
            reason = "emergency_topic" if emg else "top_engagement"
            state_code = detect_us_state(f"{p.get('title', '')} {p.get('hook', '')}")
            ep_slug = str(p.get("episode") or p.get("episode_id") or p.get("slug") or p.get("post_id") or "").strip()
            vid, msg = pick_copy_variant(ck, emg, last_variant_by_channel, state_code=state_code, episode_slug=ep_slug)
            page_id = str(p.get("page_id") or "")
            if not dry_run:
                ch_comp_key = resolve_composio_key(channels_cfg.get(ck))
                if ch_comp_key:
                    live_pid = resolve_live_page_id(ch_comp_key, channels_cfg.get(ck) or {})
                    if live_pid:
                        page_id = live_pid
            else:
                ch_comp_key = ""

            if dry_run:
                print(f"[DRY-RUN] [{ck.upper()}] post={pid} age={age_h:.1f}h reason={reason} variant={vid} -> {msg}")
                ok = True
                target_used = str(p.get("composite_id") or pid)
            else:
                if not ch_comp_key or not page_id:
                    print(f"[SKIP] [{ck.upper()}] missing comp_key or page_id for {pid}")
                    continue
                if summary["posted"] > 0:
                    time.sleep(random.randint(15, 45))
                ok, target_used = post_comment_with_fallback(ch_comp_key, page_id, p, msg)
                print(f"[{'OK' if ok else 'FAIL'}] [{ck.upper()}] post={pid} target={target_used} reason={reason} variant={vid}")

            if ok:
                daily_counts[ck] = daily_counts.get(ck, 0) + 1
                already_c2_ids.add(pid)
                last_variant_by_channel[ck] = vid
                summary["posted"] += 1
                rec = {
                    "channel": ck,
                    "page_id": page_id,
                    "post_id": pid,
                    "composite_id": str(p.get("composite_id") or ""),
                    "title": str(p.get("title") or "")[:180],
                    "reason": reason,
                    "variant_id": vid,
                    "message": msg,
                    "posted_c2_at": now_utc.isoformat(),
                }
                summary["actions"].append(rec)
                if not dry_run:
                    posted_log.append(rec)

    if not dry_run:
        cutoff = now_utc - timedelta(days=90)
        pruned = [
            r for r in posted_log
            if (parse_iso_dt(r.get("posted_c2_at")) or now_utc) >= cutoff
        ][-1000:]
        log_path.write_text(
            json.dumps({"schema_version": 1, "posted": pruned}, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )

    return summary


def main():
    ap = argparse.ArgumentParser(description="Selective 6-12h Follow-up Comment #2 for MWN Facebook pages")
    ap.add_argument("--dry-run", action="store_true", help="Evaluate eligibility without posting or writing log")
    ap.add_argument("--min-age-hours", type=float, default=6.0)
    ap.add_argument("--max-age-hours", type=float, default=12.0)
    ap.add_argument("--max-per-page-day", type=int, default=2, help="Hard-clamped to 1..2")
    ap.add_argument("--top-k", type=int, default=2, help="Top N engagement posts of the day per page")
    ap.add_argument("--min-top-score", type=int, default=MIN_TOP_ENGAGEMENT_SCORE, help="Minimum engagement score for non-emergency top-K posts")
    ap.add_argument("--min-views", type=int, default=MIN_C2_VIEWS, help="Minimum views required for any C2 post (including emergency)")
    ap.add_argument("--min-real-engagement", type=int, default=MIN_C2_REAL_ENGAGEMENT, help="Minimum real likes+comments+shares required for any C2 post")
    ap.add_argument("--channels", default="all", help="Comma-separated channel keys or 'all'")
    ap.add_argument("--now-iso", default="", help="Override current UTC ISO timestamp for testing")
    args = ap.parse_args()

    if is_fb_disabled():
        print("[FOLLOWUP-C2] Facebook commenting is disabled (fb_disabled=true in ops_rules.json) — exiting cleanly.")
        return

    channels_cfg = json.loads(Path("channels.json").read_text(encoding="utf-8")) if Path("channels.json").exists() else {}
    selected = None if args.channels.strip().lower() == "all" else {c.strip().lower() for c in args.channels.split(",") if c.strip()}
    now_utc = parse_iso_dt(args.now_iso) if args.now_iso else datetime.now(timezone.utc)
    comp_key = os.environ.get("COMPOSIO_API_KEY", "").strip()

    res = run_followup_c2(
        data_dir=Path("data"),
        channels_cfg=channels_cfg,
        comp_key=comp_key,
        dry_run=args.dry_run,
        min_age_hours=args.min_age_hours,
        max_age_hours=args.max_age_hours,
        max_per_page_day=args.max_per_page_day,
        top_k=args.top_k,
        min_top_score=args.min_top_score,
        min_views=args.min_views,
        min_real_engagement=args.min_real_engagement,
        selected_channels=selected,
        now_utc=now_utc,
    )
    print(f"[FOLLOWUP-C2 SUMMARY] checked={res['checked']} qualified={res['qualified']} posted={res['posted']} skipped={res['skipped']}")


if __name__ == "__main__":
    main()
