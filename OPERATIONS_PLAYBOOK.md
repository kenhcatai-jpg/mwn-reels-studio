# Meridian World News (MWN) — Company Operating Playbook (Single Source of Truth)

> **Purpose**: Shared operational brain for **Gemini (Daily Audit & Strategy)**, **Antigravity (Engineering & Maintenance)**, and **Automation Scripts** (`youtube_queue_publisher.py`, `folded_world_queue_publisher.py`, `signal_desk_publisher.py`, `geogrid_publisher.py`, `post_instagram.py`, `post_bluesky.py`, `auto_reply.py`, `followup_comment2.py`, `analyze_top3.py`, `update_dashboard.py`, `update_web_health.py`).
> Every operational decision, throttle/ramp change, prompt update, or code edit across `kenhcatai-jpg/mwn-reels-studio` and `kenhcatai-jpg/kenhcatai-jpg.github.io` **MUST** comply with this playbook and its machine-readable companion `data/ops_rules.json`.

---

## 1. Business Model & Funnel Architecture

- **Core Mission**: Build a high-trust, multi-channel U.S. news, severe-weather/grid readiness, and household personal-finance media network that captures organic search & social traffic and converts high-intent American readers into product sales and email subscribers.
- **Owned Hub**: `https://mwnwire.live/` (repo `kenhcatai-jpg/kenhcatai-jpg.github.io`) — fast static news & 51-state alert portal (`/alerts/<state>.html` + `/guides/`), optimized for mobile speed (`home_feed.json` ~32 KB; `news.json` deferred).
- **Monetization & Conversion Layer**:
  - **Primary Storefront**: `https://elesurvivor.com/` (emergency power, storm/grid readiness & survival gear — promoted **exclusively** on readiness, severe-weather, blackout, and emergency-preparedness stories).
  - **Newsletter / Retention**: Beehiiv email capture + welcome sequence.
  - **Analytics Stack**: GA4 (`fetch_ga4_metrics.py`), Google Search Console (GSC), GoatCounter, and unified executive dashboard (`mwnwire.live/dashboard.html`).
- **Distribution Channels (3-Fanpage Drive-Queue Architecture — Updated 2026-12-20)**:
  - **Active Facebook Cluster 2 Flagship (`acc2` / `COMPOSIO_API_KEY_ACC2` — serves `fw` exclusively)**: **Folded World (`fw`)** (`1509029975620907`, handcrafted 2.5D papercraft explainers from `FoldedWorld_Queue` via `folded-world-queue.yml`, 3x/day).
  - **Active Facebook Cluster 3 Flagships (`acc3` / `COMPOSIO_API_KEY_ACC3`, connection `facebook_hummer-okee`)**: **Signal Desk (`sigd`)** (`1590059920848200`, 100% Drive Queue from `SignalDesk_Queue` via `signal-desk-daily.yml` 3x/day `21:00, 01:45, 09:15 VN` + `0–45m` jitter) and **GeoGrid (`geogrid`)** (`1579920025201191`, 100% Drive Queue from `GeoGrid_Queue` via `geogrid-daily.yml` 2x/day `07:30, 20:30 VN`, 72h cross-channel dedup vs `fw`/`sigd`); both exit cleanly when their Drive queue is empty.
  - **Retired Facebook Pages & Legacy Pipelines**: `mwnd` (**MWN Dispatch**, `1655842717605731`) was **permanently retired 2026-12-20** (FB Page suspended). Cluster 1 Facebook pages (`acc1`: `mwn`, `atw`, `msp`, `sd`) and stock-template satellites (`am`, `sr`, `ed`, `ss`, `hg`, `pc`, `cc`) are **permanently retired** (auto-reopen removed). `daily-reels-4x.yml`, `daily-reels-acc2.yml`, `daily-reels-acc3.yml`, `stateside-photo-dispatch.yml`, `sync-broll-pool.yml`, `auto_pipeline.py`, `render_reel.py`, and Kokoro TTS are deleted.
  - **YouTube**: `@mwnwire` (16:9 documentary explainers uncapped + 9:16 Shorts capped at `2/day` VN time via `MWN_YouTube_Queue` / `youtube_queue_publisher.yml` / cron `9037938` `2x/day` `08:00, 22:00 VN`, YouTube-only `platform="yt"` + IG source queue sync) and `@FoldedWorldv1` (9:16 papercraft Shorts, capped at 2/day until avg >300 views then 3/day).
  - **Instagram**: `@mwnwire` (active, synced from `data/folded_world_episodes.json` & `data/ig_source_queue.json`; independent from Facebook clusters, shares `COMPOSIO_API_KEY` only for OAuth hosting and gated solely by `clusters.instagram`).
  - **Bluesky & Telegram**: `@mwnwire.live` (`data/bsky_strategy.json`, `scripts/post_bluesky.py`, plus natural outreach replies via `scripts/bsky_outreach_reply.py` logged in `data/bsky_outreach_log.json`: randomized `2–5/day` across U.S. active hours `07:00–23:59 ET`, max `5/24h`, `2.5h` min spacing, `7d` author DID/handle cooldown, `0` links/hashtags/emojis) and `@mwnwire`.

