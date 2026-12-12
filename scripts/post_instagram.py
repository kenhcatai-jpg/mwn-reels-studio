#!/usr/bin/env python3
"""
Automated Instagram Reels Publisher (@mwnwire) via Composio MCP for MWN.
Selects top-quality rendered 9:16 Reels strictly from the mwn (Meridian World News) channel hosted on
GitHub Release (reels-media), applies natural random jitter (1-12 min),
deduplicates via data/ig_posted.json, and handles IG API rate limits safely.
"""
import argparse
import json
import os
import random
import re
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

IG_MAX_PER_DAY = 2
TARGET_IG_USERNAME = "mwnwire"
TARGET_IG_USER_ID = "29548820724745424"
ALLOWED_CHANNELS = ("mwn",)
REPO_SLUG = "kenhcatai-jpg/mwn-reels-studio"
RELEASE_TAG = "reels-media"
COMP_URL = "https://connect.composio.dev/mcp"
UA = "Mozilla/5.0 (compatible; MWN-IG-Publisher/1.0; +https://mwnwire.live)"
VN_TZ = timezone(timedelta(hours=7))

CTA_LINE = "Full report & live 50-state outage tracker → Link in bio (mwnwire.live)"
CORE_HASHTAGS = [
    "#USNews",
    "#WeatherAlert",
    "#PowerOutage",
    "#GridWatch",
    "#EmergencyPreparedness",
]
CATEGORY_HASHTAGS = {
    "Readiness": ["#GridResilience", "#StormPrep", "#BreakingNews"],
    "Earth": ["#USWeather", "#ExtremeWeather", "#ClimateWatch"],
    "Business": ["#USEconomy", "#EnergyGrid", "#MarketWatch"],
    "US & Canada": ["#BreakingNews", "#AmericaToday", "#PublicSafety"],
    "World": ["#WorldNews", "#GlobalAlert", "#BreakingNews"],
}

ASSET_RE = re.compile(r"^(mwn)_(\d+)\.mp4$", re.IGNORECASE)
URL_RE = re.compile(r"https?://\S+", re.IGNORECASE)


def normalize_title(title: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (title or "").lower()).strip()


def clean_text(text: str) -> str:
    s = URL_RE.sub("", text or "")
    s = s.replace("â€™", "'").replace("â€œ", '"').replace("â€\x9d", '"').replace("â€”", "—")
    s = re.sub(r"\s+", " ", s).strip()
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


def fetch_release_assets() -> list[dict]:
    url = f"https://api.github.com/repos/{REPO_SLUG}/releases/tags/{RELEASE_TAG}"
    headers = {"User-Agent": UA, "Accept": "application/vnd.github+json"}
    gh_tok = (os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN") or "").strip()
    if gh_tok:
        headers["Authorization"] = f"Bearer {gh_tok}"
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=25) as r:
        data = json.loads(r.read().decode("utf-8"))
    return data.get("assets") or []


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


def build_caption(candidate: dict) -> str:
    title = clean_text(candidate.get("title") or "")
    hook = clean_text(candidate.get("hook") or "")
    narration = clean_text(candidate.get("hook_narration") or "")

    lines = []
    lead = hook if len(hook) >= 20 else title
    if lead:
        lines.append(lead)
    if narration and normalize_title(narration) != normalize_title(lead):
        lines.append(narration)
    elif title and normalize_title(title) != normalize_title(lead):
        lines.append(title)

    if not lines:
        lines.append("Breaking U.S. grid & public safety update.")

    cat = candidate.get("category") or ""
    extra_tags = CATEGORY_HASHTAGS.get(cat, ["#BreakingNews", "#AmericaToday"])
    tags = []
    for t in CORE_HASHTAGS + extra_tags:
        if t not in tags:
            tags.append(t)
        if len(tags) >= 8:
            break

    caption = "\n".join(lines[:3]) + f"\n\n{CTA_LINE}\n\n" + " ".join(tags)
    return caption[:2100]


def count_today_vn(ig_posted: list[dict], now_utc: datetime) -> int:
    today_vn = now_utc.astimezone(VN_TZ).strftime("%Y-%m-%d")
    cnt = 0
    for item in ig_posted:
        dt = parse_iso_utc(item.get("posted_at"))
        if dt and dt.astimezone(VN_TZ).strftime("%Y-%m-%d") == today_vn:
            cnt += 1
    return cnt


