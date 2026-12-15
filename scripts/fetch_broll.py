#!/usr/bin/env python3
"""
AI-Vision-Guided Multi-Source Public-Domain & Royalty-Free Video B-Roll Fetcher.
1. Searches Pixabay, Coverr, NASA (and optional Pexels) using dynamic story keywords.
2. Uses Gemini Flash multimodal vision + tags to inspect candidate thumbnails & tags
   and pick the single most visually relevant, editorial-grade clip for the story!
3. Falls back cleanly to keyword-tag overlap scoring if API keys are unavailable.
"""
import argparse, base64, io, json, os, random, re, subprocess, urllib.error, urllib.parse, urllib.request
from pathlib import Path

UA = "Mozilla/5.0 (compatible; Google-Agent; +https://developers.google.com/crawling/docs/crawlers-fetchers/google-agent)"
RAW_GKEYS = os.environ.get("GEMINI_API_KEYS", "") or os.environ.get("GEMINI_API_KEY", "")
GEMINI_KEYS = [k.strip() for k in RAW_GKEYS.split(",") if k.strip()]
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-3-flash-preview")
GEMINI_MODELS = list(dict.fromkeys([GEMINI_MODEL, "gemini-2.5-flash", "gemini-2.5-flash-lite"]))

VERIFIED_FALLBACKS = {
    "mwn": ["https://images-assets.nasa.gov/video/GSFC_20170412_Lights_m12573_EarthAtNight/GSFC_20170412_Lights_m12573_EarthAtNight~medium.mp4"],
    "sd": ["https://images-assets.nasa.gov/video/GSFC_20190603_GPM_m13216_Atlantic_Hurricane_Season/GSFC_20190603_GPM_m13216_Atlantic_Hurricane_Season~medium.mp4"],
    "atw": ["https://images-assets.nasa.gov/video/GSFC_20170412_Lights_m12573_EarthAtNight/GSFC_20170412_Lights_m12573_EarthAtNight~medium.mp4"],
    "msp": ["https://images-assets.nasa.gov/video/GSFC_20170412_Lights_m12573_EarthAtNight/GSFC_20170412_Lights_m12573_EarthAtNight~medium.mp4"],
    "am": ["https://images-assets.nasa.gov/video/GSFC_20170412_Lights_m12573_EarthAtNight/GSFC_20170412_Lights_m12573_EarthAtNight~medium.mp4"],
    "sr": ["https://images-assets.nasa.gov/video/GSFC_20190603_GPM_m13216_Atlantic_Hurricane_Season/GSFC_20190603_GPM_m13216_Atlantic_Hurricane_Season~medium.mp4"],
    "ed": ["https://images-assets.nasa.gov/video/GSFC_20170412_Lights_m12573_EarthAtNight/GSFC_20170412_Lights_m12573_EarthAtNight~medium.mp4"],
    "ss": ["https://images-assets.nasa.gov/video/GSFC_20170412_Lights_m12573_EarthAtNight/GSFC_20170412_Lights_m12573_EarthAtNight~medium.mp4"],
    "cc": ["https://images-assets.nasa.gov/video/GSFC_20170412_Lights_m12573_EarthAtNight/GSFC_20170412_Lights_m12573_EarthAtNight~medium.mp4"],
    "hg": ["https://images-assets.nasa.gov/video/GSFC_20190603_GPM_m13216_Atlantic_Hurricane_Season/GSFC_20190603_GPM_m13216_Atlantic_Hurricane_Season~medium.mp4"],
    "pc": ["https://images-assets.nasa.gov/video/GSFC_20170412_Lights_m12573_EarthAtNight/GSFC_20170412_Lights_m12573_EarthAtNight~medium.mp4"],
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
    if channel in ("sd", "sr", "hg"):
        return "power lines storm weather", "storm clouds lightning"
    if channel in ("atw", "ss"):
        return "data center server technology", "futuristic circuit microchip"
    if channel == "msp":
        return "wall street finance personal finance", "city lights earth night"
    if channel in ("ed", "cc"):
        if any(k in h for k in ("grocer", "food", "supermarket", "egg", "meat", "milk")):
            return "supermarket grocery shopping prices", "city lights earth night"
        if any(k in h for k in ("housing", "mortgage", "rent", "home", "house")):
            return "suburban house home mortgage america", "city lights earth night"
        if any(k in h for k in ("retire", "401k", "social security", "pension", "medicare")):
            return "senior couple retirement savings finance", "city lights earth night"
        if any(k in h for k in ("bill", "tax", "debt", "loan", "credit", "budget", "irs")):
            return "household budget calculator dollar bills", "city lights earth night"
        return "american dollar bills personal finance grocery", "city lights earth night"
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


def _get_ffmpeg_bin() -> str:
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return "ffmpeg"


def _is_weather_topic(headline: str, channel: str) -> bool:
    return bool(re.search(
        r"\b(storm|hurricane|tornado|blizzard|cyclone|tropical|severe weather|winter storm|flood|heatwave)\b",
        (headline or "").lower(),
    ))


def _is_military_rescue_topic(headline: str, channel: str) -> bool:
    return bool(re.search(
        r"\b(pentagon|military|army|navy|air force|national guard|marine|f-16|jet|missile|defense|rescue|fema|wildfire|hurricane|flood|aviation|airport|infrastructure|war|strike|hormuz)\b",
        (headline or "").lower(),
    ))


def _is_us_gov_topic(headline: str, channel: str) -> bool:
    return bool(re.search(
        r"\b(white house|congress|senate|capitol|president|trump|biden|federal|supreme court|doj|fbi|agency|nasa|faa|usda|energy|policy|military|defense|fema)\b",
        (headline or "").lower(),
    ))


def search_dvids_candidates(query: str) -> list[dict]:
    key = os.environ.get("DVIDS_API_KEY", "").strip()
    if not key:
        return []
    try:
        url = f"https://api.dvidshub.net/search?type=video&q={urllib.parse.quote(query)}&max_results=8&api_key={urllib.parse.quote(key)}"
        req = urllib.request.Request(url, headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=12) as r:
            results = json.loads(r.read().decode("utf-8")).get("results") or []
        out = []
        for it in results[:4]:
            item_id = str(it.get("id") or "").strip()
            mp4 = ""
            thumb = it.get("thumbnail") or ""
            if isinstance(it.get("files"), list):
                for f in it["files"]:
                    u = f.get("url") or f.get("src") or ""
                    if ".mp4" in u.lower() and int(f.get("size") or 0) < 80_000_000:
                        mp4 = u
                        break
            if not mp4 and item_id:
                try:
                    aurl = f"https://api.dvidshub.net/asset?id={urllib.parse.quote(item_id)}&api_key={urllib.parse.quote(key)}"
                    areq = urllib.request.Request(aurl, headers={"User-Agent": UA})
                    with urllib.request.urlopen(areq, timeout=10) as ar:
                        adata = json.loads(ar.read().decode("utf-8")).get("results") or {}
                    files = adata.get("files") if isinstance(adata, dict) else []
                    for f in (files or []):
                        u = f.get("url") or f.get("src") or ""
                        h = int(f.get("height") or 0)
                        sz = int(f.get("size") or 0)
                        if ".mp4" in u.lower() and (h == 0 or 720 <= h <= 1920) and sz < 80_000_000:
                            mp4 = u
                            break
                except Exception:
                    pass
            if mp4:
                out.append({
                    "url": mp4,
                    "thumb": thumb,
                    "tags": it.get("title") or query,
                    "duration": it.get("duration", 0),
                    "is_portrait": False,
                    "source": "dvids",
                })
        return out
    except Exception as e:
        print(f"[WARN] DVIDS failed: {type(e).__name__}")
    return []


def generate_noaa_goes_clip(dest: Path) -> Path | None:
    from PIL import Image
    dest.parent.mkdir(parents=True, exist_ok=True)
    img = None
    for sat in ("GOES19", "GOES16"):
        try:
            url = f"https://cdn.star.nesdis.noaa.gov/{sat}/ABI/CONUS/GEOCOLOR/latest.jpg"
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=15) as r:
                raw = r.read()
            im = Image.open(io.BytesIO(raw)).convert("RGB")
            if im.width >= 1000 and im.height >= 600:
                img = im
                break
        except Exception:
            continue
    if img is None:
        print("[WARN] NOAA GOES-19/16 satellite fetch failed")
        return None
    try:
        ffmpeg_bin = _get_ffmpeg_bin()
        tw, th, fps, dur = 1080, 1920, 30, 6.0
        n_frames = int(fps * dur)
        iw, ih = img.size
        cmd = [
            ffmpeg_bin, "-y", "-loglevel", "error",
            "-f", "rawvideo", "-vcodec", "rawvideo", "-s", f"{tw}x{th}", "-pix_fmt", "rgb24", "-r", str(fps), "-i", "-",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-r", str(fps), "-preset", "veryfast", "-crf", "20", "-movflags", "+faststart", str(dest),
        ]
        proc = subprocess.Popen(cmd, stdin=subprocess.PIPE)
        for fidx in range(n_frames):
            t_norm = fidx / max(1, n_frames - 1)
            ease = t_norm * t_norm * (3.0 - 2.0 * t_norm)
            zoom = 1.04 + 0.10 * ease
            base_scale = max(tw / iw, th / ih) * zoom
            inv = 1.0 / base_scale
            src_w, src_h = tw * inv, th * inv
            cx = iw * (0.44 + 0.12 * ease)
            cy = ih * 0.46
            x0 = max(0.0, min(iw - src_w, cx - src_w * 0.5))
            y0 = max(0.0, min(ih - src_h, cy - src_h * 0.5))
            frame = img.transform((tw, th), Image.Transform.AFFINE, (inv, 0.0, x0, 0.0, inv, y0), resample=Image.Resampling.BICUBIC)
            try:
                proc.stdin.write(frame.tobytes())
            except (BrokenPipeError, OSError):
                break
        proc.stdin.close()
        ret = proc.wait()
        if ret == 0 and dest.exists() and dest.stat().st_size > 180_000:
            print(f"[BROLL OK:noaa_goes19] {dest} ({dest.stat().st_size / 1e6:.2f} MB)")
            return dest
    except Exception as e:
        print(f"[WARN] NOAA GOES clip render failed: {type(e).__name__}")
    return None


