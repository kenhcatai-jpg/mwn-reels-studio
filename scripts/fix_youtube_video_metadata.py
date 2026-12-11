#!/usr/bin/env python3
"""
Inspect and update YouTube video metadata (defaultLanguage, defaultAudioLanguage,
categoryId, containsSyntheticMedia) via Composio YouTube Data API v3 proxy.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path
from typing import Any

import requests

COMPOSIO_MCP_URL = "https://connect.composio.dev/mcp"
YOUTUBE_OAUTH_TOKEN_URL = "https://www.googleapis.com/oauth2/v4/token"
DEFAULT_VIDEO_IDS = "wEgjy0H1Cng,yymJrjJFjxg"


def _load_youtube_oauth_creds(use_local_creds: bool) -> tuple[str, str, str] | None:
    cid = os.environ.get("YOUTUBE_CLIENT_ID", "").strip()
    csec = os.environ.get("YOUTUBE_CLIENT_SECRET", "").strip()
    rtok = os.environ.get("YOUTUBE_REFRESH_TOKEN", "").strip()
    if cid and csec and rtok:
        return cid, csec, rtok
    if use_local_creds:
        env_path = Path(os.environ.get("MWN_LOCAL_ENV_PATH", ".env"))
        if env_path.exists():
            parsed: dict[str, str] = {}
            for line in env_path.read_text(encoding="utf-8").splitlines():
                if "=" in line and not line.strip().startswith("#"):
                    k, v = line.split("=", 1)
                    parsed[k.strip()] = v.strip().strip("\"'")
            cid = cid or parsed.get("YOUTUBE_CLIENT_ID", "").strip()
            csec = csec or parsed.get("YOUTUBE_CLIENT_SECRET", "").strip()
            rtok = rtok or parsed.get("YOUTUBE_REFRESH_TOKEN", "").strip()
            if cid and csec and rtok:
                return cid, csec, rtok
    return None


def get_youtube_access_token(
    session: requests.Session, client_id: str, client_secret: str, refresh_token: str
) -> str:
    resp = session.post(
        YOUTUBE_OAUTH_TOKEN_URL,
        data={
            "client_id": client_id,
            "client_secret": client_secret,
            "refresh_token": refresh_token,
            "grant_type": "refresh_token",
        },
        timeout=30,
    )
    if resp.status_code >= 400:
        raise RuntimeError(f"YouTube OAuth2 token refresh failed ({resp.status_code}): {resp.text[:500]}")
    tok = str(resp.json().get("access_token") or "").strip()
    if not tok:
        raise RuntimeError("YouTube OAuth2 response missing access_token")
    return tok


def youtube_api_request(
    session: requests.Session,
    auth: dict[str, str],
    method: str,
    endpoint: str,
    body: dict[str, Any] | None = None,
) -> tuple[int, dict[str, Any]]:
    if auth["mode"] == "oauth":
        headers = {
            "Authorization": f"Bearer {auth['token']}",
            "Accept": "application/json",
        }
        if body is not None:
            headers["Content-Type"] = "application/json; charset=UTF-8"
        resp = session.request(method, endpoint, headers=headers, json=body, timeout=45)
        try:
            data = resp.json() if resp.text.strip() else {}
        except Exception:
            data = {"raw": resp.text}
        return resp.status_code, data if isinstance(data, dict) else {"raw": data}
    return composio_proxy(session, auth["comp_key"], method, endpoint, body=body)


def _load_comp_key(use_local_creds: bool) -> str:
    key = (
        os.environ.get("YOUTUBE_COMPOSIO_API_KEY")
        or os.environ.get("COMPOSIO_API_KEY")
        or ""
    ).strip()
    if key:
        return key
    if use_local_creds:
        creds_path = Path(os.environ.get("MWN_LOCAL_CREDS_PATH", "CREDENTIALS_LOCAL.md"))
        if creds_path.exists():
            txt = creds_path.read_text(encoding="utf-8")
            m = re.search(r"Consumer API Key[^\n]*?:\s*`([^`]+)`", txt)
            if m:
                return m.group(1).strip()
    raise RuntimeError(
        "Missing COMPOSIO_API_KEY / YOUTUBE_COMPOSIO_API_KEY. "
        "Set env var or pass --use-local-creds."
    )


def composio_proxy(
    session: requests.Session,
    comp_key: str,
    method: str,
    endpoint: str,
    body: dict[str, Any] | None = None,
) -> tuple[int, dict[str, Any]]:
    args: dict[str, Any] = {
        "toolkit_slug": "youtube",
        "method": method,
        "endpoint": endpoint,
    }
    if body is not None:
        args["parameters"] = [
            {
                "name": "Content-Type",
                "type": "header",
                "value": "application/json; charset=UTF-8",
            }
        ]
        args["body"] = body

    resp = session.post(
        COMPOSIO_MCP_URL,
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "COMPOSIO_PROXY_EXECUTE", "arguments": args},
        },
        headers={
            "x-consumer-api-key": comp_key,
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "User-Agent": "MWN-YouTube-Metadata-Fix/1.0",
        },
        timeout=45,
    )
    if resp.status_code >= 400:
        raise RuntimeError(f"Composio MCP HTTP {resp.status_code}: {resp.text[:500]}")

    parsed: dict[str, Any] | None = None
    for line in resp.text.splitlines():
        if line.startswith("data: "):
            parsed = json.loads(line[6:])
            break
    if parsed is None:
        parsed = resp.json()
    try:
        txt = parsed.get("result", {}).get("content", [{}])[0].get("text")
        if isinstance(txt, str) and txt.strip():
            parsed = json.loads(txt)
    except Exception:
        pass

    proxy_data = parsed.get("data") or {}
    status = int(proxy_data.get("status") or 0)
    data = proxy_data.get("data") or {}
    return status, data if isinstance(data, dict) else {"raw": data}


def _is_quota_exceeded(status: int, body: dict[str, Any]) -> bool:
    if status != 403:
        return False
    err = body.get("error") or {}
    for item in err.get("errors") or []:
        if item.get("reason") == "quotaExceeded":
            return True
    return "quota" in str(err.get("message") or "").lower()


def _summarize_video(v: dict[str, Any]) -> dict[str, Any]:
    sn = v.get("snippet") or {}
    st = v.get("status") or {}
    return {
        "id": v.get("id"),
        "title": sn.get("title"),
        "categoryId": sn.get("categoryId"),
        "defaultLanguage": sn.get("defaultLanguage"),
        "defaultAudioLanguage": sn.get("defaultAudioLanguage"),
        "privacyStatus": st.get("privacyStatus"),
        "selfDeclaredMadeForKids": st.get("selfDeclaredMadeForKids"),
        "containsSyntheticMedia": st.get("containsSyntheticMedia"),
    }


def main() -> int:
    ap = argparse.ArgumentParser(
        description="Inspect and fix YouTube video language & containsSyntheticMedia metadata."
    )
    ap.add_argument("--video-ids", default=DEFAULT_VIDEO_IDS)
    ap.add_argument("--default-language", default="en-US")
    ap.add_argument("--default-audio-language", default="en-US")
    ap.add_argument("--category-id", default="25")
    ap.add_argument(
        "--contains-synthetic-media",
        choices=["false", "true"],
        default="false",
    )
    ap.add_argument("--use-local-creds", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    target_synth = args.contains_synthetic_media == "true"
    session = requests.Session()
    oauth_creds = _load_youtube_oauth_creds(args.use_local_creds)
    if oauth_creds:
        print("[AUTH] Using direct Google OAuth2")
        auth: dict[str, str] = {
            "mode": "oauth",
            "token": get_youtube_access_token(session, *oauth_creds),
        }
    else:
        print("[AUTH] Falling back to Composio proxy")
        auth = {"mode": "composio", "comp_key": _load_comp_key(args.use_local_creds)}

    list_ep = (
        f"https://www.googleapis.com/youtube/v3/videos"
        f"?part=snippet,status&id={args.video_ids}"
    )
    st, body = youtube_api_request(session, auth, "GET", list_ep)
    if _is_quota_exceeded(st, body):
        print(
            "[QUOTA] YouTube Data API v3 returned 403 quotaExceeded. "
            "Daily quota resets at 00:00 PT (08:00 UTC / 15:00 VN). "
            "Retry this command after reset."
        )
        return 2
    if st != 200:
        raise RuntimeError(f"videos.list failed (status={st}): {json.dumps(body)[:600]}")

    items = body.get("items") or []
    if not items:
        raise RuntimeError(f"No videos returned for ids={args.video_ids}")

    updated_any = False
    for v in items:
        vid = v.get("id")
        sn = v.get("snippet") or {}
        st_obj = v.get("status") or {}
        summary = _summarize_video(v)
        print(f"[BEFORE] {json.dumps(summary, ensure_ascii=False)}")

        needs_update = (
            sn.get("defaultLanguage") != args.default_language
            or sn.get("defaultAudioLanguage") != args.default_audio_language
            or not sn.get("categoryId")
            or st_obj.get("containsSyntheticMedia") is not target_synth
        )
        if not needs_update:
            print(f"[SKIP] {vid} already matches target metadata.")
            continue
        if args.dry_run:
            print(f"[DRY-RUN] Would update {vid}.")
            continue

        new_snippet: dict[str, Any] = {
            "title": sn.get("title") or "",
            "description": sn.get("description") or "",
            "categoryId": sn.get("categoryId") or args.category_id,
            "defaultLanguage": args.default_language,
            "defaultAudioLanguage": args.default_audio_language,
        }
        if sn.get("tags") is not None:
            new_snippet["tags"] = sn.get("tags")

        new_status: dict[str, Any] = {
            "privacyStatus": st_obj.get("privacyStatus") or "public",
            "selfDeclaredMadeForKids": bool(st_obj.get("selfDeclaredMadeForKids", False)),
            "containsSyntheticMedia": target_synth,
        }
        for opt_key in ("embeddable", "license", "publicStatsViewable"):
            if opt_key in st_obj:
                new_status[opt_key] = st_obj[opt_key]

        upd_st, upd_body = youtube_api_request(
            session,
            auth,
            "PUT",
            "https://www.googleapis.com/youtube/v3/videos?part=snippet,status",
            body={
                "id": vid,
                "snippet": new_snippet,
                "status": new_status,
            },
        )
        if _is_quota_exceeded(upd_st, upd_body):
            print(
                "[QUOTA] YouTube Data API v3 returned 403 quotaExceeded during videos.update. "
                "Retry after 00:00 PT (08:00 UTC / 15:00 VN)."
            )
            return 2
        if upd_st != 200:
            raise RuntimeError(
                f"videos.update failed for {vid} (status={upd_st}): {json.dumps(upd_body)[:600]}"
            )
        updated_any = True
        print(f"[UPDATED] {vid} successfully updated.")

    if updated_any and not args.dry_run:
        st2, body2 = youtube_api_request(session, auth, "GET", list_ep)
        if st2 == 200:
            for v in body2.get("items") or []:
                print(f"[AFTER] {json.dumps(_summarize_video(v), ensure_ascii=False)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
