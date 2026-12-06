#!/usr/bin/env python3
"""
3-Day Self-Optimizing Top-3 Reels Analyzer.
Pulls retention & engagement metrics from Composio MCP / Meta Graph API v26.0
for Reels published within the 18h-7d evaluation window, scores them by
watch_ratio & 3s retention, updates data/winning_strategy.json (global + by_channel),
and writes reports/top3_latest.md.
"""
import argparse, json, math, os, urllib.request
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path

UA = "Mozilla/5.0 (compatible; Google-Agent; +https://developers.google.com/crawling/docs/crawlers-fetchers/google-agent)"
COMP_URL = "https://connect.composio.dev/mcp"

VALID_VARS = {"breaking_explainer", "timeline_chronicle", "versus_conflict", "stat_flash", "daily_60s_brief"}
VALID_PACINGS = {"fast_flash", "standard_news", "deep_teaser"}
VALID_OUTROS = {
    "debate_cliffhanger",
    "missing_detail",
    "first_comment_pointer",
    "household_impact",
    "short_punchy_stop",
    "insider_follow_up",
}


def _post_mcp(comp_key: str, name: str, arguments: dict) -> dict:
    payload = json.dumps({
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": name, "arguments": arguments},
    }).encode("utf-8")
    req = urllib.request.Request(COMP_URL, data=payload, method="POST", headers={
        "x-consumer-api-key": comp_key,
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
        "User-Agent": UA,
    })
    with urllib.request.urlopen(req, timeout=30) as r:
        raw = r.read().decode("utf-8", errors="ignore")
    for line in raw.splitlines():
        if line.startswith("data: "):
            return json.loads(line[6:])
    return {}


def mcp_exec(comp_key: str, tool_slug: str, arguments: dict) -> dict:
    return _post_mcp(comp_key, "COMPOSIO_MULTI_EXECUTE_TOOL", {
        "tools": [{"tool_slug": tool_slug, "arguments": arguments}]
    })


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


def get_page_token(comp_key: str, page_id: str, cache: dict) -> str:
    if not page_id or not comp_key:
        return ""
    if page_id in cache:
        return cache[page_id]
    tok = ""
    try:
        res = mcp_proxy_get(comp_key, f"/{page_id}", {"fields": "access_token"})
        inner = _unwrap_proxy_data(res)
        if isinstance(inner, dict):
            tok = str(inner.get("access_token") or "")
    except Exception:
        pass
    cache[page_id] = tok
    return tok


def _extract_insights_map(res: dict) -> dict:
    inner = _unwrap_proxy_data(res)
    arr = inner.get("data", []) if isinstance(inner, dict) else []
    out = {}
    if isinstance(arr, list):
        for item in arr:
            name = item.get("name")
            vals = item.get("values") or []
            if name and vals:
                out[name] = vals[-1].get("value")
    return out


