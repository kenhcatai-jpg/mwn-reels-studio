#!/usr/bin/env python3
"""
3-Channel 1080x1920 Real-Video-Background News Reels Renderer (Real Public-Domain MP4 B-Roll + Sub-Pixel Motion).
- Decodes real public-domain MP4 footage (NASA / DoD / Pexels / local backgrounds/<channel>/) at 30fps via FFmpeg
  and composites crisp Wealbee-style news cards, highlighter sweeps, and karaoke captions directly on top.
- Zero pixel-stepping jitter via floating-point Image.AFFINE sub-pixel Ken Burns transform.
"""
import argparse, io, json, math, os, re, shutil, subprocess, textwrap, urllib.parse, urllib.request, zlib
from pathlib import Path
from PIL import Image, ImageDraw, ImageFilter, ImageFont

W, H, FPS = 1080, 1920, 30
FRAME_BYTES = W * H * 3
UA = "Mozilla/5.0 (compatible; Google-Agent; +https://developers.google.com/crawling/docs/crawlers-fetchers/google-agent)"


def load_font(size: int, bold: bool = True):
    candidates = (
        ["/usr/share/fonts/truetype/inter/Inter-Bold.ttf", "/usr/share/fonts/opentype/inter/Inter-Bold.otf",
         "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", "C:/Windows/Fonts/arialbd.ttf"]
        if bold else
        ["/usr/share/fonts/truetype/inter/Inter-Regular.ttf", "/usr/share/fonts/opentype/inter/Inter-Regular.otf",
         "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", "C:/Windows/Fonts/arial.ttf"]
    )
    for c in candidates:
        if os.path.exists(c):
            return ImageFont.truetype(c, size)
    return ImageFont.load_default()


def _is_light_color(rgb: tuple[int, int, int]) -> bool:
    r, g, b = rgb
    return (0.299 * r + 0.587 * g + 0.114 * b) > 170


def fit_text_lines(
    draw: ImageDraw.ImageDraw,
    text: str,
    max_width: int,
    start_size: int,
    min_size: int = 24,
    max_lines: int = 2,
    bold: bool = True,
) -> tuple[ImageFont.FreeTypeFont, list[str]]:
    words = (text or "").split()
    if not words:
        return load_font(start_size, bold), [""]
    for size in range(start_size, min_size - 1, -2):
        font = load_font(size, bold)
        lines: list[str] = []
        cur = ""
        for w in words:
            cand = f"{cur} {w}".strip()
            if draw.textlength(cand, font=font) <= max_width:
                cur = cand
            else:
                if cur:
                    lines.append(cur)
                cur = w
        if cur:
            lines.append(cur)
        if len(lines) <= max_lines and all(draw.textlength(ln, font=font) <= max_width for ln in lines):
            return font, lines
    font = load_font(min_size, bold)
    lines = []
    cur = ""
    for w in words:
        cand = f"{cur} {w}".strip()
        if draw.textlength(cand, font=font) <= max_width:
            cur = cand
        else:
            if cur:
                lines.append(cur)
            cur = w
    if cur:
        lines.append(cur)
    if len(lines) > max_lines:
        lines = lines[:max_lines]
        while len(lines[-1]) > 3 and draw.textlength(lines[-1] + "…", font=font) > max_width:
            lines[-1] = lines[-1][:-1].rstrip()
        lines[-1] = lines[-1] + "…"
    return font, lines


def hex_rgb(h: str):
    h = h.lstrip("#")
    return tuple(int(h[i:i + 2], 16) for i in (0, 2, 4))


EMERGENCY_BREAKING_RE = re.compile(
    r"\b(tornado|hurricane|flash flood|tsunami|earthquake|wildfire|evacuat\w*|"
    r"state of emergency|mass outage|grid failure|blackout|missile strike|airstrike|"
    r"explosion|plane crash|fema|nws warning|severe weather warning|blizzard warning|ice storm warning)\b",
    re.I,
)
_TV_BREAKING_LABEL_RE = re.compile(r"\b(BREAKING(?:\s+NEWS|\s+BRIEFING)?|ALERT\s+DESK|NEWS\s+FLASH|LIVE(?:\s+ALERT|\s+NOW|\s+UPDATE|\s+BRIEF)?|60S\s+LIVE|URGENT\s+ALERT)\b", re.I)


def strip_mwn_branding(text: str, ch: dict, channel_key: str) -> str:
    if not text or (channel_key or "").strip().lower() == "mwn":
        return text or ""
    ch_name = (ch or {}).get("name") or ""
    out = re.sub(r"\bMeridian World News\b", ch_name, text, flags=re.I)
    out = re.sub(r"\bmwnwire\.live\S*", "", out, flags=re.I)
    out = re.sub(r"\bmwnwire\b", ch_name, out, flags=re.I)
    out = re.sub(r"M\s*\|\s*W\s*\|\s*N", "", out, flags=re.I)
    out = re.sub(r"\bMWN\b", "", out, flags=re.I)
    out = re.sub(r"\s{2,}", " ", out).strip(" ·|-—")
    return out


def resolve_scene_kicker(ch: dict, scene: dict, channel_key: str, title: str = "", default_fallback: str = "") -> str:
    ck = (channel_key or "").strip().lower()
    fallback = (default_fallback or ch.get("default_kicker") or ch.get("badge") or "DAILY BRIEF").upper()
    raw = strip_mwn_branding(str(scene.get("kicker") or ""), ch, ck).strip().upper()
    if not raw or _TV_BREAKING_LABEL_RE.search(raw):
        return fallback
    return raw


def resolve_stat_label(ch: dict, scene: dict, channel_key: str, title: str = "") -> str:
    ck = (channel_key or "").strip().lower()
    raw = strip_mwn_branding(str(scene.get("stat") or ""), ch, ck).strip().upper()
    if not raw or _TV_BREAKING_LABEL_RE.search(raw):
        return (ch.get("default_kicker") or "KEY STAT").upper() if ck != "mwn" else "KEY STAT"
    return raw


def get_ffmpeg_bin() -> str:
    fb = shutil.which("ffmpeg")
    if fb:
        return fb
    import imageio_ffmpeg
    return imageio_ffmpeg.get_ffmpeg_exe()


def _extract_subject_queries(subject: str, headline: str) -> list[str]:
    queries = []
    if subject and subject.strip():
        queries.append(subject.strip())
    if headline:
        # Extract 2-3 word capitalized proper names (e.g., "John Bolton", "Dario Amodei", "Donald Trump")
        names = re.findall(r"\b[A-Z][a-z]+(?:\s+[A-Z][a-z]+){1,2}\b", headline)
        stop = {"The White", "United States", "White House", "Breaking News", "New York", "Wall Street"}
        for n in names:
            if n not in stop and n not in queries:
                queries.append(n)
        if not queries:
            queries.append(" ".join(headline.split()[:4]))
    return queries[:3]


def fetch_wikipedia_subject_photo(subject: str, headline: str, cache_path: Path) -> Image.Image | None:
    """Fallback: fetches a real high-res portrait/photo of the main subject from Wikipedia/Wikimedia."""
    for q in _extract_subject_queries(subject, headline):
        try:
            api = (
                "https://en.wikipedia.org/w/api.php?action=query&format=json"
                "&generator=search&gsrlimit=4&prop=pageimages&pithumbsize=1200&pilicense=any&gsrsearch="
                + urllib.parse.quote(q)
            )
            req = urllib.request.Request(api, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=12) as r:
                data = json.loads(r.read().decode("utf-8"))
            pages = sorted(data.get("query", {}).get("pages", {}).values(), key=lambda p: p.get("index", 99))
            for pg in pages:
                src = pg.get("thumbnail", {}).get("source", "")
                if not src or src.lower().endswith(".svg"):
                    continue
                ireq = urllib.request.Request(src, headers={"User-Agent": UA})
                with urllib.request.urlopen(ireq, timeout=12) as ir:
                    cache_path.write_bytes(ir.read())
                im = Image.open(cache_path).convert("RGB")
                if im.width >= 300 and im.height >= 200:
                    if im.width < 1080:
                        scale = 1200 / max(1, im.width)
                        im = im.resize((int(im.width * scale), int(im.height * scale)), Image.LANCZOS)
                    print(f"[PHOTO FALLBACK OK] Wikipedia subject '{q}' -> {pg.get('title', '')}")
                    return im
        except Exception:
            continue
    return None


def fetch_wikimedia_commons_photo(query: str, cache_path: Path) -> Image.Image | None:
    """Searches Wikimedia Commons (namespace 6 files) for real Public-Domain / CC JPEG/PNG photos."""
    if not query or not query.strip():
        return None
    try:
        api = (
            "https://commons.wikimedia.org/w/api.php?action=query&format=json"
            "&generator=search&gsrnamespace=6&gsrlimit=6&prop=imageinfo"
            "&iiprop=url|mime|size&iiurlwidth=1200&gsrsearch="
            + urllib.parse.quote(query.strip())
        )
        req = urllib.request.Request(api, headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=12) as r:
            data = json.loads(r.read().decode("utf-8"))
        pages = sorted(data.get("query", {}).get("pages", {}).values(), key=lambda p: p.get("index", 99))
        for pg in pages:
            ii = (pg.get("imageinfo") or [{}])[0]
            mime = (ii.get("mime") or "").lower()
            if mime not in ("image/jpeg", "image/png"):
                continue
            src = ii.get("thumburl") or ii.get("url") or ""
            if not src:
                continue
            ireq = urllib.request.Request(src, headers={"User-Agent": UA})
            with urllib.request.urlopen(ireq, timeout=12) as ir:
                cache_path.write_bytes(ir.read())
            im = Image.open(cache_path).convert("RGB")
            if im.width >= 350 and im.height >= 200:
                if im.width < 1080:
                    scale = 1200 / max(1, im.width)
                    im = im.resize((int(im.width * scale), int(im.height * scale)), Image.LANCZOS)
                print(f"[PHOTO2 COMMONS OK] '{query}' -> {pg.get('title', '')[:60]}")
                return im
    except Exception:
        pass
    return None


def _topic_fallback_query(headline: str) -> str:
    h = (headline or "").lower()
    if any(k in h for k in ("ai", "artificial intelligence", "chip", "nvidia", "tech", "data center", "anthropic", "openai", "google")):
        return "Data center server room"
    if any(k in h for k in ("pentagon", "military", "army", "navy", "air force", "f-16", "missile", "war", "strike", "defense", "iran")):
        return "The Pentagon aerial"
    if any(k in h for k in ("congress", "senate", "house", "lawmaker", "gop", "democrat", "bill")):
        return "United States Capitol"
    if any(k in h for k in ("trump", "white house", "president", "administration", "tariff")):
        return "White House Washington"
    if any(k in h for k in ("court", "judge", "supreme", "sentenced", "trial", "fbi", "doj")):
        return "Supreme Court of the United States"
    if any(k in h for k in ("market", "stock", "fed", "economy", "inflation", "wall street", "bank", "oil", "price")):
        return "New York Stock Exchange"
    if any(k in h for k in ("storm", "blackout", "grid", "power", "flood", "wildfire", "climate", "el nino", "hurricane")):
        return "Electrical substation power lines"
    return "United Nations Headquarters"


def fetch_secondary_photo(sec_query: str, headline: str, cache_path: Path) -> Image.Image | None:
    if sec_query:
        im = fetch_wikipedia_subject_photo(sec_query, "", cache_path)
        if im is not None:
            return im
        im = fetch_wikimedia_commons_photo(sec_query, cache_path)
        if im is not None:
            return im
    fb_q = _topic_fallback_query(headline)
    im = fetch_wikipedia_subject_photo(fb_q, "", cache_path)
    if im is not None:
        return im
    return fetch_wikimedia_commons_photo(fb_q, cache_path)


def download_photo(url: str, cache_path: Path, subject: str = "", headline: str = "") -> Image.Image:
    if url and url.startswith("http"):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=15) as r:
                raw = r.read()
            with Image.open(io.BytesIO(raw)) as src_im:
                im = src_im.convert("RGB")
            if im.width >= 350 and im.height >= 200:
                if im.width < 1080:
                    scale = 1200 / max(1, im.width)
                    im = im.resize((int(im.width * scale), int(im.height * scale)), Image.LANCZOS)
                cache_path.parent.mkdir(parents=True, exist_ok=True)
                im.save(cache_path, format="JPEG", quality=90)
                return im
        except Exception:
            pass
    fb = fetch_wikipedia_subject_photo(subject, headline, cache_path)
    if fb is not None:
        return fb
    return Image.new("RGB", (1200, 800), (24, 34, 52))


