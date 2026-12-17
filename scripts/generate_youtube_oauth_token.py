#!/usr/bin/env python3
"""Generate and verify a YouTube OAuth2 refresh token with Analytics + Upload scopes.

Designed for local interactive authorization (`InstalledAppFlow`) so the user
clicks Approve once in the browser, verifies the authorized YouTube channel ID,
checks granted scopes (`yt-analytics.readonly`, `youtube.upload`,
`youtube.force-ssl`), probes YouTube Analytics API v2, and optionally updates
a GitHub Actions repository secret (e.g., `YOUTUBE_REFRESH_TOKEN_FW`).
"""
from __future__ import annotations

import argparse
import base64
import os
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import requests

DEFAULT_SCOPES = [
    "https://www.googleapis.com/auth/youtube.upload",
    "https://www.googleapis.com/auth/youtube.force-ssl",
    "https://www.googleapis.com/auth/yt-analytics.readonly",
]

CHANNEL_PRESETS: dict[str, dict[str, str]] = {
    "folded_world": {
        "channel_id": "UCNnfExCxLPsuV4cZ_C5Emog",
        "handle": "@FoldedWorldv1",
        "secret_name": "YOUTUBE_REFRESH_TOKEN_FW",
    },
    "mwnwire": {
        "channel_id": "UC4FHLKLesqWHcQuDCQ_b9fw",
        "handle": "@mwnwire",
        "secret_name": "YOUTUBE_REFRESH_TOKEN",
    },
}

DEFAULT_REPO = "kenhcatai-jpg/mwn-reels-studio"


def extract_credential_from_text(text: str, key: str) -> str:
    """Extract a credential value by key from markdown/env/PowerShell text."""
    patterns = [
        rf"\*\*[^*\n]*\(`{re.escape(key)}`\)\*\*:\s*`([^`\n]+)`",
        rf"`{re.escape(key)}`[^:\n]*:\s*`([^`\n]+)`",
        rf"(?m)^\s*\$?{re.escape(key)}\s*[:=]\s*['\"`]([^'\"`\r\n]+)['\"`]",
        rf"(?m)^\s*(?:export\s+)?{re.escape(key)}\s*[:=]\s*([^\s#\r\n]+)",
    ]
    for pat in patterns:
        m = re.search(pat, text)
        if m:
            val = m.group(1).strip()
            if val and not val.startswith("<"):
                return val
    return ""


def load_credentials(credentials_file: str | None) -> dict[str, str]:
    """Load required OAuth client and optional GitHub token from env or file."""
    file_text = ""
    if credentials_file:
        p = Path(credentials_file)
        if not p.exists():
            raise FileNotFoundError(f"Credentials file not found: {p}")
        file_text = p.read_text(encoding="utf-8", errors="ignore")

    out: dict[str, str] = {}
    for key in ("YOUTUBE_CLIENT_ID", "YOUTUBE_CLIENT_SECRET", "GH_TOK"):
        val = os.environ.get(key, "").strip()
        if not val and file_text:
            val = extract_credential_from_text(file_text, key)
        out[key] = val
    return out


def verify_access_token_scopes(
    session: requests.Session,
    access_token: str,
    required_scopes: list[str],
) -> list[str]:
    """Verify granted OAuth scopes via Google tokeninfo endpoint."""
    resp = session.get(
        "https://oauth2.googleapis.com/tokeninfo",
        params={"access_token": access_token},
        timeout=20,
    )
    if resp.status_code != 200:
        raise RuntimeError(f"tokeninfo check failed ({resp.status_code}): {resp.text[:300]}")
    raw_scope = str(resp.json().get("scope") or "").strip()
    granted = [s for s in raw_scope.split() if s]
    missing = [s for s in required_scopes if s not in granted]
    if missing:
        raise RuntimeError(f"Missing required OAuth scopes: {', '.join(missing)}")
    return granted


