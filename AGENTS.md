# AGENTS.md — Mandatory Engineering & Operations Instructions

Before editing any script, workflow, template, or data schema — or diagnosing any regression — in `kenhcatai-jpg/mwn-reels-studio` or `kenhcatai-jpg/kenhcatai-jpg.github.io`, you **MUST** read:

1. `graphify-out/GRAPH_REPORT.md` (verify `Built from commit:` vs `git rev-parse --short HEAD`, and query `graphify-out/graph.json` for cross-file callers/imports/private-helper couplings of every file you touch).
2. `OPERATIONS_PLAYBOOK.md` (located at the root of `mwn-reels-studio`).
3. `data/ops_rules.json` (machine-readable operational thresholds, cluster state, and Gemini prompt rules).

## Non-Negotiable Rules (Auto-Reject if Violated)

1. **High Blast-Radius Modules (Check `graphify-out/graph.json` First)**:
   * `scripts/drive_queue_common.py`, `scripts/composio_auth.py`, `scripts/ops_rules.py`, `scripts/signal_desk_publisher.py` (NOTE: `scripts/geogrid_publisher.py` imports/calls private helpers `_load_json_safe`, `_norm_title`, `_parse_iso_dt`, `_strip_url_tracking`, `_topic_keywords` from it), and `scripts/youtube_queue_publisher.py`.
   * Never rename or change signatures of shared helpers without updating and testing every cross-file caller listed in `graph.json`.

2. **Strict Brand-Group Auth Isolation (Fail-Closed)**:
   * Never fall back across brand groups (`COMPOSIO_API_KEY_ACC3` / `COMPOSIO_API_KEY_ACC2` / `COMPOSIO_API_KEY`).
   * **Active Clusters**:
     - `acc2` (`COMPOSIO_API_KEY_ACC2`): exclusively `fw` (`folded-world-queue.yml`). (`mwnd` / `1655842717605731` permanently retired `2026-12-20`; `youtube_queue_publisher.yml` / cron `9037938` now runs `2x/day` at `08:00, 22:00 VN` publishing YouTube `@mwnwire` only: 16:9 Longform normal + 9:16 Shorts capped at `2/day` + IG source queue sync.)
     - `acc3` (`COMPOSIO_API_KEY_ACC3`, connection `facebook_hummer-okee`): `sigd` (`signal-desk-daily.yml`) and `geogrid` (`geogrid-daily.yml`).
   * **Retired Cluster (`acc1`)**: Facebook pages `mwn`, `atw`, `msp`, `sd` and legacy stock satellites (`am`, `sr`, `ed`, `ss`, `hg`, `pc`, `cc`) are permanently retired. Legacy workflows (`daily-reels-*.yml`, `render_reel.py`, `auto_pipeline.py`) are deleted.
   * **Instagram `@mwnwire` & Google Drive Exception**: Instagram `@mwnwire` (`instagram-2x-daily.yml`, `post_instagram.py`, `auto_reply.py`) and Google Drive (`GDRIVE_COMPOSIO_API_KEY`) only share `COMPOSIO_API_KEY` for OAuth hosting and are **NOT** linked to `acc1` Facebook profiles/pages or Meta Accounts Center. Gate Instagram strictly via `clusters.instagram` in `data/ops_rules.json`.

3. **Drive-Queue-Only Flagships & Pre-Publish Guards**:
   * All 3 active FB flagships (`fw`, `sigd`, `geogrid`) publish strictly from Google Drive queues and exit cleanly when their queue is empty; never re-introduce synthetic B-roll/TTS fallbacks. (`MWN_YouTube_Queue` publishes YouTube `@mwnwire` only, `2x/day` at `08:00, 22:00 VN`, with 16:9 Longform normal & 9:16 Shorts capped at `2/day`.)
   * Keep `live_pid` resolution checks intact before publishing.

4. **Separated State Logs & Zero Write-Back**:
   * `acc2` writes only to `data/posted_reels_acc2.json`; `acc3` writes only to `data/posted_reels_acc3.json`.
   * Shared scripts (`followup_comment2.py`, `auto_reply.py`) read both logs via `load_all_posted_reels()` but must **never** write back into `posted_reels*.json`.

5. **Data Schema & Zero-Overwrite Protection**:
   * `data/post_snapshots.json` uses `"latest_lifetime"` and `"prev_day_lifetime"` (never assume `"latest"` alone).
   * `update_dashboard.py` must keep the `(25, 15, 10)` post-fetch fallback and never overwrite positive metrics/followers with `0` on API errors.

6. **Brand Hygiene & Monetization Guardrails**:
   * Independent channels (`fw`, `sigd`, `geogrid`) must never reference `MWN`, `Meridian World News`, `mwnwire`, or `BREAKING` in captions, titles, or replies. (`mwnd` permanently retired `2026-12-20`.)
   * Keep Reel captions URL-free; place links only in delayed Comment #1 / Comment #2.
   * `elesurvivor.com` links are strictly restricted to readiness/weather/grid posts (`allow_gear = True`).

7. **Git Safety, Pre-Push Verification & Workflow Sync**:
   * Every workflow committing to `main` must use `merge_json_logs.py` (when sharing JSON state) and a retry loop with `git pull --rebase --autostash origin main`.
   * Before pushing any `.py` edit, run:
     - `python scripts/check_undefined_names.py scripts tests`
     - `python -m unittest discover -s tests`
     - `python scripts/harness_ledger.py --check`
   * Whenever workflow `inputs` / `choice` values change, cross-check `extendedData.body` on every matching `cron-job.org` job.

8. **No Unapproved SEO Volume Changes**:
   * Never auto-increase daily web article publishing caps without explicit owner approval based on the daily 9:00 AM audit.
