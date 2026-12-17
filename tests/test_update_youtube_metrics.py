import sys
import unittest
from pathlib import Path
from unittest import mock

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import generate_youtube_oauth_token as oauth_helper  # noqa: E402
import update_youtube_metrics as uym  # noqa: E402


class _FakeResponse:
    def __init__(self, status_code: int, payload: dict):
        self.status_code = status_code
        self._payload = payload
        self.text = str(payload)

    def json(self) -> dict:
        return self._payload


class TestUpdateYouTubeMetricsOAuth(unittest.TestCase):
    def test_fetch_youtube_analytics_direct_oauth(self) -> None:
        session = mock.MagicMock()

        def fake_get(url: str, headers=None, timeout=20):
            if "dimensions=day" in url:
                return _FakeResponse(
                    200,
                    {
                        "columnHeaders": [
                            {"name": "day"},
                            {"name": "views"},
                            {"name": "estimatedMinutesWatched"},
                            {"name": "subscribersGained"},
                        ],
                        "rows": [["2026-12-16", 120, 42, 2]],
                    },
                )
            if "dimensions=video" in url:
                return _FakeResponse(
                    200,
                    {
                        "columnHeaders": [
                            {"name": "video"},
                            {"name": "views"},
                            {"name": "estimatedMinutesWatched"},
                            {"name": "averageViewDuration"},
                            {"name": "averageViewPercentage"},
                            {"name": "likes"},
                            {"name": "comments"},
                            {"name": "subscribersGained"},
                        ],
                        "rows": [["vid_fw_1", 95, 30, 19, 76.5, 4, 1, 1]],
                    },
                )
            return _FakeResponse(
                200,
                {
                    "columnHeaders": [
                        {"name": "views"},
                        {"name": "estimatedMinutesWatched"},
                        {"name": "averageViewDuration"},
                        {"name": "averageViewPercentage"},
                        {"name": "likes"},
                        {"name": "comments"},
                        {"name": "subscribersGained"},
                        {"name": "subscribersLost"},
                    ],
                    "rows": [[150, 60, 24, 72.4, 8, 2, 3, 1]],
                },
            )

        session.get.side_effect = fake_get
        with mock.patch.object(uym.time, "sleep"):
            ya = uym.fetch_youtube_analytics(
                session,
                comp_key="",
                start_28d="2026-11-20",
                end_date="2026-12-18",
                oauth_token="ya29.test",
            )

        self.assertTrue(ya["connected"])
        self.assertEqual(ya["status"], "ok")
        self.assertEqual(ya["auth_mode"], "oauth")
        self.assertEqual(ya["overview"]["watch_hours_28d"], 1.0)
        self.assertEqual(ya["overview"]["avg_view_duration_sec_28d"], 24)
        self.assertEqual(ya["overview"]["avg_view_percentage_28d"], 72.4)
        self.assertEqual(len(ya["daily_28d"]), 1)
        self.assertEqual(ya["by_video"]["vid_fw_1"]["avg_view_duration_sec"], 19)
        self.assertEqual(ya["by_video"]["vid_fw_1"]["avg_view_percentage"], 76.5)

    def test_fetch_youtube_analytics_oauth_403_falls_back_to_composio(self) -> None:
        session = mock.MagicMock()
        session.get.return_value = _FakeResponse(
            403,
            {
                "error": {
                    "code": 403,
                    "message": "Request had insufficient authentication scopes.",
                    "errors": [{"reason": "insufficientPermissions", "message": "Insufficient Permission"}],
                }
            },
        )
        composio_tot = (
            200,
            {
                "columnHeaders": [
                    {"name": "views"},
                    {"name": "estimatedMinutesWatched"},
                    {"name": "averageViewDuration"},
                    {"name": "averageViewPercentage"},
                    {"name": "likes"},
                    {"name": "comments"},
                    {"name": "subscribersGained"},
                    {"name": "subscribersLost"},
                ],
                "rows": [[200, 90, 27, 68.0, 10, 1, 2, 0]],
            },
        )
        composio_empty = (200, {"columnHeaders": [], "rows": []})
        with (
            mock.patch.object(uym, "composio_proxy_get", side_effect=[composio_tot, composio_empty, composio_empty]),
            mock.patch.object(uym.time, "sleep"),
        ):
            ya = uym.fetch_youtube_analytics(
                session,
                comp_key="comp_key_test",
                start_28d="2026-11-20",
                end_date="2026-12-18",
                oauth_token="ya29.limited",
            )

        self.assertTrue(ya["connected"])
        self.assertEqual(ya["auth_mode"], "composio")
        self.assertEqual(ya["overview"]["avg_view_duration_sec_28d"], 27)

    def test_collect_folded_world_channel_merges_analytics_and_retention(self) -> None:
        session = mock.MagicMock()
        ga4 = {"connected": True, "status": "ok", "campaigns": {}, "campaign_list": []}
        data_videos = {
            "vid_fw_1": {
                "video_id": "vid_fw_1",
                "title": "EP01",
                "published_at": "2026-12-14T10:00:00Z",
                "duration_seconds": 45.0,
                "privacy_status": "public",
                "views": 100,
                "likes": 5,
                "comments": 1,
                "watch_url": "https://youtu.be/vid_fw_1",
            }
        }
        ya_payload = {
            "connected": True,
            "status": "ok",
            "auth_mode": "oauth",
            "overview": {
                "views_28d": 100,
                "watch_minutes_28d": 45,
                "watch_hours_28d": 0.75,
                "avg_view_duration_sec_28d": 27,
                "avg_view_percentage_28d": 60.0,
                "likes_28d": 5,
                "comments_28d": 1,
                "subscribers_gained_28d": 2,
                "subscribers_lost_28d": 0,
            },
            "daily_28d": [{"date": "2026-12-14", "views": 100, "watch_hours": 0.75, "subscribers_gained": 2}],
            "by_video": {
                "vid_fw_1": {
                    "views": 100,
                    "watch_hours": 0.75,
                    "avg_view_duration_sec": 27,
                    "avg_view_percentage": 60.0,
                    "likes": 5,
                    "comments": 1,
                    "subscribers_gained": 2,
                }
            },
        }
        with (
            mock.patch.object(uym, "_load_fw_episodes_as_registry", return_value={}),
            mock.patch.object(uym, "fetch_data_api_videos", return_value=(True, 3, data_videos, "ok", "oauth")),
            mock.patch.object(uym, "get_youtube_oauth_access_token", return_value=("ya29.fw", None)),
            mock.patch.object(uym, "fetch_youtube_analytics", return_value=ya_payload),
            mock.patch.object(uym, "fetch_video_retention_30s", return_value=51.2),
            mock.patch.object(uym.time, "sleep"),
        ):
            out = uym.collect_folded_world_channel(
                session,
                prev_fw={},
                ga4=ga4,
                start_28d="2026-11-20",
                yt_api_key="",
                end_date="2026-12-18",
            )

        self.assertTrue(out["sources"]["youtube_analytics"]["connected"])
        self.assertEqual(out["sources"]["youtube_analytics"]["status"], "ok")
        self.assertEqual(out["sources"]["youtube_analytics"]["auth_mode"], "oauth")
        self.assertEqual(out["overview"]["avg_view_duration_sec_28d"], 27)
        self.assertEqual(out["overview"]["avg_view_percentage_28d"], 60.0)
        self.assertEqual(out["overview"]["watch_hours_28d"], 0.75)
        self.assertEqual(len(out["daily_28d"]), 1)
        self.assertEqual(out["videos"][0]["retention_30s_pct"], 51.2)
        self.assertEqual(out["videos"][0]["avg_view_duration_sec"], 27)

    def test_collect_folded_world_channel_preserves_prev_on_analytics_error(self) -> None:
        session = mock.MagicMock()
        ga4 = {"connected": True, "status": "ok", "campaigns": {}, "campaign_list": []}
        prev_fw = {
            "overview": {
                "subscribers_total": 2,
                "watch_hours_28d": 1.5,
                "watch_minutes_28d": 90,
                "avg_view_duration_sec_28d": 22,
                "avg_view_percentage_28d": 55.0,
                "subscribers_gained_28d": 1,
                "subscribers_lost_28d": 0,
            },
            "daily_28d": [{"date": "2026-12-15", "views": 50, "watch_hours": 0.5, "subscribers_gained": 1}],
            "videos": [],
        }
        ya_fail = {"connected": False, "status": "http_403:insufficientPermissions", "auth_mode": "none", "overview": {}, "daily_28d": [], "by_video": {}}
        with (
            mock.patch.object(uym, "_load_fw_episodes_as_registry", return_value={}),
            mock.patch.object(uym, "fetch_data_api_videos", return_value=(True, 2, {}, "ok", "oauth")),
            mock.patch.object(uym, "get_youtube_oauth_access_token", return_value=("ya29.fw", None)),
            mock.patch.object(uym, "fetch_youtube_analytics", return_value=ya_fail),
        ):
            out = uym.collect_folded_world_channel(
                session,
                prev_fw=prev_fw,
                ga4=ga4,
                start_28d="2026-11-20",
                yt_api_key="",
                end_date="2026-12-18",
            )

        self.assertFalse(out["sources"]["youtube_analytics"]["connected"])
        self.assertEqual(out["overview"]["avg_view_duration_sec_28d"], 22)
        self.assertEqual(out["overview"]["watch_hours_28d"], 1.5)
        self.assertEqual(len(out["daily_28d"]), 1)

    def test_oauth_helper_scopes_and_presets(self) -> None:
        self.assertIn("https://www.googleapis.com/auth/youtube.upload", oauth_helper.DEFAULT_SCOPES)
        self.assertIn("https://www.googleapis.com/auth/youtube.force-ssl", oauth_helper.DEFAULT_SCOPES)
        self.assertIn("https://www.googleapis.com/auth/yt-analytics.readonly", oauth_helper.DEFAULT_SCOPES)
        self.assertEqual(
            oauth_helper.CHANNEL_PRESETS["folded_world"]["channel_id"],
            "UCNnfExCxLPsuV4cZ_C5Emog",
        )


if __name__ == "__main__":
    unittest.main()
