#!/usr/bin/env python3
"""
3-Channel 1080x1920 Real-Video-Background News Reels Renderer (Real Public-Domain MP4 B-Roll + Sub-Pixel Motion).
- Decodes real public-domain MP4 footage (NASA / DoD / Pexels / local backgrounds/<channel>/) at 30fps via FFmpeg
  and composites crisp Wealbee-style news cards, highlighter sweeps, and karaoke captions directly on top.
- Zero pixel-stepping jitter via floating-point Image.AFFINE sub-pixel Ken Burns transform.
"""
import argparse, json, math, os, re, shutil, subprocess, textwrap, urllib.parse, urllib.request
from pathlib import Path
from PIL import Image, ImageDraw, ImageFilter, ImageFont

W, H, FPS = 1080, 1920, 30
FRAME_BYTES = W * H * 3
UA = "Mozilla/5.0 (compatible; Google-Agent; +https://developers.google.com/crawling/docs/crawlers-fetchers/google-agent)"
LAYOUT_VARIANTS = [
    "A_editorial_card",
    "B_fullbleed_kinetic",
    "C_dark_diagram",
    "D_split_nyt",
    "E_stat_flip",
]
LEGACY_VARIANT_TO_DNA = {
    "A_editorial_card": "GEN_001",
    "B_fullbleed_kinetic": "GEN_002",
    "C_dark_diagram": "GEN_003",
    "D_split_nyt": "GEN_004",
    "E_stat_flip": "GEN_004",
}
DEFAULT_DNA_GENES = {
    "bg_mode": "dark_tech",
    "media_frame": "top_bleed",
    "hook_style": "slide_card",
    "card_style": "solid_dark",
    "subtitle_style": "karaoke_box",
    "sfx_profile": "soft_pop",
    "outro_style": "comment_cliffhanger",
}


def load_dna_genes(dna_id: str | None = None, dna_json: str | None = None, layout_variant: str | None = None) -> dict:
    """Loads 7-axis Layout DNA genes from --dna-json, --dna-id (data/layout_dna.json), or legacy layout_variant."""
    genes = dict(DEFAULT_DNA_GENES)
    if dna_json:
        p = Path(dna_json)
        raw = json.loads(p.read_text(encoding="utf-8")) if p.exists() else json.loads(dna_json)
        if isinstance(raw, dict):
            genes.update(raw.get("genes", raw))
            if raw.get("engine"):
                genes["engine"] = raw["engine"]
            if raw.get("id"):
                genes["_dna_id"] = raw["id"]
            return genes
    target_id = dna_id or LEGACY_VARIANT_TO_DNA.get(layout_variant or "", "")
    if target_id:
        genes["_dna_id"] = target_id
    dna_path = Path("data/layout_dna.json")
    if target_id and dna_path.exists():
        try:
            store = json.loads(dna_path.read_text(encoding="utf-8"))
            g_obj = (store.get("genomes") or {}).get(target_id, {})
            g = g_obj.get("genes")
            if isinstance(g, dict):
                genes.update(g)
            if isinstance(g_obj, dict) and g_obj.get("engine"):
                genes["engine"] = g_obj["engine"]
        except Exception:
            pass
    return genes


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


def draw_word_highlight_line(
    draw: ImageDraw.ImageDraw,
    x: int,
    y: int,
    line: str,
    font,
    sweep: float,
    bg_color: tuple[int, int, int],
    text_color: tuple[int, int, int],
):
    """Highlights complete words only along whitespace boundaries (never mid-word)."""
    words = [w for w in line.split(" ") if w]
    if sweep > 0.0 and words:
        n_words = min(len(words), max(1, math.ceil(sweep * len(words))))
        hl_text = " ".join(words[:n_words])
        lw = int(draw.textlength(hl_text, font=font))
        if lw > 0:
            draw.rectangle([x - 6, y - 4, x + lw + 6, y + 48], fill=bg_color)
    draw.text((x, y), line, font=font, fill=text_color)


def draw_fitted_text(
    draw: ImageDraw.ImageDraw,
    text: str,
    x: int,
    y: int,
    max_w: int,
    max_size: int = 42,
    min_size: int = 24,
    bold: bool = True,
    fill: tuple[int, int, int] = (255, 255, 255),
    max_lines: int = 2,
    line_gap: int = 8,
):
    """Auto-shrinks font size and wraps cleanly so text never overflows max_w."""
    for sz in range(max_size, min_size - 1, -2):
        f = load_font(sz, bold)
        if draw.textlength(text, font=f) <= max_w:
            draw.text((x, y), text, font=f, fill=fill)
            return
    f = load_font(min_size, bold)
    avg_char_w = max(8.0, draw.textlength("M" * 10, font=f) / 10.0)
    wrap_chars = max(12, int(max_w / avg_char_w))
    lines = textwrap.wrap(text, width=wrap_chars)[:max_lines]
    for i, ln in enumerate(lines):
        while len(ln) > 4 and draw.textlength(ln, font=f) > max_w:
            ln = ln[:-4].rstrip() + "..."
        draw.text((x, y + i * (min_size + line_gap)), ln, font=f, fill=fill)


def hex_rgb(h: str):
    h = h.lstrip("#")
    return tuple(int(h[i:i + 2], 16) for i in (0, 2, 4))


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
    if url and os.path.exists(url):
        try:
            im = Image.open(url).convert("RGB")
            if im.width < 1080:
                scale = 1200 / max(1, im.width)
                im = im.resize((int(im.width * scale), int(im.height * scale)), Image.LANCZOS)
            return im
        except Exception:
            pass
    if url and url.startswith("http"):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=15) as r:
                cache_path.write_bytes(r.read())
            im = Image.open(cache_path).convert("RGB")
            if im.width >= 350 and im.height >= 200:
                if im.width < 1080:
                    scale = 1200 / max(1, im.width)
                    im = im.resize((int(im.width * scale), int(im.height * scale)), Image.LANCZOS)
                return im
        except Exception:
            pass
    fb = fetch_wikipedia_subject_photo(subject, headline, cache_path)
    if fb is not None:
        return fb
    # Rich editorial gradient fallback so media frames never look like flat dark boxes
    im = Image.new("RGB", (1200, 800), (16, 24, 44))
    d = ImageDraw.Draw(im)
    for y in range(0, 800, 4):
        r = int(16 + 24 * (y / 800))
        g = int(24 + 34 * (y / 800))
        b = int(44 + 56 * (y / 800))
        d.rectangle([0, y, 1200, min(800, y + 4)], fill=(r, g, b))
    for gx in range(0, 1200, 80):
        d.line([(gx, 0), (gx, 800)], fill=(255, 255, 255, 24), width=1)
    d.line([(0, 520), (1200, 520)], fill=(56, 189, 248), width=3)
    return im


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
    """Draws signature broadcast frame overlays for specialized channels (AGW power-grid & ATW AI/tech)."""
    mode = ch["theme"].get("mode", "")
    acc = hex_rgb(ch["theme"]["accent"])
    hi = hex_rgb(ch["theme"]["highlight"])
    if mode == "grid_amber":
        # Industrial Power-Grid / Storm Telemetry Frame: hazard stripe below Dynamic Island + corner brackets
        for x in range(-40, W + 40, 48):
            draw.polygon([(x, 156), (x + 22, 156), (x + 8, 168), (x - 14, 168)], fill=acc)
        b = 40
        for (cx, cy, dx, dy) in [(26, 174, 1, 1), (W - 26, 174, -1, 1), (26, 1580, 1, -1), (W - 26, 1580, -1, -1)]:
            draw.line([(cx, cy), (cx + dx * b, cy)], fill=acc, width=5)
            draw.line([(cx, cy), (cx, cy + dy * b)], fill=acc, width=5)
        for ry in range(280, 1400, 140):
            draw.line([(10, ry), (22, ry)], fill=hi, width=3)
            draw.line([(W - 22, ry), (W - 10, ry)], fill=hi, width=3)
    elif mode == "daily_crimson":
        # MWN Daily 60-Second Economy Broadcast Frame: rail + side hairlines + safe-zone ticker
        draw.rectangle([0, 158, W, 164], fill=acc)
        px = int((t_sec * 360) % (W + 240)) - 240
        if px + 200 > 0 and px < W:
            draw.rectangle([max(0, px), 158, min(W, px + 200), 164], fill=hi)
        draw.line([(18, 246), (18, 1535)], fill=acc, width=2)
        draw.line([(W - 18, 246), (W - 18, 1535)], fill=acc, width=2)
        for (cx, cy, dx, dy) in [(18, 246, 1, 1), (W - 18, 246, -1, 1), (18, 1535, 1, -1), (W - 18, 1535, -1, -1)]:
            draw.line([(cx, cy), (cx + dx * 28, cy)], fill=hi, width=4)
            draw.line([(cx, cy), (cx, cy + dy * 28)], fill=hi, width=4)
    elif mode == "tech_cyber":
        # Futuristic AI & Silicon HUD Frame: glowing cyan rail below Dynamic Island + brackets
        draw.rectangle([0, 158, W, 164], fill=acc)
        b = 46
        for (cx, cy, dx, dy) in [(24, 174, 1, 1), (W - 24, 174, -1, 1), (24, 1580, 1, -1), (W - 24, 1580, -1, -1)]:
            draw.line([(cx, cy), (cx + dx * b, cy)], fill=acc, width=4)
            draw.line([(cx, cy), (cx, cy + dy * b)], fill=acc, width=4)
            draw.ellipse([cx + dx * b - 5, cy - 5, cx + dx * b + 5, cy + 5], fill=hi)


