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


if __name__ == "__main__":
    unittest.main()