def verify_youtube_channel(
    session: requests.Session,
    access_token: str,
    expected_channel_id: str,
) -> dict[str, str]:
    """Verify the authorized YouTube channel matches expected_channel_id."""
    resp = session.get(
        "https://www.googleapis.com/youtube/v3/channels",
        params={"part": "snippet", "mine": "true"},
        headers={"Authorization": f"Bearer {access_token}", "Accept": "application/json"},
        timeout=20,
    )
    if resp.status_code != 200:
        raise RuntimeError(f"channels.list failed ({resp.status_code}): {resp.text[:300]}")
    items = resp.json().get("items") or []
    if not items:
        raise RuntimeError("No YouTube channel returned for authorized Google account.")
    ch = items[0]
    ch_id = str(ch.get("id") or "").strip()
    snip = ch.get("snippet") or {}
    ch_title = str(snip.get("title") or "").strip()
    custom_url = str(snip.get("customUrl") or "").strip()
    if expected_channel_id and ch_id != expected_channel_id:
        raise RuntimeError(
            f"Channel mismatch! Expected {expected_channel_id}, got {ch_id} ({ch_title} / {custom_url})."
        )
    return {"channel_id": ch_id, "title": ch_title, "custom_url": custom_url}


def probe_youtube_analytics(session: requests.Session, access_token: str) -> tuple[int, dict[str, Any]]:
    """Run a lightweight 28-day YouTube Analytics API v2 report query."""
    today_utc = datetime.now(timezone.utc).date()
    start_28d = (today_utc - timedelta(days=28)).strftime("%Y-%m-%d")
    end_date = today_utc.strftime("%Y-%m-%d")
    resp = session.get(
        "https://youtubeanalytics.googleapis.com/v2/reports",
        params={
            "ids": "channel==MINE",
            "startDate": start_28d,
            "endDate": end_date,
            "metrics": "views,estimatedMinutesWatched,averageViewDuration,averageViewPercentage",
        },
        headers={"Authorization": f"Bearer {access_token}", "Accept": "application/json"},
        timeout=20,
    )
    try:
        body = resp.json()
    except Exception:
        body = {"raw": resp.text[:300]}
    return resp.status_code, body


def update_github_actions_secret(
    session: requests.Session,
    repo: str,
    secret_name: str,
    secret_value: str,
    gh_tok: str,
) -> int:
    """Encrypt with repo public key (libsodium SealedBox) and update GitHub secret."""
    try:
        from nacl import encoding, public
    except ImportError as exc:
        raise RuntimeError("PyNaCl (`nacl`) is required to encrypt GitHub Actions secrets.") from exc

    headers = {
        "Authorization": f"Bearer {gh_tok}",
        "Accept": "application/vnd.github+json",
        "User-Agent": "MWN-OAuth-Helper",
    }
    pk_resp = session.get(
        f"https://api.github.com/repos/{repo}/actions/secrets/public-key",
        headers=headers,
        timeout=20,
    )
    if pk_resp.status_code != 200:
        raise RuntimeError(f"Failed to fetch GitHub public key ({pk_resp.status_code}): {pk_resp.text[:300]}")
    pk_data = pk_resp.json()
    key_id = str(pk_data.get("key_id") or "").strip()
    key_b64 = str(pk_data.get("key") or "").strip()
    if not (key_id and key_b64):
        raise RuntimeError("GitHub public-key response missing key_id or key.")

    pub_key = public.PublicKey(key_b64.encode("utf-8"), encoding.Base64Encoder())
    sealed_box = public.SealedBox(pub_key)
    encrypted = base64.b64encode(sealed_box.encrypt(secret_value.encode("utf-8"))).decode("utf-8")

    put_resp = session.put(
        f"https://api.github.com/repos/{repo}/actions/secrets/{secret_name}",
        headers=headers,
        json={"encrypted_value": encrypted, "key_id": key_id},
        timeout=20,
    )
    if put_resp.status_code not in (201, 204):
        raise RuntimeError(
            f"Failed to update GitHub secret {secret_name} ({put_resp.status_code}): {put_resp.text[:300]}"
        )
    return put_resp.status_code