def draw_badge(draw: ImageDraw.ImageDraw, ch: dict, t_sec: float):
    draw_channel_frame(draw, ch, t_sec)
    th = ch["theme"]
    mode = th.get("mode", "")
    f_badge = load_font(28, True)
    text = ch["badge"]
    bx, by = 54, 178
    if mode == "daily_crimson":
        acc = hex_rgb(th["accent"])
        hi = hex_rgb(th["highlight"])
        tw = int(draw.textlength(text, font=f_badge))
        draw.rounded_rectangle([bx, by, bx + tw + 48, by + 56], radius=10, fill=(13, 21, 40), outline=acc, width=3)
        draw.rectangle([bx, by + 6, bx + 10, by + 50], fill=acc)
        if "·" in text:
            left_t, right_t = text.split("·", 1)
            draw.text((bx + 20, by + 13), left_t, font=f_badge, fill=(255, 255, 255))
            lw = int(draw.textlength(left_t, font=f_badge))
            draw.text((bx + 20 + lw, by + 13), "·" + right_t, font=f_badge, fill=hi)
        else:
            draw.text((bx + 20, by + 13), text, font=f_badge, fill=(255, 255, 255))
        # Top-right 60S LIVE pill safely inside symmetric 54px margin
        rx0, ry0, rx1, ry1 = W - 238, 178, W - 54, 234
        draw.rounded_rectangle([rx0, ry0, rx1, ry1], radius=10, fill=(13, 21, 40), outline=acc, width=2)
        dot_col = hi if int(t_sec * 2) % 2 == 0 else (52, 211, 153)
        draw.ellipse([rx0 + 16, ry0 + 18, rx0 + 34, ry0 + 36], fill=dot_col)
        f_live = load_font(25, True)
        draw.text((rx0 + 44, ry0 + 14), "60S LIVE", font=f_live, fill=(255, 255, 255))
        return
    tw = int(draw.textlength(text, font=f_badge))
    draw.rounded_rectangle([bx, by, bx + tw + 40, by + 56], radius=8, fill=hex_rgb(th["accent"]))
    draw.text((bx + 20, by + 13), text, font=f_badge, fill=(255, 255, 255))
    if int(t_sec * 2) % 2 == 0:
        draw.ellipse([W - 78, 194, W - 54, 218], fill=hex_rgb(th["accent"]))