def search_internet_archive_candidates(query: str) -> list[dict]:
    terms = [w for w in re.findall(r"[A-Za-z0-9]{3,}", query or "")][:4]
    if not terms:
        terms = ["america", "government"]
    q_expr = f"mediatype:movies AND (collection:usgovernment OR collection:fedflix OR collection:whitehouse) AND year:[2018 TO 2030] AND ({' OR '.join(terms)})"
    try:
        url = (
            "https://archive.org/advancedsearch.php?q=" + urllib.parse.quote(q_expr)
            + "&fl[]=identifier&fl[]=title&fl[]=year&rows=8&output=json"
        )
        req = urllib.request.Request(url, headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=12) as r:
            docs = json.loads(r.read().decode("utf-8")).get("response", {}).get("docs", [])
        out = []
        for d in docs[:4]:
            ident = d.get("identifier")
            if not ident:
                continue
            try:
                murl = f"https://archive.org/metadata/{urllib.parse.quote(ident)}/files"
                mreq = urllib.request.Request(murl, headers={"User-Agent": UA})
                with urllib.request.urlopen(mreq, timeout=10) as mr:
                    files = json.loads(mr.read().decode("utf-8")).get("result") or []
                for f in files:
                    name = f.get("name") or ""
                    if not name.lower().endswith(".mp4") or name.lower().endswith("_512kb.mp4"):
                        continue
                    h = int(f.get("height") or 0)
                    sz = int(f.get("size") or 0)
                    if h >= 720 and 300_000 < sz < 80_000_000:
                        out.append({
                            "url": f"https://archive.org/download/{urllib.parse.quote(ident)}/{urllib.parse.quote(name)}",
                            "thumb": f"https://archive.org/services/img/{urllib.parse.quote(ident)}",
                            "tags": str(d.get("title") or query),
                            "duration": float(f.get("length") or 0),
                            "is_portrait": False,
                            "source": "internet_archive",
                        })
                        break
            except Exception:
                continue
            if len(out) >= 2:
                break
        return out
    except Exception as e:
        print(f"[WARN] Internet Archive failed: {type(e).__name__}")
    return []


