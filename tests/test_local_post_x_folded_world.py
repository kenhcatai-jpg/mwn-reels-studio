import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import local_post_x_folded_world as xpub  # noqa: E402


class TestLocalPostXFoldedWorld(unittest.TestCase):
    def test_clean_x_copy_strips_hashtags_urls_em_dash_and_bait_question(self) -> None:
        raw = (
            "⚠️ ALERT: When a massive AI data center plugs into a local U.S. grid, "
            "utilities often pass the costly substation upgrades straight onto everyday families. "
            "Now congressional Democrats want to tax AI power use—while tech lobbyists warn it "
            "could slow America in the AI race. Read more at https://mwnwire.live/test.html "
            "Should Big Tech pay an energy tax to lower your electric bill? #FoldedWorld #AI"
        )
        cleaned = xpub.clean_x_copy(raw)
        self.assertNotIn("#", cleaned)
        self.assertNotIn("https://", cleaned)
        self.assertNotIn("mwnwire.live", cleaned)
        self.assertNotIn("\u2014", cleaned)
        self.assertNotIn("ALERT:", cleaned)
        self.assertNotIn("Should Big Tech", cleaned)
        self.assertIn("local U.S. grid,", cleaned)
        self.assertLessEqual(len(cleaned), 275)
        self.assertIn("\n\n", cleaned)

    def test_build_x_copy_rejects_raw_filename_and_honors_custom(self) -> None:
        with self.assertRaises(ValueError):
            xpub.build_x_copy({"episode": "2026-12-17_FW_EP10", "fb_title": "2026-12-17_FW_EP10_Tax_AI"})

        custom = xpub.build_x_copy({"episode": "ep10"}, custom_text="Custom X post copy.")
        self.assertEqual(custom, "Custom X post copy.")

        with self.assertRaises(ValueError):
            xpub.build_x_copy({"episode": "ep10"}, custom_text="x" * 281)

    def test_build_x_reply_text_normalizes_utm_to_x(self) -> None:
        url = (
            "https://mwnwire.live/articles/democrats-want-to-tax-ai-data-centers.html"
            "?utm_source=youtube&utm_medium=shorts&utm_campaign=folded_world"
        )
        reply = xpub.build_x_reply_text(url)
        self.assertTrue(reply.startswith("Full story: https://mwnwire.live/articles/"))
        self.assertIn("utm_source=x", reply)
        self.assertIn("utm_medium=social", reply)
        self.assertIn("utm_campaign=folded_world", reply)
        self.assertNotIn("utm_source=youtube", reply)

    def test_select_pending_episodes_respects_state_latest_fifo_and_force(self) -> None:
        episodes = [
            {"episode": "EP01", "fb_video_url": "https://example.com/1.mp4"},
            {"episode": "EP02", "fb_video_url": "https://example.com/2.mp4"},
            {"episode": "EP03", "fb_video_url": "https://example.com/3.mp4"},
        ]
        state = {"posted": {"EP03": {"tweet_url": "https://x.com/MWNWire/status/1"}}}

        latest = xpub.select_pending_episodes(episodes, state, latest_only=True, max_posts=1)
        self.assertEqual([e["episode"] for e in latest], ["EP02"])

        fifo = xpub.select_pending_episodes(episodes, state, latest_only=False, max_posts=2)
        self.assertEqual([e["episode"] for e in fifo], ["EP01", "EP02"])

        forced = xpub.select_pending_episodes(episodes, state, episode_filter="EP03", force=True)
        self.assertEqual([e["episode"] for e in forced], ["EP03"])

    def test_fail_loud_exits_nonzero_when_all_posts_fail(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            repo = tmp / "repo"
            (repo / "data").mkdir(parents=True)
            (repo / "data" / "folded_world_episodes.json").write_text(
                json.dumps([{"episode": "EP10", "fb_video_url": "https://example.com/v.mp4", "fb_caption": "Valid test caption for Folded World episode ten."}]),
                encoding="utf-8",
            )
            state_file = tmp / "state.json"
            lock_file = tmp / "run.lock"

            fake_pw = mock.MagicMock()
            fake_ctx = mock.MagicMock()
            fake_ctx.pages = [mock.MagicMock(url="https://x.com/home")]
            fake_pw.chromium.launch_persistent_context.return_value = fake_ctx
            fake_cm = mock.MagicMock()
            fake_cm.__enter__.return_value = fake_pw
            fake_cm.__exit__.return_value = False

            with (
                mock.patch.object(xpub, "DEFAULT_LOCK_FILE", lock_file),
                mock.patch.object(xpub, "DEFAULT_LOG_DIR", tmp / "logs"),
                mock.patch.object(xpub, "sync_playwright", return_value=fake_cm),
                mock.patch.object(xpub, "resolve_cdp_ws_url", return_value=None),
                mock.patch.object(xpub, "download_and_verify_video", side_effect=RuntimeError("boom")),
            ):
                rc = xpub.main([
                    "--no-fetch",
                    "--no-reply",
                    "--repo-dir", str(repo),
                    "--state-file", str(state_file),
                ])
            self.assertEqual(rc, 1)

    def test_verify_signed_in_handle_falls_back_to_profile_href_when_sidebar_collapsed(self) -> None:
        fake_page = mock.MagicMock()
        acct_loc = mock.MagicMock()
        acct_loc.first.inner_text.return_value = ""
        prof_loc = mock.MagicMock()
        prof_loc.count.return_value = 1
        prof_loc.first.get_attribute.return_value = "/MWNWire"

        def _locator(sel: str) -> mock.MagicMock:
            if "SideNav_AccountSwitcher_Button" in sel:
                return acct_loc
            return prof_loc

        fake_page.locator.side_effect = _locator
        self.assertEqual(xpub.verify_signed_in_handle(fake_page, "MWNWire"), "/MWNWire")

        prof_loc.first.get_attribute.return_value = "/OtherUser"
        with self.assertRaises(RuntimeError):
            xpub.verify_signed_in_handle(fake_page, "MWNWire")


if __name__ == "__main__":
    unittest.main()
