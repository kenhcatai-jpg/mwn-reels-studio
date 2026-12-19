#!/usr/bin/env python3
"""
Stdlib-only UTM URL helpers for MWN social publishers and follow-up scripts.
"""

from __future__ import annotations

import re
import urllib.parse


def ensure_utm(url: str, source: str, medium: str, campaign: str, overwrite: bool = False) -> str:
    clean = re.sub(r"[.,!?;:]+$", "", (url or "").strip())
    if not clean:
        return ""
    if not overwrite and "utm_source=" in clean.lower():
        return clean
    parsed = urllib.parse.urlparse(clean)
    q = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
    q["utm_source"] = [source]
    q["utm_medium"] = [medium]
    q["utm_campaign"] = [campaign]
    return urllib.parse.urlunparse(parsed._replace(query=urllib.parse.urlencode(q, doseq=True)))


def normalize_utm_slug(raw: str, fallback: str = "episode", max_len: int = 64) -> str:
    """Normalize an episode or folder identifier into a safe lowercase utm_campaign slug."""
    cleaned = re.sub(r"[^a-z0-9_-]+", "_", (raw or "").strip().lower())
    cleaned = re.sub(r"_+", "_", cleaned).strip("_-")
    if len(cleaned) > max_len:
        cleaned = cleaned[:max_len].rstrip("_-")
    return cleaned or fallback


def build_fb_utm_url(
    url: str,
    channel: str,
    medium: str,
    episode_slug: str = "",
    overwrite: bool = True,
) -> str:
    """Build canonical FB UTM URL: utm_source=fb_<channel>&utm_medium=comment1|comment2&utm_campaign=<episode_slug>."""
    med = (medium or "").strip().lower()
    if med not in ("comment1", "comment2"):
        raise ValueError(f"Unsupported FB UTM medium {medium!r}; expected 'comment1' or 'comment2'.")
    ch = re.sub(r"^fb_", "", (channel or "").strip().lower())
    source = f"fb_{ch}"
    campaign = normalize_utm_slug(episode_slug, fallback=ch or "episode")
    return ensure_utm(url, source=source, medium=med, campaign=campaign, overwrite=overwrite)
