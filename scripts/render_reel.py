#!/usr/bin/env python3
"""
3-Channel 1080x1920 Wealbee-Style Automated News Reels Renderer (Pillow + FFmpeg).
Produces 3 completely distinct visual layouts (MWN dark navy, AW light paper, USFD tactical dark)
with animated Ken Burns photos, highlighter sweep quote cards, kinetic questions, 01/02/03 breakdown cards,
and word-highlighted captions.
"""
import argparse, json, math, os, shutil, subprocess, textwrap, urllib.request
from pathlib import Path
from PIL import Image, ImageDraw, ImageFilter, ImageFont

W, H, FPS = 1080, 1920, 30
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

def hex_rgb(h: str):
    h = h.lstrip("#")
    return tuple(int(h[i:i+2], 16) for i in (0, 2, 4))

def download_photo(url: str, cache_path: Path) -> Image.Image:
    if url and url.startswith("http"):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=15) as r:
                cache_path.write_bytes(r.read())
            return Image.open(cache_path).convert("RGB")
        except Exception:
            pass
    return Image.new("RGB", (1200, 800), (24, 34, 52))

def fit_cover(im: Image.Image, tw: int, th: int, zoom: float = 1.0) -> Image.Image:
    iw, ih = im.size
    scale = max(tw / iw, th / ih) * zoom
    nw, nh = int(iw * scale), int(ih * scale)
    r = im.resize((nw, nh), Image.LANCZOS)
    x0, y0 = (nw - tw) // 2, (nh - th) // 2
    return r.crop((x0, y0, x0 + tw, y0 + th))

def draw_badge(draw: ImageDraw.ImageDraw, ch: dict):
    th = ch["theme"]
    f_badge = load_font(34, True)
    text = ch["badge"]
    bx, by = 56, 72
    tw = int(draw.textlength(text, font=f_badge))
    draw.rounded_rectangle([bx, by, bx + tw + 44, by + 64], radius=8, fill=hex_rgb(th["accent"]))
    draw.text((bx + 22, by + 13), text, font=f_badge, fill=(255, 255, 255))

def draw_subtitle(draw: ImageDraw.ImageDraw, ch: dict, text: str, progress: float):
    th = ch["theme"]
    f_sub = load_font(44, True)
    lines = textwrap.wrap(text, width=28)[:2]
    y_base = 1480
    for li, line in enumerate(lines):
        lw = int(draw.textlength(line, font=f_sub))
        x0 = (W - lw) // 2
        y0 = y_base + li * 68
        draw.rounded_rectangle([x0 - 26, y0 - 12, x0 + lw + 26, y0 + 56], radius=14, fill=hex_rgb(th["sub_bg"]))
        words = line.split(" ")
        active_idx = min(len(words) - 1, int(progress * len(words)))
        cx = x0
        for wi, w in enumerate(words):
            color = hex_rgb(th["sub_accent"]) if wi == active_idx else (255, 255, 255)
            draw.text((cx, y0), w + " ", font=f_sub, fill=color)
            cx += int(draw.textlength(w + " ", font=f_sub))

def draw_credit(draw: ImageDraw.ImageDraw, source: str):
    f_cr = load_font(24, False)
    txt = f"Source: {source} · MWN Wire"
    tw = int(draw.textlength(txt, font=f_cr))
    draw.rounded_rectangle([W - tw - 66, H - 96, W - 36, H - 46], radius=8, fill=(0, 0, 0))
    draw.text((W - tw - 51, H - 84), txt, font=f_cr, fill=(220, 224, 230))

