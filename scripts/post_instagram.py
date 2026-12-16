#!/usr/bin/env python3
"""
Automated Instagram Reels Publisher (@mwnwire) via Composio MCP for MWN.
Selects top-quality rendered 9:16 Reels strictly from the mwn (Meridian World News) channel hosted on
GitHub Release (reels-media), applies natural random jitter (1-12 min),
deduplicates via data/ig_posted.json, and handles IG API rate limits safely.
"""
import argparse
import hashlib
import json
import os
import random
import re
import subprocess
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

IG_MAX_PER_DAY = 3
IG_MAX_COVER_BYTES = 8 * 1024 * 1024
TARGET_IG_USERNAME = "mwnwire"
TARGET_IG_USER_ID = "29548820724745424"
ALLOWED_CHANNELS = ("mwn", "am", "sr", "ed")
REPO_SLUG = "kenhcatai-jpg/mwn-reels-studio"
RELEASE_TAG = "reels-media"
IG_SOURCE_QUEUE_PATH = Path("data/ig_source_queue.json")
FOLDED_WORLD_EPISODES_PATH = Path("data/folded_world_episodes.json")
COMP_URL = "https://connect.composio.dev/mcp"
UA = "Mozilla/5.0 (compatible; MWN-IG-Publisher/1.0; +https://mwnwire.live)"
VN_TZ = timezone(timedelta(hours=7))

CTA_LINE = "Full report & live U.S. alerts -> Link in bio (mwnwire.live)"

IG_CAPTION_STYLES = ("question_hook", "stat_shock", "debate_split", "urgent_alert")

ASSET_RE = re.compile(r"^(mwn|am|sr|ed)_(\d+)\.mp4$", re.IGNORECASE)
URL_RE = re.compile(r"(?:https?://|www\.)\S+", re.IGNORECASE)


def normalize_title(title: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (title or "").lower()).strip()


def clean_text(text: str) -> str:
    s = URL_RE.sub("", text or "")
    s = s.replace("â€™", "'").replace("â€œ", '"').replace("â€\x9d", '"').replace("â€”", "—")
    s = re.sub(r"\s+", " ", s).strip()
    return s


def strip_utm_params(url: str) -> str:
    s = str(url or "").strip()
    if not s:
        return ""
    try:
        parts = urllib.parse.urlsplit(s)
        filtered = [
            (k, v)
            for k, v in urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
            if not k.lower().startswith("utm_")
        ]
        new_query = urllib.parse.urlencode(filtered)
        return urllib.parse.urlunsplit((parts.scheme, parts.netloc, parts.path, new_query, parts.fragment))
    except Exception:
        return s


def parse_iso_utc(raw: str | None) -> datetime | None:
    if not raw:
        return None
    s = str(raw).strip()
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        return None