def fetch_reel_metrics(comp_key: str, p: dict, page_tok_cache: dict) -> dict:
    comp_id = str(p.get("composite_id") or "").strip()
    post_id = str(p.get("post_id") or "").strip()
    page_id = str(p.get("page_id") or "").strip()
    duration_sec = float(p.get("duration_sec") or 0.0)

    metrics = {
        "views": 0,
        "unique_views": 0,
        "initial_plays": 0,
        "replays": 0,
        "views_3s": 0,
        "views_15s": 0,
        "avg_watch_ms": 0,
        "total_watch_ms": 0,
        "clicks": 0,
        "likes": 0,
        "comments": 0,
        "duration_sec": duration_sec,
    }
    if not comp_key or (not comp_id and not post_id):
        return metrics

    page_tok = get_page_token(comp_key, page_id, page_tok_cache)

    # 1. Post-level insights on composite_id
    if comp_id and page_tok:
        try:
            r_post = mcp_proxy_get(comp_key, f"/{comp_id}/insights", {
                "metric": "post_media_view,post_total_media_view_unique,post_video_views,post_video_views_15s,post_video_avg_time_watched,post_video_view_time,post_clicks,post_reactions_by_type_total",
                "period": "lifetime",
                "access_token": page_tok,
            })
            pmap = _extract_insights_map(r_post)
            metrics["views"] = int(pmap.get("post_media_view") or 0)
            metrics["unique_views"] = int(pmap.get("post_total_media_view_unique") or 0)
            metrics["views_3s"] = int(pmap.get("post_video_views") or 0)
            metrics["views_15s"] = int(pmap.get("post_video_views_15s") or 0)
            metrics["avg_watch_ms"] = int(pmap.get("post_video_avg_time_watched") or 0)
            metrics["total_watch_ms"] = int(pmap.get("post_video_view_time") or 0)
            metrics["clicks"] = int(pmap.get("post_clicks") or 0)
            reacts = pmap.get("post_reactions_by_type_total")
            if isinstance(reacts, dict):
                metrics["likes"] = sum(int(v or 0) for v in reacts.values())
        except Exception:
            pass

    # 2. Video-level Reels insights on post_id (works even without composite_id)
    if post_id and page_tok:
        try:
            r_vid = mcp_proxy_get(comp_key, f"/{post_id}/video_insights", {
                "metric": "fb_reels_total_plays,blue_reels_play_count,fb_reels_replay_count,post_video_avg_time_watched,post_video_view_time",
                "access_token": page_tok,
            })
            vmap = _extract_insights_map(r_vid)
            if not metrics["views"]:
                metrics["views"] = int(vmap.get("fb_reels_total_plays") or 0)
            metrics["initial_plays"] = int(vmap.get("blue_reels_play_count") or 0)
            metrics["replays"] = int(vmap.get("fb_reels_replay_count") or 0)
            if not metrics["avg_watch_ms"]:
                metrics["avg_watch_ms"] = int(vmap.get("post_video_avg_time_watched") or 0)
            if not metrics["total_watch_ms"]:
                metrics["total_watch_ms"] = int(vmap.get("post_video_view_time") or 0)
        except Exception:
            pass

    # 3. Fallback to FACEBOOK_GET_POST_INSIGHTS if proxy returned no views
    pid_fb = comp_id or post_id
    if not metrics["views"] and pid_fb:
        try:
            rv = mcp_exec(comp_key, "FACEBOOK_GET_POST_INSIGHTS", {
                "post_id": pid_fb,
                "metrics": "post_media_view,post_total_media_view_unique",
                "period": "lifetime",
            })
            dv = json.loads(rv["result"]["content"][0]["text"])
            for it in dv["data"]["results"][0]["response"]["data"].get("data", []):
                if it.get("name") == "post_media_view" and it.get("values"):
                    metrics["views"] = int(it["values"][-1].get("value", 0) or 0)
                elif it.get("name") == "post_total_media_view_unique" and it.get("values"):
                    metrics["unique_views"] = int(it["values"][-1].get("value", 0) or 0)
        except Exception:
            pass

    # 4. Video length fallback if duration_sec not logged in posted_reels.json
    if metrics["duration_sec"] <= 0 and post_id and page_tok:
        try:
            rl = mcp_proxy_get(comp_key, f"/{post_id}", {"fields": "length", "access_token": page_tok})
            inner_l = _unwrap_proxy_data(rl)
            if isinstance(inner_l, dict) and inner_l.get("length"):
                metrics["duration_sec"] = round(float(inner_l["length"]), 2)
        except Exception:
            pass

    # 5. Fallback reactions if post_reactions_by_type_total was empty
    if not metrics["likes"] and pid_fb:
        try:
            r1 = mcp_exec(comp_key, "FACEBOOK_GET_POST_REACTIONS", {"post_id": pid_fb})
            d1 = json.loads(r1["result"]["content"][0]["text"])
            metrics["likes"] = len(d1["data"]["results"][0]["response"]["data"].get("data", []))
        except Exception:
            pass

    # 6. Comments (excluding page's own first comment)
    if pid_fb:
        try:
            r2 = mcp_exec(comp_key, "FACEBOOK_GET_COMMENTS", {"object_id": pid_fb})
            d2 = json.loads(r2["result"]["content"][0]["text"])
            clist = d2["data"]["results"][0]["response"]["data"].get("data", [])
            metrics["comments"] = len([c for c in clist if str((c.get("from") or {}).get("id", "")) != page_id])
        except Exception:
            pass

    if not metrics["initial_plays"]:
        metrics["initial_plays"] = metrics["views"]

    return metrics