---

## 2. Channel Matrix & Brand Isolation (3 Active FB Flagships)

| Key | Fanpage Name | Cluster | Auth Secret Env | Dedup Group | Source | Niche Focus |
|---|---|---|---|---|---|---|
| `fw` | Folded World | `acc2` | `COMPOSIO_API_KEY_ACC2` | `cluster2` | `Drive queue` | Page `1509029975620907` active flagship (`acc2` exclusive): handcrafted 2.5D papercraft 60s US politics, tech & economy explainers (`@FoldedWorldv1` + FB + IG, 3x/day `00:30, 06:30, 20:00 VN` via `9073077`/`9073078`). **72h FB Pause**: Facebook Reels & comments paused through `2026-12-23T12:00:00Z` (`2026-12-23 19:00 VN`) due to temporary Meta restriction; `@FoldedWorldv1` YouTube and `@mwnwire` Instagram remain 100% active. |
| `sigd` | Signal Desk | `acc3` | `COMPOSIO_API_KEY_ACC3` | `cluster3` | `Drive queue` | Page `1590059920848200` (`facebook_hummer-okee`) active Cluster 3 flagship: 100% Drive Queue (`SignalDesk_Queue`, skips cleanly when empty, 3x/day `21:00, 01:45, 09:15 VN` + `0-45m` jitter via `9104582`/`9104774`/`9104779`) |
| `geogrid` | GeoGrid | `acc3` | `COMPOSIO_API_KEY_ACC3` | `cluster3` | `Drive queue` | Page `1579920025201191` (`facebook_hummer-okee`) active Cluster 3 flagship: 100% Drive Queue (`GeoGrid_Queue`, v3 Diegetic 3D Map Shorts, 72h cross-channel dedup, 2x/day `07:30, 20:30 VN` via `9110329`/`9110330`) |

> **Retired `mwnd` & Cluster 1 (`acc1`)**: `mwnd` (MWN Dispatch, `1655842717605731`) was permanently retired `2026-12-20` (FB Page suspended); `COMPOSIO_API_KEY_ACC2` now serves `fw` exclusively, while `youtube_queue_publisher.yml` / cron `9037938` (`MWN_YouTube_Queue`, `2x/day` `08:00, 22:00 VN`) publishes YouTube `@mwnwire` only (`platform="yt"`, 16:9 Longform normal + 9:16 Shorts capped at `2/day` + IG source queue sync). Keep `COMPOSIO_API_KEY` active **only** for Google Drive (`GDRIVE_COMPOSIO_API_KEY`) and Instagram (`@mwnwire`).

### Strict Brand Hygiene Rules
1. **Independent Channel Voice & Brand Separation**: All 3 active FB flagships (`fw`, `sigd`, `geogrid`) Reels, captions, and auto-replies must **never** mention `"MWN"`, `"Meridian World News"`, `"mwnwire"`, or sensational `"BREAKING"` banners. (`mwnd` permanently retired `2026-12-20`.)
2. **Zero URLs in Reel Captions**: Outbound links belong **only** in delayed Comment #1 / Comment #2, never inside video captions.
3. **Zero Cross-Cluster Auth Contamination**: `acc2` workflows must never inject `COMPOSIO_API_KEY_ACC3`; `acc3` workflows must never inject `COMPOSIO_API_KEY_ACC2`. `resolve_composio_key()` is strictly **fail-closed**. *(Note: Google Drive via `GDRIVE_COMPOSIO_API_KEY` and Instagram `@mwnwire` share `COMPOSIO_API_KEY` only for OAuth hosting and are NOT linked to Facebook clusters.)*

---

## 3. Operational Decision Matrix (When to Ramp Up vs. Throttle Down)

### A. Website SEO & Publishing Volume (`kenhcatai-jpg.github.io`)
- **GREEN — Ramp Up (+30% to +50% articles/day every 10–14 days)**:
  - GSC 7-day clicks and impressions are trending upward.
  - New articles are indexing steadily (no sudden spike in *Crawled – currently not indexed*).
  - Prioritize extra capacity in high-intent verticals: `Readiness` (state-level storm/grid alerts) and `Personal Finance`.
- **YELLOW — Hold Volume Steady**:
  - Within 14 days of the last volume increase, OR GSC impressions flat while indexing stabilizes.
- **RED — Throttle Down (-30% to -50% articles/day) & Audit Quality**:
  - GSC shows a rising backlog of *Crawled – currently not indexed* / *Discovered – currently not indexed* pages, OR 7-day organic clicks drop >35% outside normal news-cycle variance.
  - Mandatory article standards: zero thin/filler rewrites, clean verified imagery (`media_engine.py` / `editorial_guard.py`), and **2 contextual internal links** injected mid-article (1 related article + 1 `/alerts/<state>.html` or `/guides/`).