def _dl_one(url: str, dest: Path, label: str) -> Path | None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    try:
        req = urllib.request.Request(url, headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=15) as r, open(dest, "wb") as f:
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


def _prioritize_broll_urls(
    ordered_urls: list[tuple[str, str]],
    excl: set[str],
    excl_first: set[str],
) -> tuple[list[tuple[str, str]], int, int, int]:
    all_excl = excl | excl_first
    tier1 = [(u, lbl) for u, lbl in ordered_urls if u not in all_excl]
    tier2 = [(u, lbl) for u, lbl in ordered_urls if u in excl and u not in excl_first]
    tier3 = [(u, lbl) for u, lbl in ordered_urls if u in excl_first]
    return tier1 + tier2 + tier3, len(tier1), len(tier2), len(tier3)


def download_broll(
    channel: str,
    headline: str,
    out_path: Path,
    count: int = 1,
    exclude_urls: set[str] | None = None,
    exclude_first_urls: set[str] | None = None,
    meta_out: Path | None = None,
) -> list[Path]:
    gen_q, nasa_q = build_queries(headline, channel)
    saved: list[Path] = []
    chosen_urls: list[str] = []
    excl = set(exclude_urls or ())
    excl_first = set(exclude_first_urls or ())
    all_excl = excl | excl_first

    dvids_cands = search_dvids_candidates(gen_q) if _is_military_rescue_topic(headline, channel) else []
    ia_cands = search_internet_archive_candidates(gen_q) if (_is_us_gov_topic(headline, channel) or _is_military_rescue_topic(headline, channel)) else []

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
    for c in (dvids_cands[:1] + ia_cands[:1]):
        if c["url"] not in {u for u, _ in ordered_urls}:
            ordered_urls.append((c["url"], c["source"]))
    if candidates:
        vision_pool = (
            [c for c in candidates if c["url"] not in all_excl]
            or [c for c in candidates if c["url"] not in excl_first]
            or candidates
        )
        best = pick_best_with_ai_vision(headline, vision_pool)
        if best["url"] not in {u for u, _ in ordered_urls}:
            ordered_urls.append((best["url"], best["source"]))
        rest = [c for c in candidates if c["url"] != best["url"]]
        random.shuffle(rest)
        for c in rest:
            if c["url"] not in {u for u, _ in ordered_urls}:
                ordered_urls.append((c["url"], c["source"]))
    fresh_count = sum(1 for u, _ in ordered_urls if u not in all_excl)
    if len(saved) + fresh_count < count:
        sec_q = "city aerial traffic night" if channel not in ("sd", "sr", "hg") else "storm clouds lightning dark"
        sec_cands = search_pexels_candidates(sec_q) + search_pixabay_candidates(sec_q) + search_coverr_candidates(sec_q)
        random.shuffle(sec_cands)
        for c in sec_cands:
            if c["url"] not in {u for u, _ in ordered_urls}:
                ordered_urls.append((c["url"], c["source"]))
    fresh_count = sum(1 for u, _ in ordered_urls if u not in all_excl)
    if len(saved) + fresh_count < count:
        nasa_url = search_nasa(nasa_q) or random.choice(VERIFIED_FALLBACKS[channel])
        if nasa_url not in {u for u, _ in ordered_urls}:
            ordered_urls.append((nasa_url, "nasa"))

    if all_excl:
        ordered_urls, n_t1, n_t2, n_t3 = _prioritize_broll_urls(ordered_urls, excl, excl_first)
        print(f"[BROLL FILTER] fresh={n_t1} soft_excl={n_t2} hard_first_excl={n_t3}")

    use_noaa = (
        count >= 2
        and _is_weather_topic(headline, channel)
        and "noaa_goes19" not in excl
    )
    noaa_slot = (1 if count <= 3 else 2) if use_noaa else -1
    noaa_added = False

    for u, lbl in ordered_urls:
        if len(saved) >= count:
            break
        if use_noaa and not noaa_added and len(saved) == noaa_slot:
            noaa_dest = out_path.with_name(f"{out_path.stem}_{len(saved)}{out_path.suffix}")
            noaa_p = generate_noaa_goes_clip(noaa_dest)
            noaa_added = True
            if noaa_p:
                saved.append(noaa_p)
                chosen_urls.append("noaa_goes19")
                if len(saved) >= count:
                    break
        dest = out_path if count == 1 else out_path.with_name(f"{out_path.stem}_{len(saved)}{out_path.suffix}")
        print(f"[BROLL #{len(saved)+1}:{lbl}] query='{gen_q}' -> {u}")
        p = _dl_one(u, dest, lbl)
        if p:
            saved.append(p)
            chosen_urls.append(u)

    if use_noaa and not noaa_added and 1 <= len(saved) < count:
        noaa_dest = out_path.with_name(f"{out_path.stem}_{len(saved)}{out_path.suffix}")
        noaa_p = generate_noaa_goes_clip(noaa_dest)
        if noaa_p:
            saved.append(noaa_p)
            chosen_urls.append("noaa_goes19")
    if meta_out is not None:
        meta_out.parent.mkdir(parents=True, exist_ok=True)
        meta_out.write_text(json.dumps(chosen_urls, indent=2), encoding="utf-8")
    return saved


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--channel", required=True, choices=["mwn", "atw", "msp", "sd", "am", "sr", "ed", "ss", "cc", "hg", "pc"])
    ap.add_argument("--headline", required=True)
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--count", type=int, default=1)
    ap.add_argument("--exclude-urls", type=Path, default=None)
    ap.add_argument("--exclude-first-urls", type=Path, default=None)
    ap.add_argument("--meta-out", type=Path, default=None)
    args = ap.parse_args()
    excl_set: set[str] = set()
    if args.exclude_urls and args.exclude_urls.exists():
        try:
            raw_excl = json.loads(args.exclude_urls.read_text(encoding="utf-8"))
            if isinstance(raw_excl, list):
                excl_set = {str(u) for u in raw_excl if u}
        except Exception:
            pass
    excl_first_set: set[str] = set()
    if args.exclude_first_urls and args.exclude_first_urls.exists():
        try:
            raw_first = json.loads(args.exclude_first_urls.read_text(encoding="utf-8"))
            if isinstance(raw_first, list):
                excl_first_set = {str(u) for u in raw_first if u}
        except Exception:
            pass
    download_broll(
        args.channel,
        args.headline,
        args.out,
        count=max(1, args.count),
        exclude_urls=excl_set,
        exclude_first_urls=excl_first_set,
        meta_out=args.meta_out,
    )
