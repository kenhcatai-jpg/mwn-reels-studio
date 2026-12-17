#!/usr/bin/env python3
"""
Shared Composio multi-account authentication, live Graph API page_id resolution,
and dual-cluster posted_reels log helpers.
"""
import argparse
import hashlib
import json
import os
import urllib.request
from pathlib import Path

COMP_URL = "https://connect.composio.dev/mcp"
UA = "Mozilla/5.0 (compatible; Google-Agent; +https://developers.google.com/crawling/docs/crawlers-fetchers/google-agent)"


def resolve_composio_key(ch_cfg: dict | None) -> str:
    """Resolve the Composio API key for a channel (fail-closed: never fall back across clusters)."""
    cfg = ch_cfg if isinstance(ch_cfg, dict) else {}
    grp = str(cfg.get("account_group") or "acc1").strip().lower()
    if grp == "acc3":
        return os.environ.get("COMPOSIO_API_KEY_ACC3", "").strip()
    if grp == "acc2":
        return os.environ.get("COMPOSIO_API_KEY_ACC2", "").strip()
    env_name = str(cfg.get("composio_key_env") or "COMPOSIO_API_KEY").strip() or "COMPOSIO_API_KEY"
    return os.environ.get(env_name, "").strip()


def get_posted_log_path(account_group: str = "acc1", data_dir: Path = Path("data")) -> Path:
    grp = str(account_group or "acc1").strip().lower()
    if grp == "acc3":
        return data_dir / "posted_reels_acc3.json"
    if grp == "acc2":
        return data_dir / "posted_reels_acc2.json"
    return data_dir / "posted_reels.json"


def _read_json_list(path: Path) -> list[dict]:
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return [x for x in data if isinstance(x, dict)] if isinstance(data, list) else []
    except Exception:
        return []


def load_all_posted_reels(data_dir: Path = Path("data")) -> list[dict]:
    """Load and merge posted_reels.json + posted_reels_acc2.json + posted_reels_acc3.json, deduplicated and sorted by posted_at."""
    items = (
        _read_json_list(data_dir / "posted_reels.json")
        + _read_json_list(data_dir / "posted_reels_acc2.json")
        + _read_json_list(data_dir / "posted_reels_acc3.json")
    )
    seen: set[tuple[str, str, str]] = set()
    merged: list[dict] = []
    for it in items:
        key = (
            str(it.get("channel") or "").strip().lower(),
            str(it.get("post_id") or "").strip(),
            str(it.get("posted_at") or "").strip(),
        )
        if key in seen:
            continue
        seen.add(key)
        merged.append(it)
    merged.sort(key=lambda x: str(x.get("posted_at") or ""))
    return merged


