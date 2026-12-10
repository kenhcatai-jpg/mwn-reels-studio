#!/usr/bin/env python3
"""
AI-Vision-Guided Multi-Source Public-Domain & Royalty-Free Video B-Roll Fetcher.
1. Searches Pixabay, Coverr, NASA (and optional Pexels) using dynamic story keywords.
2. Uses Gemini 3.5 Flash Lite (multimodal vision + tags) to inspect candidate thumbnails & tags
   and pick the single most visually relevant, editorial-grade clip for the story!
3. Falls back cleanly to keyword-tag overlap scoring if API keys are unavailable.
"""
import argparse, base64, json, os, random, re, urllib.error, urllib.parse, urllib.request
from pathlib import Path

UA = "Mozilla/5.0 (compatible; Google-Agent; +https://developers.google.com/crawling/docs/crawlers-fetchers/google-agent)"
RAW_GKEYS = os.environ.get("GEMINI_API_KEYS", "") or os.environ.get("GEMINI_API_KEY", "")
GEMINI_KEYS = [k.strip() for k in RAW_GKEYS.split(",") if k.strip()]
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-3-flash-preview")
GEMINI_MODELS = list(dict.fromkeys([GEMINI_MODEL, "gemini-3.5-flash-lite"]))

VERIFIED_FALLBACKS = {
    "mwn": ["https://images-assets.nasa.gov/video/GSFC_20170412_Lights_m12573_EarthAtNight/GSFC_20170412_Lights_m12573_EarthAtNight~medium.mp4"],
    "usfd": ["https://images-assets.nasa.gov/video/GSFC_20190603_GPM_m13216_Atlantic_Hurricane_Season/GSFC_20190603_GPM_m13216_Atlantic_Hurricane_Season~medium.mp4"],
    "agw": ["https://images-assets.nasa.gov/video/GSFC_20190603_GPM_m13216_Atlantic_Hurricane_Season/GSFC_20190603_GPM_m13216_Atlantic_Hurricane_Season~medium.mp4"],
    "atw": ["https://images-assets.nasa.gov/video/GSFC_20170412_Lights_m12573_EarthAtNight/GSFC_20170412_Lights_m12573_EarthAtNight~medium.mp4"],
    "mwnd": ["https://images-assets.nasa.gov/video/GSFC_20170412_Lights_m12573_EarthAtNight/GSFC_20170412_Lights_m12573_EarthAtNight~medium.mp4"],
}


def build_queries(headline: str, channel: str) -> tuple[str, str]:
    h = headline.lower()
    if any(k in h for k in ("storm", "flood", "hurricane", "weather", "rain", "wildfire", "snow", "tornado")):
        return "storm flood rain weather", "hurricane storm rain earth"
    if any(k in h for k in ("trump", "senate", "congress", "white house", "capitol", "judge", "ice", "pac", "bolton", "jail", "prison", "court", "trial", "pardon")):
        return "washington capitol courthouse politics", "earth night united states"
    if any(k in h for k in ("jobs", "fed", "economy", "market", "tariff", "inflation", "wall street", "gamestop", "fund")):
        return "wall street finance business", "city lights earth night"
    if any(k in h for k in ("nvidia", "chip", "ai", "tech", "sonos", "iphone", "silicon", "factory", "tsmc")):
        return "microchip server technology", "technology satellite computer"
    if any(k in h for k in ("f-16", "jet", "pilot", "hormuz", "navy", "missile", "air force", "nuclear", "military", "defense", "army", "pentagon", "war", "security")):
        return "fighter jet military ocean aircraft", "aircraft radar earth"
    if any(k in h for k in ("arsenal", "football", "verstappen", "norris", "grand prix", "sport")):
        return "stadium football racing", "earth night stadium"
    if any(k in h for k in ("dolphin", "ocean", "climate", "nepal", "scotland", "wildlife")):
        return "ocean waves nature", "ocean earth climate"
    if channel in ("usfd", "agw"):
        return "power lines storm weather", "storm clouds lightning"
    if channel == "atw":
        return "data center server technology", "futuristic circuit microchip"
    if channel == "mwnd":
        return "wall street finance city skyline", "city lights earth night"
    return "city skyline america", "earth at night city lights"


