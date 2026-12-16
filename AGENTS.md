# AGENTS.md — Mandatory Engineering & Operations Instructions

Before editing any script, workflow, template, or data schema in `kenhcatai-jpg/mwn-reels-studio` or `kenhcatai-jpg/kenhcatai-jpg.github.io`, you **MUST** read:

1. `OPERATIONS_PLAYBOOK.md` (located at the root of `mwn-reels-studio`)

2. `data/ops_rules.json` (machine-readable operational thresholds and Gemini prompt rules)

## Non-Negotiable Rules (Auto-Reject if Violated)

1. **Strict Brand-Group Auth Isolation (Fail-Closed)**:

   * Never fall back across brand groups (`COMPOSIO_API_KEY_ACC3` / `COMPOSIO_API_KEY_ACC2` / `COMPOSIO_API_KEY`).

   * Never inject `COMPOSIO_API_KEY` (Group 1, paused until `2027-01-12`) into `daily-reels-acc2.yml` (Group 2) or `daily-reels-acc3.yml` (Group 3, active).

   * **Instagram `@mwnwire` & Google Drive Exception (Not Linked to `acc1` Meta)**: Instagram `@mwnwire` (`instagram-2x-daily.yml`, `post_instagram.py`, `auto_reply.py`) and Google Drive (`GDRIVE_COMPOSIO_API_KEY`) only share the `COMPOSIO_API_KEY` workspace for OAuth hosting and are **NOT** linked to Cluster 1 (`acc1`) Facebook profiles/pages or Meta Accounts Center. Pausing `acc1` must **never** pause Instagram; only `clusters.instagram` in `data/ops_rules.json` controls Instagram pause state.

2. **Pre-Render `live_pid` Guard**:

   * Always check `if not live_pid and not args.dry_run: continue` right after `resolve_live_page_id()` before rendering any video.

3. **Separated State Logs & Zero Write-Back**:

   * `acc1` writes only to `data/posted_reels.json` (paused until `2027-01-12`); `acc2` writes only to `data/posted_reels_acc2.json`; `acc3` writes only to `data/posted_reels_acc3.json`.

   * Shared scripts (`followup_comment2.py`, `auto_reply.py`) read both logs via `load_all_posted_reels()` but must **never** write back into `posted_reels*.json`.

4. **Data Schema & Zero-Overwrite Protection**:

   * `data/post_snapshots.json` uses `"latest_lifetime"` and `"prev_day_lifetime"` (never assume `"latest"` alone).

   * `update_dashboard.py` must keep the `(25, 15, 10)` post-fetch fallback and never overwrite positive metrics/followers with `0` on API errors.

5. **Hard Niche Filters & Brand Hygiene**:

   * Every satellite channel (`sd`, `msp`, `am`, `sr`, `ed`, `ss`, `cc`, `hg`, `pc`) must enforce its hard niche filter inside `passes_channel_hard_filter()` (covering both `ai_queue.json` and `news.json`).

   * Satellite channels (`ck != "mwn"`) must never reference `MWN`, `Meridian World News`, `mwnwire`, or `BREAKING` in scripts, lower-thirds, captions, or replies.

   * `elesurvivor.com` links are strictly restricted to readiness/weather/grid posts (`allow_gear = True`).

6. **Git Safety & Verification**:

   * Every workflow committing to `main` must use a retry loop with `git pull --rebase --autostash origin main`.

   * Always run `python3 -m py_compile scripts/*.py` (and `_validate_disjoint_bgm_pools()` if touching `render_reel.py` or `channels.json`) before pushing.

7. **No Unapproved SEO Volume Changes**:

   * Never auto-increase daily web article publishing caps without explicit owner approval based on the daily 9:00 AM audit.