#!/usr/bin/env python3
"""
End-to-End 3-Channel US News Reels Auto-Publisher (100% Hands-Free on GitHub Actions).
1. Pulls fresh full articles from https://kenhcatai-jpg.github.io/
2. Picks a random unpublished story & A/B caption/comment format weighted by data/winning_strategy.json
3. Generates 3 distinct English scripts + Kokoro-ONNX 3-voice WAV + 1080x1920 MP4
4. Uploads each MP4 to the public GitHub Release 'reels-media' to obtain an instant HTTPS video URL
5. Publishes native Reels via Composio MCP (FACEBOOK_PUBLISH_PAGE_REEL + FACEBOOK_CREATE_COMMENT)
   and logs every post to data/posted_reels.json for the 3-day Top-3 optimizer.
"""
import argparse, json, os, random, re, subprocess, time, urllib.request
from datetime import datetime, timezone
from pathlib import Path

UA = "Mozilla/5.0 (compatible; Google-Agent; +https://developers.google.com/crawling/docs/crawlers-fetchers/google-agent)"
SITE_BASE = "https://kenhcatai-jpg.github.io"
COMP_URL = "https://connect.composio.dev/mcp"
REPO_SLUG = "kenhcatai-jpg/mwn-reels-studio"
RELEASE_TAG = "reels-media"


def fetch_json(url: str):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.loads(r.read().decode("utf-8"))


def mcp_exec(comp_key: str, tool_slug: str, arguments: dict):
    payload = json.dumps({
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": "COMPOSIO_MULTI_EXECUTE_TOOL", "arguments": {"tools": [{"tool_slug": tool_slug, "arguments": arguments}]}}
    }).encode("utf-8")
    req = urllib.request.Request(COMP_URL, data=payload, method="POST", headers={
        "x-consumer-api-key": comp_key,
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
        "User-Agent": UA,
    })
    with urllib.request.urlopen(req, timeout=60) as r:
        raw = r.read().decode("utf-8", errors="ignore")
    for line in raw.splitlines():
        if line.startswith("data: "):
            return json.loads(line[6:])
    return {"raw": raw}


def upload_mp4_to_release(mp4_path: Path) -> str:
    """Uploads MP4 to GitHub Release 'reels-media' using gh CLI and returns public HTTPS download URL."""
    # Ensure release exists
    chk = subprocess.run(["gh", "release", "view", RELEASE_TAG, "--repo", REPO_SLUG], capture_output=True, text=True)
    if chk.returncode != 0:
        subprocess.run(
            ["gh", "release", "create", RELEASE_TAG, "--repo", REPO_SLUG, "--title", "Auto Reels Media", "--notes", "Automated rendered Reels storage"],
            check=True,
        )
    subprocess.run(
        ["gh", "release", "upload", RELEASE_TAG, str(mp4_path), "--repo", REPO_SLUG, "--clobber"],
        check=True,
    )
    return f"https://github.com/{REPO_SLUG}/releases/download/{RELEASE_TAG}/{mp4_path.name}"


def build_channel_script(channel_key: str, story: dict, report: dict) -> dict:
    paras = report.get("paragraphs", [])
    p0 = paras[0] if paras else (story.get("summary") or story["title"])
    p1 = paras[1] if len(paras) > 1 else story.get("summary") or p0
    pts = [p[:92].rsplit(" ", 1)[0] + "." for p in (paras[1:4] if len(paras) >= 4 else [p0, p1, story["title"]])]
    while len(pts) < 3:
        pts.append("Follow live updates and reader debate on MWN.")

    if channel_key == "mwn":
        kicker, heading, callout = "GLOBAL BRIEFING", "3 KEY TAKEAWAYS", "Why It Matters Globally"
        outro = "Read the full report at Meridian World News."
    elif channel_key == "aw":
        kicker, heading, callout = "U.S. MARKET FLASH", "WHAT IT MEANS FOR YOU", "Direct Impact on Americans"
        outro = "Follow The American Wire for daily U.S. updates."
    else:
        kicker, heading, callout = "USFD DISPATCH ALERT", "3 THINGS TO WATCH NOW", "Readiness & Security Impact"
        outro = "Full briefing on MWN and backup gear at EleSurvivor."

    return {
        "channel": channel_key,
        "source": story["source"],
        "image": story.get("image", ""),
        "scenes": [
            {"type": "hook", "duration": 4.0, "kicker": kicker, "headline": story["title"][:84], "narration": p0[:160]},
            {"type": "evidence", "duration": 4.0, "quote": story.get("summary") or p0[:160], "callout": callout, "narration": p1[:160]},
            {"type": "points", "duration": 4.5, "heading": heading, "points": pts[:3], "narration": "Here are three key points everyone is watching on this story right now."},
            {"type": "outro", "duration": 2.5, "narration": outro}
        ]
    }


