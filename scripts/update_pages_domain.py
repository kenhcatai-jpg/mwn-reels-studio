#!/usr/bin/env python3
"""
One-shot helper to update website, about, and description for all 5 Facebook Fanpages
to the new custom domain https://mwnwire.live/ (plus https://elesurvivor.com/) via Composio MCP.
Uses the existing COMPOSIO_API_KEY from GitHub Secrets.
"""
import json
import os
import urllib.request

UA = "Mozilla/5.0 (compatible; Google-Agent; +https://developers.google.com/crawling/docs/crawlers-fetchers/google-agent)"
COMP_URL = "https://connect.composio.dev/mcp"

PAGES = [
    {
        "page_id": "1531460410046280",
        "name": "Meridian World News",
        "website": "https://mwnwire.live/",
        "about": "Independent U.S. & global news briefings, geopolitics, business, and verified photojournalism — live at mwnwire.live.",
        "description": "Meridian World News delivers fast, clear U.S. and global news briefings across geopolitics, business, tech, and climate. Full reports: https://mwnwire.live/ | Preparedness gear partner: https://elesurvivor.com/",
    },
    {
        "page_id": "1484406524758332",
        "name": "US Frontline Dispatch",
        "website": "https://mwnwire.live/",
        "about": "Breaking U.S. severe weather, infrastructure, national security & emergency readiness briefings — mwnwire.live.",
        "description": "US Frontline Dispatch tracks extreme weather, grid & security alerts, and practical 72-hour readiness across America. Full briefings: https://mwnwire.live/ | Official gear store: https://elesurvivor.com/",
    },
    {
        "page_id": "1375529128986682",
        "name": "American Grid Watch",
        "website": "https://mwnwire.live/",
        "about": "US power grid, energy prices, severe weather & outage readiness briefings — mwnwire.live.",
        "description": "American Grid Watch tracks U.S. grid reliability, utility costs, outages, and practical resilience. Full briefings: https://mwnwire.live/ | Preparedness gear: https://elesurvivor.com/",
    },
    {
        "page_id": "1489084377623417",
        "name": "American Tech Wire",
        "website": "https://mwnwire.live/",
        "about": "Breaking AI, semiconductors, Big Tech, cybersecurity & US innovation news — mwnwire.live.",
        "description": "American Tech Wire delivers fast U.S. technology, AI, chip war, and cybersecurity briefings. Full reports: https://mwnwire.live/",
    },
    {
        "page_id": "1382397188299767",
        "name": "MWN Daily",
        "website": "https://mwnwire.live/",
        "about": "Daily US & world headlines, economy shifts, and breaking news in 60 seconds. mwnwire.live | Contact: contact@mwnwire.live",
        "description": "MWN Daily delivers fast 60-second U.S. & world headlines, economy shifts, and breaking news updates every day. Full stories: https://mwnwire.live/ | Contact: contact@mwnwire.live",
    },
]


def mcp_exec(comp_key: str, tool_slug: str, arguments: dict):
    payload = json.dumps({
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": "COMPOSIO_MULTI_EXECUTE_TOOL", "arguments": {"tools": [{"tool_slug": tool_slug, "arguments": arguments}]}}
    }).encode("utf-8")
    req = urllib.request.Request(COMP_URL, data=payload, method="POST", headers={
        "x-consumer-api-key": comp_key,
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
        "User-Agent": UA,
    })
    with urllib.request.urlopen(req, timeout=30) as r:
        raw = r.read().decode("utf-8", errors="ignore")
    for line in raw.splitlines():
        if line.startswith("data: "):
            d = json.loads(line[6:])
            return json.loads(d["result"]["content"][0]["text"])
    return {}


def main():
    comp_key = os.environ.get("COMPOSIO_API_KEY", "").strip()
    if not comp_key:
        raise SystemExit("COMPOSIO_API_KEY is required")
    for p in PAGES:
        res = mcp_exec(comp_key, "FACEBOOK_UPDATE_PAGE_SETTINGS", {
            "page_id": p["page_id"],
            "website": p["website"],
            "about": p["about"],
            "description": p["description"],
        })
        ok = res.get("data", {}).get("results", [{}])[0].get("response", {}).get("successful", False)
        print(f"[PAGE] {p['name']} ({p['page_id']}): updated={ok}")


if __name__ == "__main__":
    main()
