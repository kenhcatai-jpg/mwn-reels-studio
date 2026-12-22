#!/usr/bin/env python3
"""Safe loader for data/ops_rules.json with built-in fallback defaults."""
import copy
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

VN_TZ = timezone(timedelta(hours=7))

DEFAULT_OPS_RULES: dict = {
    "schema_version": "1.0.0",
    "updated_at": "2026-12-12",
    "brand_hygiene": {
        "flagship_channel": "",
        "flagship_channels": [],
        "satellite_forbidden_terms": [
            "MWN",
            "Meridian World News",
            "mwnwire",
            "BREAKING",
            "NEWS FLASH",
            "LIVE ALERT",
        ],
        "allow_urls_in_reel_caption": False,
        "allow_elesurvivor_only_on_readiness": True,
        "readiness_allowed_channels": [],
    },
    "seo_rules": {
        "internal_links_per_article": 2,
    },
    "facebook_reels_policy": {
        "fb_disabled": False,
        "cross_cluster_dedup_hours": 72,
        "same_cluster_topic_dedup_hours": 24,
        "warmup_stages": {
            "full_d15_plus": {
                "min_7d_avg_reach": 100,
            }
        },
        "reach_protection": {
            "low_reach_threshold_7d": 50,
            "consecutive_low_days_trigger": 3,
            "protective_max_daily_posts": 2,
            "protective_link_comment_prob": 0.25,
            "pause_comment2_hours_on_rate_limit": 48,
        },
    },
    "youtube_shorts_policy": {
        "folded_world": {
            "channel_id": "UCNnfExCxLPsuV4cZ_C5Emog",
            "handle": "@FoldedWorldv1",
            "default_daily_cap": 1,
            "scaled_daily_cap": 3,
            "scale_min_avg_views_per_short": 300,
            "window_hours": 24,
            "timezone": "Asia/Ho_Chi_Minh",
            "ramp_start_date": "2026-12-18",
            "slots_vn": ["00:30", "06:30", "20:00"],
            "random_slot_mode": True,
            "slot_seed_salt": "fw-yt-spam-recovery-v1",
            "jitter_min_sec": 0,
            "jitter_max_sec": 1800,
            "yt_extra_jitter_min_sec": 0,
            "yt_extra_jitter_max_sec": 1800,
            "ramp_schedule": [
                {
                    "week": 1,
                    "min_day": 1,
                    "max_day": 7,
                    "max_daily_shorts": 1,
                    "min_gap_hours": 8,
                    "stage": "week1_cooldown_1_per_day",
                },
                {
                    "week": 2,
                    "min_day": 8,
                    "max_day": 14,
                    "max_daily_shorts": 2,
                    "min_gap_hours": 3,
                    "stage": "week2_ramp_2_per_day",
                },
                {
                    "week": 3,
                    "min_day": 15,
                    "max_day": 9999,
                    "max_daily_shorts": 3,
                    "min_gap_hours": 3,
                    "stage": "week3_full_3_per_day",
                },
            ],
            "metrics_path": "data/youtube_metrics.json",
            "metrics_channel_key": "folded_world",
        },
        "mwnwire": {
            "channel_id": "UC4FHLKLesqWHcQuDCQ_b9fw",
            "handle": "@mwnwire",
            "max_daily_shorts": 2,
            "timezone": "Asia/Ho_Chi_Minh",
            "slots_vn": ["08:00", "22:00"],
            "longform_uncapped": True,
        },
    },
    "cluster_expansion_gate": {
        "min_days_previous_cluster_live": 14,
        "min_7d_avg_reach_all_pages": 100,
        "min_qualifying_stories_per_niche": 40,
        "min_quota_headroom_pct": 35,
    },
    "gemini_prompt_directives": {
        "editorial_voice": (
            "Authoritative, plain-English American journalism or niche creator tone; "
            "zero AI clichés, zero filler, concrete numbers and household impact first."
        ),
        "reply_voice": (
            "Calm, natural human editor/creator (1-2 short sentences max, <=200 chars); "
            "default to direct statements or concrete observations instead of ending every reply with a question; "
            "never use robotic 'Do you think...?' formulas; "
            "zero links unless explicitly requested on Instagram bio-link flow; "
            "strictly match the channel's own brand identity."
        ),
        "article_structure": (
            "Lead with concrete U.S. impact, include state/household specifics, "
            "weave 2 contextual internal links naturally mid-body, "
            "and never fabricate statistics or quotes."
        ),
    },
}


