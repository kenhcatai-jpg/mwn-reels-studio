#!/usr/bin/env python3
"""
Real Public-Domain B-Roll Video Fetcher for MWN Reels Studio.
Automatically downloads real, copyright-free HD MP4 footage matched to the story topic & channel:
1. Pexels Video API (if PEXELS_API_KEY secret is set — 4K business/city/tech/news B-roll)
2. NASA Official Public-Domain Video Library API (zero key needed, 100% U.S. Gov Public Domain)
3. Curated verified U.S. Gov Public-Domain fallback clips (Earth at Night, High-Tech Satellite, Atlantic Storms)
"""
import argparse, json, os, random, re, urllib.parse, urllib.request
from pathlib import Path

UA = "Mozilla/5.0 (compatible; Google-Agent; +https://developers.google.com/crawling/docs/crawlers-fetchers/google-agent)"

VERIFIED_PUBLIC_DOMAIN = {
    "mwn": [
        "https://images-assets.nasa.gov/video/GSFC_20170412_Lights_m12573_EarthAtNight/GSFC_20170412_Lights_m12573_EarthAtNight~medium.mp4",
        "https://images-assets.nasa.gov/video/ARC-20230712-AAV3483-StarlingMission-Overview-NASAWeb-1080p/ARC-20230712-AAV3483-StarlingMission-Overview-NASAWeb-1080p~medium.mp4",
    ],
    "aw": [
        "https://images-assets.nasa.gov/video/GSFC_20170412_Lights_m12573_EarthAtNight/GSFC_20170412_Lights_m12573_EarthAtNight~medium.mp4",
        "https://images-assets.nasa.gov/video/ARC-20230712-AAV3483-StarlingMission-Overview-NASAWeb-1080p/ARC-20230712-AAV3483-StarlingMission-Overview-NASAWeb-1080p~medium.mp4",
    ],
    "usfd": [
        "https://images-assets.nasa.gov/video/GSFC_20190603_GPM_m13216_Atlantic_Hurricane_Season/GSFC_20190603_GPM_m13216_Atlantic_Hurricane_Season~medium.mp4",
        "https://images-assets.nasa.gov/video/GSFC_20120827_GPM_m11091_Cyclones/GSFC_20120827_GPM_m11091_Cyclones~orig.mp4",
    ],
}


def topic_query(headline: str, channel: str) -> str:
    h = headline.lower()
    if any(k in h for k in ("storm", "flood", "hurricane", "weather", "rain", "wildfire", "climate")):
        return "hurricane storm earth"
    if any(k in h for k in ("nvidia", "chip", "ai", "tech", "apple", "sonos", "iphone", "cyber")):
        return "technology satellite computer"
    if any(k in h for k in ("nuclear", "military", "defense", "army", "pentagon", "security", "war")):
        return "aircraft radar earth night"
    if channel == "usfd":
        return "storm earth defense"
    return "earth at night city lights"


def search_pexels_video(query: str) -> str | None:
    key = os.environ.get("PEXELS_API_KEY", "").strip()
    if not key:
        return None
    try:
        url = "https://api.pexels.com/videos/search?orientation=portrait&per_page=6&query=" + urllib.parse.quote(query)
        req = urllib.request.Request(url, headers={"Authorization": key, "User-Agent": UA})
        with urllib.request.urlopen(req, timeout=15) as r:
            data = json.loads(r.read().decode("utf-8"))
        vids = data.get("videos", [])
        random.shuffle(vids)
        for v in vids:
            files = sorted(v.get("video_files", []), key=lambda x: x.get("height", 0))
            for f in files:
                if f.get("file_type") == "video/mp4" and 720 <= (f.get("height") or 0) <= 1920:
                    return f["link"]
    except Exception as e:
        print(f"[WARN] Pexels search failed: {e}")
    return None


def search_nasa_video(query: str) -> str | None:
    try:
        url = "https://images-api.nasa.gov/search?media_type=video&q=" + urllib.parse.quote(query)
        req = urllib.request.Request(url, headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=15) as r:
            items = json.loads(r.read().decode("utf-8")).get("collection", {}).get("items", [])[:8]
        random.shuffle(items)
        for it in items[:4]:
            href = it.get("href")
            if not href:
                continue
            r2 = urllib.request.Request(href, headers={"User-Agent": UA})
            with urllib.request.urlopen(r2, timeout=15) as resp:
                assets = json.loads(resp.read().decode("utf-8"))
            for pref in ("~mobile.mp4", "~small.mp4", "~medium.mp4"):
                for u in assets:
                    if u.endswith(pref):
                        return u.replace("http://", "https://")
    except Exception as e:
        print(f"[WARN] NASA video search failed: {e}")
    return None


def download_broll(channel: str, headline: str, out_mp4: Path) -> Path | None:
    # 1. Check local custom backgrounds/<channel>/*.mp4 first
    local_dir = Path("backgrounds") / channel
    if local_dir.exists():
        local_mp4s = list(local_dir.glob("*.mp4"))
        if local_mp4s:
            chosen = random.choice(local_mp4s)
            print(f"[BROLL LOCAL] {chosen}")
            return chosen

    q = topic_query(headline, channel)
    url = search_pexels_video(q) or search_nasa_video(q) or random.choice(VERIFIED_PUBLIC_DOMAIN[channel])
    print(f"[BROLL FETCH] query='{q}' -> {url}")
    out_mp4.parent.mkdir(parents=True, exist_ok=True)
    try:
        req = urllib.request.Request(url, headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=45) as r, open(out_mp4, "wb") as f:
            total = 0
            while chunk := r.read(1024 * 256):
                f.write(chunk)
                total += len(chunk)
                if total > 25_000_000:  # Cap at 25MB so download stays fast
                    break
        if out_mp4.exists() and out_mp4.stat().st_size > 200_000:
            print(f"[BROLL OK] {out_mp4} ({out_mp4.stat().st_size / 1e6:.2f} MB)")
            return out_mp4
    except Exception as e:
        print(f"[WARN] B-roll download failed: {e}")
    return None


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--channel", required=True, choices=["mwn", "aw", "usfd"])
    ap.add_argument("--headline", required=True)
    ap.add_argument("--out", type=Path, required=True)
    args = ap.parse_args()
    download_broll(args.channel, args.headline, args.out)
