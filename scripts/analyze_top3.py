#!/usr/bin/env python3
"""
2-Day Self-Optimizing Top-3 Reels, First-Comment & Auto-Reply Analyzer.
Pulls retention, click, comment, and reply-thread metrics from Composio MCP / Meta Graph API v26.0
for Reels & replies published within the 18h-7d evaluation window, scores them separately,
updates data/winning_strategy.json (global + by_channel), and writes reports/top3_latest.md.
"""
import argparse, json, math, os, re, sys, urllib.error, urllib.parse, urllib.request
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path

from composio_auth import load_all_posted_reels, resolve_composio_key
from ops_rules import get_paused_account_groups, load_ops_rules

UA = "Mozilla/5.0 (compatible; Google-Agent; +https://developers.google.com/crawling/docs/crawlers-fetchers/google-agent)"
COMP_URL = "https://connect.composio.dev/mcp"
TARGET_IG_USERNAME = "mwnwire"
TARGET_IG_USER_ID = "29548820724745424"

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

EVOLUTION_PATH = Path("data/evolution_memory.json")
EVOLUTION_MIN_AGE_HOURS = 24.0
EVOLUTION_MAX_AGE_HOURS = 14.0 * 24.0
EVOLUTION_MIN_SAMPLES = 8


def _load_gemini_keys() -> list[str]:
    raw = ",".join(
        v for v in (os.environ.get("GEMINI_API_KEYS", ""), os.environ.get("GEMINI_API_KEY", "")) if v
    )
    return list(dict.fromkeys(k.strip() for k in raw.split(",") if k.strip()))


def _extract_gemini_text(data: dict) -> str:
    cand = (data.get("candidates") or [{}])[0]
    parts = cand.get("content", {}).get("parts") or []
    return " ".join(
        p.get("text", "").strip() for p in parts if not p.get("thought") and p.get("text")
    ).strip()


def _sanitize_satellite_text(text: str, forbidden_terms: list[str]) -> str:
    cleaned = str(text or "")
    for term in forbidden_terms:
        t = str(term or "").strip()
        if not t:
            continue
        cleaned = re.sub(rf"(?<![a-z0-9]){re.escape(t)}(?![a-z0-9])", " ", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"mwnwire\.live", " ", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"m\s*\|\s*w\s*\|\s*n", " ", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" \t\r\n-—:;,.|")
    return cleaned


def _clean_string_list(items: list, max_items: int, max_len: int, is_satellite: bool, forbidden_terms: list[str]) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for raw in items or []:
        s = str(raw or "").strip()
        if is_satellite and forbidden_terms:
            s = _sanitize_satellite_text(s, forbidden_terms)
        s = re.sub(r"\s+", " ", s).strip()
        if len(s) < 4:
            continue
        if len(s) > max_len:
            s = s[: max_len - 1].rstrip() + "…"
        key = s.lower()
        if key in seen:
            continue
        seen.add(key)
        out.append(s)
        if len(out) >= max_items:
            break
    return out


def _get_flagship_channels(ops_rules: dict | None) -> set[str]:
    hygiene = (ops_rules or {}).get("brand_hygiene") or {}
    flagship = str(hygiene.get("flagship_channel") or "").strip().lower()
    extra = {str(c).strip().lower() for c in (hygiene.get("flagship_channels") or []) if str(c).strip()}
    return (({flagship} if flagship else set()) | {"instagram"}) | extra


def sanitize_evolution_entry(ck: str, entry: dict, ops_rules: dict) -> dict:
    hygiene = (ops_rules or {}).get("brand_hygiene") or {}
    forbidden_terms = [
        str(t).strip()
        for t in (hygiene.get("satellite_forbidden_terms") or ["MWN", "Meridian World News", "mwnwire", "BREAKING", "NEWS FLASH", "LIVE ALERT"])
        if str(t).strip()
    ]
    is_sat = ck.strip().lower() not in _get_flagship_channels(ops_rules)
    return {
        **entry,
        "winning_hooks": _clean_string_list(entry.get("winning_hooks") or [], 3, 140, is_sat, forbidden_terms),
        "losing_patterns": _clean_string_list(entry.get("losing_patterns") or [], 3, 140, is_sat, forbidden_terms),
        "winning_topics": _clean_string_list(entry.get("winning_topics") or [], 5, 60, is_sat, forbidden_terms),
    }


