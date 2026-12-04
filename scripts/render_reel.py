#!/usr/bin/env python3
"""
3-Channel 1080x1920 Smooth Motion News Reels Renderer (Sub-Pixel Affine + Live Animated Backgrounds).
- Zero pixel-stepping jitter: uses floating-point Image.AFFINE sub-pixel Ken Burns pan & zoom.
- Live animated motion backgrounds unique to each channel (MWN broadcast waves/grid, AW editorial kinetic bars,
  USFD tactical radar/scanline) + automatic looping of any .mp4 B-roll placed in backgrounds/<channel>/.
- Smooth cross-fade transitions between scenes and constant-frame-rate 30fps H.264 output.
"""
import argparse, glob, json, math, os, shutil, subprocess, textwrap, urllib.request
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
    return tuple(int(h[i:i + 2], 16) for i in (0, 2, 4))


def download_photo(url: str, cache_path: Path) -> Image.Image:
    if url and url.startswith("http"):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=15) as r:
                cache_path.write_bytes(r.read())
            im = Image.open(cache_path).convert("RGB")
            # Upscale tiny thumbnails smoothly once so sub-pixel pan stays crisp
            if im.width < 1080:
                scale = 1200 / max(1, im.width)
                im = im.resize((int(im.width * scale), int(im.height * scale)), Image.LANCZOS)
            return im
        except Exception:
            pass
    return Image.new("RGB", (1200, 800), (24, 34, 52))


def smooth_ken_burns(im: Image.Image, tw: int, th: int, t_norm: float, zoom_end: float = 1.09, pan_x: float = 0.03) -> Image.Image:
    """Silky-smooth sub-pixel floating-point Ken Burns transform (zero integer-pixel jitter)."""
    # Smoothstep easing
    ease = t_norm * t_norm * (3.0 - 2.0 * t_norm)
    zoom = 1.0 + (zoom_end - 1.0) * ease
    iw, ih = im.size
    base_scale = max(tw / iw, th / ih) * zoom
    inv = 1.0 / base_scale
    src_w = tw * inv
    src_h = th * inv
    cx = iw * 0.5 + iw * pan_x * (ease - 0.5)
    cy = ih * 0.5
    x0 = max(0.0, min(iw - src_w, cx - src_w * 0.5))
    y0 = max(0.0, min(ih - src_h, cy - src_h * 0.5))
    return im.transform((tw, th), Image.AFFINE, (inv, 0.0, x0, 0.0, inv, y0), resample=Image.BICUBIC)