def pick_best_with_ai_vision(headline: str, candidates: list[dict]) -> dict:
    """Downloads candidate thumbnails and lets Gemini multimodal vision pick the best editorial match."""
    if len(candidates) == 1:
        return candidates[0]

    if GEMINI_KEYS:
        parts = [{
            "text": (
                f"News Headline: \"{headline}\"\n"
                "Below are candidate stock video thumbnails (indexed 0 to N-1) with their tags. "
                "Pick the SINGLE best background B-roll clip that visually fits a serious U.S. news Reel "
                "(realistic footage, dark/clean framing, no cheesy cartoons or unrelated scenes). "
                "Reply ONLY with valid JSON: {\"best_index\": <int>, \"reason\": \"short phrase\"}."
            )
        }]
        loaded = 0
        for idx, c in enumerate(candidates[:5]):
            parts.append({"text": f"\nCandidate #{idx} | tags: {c.get('tags', '')} | duration: {c.get('duration', '?')}s"})
            turl = c.get("thumb", "")
            if turl:
                try:
                    req = urllib.request.Request(turl, headers={"User-Agent": UA})
                    with urllib.request.urlopen(req, timeout=8) as r:
                        b64 = base64.b64encode(r.read()).decode("ascii")
                    parts.append({"inline_data": {"mime_type": "image/jpeg", "data": b64}})
                    loaded += 1
                except Exception:
                    pass

        for model in GEMINI_MODELS:
            gen_cfg: dict = {"temperature": 0.2, "responseMimeType": "application/json"}
            if "gemini-3-flash" in model:
                gen_cfg["thinkingConfig"] = {"thinkingLevel": "MINIMAL"}
            payload = json.dumps({
                "contents": [{"role": "user", "parts": parts}],
                "generationConfig": gen_cfg,
            }).encode("utf-8")
            for key in GEMINI_KEYS:
                try:
                    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={key}"
                    req = urllib.request.Request(url, data=payload, method="POST", headers={"Content-Type": "application/json", "User-Agent": UA})
                    with urllib.request.urlopen(req, timeout=25) as r:
                        d = json.loads(r.read().decode("utf-8"))
                    raw_parts = (d.get("candidates") or [{}])[0].get("content", {}).get("parts") or []
                    txt = " ".join(p.get("text", "").strip() for p in raw_parts if not p.get("thought") and p.get("text")).strip()
                    ans = json.loads(txt)
                    bi = int(ans.get("best_index", 0))
                    if 0 <= bi < len(candidates):
                        print(f"[AI VISION PICK] #{bi} ({model}, inspected {loaded} thumbs) | reason: {ans.get('reason', '')}")
                        return candidates[bi]
                except urllib.error.HTTPError as e:
                    if e.code in (429, 403):
                        continue
                    break
                except Exception as e:
                    print(f"[WARN] AI Vision pick skipped ({model}): {e}")
                    break

    # Deterministic tag-overlap fallback if Gemini is unavailable
    h_words = set(re.findall(r"[a-z]{3,}", headline.lower()))
    best = max(candidates, key=lambda c: len(h_words & set(re.findall(r"[a-z]{3,}", c.get("tags", "").lower()))))
    return best


def search_pixabay_candidates(query: str) -> list[dict]:
    key = os.environ.get("PIXABAY_API_KEY", "").strip()
    if not key:
        return []
    try:
        url = f"https://pixabay.com/api/videos/?key={urllib.parse.quote(key)}&q={urllib.parse.quote(query)}&per_page=8"
        req = urllib.request.Request(url, headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=15) as r:
            hits = json.loads(r.read().decode("utf-8")).get("hits", [])
        out = []
        for h in hits:
            vids = h.get("videos", {})
            vid = vids.get("medium") or vids.get("small") or vids.get("large") or {}
            if vid.get("url"):
                vw, vh = vid.get("width") or 0, vid.get("height") or 0
                out.append({
                    "url": vid["url"],
                    "thumb": vid.get("thumbnail", ""),
                    "tags": h.get("tags", ""),
                    "duration": h.get("duration", 0),
                    "is_portrait": vh >= vw and vh >= 720,
                    "source": "pixabay",
                })
        out.sort(key=lambda c: (not c["is_portrait"], -(c.get("duration") or 0)))
        return out
    except Exception as e:
        print(f"[WARN] Pixabay failed: {e}")
    return []


def search_coverr_candidates(query: str) -> list[dict]:
    key = os.environ.get("COVERR_API_KEY", "").strip()
    if not key:
        return []
    try:
        url = (
            f"https://api.coverr.co/videos?api_key={urllib.parse.quote(key)}"
            f"&query={urllib.parse.quote(query)}&urls=true&page_size=10"
        )
        req = urllib.request.Request(url, headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=15) as r:
            data = json.loads(r.read().decode("utf-8"))
        hits = data.get("hits") or data.get("videos") or []
        out = []
        for h in hits:
            urls = h.get("urls") or {}
            mp4 = urls.get("mp4") or urls.get("mp4_download") or urls.get("mp4_preview") or ""
            if not mp4:
                continue
            vw = int(h.get("max_width") or h.get("width") or 0)
            vh = int(h.get("max_height") or h.get("height") or 0)
            is_portrait = bool(h.get("is_vertical")) or (vh >= vw and vh >= 720)
            raw_tags = h.get("tags")
            if isinstance(raw_tags, list):
                tags = ", ".join(str(t) for t in raw_tags if t)
            else:
                tags = str(raw_tags or h.get("title") or query)
            thumb = h.get("thumbnail") or h.get("poster") or ""
            out.append({
                "url": mp4,
                "thumb": thumb,
                "tags": tags,
                "duration": h.get("duration", 0),
                "is_portrait": is_portrait,
                "height": vh,
                "source": "coverr",
            })
        out.sort(key=lambda c: (not c["is_portrait"], -(c.get("height") or 0), -(c.get("duration") or 0)))
        return out
    except Exception as e:
        print(f"[WARN] Coverr failed: {type(e).__name__}")
    return []