### B. Facebook Reels & Comment Throttle (`mwn-reels-studio`)
- **Warmup & Auto-Ramp (`ramp_schedule` in `channels.json`)**:
  - Days 1–7 (`warmup_d1_7`): max **2 posts/day** (or channel override, e.g. `sigd` `3/day`), `link_comment_prob = 0.15` (`sigd` & `geogrid` override `1.0` — Comment #1 link on every post), comment delay `300–600s`.
  - Days 8–14 (`ramp_d8_14`): max **3 posts/day**, `link_comment_prob = 0.45`, comment delay `240–540s`.
  - Day 15+ (`full_d15_plus`): max **4 posts/day**, `link_comment_prob = 0.80` **ONLY IF** `7d_avg_reach >= 100`; otherwise hold at `fallback_link_comment_prob = 0.45`.
- **Automatic Risk Signals — Reduce Frequency or Outbound Links**:
  - If a mature page's `7d_avg_reach` drops below **50** for 3 consecutive days: drop `link_comment_prob` to `0.20–0.30` and cap daily posts at `2` until reach recovers above `100`.
  - If Comment #1 fails repeatedly or triggers rate-limit warnings: increase comment delay (`480–900s`) and pause Comment #2 (`followup_comment2.py`) for that page for 48h.
- **Deduplication**:
  - Same cluster: permanent episode/URL/title dedup inside `data/posted_reels_acc2.json` and `data/posted_reels_acc3.json`.

### C. EleSurvivor Monetization Guardrails
- `elesurvivor.com` links are permitted **ONLY** on verified severe-weather, blackout, power-grid, wildfire, flood, or household emergency-readiness content (`allow_gear = True`).
- Strictly stripped by `sanitize_first_comment()` on all general news, macro, geopolitics, and pure finance posts.

---

## 4. Immutable Engineering Invariants (Anti-Regression Rules)

Any code change violating these rules is an automatic **P0 FAIL**:
1. **Fail-Closed Auth**: `scripts/composio_auth.py:resolve_composio_key()` must NEVER fall back across clusters (`COMPOSIO_API_KEY_ACC3` / `COMPOSIO_API_KEY_ACC2` / `COMPOSIO_API_KEY`).
2. **Drive-Queue-Only Flagships**: `fw`, `sigd`, and `geogrid` publish strictly from Google Drive queues (`FoldedWorld_Queue`, `SignalDesk_Queue`, `GeoGrid_Queue`) and skip cleanly when empty; never re-introduce synthetic B-roll/TTS fallback rendering. (`MWN_YouTube_Queue` publishes YouTube `@mwnwire` only, `2x/day` `08:00, 22:00 VN`, 16:9 Longform normal + 9:16 Shorts capped at `2/day`.)
3. **Separated Cluster State**: `acc2` writes exclusively to `data/posted_reels_acc2.json`; `acc3` writes exclusively to `data/posted_reels_acc3.json`. Shared readers (`followup_comment2.py`, `auto_reply.py`) must NEVER write back into `posted_reels*.json`.
4. **Snapshot Schema Consistency**: `data/post_snapshots.json` stores per-page post stats under `"latest_lifetime"` and `"prev_day_lifetime"` (each item containing `reach`, `views`, `engagement`, `created_date`, `last_seen`). `_compute_7d_avg_reach()` must read `"latest_lifetime"` first.
5. **Zero-Overwrite Protection**: `update_dashboard.py` must use `25 -> 15 -> 10` post-fetch limit fallback and NEVER overwrite positive historical `lifetime_reach`, `lifetime_views`, `lifetime_engagement`, or `followers` with `0` on transient API failure.
6. **Git Concurrency Safety**: Every workflow pushing to `main` must use `merge_json_logs.py` (when sharing JSON state) and a retry loop with `git pull --rebase --autostash origin main`.
7. **Pre-Push Verification Gate**: Always run `python scripts/check_undefined_names.py scripts tests`, `python -m unittest discover -s tests`, and `python scripts/harness_ledger.py --check` before committing.

---

## 5. Daily Audit & Optimization Loop

1. **Web & SEO Health (`web-health-2h.yml` / `dashboard-3x-daily.yml`)**: Live GA4, GSC, GoatCounter, and 3-flagship Facebook reach synced to `data/web_health.json`, `data/ops_summary.json`, `data/daily_schedule.json`, and `mwnwire.live/dashboard.html`.
2. **Strategy Loop (`optimize-every-3days.yml`)**: `analyze_top3.py` scores Top 3 Facebook Reels, Comment #1/#2, Auto-Reply, and Instagram `@mwnwire` to update `data/winning_strategy.json` and `data/evolution_memory.json`.
3. **Storage Cleanup (`weekly-cleanup.yml`)**: `cleanup_storage.py` trims GitHub Release assets (`reels-media`, `auto-reels-media`) and caps JSON logs weekly.