def _post_mcp(comp_key: str, tool_name: str, arguments: dict) -> dict:
    payload = json.dumps({
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": tool_name, "arguments": arguments},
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
    with urllib.request.urlopen(req, timeout=30) as r:
        raw = r.read().decode("utf-8", errors="ignore")
    for line in raw.splitlines():
        if line.startswith("data: "):
            return json.loads(line[6:])
    try:
        return json.loads(raw)
    except Exception:
        return {}


def resolve_managed_pages(comp_key: str, fields: str = "id,name,link,category") -> list[dict]:
    """Fetch all managed Facebook Pages (with cursor pagination) for a given Composio key."""
    if not comp_key:
        return []
    pages: list[dict] = []
    after: str | None = None
    for _ in range(10):
        args: dict = {"fields": fields, "limit": 100}
        if after:
            args["after"] = after
        res = _post_mcp(
            comp_key,
            "COMPOSIO_MULTI_EXECUTE_TOOL",
            {"tools": [{"tool_slug": "FACEBOOK_LIST_MANAGED_PAGES", "arguments": args}]},
        )
        txt = res.get("result", {}).get("content", [{}])[0].get("text", "{}")
        try:
            parsed = json.loads(txt) if isinstance(txt, str) else txt
        except Exception:
            parsed = {}
        results = (parsed.get("data") or {}).get("results") or []
        if not results:
            break
        resp = results[0].get("response") or {}
        data_block = resp.get("data")
        if isinstance(data_block, dict) and isinstance(data_block.get("data"), list):
            rows = [p for p in data_block["data"] if isinstance(p, dict)]
            pages.extend(rows)
            paging = data_block.get("paging") or {}
            nxt = (paging.get("cursors") or {}).get("after")
            if not nxt or not paging.get("next") or not rows:
                break
            after = nxt
        elif isinstance(data_block, list):
            pages.extend([p for p in data_block if isinstance(p, dict)])
            break
        else:
            break
    return pages


def resolve_live_page_id(comp_key: str, ch_cfg: dict | None, cache: dict | None = None) -> str:
    """
    Return the verified Graph API page_id for a channel.
    When page_id_verified is False, automatically resolves the Graph API page_id
    by matching page name or profile link via FACEBOOK_LIST_MANAGED_PAGES.
    """
    cfg = ch_cfg if isinstance(ch_cfg, dict) else {}
    pid = str(cfg.get("page_id") or "").strip()
    if cfg.get("page_id_verified", True) or not comp_key:
        return pid

    key_hash = hashlib.sha256(comp_key.encode("utf-8")).hexdigest()[:12]
    name_target = str(cfg.get("name") or "").strip().lower()
    cache_key = (key_hash, name_target or pid)
    if cache is not None and cache_key in cache:
        return cache[cache_key]

    pages_cache_key = (key_hash, "__all_pages__")
    pages = cache.get(pages_cache_key) if cache is not None else None
    if pages is None:
        try:
            pages = resolve_managed_pages(comp_key)
        except Exception as e:
            print(f"[AUTH][WARN] Failed to list managed pages for {cfg.get('name', pid)}: {type(e).__name__}: {e}")
            pages = []
        if cache is not None:
            cache[pages_cache_key] = pages

    resolved = pid
    for p in pages:
        pname = str(p.get("name") or "").strip().lower()
        plink = str(p.get("link") or "").strip()
        p_id = str(p.get("id") or "").strip()
        if p_id and ((name_target and pname == name_target) or (pid and pid in plink)):
            resolved = p_id
            if resolved != pid:
                print(f"[AUTH] Resolved live Graph API page_id for {cfg.get('name', pid)}: {resolved}")
            break

    if cache is not None:
        cache[cache_key] = resolved
    return resolved


def inspect_composio_cluster(comp_key: str, target_name: str = "") -> dict:
    """Read-only inspection of Composio Facebook connection health and managed pages (never requests or logs tokens)."""
    if not comp_key:
        return {"ok": False, "error": "missing_composio_key", "connections": [], "pages": [], "target_match": None}

    connections: list[dict] = []
    try:
        search_res = _post_mcp(
            comp_key,
            "COMPOSIO_SEARCH_TOOLS",
            {"queries": [{"use_case": "list facebook pages managed by user"}]},
        )
        txt = search_res.get("result", {}).get("content", [{}])[0].get("text", "{}")
        parsed = json.loads(txt) if isinstance(txt, str) else txt
        statuses = (parsed.get("data") or {}).get("toolkit_connection_statuses") or []
        for st in statuses:
            if not isinstance(st, dict):
                continue
            accts = []
            for a in st.get("accounts") or []:
                if not isinstance(a, dict):
                    continue
                ui = a.get("user_info") if isinstance(a.get("user_info"), dict) else {}
                accts.append({
                    "connection_id": str(a.get("id") or ""),
                    "status": str(a.get("status") or ""),
                    "created_at": str(a.get("created_at") or ""),
                    "is_default": bool(a.get("is_default", False)),
                    "account_type": str(a.get("account_type") or ""),
                    "user_name": str(ui.get("name") or ""),
                    "user_id": str(ui.get("id") or ""),
                })
            connections.append({
                "toolkit": str(st.get("toolkit") or ""),
                "has_active_connection": bool(st.get("has_active_connection", False)),
                "status_message": str(st.get("status_message") or ""),
                "accounts": accts,
            })
    except Exception as exc:
        connections.append({"toolkit": "facebook", "error": f"{type(exc).__name__}: {exc}"})

    pages = resolve_managed_pages(comp_key)
    safe_pages = [
        {
            "id": str(p.get("id") or ""),
            "name": str(p.get("name") or ""),
            "category": str(p.get("category") or ""),
            "link": str(p.get("link") or ""),
        }
        for p in pages
        if isinstance(p, dict) and p.get("id")
    ]

    target_norm = target_name.strip().lower()
    target_match = None
    if target_norm:
        for p in safe_pages:
            if p["name"].strip().lower() == target_norm:
                target_match = dict(p)
                break
        if target_match is None:
            for p in safe_pages:
                if target_norm in p["name"].strip().lower():
                    target_match = dict(p)
                    break

    if target_match and target_match.get("id"):
        try:
            det_res = _post_mcp(
                comp_key,
                "COMPOSIO_MULTI_EXECUTE_TOOL",
                {
                    "tools": [{
                        "tool_slug": "FACEBOOK_GET_PAGE_DETAILS",
                        "arguments": {
                            "page_id": target_match["id"],
                            "fields": "id,name,category,fan_count,followers_count,is_published,verification_status,link",
                        },
                    }]
                },
            )
            txt = det_res.get("result", {}).get("content", [{}])[0].get("text", "{}")
            parsed = json.loads(txt) if isinstance(txt, str) else txt
            r0 = ((parsed.get("data") or {}).get("results") or [{}])[0]
            resp = r0.get("response") or {}
            ddata = resp.get("data") if isinstance(resp.get("data"), dict) else {}
            target_match["token_health_ok"] = bool(resp.get("successful") and ddata.get("id"))
            target_match["is_published"] = ddata.get("is_published")
            target_match["fan_count"] = ddata.get("fan_count")
            target_match["followers_count"] = ddata.get("followers_count")
            target_match["verification_status"] = ddata.get("verification_status")
            if resp.get("error"):
                target_match["detail_error"] = str(resp.get("error"))[:240]
        except Exception as exc:
            target_match["token_health_ok"] = False
            target_match["detail_error"] = f"{type(exc).__name__}: {exc}"

    return {
        "ok": True,
        "connections": connections,
        "pages_count": len(safe_pages),
        "pages": safe_pages,
        "target_name": target_name,
        "target_match": target_match,
    }


def main():
    ap = argparse.ArgumentParser(description="Composio multi-account helper")
    ap.add_argument("--list-pages", action="store_true", help="List managed Facebook Pages for --env")
    ap.add_argument("--inspect", action="store_true", help="Inspect Composio connection status and managed pages (JSON)")
    ap.add_argument("--target-name", default="", help="Optional Fanpage name to verify token health in --inspect")
    ap.add_argument("--env", default="COMPOSIO_API_KEY_ACC2", help="Env var name holding Composio API key")
    args = ap.parse_args()

    if args.inspect:
        comp_key = os.environ.get(args.env, "").strip()
        if not comp_key:
            raise SystemExit(f"Environment variable {args.env} is empty or unset.")
        report = inspect_composio_cluster(comp_key, target_name=args.target_name)
        print(json.dumps(report, indent=2, ensure_ascii=False))
        return

    if args.list_pages:
        comp_key = os.environ.get(args.env, "").strip()
        if not comp_key:
            raise SystemExit(f"Environment variable {args.env} is empty or unset.")
        pages = resolve_managed_pages(comp_key)
        if not pages:
            print(f"No managed pages returned for {args.env}.")
            return
        for p in pages:
            print(f"id={p.get('id')} | name={p.get('name')} | link={p.get('link')}")


if __name__ == "__main__":
    main()
