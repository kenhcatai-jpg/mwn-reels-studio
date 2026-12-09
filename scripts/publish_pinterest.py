#!/usr/bin/env python3
"""
Automated Pinterest Vertical Pin Publisher (1000x1500px Pillow Editorial Cards) for MWN.
Maps 3 evergreen categories to dedicated Pinterest Boards:
  - Readiness -> 1113796620286031545 (Emergency & Grid Readiness)
  - Business  -> 1113796620286031543 (U.S. Economy & Smart Money)
  - Earth     -> 1113796620286031544 (Extreme Weather & Climate Watch)
"""
import argparse
import base64
import io
import json
import os
import random
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

UA = "Mozilla/5.0 (compatible; Google-Agent; +https://developers.google.com/crawling/docs/crawlers-fetchers/google-agent)"
SITE_BASE = "https://mwnwire.live"
COMP_URL = "https://connect.composio.dev/mcp"
TARGET_PINTEREST_USER_ID = "1113796689002991181"
TARGET_PINTEREST_USERNAME = "mwnwire"
# Temporarily pause publishing while waiting for Pinterest to unblock mwnwire.live
PINTEREST_PAUSED = True
VN_TZ = timezone(timedelta(hours=7))
# 3-day warmup throttle (2 posts/day spaced >= 10h through 2026-12-12 VN; auto-resumes 4x/day on 2026-12-13 VN)
WARMUP_UNTIL_VN_DATE = "2026-12-12"
WARMUP_MAX_PER_DAY = 2
WARMUP_MIN_GAP_HOURS = 10.0

BOARD_MAP = {
    "Readiness": {
        "board_id": "1113796620286031545",
        "board_name": "Emergency & Grid Readiness",
        "kicker": "GRID & READINESS",
        "accent": (194, 54, 22),
        "hashtags": "#GridReadiness #EmergencyPreparedness #USNews",
    },
    "Business": {
        "board_id": "1113796620286031543",
        "board_name": "U.S. Economy & Smart Money",
        "kicker": "U.S. ECONOMY & SMART MONEY",
        "accent": (16, 118, 84),
        "hashtags": "#USEconomy #PersonalFinance #MarketWatch",
    },
    "Earth": {
        "board_id": "1113796620286031544",
        "board_name": "Extreme Weather & Climate Watch",
        "kicker": "EXTREME WEATHER & CLIMATE",
        "accent": (24, 90, 168),
        "hashtags": "#ExtremeWeather #ClimateWatch #USWeather",
    },
}

LIVEBLOG_TITLE_RE = re.compile(
    r"\b(here['’]?s the latest|live updates?|latest updates?|what to know|watch live|"
    r"as it happened|morning briefing|evening briefing|in photos|photo gallery|daily quiz)\b",
    re.IGNORECASE,
)
LIVEBLOG_URL_RE = re.compile(r"/(live|live-updates|podcasts|video)/", re.IGNORECASE)


def http_json(url: str):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=25) as r:
        return json.loads(r.read().decode("utf-8"))


def normalize_title(title: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (title or "").lower()).strip()


def check_warmup_throttle(posted: list[dict], now_utc: datetime | None = None) -> tuple[bool, str]:
    now_utc = now_utc or datetime.now(timezone.utc)
    now_vn = now_utc.astimezone(VN_TZ)
    today_vn = now_vn.strftime("%Y-%m-%d")
    if today_vn > WARMUP_UNTIL_VN_DATE:
        return False, f"Warmup ended after {WARMUP_UNTIL_VN_DATE} VN; normal 4x/day schedule active."

    today_count = 0
    latest_dt = None
    for p in posted:
        ts = (p.get("posted_at") or "").strip()
        if not ts:
            continue
        try:
            dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        except ValueError:
            continue
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        if dt.astimezone(VN_TZ).strftime("%Y-%m-%d") == today_vn:
            today_count += 1
        if latest_dt is None or dt > latest_dt:
            latest_dt = dt

    if today_count >= WARMUP_MAX_PER_DAY:
        return True, f"Warmup cap reached ({today_count}/{WARMUP_MAX_PER_DAY} posted on {today_vn} VN; active through {WARMUP_UNTIL_VN_DATE}). Skipping."

    if latest_dt is not None:
        gap_hours = (now_utc - latest_dt.astimezone(timezone.utc)).total_seconds() / 3600.0
        if gap_hours < WARMUP_MIN_GAP_HOURS:
            return True, f"Warmup spacing active ({gap_hours:.1f}h < {WARMUP_MIN_GAP_HOURS:.0f}h since last Pin; active through {WARMUP_UNTIL_VN_DATE}). Skipping."

    return False, f"Warmup active ({today_count}/{WARMUP_MAX_PER_DAY} posted on {today_vn} VN, through {WARMUP_UNTIL_VN_DATE}); slot allowed."