def _call_gemini_evolution_batch(
    ready_by_ch: dict[str, dict],
    channels_cfg: dict,
    forbidden_terms: list[str],
    flagship: str,
) -> dict[str, dict] | None:
    keys = _load_gemini_keys()
    if not keys or not ready_by_ch:
        return None
    primary_model = os.environ.get("GEMINI_MODEL", "gemini-3.8-flash").strip() or "gemini-3.8-flash"
    models = list(dict.fromkeys([primary_model, "gemini-3.8-flash", "gemini-3.6-flash", "gemini-3.5-flash-lite"]))

    def _fmt(rows: list[dict]) -> str:
        lines = []
        for idx, r in enumerate(rows, 1):
            hook_txt = (r.get("hook_narration") or r.get("hook") or "").strip()
            lines.append(
                f"  {idx}. title={r.get('title', '')[:100]!r} | hook={hook_txt[:130]!r} | "
                f"category={r.get('category', '')!r} | views={r.get('views', 0)} | "
                f"engagement={r.get('engagement', 0)} | score={r.get('score', 0)}"
            )
        return "\n".join(lines)

    flagship_set = _get_flagship_channels(None)
    ch_blocks = []
    for ck, info in ready_by_ch.items():
        ch_cfg = channels_cfg.get(ck) or {}
        ch_name = str(ch_cfg.get("name") or ck.upper())
        is_sat = ck.strip().lower() not in flagship_set
        ch_blocks.append(
            f"=== CHANNEL {ck} ({ch_name}, satellite={is_sat}) ===\n"
            f"TOP 3 WINNERS:\n{_fmt(info['top3'])}\n"
            f"BOTTOM 3 FLOPS:\n{_fmt(info['bottom3'])}"
        )

    brand_rule = (
        f"CRITICAL BRAND RULE: For ALL satellite channels (satellite=True), NEVER include any of these terms anywhere: "
        f"{', '.join(forbidden_terms)}.\n"
        if forbidden_terms
        else ""
    )
    sys_prompt = (
        "You are a concise social video performance analyst. In ONE pass, analyze each channel's Top 3 winning Reels "
        "against its Bottom 3 flop Reels from the last 14 days.\n"
        + brand_rule
        + "Return ONLY valid JSON with this exact structure:\n"
        '{\n'
        '  "channels": {\n'
        '    "<channel_key>": {\n'
        '      "winning_hooks": ["3 reusable structural opening + angle motifs/formulas to emulate rhythm (DO NOT copy old sentences verbatim), <= 140 chars each"],\n'
        '      "losing_patterns": ["3 flop opening/topic patterns to avoid, <= 140 chars each"],\n'
        '      "winning_topics": ["3 to 5 concise English topic keyword phrases driving highest reach"]\n'
        '    }\n'
        '  }\n'
        '}\n'
        "Focus winning_hooks on structural formulas/motifs (e.g. '[Specific number/dollar impact] + [unexpected contrast]'), never verbatim quotes."
    )
    user_prompt = "\n\n".join(ch_blocks)

    for model in models:
        gen_cfg: dict = {"temperature": 0.2, "maxOutputTokens": 4096, "responseMimeType": "application/json"}
        if model.startswith("gemini-4-") or "3.8" in model:
            gen_cfg["thinkingConfig"] = {"thinkingLevel": "LOW"}
            if model.startswith("gemini-4-"):
                gen_cfg.pop("temperature", None)
        elif "3.6" in model or "3.5-flash-lite" in model:
            gen_cfg["thinkingConfig"] = {"thinkingLevel": "MINIMAL"}
        payload = json.dumps({
            "systemInstruction": {"parts": [{"text": sys_prompt}]},
            "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
            "generationConfig": gen_cfg,
        }).encode("utf-8")
        for key in keys:
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={key}"
            req = urllib.request.Request(url, data=payload, method="POST", headers={"Content-Type": "application/json", "User-Agent": UA})
            try:
                with urllib.request.urlopen(req, timeout=45) as r:
                    data = json.loads(r.read().decode("utf-8"))
                parsed = json.loads(_extract_gemini_text(data))
                ch_map = parsed.get("channels") if isinstance(parsed, dict) else None
                if isinstance(ch_map, dict) and any(
                    isinstance(ch_map.get(ck), dict)
                    and isinstance(ch_map[ck].get("winning_hooks"), list)
                    and isinstance(ch_map[ck].get("losing_patterns"), list)
                    and isinstance(ch_map[ck].get("winning_topics"), list)
                    for ck in ready_by_ch
                ):
                    return ch_map
            except urllib.error.HTTPError as e:
                if e.code in (400, 401, 403, 429):
                    continue
                break
            except Exception:
                break
    return None


def _deterministic_evolution_fallback(top3: list[dict], bottom3: list[dict]) -> dict:
    winning_hooks = []
    for r in top3:
        hk = (r.get("hook_narration") or r.get("hook") or r.get("title") or "").strip()
        if hk:
            winning_hooks.append(hk[:140])
    losing_patterns = []
    for r in bottom3:
        hk = (r.get("hook_narration") or r.get("hook") or r.get("title") or "").strip()
        if hk:
            losing_patterns.append(f"Avoid weak angle: {hk[:120]}")
    topics = []
    for r in top3:
        cat = str(r.get("category") or "").strip()
        if cat and cat not in topics:
            topics.append(cat)
        words = [w for w in re.findall(r"[A-Za-z][A-Za-z0-9'-]{3,}", str(r.get("title") or "")) if w.lower() not in {"this", "that", "with", "from", "what", "about", "after", "into", "over", "under"}]
        if len(words) >= 2:
            phrase = " ".join(words[:3])
            if phrase not in topics:
                topics.append(phrase)
    return {
        "winning_hooks": winning_hooks[:3],
        "losing_patterns": losing_patterns[:3],
        "winning_topics": topics[:5],
    }


