#!/usr/bin/env python3
"""Local Windows Playwright/CDP publisher for Folded World episodes on X (@MWNWire).

Uses a dedicated Chrome user-data directory (~/.mwn_x_chrome_profile) and optional
dedicated CDP port (9223) so Chrome never prompts "Allow remote debugging?" on
subsequent runs. All profile, state, cache, and log files stay outside the Git repo.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import random
import re
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

try:
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover
    ZoneInfo = None  # type: ignore[assignment]

try:
    from playwright.sync_api import sync_playwright
except ImportError:  # Ubuntu CI / headless test environments without Playwright
    sync_playwright = None  # type: ignore[assignment]

DEFAULT_PROFILE_DIR = Path.home() / ".mwn_x_chrome_profile"
DEFAULT_STATE_FILE = Path.home() / ".mwn_x_state.json"
DEFAULT_LOG_DIR = Path.home() / ".mwn_x_logs"
DEFAULT_LOCK_FILE = Path.home() / ".mwn_x_run.lock"
DEFAULT_CACHE_DIR = Path.home() / ".mwn_x_media_cache"
DEFAULT_REPO_DIR = Path(__file__).resolve().parent.parent
DEFAULT_CDP_PORT = 9223
DEFAULT_HANDLE = "MWNWire"
LOCK_STALE_SECONDS = 15 * 60

X_HOME_URL = "https://x.com/home"
RAW_FW_EPISODE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}_FW_")
URL_RE = re.compile(r"https?://[^\s]+", re.IGNORECASE)
MWNWIRE_DOMAIN_RE = re.compile(r"\b(?:www\.)?mwnwire\.live(?:/[^\s)]*)?", re.IGNORECASE)
HASHTAG_RE = re.compile(r"(?:^|\s)#[A-Za-z0-9_]+")
ROBOTIC_PREFIX_RE = re.compile(
    r"^(?:[\u26a0\ufe0f\s]*(?:ALERT|BREAKING|NEWS FLASH|LIVE ALERT)\s*:\s*|"
    r"(?:Here's why|Here is why|Let's break down|Let us break down)\s*:\s*)",
    re.IGNORECASE,
)
ENGAGEMENT_BAIT_RE = re.compile(
    r"(?:^|\b)(?:should\s+|what do you think|would you\s+|do you think|"
    r"agree or disagree|which side|your thoughts)\b",
    re.IGNORECASE,
)


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class Logger:
    """Tee logger writing to stdout and a timestamped log file."""

    def __init__(self, log_file: Path | None = None) -> None:
        self.log_file = log_file
        if self.log_file is not None:
            self.log_file.parent.mkdir(parents=True, exist_ok=True)

    def log(self, msg: str) -> None:
        ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        line = f"[{ts}] {msg}"
        print(line, flush=True)
        if self.log_file is not None:
            with self.log_file.open("a", encoding="utf-8") as f:
                f.write(line + "\n")


def append_scheduler_line(log_dir: Path, msg: str) -> None:
    """Append a concise status line to scheduler.log."""
    log_dir.mkdir(parents=True, exist_ok=True)
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with (log_dir / "scheduler.log").open("a", encoding="utf-8") as f:
        f.write(f"[{ts}] {msg}\n")


def _parse_iso_utc(raw_val: Any) -> datetime | None:
    raw = str(raw_val or "").strip()
    if not raw:
        return None
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def get_us_eastern_now(now_utc: datetime | None = None) -> datetime:
    """Return current time in US Eastern (America/New_York, auto EST/EDT)."""
    base = now_utc.astimezone(timezone.utc) if now_utc else datetime.now(timezone.utc)
    if ZoneInfo is not None:
        try:
            return base.astimezone(ZoneInfo("America/New_York"))
        except Exception:
            pass
    return base.astimezone(timezone(timedelta(hours=-5)))


def is_within_us_window(window_spec: str, now_utc: datetime | None = None) -> tuple[bool, str]:
    """Check whether current US Eastern time falls inside 'HH:MM-HH:MM'."""
    spec = str(window_spec or "").strip()
    if not spec:
        return True, ""
    m = re.match(r"^(\d{1,2}):(\d{2})-(\d{1,2}):(\d{2})$", spec)
    if not m:
        raise ValueError(f"Invalid --us-hours format '{spec}' (expected HH:MM-HH:MM)")
    sh, sm, eh, em = (int(m.group(1)), int(m.group(2)), int(m.group(3)), int(m.group(4)))
    start_min = sh * 60 + sm
    end_min = eh * 60 + em
    et_now = get_us_eastern_now(now_utc)
    cur_min = et_now.hour * 60 + et_now.minute
    if start_min <= end_min:
        allowed = start_min <= cur_min <= end_min
    else:
        allowed = cur_min >= start_min or cur_min <= end_min
    return allowed, et_now.strftime("%Y-%m-%d %H:%M %Z")


def evaluate_x_pacing(
    state: dict[str, Any],
    daily_cap: int = 0,
    min_gap_hours: float = 0.0,
    now_utc: datetime | None = None,
) -> tuple[bool, str]:
    """Enforce rolling 24h cap and minimum gap between X posts."""
    now = now_utc.astimezone(timezone.utc) if now_utc else datetime.now(timezone.utc)
    posted_map = state.get("posted") or {}
    recent_ts: list[datetime] = []
    for rec in posted_map.values():
        if not isinstance(rec, dict):
            continue
        ts = _parse_iso_utc(rec.get("posted_at"))
        if ts is not None and ts <= now + timedelta(minutes=5):
            recent_ts.append(ts)

    if daily_cap > 0:
        cutoff_24h = now - timedelta(hours=24)
        count_24h = sum(1 for ts in recent_ts if ts >= cutoff_24h)
        if count_24h >= daily_cap:
            return False, f"daily_cap_{daily_cap}_reached ({count_24h}/24h)"

    if min_gap_hours > 0 and recent_ts:
        latest = max(recent_ts)
        elapsed_h = (now - latest).total_seconds() / 3600.0
        if elapsed_h < min_gap_hours:
            return False, f"min_gap_{min_gap_hours}h_active ({elapsed_h * 60:.0f}m ago)"

    return True, "ok"


def acquire_run_lock(lock_file: Path, stale_seconds: int = LOCK_STALE_SECONDS) -> bool:
    """Create a single-instance lock file; return False if another active run holds it."""
    lock_file.parent.mkdir(parents=True, exist_ok=True)
    if lock_file.exists():
        try:
            age = time.time() - lock_file.stat().st_mtime
            if age < stale_seconds:
                return False
            lock_file.unlink(missing_ok=True)
        except Exception:
            return False
    try:
        fd = os.open(str(lock_file), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(f"pid={os.getpid()} started={utc_now_iso()}\n")
        return True
    except FileExistsError:
        return False


def release_run_lock(lock_file: Path) -> None:
    try:
        lock_file.unlink(missing_ok=True)
    except Exception:
        pass


def _split_sentences(text: str) -> list[str]:
    # Avoid splitting inside abbreviations like U.S., D.C., U.K., etc.
    parts = re.split(r"(?<!\b[A-Z]\.[A-Z])(?<!\b[A-Z])(?<=[.!?])\s+(?=[A-Z0-9\"'])", text.strip())
    return [p.strip() for p in parts if p.strip()]


def _clip_to_limit(text: str, max_chars: int) -> str:
    if len(text) <= max_chars:
        return text
    sentences = _split_sentences(text)
    if len(sentences) > 1:
        acc: list[str] = []
        for s in sentences:
            cand = " ".join(acc + [s]) if len(acc) == 0 else f"{acc[0]}\n\n{' '.join(acc[1:] + [s])}"
            if len(cand) <= max_chars:
                acc.append(s)
            else:
                break
        if acc:
            return acc[0] if len(acc) == 1 else f"{acc[0]}\n\n{' '.join(acc[1:])}"
    clipped = text[: max_chars - 1].rsplit(" ", 1)[0].rstrip(" ,;:-")
    return f"{clipped}." if clipped and not clipped.endswith((".", "!", "?")) else text[:max_chars].strip()


def clean_x_copy(raw_text: str, max_chars: int = 275) -> str:
    """Normalize caption text into natural, non-AI X prose (no hashtags, URLs, or em-dashes)."""
    text = str(raw_text or "").strip()
    if not text:
        return ""

    text = ROBOTIC_PREFIX_RE.sub("", text).strip()
    text = URL_RE.sub("", text)
    text = MWNWIRE_DOMAIN_RE.sub("", text)
    text = HASHTAG_RE.sub("", text)
    text = text.replace("\u2014", ", ").replace("\u2013", ", ")
    text = re.sub(r"\s+,", ",", text)
    text = re.sub(r",\s*,+", ",", text)
    text = re.sub(r"[ \t]{2,}", " ", text)
    text = re.sub(r"\s+\n", "\n", text).strip()

    sentences = _split_sentences(text)
    kept: list[str] = []
    for idx, sent in enumerate(sentences):
        is_trailing_q = sent.endswith("?") and (idx == len(sentences) - 1 or ENGAGEMENT_BAIT_RE.search(sent))
        if is_trailing_q:
            continue
        kept.append(sent)

    if not kept and sentences:
        kept = [s for s in sentences if not s.endswith("?")] or sentences[:1]

    kept = kept[:3]
    if len(kept) >= 2:
        out = f"{kept[0]}\n\n{' '.join(kept[1:])}"
    elif kept:
        out = kept[0]
    else:
        out = text

    out = re.sub(r"\n{3,}", "\n\n", out).strip()
    return _clip_to_limit(out, max_chars)


def build_x_copy(episode: dict[str, Any], custom_text: str = "") -> str:
    """Build or validate final X post copy for a Folded World episode."""
    custom = str(custom_text or "").strip()
    if custom:
        normalized = re.sub(r"\r\n?", "\n", custom).strip()
        if len(normalized) > 280:
            raise ValueError(f"Custom X text exceeds 280 chars ({len(normalized)})")
        return normalized

    ep_name = str(episode.get("episode") or "").strip()
    raw_source = str(
        episode.get("fb_caption")
        or episode.get("fb_title")
        or episode.get("yt_title")
        or ""
    ).strip()
    raw_source = re.sub(r"(?:\s*#shorts\b)+\s*$", "", raw_source, flags=re.IGNORECASE).strip()

    if not raw_source:
        raise ValueError(f"Episode '{ep_name}' has no caption or title for X post")
    if RAW_FW_EPISODE_RE.match(raw_source):
        raise ValueError(f"Episode '{ep_name}' has raw filename title '{raw_source}'; human copy required")

    cleaned = clean_x_copy(raw_source, max_chars=275)
    if len(cleaned) < 20:
        raise ValueError(f"Cleaned X copy too short ({len(cleaned)} chars) for episode '{ep_name}'")
    return cleaned


def build_x_reply_text(article_url: str) -> str:
    """Build self-reply text with clean X UTM tracking parameters."""
    raw = str(article_url or "").strip()
    if not raw.startswith(("http://", "https://")):
        return ""
    parsed = urllib.parse.urlsplit(raw)
    query_pairs = [
        (k, v)
        for k, v in urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
        if not k.lower().startswith("utm_")
    ]
    query_pairs.extend([
        ("utm_source", "x"),
        ("utm_medium", "social"),
        ("utm_campaign", "folded_world"),
    ])
    new_query = urllib.parse.urlencode(query_pairs)
    clean_url = urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, parsed.path, new_query, parsed.fragment))
    return f"Full story: {clean_url}"


def load_episodes_data(repo_dir: Path, no_fetch: bool, logger: Logger) -> list[dict[str, Any]]:
    """Load data/folded_world_episodes.json (preferring origin/main unless --no-fetch)."""
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    no_window_kwargs: dict[str, Any] = (
        {"creationflags": subprocess.CREATE_NO_WINDOW}
        if os.name == "nt" and hasattr(subprocess, "CREATE_NO_WINDOW")
        else {}
    )

    if not no_fetch:
        try:
            res = subprocess.run(
                ["git", "-C", str(repo_dir), "-c", "credential.helper=", "fetch", "origin", "main"],
                env=env,
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
                **no_window_kwargs,
            )
            if res.returncode == 0:
                show_res = subprocess.run(
                    ["git", "-C", str(repo_dir), "show", "origin/main:data/folded_world_episodes.json"],
                    env=env,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    timeout=15,
                    check=False,
                    **no_window_kwargs,
                )
                if show_res.returncode == 0 and show_res.stdout.strip():
                    loaded = json.loads(show_res.stdout)
                    if isinstance(loaded, list):
                        logger.log("[DATA] Loaded data/folded_world_episodes.json from origin/main.")
                        return [x for x in loaded if isinstance(x, dict)]
        except Exception as exc:
            logger.log(f"[WARN] git fetch/show failed ({exc}); falling back to local file.")

    local_path = repo_dir / "data" / "folded_world_episodes.json"
    logger.log(f"[DATA] Loaded local {local_path}")
    loaded = json.loads(local_path.read_text(encoding="utf-8"))
    return [x for x in loaded if isinstance(x, dict)] if isinstance(loaded, list) else []


def load_state(state_file: Path) -> dict[str, Any]:
    if not state_file.exists():
        return {"updated_at": None, "posted": {}}
    try:
        data = json.loads(state_file.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("posted"), dict):
            return data
    except Exception:
        pass
    return {"updated_at": None, "posted": {}}


def save_state(state_file: Path, state: dict[str, Any]) -> None:
    state_file.parent.mkdir(parents=True, exist_ok=True)
    state["updated_at"] = utc_now_iso()
    state_file.write_text(json.dumps(state, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def select_pending_episodes(
    episodes: list[dict[str, Any]],
    state: dict[str, Any],
    episode_filter: str = "",
    latest_only: bool = True,
    max_posts: int = 1,
    force: bool = False,
    only_fb_published: bool = False,
    max_age_hours: float = 0.0,
    min_delay_after_fb_min: float = 0.0,
    now_utc: datetime | None = None,
) -> list[dict[str, Any]]:
    """Select Folded World episodes eligible for X posting."""
    posted_map = state.get("posted") or {}
    target_filter = str(episode_filter or "").strip()
    now = now_utc.astimezone(timezone.utc) if now_utc else datetime.now(timezone.utc)
    baseline_dt = _parse_iso_utc(state.get("baseline_cutoff_utc")) if not force and not target_filter else None
    candidates: list[dict[str, Any]] = []

    ordered = list(reversed(episodes)) if latest_only else list(episodes)
    for ep in ordered:
        if not isinstance(ep, dict):
            continue
        ep_name = str(ep.get("episode") or "").strip()
        video_url = str(ep.get("fb_video_url") or "").strip()
        if not ep_name or not video_url:
            continue
        if target_filter and ep_name != target_filter:
            continue
        if not force and ep_name in posted_map:
            continue
        if only_fb_published and not ep.get("fb_published"):
            continue

        ep_ts = _parse_iso_utc(ep.get("fb_published_at") or ep.get("published_at"))
        if baseline_dt is not None and (ep_ts is None or ep_ts <= baseline_dt):
            continue
        if max_age_hours > 0:
            if ep_ts is None or (now - ep_ts).total_seconds() > max_age_hours * 3600.0:
                continue
        if min_delay_after_fb_min > 0:
            if ep_ts is None or (now - ep_ts).total_seconds() < min_delay_after_fb_min * 60.0:
                continue

        candidates.append(ep)
        if len(candidates) >= max(1, int(max_posts)):
            break

    return candidates


def find_chrome_executable() -> Path | None:
    candidates = [
        Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe"),
        Path(r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe"),
        Path(os.environ.get("LOCALAPPDATA", "")) / "Google/Chrome/Application/chrome.exe",
    ]
    for path in candidates:
        if path and path.is_file():
            return path
    return None


def resolve_cdp_ws_url(cdp_port: int = DEFAULT_CDP_PORT, use_default_chrome: bool = False) -> str | None:
    """Resolve Chrome WebSocket debugger URL without prompting on dedicated profiles."""
    if use_default_chrome:
        port_file = Path(os.environ.get("LOCALAPPDATA", "")) / "Google/Chrome/User Data/DevToolsActivePort"
        if not port_file.is_file():
            return None
        lines = port_file.read_text(encoding="utf-8").strip().splitlines()
        if len(lines) >= 2:
            return f"ws://127.0.0.1:{lines[0].strip()}{lines[1].strip()}"
        return None

    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{int(cdp_port)}/json/version", timeout=2) as resp:
            info = json.loads(resp.read().decode("utf-8"))
            ws = str(info.get("webSocketDebuggerUrl") or "").strip()
            return ws or None
    except Exception:
        return None


def launch_dedicated_chrome(
    profile_dir: Path,
    cdp_port: int,
    start_url: str,
    wait_close: bool,
    logger: Logger,
) -> int:
    """Launch Chrome with a dedicated --user-data-dir and CDP port (zero approval prompts)."""
    profile_dir.mkdir(parents=True, exist_ok=True)
    chrome_exe = find_chrome_executable()
    if chrome_exe is None:
        logger.log("[ERROR] Google Chrome executable not found on this machine.")
        return 1

    cmd = [
        str(chrome_exe),
        f"--user-data-dir={profile_dir}",
        f"--remote-debugging-port={int(cdp_port)}",
        "--no-first-run",
        "--no-default-browser-check",
        "--new-window",
        start_url,
    ]
    logger.log(f"[CHROME] Launching dedicated Chrome profile={profile_dir} port={cdp_port}")
    proc = subprocess.Popen(cmd)
    if wait_close:
        logger.log("[CHROME] Sign in to @MWNWire in the opened Chrome window, then close it to save session.")
        try:
            proc.wait()
        except KeyboardInterrupt:
            proc.terminate()
    else:
        deadline = time.time() + 15
        while time.time() < deadline:
            if resolve_cdp_ws_url(cdp_port=cdp_port, use_default_chrome=False):
                logger.log(f"[CHROME] Dedicated CDP ready at http://127.0.0.1:{cdp_port}")
                return 0
            time.sleep(0.5)
        logger.log(f"[WARN] Chrome started, but http://127.0.0.1:{cdp_port}/json/version did not respond in 15s.")
    return 0


def verify_url_http_200(url: str) -> None:
    req_head = urllib.request.Request(url, method="HEAD", headers={"User-Agent": "Mozilla/5.0"})
    try:
        with urllib.request.urlopen(req_head, timeout=15) as resp:
            status = resp.status
    except Exception:
        req_get = urllib.request.Request(url, method="GET", headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req_get, timeout=15) as resp:
            status = resp.status
    if status != 200:
        raise RuntimeError(f"Article URL returned HTTP {status}: {url}")


def download_and_verify_video(
    video_url: str,
    expected_bytes: int,
    expected_sha256: str,
    cache_dir: Path,
    ep_name: str,
    logger: Logger,
) -> Path:
    cache_dir.mkdir(parents=True, exist_ok=True)
    safe_name = re.sub(r"[^A-Za-z0-9_.-]+", "_", ep_name).strip("_") or "episode"
    out_path = cache_dir / f"{safe_name}.mp4"

    def _matches(path: Path) -> bool:
        if not path.is_file():
            return False
        if expected_bytes > 0 and path.stat().st_size != expected_bytes:
            return False
        if expected_sha256:
            digest = hashlib.sha256(path.read_bytes()).hexdigest().lower()
            if digest != expected_sha256.lower():
                return False
        return True

    if _matches(out_path):
        logger.log(f"[MEDIA] Using cached verified video: {out_path}")
        return out_path

    logger.log(f"[MEDIA] Downloading {video_url} -> {out_path}")
    req = urllib.request.Request(video_url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=120) as resp, out_path.open("wb") as f:
        while True:
            chunk = resp.read(1024 * 256)
            if not chunk:
                break
            f.write(chunk)

    if not _matches(out_path):
        raise RuntimeError(
            f"Downloaded video verification failed for {ep_name} "
            f"(size={out_path.stat().st_size}, expected_bytes={expected_bytes})"
        )
    logger.log(f"[MEDIA] Verified {out_path.name} ({out_path.stat().st_size} bytes)")
    return out_path


def _check_x_blockers(page: Any) -> str | None:
    url = (page.url or "").lower()
    if "/i/flow/login" in url or url.rstrip("/") == "https://x.com":
        return f"Signed out or redirected to login page ({page.url})"
    if "arkose" in url or "/account/access" in url:
        return f"X verification/CAPTCHA challenge required ({page.url})"
    return None


def _get_or_open_x_page(ctx: Any) -> Any:
    for page in ctx.pages:
        if (page.url or "").startswith("https://x.com/home"):
            return page
    for page in ctx.pages:
        if (page.url or "").startswith("https://x.com/"):
            return page
    page = ctx.pages[0] if ctx.pages else ctx.new_page()
    page.goto(X_HOME_URL, wait_until="domcontentloaded", timeout=30000)
    return page


def verify_signed_in_handle(page: Any, handle: str) -> str:
    """Verify the signed-in X handle via AccountSwitcher text or Profile link href."""
    acct_btn = page.locator('[data-testid="SideNav_AccountSwitcher_Button"]').first
    acct_btn.wait_for(state="visible", timeout=20000)
    acct_text = (acct_btn.inner_text() or "").strip()

    profile_href = ""
    prof_link = page.locator('[data-testid="AppTabBar_Profile_Link"]')
    if prof_link.count() > 0:
        profile_href = (prof_link.first.get_attribute("href") or "").strip()

    norm_handle = handle.lstrip("@").lower()
    if norm_handle in acct_text.lower() or profile_href.lstrip("/").lower() == norm_handle:
        return acct_text or profile_href
    raise RuntimeError(
        f"Expected @{handle} signed in, found switcher={acct_text!r} profile_href={profile_href!r}"
    )


def post_episode_to_x(
    page: Any,
    video_path: Path,
    post_text: str,
    reply_text: str,
    handle: str,
    log_dir: Path,
    logger: Logger,
) -> tuple[str, str]:
    """Post native video tweet and optional self-reply on X. Returns (tweet_url, reply_url)."""
    log_dir.mkdir(parents=True, exist_ok=True)
    page.bring_to_front()
    if not (page.url or "").startswith("https://x.com/home"):
        page.goto(X_HOME_URL, wait_until="domcontentloaded", timeout=30000)

    blocker = _check_x_blockers(page)
    if blocker:
        raise RuntimeError(blocker)

    verify_signed_in_handle(page, handle)

    page.keyboard.press("Escape")
    time.sleep(0.3)
    page.keyboard.press("Escape")
    time.sleep(0.2)

    editor = page.locator('[data-testid="tweetTextarea_0"]').first
    editor.wait_for(state="visible", timeout=15000)
    editor.click()
    page.keyboard.press("Control+A")
    page.keyboard.press("Backspace")
    time.sleep(0.2)

    paragraphs = [p.strip() for p in post_text.split("\n\n") if p.strip()]
    for idx, para in enumerate(paragraphs):
        page.keyboard.type(para, delay=12)
        if idx < len(paragraphs) - 1:
            page.keyboard.press("Enter")
            page.keyboard.press("Enter")

    time.sleep(0.5)
    typed_text = editor.inner_text()
    if paragraphs and paragraphs[0] not in typed_text:
        raise RuntimeError("Composer text mismatch after typing.")

    page.locator('input[data-testid="fileInput"]').first.set_input_files(str(video_path))
    logger.log("[X] Video attached, waiting for upload & processing...")

    post_btn = page.locator('[data-testid="tweetButtonInline"]').first
    deadline = time.time() + 120
    ready = False
    while time.time() < deadline:
        blocker = _check_x_blockers(page)
        if blocker:
            raise RuntimeError(blocker)
        for sel in ['[data-testid="toast"]', '[role="alert"]']:
            loc = page.locator(sel)
            for idx in range(loc.count()):
                txt = (loc.nth(idx).inner_text() or "").strip()
                low = txt.lower()
                if any(w in low for w in ["too long", "unsupported", "failed", "error", "couldn't", "quá dài", "lỗi"]):
                    raise RuntimeError(f"X upload alert: {txt}")

        attachments_vis = (
            page.locator('[data-testid="attachments"]').first.is_visible()
            if page.locator('[data-testid="attachments"]').count() > 0
            else False
        )
        btn_enabled = False
        if post_btn.count() > 0 and post_btn.is_visible():
            btn_enabled = (post_btn.get_attribute("aria-disabled") != "true") and post_btn.is_enabled()

        progress_active = page.locator('[data-testid="attachments"] [role="progressbar"]').count() > 0
        if not progress_active and page.locator('[data-testid="attachments"]').count() > 0:
            att_txt = (page.locator('[data-testid="attachments"]').first.inner_text() or "").lower()
            if "uploading" in att_txt or "đang tải lên" in att_txt or "%" in att_txt:
                progress_active = True

        if attachments_vis and btn_enabled and not progress_active:
            ready = True
            break
        time.sleep(2)

    if not ready:
        raise RuntimeError("Timed out after 120s waiting for X video upload/processing.")

    time.sleep(3)
    post_btn.click()
    logger.log("[X] Clicked Post button, waiting for live URL...")

    tweet_url = ""
    sub_deadline = time.time() + 25
    while time.time() < sub_deadline:
        toast_link = page.locator('[data-testid="toast"] a[href*="/status/"]')
        if toast_link.count() > 0:
            href = toast_link.first.get_attribute("href") or ""
            if href:
                tweet_url = f"https://x.com{href}" if href.startswith("/") else href
                break
        ed_txt = (editor.inner_text() or "").strip() if editor.count() > 0 else ""
        if not ed_txt and page.locator('[data-testid="attachments"]').count() == 0:
            break
        time.sleep(1)

    if not tweet_url:
        page.goto(f"https://x.com/{handle}", wait_until="domcontentloaded", timeout=30000)
        page.locator('article[data-testid="tweet"]').first.wait_for(state="visible", timeout=20000)
        tweets = page.locator('article[data-testid="tweet"]')
        snippet = paragraphs[0][:40] if paragraphs else ""
        for i in range(min(tweets.count(), 6)):
            t = tweets.nth(i)
            if not snippet or snippet in (t.inner_text() or ""):
                link = t.locator(f'a[href*="/{handle}/status/"]').first
                if link.count() > 0:
                    href = link.get_attribute("href") or ""
                    tweet_url = f"https://x.com{href}" if href.startswith("/") else href
                    break

    if not tweet_url:
        raise RuntimeError("Post submitted, but could not resolve live tweet URL.")

    logger.log(f"[X] Main post live: {tweet_url}")
    reply_url = ""

    if reply_text:
        page.goto(tweet_url, wait_until="domcontentloaded", timeout=30000)
        time.sleep(3)
        page.keyboard.press("Escape")
        reply_editor = page.locator('[data-testid="tweetTextarea_0"]').first
        reply_editor.wait_for(state="visible", timeout=15000)
        reply_editor.scroll_into_view_if_needed()
        reply_editor.click()
        page.keyboard.type(reply_text, delay=10)
        time.sleep(1.5)
        reply_btn = page.locator('[data-testid="tweetButtonInline"]').first
        if reply_btn.get_attribute("aria-disabled") == "true" or not reply_btn.is_enabled():
            raise RuntimeError("Reply button stayed disabled after typing reply.")
        reply_btn.click()

        main_id = tweet_url.rstrip("/").split("/")[-1]
        rep_deadline = time.time() + 20
        while time.time() < rep_deadline:
            toast_link = page.locator('[data-testid="toast"] a[href*="/status/"]')
            if toast_link.count() > 0:
                href = toast_link.first.get_attribute("href") or ""
                if href and main_id not in href:
                    reply_url = f"https://x.com{href}" if href.startswith("/") else href
                    break
            tweets = page.locator('article[data-testid="tweet"]')
            for i in range(tweets.count()):
                t = tweets.nth(i)
                if "Full story:" in (t.inner_text() or ""):
                    for l_idx in range(t.locator('a[href*="/status/"]').count()):
                        href = t.locator('a[href*="/status/"]').nth(l_idx).get_attribute("href") or ""
                        if f"/{handle}/status/" in href and main_id not in href:
                            reply_url = f"https://x.com{href}" if href.startswith("/") else href
                            break
                if reply_url:
                    break
            if reply_url:
                break
            time.sleep(1)
        logger.log(f"[X] Reply live: {reply_url or '(posted)'}")

    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    shot_path = log_dir / f"x_post_{ts}.png"
    page.screenshot(path=str(shot_path))
    logger.log(f"[X] Saved verification screenshot: {shot_path}")
    return tweet_url, reply_url


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Local zero-prompt Playwright/CDP X publisher for Folded World.")
    parser.add_argument("--login", action="store_true", help="Open dedicated Chrome profile to sign in to @MWNWire once.")
    parser.add_argument("--check-login", action="store_true", help="Auto-open Chrome, verify @MWNWire login, and auto-close.")
    parser.add_argument("--open-chrome", action="store_true", help="Launch dedicated Chrome on port 9223 and return.")
    parser.add_argument("--dry-run", action="store_true", help="Preview selected episodes and copy without posting.")
    parser.add_argument("--no-fetch", action="store_true", help="Skip git fetch origin/main; read local episodes JSON.")
    parser.add_argument("--no-reply", action="store_true", help="Skip self-reply with mwnwire.live article link.")
    parser.add_argument("--fifo", action="store_true", help="Select oldest unposted episode instead of latest.")
    parser.add_argument("--episode", default="", help="Post a specific episode name.")
    parser.add_argument("--text", default="", help="Custom X post copy (<= 280 chars).")
    parser.add_argument("--text-file", default="", help="Read custom X post copy from a UTF-8 file.")
    parser.add_argument("--max-posts", type=int, default=1, help="Max episodes to post in one run (default: 1).")
    parser.add_argument("--force", action="store_true", help="Include episodes already recorded in state file.")
    parser.add_argument("--handle", default=DEFAULT_HANDLE, help="Expected X handle without @ (default: MWNWire).")
    parser.add_argument("--profile-dir", default=str(DEFAULT_PROFILE_DIR), help="Dedicated Chrome user-data-dir.")
    parser.add_argument("--cdp-port", type=int, default=DEFAULT_CDP_PORT, help="Dedicated Chrome CDP port (default: 9223).")
    parser.add_argument("--cdp-default", action="store_true", help="Connect to default Chrome via DevToolsActivePort.")
    parser.add_argument("--state-file", default=str(DEFAULT_STATE_FILE), help="Path to local X posted state JSON.")
    parser.add_argument("--repo-dir", default=str(DEFAULT_REPO_DIR), help="Path to mwn-reels-studio repo.")
    parser.add_argument(
        "--scheduled",
        action="store_true",
        help="US prime-time preset (07:30-22:00 ET, follow FB Page after >=12m + random jitter, cap 3/24h).",
    )
    parser.add_argument("--us-hours", default="", help="Allowed US Eastern window HH:MM-HH:MM (e.g. 07:30-22:00).")
    parser.add_argument("--max-age-hours", type=float, default=0.0, help="Only consider episodes published within N hours.")
    parser.add_argument("--min-delay-after-fb-min", type=float, default=0.0, help="Wait at least N minutes after FB publish.")
    parser.add_argument("--jitter-min", type=float, default=0.0, help="Minimum random jitter minutes before posting.")
    parser.add_argument("--jitter-max", type=float, default=0.0, help="Maximum random jitter minutes before posting.")
    parser.add_argument("--daily-cap", type=int, default=0, help="Max X posts allowed in rolling 24h (0=unlimited).")
    parser.add_argument("--min-gap-hours", type=float, default=0.0, help="Minimum hours between X posts (0=unlimited).")
    parser.add_argument("--only-fb-published", action="store_true", help="Only post episodes already published on FB Page.")
    parser.add_argument("--skip-jitter", action="store_true", help="Skip random jitter sleep (for testing).")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_arg_parser().parse_args(argv)
    profile_dir = Path(args.profile_dir).expanduser()
    state_file = Path(args.state_file).expanduser()
    repo_dir = Path(args.repo_dir).resolve()
    log_dir = DEFAULT_LOG_DIR
    logger = Logger(log_dir / f"x_post_{datetime.now().strftime('%Y%m%d')}.log")

    if args.login:
        return launch_dedicated_chrome(profile_dir, args.cdp_port, X_HOME_URL, wait_close=True, logger=logger)

    if args.open_chrome:
        return launch_dedicated_chrome(profile_dir, args.cdp_port, X_HOME_URL, wait_close=False, logger=logger)

    if args.check_login:
        if sync_playwright is None:
            logger.log("[ERROR] playwright is not installed. Run: pip install playwright")
            return 1
        ws_url = resolve_cdp_ws_url(cdp_port=args.cdp_port, use_default_chrome=args.cdp_default)
        with sync_playwright() as p:
            browser = None
            ctx = None
            try:
                if ws_url:
                    logger.log(f"[CDP] Connecting to Chrome at {ws_url}")
                    browser = p.chromium.connect_over_cdp(ws_url, timeout=20000)
                    ctx = browser.contexts[0]
                else:
                    logger.log(f"[CHROME] Auto-opening Chrome at {profile_dir}")
                    ctx = p.chromium.launch_persistent_context(
                        user_data_dir=str(profile_dir),
                        channel="chrome",
                        headless=False,
                        viewport={"width": 1366, "height": 900},
                        ignore_default_args=["--enable-automation"],
                        args=["--disable-blink-features=AutomationControlled", "--lang=en-US"],
                    )
                page = _get_or_open_x_page(ctx)
                if not (page.url or "").startswith("https://x.com/home"):
                    page.goto(X_HOME_URL, wait_until="domcontentloaded", timeout=30000)
                blocker = _check_x_blockers(page)
                if blocker:
                    raise RuntimeError(blocker)
                verified = verify_signed_in_handle(page, args.handle)
                logger.log(f"[CHECK-LOGIN] OK: signed in as @{args.handle} ({verified})")
                return 0
            finally:
                if browser is None and ctx is not None:
                    try:
                        ctx.close()
                    except Exception:
                        pass

    us_hours = str(args.us_hours or ("07:30-22:00" if args.scheduled else "")).strip()
    only_fb = bool(args.only_fb_published or args.scheduled)
    max_age_hours = args.max_age_hours if args.max_age_hours > 0 else (20.0 if args.scheduled else 0.0)
    min_delay_fb = args.min_delay_after_fb_min if args.min_delay_after_fb_min > 0 else (12.0 if args.scheduled else 0.0)
    jitter_min = args.jitter_min if args.jitter_min > 0 else (2.0 if args.scheduled else 0.0)
    jitter_max = args.jitter_max if args.jitter_max > 0 else (12.0 if args.scheduled else 0.0)
    daily_cap = args.daily_cap if args.daily_cap > 0 else (3 if args.scheduled else 0)
    min_gap_hours = args.min_gap_hours if args.min_gap_hours > 0 else (2.5 if args.scheduled else 0.0)

    custom_text = args.text
    if args.text_file:
        custom_text = Path(args.text_file).read_text(encoding="utf-8").strip()

    if not acquire_run_lock(DEFAULT_LOCK_FILE):
        msg = "[SKIP] Another local_post_x_folded_world run is active."
        logger.log(msg)
        append_scheduler_line(log_dir, msg)
        return 0 if args.scheduled else 1

    posted_ok = 0
    post_errors = 0
    try:
        allowed_us, et_label = is_within_us_window(us_hours)
        if not allowed_us:
            msg = f"[HOLD_US_HOURS] Current ET {et_label} outside {us_hours}; skipping without opening Chrome."
            logger.log(msg)
            append_scheduler_line(log_dir, msg)
            return 0

        state = load_state(state_file)
        pacing_ok, pacing_reason = evaluate_x_pacing(state, daily_cap=daily_cap, min_gap_hours=min_gap_hours)
        if not pacing_ok:
            msg = f"[HOLD_PACING] {pacing_reason}; skipping without opening Chrome."
            logger.log(msg)
            append_scheduler_line(log_dir, msg)
            return 0

        episodes = load_episodes_data(repo_dir, no_fetch=args.no_fetch, logger=logger)
        pending = select_pending_episodes(
            episodes,
            state,
            episode_filter=args.episode,
            latest_only=not args.fifo,
            max_posts=args.max_posts,
            force=args.force,
            only_fb_published=only_fb,
            max_age_hours=max_age_hours,
            min_delay_after_fb_min=min_delay_fb,
        )
        if not pending:
            msg = "[IDLE] No pending Folded World episodes to post on X."
            logger.log(msg)
            append_scheduler_line(log_dir, msg)
            return 0

        if args.dry_run:
            for ep in pending:
                copy_txt = build_x_copy(ep, custom_text=custom_text)
                reply_txt = "" if args.no_reply else build_x_reply_text(str(ep.get("article_url") or ""))
                logger.log(f"[DRY-RUN] Episode: {ep.get('episode')}")
                logger.log(f"[DRY-RUN] Video:   {ep.get('fb_video_url')}")
                logger.log(f"[DRY-RUN] Copy ({len(copy_txt)} chars):\n{copy_txt}")
                if reply_txt:
                    logger.log(f"[DRY-RUN] Reply:   {reply_txt}")
            return 0

        if not args.skip_jitter and jitter_max > 0:
            lo = max(0.0, min(jitter_min, jitter_max))
            hi = max(lo, jitter_max)
            wait_sec = random.uniform(lo * 60.0, hi * 60.0)
            msg = f"[JITTER] Waiting {wait_sec / 60.0:.1f} min ({wait_sec:.0f}s) before opening Chrome..."
            logger.log(msg)
            append_scheduler_line(log_dir, msg)
            time.sleep(wait_sec)

        if sync_playwright is None:
            logger.log("[ERROR] playwright is not installed. Run: pip install playwright")
            return 1

        ws_url = resolve_cdp_ws_url(cdp_port=args.cdp_port, use_default_chrome=args.cdp_default)
        with sync_playwright() as p:
            browser = None
            ctx = None
            try:
                if ws_url:
                    logger.log(f"[CDP] Connecting to Chrome at {ws_url}")
                    browser = p.chromium.connect_over_cdp(ws_url, timeout=20000)
                    ctx = browser.contexts[0]
                else:
                    logger.log(f"[CHROME] Launching persistent context at {profile_dir}")
                    ctx = p.chromium.launch_persistent_context(
                        user_data_dir=str(profile_dir),
                        channel="chrome",
                        headless=False,
                        viewport={"width": 1366, "height": 900},
                        ignore_default_args=["--enable-automation"],
                        args=["--disable-blink-features=AutomationControlled", "--lang=en-US"],
                    )

                page = _get_or_open_x_page(ctx)
                for ep in pending:
                    ep_name = str(ep.get("episode") or "").strip()
                    try:
                        copy_txt = build_x_copy(ep, custom_text=custom_text)
                        reply_txt = "" if args.no_reply else build_x_reply_text(str(ep.get("article_url") or ""))
                        if reply_txt:
                            verify_url_http_200(reply_txt.replace("Full story: ", "", 1))
                        video_path = download_and_verify_video(
                            video_url=str(ep.get("fb_video_url") or ""),
                            expected_bytes=int(ep.get("bytes") or 0),
                            expected_sha256=str(ep.get("sha256") or ""),
                            cache_dir=DEFAULT_CACHE_DIR,
                            ep_name=ep_name,
                            logger=logger,
                        )
                        tweet_url, reply_url = post_episode_to_x(
                            page=page,
                            video_path=video_path,
                            post_text=copy_txt,
                            reply_text=reply_txt,
                            handle=args.handle,
                            log_dir=log_dir,
                            logger=logger,
                        )
                        state.setdefault("posted", {})[ep_name] = {
                            "episode": ep_name,
                            "tweet_url": tweet_url,
                            "reply_url": reply_url,
                            "post_text": copy_txt,
                            "posted_at": utc_now_iso(),
                        }
                        save_state(state_file, state)
                        append_scheduler_line(log_dir, f"[POSTED] {ep_name} -> {tweet_url}")
                        posted_ok += 1
                    except Exception as exc:
                        post_errors += 1
                        logger.log(f"[ERROR] Failed episode '{ep_name}': {exc}")
                        append_scheduler_line(log_dir, f"[ERROR] {ep_name}: {exc}")
            finally:
                if browser is None and ctx is not None:
                    try:
                        ctx.close()
                    except Exception:
                        pass
    finally:
        release_run_lock(DEFAULT_LOCK_FILE)

    if posted_ok == 0 and post_errors > 0:
        logger.log(f"[FAIL-LOUD] 0 episodes posted with {post_errors} error(s).")
        return 1
    logger.log(f"[SUMMARY] posted_ok={posted_ok} post_errors={post_errors}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
