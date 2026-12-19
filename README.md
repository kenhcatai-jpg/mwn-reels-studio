# MWN Multi-Channel Drive-Queue & Social Automation Studio

Orchestrates automated **Google Drive Queue** publishing, cross-platform social distribution, engagement, and analytics for **The Meridian Wire (`https://mwnwire.live/`)**:

- **3 Active Facebook Fanpages** (100% Drive Queue — see [`channels.json`](channels.json) & [`OPERATIONS_PLAYBOOK.md`](OPERATIONS_PLAYBOOK.md)):
  - `fw` (**Folded World**, `acc2` exclusive): Dual-publishes 2.5D papercraft explainers from `FoldedWorld_Queue` to YouTube (`@FoldedWorldv1`) & Facebook (`scripts/folded_world_queue_publisher.py`).
  - `sigd` (**Signal Desk**, `acc3`): Publishes 9:16 Shorts from `SignalDesk_Queue` to Facebook (`scripts/signal_desk_publisher.py`), skipping cleanly when the queue is empty.
  - `geogrid` (**GeoGrid**, `acc3`): Publishes Diegetic 3D Map Shorts from `GeoGrid_Queue` to Facebook (`scripts/geogrid_publisher.py`).
- **YouTube (`@mwnwire`)**: Publishes 16:9 Longform (uncapped) + 9:16 Shorts (capped at `2/day` VN time) from `MWN_YouTube_Queue` (`scripts/youtube_queue_publisher.py`, `2x/day` at `08:00, 22:00 VN`, `platform="yt"` only, plus IG source queue sync; FB `mwnd` permanently retired `2026-12-20`).
- **Instagram (`@mwnwire`)**: Syncs top reels from Folded World & `MWN_YouTube_Queue` (`scripts/post_instagram.py`).
- **Bluesky (`@mwnwire.live`) & Telegram (`@mwnwire`)**: News link cards, outreach replies, and instant dispatches (`scripts/post_bluesky.py`, `scripts/bsky_outreach_reply.py`, `scripts/post_telegram.py`).
- **Engagement & Analytics**: Selective auto-reply (`scripts/auto_reply.py`), 6–12h follow-up Comment #2 (`scripts/followup_comment2.py`), GA4/GSC/GoatCounter + FB Dashboard sync (`scripts/update_dashboard.py`, `scripts/update_web_health.py`), and Top-3 optimization (`scripts/analyze_top3.py`).

## Local Setup & Verification
```bash
pip install -r requirements.txt
python scripts/check_undefined_names.py scripts tests
python -m unittest discover -s tests -v
python scripts/harness_ledger.py --check
```