def with_pinterest_utm(url: str, category: str = "", content: str = "") -> str:
    if not url:
        return SITE_BASE
    cat_slug = re.sub(r"[^a-z0-9]+", "_", (category or "").lower()).strip("_")
    campaign = f"pin_{cat_slug}" if cat_slug else "mwn_pin"
    params = {
        "utm_source": "pinterest",
        "utm_medium": "social",
        "utm_campaign": campaign,
    }
    content_slug = re.sub(r"[^a-z0-9._-]+", "_", (content or (f"board_{cat_slug}" if cat_slug else "")).lower()).strip("_")
    if content_slug:
        params["utm_content"] = content_slug
    sep = "&" if "?" in url else "?"
    return f"{url}{sep}{urllib.parse.urlencode(params)}"


def is_valid_candidate(story: dict, report: dict | None) -> bool:
    if not report:
        return False
    title = (story.get("title") or "").strip()
    url = (story.get("url") or "").strip()
    if len(title) < 25 or LIVEBLOG_TITLE_RE.search(title) or LIVEBLOG_URL_RE.search(url):
        return False
    img = (report.get("image") or story.get("image") or "").strip()
    if not img.startswith("http"):
        return False
    return True


def pick_font(candidates: list[str], size: int):
    for path in candidates:
        if os.path.exists(path):
            try:
                return ImageFont.truetype(path, size)
            except Exception:
                continue
    return ImageFont.load_default()


def load_fonts():
    serif_bold_paths = [
        "/usr/share/fonts/truetype/liberation/LiberationSerif-Bold.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSerif-Bold.ttf",
        "C:\\Windows\\Fonts\\georgiab.ttf",
        "C:\\Windows\\Fonts\\timesbd.ttf",
    ]
    sans_bold_paths = [
        "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "C:\\Windows\\Fonts\\segoeuib.ttf",
        "C:\\Windows\\Fonts\\arialbd.ttf",
    ]
    sans_reg_paths = [
        "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "C:\\Windows\\Fonts\\segoeui.ttf",
        "C:\\Windows\\Fonts\\arial.ttf",
    ]
    return {
        "serif_bold_paths": serif_bold_paths,
        "badge": pick_font(sans_bold_paths, 24),
        "kicker": pick_font(sans_bold_paths, 22),
        "dek": pick_font(sans_reg_paths, 29),
        "brand": pick_font(sans_bold_paths, 28),
        "cta": pick_font(sans_bold_paths, 23),
    }


def wrap_text(draw: ImageDraw.ImageDraw, text: str, font, max_width: int, max_lines: int) -> list[str]:
    words = (text or "").split()
    if not words:
        return []
    lines = []
    cur = words[0]
    for w in words[1:]:
        test = f"{cur} {w}"
        bbox = draw.textbbox((0, 0), test, font=font)
        if bbox[2] - bbox[0] <= max_width:
            cur = test
        else:
            lines.append(cur)
            cur = w
            if len(lines) == max_lines:
                break
    if len(lines) < max_lines and cur:
        lines.append(cur)
    if len(lines) == max_lines:
        last = lines[-1]
        while draw.textbbox((0, 0), last + "…", font=font)[2] > max_width and " " in last:
            last = last.rsplit(" ", 1)[0]
        if len(words) > sum(len(l.split()) for l in lines):
            lines[-1] = last.rstrip(".,;:!?") + "…"
    return lines


