#!/usr/bin/env python3
"""Safe loader for data/ops_rules.json with built-in fallback defaults."""
import copy
import json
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
        "readiness_allowed_channels": ["mwn", "usfd", "agw", "sd", "sr"],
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
            "Calm, concise human editor/creator (1-2 sentences max, <=200 chars), "
            "zero links unless explicitly requested on Instagram bio-link flow, "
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
