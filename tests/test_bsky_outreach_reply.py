import json
import random
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import bsky_outreach_reply as bor
import merge_json_logs as mjl


class TestBskyOutreachReply(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 17, 18, 0, 0, tzinfo=timezone.utc)

    def test_rate_limit_daily_cap_five_and_two_and_half_hour_gap(self):
        # 1 reply 2.0 hours ago -> blocked by 2.5h cooldown
        log_recent = [{"posted_at": (self.now - timedelta(hours=2)).isoformat()}]
        ok, reason = bor.check_rate_limits(log_recent, self.now)
        self.assertFalse(ok)
        self.assertIn("cooldown_active", reason)

        # 1 reply 2.6 hours ago -> allowed
        log_ok = [{"posted_at": (self.now - timedelta(hours=2, minutes=36)).isoformat()}]
        ok2, _ = bor.check_rate_limits(log_ok, self.now)
        self.assertTrue(ok2)

        # 4 replies within 24h (with >=2.5h gap since last) -> still allowed (cap is 5)
        log_four = [
            {"posted_at": (self.now - timedelta(hours=20)).isoformat()},
            {"posted_at": (self.now - timedelta(hours=15)).isoformat()},
            {"posted_at": (self.now - timedelta(hours=10)).isoformat()},
            {"posted_at": (self.now - timedelta(hours=4)).isoformat()},
        ]
        ok3, _ = bor.check_rate_limits(log_four, self.now)
        self.assertTrue(ok3)

        # 5 replies within 24h -> blocked by 5/24h cap
        log_capped = log_four + [{"posted_at": (self.now - timedelta(hours=3)).isoformat()}]
        ok4, reason4 = bor.check_rate_limits(log_capped, self.now)
        self.assertFalse(ok4)
        self.assertIn("daily_cap_reached", reason4)

    def test_daily_target_randomized_2_to_5_and_us_slot_pacing(self):
        targets = [
            bor.get_daily_outreach_target((datetime(2026, 12, 1) + timedelta(days=i)).strftime("%Y-%m-%d"))
            for i in range(30)
        ]
        self.assertTrue(all(2 <= t <= 5 for t in targets))
        self.assertGreaterEqual(len(set(targets)), 3)

        # Outside U.S. active hours (03:30 EST = 08:30 UTC) -> skipped unless force_run
        night_utc = datetime(2026, 12, 20, 8, 30, 0, tzinfo=timezone.utc)
        ok_night, reason_night = bor.should_run_outreach_slot([], night_utc, force_run=False)
        self.assertFalse(ok_night)
        self.assertIn("outside_us_active_hours", reason_night)

        # Simulate all 6 cron slots on a U.S. Eastern day: daily total matches target (between 2 and 5)
        day_str = "2026-12-20"
        target = bor.get_daily_outreach_target(day_str)
        self.assertIn(target, (2, 3, 4, 5))
        sim_log: list[dict] = []
        rng = random.Random(7)
        for day_off, hh, mm in bor.US_SLOT_UTC_OFFSETS:
            slot_utc = datetime(2026, 12, 20, hh, mm, tzinfo=timezone.utc) + timedelta(days=day_off)
            ok_slot, _ = bor.should_run_outreach_slot(sim_log, slot_utc, force_run=False, rng=rng)
            if ok_slot:
                sim_log.append({"posted_at": slot_utc.isoformat()})
        self.assertEqual(len(sim_log), target)

        # Once daily_target is reached, non-forced slot skips even if < 5
        extra_utc = datetime(2026, 12, 21, 3, 45, tzinfo=timezone.utc)
        if len(sim_log) < bor.MAX_REPLIES_24H:
            ok_extra, reason_extra = bor.should_run_outreach_slot(sim_log, extra_utc, force_run=False, rng=rng)
            self.assertFalse(ok_extra)
            self.assertIn("daily_target_reached", reason_extra)

    def test_author_did_7day_cooldown_duplicate_post_and_own_handle(self):
        log_entries = [
            {
                "post_uri": "at://did:plc:abc/app.bsky.feed.post/111",
                "root_uri": "at://did:plc:abc/app.bsky.feed.post/111",
                "author_did": "did:plc:abc",
                "author_handle": "alpha.bsky.social",
                "posted_at": (self.now - timedelta(days=3)).isoformat(),
            },
            {
                "post_uri": "at://did:plc:old/app.bsky.feed.post/222",
                "author_did": "did:plc:old",
                "author_handle": "oldposter.bsky.social",
                "posted_at": (self.now - timedelta(days=8)).isoformat(),
            },
        ]
        own_handles = {"mwnwire.live"}

        # Same post_uri blocked
        ok, r = bor.is_eligible_target_history(
            "at://did:plc:abc/app.bsky.feed.post/111", "did:plc:other", "someone.bsky.social",
            "did:plc:self", own_handles, log_entries, self.now,
        )
        self.assertFalse(ok)
        self.assertEqual(r, "already_replied_post")

        # Same root thread blocked
        ok, r = bor.is_eligible_target_history(
            "at://did:plc:other/app.bsky.feed.post/112", "did:plc:other", "someone.bsky.social",
            "did:plc:self", own_handles, log_entries, self.now,
            root_uri="at://did:plc:abc/app.bsky.feed.post/111",
        )
        self.assertFalse(ok)
        self.assertEqual(r, "already_replied_post")

        # Same author DID within 7 days blocked even on different post
        ok, r = bor.is_eligible_target_history(
            "at://did:plc:abc/app.bsky.feed.post/999", "did:plc:abc", "someone.bsky.social",
            "did:plc:self", own_handles, log_entries, self.now,
        )
        self.assertFalse(ok)
        self.assertEqual(r, "author_7d_cooldown")

        # Same author handle (case-insensitive) within 7 days blocked even if DID differs
        ok, r = bor.is_eligible_target_history(
            "at://did:plc:newdid/app.bsky.feed.post/998", "did:plc:newdid", "Alpha.Bsky.Social",
            "did:plc:self", own_handles, log_entries, self.now,
        )
        self.assertFalse(ok)
        self.assertEqual(r, "author_7d_cooldown")

        # Own handle / own DID blocked
        ok, r = bor.is_eligible_target_history(
            "at://did:plc:self/app.bsky.feed.post/333", "did:plc:self", "mwnwire.live",
            "did:plc:self", own_handles, log_entries, self.now,
        )
        self.assertFalse(ok)
        self.assertEqual(r, "own_did")

        ok, r = bor.is_eligible_target_history(
            "at://did:plc:xyz/app.bsky.feed.post/333", "did:plc:xyz", "mwnwire.live",
            "did:plc:self", own_handles, log_entries, self.now,
        )
        self.assertFalse(ok)
        self.assertEqual(r, "own_handle")

        # Author older than 7 days allowed on new post
        ok, r = bor.is_eligible_target_history(
            "at://did:plc:old/app.bsky.feed.post/444", "did:plc:old", "oldposter.bsky.social",
            "did:plc:self", own_handles, log_entries, self.now,
        )
        self.assertTrue(ok)

    def test_candidate_post_filtering_freshness_engagement_and_spam_exclusion(self):
        base_post = {
            "uri": "at://did:plc:u1/app.bsky.feed.post/p1",
            "likeCount": 18,
            "repostCount": 2,
            "record": {
                "text": "Utility regulators in Ohio just pushed back the data center tariff hearing until spring.",
                "langs": ["en"],
                "createdAt": (self.now - timedelta(hours=1, minutes=20)).isoformat().replace("+00:00", "Z"),
            },
        }
        self.assertTrue(bor.is_eligible_candidate_post(base_post, self.now)[0])

        # Stale (> 3h)
        stale = json.loads(json.dumps(base_post))
        stale["record"]["createdAt"] = (self.now - timedelta(hours=3, minutes=5)).isoformat().replace("+00:00", "Z")
        self.assertFalse(bor.is_eligible_candidate_post(stale, self.now)[0])

        # Low engagement
        low_eng = json.loads(json.dumps(base_post))
        low_eng["likeCount"] = 14
        low_eng["repostCount"] = 4
        self.assertFalse(bor.is_eligible_candidate_post(low_eng, self.now)[0])

        # Insult / drama / giveaway
        toxic = json.loads(json.dumps(base_post))
        toxic["record"]["text"] = "Every utility regulator in Ohio is an idiot and a scumbag on the grid."
        self.assertFalse(bor.is_eligible_candidate_post(toxic, self.now)[0])

        giveaway = json.loads(json.dumps(base_post))
        giveaway["record"]["text"] = "Huge energy bill giveaway! Follow and repost to win $500 on CashApp today."
        self.assertFalse(bor.is_eligible_candidate_post(giveaway, self.now)[0])

        personal_home = json.loads(json.dumps(base_post))
        personal_home["record"]["text"] = "Jinx casually appearing after momma searched the entire house for hours calling her name."
        self.assertFalse(bor.is_eligible_candidate_post(personal_home, self.now)[0])

    def test_validator_rejects_links_promo_hashtags_emojis_cliches_and_tells(self):
        good = "Texas added solar and battery capacity fast, yet transmission bottlenecks still trap half of it."
        self.assertEqual(bor.validate_outreach_reply(good, "local_bottleneck"), (True, "ok"))

        good_us = "U.S. utility regulators pushed back two transformer auctions after local opposition grew."
        self.assertEqual(bor.validate_outreach_reply(good_us, "concrete_stat"), (True, "ok"))

        good_q = "How long does the interconnection queue run in PJM right now before a plant breaks ground?"
        self.assertEqual(bor.validate_outreach_reply(good_q, "pointed_question"), (True, "ok"))

        bad_cases = [
            ("Too short text here.", "dry_observation"),
            ("Check out mwnwire.live for the full breakdown on regional power prices this winter.", "dry_observation"),
            ("Follow us and subscribe for more daily updates on Federal Reserve rate cuts this fall.", "dry_observation"),
            ("Read more at https://example.com about why winter heating costs keep creeping higher.", "dry_observation"),
            ("Wholesale power prices jumped again in several northern counties this morning. #USGrid", "dry_observation"),
            ("Wholesale power prices jumped again in several northern counties this morning. ⚡", "dry_observation"),
            ("Great point, and it underscores how fragile the regional transmission system really is.", "dry_observation"),
            ("This is huge for small manufacturers trying to price components for next quarter.", "dry_observation"),
            ("Moreover, regional utilities have delayed transformer orders for almost two full years.", "dry_observation"),
            ("It is not about the headline rate cut; it is about long-end Treasury yields staying high.", "dry_observation"),
            ("Small manufacturers feel tariff pressure immediately — long before headline inflation moves.", "dry_observation"),
            ("Winter demand is climbing fast; utilities are scrambling to lock in reserve capacity.", "dry_observation"),
            ("Key snag here: local permitting delays still stall substation upgrades for years.", "dry_observation"),
            ("- Local permitting delays still stall substation upgrades for three years.", "dry_observation"),
            ("The tariff cost hits suppliers before shoppers even notice a price tag change?", "dry_observation"),
        ]
        for text, style_id in bad_cases:
            ok, reason = bor.validate_outreach_reply(text, style_id)
            self.assertFalse(ok, f"Expected rejection for {text!r} ({style_id}), got ok")

        # Repeated opener blocked
        recent = ["Small manufacturers feel component costs climb months before retail prices move."]
        dup_opener = "Small manufacturers usually absorb freight surcharges long before store tags change."
        ok, reason = bor.validate_outreach_reply(dup_opener, "household_ripple", recent_replies=recent)
        self.assertFalse(ok)
        self.assertIn("repeated_opener", reason)

    def test_non_repeating_style_rotation_and_five_plus_angles(self):
        self.assertGreaterEqual(len(bor.VOICE_ANGLES), 5)
        log: list[dict] = []
        rng = random.Random(42)
        seen_styles = []
        for i in range(6):
            style = bor.choose_next_style(log, has_news_match=(i % 2 == 0), rng=rng)
            if seen_styles:
                self.assertNotEqual(style, seen_styles[-1])
            seen_styles.append(style)
            log.append({
                "style_id": style,
                "reply_text": "Placeholder natural sentence with enough characters to stay valid." + ("?" if style == "pointed_question" else "."),
            })
        self.assertGreaterEqual(len(set(seen_styles)), 4)

    def test_ai_generate_retries_and_skips_without_robotic_fallback_and_passes_last_10(self):
        recent = [f"Reply number {i} with distinct phrasing about grid capacity and bills." for i in range(12)]
        captured_prompts: list[str] = []

        responses = [
            # Attempt 1: em-dash tell -> rejected
            {"candidates": [{"content": {"parts": [{"text": "Winter peak demand is rising fast — utilities are falling behind on transformers."}]}}]},
            # Attempt 2: cliché -> rejected
            {"candidates": [{"content": {"parts": [{"text": "Great point, and this is huge for every homeowner paying an electric bill."}]}}]},
            # Attempt 3: clean human output -> accepted
            {"candidates": [{"content": {"parts": [{"text": "Transformer lead times still run close to two years, so new lines rarely arrive on schedule."}]}}]},
        ]

        def fake_http_json(url, data=None, headers=None, method=None, timeout=25):
            captured_prompts.append(data["systemInstruction"]["parts"][0]["text"])
            return responses.pop(0)

        with mock.patch.object(bor, "GEMINI_KEYS", ["fake-key"]), \
             mock.patch.object(bor, "KEY_IDX", {m: 0 for m in bor.GEMINI_MODELS}), \
             mock.patch.object(bor, "http_json", side_effect=fake_http_json):
            out = bor.ai_generate_outreach_reply(
                post_text="Power demand is growing faster than new substations.",
                author_handle="griduser.bsky.social",
                style_id="local_bottleneck",
                recent_replies=recent,
            )

        self.assertEqual(
            out,
            "Transformer lead times still run close to two years, so new lines rarely arrive on schedule.",
        )
        # Last 10 replies passed into prompt, oldest 2 excluded
        self.assertIn("Reply number 2", captured_prompts[0])
        self.assertIn("Reply number 11", captured_prompts[0])
        self.assertNotIn("Reply number 0 ", captured_prompts[0])

        # If all 3 attempts fail validation, return None (never post robotic fallback)
        always_bad = {"candidates": [{"content": {"parts": [{"text": "Moreover, this underscores a crucial landscape shift."}]}}]}
        with mock.patch.object(bor, "GEMINI_KEYS", ["fake-key"]), \
             mock.patch.object(bor, "KEY_IDX", {m: 0 for m in bor.GEMINI_MODELS}), \
             mock.patch.object(bor, "http_json", return_value=always_bad):
            skipped = bor.ai_generate_outreach_reply(
                post_text="Power demand is growing faster than new substations.",
                author_handle="griduser.bsky.social",
                style_id="dry_observation",
                recent_replies=recent,
            )
        self.assertIsNone(skipped)

    def test_merge_json_logs_dedups_outreach_by_post_uri(self):
        base = [{"post_uri": "at://p1", "author_did": "did:1", "style_id": "dry_observation", "reply_text": "One", "posted_at": "2026-12-17T01:00:00+00:00"}]
        local = [
            {"post_uri": "at://p1", "author_did": "did:1", "style_id": "dry_observation", "reply_text": "One", "posted_at": "2026-12-17T01:00:00+00:00"},
            {"post_uri": "at://p2", "author_did": "did:2", "style_id": "household_ripple", "reply_text": "Two", "posted_at": "2026-12-17T08:00:00+00:00"},
        ]
        merged = mjl._merge_json(base, local)
        self.assertEqual(len(merged), 2)
        self.assertEqual({x["post_uri"] for x in merged}, {"at://p1", "at://p2"})


if __name__ == "__main__":
    unittest.main()