def compute_scores(m: dict) -> dict:
    views = m["views"]
    initial_plays = m["initial_plays"] or views
    avg_watch_s = round(m["avg_watch_ms"] / 1000.0, 2) if m["avg_watch_ms"] > 0 else 0.0
    duration_sec = m["duration_sec"]
    retention_3s = round(min(1.0, m["views_3s"] / initial_plays), 4) if (m["views_3s"] > 0 and initial_plays > 0) else 0.0
    watch_ratio = round(min(1.5, avg_watch_s / duration_sec), 4) if (avg_watch_s > 0 and duration_sec > 0) else 0.0
    replay_rate = round(m["replays"] / initial_plays, 4) if (m["replays"] > 0 and initial_plays > 0) else 0.0
    engagement_rate = (m["likes"] * 2 + m["comments"] * 6 + m["clicks"] * 3) / max(views, 1)

    if avg_watch_s > 0 or m["views_3s"] > 0:
        quality = (
            (watch_ratio * 50.0)
            + (retention_3s * 35.0)
            + (min(replay_rate, 0.5) * 20.0)
            + (min(engagement_rate, 0.25) * 60.0)
        )
        vol_mult = 0.35 + 0.65 * min(1.0, math.log1p(views) / 5.5)
        score = round(quality * vol_mult + views * 0.04 + m["likes"] * 2.0 + m["comments"] * 6.0, 2)
    else:
        score = round(views * 0.1 + m["likes"] * 2.0 + m["comments"] * 6.0, 2)

    return {
        "avg_watch_s": avg_watch_s,
        "retention_3s": retention_3s,
        "watch_ratio": watch_ratio,
        "replay_rate": replay_rate,
        "score": score,
    }


def pick_winner(items: list[dict], field: str, valid_set: set, default_val: str) -> str:
    weighted: dict[str, float] = defaultdict(float)
    counts: Counter = Counter()
    for it in items:
        val = it.get(field)
        if val in valid_set:
            weighted[val] += float(it.get("score") or 0.0)
            counts[val] += 1
    if not weighted:
        return default_val
    return max(weighted.keys(), key=lambda k: (weighted[k], counts[k]))


