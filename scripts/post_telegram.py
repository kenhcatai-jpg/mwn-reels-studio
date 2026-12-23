#!/usr/bin/env python3
"""
Automated Telegram Channel (@mwnwire) Publisher for MWN.
- Reads latest articles from https://mwnwire.live/data/news.json.
- Resolves real /articles/*.html URLs via slugs.json and verifies them against sitemap.xml (never posts 404 /readiness/...).
- Prioritizes Readiness, severe weather, power grid, energy, and breaking U.S. news.
- Deduplicates via data/tg_posted.json; posts 1 newest article per run, max 6 posts/UTC day.
- Formats in crisp U.S. newsroom HTML (parse_mode="HTML") and wraps execution in try/except so workflows never break.
"""
from __future__ import annotations

import argparse
import html
import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

SITE_BASE = "https://mwnwire.live"
DEFAULT_CHAT_ID = "@mwnwire"
MAX_POSTS_PER_DAY = 6
POSTED_PATH = Path("data/tg_posted.json")
UA = "Mozilla/5.0 (compatible; Google-Agent; +https://developers.google.com/crawling/docs/crawlers-fetchers/google-agent)"

ALERT_RE = re.compile(
    r"\b(severe weather|power grid|grid|blackout|outage|outages|storm|hurricane|tornado|"
    r"wildfire|blizzard|freeze|heatwave|ercot|nws|fema|utility|utilities|electricity|"
    r"energy|fuel|oil|gas|emergency|preparedness|readiness|flood|evacuation)\b",
    re.IGNORECASE,
)


def http_get_text(url: str, timeout: int = 25) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8")


def http_get_json(url: str, timeout: int = 25) -> dict:
    return json.loads(http_get_text(url, timeout=timeout))


def post_telegram_message(token: str, chat_id: str, text: str, timeout: int = 25) -> dict:
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    payload = {
        "chat_id": chat_id,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": False,
    }
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        method="POST",
        headers={"Content-Type": "application/json", "User-Agent": UA},
    )
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def load_posted(path: Path) -> list[dict]:
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except Exception:
        return []


def count_today_posts(posted: list[dict]) -> int:
    today = datetime.now(timezone.utc).date()
    count = 0
    for item in posted:
        raw_ts = (item.get("posted_at") or "").strip()
        if not raw_ts:
            continue
        try:
            dt = datetime.fromisoformat(raw_ts.replace("Z", "+00:00"))
            if dt.astimezone(timezone.utc).date() == today:
                count += 1
        except Exception:
            continue
    return count


def http_url_ok(url: str, timeout: int = 12) -> bool:
    for method in ("HEAD", "GET"):
        req = urllib.request.Request(url, method=method, headers={"User-Agent": UA})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return 200 <= int(getattr(r, "status", 200) or 200) < 400
        except urllib.error.HTTPError as e:
            if method == "HEAD" and e.code == 405:
                continue
            return False
        except Exception:
            return False
    return False


def resolve_article_url(
    story: dict,
    slugs: dict,
    sitemap_articles: set[str],
    live_articles: set[str] | None = None,
    *,
    verify_live=None,
) -> str:
    raw_url = (story.get("url") or "").strip()
    slug = (slugs.get(raw_url) or "").strip().lstrip("/")
    candidate = f"{SITE_BASE}/{slug}" if slug else ""

    valid_pool = set(sitemap_articles) | set(live_articles or ())
    if candidate not in valid_pool:
        title_slug = re.sub(r"[^a-z0-9]+", "-", (story.get("title") or "").lower()).strip("-")
        if len(title_slug) >= 16:
            prefix = f"{SITE_BASE}/articles/{title_slug[:36]}"
            matches = sorted(u for u in valid_pool if u.startswith(prefix))
            if matches:
                candidate = matches[0]

    if (
        candidate in valid_pool
        and candidate.startswith(f"{SITE_BASE}/articles/")
        and candidate.endswith(".html")
        and "/readiness/" not in candidate
    ):
        if candidate in sitemap_articles:
            return candidate
        checker = verify_live or http_url_ok
        if checker(candidate):
            return candidate
    return ""


def build_summary(story: dict, report: dict) -> str:
    paras = [p.strip() for p in (report.get("paragraphs") or []) if p and p.strip()]
    raw_text = " ".join(paras[:2]) if paras else (story.get("summary") or story.get("card_summary") or "").strip()
    raw_text = re.sub(r"\s+", " ", raw_text).strip()
    if not raw_text:
        return ""

    sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+", raw_text) if s.strip()]
    chosen = ""
    for sent in sentences[:2]:
        cand = f"{chosen} {sent}".strip() if chosen else sent
        if len(cand) <= 280:
            chosen = cand
        else:
            break
    if not chosen:
        chosen = raw_text[:277].rsplit(" ", 1)[0].rstrip(",;:- ") + "..."
    return chosen


def priority_tier(story: dict) -> int:
    cat = (story.get("category") or "").strip()
    text = f"{story.get('title', '')} {story.get('summary', '')}"
    if cat == "Readiness" or ALERT_RE.search(text):
        return 3
    if cat in ("Earth", "US & Canada"):
        return 2
    return 1


def with_telegram_utm(url: str, campaign: str, content: str) -> str:
    parts = urllib.parse.urlsplit(url)
    q = dict(urllib.parse.parse_qsl(parts.query, keep_blank_values=True))
    q["utm_source"] = "telegram"
    q["utm_medium"] = "channel"
    q["utm_campaign"] = campaign
    q["utm_content"] = content
    return urllib.parse.urlunsplit((parts.scheme, parts.netloc, parts.path, urllib.parse.urlencode(q), parts.fragment))


