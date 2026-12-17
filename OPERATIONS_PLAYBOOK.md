# Meridian World News (MWN) — Company Operating Playbook (Single Source of Truth)

> **Purpose**: Shared operational brain for **Gemini (Daily Audit & Strategy)**, **Antigravity (Engineering & Maintenance)**, and **Gemini API Automation Scripts** (`auto_pipeline.py`, `write_articles.py`, `auto_reply.py`, `analyze_top3.py`, `update_dashboard.py`).
> Every operational decision, throttle/ramp change, prompt update, or code edit across `kenhcatai-jpg/mwn-reels-studio` and `kenhcatai-jpg/kenhcatai-jpg.github.io` **MUST** comply with this playbook and its machine-readable companion `data/ops_rules.json`.

---

## 1. Business Model & Funnel Architecture

- **Core Mission**: Build a high-trust, multi-channel U.S. news, severe-weather/grid readiness, and household personal-finance media network that captures organic search & social traffic and converts high-intent American readers into product sales and email subscribers.
- **Owned Hub**: `https://mwnwire.live/` (repo `kenhcatai-jpg/kenhcatai-jpg.github.io`) — fast static news & 51-state alert portal (`/alerts/<state>.html` + `/guides/`), optimized for mobile speed (`home_feed.json` ~32 KB; `news.json` deferred).
- **Monetization & Conversion Layer**:
  - **Primary Storefront**: `https://elesurvivor.com/` (emergency power, storm/grid readiness & survival gear — promoted **exclusively** on readiness, severe-weather, blackout, and emergency-preparedness stories).
  - **Newsletter / Retention**: Beehiiv email capture + welcome sequence.
  - **Analytics Stack**: GA4 (`fetch_ga4_metrics.py`), Google Search Console (GSC), GoatCounter, and unified executive dashboard (`mwnwire.live/dashboard.html`).
- **Distribution Channels (Unified Flagship Architecture — Updated 2026-12-17)**:
  - **Active Facebook Flagships (`acc2` / `COMPOSIO_API_KEY_ACC2`)**: Exclusively **MWN Dispatch (`mwnd`)** (`1655842717605731`, dual-published 9:16 Shorts from `MWN_YouTube_Queue` via `youtube_queue_publisher.yml`) and **Folded World (`fw`)** (`1509029975620907`, handcrafted 2.5D papercraft explainers from `FoldedWorld_Queue` via `folded-world-queue.yml`).
  - **Active Facebook Cluster 3 Flagship (`acc3` / `COMPOSIO_API_KEY_ACC3`)**: **Signal Desk (`sigd`)** (`1590059920848200`, connection `facebook_hummer-okee`, running v7 High-Tempo Viral Investigative Shorts daily at `09:40 VN / 21:40 ET` via `signal-desk-daily.yml` and cron-job `9104582`, deduped against `mwnd` and `fw`).
  - **Retired Satellite Fanpages**: Stock-template satellites `am` (Atlas Macro), `sr` (Stormline Ready), `ed` (Everyday Dollar), `ss` (Silicon Shift), `hg` (Home Grid Guide), `pc` (Plain Context), and `cc` (Clear Cents Daily) are permanently retired to prevent Meta cross-bans; `daily-reels-acc2.yml` and `daily-reels-acc3.yml` are disabled.
  - **Cluster 1 (`acc1`: `mwn, atw, msp, sd`)**: Paused until **`2027-01-13`**, auto-reopen **`2027-01-14` VN** (d1–5 `1/day` → d6–10 `2/day` → d11+ `4/day`).
  - **YouTube**: `@mwnwire` (16:9 documentary explainers + 9:16 Shorts) and `@FoldedWorldv1` (9:16 papercraft Shorts, capped at 2/day until avg >300 views then 3/day).
  - **Instagram**: `@mwnwire` (active, synced from Folded World & MWN Shorts; independent from `acc1` Meta Accounts Center, gated solely by `clusters.instagram`).
  - **Bluesky & Telegram**: `@mwnwire.live` (`data/bsky_strategy.json`, `scripts/post_bluesky.py`, plus ultra-light human-like outreach replies via `scripts/bsky_outreach_reply.py` logged in `data/bsky_outreach_log.json`: max `2/24h`, `6h` gap, `7d` author DID cooldown, `0` links/hashtags/emojis, 6-angle non-repeating voice rotation) and `@mwnwire`.

---

## 2. Channel Matrix & Brand Isolation (Active Flagships + Paused `acc1`)

