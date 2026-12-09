#!/usr/bin/env python3
"""
2-Day Self-Optimizing Top-3 Reels, First-Comment & Auto-Reply Analyzer.
Pulls retention, click, comment, and reply-thread metrics from Composio MCP / Meta Graph API v26.0
for Reels & replies published within the 18h-7d evaluation window, scores them separately,
updates data/winning_strategy.json (global + by_channel), and writes reports/top3_latest.md.
"""
import argparse, json, math, os, re, urllib.parse, urllib.request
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
VALID_COMMENT_STYLES = {"binary_debate", "stat_provoke", "personal_impact", "curiosity_gap"}
VALID_REPLY_STYLES = {"flip_question", "two_sides", "fact_nudge", "short_human"}
VALID_LAYOUT_VARIANTS = [
    "A_editorial_card",
    "B_fullbleed_kinetic",
    "C_dark_diagram",
    "D_split_nyt",
    "E_stat_flip",
]


def http_get_json(url: str) -> dict:
    try:
        req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=20) as r:
            return json.loads(r.read().decode("utf-8"))
    except Exception:
        return {}


def _parse_iso_ts(val: str) -> float:
    if not val:
        return 0.0
    try:
        return datetime.fromisoformat(val.replace("Z", "+00:00").replace("+0000", "+00:00")).timestamp()
    except Exception:
        return 0.0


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
    if not metrics["comments"] and post_id and page_tok:
        q = urllib.parse.urlencode({"fields": "id,from", "limit": "50", "access_token": page_tok})
        g_c = http_get_json(f"https://graph.facebook.com/v21.0/{post_id}/comments?{q}")
        clist = g_c.get("data", [])
        if isinstance(clist, list):
            metrics["comments"] = len([c for c in clist if str((c.get("from") or {}).get("id", "")) != page_id])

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

    comment_rate = round(m["comments"] / max(views, 1), 6)
    click_rate = round(m["clicks"] / max(views, 1), 6)
    vol_mult_c = 0.35 + 0.65 * min(1.0, math.log1p(views) / 5.5)
    comment_score = round(((comment_rate * 1000.0) * 0.60 + (click_rate * 1000.0) * 0.40) * vol_mult_c + m["comments"] * 3.0 + m["clicks"] * 1.5, 3)

    return {
        "avg_watch_s": avg_watch_s,
        "retention_3s": retention_3s,
        "watch_ratio": watch_ratio,
        "replay_rate": replay_rate,
        "comment_rate": comment_rate,
        "click_rate": click_rate,
        "comment_score": comment_score,
        "score": score,
    }


def pick_winner(items: list[dict], field: str, valid_set: set, default_val: str, score_field: str = "score") -> str:
    weighted: dict[str, float] = defaultdict(float)
    counts: Counter = Counter()
    for it in items:
        val = it.get(field)
        if val in valid_set:
            weighted[val] += float(it.get(score_field) or 0.0)
            counts[val] += 1
    if not weighted:
        return default_val
    return max(weighted.keys(), key=lambda k: (weighted[k], counts[k]))


def summarize_group(items: list[dict], valid_caps: set, valid_coms: set, defaults: dict) -> dict:
    ranked = sorted(items, key=lambda x: x["score"], reverse=True)
    top_n = ranked[:max(3, min(5, len(ranked)))]

    cap_winner = pick_winner(top_n, "caption_style", valid_caps, defaults["caption_style"])
    com_items = [it for it in items if it.get("comment_style") in VALID_COMMENT_STYLES]
    if com_items and any(float(it.get("comment_score") or 0.0) > 0 for it in com_items):
        com_winner = pick_winner(com_items, "comment_style", VALID_COMMENT_STYLES, defaults["comment_style"], score_field="comment_score")
    elif com_items:
        com_winner = pick_winner(com_items, "comment_style", VALID_COMMENT_STYLES, defaults["comment_style"], score_field="score")
    else:
        com_winner = defaults["comment_style"]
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

    with_fc = [
        it for it in items
        if (it.get("first_comment_text") or "").strip()
    ]
    fc_ranked = sorted(
        with_fc,
        key=lambda x: (float(x.get("comment_score") or 0.0), int(x.get("comments") or 0), int(x.get("clicks") or 0), int(x.get("views") or 0)),
        reverse=True,
    )
    top_first_comments = []
    for it in fc_ranked:
        fc_clean = re.sub(r"\?utm_[^\s]+", "", (it.get("first_comment_text") or "").strip()).strip()
        if fc_clean and fc_clean not in top_first_comments:
            top_first_comments.append(fc_clean)
        if len(top_first_comments) >= 3:
            break

    avoid_first_comments = []
    if len(fc_ranked) >= 4:
        for it in reversed(fc_ranked):
            fc_clean = re.sub(r"\?utm_[^\s]+", "", (it.get("first_comment_text") or "").strip()).strip()
            if fc_clean and fc_clean not in top_first_comments and fc_clean not in avoid_first_comments:
                avoid_first_comments.append(fc_clean)
            if len(avoid_first_comments) >= 2:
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
            "clicks": t["clicks"],
            "comment_rate": t["comment_rate"],
            "click_rate": t["click_rate"],
            "comment_score": t["comment_score"],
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
        "top_first_comments": top_first_comments,
        "avoid_first_comments": avoid_first_comments,
        "top3": top3_compact,
    }


