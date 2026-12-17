#!/usr/bin/env python3
"""Safe loader for data/ops_rules.json with built-in fallback defaults."""
import argparse
import copy
import itertools
import json
import os
import random
from datetime import datetime, timedelta, timezone
from pathlib import Path

VN_TZ = timezone(timedelta(hours=7))

DEFAULT_OPS_RULES: dict = {
    "schema_version": "1.0.0",
    "updated_at": "2026-12-12",
    "brand_hygiene": {
        "flagship_channel": "mwnd",
        "flagship_channels": ["mwnd"],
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
        "readiness_allowed_channels": ["mwnd"],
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
    """Return lowercase account_group names currently paused or retired in ops_rules.json (VN date by default)."""
    cfg_rules = rules if isinstance(rules, dict) else load_ops_rules()
    today = today_iso or datetime.now(VN_TZ).strftime("%Y-%m-%d")
    clusters = cfg_rules.get("clusters") or {}
    paused: set[str] = set()
    if not isinstance(clusters, dict):
        return paused
    for grp, cfg in clusters.items():
        if not isinstance(cfg, dict):
            continue
        status = str(cfg.get("status") or "").strip().lower()
        if status == "retired":
            paused.add(str(grp).strip().lower())
            continue
        if status != "paused":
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
    today = today_iso or datetime.now(VN_TZ).strftime("%Y-%m-%d")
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


def is_sd_photo_paused(rules: dict | None = None, today_iso: str | None = None) -> bool:
    """Return True if Stateside Dispatch photo pipeline should stay paused (acc1 paused or within sd_photo_paused_until)."""
    cfg_rules = rules if isinstance(rules, dict) else load_ops_rules()
    today = today_iso or datetime.now(VN_TZ).strftime("%Y-%m-%d")
    if "acc1" in get_paused_account_groups(rules=cfg_rules, today_iso=today):
        return True
    acc1_cfg = (cfg_rules.get("clusters") or {}).get("acc1") or {}
    if not isinstance(acc1_cfg, dict):
        return False
    sd_until = str(acc1_cfg.get("sd_photo_paused_until") or "").strip()
    if sd_until and today <= sd_until:
        return True
    return False


def resolve_vn_slot_index(now_utc: datetime, allowed_hours: list[int]) -> int:
    """Return the index in allowed_hours closest (circular 24h) to the current VN hour."""
    if not allowed_hours:
        return 0
    if now_utc.tzinfo is None:
        now_utc = now_utc.replace(tzinfo=timezone.utc)
    now_vn = now_utc.astimezone(VN_TZ)
    hour_f = now_vn.hour + now_vn.minute / 60.0
    best_idx = 0
    best_dist = 999.0
    for idx, h in enumerate(allowed_hours):
        diff = abs(hour_f - float(h))
        dist = min(diff, 24.0 - diff)
        if dist < best_dist:
            best_dist = dist
            best_idx = idx
    return best_idx


def _raw_daily_random_slots(
    day_str: str,
    sorted_chs: list[str],
    n_slots: int,
    k: int,
    group_key: str,
    salt: str = "",
) -> dict[str, list[int]]:
    rng = random.Random(f"mwn-slot-plan:{group_key}:{day_str}:k{k}{salt}")
    if k == 1 and len(sorted_chs) <= n_slots:
        perm = list(range(n_slots))
        rng.shuffle(perm)
        return {ck: [perm[i]] for i, ck in enumerate(sorted_chs)}

    if k == 2 and len(sorted_chs) == n_slots and n_slots <= 6:
        perm1 = list(range(n_slots))
        rng.shuffle(perm1)
        if n_slots == 4:
            # Restrict to 4-cycle derangements so all 4 pages get 4 distinct unordered slot pairs
            candidates = [
                p for p in itertools.permutations(range(n_slots))
                if all(p[i] != perm1[i] for i in range(n_slots))
                and len({frozenset((perm1[i], p[i])) for i in range(n_slots)}) == n_slots
            ]
        else:
            candidates = [
                p for p in itertools.permutations(range(n_slots))
                if all(p[i] != perm1[i] for i in range(n_slots))
            ]
        perm2 = rng.choice(candidates)
        return {ck: sorted([perm1[i], perm2[i]]) for i, ck in enumerate(sorted_chs)}

    return {ck: sorted(rng.sample(range(n_slots), k)) for ck in sorted_chs}


def compute_daily_random_slots(
    today_vn: str,
    channels: list[str],
    allowed_hours: list[int],
    max_daily_posts: int,
    group_key: str = "acc1",
) -> dict[str, list[int]]:
    """Deterministically assign random slot indices per channel for a given VN date."""
    sorted_chs = sorted({str(c).strip().lower() for c in channels if str(c).strip()})
    n_slots = len(allowed_hours)
    k = max(0, min(int(max_daily_posts), n_slots))
    if n_slots == 0 or k == 0:
        return {ck: [] for ck in sorted_chs}
    if k >= n_slots:
        return {ck: list(range(n_slots)) for ck in sorted_chs}

    plan = _raw_daily_random_slots(today_vn, sorted_chs, n_slots, k, group_key)
    try:
        prev_day = (datetime.strptime(today_vn, "%Y-%m-%d").date() - timedelta(days=1)).isoformat()
        prev_plan = _raw_daily_random_slots(prev_day, sorted_chs, n_slots, k, group_key)
        if plan == prev_plan and n_slots >= 2:
            for attempt in range(1, 6):
                alt = _raw_daily_random_slots(today_vn, sorted_chs, n_slots, k, group_key, salt=f":alt{attempt}")
                if alt != prev_plan:
                    return alt
    except Exception:
        pass
    return plan


def should_run_in_current_slot(
    ck: str,
    today_vn: str,
    now_utc: datetime,
    cluster_channels: list[str],
    allowed_hours: list[int],
    max_daily_posts: int,
    posted_today: int,
    group_key: str = "acc1",
) -> tuple[bool, dict]:
    """Check if channel ck should post in the current VN slot (with catch-up on final slots)."""
    slot_idx = resolve_vn_slot_index(now_utc, allowed_hours)
    plan = compute_daily_random_slots(
        today_vn, cluster_channels, allowed_hours, max_daily_posts, group_key=group_key
    )
    assigned = plan.get(ck.strip().lower(), [])
    needed = max(0, int(max_daily_posts) - int(posted_today))
    remaining_slots = max(1, len(allowed_hours) - slot_idx)
    if needed <= 0:
        return (False, {"reason": "daily_quota_reached", "slot_idx": slot_idx, "assigned": assigned})
    if slot_idx in assigned:
        return (True, {"reason": "assigned_slot", "slot_idx": slot_idx, "assigned": assigned})
    if remaining_slots <= needed:
        return (True, {"reason": "catchup_slot", "slot_idx": slot_idx, "assigned": assigned})
    return (False, {"reason": "not_assigned_slot", "slot_idx": slot_idx, "assigned": assigned})


def _run_gate_cli() -> int:
    parser = argparse.ArgumentParser(description="Check ops_rules.json pause gates for CI workflows.")
    parser.add_argument("--gate", choices=["acc1", "sd_photo"], required=True)
    parser.add_argument("--date", default="", help="Override VN date YYYY-MM-DD")
    parser.add_argument("--github-output", default="", help="Path to GITHUB_OUTPUT file")
    args = parser.parse_args()

    rules = load_ops_rules()
    today_vn = args.date.strip() or datetime.now(VN_TZ).strftime("%Y-%m-%d")
    force_acc1 = os.environ.get("FORCE_ACC1", "").strip().lower() in ("1", "true", "yes")
    acc1_cfg = (rules.get("clusters") or {}).get("acc1") or {}
    paused_until = str(acc1_cfg.get("paused_until") or "").strip()
    sd_until = str(acc1_cfg.get("sd_photo_paused_until") or "").strip()

    if force_acc1:
        should_run = True
        reason = "FORCE_ACC1=true override"
    elif args.gate == "acc1":
        paused = "acc1" in get_paused_account_groups(rules=rules, today_iso=today_vn)
        should_run = not paused
        reason = f"acc1 paused_until={paused_until or 'indefinite'}" if paused else f"acc1 auto-reopened (paused_until={paused_until})"
    else:
        paused = is_sd_photo_paused(rules=rules, today_iso=today_vn)
        should_run = not paused
        reason = f"sd_photo paused (paused_until={paused_until}, sd_photo_paused_until={sd_until})" if paused else f"sd_photo active (sd_photo_paused_until={sd_until})"

    val = "true" if should_run else "false"
    print(f"[OPS_GATE] gate={args.gate} vn_date={today_vn} should_run={val} ({reason})")
    out_path = args.github_output.strip() or os.environ.get("GITHUB_OUTPUT", "").strip()
    if out_path:
        with open(out_path, "a", encoding="utf-8") as fh:
            fh.write(f"should_run={val}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(_run_gate_cli())