| Key | Fanpage Name | Cluster | Auth Secret Env | Dedup Group | Voice / Source | Badge | Niche Focus |
|---|---|---|---|---|---|---|---|
| `mwnd` | MWN Dispatch | `acc2` | `COMPOSIO_API_KEY_ACC2` | `cluster2` | `Drive queue` | `MWN DISPATCH` | Page `1655842717605731` active flagship via `youtube_shorts_queue` (`MWN_YouTube_Queue` 9:16 Shorts dual-publish with `@mwnwire`, 3x/day via external cron `9037938`) |
| `fw` | Folded World | `acc2` | `COMPOSIO_API_KEY_ACC2` | `cluster2` | `Drive queue` | `FOLDED WORLD` | Page `1509029975620907` active flagship: handcrafted 2.5D papercraft 60s US politics, tech & economy explainers (`@FoldedWorldv1` + FB + IG) |
| `sigd` | Signal Desk | `acc3` | `COMPOSIO_API_KEY_ACC3` | `cluster3` | `am_michael` | `SIGNAL DESK` | Page `1590059920848200` (`facebook_hummer-okee`) active Cluster 3 flagship: v7 High-Tempo Viral Investigative Shorts (`09:40 VN / 21:40 ET` via cron `9104582`, deduped vs `mwnd`/`fw`) |
| `mwn` | Meridian World News | `acc1` *(paused)* | `COMPOSIO_API_KEY` | `cluster1` | `bm_george` | `M \| W \| N` | Flagship U.S. & World newsroom (auto-reopen `2027-01-14`) |
| `atw` | American Tech Wire | `acc1` *(paused)* | `COMPOSIO_API_KEY` | `cluster1` | `af_bella` | `GLOBAL BRIEF` | Tech, AI, energy & global industry impact (auto-reopen `2027-01-14`) |
| `msp` | Main Street Pulse | `acc1` *(paused)* | `COMPOSIO_API_KEY` | `cluster1` | `af_heart` | `MSP` | Business, markets, economy, consumer finance (auto-reopen `2027-01-14`) |
| `sd` | Stateside Dispatch | `acc1` *(paused)* | `COMPOSIO_API_KEY` | `cluster1` | `am_adam` | `DAILY STORY` | U.S. daily readiness & photo-post CTR testbed (auto-reopen `2027-01-14`) |

### Strict Brand Hygiene Rules
1. **Independent Channel Voice & Brand Separation (`ck != "mwn"`)**: Satellite Reels, scripts, captions, lower-thirds, and Facebook auto-replies must **never** mention `"MWN"`, `"Meridian World News"`, `"mwnwire"`, or sensational `"BREAKING"` banners. Each page speaks as an independent American creator/brand.
2. **Zero URLs in Reel Captions**: Outbound links belong **only** in delayed Comment #1 / Comment #2, never inside video captions.
3. **Zero Cross-Cluster Auth Contamination**: `acc1` workflows must never read `COMPOSIO_API_KEY_ACC2` or `COMPOSIO_API_KEY_ACC3`; `acc2` workflows must never inject `COMPOSIO_API_KEY` or `COMPOSIO_API_KEY_ACC3`; `acc3` workflows must never inject `COMPOSIO_API_KEY` or `COMPOSIO_API_KEY_ACC2`. `resolve_composio_key()` is strictly **fail-closed**. *(Note: This isolation applies to Facebook clusters; non-Facebook OAuth connectors such as Google Drive via `GDRIVE_COMPOSIO_API_KEY` and Instagram `@mwnwire` only share the `COMPOSIO_API_KEY` workspace for OAuth hosting and are NOT linked to `acc1` Facebook/Meta Accounts Center.)*
4. **Brand Asset Differentiation**: Every channel keeps a unique Kokoro voice, distinct visual theme/palette, disjoint fallback BGM pool (`_validate_disjoint_bgm_pools()`), and B-roll URL exclusion (`--exclude-urls`).

---

## 3. Operational Decision Matrix (When to Ramp Up vs. Throttle Down)

### A. Website SEO & Publishing Volume (`kenhcatai-jpg.github.io`)
- **GREEN — Ramp Up (+30% to +50% articles/day every 10–14 days)**:
  - GSC 7-day clicks and impressions are trending upward.
  - New articles are indexing steadily (no sudden spike in *Crawled – currently not indexed*).
  - Prioritize extra capacity in high-intent verticals: `Readiness` (state-level storm/grid alerts) and `Personal Finance` (feeding `sr` and `ed`).
- **YELLOW — Hold Volume Steady**:
  - Within 14 days of the last volume increase, OR GSC impressions flat while indexing stabilizes.
- **RED — Throttle Down (-30% to -50% articles/day) & Audit Quality**:
  - GSC shows a rising backlog of *Crawled – currently not indexed* / *Discovered – currently not indexed* pages, OR 7-day organic clicks drop >35% outside normal news-cycle variance.
  - Mandatory article standards: zero thin/filler rewrites, clean verified imagery (`media_engine.py` / `editorial_guard.py`), and **2 contextual internal links** injected mid-article (1 related article + 1 `/alerts/<state>.html` or `/guides/`).

### B. Facebook Reels & Comment Throttle (`mwn-reels-studio`)
- **Warmup & Auto-Ramp (`ramp_schedule` in `channels.json`)**:
  - Days 1–7 (`warmup_d1_7`): max **2 posts/day**, `link_comment_prob = 0.15`, comment delay `300–600s`.
  - Days 8–14 (`ramp_d8_14`): max **3 posts/day**, `link_comment_prob = 0.45`, comment delay `240–540s`.
  - Day 15+ (`full_d15_plus`): max **4 posts/day**, `link_comment_prob = 0.80` **ONLY IF** `7d_avg_reach >= 100`; otherwise hold at `fallback_link_comment_prob = 0.45`.
