import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import post_instagram as ig


class TestPostInstagramCaptions(unittest.TestCase):
    def test_no_alert_prefix_in_styles_or_urgent_alert_style(self):
        self.assertNotIn("urgent_alert", ig.IG_CAPTION_STYLES)
        caption = ig.build_caption(
            {
                "channel": "fw",
                "title": "⚠️ ALERT: Why U.S. States Are Suing AI Companies",
                "category": "Innovation",
            },
            caption_style="urgent_alert",
        )
        self.assertNotIn("⚠️ ALERT:", caption)
        self.assertNotIn("ALERT:", caption)
        self.assertIn("Why U.S. States Are Suing AI Companies", caption)
        self.assertIn(ig.CTA_LINE, caption)

    def test_prefers_fb_caption_and_summary_over_raw_slug_title(self):
        cap_from_fb = ig.build_caption(
            {
                "channel": "fw",
                "title": "2026-12-17_FW_EP09_States_Sue_AI_Ultrahazardous",
                "fb_caption": "New Mexico and other states sued top AI firms under strict liability rules. #FoldedWorld",
                "summary": "Fallback summary text.",
                "category": "Innovation",
            },
            caption_style="question_hook",
        )
        self.assertNotIn("2026-12-17_FW_", cap_from_fb)
        self.assertIn("New Mexico and other states sued top AI firms under strict liability rules.", cap_from_fb)
        self.assertNotIn("BREAKING:", cap_from_fb)

        cap_from_summary = ig.build_caption(
            {
                "channel": "fw",
                "title": "2026-12-17_FW_EP10_Grid_Batteries",
                "summary": "Utilities are deploying massive battery banks to stabilize peak grid loads.",
                "category": "Business",
            },
            caption_style="stat_shock",
        )
        self.assertNotIn("2026-12-17_FW_", cap_from_summary)
        self.assertNotIn("BREAKING:", cap_from_summary)
        self.assertIn("Utilities are deploying massive battery banks to stabilize peak grid loads.", cap_from_summary)

    def test_rejects_raw_fw_slug_when_no_clean_human_copy_exists(self):
        with self.assertRaises(ValueError):
            ig.build_caption(
                {
                    "channel": "fw",
                    "title": "2026-12-17_FW_EP09_States_Sue_AI_Ultrahazardous",
                    "category": "Innovation",
                }
            )

        with self.assertRaises(ValueError):
            ig.build_caption(
                {
                    "channel": "fw",
                    "title": "2026-12-17_FW_EP09_States_Sue_AI_Ultrahazardous #Shorts",
                    "fb_caption": "2026-12-17_FW_EP09_States_Sue_AI_Ultrahazardous",
                }
            )

    def test_select_candidates_never_falls_back_to_raw_episode_slug(self):
        now_iso = datetime.now(timezone.utc).isoformat()
        episodes = [
            {
                "episode": "2026-12-17_FW_EP11_Raw_Only",
                "fb_published": True,
                "yt_published": False,
                "yt_skipped_cap": True,
                "fb_post_id": "fb_11",
                "fb_video_url": "https://example.com/ep11.mp4",
                "bytes": 2_000_000,
                "published_at": now_iso,
            },
            {
                "episode": "2026-12-17_FW_EP10_Cap_Skipped",
                "fb_published": True,
                "yt_published": False,
                "yt_skipped_cap": True,
                "fb_post_id": "fb_10",
                "fb_title": "Why Grid Operators Are Rethinking Backup Storage",
                "fb_caption": "Regional utilities are racing to add battery storage before peak demand hits.",
                "summary": "Utilities are adding grid-scale batteries to prevent blackouts.",
                "fb_video_url": "https://example.com/ep10.mp4",
                "article_url": "https://mwnwire.live/articles/grid-storage-test.html",
                "bytes": 2_000_000,
                "published_at": now_iso,
            },
        ]
        cands = ig.select_candidates([], [], [], folded_world_episodes=episodes)
        self.assertEqual(len(cands), 1)
        cand = cands[0]
        self.assertEqual(cand["episode"], "2026-12-17_FW_EP10_Cap_Skipped")
        self.assertEqual(cand["title"], "Why Grid Operators Are Rethinking Backup Storage")
        self.assertEqual(
            cand["fb_caption"],
            "Regional utilities are racing to add battery storage before peak demand hits.",
        )
        caption = ig.build_caption(cand, caption_style="question_hook")
        self.assertNotIn("2026-12-17_FW_", caption)
        self.assertNotIn("ALERT:", caption)


if __name__ == "__main__":
    unittest.main()
