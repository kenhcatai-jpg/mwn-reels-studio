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

    def test_sanitize_hashtags_allows_up_to_two_unique_niche_tags(self):
        raw = "Grid load spikes #BreakingNews #USGrid #PowerOutage #usgrid #Preparedness #News"
        cleaned = pb.sanitize_hashtags(raw)
        tags = [m.group(0) for m in pb.re.finditer(r"(?<!\w)#[A-Za-z0-9_]+", cleaned)]
        self.assertEqual(tags, ["#USGrid", "#PowerOutage"])

    def test_format_bsky_post_text_guarantees_1_to_2_niche_hashtags_and_valid_utf8_facets(self):
        cases = [
            ("Business", "Federal Reserve officials held interest rates steady as tariff uncertainty clouds inflation forecasts."),
            ("US & Canada", "Senate negotiators advanced a bipartisan border and White House funding compromise late Tuesday."),
            ("Innovation", "Nvidia and TSMC accelerated next-generation AI chip packaging capacity across U.S. fabs."),
            ("Readiness", "ERCOT warned winter cold snaps could strain regional power grids and trigger local blackouts."),
        ]
        for cat, raw in cases:
            out = pb.format_bsky_post_text(raw, category=cat, style_key="wire_sharp")
            self.assertLessEqual(pb.count_graphemes(out), 300)
            facets = pb.build_hashtag_facets(out)
            self.assertGreaterEqual(len(facets), 1, f"Expected >=1 hashtag facet in: {out}")
            self.assertLessEqual(len(facets), 2, f"Expected <=2 hashtag facets in: {out}")
            raw_bytes = out.encode("utf-8")
            for f in facets:
                s = f["index"]["byteStart"]
                e = f["index"]["byteEnd"]
                tag = f["features"][0]["tag"]
                self.assertEqual(f["features"][0]["$type"], "app.bsky.richtext.facet#tag")
                self.assertEqual(raw_bytes[s:e].decode("utf-8"), f"#{tag}")
                self.assertNotIn(tag.lower(), pb.BANNED_TAGS)

    def test_format_bsky_post_text_preserves_300_grapheme_hard_cap_on_long_input(self):
        long_raw = (
            "Federal Reserve policymakers and Treasury economists warned that prolonged tariffs on imported "
            "semiconductors, industrial transformers, and consumer electronics could keep core inflation elevated "
            "well into next year while forcing U.S. manufacturers and regional utilities to delay capital spending "
            "across already stretched supply chains and power grid upgrades nationwide."
        )
        out = pb.format_bsky_post_text(long_raw, category="Business", style_key="stakes_brief")
        self.assertLessEqual(pb.count_graphemes(out), 300)
        self.assertRegex(out, pb.CTA_HINT_RE)
        facets = pb.build_hashtag_facets(out)
        self.assertGreaterEqual(len(facets), 1)
        self.assertLessEqual(len(facets), 2)
        raw_bytes = out.encode("utf-8")
        for f in facets:
            self.assertEqual(
                raw_bytes[f["index"]["byteStart"]:f["index"]["byteEnd"]].decode("utf-8"),
                f"#{f['features'][0]['tag']}",
            )

    def test_context_reply_abbreviation_safe_sentence_splitting(self):
        story = {
            "title": "New Tariff Rules Hit Industrial Importers",
            "category": "Business",
            "summary": "Importers brace for higher costs.",
        }
        report = {
            "paragraphs": [
                "New tariff rules take effect next month for industrial buyers.",
                (
                    "Analysts remain divided on how U.S. firms will absorb the tariff shock before Q3. "
                    "Sen. Kennedy and Rep. Garcia urged U.K. and Inc. partners in St. Louis on Jan. 15 "
                    "to publish updated guidance."
                ),
            ]
        }
        reply = pb.build_context_reply(story, report)
        self.assertNotIn("on how U.S. Follow", reply)
        self.assertIn("Analysts remain divided on how U.S. firms will absorb", reply)
        self.assertTrue(reply.endswith("Follow @mwnwire.live for live updates."))
        self.assertLessEqual(pb.count_graphemes(reply), 240)

        # Also test other abbreviations directly in split_sentences
        sample = (
            "Sen. Smith and Gov. Lee met Dr. Patel, Ms. Chen, and Mr. Brown of Acme Corp. No. 4 "
            "in St. Paul on Feb. 2 regarding U.K. trade. Markets closed higher."
        )
        sents = pb.split_sentences(sample)
        self.assertEqual(len(sents), 2)
        self.assertTrue(sents[0].endswith("trade."))
        self.assertEqual(sents[1], "Markets closed higher.")

    def test_build_reply_facets_for_mention_and_alerts_link(self):
        did = "did:plc:mwnwire123456"
        mention_reply = "Analysts remain divided on how U.S. firms will respond. Follow @mwnwire.live for live updates."
        m_facets = pb.build_reply_facets(mention_reply, did=did, handle="mwnwire.live")
        self.assertEqual(len(m_facets), 1)
        self.assertEqual(m_facets[0]["features"][0]["$type"], "app.bsky.richtext.facet#mention")
        self.assertEqual(m_facets[0]["features"][0]["did"], did)
        mb = mention_reply.encode("utf-8")
        self.assertEqual(
            mb[m_facets[0]["index"]["byteStart"]:m_facets[0]["index"]["byteEnd"]].decode("utf-8"),
            "@mwnwire.live",
        )

        alerts_reply = pb.build_context_reply({"category": "Readiness", "title": "Winter Grid Alert"}, {})
        l_facets = pb.build_reply_facets(alerts_reply, did=did, handle="mwnwire.live")
        self.assertEqual(len(l_facets), 1)
        self.assertEqual(l_facets[0]["features"][0]["$type"], "app.bsky.richtext.facet#link")
        self.assertEqual(l_facets[0]["features"][0]["uri"], "https://mwnwire.live/alerts.html")
        lb = alerts_reply.encode("utf-8")
        self.assertEqual(
            lb[l_facets[0]["index"]["byteStart"]:l_facets[0]["index"]["byteEnd"]].decode("utf-8"),
            "mwnwire.live/alerts.html",
        )

    def test_main_attaches_facets_to_post_and_context_reply(self):
        import os
        import tempfile

        fake_news = {
            "articles": [{
                "url": "https://example.com/us-grid-winter",
                "title": "ERCOT Warns U.S. Grid Operators of Tight Winter Reserves",
                "category": "Readiness",
                "summary": "ERCOT warned U.S. grid operators of tight winter reserves across Texas.",
                "image": "https://example.com/img.jpg",
            }]
        }
        fake_articles = {
            "https://example.com/us-grid-winter": {
                "paragraphs": [
                    "ERCOT warned U.S. grid operators that winter peak demand could tighten reserve margins across Texas as an Arctic cold front pushes overnight temperatures sharply lower across major metropolitan load centers.",
                    "Regional utilities are staging backup transformers, testing dual-fuel peaking units, and coordinating emergency dispatch protocols ahead of the Arctic cold front expected to hit distribution feeders later this week.",
                    "Local emergency officials urged households to test flashlights, verify battery backups, charge medical devices, and review offline heating safety plans before temperatures drop below freezing.",
                ]
            }
        }
        fake_slugs = {"https://example.com/us-grid-winter": "articles/ercot-winter-reserves.html"}
        created_records = []

        def fake_http(url, data=None, headers=None, method=None, timeout=25):
            if "news.json" in url:
                return fake_news
            if "articles.json" in url:
                return fake_articles
            if "slugs.json" in url:
                return fake_slugs
            if "getTrendingTopics" in url:
                return {"topics": []}
            if "createRecord" in url:
                created_records.append(data["record"])
                return {"uri": f"at://did:plc:mwn123/app.bsky.feed.post/p{len(created_records)}", "cid": f"cid{len(created_records)}"}
            return {}

        with tempfile.TemporaryDirectory() as td:
            old_cwd = Path.cwd()
            try:
                os.chdir(td)
                with mock.patch.dict(os.environ, {"BSKY_HANDLE": "mwnwire.live", "BSKY_APP_PASSWORD": "pw"}), \
                     mock.patch.object(pb, "GEMINI_KEYS", []), \
                     mock.patch.object(pb, "bsky_login", return_value={"accessJwt": "jwt", "did": "did:plc:mwn123"}), \
                     mock.patch.object(pb, "upload_thumb_blob", return_value=None), \
                     mock.patch.object(pb, "http_json", side_effect=fake_http), \
                     mock.patch.object(pb.time, "sleep"), \
                     mock.patch.object(sys, "argv", ["post_bluesky.py"]):
                    pb.main()
            finally:
                os.chdir(old_cwd)

        self.assertEqual(len(created_records), 2)
        main_rec, reply_rec = created_records
        self.assertGreaterEqual(len(main_rec["facets"]), 1)
        self.assertLessEqual(len(main_rec["facets"]), 2)
        self.assertEqual(main_rec["facets"][0]["features"][0]["$type"], "app.bsky.richtext.facet#tag")
        self.assertIn("facets", reply_rec)
        self.assertEqual(reply_rec["facets"][0]["features"][0]["$type"], "app.bsky.richtext.facet#link")
        self.assertEqual(reply_rec["facets"][0]["features"][0]["uri"], "https://mwnwire.live/alerts.html")

        # Also verify trending non-Readiness story posts mention facet in self-reply
        trend_news = {
            "articles": [{
                "url": "https://example.com/us-tariff-firms",
                "title": "White House Tariff Shift Leaves U.S. Manufacturers Recalculating Costs",
                "category": "Business",
                "summary": "Tariff uncertainty weighs on industrial orders.",
                "image": "https://example.com/img2.jpg",
            }]
        }
        trend_articles = {
            "https://example.com/us-tariff-firms": {
                "paragraphs": [
                    "Federal trade officials outlined staggered import duties affecting industrial machinery, electrical components, and raw steel shipments entering Gulf and Pacific ports over the next two quarters as domestic manufacturers review supplier contracts.",
                    "Analysts remain divided on how U.S. firms will absorb the tariff shock before Q3. Supply chain managers already report higher component quotes across Midwest factories, distribution hubs, and regional assembly lines heading into spring.",
                    "Retailers and regional distributors say contract renegotiations could pass part of the increase onto wholesale buyers unless targeted exemptions are clarified by federal trade regulators later this month.",
                ]
            }
        }
        trend_slugs = {"https://example.com/us-tariff-firms": "articles/us-tariff-firms.html"}
        trend_records = []

        def fake_http_trend(url, data=None, headers=None, method=None, timeout=25):
            if "news.json" in url:
                return trend_news
            if "articles.json" in url:
                return trend_articles
            if "slugs.json" in url:
                return trend_slugs
            if "getTrendingTopics" in url:
                return {"topics": [{"topic": "Tariff Manufacturers", "description": "U.S. tariff costs"}]}
            if "createRecord" in url:
                trend_records.append(data["record"])
                return {"uri": f"at://did:plc:mwn123/app.bsky.feed.post/t{len(trend_records)}", "cid": f"tcid{len(trend_records)}"}
            return {}

        with tempfile.TemporaryDirectory() as td:
            old_cwd = Path.cwd()
            try:
                os.chdir(td)
                with mock.patch.dict(os.environ, {"BSKY_HANDLE": "mwnwire.live", "BSKY_APP_PASSWORD": "pw"}), \
                     mock.patch.object(pb, "GEMINI_KEYS", []), \
                     mock.patch.object(pb, "bsky_login", return_value={"accessJwt": "jwt", "did": "did:plc:mwn123"}), \
                     mock.patch.object(pb, "upload_thumb_blob", return_value=None), \
                     mock.patch.object(pb, "http_json", side_effect=fake_http_trend), \
                     mock.patch.object(pb.time, "sleep"), \
                     mock.patch.object(sys, "argv", ["post_bluesky.py"]):
                    pb.main()
            finally:
                os.chdir(old_cwd)

        self.assertEqual(len(trend_records), 2)
        t_reply = trend_records[1]
        self.assertIn("on how U.S. firms will absorb", t_reply["text"])
        self.assertEqual(t_reply["facets"][0]["features"][0]["$type"], "app.bsky.richtext.facet#mention")
        self.assertEqual(t_reply["facets"][0]["features"][0]["did"], "did:plc:mwn123")


if __name__ == "__main__":
    unittest.main()
