#!/usr/bin/env python3
"""
Multi-Source Dynamic Public-Domain & Royalty-Free Video B-Roll Fetcher.
Dynamically extracts topic keywords from each story headline and searches across:
1. Pexels Video API (if PEXELS_API_KEY is set — 4K portrait 9:16)
2. Pixabay Video API (if PIXABAY_API_KEY is set — HD/4K stock)
3. Wikimedia Commons Video API (FREE, zero key — Capitol, White House, cities, military, tech, sports)
4. NASA Public-Domain Video API (FREE, zero key — storms, satellites, Earth at night, aviation)
5. Verified U.S. Gov Public-Domain fallback clips
Note: FFmpeg natively decodes both .mp4 and .webm B-roll files.
"""
import argparse, json, os, random, re, urllib.parse, urllib.request
from pathlib import Path

UA = "Mozilla/5.0 (compatible; Google-Agent; +https://developers.google.com/crawling/docs/crawlers-fetchers/google-agent)"

VERIFIED_FALLBACKS = {
    "mwn": [
        "https://images-assets.nasa.gov/video/GSFC_20170412_Lights_m12573_EarthAtNight/GSFC_20170412_Lights_m12573_EarthAtNight~medium.mp4",
        "https://images-assets.nasa.gov/video/ARC-20230712-AAV3483-StarlingMission-Overview-NASAWeb-1080p/ARC-20230712-AAV3483-StarlingMission-Overview-NASAWeb-1080p~medium.mp4",
    ],
    "aw": [
        "https://images-assets.nasa.gov/video/GSFC_20170412_Lights_m12573_EarthAtNight/GSFC_20170412_Lights_m12573_EarthAtNight~medium.mp4",
    ],
    "usfd": [
        "https://images-assets.nasa.gov/video/GSFC_20190603_GPM_m13216_Atlantic_Hurricane_Season/GSFC_20190603_GPM_m13216_Atlantic_Hurricane_Season~medium.mp4",
        "https://images-assets.nasa.gov/video/GSFC_20161007_IMERG_m12389_HeavyRains/GSFC_20161007_IMERG_m12389_HeavyRains~mobile.mp4",
    ],
}


def build_queries(headline: str, channel: str) -> tuple[str, str]:
    """Returns (general_query, nasa_query) tailored to the story headline."""
    h = headline.lower()
    if any(k in h for k in ("storm", "flood", "hurricane", "weather", "rain", "wildfire", "snow", "tornado")):
        return "storm flood severe weather", "hurricane storm rain earth"
    if any(k in h for k in ("trump", "senate", "congress", "white house", "capitol", "judge", "ice", "pac")):
        return "United States Capitol Washington", "earth night united states"
    if any(k in h for k in ("jobs", "fed", "economy", "market", "tariff", "inflation", "wall street", "gamestop", "fund")):
        return "Wall Street New York skyline", "city lights earth night"
    if any(k in h for k in ("nvidia", "chip", "ai", "tech", "sonos", "iphone", "silicon", "factory", "tsmc")):
        return "computer microchip technology", "technology satellite computer"
    if any(k in h for k in ("nuclear", "military", "defense", "army", "pentagon", "war", "security")):
        return "United States military aircraft", "aircraft radar earth"
    if any(k in h for k in ("arsenal", "football", "verstappen", "norris", "grand prix", "sport")):
        return "stadium football racing", "earth night stadium"
    if any(k in h for k in ("dolphin", "ocean", "climate", "nepal", "scotland", "wildlife")):
        return "ocean waves wildlife", "ocean earth climate"
    return ("United States city" if channel != "usfd" else "storm emergency"), "earth at night city lights"


def search_pexels(query: str) -> str | None:
    key = os.environ.get("PEXELS_API_KEY", "").strip()
    if not key:
        return None
    try:
        url = "https://api.pexels.com/videos/search?orientation=portrait&per_page=6&query=" + urllib.parse.quote(query)
        req = urllib.request.Request(url, headers={"Authorization": key, "User-Agent": UA})
        with urllib.request.urlopen(req, timeout=15) as r:
            vids = json.loads(r.read().decode("utf-8")).get("videos", [])
        random.shuffle(vids)
        for v in vids:
            files = sorted(v.get("video_files", []), key=lambda x: x.get("height", 0))
            for f in files:
                if f.get("file_type") == "video/mp4" and 720 <= (f.get("height") or 0) <= 1920:
                    return f["link"]
    except Exception as e:
        print(f"[WARN] Pexels failed: {e}")
    return None