def smooth_ken_burns(im: Image.Image, tw: int, th: int, t_norm: float, zoom_end: float = 1.09, pan_x: float = 0.03) -> Image.Image:
    ease = t_norm * t_norm * (3.0 - 2.0 * t_norm)
    zoom = 1.0 + (zoom_end - 1.0) * ease
    iw, ih = im.size
    base_scale = max(tw / iw, th / ih) * zoom
    inv = 1.0 / base_scale
    src_w, src_h = tw * inv, th * inv
    cx = iw * 0.5 + iw * pan_x * (ease - 0.5)
    cy = ih * 0.42
    x0 = max(0.0, min(iw - src_w, cx - src_w * 0.5))
    y0 = max(0.0, min(ih - src_h, cy - src_h * 0.5))
    return im.transform((tw, th), Image.AFFINE, (inv, 0.0, x0, 0.0, inv, y0), resample=Image.BICUBIC)


def paste_rounded_photo(canvas: Image.Image, im: Image.Image, box: tuple[int, int, int, int], t_norm: float, radius: int = 20, border_col: tuple[int, int, int] | None = None, pan_x: float = 0.03):
    x0, y0, x1, y1 = box
    tw, th = x1 - x0, y1 - y0
    crop = smooth_ken_burns(im, tw, th, t_norm, zoom_end=1.08, pan_x=pan_x)
    mask = Image.new("L", (tw, th), 0)
    ImageDraw.Draw(mask).rounded_rectangle([0, 0, tw - 1, th - 1], radius=radius, fill=255)
    canvas.paste(crop, (x0, y0), mask)
    if border_col:
        ImageDraw.Draw(canvas).rounded_rectangle([x0, y0, x1, y1], radius=radius, outline=border_col, width=4)


_GRADIENT_CACHE: dict[tuple[int, int, int, int, int], Image.Image] = {}


def _get_vertical_gradient(w: int, h: int, y_start: int, a_top: int, a_bot: int) -> Image.Image:
    key = (w, h, y_start, a_top, a_bot)
    cached = _GRADIENT_CACHE.get(key)
    if cached is not None:
        return cached
    strip = Image.new("RGBA", (1, h), (0, 0, 0, 0))
    span = max(1, h - y_start)
    for y in range(h):
        if y < y_start:
            a = a_top
        else:
            p = (y - y_start) / span
            a = int(a_top + (a_bot - a_top) * p)
        strip.putpixel((0, y), (6, 10, 20, max(0, min(255, a))))
    grad = strip.resize((w, h), Image.Resampling.NEAREST)
    _GRADIENT_CACHE[key] = grad
    return grad