def fetch_reply_performance(
    comp_key: str,
    replied_items: list,
    channels_cfg: dict,
    own_page_ids: set[str],
    page_tok_cache: dict,
    dry_run: bool = False,
    max_age_hours: float = 168.0,
    max_items: int = 60,
) -> list[dict]:
    now_ts = datetime.now(timezone.utc).timestamp()
    recent = []
    for item in replied_items:
        if not isinstance(item, dict):
            continue
        if item.get("platform", "facebook") not in ("facebook", ""):
            continue
        r_style = item.get("reply_style", "")
        if r_style not in VALID_REPLY_STYLES:
            continue
        r_ts = _parse_iso_ts(item.get("replied_at", ""))
        if r_ts and (now_ts - r_ts) / 3600.0 > max_age_hours:
            continue
        recent.append((item, r_ts))

    results = []
    for item, r_ts in recent[-max_items:]:
        ck = item.get("channel", "")
        page_id = str(item.get("page_id") or channels_cfg.get(ck, {}).get("page_id", ""))
        reply_id = str(item.get("reply_id") or "")
        comment_id = str(item.get("comment_id") or "")
        reactions = 0
        reply_backs = 0
        seen_sub_ids: set[str] = set()

        if not dry_run and comp_key and page_id:
            page_tok = get_page_token(comp_key, page_id, page_tok_cache)
            if page_tok and reply_id:
                q1 = urllib.parse.urlencode({
                    "fields": "like_count,comments.limit(20){id,from,created_time}",
                    "access_token": page_tok,
                })
                d1 = http_get_json(f"https://graph.facebook.com/v21.0/{reply_id}?{q1}")
                if isinstance(d1, dict):
                    reactions = int(d1.get("like_count") or 0)
                    for sc in (d1.get("comments") or {}).get("data", []):
                        sid = str(sc.get("id") or "")
                        from_id = str((sc.get("from") or {}).get("id") or "")
                        if sid and sid not in seen_sub_ids and from_id not in own_page_ids:
                            seen_sub_ids.add(sid)
                            reply_backs += 1
            if page_tok and comment_id:
                q2 = urllib.parse.urlencode({
                    "fields": "id,from,created_time",
                    "limit": "25",
                    "access_token": page_tok,
                })
                d2 = http_get_json(f"https://graph.facebook.com/v21.0/{comment_id}/comments?{q2}")
                for sc in (d2.get("data") or []) if isinstance(d2, dict) else []:
                    sid = str(sc.get("id") or "")
                    from_id = str((sc.get("from") or {}).get("id") or "")
                    sc_ts = _parse_iso_ts(sc.get("created_time", ""))
                    if (
                        sid
                        and sid != reply_id
                        and sid not in seen_sub_ids
                        and from_id not in own_page_ids
                        and (not r_ts or not sc_ts or sc_ts >= r_ts)
                    ):
                        seen_sub_ids.add(sid)
                        reply_backs += 1

        reply_score = round(reply_backs * 5.0 + reactions * 2.0, 2)
        results.append({
            "channel": ck,
            "reply_style": item.get("reply_style", ""),
            "reply_text": (item.get("reply_text") or "").strip(),
            "reply_id": reply_id,
            "comment_id": comment_id,
            "reactions": reactions,
            "reply_backs": reply_backs,
            "reply_score": reply_score,
        })
    return results