def main() -> int:
    os.environ.setdefault("OAUTHLIB_RELAX_TOKEN_SCOPE", "1")
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(line_buffering=True)

    ap = argparse.ArgumentParser(
        description="Authorize YouTube OAuth2 token with Upload + Analytics scopes and optionally update GitHub Secret."
    )
    ap.add_argument(
        "--channel",
        choices=sorted(CHANNEL_PRESETS.keys()),
        default="folded_world",
        help="Target channel preset (default: folded_world).",
    )
    ap.add_argument("--expected-channel-id", default="", help="Override expected YouTube channel ID.")
    ap.add_argument("--credentials-file", default="", help="Path to local credentials file (e.g. CREDENTIALS_LOCAL.md).")
    ap.add_argument("--port", type=int, default=0, help="Local callback port (0 picks a free ephemeral port).")
    ap.add_argument("--timeout", type=int, default=300, help="Seconds to wait for OAuth callback (default: 300).")
    ap.add_argument("--no-browser", action="store_true", help="Print OAuth URL without launching browser automatically.")
    ap.add_argument(
        "--update-github-secret",
        default="",
        help="GitHub Actions secret name to update (e.g. YOUTUBE_REFRESH_TOKEN_FW).",
    )
    ap.add_argument("--repo", default=DEFAULT_REPO, help=f"GitHub owner/repo (default: {DEFAULT_REPO}).")
    ap.add_argument(
        "--print-token",
        action="store_true",
        help="Print the obtained refresh token to stdout (unsafe for shared logs; off by default).",
    )
    args = ap.parse_args()

    preset = CHANNEL_PRESETS[args.channel]
    expected_cid = args.expected_channel_id.strip() or preset["channel_id"]

    creds_map = load_credentials(args.credentials_file.strip() or None)
    client_id = creds_map["YOUTUBE_CLIENT_ID"]
    client_secret = creds_map["YOUTUBE_CLIENT_SECRET"]
    if not (client_id and client_secret):
        print("ERROR: Missing YOUTUBE_CLIENT_ID or YOUTUBE_CLIENT_SECRET.", file=sys.stderr)
        return 1

    if args.update_github_secret and not creds_map["GH_TOK"]:
        print("ERROR: --update-github-secret requested but GH_TOK is missing.", file=sys.stderr)
        return 1

    try:
        from google_auth_oauthlib.flow import InstalledAppFlow
    except ImportError as exc:
        print(f"ERROR: google-auth-oauthlib is required: {exc}", file=sys.stderr)
        return 1

    client_config = {
        "installed": {
            "client_id": client_id,
            "client_secret": client_secret,
            "auth_uri": "https://accounts.google.com/o/oauth2/auth",
            "token_uri": "https://oauth2.googleapis.com/token",
            "redirect_uris": ["http://localhost"],
        }
    }
    flow = InstalledAppFlow.from_client_config(client_config, scopes=DEFAULT_SCOPES)

    print(
        f"[OAUTH] Starting local authorization for {args.channel} "
        f"(expected={expected_cid} / {preset['handle']})..."
    )
    creds = flow.run_local_server(
        host="localhost",
        port=args.port,
        open_browser=not args.no_browser,
        access_type="offline",
        prompt="consent",
        include_granted_scopes="true",
        timeout_seconds=args.timeout,
        authorization_prompt_message="=== OAUTH_URL ===\n{url}\n=== END_OAUTH_URL ===",
        success_message="YouTube OAuth complete! You can close this tab now.",
    )

    refresh_token = str(getattr(creds, "refresh_token", "") or "").strip()
    access_token = str(getattr(creds, "token", "") or "").strip()
    if not refresh_token or not access_token:
        print("ERROR: OAuth completed without refresh_token or access_token.", file=sys.stderr)
        return 1

    session = requests.Session()
    granted_scopes = verify_access_token_scopes(session, access_token, DEFAULT_SCOPES)
    print(f"[OAUTH] Verified scopes ({len(granted_scopes)}): {', '.join(granted_scopes)}")

    ch_info = verify_youtube_channel(session, access_token, expected_cid)
    print(
        f"[YT] Verified channel: {ch_info['title']} "
        f"({ch_info['channel_id']} / {ch_info['custom_url']})"
    )

    ya_status, ya_body = probe_youtube_analytics(session, access_token)
    if ya_status == 200:
        rows = ya_body.get("rows") or []
        print(f"[YA] Live Analytics probe HTTP 200 (rows={len(rows)}, data={rows[0] if rows else []})")
    else:
        print(f"[YA] Live Analytics probe HTTP {ya_status}: {str(ya_body)[:300]}")
        if ya_status == 403 and "accessNotConfigured" in str(ya_body):
            print("[YA] ACTION_REQUIRED: Enable YouTube Analytics API in GCP project 713800097025.")

    if args.update_github_secret:
        put_status = update_github_actions_secret(
            session,
            repo=args.repo,
            secret_name=args.update_github_secret.strip(),
            secret_value=refresh_token,
            gh_tok=creds_map["GH_TOK"],
        )
        print(f"[GH] Updated secret {args.update_github_secret.strip()} on {args.repo} (HTTP {put_status})")

    if args.print_token:
        print(f"REFRESH_TOKEN={refresh_token}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
