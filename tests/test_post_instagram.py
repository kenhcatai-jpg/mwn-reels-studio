import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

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


class TestPostInstagramDedupGuard(unittest.TestCase):
    def test_pre_container_dedup_blocks_duplicate_fb_post_id_after_reload(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            posted_path = Path(tmpdir) / "ig_posted.json"
            posted_path.write_text("[]", encoding="utf-8")

            cand = {
                "episode": "2026-12-18_FW_EP14_Meta_7_Gas_Plants_Law",
                "asset_name": "2026-12-18_FW_EP14_Meta_7_Gas_Plants_Law.mp4",
                "fb_post_id": "1506179954792978",
                "video_url": "https://example.com/2026-12-18_FW_EP14_Meta_7_Gas_Plants_Law.mp4",
                "story_url": "https://mwnwire.live/articles/ep14.html",
            }

            def fake_sync():
                posted_path.write_text(
                    json.dumps(
                        [
                            {
                                "ig_media_id": "18136203583701150",
                                "fb_post_id": "1506179954792978",
                                "asset_name": "different_name.mp4",
                                "posted_at": datetime.now(timezone.utc).isoformat(),
                            }
                        ]
                    ),
                    encoding="utf-8",
                )
                return True

            with mock.patch.object(ig, "sync_git_main", side_effect=fake_sync) as m_sync:
                allowed, fresh, reason = ig.pre_container_dedup_guard(
                    cand, ig_posted_path=posted_path, sync_git=True
                )

            self.assertEqual(m_sync.call_count, 1)
            self.assertFalse(allowed)
            self.assertEqual(len(fresh), 1)
            self.assertIn("duplicate_fb_post_id", reason)
            self.assertIn("18136203583701150", reason)

    def test_pre_container_dedup_blocks_duplicate_asset_name_and_slug_after_reload(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            posted_path = Path(tmpdir) / "ig_posted.json"
            posted_path.write_text("[]", encoding="utf-8")

            cand = {
                "episode": "2026-12-18_FW_EP14_Meta_7_Gas_Plants_Law",
                "asset_name": "2026-12-18_FW_EP14_Meta_7_Gas_Plants_Law.mp4",
                "fb_post_id": "999999999999",
                "video_url": "https://example.com/other.mp4",
                "story_url": "https://mwnwire.live/articles/other.html",
            }

            # 1) Exact asset_name match with different fb_post_id
            posted_path.write_text(
                json.dumps(
                    [
                        {
                            "ig_media_id": "18136203583701150",
                            "fb_post_id": "",
                            "asset_name": "2026-12-18_FW_EP14_Meta_7_Gas_Plants_Law.mp4",
                            "posted_at": datetime.now(timezone.utc).isoformat(),
                        }
                    ]
                ),
                encoding="utf-8",
            )
            allowed, _, reason = ig.pre_container_dedup_guard(
                cand, ig_posted_path=posted_path, sync_git=False
            )
            self.assertFalse(allowed)
            self.assertIn("duplicate_asset_name", reason)

            # 2) Episode slug match via video_url stem even if asset_name differs
            posted_path.write_text(
                json.dumps(
                    [
                        {
                            "ig_media_id": "18136203583701151",
                            "fb_post_id": "",
                            "asset_name": "renamed_copy.mp4",
                            "video_url": "https://cdn.example.com/2026-12-18_FW_EP14_Meta_7_Gas_Plants_Law.mp4",
                            "posted_at": datetime.now(timezone.utc).isoformat(),
                        }
                    ]
                ),
                encoding="utf-8",
            )
            allowed2, _, reason2 = ig.pre_container_dedup_guard(
                cand, ig_posted_path=posted_path, sync_git=False
            )
            self.assertFalse(allowed2)
            self.assertIn("duplicate_episode_slug", reason2)

    def test_main_pre_container_sync_skips_duplicate_without_creating_container(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            posted_path = root / "ig_posted.json"
            episodes_path = root / "folded_world_episodes.json"
            queue_path = root / "ig_source_queue.json"
            posted_path.write_text("[]", encoding="utf-8")
            queue_path.write_text("[]", encoding="utf-8")
            episodes_path.write_text(
                json.dumps(
                    [
                        {
                            "episode": "2026-12-18_FW_EP14_Meta_7_Gas_Plants_Law",
                            "fb_post_id": "1506179954792978",
                            "fb_title": "7 Gas Plants Approved for 1 Meta AI Data Center",
                            "fb_caption": "Seven brand-new gas power plants just won approval in rural Louisiana.",
                            "fb_video_url": "https://example.com/2026-12-18_FW_EP14_Meta_7_Gas_Plants_Law.mp4",
                            "article_url": "https://mwnwire.live/articles/ep14.html",
                            "bytes": 2_000_000,
                            "published_at": datetime.now(timezone.utc).isoformat(),
                        }
                    ]
                ),
                encoding="utf-8",
            )

            sync_calls = {"n": 0}

            def race_on_second_sync():
                sync_calls["n"] += 1
                if sync_calls["n"] >= 2:
                    posted_path.write_text(
                        json.dumps(
                            [
                                {
                                    "ig_media_id": "18136203583701150",
                                    "fb_post_id": "1506179954792978",
                                    "asset_name": "2026-12-18_FW_EP14_Meta_7_Gas_Plants_Law.mp4",
                                    "posted_at": datetime.now(timezone.utc).isoformat(),
                                }
                            ]
                        ),
                        encoding="utf-8",
                    )
                return True

            clean_mp4 = root / "clean.mp4"
            clean_mp4.write_bytes(b"0" * 200_000)

            with (
                mock.patch.object(ig, "IG_POSTED_PATH", posted_path),
                mock.patch.object(ig, "FOLDED_WORLD_EPISODES_PATH", episodes_path),
                mock.patch.object(ig, "IG_SOURCE_QUEUE_PATH", queue_path),
                mock.patch.object(ig, "resolve_instagram_account", return_value=("acc_1", "ig_1", "mwnwire")),
                mock.patch.object(ig, "check_url_reachable", return_value=True),
                mock.patch.object(ig, "sync_git_main", side_effect=race_on_second_sync),
                mock.patch.object(
                    ig,
                    "prepare_clean_instagram_video",
                    return_value={
                        "clean_path": clean_mp4,
                        "clean_name": "ig_clean_test.mp4",
                        "source_sha256": "a" * 64,
                        "clean_sha256": "b" * 64,
                        "source_size": 2_000_000,
                        "clean_size": 200_000,
                        "src_duration": 45.0,
                        "clean_duration": 44.8,
                    },
                ),
                mock.patch.object(ig, "upload_temp_release_asset", return_value=(777, "https://example.com/clean.mp4")),
                mock.patch.object(ig, "delete_release_asset") as m_del_asset,
                mock.patch.object(ig, "resolve_candidate_cover", return_value=("", "")),
                mock.patch.object(ig, "publish_reel") as m_publish,
                mock.patch.dict(os.environ, {"COMPOSIO_API_KEY": "test_key", "GH_TOKEN": "gh_test"}, clear=False),
                mock.patch.object(sys, "argv", ["post_instagram.py", "--no-jitter"]),
            ):
                ig.main()

            self.assertEqual(sync_calls["n"], 2)
            m_publish.assert_not_called()
            m_del_asset.assert_called_once_with(777, "ig_clean_test.mp4", "gh_test")


if __name__ == "__main__":
    unittest.main()