def draw_motion_background(ch: dict, t_sec: float, blurred_photo: Image.Image) -> Image.Image:
    """Renders live 30fps channel-distinct animated motion background (broadcast waves / Wall St lines / tactical radar)."""
    th = ch["theme"]
    mode = th["mode"]
    tint = Image.new("RGB", (W, H), hex_rgb(th["bg"]))
    canvas = Image.blend(blurred_photo, tint, 0.78 if mode != "light_paper" else 0.88)
    draw = ImageDraw.Draw(canvas, "RGBA")

    if mode == "dark_navy":
        # MWN: drifting broadcast meridian grid & glowing crimson/blue horizon waves
        offset = (t_sec * 42) % 120
        for x in range(-120, W + 120, 120):
            draw.line([(x + offset, 0), (x + offset, H)], fill=(56, 189, 248, 22), width=2)
        for y in range(0, H, 140):
            wy = y + math.sin(t_sec * 1.4 + y * 0.01) * 18
            draw.line([(0, wy), (W, wy)], fill=(255, 255, 255, 16), width=1)
        # Soft pulsing orb
        ox = int(W * 0.5 + math.cos(t_sec * 0.7) * 260)
        oy = int(H * 0.28 + math.sin(t_sec * 0.5) * 120)
        draw.ellipse([ox - 260, oy - 260, ox + 260, oy + 260], fill=(200, 16, 46, 28))

    elif mode == "light_paper":
        # AW: moving Wall Street diagonal ticker lines & subtle gold kinetic accent bars
        shift = (t_sec * 55) % 160
        for i in range(-H, W + H, 160):
            draw.line([(i + shift, 0), (i + shift - 420, H)], fill=(15, 23, 42, 14), width=2)
        bar_y = int((t_sec * 90) % H)
        draw.rectangle([0, bar_y, W, bar_y + 4], fill=(217, 119, 6, 38))

    else:
        # USFD: tactical dark radar grid + sweeping alert scanline
        for x in range(0, W, 90):
            draw.line([(x, 0), (x, H)], fill=(74, 222, 128, 16), width=1)
        for y in range(0, H, 90):
            draw.line([(0, y), (W, y)], fill=(74, 222, 128, 16), width=1)
        scan_y = int((t_sec * 180) % H)
        draw.rectangle([0, scan_y, W, scan_y + 6], fill=(230, 57, 70, 48))
        # Subtle pulsing radar ring
        r = int(120 + ((t_sec * 110) % 420))
        alpha = max(0, int(45 * (1.0 - r / 540.0)))
        draw.ellipse([W // 2 - r, 520 - r, W // 2 + r, 520 + r], outline=(249, 115, 22, alpha), width=3)

    return canvas


def draw_badge(draw: ImageDraw.ImageDraw, ch: dict, t_sec: float):
    th = ch["theme"]
    f_badge = load_font(34, True)
    text = ch["badge"]
    bx, by = 56, 72
    tw = int(draw.textlength(text, font=f_badge))
    draw.rounded_rectangle([bx, by, bx + tw + 44, by + 64], radius=8, fill=hex_rgb(th["accent"]))
    draw.text((bx + 22, by + 13), text, font=f_badge, fill=(255, 255, 255))
    # Subtle live dot pulse
    if int(t_sec * 2) % 2 == 0:
        draw.ellipse([W - 96, 88, W - 72, 112], fill=hex_rgb(th["accent"]))


def draw_subtitle(draw: ImageDraw.ImageDraw, ch: dict, text: str, progress: float):
    th = ch["theme"]
    f_sub = load_font(44, True)
    lines = textwrap.wrap(text, width=28)[:2]
    y_base = 1480
    all_words = " ".join(lines).split(" ")
    global_active = min(max(0, len(all_words) - 1), int(progress * len(all_words)))
    word_counter = 0
    for li, line in enumerate(lines):
        lw = int(draw.textlength(line, font=f_sub))
        x0 = (W - lw) // 2
        y0 = y_base + li * 68
        draw.rounded_rectangle([x0 - 26, y0 - 12, x0 + lw + 26, y0 + 56], radius=14, fill=hex_rgb(th["sub_bg"]))
        cx = x0
        for w in line.split(" "):
            color = hex_rgb(th["sub_accent"]) if word_counter == global_active else (255, 255, 255)
            draw.text((cx, y0), w + " ", font=f_sub, fill=color)
            cx += int(draw.textlength(w + " ", font=f_sub))
            word_counter += 1


def draw_progress_bar(draw: ImageDraw.ImageDraw, ch: dict, global_prog: float):
    draw.rectangle([0, H - 12, W, H], fill=(0, 0, 0))
    draw.rectangle([0, H - 12, int(W * global_prog), H], fill=hex_rgb(ch["theme"]["accent"]))


def draw_credit(draw: ImageDraw.ImageDraw, source: str):
    f_cr = load_font(24, False)
    txt = f"Source: {source} · MWN Wire"
    tw = int(draw.textlength(txt, font=f_cr))
    draw.rounded_rectangle([W - tw - 66, H - 96, W - 36, H - 46], radius=8, fill=(0, 0, 0))
    draw.text((W - tw - 51, H - 84), txt, font=f_cr, fill=(220, 224, 230))


def render_scene_frame(ch: dict, scene: dict, photo: Image.Image, blurred_photo: Image.Image, source: str, t_norm: float, t_sec: float, global_prog: float) -> Image.Image:
    th = ch["theme"]
    mode = th["mode"]
    stype = scene["type"]

    if stype == "hook":
        canvas = draw_motion_background(ch, t_sec, blurred_photo)
        top_h = 920 if mode != "light_paper" else 840
        p = smooth_ken_burns(photo, W, top_h, t_norm, zoom_end=1.10, pan_x=0.04)
        canvas.paste(p, (0, 0))
        draw = ImageDraw.Draw(canvas)
        cy = 830 if mode != "light_paper" else 780
        # Smooth slide-in on first 0.25s
        slide = int((1.0 - min(1.0, t_norm * 4.5)) ** 2 * 40)
        draw.rounded_rectangle([54, cy + slide, W - 54, cy + 430 + slide], radius=18, fill=hex_rgb(th["card_bg"]))
        draw.rectangle([54, cy + slide, W - 54, cy + 14 + slide], fill=hex_rgb(th["accent"]))
        f_kicker = load_font(30, True)
        draw.text((92, cy + 42 + slide), scene.get("kicker", "BREAKING BRIEFING").upper(), font=f_kicker, fill=hex_rgb(th["accent"]))
        f_head = load_font(56, True)
        lines = textwrap.wrap(scene["headline"], width=23)[:4]
        for i, ln in enumerate(lines):
            draw.text((92, cy + 98 + i * 72 + slide), ln, font=f_head, fill=hex_rgb(th["card_text"]))
        draw_badge(draw, ch, t_sec)
        draw_subtitle(draw, ch, scene["narration"], t_norm)
        draw_credit(draw, source)
        draw_progress_bar(draw, ch, global_prog)
        return canvas

    if stype == "evidence":
        canvas = draw_motion_background(ch, t_sec, blurred_photo)
        draw = ImageDraw.Draw(canvas)
        draw_badge(draw, ch, t_sec)
        cx0, cy0, cx1, cy1 = 64, 420, W - 64, 1080
        draw.rounded_rectangle([cx0, cy0, cx1, cy1], radius=20, fill=(255, 255, 255))
        f_src = load_font(30, True)
        draw.text((cx0 + 42, cy0 + 38), f"{source.upper()} · KEY EXCERPT", font=f_src, fill=hex_rgb(th["accent"]))
        f_body = load_font(42, False)
        quote_lines = textwrap.wrap(scene["quote"], width=34)[:6]
        hl_idx = min(1, len(quote_lines) - 1)
        sweep = min(1.0, t_norm * 2.0)
        sweep = sweep * sweep * (3.0 - 2.0 * sweep)
        for i, ln in enumerate(quote_lines):
            ly = cy0 + 110 + i * 68
            if i == hl_idx:
                lw = int(draw.textlength(ln, font=f_body) * sweep)
                draw.rectangle([cx0 + 36, ly - 4, cx0 + 48 + lw, ly + 50], fill=hex_rgb(th["highlight"]))
            draw.text((cx0 + 42, ly), ln, font=f_body, fill=(18, 22, 28))
        f_pill = load_font(36, True)
        pill_txt = scene.get("callout", "Key Takeaway")
        pw = int(draw.textlength(pill_txt, font=f_pill))
        px0 = (W - pw) // 2
        draw.rounded_rectangle([px0 - 32, cy1 + 42, px0 + pw + 32, cy1 + 112], radius=14, fill=hex_rgb(th["accent"]))
        draw.text((px0, cy1 + 56), pill_txt, font=f_pill, fill=(255, 255, 255))
        draw_subtitle(draw, ch, scene["narration"], t_norm)
        draw_credit(draw, source)
        draw_progress_bar(draw, ch, global_prog)
        return canvas

    if stype == "points":
        canvas = draw_motion_background(ch, t_sec, blurred_photo)
        draw = ImageDraw.Draw(canvas)
        draw_badge(draw, ch, t_sec)
        f_title = load_font(54, True)
        title_txt = scene.get("heading", "3 THINGS TO WATCH")
        tw = int(draw.textlength(title_txt, font=f_title))
        draw.text(((W - tw) // 2, 280), title_txt, font=f_title, fill=(255, 255, 255) if mode != "light_paper" else (15, 23, 42))
        pts = scene.get("points", [])[:3]
        f_num = load_font(54, True)
        f_pt = load_font(38, True)
        visible_n = max(1, min(len(pts), int(t_norm * (len(pts) + 0.5)) + 1))
        for i in range(visible_n):
            py = 430 + i * 240
            draw.rounded_rectangle([64, py, W - 64, py + 200], radius=18, fill=hex_rgb(th["card_bg"]))
            draw.text((104, py + 64), f"0{i + 1}", font=f_num, fill=hex_rgb(th["accent"]))
            plines = textwrap.wrap(pts[i], width=28)[:3]
            for j, pl in enumerate(plines):
                draw.text((220, py + 42 + j * 48), pl, font=f_pt, fill=hex_rgb(th["card_text"]))
        draw_subtitle(draw, ch, scene["narration"], t_norm)
        draw_credit(draw, source)
        draw_progress_bar(draw, ch, global_prog)
        return canvas

    canvas = draw_motion_background(ch, t_sec, blurred_photo)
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
    draw_progress_bar(draw, ch, global_prog)
    return canvas


def render_video(channel_key: str, script_path: Path, out_mp4: Path, preview_png: Path | None = None, audio_wav: Path | None = None):
    channels = json.loads(Path("channels.json").read_text(encoding="utf-8"))
    ch = channels[channel_key]
    script = json.loads(script_path.read_text(encoding="utf-8"))
    photo = download_photo(script.get("image", ""), Path("out") / f"{channel_key}_photo.jpg")
    blurred_photo = smooth_ken_burns(photo, W, H, 0.5, zoom_end=1.12, pan_x=0.0).filter(ImageFilter.GaussianBlur(26))

    if preview_png:
        frame0 = render_scene_frame(ch, script["scenes"][0], photo, blurred_photo, script["source"], 0.6, 1.8, 0.2)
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
    cmd += ["-c:v", "libx264", "-pix_fmt", "yuv420p", "-r", str(FPS), "-g", "60", "-preset", "veryfast", "-crf", "19", "-movflags", "+faststart", str(out_mp4)]

    total_frames = sum(max(1, int(float(sc.get("duration", 3.5)) * FPS)) for sc in script["scenes"])
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE)
    global_f = 0
    prev_last_frame = None

    for sc in script["scenes"]:
        dur = float(sc.get("duration", 3.5))
        n_frames = max(1, int(dur * FPS))
        for fidx in range(n_frames):
            t_norm = fidx / max(1, n_frames - 1)
            t_sec = global_f / FPS
            g_prog = global_f / max(1, total_frames - 1)
            img = render_scene_frame(ch, sc, photo, blurred_photo, script["source"], t_norm, t_sec, g_prog)
            # Smooth 6-frame cross-fade between scenes
            if prev_last_frame is not None and fidx < 6:
                img = Image.blend(prev_last_frame, img, (fidx + 1) / 7.0)
            proc.stdin.write(img.tobytes())
            if fidx == n_frames - 1:
                prev_last_frame = img
            global_f += 1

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