def _deep_merge(base: dict, override: dict) -> dict:
    merged = copy.deepcopy(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(merged.get(k), dict):
            merged[k] = _deep_merge(merged[k], v)
        else:
            merged[k] = copy.deepcopy(v)
    return merged


def load_ops_rules(path: str | Path | None = None) -> dict:
    """Load ops_rules.json and deep-merge onto DEFAULT_OPS_RULES with safe fallback."""
    candidates = (
        [Path(path)]
        if path is not None
        else [
            Path("data/ops_rules.json"),
            Path(__file__).resolve().parent.parent / "data" / "ops_rules.json",
        ]
    )
    for cand in candidates:
        try:
            if cand.exists():
                data = json.loads(cand.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    return _deep_merge(DEFAULT_OPS_RULES, data)
        except Exception:
            continue
    return copy.deepcopy(DEFAULT_OPS_RULES)


def _parse_iso_datetime(val: str) -> datetime | None:
    s = str(val or "").strip()
    if not s or ("T" not in s and " " not in s and not s.endswith("Z")):
        return None
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        return None


def _is_pause_until_active(
    until_raw: str,
    today_iso: str | None = None,
    now_utc: datetime | None = None,
) -> bool:
    until = str(until_raw or "").strip()
    if not until:
        return True
    until_dt = _parse_iso_datetime(until)
    if until_dt is not None:
        if now_utc is not None:
            ref_dt = now_utc if now_utc.tzinfo else now_utc.replace(tzinfo=timezone.utc)
            return ref_dt.astimezone(timezone.utc) <= until_dt
        if today_iso:
            ref_dt = _parse_iso_datetime(today_iso)
            if ref_dt is not None:
                return ref_dt <= until_dt
            return today_iso[:10] <= until_dt.astimezone(VN_TZ).strftime("%Y-%m-%d")
        return datetime.now(timezone.utc) <= until_dt
    ref_date = (
        now_utc.astimezone(VN_TZ).strftime("%Y-%m-%d")
        if now_utc is not None
        else (today_iso[:10] if today_iso else datetime.now(VN_TZ).strftime("%Y-%m-%d"))
    )
    return ref_date <= until


def get_paused_account_groups(
    rules: dict | None = None,
    today_iso: str | None = None,
    now_utc: datetime | None = None,
) -> set[str]:
    """Return lowercase account_group names currently paused or retired in ops_rules.json (VN date / UTC timestamp)."""
    cfg_rules = rules if isinstance(rules, dict) else load_ops_rules()
    clusters = cfg_rules.get("clusters") or {}
    paused: set[str] = set()
    if not isinstance(clusters, dict):
        return paused
    for grp, cfg in clusters.items():
        if not isinstance(cfg, dict):
            continue
        status = str(cfg.get("status") or "").strip().lower()
        if status in ("retired", "disabled"):
            paused.add(str(grp).strip().lower())
            continue
        if status != "paused":
            continue
        until = str(cfg.get("paused_until") or "").strip()
        if _is_pause_until_active(until, today_iso=today_iso, now_utc=now_utc):
            paused.add(str(grp).strip().lower())
    return paused


def is_fb_disabled(
    rules: dict | None = None,
    ch_cfg: dict | None = None,
) -> bool:
    """Return True when Facebook publishing/commenting is disabled via ops_rules or channel config."""
    if isinstance(ch_cfg, dict) and ch_cfg.get("fb_disabled") is True:
        return True
    cfg_rules = rules if isinstance(rules, dict) else load_ops_rules()
    if cfg_rules.get("fb_disabled") is True:
        return True
    fb_policy = cfg_rules.get("facebook_reels_policy")
    if isinstance(fb_policy, dict) and fb_policy.get("fb_disabled") is True:
        return True
    return False


def get_fw_youtube_shorts_pacing(rules: dict | None = None) -> dict:
    """Return pacing config for Folded World (@FoldedWorldv1) YouTube Shorts."""
    cfg_rules = rules if isinstance(rules, dict) else load_ops_rules()
    yt_policy = cfg_rules.get("youtube_shorts_policy") or {}
    fw = yt_policy.get("folded_world") if isinstance(yt_policy, dict) else {}
    return dict(fw) if isinstance(fw, dict) else {}


def get_mwnwire_max_daily_shorts(rules: dict | None = None) -> int:
    """Return max daily YouTube Shorts cap for @mwnwire (default 2, clamped >= 1)."""
    cfg_rules = rules if isinstance(rules, dict) else load_ops_rules()
    yt_policy = cfg_rules.get("youtube_shorts_policy") or {}
    mwnwire = yt_policy.get("mwnwire") if isinstance(yt_policy, dict) else {}
    raw = mwnwire.get("max_daily_shorts", 2) if isinstance(mwnwire, dict) else 2
    try:
        val = int(raw)
    except (TypeError, ValueError):
        val = 2
    return max(1, val)


def get_comment_paused_account_groups(
    rules: dict | None = None,
    today_iso: str | None = None,
    now_utc: datetime | None = None,
) -> set[str]:
    """Return lowercase account_group names paused for comments (full pause or comments_paused)."""
    cfg_rules = rules if isinstance(rules, dict) else load_ops_rules()
    paused = get_paused_account_groups(rules=cfg_rules, today_iso=today_iso, now_utc=now_utc)
    clusters = cfg_rules.get("clusters") or {}
    if not isinstance(clusters, dict):
        return paused
    for grp, cfg in clusters.items():
        if not isinstance(cfg, dict):
            continue
        if cfg.get("comments_paused") is not True:
            continue
        until = str(cfg.get("comments_paused_until") or "").strip()
        if _is_pause_until_active(until, today_iso=today_iso, now_utc=now_utc):
            paused.add(str(grp).strip().lower())
    return paused


def is_channel_link_comments_paused(
    channel_key: str,
    ch_cfg: dict | None = None,
    rules: dict | None = None,
    now_utc: datetime | None = None,
) -> bool:
    """Return True if external-link comments (C1/C2) are paused for `channel_key` on the current UTC date."""
    ck = str(channel_key or "").strip().lower()
    if not ck:
        return False
    today_utc = (now_utc or datetime.now(timezone.utc)).strftime("%Y-%m-%d")

    if isinstance(ch_cfg, dict):
        ch_until = str(ch_cfg.get("link_comments_paused_until") or "").strip()
        if ch_until and today_utc <= ch_until:
            return True

    cfg_rules = rules if isinstance(rules, dict) else load_ops_rules()
    clusters = cfg_rules.get("clusters") or {}
    if isinstance(clusters, dict):
        for cfg in clusters.values():
            if not isinstance(cfg, dict):
                continue
            paused_map = cfg.get("channel_link_comments_paused_until")
            if isinstance(paused_map, dict):
                until = str(paused_map.get(ck) or "").strip()
                if until and today_utc <= until:
                    return True
    return False
