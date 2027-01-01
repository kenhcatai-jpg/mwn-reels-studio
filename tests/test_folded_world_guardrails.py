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
    _req_exc = types.ModuleType("requests.exceptions")
    _req_exc.RequestException = type("RequestException", (Exception,), {})
    _req_exc.Timeout = type("Timeout", (_req_exc.RequestException,), {})
    _req_exc.ReadTimeout = type("ReadTimeout", (_req_exc.Timeout,), {})
    _req_exc.ConnectionError = type("ConnectionError", (_req_exc.RequestException,), {})
    _req_stub.Session = type("Session", (), {})
    _req_stub.Response = type("Response", (), {})
    _req_stub.RequestException = _req_exc.RequestException
    _req_stub.exceptions = _req_exc
    sys.modules["requests"] = _req_stub
    sys.modules["requests.exceptions"] = _req_exc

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

    def test_yt_ramp_week1_cap_1_random_slot_and_skip_unselected(self):
        rules = ops_rules.load_ops_rules(Path(__file__).resolve().parents[1] / "data" / "ops_rules.json")
        # Find a Week 1 date (2026-12-18..2026-12-24) whose selected slot is 06:30 or 20:00
        # so 00:30 VN is an earlier unselected slot.
        target_day = None
        selected_slot = None
        for day_offset in range(7):
            d_iso = f"2026-12-{18 + day_offset:02d}"
            chosen = fw.select_fw_yt_daily_slots(d_iso, ("00:30", "06:30", "20:00"), 1)
            if chosen and chosen[0] in ("06:30", "20:00"):
                target_day = d_iso
                selected_slot = chosen[0]
                break
        self.assertIsNotNone(target_day)
        self.assertIsNotNone(selected_slot)

        hh, mm = [int(x) for x in selected_slot.split(":")]  # type: ignore[union-attr]
        t_0030 = datetime.fromisoformat(f"{target_day}T00:30:00+07:00")
        t_sel = datetime.fromisoformat(f"{target_day}T{hh:02d}:{mm:02d}:00+07:00")
        t_2015 = datetime.fromisoformat(f"{target_day}T20:15:00+07:00")

        res_unselected = fw.evaluate_fw_yt_daily_cap([], rules=rules, now_utc=t_0030.astimezone(timezone.utc))
        self.assertEqual(res_unselected["active_cap"], 1)
        self.assertEqual(res_unselected["week_number"], 1)
        self.assertEqual(res_unselected["stage"], "week1_cooldown_1_per_day")
        self.assertFalse(res_unselected["allowed"])
        self.assertEqual(res_unselected["block_reason"], "slot_not_selected_00:30")

        res_selected = fw.evaluate_fw_yt_daily_cap([], rules=rules, now_utc=t_sel.astimezone(timezone.utc))
        self.assertTrue(res_selected["allowed"])
        self.assertEqual(res_selected["slot_decision"], "selected_slot")
        self.assertEqual(res_selected["selected_slots_vn"], [selected_slot])

        episodes_1 = [
            {"episode": "EP_W1", "yt_published": True, "yt_published_at": t_sel.astimezone(timezone.utc).isoformat()}
        ]
        res_capped = fw.evaluate_fw_yt_daily_cap(episodes_1, rules=rules, now_utc=t_2015.astimezone(timezone.utc))
        self.assertFalse(res_capped["allowed"])
        self.assertEqual(res_capped["recent_uploads"], 1)
        self.assertEqual(res_capped["block_reason"], "daily_cap_1_reached")

    def test_yt_ramp_week1_min_gap_8h_and_missed_slot_catchup(self):
        rules = ops_rules.load_ops_rules(Path(__file__).resolve().parents[1] / "data" / "ops_rules.json")
        # Find a Week 1 date whose selected slot is 00:30 VN
        target_day = None
        for day_offset in range(7):
            d_iso = f"2026-12-{18 + day_offset:02d}"
            chosen = fw.select_fw_yt_daily_slots(d_iso, ("00:30", "06:30", "20:00"), 1)
            if chosen == ["00:30"]:
                target_day = d_iso
                break
        self.assertIsNotNone(target_day)

        t_0030 = datetime.fromisoformat(f"{target_day}T00:30:00+07:00")
        t_0630 = datetime.fromisoformat(f"{target_day}T06:30:00+07:00")
        prev_upload = t_0030 - timedelta(hours=4, minutes=15)  # 20:15 VN yesterday

        episodes_prev = [
            {"episode": "EP_PREV", "yt_published": True, "yt_published_at": prev_upload.astimezone(timezone.utc).isoformat()}
        ]
        res_gap_blocked = fw.evaluate_fw_yt_daily_cap(episodes_prev, rules=rules, now_utc=t_0030.astimezone(timezone.utc))
        self.assertFalse(res_gap_blocked["allowed"])
        self.assertEqual(res_gap_blocked["slot_decision"], "min_gap_blocked")
        self.assertEqual(res_gap_blocked["block_reason"], "min_gap_8h_not_met")

        # At 06:30 VN (> 10h after 20:15 VN), 00:30 was missed and 06:30 catches up
        res_catchup = fw.evaluate_fw_yt_daily_cap(episodes_prev, rules=rules, now_utc=t_0630.astimezone(timezone.utc))
        self.assertTrue(res_catchup["allowed"])
        self.assertEqual(res_catchup["slot_decision"], "catchup_missed_slot")

        # Also catch up when 00:30 was simply empty (0 uploads)
        res_empty_catchup = fw.evaluate_fw_yt_daily_cap([], rules=rules, now_utc=t_0630.astimezone(timezone.utc))
        self.assertTrue(res_empty_catchup["allowed"])
        self.assertEqual(res_empty_catchup["slot_decision"], "catchup_missed_slot")

    def test_yt_ramp_week2_cap_2_and_week3_cap_3(self):
        rules = ops_rules.load_ops_rules(Path(__file__).resolve().parents[1] / "data" / "ops_rules.json")
        # Week 2: Day 8 (2026-12-25) and Day 14 (2026-12-31)
        for d_iso, exp_day in (("2026-12-25", 8), ("2026-12-31", 14)):
            t_2000 = datetime.fromisoformat(f"{d_iso}T20:00:00+07:00")
            res_w2 = fw.evaluate_fw_yt_daily_cap([], rules=rules, now_utc=t_2000.astimezone(timezone.utc))
            self.assertEqual(res_w2["week_number"], 2)
            self.assertEqual(res_w2["day_number"], exp_day)
            self.assertEqual(res_w2["active_cap"], 2)
            self.assertEqual(res_w2["stage"], "week2_ramp_2_per_day")
            self.assertEqual(len(res_w2["selected_slots_vn"]), 2)
            self.assertTrue(res_w2["allowed"])

            episodes_2 = [
                {"episode": "EP_A", "yt_published": True, "yt_published_at": f"{d_iso}T00:35:00+07:00"},
                {"episode": "EP_B", "yt_published": True, "yt_published_at": f"{d_iso}T06:35:00+07:00"},
            ]
            res_w2_full = fw.evaluate_fw_yt_daily_cap(episodes_2, rules=rules, now_utc=t_2000.astimezone(timezone.utc))
            self.assertFalse(res_w2_full["allowed"])
            self.assertEqual(res_w2_full["block_reason"], "daily_cap_2_reached")

        # Week 3: Day 15 (2027-01-01) -> full 3/day
        t_w3 = datetime.fromisoformat("2027-01-01T20:00:00+07:00")
        episodes_w3_2 = [
            {"episode": "EP_1", "yt_published": True, "yt_published_at": "2027-01-01T00:35:00+07:00"},
            {"episode": "EP_2", "yt_published": True, "yt_published_at": "2027-01-01T06:35:00+07:00"},
        ]
        res_w3_open = fw.evaluate_fw_yt_daily_cap(episodes_w3_2, rules=rules, now_utc=t_w3.astimezone(timezone.utc))
        self.assertEqual(res_w3_open["week_number"], 3)
        self.assertEqual(res_w3_open["day_number"], 15)
        self.assertEqual(res_w3_open["active_cap"], 3)
        self.assertEqual(res_w3_open["stage"], "week3_full_3_per_day")
        self.assertEqual(res_w3_open["selected_slots_vn"], ["00:30", "06:30", "20:00"])
        self.assertTrue(res_w3_open["allowed"])

        episodes_w3_3 = episodes_w3_2 + [
            {"episode": "EP_3", "yt_published": True, "yt_published_at": "2027-01-01T20:05:00+07:00"}
        ]
        res_w3_full = fw.evaluate_fw_yt_daily_cap(episodes_w3_3, rules=rules, now_utc=t_w3.astimezone(timezone.utc))
        self.assertFalse(res_w3_full["allowed"])
        self.assertEqual(res_w3_full["block_reason"], "daily_cap_3_reached")

    def test_yt_random_slot_distribution_uses_all_3_slots_deterministically(self):
        base = datetime(2026, 12, 18, tzinfo=fw.VN_TZ).date()
        seen_slots: set[str] = set()
        for i in range(30):
            d_iso = (base + timedelta(days=i)).isoformat()
            first = fw.select_fw_yt_daily_slots(d_iso, ("00:30", "06:30", "20:00"), 1)
            second = fw.select_fw_yt_daily_slots(d_iso, ("00:30", "06:30", "20:00"), 1)
            self.assertEqual(first, second)
            self.assertEqual(len(first), 1)
            seen_slots.add(first[0])
        self.assertEqual(seen_slots, {"00:30", "06:30", "20:00"})

    def test_compute_fw_jitter_seconds_bounds_and_skip(self):
        from unittest import mock

        rules = ops_rules.load_ops_rules(Path(__file__).resolve().parents[1] / "data" / "ops_rules.json")
        self.assertEqual(fw.compute_fw_jitter_seconds(True, rules=rules, extra_yt=False), 0)
        self.assertEqual(fw.compute_fw_jitter_seconds(True, rules=rules, extra_yt=True), 0)
        with mock.patch.object(fw.random, "randint", side_effect=lambda lo, hi: lo) as mock_ri:
            self.assertEqual(fw.compute_fw_jitter_seconds(False, rules=rules, extra_yt=False), 0)
            self.assertEqual(fw.compute_fw_jitter_seconds(False, rules=rules, extra_yt=True), 0)
            self.assertEqual(mock_ri.call_args_list, [mock.call(0, 1800), mock.call(0, 1800)])
        for _ in range(10):
            j_main = fw.compute_fw_jitter_seconds(False, rules=rules, extra_yt=False)
            j_yt = fw.compute_fw_jitter_seconds(False, rules=rules, extra_yt=True)
            self.assertGreaterEqual(j_main, 0)
            self.assertLessEqual(j_main, 1800)
            self.assertGreaterEqual(j_yt, 0)
            self.assertLessEqual(j_yt, 1800)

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

        # When yt_pacing carries a specific block_reason (e.g. slot_not_selected_00:30), preserve it
        rec_slot_skip = {"episode": "2026-12-18_FW_EP12_Test", "fb_published": True, "yt_published": False}
        yt_pacing_slot = {"active_cap": 1, "block_reason": "slot_not_selected_00:30", "allowed": False}
        self.assertTrue(fw.apply_yt_cap_skip_after_fb(rec_slot_skip, "both", True, yt_pacing_slot))
        self.assertEqual(rec_slot_skip["yt_skipped_reason"], "slot_not_selected_00:30")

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
        now_vn = datetime.now(fw.VN_TZ)
        today_vn_start = now_vn.replace(hour=0, minute=10, second=0, microsecond=0).astimezone(timezone.utc)
        initial_episodes = [
            {"episode": "EP08", "yt_published": True, "yt_published_at": today_vn_start.isoformat()},
            {"episode": "EP09", "yt_published": True, "yt_published_at": (today_vn_start + timedelta(minutes=15)).isoformat()},
            {"episode": "EP10", "yt_published": True, "yt_published_at": (today_vn_start + timedelta(minutes=30)).isoformat()},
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
                mock.patch.object(fw, "is_fb_disabled", return_value=False),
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
            self.assertTrue(str(ep_rec["yt_skipped_reason"]).startswith("daily_cap_"))
            self.assertEqual(ep_rec["fb_title"], "Why Grid Operators Are Rethinking Backup Storage")
            self.assertEqual(ep_rec["fb_caption"], "Regional utilities are racing to add battery storage before peak demand hits.")
            self.assertEqual(ep_rec["summary"], "Utilities are adding grid-scale batteries to prevent blackouts.")

    def test_main_acc2_fb_paused_publishes_yt_stages_ig_and_skips_meta_api(self):
        import contextlib
        import hashlib
        from unittest import mock

        ep_name = "2026-12-20_FW_EP16_Paused_FB_Test"
        folder_id = "folder_ep16"
        mp4_bytes = b"fake-mp4-binary-payload-for-paused-fb-test"
        mp4_sha = hashlib.sha256(mp4_bytes).hexdigest().lower()
        meta_obj = {
            "facebook": {
                "title": "Why Grid Storage Costs Are Dropping Fast",
                "caption": "Utility battery installations hit a record high across major U.S. power markets.",
            },
            "youtube": {
                "title": "Why Grid Storage Costs Are Dropping Fast",
                "description": "Clean summary for YouTube.",
            },
            "summary": "Battery storage deployments are accelerating.",
        }

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            ep_log_path = tmp_path / "folded_world_episodes.json"
            ep_log_path.write_text("[]", encoding="utf-8")
            metrics_path = tmp_path / "youtube_metrics.json"
            metrics_path.write_text(
                json.dumps({"channels": {"folded_world": {"videos": [{"format": "9:16", "views": 120}]}}}),
                encoding="utf-8",
            )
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
                mock.patch.object(fw, "resolve_fw_facebook", side_effect=AssertionError("Must not resolve FB while acc2 paused")),
                mock.patch.object(fw, "publish_reel_via_composio", side_effect=AssertionError("Must not publish FB while acc2 paused")),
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
                mock.patch.object(fw, "is_fb_disabled", return_value=False),
                mock.patch.object(fw, "get_paused_account_groups", return_value={"acc2"}),
                mock.patch.object(fw, "get_comment_paused_account_groups", return_value={"acc2"}),
                mock.patch.object(
                    fw,
                    "evaluate_fw_yt_daily_cap",
                    return_value={
                        "allowed": True,
                        "recent_uploads": 0,
                        "active_cap": 1,
                        "window_hours": 24,
                        "stage": "week1_cooldown_1_per_day",
                        "week_number": 1,
                        "day_number": 3,
                        "vn_date": "2026-12-20",
                        "current_slot_vn": "20:00",
                        "selected_slots_vn": ["20:00"],
                        "slot_decision": "selected_slot",
                        "block_reason": "",
                        "hours_since_last_yt": None,
                    },
                ),
                mock.patch.object(fw, "upload_youtube_video_resumable", return_value="yt_ep16_id"),
                mock.patch.object(fw, "cleanup_old_release_assets"),
                mock.patch.object(fw, "upload_mp4_to_release", return_value="https://example.com/fw_ep16.mp4"),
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
            self.assertEqual(deleted_folders, [])
            saved = json.loads(ep_log_path.read_text(encoding="utf-8"))
            ep_rec = next(item for item in saved if item.get("episode") == ep_name)
            self.assertFalse(ep_rec["fb_published"])
            self.assertTrue(ep_rec["yt_published"])
            self.assertEqual(ep_rec["yt_video_id"], "yt_ep16_id")
            self.assertEqual(ep_rec["fb_video_url"], "https://example.com/fw_ep16.mp4")

    def test_main_fb_disabled_publishes_yt_stages_ig_and_cleans_drive_without_fb(self):
        import contextlib
        import hashlib
        from unittest import mock

        ep_name = "2026-12-22_FW_EP18_FB_Disabled_Test"
        folder_id = "folder_ep18"
        mp4_bytes = b"fake-mp4-binary-payload-for-fb-disabled-test"
        mp4_sha = hashlib.sha256(mp4_bytes).hexdigest().lower()
        meta_obj = {
            "youtube": {
                "title": "Why U.S. Grid Transformers Face 3-Year Waits",
                "description": "Clean summary for YouTube.",
            },
            "summary": "Transformer lead times are stretching past three years.",
        }

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            ep_log_path = tmp_path / "folded_world_episodes.json"
            ep_log_path.write_text("[]", encoding="utf-8")
            metrics_path = tmp_path / "youtube_metrics.json"
            metrics_path.write_text(
                json.dumps({"channels": {"folded_world": {"videos": [{"format": "9:16", "views": 120}]}}}),
                encoding="utf-8",
            )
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

            patches = [
                mock.patch.object(fw, "EPISODES_LOG_PATH", ep_log_path),
                mock.patch.object(fw, "YOUTUBE_METRICS_PATH", metrics_path),
                mock.patch.object(fw, "get_gdrive_client", return_value={"mode": "oauth"}),
                mock.patch.object(fw, "verify_drive_account"),
                mock.patch.object(fw, "resolve_fw_facebook", side_effect=AssertionError("Must not resolve FB when fb_disabled")),
                mock.patch.object(fw, "publish_reel_via_composio", side_effect=AssertionError("Must not publish FB when fb_disabled")),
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
                mock.patch.object(
                    fw,
                    "evaluate_fw_yt_daily_cap",
                    return_value={
                        "allowed": True,
                        "recent_uploads": 0,
                        "active_cap": 1,
                        "window_hours": 24,
                        "stage": "week1_cooldown_1_per_day",
                        "week_number": 1,
                        "day_number": 5,
                        "vn_date": "2026-12-22",
                        "current_slot_vn": "20:00",
                        "selected_slots_vn": ["20:00"],
                        "slot_decision": "selected_slot",
                        "block_reason": "",
                        "hours_since_last_yt": None,
                    },
                ),
                mock.patch.object(fw, "upload_youtube_video_resumable", return_value="yt_ep18_id"),
                mock.patch.object(fw, "cleanup_old_release_assets"),
                mock.patch.object(fw, "upload_mp4_to_release", return_value="https://example.com/fw_ep18.mp4"),
                mock.patch.object(
                    fw,
                    "drive_delete_folder",
                    side_effect=lambda s, a, fid: deleted_folders.append(fid),
                ),
                mock.patch.object(fw, "write_step_summary"),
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
            self.assertFalse(ep_rec["fb_published"])
            self.assertTrue(ep_rec["yt_published"])
            self.assertEqual(ep_rec["yt_video_id"], "yt_ep18_id")
            self.assertEqual(ep_rec["fb_video_url"], "https://example.com/fw_ep18.mp4")

        # When YT cap is reached and FB is disabled, defer instead of marking yt_skipped_cap or deleting Drive
        self.assertFalse(fw.is_episode_drive_cleanup_ready({"yt_published": False, "fb_video_url": "https://example.com/a.mp4"}, fb_disabled=True))
        self.assertFalse(fw.is_episode_drive_cleanup_ready({"yt_published": True, "fb_video_url": ""}, fb_disabled=True))
        self.assertTrue(fw.is_episode_drive_cleanup_ready({"yt_published": True, "fb_video_url": "https://example.com/a.mp4"}, fb_disabled=True))

    def test_resolve_episode_integrity_supports_v2_total_size_and_enforces_fail_closed(self):
        # EP32-style manifest: total_size + string part list, no sha256
        parts_ok = [
            {"id": "p1", "name": "EP32.mp4.part001"},
            {"id": "p2", "name": "EP32.mp4.part002"},
        ]
        res_ep32 = fw.resolve_episode_integrity(
            {"episode": "EP32", "total_size": 18577040, "parts": ["EP32.mp4.part001", "EP32.mp4.part002"]},
            {},
            parts=parts_ok,
            ep_name="2026-12-30_FW_EP32_Meta_AI_Public_vs_Private",
        )
        self.assertEqual(res_ep32["expected_sha256"], "")
        self.assertEqual(res_ep32["expected_bytes"], 18577040)
        self.assertEqual(res_ep32["expected_part_count"], 2)

        # EP35-style manifest: total_size + sha256 + object parts
        res_ep35 = fw.resolve_episode_integrity(
            {
                "total_size": 20588301,
                "sha256": "ABCDEF0123",
                "part_count": 2,
                "parts": [{"filename": "EP32.mp4.part001", "size": 100}, {"filename": "EP32.mp4.part002", "size": 200}],
            },
            {},
            parts=parts_ok,
        )
        self.assertEqual(res_ep35["expected_sha256"], "abcdef0123")
        self.assertEqual(res_ep35["expected_bytes"], 20588301)

        # Nested video_file metadata fallback
        res_nested = fw.resolve_episode_integrity(
            {},
            {"video_file": {"total_sha256": "DEADBEEF", "size_bytes": 999}},
        )
        self.assertEqual(res_nested["expected_sha256"], "deadbeef")
        self.assertEqual(res_nested["expected_bytes"], 999)

        # sha256-only manifest (no byte size) passes cleanly
        res_sha_only = fw.resolve_episode_integrity({"sha256": "0123ABCD"}, {}, parts=[])
        self.assertEqual(res_sha_only["expected_sha256"], "0123abcd")
        self.assertIsNone(res_sha_only["expected_bytes"])

        # Fail-closed: missing both sha256 and byte size
        with self.assertRaises(RuntimeError):
            fw.resolve_episode_integrity({}, {}, ep_name="EP_EMPTY")

        # Fail-closed: non-numeric or non-positive total_size and invalid part_count
        with self.assertRaises(RuntimeError):
            fw.resolve_episode_integrity({"total_size": "12MB"}, {}, ep_name="EP_BAD_SIZE")
        with self.assertRaises(RuntimeError):
            fw.resolve_episode_integrity({"total_size": 0}, {}, ep_name="EP_ZERO_SIZE")
        with self.assertRaises(RuntimeError):
            fw.resolve_episode_integrity({"total_size": 1000, "part_count": "xyz"}, {}, ep_name="EP_BAD_COUNT")

        # Fail-closed: manifest declares parts but 0 part files found on Drive
        with self.assertRaises(RuntimeError):
            fw.resolve_episode_integrity(
                {"total_size": 1000, "parts": ["EP32.mp4.part001", "EP32.mp4.part002"]},
                {},
                parts=[],
                ep_name="EP_MISSING_ALL_PARTS",
            )

        # Fail-closed: part count mismatch on Drive
        with self.assertRaises(RuntimeError):
            fw.resolve_episode_integrity(
                {"total_size": 1000, "parts": ["EP32.mp4.part001", "EP32.mp4.part002", "EP32.mp4.part003"]},
                {},
                parts=parts_ok,
                ep_name="EP_TRUNCATED_PARTS",
            )

        # Fail-closed: part filename mismatch on Drive
        with self.assertRaises(RuntimeError):
            fw.resolve_episode_integrity(
                {"total_size": 1000, "parts": ["EP32.mp4.part001", "EP32.mp4.part999"]},
                {},
                parts=parts_ok,
                ep_name="EP_WRONG_PART_NAME",
            )

    def test_main_size_only_manifest_publishes_and_dedups_post_download_sha256(self):
        import contextlib
        import hashlib
        from unittest import mock

        ep_name = "2026-12-30_FW_EP32_Meta_AI_Public_vs_Private"
        folder_id = "folder_ep32"
        part1 = b"part-one-video-bytes-"
        part2 = b"part-two-video-bytes-end"
        full_bytes = part1 + part2
        full_sha = hashlib.sha256(full_bytes).hexdigest().lower()
        meta_obj = {
            "youtube": {
                "title": "Meta's Public AI Promise vs. Private Leak",
                "description": "Leaked audio revealed a starkly different internal forecast.",
            },
            "summary": "Leaked audio contrasted with public AI messaging.",
        }
        manifest_obj = {
            "episode": "EP32",
            "filename": "EP32.mp4",
            "total_size": len(full_bytes),
            "parts": ["EP32.mp4.part001", "EP32.mp4.part002"],
        }
        ready_files = [
            {"id": "manifest_id", "name": "manifest.json"},
            {"id": "meta_id", "name": "metadata.json"},
            {"id": "p1_id", "name": "EP32.mp4.part001"},
            {"id": "p2_id", "name": "EP32.mp4.part002"},
        ]

        def _fake_download(session, drive_auth, file_id):
            if file_id == "meta_id":
                return json.dumps(meta_obj).encode("utf-8")
            if file_id == "manifest_id":
                return json.dumps(manifest_obj).encode("utf-8")
            return b""

        def _fake_stream(session, drive_auth, file_id, fh, hasher=None):
            chunk = part1 if file_id == "p1_id" else part2
            fh.write(chunk)
            if hasher is not None:
                hasher.update(chunk)
            return len(chunk)

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            ep_log_path = tmp_path / "folded_world_episodes.json"
            ep_log_path.write_text("[]", encoding="utf-8")
            metrics_path = tmp_path / "youtube_metrics.json"
            metrics_path.write_text(json.dumps({"channels": {"folded_world": {"videos": []}}}), encoding="utf-8")
            deleted_folders: list[str] = []

            def _run_once(upload_mock):
                patches = [
                    mock.patch.object(fw, "EPISODES_LOG_PATH", ep_log_path),
                    mock.patch.object(fw, "YOUTUBE_METRICS_PATH", metrics_path),
                    mock.patch.object(fw, "get_gdrive_client", return_value={"mode": "oauth"}),
                    mock.patch.object(fw, "verify_drive_account"),
                    mock.patch.object(fw, "is_fb_disabled", return_value=True),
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
                    mock.patch.object(fw, "drive_download_bytes", side_effect=_fake_download),
                    mock.patch.object(fw, "drive_stream_to_file", side_effect=_fake_stream),
                    mock.patch.object(
                        fw,
                        "evaluate_fw_yt_daily_cap",
                        return_value={
                            "allowed": True,
                            "recent_uploads": 0,
                            "active_cap": 3,
                            "window_hours": 24,
                            "stage": "week3_full_3_per_day",
                            "week_number": 3,
                            "day_number": 15,
                            "vn_date": "2027-01-01",
                            "current_slot_vn": "06:30",
                            "selected_slots_vn": ["00:30", "06:30", "20:00"],
                            "slot_decision": "selected_slot",
                            "block_reason": "",
                            "hours_since_last_yt": None,
                        },
                    ),
                    mock.patch.object(fw, "upload_youtube_video_resumable", upload_mock),
                    mock.patch.object(fw, "cleanup_old_release_assets"),
                    mock.patch.object(fw, "upload_mp4_to_release", return_value="https://example.com/fw_ep32.mp4"),
                    mock.patch.object(
                        fw,
                        "drive_delete_folder",
                        side_effect=lambda s, a, fid: deleted_folders.append(fid),
                    ),
                    mock.patch.object(fw, "write_step_summary"),
                    mock.patch.object(sys, "argv", ["folded_world_queue_publisher.py", "--platform", "both", "--skip-jitter"]),
                ]
                with contextlib.ExitStack() as stack:
                    for p in patches:
                        stack.enter_context(p)
                    return fw.main()

            # First run: publishes cleanly using total_size + parts validation and stores computed sha256
            rc1 = _run_once(mock.MagicMock(return_value="yt_ep32_id"))
            self.assertEqual(rc1, 0)
            self.assertEqual(deleted_folders, [folder_id])
            saved = json.loads(ep_log_path.read_text(encoding="utf-8"))
            self.assertEqual(saved[0]["sha256"], full_sha)
            self.assertEqual(saved[0]["bytes"], len(full_bytes))
            self.assertTrue(saved[0]["yt_published"])

            # Second run under a new folder/name with identical bytes & no manifest sha256: skipped post-download
            ep_name = "2027-01-01_FW_EP32_Reupload"
            folder_id = "folder_ep32_dup"
            upload_spy = mock.MagicMock(side_effect=AssertionError("Duplicate SHA-256 must not re-upload"))
            rc2 = _run_once(upload_spy)
            self.assertEqual(rc2, 0)
            self.assertEqual(deleted_folders, ["folder_ep32", "folder_ep32_dup"])


if __name__ == "__main__":
    unittest.main()