def render_pin_image(img_url: str, title: str, summary: str, cfg: dict, out_path: Path) -> bytes:
    W, H = 1000, 1500
    TOP_H = 760
    STRIPE_H = 8
    FOOTER_H = 105
    PAD_X = 64

    req = urllib.request.Request(img_url, headers={"User-Agent": UA})
    raw = urllib.request.urlopen(req, timeout=20).read()
    photo = Image.open(io.BytesIO(raw)).convert("RGB")

    # Center-crop & resize photo to 1000x760
    pw, ph = photo.size
    target_ratio = W / TOP_H
    cur_ratio = pw / ph
    if cur_ratio > target_ratio:
        new_w = int(ph * target_ratio)
        left = (pw - new_w) // 2
        photo = photo.crop((left, 0, left + new_w, ph))
    else:
        new_h = int(pw / target_ratio)
        top = (ph - new_h) // 2
        photo = photo.crop((0, top, pw, top + new_h))
    photo = photo.resize((W, TOP_H), Image.Resampling.LANCZOS)

    canvas = Image.new("RGB", (W, H), (250, 249, 246))  # #FAF9F6 warm newsprint
    canvas.paste(photo, (0, 0))

    # Subtle bottom gradient on photo for crisp edge
    overlay = Image.new("RGBA", (W, 120), (0, 0, 0, 0))
    odraw = ImageDraw.Draw(overlay)
    for y in range(120):
        alpha = int(110 * (y / 120.0))
        odraw.line([(0, y), (W, y)], fill=(15, 23, 42, alpha))
    canvas_rgba = canvas.convert("RGBA")
    canvas_rgba.paste(overlay, (0, TOP_H - 120), overlay)
    canvas = canvas_rgba.convert("RGB")

    draw = ImageDraw.Draw(canvas)
    fonts = load_fonts()
    accent = cfg["accent"]

    # Accent divider stripe
    draw.rectangle([0, TOP_H, W, TOP_H + STRIPE_H], fill=accent)

    # Kicker
    y_cursor = TOP_H + STRIPE_H + 44
    kicker_text = f"MERIDIAN WORLD NEWS  •  {cfg['kicker']}"
    draw.text((PAD_X, y_cursor), kicker_text, font=fonts["kicker"], fill=accent)
    y_cursor += 44

    # Headline (auto-fit 54 -> 42px)
    max_text_w = W - (PAD_X * 2)
    chosen_font = None
    headline_lines = []
    for sz in (54, 48, 44, 40):
        f = pick_font(fonts["serif_bold_paths"], sz)
        lines = wrap_text(draw, title, f, max_text_w, max_lines=4)
        line_h = int(sz * 1.18)
        if len(lines) * line_h <= 275 or sz == 40:
            chosen_font = f
            headline_lines = lines
            break

    line_h = int((chosen_font.size if hasattr(chosen_font, "size") else 46) * 1.18)
    for line in headline_lines:
        draw.text((PAD_X, y_cursor), line, font=chosen_font, fill=(15, 23, 42))
        y_cursor += line_h

    # Thin rule
    y_cursor += 18
    draw.line([(PAD_X, y_cursor), (W - PAD_X, y_cursor)], fill=(203, 213, 225), width=2)
    y_cursor += 24

    # Dek / summary (up to 3 lines)
    dek_lines = wrap_text(draw, summary, fonts["dek"], max_text_w, max_lines=3)
    for line in dek_lines:
        if y_cursor + 38 > H - FOOTER_H - 20:
            break
        draw.text((PAD_X, y_cursor), line, font=fonts["dek"], fill=(51, 65, 85))
        y_cursor += 40

    # Dark navy footer bar (centered domain only, clear of Pinterest UI buttons)
    fy = H - FOOTER_H
    draw.rectangle([0, fy, W, H], fill=(15, 23, 42))
    brand_text = "MWNWIRE.LIVE"
    bb = draw.textbbox((0, 0), brand_text, font=fonts["brand"])
    bw, bh = bb[2] - bb[0], bb[3] - bb[1]
    bx = (W - bw) // 2 - bb[0]
    by = fy + (FOOTER_H - bh) // 2 - bb[1]
    draw.text((bx, by), brand_text, font=fonts["brand"], fill=(255, 255, 255))

    out_path.parent.mkdir(parents=True, exist_ok=True)
    buf = io.BytesIO()
    canvas.save(buf, format="JPEG", quality=92, optimize=True)
    jpg_bytes = buf.getvalue()
    out_path.write_bytes(jpg_bytes)
    return jpg_bytes