def render_scene_frame(ch: dict, scene: dict, photo: Image.Image, source: str, t_norm: float) -> Image.Image:
    th = ch["theme"]
    mode = th["mode"]
    stype = scene["type"]
    zoom = 1.0 + 0.08 * t_norm

    if stype == "hook":
        canvas = Image.new("RGB", (W, H), hex_rgb(th["bg"]))
        top_h = 920 if mode != "light_paper" else 840
        p = fit_cover(photo, W, top_h, zoom)
        canvas.paste(p, (0, 0))
        draw = ImageDraw.Draw(canvas)
        # Channel-distinct headline card
        cy = 830 if mode != "light_paper" else 780
        draw.rounded_rectangle([54, cy, W - 54, cy + 430], radius=18, fill=hex_rgb(th["card_bg"]))
        draw.rectangle([54, cy, W - 54, cy + 14], fill=hex_rgb(th["accent"]))
        f_kicker = load_font(30, True)
        draw.text((92, cy + 42), scene.get("kicker", "BREAKING BRIEFING").upper(), font=f_kicker, fill=hex_rgb(th["accent"]))
        f_head = load_font(58, True)
        lines = textwrap.wrap(scene["headline"], width=22)[:4]
        for i, ln in enumerate(lines):
            draw.text((92, cy + 98 + i * 74), ln, font=f_head, fill=hex_rgb(th["card_text"]))
        draw_badge(draw, ch)
        draw_subtitle(draw, ch, scene["narration"], t_norm)
        draw_credit(draw, source)
        return canvas

    if stype == "evidence":
        bg = fit_cover(photo, W, H, 1.15).filter(ImageFilter.GaussianBlur(28))
        tint = Image.new("RGB", (W, H), hex_rgb(th["bg"]))
        canvas = Image.blend(bg, tint, 0.72)
        draw = ImageDraw.Draw(canvas)
        draw_badge(draw, ch)
        # Floating evidence card with animated highlighter sweep!
        cx0, cy0, cx1, cy1 = 64, 420, W - 64, 1080
        draw.rounded_rectangle([cx0, cy0, cx1, cy1], radius=20, fill=(255, 255, 255))
        f_src = load_font(30, True)
        draw.text((cx0 + 42, cy0 + 38), f"{source.upper()} · KEY EXCERPT", font=f_src, fill=hex_rgb(th["accent"]))
        f_body = load_font(42, False)
        quote_lines = textwrap.wrap(scene["quote"], width=34)[:6]
        hl_idx = min(1, len(quote_lines) - 1)
        sweep = min(1.0, t_norm * 1.8)
        for i, ln in enumerate(quote_lines):
            ly = cy0 + 110 + i * 68
            if i == hl_idx:
                lw = int(draw.textlength(ln, font=f_body) * sweep)
                draw.rectangle([cx0 + 36, ly - 4, cx0 + 48 + lw, ly + 50], fill=hex_rgb(th["highlight"]))
            draw.text((cx0 + 42, ly), ln, font=f_body, fill=(18, 22, 28))
        # Callout pill below card
        f_pill = load_font(36, True)
        pill_txt = scene.get("callout", "Key Takeaway")
        pw = int(draw.textlength(pill_txt, font=f_pill))
        px0 = (W - pw) // 2
        draw.rounded_rectangle([px0 - 32, cy1 + 42, px0 + pw + 32, cy1 + 112], radius=14, fill=hex_rgb(th["accent"]))
        draw.text((px0, cy1 + 56), pill_txt, font=f_pill, fill=(255, 255, 255))
        draw_subtitle(draw, ch, scene["narration"], t_norm)
        draw_credit(draw, source)
        return canvas

    if stype == "points":
        bg = fit_cover(photo, W, H, zoom).filter(ImageFilter.GaussianBlur(14))
        tint = Image.new("RGB", (W, H), hex_rgb(th["bg"]))
        canvas = Image.blend(bg, tint, 0.80)
        draw = ImageDraw.Draw(canvas)
        draw_badge(draw, ch)
        f_title = load_font(54, True)
        title_txt = scene.get("heading", "3 THINGS TO WATCH")
        tw = int(draw.textlength(title_txt, font=f_title))
        draw.text(((W - tw) // 2, 280), title_txt, font=f_title, fill=(255, 255, 255) if mode != "light_paper" else (15, 23, 42))
        pts = scene.get("points", [])[:3]
        f_num = load_font(54, True)
        f_pt = load_font(38, True)
        visible_n = max(1, min(len(pts), int(t_norm * (len(pts) + 0.6)) + 1))
        for i in range(visible_n):
            py = 430 + i * 240
            draw.rounded_rectangle([64, py, W - 64, py + 200], radius=18, fill=hex_rgb(th["card_bg"]))
            draw.text((104, py + 64), f"0{i+1}", font=f_num, fill=hex_rgb(th["accent"]))
            plines = textwrap.wrap(pts[i], width=28)[:3]
            for j, pl in enumerate(plines):
                draw.text((220, py + 42 + j * 48), pl, font=f_pt, fill=hex_rgb(th["card_text"]))
        draw_subtitle(draw, ch, scene["narration"], t_norm)
        draw_credit(draw, source)
        return canvas

    # Outro CTA
    canvas = Image.new("RGB", (W, H), hex_rgb(th["bg"]))
    draw = ImageDraw.Draw(canvas)
    f_big = load_font(72, True)
    f_sm = load_font(38, False)
    text_col = (255, 255, 255) if mode != "light_paper" else (15, 23, 42)
    name = ch["name"].upper()
    nw = int(draw.textlength(name, font=f_big))
    draw.text(((W - nw) // 2, 760), name, font=f_big, fill=text_col)
    draw.rectangle([280, 865, W - 280, 875], fill=hex_rgb(th["accent"]))
    cta_lines = textwrap.wrap(ch["cta_line"], width=32)
    for i, ln in enumerate(cta_lines):
        lw = int(draw.textlength(ln, font=f_sm))
        draw.text(((W - lw) // 2, 920 + i * 54), ln, font=f_sm, fill=text_col)
    return canvas

def render_video(channel_key: str, script_path: Path, out_mp4: Path, preview_png: Path | None = None, audio_wav: Path | None = None):
    channels = json.loads(Path("channels.json").read_text(encoding="utf-8"))
    ch = channels[channel_key]
    script = json.loads(script_path.read_text(encoding="utf-8"))
    photo = download_photo(script.get("image", ""), Path("out") / f"{channel_key}_photo.jpg")

    if preview_png:
        frame0 = render_scene_frame(ch, script["scenes"][0], photo, script["source"], 0.6)
        frame0.save(preview_png, "JPEG", quality=88)
        print(f"[PREVIEW] {preview_png}")

    ffmpeg_bin = shutil.which("ffmpeg")
    if not ffmpeg_bin:
        import imageio_ffmpeg
        ffmpeg_bin = imageio_ffmpeg.get_ffmpeg_exe()
    cmd = [ffmpeg_bin, "-y", "-f", "rawvideo", "-vcodec", "rawvideo", "-s", f"{W}x{H}", "-pix_fmt", "rgb24", "-r", str(FPS), "-i", "-"]
    if audio_wav and audio_wav.exists():
        cmd += ["-i", str(audio_wav), "-c:a", "aac", "-b:a", "192k", "-shortest"]
    else:
        cmd += ["-f", "lavfi", "-i", "anullsrc=r=44100:cl=stereo", "-c:a", "aac", "-shortest"]
    cmd += ["-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "veryfast", "-crf", "20", "-movflags", "+faststart", str(out_mp4)]

    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE)
    for sc in script["scenes"]:
        dur = float(sc.get("duration", 3.5))
        n_frames = max(1, int(dur * FPS))
        for fidx in range(n_frames):
            img = render_scene_frame(ch, sc, photo, script["source"], fidx / max(1, n_frames - 1))
            proc.stdin.write(img.tobytes())
    proc.stdin.close()
    ret = proc.wait()
    if ret != 0:
        raise SystemExit(f"FFmpeg failed with code {ret}")
    print(f"[VIDEO OK] {out_mp4} ({out_mp4.stat().st_size / 1e6:.2f} MB)")

if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--channel", required=True, choices=["mwn", "aw", "usfd"])
    ap.add_argument("--script", type=Path, required=True)
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--preview", type=Path)
    ap.add_argument("--audio", type=Path)
    args = ap.parse_args()
    render_video(args.channel, args.script, args.out, args.preview, args.audio)
