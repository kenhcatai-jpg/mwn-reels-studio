#!/usr/bin/env python3
"""Safe loader for data/ops_rules.json with built-in fallback defaults."""
import copy
import json
from datetime import datetime, timezone
from pathlib import Path

DEFAULT_OPS_RULES: dict = {
    "schema_version": "1.0.0",
    "updated_at": "2026-12-12",
    "brand_hygiene": {
        "flagship_channel": "mwn",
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
        "readiness_allowed_channels": ["mwn", "sd", "sr", "hg"],
    },
    "seo_rules": {
        "internal_links_per_article": 2,
    },
    "facebook_reels_policy": {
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
            "default_daily_cap": 2,
            "scaled_daily_cap": 3,
            "scale_min_avg_views_per_short": 300,
            "window_hours": 24,
            "timezone": "UTC",
            "metrics_path": "data/youtube_metrics.json",
            "metrics_channel_key": "folded_world",
        }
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


def get_paused_account_groups(rules: dict | None = None, today_iso: str | None = None) -> set[str]:
    """Return lowercase account_group names currently paused in ops_rules.json."""
    cfg_rules = rules if isinstance(rules, dict) else load_ops_rules()
    today = today_iso or datetime.now(timezone.utc).strftime("%Y-%m-%d")
    clusters = cfg_rules.get("clusters") or {}
    paused: set[str] = set()
    if not isinstance(clusters, dict):
        return paused
    for grp, cfg in clusters.items():
        if not isinstance(cfg, dict):
            continue
        if str(cfg.get("status") or "").strip().lower() != "paused":
            continue
        until = str(cfg.get("paused_until") or "").strip()
        if not until or today <= until:
            paused.add(str(grp).strip().lower())
    return paused


def get_fw_youtube_shorts_pacing(rules: dict | None = None) -> dict:
    """Return pacing config for Folded World (@FoldedWorldv1) YouTube Shorts."""
    cfg_rules = rules if isinstance(rules, dict) else load_ops_rules()
    yt_policy = cfg_rules.get("youtube_shorts_policy") or {}
    fw = yt_policy.get("folded_world") if isinstance(yt_policy, dict) else {}
    return dict(fw) if isinstance(fw, dict) else {}


def get_comment_paused_account_groups(rules: dict | None = None, today_iso: str | None = None) -> set[str]:
    """Return lowercase account_group names paused for comments (full pause or comments_paused)."""
    cfg_rules = rules if isinstance(rules, dict) else load_ops_rules()
    today = today_iso or datetime.now(timezone.utc).strftime("%Y-%m-%d")
    paused = get_paused_account_groups(rules=cfg_rules, today_iso=today)
    clusters = cfg_rules.get("clusters") or {}
    if not isinstance(clusters, dict):
        return paused
    for grp, cfg in clusters.items():
        if not isinstance(cfg, dict):
            continue
        if cfg.get("comments_paused") is not True:
            continue
        until = str(cfg.get("comments_paused_until") or "").strip()
        if not until or today <= until:
            paused.add(str(grp).strip().lower())
    return paused


def get_fw_youtube_shorts_pacing(rules: dict | None = None) -> dict:
    """Return pacing config for Folded World (@FoldedWorldv1) YouTube Shorts."""
    cfg_rules = rules if isinstance(rules, dict) else load_ops_rules()
    yt_policy = cfg_rules.get("youtube_shorts_policy") or {}
    fw = yt_policy.get("folded_world") if isinstance(yt_policy, dict) else {}
    return dict(fw) if isinstance(fw, dict) else {}