ABBREV_RE = re.compile(
    r"\b(U\.S|U\.K|E\.U|D\.C|Dr|Mr|Mrs|Ms|St|Inc|Corp|Gov|Sen|Rep|Jan|Feb|Mar|Apr|Aug|Sept|Oct|Nov|Dec)\."
)


def extract_complete_sentences(text: str) -> list[str]:
    cleaned = re.sub(r"\s+", " ", (text or "")).strip()
    if not cleaned:
        return []
    protected = ABBREV_RE.sub(lambda m: m.group(1) + "<DOT>", cleaned)
    parts = re.split(r"(?<=[.!?])\s+(?=[A-Z\"“'\(])", protected)
    sentences = []
    for p in parts:
        s = p.replace("<DOT>", ".").strip()
        if not s:
            continue
        if s.endswith(("...", "…")):
            s = s.rstrip(".… ").rstrip(",;:") + "."
        elif not s.endswith((".", "!", "?")):
            s += "."
        sentences.append(s)
    return sentences


def build_pin_description(report: dict, story: dict, cfg: dict, max_len: int = 480) -> str:
    paragraphs = [p.strip() for p in (report.get("paragraphs") or []) if isinstance(p, str) and p.strip()]
    source_text = " ".join(paragraphs) if paragraphs else (report.get("card_summary") or story.get("summary") or "")
    sentences = extract_complete_sentences(source_text)

    suffix = f"\n\nRead the full briefing at Meridian World News (mwnwire.live).\n\n{cfg['hashtags']}"
    budget = max_len - len(suffix)

    body = ""
    if len(sentences) >= 2:
        two = f"{sentences[0]} {sentences[1]}"
        if len(two) <= budget:
            body = two
    if not body and sentences:
        if len(sentences[0]) <= budget:
            body = sentences[0]
        else:
            cut = sentences[0][: max(0, budget - 1)]
            if "," in cut and cut.rfind(",") > budget // 2:
                cut = cut[: cut.rfind(",")]
            elif ";" in cut and cut.rfind(";") > budget // 2:
                cut = cut[: cut.rfind(";")]
            elif " " in cut:
                cut = cut[: cut.rfind(" ")]
            body = cut.rstrip(".,;:!? ") + "."

    return f"{body}{suffix}".strip()


def mcp_call(comp_key: str, tool_name: str, arguments: dict) -> dict:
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
    with urllib.request.urlopen(req, timeout=60) as r:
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


def resolve_pinterest_account(comp_key: str) -> str:
    override = os.environ.get("PINTEREST_COMPOSIO_ACCOUNT", "").strip()
    if override:
        return override

    resp = mcp_call(
        comp_key,
        "COMPOSIO_MANAGE_CONNECTIONS",
        {"toolkits": [{"name": "pinterest", "action": "list"}]},
    )
    inner = unwrap_mcp_text(resp)
    accounts = (
        inner.get("data", {})
        .get("results", {})
        .get("pinterest", {})
        .get("accounts", [])
    )
    active = [a for a in accounts if isinstance(a, dict) and a.get("status") == "active"]
    if not active:
        raise RuntimeError(f"No active Pinterest connection in Composio: {json.dumps(inner)[:500]}")

    for acc in active:
        u = acc.get("user_info") or {}
        if str(u.get("id") or "") == TARGET_PINTEREST_USER_ID or (u.get("username") or "").lower() == TARGET_PINTEREST_USERNAME:
            return str(acc["id"])
    for acc in active:
        if acc.get("is_default"):
            return str(acc["id"])
    return str(active[0]["id"])


def mcp_exec(comp_key: str, tool_slug: str, arguments: dict, account: str = "") -> dict:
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
    )