- **Automatic Risk Signals — Reduce Frequency or Outbound Links**:
  - If a mature page's `7d_avg_reach` drops below **50** for 3 consecutive days: drop `link_comment_prob` to `0.20–0.30` and cap daily posts at `2` until reach recovers above `100`.
  - If Comment #1 fails repeatedly or triggers rate-limit warnings: increase comment delay (`480–900s`) and pause Comment #2 (`followup_comment2.py`) for that page for 48h.
- **Deduplication**:
  - Same cluster: permanent URL & normalized title dedup + 24h cross-channel topic dedup (`is_duplicate_topic_24h`).
  - Cross-cluster (`cluster1` vs `cluster2`): mandatory **72-hour cooldown** before another cluster may cover the same URL.

### C. Cluster Expansion Gate (Cluster #3 Readiness)
Do **not** launch Cluster #3 until **all 3 conditions** pass:
1. Cluster #2 (`am`, `sr`, `ed`) has operated cleanly for **14–21 days** (past `full_d15_plus`) with stable `7d_avg_reach >= 100` and zero auth/page_id errors.
2. Daily fresh article supply in `news.json` comfortably exceeds 40+ qualifying stories per niche so 12 pages do not starve or collide.
3. GitHub Actions minutes, Gemini key rotation, and Composio API quotas have >= 35% headroom.

### D. EleSurvivor Monetization Guardrails
- `elesurvivor.com` links are permitted **ONLY** on verified severe-weather, blackout, power-grid, wildfire, flood, or household emergency-readiness content (`allow_gear = True`).
- Strictly stripped by `sanitize_first_comment()` on all general news, macro, geopolitics, and pure finance posts.

---

## 4. Immutable Engineering Invariants (Anti-Regression Rules)

Any code change violating these rules is an automatic **P0 FAIL**:
1. **Fail-Closed Auth**: `scripts/composio_auth.py:resolve_composio_key()` must NEVER fall back across clusters (`COMPOSIO_API_KEY_ACC3` / `COMPOSIO_API_KEY_ACC2` / `COMPOSIO_API_KEY`).
2. **Pre-Render `live_pid` Guard**: `scripts/auto_pipeline.py` must skip any channel with empty `live_pid` (when not `--dry-run`) **before** spending Gemini/B-roll/TTS/FFmpeg compute.
3. **Separated Cluster State**: `acc1` writes exclusively to `data/posted_reels.json`; `acc2` writes exclusively to `data/posted_reels_acc2.json`; `acc3` writes exclusively to `data/posted_reels_acc3.json`. Shared readers (`followup_comment2.py`, `auto_reply.py`) must NEVER write back into `posted_reels*.json`.
4. **Snapshot Schema Consistency**: `data/post_snapshots.json` stores per-page post stats under `"latest_lifetime"` and `"prev_day_lifetime"` (each item containing `reach`, `views`, `engagement`, `created_date`, `last_seen`). `_compute_7d_avg_reach()` must read `"latest_lifetime"` first.
5. **Zero-Overwrite Protection**: `update_dashboard.py` must use `25 -> 15 -> 10` post-fetch limit fallback and NEVER overwrite positive historical `lifetime_reach`, `lifetime_views`, `lifetime_engagement`, or `followers` with `0` on transient API failure.
6. **Hard Filters for All Channels**: Every satellite channel (`sd`, `msp`, `am`, `sr`, `ed`) must enforce its deterministic niche filter inside `passes_channel_hard_filter()` so both `ai_queue.json` and `news.json` paths are protected.
7. **Git Concurrency Safety**: Every workflow pushing to `main` must use a retry loop with `git pull --rebase --autostash origin main`.
8. **Syntax Gate**: Always run `py_compile` across all `scripts/*.py` before committing.

---

## 5. Daily 9:00 AM Audit Protocol (Human-in-the-Loop Control)

At 09:00 Asia/Ho_Chi_Minh daily, Gemini reviews live data (`metrics_history.json`, `post_snapshots.json`, `web_history.json`, `news.json`, and latest workflow logs) against Section 3 and outputs a concise 4-point executive brief:
1. **Web & SEO Health**: 7d GSC clicks/impressions/CTR, GA4 visits, indexing trend.
2. **Active Fanpage Health (Clusters 1–3)**: `7d_avg_reach`, `posts_tracked`, any `0`-tracking or unresolved `page_id` alerts.
3. **Content Supply Check**: Live qualifying story counts per niche (`am`, `sr`, `ed`, `sd`).
4. **Throttle / Ramp Recommendation**: Explicit `HOLD` / `RAMP +30%` / `THROTTLE DOWN` call with exact numbers — never auto-changing web volume without user approval.