def summarize_replies(reply_records: list[dict], default_style: str = "flip_question") -> dict:
    if not reply_records:
        return {
            "reply_sample_size": 0,
            "reply_backs_total": 0,
            "reply_reactions_total": 0,
            "top_reply_style": default_style if default_style in VALID_REPLY_STYLES else "flip_question",
            "top_replies": [],
            "avoid_replies": [],
        }

    style_scores: dict[str, list[float]] = defaultdict(list)
    for r in reply_records:
        rs = r.get("reply_style")
        if rs in VALID_REPLY_STYLES:
            style_scores[rs].append(float(r.get("reply_score") or 0.0))

    if style_scores and any(sum(v) > 0 for v in style_scores.values()):
        top_reply_style = max(
            style_scores.keys(),
            key=lambda k: (sum(style_scores[k]) / len(style_scores[k]), sum(style_scores[k]), len(style_scores[k])),
        )
    else:
        top_reply_style = default_style if default_style in VALID_REPLY_STYLES else "flip_question"

    ranked = sorted(
        reply_records,
        key=lambda r: (float(r.get("reply_score") or 0.0), int(r.get("reply_backs") or 0), int(r.get("reactions") or 0)),
        reverse=True,
    )
    top_replies = []
    for r in ranked:
        txt = r.get("reply_text", "")
        if txt and txt not in top_replies:
            top_replies.append(txt)
        if len(top_replies) >= 3:
            break

    avoid_replies = []
    if len(ranked) >= 4:
        for r in reversed(ranked):
            txt = r.get("reply_text", "")
            if txt and txt not in top_replies and txt not in avoid_replies:
                avoid_replies.append(txt)
            if len(avoid_replies) >= 2:
                break

    return {
        "reply_sample_size": len(reply_records),
        "reply_backs_total": sum(int(r.get("reply_backs") or 0) for r in reply_records),
        "reply_reactions_total": sum(int(r.get("reactions") or 0) for r in reply_records),
        "top_reply_style": top_reply_style,
        "top_replies": top_replies,
        "avoid_replies": avoid_replies,
    }


def build_layout_scores(scored: list[dict], active_channels: list[str]) -> dict:
    """Aggregates Views, Engagement, Comments/Clicks and Score per layout_variant for each channel (70/30 loop)."""
    by_channel: dict[str, dict] = {}
    global_buckets: dict[str, list[dict]] = {lv: [] for lv in VALID_LAYOUT_VARIANTS}

    def _agg_buckets(items: list[dict]) -> dict:
        buckets: dict[str, list[dict]] = {lv: [] for lv in VALID_LAYOUT_VARIANTS}
        for it in items:
            lv = it.get("layout_variant") or "A_editorial_card"
            if lv not in buckets:
                lv = "A_editorial_card"
            buckets[lv].append(it)
        layouts_out = {}
        best_layout = None
        best_avg = -1.0
        for lv, arr in buckets.items():
            n = len(arr)
            if n == 0:
                layouts_out[lv] = {
                    "count": 0, "total_views": 0, "avg_views": 0.0,
                    "avg_engagement": 0.0, "avg_comments": 0.0, "avg_score": 0.0,
                }
                continue
            tot_v = sum(int(x.get("views") or 0) for x in arr)
            tot_eng = sum(int(x.get("likes") or 0) + int(x.get("comments") or 0) + int(x.get("clicks") or 0) for x in arr)
            tot_com = sum(int(x.get("comments") or 0) for x in arr)
            avg_sc = round(sum(float(x.get("score") or 0.0) for x in arr) / n, 2)
            layouts_out[lv] = {
                "count": n,
                "total_views": tot_v,
                "avg_views": round(tot_v / n, 1),
                "avg_engagement": round(tot_eng / n, 2),
                "avg_comments": round(tot_com / n, 2),
                "avg_score": avg_sc,
            }
            if avg_sc > best_avg:
                best_avg = avg_sc
                best_layout = lv
        return {
            "total_samples": len(items),
            "best_layout": best_layout,
            "layouts": layouts_out,
        }

    for ck in sorted(set(active_channels) | {x.get("channel", "") for x in scored if x.get("channel")}):
        ch_items = [x for x in scored if x.get("channel") == ck]
        by_channel[ck] = _agg_buckets(ch_items)
        for it in ch_items:
            lv = it.get("layout_variant") or "A_editorial_card"
            if lv in global_buckets:
                global_buckets[lv].append(it)

    return {
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "exploit_ratio": 0.70,
        "explore_ratio": 0.30,
        "variants": VALID_LAYOUT_VARIANTS,
        "global": _agg_buckets(scored),
        "by_channel": by_channel,
    }