def format_message(story: dict, article_url: str, summary: str) -> tuple[str, str]:
    cat = (story.get("category") or "").strip()
    is_alert = cat in ("Readiness", "Earth") or bool(ALERT_RE.search(f"{story.get('title', '')} {summary}"))
    tag_label = "⚡ MWN ALERT" if is_alert else "📰 MWN BRIEFING"
    tag_html = "⚡ <b>MWN ALERT</b>" if is_alert else "📰 <b>MWN BRIEFING</b>"

    title_html = html.escape((story.get("title") or "").strip(), quote=False)
    summary_html = html.escape(summary, quote=False)
    slug = Path(urllib.parse.urlsplit(article_url).path).stem[:60] or "article"
    tracked_article_url = with_telegram_utm(article_url, "tg_alert" if is_alert else "tg_briefing", slug)
    tracked_alerts_url = with_telegram_utm(f"{SITE_BASE}/alerts.html", "tg_alerts_cta", "footer")

    parts = [tag_html, f"<b>{title_html}</b>"]
    if summary_html:
        parts.append(summary_html)
    parts.append(f'🔗 Full report: <a href="{html.escape(tracked_article_url, quote=True)}">{html.escape(article_url, quote=False)}</a>')
    parts.append(f'📡 Live 50-state NWS alerts &amp; 72-hour blackout tool: <a href="{html.escape(tracked_alerts_url, quote=True)}">https://mwnwire.live/alerts.html</a>')
    return "\n\n".join(parts), tag_label


def run(dry_run: bool = False) -> None:
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", DEFAULT_CHAT_ID).strip() or DEFAULT_CHAT_ID

    if not token and not dry_run:
        print("[TG WARN] TELEGRAM_BOT_TOKEN missing; skipping.")
        return

    posted = load_posted(POSTED_PATH)
    today_count = count_today_posts(posted)
    if today_count >= MAX_POSTS_PER_DAY:
        print(f"[TG] Daily limit reached ({today_count}/{MAX_POSTS_PER_DAY}); skipping.")
        return

    news = http_get_json(f"{SITE_BASE}/data/news.json")
    slugs = http_get_json(f"{SITE_BASE}/data/slugs.json")
    sitemap_xml = http_get_text(f"{SITE_BASE}/sitemap.xml")
    sitemap_articles = {
        u.strip()
        for u in re.findall(r"<loc>([^<]+)</loc>", sitemap_xml)
        if re.match(r"^https://mwnwire\.live/articles/[^/\s]+\.html$", u.strip())
    }

    try:
        reports = http_get_json(f"{SITE_BASE}/data/articles.json")
    except Exception:
        reports = {}

    live_articles: set[str] = set()
    if isinstance(slugs, dict):
        for raw_u, rel in slugs.items():
            if not isinstance(rel, str):
                continue
            norm_rel = rel.strip().lstrip("/")
            if not (norm_rel.startswith("articles/") and norm_rel.endswith(".html")):
                continue
            rep_obj = reports.get(raw_u) if isinstance(reports, dict) else None
            if isinstance(rep_obj, dict) and rep_obj.get("noindex"):
                continue
            live_articles.add(f"{SITE_BASE}/{norm_rel}")

    seen_story_urls = {(p.get("story_url") or "").strip() for p in posted}
    seen_article_urls = {(p.get("article_url") or "").strip() for p in posted}
    seen_titles = {(p.get("title") or "").strip().lower() for p in posted[-50:]}

    candidates = []
    for story in news.get("articles", []):
        raw_url = (story.get("url") or "").strip()
        title_norm = (story.get("title") or "").strip().lower()
        if not raw_url or not title_norm:
            continue
        if raw_url in seen_story_urls or title_norm in seen_titles:
            continue

        article_url = resolve_article_url(story, slugs, sitemap_articles, live_articles=live_articles)
        if not article_url or article_url in seen_article_urls:
            continue

        tier = priority_tier(story)
        pub_at = (story.get("published_at") or "").strip()
        candidates.append((tier, pub_at, story, article_url))

    if not candidates:
        print("[TG] No eligible new articles matching sitemap.xml.")
        return

    candidates.sort(key=lambda x: (x[0], x[1]), reverse=True)
    tier, _, story, article_url = candidates[0]
    report = reports.get(story.get("url", ""), {}) if isinstance(reports, dict) else {}
    summary = build_summary(story, report)
    msg_html, tag_label = format_message(story, article_url, summary)

    if dry_run:
        print(f"[TG DRY-RUN] tier={tier} | {article_url}")
        print(msg_html)
        return

    res = post_telegram_message(token, chat_id, msg_html)
    if not res.get("ok"):
        raise RuntimeError(f"Telegram API error: {res}")

    message_id = res["result"]["message_id"]
    telegram_url = f"https://t.me/mwnwire/{message_id}"
    print(f"[TG PUBLISHED] {telegram_url} | {article_url} | {story['title']}")

    posted.append({
        "message_id": message_id,
        "telegram_url": telegram_url,
        "story_url": story["url"],
        "article_url": article_url,
        "title": story["title"],
        "category": story.get("category", ""),
        "tag": tag_label,
        "posted_at": datetime.now(timezone.utc).isoformat(),
    })
    posted = posted[-1000:]
    POSTED_PATH.parent.mkdir(parents=True, exist_ok=True)
    POSTED_PATH.write_text(json.dumps(posted, indent=2, ensure_ascii=False), encoding="utf-8")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    try:
        run(dry_run=args.dry_run)
    except Exception as e:
        print(f"[TG WARN] {e}")


if __name__ == "__main__":
    main()
