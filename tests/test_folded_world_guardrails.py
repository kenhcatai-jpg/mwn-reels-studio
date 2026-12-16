import json
import sys
import tempfile
import types
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

try:
    import requests  # noqa: F401
except ImportError:
    _req_stub = types.ModuleType("requests")
    _req_stub.Session = type("Session", (), {})
    _req_stub.Response = type("Response", (), {})
    _req_stub.RequestException = Exception
    sys.modules["requests"] = _req_stub

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import folded_world_queue_publisher as fw
import ops_rules


class TestFoldedWorldGuardrails(unittest.TestCase):
    def test_build_yt_meta_rejects_missing_or_empty_title(self):
        with self.assertRaises(ValueError):
            fw.build_yt_meta({}, {}, "2026-12-17_FW_EP09_States_Sue_AI_Ultrahazardous", "https://mwnwire.live/a")
        with self.assertRaises(ValueError):
            fw.build_yt_meta({"title": "   "}, {"title": ""}, "2026-12-17_FW_EP09_States_Sue_AI_Ultrahazardous", "")

    def test_build_yt_meta_rejects_raw_fw_filename_title(self):
        with self.assertRaises(ValueError):
            fw.build_yt_meta(
                {"title": "2026-12-17_FW_EP09_States_Sue_AI_Ultrahazardous"},
                {},
                "2026-12-17_FW_EP09_States_Sue_AI_Ultrahazardous",
                "",
            )
        with self.assertRaises(ValueError):
            fw.build_yt_meta(
                {},
                {"title": "2026-12-17_FW_EP10_Something #Shorts"},
                "2026-12-17_FW_EP10_Something",
                "",
            )

    def test_build_yt_meta_no_shorts_suffix_and_strips_urls_and_mwnwire_domain(self):
        meta = fw.build_yt_meta(
            {
                "title": "Why U.S. States Are Suing AI Companies Like Nuclear Weapons",
                "description": (
                    "New Mexico and other states sued OpenAI and Anthropic.\n\n"
                    "Full breakdown on mwnwire.live (link in bio).\n"
                    "Read more: https://mwnwire.live/articles/test-123.html\n"
                    "Visit mwnwire.live/alerts for details."
                ),
            },
            {},
            "2026-12-17_FW_EP09_States_Sue_AI_Ultrahazardous",
            "https://mwnwire.live/articles/test-123.html",
        )
        self.assertEqual(meta["title"], "Why U.S. States Are Suing AI Companies Like Nuclear Weapons")
        self.assertNotIn("#Shorts", meta["title"])
        self.assertLessEqual(len(meta["title"]), 65)
        self.assertNotIn("http", meta["description"].lower())
        self.assertNotIn("mwnwire.live", meta["description"].lower())
        self.assertIn("#Shorts", meta["description"])
        self.assertEqual(meta["first_comment"], "")

    def test_build_yt_meta_strips_trailing_shorts_and_clamps_65_chars(self):
        meta = fw.build_yt_meta(
            {
                "title": "Why U.S. States Are Suing Major Artificial Intelligence Labs Over Liability Rules #Shorts",
                "description": "Clean summary.\n\n#FoldedWorld #AI #Shorts",
            },
            {},
            "2026-12-17_FW_EP10_Test",
            "",
        )
        self.assertNotIn("#shorts", meta["title"].lower())
        self.assertLessEqual(len(meta["title"]), 65)

    def test_yt_daily_cap_2_until_avg_views_gt_300_then_3(self):
        now = datetime(2026, 12, 16, 20, 0, tzinfo=timezone.utc)
        episodes_2 = [
            {"episode": "EP08", "yt_published": True, "yt_published_at": (now - timedelta(hours=6)).isoformat()},
            {"episode": "EP09", "yt_published": True, "yt_published_at": (now - timedelta(hours=2)).isoformat()},
            {"episode": "EP06", "yt_published": True, "yt_published_at": (now - timedelta(hours=30)).isoformat()},
        ]
        rules = ops_rules.load_ops_rules(Path(__file__).resolve().parents[1] / "data" / "ops_rules.json")
        with tempfile.TemporaryDirectory() as tmp:
            metrics_path = Path(tmp) / "youtube_metrics.json"
            # Case 1: avg views = 200 <= 300 -> cap 2 -> blocked at 2 uploads
            metrics_path.write_text(
                json.dumps({"channels": {"folded_world": {"videos": [{"format": "9:16", "views": 100}, {"format": "9:16", "views": 300}]}}}),
                encoding="utf-8",
            )
            res_low = fw.evaluate_fw_yt_daily_cap(episodes_2, rules=rules, metrics_path=metrics_path, now_utc=now)
            self.assertEqual(res_low["active_cap"], 2)
            self.assertEqual(res_low["recent_uploads"], 2)
            self.assertFalse(res_low["allowed"])

            # Case 2: avg views = 300.0 (not > 300) -> still cap 2
            metrics_path.write_text(
                json.dumps({"channels": {"folded_world": {"videos": [{"format": "9:16", "views": 300}]}}}),
                encoding="utf-8",
            )
            res_eq = fw.evaluate_fw_yt_daily_cap(episodes_2, rules=rules, metrics_path=metrics_path, now_utc=now)
            self.assertEqual(res_eq["active_cap"], 2)
            self.assertFalse(res_eq["allowed"])

            # Case 3: avg views = 350 > 300 -> cap 3 -> allowed at 2 uploads, blocked at 3
            metrics_path.write_text(
                json.dumps({"channels": {"folded_world": {"videos": [{"format": "9:16", "views": 350}]}}}),
                encoding="utf-8",
            )
            res_high = fw.evaluate_fw_yt_daily_cap(episodes_2, rules=rules, metrics_path=metrics_path, now_utc=now)
            self.assertEqual(res_high["active_cap"], 3)
            self.assertTrue(res_high["allowed"])

            episodes_3 = episodes_2 + [
                {"episode": "EP10", "yt_published": True, "yt_published_at": (now - timedelta(hours=1)).isoformat()}
            ]
            res_high_full = fw.evaluate_fw_yt_daily_cap(episodes_3, rules=rules, metrics_path=metrics_path, now_utc=now)
            self.assertEqual(res_high_full["active_cap"], 3)
            self.assertFalse(res_high_full["allowed"])

    def test_build_fb_meta_rejects_empty_or_short_caption_and_url_only_caption(self):
        with self.assertRaises(ValueError) as ctx_empty:
            fw.build_fb_meta(
                {"title": "Human Title"},
                {},
                {"title": "Human Title"},
                "2026-12-17_FW_EP09_States_Sue_AI_Ultrahazardous",
            )
        self.assertIn("Episode missing non-empty facebook.caption", str(ctx_empty.exception))

        with self.assertRaises(ValueError):
            fw.build_fb_meta(
                {"title": "Human Title", "caption": "https://mwnwire.live/only-a-url"},
                {},
                {},
                "2026-12-17_FW_EP09_States_Sue_AI_Ultrahazardous",
            )

        with self.assertRaises(ValueError):
            fw.build_fb_meta(
                {"title": "Human Title", "caption": "Too short"},
                {},
                {},
                "2026-12-17_FW_EP09_States_Sue_AI_Ultrahazardous",
            )

    def test_build_fb_meta_rejects_missing_or_raw_slug_title_and_falls_back_to_yt_title(self):
        valid_cap = "New Mexico and U.S. states filed a federal lawsuit against OpenAI and Anthropic. #FoldedWorld"
        with self.assertRaises(ValueError):
            fw.build_fb_meta(
                {"caption": valid_cap},
                {},
                {},
                "2026-12-17_FW_EP09_States_Sue_AI_Ultrahazardous",
            )
        with self.assertRaises(ValueError):
            fw.build_fb_meta(
                {"title": "2026-12-17_FW_EP09_States_Sue_AI_Ultrahazardous", "caption": valid_cap},
                {},
                {},
                "2026-12-17_FW_EP09_States_Sue_AI_Ultrahazardous",
            )

        res = fw.build_fb_meta(
            {"caption": valid_cap},
            {"title": "Why U.S. States Are Suing AI Companies Like Nuclear Weapons #Shorts"},
            {},
            "2026-12-17_FW_EP09_States_Sue_AI_Ultrahazardous",
        )
        self.assertEqual(res["title"], "Why U.S. States Are Suing AI Companies Like Nuclear Weapons")
        self.assertEqual(res["caption"], valid_cap)

    def test_publish_reel_via_composio_rejects_empty_description_and_passes_description(self):
        import drive_queue_common as dqc

        with self.assertRaises(ValueError):
            dqc.publish_reel_via_composio(
                session=None,  # type: ignore[arg-type]
                comp_key="dummy",
                page_id="1509029975620907",
                video_url="https://example.com/v.mp4",
                title="Human Title",
                caption="   ",
            )

        captured: list[dict] = []
        orig_call = dqc.composio_mcp_call

        def _fake_call(session, comp_key, tool_name, arguments, timeout=120):
            captured.append({"tool_name": tool_name, "arguments": arguments})
            return {"data": {"results": [{"response": {"data": {"id": "12345"}}}]}}

        dqc.composio_mcp_call = _fake_call
        try:
            pid = dqc.publish_reel_via_composio(
                session=None,  # type: ignore[arg-type]
                comp_key="dummy",
                page_id="1509029975620907",
                video_url="https://example.com/v.mp4",
                title="Why U.S. States Are Suing AI Companies Like Nuclear Weapons",
                caption="Full story caption with enough detail for Facebook Reels.",
            )
            self.assertEqual(pid, "12345")
            args = captured[0]["arguments"]["tools"][0]["arguments"]
            self.assertEqual(args["description"], "Full story caption with enough detail for Facebook Reels.")
            self.assertEqual(args["title"], "Why U.S. States Are Suing AI Companies Like Nuclear Weapons")
        finally:
            dqc.composio_mcp_call = orig_call

    def test_yt_cap_skip_marks_record_and_allows_drive_cleanup_only_after_fb_success(self):
        rec_fb_ok = {"episode": "2026-12-17_FW_EP10_Test", "fb_published": True, "yt_published": False}
        yt_pacing = {"active_cap": 2, "recent_uploads": 2, "allowed": False}

        # When platform='yt', do NOT mark yt_skipped_cap and do NOT allow Drive cleanup
        skipped_yt_only = fw.apply_yt_cap_skip_after_fb(dict(rec_fb_ok), "yt", True, yt_pacing)
        self.assertFalse(skipped_yt_only)
        self.assertFalse(fw.is_episode_drive_cleanup_ready(rec_fb_ok))

        # When platform='both' and FB failed, do NOT mark yt_skipped_cap and do NOT allow Drive cleanup
        rec_fb_fail = {"episode": "2026-12-17_FW_EP10_Test", "fb_published": False, "yt_published": False}
        skipped_fb_fail = fw.apply_yt_cap_skip_after_fb(rec_fb_fail, "both", True, yt_pacing)
        self.assertFalse(skipped_fb_fail)
        self.assertFalse(fw.is_episode_drive_cleanup_ready(rec_fb_fail))

        # When platform='both', yt_cap_reached=True, and FB succeeded -> yt_skipped_cap=True + Drive cleanup ready
        skipped_both = fw.apply_yt_cap_skip_after_fb(rec_fb_ok, "both", True, yt_pacing)
        self.assertTrue(skipped_both)
        self.assertFalse(rec_fb_ok["yt_published"])
        self.assertTrue(rec_fb_ok["yt_skipped_cap"])
        self.assertEqual(rec_fb_ok["yt_skipped_reason"], "daily_cap_2_reached")
        self.assertTrue(fw.is_episode_drive_cleanup_ready(rec_fb_ok))

    def test_main_platform_both_cleans_drive_and_logs_yt_skipped_cap_when_cap_reached(self):
        import contextlib
        import hashlib
        from unittest import mock

        ep_name = "2026-12-17_FW_EP10_Cap_Cleanup_Test"
        folder_id = "folder_ep10"
        mp4_bytes = b"fake-mp4-binary-payload-for-sha256-test"
        mp4_sha = hashlib.sha256(mp4_bytes).hexdigest().lower()
        meta_obj = {
            "facebook": {
                "title": "Why Grid Operators Are Rethinking Backup Storage",
                "caption": "Regional utilities are racing to add battery storage before peak demand hits.",
            },
            "youtube": {
                "title": "Why Grid Operators Are Rethinking Backup Storage",
                "description": "Clean summary for YouTube.",
            },
            "summary": "Utilities are adding grid-scale batteries to prevent blackouts.",
        }
        now = datetime.now(timezone.utc)
        initial_episodes = [
            {"episode": "EP08", "yt_published": True, "yt_published_at": (now - timedelta(hours=5)).isoformat()},
            {"episode": "EP09", "yt_published": True, "yt_published_at": (now - timedelta(hours=2)).isoformat()},
        ]

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            ep_log_path = tmp_path / "folded_world_episodes.json"
            ep_log_path.write_text(json.dumps(initial_episodes), encoding="utf-8")
            metrics_path = tmp_path / "youtube_metrics.json"
            metrics_path.write_text(
                json.dumps({"channels": {"folded_world": {"videos": [{"format": "9:16", "views": 120}]}}}),
                encoding="utf-8",
            )
            acc2_log_path = tmp_path / "posted_reels_acc2.json"
            acc2_log_path.write_text("[]", encoding="utf-8")
            channels_path = tmp_path / "channels.json"
            channels_path.write_text(json.dumps({"fw": {"account_group": "acc2"}}), encoding="utf-8")
            deleted_folders: list[str] = []

            def _fake_drive_download(session, drive_auth, file_id):
                if file_id == "meta_id":
                    return json.dumps(meta_obj).encode("utf-8")
                if file_id == "manifest_id":
                    return json.dumps({"sha256": mp4_sha, "total_bytes": len(mp4_bytes)}).encode("utf-8")
                return b""

            def _fake_stream(session, drive_auth, file_id, fh, hasher=None):
                fh.write(mp4_bytes)
                if hasher is not None:
                    hasher.update(mp4_bytes)
                return len(mp4_bytes)

            ready_files = [
                {"id": "manifest_id", "name": "manifest.json"},
                {"id": "meta_id", "name": "metadata.json"},
                {"id": "mp4_id", "name": f"{ep_name}.mp4"},
            ]

            real_read_text = Path.read_text

            def _fake_read_text(path_self: Path, *args, **kwargs):
                if path_self.name == "channels.json":
                    return json.dumps({"fw": {"account_group": "acc2"}})
                return real_read_text(path_self, *args, **kwargs)

            patches = [
                mock.patch.object(fw, "EPISODES_LOG_PATH", ep_log_path),
                mock.patch.object(fw, "YOUTUBE_METRICS_PATH", metrics_path),
                mock.patch.object(fw, "get_gdrive_client", return_value={"mode": "oauth"}),
                mock.patch.object(fw, "verify_drive_account"),
                mock.patch.object(fw, "resolve_fw_facebook", return_value=("page_fw", "comp_key", {})),
                mock.patch.object(
                    fw,
                    "get_fw_youtube_auth",
                    return_value=({"mode": "oauth", "token": "t"}, {"channel_id": fw.EXPECTED_YT_CHANNEL_ID}),
                ),
                mock.patch.object(fw, "find_queue_folder_id", return_value="q_root"),
                mock.patch.object(
                    fw,
                    "scan_ready_episodes",
                    return_value=([({"id": folder_id, "name": ep_name}, ready_files)], []),
                ),
                mock.patch.object(fw, "drive_download_bytes", side_effect=_fake_drive_download),
                mock.patch.object(fw, "drive_stream_to_file", side_effect=_fake_stream),
                mock.patch.object(fw, "get_paused_account_groups", return_value=set()),
                mock.patch.object(fw, "get_comment_paused_account_groups", return_value=set()),
                mock.patch.object(fw, "is_channel_in_nolink_warmup", return_value=True),
                mock.patch.object(fw, "cleanup_old_release_assets"),
                mock.patch.object(fw, "upload_mp4_to_release", return_value="https://example.com/fw_ep10.mp4"),
                mock.patch.object(fw, "publish_reel_via_composio", return_value="fb_post_10"),
                mock.patch.object(fw, "get_posted_log_path", return_value=acc2_log_path),
                mock.patch.object(
                    fw,
                    "upload_youtube_video_resumable",
                    side_effect=AssertionError("YT upload must not run"),
                ),
                mock.patch.object(
                    fw,
                    "drive_delete_folder",
                    side_effect=lambda s, a, fid: deleted_folders.append(fid),
                ),
                mock.patch.object(fw, "write_step_summary"),
                mock.patch.object(Path, "read_text", autospec=True, side_effect=_fake_read_text),
                mock.patch.object(sys, "argv", ["folded_world_queue_publisher.py", "--platform", "both", "--skip-jitter"]),
            ]
            with contextlib.ExitStack() as stack:
                for p in patches:
                    stack.enter_context(p)
                rc = fw.main()

            self.assertEqual(rc, 0)
            self.assertEqual(deleted_folders, [folder_id])
            saved = json.loads(ep_log_path.read_text(encoding="utf-8"))
            ep_rec = next(item for item in saved if item.get("episode") == ep_name)
            self.assertTrue(ep_rec["fb_published"])
            self.assertFalse(ep_rec["yt_published"])
            self.assertTrue(ep_rec["yt_skipped_cap"])
            self.assertEqual(ep_rec["yt_skipped_reason"], "daily_cap_2_reached")
            self.assertEqual(ep_rec["fb_title"], "Why Grid Operators Are Rethinking Backup Storage")
            self.assertEqual(ep_rec["fb_caption"], "Regional utilities are racing to add battery storage before peak demand hits.")
            self.assertEqual(ep_rec["summary"], "Utilities are adding grid-scale batteries to prevent blackouts.")


if __name__ == "__main__":
    unittest.main()