def summarize_group(items: list[dict], valid_caps: set, valid_coms: set, defaults: dict) -> dict:
    ranked = sorted(items, key=lambda x: x["score"], reverse=True)
    top_n = ranked[:max(3, min(5, len(ranked)))]

    cap_winner = pick_winner(top_n, "caption_style", valid_caps, defaults["caption_style"])
    com_winner = pick_winner(top_n, "comment_style", valid_coms, defaults["comment_style"])
    var_winner = pick_winner(top_n, "variant", VALID_VARS, defaults["variant"])
    pacing_winner = pick_winner(top_n, "pacing", VALID_PACINGS, defaults["pacing"])
    outro_winner = pick_winner(top_n, "outro_style", VALID_OUTROS, defaults["outro_style"])

    cat_scores: dict[str, list[float]] = defaultdict(list)
    for it in items:
        cat = (it.get("category") or "").strip()
        if cat:
            cat_scores[cat].append(float(it.get("score") or 0.0))
    top_categories = [
        c for c, _ in sorted(cat_scores.items(), key=lambda kv: sum(kv[1]) / len(kv[1]), reverse=True)[:2]
    ]

    top_hooks = []
    for it in ranked:
        hk = (it.get("hook_narration") or it.get("hook") or it.get("title") or "").strip()
        if hk and hk not in top_hooks:
            top_hooks.append(hk)
        if len(top_hooks) >= 3:
            break

    avoid_hooks = []
    if len(ranked) >= 4:
        for it in reversed(ranked):
            hk = (it.get("hook_narration") or it.get("hook") or it.get("title") or "").strip()
            if hk and hk not in top_hooks and hk not in avoid_hooks:
                avoid_hooks.append(hk)
            if len(avoid_hooks) >= 2:
                break

    top3_compact = [
        {
            "channel": t.get("channel"),
            "title": t.get("title"),
            "views": t["views"],
            "views_3s": t["views_3s"],
            "retention_3s": t["retention_3s"],
            "avg_watch_s": t["avg_watch_s"],
            "duration_sec": t["duration_sec"],
            "watch_ratio": t["watch_ratio"],
            "likes": t["likes"],
            "comments": t["comments"],
            "score": t["score"],
            "variant": t.get("variant", "breaking_explainer"),
            "pacing": t.get("pacing", ""),
            "outro_style": t.get("outro_style", ""),
            "caption_style": t.get("caption_style", ""),
            "comment_style": t.get("comment_style", ""),
            "category": t.get("category", ""),
            "hook": t.get("hook", ""),
            "hook_narration": t.get("hook_narration", ""),
        }
        for t in ranked[:3]
    ]

    return {
        "sample_size": len(items),
        "top_caption_style": cap_winner,
        "top_comment_style": com_winner,
        "top_variant": var_winner,
        "top_pacing": pacing_winner,
        "top_outro_style": outro_winner,
        "top_categories": top_categories,
        "top_hook_narrations": top_hooks,
        "avoid_hook_narrations": avoid_hooks,
        "top3": top3_compact,
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--no-write", action="store_true")
    args = ap.parse_args()

    posted_path = Path("data/posted_reels.json")
    posted = json.loads(posted_path.read_text(encoding="utf-8")) if posted_path.exists() else []
    active_channels = set(json.loads(Path("channels.json").read_text(encoding="utf-8")).keys()) if Path("channels.json").exists() else set()
    comp_key = os.environ.get("COMPOSIO_API_KEY", "").strip()

    if not posted:
        print("No posted Reels logged yet in data/posted_reels.json — waiting for first 3 days of posts.")
        return

    now_ts = datetime.now(timezone.utc).timestamp()
    candidates = []
    fallback_candidates = []
    for p in posted[-150:]:
        ck = p.get("channel")
        if active_channels and ck not in active_channels:
            continue
        pa = p.get("posted_at") or ""
        try:
            age_h = (now_ts - datetime.fromisoformat(pa.replace("Z", "+00:00")).timestamp()) / 3600.0
        except Exception:
            continue
        if 18.0 <= age_h <= 168.0:
            candidates.append((p, age_h))
        elif 6.0 <= age_h <= 168.0:
            fallback_candidates.append((p, age_h))

    # Per-channel graceful fallback if a channel has 0 reels in [18h, 168h]
    present_chs = {p.get("channel") for p, _ in candidates}
    window_note = "18h-7d"
    for p, age_h in fallback_candidates:
        if p.get("channel") not in present_chs:
            candidates.append((p, age_h))
            window_note = "18h-7d (with 6h-18h fallback for newer channels)"

    if not candidates:
        print("No active-channel posted Reels in the 6h-7d evaluation window.")
        return

    page_tok_cache: dict[str, str] = {}
    scored = []
    for p, age_h in candidates:
        if args.dry_run:
            m = {
                "views": 0, "unique_views": 0, "initial_plays": 0, "replays": 0,
                "views_3s": 0, "views_15s": 0, "avg_watch_ms": 0, "total_watch_ms": 0,
                "clicks": 0, "likes": 0, "comments": 0,
                "duration_sec": float(p.get("duration_sec") or 0.0),
            }
        else:
            m = fetch_reel_metrics(comp_key, p, page_tok_cache)
        sc = compute_scores(m)
        scored.append({**p, **m, **sc, "age_hours": round(age_h, 1)})

    strat_path = Path("data/winning_strategy.json")
    strat = json.loads(strat_path.read_text(encoding="utf-8"))
    valid_caps = set((strat.get("caption_styles") or {}).keys())
    valid_coms = set((strat.get("comment_styles") or {}).keys())
    defaults = {
        "caption_style": strat.get("top_caption_style") if strat.get("top_caption_style") in valid_caps else next(iter(valid_caps), "question_hook"),
        "comment_style": strat.get("top_comment_style") if strat.get("top_comment_style") in valid_coms else next(iter(valid_coms), "link_plus_question"),
        "variant": strat.get("top_variant") if strat.get("top_variant") in VALID_VARS else "breaking_explainer",
        "pacing": strat.get("top_pacing") if strat.get("top_pacing") in VALID_PACINGS else "standard_news",
        "outro_style": strat.get("top_outro_style") if strat.get("top_outro_style") in VALID_OUTROS else "debate_cliffhanger",
    }

    global_summary = summarize_group(scored, valid_caps, valid_coms, defaults)
    by_channel = {}
    for ck in sorted({x["channel"] for x in scored}):
        ch_items = [x for x in scored if x["channel"] == ck]
        by_channel[ck] = summarize_group(ch_items, valid_caps, valid_coms, defaults)

    strat["updated_at"] = datetime.now(timezone.utc).isoformat()
    strat["window_hours"] = [18, 168]
    strat["top_caption_style"] = global_summary["top_caption_style"]
    strat["top_comment_style"] = global_summary["top_comment_style"]
    strat["top_variant"] = global_summary["top_variant"]
    strat["top_pacing"] = global_summary["top_pacing"]
    strat["top_outro_style"] = global_summary["top_outro_style"]
    strat["top_categories"] = global_summary["top_categories"]
    strat["top_hooks"] = global_summary["top_hook_narrations"]
    strat["top_hook_narrations"] = global_summary["top_hook_narrations"]
    strat["avoid_hook_narrations"] = global_summary["avoid_hook_narrations"]
    strat["top3"] = global_summary["top3"]
    strat["global"] = global_summary
    strat["by_channel"] = by_channel

    if not args.dry_run and not args.no_write:
        strat_path.write_text(json.dumps(strat, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    lines = [
        f"# Top 3 Reels Optimization Report ({datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')})",
        "",
        f"- **Evaluation Window:** `{window_note}` | **Reels Analyzed:** `{len(scored)}`",
        f"- **Global Winning Caption Style:** `{global_summary['top_caption_style']}`",
        f"- **Global Winning First-Comment Style:** `{global_summary['top_comment_style']}`",
        f"- **Global Winning Variant / Pacing / Outro:** `{global_summary['top_variant']}` / `{global_summary['top_pacing']}` / `{global_summary['top_outro_style']}`",
        "",
        "## Global Top 3 Performing Reels",
        "",
        "| # | Channel | Title | Views | 3s Ret | Avg Watch | Watch% | Likes | Comments | Score |",
        "|---|---|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for i, t in enumerate(global_summary["top3"], 1):
        ret_pct = f"{t['retention_3s'] * 100:.1f}%" if t["retention_3s"] else "-"
        watch_pct = f"{t['watch_ratio'] * 100:.1f}%" if t["watch_ratio"] else "-"
        avg_s = f"{t['avg_watch_s']:.1f}s" if t["avg_watch_s"] else "-"
        lines.append(
            f"| {i} | `{t['channel'].upper()}` | {t['title'][:60]} | {t['views']} | {ret_pct} | {avg_s} | {watch_pct} | {t['likes']} | {t['comments']} | **{t['score']}** |"
        )

    lines += ["", "## Per-Channel Strategy Breakdown", ""]
    for ck, ch_sum in by_channel.items():
        lines.append(
            f"- **`{ck.upper()}`** (n={ch_sum['sample_size']}): caption=`{ch_sum['top_caption_style']}`, "
            f"comment=`{ch_sum['top_comment_style']}`, variant=`{ch_sum['top_variant']}`, "
            f"pacing=`{ch_sum['top_pacing']}`, outro=`{ch_sum['top_outro_style']}`, "
            f"top_cats={ch_sum['top_categories']}"
        )

    if not args.dry_run and not args.no_write:
        Path("reports").mkdir(exist_ok=True)
        Path("reports/top3_latest.md").write_text("\n".join(lines) + "\n", encoding="utf-8")

    print(
        f"Top-3 analysis done (n={len(scored)}, window={window_note}). "
        f"Global -> caption={global_summary['top_caption_style']}, comment={global_summary['top_comment_style']}, "
        f"variant={global_summary['top_variant']}, channels={list(by_channel.keys())}"
    )


if __name__ == "__main__":
    main()