def mcp_call(comp_key: str, tool_name: str, arguments: dict, timeout: int = 90) -> dict:
    payload = json.dumps({
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {
            "name": tool_name,
            "arguments": arguments,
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
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read().decode("utf-8", errors="ignore")
    for line in raw.splitlines():
        if line.startswith("data: "):
            return json.loads(line[6:])
    try:
        return json.loads(raw)
    except Exception:
        return {"raw": raw}


def unwrap_mcp_text(resp: dict) -> dict:
    if not isinstance(resp, dict):
        return {}
    try:
        txt = resp.get("result", {}).get("content", [{}])[0].get("text")
        if isinstance(txt, str) and txt.strip():
            return json.loads(txt)
    except Exception:
        pass
    return resp


def mcp_exec(comp_key: str, tool_slug: str, arguments: dict, account: str = "", timeout: int = 120) -> dict:
    item = {"tool_slug": tool_slug, "arguments": arguments}
    if account:
        item["account"] = account
    return mcp_call(
        comp_key,
        "COMPOSIO_MULTI_EXECUTE_TOOL",
        {
            "sync_response_to_workbench": False,
            "tools": [item],
        },
        timeout=timeout,
    )


def extract_tool_result(resp: dict) -> tuple[bool, dict, str]:
    inner = unwrap_mcp_text(resp)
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
        or json.dumps(inner)[:800]
    )
    return ok, (tool_resp.get("data") or {}), str(err)


def resolve_instagram_account(comp_key: str) -> tuple[str, str, str]:
    resp = mcp_call(
        comp_key,
        "COMPOSIO_MANAGE_CONNECTIONS",
        {"toolkits": [{"name": "instagram", "action": "list"}]},
    )
    inner = unwrap_mcp_text(resp)
    accounts = (
        inner.get("data", {})
        .get("results", {})
        .get("instagram", {})
        .get("accounts", [])
    )
    active = [a for a in accounts if isinstance(a, dict) and str(a.get("status", "")).lower() == "active"]
    if not active:
        raise RuntimeError(f"No active Instagram connection in Composio: {json.dumps(inner)[:500]}")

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
        for acc in active:
            if acc.get("is_default"):
                chosen = acc
                break
    if not chosen:
        chosen = active[0]

    account_id = str(chosen["id"])
    uinfo = chosen.get("user_info") or {}
    ig_user_id = str(uinfo.get("id") or TARGET_IG_USER_ID)
    username = str(uinfo.get("username") or TARGET_IG_USERNAME)

    # Verify live connection via INSTAGRAM_GET_USER_INFO
    info_resp = mcp_exec(comp_key, "INSTAGRAM_GET_USER_INFO", {"ig_user_id": "me"}, account=account_id)
    ok, data, err = extract_tool_result(info_resp)
    if ok and isinstance(data, dict):
        ig_user_id = str(data.get("id") or data.get("user_id") or ig_user_id)
        username = str(data.get("username") or username)
    else:
        print(f"[IG WARN] INSTAGRAM_GET_USER_INFO fallback to connection metadata ({err[:160]})")

    return account_id, ig_user_id, username


def check_url_reachable(url: str) -> bool:
    if not url or not url.startswith("http"):
        return False
    for method in ("HEAD", "GET"):
        headers = {"User-Agent": UA}
        if method == "GET":
            headers["Range"] = "bytes=0-0"
        req = urllib.request.Request(url, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=15) as r:
                if r.status in (200, 206):
                    return True
        except urllib.error.HTTPError as e:
            if e.code in (200, 206):
                return True
            if method == "HEAD" and e.code in (403, 405):
                continue
        except Exception:
            if method == "HEAD":
                continue
            return False
    return False


def match_reel_record(asset: dict, channel: str, epoch_s: int, posted_reels: list[dict]) -> dict | None:
    dl_url = asset.get("browser_download_url") or ""
    for rec in reversed(posted_reels):
        if (rec.get("channel") or "").lower() != channel:
            continue
        if rec.get("video_url") and rec["video_url"] == dl_url:
            return rec

    asset_dt = parse_iso_utc(asset.get("updated_at")) or datetime.fromtimestamp(epoch_s, tz=timezone.utc)
    best_rec = None
    best_diff = 1200.0  # 20 minutes window
    for rec in reversed(posted_reels):
        if (rec.get("channel") or "").lower() != channel:
            continue
        rdt = parse_iso_utc(rec.get("posted_at"))
        if not rdt:
            continue
        diff = abs((rdt - asset_dt).total_seconds())
        if diff < best_diff:
            best_diff = diff
            best_rec = rec
    return best_rec


def select_ig_hashtags(candidate: dict) -> list[str]:
    if (candidate.get("channel") or "").strip().lower() == "fw":
        return ["#FoldedWorld", "#VisualExplainer", "#GlobalEconomy", "#WorldNews", "#SmartNews"]

    cat = (candidate.get("category") or "").strip().lower()
    haystack = f"{candidate.get('title') or ''} {candidate.get('hook') or ''}".lower()

    if cat == "readiness":
        return ["#EmergencyPreparedness", "#PowerOutage", "#GridWatch", "#StormPrep", "#USNews"]
    if cat == "earth":
        return ["#WeatherAlert", "#USWeather", "#ExtremeWeather", "#StormWatch", "#USNews"]
    if cat in ("business", "economy", "personal finance", "markets"):
        return ["#USEconomy", "#PersonalFinance", "#CostOfLiving", "#MarketWatch", "#USNews"]
    if cat in ("innovation", "tech"):
        return ["#TechNews", "#AINews", "#USEconomy", "#Innovation", "#USNews"]
    if cat == "world":
        return ["#WorldNews", "#GlobalMacro", "#Geopolitics", "#GlobalAlert", "#USNews"]

    if any(k in haystack for k in ("storm", "weather", "hurricane", "tornado", "flood", "blackout", "outage", "grid", "wildfire", "freeze")):
        return ["#WeatherAlert", "#PowerOutage", "#GridWatch", "#PublicSafety", "#USNews"]
    return ["#USNews", "#BreakingNews", "#AmericaToday", "#PublicSafety", "#USAlerts"]


def load_ig_learning_context() -> dict:
    ctx = {
        "top_caption_style": "question_hook",
        "top_categories": [],
        "winning_topics": [],
        "losing_patterns": [],
    }
    strat_path = Path("data/winning_strategy.json")
    if strat_path.exists():
        try:
            strat = json.loads(strat_path.read_text(encoding="utf-8-sig"))
            ig_ch = (strat.get("by_channel") or {}).get("instagram") or {}
            glob = strat.get("global") or strat
            top_cap = ig_ch.get("top_caption_style") or glob.get("top_caption_style")
            if top_cap in IG_CAPTION_STYLES:
                ctx["top_caption_style"] = top_cap
            cats = ig_ch.get("top_categories") or glob.get("top_categories") or []
            if isinstance(cats, list):
                ctx["top_categories"] = [str(c).strip().lower() for c in cats if str(c).strip()]
        except Exception:
            pass
    evo_path = Path("data/evolution_memory.json")
    if evo_path.exists():
        try:
            evo = json.loads(evo_path.read_text(encoding="utf-8-sig"))
            ig_evo = (evo.get("channels") or {}).get("instagram") or {}
            if isinstance(ig_evo.get("winning_topics"), list):
                ctx["winning_topics"] = [str(t).strip().lower() for t in ig_evo["winning_topics"] if len(str(t).strip()) >= 4]
            if isinstance(ig_evo.get("losing_patterns"), list):
                ctx["losing_patterns"] = [str(t).strip().lower() for t in ig_evo["losing_patterns"] if len(str(t).strip()) >= 4]
        except Exception:
            pass
    return ctx


def pick_ig_caption_style(learning_ctx: dict) -> str:
    top = learning_ctx.get("top_caption_style")
    if top in IG_CAPTION_STYLES and random.random() < 0.70:
        return top
    pool = [s for s in IG_CAPTION_STYLES if s != top] or list(IG_CAPTION_STYLES)
    return random.choice(pool)


def build_caption(candidate: dict, caption_style: str = "question_hook") -> str:
    title = clean_text(candidate.get("title") or "")
    hook = clean_text(candidate.get("hook") or "")
    narration = clean_text(candidate.get("hook_narration") or "")

    lead = hook if len(hook) >= 20 else title
    if not lead:
        lead = "Breaking U.S. grid & public safety update."
    detail = ""
    if narration and normalize_title(narration) != normalize_title(lead):
        detail = narration
    elif title and normalize_title(title) != normalize_title(lead):
        detail = title

    if caption_style == "stat_shock":
        body = [f"BREAKING: {lead}"]
        if detail:
            body.append(detail)
        body.append("What stands out most to you here?")
    elif caption_style == "debate_split":
        body = [f"{lead} — Smart move or major mistake?"]
        if detail:
            body.append(detail)
        body.append("Drop your take below.")
    elif caption_style == "urgent_alert":
        body = [f"⚠️ ALERT: {lead}"]
        if detail:
            body.append(detail)
        body.append("Here is what U.S. households should watch next.")
    else:  # question_hook
        body = [lead]
        if detail:
            body.append(detail)
        body.append("Most people missed the key detail here. What is your honest take?")

    tags = select_ig_hashtags(candidate)[:5]
    caption = "\n\n".join(body[:3]) + f"\n\n{CTA_LINE}\n\n" + " ".join(tags)
    return caption[:2100]


def count_today_vn(ig_posted: list[dict], now_utc: datetime) -> int:
    today_vn = now_utc.astimezone(VN_TZ).strftime("%Y-%m-%d")
    cnt = 0
    for item in ig_posted:
        dt = parse_iso_utc(item.get("posted_at"))
        if dt and dt.astimezone(VN_TZ).strftime("%Y-%m-%d") == today_vn:
            cnt += 1
    return cnt


def select_candidates(
    ig_posted: list[dict],
    posted_reels: list[dict],
    assets: list[dict],
    ig_source_queue: list[dict] | None = None,
    learning_ctx: dict | None = None,
    folded_world_episodes: list[dict] | None = None,
    max_age_hours: float = 0.0,
    target_episode: str = "",
) -> list[dict]:
    posted_video_urls = set()
    posted_assets = set()
    for p in ig_posted:
        if p.get("video_url"):
            posted_video_urls.add(p["video_url"])
        if p.get("source_video_url"):
            posted_video_urls.add(p["source_video_url"])
        if p.get("asset_name"):
            posted_assets.add(p["asset_name"])
        if p.get("source_asset_name"):
            posted_assets.add(p["source_asset_name"])

    posted_fb_ids = {str(p.get("fb_post_id")) for p in ig_posted if p.get("fb_post_id")}
    posted_story_urls = set()
    for p in ig_posted:
        raw_story = p.get("story_url")
        if raw_story:
            posted_story_urls.add(raw_story)
            clean_story = strip_utm_params(raw_story)
            if clean_story:
                posted_story_urls.add(clean_story)
    posted_titles = {normalize_title(p.get("title", "")) for p in ig_posted if p.get("title")}

    now_utc = datetime.now(timezone.utc)
    priority0: list[dict] = []
    for ep in reversed(folded_world_episodes or []):
        if not isinstance(ep, dict):
            continue
        ep_name = str(ep.get("episode") or "").strip()
        if target_episode and ep_name != target_episode:
            continue
        dt_candidates = [
            d for d in (parse_iso_utc(ep.get("published_at")), parse_iso_utc(ep.get("fb_published_at")))
            if d is not None
        ]
        dt = max(dt_candidates) if dt_candidates else None
        if max_age_hours > 0:
            if dt is None:
                continue
            if (now_utc - dt).total_seconds() > max_age_hours * 3600.0:
                continue
        video_url = str(ep.get("fb_video_url") or "").strip()
        if not video_url and ep_name:
            safe_ep = re.sub(r"[^A-Za-z0-9_.-]+", "_", ep_name)
            video_url = f"https://github.com/{REPO_SLUG}/releases/download/auto-reels-media/{safe_ep}.mp4"
        size = int(ep.get("bytes") or 0)
        if not video_url.startswith("http") or size < 1_000_000:
            continue
        asset_name = urllib.parse.unquote(Path(urllib.parse.urlsplit(video_url).path).name).strip()
        if not asset_name:
            continue

        raw_title = str(ep.get("yt_title") or ep.get("episode") or "").strip()
        title = re.sub(r"(?:\s*#shorts\b)+\s*$", "", raw_title, flags=re.IGNORECASE).strip()
        story_url = strip_utm_params(str(ep.get("article_url") or ""))
        fb_post_id = str(ep.get("fb_post_id") or "").strip()

        if asset_name in posted_assets or video_url in posted_video_urls:
            continue
        if fb_post_id and fb_post_id in posted_fb_ids:
            continue
        if story_url and story_url in posted_story_urls:
            continue
        if title and normalize_title(title) in posted_titles:
            continue

        epoch_s = int(dt.timestamp()) if dt else int(time.time())
        low_title = title.lower()
        if any(k in low_title for k in ("stock", "market", "economy", "bank", "merger", "billion", "trillion", "tariff", "trade")):
            fw_category = "Business"
        elif any(k in low_title for k in ("chip", "nvidia", "ai", "spacex", "tesla", "semiconductor", "tech")):
            fw_category = "Innovation"
        elif any(k in low_title for k in ("war", "europe", "china", "geopolit", "global", "sanction")):
            fw_category = "World"
        else:
            fw_category = "Business"

        priority0.append({
            "priority": 0,
            "channel": "fw",
            "episode": str(ep.get("episode") or "").strip(),
            "asset_name": asset_name,
            "video_url": video_url,
            "ig_cover_url": str(ep.get("ig_cover_url") or "").strip(),
            "ig_thumbnail_used": str(ep.get("ig_thumbnail_used") or "").strip(),
            "size": size,
            "epoch_s": epoch_s,
            "fb_post_id": fb_post_id,
            "story_url": story_url,
            "title": title,
            "category": fw_category,
            "hook": "",
            "hook_narration": "",
            "duration_sec": 0.0,
            "score": 300.0,
        })

    return priority0
    priority1: list[dict] = []

    for item in reversed(ig_source_queue or []):
        if not isinstance(item, dict):
            continue
        name = str(item.get("asset_name") or "").strip()
        low_name = name.lower()
        if not (low_name.startswith("yt_sh_") or low_name.startswith("gn_")) or not low_name.endswith(".mp4"):
            continue
        asset = assets_by_name.get(name)
        if not asset:
            continue
        size = int(asset.get("size") or 0)
        video_url = asset.get("browser_download_url") or ""
        if size < 1_000_000 or not video_url.startswith("http"):
            continue
        title = (item.get("title") or "").strip()
        if name in posted_assets or video_url in posted_video_urls:
            continue
        if title and normalize_title(title) in posted_titles:
            continue

        dt = parse_iso_utc(item.get("created_at")) or parse_iso_utc(asset.get("updated_at"))
        epoch_s = int(dt.timestamp()) if dt else int(time.time())
        priority1.append({
            "priority": 1,
            "channel": "yt_sh" if low_name.startswith("yt_sh_") else "gn",
            "asset_name": name,
            "video_url": video_url,
            "size": size,
            "epoch_s": epoch_s,
            "fb_post_id": "",
            "story_url": "",
            "title": title,
            "category": (item.get("category") or "US & Canada").strip(),
            "hook": (item.get("hook") or "").strip(),
            "hook_narration": "",
            "duration_sec": 0.0,
            "score": 200.0,
        })

    now_ts = time.time()
    priority2: list[dict] = []
    for asset in assets:
        name = asset.get("name") or ""
        m = ASSET_RE.match(name)
        if not m:
            continue
        channel = m.group(1).lower()
        if channel not in ALLOWED_CHANNELS:
            continue
        epoch_s = int(m.group(2))
        size = int(asset.get("size") or 0)
        video_url = asset.get("browser_download_url") or ""
        if size < 1_000_000 or not video_url.startswith("http"):
            continue
        if video_url in posted_video_urls or name in posted_assets:
            continue

        rec = match_reel_record(asset, channel, epoch_s, posted_reels)
        if not rec or (rec.get("channel") or "").lower() not in ALLOWED_CHANNELS:
            continue

        fb_post_id = str(rec.get("post_id") or "")
        story_url = (rec.get("story_url") or "").strip()
        title = (rec.get("title") or "").strip()
        if fb_post_id and fb_post_id in posted_fb_ids:
            continue
        if story_url and story_url in posted_story_urls:
            continue
        if title and normalize_title(title) in posted_titles:
            continue

        age_hours = max(0.0, (now_ts - epoch_s) / 3600.0)
        dur = float(rec.get("duration_sec") or 0.0)
        cat = rec.get("category") or ""

        score = 100.0 - min(age_hours, 72.0) * 1.2
        if rec.get("hook") or rec.get("hook_narration"):
            score += 10.0
        if 20.0 <= dur <= 50.0:
            score += 8.0
        if cat in ("Readiness", "Earth", "US & Canada"):
            score += 10.0
        elif cat == "Business":
            score += 5.0

        if learning_ctx:
            hay = f"{title} {rec.get('hook') or ''} {rec.get('hook_narration') or ''}".lower()
            if cat and cat.lower() in (learning_ctx.get("top_categories") or []):
                score += 8.0
            if any(t in hay for t in (learning_ctx.get("winning_topics") or [])):
                score += 6.0
            if any(p in hay for p in (learning_ctx.get("losing_patterns") or [])):
                score -= 4.0

        priority2.append({
            "priority": 2,
            "channel": channel,
            "asset_name": name,
            "video_url": video_url,
            "size": size,
            "epoch_s": epoch_s,
            "fb_post_id": fb_post_id,
            "story_url": story_url,
            "title": title,
            "category": cat,
            "hook": rec.get("hook") or "",
            "hook_narration": rec.get("hook_narration") or "",
            "duration_sec": dur,
            "score": round(score, 2),
        })

    priority2.sort(key=lambda x: (x["score"], x["epoch_s"]), reverse=True)
    return priority0 + priority1 + priority2


def compute_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest().lower()


def probe_duration_sec(path: Path) -> float | None:
    try:
        res = subprocess.run(
            [
                "ffprobe",
                "-v", "error",
                "-show_entries", "format=duration",
                "-of", "default=noprint_wrappers=1:nokey=1",
                str(path),
            ],
            capture_output=True,
            text=True,
            timeout=20,
        )
        if res.returncode == 0 and res.stdout.strip():
            return float(res.stdout.strip())
    except Exception:
        pass
    return None


def prepare_clean_instagram_video(source_video_url: str, source_asset_name: str, work_dir: Path) -> dict:
    src_path = work_dir / "source.mp4"
    req = urllib.request.Request(source_video_url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=120) as resp, open(src_path, "wb") as out_f:
        while True:
            chunk = resp.read(1024 * 1024)
            if not chunk:
                break
            out_f.write(chunk)

    source_sha256 = compute_sha256(src_path)
    source_size = src_path.stat().st_size
    src_duration = probe_duration_sec(src_path)

    clean_id = f"{int(time.time())}_{random.randint(1000, 9999)}"
    clean_name = f"ig_clean_{clean_id}.mp4"
    clean_path = work_dir / clean_name

    cmd = ["ffmpeg", "-y", "-ss", "0.1", "-i", str(src_path)]
    if src_duration and src_duration > 1.5:
        cmd.extend(["-t", f"{src_duration - 0.2:.3f}"])
    cmd.extend([
        "-map_metadata", "-1",
        "-map_chapters", "-1",
        "-vf", "eq=brightness=0.004:contrast=1.01,scale=1080:1920:force_original_aspect_ratio=decrease,pad=1080:1920:(ow-iw)/2:(oh-ih)/2,setsar=1",
        "-c:v", "libx264",
        "-preset", "veryfast",
        "-crf", "22",
        "-pix_fmt", "yuv420p",
        "-c:a", "aac",
        "-b:a", "128k",
        "-ar", "48000",
        "-ac", "2",
        "-movflags", "+faststart",
        str(clean_path),
    ])
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
    if res.returncode != 0:
        raise RuntimeError(f"FFmpeg originality refresh failed for {source_asset_name}: {res.stderr[-500:]}")

    clean_size = clean_path.stat().st_size
    if clean_size < 100_000:
        raise RuntimeError(f"Cleaned MP4 too small ({clean_size} bytes) for {source_asset_name}")
    clean_sha256 = compute_sha256(clean_path)
    if clean_sha256 == source_sha256:
        raise RuntimeError(f"Cleaned MP4 SHA-256 unchanged for {source_asset_name}")

    return {
        "clean_path": clean_path,
        "clean_name": clean_name,
        "source_sha256": source_sha256,
        "clean_sha256": clean_sha256,
        "source_size": source_size,
        "clean_size": clean_size,
        "src_duration": src_duration,
        "clean_duration": probe_duration_sec(clean_path),
    }


def _gh_headers(gh_tok: str) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {gh_tok}",
        "Accept": "application/vnd.github+json",
        "User-Agent": UA,
    }


def upload_temp_release_asset(mp4_path: Path, asset_name: str, gh_tok: str) -> tuple[int, str]:
    rel_url = f"https://api.github.com/repos/{REPO_SLUG}/releases/tags/{RELEASE_TAG}"
    req = urllib.request.Request(rel_url, headers=_gh_headers(gh_tok))
    with urllib.request.urlopen(req, timeout=30) as r:
        rel_data = json.loads(r.read().decode("utf-8"))
    release_id = int(rel_data["id"])

    upload_url = (
        f"https://uploads.github.com/repos/{REPO_SLUG}/releases/{release_id}/assets"
        f"?name={urllib.parse.quote(asset_name)}"
    )
    data = mp4_path.read_bytes()
    up_req = urllib.request.Request(
        upload_url,
        data=data,
        method="POST",
        headers={
            **_gh_headers(gh_tok),
            "Content-Type": "video/mp4",
            "Content-Length": str(len(data)),
        },
    )
    with urllib.request.urlopen(up_req, timeout=300) as r:
        up_data = json.loads(r.read().decode("utf-8"))
    asset_id = int(up_data["id"])
    dl_url = str(up_data.get("browser_download_url") or f"https://github.com/{REPO_SLUG}/releases/download/{RELEASE_TAG}/{asset_name}")
    return asset_id, dl_url


def delete_release_asset(asset_id: int, asset_name: str, gh_tok: str) -> None:
    del_url = f"https://api.github.com/repos/{REPO_SLUG}/releases/assets/{asset_id}"
    req = urllib.request.Request(del_url, method="DELETE", headers=_gh_headers(gh_tok))
    with urllib.request.urlopen(req, timeout=30):
        pass
    print(f"[IG] Cleaned up temporary release asset: {asset_name}")


def is_rate_limit_error(msg: str) -> bool:
    low = (msg or "").lower()
    return any(k in low for k in ("429", "rate limit", "request limit", "code 4", "error 4", "613", "too many"))


def validate_cover_url(url: str) -> dict:
    if not url or not url.startswith(("http://", "https://")):
        return {"ok": False, "status": 0, "content_type": "", "content_length": None, "reason": "invalid_scheme"}
    for method in ("HEAD", "GET"):
        headers = {"User-Agent": UA}
        if method == "GET":
            headers["Range"] = "bytes=0-0"
        req = urllib.request.Request(url, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=15) as r:
                status = int(r.status)
                ctype = str(r.headers.get("Content-Type") or "").split(";")[0].strip().lower()
                clen_raw = r.headers.get("Content-Length")
                clen = int(clen_raw) if clen_raw and str(clen_raw).isdigit() else None
                if status not in (200, 206):
                    return {"ok": False, "status": status, "content_type": ctype, "content_length": clen, "reason": f"http_{status}"}
                if not ctype.startswith("image/jpeg"):
                    return {"ok": False, "status": status, "content_type": ctype, "content_length": clen, "reason": f"bad_content_type:{ctype}"}
                if clen is not None and clen >= IG_MAX_COVER_BYTES:
                    return {"ok": False, "status": status, "content_type": ctype, "content_length": clen, "reason": f"too_large:{clen}"}
                return {"ok": True, "status": status, "content_type": ctype, "content_length": clen, "reason": "ok"}
        except urllib.error.HTTPError as e:
            if method == "HEAD" and e.code in (403, 405):
                continue
            return {"ok": False, "status": int(e.code), "content_type": "", "content_length": None, "reason": f"http_{e.code}"}
        except Exception as exc:
            if method == "HEAD":
                continue
            return {"ok": False, "status": 0, "content_type": "", "content_length": None, "reason": str(exc)[:120]}
    return {"ok": False, "status": 0, "content_type": "", "content_length": None, "reason": "unreachable"}


def build_reel_media_payload(ig_user_id: str, video_url: str, caption: str, cover_url: str = "") -> dict:
    payload = {
        "ig_user_id": ig_user_id,
        "media_type": "REELS",
        "video_url": video_url,
        "caption": caption,
        "share_to_feed": True,
    }
    clean_cover = (cover_url or "").strip()
    if clean_cover.startswith(("http://", "https://")):
        payload["cover_url"] = clean_cover
    return payload


def resolve_candidate_cover(cand: dict) -> tuple[str, str]:
    cover_url = (cand.get("ig_cover_url") or "").strip()
    thumb_used = (cand.get("ig_thumbnail_used") or "").strip()
    if not cover_url:
        print("[IG] No cover_url recorded for episode; Instagram will use default frame.")
        return "", ""
    is_dedicated = thumb_used.lower() == "thumbnail_ig.jpg" or cover_url.lower().endswith("thumbnail_ig.jpg")
    label = thumb_used or ("thumbnail_ig.jpg" if is_dedicated else "thumbnail.jpg")
    if is_dedicated:
        print(f"[IG] Using dedicated cover: {label} -> {cover_url}")
    else:
        print(f"[IG] Fallback cover: {label} -> {cover_url}")
    v = validate_cover_url(cover_url)
    if not v.get("ok"):
        print(f"[IG WARN] cover_url failed validation ({v}); omitting cover_url")
        return "", ""
    return cover_url, label


def publish_reel(
    comp_key: str,
    account_id: str,
    ig_user_id: str,
    video_url: str,
    caption: str,
    cover_url: str = "",
) -> tuple[str, str]:
    media_payload = build_reel_media_payload(ig_user_id, video_url, caption, cover_url=cover_url)
    ok, cdata, err = False, {}, ""
    for attempt in range(1, 3):
        try:
            create_resp = mcp_exec(
                comp_key,
                "INSTAGRAM_POST_IG_USER_MEDIA",
                media_payload,
                account=account_id,
                timeout=120,
            )
            ok, cdata, err = extract_tool_result(create_resp)
            if ok:
                break
            err_low = err.lower()
            if cover_url and ("cover" in err_low or "image" in err_low or "2207006" in err_low or "2207052" in err_low):
                print(f"[IG WARN] Cover rejected by IG ({err[:180]}); retrying without cover_url...")
                media_payload.pop("cover_url", None)
                cover_url = ""
                continue
            if is_rate_limit_error(err):
                break
            if attempt < 2:
                print(f"[IG WARN] INSTAGRAM_POST_IG_USER_MEDIA attempt {attempt} failed ({err[:180]}); retrying in 10s...")
                time.sleep(10)
        except Exception as exc:
            err = str(exc)
            if attempt < 2:
                print(f"[IG WARN] INSTAGRAM_POST_IG_USER_MEDIA exception ({err[:180]}); retrying in 10s...")
                time.sleep(10)
    if not ok:
        raise RuntimeError(f"INSTAGRAM_POST_IG_USER_MEDIA failed: {err}")

    creation_id = str(cdata.get("id") or cdata.get("creation_id") or "")
    if not creation_id:
        raise RuntimeError(f"Missing creation_id in response: {json.dumps(cdata)[:400]}")
    print(f"[IG] Container created: creation_id={creation_id}")

    # Poll container status until FINISHED (up to ~240s)
    deadline = time.time() + 240
    final_status = ""
    while time.time() < deadline:
        time.sleep(8)
        st_resp = mcp_exec(
            comp_key,
            "INSTAGRAM_GET_POST_STATUS",
            {"creation_id": creation_id},
            account=account_id,
            timeout=60,
        )
        sok, sdata, serr = extract_tool_result(st_resp)
        if not sok:
            print(f"[IG WARN] Status check warning: {serr[:180]}")
            continue
        status_code = str(sdata.get("status_code") or "").upper()
        print(f"[IG] Container status: {status_code or 'UNKNOWN'}")
        if status_code == "FINISHED":
            final_status = status_code
            break
        if status_code in ("ERROR", "EXPIRED"):
            raise RuntimeError(f"Container failed with status={status_code}: {json.dumps(sdata)[:300]}")
    if final_status != "FINISHED":
        raise RuntimeError(f"Container did not reach FINISHED within 240s (creation_id={creation_id})")

    pok, pdata, perr = False, {}, ""
    for attempt in range(1, 3):
        try:
            pub_resp = mcp_exec(
                comp_key,
                "INSTAGRAM_POST_IG_USER_MEDIA_PUBLISH",
                {
                    "ig_user_id": ig_user_id,
                    "creation_id": creation_id,
                    "max_wait_seconds": 60,
                    "poll_interval_seconds": 5,
                },
                account=account_id,
                timeout=150,
            )
            pok, pdata, perr = extract_tool_result(pub_resp)
            if pok or is_rate_limit_error(perr):
                break
            if attempt < 2:
                print(f"[IG WARN] INSTAGRAM_POST_IG_USER_MEDIA_PUBLISH attempt {attempt} failed ({perr[:180]}); retrying in 10s...")
                time.sleep(10)
        except Exception as exc:
            perr = str(exc)
            if attempt < 2:
                print(f"[IG WARN] INSTAGRAM_POST_IG_USER_MEDIA_PUBLISH exception ({perr[:180]}); retrying in 10s...")
                time.sleep(10)
    if not pok:
        raise RuntimeError(f"INSTAGRAM_POST_IG_USER_MEDIA_PUBLISH failed: {perr}")

    media_id = str(pdata.get("id") or "")
    return creation_id, media_id


def _persist_ig_posted(ig_posted_path: Path, ig_posted: list[dict]) -> None:
    try:
        from cleanup_storage import prune_timestamped_records
        ig_posted = prune_timestamped_records(ig_posted, ts_keys=("posted_at",), retention_days=90, max_items=1000)
    except Exception:
        ig_posted = ig_posted[-1000:]
    ig_posted_path.parent.mkdir(parents=True, exist_ok=True)
    ig_posted_path.write_text(json.dumps(ig_posted, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def main():
    try:
        from ops_rules import get_paused_account_groups
    except Exception as _ops_exc:
        print(f"[OPS_RULES ERROR] Failed to import ops_rules ({_ops_exc}); failing closed on acc1 and instagram.")

        def get_paused_account_groups(*args, **kwargs):
            return {"acc1", "instagram"}
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="Verify Composio @mwnwire and preview Reel without publishing")
    ap.add_argument("--no-jitter", action="store_true", help="Skip 1-12 min random jitter")
    ap.add_argument("--max-per-run", type=int, default=1, help="Max Reels to publish in this run (capped by IG_MAX_PER_DAY)")
    ap.add_argument(
        "--max-age-hours",
        type=float,
        default=0.0,
        help="Only consider Folded World episodes published within the last N hours (0 = no limit)",
    )
    ap.add_argument(
        "--episode",
        default="",
        help="Optional exact Folded World episode name to publish",
    )
    ap.add_argument(
        "--test-cover-url",
        default="",
        help="Create an unpublished Reels container with cover_url and wait for FINISHED (does not publish)",
    )
    args = ap.parse_args()

    # NOTE: Instagram (@mwnwire) is NOT linked to Cluster 1 (acc1) Facebook / Meta Accounts Center;
    # it only shares the Composio workspace API key (COMPOSIO_API_KEY, or optional IG_COMPOSIO_API_KEY).
    # Gate ONLY on clusters.instagram in data/ops_rules.json — NEVER on acc1.
    dedicated_ig_key = os.environ.get("IG_COMPOSIO_API_KEY", "").strip()
    force_ig = os.environ.get("FORCE_INSTAGRAM", "").strip().lower() in ("1", "true", "yes")
    ig_paused = "instagram" in get_paused_account_groups()
    if ig_paused and not force_ig and not args.dry_run:
        print("[OPS_RULES] Instagram (@mwnwire) is paused under clusters.instagram in ops_rules.json (set FORCE_INSTAGRAM=true to override).")
        return

    comp_key = (dedicated_ig_key or os.environ.get("COMPOSIO_API_KEY") or "").strip()
    if not comp_key and not args.dry_run:
        raise RuntimeError("COMPOSIO_API_KEY is missing")

    ig_posted_path = Path("data/ig_posted.json")
    ig_posted = json.loads(ig_posted_path.read_text(encoding="utf-8-sig")) if ig_posted_path.exists() else []
    posted_reels: list[dict] = []
    for rel_path in (Path("data/posted_reels.json"), Path("data/posted_reels_acc2.json")):
        if rel_path.exists():
            try:
                loaded = json.loads(rel_path.read_text(encoding="utf-8-sig"))
                if isinstance(loaded, list):
                    posted_reels.extend(x for x in loaded if isinstance(x, dict))
            except Exception as exc:
                print(f"[IG WARN] Could not load {rel_path}: {exc}")

    ig_source_queue: list[dict] = []
    if IG_SOURCE_QUEUE_PATH.exists():
        try:
            loaded = json.loads(IG_SOURCE_QUEUE_PATH.read_text(encoding="utf-8-sig"))
            if isinstance(loaded, list):
                ig_source_queue = [x for x in loaded if isinstance(x, dict)]
        except Exception as exc:
            print(f"[IG WARN] Could not load {IG_SOURCE_QUEUE_PATH}: {exc}")

    folded_world_episodes: list[dict] = []
    if FOLDED_WORLD_EPISODES_PATH.exists():
        try:
            loaded = json.loads(FOLDED_WORLD_EPISODES_PATH.read_text(encoding="utf-8-sig"))
            if isinstance(loaded, list):
                folded_world_episodes = [x for x in loaded if isinstance(x, dict)]
        except Exception as exc:
            print(f"[IG WARN] Could not load {FOLDED_WORLD_EPISODES_PATH}: {exc}")

    if args.test_cover_url:
        if not comp_key:
            raise RuntimeError("COMPOSIO_API_KEY is missing")
        account_id, ig_user_id, username = resolve_instagram_account(comp_key)
        print(f"[IG TEST-COVER] Composio connected: account={account_id} | username=@{username} | ig_user_id={ig_user_id}")
        test_cover_url = args.test_cover_url.strip()
        v = validate_cover_url(test_cover_url)
        print(f"[IG TEST-COVER] validate_cover_url={json.dumps(v, ensure_ascii=False)}")
        if not v.get("ok"):
            raise RuntimeError(f"cover_url failed validation: {v}")
        test_video_url = ""
        for ep in reversed(folded_world_episodes):
            vurl = str(ep.get("fb_video_url") or "").strip()
            if vurl.startswith("http") and check_url_reachable(vurl):
                test_video_url = vurl
                break
        if not test_video_url:
            raise RuntimeError("No reachable Folded World video_url found in data/folded_world_episodes.json")
        media_payload = build_reel_media_payload(
            ig_user_id,
            test_video_url,
            "Cover URL container verification test (unpublished)",
            cover_url=test_cover_url,
        )
        print(f"[IG TEST-COVER] media_payload={json.dumps(media_payload, ensure_ascii=False)}")
        create_resp = mcp_exec(
            comp_key,
            "INSTAGRAM_POST_IG_USER_MEDIA",
            media_payload,
            account=account_id,
            timeout=120,
        )
        ok, cdata, err = extract_tool_result(create_resp)
        if not ok:
            raise RuntimeError(f"INSTAGRAM_POST_IG_USER_MEDIA failed: {err}")
        creation_id = str(cdata.get("id") or cdata.get("creation_id") or "")
        if not creation_id:
            raise RuntimeError(f"Missing creation_id in response: {json.dumps(cdata)[:400]}")
        print(f"[IG TEST-COVER] Container created: creation_id={creation_id}")
        deadline = time.time() + 180
        final_status = ""
        while time.time() < deadline:
            time.sleep(8)
            st_resp = mcp_exec(
                comp_key,
                "INSTAGRAM_GET_POST_STATUS",
                {"creation_id": creation_id},
                account=account_id,
                timeout=60,
            )
            sok, sdata, serr = extract_tool_result(st_resp)
            if not sok:
                print(f"[IG TEST-COVER WARN] Status check warning: {serr[:180]}")
                continue
            status_code = str(sdata.get("status_code") or "").upper()
            print(f"[IG TEST-COVER] Container status: {status_code or 'UNKNOWN'}")
            if status_code == "FINISHED":
                final_status = status_code
                break
            if status_code in ("ERROR", "EXPIRED"):
                raise RuntimeError(f"Container failed with status={status_code}: {json.dumps(sdata)[:300]}")
        if final_status != "FINISHED":
            raise RuntimeError(f"Container did not reach FINISHED within 180s (creation_id={creation_id})")
        print("[IG TEST-COVER] SUCCESS: container reached FINISHED with cover_url. Skipping publish (no post made to @mwnwire).")
        return

    now_utc = datetime.now(timezone.utc)
    today_count = count_today_vn(ig_posted, now_utc)
    remaining = max(0, IG_MAX_PER_DAY - today_count)
    print(f"[IG] Daily quota: {today_count}/{IG_MAX_PER_DAY} posted today (VN). Remaining: {remaining}")
    if remaining <= 0 and not args.dry_run:
        print("[IG] Daily cap reached. Exiting cleanly.")
        return

    account_id, ig_user_id, username = "", "", TARGET_IG_USERNAME
    if comp_key:
        account_id, ig_user_id, username = resolve_instagram_account(comp_key)
        print(f"[IG] Composio connected: account={account_id} | username=@{username} | ig_user_id={ig_user_id}")
    else:
        print("[IG DRY-RUN] COMPOSIO_API_KEY not set; skipping Composio auth check.")

    learning_ctx = load_ig_learning_context()
    assets: list[dict] = []
    candidates = select_candidates(
        ig_posted,
        posted_reels,
        assets,
        ig_source_queue,
        learning_ctx=learning_ctx,
        folded_world_episodes=folded_world_episodes,
        max_age_hours=args.max_age_hours,
        target_episode=args.episode.strip(),
    )
    if not candidates:
        print("[IG] No eligible new Folded World episodes found in data/folded_world_episodes.json. Exiting cleanly.")
        return

    target_count = min(max(1, args.max_per_run), remaining if remaining > 0 else 1, len(candidates))
    selected = []
    for cand in candidates:
        if check_url_reachable(cand["video_url"]):
            selected.append(cand)
            if len(selected) >= target_count:
                break
        else:
            print(f"[IG WARN] Unreachable video URL, skipping: {cand['video_url']}")

    if not selected:
        print("[IG] No reachable video URLs among candidates. Exiting cleanly.")
        return

    if args.dry_run:
        for idx, cand in enumerate(selected, 1):
            cap_style = pick_ig_caption_style(learning_ctx)
            caption = build_caption(cand, caption_style=cap_style)
            cover_url, thumb_used = resolve_candidate_cover(cand)
            media_payload = build_reel_media_payload(
                ig_user_id or TARGET_IG_USER_ID,
                cand["video_url"],
                caption,
                cover_url=cover_url,
            )
            print(f"\n[IG DRY-RUN #{idx}] priority={cand.get('priority')} | channel={cand['channel']} | score={cand['score']} | caption_style={cap_style} | asset={cand['asset_name']}")
            print(f"[IG DRY-RUN #{idx}] video_url={cand['video_url']}")
            print(f"[IG DRY-RUN #{idx}] cover_url={cover_url or '(none)'} | ig_thumbnail_used={thumb_used or '(none)'}")
            print(f"[IG DRY-RUN #{idx}] title={cand['title']}")
            print(f"[IG DRY-RUN #{idx}] media_payload={json.dumps(media_payload, ensure_ascii=False)}")
            with tempfile.TemporaryDirectory(prefix="ig_dryrun_") as tmpdir:
                cleaned = prepare_clean_instagram_video(cand["video_url"], cand["asset_name"], Path(tmpdir))
                print(
                    f"[IG DRY-RUN #{idx}] FFmpeg clean={cleaned['clean_name']} | "
                    f"src_sha={cleaned['source_sha256'][:12]} -> clean_sha={cleaned['clean_sha256'][:12]} | "
                    f"size={cleaned['source_size']} -> {cleaned['clean_size']} bytes | "
                    f"dur={cleaned['src_duration']} -> {cleaned['clean_duration']}s"
                )
            print(f"[IG DRY-RUN #{idx}] caption ({len(caption)} chars):\n{caption}")
        print("\n[IG] Dry-run complete. Skipping sleep and publish.")
        return

    gh_tok = (os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN") or "").strip()
    if not gh_tok:
        raise RuntimeError("GH_TOKEN or GITHUB_TOKEN is required to upload temporary cleaned Reel to GitHub Release.")

    if not args.no_jitter:
        wait_s = random.randint(60, 720)
        print(f"[IG] Natural jitter sleep {wait_s}s (~{wait_s/60:.1f}m) before publishing...")
        time.sleep(wait_s)

    published_any = False
    for cand in selected:
        cap_style = pick_ig_caption_style(learning_ctx)
        caption = build_caption(cand, caption_style=cap_style)
        print(f"[IG] Publishing P{cand.get('priority')} {cand['asset_name']} ({cand['channel'].upper()}, style={cap_style}) -> @{username}")
        try:
            with tempfile.TemporaryDirectory(prefix="ig_clean_") as tmpdir:
                cleaned = prepare_clean_instagram_video(cand["video_url"], cand["asset_name"], Path(tmpdir))
                print(
                    f"[IG] FFmpeg clean={cleaned['clean_name']} | "
                    f"sha={cleaned['source_sha256'][:10]}->{cleaned['clean_sha256'][:10]}"
                )
                temp_asset_id, clean_video_url = upload_temp_release_asset(
                    cleaned["clean_path"], cleaned["clean_name"], gh_tok
                )
                print(f"[IG] Uploaded temp asset: {clean_video_url}")
                try:
                    cover_url, thumb_used = resolve_candidate_cover(cand)
                    creation_id, media_id = publish_reel(
                        comp_key,
                        account_id,
                        ig_user_id,
                        clean_video_url,
                        caption,
                        cover_url=cover_url,
                    )
                finally:
                    try:
                        delete_release_asset(temp_asset_id, cleaned["clean_name"], gh_tok)
                    except Exception as del_exc:
                        print(f"[IG WARN] Could not delete temp asset {cleaned['clean_name']}: {del_exc}")

            print(f"[IG] Published Reel! ig_media_id={media_id} | creation_id={creation_id}")
            ig_posted.append({
                "ig_media_id": media_id,
                "creation_id": creation_id,
                "composio_account": account_id,
                "username": username,
                "channel": cand["channel"],
                "source_priority": cand.get("priority", 2),
                "fb_post_id": cand["fb_post_id"],
                "asset_name": cand["asset_name"],
                "clean_asset_name": cleaned["clean_name"],
                "source_sha256": cleaned["source_sha256"],
                "clean_sha256": cleaned["clean_sha256"],
                "video_url": cand["video_url"],
                "cover_url": cover_url,
                "ig_thumbnail_used": thumb_used,
                "story_url": cand["story_url"],
                "title": cand["title"],
                "category": cand["category"],
                "caption_style": cap_style,
                "hook": cand.get("hook") or "",
                "hook_narration": cand.get("hook_narration") or "",
                "duration_sec": round(float(cleaned.get("clean_duration") or cand.get("duration_sec") or 0.0), 2),
                "caption": caption,
                "posted_at": datetime.now(timezone.utc).isoformat(),
            })
            published_any = True
            _persist_ig_posted(ig_posted_path, ig_posted)
            print("[IG] Persisted data/ig_posted.json after publish.")
        except Exception as e:
            err_msg = str(e)
            if is_rate_limit_error(err_msg):
                print(f"[IG RATE-LIMIT] Stopping safely without crashing: {err_msg[:300]}")
                break
            print(f"[IG ERROR] Failed to publish {cand['asset_name']} (safe catch): {err_msg[:400]}")
            continue

    if published_any:
        _persist_ig_posted(ig_posted_path, ig_posted)
        print("[IG] Updated data/ig_posted.json.")


if __name__ == "__main__":
    main()