def build_evolution_memory(
    data_dir: Path = Path("data"),
    channels_cfg: dict | None = None,
    ops_rules: dict | None = None,
    dry_run: bool = False,
    no_write: bool = False,
    ig_scored_14d: list[dict] | None = None,
    fb_scored: list[dict] | None = None,
) -> dict:
    now_dt = datetime.now(timezone.utc)
    now_iso = now_dt.isoformat()
    now_ts = now_dt.timestamp()

    if channels_cfg is None:
        ch_path = Path("channels.json")
        channels_cfg = json.loads(ch_path.read_text(encoding="utf-8")) if ch_path.exists() else {}
    if ops_rules is None:
        ops_rules = load_ops_rules()

    hygiene = ops_rules.get("brand_hygiene") or {}
    flagship = str(hygiene.get("flagship_channel") or "").strip().lower()
    forbidden_terms = [str(t).strip() for t in (hygiene.get("satellite_forbidden_terms") or []) if str(t).strip()]
    paused_groups = get_paused_account_groups(ops_rules)

    evo_path = data_dir / "evolution_memory.json"
    prev_mem: dict = {}
    if evo_path.exists():
        try:
            loaded = json.loads(evo_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                prev_mem = loaded
        except Exception:
            prev_mem = {}
    prev_channels = prev_mem.get("channels") if isinstance(prev_mem.get("channels"), dict) else {}

    snap_path = data_dir / "post_snapshots.json"
    snaps: dict = {}
    if snap_path.exists():
        try:
            snaps = json.loads(snap_path.read_text(encoding="utf-8"))
        except Exception:
            snaps = {}

    snap_by_channel: dict[str, dict] = {}
    for _pid, pdata in (snaps.get("pages") or {}).items():
        if not isinstance(pdata, dict):
            continue
        ck = str(pdata.get("channel") or "").strip()
        if not ck:
            continue
        latest_map = pdata.get("latest_lifetime") or pdata.get("latest") or {}
        if isinstance(latest_map, dict):
            snap_by_channel[ck] = latest_map

    fb_scored_by_pid: dict[tuple[str, str], dict] = {}
    fb_scored_by_title: dict[tuple[str, str], dict] = {}
    for item in (fb_scored or []):
        if not isinstance(item, dict):
            continue
        s_ck = str(item.get("channel") or "").strip()
        s_pid = str(item.get("post_id") or "").strip()
        s_title = str(item.get("title") or "").strip().lower()
        if s_ck and s_pid:
            fb_scored_by_pid[(s_ck, s_pid)] = item
        if s_ck and s_title:
            fb_scored_by_title[(s_ck, s_title)] = item

    posted = load_all_posted_reels(data_dir)
    active_cfg_chs = {
        ck for ck, cfg in channels_cfg.items()
        if isinstance(cfg, dict)
        and cfg.get("enabled", True) is not False
        and str(cfg.get("account_group") or "acc1").strip().lower() not in paused_groups
    }
    all_chs = sorted(active_cfg_chs | ({"instagram"} if ig_scored_14d is not None else set()))
    out_channels: dict[str, dict] = {}
    ready_by_ch: dict[str, dict] = {}

    for ck in all_chs:
        if ck == "instagram":
            qualified = list(ig_scored_14d or [])
        else:
            snap_map = snap_by_channel.get(ck) or {}
            qualified = []
            for p in posted:
                if str(p.get("channel") or "").strip() != ck:
                    continue
                pa = str(p.get("posted_at") or "").strip()
                ts = _parse_iso_ts(pa)
                if not ts:
                    continue
                age_h = (now_ts - ts) / 3600.0
                if not (EVOLUTION_MIN_AGE_HOURS <= age_h <= EVOLUTION_MAX_AGE_HOURS):
                    continue
                cid = str(p.get("composite_id") or "").strip()
                pid = str(p.get("post_id") or "").strip()
                page_id = str(p.get("page_id") or "").strip()
                snap = snap_map.get(cid) or snap_map.get(pid) or (snap_map.get(f"{page_id}_{pid}") if page_id and pid else None)
                if isinstance(snap, dict):
                    reach = int(snap.get("reach") or 0)
                    views = int(snap.get("views") or 0)
                    engagement = int(snap.get("engagement") or 0)
                else:
                    sc_item = fb_scored_by_pid.get((ck, pid)) or fb_scored_by_title.get((ck, str(p.get("title") or "").strip().lower()))
                    if not isinstance(sc_item, dict):
                        continue
                    views = int(sc_item.get("views") or 0)
                    reach = int(sc_item.get("unique_views") or views)
                    engagement = int(sc_item.get("likes") or 0) + int(sc_item.get("comments") or 0)
                score = round(views + 20.0 * engagement, 2)
                qualified.append({
                    "title": p.get("title") or "",
                    "hook": p.get("hook") or "",
                    "hook_narration": p.get("hook_narration") or "",
                    "category": p.get("category") or "",
                    "reach": reach,
                    "views": views,
                    "engagement": engagement,
                    "score": score,
                })

        if len(qualified) < EVOLUTION_MIN_SAMPLES:
            prev_ch = prev_channels.get(ck)
            base_entry = dict(prev_ch) if isinstance(prev_ch, dict) else {
                "avg_top3_score": 0.0,
                "avg_bottom3_score": 0.0,
                "winning_hooks": [],
                "losing_patterns": [],
                "winning_topics": [],
            }
            base_entry["status"] = "collecting_data"
            base_entry["updated_at"] = now_iso
            base_entry["sample_size"] = len(qualified)
            out_channels[ck] = sanitize_evolution_entry(ck, base_entry, ops_rules)
            continue

        ranked = sorted(qualified, key=lambda x: (x["score"], x["views"], x["engagement"]), reverse=True)
        top3 = ranked[:3]
        bottom3 = ranked[-3:]
        ready_by_ch[ck] = {
            "sample_size": len(qualified),
            "top3": top3,
            "bottom3": bottom3,
            "avg_top3": round(sum(x["score"] for x in top3) / len(top3), 1),
            "avg_bot3": round(sum(x["score"] for x in bottom3) / len(bottom3), 1),
        }

    batch_learned: dict[str, dict] | None = None
    if ready_by_ch and not dry_run:
        batch_learned = _call_gemini_evolution_batch(ready_by_ch, channels_cfg, forbidden_terms, flagship)
        if batch_learned is None and evo_path.exists() and prev_channels:
            print("[EVOLUTION][FALLBACK] Gemini failed or returned invalid JSON — keeping existing data/evolution_memory.json intact.")
            return prev_mem

    for ck, info in ready_by_ch.items():
        learned = (batch_learned or {}).get(ck) if isinstance(batch_learned, dict) else None
        if (
            isinstance(learned, dict)
            and isinstance(learned.get("winning_hooks"), list)
            and isinstance(learned.get("losing_patterns"), list)
            and isinstance(learned.get("winning_topics"), list)
        ):
            entry = {
                "status": "active",
                "updated_at": now_iso,
                "sample_size": info["sample_size"],
                "avg_top3_score": info["avg_top3"],
                "avg_bottom3_score": info["avg_bot3"],
                "winning_hooks": learned.get("winning_hooks") or [],
                "losing_patterns": learned.get("losing_patterns") or [],
                "winning_topics": learned.get("winning_topics") or [],
            }
            out_channels[ck] = sanitize_evolution_entry(ck, entry, ops_rules)
        else:
            prev_ch = prev_channels.get(ck)
            if isinstance(prev_ch, dict) and prev_ch.get("status") == "active":
                print(f"[EVOLUTION][FALLBACK] Keeping previous active memory for {ck}")
                preserved = {
                    **prev_ch,
                    "sample_size": info["sample_size"],
                    "avg_top3_score": info["avg_top3"],
                    "avg_bottom3_score": info["avg_bot3"],
                }
                out_channels[ck] = sanitize_evolution_entry(ck, preserved, ops_rules)
            else:
                print(f"[EVOLUTION][FALLBACK] Built deterministic fallback for {ck}")
                fb = _deterministic_evolution_fallback(info["top3"], info["bottom3"])
                entry = {
                    "status": "active",
                    "updated_at": now_iso,
                    "sample_size": info["sample_size"],
                    "avg_top3_score": info["avg_top3"],
                    "avg_bottom3_score": info["avg_bot3"],
                    **fb,
                }
                out_channels[ck] = sanitize_evolution_entry(ck, entry, ops_rules)

    result = {
        "schema_version": "1.0.0",
        "updated_at": now_iso,
        "window_days": 14,
        "min_age_hours": int(EVOLUTION_MIN_AGE_HOURS),
        "min_samples": EVOLUTION_MIN_SAMPLES,
        "score_formula": "views + 20 * engagement",
        "channels": out_channels,
    }
    if not dry_run and not no_write:
        evo_path.write_text(json.dumps(result, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return result


def _normalize_caption_styles(styles: dict) -> dict:
    if not isinstance(styles, dict):
        return styles
    rep = {"ðŸ‘‡": "👇", "â€”": "—", "âš ï¸ ": "⚠️ ", "âš ï¸": "⚠️"}
    out = {}
    for k, v in styles.items():
        if isinstance(v, str):
            for bad, good in rep.items():
                v = v.replace(bad, good)
        out[k] = v
    return out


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
        except Exception as exc:
            print(f"[WARN] post insights parse failed ({comp_id or post_id}): {exc}", file=sys.stderr)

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
        except Exception as exc:
            print(f"[WARN] video_insights failed ({post_id}): {exc}", file=sys.stderr)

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
        except Exception as exc:
            print(f"[WARN] FACEBOOK_GET_POST_INSIGHTS fallback failed ({pid_fb}): {exc}", file=sys.stderr)

    # 4. Video length fallback if duration_sec not logged in posted_reels.json
    if metrics["duration_sec"] <= 0 and post_id and page_tok:
        try:
            rl = mcp_proxy_get(comp_key, f"/{post_id}", {"fields": "length", "access_token": page_tok})
            inner_l = _unwrap_proxy_data(rl)
            if isinstance(inner_l, dict) and inner_l.get("length"):
                metrics["duration_sec"] = round(float(inner_l["length"]), 2)
        except Exception as exc:
            print(f"[WARN] video length fallback failed ({post_id}): {exc}", file=sys.stderr)

    # 5. Fallback reactions if post_reactions_by_type_total was empty
    if not metrics["likes"] and pid_fb:
        try:
            r1 = mcp_exec(comp_key, "FACEBOOK_GET_POST_REACTIONS", {"post_id": pid_fb})
            d1 = json.loads(r1["result"]["content"][0]["text"])
            metrics["likes"] = len(d1["data"]["results"][0]["response"]["data"].get("data", []))
        except Exception as exc:
            print(f"[WARN] FACEBOOK_GET_POST_REACTIONS failed ({pid_fb}): {exc}", file=sys.stderr)

    # 6. Comments (excluding page's own first comment)
    if pid_fb:
        try:
            r2 = mcp_exec(comp_key, "FACEBOOK_GET_COMMENTS", {"object_id": pid_fb})
            d2 = json.loads(r2["result"]["content"][0]["text"])
            clist = d2["data"]["results"][0]["response"]["data"].get("data", [])
            metrics["comments"] = len([c for c in clist if str((c.get("from") or {}).get("id", "")) != page_id])
        except Exception as exc:
            print(f"[WARN] FACEBOOK_GET_COMMENTS failed ({pid_fb}): {exc}", file=sys.stderr)
    if not metrics["comments"] and post_id and page_tok:
        q = urllib.parse.urlencode({"fields": "id,from", "limit": "50", "access_token": page_tok})
        g_c = http_get_json(f"https://graph.facebook.com/v21.0/{post_id}/comments?{q}")
        clist = g_c.get("data", [])
        if isinstance(clist, list):
            metrics["comments"] = len([c for c in clist if str((c.get("from") or {}).get("id", "")) != page_id])

    if not metrics["initial_plays"]:
        metrics["initial_plays"] = metrics["views"]

    return metrics


MIN_VIEWS_FOR_WINNER = 30


def compute_scores(m: dict) -> dict:
    views = m["views"]
    initial_plays = m["initial_plays"] or views
    avg_watch_s = round(m["avg_watch_ms"] / 1000.0, 2) if m["avg_watch_ms"] > 0 else 0.0
    duration_sec = m["duration_sec"]
    retention_3s = round(min(1.0, m["views_3s"] / initial_plays), 4) if (m["views_3s"] > 0 and initial_plays > 0) else 0.0
    watch_ratio = round(min(1.5, avg_watch_s / duration_sec), 4) if (avg_watch_s > 0 and duration_sec > 0) else 0.0
    replay_rate = round(m["replays"] / initial_plays, 4) if (m["replays"] > 0 and initial_plays > 0) else 0.0
    engagement_rate = (m["likes"] * 2 + m["comments"] * 6 + m["clicks"] * 3) / max(views, MIN_VIEWS_FOR_WINNER)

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
    return max(weighted.keys(), key=lambda k: (weighted[k] / max(counts[k], 1), counts[k]))


def summarize_group(items: list[dict], valid_caps: set, valid_coms: set, defaults: dict) -> dict:
    qualified = [it for it in items if int(it.get("views") or 0) >= MIN_VIEWS_FOR_WINNER]
    rank_pool = qualified if qualified else items
    ranked = sorted(rank_pool, key=lambda x: x["score"], reverse=True)
    top_n = ranked[:max(3, min(5, len(ranked)))]

    cap_winner = pick_winner(top_n, "caption_style", valid_caps, defaults["caption_style"])
    com_items = [it for it in rank_pool if it.get("comment_style") in VALID_COMMENT_STYLES]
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
    paused_groups = get_paused_account_groups(load_ops_rules())
    recent = []
    for item in replied_items:
        if not isinstance(item, dict):
            continue
        if item.get("platform", "facebook") not in ("facebook", ""):
            continue
        ck = str(item.get("channel") or "").strip()
        if ck not in channels_cfg or (channels_cfg.get(ck) or {}).get("enabled", True) is False:
            continue
        ch_grp = str((channels_cfg.get(ck) or {}).get("account_group") or "acc1").strip().lower()
        if ch_grp in paused_groups:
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
        ch_cfg = channels_cfg.get(ck, {})
        ch_comp_key = resolve_composio_key(ch_cfg) or comp_key
        page_id = str(item.get("page_id") or ch_cfg.get("page_id", ""))
        reply_id = str(item.get("reply_id") or "")
        comment_id = str(item.get("comment_id") or "")
        reactions = 0
        reply_backs = 0
        seen_sub_ids: set[str] = set()

        if not dry_run and ch_comp_key and page_id:
            page_tok = get_page_token(ch_comp_key, page_id, page_tok_cache)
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


def summarize_replies(reply_records: list[dict], default_style: str = "short_human") -> dict:
    if not reply_records:
        return {
            "reply_sample_size": 0,
            "reply_backs_total": 0,
            "reply_reactions_total": 0,
            "top_reply_style": default_style if default_style in VALID_REPLY_STYLES else "short_human",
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
        top_reply_style = default_style if default_style in VALID_REPLY_STYLES else "short_human"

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


def _unwrap_mcp_text(resp: dict) -> dict:
    if not isinstance(resp, dict):
        return {}
    try:
        txt = resp.get("result", {}).get("content", [{}])[0].get("text")
        if isinstance(txt, str) and txt.strip():
            return json.loads(txt)
    except Exception:
        pass
    return resp


def mcp_exec_account(comp_key: str, tool_slug: str, arguments: dict, account: str = "", timeout: int = 60) -> dict:
    item = {"tool_slug": tool_slug, "arguments": arguments}
    if account:
        item["account"] = account
    return _post_mcp(
        comp_key,
        "COMPOSIO_MULTI_EXECUTE_TOOL",
        {"sync_response_to_workbench": False, "tools": [item]},
    )


def _extract_composio_result(resp: dict) -> tuple[bool, dict, str]:
    inner = _unwrap_mcp_text(resp)
    results = inner.get("data", {}).get("results") or []
    first = results[0] if results else {}
    tool_resp = first.get("response") or {}
    ok = bool(
        tool_resp.get("successful") is True
        or (first.get("successful") is True and not first.get("error"))
        or (inner.get("successful") is True and not inner.get("error") and tool_resp.get("data"))
    )
    err = (
        tool_resp.get("error")
        or first.get("error")
        or inner.get("error")
        or json.dumps(inner)[:400]
    )
    return ok, (tool_resp.get("data") or {}), str(err)


def resolve_instagram_account(comp_key: str) -> tuple[str, str, str]:
    resp = _post_mcp(
        comp_key,
        "COMPOSIO_MANAGE_CONNECTIONS",
        {"toolkits": [{"name": "instagram", "action": "list"}]},
    )
    inner = _unwrap_mcp_text(resp)
    accounts = (
        inner.get("data", {})
        .get("results", {})
        .get("instagram", {})
        .get("accounts", [])
    )
    active = [a for a in accounts if isinstance(a, dict) and str(a.get("status", "")).lower() == "active"]
    if not active:
        raise RuntimeError(f"No active Instagram connection in Composio: {json.dumps(inner)[:300]}")

    chosen = None
    for acc in active:
        u = acc.get("user_info") or {}
        if (
            (u.get("username") or "").lower() == TARGET_IG_USERNAME.lower()
            or str(u.get("id") or "") == TARGET_IG_USER_ID
        ):
            chosen = acc
            break
    if not chosen:
        chosen = next((a for a in active if a.get("is_default")), active[0])

    account_id = str(chosen["id"])
    uinfo = chosen.get("user_info") or {}
    ig_user_id = str(uinfo.get("id") or TARGET_IG_USER_ID)
    username = str(uinfo.get("username") or TARGET_IG_USERNAME)

    info_resp = mcp_exec_account(comp_key, "INSTAGRAM_GET_USER_INFO", {"ig_user_id": "me"}, account=account_id)
    ok, data, _ = _extract_composio_result(info_resp)
    if ok and isinstance(data, dict):
        ig_user_id = str(data.get("id") or data.get("user_id") or ig_user_id)
        username = str(data.get("username") or username)
    return account_id, ig_user_id, username


def fetch_ig_reel_metrics(comp_key: str, account_id: str, item: dict) -> dict:
    media_id = str(item.get("ig_media_id") or "").strip()
    duration_sec = float(item.get("duration_sec") or 0.0)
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
        "shares": 0,
        "saved": 0,
        "duration_sec": duration_sec,
    }
    if not comp_key or not account_id or not media_id:
        return metrics

    for metric_list in (
        ["views", "reach", "likes", "comments", "shares", "saved", "ig_reels_avg_watch_time", "ig_reels_video_view_total_time"],
        ["views", "reach", "likes", "comments", "shares", "saved"],
    ):
        try:
            resp = mcp_exec_account(
                comp_key,
                "INSTAGRAM_GET_IG_MEDIA_INSIGHTS",
                {"ig_media_id": media_id, "metric": metric_list},
                account=account_id,
            )
            ok, data, _ = _extract_composio_result(resp)
            if not ok:
                continue
            imap = {}
            for row in (data.get("data") or []):
                name = row.get("name")
                vals = row.get("values") or []
                if name and vals:
                    imap[name] = int(vals[-1].get("value") or 0)
            metrics["views"] = imap.get("views", 0)
            metrics["unique_views"] = imap.get("reach", 0)
            metrics["initial_plays"] = metrics["views"]
            metrics["likes"] = imap.get("likes", 0)
            metrics["comments"] = imap.get("comments", 0)
            metrics["shares"] = imap.get("shares", 0)
            metrics["saved"] = imap.get("saved", 0)
            metrics["clicks"] = metrics["shares"] + metrics["saved"]
            metrics["avg_watch_ms"] = imap.get("ig_reels_avg_watch_time", 0)
            metrics["total_watch_ms"] = imap.get("ig_reels_video_view_total_time", 0)
            break
        except Exception:
            continue
    return metrics


def fetch_ig_reply_performance(
    comp_key: str,
    account_id: str,
    own_username: str,
    replied_items: list,
    dry_run: bool = False,
    max_age_hours: float = 168.0,
    max_items: int = 60,
) -> list[dict]:
    now_ts = datetime.now(timezone.utc).timestamp()
    recent = []
    for item in replied_items:
        if not isinstance(item, dict):
            continue
        cid = str(item.get("comment_id") or "")
        if item.get("platform") != "instagram" and not cid.startswith("ig:"):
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
        comment_id = str(item.get("comment_id") or "")
        raw_cid = comment_id[3:] if comment_id.startswith("ig:") else comment_id
        reply_id = str(item.get("reply_id") or "")
        reactions = 0
        reply_backs = 0
        seen_sub_ids: set[str] = set()

        if not dry_run and comp_key and account_id and raw_cid:
            try:
                resp = mcp_exec_account(
                    comp_key,
                    "INSTAGRAM_GET_IG_COMMENT_REPLIES",
                    {"ig_comment_id": raw_cid, "fields": "id,text,username,timestamp,like_count,from", "limit": 25},
                    account=account_id,
                )
                ok, data, _ = _extract_composio_result(resp)
                if ok:
                    for sc in (data.get("data") or []):
                        sid = str(sc.get("id") or "")
                        if not sid:
                            continue
                        if sid == reply_id:
                            reactions += int(sc.get("like_count") or 0)
                            continue
                        uname = str(sc.get("username") or (sc.get("from") or {}).get("username") or "").strip().lower()
                        sc_ts = _parse_iso_ts(sc.get("timestamp", ""))
                        if (
                            sid not in seen_sub_ids
                            and (not uname or uname != own_username.lower())
                            and (not r_ts or not sc_ts or sc_ts >= r_ts)
                        ):
                            seen_sub_ids.add(sid)
                            reply_backs += 1
            except Exception as exc:
                print(f"[TOP3][IG REPLY WARN] cid={raw_cid}: {str(exc)[:140]}")

        reply_score = round(reply_backs * 5.0 + reactions * 2.0, 2)
        results.append({
            "channel": "instagram",
            "reply_style": item.get("reply_style", ""),
            "reply_text": (item.get("reply_text") or "").strip(),
            "reply_id": reply_id,
            "comment_id": comment_id,
            "reactions": reactions,
            "reply_backs": reply_backs,
            "reply_score": reply_score,
        })
    return results


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--no-write", action="store_true")
    ap.add_argument("--evolution-only", action="store_true")
    args = ap.parse_args()

    channels_cfg = json.loads(Path("channels.json").read_text(encoding="utf-8")) if Path("channels.json").exists() else {}
    ops_rules = load_ops_rules()
    if args.evolution_only:
        evo = build_evolution_memory(Path("data"), channels_cfg=channels_cfg, ops_rules=ops_rules, dry_run=args.dry_run, no_write=args.no_write)
        active_chs = [k for k, v in (evo.get("channels") or {}).items() if v.get("status") == "active"]
        collecting_chs = [k for k, v in (evo.get("channels") or {}).items() if v.get("status") != "active"]
        print(f"Evolution memory built: active={active_chs}, collecting_data={collecting_chs}")
        return

    posted = load_all_posted_reels(Path("data"))
    paused_groups = get_paused_account_groups(ops_rules)
    active_channels = {
        ck for ck, cfg in channels_cfg.items()
        if isinstance(cfg, dict)
        and cfg.get("enabled", True) is not False
        and str(cfg.get("account_group") or "acc1").strip().lower() not in paused_groups
    }
    own_page_ids = {str(v.get("page_id", "")) for k, v in channels_cfg.items() if k in active_channels and v.get("page_id")}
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

    ig_scored: list[dict] = []
    ig_scored_14d: list[dict] = []
    ig_reply_records: list[dict] = []

    if not candidates:
        print("No active-channel posted Reels in the 6h-7d evaluation window.")
        build_evolution_memory(
            Path("data"),
            channels_cfg=channels_cfg,
            ops_rules=ops_rules,
            dry_run=args.dry_run,
            no_write=args.no_write,
            ig_scored_14d=ig_scored_14d,
        )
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
            ch_comp_key = resolve_composio_key(channels_cfg.get(p.get("channel", ""), {}))
            m = fetch_reel_metrics(ch_comp_key, p, page_tok_cache)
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
    default_reply_style = strat.get("top_reply_style") if strat.get("top_reply_style") in VALID_REPLY_STYLES else "short_human"
    global_reply_sum = summarize_replies(reply_records, default_reply_style)

    # Instagram (@mwnwire) isolated metrics & reply learning (never affects FB global)
    ig_posted_path = Path("data/ig_posted.json")
    ig_posted_items: list[dict] = []
    if ig_posted_path.exists():
        try:
            loaded_ig = json.loads(ig_posted_path.read_text(encoding="utf-8-sig"))
            if isinstance(loaded_ig, list):
                ig_posted_items = [x for x in loaded_ig if isinstance(x, dict)]
        except Exception:
            ig_posted_items = []

    ig_comp_key = (os.environ.get("IG_COMPOSIO_API_KEY") or comp_key).strip()
    ig_account_id, ig_own_username = "", TARGET_IG_USERNAME
    if ig_comp_key and not args.dry_run:
        try:
            ig_account_id, _, ig_own_username = resolve_instagram_account(ig_comp_key)
        except Exception as exc:
            print(f"[TOP3][IG WARN] Could not resolve @mwnwire account: {str(exc)[:180]}")

    ig_metrics_cache: dict[str, dict] = {}
    for item in ig_posted_items[-60:]:
        mid = str(item.get("ig_media_id") or "").strip()
        if not mid:
            continue
        age_h = (now_ts - _parse_iso_ts(item.get("posted_at") or "")) / 3600.0
        if age_h <= 0 or age_h > EVOLUTION_MAX_AGE_HOURS:
            continue
        if args.dry_run or not ig_comp_key or not ig_account_id:
            m_ig = {
                "views": 0, "unique_views": 0, "initial_plays": 0, "replays": 0,
                "views_3s": 0, "views_15s": 0, "avg_watch_ms": 0, "total_watch_ms": 0,
                "clicks": 0, "likes": 0, "comments": 0, "shares": 0, "saved": 0,
                "duration_sec": float(item.get("duration_sec") or 0.0),
            }
        else:
            m_ig = fetch_ig_reel_metrics(ig_comp_key, ig_account_id, item)
        ig_metrics_cache[mid] = m_ig
        sc_ig = compute_scores(m_ig)
        if 6.0 <= age_h <= 168.0:
            ig_scored.append({
                **item,
                **m_ig,
                **sc_ig,
                "channel": "instagram",
                "hook": item.get("hook") or "",
                "hook_narration": item.get("hook_narration") or "",
                "caption_style": item.get("caption_style") or "",
                "age_hours": round(age_h, 1),
            })
        if EVOLUTION_MIN_AGE_HOURS <= age_h <= EVOLUTION_MAX_AGE_HOURS:
            eng = int(m_ig["likes"] + m_ig["comments"] + m_ig["shares"] + m_ig["saved"])
            ig_scored_14d.append({
                "title": item.get("title") or "",
                "hook": item.get("hook") or "",
                "hook_narration": item.get("hook_narration") or "",
                "category": item.get("category") or "",
                "reach": int(m_ig["unique_views"]),
                "views": int(m_ig["views"]),
                "engagement": eng,
                "score": round(m_ig["views"] + 20.0 * eng, 2),
            })

    try:
        ig_reply_records = fetch_ig_reply_performance(
            ig_comp_key, ig_account_id, ig_own_username, replied_items, dry_run=args.dry_run
        )
    except Exception as exc:
        print(f"[TOP3][IG REPLY WARN] {str(exc)[:180]}")

    global_summary = {**summarize_group(scored, valid_caps, valid_coms, defaults), **global_reply_sum}
    by_channel = {}
    all_chs = sorted({x["channel"] for x in scored} | {r["channel"] for r in reply_records if r.get("channel")})
    for ck in all_chs:
        ch_items = [x for x in scored if x["channel"] == ck]
        ch_replies = [r for r in reply_records if r.get("channel") == ck]
        ch_base = summarize_group(ch_items, valid_caps, valid_coms, defaults) if ch_items else {"sample_size": 0}
        ch_rep = summarize_replies(ch_replies, global_reply_sum["top_reply_style"])
        by_channel[ck] = {**ch_base, **ch_rep}

    if ig_scored or ig_reply_records:
        prev_ig_style = ((strat.get("by_channel") or {}).get("instagram") or {}).get("top_reply_style") or default_reply_style
        ig_base = summarize_group(ig_scored, valid_caps, valid_coms, defaults) if ig_scored else {"sample_size": 0}
        ig_rep = summarize_replies(ig_reply_records, prev_ig_style)
        by_channel["instagram"] = {**ig_base, **ig_rep}

    strat["updated_at"] = datetime.now(timezone.utc).isoformat()
    strat["window_hours"] = [18, 168]
    strat["pwa_boost_reasons"] = pwa_boost_reasons[:20]
    if isinstance(strat.get("caption_styles"), dict):
        strat["caption_styles"] = _normalize_caption_styles(strat["caption_styles"])
    strat["comment_styles"] = {
        "binary_debate": "The key detail left out of the clip could affect U.S. households next—where do you stand?\n{article_url}",
        "stat_provoke": "The full numbers in this report hit closer to home than the headline shows—see the breakdown:\n{article_url}",
        "personal_impact": "See what this means for U.S. families, bills, and local readiness right now:\n{article_url}",
        "curiosity_gap": "One crucial detail didn't fit in the 30-second clip—read the full breakdown here:\n{article_url}",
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

    if ig_scored:
        ig_top3 = sorted(ig_scored, key=lambda x: x["score"], reverse=True)[:3]
        lines += [
            "",
            "## Instagram (@mwnwire) Top 3 Reels",
            "",
            "| # | Title | Views | Reach | Avg Watch | Likes | Comments | Shares+Saved | Score |",
            "|---|---|---:|---:|---:|---:|---:|---:|---:|",
        ]
        for i, t in enumerate(ig_top3, 1):
            avg_s = f"{t['avg_watch_s']:.1f}s" if t.get("avg_watch_s") else "-"
            lines.append(
                f"| {i} | {(t.get('title') or '')[:60]} | {t.get('views', 0)} | {t.get('unique_views', 0)} | {avg_s} | "
                f"{t.get('likes', 0)} | {t.get('comments', 0)} | {t.get('clicks', 0)} | **{t.get('score', 0)}** |"
            )

    lines += ["", "## Per-Channel Strategy Breakdown", ""]
    for ck, ch_sum in by_channel.items():
        lines.append(
            f"- **`{ck.upper()}`** (n={ch_sum.get('sample_size', 0)}): caption=`{ch_sum.get('top_caption_style', '-')}`, "
            f"comment=`{ch_sum.get('top_comment_style', '-')}`, reply=`{ch_sum.get('top_reply_style', '-')}` "
            f"(rb={ch_sum.get('reply_backs_total', 0)}/rx={ch_sum.get('reply_reactions_total', 0)}), "
            f"variant=`{ch_sum.get('top_variant', '-')}`, pacing=`{ch_sum.get('top_pacing', '-')}`, outro=`{ch_sum.get('top_outro_style', '-')}`"
        )

    ops_rules = load_ops_rules()
    rp_rules = (ops_rules.get("facebook_reels_policy") or {}).get("reach_protection") or {}
    low_reach_thr = float(rp_rules.get("low_reach_threshold_7d", 50))
    full_min_reach = float((((ops_rules.get("facebook_reels_policy") or {}).get("warmup_stages") or {}).get("full_d15_plus") or {}).get("min_7d_avg_reach", 100))
    dedup_h = int((ops_rules.get("facebook_reels_policy") or {}).get("cross_cluster_dedup_hours", 72))
    exp_gate = ops_rules.get("cluster_expansion_gate") or {}
    hygiene = ops_rules.get("brand_hygiene") or {}
    flagship = str(hygiene.get("flagship_channel") or "mwn").lower()
    forbidden_terms = [str(t) for t in (hygiene.get("satellite_forbidden_terms") or []) if str(t).strip()]

    lines += [
        "",
        "## Ops Rules Compliance & Benchmarks (ops_rules.json)",
        "",
        f"- **Rules Schema:** `v{ops_rules.get('schema_version', '1.0.0')}` (updated `{ops_rules.get('updated_at', '-')}`) | **Cross-Cluster Dedup:** `{dedup_h}h`",
        f"- **Benchmarks:** Reach Protection `< {int(low_reach_thr)}` avg views | Full Ramp Target `>= {int(full_min_reach)}` avg views | Expansion Gate `>= {int(exp_gate.get('min_7d_avg_reach_all_pages', 100))}`",
        "",
        "| Channel | Sample (n) | Avg Views | Reach Status | Brand Hygiene |",
        "|---|---:|---:|---|---|",
    ]
    for ck in sorted(by_channel.keys()):
        ch_sum = by_channel[ck]
        ch_items = ig_scored if ck == "instagram" else [x for x in scored if x["channel"] == ck]
        n_items = len(ch_items)
        avg_views = round(sum(int(x.get("views") or 0) for x in ch_items) / n_items, 1) if n_items else 0.0
        if n_items == 0:
            reach_status = "NO_DATA"
        elif avg_views < low_reach_thr:
            reach_status = f"PROTECT (<{int(low_reach_thr)})"
        elif avg_views < full_min_reach:
            reach_status = f"RAMP ({int(low_reach_thr)}-{int(full_min_reach) - 1})"
        else:
            reach_status = f"HEALTHY (>={int(full_min_reach)})"

        hygiene_status = "PASS"
        if ck.lower() not in _get_flagship_channels(ops_rules) and forbidden_terms:
            texts = []
            for key_name in ("top_hook_narrations", "top_first_comments", "top_replies"):
                texts.extend(str(t) for t in (ch_sum.get(key_name) or []) if t)
            joined_txt = " \n ".join(texts)
            hits = [
                term for term in forbidden_terms
                if re.search(rf"(?<![a-z0-9]){re.escape(term)}(?![a-z0-9])", joined_txt, re.IGNORECASE)
            ]
            if hits:
                hygiene_status = f"FLAG ({', '.join(hits)})"

        lines.append(f"| `{ck.upper()}` | {n_items} | {avg_views} | {reach_status} | {hygiene_status} |")

    if not args.dry_run and not args.no_write:
        Path("reports").mkdir(exist_ok=True)
        Path("reports/top3_latest.md").write_text("\n".join(lines) + "\n", encoding="utf-8")

    build_evolution_memory(
        Path("data"),
        channels_cfg=channels_cfg,
        ops_rules=ops_rules,
        dry_run=args.dry_run,
        no_write=args.no_write,
        ig_scored_14d=ig_scored_14d,
        fb_scored=scored,
    )

    print(
        f"Top-3 analysis done (n={len(scored)}, window={window_note}). "
        f"Global -> caption={global_summary['top_caption_style']}, comment={global_summary['top_comment_style']}, "
        f"variant={global_summary['top_variant']}, channels={list(by_channel.keys())}"
    )


if __name__ == "__main__":
    main()