def draw_subtitle(draw: ImageDraw.ImageDraw, ch: dict, text: str, progress: float):
    th = ch["theme"]
    f_sub = load_font(40, True)
    lines = textwrap.wrap(text, width=23)[:2]
    y_base = 1390
    center_x = W // 2
    all_words = " ".join(lines).split(" ")
    global_active = min(max(0, len(all_words) - 1), int(progress * len(all_words)))
    word_counter = 0
    for li, line in enumerate(lines):
        lw = int(draw.textlength(line, font=f_sub))
        x0 = max(56, center_x - lw // 2)
        y0 = y_base + li * 62
        draw.rounded_rectangle([x0 - 22, y0 - 10, x0 + lw + 22, y0 + 50], radius=12, fill=hex_rgb(th["sub_bg"]))
        cx = x0
        for w in line.split(" "):
            color = hex_rgb(th["sub_accent"]) if word_counter == global_active else (255, 255, 255)
            draw.text((cx, y0), w + " ", font=f_sub, fill=color)
            cx += int(draw.textlength(w + " ", font=f_sub))
            word_counter += 1


def draw_progress_bar(draw: ImageDraw.ImageDraw, ch: dict, global_prog: float):
    draw.rectangle([0, H - 12, W, H], fill=(0, 0, 0))
    draw.rectangle([0, H - 12, int(W * global_prog), H], fill=hex_rgb(ch["theme"]["accent"]))


def draw_credit(draw: ImageDraw.ImageDraw, source: str, mode: str = ""):
    f_cr = load_font(22, False)
    txt = f"Source: {source} · Public-Domain"
    tw = int(draw.textlength(txt, font=f_cr))
    y_bot = 1602 if mode == "daily_crimson" else 1575
    y_top = y_bot - 40
    draw.rounded_rectangle([54, y_top, 54 + tw + 28, y_bot], radius=8, fill=(15, 23, 42))
    draw.text((68, y_top + 8), txt, font=f_cr, fill=(241, 245, 249))


def _extract_stat_token(scene: dict) -> str:
    if scene.get("stat"):
        return str(scene["stat"]).strip().upper()[:14]
    txt = " ".join(str(scene.get(k, "") or "") for k in ("headline", "question", "quote", "narration"))
    m = re.search(r"(\$[\d,.]+[MBKT]?|\d+(?:\.\d+)?%|\d+[xX]|\d[\d,]*\s*(?:JOBS|DAYS|HOURS|STATES))", txt, re.I)
    return m.group(1).upper() if m else "3X IMPACT"


def _scene_title_and_lines(scene: dict) -> tuple[str, str, list[str]]:
    stype = scene.get("type", "hook")
    kicker = (scene.get("kicker") or scene.get("heading") or stype.replace("_", " ")).upper()
    if stype in ("hook", "daily_brief", "stat_hero"):
        main_txt = scene.get("headline") or scene.get("narration") or ""
    elif stype == "evidence":
        main_txt = scene.get("quote") or scene.get("narration") or ""
    elif stype == "timeline":
        steps = scene.get("steps", [])
        main_txt = " • ".join(s.get("text", "") for s in steps[:3] if s.get("text")) or scene.get("narration", "")
    elif stype == "versus":
        main_txt = f"{scene.get('side_a_title', 'SIDE A')}: {scene.get('side_a_text', '')} | {scene.get('side_b_title', 'SIDE B')}: {scene.get('side_b_text', '')}"
    elif stype == "points":
        main_txt = " • ".join(scene.get("points", [])[:3]) or scene.get("narration", "")
    elif stype == "question":
        main_txt = scene.get("question") or scene.get("headline") or "WHAT HAPPENS NEXT?"
    else:
        main_txt = scene.get("narration") or "FOLLOW FOR LIVE UPDATES"
    return kicker, main_txt, textwrap.wrap(main_txt, width=24)[:4]


def _render_fullbleed_kinetic(
    ch: dict, scene: dict, photo: Image.Image, video_frame: Image.Image | None,
    source: str, t_norm: float, t_sec: float, global_prog: float
) -> Image.Image:
    """B_fullbleed_kinetic: 100% full-bleed 9:16 B-roll/photo, dark gradient scrim, large centered kinetic type."""
    th = ch["theme"]
    acc = hex_rgb(th["accent"])
    hi = hex_rgb(th["highlight"])
    base = video_frame.copy() if video_frame is not None else smooth_ken_burns(photo, W, H, t_norm, zoom_end=1.12, pan_x=0.04)
    overlay = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    od = ImageDraw.Draw(overlay)
    # Top & bottom dark gradient scrim for high-contrast kinetic text
    for y in range(0, H, 8):
        alpha = int(175 - 85 * math.sin(math.pi * (y / H)))
        od.rectangle([0, y, W, min(H, y + 8)], fill=(6, 10, 20, max(70, min(210, alpha))))
    canvas = Image.alpha_composite(base.convert("RGBA"), overlay).convert("RGB")
    draw = ImageDraw.Draw(canvas)

    kicker, main_txt, _ = _scene_title_and_lines(scene)
    f_k = load_font(30, True)
    kw = int(draw.textlength(kicker, font=f_k))
    draw.rounded_rectangle([(W - kw) // 2 - 24, 340, (W + kw) // 2 + 24, 396], radius=10, fill=acc)
    draw.text(((W - kw) // 2, 351), kicker, font=f_k, fill=(255, 255, 255))

    f_big = load_font(66, True)
    lines = textwrap.wrap(main_txt.upper() if scene.get("type") in ("hook", "question") else main_txt, width=19)[:4]
    total_h = len(lines) * 86
    sy = max(440, (H - total_h) // 2 - 110)
    active_line = min(len(lines) - 1, int(t_norm * len(lines))) if lines else 0
    for i, ln in enumerate(lines):
        lw = int(draw.textlength(ln, font=f_big))
        lx = (W - lw) // 2
        ly = sy + i * 86
        if i == active_line:
            draw.rounded_rectangle([lx - 18, ly - 8, lx + lw + 18, ly + 74], radius=12, fill=(10, 14, 26))
            draw.text((lx, ly), ln, font=f_big, fill=hi)
        else:
            draw.text((lx + 3, ly + 3), ln, font=f_big, fill=(0, 0, 0))
            draw.text((lx, ly), ln, font=f_big, fill=(255, 255, 255))

    draw_badge(draw, ch, t_sec)
    draw_subtitle(draw, ch, scene.get("narration", ""), t_norm)
    draw_credit(draw, source, mode=th.get("mode", ""))
    draw_progress_bar(draw, ch, global_prog)
    return canvas


def _render_dark_diagram(
    ch: dict, scene: dict, photo: Image.Image, video_frame: Image.Image | None,
    source: str, t_norm: float, t_sec: float, global_prog: float
) -> Image.Image:
    """C_dark_diagram: Minimalist dark explainer with connected nodes, 0.25s ease-out slide, Spotlight & SAVE THIS BRIEFING."""
    th = ch["theme"]
    acc = hex_rgb(th["accent"])
    hi = hex_rgb(th["highlight"])
    canvas = Image.new("RGB", (W, H), (10, 15, 28))
    if video_frame is not None:
        canvas = Image.blend(video_frame, canvas, 0.86)
    draw = ImageDraw.Draw(canvas)
    # Subtle dot grid
    for gx in range(48, W, 64):
        for gy in range(180, 1440, 64):
            draw.ellipse([gx - 2, gy - 2, gx + 2, gy + 2], fill=(36, 48, 72))

    dur = max(0.5, float(scene.get("duration", 3.5)))
    u = min(1.0, (t_norm * dur) / 0.25)
    ease_out = 1.0 - (1.0 - u) ** 3
    slide_x = int((1.0 - ease_out) * 90)

    stype = scene.get("type", "hook")
    if stype == "outro":
        # Summary end-card with "SAVE THIS BRIEFING" badge
        draw.rounded_rectangle([72 + slide_x, 340, W - 72 + slide_x, 1180], radius=24, fill=(17, 24, 39), outline=hi, width=4)
        f_save = load_font(30, True)
        save_txt = "SAVE THIS BRIEFING"
        sw = int(draw.textlength(save_txt, font=f_save))
        draw.rounded_rectangle([(W - sw) // 2 - 28 + slide_x, 376, (W + sw) // 2 + 28 + slide_x, 434], radius=12, fill=hi)
        draw.text(((W - sw) // 2 + slide_x, 388), save_txt, font=f_save, fill=(10, 15, 28))
        f_h = load_font(48, True)
        draw_fitted_text(draw, ch["name"].upper(), 116 + slide_x, 476, W - 232, max_size=46, min_size=28, fill=(255, 255, 255))
        f_b = load_font(36, False)
        for idx, ln in enumerate(textwrap.wrap(scene.get("narration", ""), width=28)[:5]):
            draw.text((116 + slide_x, 570 + idx * 58), ln, font=f_b, fill=(226, 232, 240))
        draw_fitted_text(draw, f"Follow {ch['name']} for live updates", 116 + slide_x, 1060, W - 232, max_size=36, min_size=24, fill=hi)
    else:
        # Build 3 connected diagram nodes
        if stype == "timeline" and scene.get("steps"):
            nodes = [(s.get("label", f"STEP {i+1}"), s.get("text", "")) for i, s in enumerate(scene["steps"][:3])]
        elif stype == "points" and scene.get("points"):
            nodes = [(f"KEY POINT 0{i+1}", p) for i, p in enumerate(scene["points"][:3])]
        elif stype == "versus":
            nodes = [
                (scene.get("side_a_title", "SIDE A"), scene.get("side_a_text", "")),
                (scene.get("side_b_title", "SIDE B"), scene.get("side_b_text", "")),
                ("BOTTOM LINE", scene.get("narration", "")),
            ]
        else:
            kicker, main_txt, _ = _scene_title_and_lines(scene)
            nodes = [
                (kicker, main_txt),
                ("CONTEXT", scene.get("callout") or scene.get("bottom_line") or source),
                ("IMPACT", scene.get("narration", "")),
            ]

        active_idx = min(len(nodes) - 1, int(t_norm * len(nodes)))
        # Vertical connector line
        draw.line([(132 + slide_x, 340), (132 + slide_x, 1120)], fill=(51, 65, 85), width=5)
        f_lbl = load_font(26, True)
        f_txt = load_font(36, True)
        for i, (lbl, body) in enumerate(nodes):
            ny = 280 + i * 310
            is_active = (i == active_idx)
            card_bg = (22, 32, 54) if is_active else (14, 20, 36)
            border_c = hi if is_active else (40, 52, 76)
            lbl_c = hi if is_active else (100, 116, 139)
            txt_c = (255, 255, 255) if is_active else (148, 163, 184)
            draw.ellipse([112 + slide_x, ny + 96, 152 + slide_x, ny + 136], fill=hi if is_active else (30, 41, 59), outline=acc, width=4)
            draw.line([(152 + slide_x, ny + 116), (192 + slide_x, ny + 116)], fill=border_c, width=4)
            draw.rounded_rectangle([192 + slide_x, ny, W - 64 + slide_x, ny + 256], radius=20, fill=card_bg, outline=border_c, width=4 if is_active else 2)
            draw.text((228 + slide_x, ny + 24), str(lbl).upper()[:28], font=f_lbl, fill=lbl_c)
            for j, ln in enumerate(textwrap.wrap(str(body), width=26)[:3]):
                draw.text((228 + slide_x, ny + 74 + j * 48), ln, font=f_txt, fill=txt_c)

    draw_badge(draw, ch, t_sec)
    draw_subtitle(draw, ch, scene.get("narration", ""), t_norm)
    draw_credit(draw, source, mode=th.get("mode", ""))
    draw_progress_bar(draw, ch, global_prog)
    return canvas


def _render_split_nyt(
    ch: dict, scene: dict, photo: Image.Image, video_frame: Image.Image | None,
    source: str, t_norm: float, t_sec: float, global_prog: float
) -> Image.Image:
    """D_split_nyt: 50/50 horizontal edge-to-edge split (top photo/video, bottom warm newsprint paper)."""
    th = ch["theme"]
    acc = hex_rgb(th["accent"])
    split_y = H // 2  # 960
    canvas = Image.new("RGB", (W, H), (244, 239, 230))  # Warm newsprint #F4EFE6
    top_img = video_frame.crop((0, 0, W, split_y)) if video_frame is not None else smooth_ken_burns(photo, W, split_y, t_norm, zoom_end=1.10, pan_x=0.03)
    canvas.paste(top_img, (0, 0))
    draw = ImageDraw.Draw(canvas)
    draw.rectangle([0, split_y - 6, W, split_y + 4], fill=acc)

    kicker, main_txt, _ = _scene_title_and_lines(scene)
    f_k = load_font(28, True)
    draw.text((64, split_y + 38), f"{kicker}  ·  {source.upper()}", font=f_k, fill=acc)
    f_h = load_font(54, True)
    for i, ln in enumerate(textwrap.wrap(main_txt, width=23)[:4]):
        draw.text((64, split_y + 92 + i * 70), ln, font=f_h, fill=(17, 24, 39))

    draw_badge(draw, ch, t_sec)
    draw_subtitle(draw, ch, scene.get("narration", ""), t_norm)
    draw_credit(draw, source, mode="light_paper")
    draw_progress_bar(draw, ch, global_prog)
    return canvas


def _render_stat_flip(
    ch: dict, scene: dict, photo: Image.Image, blurred_photo: Image.Image, video_frame: Image.Image | None,
    source: str, t_norm: float, t_sec: float, global_prog: float
) -> Image.Image:
    """E_stat_flip: Giant stat + animated red strikethrough flip in hook, visual comparison in body."""
    th = ch["theme"]
    acc = hex_rgb(th["accent"])
    hi = hex_rgb(th["highlight"])
    canvas = build_background(ch, t_sec, blurred_photo, video_frame)
    draw = ImageDraw.Draw(canvas)
    stype = scene.get("type", "hook")

    if stype in ("hook", "stat_hero", "daily_brief"):
        stat_tok = _extract_stat_token(scene)
        f_stat = load_font(124 if len(stat_tok) <= 7 else 88, True)
        sw = int(draw.textlength(stat_tok, font=f_stat))
        sx = (W - sw) // 2
        sy = 300
        draw.rounded_rectangle([54, 240, W - 54, 540], radius=24, fill=(15, 23, 42), outline=acc, width=4)
        draw.text((sx, sy), stat_tok, font=f_stat, fill=hi)
        # Animated red strikethrough flipping the problem
        strike_p = min(1.0, max(0.0, (t_norm - 0.15) / 0.45))
        if strike_p > 0:
            ex = sx + int(sw * strike_p)
            draw.line([(sx - 12, sy + 64), (ex + 12, sy + 48)], fill=(239, 68, 68), width=12)
        draw.rounded_rectangle([54, 580, W - 54, 1180], radius=24, fill=hex_rgb(th["card_bg"]))
        f_h = load_font(54, True)
        for i, ln in enumerate(textwrap.wrap(scene.get("headline", ""), width=22)[:4]):
            draw.text((92, 636 + i * 74), ln, font=f_h, fill=hex_rgb(th["card_text"]))
    else:
        # Side-by-side comparison cards
        kicker, main_txt, _ = _scene_title_and_lines(scene)
        draw.rounded_rectangle([54, 260, W // 2 - 14, 980], radius=20, fill=(24, 32, 48), outline=(239, 68, 68), width=3)
        draw.rounded_rectangle([W // 2 + 14, 260, W - 54, 980], radius=20, fill=hex_rgb(th["card_bg"]), outline=hi, width=3)
        f_lbl = load_font(28, True)
        f_b = load_font(34, True)
        draw.text((84, 300), "BEFORE / RISK", font=f_lbl, fill=(239, 68, 68))
        for i, ln in enumerate(textwrap.wrap(kicker, width=14)[:4]):
            draw.text((84, 360 + i * 48), ln, font=f_b, fill=(241, 245, 249))
        draw.text((W // 2 + 44, 300), "REALITY / SHIFT", font=f_lbl, fill=acc)
        for i, ln in enumerate(textwrap.wrap(main_txt, width=14)[:6]):
            draw.text((W // 2 + 44, 360 + i * 48), ln, font=f_b, fill=hex_rgb(th["card_text"]))

    draw_badge(draw, ch, t_sec)
    draw_subtitle(draw, ch, scene.get("narration", ""), t_norm)
    draw_credit(draw, source, mode=th.get("mode", ""))
    draw_progress_bar(draw, ch, global_prog)
    return canvas


def _draw_dna_subtitle(draw: ImageDraw.ImageDraw, ch: dict, text: str, progress: float, subtitle_style: str, is_light: bool):
    if subtitle_style == "karaoke_box":
        draw_subtitle(draw, ch, text, progress)
        return
    th = ch["theme"]
    hi = hex_rgb(th["highlight"])
    center_x = W // 2
    lines = textwrap.wrap(text, width=21 if subtitle_style == "bold_center_kinetic" else 28)[:2]
    all_words = " ".join(lines).split(" ")
    active_idx = min(max(0, len(all_words) - 1), int(progress * len(all_words))) if all_words else 0
    if subtitle_style == "bold_center_kinetic":
        f_sub = load_font(44, True)
        y_base = 1390
        wc = 0
        for li, ln in enumerate(lines):
            lw = int(draw.textlength(ln, font=f_sub))
            cx = max(56, center_x - lw // 2)
            y0 = y_base + li * 62
            draw.rounded_rectangle([cx - 18, y0 - 8, cx + lw + 18, y0 + 50], radius=12, fill=(10, 14, 26))
            for w in ln.split(" "):
                col = hi if wc == active_idx else (255, 255, 255)
                draw.text((cx, y0), w + " ", font=f_sub, fill=col)
                cx += int(draw.textlength(w + " ", font=f_sub))
                wc += 1
    else:
        # minimal_bottom
        f_sub = load_font(34, True)
        y_base = 1405
        bg_c = (15, 23, 42) if is_light else (9, 14, 26)
        for li, ln in enumerate(lines):
            lw = int(draw.textlength(ln, font=f_sub))
            x0 = max(56, center_x - lw // 2)
            y0 = y_base + li * 50
            draw.rounded_rectangle([x0 - 16, y0 - 6, x0 + lw + 16, y0 + 42], radius=10, fill=bg_c)
            draw.text((x0, y0), ln, font=f_sub, fill=(248, 250, 252))


def render_dna_frame(
    ch: dict, scene: dict, photo: Image.Image, blurred_photo: Image.Image, video_frame: Image.Image | None,
    source: str, t_norm: float, t_sec: float, global_prog: float, dna: dict, photo2: Image.Image | None = None
) -> Image.Image:
    """Parametric 7-axis Layout DNA renderer with strict safe-zone coordinates."""
    th = ch["theme"]
    acc = hex_rgb(th["accent"])
    hi = hex_rgb(th["highlight"])
    bg_mode = dna.get("bg_mode", "dark_tech")
    if bg_mode == "light_paper":
        bg_mode = "dark_tech"
    media_frame = dna.get("media_frame", "top_bleed")
    if media_frame == "rounded_card":
        media_frame = "top_bleed"
    hook_style = dna.get("hook_style", "slide_card")
    card_style = dna.get("card_style", "solid_dark")
    subtitle_style = dna.get("subtitle_style", "karaoke_box")
    outro_style = dna.get("outro_style", "comment_cliffhanger")

    # 1. Background (bg_mode)
    is_light = bg_mode == "split_50_50"
    if bg_mode == "fullbleed_broll":
        base = video_frame.copy() if video_frame is not None else smooth_ken_burns(photo, W, H, t_norm, zoom_end=1.12, pan_x=0.04)
        overlay = Image.new("RGBA", (W, H), (0, 0, 0, 0))
        od = ImageDraw.Draw(overlay)
        for y in range(0, H, 12):
            alpha = int(170 - 80 * math.sin(math.pi * (y / H)))
            od.rectangle([0, y, W, min(H, y + 12)], fill=(6, 10, 20, max(75, min(205, alpha))))
        canvas = Image.alpha_composite(base.convert("RGBA"), overlay).convert("RGB")
    elif bg_mode == "split_50_50":
        canvas = Image.new("RGB", (W, H), (244, 239, 230))
        top_im = video_frame.crop((0, 0, W, 960)) if video_frame is not None else smooth_ken_burns(photo, W, 960, t_norm, zoom_end=1.10, pan_x=0.03)
        canvas.paste(top_im, (0, 0))
        ImageDraw.Draw(canvas).rectangle([0, 956, W, 964], fill=acc)
    else:
        # dark_tech
        canvas = Image.new("RGB", (W, H), (10, 15, 28))
        if video_frame is not None:
            canvas = Image.blend(video_frame, canvas, 0.82)
        d_bg = ImageDraw.Draw(canvas)
        for gx in range(48, W, 64):
            for gy in range(180, 1440, 64):
                d_bg.ellipse([gx - 2, gy - 2, gx + 2, gy + 2], fill=(34, 46, 70))

    # 2. Media Frame (media_frame)
    has_media = (bg_mode != "split_50_50") and (media_frame != "none")
    if has_media:
        sec_im = photo2 or photo
        if media_frame == "arch_frame":
            x0, y0, x1, y1 = 124, 250, W - 124, 690
            tw, th_m = x1 - x0, y1 - y0
            r_arch = min(tw // 2, th_m // 2)
            crop = smooth_ken_burns(sec_im, tw, th_m, t_norm, zoom_end=1.08, pan_x=0.02)
            mask = Image.new("L", (tw, th_m), 0)
            ImageDraw.Draw(mask).rounded_rectangle([0, 0, tw - 1, th_m - 1], radius=r_arch, fill=255)
            canvas.paste(crop, (x0, y0), mask)
            ImageDraw.Draw(canvas).rounded_rectangle([x0, y0, x1, y1], radius=r_arch, outline=acc, width=4)
        else:
            # top_bleed: edge-to-edge full-bleed top half (y=0..790) with subtle top badge scrim
            p = smooth_ken_burns(sec_im, W, 790, t_norm, zoom_end=1.10, pan_x=0.04)
            canvas.paste(p, (0, 0))
            scrim = Image.new("RGBA", (W, 190), (0, 0, 0, 0))
            sd = ImageDraw.Draw(scrim)
            for sy in range(0, 190, 4):
                al = int(155 * (1.0 - sy / 190.0))
                sd.rectangle([0, sy, W, min(190, sy + 4)], fill=(6, 10, 20, al))
            top_rgba = canvas.crop((0, 0, W, 190)).convert("RGBA")
            canvas.paste(Image.alpha_composite(top_rgba, scrim).convert("RGB"), (0, 0))
            ImageDraw.Draw(canvas).rectangle([0, 786, W, 791], fill=acc)

    draw = ImageDraw.Draw(canvas)
    stype = scene.get("type", "hook")
    dur = max(0.5, float(scene.get("duration", 3.5)))
    u = min(1.0, (t_norm * dur) / 0.25)
    ease_out = 1.0 - (1.0 - u) ** 3
    slide_y = int((1.0 - ease_out) * 38)

    CARD_L = 54
    CARD_R = W - 54  # 1026px symmetric margins
    CENTER_X = W // 2  # 540px
    MAX_CARD_B = 1355
    if bg_mode == "split_50_50":
        cy_top = 984
    elif has_media:
        cy_top = 716 if media_frame == "arch_frame" else 814
    else:
        cy_top = 310

    # 3. Scene Rendering by Hook / Card / Outro
    if stype == "outro":
        narr = (scene.get("narration") or "").strip()
        if outro_style == "summary_save_table":
            rows = textwrap.wrap(narr or ch["name"], width=28)[:3]
            f_save = load_font(26, True)
            sv = "SAVE THIS BRIEFING"
            sw = int(draw.textlength(sv, font=f_save))
            f_r = load_font(30, True)
            body_h = 104 + len(rows) * 62 + 78
            box_b = min(MAX_CARD_B, cy_top + body_h)
            draw.rounded_rectangle([CARD_L, cy_top, CARD_R, box_b], radius=22, fill=(17, 24, 39), outline=hi, width=4)
            draw.rounded_rectangle([CENTER_X - sw // 2 - 22, cy_top + 24, CENTER_X + sw // 2 + 22, cy_top + 72], radius=10, fill=hi)
            draw.text((CENTER_X - sw // 2, cy_top + 33), sv, font=f_save, fill=(10, 15, 28))
            active_r = min(len(rows) - 1, int(t_norm * len(rows))) if rows else 0
            for idx, ln in enumerate(rows):
                ry = cy_top + 100 + idx * 62
                lw = int(draw.textlength(ln, font=f_r))
                if idx == active_r:
                    draw.rounded_rectangle([CARD_L + 28, ry - 6, CARD_R - 28, ry + 44], radius=10, fill=(30, 41, 59), outline=hi, width=2)
                    draw.text((CENTER_X - lw // 2, ry), ln, font=f_r, fill=hi)
                else:
                    draw.text((CENTER_X - lw // 2, ry), ln, font=f_r, fill=(203, 213, 225))
            draw_fitted_text(draw, f"Follow {ch['name']} for live updates", CARD_L + 32, box_b - 62, CARD_R - CARD_L - 64, max_size=30, min_size=20, fill=hi)
        elif outro_style == "comment_cliffhanger":
            card_bg = (255, 255, 255) if is_light else hex_rgb(th["card_bg"])
            card_tx = (17, 24, 39) if is_light else hex_rgb(th["card_text"])
            oy0 = max(cy_top + 20, 980)
            oy1 = min(MAX_CARD_B, oy0 + 196)
            draw.rounded_rectangle([CARD_L, oy0, CARD_R, oy1], radius=20, fill=card_bg, outline=acc, width=3)
            pill_txt = "FULL BREAKDOWN IN COMMENTS ↓"
            f_pill = load_font(24, True)
            pw = int(draw.textlength(pill_txt, font=f_pill))
            draw.rounded_rectangle([CENTER_X - pw // 2 - 22, oy0 + 28, CENTER_X + pw // 2 + 22, oy0 + 74], radius=10, fill=acc)
            draw.text((CENTER_X - pw // 2, oy0 + 38), pill_txt, font=f_pill, fill=(255, 255, 255))
            draw_fitted_text(draw, f"Follow {ch['name']} for live updates", CARD_L + 36, oy0 + 106, CARD_R - CARD_L - 72, max_size=34, min_size=22, fill=card_tx)
        else:
            # seamless_loop: clean centered visual recap card
            ry0 = max(cy_top + 20, 900)
            ry1 = min(MAX_CARD_B, ry0 + 280)
            draw.rounded_rectangle([CARD_L, ry0, CARD_R, ry1], radius=22, fill=(15, 23, 42), outline=acc, width=3)
            f_lp = load_font(24, True)
            lp_txt = "RECAP · LOOPING"
            lw = int(draw.textlength(lp_txt, font=f_lp))
            draw.rounded_rectangle([CENTER_X - lw // 2 - 22, ry0 + 28, CENTER_X + lw // 2 + 22, ry0 + 70], radius=8, fill=acc)
            draw.text((CENTER_X - lw // 2, ry0 + 36), lp_txt, font=f_lp, fill=(255, 255, 255))
            draw_fitted_text(draw, ch["name"].upper(), CARD_L + 36, ry0 + 96, CARD_R - CARD_L - 72, max_size=36, min_size=24, fill=hi)
            draw_fitted_text(draw, "Save & share this briefing for key updates", CARD_L + 36, ry0 + 158, CARD_R - CARD_L - 72, max_size=28, min_size=20, fill=(226, 232, 240))
            draw_fitted_text(draw, f"Follow {ch['name']} for live updates", CARD_L + 36, ry1 - 62, CARD_R - CARD_L - 72, max_size=28, min_size=20, fill=hi)
    elif stype in ("hook", "stat_hero", "daily_brief", "question"):
        kicker, main_txt, _ = _scene_title_and_lines(scene)
        if hook_style == "stat_strikethrough_flip":
            stat_tok = _extract_stat_token(scene)
            f_st = load_font(86 if len(stat_tok) <= 7 else 64, True)
            sw = int(draw.textlength(stat_tok, font=f_st))
            sx = CENTER_X - sw // 2
            draw.rounded_rectangle([CARD_L, cy_top + slide_y, CARD_R, cy_top + 148 + slide_y], radius=20, fill=(15, 23, 42), outline=acc, width=3)
            draw.text((sx, cy_top + 24 + slide_y), stat_tok, font=f_st, fill=hi)
            sp = min(1.0, max(0.0, (t_norm - 0.15) / 0.45))
            if sp > 0:
                draw.line([(sx - 10, cy_top + 84 + slide_y), (sx + int(sw * sp) + 10, cy_top + 66 + slide_y)], fill=(239, 68, 68), width=10)
            c_bg = (255, 255, 255) if card_style == "editorial_paper" else (17, 24, 39)
            c_tx = (17, 24, 39) if card_style == "editorial_paper" else (248, 250, 252)
            h_lines = textwrap.wrap(main_txt, width=24)[:4]
            f_hl = load_font(42, True)
            box_top2 = cy_top + 168 + slide_y
            box_b2 = min(MAX_CARD_B, box_top2 + 26 + len(h_lines) * 54 + 26)
            draw.rounded_rectangle([CARD_L, box_top2, CARD_R, box_b2], radius=20, fill=c_bg, outline=acc, width=2)
            for i, ln in enumerate(h_lines):
                lw = int(draw.textlength(ln, font=f_hl))
                col = hi if (len(h_lines) > 1 and i == len(h_lines) - 1) else c_tx
                draw.text((CENTER_X - lw // 2, box_top2 + 26 + i * 54), ln, font=f_hl, fill=col)
        elif hook_style == "kinetic_question":
            f_big = load_font(52, True)
            lines = textwrap.wrap(main_txt.upper(), width=19)[:4]
            active_l = min(len(lines) - 1, int(t_norm * len(lines))) if lines else 0
            for i, ln in enumerate(lines):
                lw = int(draw.textlength(ln, font=f_big))
                lx = max(CARD_L, CENTER_X - lw // 2)
                ly = cy_top + 20 + i * 76
                if i == active_l:
                    draw.rounded_rectangle([lx - 14, ly - 6, lx + lw + 14, ly + 62], radius=12, fill=(10, 14, 26))
                    draw.text((lx, ly), ln, font=f_big, fill=hi)
                else:
                    draw.text((lx, ly), ln, font=f_big, fill=(17, 24, 39) if is_light else (255, 255, 255))
        else:
            # slide_card: centered BREAKING/kicker pill + 2-color centered headline + tight auto-fit height
            c_bg = (255, 255, 255) if card_style == "editorial_paper" else (17, 24, 39)
            c_tx = (17, 24, 39) if card_style == "editorial_paper" else (248, 250, 252)
            k_txt = (kicker or "BREAKING")[:26]
            f_k = load_font(25, True)
            kw = int(draw.textlength(k_txt, font=f_k))
            h_lines = textwrap.wrap(main_txt, width=22)[:4]
            f_head = load_font(50, True)
            stat_line = _extract_stat_token(scene) if stype == "stat_hero" else ""
            stat_h = 64 if stat_line else 0
            content_h = 28 + 44 + 18 + stat_h + len(h_lines) * 62 + 28
            box_top = cy_top + slide_y
            box_b = min(MAX_CARD_B, box_top + content_h)
            draw.rounded_rectangle([CARD_L, box_top, CARD_R, box_b], radius=22, fill=c_bg, outline=acc, width=3)
            draw.rounded_rectangle([CENTER_X - kw // 2 - 20, box_top + 28, CENTER_X + kw // 2 + 20, box_top + 72], radius=10, fill=acc)
            draw.text((CENTER_X - kw // 2, box_top + 37), k_txt, font=f_k, fill=(255, 255, 255))
            text_y = box_top + 90
            if stat_line:
                f_st = load_font(48, True)
                stw = int(draw.textlength(stat_line, font=f_st))
                draw.text((CENTER_X - stw // 2, text_y), stat_line, font=f_st, fill=hi)
                text_y += stat_h
            for i, ln in enumerate(h_lines):
                lw = int(draw.textlength(ln, font=f_head))
                col = hi if (len(h_lines) > 1 and i == len(h_lines) - 1) else c_tx
                draw.text((CENTER_X - lw // 2, text_y + i * 62), ln, font=f_head, fill=col)
    else:
        # Body scenes: evidence, timeline, points, versus
        if stype == "timeline" and scene.get("steps"):
            items = [(s.get("label", f"STEP {i+1}"), s.get("text", "")) for i, s in enumerate(scene["steps"][:3])]
        elif stype == "points" and scene.get("points"):
            items = [(f"POINT 0{i+1}", p) for i, p in enumerate(scene["points"][:3])]
        elif stype == "versus":
            items = [(scene.get("side_a_title", "SIDE A"), scene.get("side_a_text", "")), (scene.get("side_b_title", "SIDE B"), scene.get("side_b_text", ""))]
        else:
            items = [(f"{source.upper()} · EXCERPT", scene.get("quote") or scene.get("narration") or "")]

        if card_style == "neon_spotlight":
            if len(items) == 1:
                lbl0, body0 = items[0]
                qlines = textwrap.wrap(str(body0), width=32)[:5]
                f_b = load_font(34, True)
                card_h = min(MAX_CARD_B - (cy_top + slide_y), 26 + 36 + 14 + len(qlines) * 48 + 26)
                draw.rounded_rectangle([CARD_L, cy_top + slide_y, CARD_R, cy_top + card_h + slide_y], radius=18, fill=(22, 32, 54), outline=hi, width=4)
                draw.text((CARD_L + 36, cy_top + 26 + slide_y), str(lbl0).upper()[:28], font=load_font(24, True), fill=hi)
                for j, ln in enumerate(qlines):
                    draw.text((CARD_L + 36, cy_top + 76 + j * 48 + slide_y), ln, font=f_b, fill=(255, 255, 255))
            else:
                active_idx = min(len(items) - 1, int(t_norm * len(items)))
                f_lbl = load_font(22, True)
                f_b = load_font(27, True)
                ny = cy_top + slide_y
                for i, (lbl, body) in enumerate(items):
                    wlines = textwrap.wrap(str(body), width=36)[:3]
                    ch_i = 14 + 30 + len(wlines) * 34 + 16
                    if ny + ch_i > MAX_CARD_B:
                        break
                    is_act = (i == active_idx)
                    bg_c = (22, 32, 54) if is_act else (14, 20, 36)
                    bd_c = hi if is_act else (42, 54, 78)
                    tx_c = (255, 255, 255) if is_act else (148, 163, 184)
                    draw.rounded_rectangle([CARD_L, ny, CARD_R, ny + ch_i], radius=18, fill=bg_c, outline=bd_c, width=4 if is_act else 2)
                    draw.text((CARD_L + 32, ny + 14), str(lbl).upper()[:28], font=f_lbl, fill=hi if is_act else (100, 116, 139))
                    for j, ln in enumerate(wlines):
                        draw.text((CARD_L + 32, ny + 44 + j * 34), ln, font=f_b, fill=tx_c)
                    ny += ch_i + 14
        else:
            c_bg = (255, 255, 255) if card_style == "editorial_paper" else (17, 24, 39)
            c_tx = (17, 24, 39) if card_style == "editorial_paper" else (248, 250, 252)
            box_top = cy_top + slide_y
            if len(items) > 1:
                active_idx = min(len(items) - 1, int(t_norm * len(items)))
                f_lbl = load_font(22, True)
                f_b = load_font(26, True)
                row_specs = []
                total_h = 18
                for lbl, body in items[:3]:
                    wlines = textwrap.wrap(str(body), width=36)[:3]
                    rh = 12 + 30 + len(wlines) * 32 + 14
                    row_specs.append((lbl, wlines, rh))
                    total_h += rh + 10
                total_h += 8
                box_b = min(MAX_CARD_B, box_top + total_h)
                draw.rounded_rectangle([CARD_L, box_top, CARD_R, box_b], radius=20, fill=c_bg, outline=acc, width=2)
                ry = box_top + 18
                for idx, (lbl, wlines, rh) in enumerate(row_specs):
                    if ry + rh > box_b - 8:
                        break
                    is_act = (idx == active_idx)
                    if is_act:
                        row_bg = (238, 242, 255) if card_style == "editorial_paper" else (30, 41, 59)
                        draw.rounded_rectangle([CARD_L + 20, ry, CARD_R - 20, ry + rh], radius=12, fill=row_bg, outline=acc, width=2)
                        draw.rectangle([CARD_L + 20, ry, CARD_L + 32, ry + rh], fill=acc)
                    draw.text((CARD_L + 44, ry + 12), str(lbl).upper()[:28], font=f_lbl, fill=acc if is_act else (100, 116, 139))
                    for j, ln in enumerate(wlines):
                        draw.text((CARD_L + 44, ry + 40 + j * 32), ln, font=f_b, fill=c_tx)
                    ry += rh + 10
            else:
                lbl0, body0 = items[0]
                f_b = load_font(34, False)
                qlines = textwrap.wrap(str(body0), width=32)[:5]
                box_b = min(MAX_CARD_B, box_top + 26 + 38 + 16 + len(qlines) * 50 + 26)
                draw.rounded_rectangle([CARD_L, box_top, CARD_R, box_b], radius=20, fill=c_bg, outline=acc, width=2)
                draw.text((CARD_L + 36, box_top + 26), str(lbl0).upper()[:30], font=load_font(26, True), fill=acc)
                sweep = min(1.0, t_norm * 2.0)
                sweep = sweep * sweep * (3.0 - 2.0 * sweep)
                for i, ln in enumerate(qlines):
                    ly = box_top + 78 + i * 50
                    if i == min(1, len(qlines) - 1):
                        draw_word_highlight_line(draw, CARD_L + 36, ly, ln, f_b, sweep, hi, (17, 24, 39))
                    else:
                        draw.text((CARD_L + 36, ly), ln, font=f_b, fill=c_tx)

    draw_badge(draw, ch, t_sec)
    _draw_dna_subtitle(draw, ch, scene.get("narration", ""), t_norm, subtitle_style, is_light)
    draw_credit(draw, source, mode="light_paper" if is_light else th.get("mode", ""))
    draw_progress_bar(draw, ch, global_prog)
    return canvas


def render_scene_frame(ch: dict, scene: dict, photo: Image.Image, blurred_photo: Image.Image, video_frame: Image.Image | None, source: str, t_norm: float, t_sec: float, global_prog: float, photo2: Image.Image | None = None, layout_variant: str = "A_editorial_card", dna_genes: dict | None = None, dna_id: str | None = None) -> Image.Image:
    eff_dna_id = dna_id or (dna_genes.get("_dna_id") if isinstance(dna_genes, dict) else None)
    is_classic_dna = (eff_dna_id == "GEN_001") or (isinstance(dna_genes, dict) and dna_genes.get("engine") == "classic")
    if dna_genes is not None and not is_classic_dna:
        return render_dna_frame(ch, scene, photo, blurred_photo, video_frame, source, t_norm, t_sec, global_prog, dna_genes, photo2=photo2)
    if not is_classic_dna:
        if layout_variant == "B_fullbleed_kinetic":
            return _render_fullbleed_kinetic(ch, scene, photo, video_frame, source, t_norm, t_sec, global_prog)
        if layout_variant == "C_dark_diagram":
            return _render_dark_diagram(ch, scene, photo, video_frame, source, t_norm, t_sec, global_prog)
        if layout_variant == "D_split_nyt":
            return _render_split_nyt(ch, scene, photo, video_frame, source, t_norm, t_sec, global_prog)
        if layout_variant == "E_stat_flip":
            return _render_stat_flip(ch, scene, photo, blurred_photo, video_frame, source, t_norm, t_sec, global_prog)
    th = ch["theme"]
    mode = th["mode"]
    stype = scene["type"]
    canvas = build_background(ch, t_sec, blurred_photo, video_frame)

    if stype == "hook":
        top_h = 880 if mode != "light_paper" else 820
        p = smooth_ken_burns(photo, W, top_h, t_norm, zoom_end=1.10, pan_x=0.04)
        canvas.paste(p, (0, 0))
        draw = ImageDraw.Draw(canvas)
        if mode == "daily_crimson":
            draw.rectangle([0, top_h - 4, W, top_h], fill=hex_rgb(th["accent"]))
        cy = 810 if mode != "light_paper" else 760
        slide = int((1.0 - min(1.0, t_norm * 4.5)) ** 2 * 40)
        draw.rounded_rectangle([54, cy + slide, W - 54, cy + 430 + slide], radius=18, fill=hex_rgb(th["card_bg"]))
        if mode == "daily_crimson":
            draw.rectangle([54, cy + slide, 68, cy + 430 + slide], fill=hex_rgb(th["accent"]))
            f_kicker = load_font(28, True)
            k_txt = scene.get("kicker", "60S ECONOMY BRIEF").upper()
            kw = int(draw.textlength(k_txt, font=f_kicker))
            draw.rounded_rectangle([92, cy + 34 + slide, 128 + kw, cy + 82 + slide], radius=8, fill=hex_rgb(th["highlight"]))
            draw.text((110, cy + 42 + slide), k_txt, font=f_kicker, fill=(7, 11, 24))
        else:
            draw.rectangle([54, cy + slide, W - 54, cy + 14 + slide], fill=hex_rgb(th["accent"]))
            f_kicker = load_font(30, True)
            draw.text((92, cy + 42 + slide), scene.get("kicker", "BREAKING BRIEFING").upper(), font=f_kicker, fill=hex_rgb(th["accent"]))
        f_head = load_font(56, True)
        for i, ln in enumerate(textwrap.wrap(scene["headline"], width=23)[:4]):
            draw.text((92, cy + 98 + i * 72 + slide), ln, font=f_head, fill=hex_rgb(th["card_text"]))
        draw_badge(draw, ch, t_sec)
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
        # Top row: emerald kicker pill + crimson metric badge
        f_kicker = load_font(26, True)
        k_txt = scene.get("kicker", "60S ECONOMY BRIEF").upper()
        kw = int(draw.textlength(k_txt, font=f_kicker))
        draw.rounded_rectangle([92, cy + 28, 128 + kw, cy + 74], radius=8, fill=hex_rgb(th["highlight"]))
        draw.text((110, cy + 36), k_txt, font=f_kicker, fill=(7, 11, 24))
        stat_txt = scene.get("stat", "60S BRIEF").upper()
        f_stat = load_font(28, True)
        sw = int(draw.textlength(stat_txt, font=f_stat))
        draw.rounded_rectangle([W - 92 - sw - 36, cy + 26, W - 92, cy + 76], radius=8, fill=hex_rgb(th["accent"]))
        draw.text((W - 92 - sw - 18, cy + 35), stat_txt, font=f_stat, fill=(255, 255, 255))
        # Headline
        f_head = load_font(52, True)
        for i, ln in enumerate(textwrap.wrap(scene["headline"], width=23)[:3]):
            draw.text((92, cy + 102 + i * 72), ln, font=f_head, fill=hex_rgb(th["card_text"]))
        # Bottom wallet impact strip
        draw.rounded_rectangle([92, cy + 360, W - 92, cy + 432], radius=12, fill=(7, 11, 24))
        f_bot = load_font(30, True)
        bot_txt = "→ " + (scene.get("bottom_line") or "How this shifts American wallets")[:50]
        draw.text((114, cy + 378), bot_txt, font=f_bot, fill=hex_rgb(th["highlight"]))
        draw_badge(draw, ch, t_sec)
        draw_subtitle(draw, ch, scene["narration"], t_norm)
        draw_credit(draw, source, mode=mode)
        draw_progress_bar(draw, ch, global_prog)
        return canvas

    if stype == "evidence":
        sec_im = photo2 or photo
        paste_rounded_photo(canvas, sec_im, (64, 170, W - 64, 520), t_norm, radius=20, border_col=hex_rgb(th["accent"]), pan_x=-0.03)
        draw = ImageDraw.Draw(canvas)
        draw_badge(draw, ch, t_sec)
        cx0, cy0, cx1, cy1 = 64, 552, W - 64, 1140
        draw.rounded_rectangle([cx0, cy0, cx1, cy1], radius=20, fill=(255, 255, 255))
        f_src = load_font(30, True)
        draw.text((cx0 + 42, cy0 + 34), f"{source.upper()} · KEY EXCERPT", font=f_src, fill=hex_rgb(th["accent"]))
        f_body = load_font(40, False)
        quote_lines = textwrap.wrap(scene["quote"], width=34)[:6]
        hl_idx = min(1, len(quote_lines) - 1)
        sweep = min(1.0, t_norm * 2.0)
        sweep = sweep * sweep * (3.0 - 2.0 * sweep)
        for i, ln in enumerate(quote_lines):
            ly = cy0 + 102 + i * 64
            if i == hl_idx:
                draw_word_highlight_line(draw, cx0 + 42, ly, ln, f_body, sweep, hex_rgb(th["highlight"]), (18, 22, 28))
            else:
                draw.text((cx0 + 42, ly), ln, font=f_body, fill=(18, 22, 28))
        f_pill = load_font(36, True)
        pill_txt = scene.get("callout", "Key Takeaway")
        pw = int(draw.textlength(pill_txt, font=f_pill))
        px0 = (W - pw) // 2
        draw.rounded_rectangle([px0 - 32, cy1 + 36, px0 + pw + 32, cy1 + 106], radius=14, fill=hex_rgb(th["accent"]))
        draw.text((px0, cy1 + 50), pill_txt, font=f_pill, fill=(255, 255, 255))
        draw_subtitle(draw, ch, scene["narration"], t_norm)
        draw_credit(draw, source, mode=mode)
        draw_progress_bar(draw, ch, global_prog)
        return canvas


    if stype == "stat_hero":
        # ALWAYS showcase the main subject's real editorial photo prominently in the top half!
        top_h = 790
        p = smooth_ken_burns(photo, W, top_h, t_norm, zoom_end=1.10, pan_x=0.03)
        canvas.paste(p, (0, 0))
        draw = ImageDraw.Draw(canvas)
        draw_badge(draw, ch, t_sec)
        slide = int((1.0 - min(1.0, t_norm * 4.5)) ** 2 * 36)
        # Bold accent stat/breaking pill straddling the photo bottom border
        stat_txt = scene.get("stat", "BREAKING")
        f_stat = load_font(72 if len(stat_txt) <= 10 else 56, True)
        sw = int(draw.textlength(stat_txt, font=f_stat))
        pill_w = min(W - 120, max(360, sw + 96))
        px0 = (W - pill_w) // 2
        py0 = 720 + slide
        draw.rounded_rectangle([px0, py0, px0 + pill_w, py0 + 114], radius=20, fill=hex_rgb(th["accent"]))
        draw.text(((W - sw) // 2, py0 + (18 if len(stat_txt) <= 10 else 28)), stat_txt, font=f_stat, fill=(255, 255, 255))
        # Crisp headline card cleanly below the subject photo & stat pill
        cy = 860 + slide
        draw.rounded_rectangle([54, cy, W - 54, cy + 410], radius=20, fill=hex_rgb(th["card_bg"]))
        f_k = load_font(28, True)
        k_txt = scene.get("kicker", "BY THE NUMBERS").upper()
        draw.text((92, cy + 32), k_txt, font=f_k, fill=hex_rgb(th["highlight"]))
        f_h = load_font(52, True)
        for i, ln in enumerate(textwrap.wrap(scene["headline"], width=23)[:4]):
            draw.text((92, cy + 82 + i * 70), ln, font=f_h, fill=hex_rgb(th["card_text"]))
        draw_subtitle(draw, ch, scene["narration"], t_norm)
        draw_credit(draw, source, mode=mode)
        draw_progress_bar(draw, ch, global_prog)
        return canvas

    if stype == "timeline":
        sec_im = photo2 or photo
        paste_rounded_photo(canvas, sec_im, (64, 246, W - 64, 504), t_norm, radius=20, border_col=hex_rgb(th["accent"]), pan_x=0.03)
        draw = ImageDraw.Draw(canvas)
        draw_badge(draw, ch, t_sec)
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
        draw_badge(draw, ch, t_sec)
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
        draw_badge(draw, ch, t_sec)
        slide = int((1.0 - min(1.0, t_norm * 4.5)) ** 2 * 36)
        cy = 810 + slide
        draw.rounded_rectangle([54, cy, W - 54, cy + 450], radius=20, fill=hex_rgb(th["card_bg"]))
        draw.rectangle([54, cy, W - 54, cy + 12], fill=hex_rgb(th["highlight"]))
        f_q = load_font(58, True)
        qlines = textwrap.wrap(scene.get("question", scene.get("headline", "WHAT HAPPENS NEXT?")).upper(), width=21)[:4]
        start_y = cy + 48
        for i, ln in enumerate(qlines):
            lw = int(draw.textlength(ln, font=f_q))
            col = hex_rgb(th["highlight"]) if i == len(qlines) - 1 else hex_rgb(th["card_text"])
            draw.text(((W - lw) // 2, start_y + i * 82), ln, font=f_q, fill=col)
        draw_subtitle(draw, ch, scene["narration"], t_norm)
        draw_credit(draw, source, mode=mode)
        draw_progress_bar(draw, ch, global_prog)
        return canvas

    if stype == "points":
        sec_im = photo2 or photo
        paste_rounded_photo(canvas, sec_im, (64, 246, W - 64, 514), t_norm, radius=20, border_col=hex_rgb(th["accent"]), pan_x=-0.03)
        draw = ImageDraw.Draw(canvas)
        draw_badge(draw, ch, t_sec)
        f_title = load_font(50, True)
        title_txt = scene.get("heading", "3 THINGS TO WATCH")
        tw = int(draw.textlength(title_txt, font=f_title))
        draw.text(((W - tw) // 2, 170), title_txt, font=f_title, fill=(255, 255, 255) if mode != "light_paper" else (15, 23, 42))
        pts = scene.get("points", [])[:3]
        f_num, f_pt = load_font(50, True), load_font(36, True)
        visible_n = max(1, min(len(pts), int(t_norm * (len(pts) + 0.5)) + 1))
        for i in range(visible_n):
            py = 544 + i * 218
            draw.rounded_rectangle([64, py, W - 64, py + 194], radius=18, fill=hex_rgb(th["card_bg"]))
            draw.text((104, py + 60), f"0{i + 1}", font=f_num, fill=hex_rgb(th["accent"]))
            for j, pl in enumerate(textwrap.wrap(pts[i], width=29)[:3]):
                draw.text((216, py + 36 + j * 44), pl, font=f_pt, fill=hex_rgb(th["card_text"]))
        draw_subtitle(draw, ch, scene["narration"], t_norm)
        draw_credit(draw, source, mode=mode)
        draw_progress_bar(draw, ch, global_prog)
        return canvas

    # 3 dynamic non-repetitive TV-news outro styles (no boring static logo/URL end-card!)
    narr = (scene.get("narration") or "").strip()
    outro_mode = sum(ord(c) for c in (narr or ch["name"])) % 3
    draw = ImageDraw.Draw(canvas)
    draw_badge(draw, ch, t_sec)
    text_col = (255, 255, 255) if mode != "light_paper" else (15, 23, 42)

    if outro_mode == 0:
        # Mode 0: Big bold debate prompt over live B-roll + live subtitles
        f_q = load_font(66, True)
        prompt_txt = "WHAT IS YOUR TAKE?" if "?" not in narr else narr.split("?")[0].split(".")[-1].strip().upper() + "?"
        qlines = textwrap.wrap(prompt_txt[:72], width=18)[:3]
        sy = 640 - len(qlines) * 40
        for i, ln in enumerate(qlines):
            lw = int(draw.textlength(ln, font=f_q))
            col = hex_rgb(th["highlight"]) if i == len(qlines) - 1 else text_col
            draw.text(((W - lw) // 2, sy + i * 84), ln, font=f_q, fill=col)
        draw_subtitle(draw, ch, narr, t_norm)
    elif outro_mode == 1:
        # Mode 1: Clean TV news lower-third cliffhanger card (pointing to comments)
        draw.rounded_rectangle([64, 1180, W - 64, 1388], radius=18, fill=hex_rgb(th["card_bg"]))
        draw.rectangle([64, 1180, 84, 1388], fill=hex_rgb(th["accent"]))
        f_lbl = load_font(34, True)
        draw.text((112, 1210), "FULL BREAKDOWN IN COMMENTS ↓", font=f_lbl, fill=hex_rgb(th["highlight"]))
        draw_fitted_text(
            draw,
            f"Follow {ch['name']} for live updates",
            112,
            1272,
            max_w=W - 112 - 84,
            max_size=42,
            min_size=26,
            bold=True,
            fill=hex_rgb(th["card_text"]),
            max_lines=2,
            line_gap=6,
        )
        draw_subtitle(draw, ch, narr, t_norm)
    else:
        # Mode 2: Seamless loop — pure live B-roll + dynamic subtitles (no static end-card!)
        draw_subtitle(draw, ch, narr, t_norm)

    draw_credit(draw, source, mode=mode)
    draw_progress_bar(draw, ch, global_prog)
    return canvas


def open_broll_decoder(ffmpeg_bin: str, broll_mp4: Path | None):
    if not broll_mp4 or not broll_mp4.exists():
        return None
    cmd = [
        ffmpeg_bin, "-loglevel", "error", "-stream_loop", "-1", "-ss", "3",
        "-i", str(broll_mp4),
        "-vf", f"scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},fps={FPS}",
        "-f", "rawvideo", "-pix_fmt", "rgb24", "-"
    ]
    return subprocess.Popen(cmd, stdout=subprocess.PIPE)


def _gen_soft_pop(sr: int = 24000):
    import numpy as np
    dur = 0.065
    t = np.linspace(0.0, dur, int(sr * dur), endpoint=False, dtype=np.float32)
    freq = 520.0 * np.exp(-t * 14.0) + 180.0
    phase = 2.0 * np.pi * np.cumsum(freq) / sr
    env = np.exp(-t * 42.0) * (1.0 - np.exp(-t * 300.0))
    return (np.sin(phase) * env * 0.14).astype(np.float32)


def _gen_subtle_whoosh(sr: int = 24000):
    import numpy as np
    dur = 0.22
    n = int(sr * dur)
    rng = np.random.default_rng(42)
    noise = rng.standard_normal(n).astype(np.float32)
    kernel = np.ones(18, dtype=np.float32) / 18.0
    smooth = np.convolve(noise, kernel, mode="same")
    env = np.hanning(n).astype(np.float32)
    return (smooth * env * 0.09).astype(np.float32)


def _gen_news_pulse(sr: int = 24000):
    import numpy as np
    dur = 0.09
    t = np.linspace(0.0, dur, int(sr * dur), endpoint=False, dtype=np.float32)
    sig = 0.6 * np.sin(2.0 * np.pi * 880.0 * t) + 0.4 * np.sin(2.0 * np.pi * 1175.0 * t)
    env = np.exp(-t * 32.0) * (1.0 - np.exp(-t * 400.0))
    return (sig * env * 0.11).astype(np.float32)


def synthesize_and_mix_sfx(audio_wav: Path | None, scenes: list[dict], layout_variant: str, out_wav: Path, sfx_profile: str = "soft_pop") -> Path | None:
    """Synthesizes SFX (soft_pop | news_pulse | subtle_whoosh) with numpy + soundfile and mixes into audio_wav."""
    if not audio_wav or not audio_wav.exists():
        return audio_wav
    try:
        import numpy as np
        import soundfile as sf
        data, sr = sf.read(str(audio_wav), dtype="float32")
        if data.ndim > 1:
            data = data.mean(axis=1)
        pop = _gen_soft_pop(sr)
        whoosh = _gen_subtle_whoosh(sr)
        pulse = _gen_news_pulse(sr)
        out = data.copy()
        t_cur = 0.0
        for sc_idx, sc in enumerate(scenes):
            dur = float(sc.get("duration", 3.5))
            if sc_idx > 0:
                trans_sfx = pulse if sfx_profile == "news_pulse" else whoosh
                idx = int(t_cur * sr)
                end = min(len(out), idx + len(trans_sfx))
                if idx < len(out) and end > idx:
                    out[idx:end] += trans_sfx[: end - idx]
            card_sfx = (pop * 0.55) if sfx_profile == "subtle_whoosh" else (pulse * 0.65 if sfx_profile == "news_pulse" else pop)
            pop_times = [t_cur + 0.08]
            if sc.get("type") in ("timeline", "points") or layout_variant == "C_dark_diagram":
                pop_times.extend([t_cur + dur * 0.35, t_cur + dur * 0.68])
            for pt in pop_times:
                idx = int(pt * sr)
                end = min(len(out), idx + len(card_sfx))
                if 0 <= idx < len(out) and end > idx:
                    out[idx:end] += card_sfx[: end - idx]
            t_cur += dur
        out = np.clip(out, -0.98, 0.98)
        sf.write(str(out_wav), out, sr)
        return out_wav
    except Exception as e:
        print(f"[SFX WARN] Skipping SFX mix: {e}")
        return audio_wav


def render_preview_frame(
    channel_key: str, script_path: Path, out_png: Path,
    layout_variant: str = "A_editorial_card", scene_idx: int = 0, t_norm: float = 0.65,
    dna_id: str | None = None, dna_json: str | None = None,
):
    channels = json.loads(Path("channels.json").read_text(encoding="utf-8"))
    ch = channels[channel_key]
    script = json.loads(script_path.read_text(encoding="utf-8"))
    dna_genes = load_dna_genes(dna_id=dna_id or script.get("dna_id"), dna_json=dna_json, layout_variant=layout_variant)
    photo = download_photo(script.get("image", ""), Path("out") / f"{channel_key}_photo.jpg", subject=script.get("main_subject", ""), headline=script.get("title") or (script.get("scenes") or [{}])[0].get("headline", ""))
    blurred_photo = smooth_ken_burns(photo, W, H, 0.5, zoom_end=1.12, pan_x=0.0).filter(ImageFilter.GaussianBlur(26))
    scenes = script.get("scenes") or [{}]
    sc = scenes[min(scene_idx, len(scenes) - 1)]
    img = render_scene_frame(ch, sc, photo, blurred_photo, None, script.get("source", "MWN"), t_norm, 2.5, 0.45, photo2=photo, layout_variant=layout_variant, dna_genes=dna_genes, dna_id=dna_id or script.get("dna_id"))
    out_png.parent.mkdir(parents=True, exist_ok=True)
    img.save(out_png, "PNG")
    print(f"[PREVIEW OK] {out_png} (dna={dna_id or layout_variant})")


def render_video(channel_key: str, script_path: Path, out_mp4: Path, preview_png: Path | None = None, audio_wav: Path | None = None, broll_mp4: Path | None = None, broll_list: list[Path] | None = None, layout_variant: str = "A_editorial_card", dna_id: str | None = None, dna_json: str | None = None):
    channels = json.loads(Path("channels.json").read_text(encoding="utf-8"))
    ch = channels[channel_key]
    script = json.loads(script_path.read_text(encoding="utf-8"))
    if layout_variant == "A_editorial_card" and script.get("layout_variant") in LAYOUT_VARIANTS:
        layout_variant = script["layout_variant"]
    dna_genes = load_dna_genes(dna_id=dna_id or script.get("dna_id"), dna_json=dna_json, layout_variant=layout_variant)
    photo = download_photo(script.get("image", ""), Path("out") / f"{channel_key}_photo.jpg", subject=script.get("main_subject", ""), headline=script.get("title") or (script.get("scenes") or [{}])[0].get("headline", ""))
    sec_query = script.get("secondary_visual", "")
    full_hl = script.get("title") or (script.get("scenes") or [{}])[0].get("headline", "")
    photo2 = fetch_secondary_photo(sec_query, full_hl, Path("out") / f"{channel_key}_photo2.jpg")
    blurred_photo = smooth_ken_burns(photo, W, H, 0.5, zoom_end=1.12, pan_x=0.0).filter(ImageFilter.GaussianBlur(26))

    ffmpeg_bin = get_ffmpeg_bin()
    clips = [p for p in (broll_list or ([broll_mp4] if broll_mp4 else [])) if p and p.exists()]
    dec = None

    mixed_wav = synthesize_and_mix_sfx(
        audio_wav,
        script.get("scenes", []),
        layout_variant,
        out_mp4.with_name(f"{out_mp4.stem}_sfx.wav"),
        sfx_profile=dna_genes.get("sfx_profile", "soft_pop"),
    )

    cmd = [ffmpeg_bin, "-y", "-f", "rawvideo", "-vcodec", "rawvideo", "-s", f"{W}x{H}", "-pix_fmt", "rgb24", "-r", str(FPS), "-i", "-"]
    if mixed_wav and mixed_wav.exists():
        cmd += ["-i", str(mixed_wav), "-c:a", "aac", "-b:a", "192k", "-shortest"]
    else:
        cmd += ["-f", "lavfi", "-i", "anullsrc=r=44100:cl=stereo", "-c:a", "aac", "-shortest"]
    cmd += ["-c:v", "libx264", "-pix_fmt", "yuv420p", "-r", str(FPS), "-g", "60", "-preset", "veryfast", "-crf", "19", "-movflags", "+faststart", str(out_mp4)]

    total_frames = sum(max(1, int(float(sc.get("duration", 3.5)) * FPS)) for sc in script["scenes"])
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE)
    global_f = 0
    prev_last_frame = None
    last_vframe = None

    for sc_idx, sc in enumerate(script["scenes"]):
        if dec:
            dec.terminate()
            dec = None
        if clips:
            dec = open_broll_decoder(ffmpeg_bin, clips[sc_idx % len(clips)])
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
            t_sec = global_f / FPS
            g_prog = global_f / max(1, total_frames - 1)
            img = render_scene_frame(ch, sc, photo, blurred_photo, vframe, script["source"], t_norm, t_sec, g_prog, photo2=photo2, layout_variant=layout_variant, dna_genes=dna_genes, dna_id=dna_id or script.get("dna_id"))
            if prev_last_frame is not None and fidx < 6:
                img = Image.blend(prev_last_frame, img, (fidx + 1) / 7.0)
            if preview_png and global_f == int(FPS * 4.8):
                img.save(preview_png, "JPEG", quality=88)
            proc.stdin.write(img.tobytes())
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
    ap.add_argument("--channel", required=True, choices=["mwn", "usfd", "agw", "atw", "mwnd"])
    ap.add_argument("--script", type=Path, required=True)
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--preview", type=Path)
    ap.add_argument("--audio", type=Path)
    ap.add_argument("--broll", type=Path)
    ap.add_argument("--broll-list", type=str, default="")
    ap.add_argument("--layout-variant", default="A_editorial_card", choices=LAYOUT_VARIANTS)
    ap.add_argument("--dna-id", default=None)
    ap.add_argument("--dna-json", default=None)
    ap.add_argument("--preview-only", action="store_true")
    args = ap.parse_args()
    if args.preview_only:
        render_preview_frame(args.channel, args.script, args.preview or args.out.with_suffix(".png"), layout_variant=args.layout_variant, dna_id=args.dna_id, dna_json=args.dna_json)
    else:
        blist = [Path(x.strip()) for x in args.broll_list.split(",") if x.strip()] if args.broll_list else None
        render_video(args.channel, args.script, args.out, args.preview, args.audio, args.broll, blist, layout_variant=args.layout_variant, dna_id=args.dna_id, dna_json=args.dna_json)