def select_candidates(ig_posted: list[dict], posted_reels: list[dict], assets: list[dict]) -> list[dict]:
    posted_video_urls = {p.get("video_url") for p in ig_posted if p.get("video_url")}
    posted_assets = {p.get("asset_name") for p in ig_posted if p.get("asset_name")}
    posted_fb_ids = {str(p.get("fb_post_id")) for p in ig_posted if p.get("fb_post_id")}
    posted_story_urls = {p.get("story_url") for p in ig_posted if p.get("story_url")}
    posted_titles = {normalize_title(p.get("title", "")) for p in ig_posted if p.get("title")}

    now_ts = time.time()
    candidates = []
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

        candidates.append({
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

    candidates.sort(key=lambda x: (x["score"], x["epoch_s"]), reverse=True)
    return candidates


def is_rate_limit_error(msg: str) -> bool:
    low = (msg or "").lower()
    return any(k in low for k in ("429", "rate limit", "request limit", "code 4", "error 4", "613", "too many"))


def publish_reel(comp_key: str, account_id: str, ig_user_id: str, video_url: str, caption: str) -> tuple[str, str]:
    create_resp = mcp_exec(
        comp_key,
        "INSTAGRAM_POST_IG_USER_MEDIA",
        {
            "ig_user_id": ig_user_id,
            "media_type": "REELS",
            "video_url": video_url,
            "caption": caption,
            "share_to_feed": True,
        },
        account=account_id,
        timeout=120,
    )
    ok, cdata, err = extract_tool_result(create_resp)
    if not ok:
        raise RuntimeError(f"INSTAGRAM_POST_IG_USER_MEDIA failed: {err}")

    creation_id = str(cdata.get("id") or cdata.get("creation_id") or "")
    if not creation_id:
        raise RuntimeError(f"Missing creation_id in response: {json.dumps(cdata)[:400]}")
    print(f"[IG] Container created: creation_id={creation_id}")

    # Poll container status until FINISHED (up to ~180s)
    deadline = time.time() + 180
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
            break
        if status_code in ("ERROR", "EXPIRED"):
            raise RuntimeError(f"Container failed with status={status_code}: {json.dumps(sdata)[:300]}")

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
    if not pok:
        raise RuntimeError(f"INSTAGRAM_POST_IG_USER_MEDIA_PUBLISH failed: {perr}")

    media_id = str(pdata.get("id") or "")
    return creation_id, media_id


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="Verify Composio @mwnwire and preview Reel without publishing")
    ap.add_argument("--no-jitter", action="store_true", help="Skip 1-12 min random jitter")
    ap.add_argument("--max-per-run", type=int, default=1, help="Max Reels to publish in this run (capped by IG_MAX_PER_DAY)")
    args = ap.parse_args()

    comp_key = (os.environ.get("IG_COMPOSIO_API_KEY") or os.environ.get("COMPOSIO_API_KEY") or "").strip()
    if not comp_key:
        raise RuntimeError("COMPOSIO_API_KEY is missing")

    ig_posted_path = Path("data/ig_posted.json")
    ig_posted = json.loads(ig_posted_path.read_text(encoding="utf-8-sig")) if ig_posted_path.exists() else []
    posted_reels_path = Path("data/posted_reels.json")
    posted_reels = json.loads(posted_reels_path.read_text(encoding="utf-8-sig")) if posted_reels_path.exists() else []

    now_utc = datetime.now(timezone.utc)
    today_count = count_today_vn(ig_posted, now_utc)
    remaining = max(0, IG_MAX_PER_DAY - today_count)
    print(f"[IG] Daily quota: {today_count}/{IG_MAX_PER_DAY} posted today (VN). Remaining: {remaining}")
    if remaining <= 0 and not args.dry_run:
        print("[IG] Daily cap reached. Exiting cleanly.")
        return

    account_id, ig_user_id, username = resolve_instagram_account(comp_key)
    print(f"[IG] Composio connected: account={account_id} | username=@{username} | ig_user_id={ig_user_id}")

    assets = fetch_release_assets()
    candidates = select_candidates(ig_posted, posted_reels, assets)
    if not candidates:
        print("[IG] No eligible new Reels found from mwn.")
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
            caption = build_caption(cand)
            print(f"\n[IG DRY-RUN #{idx}] channel={cand['channel']} | score={cand['score']} | asset={cand['asset_name']}")
            print(f"[IG DRY-RUN #{idx}] video_url={cand['video_url']}")
            print(f"[IG DRY-RUN #{idx}] title={cand['title']}")
            print(f"[IG DRY-RUN #{idx}] caption ({len(caption)} chars):\n{caption}")
        print("\n[IG] Dry-run complete. Skipping sleep and publish.")
        return

    if not args.no_jitter:
        wait_s = random.randint(60, 720)
        print(f"[IG] Natural jitter sleep {wait_s}s (~{wait_s/60:.1f}m) before publishing...")
        time.sleep(wait_s)

    published_any = False
    for cand in selected:
        caption = build_caption(cand)
        print(f"[IG] Publishing {cand['asset_name']} ({cand['channel'].upper()}) -> @{username}")
        try:
            creation_id, media_id = publish_reel(comp_key, account_id, ig_user_id, cand["video_url"], caption)
            print(f"[IG] Published Reel! ig_media_id={media_id} | creation_id={creation_id}")
            ig_posted.append({
                "ig_media_id": media_id,
                "creation_id": creation_id,
                "composio_account": account_id,
                "username": username,
                "channel": cand["channel"],
                "fb_post_id": cand["fb_post_id"],
                "asset_name": cand["asset_name"],
                "video_url": cand["video_url"],
                "story_url": cand["story_url"],
                "title": cand["title"],
                "category": cand["category"],
                "caption": caption,
                "posted_at": datetime.now(timezone.utc).isoformat(),
            })
            published_any = True
        except Exception as e:
            err_msg = str(e)
            if is_rate_limit_error(err_msg):
                print(f"[IG RATE-LIMIT] Stopping safely without crashing: {err_msg[:300]}")
                break
            print(f"[IG ERROR] Failed to publish {cand['asset_name']} (safe catch): {err_msg[:400]}")
            continue

    if published_any:
        try:
            from cleanup_storage import prune_timestamped_records
            ig_posted = prune_timestamped_records(ig_posted, ts_keys=("posted_at",), retention_days=90, max_items=1000)
        except Exception:
            ig_posted = ig_posted[-1000:]
        ig_posted_path.parent.mkdir(parents=True, exist_ok=True)
        ig_posted_path.write_text(json.dumps(ig_posted, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        print("[IG] Updated data/ig_posted.json.")


if __name__ == "__main__":
    main()