def search_pexels_candidates(query: str) -> list[dict]:
    key = os.environ.get("PEXELS_API_KEY", "").strip()
    if not key:
        return []
    try:
        url = "https://api.pexels.com/videos/search?orientation=portrait&per_page=6&query=" + urllib.parse.quote(query)
        req = urllib.request.Request(url, headers={"Authorization": key, "User-Agent": UA})
        with urllib.request.urlopen(req, timeout=15) as r:
            vids = json.loads(r.read().decode("utf-8")).get("videos", [])
        out = []
        for v in vids:
            files = sorted(v.get("video_files", []), key=lambda x: x.get("height", 0))
            mp4 = next(
                (
                    f["link"] for f in files
                    if f.get("file_type") == "video/mp4"
                    and 720 <= (f.get("height") or 0) <= 1920
                    and (f.get("height") or 0) >= (f.get("width") or 0)
                ),
                None,
            ) or next(
                (f["link"] for f in files if f.get("file_type") == "video/mp4" and 720 <= (f.get("height") or 0) <= 1920),
                None,
            )
            if mp4:
                out.append({"url": mp4, "thumb": v.get("image", ""), "tags": query, "duration": v.get("duration", 0), "source": "pexels"})
        return out
    except Exception as e:
        print(f"[WARN] Pexels failed: {e}")
    return []


def search_nasa(query: str) -> str | None:
    try:
        url = "https://images-api.nasa.gov/search?media_type=video&q=" + urllib.parse.quote(query)
        req = urllib.request.Request(url, headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=15) as r:
            items = json.loads(r.read().decode("utf-8")).get("collection", {}).get("items", [])[:6]
        random.shuffle(items)
        for it in items[:3]:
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
    except Exception:
        pass
    return None


def _dl_one(url: str, dest: Path, label: str) -> Path | None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    try:
        req = urllib.request.Request(url, headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=45) as r, open(dest, "wb") as f:
            total = 0
            while chunk := r.read(1024 * 256):
                f.write(chunk)
                total += len(chunk)
                if total > 24_000_000:
                    break
        if dest.exists() and dest.stat().st_size > 180_000:
            print(f"[BROLL OK:{label}] {dest} ({dest.stat().st_size / 1e6:.2f} MB)")
            return dest
    except Exception as e:
        print(f"[WARN] Download failed ({label}): {e}")
    return None


def download_broll(channel: str, headline: str, out_path: Path, count: int = 1) -> list[Path]:
    gen_q, nasa_q = build_queries(headline, channel)
    pexels_cands = search_pexels_candidates(gen_q)
    pixabay_cands = search_pixabay_candidates(gen_q)
    coverr_cands = search_coverr_candidates(gen_q)

    # Interleave Pixabay + Coverr (and optional Pexels) so all active clean sources rotate naturally
    candidates: list[dict] = []
    max_len = max(len(pixabay_cands), len(coverr_cands), len(pexels_cands), 0)
    for i in range(max_len):
        for pool in (pixabay_cands, coverr_cands, pexels_cands):
            if i < len(pool):
                candidates.append(pool[i])
    candidates.sort(key=lambda c: not c.get("is_portrait", False))

    ordered_urls = []
    if candidates:
        best = pick_best_with_ai_vision(headline, candidates)
        ordered_urls.append((best["url"], best["source"]))
        rest = [c for c in candidates if c["url"] != best["url"]]
        random.shuffle(rest)
        for c in rest:
            ordered_urls.append((c["url"], c["source"]))
    if len(ordered_urls) < count:
        sec_q = "city aerial traffic night" if channel != "usfd" else "storm clouds lightning dark"
        sec_cands = search_pexels_candidates(sec_q) + search_pixabay_candidates(sec_q) + search_coverr_candidates(sec_q)
        random.shuffle(sec_cands)
        for c in sec_cands:
            if c["url"] not in {u for u, _ in ordered_urls}:
                ordered_urls.append((c["url"], c["source"]))
    if len(ordered_urls) < count:
        nasa_url = search_nasa(nasa_q) or random.choice(VERIFIED_FALLBACKS[channel])
        if nasa_url not in {u for u, _ in ordered_urls}:
            ordered_urls.append((nasa_url, "nasa"))

    saved = []
    for i, (u, lbl) in enumerate(ordered_urls):
        if len(saved) >= count:
            break
        dest = out_path if count == 1 else out_path.with_name(f"{out_path.stem}_{len(saved)}{out_path.suffix}")
        print(f"[BROLL #{len(saved)+1}:{lbl}] query='{gen_q}' -> {u}")
        p = _dl_one(u, dest, lbl)
        if p:
            saved.append(p)
    return saved


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--channel", required=True, choices=["mwn", "usfd", "agw", "atw", "mwnd"])
    ap.add_argument("--headline", required=True)
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--count", type=int, default=1)
    args = ap.parse_args()
    download_broll(args.channel, args.headline, args.out, count=max(1, args.count))