def extract_pin_result(resp: dict) -> tuple[bool, dict, str]:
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
        or json.dumps(inner)
    )
    return ok, (tool_resp.get("data") or {}), str(err)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="Render sample Pin without publishing")
    ap.add_argument("--category", default="", help="Optional category filter: Readiness, Business, or Earth")
    ap.add_argument("--jitter-max-sec", type=int, default=0, help="Optional random delay before posting")
    ap.add_argument("--out-image", default="tmp/sample_pin.jpg", help="Path to save rendered Pin JPEG")
    args = ap.parse_args()

    if PINTEREST_PAUSED and not args.dry_run:
        print("[PINTEREST] Publishing is temporarily paused pending Pinterest domain unblock for mwnwire.live. Exiting cleanly.")
        return

    posted_path = Path("data/pinterest_posted.json")
    posted = json.loads(posted_path.read_text(encoding="utf-8-sig")) if posted_path.exists() else []

    should_skip, warmup_msg = check_warmup_throttle(posted)
    print(f"[PINTEREST] {warmup_msg}")
    if should_skip:
        if not args.dry_run:
            return
        print("[PINTEREST] Dry-run continuing past warmup skip to preview candidate.")

    if args.jitter_max_sec > 0 and not args.dry_run:
        wait_s = random.randint(0, args.jitter_max_sec)
        print(f"[PINTEREST] Jitter sleep {wait_s}s...")
        time.sleep(wait_s)

    news = http_json(f"{SITE_BASE}/data/news.json")
    reports = http_json(f"{SITE_BASE}/data/articles.json")
    slugs = http_json(f"{SITE_BASE}/data/slugs.json")

    posted_urls = {p.get("story_url") for p in posted if p.get("story_url")}
    posted_titles = {normalize_title(p.get("title", "")) for p in posted if p.get("title")}

    # Load GA4/channel optimization weights (closed loop)
    weights_path = Path("data/topic_weights.json")
    topic_weights = {}
    if weights_path.exists():
        try:
            topic_weights = json.loads(weights_path.read_text(encoding="utf-8-sig"))
        except Exception:
            topic_weights = {}
    cat_weights = topic_weights.get("category_weights") or {}

    # Determine category priority (balance least-recently-posted with GA4 category weight)
    last_cat_time = {cat: "" for cat in BOARD_MAP}
    for p in posted:
        c = p.get("category")
        if c in last_cat_time:
            last_cat_time[c] = p.get("posted_at", "")
    # Sort primarily by staleness, breaking ties / boosting by GA4 category_weight
    cat_order = sorted(
        BOARD_MAP.keys(),
        key=lambda c: (last_cat_time[c][:13], -float(cat_weights.get(c, 1.0))),
    )
    if args.category and args.category in BOARD_MAP:
        cat_order = [args.category]

    # Evergreen rotation: every 4th Pin (when not explicitly filtering Business), promote an Evergreen Guide or State Alert page
    chosen = None
    evergreen_assets = topic_weights.get("evergreen_rotation") or []
    recent_evergreen_urls = set()
    cutoff_14d = datetime.now(timezone.utc) - timedelta(days=14)
    for p in posted:
        ts_raw = (p.get("posted_at") or "").strip()
        try:
            ts_dt = datetime.fromisoformat(ts_raw.replace("Z", "+00:00"))
            if ts_dt.tzinfo is None:
                ts_dt = ts_dt.replace(tzinfo=timezone.utc)
            if ts_dt >= cutoff_14d and p.get("story_url"):
                recent_evergreen_urls.add(p["story_url"])
        except Exception:
            pass

    should_try_evergreen = (
        bool(evergreen_assets)
        and (len(posted) % 4 == 3)
        and (not args.category or args.category in ("Readiness", "Earth"))
    )
    if should_try_evergreen:
        for asset in evergreen_assets:
            acat = asset.get("category", "Readiness")
            if args.category and acat != args.category:
                continue
            if acat not in BOARD_MAP:
                continue
            full_url = f"{SITE_BASE}{asset.get('path', '/alerts.html')}"
            if full_url in recent_evergreen_urls:
                continue
            fake_story = {
                "url": full_url,
                "title": asset["title"],
                "summary": asset["summary"],
                "image": asset["image"],
                "category": acat,
                "is_evergreen": True,
                "evergreen_id": asset.get("id", "evergreen"),
            }
            fake_report = {
                "card_summary": asset["summary"],
                "paragraphs": [asset["summary"]],
                "image": asset["image"],
            }
            chosen = (fake_story, fake_report, acat)
            print(f"[PINTEREST] Closed-loop evergreen rotation selected: {asset.get('id')} -> {full_url}")
            break

    if not chosen:
        for target_cat in cat_order:
            for story in news.get("articles", []):
                if story.get("category") != target_cat:
                    continue
                url = story.get("url", "")
                if url in posted_urls or normalize_title(story.get("title", "")) in posted_titles:
                    continue
                if url not in slugs:
                    continue
                report = reports.get(url)
                if is_valid_candidate(story, report):
                    chosen = (story, report, target_cat)
                    break
            if chosen:
                break

    if not chosen:
        print("[PINTEREST] No eligible new articles found in Readiness/Business/Earth.")
        return

    story, report, cat = chosen
    cfg = BOARD_MAP[cat]
    title = (story.get("title") or "").strip()
    summary = (report.get("card_summary") or story.get("summary") or (report.get("paragraphs") or [""])[0]).strip()
    img_url = (report.get("image") or story.get("image") or "").strip()
    if story.get("is_evergreen"):
        dest_url = with_pinterest_utm(story["url"], category=cat, content=story.get("evergreen_id", "evergreen"))
    else:
        dest_url = with_pinterest_utm(f"{SITE_BASE}/{slugs[story['url']]}", category=cat, content=f"board_{cat.lower()}")

    out_path = Path(args.out_image)
    jpg_bytes = render_pin_image(img_url, title, summary, cfg, out_path)
    pin_desc = build_pin_description(report, story, cfg, max_len=480)
    print(f"[PINTEREST] Rendered {out_path} ({len(jpg_bytes)} bytes, 1000x1500px)")
    print(f"[PINTEREST] Category: {cat} -> Board: {cfg['board_name']} ({cfg['board_id']})")
    print(f"[PINTEREST] Title: {title[:100]}")
    print(f"[PINTEREST] Link: {dest_url}")
    print(f"[PINTEREST] Description ({len(pin_desc)} chars):\n{pin_desc}")

    if args.dry_run:
        print("[PINTEREST] Dry-run complete. Skipping Composio API publish.")
        return

    comp_key = (os.environ.get("PINTEREST_COMPOSIO_API_KEY") or os.environ.get("COMPOSIO_API_KEY") or "").strip()
    if not comp_key:
        raise RuntimeError("COMPOSIO_API_KEY is missing")

    account_id = resolve_pinterest_account(comp_key)
    print(f"[PINTEREST] Composio account: {account_id}")

    b64_data = base64.b64encode(jpg_bytes).decode("ascii")
    resp = mcp_exec(
        comp_key,
        "PINTEREST_CREATE_PIN",
        {
            "board_id": cfg["board_id"],
            "title": title[:100],
            "description": pin_desc,
            "alt_text": f"{title} — Meridian World News"[:500],
            "link": dest_url[:2048],
            "media_source": {
                "source_type": "image_base64",
                "content_type": "image/jpeg",
                "data": b64_data,
            },
        },
        account=account_id,
    )
    ok, pin_data, err = extract_pin_result(resp)
    if not ok:
        raise RuntimeError(f"PINTEREST_CREATE_PIN failed: {err[:1500]}")

    pin_id = str(pin_data.get("id") or "")
    pin_url = f"https://www.pinterest.com/pin/{pin_id}/" if pin_id else ""
    print(f"[PINTEREST] Pin ID: {pin_id}")
    print(f"[PINTEREST] Pin URL: {pin_url}")

    posted.append({
        "pin_id": pin_id,
        "pin_url": pin_url,
        "composio_account": account_id,
        "story_url": story["url"],
        "article_url": dest_url,
        "title": title,
        "category": cat,
        "board_id": cfg["board_id"],
        "board_name": cfg["board_name"],
        "posted_at": datetime.now(timezone.utc).isoformat(),
    })
    try:
        from cleanup_storage import prune_timestamped_records
        posted = prune_timestamped_records(posted, ts_keys=("posted_at",), retention_days=90, max_items=1000)
    except Exception:
        posted = posted[-1000:]
    posted_path.parent.mkdir(parents=True, exist_ok=True)
    posted_path.write_text(json.dumps(posted, indent=2, ensure_ascii=False), encoding="utf-8")
    try:
        out_path.unlink(missing_ok=True)
    except Exception:
        pass
    print("[PINTEREST] Published Pin and updated data/pinterest_posted.json.")


if __name__ == "__main__":
    main()
