# MWN Multi-Channel Drive-Queue & Social Automation Studio

Orchestrates automated **Google Drive Queue** publishing, cross-platform social distribution, engagement, and analytics for **The Meridian Wire (`https://mwnwire.live/`)**:

- **3 Active Facebook Fanpages** (100% Drive Queue — see [`channels.json`](channels.json) & [`OPERATIONS_PLAYBOOK.md`](OPERATIONS_PLAYBOOK.md)):
  - `mwnd` (**MWN Dispatch**, `acc2`): Dual-publishes 9:16 Shorts from `MWN_YouTube_Queue` to YouTube (`@mwnwire`) & Facebook (`scripts/youtube_queue_publisher.py`).
  - `fw` (**Folded World**, `acc2`): Dual-publishes 2.5D papercraft explainers from `FoldedWorld_Queue` to YouTube (`@FoldedWorldv1`) & Facebook (`scripts/folded_world_queue_publisher.py`).
  - `sigd` (**Signal Desk**, `acc3`): Publishes 9:16 Shorts from `SignalDesk_Queue` to Facebook (`scripts/signal_desk_publisher.py`), skipping cleanly when the queue is empty.
- **Instagram (`@mwnwire`)**: Syncs top reels from Folded World & MWN Dispatch (`scripts/post_instagram.py`).
- **Bluesky (`@mwnwire.live`) & Telegram (`@mwnwire`)**: News link cards, outreach replies, and instant dispatches (`scripts/post_bluesky.py`, `scripts/bsky_outreach_reply.py`, `scripts/post_telegram.py`).
- **Engagement & Analytics**: Selective auto-reply (`scripts/auto_reply.py`), 6–12h follow-up Comment #2 (`scripts/followup_comment2.py`), GA4/GSC/GoatCounter + FB Dashboard sync (`scripts/update_dashboard.py`, `scripts/update_web_health.py`), and Top-3 optimization (`scripts/analyze_top3.py`).

## Local Setup & Verification
```bash
pip install -r requirements.txt
python scripts/check_undefined_names.py scripts tests
python -m unittest discover -s tests -v
python scripts/harness_ledger.py --check
```