def build_cinematic_bg(ch: dict, t_sec: float, blurred_photo: Image.Image, video_frame: Image.Image | None, t_norm: float = 0.0) -> Image.Image:
    if video_frame is not None:
        base = video_frame.resize((W // 4, H // 4), Image.Resampling.BILINEAR).filter(ImageFilter.GaussianBlur(radius=4)).resize((W, H), Image.Resampling.BILINEAR)
    else:
        base = smooth_ken_burns(blurred_photo, W, H, t_norm, zoom_end=1.08, pan_x=0.02)
    grad = _get_vertical_gradient(W, H, 0, 140, 185)
    return Image.alpha_composite(base.convert("RGBA"), grad).convert("RGB")


def build_background(ch: dict, t_sec: float, blurred_photo: Image.Image, video_frame: Image.Image | None) -> Image.Image:
    th = ch["theme"]
    mode = th["mode"]
    tint = Image.new("RGB", (W, H), hex_rgb(th["bg"]))
    if video_frame is not None:
        # Composite REAL 30fps public-domain video footage with subtle editorial tint for high text readability
        alpha = 0.42 if mode != "light_paper" else 0.70
        return Image.blend(video_frame, tint, alpha)

    # Fallback if B-roll unavailable
    canvas = Image.blend(blurred_photo, tint, 0.78 if mode != "light_paper" else 0.88)
    draw = ImageDraw.Draw(canvas, "RGBA")
    offset = (t_sec * 42) % 120
    for x in range(-120, W + 120, 120):
        draw.line([(x + offset, 0), (x + offset, H)], fill=(255, 255, 255, 16), width=1)
    return canvas


def draw_channel_frame(draw: ImageDraw.ImageDraw, ch: dict, t_sec: float):
    """Draws signature broadcast frame overlays for specialized channels (ATW AI/tech, MSP finance, etc.)."""
    mode = ch["theme"].get("mode", "")
    acc = hex_rgb(ch["theme"]["accent"])
    hi = hex_rgb(ch["theme"]["highlight"])
    if mode == "grid_amber":
        # Clean full-bleed broadcast rail (no repeating hazard stripes or heavy corner brackets)
        draw.rectangle([0, 0, W, 4], fill=acc)
    elif mode == "emerald_pulse":
        # Main Street Pulse Emerald Finance Creator Frame: emerald rail + gold pulse + side hairlines + scrolling creator ticker
        acc_dark = hex_rgb(ch["theme"].get("accent_dark", ch["theme"]["accent"]))
        draw.rectangle([0, 0, W, 6], fill=acc)
        px = int((t_sec * 340) % (W + 240)) - 240
        if px + 200 > 0 and px < W:
            draw.rectangle([max(0, px), 0, min(W, px + 200), 6], fill=hi)
        draw.line([(18, 170), (18, H - 150)], fill=acc_dark, width=2)
        draw.line([(W - 18, 170), (W - 18, H - 150)], fill=acc_dark, width=2)
        for (cx, cy, dx, dy) in [(18, 170, 1, 1), (W - 18, 170, -1, 1), (18, H - 150, 1, -1), (W - 18, H - 150, -1, -1)]:
            draw.line([(cx, cy), (cx + dx * 28, cy)], fill=acc, width=4)
            draw.line([(cx, cy), (cx, cy + dy * 28)], fill=hi, width=4)
        # Bottom scrolling creator ticker bar (no MWN / no BREAKING)
        ty0, ty1 = H - 54, H - 16
        draw.rectangle([0, ty0, W, ty1], fill=(9, 19, 29))
        draw.rectangle([0, ty0, W, ty0 + 2], fill=acc)
        ticker_msg = "MAIN STREET PULSE  \u2022  MONEY PULSE  \u2022  MARKET CHECK  \u2022  COST OF LIVING  \u2022  "
        f_tick = load_font(22, True)
        msg_w = max(1, int(draw.textlength(ticker_msg, font=f_tick)))
        scroll_x = -int((t_sec * 95) % msg_w)
        while scroll_x < W:
            draw.text((scroll_x, ty0 + 8), ticker_msg, font=f_tick, fill=(226, 232, 240))
            scroll_x += msg_w
    elif mode == "readiness_olive":
        draw.rectangle([0, 0, W, 8], fill=acc)
        b = 44
        for (cx, cy, dx, dy) in [(24, 34, 1, 1), (W - 24, 34, -1, 1), (24, H - 34, 1, -1), (W - 24, H - 34, -1, -1)]:
            draw.line([(cx, cy), (cx + dx * b, cy)], fill=hi, width=5)
            draw.line([(cx, cy), (cx, cy + dy * b)], fill=hi, width=5)
        for ry in range(280, 1400, 140):
            draw.line([(10, ry), (20, ry)], fill=acc, width=3)
            draw.line([(W - 20, ry), (W - 10, ry)], fill=acc, width=3)
    elif mode == "tech_cyber":
        # Futuristic AI & Silicon HUD Frame: glowing cyan top rail + sleek L-brackets + circuit node dots
        draw.rectangle([0, 0, W, 8], fill=acc)
        b = 52
        for (cx, cy, dx, dy) in [(24, 34, 1, 1), (W - 24, 34, -1, 1), (24, H - 34, 1, -1), (W - 24, H - 34, -1, -1)]:
            draw.line([(cx, cy), (cx + dx * b, cy)], fill=acc, width=4)
            draw.line([(cx, cy), (cx, cy + dy * b)], fill=acc, width=4)
            draw.ellipse([cx + dx * b - 5, cy - 5, cx + dx * b + 5, cy + 5], fill=hi)
    elif mode == "atlas_forest":
        acc_dark = hex_rgb(ch["theme"].get("accent_dark", ch["theme"]["accent"]))
        draw.rectangle([0, 0, W, 6], fill=acc)
        px = int((t_sec * 300) % (W + 220)) - 220
        if px + 180 > 0 and px < W:
            draw.rectangle([max(0, px), 0, min(W, px + 180), 6], fill=hi)
        draw.line([(20, 170), (20, H - 150)], fill=acc_dark, width=2)
        draw.line([(W - 20, 170), (W - 20, H - 150)], fill=acc_dark, width=2)
        ty0, ty1 = H - 54, H - 16
        draw.rectangle([0, ty0, W, ty1], fill=(6, 19, 14))
        draw.rectangle([0, ty0, W, ty0 + 2], fill=acc)
        ticker_msg = "ATLAS MACRO  \u2022  GLOBAL SHIFT  \u2022  MACRO BRIEF  \u2022  WORLD ECONOMY  \u2022  "
        f_tick = load_font(22, True)
        msg_w = max(1, int(draw.textlength(ticker_msg, font=f_tick)))
        scroll_x = -int((t_sec * 90) % msg_w)
        while scroll_x < W:
            draw.text((scroll_x, ty0 + 8), ticker_msg, font=f_tick, fill=(220, 252, 231))
            scroll_x += msg_w
    elif mode == "stormline_cyan":
        draw.rectangle([0, 0, W, 8], fill=acc)
        px = int((t_sec * 360) % (W + 240)) - 240
        if px + 200 > 0 and px < W:
            draw.rectangle([max(0, px), 0, min(W, px + 200), 8], fill=hi)
        b = 46
        for (cx, cy, dx, dy) in [(24, 34, 1, 1), (W - 24, 34, -1, 1), (24, H - 70, 1, -1), (W - 24, H - 70, -1, -1)]:
            draw.line([(cx, cy), (cx + dx * b, cy)], fill=acc, width=4)
            draw.line([(cx, cy), (cx, cy + dy * b)], fill=hi, width=4)
        ty0, ty1 = H - 54, H - 16
        draw.rectangle([0, ty0, W, ty1], fill=(5, 19, 26))
        draw.rectangle([0, ty0, W, ty0 + 2], fill=acc)
        ticker_msg = "STORMLINE READY  \u2022  STORM WATCH  \u2022  GRID ALERT  \u2022  HOME READY  \u2022  "
        f_tick = load_font(22, True)
        msg_w = max(1, int(draw.textlength(ticker_msg, font=f_tick)))
        scroll_x = -int((t_sec * 100) % msg_w)
        while scroll_x < W:
            draw.text((scroll_x, ty0 + 8), ticker_msg, font=f_tick, fill=(224, 242, 254))
            scroll_x += msg_w
    elif mode == "everyday_gold":
        draw.rectangle([0, 0, W, 8], fill=acc)
        px = int((t_sec * 340) % (W + 240)) - 240
        if px + 200 > 0 and px < W:
            draw.rectangle([max(0, px), 0, min(W, px + 200), 8], fill=hi)
        b = 42
        for (cx, cy, dx, dy) in [(24, 34, 1, 1), (W - 24, 34, -1, 1), (24, H - 70, 1, -1), (W - 24, H - 70, -1, -1)]:
            draw.line([(cx, cy), (cx + dx * b, cy)], fill=acc, width=4)
            draw.line([(cx, cy), (cx, cy + dy * b)], fill=hi, width=4)
        ty0, ty1 = H - 54, H - 16
        draw.rectangle([0, ty0, W, ty1], fill=(20, 18, 10))
        draw.rectangle([0, ty0, W, ty0 + 2], fill=acc)
        ticker_msg = "EVERYDAY DOLLAR  \u2022  WALLET BRIEF  \u2022  COST OF LIVING  \u2022  US HOUSEHOLDS  \u2022  "
        f_tick = load_font(22, True)
        msg_w = max(1, int(draw.textlength(ticker_msg, font=f_tick)))
        scroll_x = -int((t_sec * 95) % msg_w)
        while scroll_x < W:
            draw.text((scroll_x, ty0 + 8), ticker_msg, font=f_tick, fill=(254, 249, 195))
            scroll_x += msg_w
    elif mode in ("silicon_indigo", "clearcents_amber", "homegrid_teal", "plain_violet"):
        acc_dark = hex_rgb(ch["theme"].get("accent_dark", ch["theme"]["accent"]))
        sub_bg = hex_rgb(ch["theme"].get("sub_bg", ch["theme"]["bg"]))
        draw.rectangle([0, 0, W, 8], fill=acc)
        px = int((t_sec * 320) % (W + 240)) - 240
        if px + 200 > 0 and px < W:
            draw.rectangle([max(0, px), 0, min(W, px + 200), 8], fill=hi)
        if mode == "silicon_indigo":
            b = 50
            for (cx, cy, dx, dy) in [(22, 34, 1, 1), (W - 22, 34, -1, 1), (22, H - 70, 1, -1), (W - 22, H - 70, -1, -1)]:
                draw.line([(cx, cy), (cx + dx * b, cy)], fill=acc, width=4)
                draw.line([(cx, cy), (cx, cy + dy * b)], fill=hi, width=4)
                draw.ellipse([cx + dx * b - 5, cy - 5, cx + dx * b + 5, cy + 5], fill=hi)
            ticker_msg = "SILICON SHIFT  \u2022  TECH SHIFT  \u2022  AI BRIEF  \u2022  SILICON WATCH  \u2022  "
            tick_col = (224, 242, 254)
        elif mode == "clearcents_amber":
            draw.line([(18, 172), (18, H - 150)], fill=acc_dark, width=3)
            draw.line([(W - 18, 172), (W - 18, H - 150)], fill=acc_dark, width=3)
            for (cx, cy, dx, dy) in [(18, 172, 1, 1), (W - 18, 172, -1, 1), (18, H - 150, 1, -1), (W - 18, H - 150, -1, -1)]:
                draw.line([(cx, cy), (cx + dx * 32, cy)], fill=acc, width=4)
                draw.line([(cx, cy), (cx, cy + dy * 32)], fill=hi, width=4)
            ticker_msg = "CLEAR CENTS DAILY  \u2022  MONEY BRIEF  \u2022  WALLET CHECK  \u2022  HOUSEHOLD COST  \u2022  "
            tick_col = (254, 243, 199)
        elif mode == "homegrid_teal":
            for ry in range(260, 1460, 130):
                draw.line([(10, ry), (24, ry)], fill=acc, width=3)
                draw.line([(W - 24, ry), (W - 10, ry)], fill=acc, width=3)
            for (cx, cy, dx, dy) in [(24, 34, 1, 1), (W - 24, 34, -1, 1), (24, H - 70, 1, -1), (W - 24, H - 70, -1, -1)]:
                draw.line([(cx, cy), (cx + dx * 44, cy)], fill=hi, width=4)
                draw.line([(cx, cy), (cx, cy + dy * 44)], fill=acc, width=4)
            ticker_msg = "HOME GRID GUIDE  \u2022  GRID GUIDE  \u2022  POWER WATCH  \u2022  72H READY  \u2022  "
            tick_col = (204, 251, 241)
        else:
            draw.rectangle([0, 14, W, 17], fill=acc_dark)
            for (cx, cy, dx, dy) in [(26, 36, 1, 1), (W - 26, 36, -1, 1), (26, H - 72, 1, -1), (W - 26, H - 72, -1, -1)]:
                draw.line([(cx, cy), (cx + dx * 36, cy)], fill=hi, width=3)
                draw.line([(cx, cy), (cx, cy + dy * 36)], fill=acc, width=3)
            ticker_msg = "PLAIN CONTEXT  \u2022  60S EXPLAINER  \u2022  THE CONTEXT  \u2022  PLAIN ENGLISH  \u2022  "
            tick_col = (237, 233, 254)
        ty0, ty1 = H - 54, H - 16
        draw.rectangle([0, ty0, W, ty1], fill=sub_bg)
        draw.rectangle([0, ty0, W, ty0 + 2], fill=acc)
        f_tick = load_font(22, True)
        msg_w = max(1, int(draw.textlength(ticker_msg, font=f_tick)))
        scroll_x = -int((t_sec * 95) % msg_w)
        while scroll_x < W:
            draw.text((scroll_x, ty0 + 8), ticker_msg, font=f_tick, fill=tick_col)
            scroll_x += msg_w


def draw_badge(draw: ImageDraw.ImageDraw, ch: dict, t_sec: float, channel_key: str = ""):
    draw_channel_frame(draw, ch, t_sec)
    th = ch["theme"]
    mode = th.get("mode", "")
    ck = (channel_key or "").strip().lower()
    f_badge = load_font(34, True)
    text = ch["badge"]
    bx, by = 56, 72
    if mode == "emerald_pulse":
        acc = hex_rgb(th["accent"])
        acc_dark = hex_rgb(th.get("accent_dark", th["accent"]))
        hi = hex_rgb(th["highlight"])
        tw = int(draw.textlength(text, font=f_badge))
        draw.rounded_rectangle([bx, by, bx + tw + 64, by + 64], radius=10, fill=(9, 19, 29), outline=acc, width=3)
        draw.rectangle([bx, by + 6, bx + 10, by + 58], fill=acc_dark)
        draw.text((bx + 24, by + 13), text, font=f_badge, fill=(255, 255, 255))
        draw.ellipse([bx + tw + 36, by + 24, bx + tw + 50, by + 38], fill=hi if int(t_sec * 2) % 2 == 0 else acc)
        # Top-right creator label pill (no 60S LIVE / no BREAKING)
        f_live = load_font(26, True)
        lbl = "MONEY PULSE"
        lw = int(draw.textlength(lbl, font=f_live))
        rx1 = W - 56
        rx0 = rx1 - lw - 68
        draw.rounded_rectangle([rx0, 72, rx1, 136], radius=10, fill=(9, 19, 29), outline=acc, width=2)
        dot_col = acc if int(t_sec * 2) % 2 == 0 else hi
        draw.ellipse([rx0 + 18, 94, rx0 + 36, 112], fill=dot_col)
        draw.text((rx0 + 48, 88), lbl, font=f_live, fill=(248, 250, 252))
        return
    if mode in ("atlas_forest", "stormline_cyan", "everyday_gold", "silicon_indigo", "clearcents_amber", "homegrid_teal", "plain_violet"):
        acc = hex_rgb(th["accent"])
        acc_dark = hex_rgb(th.get("accent_dark", ch["theme"]["accent"]))
        hi = hex_rgb(th["highlight"])
        bg_pill = hex_rgb(th.get("sub_bg", th["bg"]))
        lbl_map = {
            "atlas_forest": "GLOBAL MACRO",
            "everyday_gold": "WALLET BRIEF",
            "stormline_cyan": "STORM WATCH",
            "silicon_indigo": "TECH SHIFT",
            "clearcents_amber": "MONEY BRIEF",
            "homegrid_teal": "GRID GUIDE",
            "plain_violet": "60S EXPLAINER",
        }
        lbl = lbl_map.get(mode, "DAILY BRIEF")
        tw = int(draw.textlength(text, font=f_badge))
        draw.rounded_rectangle([bx, by, bx + tw + 64, by + 64], radius=10, fill=bg_pill, outline=acc, width=3)
        draw.rectangle([bx, by + 6, bx + 10, by + 58], fill=acc_dark)
        draw.text((bx + 24, by + 13), text, font=f_badge, fill=(255, 255, 255))
        draw.ellipse([bx + tw + 36, by + 24, bx + tw + 50, by + 38], fill=hi if int(t_sec * 2) % 2 == 0 else acc)
        f_live = load_font(26, True)
        lw = int(draw.textlength(lbl, font=f_live))
        rx1 = W - 56
        rx0 = rx1 - lw - 68
        draw.rounded_rectangle([rx0, 72, rx1, 136], radius=10, fill=bg_pill, outline=acc, width=2)
        dot_col = acc if int(t_sec * 2) % 2 == 0 else hi
        draw.ellipse([rx0 + 18, 94, rx0 + 36, 112], fill=dot_col)
        draw.text((rx0 + 48, 88), lbl, font=f_live, fill=(248, 250, 252))
        return
    tw = int(draw.textlength(text, font=f_badge))
    draw.rounded_rectangle([bx, by, bx + tw + 44, by + 64], radius=8, fill=hex_rgb(th["accent"]))
    draw.text((bx + 22, by + 13), text, font=f_badge, fill=(255, 255, 255))
    if ck == "mwn" and int(t_sec * 2) % 2 == 0:
        draw.ellipse([W - 96, 88, W - 72, 112], fill=hex_rgb(th["accent"]))


def _build_subtitle_chunks(
    draw: ImageDraw.ImageDraw,
    text: str,
    font: ImageFont.FreeTypeFont,
    max_width: int = W - 180,
    max_words: int = 8,
) -> list[list[str]]:
    words = [w for w in (text or "").strip().split() if w]
    if not words:
        return []
    chunks: list[list[str]] = []
    cur: list[str] = []
    for w in words:
        cur.append(w)
        # Natural phrase break on punctuation when chunk already has >= 3 words, or at max_words
        if len(cur) >= max_words or (len(cur) >= 3 and w[-1] in ".?!,;:") or len(cur) >= 6:
            # Verify it fits in <= 2 lines within max_width
            lines: list[str] = []
            line = ""
            for cw in cur:
                cand = f"{line} {cw}".strip()
                if draw.textlength(cand, font=font) <= max_width:
                    line = cand
                else:
                    if line:
                        lines.append(line)
                    line = cw
            if line:
                lines.append(line)
            if len(lines) <= 2:
                chunks.append(cur)
                cur = []
            else:
                # Pop last word so current chunk stays <= 2 lines
                last = cur.pop()
                if cur:
                    chunks.append(cur)
                cur = [last]
    if cur:
        chunks.append(cur)
    return chunks


def draw_subtitle(draw: ImageDraw.ImageDraw, ch: dict, text: str, progress: float):
    th = ch["theme"]
    f_sub = load_font(42, True)
    chunks = _build_subtitle_chunks(draw, text, f_sub, max_width=W - 180, max_words=8)
    if not chunks:
        return

    all_words = [w for ck in chunks for w in ck]
    total_words = len(all_words)
    clamped_prog = max(0.0, min(0.9999, float(progress)))
    global_word_idx = min(total_words - 1, int(clamped_prog * total_words))

    # Locate which chunk contains global_word_idx
    running = 0
    active_chunk = chunks[0]
    active_local_idx = 0
    for ck in chunks:
        if running + len(ck) > global_word_idx:
            active_chunk = ck
            active_local_idx = global_word_idx - running
            break
        running += len(ck)

    # Wrap active_chunk into 1 or 2 lines within W - 180
    lines: list[list[str]] = []
    cur_line: list[str] = []
    for w in active_chunk:
        cand = " ".join(cur_line + [w])
        if draw.textlength(cand, font=f_sub) <= (W - 180):
            cur_line.append(w)
        else:
            if cur_line:
                lines.append(cur_line)
            cur_line = [w]
    if cur_line:
        lines.append(cur_line)
    lines = lines[:2]

    y_base = 1480
    word_counter = 0
    for li, line_words in enumerate(lines):
        line_str = " ".join(line_words)
        lw = int(draw.textlength(line_str, font=f_sub))
        x0 = (W - lw) // 2
        y0 = y_base + li * 66
        draw.rounded_rectangle([x0 - 26, y0 - 12, x0 + lw + 26, y0 + 54], radius=14, fill=hex_rgb(th["sub_bg"]))
        cx = x0
        for wi, w in enumerate(line_words):
            color = hex_rgb(th["sub_accent"]) if word_counter == active_local_idx else (255, 255, 255)
            suffix = " " if wi < len(line_words) - 1 else ""
            draw.text((cx, y0), w + suffix, font=f_sub, fill=color)
            cx += int(draw.textlength(w + suffix, font=f_sub))
            word_counter += 1


def draw_progress_bar(draw: ImageDraw.ImageDraw, ch: dict, global_prog: float):
    draw.rectangle([0, H - 12, W, H], fill=(0, 0, 0))
    draw.rectangle([0, H - 12, int(W * global_prog), H], fill=hex_rgb(ch["theme"]["accent"]))


def draw_credit(draw: ImageDraw.ImageDraw, source: str, mode: str = ""):
    f_cr = load_font(24, False)
    txt = f"Source: {source} · Public-Domain Footage"
    tw = int(draw.textlength(txt, font=f_cr))
    y_bot = H - 68 if mode in ("emerald_pulse", "atlas_forest", "stormline_cyan", "everyday_gold") else H - 46
    y_top = y_bot - 50
    draw.rounded_rectangle([W - tw - 66, y_top, W - 36, y_bot], radius=8, fill=(0, 0, 0))
    draw.text((W - tw - 51, y_top + 12), txt, font=f_cr, fill=(220, 224, 230))


POINTS_LAYOUTS = ("timeline", "versus_split", "kpi_cards", "cause_effect", "numbered_cards")


def pick_points_layout(scene: dict, variant: str = "", title: str = "") -> str:
    explicit = (scene.get("layout") or "").strip().lower()
    if explicit in POINTS_LAYOUTS:
        return explicit
    if variant == "versus_conflict":
        return "versus_split"
    if variant in ("stat_flash", "daily_60s_brief"):
        return "kpi_cards"
    if variant == "timeline_chronicle":
        return "timeline"
    seed = (title or scene.get("heading") or "mwn").encode("utf-8")
    return ("numbered_cards", "cause_effect", "kpi_cards", "versus_split", "timeline")[zlib.crc32(seed) % 5]


def _extract_kpi_badge(text: str, fallback_idx: int) -> tuple[str, str]:
    txt = (text or "").strip()
    m = re.search(
        r"(\$\s*\d+(?:[.,]\d+)?(?:\s*[KMBT](?!\w))?|\d+(?:[.,]\d+)?\s*(?:%|(?:BPS|GW|MW|JOBS|HOURS|DAYS|[KMBT])(?!\w))|\b\d{2,4}\b)",
        txt,
        re.I,
    )
    if m:
        badge = re.sub(r"\s+", " ", m.group(1).strip()).upper()
        badge = re.sub(r"\$\s+", "$", badge)
        badge = re.sub(r"\s+([%KMBT])$", r"\1", badge)
        return badge[:14], txt
    words = [w for w in re.findall(r"[A-Za-z0-9]+", txt) if len(w) >= 3]
    badge = (words[0].upper() if words else f"KEY 0{fallback_idx + 1}")[:12]
    return badge, txt


def pick_outro_cta(ch: dict, scene: dict, outro_style: str = "", title: str = "", channel_key: str = "") -> tuple[str, str]:
    style = (scene.get("outro_style") or outro_style or "").strip().lower()
    ck = (channel_key or "").strip().lower()
    ctx = f"{title} {scene.get('narration', '')}".lower()
    is_alert_ctx = bool(
        re.search(
            r"\b(storm|hurricane|tornado|wildfire|blackout|outage|power grid|grid|ercot|fema|heatwave|flood|blizzard|emergency|alert|evacuat|readiness)\b",
            ctx,
        )
    )
    if style == "alerts_tool" or ck == "sd" or is_alert_ctx:
        return ("STATE ALERTS IN COMMENTS ↓", "Check your state's 72-hour readiness tool below")
    if style in ("debate_cliffhanger", "short_punchy_stop"):
        return ("WHAT'S YOUR TAKE? ↓", "Drop your opinion below — full report in comments")
    if style == "follow_daily":
        return ("STAY AHEAD OF U.S. NEWS", f"Save this clip & follow {ch['name']} for daily briefings")
    if style in ("read_full", "missing_detail", "first_comment_pointer", "insider_follow_up"):
        if ck == "mwn":
            return ("FULL BREAKDOWN IN COMMENTS ↓", "Read the complete MWN report & source links below")
        return ("FULL BREAKDOWN IN COMMENTS ↓", f"Read the full {ch['name']} breakdown & sources below")

    rot_key = ("read_full", "debate_cliffhanger", "follow_daily")[
        zlib.crc32((title or scene.get("narration") or ch["name"]).encode("utf-8")) % 3
    ]
    if rot_key == "debate_cliffhanger":
        return ("WHAT'S YOUR TAKE? ↓", "Drop your opinion below — full report in comments")
    if rot_key == "follow_daily":
        return ("STAY AHEAD OF U.S. NEWS", f"Save this clip & follow {ch['name']} for daily briefings")
    if ck == "mwn":
        return ("FULL BREAKDOWN IN COMMENTS ↓", "Read the complete MWN report & source links below")
    return ("FULL BREAKDOWN IN COMMENTS ↓", f"Read the full {ch['name']} breakdown & sources below")


HOOK_STYLES = ("editorial_card", "cinematic_full", "split_50_50")


def pick_hook_style(scene: dict, title: str = "") -> str:
    explicit = (scene.get("hook_style") or "").strip().lower()
    if explicit in HOOK_STYLES:
        return explicit
    seed = (title or scene.get("headline") or "mwn").encode("utf-8")
    return HOOK_STYLES[zlib.crc32(seed) % len(HOOK_STYLES)]


_HOOK_STOPWORDS = {
    "THE", "AND", "FOR", "WITH", "THAT", "THIS", "FROM", "INTO", "OVER", "WHAT",
    "WILL", "HAVE", "BEEN", "THEY", "THEIR", "ABOUT", "AFTER", "COULD", "WOULD",
    "WHICH", "WHERE", "WHEN", "YOUR", "MORE", "THAN", "JUST", "SAYS", "SAID",
}


def _draw_highlighted_headline(draw: ImageDraw.ImageDraw, lines: list[str], font, x0: int, y0: int, line_h: int, highlight_col: tuple[int, int, int]):
    all_words = [w for ln in lines for w in ln.split()]
    power_indices: set[int] = set()
    scored = []
    for idx, w in enumerate(all_words):
        clean = re.sub(r"[^A-Za-z0-9$%]", "", w).upper()
        if any(ch.isdigit() for ch in clean) or "$" in clean or "%" in clean:
            scored.append((3, idx))
        elif len(clean) >= 5 and clean not in _HOOK_STOPWORDS:
            scored.append((2, idx))
    scored.sort(key=lambda x: (-x[0], x[1]))
    for _, idx in scored[:2]:
        power_indices.add(idx)

    sp_w = draw.textlength(" ", font=font)
    w_idx = 0
    for li, ln in enumerate(lines):
        cx = float(x0)
        cy = y0 + li * line_h
        for w in ln.split():
            col = highlight_col if w_idx in power_indices else (255, 255, 255)
            draw.text((int(cx) + 3, cy + 4), w, font=font, fill=(0, 0, 0))
            draw.text((int(cx), cy), w, font=font, fill=col)
            cx += draw.textlength(w, font=font) + sp_w
            w_idx += 1


def render_scene_frame(ch: dict, scene: dict, photo: Image.Image, blurred_photo: Image.Image, video_frame: Image.Image | None, source: str, t_norm: float, t_sec: float, global_prog: float, photo2: Image.Image | None = None, variant: str = "", title: str = "", outro_style: str = "", channel_key: str = "") -> Image.Image:
    th = ch["theme"]
    mode = th["mode"]
    stype = scene["type"]
    if mode == "grid_amber":
        base_im = video_frame if video_frame is not None else photo
        canvas = smooth_ken_burns(base_im, W, H, t_norm, zoom_end=1.08, pan_x=0.025)
        grad = _get_vertical_gradient(W, H, 520 if stype in ("hook", "outro") else 380, 10 if stype in ("hook", "outro") else 35, 220)
        canvas = Image.alpha_composite(canvas.convert("RGBA"), grad).convert("RGB")
    elif stype in ("evidence", "points", "outro"):
        canvas = build_cinematic_bg(ch, t_sec, blurred_photo, video_frame, t_norm=t_norm)
    else:
        canvas = build_background(ch, t_sec, blurred_photo, video_frame)

    if stype == "hook":
        hstyle = "cinematic_full" if mode == "grid_amber" else pick_hook_style(scene, title=title)
        if hstyle == "cinematic_full":
            base_im = video_frame if video_frame is not None else photo
            canvas = smooth_ken_burns(base_im, W, H, t_norm, zoom_end=1.08, pan_x=0.025)
            grad = _get_vertical_gradient(W, H, 480, 0, 238)
            canvas = Image.alpha_composite(canvas.convert("RGBA"), grad).convert("RGB")
            draw = ImageDraw.Draw(canvas)
            f_k = load_font(28, True)
            k_txt = resolve_scene_kicker(ch, scene, channel_key, title=title)
            kw = int(draw.textlength(k_txt, font=f_k))
            draw.rounded_rectangle([64, 835, min(W - 64, 100 + kw), 883], radius=8, fill=hex_rgb(th["accent"]))
            draw.text((82, 843), k_txt, font=f_k, fill=(255, 255, 255))
            headline_txt = strip_mwn_branding(scene["headline"], ch, channel_key).upper()
            f_head, h_lines = fit_text_lines(draw, headline_txt, max_width=W - 128, start_size=78, min_size=50, max_lines=4, bold=True)
            _draw_highlighted_headline(draw, h_lines, f_head, 64, 912, int(f_head.size * 1.18), hex_rgb(th["highlight"]))
            draw_badge(draw, ch, t_sec, channel_key=channel_key)
            draw_subtitle(draw, ch, strip_mwn_branding(scene["narration"], ch, channel_key), t_norm)
            draw_credit(draw, source, mode=mode)
            draw_progress_bar(draw, ch, global_prog)
            return canvas

        if hstyle == "split_50_50":
            top_im = smooth_ken_burns(photo, W, 940, t_norm, zoom_end=1.08, pan_x=0.03)
            canvas.paste(top_im, (0, 0))
            bot_src = video_frame if video_frame is not None else (photo2 or photo)
            bot_im = smooth_ken_burns(bot_src, W, H - 940, t_norm, zoom_end=1.07, pan_x=-0.025)
            bot_im = Image.blend(bot_im, Image.new("RGB", (W, H - 940), (8, 12, 22)), 0.38)
            canvas.paste(bot_im, (0, 940))
            draw = ImageDraw.Draw(canvas)
            draw.rectangle([0, 810, W, 1130], fill=(10, 15, 28))
            draw.rectangle([0, 810, W, 816], fill=hex_rgb(th["accent"]))
            draw.rectangle([0, 1124, W, 1130], fill=hex_rgb(th["accent"]))
            f_k = load_font(26, True)
            k_txt = resolve_scene_kicker(ch, scene, channel_key, title=title)
            kw = int(draw.textlength(k_txt, font=f_k))
            draw.rounded_rectangle([64, 834, min(W - 64, 100 + kw), 878], radius=8, fill=hex_rgb(th["accent"]))
            draw.text((82, 842), k_txt, font=f_k, fill=(255, 255, 255))
            headline_txt = strip_mwn_branding(scene["headline"], ch, channel_key)
            f_head, h_lines = fit_text_lines(draw, headline_txt, max_width=W - 128, start_size=56, min_size=34, max_lines=3, bold=True)
            _draw_highlighted_headline(draw, h_lines, f_head, 64, 896, int(f_head.size * 1.22), hex_rgb(th["highlight"]))
            draw_badge(draw, ch, t_sec, channel_key=channel_key)
            draw_subtitle(draw, ch, strip_mwn_branding(scene["narration"], ch, channel_key), t_norm)
            draw_credit(draw, source, mode=mode)
            draw_progress_bar(draw, ch, global_prog)
            return canvas

        top_h = 880 if mode != "light_paper" else 820
        p = smooth_ken_burns(photo, W, top_h, t_norm, zoom_end=1.10, pan_x=0.04)
        canvas.paste(p, (0, 0))
        draw = ImageDraw.Draw(canvas)
        if mode == "emerald_pulse":
            draw.rectangle([0, top_h - 4, W, top_h], fill=hex_rgb(th["accent"]))
        cy = 810 if mode != "light_paper" else 760
        slide = int((1.0 - min(1.0, t_norm * 4.5)) ** 2 * 40)
        draw.rounded_rectangle([54, cy + slide, W - 54, cy + 430 + slide], radius=18, fill=hex_rgb(th["card_bg"]))
        if mode == "emerald_pulse":
            draw.rectangle([54, cy + slide, 68, cy + 430 + slide], fill=hex_rgb(th["accent"]))
            f_kicker = load_font(28, True)
            k_txt = resolve_scene_kicker(ch, scene, channel_key, title=title, default_fallback="MONEY PULSE")
            kw = int(draw.textlength(k_txt, font=f_kicker))
            draw.rounded_rectangle([92, cy + 34 + slide, 128 + kw, cy + 82 + slide], radius=8, fill=hex_rgb(th["highlight"]))
            draw.text((110, cy + 42 + slide), k_txt, font=f_kicker, fill=(9, 19, 29))
        else:
            draw.rectangle([54, cy + slide, W - 54, cy + 14 + slide], fill=hex_rgb(th["accent"]))
            f_kicker = load_font(30, True)
            draw.text((92, cy + 42 + slide), resolve_scene_kicker(ch, scene, channel_key, title=title), font=f_kicker, fill=hex_rgb(th["accent"]))
        f_head = load_font(56, True)
        headline_txt = strip_mwn_branding(scene["headline"], ch, channel_key)
        for i, ln in enumerate(textwrap.wrap(headline_txt, width=23)[:4]):
            draw.text((92, cy + 98 + i * 72 + slide), ln, font=f_head, fill=hex_rgb(th["card_text"]))
        draw_badge(draw, ch, t_sec, channel_key=channel_key)
        draw_subtitle(draw, ch, strip_mwn_branding(scene["narration"], ch, channel_key), t_norm)
        draw_credit(draw, source, mode=mode)
        draw_progress_bar(draw, ch, global_prog)
        return canvas

    if mode == "grid_amber" and stype in ("context", "evidence", "points", "angle"):
        # Full-bleed Video-first translucent overlay (no 65% opaque black box)
        overlay = Image.new("RGBA", (W, H), (0, 0, 0, 0))
        odraw = ImageDraw.Draw(overlay)
        py0, py1 = 930, 1310
        odraw.rounded_rectangle([54, py0, W - 54, py1], radius=20, fill=(10, 14, 20, 152), outline=(*hex_rgb(th["accent"]), 210), width=2)
        odraw.rectangle([54, py0 + 18, 66, py1 - 18], fill=(*hex_rgb(th["accent"]), 255))
        canvas = Image.alpha_composite(canvas.convert("RGBA"), overlay).convert("RGB")
        draw = ImageDraw.Draw(canvas)
        draw_badge(draw, ch, t_sec, channel_key=channel_key)
        f_k = load_font(28, True)
        k_txt = (scene.get("heading") or scene.get("callout") or "KEY TAKEAWAY").upper()
        draw.text((92, py0 + 26), k_txt, font=f_k, fill=hex_rgb(th["highlight"]))
        if stype == "points":
            pts = [str(pt).strip() for pt in (scene.get("points") or []) if str(pt).strip()][:3]
            f_pt = load_font(34, True)
            cur_y = py0 + 78
            for idx_p, pt in enumerate(pts, 1):
                _, pt_lines = fit_text_lines(draw, f"{idx_p}. {pt}", max_width=W - 190, start_size=34, min_size=26, max_lines=2, bold=True)
                for ln in pt_lines:
                    draw.text((92, cur_y), ln, font=f_pt, fill=(248, 250, 252))
                    cur_y += 42
                cur_y += 8
        else:
            body_txt = (scene.get("fact") or scene.get("quote") or scene.get("angle_text") or scene.get("narration") or "").strip()
            f_body, b_lines = fit_text_lines(draw, body_txt, max_width=W - 190, start_size=42, min_size=30, max_lines=4, bold=True)
            for i, ln in enumerate(b_lines):
                draw.text((92, py0 + 84 + i * int(f_body.size * 1.25)), ln, font=f_body, fill=(248, 250, 252))
        draw_subtitle(draw, ch, scene["narration"], t_norm)
        draw_credit(draw, source, mode=mode)
        draw_progress_bar(draw, ch, global_prog)
        return canvas

    if stype == "daily_brief":
        top_h = 770
        p = smooth_ken_burns(photo, W, top_h, t_norm, zoom_end=1.10, pan_x=0.04)
        canvas.paste(p, (0, 0))
        draw = ImageDraw.Draw(canvas)
        draw.rectangle([0, top_h - 4, W, top_h], fill=hex_rgb(th["accent"]))
        slide = int((1.0 - min(1.0, t_norm * 4.5)) ** 2 * 36)
        cy = 795 + slide
        draw.rounded_rectangle([54, cy, W - 54, cy + 460], radius=20, fill=hex_rgb(th["card_bg"]), outline=hex_rgb(th["accent"]), width=2)
        draw.rectangle([54, cy, 68, cy + 460], fill=hex_rgb(th["accent"]))
        # Top row: gold kicker pill + emerald metric badge
        f_kicker = load_font(26, True)
        k_txt = resolve_scene_kicker(ch, scene, channel_key, title=title, default_fallback="MONEY PULSE")
        kw = int(draw.textlength(k_txt, font=f_kicker))
        draw.rounded_rectangle([92, cy + 28, 128 + kw, cy + 74], radius=8, fill=hex_rgb(th["highlight"]))
        draw.text((110, cy + 36), k_txt, font=f_kicker, fill=(9, 19, 29))
        stat_txt = strip_mwn_branding(str(scene.get("stat") or "MARKET CHECK"), ch, channel_key).strip().upper() or "MARKET CHECK"
        if _TV_BREAKING_LABEL_RE.search(stat_txt):
            stat_txt = "MARKET CHECK"
        f_stat = load_font(28, True)
        sw = int(draw.textlength(stat_txt, font=f_stat))
        draw.rounded_rectangle([W - 92 - sw - 36, cy + 26, W - 92, cy + 76], radius=8, fill=hex_rgb(th["accent"]))
        draw.text((W - 92 - sw - 18, cy + 35), stat_txt, font=f_stat, fill=(255, 255, 255))
        # Headline
        f_head = load_font(52, True)
        headline_txt = strip_mwn_branding(scene["headline"], ch, channel_key)
        for i, ln in enumerate(textwrap.wrap(headline_txt, width=23)[:3]):
            draw.text((92, cy + 102 + i * 72), ln, font=f_head, fill=hex_rgb(th["card_text"]))
        # Bottom wallet impact strip
        draw.rounded_rectangle([92, cy + 360, W - 92, cy + 432], radius=12, fill=(9, 19, 29))
        f_bot = load_font(30, True)
        bot_raw = strip_mwn_branding(scene.get("bottom_line") or "How this shifts American wallets", ch, channel_key)
        bot_txt = "→ " + bot_raw[:50]
        draw.text((114, cy + 378), bot_txt, font=f_bot, fill=hex_rgb(th["highlight"]))
        draw_badge(draw, ch, t_sec, channel_key=channel_key)
        draw_subtitle(draw, ch, strip_mwn_branding(scene["narration"], ch, channel_key), t_norm)
        draw_credit(draw, source, mode=mode)
        draw_progress_bar(draw, ch, global_prog)
        return canvas

    if stype == "evidence":
        sec_im = photo2 or photo
        paste_rounded_photo(canvas, sec_im, (64, 170, W - 64, 520), t_norm, radius=20, border_col=hex_rgb(th["accent"]), pan_x=-0.03)
        draw = ImageDraw.Draw(canvas)
        draw_badge(draw, ch, t_sec, channel_key=channel_key)
        cx0, cy0, cx1, cy1 = 64, 552, W - 64, 1170
        draw.rounded_rectangle([cx0, cy0, cx1, cy1], radius=20, fill=(255, 255, 255), outline=(226, 232, 240), width=2)

        ck_norm = (channel_key or "").strip().lower()
        if ck_norm == "mwn":
            # MWN Branded Newspaper Masthead
            draw.rounded_rectangle([cx0 + 36, cy0 + 24, cx0 + 150, cy0 + 68], radius=6, fill=(200, 16, 46))
            f_box = load_font(22, True)
            bw = int(draw.textlength("M | W | N", font=f_box))
            draw.text((cx0 + 36 + (114 - bw) // 2, cy0 + 34), "M | W | N", font=f_box, fill=(255, 255, 255))
            f_brand = load_font(25, True)
            draw.text((cx0 + 166, cy0 + 33), "MERIDIAN WORLD NEWS", font=f_brand, fill=(15, 23, 42))
            f_dom = load_font(24, True)
            dom_txt = "mwnwire.live"
            dom_w = int(draw.textlength(dom_txt, font=f_dom))
            draw.text((cx1 - 36 - dom_w, cy0 + 35), dom_txt, font=f_dom, fill=(200, 16, 46))
            draw.line([(cx0 + 36, cy0 + 82), (cx1 - 36, cy0 + 82)], fill=(203, 213, 225), width=2)
            draw.rectangle([cx0 + 36, cy0 + 81, cx0 + 166, cy0 + 85], fill=(200, 16, 46))
        else:
            # Independent Creator Card Header (no MWN / mwnwire.live branding)
            acc_rgb = hex_rgb(th["accent"])
            f_box = load_font(20, True)
            pill_lbl = ch.get("badge", ch["name"]).upper()
            bw = int(draw.textlength(pill_lbl, font=f_box))
            pill_w = min(320, bw + 32)
            draw.rounded_rectangle([cx0 + 36, cy0 + 24, cx0 + 36 + pill_w, cy0 + 68], radius=6, fill=acc_rgb)
            draw.text((cx0 + 52, cy0 + 35), pill_lbl, font=f_box, fill=(255, 255, 255))
            f_brand = load_font(24, True)
            draw.text((cx0 + 52 + pill_w, cy0 + 34), ch["name"].upper(), font=f_brand, fill=(15, 23, 42))
            draw.line([(cx0 + 36, cy0 + 82), (cx1 - 36, cy0 + 82)], fill=(203, 213, 225), width=2)
            draw.rectangle([cx0 + 36, cy0 + 81, cx0 + 36 + pill_w, cy0 + 85], fill=acc_rgb)

        # Body quote with animated highlighter sweep
        quote_txt = strip_mwn_branding(scene.get("quote", ""), ch, channel_key)
        f_body, quote_lines = fit_text_lines(draw, quote_txt, max_width=(cx1 - cx0 - 84), start_size=40, min_size=28, max_lines=6, bold=False)
        hl_idx = min(1, len(quote_lines) - 1)
        sweep = min(1.0, t_norm * 2.0)
        sweep = sweep * sweep * (3.0 - 2.0 * sweep)
        hl_col = (253, 224, 71) if _is_light_color(hex_rgb(th["highlight"])) else (254, 215, 170)
        for i, ln in enumerate(quote_lines):
            ly = cy0 + 104 + i * 62
            if i == hl_idx:
                lw = int(draw.textlength(ln, font=f_body) * sweep)
                draw.rectangle([cx0 + 36, ly - 4, cx0 + 48 + lw, ly + 46], fill=hl_col)
            draw.text((cx0 + 42, ly), ln, font=f_body, fill=(18, 22, 28))

        # Subtle source attribution in bottom-left footer
        f_foot = load_font(22, False)
        foot_lbl = f"Source: {source} · MWN Report" if ck_norm == "mwn" else f"Source: {source} · {ch['name']}"
        draw.text((cx0 + 42, cy1 - 46), foot_lbl, font=f_foot, fill=(100, 116, 139))

        # Callout pill cleanly below card
        pill_txt = strip_mwn_branding(scene.get("callout", "Key Takeaway"), ch, channel_key)
        f_pill, pill_lines = fit_text_lines(draw, pill_txt, max_width=W - 180, start_size=34, min_size=24, max_lines=1, bold=True)
        pw = int(draw.textlength(pill_lines[0], font=f_pill))
        px0 = (W - pw) // 2
        draw.rounded_rectangle([px0 - 32, cy1 + 26, px0 + pw + 32, cy1 + 92], radius=14, fill=hex_rgb(th["accent"]))
        draw.text((px0, cy1 + 40), pill_lines[0], font=f_pill, fill=(255, 255, 255))
        draw_subtitle(draw, ch, strip_mwn_branding(scene["narration"], ch, channel_key), t_norm)
        draw_credit(draw, source, mode=mode)
        draw_progress_bar(draw, ch, global_prog)
        return canvas


    if stype == "stat_hero":
        # ALWAYS showcase the main subject's real editorial photo prominently in the top half!
        top_h = 790
        p = smooth_ken_burns(photo, W, top_h, t_norm, zoom_end=1.10, pan_x=0.03)
        canvas.paste(p, (0, 0))
        draw = ImageDraw.Draw(canvas)
        draw_badge(draw, ch, t_sec, channel_key=channel_key)
        slide = int((1.0 - min(1.0, t_norm * 4.5)) ** 2 * 36)
        # Bold accent stat/breaking pill straddling the photo bottom border
        stat_txt = resolve_stat_label(ch, scene, channel_key, title=title)
        f_stat = load_font(72 if len(stat_txt) <= 10 else 56, True)
        sw = int(draw.textlength(stat_txt, font=f_stat))
        pill_w = min(W - 120, max(360, sw + 96))
        px0 = (W - pill_w) // 2
        py0 = 720 + slide
        draw.rounded_rectangle([px0, py0, px0 + pill_w, py0 + 114], radius=20, fill=hex_rgb(th["accent"]))
        draw.text(((W - sw) // 2, py0 + (18 if len(stat_txt) <= 10 else 28)), stat_txt, font=f_stat, fill=(255, 255, 255))
        # Crisp headline card cleanly below the subject photo & stat pill
        cy = 860 + slide
        card_bg_rgb = hex_rgb(th["card_bg"])
        is_light_card = _is_light_color(card_bg_rgb)
        draw.rounded_rectangle([54, cy, W - 54, cy + 410], radius=20, fill=card_bg_rgb)
        f_k = load_font(26, True)
        k_txt = resolve_scene_kicker(ch, scene, channel_key, title=title, default_fallback="BY THE NUMBERS")
        if is_light_card:
            kw = int(draw.textlength(k_txt, font=f_k))
            draw.rounded_rectangle([88, cy + 24, min(W - 88, 124 + kw), cy + 68], radius=8, fill=hex_rgb(th["accent"]))
            draw.text((106, cy + 32), k_txt, font=f_k, fill=(255, 255, 255))
        else:
            draw.text((92, cy + 32), k_txt, font=f_k, fill=hex_rgb(th["highlight"]))
        f_h = load_font(52, True)
        for i, ln in enumerate(textwrap.wrap(scene["headline"], width=23)[:4]):
            draw.text((92, cy + 84 + i * 70), ln, font=f_h, fill=hex_rgb(th["card_text"]))
        draw_subtitle(draw, ch, scene["narration"], t_norm)
        draw_credit(draw, source, mode=mode)
        draw_progress_bar(draw, ch, global_prog)
        return canvas

    if stype == "timeline":
        sec_im = photo2 or photo
        paste_rounded_photo(canvas, sec_im, (64, 246, W - 64, 504), t_norm, radius=20, border_col=hex_rgb(th["accent"]), pan_x=0.03)
        draw = ImageDraw.Draw(canvas)
        draw_badge(draw, ch, t_sec, channel_key=channel_key)
        f_t = load_font(50, True)
        title_txt = scene.get("heading", "HOW IT UNFOLDED")
        tw = int(draw.textlength(title_txt, font=f_t))
        draw.text(((W - tw) // 2, 170), title_txt, font=f_t, fill=(255, 255, 255) if mode != "light_paper" else (15, 23, 42))
        steps = scene.get("steps", [])[:3]
        draw.rectangle([124, 550, 134, 1170], fill=hex_rgb(th["accent"]))
        f_lbl = load_font(28, True)
        f_txt = load_font(36, True)
        vis = max(1, min(len(steps), int(t_norm * (len(steps) + 0.5)) + 1))
        for i in range(vis):
            sy = 536 + i * 222
            draw.ellipse([104, sy + 22, 154, sy + 72], fill=hex_rgb(th["highlight"]), outline=hex_rgb(th["accent"]), width=6)
            draw.rounded_rectangle([184, sy, W - 56, sy + 196], radius=18, fill=hex_rgb(th["card_bg"]))
            lbl = steps[i].get("label", f"STAGE {i+1}")
            draw.text((220, sy + 20), lbl.upper(), font=f_lbl, fill=hex_rgb(th["accent"]))
            for j, pl in enumerate(textwrap.wrap(steps[i].get("text", ""), width=28)[:3]):
                draw.text((220, sy + 64 + j * 42), pl, font=f_txt, fill=hex_rgb(th["card_text"]))
        draw_subtitle(draw, ch, scene["narration"], t_norm)
        draw_credit(draw, source, mode=mode)
        draw_progress_bar(draw, ch, global_prog)
        return canvas

    if stype == "versus":
        if photo2 is not None:
            paste_rounded_photo(canvas, photo, (64, 246, 524, 516), t_norm, radius=18, border_col=hex_rgb(th["sub_accent"]), pan_x=0.02)
            paste_rounded_photo(canvas, photo2, (556, 246, W - 64, 516), t_norm, radius=18, border_col=hex_rgb(th["accent"]), pan_x=-0.02)
        else:
            paste_rounded_photo(canvas, photo, (64, 246, W - 64, 516), t_norm, radius=20, border_col=hex_rgb(th["accent"]), pan_x=0.02)
        draw = ImageDraw.Draw(canvas)
        draw_badge(draw, ch, t_sec, channel_key=channel_key)
        f_t = load_font(48, True)
        title_txt = scene.get("heading", "TWO SIDES OF THE CLASH")
        tw = int(draw.textlength(title_txt, font=f_t))
        draw.text(((W - tw) // 2, 170), title_txt, font=f_t, fill=(255, 255, 255) if mode != "light_paper" else (15, 23, 42))
        if photo2 is not None:
            draw.ellipse([W // 2 - 48, 333, W // 2 + 48, 429], fill=hex_rgb(th["accent"]), outline=(255, 255, 255), width=4)
            f_vs = load_font(40, True)
            draw.text((W // 2 - 27, 358), "VS", font=f_vs, fill=(255, 255, 255))
        f_side = load_font(32, True)
        f_body = load_font(38, True)
        # Side A card
        draw.rounded_rectangle([64, 548, W - 64, 858], radius=20, fill=hex_rgb(th["card_bg"]))
        draw.rectangle([64, 548, W - 64, 560], fill=hex_rgb(th["sub_accent"]))
        draw.text((104, 584), scene.get("side_a_title", "SIDE A").upper(), font=f_side, fill=hex_rgb(th["sub_accent"]))
        for j, ln in enumerate(textwrap.wrap(scene.get("side_a_text", ""), width=29)[:4]):
            draw.text((104, 636 + j * 48), ln, font=f_body, fill=hex_rgb(th["card_text"]))
        # Side B card
        draw.rounded_rectangle([64, 890, W - 64, 1200], radius=20, fill=hex_rgb(th["card_bg"]))
        draw.rectangle([64, 890, W - 64, 902], fill=hex_rgb(th["accent"]))
        draw.text((104, 926), scene.get("side_b_title", "SIDE B").upper(), font=f_side, fill=hex_rgb(th["accent"]))
        for j, ln in enumerate(textwrap.wrap(scene.get("side_b_text", ""), width=29)[:4]):
            draw.text((104, 978 + j * 48), ln, font=f_body, fill=hex_rgb(th["card_text"]))
        draw_subtitle(draw, ch, scene["narration"], t_norm)
        draw_credit(draw, source, mode=mode)
        draw_progress_bar(draw, ch, global_prog)
        return canvas

    if stype == "question":
        # Bright, unobstructed main-subject photo in the top half + bold 2-color kinetic question card below
        top_h = 840
        p = smooth_ken_burns(photo, W, top_h, t_norm, zoom_end=1.10, pan_x=-0.03)
        canvas.paste(p, (0, 0))
        draw = ImageDraw.Draw(canvas)
        draw_badge(draw, ch, t_sec, channel_key=channel_key)
        slide = int((1.0 - min(1.0, t_norm * 4.5)) ** 2 * 36)
        cy = 810 + slide
        draw.rounded_rectangle([54, cy, W - 54, cy + 450], radius=20, fill=hex_rgb(th["card_bg"]))
        draw.rectangle([54, cy, W - 54, cy + 12], fill=hex_rgb(th["highlight"]))
        f_q = load_font(58, True)
        qlines = textwrap.wrap(scene.get("question", scene.get("headline", "WHAT HAPPENS NEXT?")).upper(), width=21)[:4]
        start_y = cy + 48
        for i, ln in enumerate(qlines):
            lw = int(draw.textlength(ln, font=f_q))
            is_light_card = _is_light_color(hex_rgb(th["card_bg"]))
            emph_col = hex_rgb(th["accent"]) if is_light_card else hex_rgb(th["highlight"])
            col = emph_col if i == len(qlines) - 1 else hex_rgb(th["card_text"])
            draw.text(((W - lw) // 2, start_y + i * 82), ln, font=f_q, fill=col)
        draw_subtitle(draw, ch, scene["narration"], t_norm)
        draw_credit(draw, source, mode=mode)
        draw_progress_bar(draw, ch, global_prog)
        return canvas

    if stype == "points":
        sec_im = photo2 or photo
        paste_rounded_photo(canvas, sec_im, (64, 246, W - 64, 514), t_norm, radius=20, border_col=hex_rgb(th["accent"]), pan_x=-0.03)
        draw = ImageDraw.Draw(canvas)
        draw_badge(draw, ch, t_sec, channel_key=channel_key)
        f_title = load_font(50, True)
        title_txt = strip_mwn_branding(scene.get("heading", "3 THINGS TO WATCH"), ch, channel_key)
        tw = int(draw.textlength(title_txt, font=f_title))
        draw.text(((W - tw) // 2, 170), title_txt, font=f_title, fill=(255, 255, 255))

        pts = [strip_mwn_branding(p, ch, channel_key) for p in (scene.get("points") or ["Key development", "Immediate impact", "What happens next"])[:3]]
        while len(pts) < 3:
            pts.append("Follow live updates on mwnwire.live" if (channel_key or "").strip().lower() == "mwn" else f"Follow {ch['name']} for more explainers")
        layout = pick_points_layout(scene, variant=variant, title=title)
        card_bg_rgb = hex_rgb(th["card_bg"])
        is_light_card = _is_light_color(card_bg_rgb)
        emph_col = hex_rgb(th["accent"]) if is_light_card else hex_rgb(th["highlight"])

        if layout == "timeline":
            draw.rectangle([124, 558, 134, 1180], fill=hex_rgb(th["accent"]))
            f_lbl = load_font(26, True)
            vis = max(1, min(3, int(t_norm * 3.5) + 1))
            for i in range(vis):
                sy = 544 + i * 218
                draw.ellipse([104, sy + 22, 154, sy + 72], fill=hex_rgb(th["highlight"]), outline=hex_rgb(th["accent"]), width=6)
                draw.rounded_rectangle([184, sy, W - 56, sy + 194], radius=18, fill=card_bg_rgb)
                draw.text((218, sy + 20), f"STEP 0{i + 1}", font=f_lbl, fill=emph_col)
                f_pt, p_lines = fit_text_lines(draw, pts[i], max_width=W - 310, start_size=36, min_size=26, max_lines=3, bold=True)
                for j, pl in enumerate(p_lines):
                    draw.text((218, sy + 62 + j * 42), pl, font=f_pt, fill=hex_rgb(th["card_text"]))

        elif layout == "versus_split":
            # Left vs Right comparison cards + centered VS badge + bottom takeaway
            draw.rounded_rectangle([64, 550, 522, 1068], radius=18, fill=card_bg_rgb, outline=hex_rgb(th["sub_accent"]), width=2)
            draw.rectangle([64, 550, 522, 562], fill=hex_rgb(th["sub_accent"]))
            draw.rounded_rectangle([558, 550, W - 64, 1068], radius=18, fill=card_bg_rgb, outline=hex_rgb(th["accent"]), width=2)
            draw.rectangle([558, 550, W - 64, 562], fill=hex_rgb(th["accent"]))

            f_hd = load_font(28, True)
            draw.text((92, 588), "THE PUSH", font=f_hd, fill=hex_rgb(th["accent"]) if is_light_card else hex_rgb(th["sub_accent"]))
            draw.text((586, 588), "THE PUSHBACK", font=f_hd, fill=hex_rgb(th["accent"]))

            f_l, l_lines = fit_text_lines(draw, pts[0], max_width=396, start_size=36, min_size=26, max_lines=6, bold=True)
            for j, ln in enumerate(l_lines):
                draw.text((92, 646 + j * 48), ln, font=f_l, fill=hex_rgb(th["card_text"]))
            f_r, r_lines = fit_text_lines(draw, pts[1], max_width=396, start_size=36, min_size=26, max_lines=6, bold=True)
            for j, ln in enumerate(r_lines):
                draw.text((586, 646 + j * 48), ln, font=f_r, fill=hex_rgb(th["card_text"]))

            # Centered VS badge
            draw.ellipse([W // 2 - 44, 766, W // 2 + 44, 854], fill=hex_rgb(th["accent"]), outline=(255, 255, 255), width=4)
            f_vs = load_font(36, True)
            vw = int(draw.textlength("VS", font=f_vs))
            draw.text(((W - vw) // 2, 790), "VS", font=f_vs, fill=(255, 255, 255))

            # Bottom summary bar
            draw.rounded_rectangle([64, 1094, W - 64, 1230], radius=16, fill=card_bg_rgb)
            draw.rectangle([64, 1094, 80, 1230], fill=hex_rgb(th["accent"]))
            f_b, b_lines = fit_text_lines(draw, pts[2], max_width=W - 196, start_size=32, min_size=24, max_lines=2, bold=True)
            for j, ln in enumerate(b_lines):
                draw.text((108, 1118 + j * 44), ln, font=f_b, fill=hex_rgb(th["card_text"]))

        elif layout == "kpi_cards":
            # 2 side-by-side KPI/stat boxes + 1 bottom impact bar
            b0, d0 = _extract_kpi_badge(pts[0], 0)
            b1, d1 = _extract_kpi_badge(pts[1], 1)
            for idx_k, (bx0, bx1, badge, desc) in enumerate([(64, 522, b0, d0), (558, W - 64, b1, d1)]):
                draw.rounded_rectangle([bx0, 550, bx1, 956], radius=18, fill=card_bg_rgb, outline=hex_rgb(th["accent"]), width=2)
                draw.rectangle([bx0, 550, bx1, 562], fill=hex_rgb(th["accent"]))
                f_kpi, k_lines = fit_text_lines(draw, badge, max_width=396, start_size=86, min_size=46, max_lines=1, bold=True)
                draw.text((bx0 + 30, 582), k_lines[0], font=f_kpi, fill=emph_col)
                f_kd, kd_lines = fit_text_lines(draw, desc, max_width=396, start_size=32, min_size=24, max_lines=4, bold=True)
                for j, ln in enumerate(kd_lines):
                    draw.text((bx0 + 30, 710 + j * 44), ln, font=f_kd, fill=hex_rgb(th["card_text"]))

            draw.rounded_rectangle([64, 984, W - 64, 1230], radius=18, fill=card_bg_rgb)
            draw.rectangle([64, 984, 82, 1230], fill=hex_rgb(th["accent"]))
            f_kl = load_font(26, True)
            draw.text((110, 1008), "KEY IMPACT", font=f_kl, fill=emph_col)
            f_kb, kb_lines = fit_text_lines(draw, pts[2], max_width=W - 210, start_size=36, min_size=26, max_lines=3, bold=True)
            for j, ln in enumerate(kb_lines):
                draw.text((110, 1054 + j * 46), ln, font=f_kb, fill=hex_rgb(th["card_text"]))

        elif layout == "cause_effect":
            # 2-tier vertical cause -> arrow -> effect flow
            draw.rounded_rectangle([64, 550, W - 64, 830], radius=18, fill=card_bg_rgb, outline=hex_rgb(th["accent"]), width=2)
            f_ce = load_font(26, True)
            draw.rounded_rectangle([96, 578, 356, 622], radius=8, fill=hex_rgb(th["accent"]))
            draw.text((114, 586), "WHAT HAPPENED", font=f_ce, fill=(255, 255, 255))
            f_c, c_lines = fit_text_lines(draw, pts[0], max_width=W - 196, start_size=38, min_size=26, max_lines=3, bold=True)
            for j, ln in enumerate(c_lines):
                draw.text((96, 646 + j * 48), ln, font=f_c, fill=hex_rgb(th["card_text"]))

            if t_norm >= 0.25:
                # Downward arrow
                cx = W // 2
                draw.rectangle([cx - 14, 844, cx + 14, 904], fill=hex_rgb(th["accent"]))
                draw.polygon([(cx - 38, 898), (cx + 38, 898), (cx, 940)], fill=hex_rgb(th["accent"]))

            if t_norm >= 0.35:
                draw.rounded_rectangle([64, 952, W - 64, 1232], radius=18, fill=card_bg_rgb, outline=hex_rgb(th["accent"]), width=2)
                draw.rounded_rectangle([96, 980, 356, 1024], radius=8, fill=hex_rgb(th["highlight"]))
                draw.text((114, 988), "WHY IT MATTERS", font=f_ce, fill=(15, 23, 42))
                eff_txt = f"{pts[1]} • {pts[2]}"
                f_e, e_lines = fit_text_lines(draw, eff_txt, max_width=W - 196, start_size=34, min_size=24, max_lines=3, bold=True)
                for j, ln in enumerate(e_lines):
                    draw.text((96, 1048 + j * 46), ln, font=f_e, fill=hex_rgb(th["card_text"]))

        else:
            # numbered_cards
            f_num = load_font(50, True)
            visible_n = max(1, min(len(pts), int(t_norm * (len(pts) + 0.5)) + 1))
            for i in range(visible_n):
                py = 544 + i * 218
                draw.rounded_rectangle([64, py, W - 64, py + 194], radius=18, fill=card_bg_rgb)
                draw.text((104, py + 60), f"0{i + 1}", font=f_num, fill=hex_rgb(th["accent"]))
                f_pt, p_lines = fit_text_lines(draw, pts[i], max_width=W - 290, start_size=36, min_size=26, max_lines=3, bold=True)
                for j, pl in enumerate(p_lines):
                    draw.text((216, py + 36 + j * 44), pl, font=f_pt, fill=hex_rgb(th["card_text"]))

        draw_subtitle(draw, ch, scene["narration"], t_norm)
        draw_credit(draw, source, mode=mode)
        draw_progress_bar(draw, ch, global_prog)
        return canvas

    if stype == "context":
        paste_rounded_photo(canvas, photo, (64, 170, W - 64, 580), t_norm, radius=20, border_col=hex_rgb(th["accent"]), pan_x=-0.035)
        draw = ImageDraw.Draw(canvas)
        draw_badge(draw, ch, t_sec, channel_key=channel_key)
        cy0, cy1 = 610, 1210
        card_bg_rgb = hex_rgb(th["card_bg"])
        is_light_card = _is_light_color(card_bg_rgb)
        draw.rounded_rectangle([64, cy0, W - 64, cy1], radius=20, fill=card_bg_rgb)
        draw.rectangle([64, cy0, W - 64, cy0 + 12], fill=hex_rgb(th["accent"]))
        f_k = load_font(28, True)
        k_txt = scene.get("heading", "THE CONTEXT").upper()
        if is_light_card:
            kw = int(draw.textlength(k_txt, font=f_k))
            draw.rounded_rectangle([100, cy0 + 34, min(W - 100, 136 + kw), cy0 + 80], radius=8, fill=hex_rgb(th["accent"]))
            draw.text((118, cy0 + 42), k_txt, font=f_k, fill=(255, 255, 255))
        else:
            draw.text((100, cy0 + 38), k_txt, font=f_k, fill=hex_rgb(th["highlight"]))
        fact_txt = (scene.get("fact") or scene.get("headline") or scene.get("narration") or "").strip()
        f_fact, fact_lines = fit_text_lines(draw, fact_txt, max_width=W - 208, start_size=48, min_size=34, max_lines=5, bold=True)
        for i, ln in enumerate(fact_lines):
            draw.text((100, cy0 + 108 + i * 72), ln, font=f_fact, fill=hex_rgb(th["card_text"]))
        draw_subtitle(draw, ch, scene["narration"], t_norm)
        draw_credit(draw, source, mode=mode)
        draw_progress_bar(draw, ch, global_prog)
        return canvas

    if stype == "angle":
        # Open-frame B-roll showcase with sleek lower-mid editorial angle card
        draw = ImageDraw.Draw(canvas)
        draw_badge(draw, ch, t_sec, channel_key=channel_key)
        cy0, cy1 = 760, 1220
        card_bg_rgb = hex_rgb(th["card_bg"])
        is_light_card = _is_light_color(card_bg_rgb)
        draw.rounded_rectangle([64, cy0, W - 64, cy1], radius=20, fill=card_bg_rgb, outline=hex_rgb(th["accent"]), width=3)
        draw.rectangle([64, cy0, 84, cy1], fill=hex_rgb(th["accent"]))
        f_k = load_font(28, True)
        k_txt = scene.get("heading", "WHAT HAPPENS NEXT").upper()
        if is_light_card:
            kw = int(draw.textlength(k_txt, font=f_k))
            draw.rounded_rectangle([112, cy0 + 32, min(W - 100, 148 + kw), cy0 + 78], radius=8, fill=hex_rgb(th["accent"]))
            draw.text((130, cy0 + 40), k_txt, font=f_k, fill=(255, 255, 255))
        else:
            draw.text((112, cy0 + 36), k_txt, font=f_k, fill=hex_rgb(th["highlight"]))
        ang_txt = (scene.get("angle_text") or scene.get("headline") or scene.get("narration") or "").strip()
        f_ang, ang_lines = fit_text_lines(draw, ang_txt, max_width=W - 220, start_size=48, min_size=34, max_lines=4, bold=True)
        for i, ln in enumerate(ang_lines):
            draw.text((112, cy0 + 106 + i * 72), ln, font=f_ang, fill=hex_rgb(th["card_text"]))
        draw_subtitle(draw, ch, scene["narration"], t_norm)
        draw_credit(draw, source, mode=mode)
        draw_progress_bar(draw, ch, global_prog)
        return canvas

    # Unified high-contrast TV-news Outro (ALWAYS shows CTA box + synced subtitles, never blank!)
    narr = strip_mwn_branding((scene.get("narration") or "").strip(), ch, channel_key)
    draw = ImageDraw.Draw(canvas)
    draw_badge(draw, ch, t_sec, channel_key=channel_key)
    text_col = (255, 255, 255)

    # Top-center debate prompt over live B-roll
    f_q = load_font(60, True)
    prompt_txt = "WHAT IS YOUR TAKE?" if "?" not in narr else narr.split("?")[0].split(".")[-1].strip().upper() + "?"
    qlines = textwrap.wrap(prompt_txt[:72], width=19)[:3]
    sy = 540 - len(qlines) * 38
    for i, ln in enumerate(qlines):
        lw = int(draw.textlength(ln, font=f_q))
        col = hex_rgb(th["highlight"]) if i == len(qlines) - 1 else text_col
        draw.text(((W - lw) // 2, sy + i * 80), ln, font=f_q, fill=col)

    # Mandatory high-contrast CTA box with >= 32px inner horizontal padding and auto-fit text
    card_bg_rgb = hex_rgb(th["card_bg"])
    is_light_card = _is_light_color(card_bg_rgb)
    bx0, by0, bx1, by1 = 64, 1120, W - 64, 1380
    if mode == "grid_amber":
        overlay = Image.new("RGBA", (W, H), (0, 0, 0, 0))
        odraw = ImageDraw.Draw(overlay)
        odraw.rounded_rectangle([bx0, by0, bx1, by1], radius=18, fill=(10, 14, 20, 175), outline=(*hex_rgb(th["accent"]), 230), width=3)
        odraw.rectangle([bx0, by0, bx0 + 20, by1], fill=(*hex_rgb(th["accent"]), 255))
        canvas = Image.alpha_composite(canvas.convert("RGBA"), overlay).convert("RGB")
        draw = ImageDraw.Draw(canvas)
        is_light_card = False
    else:
        draw.rounded_rectangle([bx0, by0, bx1, by1], radius=18, fill=card_bg_rgb, outline=hex_rgb(th["accent"]), width=3)
        draw.rectangle([bx0, by0, bx0 + 20, by1], fill=hex_rgb(th["accent"]))

    text_x = bx0 + 52  # 20px bar + 32px padding
    max_cta_w = (bx1 - 32) - text_x  # 868px
    lbl_col = hex_rgb(th["accent"]) if is_light_card else hex_rgb(th["highlight"])
    cta_title, cta_sub = pick_outro_cta(ch, scene, outro_style=outro_style, title=title, channel_key=channel_key)
    f_lbl, lbl_lines = fit_text_lines(draw, cta_title, max_width=max_cta_w, start_size=34, min_size=24, max_lines=1, bold=True)
    draw.text((text_x, by0 + 32), lbl_lines[0], font=f_lbl, fill=lbl_col)

    f_sub, cta_lines = fit_text_lines(draw, cta_sub, max_width=max_cta_w, start_size=38, min_size=24, max_lines=2, bold=True)
    for li, cln in enumerate(cta_lines):
        draw.text((text_x, by0 + 96 + li * 52), cln, font=f_sub, fill=hex_rgb(th["card_text"]))

    draw_subtitle(draw, ch, narr, t_norm)
    draw_credit(draw, source, mode=mode)
    draw_progress_bar(draw, ch, global_prog)
    return canvas


def open_broll_decoder(ffmpeg_bin: str, broll_mp4: Path | None, start_sec: float = 0.0):
    if not broll_mp4 or not broll_mp4.exists():
        return None
    cmd = [
        ffmpeg_bin, "-loglevel", "error", "-stream_loop", "-1", "-ss", f"{start_sec:.2f}",
        "-i", str(broll_mp4),
        "-vf", f"scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},fps={FPS},setsar=1",
        "-f", "rawvideo", "-pix_fmt", "rgb24", "-"
    ]
    return subprocess.Popen(cmd, stdout=subprocess.PIPE)


BGM_DIR = Path(__file__).resolve().parent.parent / "assets" / "bgm"

CHANNEL_BGM_POOLS: dict[str, tuple[tuple[str, tuple[str, ...]], ...]] = {
    "mwn": (
        ("mwn_urgent_02.mp3", ("breaking_news", "tension_weather")),
        ("mwn_pulse_04.mp3", ("investigative", "breaking_news", "tech_economy", "general_briefing")),
    ),
    "atw": (
        ("atw_world_04.mp3", ("general_briefing", "tension_weather")),
        ("atw_doc_02.mp3", ("investigative", "tech_economy", "breaking_news")),
    ),
    "msp": (
        ("msp_deep_04.mp3", ("investigative", "tension_weather")),
        ("msp_brief_02.mp3", ("general_briefing", "breaking_news", "tech_economy")),
    ),
    "sd": (
        ("sd_cinema_03.mp3", ("tension_weather", "breaking_news")),
        ("sd_ambient_02.mp3", ("general_briefing", "tech_economy", "investigative")),
    ),
}


def classify_audio_mood(seed_text: str, channel_key: str = "") -> str:
    txt = (seed_text or "").lower()
    ck = (channel_key or "").strip().lower()
    if ck in ("sd", "sr", "hg") or re.search(
        r"\b(storm|hurricane|tornado|wildfire|blackout|outage|power grid|ercot|fema|earthquake|flood|blizzard|heatwave|emergency|evacuat|warning|alert|disaster|crisis|grid)\b",
        txt,
    ):
        return "tension_weather"
    if ck in ("atw", "msp", "am", "ed", "ss", "cc") or re.search(
        r"\b(ai|artificial intelligence|chip|nvidia|semiconductor|openai|anthropic|google|apple|microsoft|tech|cyber|quantum|robot|space|nasa|rocket|startup|software|data center|fed|inflation|tariff|economy|market|stock|wall street|treasury|gdp|jobs|unemployment|mortgage|rate cut|bank|oil|gas price|recession|earnings|dollar|tax|budget|debt|wallet)\b",
        txt,
    ):
        return "tech_economy"
    if re.search(
        r"\b(breaking|urgent|alert|pentagon|military|war|missile|strike|sanction|border|white house|trump|biden|iran|china|russia|nato|crash|surge|flash)\b",
        txt,
    ):
        return "breaking_news"
    if re.search(
        r"\b(investigati\w*|leaked|document|court|supreme court|judge|lawsuit|doj|fbi|congress|senate|scandal|timeline|report|insider|exposed)\b",
        txt,
    ):
        return "investigative"
    return "general_briefing"


FALLBACK_BGM_POOLS: dict[str, tuple[tuple[str, tuple[str, ...]], ...]] = {
    "am": (
        ("tech_economy.mp3", ("tech_economy", "general_briefing", "investigative")),
        ("mwn_brief_03.mp3", ("general_briefing", "tech_economy", "breaking_news")),
    ),
    "sr": (
        ("tension_weather.mp3", ("tension_weather", "breaking_news")),
        ("breaking_news.mp3", ("tension_weather", "investigative", "breaking_news")),
        ("breaking_news_alt.mp3", ("tension_weather", "general_briefing")),
    ),
    "ed": (
        ("general_briefing.mp3", ("tech_economy", "general_briefing")),
        ("investigative.mp3", ("general_briefing", "investigative", "breaking_news")),
    ),
    "ss": (
        ("atw_signal_03.mp3", ("tech_economy", "breaking_news")),
        ("usfd_flash_02.mp3", ("tech_economy", "general_briefing", "investigative")),
    ),
    "cc": (
        ("msp_market_03.mp3", ("tech_economy", "general_briefing")),
        ("sd_calm_04.mp3", ("investigative", "general_briefing", "breaking_news")),
    ),
    "hg": (
        ("agw_grid_03.mp3", ("tension_weather", "general_briefing")),
        ("agw_storm_02.mp3", ("tension_weather", "breaking_news")),
        ("agw_watch_04.mp3", ("tension_weather", "investigative")),
    ),
    "pc": (
        ("usfd_dispatch_03.mp3", ("general_briefing", "tech_economy")),
        ("usfd_alert_04.mp3", ("investigative", "breaking_news", "tension_weather")),
    ),
}


def _validate_disjoint_bgm_pools() -> None:
    seen: dict[str, str] = {}
    for pool_map in (CHANNEL_BGM_POOLS, FALLBACK_BGM_POOLS):
        for ch_key, entries in pool_map.items():
            for fname, _ in entries:
                if fname in seen:
                    raise ValueError(f"Duplicate BGM '{fname}' shared between '{seen[fname]}' and '{ch_key}'")
                seen[fname] = ch_key


_validate_disjoint_bgm_pools()


def select_bgm_track(seed_text: str, channel_key: str = "", variation_seed: str = "") -> tuple[str, Path]:
    ck = (channel_key or "").strip().lower()
    if ck in CHANNEL_BGM_POOLS:
        pool = CHANNEL_BGM_POOLS[ck]
    elif ck in FALLBACK_BGM_POOLS:
        pool = FALLBACK_BGM_POOLS[ck]
    else:
        raise ValueError(f"Unknown channel_key for BGM pool: '{channel_key}'")
    mood = classify_audio_mood(seed_text, ck)
    matched = [fname for fname, moods in pool if mood in moods]
    candidates = matched if matched else [fname for fname, _ in pool]
    seed_str = variation_seed or f"{ck}:{seed_text}"
    idx = zlib.crc32(seed_str.encode("utf-8")) % len(candidates)
    bgm_path = BGM_DIR / candidates[idx]
    if not bgm_path.exists() or bgm_path.stat().st_size < 50_000:
        raise FileNotFoundError(f"Missing or invalid BGM MP3 for channel '{ck}' mood '{mood}': {bgm_path}")
    return mood, bgm_path


def get_audio_duration(audio_path: Path, ffmpeg_bin: str) -> float:
    ffprobe_bin = shutil.which("ffprobe") or str(Path(ffmpeg_bin).with_name("ffprobe.exe" if os.name == "nt" else "ffprobe"))
    if Path(ffprobe_bin).exists() or shutil.which("ffprobe"):
        p = subprocess.run(
            [ffprobe_bin, "-v", "error", "-show_entries", "format=duration", "-of", "default=noprint_wrappers=1:nokey=1", str(audio_path)],
            capture_output=True, text=True, timeout=60,
        )
        try:
            val = float((p.stdout or "").strip())
            if val > 0:
                return val
        except ValueError:
            pass
    p = subprocess.run([ffmpeg_bin, "-nostdin", "-i", str(audio_path)], capture_output=True, text=True, timeout=60)
    m = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", p.stderr or "")
    if m:
        return int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))
    return 90.0


def compute_bgm_variation(seed_basis: str, track_dur: float, total_dur: float) -> tuple[float, float]:
    max_offset = max(0.0, track_dur - total_dur - 5.0)
    if track_dur >= 75.0:
        max_offset = max(max_offset, min(50.0, track_dur - 15.0))
    h_off = zlib.crc32(f"bgm_offset:{seed_basis}".encode("utf-8")) & 0xFFFFFFFF
    bgm_offset = round((h_off / 0xFFFFFFFF) * max_offset, 2) if max_offset > 0.5 else 0.0

    h_rate = zlib.crc32(f"bgm_rate:{seed_basis}".encode("utf-8")) & 0xFFFFFFFF
    sign = -1.0 if (h_rate & 1) else 1.0
    mag = 0.015 + ((h_rate >> 1) / 0x7FFFFFFF) * 0.010
    rate_factor = round(1.0 + sign * mag, 5)
    return bgm_offset, rate_factor


def render_video(channel_key: str, script_path: Path, out_mp4: Path, preview_png: Path | None = None, audio_wav: Path | None = None, broll_mp4: Path | None = None, broll_list: list[Path] | None = None, bgm_override: Path | None = None):
    channels = json.loads(Path("channels.json").read_text(encoding="utf-8"))
    ch = channels[channel_key]
    script = json.loads(script_path.read_text(encoding="utf-8"))
    photo = download_photo(script.get("image", ""), Path("out") / f"{channel_key}_photo.jpg", subject=script.get("main_subject", ""), headline=script.get("title") or (script.get("scenes") or [{}])[0].get("headline", ""))
    sec_query = script.get("secondary_visual", "")
    full_hl = script.get("title") or (script.get("scenes") or [{}])[0].get("headline", "")
    photo2 = fetch_secondary_photo(sec_query, full_hl, Path("out") / f"{channel_key}_photo2.jpg")
    blurred_photo = smooth_ken_burns(photo, W, H, 0.5, zoom_end=1.12, pan_x=0.0).filter(ImageFilter.GaussianBlur(26))

    ffmpeg_bin = get_ffmpeg_bin()
    clips = [p for p in (broll_list or ([broll_mp4] if broll_mp4 else [])) if p and p.exists()]
    dec = None

    total_frames = sum(max(1, int(float(sc.get("duration", 3.5)) * FPS)) for sc in script["scenes"])
    total_dur = total_frames / FPS
    fade_out_st = max(0.5, total_dur - 0.35)

    article_id = str(script.get("slug") or script.get("article_id") or script.get("id") or script.get("url") or "").strip()
    acct_salt = str(ch.get("account_group") or "acc1").strip().lower()
    seed_basis = f"{acct_salt}:{channel_key}:{article_id or full_hl or script_path.stem}"
    mood = classify_audio_mood(full_hl or script_path.stem, channel_key)
    if bgm_override is not None and bgm_override.exists() and bgm_override.stat().st_size >= 50_000:
        bgm_path = bgm_override
        bgm_source = "gdrive"
    else:
        mood, bgm_path = select_bgm_track(full_hl or script_path.stem, channel_key, variation_seed=seed_basis)
        bgm_source = "local"
    track_dur = get_audio_duration(bgm_path, ffmpeg_bin)
    bgm_offset, rate_factor = compute_bgm_variation(seed_basis, track_dur, total_dur)
    slice_dur = (total_dur + 2.5) * 1.05
    shifted_sr = int(round(48000 * rate_factor))
    print(f"[AUDIO BGM] channel={channel_key} source={bgm_source} mood={mood} file={bgm_path.name} offset={bgm_offset:.2f}s rate={rate_factor:.5f}x voice=-14.0LUFS bed_solo=-20.0LUFS bed_duck=-27.5LUFS")

    bgm_chain = (
        f"atrim=start={bgm_offset:.2f}:duration={slice_dur:.2f},asetpts=PTS-STARTPTS,"
        f"aresample=48000,aformat=channel_layouts=stereo,"
        f"asetrate={shifted_sr},aresample=48000,"
        f"atrim=0:{total_dur + 0.5:.2f},asetpts=PTS-STARTPTS,"
        f"highpass=f=90,lowpass=f=10000,loudnorm=I=-20.0:TP=-2.0:LRA=9,"
        f"afade=t=in:st=0:d=0.15,afade=t=out:st={fade_out_st:.2f}:d=0.35"
    )

    cmd = [ffmpeg_bin, "-y", "-f", "rawvideo", "-vcodec", "rawvideo", "-s", f"{W}x{H}", "-pix_fmt", "rgb24", "-r", str(FPS), "-i", "-"]
    if audio_wav is not None:
        if not audio_wav.exists():
            raise FileNotFoundError(f"Missing narration audio WAV: {audio_wav}")
        fc = (
            f"[1:a]aresample=48000,aformat=channel_layouts=stereo,loudnorm=I=-14.0:TP=-1.5:LRA=11,asplit=2[v_sc][v_mix];"
            f"[2:a]{bgm_chain}[bed];"
            f"[bed][v_sc]sidechaincompress=threshold=0.03:ratio=5.5:attack=20:release=180:knee=2.828427:mix=0.75[bed_duck];"
            f"[v_mix][bed_duck]amix=inputs=2:duration=first:dropout_transition=0:normalize=0,alimiter=limit=0.95[aout]"
        )
        cmd += [
            "-i", str(audio_wav),
            "-stream_loop", "-1", "-i", str(bgm_path),
            "-filter_complex", fc,
            "-map", "0:v:0", "-map", "[aout]",
            "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2", "-shortest",
        ]
    else:
        fc = f"[1:a]{bgm_chain}[aout]"
        cmd += [
            "-stream_loop", "-1", "-i", str(bgm_path),
            "-filter_complex", fc,
            "-map", "0:v:0", "-map", "[aout]",
            "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2", "-shortest",
        ]
    cmd += ["-c:v", "libx264", "-pix_fmt", "yuv420p", "-r", str(FPS), "-g", "60", "-preset", "veryfast", "-crf", "19", "-movflags", "+faststart", str(out_mp4)]

    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE)
    global_f = 0
    prev_last_frame = None
    last_vframe = None

    for sc_idx, sc in enumerate(script["scenes"]):
        if dec:
            dec.terminate()
            dec = None
        if clips:
            dec = open_broll_decoder(ffmpeg_bin, clips[sc_idx % len(clips)], start_sec=(sc_idx * 3.5) % 12.0)
        dur = float(sc.get("duration", 3.5))
        n_frames = max(1, int(dur * FPS))
        for fidx in range(n_frames):
            vframe = None
            if dec and dec.stdout:
                raw = dec.stdout.read(FRAME_BYTES)
                if len(raw) == FRAME_BYTES:
                    vframe = Image.frombytes("RGB", (W, H), raw)
                    last_vframe = vframe
                else:
                    vframe = last_vframe
            t_norm = fidx / max(1, n_frames - 1)
            sp_off = float(sc.get("speech_offset", 0.0))
            sp_dur = float(sc.get("speech_duration", dur))
            if sp_dur > 0.0:
                sub_norm = max(0.0, min(0.9999, ((fidx / FPS) - sp_off) / sp_dur))
            else:
                sub_norm = t_norm
            t_sec = global_f / FPS
            g_prog = global_f / max(1, total_frames - 1)
            img = render_scene_frame(ch, sc, photo, blurred_photo, vframe, script["source"], sub_norm, t_sec, g_prog, photo2=photo2, variant=script.get("variant", ""), title=script.get("title", ""), outro_style=script.get("outro_style", ""), channel_key=channel_key)
            if prev_last_frame is not None and fidx < 6:
                img = Image.blend(prev_last_frame, img, (fidx + 1) / 7.0)
            if preview_png and global_f == int(FPS * 4.8):
                img.save(preview_png, "JPEG", quality=88)
            try:
                proc.stdin.write(img.tobytes())
            except (BrokenPipeError, OSError):
                break
            if fidx == n_frames - 1:
                prev_last_frame = img
            global_f += 1

    proc.stdin.close()
    ret = proc.wait()
    if dec:
        dec.terminate()
    if ret != 0:
        raise SystemExit(f"FFmpeg failed with code {ret}")
    print(f"[VIDEO OK] {out_mp4} ({out_mp4.stat().st_size / 1e6:.2f} MB) | real_broll={bool(broll_mp4 and broll_mp4.exists())}")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--channel", required=True, choices=["mwn", "atw", "msp", "sd", "am", "sr", "ed", "ss", "cc", "hg", "pc"])
    ap.add_argument("--script", type=Path, required=True)
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--preview", type=Path)
    ap.add_argument("--audio", type=Path)
    ap.add_argument("--broll", type=Path)
    ap.add_argument("--broll-list", type=str, default="")
    ap.add_argument("--bgm-file", type=Path, default=None)
    args = ap.parse_args()
    blist = [Path(x.strip()) for x in args.broll_list.split(",") if x.strip()] if args.broll_list else None
    render_video(args.channel, args.script, args.out, args.preview, args.audio, args.broll, blist, bgm_override=args.bgm_file)