def evolve_layout_dna(scored: list[dict], active_channels: list[str], dna_path: Path) -> dict:
    """Scores dna_id per channel, keeps Top 2 Champions, retires weak genomes, and mutates 1-2 axes to spawn new GEN_xxx."""
    if not dna_path.exists():
        return {}
    store = json.loads(dna_path.read_text(encoding="utf-8"))
    axes = store.get("axes") or {}
    genomes = store.get("genomes") or {}
    by_channel = store.get("by_channel") or {}
    next_seq = int(store.get("next_gen_seq") or (len(genomes) + 1))

    # Join reel_dna_log.json for any scored items missing dna_id
    dna_log_path = Path("data/reel_dna_log.json")
    log_by_post = {}
    if dna_log_path.exists():
        try:
            for row in json.loads(dna_log_path.read_text(encoding="utf-8")):
                if row.get("post_id"):
                    log_by_post[str(row["post_id"])] = row.get("dna_id")
        except Exception:
            pass

    existing_signatures = {
        tuple((g.get("genes") or {}).get(ax, "") for ax in sorted(axes.keys()))
        for g in genomes.values()
    }

    for ck in sorted(set(active_channels) | set(by_channel.keys())):
        ch_entry = by_channel.setdefault(ck, {"champions": ["GEN_001", "GEN_002"], "challengers": ["GEN_003", "GEN_004", "GEN_005"], "retired": [], "dna_stats": {}})
        ch_items = [x for x in scored if x.get("channel") == ck]
        dna_buckets: dict[str, list[dict]] = defaultdict(list)
        axis_scores: dict[str, dict[str, list[float]]] = {ax: defaultdict(list) for ax in axes}

        for it in ch_items:
            did = it.get("dna_id") or log_by_post.get(str(it.get("post_id") or "")) or "GEN_001"
            if did not in genomes:
                did = "GEN_001"
            dna_buckets[did].append(it)
            g_genes = (genomes.get(did) or {}).get("genes") or {}
            for ax, val in g_genes.items():
                if ax in axis_scores:
                    axis_scores[ax][val].append(float(it.get("score") or 0.0))

        dna_stats = {}
        for gid, g_info in genomes.items():
            arr = dna_buckets.get(gid, [])
            n = len(arr)
            if n == 0:
                continue
            tot_v = sum(int(x.get("views") or 0) for x in arr)
            tot_eng = sum(int(x.get("likes") or 0) + int(x.get("comments") or 0) + int(x.get("clicks") or 0) for x in arr)
            tot_com = sum(int(x.get("comments") or 0) for x in arr)
            avg_sc = round(sum(float(x.get("score") or 0.0) for x in arr) / n, 2)
            dna_stats[gid] = {
                "samples": n,
                "total_views": tot_v,
                "avg_views": round(tot_v / n, 1),
                "avg_engagement": round(tot_eng / n, 2),
                "avg_comments": round(tot_com / n, 2),
                "avg_score": avg_sc,
            }

        retired = set(ch_entry.get("retired") or [])
        ranked_ids = sorted(
            [gid for gid in dna_stats if gid not in retired],
            key=lambda g: (dna_stats[g]["avg_score"], dna_stats[g]["avg_views"], dna_stats[g]["samples"]),
            reverse=True,
        )
        champions = ranked_ids[:2] if ranked_ids else (ch_entry.get("champions") or ["GEN_001", "GEN_002"])[:2]
        champ_avg = dna_stats[champions[0]]["avg_score"] if champions and champions[0] in dna_stats else 0.0

        for gid, st in dna_stats.items():
            if gid not in champions and st["samples"] >= 3 and champ_avg > 0 and st["avg_score"] < 0.75 * champ_avg:
                retired.add(gid)

        # Mutate 1-2 weak/untested axes from top Champion to spawn a brand-new GEN_xxx
        parent_id = champions[0] if champions else "GEN_001"
        parent_genes = dict((genomes.get(parent_id) or genomes.get("GEN_001") or {}).get("genes") or {})
        ax_ranked = []
        for ax, vals in axes.items():
            cur_val = parent_genes.get(ax)
            cur_list = axis_scores[ax].get(cur_val, [])
            cur_avg = (sum(cur_list) / len(cur_list)) if cur_list else -1.0
            ax_ranked.append((cur_avg, ax, vals))
        ax_ranked.sort(key=lambda t: t[0])

        new_genes = None
        for _, ax1, vals1 in ax_ranked:
            untested1 = [v for v in vals1 if v != parent_genes.get(ax1) and not axis_scores[ax1].get(v)]
            cand_vals1 = untested1 or [v for v in vals1 if v != parent_genes.get(ax1)]
            for v1 in cand_vals1:
                trial = dict(parent_genes)
                trial[ax1] = v1
                sig = tuple(trial.get(ax, "") for ax in sorted(axes.keys()))
                if sig not in existing_signatures:
                    new_genes = trial
                    break
            if new_genes:
                break

        challengers = [gid for gid in genomes if gid not in champions and gid not in retired and genomes[gid].get("status", "active") == "active"]
        if new_genes:
            new_id = f"GEN_{next_seq:03d}"
            next_seq += 1
            genomes[new_id] = {
                "id": new_id,
                "name": f"Mutant_{ck.upper()}_{new_id}",
                "parent_id": parent_id,
                "generation": int((genomes.get(parent_id) or {}).get("generation", 1)) + 1,
                "status": "active",
                "created_for": ck,
                "genes": new_genes,
            }
            existing_signatures.add(tuple(new_genes.get(ax, "") for ax in sorted(axes.keys())))
            challengers.append(new_id)

        ch_entry["champions"] = champions
        ch_entry["challengers"] = challengers[-6:]
        ch_entry["retired"] = sorted(retired)
        ch_entry["dna_stats"] = dna_stats

    store["updated_at"] = datetime.now(timezone.utc).isoformat()
    store["next_gen_seq"] = next_seq
    store["genomes"] = genomes
    store["by_channel"] = by_channel
    return store


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--no-write", action="store_true")
    ap.add_argument("--write-layout-scores", action="store_true")
    ap.add_argument("--write-layout-dna", action="store_true")
    args = ap.parse_args()

    posted_path = Path("data/posted_reels.json")
    posted = json.loads(posted_path.read_text(encoding="utf-8")) if posted_path.exists() else []
    channels_cfg = json.loads(Path("channels.json").read_text(encoding="utf-8")) if Path("channels.json").exists() else {}
    active_channels = set(channels_cfg.keys())
    own_page_ids = {str(v.get("page_id", "")) for v in channels_cfg.values() if v.get("page_id")}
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

    try:
        from fetch_ga4_metrics import load_dual_web_signals, compute_pwa_conversion_bonus
        _, _ga4_metrics = load_dual_web_signals()
    except Exception:
        _ga4_metrics = {}
        compute_pwa_conversion_bonus = None

    page_tok_cache: dict[str, str] = {}
    scored = []
    pwa_boost_reasons: list[str] = []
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
        if compute_pwa_conversion_bonus is not None:
            pwa_bonus, reasons = compute_pwa_conversion_bonus(
                p.get("article_url", ""),
                _ga4_metrics,
                category=p.get("category", ""),
                desk=p.get("desk", ""),
            )
            if pwa_bonus > 0:
                sc["score"] = round(sc["score"] + pwa_bonus, 2)
                for r in reasons:
                    if r not in pwa_boost_reasons:
                        pwa_boost_reasons.append(r)
                print(f"[TOP3][PWA-BOOST] {(p.get('title') or '')[:60]}: {'; '.join(reasons)}")
        scored.append({**p, **m, **sc, "age_hours": round(age_h, 1)})

    strat_path = Path("data/winning_strategy.json")
    try:
        strat = json.loads(strat_path.read_text(encoding="utf-8")) if strat_path.exists() else {}
        if not isinstance(strat, dict):
            strat = {}
    except Exception:
        strat = {}
    valid_caps = set((strat.get("caption_styles") or {}).keys())
    valid_coms = VALID_COMMENT_STYLES
    defaults = {
        "caption_style": strat.get("top_caption_style") if strat.get("top_caption_style") in valid_caps else next(iter(valid_caps), "question_hook"),
        "comment_style": strat.get("top_comment_style") if strat.get("top_comment_style") in valid_coms else "binary_debate",
        "variant": strat.get("top_variant") if strat.get("top_variant") in VALID_VARS else "breaking_explainer",
        "pacing": strat.get("top_pacing") if strat.get("top_pacing") in VALID_PACINGS else "standard_news",
        "outro_style": strat.get("top_outro_style") if strat.get("top_outro_style") in VALID_OUTROS else "debate_cliffhanger",
    }

    replied_path = Path("data/replied_comments.json")
    try:
        replied_items = json.loads(replied_path.read_text(encoding="utf-8")) if replied_path.exists() else []
        if not isinstance(replied_items, list):
            replied_items = []
    except Exception:
        replied_items = []
    reply_records = fetch_reply_performance(comp_key, replied_items, channels_cfg, own_page_ids, page_tok_cache, dry_run=args.dry_run)
    default_reply_style = strat.get("top_reply_style") if strat.get("top_reply_style") in VALID_REPLY_STYLES else "flip_question"
    global_reply_sum = summarize_replies(reply_records, default_reply_style)

    global_summary = {**summarize_group(scored, valid_caps, valid_coms, defaults), **global_reply_sum}
    by_channel = {}
    all_chs = sorted({x["channel"] for x in scored} | {r["channel"] for r in reply_records if r.get("channel")})
    for ck in all_chs:
        ch_items = [x for x in scored if x["channel"] == ck]
        ch_replies = [r for r in reply_records if r.get("channel") == ck]
        ch_base = summarize_group(ch_items, valid_caps, valid_coms, defaults) if ch_items else {"sample_size": 0}
        ch_rep = summarize_replies(ch_replies, global_reply_sum["top_reply_style"])
        by_channel[ck] = {**ch_base, **ch_rep}

    strat["updated_at"] = datetime.now(timezone.utc).isoformat()
    strat["window_hours"] = [18, 168]
    strat["pwa_boost_reasons"] = pwa_boost_reasons[:20]
    strat["comment_styles"] = {
        "binary_debate": "{article_url}\n\nWhich side are you on here?",
        "stat_provoke": "{article_url}\n\nLook at the numbers in this report—does that seem sustainable to you?",
        "personal_impact": "{article_url}\n\nHow is this hitting your household budget or daily life right now?",
        "curiosity_gap": "{article_url}\n\nThere's one key detail we couldn't fit into the clip—check the full breakdown above.",
    }
    strat["top_caption_style"] = global_summary["top_caption_style"]
    strat["top_comment_style"] = global_summary["top_comment_style"]
    strat["top_first_comments"] = global_summary["top_first_comments"]
    strat["avoid_first_comments"] = global_summary["avoid_first_comments"]
    strat["top_reply_style"] = global_summary["top_reply_style"]
    strat["top_replies"] = global_summary["top_replies"]
    strat["avoid_replies"] = global_summary["avoid_replies"]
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

    layout_scores = build_layout_scores(scored, sorted(active_channels))
    dna_path = Path("data/layout_dna.json")
    layout_dna = evolve_layout_dna(scored, sorted(active_channels), dna_path)

    if (not args.dry_run and not args.no_write) or args.write_layout_scores:
        Path("data/layout_scores.json").write_text(json.dumps(layout_scores, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    if ((not args.dry_run and not args.no_write) or args.write_layout_dna) and layout_dna:
        dna_path.write_text(json.dumps(layout_dna, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    if not args.dry_run and not args.no_write:
        strat_path.write_text(json.dumps(strat, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    lines = [
        f"# Top 3 Reels Optimization Report ({datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')})",
        "",
        f"- **Evaluation Window:** `{window_note}` | **Reels Analyzed:** `{len(scored)}`",
        f"- **Global Winning Caption Style:** `{global_summary['top_caption_style']}`",
        f"- **Global Winning First-Comment Style:** `{global_summary['top_comment_style']}`",
        f"- **Global Winning Auto-Reply Style:** `{global_summary['top_reply_style']}` (replies={global_summary.get('reply_sample_size', 0)}, reply-backs={global_summary.get('reply_backs_total', 0)}, reactions={global_summary.get('reply_reactions_total', 0)})",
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
            f"- **`{ck.upper()}`** (n={ch_sum.get('sample_size', 0)}): caption=`{ch_sum.get('top_caption_style', '-')}`, "
            f"comment=`{ch_sum.get('top_comment_style', '-')}`, reply=`{ch_sum.get('top_reply_style', '-')}` "
            f"(rb={ch_sum.get('reply_backs_total', 0)}/rx={ch_sum.get('reply_reactions_total', 0)}), "
            f"variant=`{ch_sum.get('top_variant', '-')}`, pacing=`{ch_sum.get('top_pacing', '-')}`, outro=`{ch_sum.get('top_outro_style', '-')}`"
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
