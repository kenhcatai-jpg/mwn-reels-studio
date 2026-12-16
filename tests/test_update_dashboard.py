import sys
import unittest
from pathlib import Path
from unittest.mock import patch

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import update_dashboard as ud


class TestUpdateDashboardDedup(unittest.TestCase):
    def test_fetch_page_posts_does_not_mix_posted_reels_when_api_has_fewer_than_10(self):
        pid = "1530560513468874"
        api_posts = [
            {"id": f"{pid}_12210000000000000{i}", "created_time": "2026-12-16T08:00:00+0000"}
            for i in range(7)
        ]
        mock_resp = {
            "data": {
                "results": [
                    {"successful": True, "response": {"data": {"data": api_posts}}}
                ]
            }
        }
        posted_reels = [
            {"channel": "pc", "page_id": pid, "post_id": "1013555735153055", "posted_at": "2026-12-13T00:00:00+00:00"},
            {"channel": "pc", "page_id": pid, "post_id": "1196881846124098", "posted_at": "2026-12-14T00:00:00+00:00"},
        ]
        existing_latest = {
            f"{pid}_1013555735153055": {"created_date": "2026-12-13", "last_seen": "2026-12-15"},
            f"{pid}_122100000000000009": {"created_date": "2026-12-12", "last_seen": "2026-12-15"},
        }
        out_api_ids = set()
        with patch.object(ud, "mcp_exec", return_value=mock_resp):
            items = ud.fetch_page_posts(
                "fake-key",
                pid,
                "Plain Context",
                existing_latest,
                posted_reels=posted_reels,
                channel_key="pc",
                out_api_ids=out_api_ids,
            )

        returned_ids = [oid for oid, _ in items]
        self.assertEqual(len(out_api_ids), 7)
        self.assertNotIn(f"{pid}_1013555735153055", returned_ids)
        self.assertNotIn(f"{pid}_1196881846124098", returned_ids)
        self.assertIn(f"{pid}_122100000000000009", returned_ids)

    def test_fetch_page_posts_falls_back_to_posted_reels_only_when_empty(self):
        pid = "1530560513468874"
        empty_resp = {"data": {"results": [{"successful": True, "response": {"data": {"data": []}}}]}}
        posted_reels = [
            {"channel": "pc", "page_id": pid, "post_id": "1013555735153055", "posted_at": "2026-12-13T00:00:00+00:00"},
        ]
        with patch.object(ud, "mcp_exec", return_value=empty_resp):
            items = ud.fetch_page_posts(
                "fake-key",
                pid,
                "Plain Context",
                existing_latest={},
                posted_reels=posted_reels,
                channel_key="pc",
            )
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0][0], f"{pid}_1013555735153055")

    def test_purge_duplicate_reel_aliases_removes_only_reel_aliases(self):
        pid = "1530560513468874"
        pstate = {
            "latest_lifetime": {
                f"{pid}_122108848293569613": {"reach": 84, "views": 88},
                f"{pid}_1013555735153055": {"reach": 84, "views": 88},
                f"{pid}_999999999999999": {"reach": 12, "views": 15},  # non-reel photo post
            },
            "prev_day_lifetime": {
                f"{pid}_122108848293569613": {"reach": 80, "views": 84},
                f"{pid}_1013555735153055": {"reach": 80, "views": 84},
                f"{pid}_999999999999999": {"reach": 10, "views": 12},
            },
        }
        reel_vids = {"1013555735153055"}
        removed = ud.purge_duplicate_reel_aliases(pstate, reel_vids)
        self.assertEqual(removed, [f"{pid}_1013555735153055"])
        self.assertNotIn(f"{pid}_1013555735153055", pstate["latest_lifetime"])
        self.assertNotIn(f"{pid}_1013555735153055", pstate["prev_day_lifetime"])
        self.assertIn(f"{pid}_122108848293569613", pstate["latest_lifetime"])
        self.assertIn(f"{pid}_999999999999999", pstate["latest_lifetime"])


if __name__ == "__main__":
    unittest.main()