def search_pixabay(query: str) -> str | None:
    key = os.environ.get("PIXABAY_API_KEY", "").strip()
    if not key:
        return None
    try:
        url = f"https://pixabay.com/api/videos/?key={urllib.parse.quote(key)}&q={urllib.parse.quote(query)}&per_page=6"
        req = urllib.request.Request(url, headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=15) as r:
            hits = json.loads(r.read().decode("utf-8")).get("hits", [])
        random.shuffle(hits)
        for h in hits:
            vids = h.get("videos", {})
            for tier in ("medium", "small", "large"):
                u = vids.get(tier, {}).get("url")
                if u:
                    return u
    except Exception as e:
        print(f"[WARN] Pixabay failed: {e}")
    return None


def search_wikimedia(query: str) -> str | None:
    """FREE, zero-key public-domain/CC video search on Wikimedia Commons."""
    try:
        params = urllib.parse.urlencode({
            "action": "query",
            "generator": "search",
            "gsrnamespace": "6",
            "gsrsearch": f"{query} filetype:video",
            "gsrlimit": "6",
            "prop": "imageinfo",
            "iiprop": "url|size|mime",
            "format": "json",
        })
        req = urllib.request.Request(f"https://commons.wikimedia.org/w/api.php?{params}", headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=15) as r:
            pages = list(json.loads(r.read().decode("utf-8")).get("query", {}).get("pages", {}).values())
        random.shuffle(pages)
        for p in pages:
            infos = p.get("imageinfo", [])
            if not infos:
                continue
            ii = infos[0]
            mime = ii.get("mime", "")
            size = int(ii.get("size", 0) or 0)
            u = ii.get("url", "")
            if u.startswith("http") and ("video/" in mime) and 300_000 <= size <= 30_000_000:
                return u
    except Exception as e:
        print(f"[WARN] Wikimedia search failed: {e}")
    return None


def search_nasa(query: str) -> str | None:
    """FREE, zero-key U.S. Government Public-Domain video search on NASA."""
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
        print(f"[WARN] NASA search failed: {e}")
    return None


def download_broll(channel: str, headline: str, out_path: Path) -> Path | None:
    local_dir = Path("backgrounds") / channel
    if local_dir.exists():
        local_vids = list(local_dir.glob("*.mp4")) + list(local_dir.glob("*.webm"))
        if local_vids:
            chosen = random.choice(local_vids)
            print(f"[BROLL LOCAL] {chosen}")
            return chosen

    gen_q, nasa_q = build_queries(headline, channel)
    candidates = [
        ("pexels", search_pexels(gen_q)),
        ("pixabay", search_pixabay(gen_q)),
        ("wikimedia", search_wikimedia(gen_q)),
        ("nasa", search_nasa(nasa_q)),
        ("fallback", random.choice(VERIFIED_FALLBACKS[channel])),
    ]
    out_path.parent.mkdir(parents=True, exist_ok=True)
    for src_name, url in candidates:
        if not url:
            continue
        print(f"[BROLL TRY:{src_name}] query='{gen_q}' -> {url}")
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=45) as r, open(out_path, "wb") as f:
                total = 0
                while chunk := r.read(1024 * 256):
                    f.write(chunk)
                    total += len(chunk)
                    if total > 28_000_000:
                        break
            if out_path.exists() and out_path.stat().st_size > 200_000:
                print(f"[BROLL OK:{src_name}] {out_path} ({out_path.stat().st_size / 1e6:.2f} MB)")
                return out_path
        except Exception as e:
            print(f"[WARN] Download failed ({src_name}): {e}")
    return None


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--channel", required=True, choices=["mwn", "aw", "usfd"])
    ap.add_argument("--headline", required=True)
    ap.add_argument("--out", type=Path, required=True)
    args = ap.parse_args()
    download_broll(args.channel, args.headline, args.out)