def pick_style(strategy: dict, key: str, top_key: str) -> tuple[str, str]:
    styles = strategy[key]
    top = strategy.get(top_key)
    if top in styles and random.random() < 0.60:
        chosen = top
    else:
        chosen = random.choice(list(styles.keys()))
    return chosen, styles[chosen]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--channels", default="mwn,aw,usfd")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--jitter-max-sec", type=int, default=0)
    args = ap.parse_args()

    if args.jitter_max_sec > 0 and not args.dry_run:
        wait_s = random.randint(0, args.jitter_max_sec)
        print(f"Applying random US-peak jitter: sleeping {wait_s}s...")
        time.sleep(wait_s)

    channels = json.loads(Path("channels.json").read_text(encoding="utf-8"))
    strategy = json.loads(Path("data/winning_strategy.json").read_text(encoding="utf-8"))
    posted_path = Path("data/posted_reels.json")
    posted = json.loads(posted_path.read_text(encoding="utf-8")) if posted_path.exists() else []

    news = fetch_json(f"{SITE_BASE}/data/news.json")
    reports = fetch_json(f"{SITE_BASE}/data/articles.json")
    slugs = fetch_json(f"{SITE_BASE}/data/slugs.json")

    eligible = [a for a in news.get("articles", []) if a["url"] in reports and a.get("image")]
    print(f"Eligible full stories with real photos: {len(eligible)}")

    comp_key = os.environ.get("COMPOSIO_API_KEY", "").strip()
    out_dir = Path("out")
    out_dir.mkdir(exist_ok=True)

    for ck in [c.strip() for c in args.channels.split(",") if c.strip()]:
        ch = channels[ck]
        already_urls = {p["story_url"] for p in posted if p.get("channel") == ck}
        pool = [a for a in eligible if a["url"] not in already_urls] or eligible
        story = random.choice(pool[:12])
        report = reports[story["url"]]
        article_url = f"{SITE_BASE}/{slugs.get(story['url'], '')}" if story["url"] in slugs else SITE_BASE

        script = build_channel_script(ck, story, report)
        script_path = out_dir / f"{ck}_auto_script.json"
        script_path.write_text(json.dumps(script, indent=2, ensure_ascii=False), encoding="utf-8")

        cap_name, cap_tpl = pick_style(strategy, "caption_styles", "top_caption_style")
        com_name, com_tpl = pick_style(strategy, "comment_styles", "top_comment_style")
        cat_tag = re.sub(r"[^A-Za-z0-9]", "", story["category"]) or "News"
        caption = cap_tpl.format(headline=story["title"], summary=story.get("summary", ""), cat_tag=cat_tag)
        first_comment = com_tpl.format(article_url=article_url)

        print(f"[{ck.upper()}] Selected: {story['title'][:70]}")
        print(f"  Voice: {ch['kokoro_voice']} | CaptionStyle: {cap_name} | CommentStyle: {com_name}")

        if args.dry_run:
            continue

        subprocess.run(["python3", "scripts/tts_kokoro.py", "--download-models", "--script", str(script_path),
                        "--voice", ch["kokoro_voice"], "--speed", str(ch["kokoro_speed"]), "--out-dir", "out"], check=True)
        wav_path = out_dir / f"{ck}_narration.wav"
        timings = json.loads((out_dir / f"{ck}_timings.json").read_text())
        for sc, tm in zip(script["scenes"], timings["scenes"]):
            sc["duration"] = tm["duration"]
        script_path.write_text(json.dumps(script, indent=2, ensure_ascii=False), encoding="utf-8")

        mp4_path = out_dir / f"{ck}_{int(time.time())}.mp4"
        subprocess.run(["python3", "scripts/render_reel.py", "--channel", ck, "--script", str(script_path),
                        "--audio", str(wav_path), "--out", str(mp4_path)], check=True)

        if comp_key and os.environ.get("GH_TOKEN"):
            video_url = upload_mp4_to_release(mp4_path)
            print(f"  [UPLOADED] {video_url}")
            pub = mcp_exec(comp_key, "FACEBOOK_PUBLISH_PAGE_REEL", {
                "page_id": ch["page_id"],
                "video_url": video_url,
                "description": caption,
            })
            post_id = ""
            try:
                inner = json.loads(pub["result"]["content"][0]["text"])
                post_id = str(inner["data"]["results"][0]["response"]["data"].get("id", ""))
            except Exception:
                pass
            print(f"  [PUBLISHED REEL] post_id={post_id}")
            if post_id:
                mcp_exec(comp_key, "FACEBOOK_CREATE_COMMENT", {"object_id": post_id, "message": first_comment})
            posted.append({
                "channel": ck, "page_id": ch["page_id"], "post_id": post_id,
                "story_url": story["url"], "article_url": article_url, "title": story["title"],
                "caption_style": cap_name, "comment_style": com_name,
                "posted_at": datetime.now(timezone.utc).isoformat()
            })
            posted_path.write_text(json.dumps(posted[-300:], indent=2, ensure_ascii=False), encoding="utf-8")


if __name__ == "__main__":
    main()
