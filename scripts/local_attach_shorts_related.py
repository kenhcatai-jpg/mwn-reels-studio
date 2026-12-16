#!/usr/bin/env python3
"""
Local Windows Playwright tool to attach YouTube Shorts 'Related video'
for @mwnwire (Meridian World News), since YouTube Data API v3 does not
support setting the Shorts Related video field.

All browser profile, state, and log files live OUTSIDE the Git repo.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from playwright.sync_api import BrowserContext, Page, TimeoutError as PlaywrightTimeoutError, sync_playwright

DEFAULT_PROFILE_DIR = Path.home() / ".mwn_yt_studio_profile"
DEFAULT_STATE_FILE = Path.home() / ".mwn_yt_studio_state.json"
DEFAULT_LOG_DIR = Path.home() / ".mwn_yt_studio_logs"
DEFAULT_LOCK_FILE = Path.home() / ".mwn_yt_studio_run.lock"
DEFAULT_REPO_DIR = Path(__file__).resolve().parent.parent
STUDIO_HOME_URL = "https://studio.youtube.com"
LOCK_STALE_SECONDS = 15 * 60


def _norm(text: str) -> str:
    return " ".join((text or "").lower().split())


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


def append_scheduler_line(log_dir: Path, msg: str) -> None:
    log_dir.mkdir(parents=True, exist_ok=True)
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with (log_dir / "scheduler.log").open("a", encoding="utf-8") as f:
        f.write(f"[{ts}] {msg}\n")


class Logger:
    """Simple tee logger writing to stdout and a timestamped log file."""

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


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def load_episodes_data(repo_dir: Path, no_fetch: bool, logger: Logger) -> dict[str, Any]:
    """Fetch origin/main non-interactively and read data/youtube_episodes.json."""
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
                logger.log("[GIT] Fetched origin/main successfully.")
            else:
                logger.log(f"[WARN] git fetch origin main returned {res.returncode}: {res.stderr.strip()[:200]}")
        except Exception as exc:
            logger.log(f"[WARN] git fetch origin main failed ({exc}); falling back to local file.")

        try:
            show_res = subprocess.run(
                ["git", "-C", str(repo_dir), "show", "origin/main:data/youtube_episodes.json"],
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=15,
                check=False,
                **no_window_kwargs,
            )
            if show_res.returncode == 0 and show_res.stdout.strip():
                logger.log("[DATA] Loaded data/youtube_episodes.json from origin/main.")
                return json.loads(show_res.stdout)
        except Exception as exc:
            logger.log(f"[WARN] git show origin/main failed ({exc}); falling back to local file.")

    local_path = repo_dir / "data" / "youtube_episodes.json"
    logger.log(f"[DATA] Loaded local {local_path}")
    return json.loads(local_path.read_text(encoding="utf-8"))


def load_state(state_file: Path) -> dict[str, Any]:
    if not state_file.exists():
        return {"updated_at": None, "attached": {}}
    try:
        data = json.loads(state_file.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("attached"), dict):
            return data
    except Exception:
        pass
    return {"updated_at": None, "attached": {}}


def save_state(state_file: Path, state: dict[str, Any]) -> None:
    state_file.parent.mkdir(parents=True, exist_ok=True)
    state["updated_at"] = utc_now_iso()
    state_file.write_text(json.dumps(state, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def find_pending_shorts(
    data: dict[str, Any],
    state: dict[str, Any],
    force: bool = False,
    video_id_filter: str = "",
) -> list[dict[str, str]]:
    """Return list of Shorts needing Related video attachment."""
    episodes = data.get("episodes") or []
    by_episode: dict[str, dict[str, Any]] = {}
    by_video_id: dict[str, dict[str, Any]] = {}

    for item in episodes:
        if not isinstance(item, dict):
            continue
        vid = str(item.get("video_id") or "").strip()
        ep = str(item.get("episode") or "").strip().upper()
        if vid:
            by_video_id[vid] = item
        if ep:
            by_episode[ep] = item

    attached_map = state.get("attached") or {}
    pending: list[dict[str, str]] = []

    for item in episodes:
        if not isinstance(item, dict):
            continue
        if str(item.get("format") or "").strip() != "9:16":
            continue
        short_id = str(item.get("video_id") or "").strip()
        if not short_id:
            continue
        if video_id_filter and short_id != video_id_filter:
            continue
        if not force and short_id in attached_map:
            continue

        related_vid = str(item.get("related_video_id") or "").strip()
        parent_ep = str(item.get("parent_episode") or "").strip().upper()
        if not related_vid and parent_ep and parent_ep in by_episode:
            related_vid = str(by_episode[parent_ep].get("video_id") or "").strip()

        if not related_vid:
            continue

        related_title = ""
        if related_vid in by_video_id:
            related_title = str(by_video_id[related_vid].get("title") or "").strip()

        pending.append({
            "short_id": short_id,
            "episode": str(item.get("episode") or "").strip(),
            "short_title": str(item.get("title") or "").strip(),
            "related_video_id": related_vid,
            "related_title": related_title,
        })

    return pending


def launch_persistent_browser(playwright: Any, profile_dir: Path, headless: bool = False) -> BrowserContext:
    profile_dir.mkdir(parents=True, exist_ok=True)
    return playwright.chromium.launch_persistent_context(
        user_data_dir=str(profile_dir),
        channel="chrome",
        headless=headless,
        user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
        viewport={"width": 1366, "height": 900},
        ignore_default_args=["--enable-automation"],
        args=[
            "--disable-blink-features=AutomationControlled",
            "--lang=en-US",
        ],
    )


def run_login(profile_dir: Path, logger: Logger) -> int:
    profile_dir.mkdir(parents=True, exist_ok=True)
    logger.log(f"[LOGIN] Opening Chrome with persistent profile: {profile_dir}")
    logger.log("[LOGIN] Please sign into @mwnwire in YouTube Studio.")
    logger.log("[LOGIN] Once YouTube Studio loads, close the Chrome window to save your session.")

    chrome_exe = Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe")
    if os.name == "nt" and chrome_exe.exists():
        startupinfo = subprocess.STARTUPINFO()
        startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        startupinfo.wShowWindow = 1  # SW_SHOWNORMAL
        proc = subprocess.Popen(
            [
                str(chrome_exe),
                f"--user-data-dir={profile_dir}",
                "--no-first-run",
                "--no-default-browser-check",
                "--new-window",
                STUDIO_HOME_URL,
            ],
            startupinfo=startupinfo,
        )
        try:
            proc.wait()
        except KeyboardInterrupt:
            logger.log("[LOGIN] Interrupted by user.")
            proc.terminate()
    else:
        with sync_playwright() as p:
            ctx = launch_persistent_browser(p, profile_dir, headless=False)
            try:
                page = ctx.pages[0] if ctx.pages else ctx.new_page()
                page.goto(STUDIO_HOME_URL, wait_until="domcontentloaded", timeout=45000)
                while ctx.pages:
                    try:
                        ctx.pages[0].wait_for_timeout(1000)
                    except Exception:
                        break
            except KeyboardInterrupt:
                logger.log("[LOGIN] Interrupted by user.")
            finally:
                try:
                    ctx.close()
                except Exception:
                    pass

    logger.log("[LOGIN] Browser closed. Session saved.")
    return 0


def is_login_redirect(page: Page) -> bool:
    url = page.url.lower()
    if "accounts.google.com" in url or "servicelogin" in url:
        return True
    try:
        if page.locator('input[type="email"], input[type="password"]').count() > 0:
            return True
    except Exception:
        pass
    return False


def attach_related_video_for_short(
    page: Page,
    item: dict[str, str],
    log_dir: Path,
    logger: Logger,
) -> tuple[str, str]:
    """Open Studio edit page for a Short and attach its Related video. Returns (status, screenshot_path)."""
    short_id = item["short_id"]
    related_id = item["related_video_id"]
    related_title = item["related_title"]
    norm_target_title = _norm(related_title)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    edit_url = f"{STUDIO_HOME_URL}/video/{short_id}/edit"

    logger.log(f"[SHORT {short_id}] Navigating to {edit_url}")
    page.goto(edit_url, wait_until="domcontentloaded", timeout=45000)
    page.wait_for_timeout(3000)

    if is_login_redirect(page):
        shot = log_dir / f"session_expired_{ts}.png"
        page.screenshot(path=str(shot), full_page=False)
        logger.log(f"[AUTH_EXPIRED] Redirected to Google Sign-In ({page.url}). Screenshot: {shot}")
        raise PermissionError("YouTube Studio session expired. Run with --login to re-authenticate.")

    # Dismiss "Improve your experience / SKIP TO YOUTUBE STUDIO" interstitial if shown
    try:
        skip_btn = page.get_by_text("SKIP TO YOUTUBE STUDIO", exact=False).first
        if skip_btn.count() > 0 and skip_btn.is_visible():
            logger.log("[STUDIO] Clicking 'SKIP TO YOUTUBE STUDIO' interstitial...")
            skip_btn.click(timeout=5000)
            page.wait_for_timeout(2500)
    except Exception:
        pass

    # Locate exact Related video widget trigger
    trigger = page.locator("#linked-video-editor-link").first
    trigger.wait_for(state="visible", timeout=30000)
    trigger.evaluate("el => el.scrollIntoView({block: 'center'})")
    page.wait_for_timeout(600)

    # Strict already_attached check against #linked-video-editor-link only
    trigger_text = _norm(trigger.inner_text(timeout=5000))
    already_has_target = (
        (bool(norm_target_title) and norm_target_title[:35] in trigger_text)
        or (not norm_target_title and related_id.lower() in trigger_text)
    )
    if already_has_target:
        trigger.evaluate("el => el.scrollIntoView({block: 'center'})")
        page.wait_for_timeout(300)
        shot = log_dir / f"{short_id}_already_attached_{ts}.png"
        page.screenshot(path=str(shot), full_page=False)
        logger.log(f"[SHORT {short_id}] Related video already attached. Screenshot: {shot}")
        return "already_attached", str(shot)

    # Open Related video picker dialog
    trigger.click(timeout=5000)
    dialog = page.locator("tp-yt-paper-dialog#dialog, ytcp-dialog#inner-dialog").filter(
        has=page.locator("input#search-yours")
    ).last
    dialog.wait_for(state="visible", timeout=15000)
    page.wait_for_timeout(1200)

    search_input = dialog.locator("input#search-yours").first
    queries: list[str] = []
    for q in [related_id, related_title[:50]]:
        q_clean = (q or "").strip()
        if q_clean and q_clean not in queries:
            queries.append(q_clean)

    selected_row = False
    for q in queries:
        if search_input.count() > 0:
            search_input.click()
            search_input.fill(q)
            page.wait_for_timeout(2000)

        cards = dialog.locator("ytcp-entity-card[role='option']")
        card_count = cards.count()
        for idx in range(card_count):
            card = cards.nth(idx)
            try:
                if not card.is_visible():
                    continue
                title_el = card.locator(".title").first
                card_title = title_el.inner_text(timeout=2000) if title_el.count() > 0 else card.inner_text(timeout=2000)
                norm_card = _norm(card_title)
                matched = False
                if norm_target_title and norm_target_title[:30] in norm_card:
                    matched = True
                elif q == related_id and card_count == 1 and (not norm_target_title or norm_target_title[:20] in norm_card):
                    matched = True
                if matched:
                    card.click(timeout=5000)
                    selected_row = True
                    break
            except Exception:
                continue
        if selected_row:
            break

    if not selected_row:
        shot = log_dir / f"{short_id}_picker_not_found_{ts}.png"
        page.screenshot(path=str(shot), full_page=False)
        raise RuntimeError(f"Could not find target video {related_id} in picker dialog. Screenshot: {shot}")

    page.wait_for_timeout(1200)
    trigger.evaluate("el => el.scrollIntoView({block: 'center'})")
    page.wait_for_timeout(400)

    # Verify the selected video actually populated #linked-video-editor-link before saving
    new_trigger_text = _norm(trigger.inner_text(timeout=5000))
    if norm_target_title and norm_target_title[:30] not in new_trigger_text:
        shot = log_dir / f"{short_id}_verify_mismatch_{ts}.png"
        page.screenshot(path=str(shot), full_page=False)
        raise RuntimeError(f"Selected video did not appear in Related video field ({new_trigger_text!r}); aborting Save. Screenshot: {shot}")

    # Click Save
    save_btn = page.locator("#save").first
    save_btn.wait_for(state="visible", timeout=10000)
    if not save_btn.is_disabled() and save_btn.get_attribute("aria-disabled") != "true":
        save_btn.click(timeout=5000)
        try:
            page.get_by_text("Changes saved", exact=False).first.wait_for(state="visible", timeout=20000)
        except PlaywrightTimeoutError:
            page.wait_for_timeout(4000)
    else:
        logger.log(f"[SHORT {short_id}] #save button remained disabled after selection.")

    trigger.evaluate("el => el.scrollIntoView({block: 'center'})")
    page.wait_for_timeout(300)
    shot = log_dir / f"{short_id}_attached_{ts}.png"
    page.screenshot(path=str(shot), full_page=False)
    logger.log(f"[SHORT {short_id}] Attached related_video_id={related_id}. Screenshot: {shot}")
    return "attached", str(shot)


def run_attach(args: argparse.Namespace) -> int:
    if not acquire_run_lock(DEFAULT_LOCK_FILE):
        append_scheduler_line(args.log_dir, "[SKIP] Another run is already in progress.")
        return 0

    try:
        silent_logger = Logger(None)
        data = load_episodes_data(args.repo_dir, no_fetch=args.no_fetch, logger=silent_logger)
        state = load_state(args.state_file)
        pending = find_pending_shorts(
            data,
            state,
            force=args.force,
            video_id_filter=args.video_id.strip(),
        )

        if not pending:
            append_scheduler_line(args.log_dir, "[IDLE] No pending Shorts.")
            return 0

        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        logger = Logger(args.log_dir / f"run_{ts}.log")
        logger.log(f"[QUEUE] Found {len(pending)} pending Short(s): {[p['short_id'] for p in pending]}")

        with sync_playwright() as p:
            ctx = launch_persistent_browser(p, args.profile_dir, headless=bool(args.headless))
            try:
                page = ctx.pages[0] if ctx.pages else ctx.new_page()
                for item in pending:
                    short_id = item["short_id"]
                    try:
                        status, shot_path = attach_related_video_for_short(page, item, args.log_dir, logger)
                        state["attached"][short_id] = {
                            "episode": item["episode"],
                            "related_video_id": item["related_video_id"],
                            "status": status,
                            "screenshot": shot_path,
                            "updated_at": utc_now_iso(),
                        }
                        save_state(args.state_file, state)
                        append_scheduler_line(args.log_dir, f"[{status.upper()}] {short_id} -> {item['related_video_id']}")
                    except PermissionError as auth_exc:
                        logger.log(f"[STOP] {auth_exc}")
                        append_scheduler_line(args.log_dir, f"[AUTH_EXPIRED] {auth_exc}")
                        return 2
                    except Exception as exc:
                        err_ts = datetime.now().strftime("%Y%m%d_%H%M%S")
                        err_shot = args.log_dir / f"{short_id}_error_{err_ts}.png"
                        try:
                            page.screenshot(path=str(err_shot), full_page=False)
                        except Exception:
                            pass
                        logger.log(f"[ERROR] Failed on {short_id}: {exc} (screenshot: {err_shot})")
                        append_scheduler_line(args.log_dir, f"[ERROR] {short_id}: {exc}")
                        return 1
            finally:
                try:
                    ctx.close()
                except Exception:
                    pass

        return 0
    finally:
        release_run_lock(DEFAULT_LOCK_FILE)


def main() -> int:
    ap = argparse.ArgumentParser(description="Attach YouTube Shorts Related video via local Playwright profile.")
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument("--login", action="store_true", help="Open headed Chrome to sign into @mwnwire and save session.")
    mode.add_argument("--run", action="store_true", help="Attach Related video for pending Shorts.")
    browser_mode = ap.add_mutually_exclusive_group()
    browser_mode.add_argument(
        "--headless",
        action="store_true",
        help="Run browser in headless mode during --run (default is headed).",
    )
    browser_mode.add_argument(
        "--headed",
        action="store_true",
        help="Show browser window during --run (default behavior; kept for compatibility).",
    )
    ap.add_argument("--force", action="store_true", help="Re-check Shorts even if already recorded in state file.")
    ap.add_argument("--video-id", default="", help="Only process a specific Short video ID.")
    ap.add_argument("--no-fetch", action="store_true", help="Read local data/youtube_episodes.json without git fetch.")
    ap.add_argument("--profile-dir", type=Path, default=DEFAULT_PROFILE_DIR)
    ap.add_argument("--state-file", type=Path, default=DEFAULT_STATE_FILE)
    ap.add_argument("--log-dir", type=Path, default=DEFAULT_LOG_DIR)
    ap.add_argument("--repo-dir", type=Path, default=DEFAULT_REPO_DIR)
    args = ap.parse_args()

    if args.login:
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        logger = Logger(args.log_dir / f"login_{ts}.log")
        return run_login(args.profile_dir, logger)
    return run_attach(args)


if __name__ == "__main__":
    sys.exit(main())
