import json
import sys
import unittest
from pathlib import Path
from unittest import mock

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import post_bluesky as pb


class TestPostBluesky(unittest.TestCase):
    def test_strip_markdown_removes_headings_bold_bullets_and_preserves_hashtags(self):
        self.assertEqual(pb.strip_markdown("## What Happened"), "What Happened")
        self.assertEqual(pb.strip_markdown("### **Key Takeaways**"), "Key Takeaways")
        self.assertEqual(
            pb.strip_markdown("- *Grid strain* rose **18%** in [Texas](/articles/tx.html). #USGrid"),
            "Grid strain rose 18% in Texas. #USGrid",
        )
        self.assertEqual(pb.strip_markdown("__Important:__ check `data`."), "Important: check data.")
        self.assertEqual(pb.strip_markdown("###"), "")

    def test_context_reply_skips_markdown_headings_and_uses_clean_prose(self):
        story = {
            "title": "Europe faces escalating wildfire risk in protected zones",
            "category": "World",
            "summary": "Conservation areas are burning twice as fast.",
        }
        report = {
            "paragraphs": [
                "Protected ecosystems across Europe are now more than twice as likely to burn as twenty years ago.",
                "## What Happened",
                "**Satellite data** shows nearly a third of burned acreage between 2020 and 2025 sat inside conservation areas.",
                "## Why It Matters for U.S. Households",
                "- Monitor local air quality reports.",
            ]
        }
        reply = pb.build_context_reply(story, report)
        self.assertNotIn("##", reply)
        self.assertNotIn("**", reply)
        self.assertNotIn("What Happened", reply)
        self.assertIn("Satellite data shows nearly a third of burned acreage", reply)
        self.assertTrue(reply.endswith("Follow @mwnwire.live for live updates."))
        self.assertLessEqual(pb.count_graphemes(reply), 240)

    def test_context_reply_falls_back_to_card_summary_or_skips_when_only_headings(self):
        story = {"title": "Grid Update", "category": "US & Canada", "summary": ""}
        report_with_summary = {
            "paragraphs": ["## What Happened", "## Key Takeaways & Practical Checklist"],
            "card_summary": "## Summary\nPJM warned power reserves could tighten during this week's cold snap.",
        }
        reply = pb.build_context_reply(story, report_with_summary)
        self.assertNotIn("##", reply)
        self.assertIn("PJM warned power reserves could tighten", reply)

        report_empty = {
            "paragraphs": ["## What Happened", "### Overview", "- Bullet"],
            "card_summary": "## What Happened",
        }
        self.assertEqual(pb.build_context_reply(story, report_empty), "")

    def test_strip_third_party_attribution_openers(self):
        cases = [
            (
                "The New York Times reports a coalition of industry advocates is launching an ad campaign against anti-data-center rhetoric.",
                "A coalition of industry advocates is launching an ad campaign against anti-data-center rhetoric.",
            ),
            (
                "CBS News reports that U.S. households face persistent inflation pressure.",
                "U.S. households face persistent inflation pressure.",
            ),
            (
                "NPR reports Indiana lawmakers passed a bipartisan hospital-price bill.",
                "Indiana lawmakers passed a bipartisan hospital-price bill.",
            ),
            (
                "BBC Business reports UK inflation held steady at 3.6%.",
                "UK inflation held steady at 3.6%.",
            ),
            (
                "According to The Guardian, wildfire risk doubled in 20 years.",
                "Wildfire risk doubled in 20 years.",
            ),
        ]
        for raw, expected in cases:
            self.assertEqual(pb.strip_third_party_attribution(raw), expected)

        # Do not strip actual corporate/government news subjects
        subj = "Nvidia reports $35B in quarterly data-center revenue."
        self.assertEqual(pb.strip_third_party_attribution(subj), subj)

    def test_format_bsky_post_text_adds_cta_strips_markdown_and_caps_300_graphemes(self):
        raw = (
            "## What Happened\n"
            "The New York Times reports **2028 Democrats** are split over massive AI data centers "
            "as industry backers launch a multi-state ad blitz to flip local opposition. "
            "Utilities warn power demand could surge faster than new grid capacity arrives. #AI #BreakingNews"
        )
        formatted = pb.format_bsky_post_text(raw, category="US & Canada", style_key="tension_point")
        self.assertNotIn("##", formatted)
        self.assertNotIn("**", formatted)
        self.assertNotIn("What Happened", formatted)
        self.assertFalse(formatted.lower().startswith("the new york times reports"))
        self.assertNotIn("#BreakingNews", formatted)
        self.assertLessEqual(pb.count_graphemes(formatted), 300)
        self.assertRegex(formatted, pb.CTA_HINT_RE)
        self.assertFalse(formatted.endswith("👇."))

    def test_build_clean_fallback_formats_curiosity_hook_with_cta(self):
        story = {
            "title": "Indiana Lawmakers Threaten Hospital Tax-Exempt Status Over Prices",
            "category": "US & Canada",
        }
        report = {
            "paragraphs": [
                "NPR reports Indiana lawmakers passed a bipartisan measure threatening the tax-exempt status of health systems that exceed state price limits.",
                "## What Happened",
            ]
        }
        out = pb.build_clean_fallback(story, report, style_key="stakes_brief")
        self.assertNotIn("NPR reports", out)
        self.assertNotIn("##", out)
        self.assertLessEqual(pb.count_graphemes(out), 300)
        self.assertRegex(out, pb.CTA_HINT_RE)

    def test_ai_write_bsky_post_sanitizes_mocked_gemini_output(self):
        story = {
            "title": "Nvidia CEO Jensen Huang Skips Trump G20 Dinner",
            "category": "US & Canada",
            "summary": "Jensen Huang skipped the G20 dinner.",
        }
        report = {
            "paragraphs": [
                "Nvidia CEO Jensen Huang will skip President Trump's G20 dinner even as rival tech billionaires attend.",
                "## What Happened",
                "The chipmaker faces competing pressure from Washington export rules and global AI buyers.",
            ]
        }
        fake_response = {
            "candidates": [{
                "content": {
                    "parts": [{
                        "text": "The New York Times reports **Nvidia** CEO Jensen Huang is skipping Donald Trump's G20 dinner while rival tech chiefs court the White House. #Nvidia"
                    }]
                }
            }]
        }
        with mock.patch.object(pb, "GEMINI_KEYS", ["fake-key"]), \
             mock.patch.object(pb, "KEY_IDX", {m: 0 for m in pb.GEMINI_MODELS}), \
             mock.patch.object(pb, "http_json", return_value=fake_response):
            out = pb.ai_write_bsky_post(story, report, "stakes_brief", [])

        self.assertFalse(out.startswith("The New York Times reports"))
        self.assertNotIn("**", out)
        self.assertIn("Nvidia", out)
        self.assertIn("#Nvidia", out)
        self.assertRegex(out, pb.CTA_HINT_RE)
        self.assertLessEqual(pb.count_graphemes(out), 300)

    def test_utm_params_preserved(self):
        url = pb.build_bsky_utm_url(
            "https://mwnwire.live/articles/sample-123.html",
            category="US & Canada",
            style_key="tension_point",
        )
        self.assertIn("utm_source=bsky", url)
        self.assertIn("utm_medium=social", url)
        self.assertIn("utm_campaign=bsky_us_canada", url)
        self.assertIn("utm_content=tension_point", url)


if __name__ == "__main__":
    unittest.main()
