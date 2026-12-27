import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import check_undefined_names as cun
import harness_ledger as hl
import update_web_health as uwh


class TestGuardrailsAndHealth(unittest.TestCase):
    def test_ast_checker_catches_ch_cfg_and_missing_import(self):
        broken_code = """
def publish_loop():
    for ch in ("ed", "am"):
        print(ch_cfg["name"])
    m = re.search(r"\\d+", "123")
    return _parse_ts("2026-12-16T00:00:00Z")
"""
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "broken.py"
            p.write_text(broken_code, encoding="utf-8")
            issues = cun.find_undefined_names(p)
        names = {name for _, name in issues}
        self.assertEqual(names, {"ch_cfg", "re", "_parse_ts"})

    def test_ast_checker_allows_valid_python(self):
        valid_code = """
from __future__ import annotations
import re
from pathlib import Path

def helper(items: list[str]) -> list[str]:
    out = [x.strip() for x in items if (m := re.match(r"\\w+", x))]
    try:
        Path(".").exists()
    except Exception as exc:
        _ = str(exc)
    return out
"""
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "valid.py"
            p.write_text(valid_code, encoding="utf-8")
            issues = cun.find_undefined_names(p)
        self.assertEqual(issues, [])

    def _write_json(self, path: Path, payload: object) -> None:
        path.write_text(json.dumps(payload, indent=2), encoding="utf-8")

    def _seed_healthy_base(self, data_dir: Path, now_utc: datetime) -> None:
        iso_now = now_utc.isoformat()
        self._write_json(data_dir / "web_health.json", {"updated_at": iso_now, "health": {"status_code": 200, "seo_score": 100}})
        self._write_json(data_dir / "ga4_metrics.json", {"updated_at": iso_now, "status": "ok"})
        self._write_json(data_dir / "metrics_history.json", {"updated_at": iso_now})
        self._write_json(data_dir / "youtube_metrics.json", {"updated_at": iso_now})
        self._write_json(data_dir / "winning_strategy.json", {"updated_at": iso_now})
        self._write_json(data_dir / "bsky_posted.json", [{"posted_at": iso_now}])
        self._write_json(data_dir / "tg_posted.json", [{"posted_at": iso_now}])
        self._write_json(data_dir / "followup_c2_log.json", {"posted": [{"posted_c2_at": iso_now}]})
        self._write_json(data_dir / "posted_reels_acc2.json", [{"channel": "fw", "posted_at": iso_now}])
        self._write_json(data_dir / "folded_world_episodes.json", [{"published_at": iso_now}])
        self._write_json(data_dir / "signal_desk_episodes.json", [{"published_at": iso_now}])
        self._write_json(data_dir / "geogrid_episodes.json", [{"published_at": iso_now}])
        self._write_json(data_dir / "ig_posted.json", [{"posted_at": iso_now}])

    def test_ops_summary_instagram_not_masked_by_acc1_pause(self):
        now_utc = datetime(2026, 12, 16, 12, 0, tzinfo=timezone.utc)
        stale_30h = (now_utc - timedelta(hours=30)).isoformat()
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            self._seed_healthy_base(data_dir, now_utc)
            self._write_json(
                data_dir / "ops_rules.json",
                {
                    "clusters": {
                        "acc1": {"status": "paused"},
                        "acc2": {"status": "active", "channels": ["fw"]},
                        "acc3": {"status": "retired", "channels": []},
                        "instagram": {"status": "active", "independent_from_acc1_meta": True},
                    }
                },
            )
            self._write_json(data_dir / "ig_posted.json", [{"posted_at": stale_30h}])
            with patch.object(uwh, "fetch_telegram_member_count", return_value=None):
                summary = uwh.build_ops_summary(data_dir, now_utc=now_utc)
        by_key = {p["key"]: p for p in summary["pipelines"]}
        self.assertEqual(by_key["instagram"]["status"], "warn")
        self.assertNotEqual(by_key["instagram"]["status"], "paused")

    def test_ops_summary_flags_stale_folded_world(self):
        now_utc = datetime(2026, 12, 17, 12, 0, tzinfo=timezone.utc)
        stale_50h = (now_utc - timedelta(hours=50)).isoformat()
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            self._seed_healthy_base(data_dir, now_utc)
            self._write_json(
                data_dir / "ops_rules.json",
                {
                    "clusters": {
                        "acc1": {"status": "paused"},
                        "acc2": {"status": "active", "channels": ["fw"]},
                        "acc3": {"status": "retired", "channels": []},
                        "instagram": {"status": "active"},
                    }
                },
            )
            self._write_json(data_dir / "posted_reels_acc2.json", [{"channel": "fw", "posted_at": stale_50h}])
            self._write_json(data_dir / "folded_world_episodes.json", [{"published_at": stale_50h}])
            with patch.object(uwh, "fetch_telegram_member_count", return_value=None):
                summary = uwh.build_ops_summary(data_dir, now_utc=now_utc)
        by_key = {p["key"]: p for p in summary["pipelines"]}
        self.assertNotIn("fb_reels_acc2", by_key)
        self.assertNotIn("fb_reels_acc3", by_key)
        self.assertNotIn("mwn_dispatch", by_key)
        self.assertEqual(by_key["folded_world"]["status"], "stale")
        self.assertEqual(summary["overall_status"], "stale")

    def test_ops_summary_healthy_folded_world(self):
        now_utc = datetime(2026, 12, 17, 12, 0, tzinfo=timezone.utc)
        recent_2h = (now_utc - timedelta(hours=2)).isoformat()
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            self._seed_healthy_base(data_dir, now_utc)
            self._write_json(
                data_dir / "ops_rules.json",
                {
                    "clusters": {
                        "acc1": {"status": "paused"},
                        "acc2": {"status": "active", "channels": ["fw"]},
                        "acc3": {"status": "retired", "channels": []},
                        "instagram": {"status": "active"},
                    }
                },
            )
            self._write_json(
                data_dir / "posted_reels_acc2.json",
                [
                    {"channel": "fw", "posted_at": recent_2h},
                    {"channel": "am", "posted_at": recent_2h},
                ],
            )
            self._write_json(data_dir / "folded_world_episodes.json", [{"published_at": recent_2h}])
            with patch.object(uwh, "fetch_telegram_member_count", return_value=12):
                summary = uwh.build_ops_summary(data_dir, now_utc=now_utc)
        by_key = {p["key"]: p for p in summary["pipelines"]}
        self.assertNotIn("mwn_dispatch", by_key)
        self.assertEqual(by_key["folded_world"]["status"], "ok")
        self.assertEqual(summary["social_counts"]["folded_world_24h"], 1)
        self.assertEqual(summary["overall_status"], "ok")

    def test_harness_ledger_live_repo_passes(self):
        lessons = hl.load_json(hl.DEFAULT_LESSONS_PATH)
        experiments = hl.load_json(hl.DEFAULT_EXPERIMENTS_PATH)
        self.assertEqual(hl.validate_schemas(lessons, experiments), [])
        self.assertEqual(hl.check_live_invariants(lessons), [])

    def test_satellite_fb_pages_retired_and_flagships_unified(self):
        import fetch_ga4_metrics as fgm
        import followup_comment2 as fc2

        repo_root = Path(__file__).resolve().parents[1]
        channels = json.loads((repo_root / "channels.json").read_text(encoding="utf-8"))
        ops_rules = json.loads((repo_root / "data" / "ops_rules.json").read_text(encoding="utf-8"))
        metrics_hist = json.loads((repo_root / "data" / "metrics_history.json").read_text(encoding="utf-8"))
        ops_summary = json.loads((repo_root / "data" / "ops_summary.json").read_text(encoding="utf-8"))
        daily_sched = json.loads((repo_root / "data" / "daily_schedule.json").read_text(encoding="utf-8"))

        retired = {
            "mwn": "1531460410046280",
            "atw": "1489084377623417",
            "msp": "1460361837166267",
            "sd": "1494306517102766",
            "mwnd": "1655842717605731",
            "am": "1523656500824745",
            "sr": "1515558098297111",
            "ed": "1514664931722380",
            "ss": "1438934415976685",
            "cc": "1392553343951123",
            "hg": "1452019097996971",
            "pc": "1530560513468874",
        }
        for ck in retired:
            self.assertNotIn(ck, channels)
            if ck not in {"mwn", "atw", "msp", "sd"}:
                self.assertNotIn(f"fb_{ck}", fgm.TRACKED_UTM_CHANNELS)

        self.assertTrue(ops_rules.get("fb_disabled"))
        self.assertEqual((ops_rules.get("clusters") or {}).get("acc1", {}).get("status"), "retired")
        self.assertEqual((ops_rules.get("clusters") or {}).get("acc1", {}).get("channels"), [])
        self.assertEqual((ops_rules.get("clusters") or {}).get("acc2", {}).get("channels"), ["fw"])
        self.assertEqual((ops_rules.get("clusters") or {}).get("acc2", {}).get("status"), "disabled")
        self.assertEqual((ops_rules.get("clusters") or {}).get("acc3", {}).get("channels"), ["sigd", "geogrid"])
        self.assertEqual((ops_rules.get("clusters") or {}).get("acc3", {}).get("status"), "disabled")
        self.assertEqual((ops_rules.get("clusters") or {}).get("instagram", {}).get("status"), "active")

        for page in metrics_hist.get("pages", []):
            self.assertIn(page.get("channel"), {"fw", "sigd", "geogrid"})
            self.assertNotIn(page.get("channel"), retired)
            self.assertNotIn(str(page.get("page_id")), set(retired.values()))

        pipe_keys = {p.get("key") for p in ops_summary.get("pipelines", [])}
        self.assertNotIn("fb_reels_acc2", pipe_keys)
        self.assertNotIn("fb_reels_acc3", pipe_keys)
        self.assertNotIn("mwn_dispatch", pipe_keys)
        self.assertIn("folded_world", pipe_keys)
        self.assertIn("signal_desk", pipe_keys)
        self.assertIn("geogrid", pipe_keys)

        sched_rows = daily_sched.get("schedules", [])
        self.assertFalse(any(r.get("channel") == "mwnd" or r.get("key") == "mwn_dispatch" or r.get("page_id") == "1655842717605731" for r in sched_rows))
        self.assertTrue(any(r.get("key") == "youtube_mwnwire" and r.get("cron_job_id") == "9037938" for r in sched_rows))

        now_utc = datetime(2026, 12, 17, 12, 0, tzinfo=timezone.utc)
        posted_dt = (now_utc - timedelta(hours=7)).isoformat()
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            (data_dir / "posted_reels_acc3.json").write_text(
                json.dumps([
                    {"channel": "cc", "page_id": "1392553343951123", "post_id": "p_cc_1", "posted_at": posted_dt},
                    {"channel": "ss", "page_id": "1438934415976685", "post_id": "p_ss_1", "posted_at": posted_dt},
                ]),
                encoding="utf-8",
            )
            (data_dir / "posted_reels_acc2.json").write_text(
                json.dumps([
                    {"channel": "am", "page_id": "1523656500824745", "post_id": "p_am_1", "posted_at": posted_dt},
                ]),
                encoding="utf-8",
            )
            with patch.object(fc2, "get_comment_paused_account_groups", return_value={"acc1"}):
                res = fc2.run_followup_c2(
                    data_dir=data_dir,
                    channels_cfg=channels,
                    comp_key="",
                    dry_run=True,
                    now_utc=now_utc,
                )
        self.assertEqual(res["posted"], 0)
        self.assertEqual(res["skipped"].get("cc:disabled"), 1)
        self.assertEqual(res["skipped"].get("ss:disabled"), 1)
        self.assertEqual(res["skipped"].get("am:disabled"), 1)

    def test_signal_desk_cross_channel_dedup(self):
        import signal_desk_publisher as sdp

        now_utc = datetime(2026, 12, 18, 0, 0, tzinfo=timezone.utc)
        recent = (now_utc - timedelta(hours=6)).isoformat()
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            self._write_json(
                data_dir / "youtube_episodes.json",
                {
                    "episodes": [
                        {
                            "episode": "SH009",
                            "title": "Democrats Push AI Data Center Energy Tax as Bills Climb",
                            "article_url": "https://mwnwire.live/articles/democrats-want-to-tax-ai-data-centers-as-utility-bills-climb-6c7753.html?utm_source=fb_mwnd",
                            "published_at": recent,
                        }
                    ]
                },
            )
            self._write_json(
                data_dir / "folded_world_episodes.json",
                [
                    {
                        "episode": "2026-12-17_FW_EP09_States_Sue_AI_Ultrahazardous",
                        "fb_title": "Why States Are Suing AI Labs Over Ultrahazardous Claims",
                        "article_url": "https://mwnwire.live/articles/states-sue-a-i-companies-over-ultrahazardous-activity-4c3813.html",
                        "published_at": recent,
                        "fb_published": True,
                    }
                ],
            )
            self._write_json(data_dir / "signal_desk_episodes.json", [])
            dedup = sdp.build_cross_channel_dedup_index(data_dir, cross_cluster_hours=72.0, now_utc=now_utc)

        blocked_url, r_url = sdp.is_topic_blocked_by_flagships(
            "Different Title",
            article_url="https://mwnwire.live/articles/democrats-want-to-tax-ai-data-centers-as-utility-bills-climb-6c7753.html?utm_source=fb_sigd",
            dedup_index=dedup,
        )
        self.assertTrue(blocked_url)
        self.assertEqual(r_url, "duplicate_url_mwnd_or_fw")

        blocked_kw, r_kw = sdp.is_topic_blocked_by_flagships(
            "States File Ultrahazardous Lawsuits Against AI Labs",
            dedup_index=dedup,
        )
        self.assertTrue(blocked_kw)
        self.assertIn("cross_channel_72h_topic_dup", r_kw)

        ok_blocked, _ = sdp.is_topic_blocked_by_flagships(
            "Federal Reserve Audits Regional Bank Commercial Loan Exposure",
            story_url="https://mwnwire.live/articles/fed-commercial-loan-audit-999999.html",
            dedup_index=dedup,
        )
        self.assertFalse(ok_blocked)

    def test_ops_summary_daily_schedule_includes_signal_desk(self):
        import inspect
        import drive_queue_common as dqc

        sig_fq = inspect.signature(dqc.find_queue_folder_id)
        self.assertEqual(len(sig_fq.parameters), 4)

        now_utc = datetime(2026, 12, 18, 0, 0, tzinfo=timezone.utc)
        recent_2h = (now_utc - timedelta(hours=2)).isoformat()
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            self._seed_healthy_base(data_dir, now_utc)
            self._write_json(
                data_dir / "ops_rules.json",
                {
                    "clusters": {
                        "acc1": {"status": "paused"},
                        "acc2": {"status": "active", "channels": ["mwnd", "fw"]},
                        "acc3": {"status": "active", "channels": ["sigd"], "connection_id": "facebook_hummer-okee"},
                        "instagram": {"status": "active"},
                    }
                },
            )
            with patch.object(uwh, "fetch_telegram_member_count", return_value=12):
                summary = uwh.build_ops_summary(data_dir, now_utc=now_utc)
        sched = {row["channel"]: row for row in summary.get("daily_schedule", [])}
        self.assertIn("sigd", sched)
        self.assertEqual(sched["sigd"]["page_id"], "1590059920848200")
        self.assertEqual(sched["sigd"]["cron_job_id"], "9104582 / 9104774 / 9104779")
        self.assertEqual(sched["sigd"]["slots_vn"], ["01:45", "09:15", "21:00"])
        self.assertEqual(sched["sigd"]["jitter_window"], "0-45m")
        self.assertEqual(sched["sigd"]["gemini_build_slots_vn"], ["19:00", "23:45", "07:15"])
        self.assertEqual(sched["sigd"]["connection_id"], "facebook_hummer-okee")
        self.assertTrue(sched["sigd"]["next_run_vn"])
        self.assertIn("geogrid", sched)
        self.assertEqual(sched["geogrid"]["page_id"], "1579920025201191")
        self.assertEqual(sched["geogrid"]["cron_job_id"], "9110329 / 9110330")
        self.assertEqual(sched["geogrid"]["slots_vn"], ["07:30", "20:30"])
        self.assertEqual(sched["geogrid"]["gemini_build_slots_vn"], ["04:30", "17:30"])
        self.assertEqual(sched["geogrid"]["connection_id"], "facebook_hummer-okee")
        self.assertTrue(sched["geogrid"]["next_run_vn"])

    def test_geogrid_72h_cross_channel_dedup_and_ga4_utm_matching(self):
        import fetch_ga4_metrics as fgm
        import geogrid_publisher as gp

        self.assertIn("fb_geogrid", fgm.TRACKED_UTM_CHANNELS)
        self.assertEqual(fgm._match_tracked_channel("facebook", "social", "fb_geogrid"), "fb_geogrid")
        self.assertEqual(fgm._match_tracked_channel("fb_geogrid", "reels_comment", ""), "fb_geogrid")

        now_utc = datetime(2026, 12, 18, 12, 0, tzinfo=timezone.utc)
        recent = (now_utc - timedelta(hours=12)).isoformat()
        stale = (now_utc - timedelta(hours=90)).isoformat()
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            self._write_json(data_dir / "youtube_episodes.json", {"episodes": [
                {"episode": "SH01", "title": "PJM Power Grid Alert Story", "article_url": "https://mwnwire.live/articles/pjm-recent.html", "published_at": recent},
                {"episode": "SH00", "title": "Old Grid Story", "article_url": "https://mwnwire.live/articles/old-grid.html", "published_at": stale},
            ]})
            self._write_json(data_dir / "folded_world_episodes.json", [])
            self._write_json(data_dir / "signal_desk_episodes.json", [
                {"episode": "SD01", "title": "Texas Transformer Supply Crunch", "article_url": "https://mwnwire.live/articles/tx-transformer.html", "published_at": recent, "fb_published": True},
            ])
            self._write_json(data_dir / "geogrid_episodes.json", [])
            dedup = gp.build_geogrid_dedup_index(data_dir, cross_cluster_hours=72.0, now_utc=now_utc)

        b1, r1 = gp.is_geogrid_topic_blocked("Different Title", article_url="https://mwnwire.live/articles/tx-transformer.html?utm_campaign=fb_geogrid", dedup_index=dedup)
        self.assertTrue(b1)
        self.assertIn("sigd", r1)

        b_old, _ = gp.is_geogrid_topic_blocked("Fresh Grid Angle", article_url="https://mwnwire.live/articles/old-grid.html", dedup_index=dedup)
        self.assertFalse(b_old)

    def test_signal_desk_jitter_range_and_drive_queue_slot_signatures(self):
        import hashlib
        from types import SimpleNamespace
        import signal_desk_publisher as sdp

        self.assertEqual(sdp.JITTER_MAX_SECONDS, 2700)
        for _ in range(25):
            val = sdp.compute_jitter_seconds()
            self.assertGreaterEqual(val, 0)
            self.assertLessEqual(val, 2700)

        sample_bytes = b"signal-desk-sample-video-bytes"
        expected_sha = hashlib.sha256(sample_bytes).hexdigest()
        fake_files = [
            {"id": "f_meta", "name": "metadata.json"},
            {"id": "f_man", "name": "manifest.json"},
            {"id": "f_p1", "name": "video.mp4.part001"},
            {"id": "f_th", "name": "thumbnail.jpg"},
        ]
        meta_bytes = json.dumps({
            "title": "Why Replacing One U.S. Grid Transformer Now Takes 3 Years",
            "caption": "Grid transformer backlog test caption.",
            "article_url": "https://mwnwire.live/articles/home-backup-power-checklist-3ce980.html",
            "first_comment": "Read more: https://mwnwire.live/articles/home-backup-power-checklist-3ce980.html",
        }).encode("utf-8")
        man_bytes = json.dumps({"sha256": expected_sha, "size": len(sample_bytes)}).encode("utf-8")

        def _fake_stream(sess, auth, fid, fh, hasher=None):
            data = sample_bytes if fid == "f_p1" else b"thumb"
            fh.write(data)
            if hasher is not None:
                hasher.update(data)
            return len(data)

        args = SimpleNamespace(dry_run=True, mode="queue")
        dedup = {
            "own_urls": set(),
            "own_titles": set(),
            "own_recent_kw": [],
            "flagship_all_urls": {"https://mwnwire.live/articles/home-backup-power-checklist-3ce980.html"},
            "flagship_all_titles": set(),
            "flagship_recent_kw": [],
        }
        with patch.dict(os.environ, {"GDRIVE_SIGNAL_DESK_QUEUE_FOLDER_ID": "1bwmxfC0fbr0Ml_Y1olhucx86HItxkRJe"}, clear=False), \
             patch.object(sdp, "get_gdrive_client", return_value={"mode": "oauth", "token": "t"}), \
             patch.object(sdp, "verify_drive_account", return_value="ok@example.com"), \
             patch.object(sdp, "scan_ready_episodes", return_value=([({"id": "ep1", "name": "SD001_test"}, fake_files)], [])), \
             patch.object(sdp, "drive_download_bytes", side_effect=[meta_bytes, man_bytes]), \
             patch.object(sdp, "drive_stream_to_file", side_effect=_fake_stream):
            res = sdp._run_drive_queue_slot(MagicMock(), "comp_acc3", "1590059920848200", {}, dedup, args)

        self.assertIsNotNone(res)
        self.assertEqual(res["status"], "dry_run_ok")
        self.assertEqual(res["episode"], "SD001_test")
        self.assertEqual(res["sha256"], expected_sha)
        self.assertEqual(res["bytes"], len(sample_bytes))

    def test_goi_a_followup_c2_bare_post_id_and_alerts_copy(self):
        import followup_comment2 as fc2

        post = {"channel": "fw", "page_id": "1509029975620907", "post_id": "vid_999"}
        with patch.object(fc2, "mcp_proxy_get", side_effect=[
            {"data": {"access_token": "ptok"}},
            {"data": {"data": [{"name": "fb_reels_total_plays", "values": [{"value": 850}]}]}},
        ]), patch.object(fc2, "mcp_exec", side_effect=[
            {"data": {"results": [{"response": {"data": {"data": [{"id": "r1"}]}}}]}},
            {"data": {"results": [{"response": {"data": {"data": [{"id": "c1", "from": {"id": "user1"}}]}}}]}}
        ]):
            stats = fc2.fetch_post_engagement_stats("key_acc2", post)
        self.assertEqual(stats["views"], 850)
        self.assertEqual(stats["likes"], 1)
        self.assertEqual(stats["comments"], 1)
        self.assertGreater(stats["real_engagement"], 0)

        with patch.object(fc2.random, "random", return_value=0.0):
            vid, msg = fc2.pick_copy_variant("fw", False, {}, state_code=None)
        self.assertFalse(vid.startswith("tg_"))
        self.assertIn("utm_source=fb_fw", msg)

    def test_goi_a_analyze_top3_per_channel_reply_key_and_evolution_fallback(self):
        import analyze_top3 as at3

        channels_cfg = {
            "fw": {"enabled": True, "account_group": "acc2", "page_id": "1509029975620907"},
            "sigd": {"enabled": True, "account_group": "acc3", "page_id": "1590059920848200"},
        }
        now_iso = datetime.now(timezone.utc).isoformat()
        replied = [
            {"platform": "facebook", "channel": "fw", "reply_style": "short_human", "reply_id": "r1", "comment_id": "c1", "replied_at": now_iso},
            {"platform": "facebook", "channel": "sigd", "reply_style": "short_human", "reply_id": "r2", "comment_id": "c2", "replied_at": now_iso},
        ]
        seen_keys: list[str] = []

        def _fake_get_tok(ckey, pid, cache):
            seen_keys.append(ckey)
            return ""

        with patch.dict(os.environ, {"COMPOSIO_API_KEY": "k1", "COMPOSIO_API_KEY_ACC2": "k2", "COMPOSIO_API_KEY_ACC3": "k3"}, clear=False), \
             patch.object(at3, "get_paused_account_groups", return_value={"acc1"}), \
             patch.object(at3, "get_page_token", side_effect=_fake_get_tok):
            res = at3.fetch_reply_performance("k1", replied, channels_cfg, {"1509029975620907", "1590059920848200"}, {}, dry_run=False)
        self.assertEqual(len(res), 2)
        self.assertEqual(seen_keys, ["k2", "k3"])

        old_iso = (datetime.now(timezone.utc) - timedelta(hours=48)).isoformat()
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            self._write_json(data_dir / "post_snapshots.json", {"pages": {"1531460410046280": {"channel": "mwn", "latest_lifetime": {}}}})
            self._write_json(data_dir / "posted_reels_acc2.json", [
                {"channel": "fw", "page_id": "1509029975620907", "post_id": f"p{i}", "title": f"Story {i}", "posted_at": old_iso}
                for i in range(9)
            ])
            fb_scored = [
                {"channel": "fw", "post_id": f"p{i}", "title": f"Story {i}", "views": 100 + i, "unique_views": 90 + i, "likes": 2, "comments": 1}
                for i in range(9)
            ]
            ops_rules = {"clusters": {"acc1": {"status": "retired"}, "acc2": {"status": "active"}, "acc3": {"status": "active"}}, "brand_hygiene": {"flagship_channel": "", "flagship_channels": []}}
            evo = at3.build_evolution_memory(data_dir, channels_cfg=channels_cfg, ops_rules=ops_rules, dry_run=True, no_write=True, fb_scored=fb_scored)
        self.assertNotIn("mwn", evo["channels"])
        self.assertIn("fw", evo["channels"])
        self.assertEqual(evo["channels"]["fw"]["sample_size"], 9)
        self.assertEqual(evo["channels"]["fw"]["status"], "active")

    def test_goi_a_auto_reply_satellite_hygiene_and_cleanup_release_tags(self):
        import auto_reply as ar
        import cleanup_storage as cs

        self.assertTrue(ar.is_valid_human_reply("Grid strain in Texas is worth watching closely.", channel_key="fw"))
        self.assertFalse(ar.is_valid_human_reply("Thanks for reading MWN today.", channel_key="fw"))
        self.assertFalse(ar.is_valid_human_reply("Thanks for reading MWN today.", channel_key="sigd"))
        self.assertFalse(ar.is_valid_human_reply("Thanks for reading MWN today.", channel_key="geogrid"))

        self.assertEqual(set(cs.RELEASE_TAGS), {"reels-media", "auto-reels-media"})
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "data"
            data_dir.mkdir()
            old_iso = (datetime.now(timezone.utc) - timedelta(days=120)).isoformat()
            new_iso = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
            self._write_json(data_dir / "signal_desk_episodes.json", [
                {"episode": "SD000", "published_at": old_iso},
                {"episode": "SD001", "published_at": new_iso},
            ])
            reports = cs.prune_json_targets(root, retention_days=90, max_items=1000, dry_run=False)
            pruned = json.loads((data_dir / "signal_desk_episodes.json").read_text(encoding="utf-8"))
        self.assertTrue(any("signal_desk_episodes.json" in r for r in reports))
        self.assertEqual([x["episode"] for x in pruned], ["SD001"])

    def test_signal_desk_100_percent_drive_queue_empty_exits_zero(self):
        import signal_desk_publisher as sdp

        with tempfile.TemporaryDirectory() as tmp:
            orig_cwd = Path.cwd()
            tmp_p = Path(tmp)
            (tmp_p / "data").mkdir()
            (tmp_p / "channels.json").write_text(json.dumps({
                "sigd": {"enabled": True, "account_group": "acc3", "page_id": "1590059920848200"}
            }), encoding="utf-8")
            (tmp_p / "data" / "ops_rules.json").write_text(json.dumps({
                "clusters": {"acc3": {"status": "active"}}
            }), encoding="utf-8")
            (tmp_p / "data" / "posted_reels_acc3.json").write_text("[]", encoding="utf-8")
            try:
                os.chdir(tmp_p)
                with patch.dict(os.environ, {"COMPOSIO_API_KEY_ACC3": "k3"}, clear=False), \
                     patch.object(sys, "argv", ["signal_desk_publisher.py", "--skip-jitter"]), \
                     patch.object(sdp, "resolve_signal_desk_channel", return_value=("1590059920848200", {"enabled": True, "account_group": "acc3", "page_id": "1590059920848200"}, {})), \
                     patch.object(sdp, "_run_drive_queue_slot", return_value=None):
                    rc = sdp.main()
            finally:
                os.chdir(orig_cwd)
        self.assertEqual(rc, 0)

    def test_gemini_model_chains_upgraded_and_no_dead_models(self):
        import auto_reply as ar
        import bsky_outreach_reply as bor
        import post_bluesky as pb

        expected = ["gemini-3.8-flash", "gemini-3.6-flash", "gemini-3.5-flash-lite"]
        self.assertEqual(ar.GEMINI_MODELS, expected)
        self.assertEqual(bor.GEMINI_MODELS, expected)
        self.assertEqual(pb.GEMINI_MODELS, expected)

        dead_models = ("gemini-3.1-flash-lite-preview", "gemini-2.5-flash", "gemini-2.5-flash-lite", "gemini-3-flash-preview")
        scripts_dir = Path(__file__).resolve().parent.parent / "scripts"
        for py_file in scripts_dir.glob("*.py"):
            txt = py_file.read_text(encoding="utf-8", errors="ignore")
            for dead in dead_models:
                self.assertNotIn(dead, txt, f"Dead/deprecated model {dead!r} still referenced in {py_file.name}")

    def test_signal_desk_utm_normalization_and_ga4_tracking(self):
        import compute_topic_weights as ctw
        import drive_queue_common as dqc
        import fetch_ga4_metrics as fgm
        import followup_comment2 as fc2
        import folded_world_queue_publisher as fwp
        import signal_desk_publisher as sdp
        import youtube_queue_publisher as yqp

        self.assertIn("fb_sigd", fgm.TRACKED_UTM_CHANNELS)
        self.assertNotIn("fb_mwnd", fgm.TRACKED_UTM_CHANNELS)
        self.assertEqual(fgm._match_tracked_channel("fb_sigd", "comment1", "sd001_grid_strain"), "fb_sigd")
        self.assertNotEqual(fgm._match_tracked_channel("fb_mwnd", "comment1", "ep_01_us_grid"), "fb_mwnd")
        self.assertEqual(fgm._match_tracked_channel("fb_fw", "comment1", "2026_12_18_fw_ep14"), "fb_fw")
        self.assertEqual(fgm._match_tracked_channel("fb_geogrid", "comment1", "gg001_blackout"), "fb_geogrid")

        legacy_url = "https://mwnwire.live/articles/home-backup-power-checklist-3ce980.html?utm_source=facebook&utm_medium=social&utm_campaign=fb_sigd"
        legacy_comment = f"Full grid readiness checklist: {legacy_url}"
        utm_art, norm_comment = sdp.normalize_sigd_comment_and_url(legacy_url, legacy_comment, episode_slug="SD001_Grid")
        expected = "https://mwnwire.live/articles/home-backup-power-checklist-3ce980.html?utm_source=fb_sigd&utm_medium=comment1&utm_campaign=sd001_grid"
        self.assertEqual(utm_art, expected)
        self.assertEqual(norm_comment, f"Full grid readiness checklist: {expected}")

        # Unified UTM check across fw, geogrid + followup_comment2
        _, fw_url, fw_has_link = fwp.build_fb_comment(
            {"article_url": "https://mwnwire.live/articles/sample.html"},
            {},
            in_warmup=False,
            episode_slug="2026-12-19_FW_EP15",
        )
        self.assertTrue(fw_has_link)
        self.assertEqual(fw_url, "https://mwnwire.live/articles/sample.html?utm_source=fb_fw&utm_medium=comment1&utm_campaign=2026-12-19_fw_ep15")

        gg_url = dqc.build_fb_utm_url("https://mwnwire.live/articles/sample.html", "geogrid", "comment1", "GG001_Texas")
        self.assertEqual(gg_url, "https://mwnwire.live/articles/sample.html?utm_source=fb_geogrid&utm_medium=comment1&utm_campaign=gg001_texas")

        c2_url = fc2.build_alerts_url("fw", state_code="tx", episode_slug="EP15_Grid")
        self.assertEqual(c2_url, "https://mwnwire.live/alerts.html?state=TX&utm_source=fb_fw&utm_medium=comment2&utm_campaign=ep15_grid")

        # compute_topic_weights excludes noindex_paths and prioritizes Readiness / Personal Finance
        tw = ctw.compute_weights(
            {
                "window_days": 7,
                "has_data": True,
                "pages": [
                    {"page_path": "/articles/world-noindex.html", "sessions": 40, "engaged_sessions": 25, "average_session_duration": 80.0},
                    {"page_path": "/articles/readiness-live.html", "sessions": 15, "engaged_sessions": 10, "average_session_duration": 50.0},
                ],
            },
            {},
            {},
            slug_cat_map={"/articles/world-noindex.html": "World", "/articles/readiness-live.html": "Readiness"},
            noindex_paths={"/articles/world-noindex.html"},
        )
        self.assertEqual(ctw.infer_category("/readiness/2026-12-12-6537a41a", {}), "Readiness")
        self.assertEqual(tw["category_breakdown"][-1]["page_count"] if False else tw["category_weights"]["World"] < tw["category_weights"]["Readiness"], True)

    def test_composio_mcp_call_retries_transient_timeout_only_when_enabled(self):
        import types
        from unittest.mock import MagicMock, patch
        try:
            import requests
        except ImportError:
            requests = types.ModuleType("requests")
            requests.Session = type("Session", (), {})
            requests.Response = type("Response", (), {})
            sys.modules["requests"] = requests
        if not hasattr(requests, "exceptions"):
            req_exc = types.ModuleType("requests.exceptions")
            req_exc.RequestException = type("RequestException", (Exception,), {})
            req_exc.Timeout = type("Timeout", (req_exc.RequestException,), {})
            req_exc.ReadTimeout = type("ReadTimeout", (req_exc.Timeout,), {})
            req_exc.ConnectionError = type("ConnectionError", (req_exc.RequestException,), {})
            requests.RequestException = req_exc.RequestException
            requests.exceptions = req_exc
            sys.modules["requests.exceptions"] = req_exc
        import drive_queue_common as dqc

        ok_resp = MagicMock()
        ok_resp.status_code = 200
        ok_resp.text = json.dumps(
            {
                "result": {
                    "content": [
                        {
                            "text": json.dumps(
                                {
                                    "data": {
                                        "results": [
                                            {
                                                "response": {
                                                    "successful": True,
                                                    "data": {
                                                        "downloaded_file_content": {
                                                            "s3url": "https://s3.example.com/part001"
                                                        }
                                                    },
                                                }
                                            }
                                        ]
                                    }
                                }
                            )
                        }
                    ]
                }
            }
        )

        sess_retry = MagicMock()
        sess_retry.post.side_effect = [requests.exceptions.ReadTimeout("timed out"), ok_resp]
        res = dqc.composio_mcp_call(sess_retry, "k", "COMPOSIO_PROXY_EXECUTE", {}, retries=3, retry_backoff_sec=0)
        self.assertEqual(sess_retry.post.call_count, 2)
        self.assertTrue(res["data"]["results"][0]["response"]["successful"])

        sess_default = MagicMock()
        sess_default.post.side_effect = [requests.exceptions.ReadTimeout("timed out"), ok_resp]
        with self.assertRaises(requests.exceptions.ReadTimeout):
            dqc.composio_mcp_call(sess_default, "k", "COMPOSIO_MULTI_EXECUTE_TOOL", {})
        self.assertEqual(sess_default.post.call_count, 1)

        sess_dl = MagicMock()
        sess_dl.post.side_effect = [requests.exceptions.ReadTimeout("timed out"), ok_resp]
        with patch.object(dqc.time, "sleep"):
            s3url = dqc._composio_drive_download_url(sess_dl, "k", "fid123")
        self.assertEqual(s3url, "https://s3.example.com/part001")
        self.assertEqual(sess_dl.post.call_count, 2)

    def test_cross_channel_dedup_allows_disjoint_geo_entities_ecb_vs_japan(self):
        import geogrid_publisher as gp
        import signal_desk_publisher as sdp

        now_utc = datetime(2026, 12, 18, 15, 0, tzinfo=timezone.utc)
        recent = (now_utc - timedelta(hours=2)).isoformat()
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            self._write_json(
                data_dir / "folded_world_episodes.json",
                [
                    {
                        "episode": "2026-12-18_FW_EP13_ECB_Third_Rate_Hike",
                        "fb_title": "Europe's 3rd Rate Hike Has a Twist for U.S. Wallets",
                        "article_url": "https://mwnwire.live/articles/ecb-rate-hike.html",
                        "published_at": recent,
                        "fb_published": True,
                    }
                ],
            )
            self._write_json(data_dir / "signal_desk_episodes.json", [])
            self._write_json(data_dir / "geogrid_episodes.json", [])
            sd_dedup = sdp.build_cross_channel_dedup_index(data_dir, cross_cluster_hours=72.0, now_utc=now_utc)
            gg_dedup = gp.build_geogrid_dedup_index(data_dir, cross_cluster_hours=72.0, now_utc=now_utc)

        blocked_jp, reason_jp = sdp.is_topic_blocked_by_flagships(
            "Japan's 3rd Rate Hike Hits U.S. Wallets",
            dedup_index=sd_dedup,
        )
        self.assertFalse(blocked_jp, msg=f"Unexpected block: {reason_jp}")

        blocked_ecb, reason_ecb = sdp.is_topic_blocked_by_flagships(
            "ECB's 3rd Rate Hike Hits U.S. Wallets",
            dedup_index=sd_dedup,
        )
        self.assertTrue(blocked_ecb)
        self.assertIn("cross_channel_72h_topic_dup", reason_ecb)

        blocked_gg_jp, reason_gg_jp = gp.is_geogrid_topic_blocked(
            "Japan's 3rd Rate Hike Hits U.S. Wallets",
            dedup_index=gg_dedup,
        )
        self.assertFalse(blocked_gg_jp, msg=f"Unexpected GeoGrid block: {reason_gg_jp}")

    def test_signal_desk_and_geogrid_quota_uses_vn_calendar_day_not_rolling_24h(self):
        import signal_desk_publisher as sdp

        posted = [
            {"channel": "sigd", "posted_at": "2026-12-18T02:28:23+00:00"},   # 2026-12-18 09:28 VN
            {"channel": "sigd", "posted_at": "2026-12-18T15:57:55+00:00"},   # 2026-12-18 22:57 VN
            {"channel": "sigd", "posted_at": "2026-12-18T19:01:15+00:00"},   # 2026-12-19 02:01 VN
            {"channel": "geogrid", "posted_at": "2026-12-18T13:50:22+00:00"},  # 2026-12-18 20:50 VN
        ]
        now_0915_vn = datetime(2026, 12, 19, 2, 15, tzinfo=timezone.utc)
        self.assertEqual(sdp.count_recent_posts_24h(posted, "sigd", now_utc=now_0915_vn), 3)
        self.assertEqual(sdp.count_posts_today_vn(posted, "sigd", now_utc=now_0915_vn), 1)
        self.assertEqual(sdp.count_posts_today_vn(posted, "geogrid", now_utc=now_0915_vn), 0)

        posted_with_evening = posted + [
            {"channel": "sigd", "posted_at": "2026-12-19T02:30:00+00:00"},   # 2026-12-19 09:30 VN
            {"channel": "sigd", "posted_at": "2026-12-19T14:10:00+00:00"},   # 2026-12-19 21:10 VN
        ]
        now_2100_vn = datetime(2026, 12, 19, 14, 0, tzinfo=timezone.utc)
        self.assertEqual(sdp.count_posts_today_vn(posted_with_evening, "sigd", now_utc=now_2100_vn), 3)

    def test_geogrid_manifest_supports_legacy_and_v2_filename_size_bytes_schema(self):
        import geogrid_publisher as gp

        self.assertEqual(
            gp.resolve_manifest_part_spec({"name": "p1", "size": 100, "sha256": "ABC"}),
            ("p1", "abc", 100),
        )
        self.assertEqual(
            gp.resolve_manifest_part_spec({"filename": "video.mp4.part001", "size_bytes": 4800000, "sha256": "DEF"}),
            ("video.mp4.part001", "def", 4800000),
        )
        self.assertEqual(
            gp.resolve_manifest_part_spec("video.mp4.part002"),
            ("video.mp4.part002", "", None),
        )
        self.assertEqual(
            gp.resolve_manifest_totals(
                {"filename": "legacy.mp4", "sha256": "AAA", "size": 123},
                {},
                "EP01",
            ),
            ("legacy.mp4", "aaa", 123),
        )
        self.assertEqual(
            gp.resolve_manifest_totals(
                {"target_filename": "GeoGrid_EP03.mp4", "total_sha256": "BBB", "total_size_bytes": 61792750},
                {},
                "GG003_us_minimum_wage_map",
            ),
            ("GeoGrid_EP03.mp4", "bbb", 61792750),
        )

    def test_ga4_outbound_click_and_conversion_aggregation(self):
        import types
        from types import SimpleNamespace
        import fetch_ga4_metrics as fgm

        empty = fgm.empty_ga4_payload()
        self.assertIn("outbound_clicks", empty["summary"])
        self.assertEqual(empty["summary"]["outbound_clicks"], 0)
        for ch_entry in empty["utm_channels"].values():
            self.assertIn("outbound_clicks", ch_entry)
            self.assertEqual(ch_entry["outbound_clicks"], 0)

        def _row(dims, mets):
            return SimpleNamespace(
                dimension_values=[SimpleNamespace(value=str(v)) for v in dims],
                metric_values=[SimpleNamespace(value=str(v)) for v in mets],
            )

        class _FakeClient:
            def __init__(self, credentials=None):
                self.credentials = credentials

            def run_report(self, req):
                dim_names = [d.name for d in req.dimensions]
                met_names = [m.name for m in req.metrics]
                if dim_names == ["pagePath"]:
                    return SimpleNamespace(rows=[
                        _row(["/articles/grid.html"], [20, 12, 45.0, 15]),
                        _row(["/alerts/texas.html"], [10, 6, 30.0, 8]),
                        _row(["/articles/mixed.html"], [14, 9, 38.0, 11]),
                    ])
                if dim_names == ["pagePath", "eventName"]:
                    return SimpleNamespace(rows=[
                        # Both Enhanced Measurement click and custom outbound_click fire -> max(5, 5) = 5
                        _row(["/articles/grid.html", "click"], [5]),
                        _row(["/articles/grid.html", "outbound_click"], [5]),
                        _row(["/articles/grid.html", "elesurvivor_click"], [2]),
                        _row(["/articles/grid.html", "pwa_install_click"], [3]),
                        _row(["/articles/grid.html", "pwa_app_installed"], [1]),
                        # Enhanced Measurement click disabled (0), custom outbound_click = 4
                        _row(["/alerts/texas.html", "outbound_click"], [4]),
                        _row(["/alerts/texas.html", "elesurvivor_click"], [1]),
                        _row(["/alerts/texas.html", "pwa_install_click"], [2]),
                        # Enhanced Measurement click = 6 (4 general + 2 ele), custom outbound_click = 4 -> max(6, 4) = 6
                        _row(["/articles/mixed.html", "click"], [6]),
                        _row(["/articles/mixed.html", "outbound_click"], [4]),
                        _row(["/articles/mixed.html", "elesurvivor_click"], [2]),
                    ])
                if dim_names == ["pagePath", "linkDomain"]:
                    return SimpleNamespace(rows=[
                        _row(["/articles/grid.html", "elesurvivor.com"], [2]),
                    ])
                if dim_names == ["sessionSource", "sessionMedium", "sessionCampaignName"]:
                    return SimpleNamespace(rows=[
                        _row(["fb_fw", "reels_comment", "folded_world"], [10, 7, 42.0, 25, 4]),
                    ])
                if dim_names == ["sessionSource", "sessionMedium", "sessionCampaignName", "eventName"]:
                    return SimpleNamespace(rows=[
                        _row(["fb_fw", "reels_comment", "folded_world", "click"], [3]),
                        _row(["fb_fw", "reels_comment", "folded_world", "outbound_click"], [3]),
                        _row(["fb_fw", "reels_comment", "folded_world", "elesurvivor_click"], [2]),
                        _row(["fb_fw", "reels_comment", "folded_world", "pwa_install_click"], [1]),
                        _row(["fb_fw", "reels_comment", "folded_world", "newsletter_signup"], [1]),
                    ])
                if dim_names == [] and "screenPageViews" in met_names:
                    return SimpleNamespace(rows=[_row([], [44, 34, 27, 39.5])])
                return SimpleNamespace(rows=[])

        google_mod = types.ModuleType("google")
        analytics_mod = types.ModuleType("google.analytics")
        data_v1beta_mod = types.ModuleType("google.analytics.data_v1beta")
        data_v1beta_mod.BetaAnalyticsDataClient = _FakeClient
        types_mod = types.ModuleType("google.analytics.data_v1beta.types")
        types_mod.DateRange = lambda **kw: SimpleNamespace(**kw)
        types_mod.Dimension = lambda **kw: SimpleNamespace(**kw)
        types_mod.Metric = lambda **kw: SimpleNamespace(**kw)
        types_mod.RunReportRequest = lambda **kw: SimpleNamespace(**kw)
        oauth2_mod = types.ModuleType("google.oauth2")
        sa_mod = types.ModuleType("google.oauth2.service_account")
        sa_mod.Credentials = SimpleNamespace(from_service_account_info=lambda info, scopes=None: object())

        fake_modules = {
            "google": google_mod,
            "google.analytics": analytics_mod,
            "google.analytics.data_v1beta": data_v1beta_mod,
            "google.analytics.data_v1beta.types": types_mod,
            "google.oauth2": oauth2_mod,
            "google.oauth2.service_account": sa_mod,
        }
        with patch.dict(sys.modules, fake_modules), patch.object(fgm, "_load_mwn_article_catalog", return_value={}):
            payload = fgm.fetch_ga4_metrics(property_id="123456789", sa_json=json.dumps({"type": "service_account"}), days=7)

        self.assertEqual(payload["status"], "ok")
        self.assertTrue(payload["has_data"])
        pages_by_path = {p["page_path"]: p for p in payload["pages"]}
        self.assertEqual(pages_by_path["/articles/grid.html"]["outbound_clicks"], 5)
        self.assertEqual(pages_by_path["/articles/grid.html"]["elesurvivor_clicks"], 2)
        self.assertEqual(pages_by_path["/articles/grid.html"]["pwa_install_clicks"], 3)
        self.assertEqual(pages_by_path["/articles/grid.html"]["pwa_app_installed"], 1)

        self.assertEqual(pages_by_path["/alerts/texas.html"]["outbound_clicks"], 4)
        self.assertEqual(pages_by_path["/alerts/texas.html"]["elesurvivor_clicks"], 1)
        self.assertEqual(pages_by_path["/alerts/texas.html"]["pwa_install_clicks"], 2)

        self.assertEqual(pages_by_path["/articles/mixed.html"]["outbound_clicks"], 6)
        self.assertEqual(pages_by_path["/articles/mixed.html"]["elesurvivor_clicks"], 2)

        self.assertEqual(payload["summary"]["outbound_clicks"], 15)
        self.assertEqual(payload["summary"]["elesurvivor_clicks"], 5)
        self.assertEqual(payload["summary"]["pwa_install_clicks"], 5)
        self.assertEqual(payload["summary"]["pwa_app_installed"], 1)
        self.assertEqual(payload["pwa_metrics"]["install_clicks"], 5)

        fw_utm = payload["utm_channels"]["fb_fw"]
        self.assertEqual(fw_utm["outbound_clicks"], 3)
        self.assertEqual(fw_utm["elesurvivor_clicks"], 2)
        self.assertEqual(fw_utm["pwa_install_clicks"], 1)
        self.assertEqual(fw_utm["newsletter_signups"], 1)
        self.assertEqual(fw_utm["custom_conversions"], 4)

    def test_followup_c2_qualifies_100_view_zero_reaction_flagship_posts(self):
        import followup_comment2 as fc2

        self.assertEqual(fc2.MIN_C2_VIEWS, 100)
        self.assertEqual(fc2.MIN_C2_REAL_ENGAGEMENT, 0)
        repo_root = Path(__file__).resolve().parents[1]
        channels = json.loads((repo_root / "channels.json").read_text(encoding="utf-8"))
        for ck in ("fw", "sigd", "geogrid"):
            if ck in channels:
                channels[ck]["enabled"] = True
        now_utc = datetime(2026, 12, 19, 10, 0, tzinfo=timezone.utc)
        posted_dt = (now_utc - timedelta(hours=8)).isoformat()
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            (data_dir / "posted_reels_acc2.json").write_text(
                json.dumps([
                    {
                        "channel": "fw",
                        "page_id": "1509029975620907",
                        "post_id": "p_fw_1",
                        "title": "13 States Revolt Against America's Biggest Power Grid",
                        "posted_at": posted_dt,
                        "metrics": {"views": 180, "likes": 0, "comments": 0, "shares": 0},
                    },
                    {
                        "channel": "fw",
                        "page_id": "1509029975620907",
                        "post_id": "p_fw_low",
                        "title": "Low View Short",
                        "posted_at": posted_dt,
                        "metrics": {"views": 60, "likes": 0, "comments": 0, "shares": 0},
                    },
                ]),
                encoding="utf-8",
            )
            (data_dir / "posted_reels_acc3.json").write_text(
                json.dumps([
                    {
                        "channel": "sigd",
                        "page_id": "1590059920848200",
                        "post_id": "p_sigd_warmup",
                        "title": "Texas Power Grid Outage",
                        "posted_at": posted_dt,
                        "metrics": {"views": 340, "likes": 1, "comments": 0, "shares": 0},
                    }
                ]),
                encoding="utf-8",
            )
            with patch.object(fc2, "get_comment_paused_account_groups", return_value={"acc1"}):
                res = fc2.run_followup_c2(
                    data_dir=data_dir,
                    channels_cfg=channels,
                    comp_key="",
                    dry_run=True,
                    now_utc=now_utc,
                )
        self.assertEqual(res["qualified"], 1)
        self.assertEqual(res["posted"], 1)
        self.assertEqual(res["actions"][0]["post_id"], "p_fw_1")
        self.assertEqual(res["skipped"].get("below_engagement_floor"), 1)
        self.assertEqual(res["skipped"].get("warmup_no_link"), 1)

    def test_followup_comment2_imports_without_requests(self):
        import subprocess
        import sys

        code = (
            "import sys\n"
            "class BlockRequests:\n"
            "    def find_spec(self, fullname, path=None, target=None):\n"
            "        if fullname == 'requests' or fullname.startswith('requests.'):\n"
            "            raise ModuleNotFoundError('blocked for stdlib test')\n"
            "sys.meta_path.insert(0, BlockRequests())\n"
            "sys.path.insert(0, 'scripts')\n"
            "import followup_comment2 as fc2\n"
            "print(fc2.build_alerts_url('fw', 'Texas power grid outage', episode_slug='ep_01'))\n"
        )
        proc = subprocess.run(
            [sys.executable, "-c", code],
            cwd=str(Path(__file__).resolve().parents[1]),
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(proc.returncode, 0, f"stderr: {proc.stderr}")
        self.assertIn("utm_source=fb_fw&utm_medium=comment2&utm_campaign=ep_01", proc.stdout)

    def test_mwnd_retired_and_youtube_queue_completes_without_fb(self):
        import fetch_ga4_metrics as fgm
        import folded_world_queue_publisher as fwp
        import youtube_queue_publisher as yqp

        repo_root = Path(__file__).resolve().parents[1]
        channels = json.loads((repo_root / "channels.json").read_text(encoding="utf-8"))
        ops_rules = json.loads((repo_root / "data" / "ops_rules.json").read_text(encoding="utf-8"))
        metrics_hist = json.loads((repo_root / "data" / "metrics_history.json").read_text(encoding="utf-8"))
        ops_summary = json.loads((repo_root / "data" / "ops_summary.json").read_text(encoding="utf-8"))
        daily_sched = json.loads((repo_root / "data" / "daily_schedule.json").read_text(encoding="utf-8"))

        self.assertNotIn("mwnd", channels)
        self.assertNotIn("mwnd", (ops_rules.get("clusters") or {}).get("acc2", {}).get("channels", []))
        self.assertFalse(any(p.get("channel") == "mwnd" or str(p.get("page_id")) == "1655842717605731" for p in metrics_hist.get("pages", [])))
        self.assertFalse(any(p.get("key") == "mwn_dispatch" for p in ops_summary.get("pipelines", [])))
        self.assertFalse(any(s.get("channel") == "mwnd" or s.get("key") == "mwn_dispatch" or str(s.get("page_id")) == "1655842717605731" for s in daily_sched.get("schedules", [])))
        self.assertNotIn("fb_mwnd", fgm.TRACKED_UTM_CHANNELS)

        self.assertTrue(yqp.is_episode_fully_complete({"video_id": "v1", "yt_thumbnail_ok": True}, "9:16"))
        for sym in (
            "MAX_THUMBNAIL_BYTES",
            "post_youtube_first_comment",
            "upload_youtube_thumbnail_resumable",
            "upload_youtube_thumbnail_verified",
            "upload_youtube_video_resumable",
            "wait_for_youtube_video_processed",
        ):
            self.assertTrue(hasattr(fwp, sym), f"folded_world_queue_publisher missing {sym}")

    def test_mwnwire_youtube_shorts_daily_cap_2_preserves_longform(self):
        import ops_rules as orules
        import youtube_queue_publisher as yqp

        self.assertEqual(orules.get_mwnwire_max_daily_shorts(), 2)

        now_utc = datetime(2026, 12, 20, 14, 0, tzinfo=timezone.utc)  # 2026-12-20 21:00 VN
        with tempfile.TemporaryDirectory() as tmp:
            reg_path = Path(tmp) / "youtube_episodes.json"
            self._write_json(
                reg_path,
                {
                    "episodes": [
                        {"episode": "SH_TODAY_1", "format": "9:16", "video_id": "v1", "uploaded_at": "2026-12-20T01:15:00+00:00"},
                        {"episode": "SH_TODAY_2", "format": "9:16", "yt_published": True, "published_at": "2026-12-20T13:30:00+00:00"},
                        {"episode": "SH_YESTERDAY", "format": "9:16", "video_id": "v0", "uploaded_at": "2026-12-19T15:00:00+00:00"},  # 2026-12-19 22:00 VN
                        {"episode": "LF_TODAY_1", "format": "16:9", "video_id": "lf1", "uploaded_at": "2026-12-20T02:00:00+00:00"},
                    ]
                },
            )
            self.assertEqual(yqp.count_shorts_published_today_vn(reg_path, now_utc=now_utc), 2)

        ready = [
            ({"id": "f_sh", "name": "2026-12-20_SH_01"}, [{"id": "m1", "name": "meta.json"}]),
            ({"id": "f_lf", "name": "2026-12-20_LF_01"}, [{"id": "m2", "name": "meta.json"}]),
        ]
        metas = {
            "m1": json.dumps({"title": "Short 1", "format": "9:16"}).encode("utf-8"),
            "m2": json.dumps({"title": "Longform 1", "format": "16:9"}).encode("utf-8"),
        }
        with patch.object(yqp, "drive_download_bytes", side_effect=lambda _s, _a, fid: metas[fid]), \
             patch.object(yqp, "find_existing_published_episode", return_value=None):
            selected, _ = yqp.select_ready_slots(
                None,
                {},
                ready,
                max_longform=1,
                max_shorts=0,
                format_filter="all",
                platform="yt",
                dry_run=True,
            )
        self.assertEqual(len(selected), 1)
        self.assertEqual(selected[0][0]["id"], "f_lf")
        self.assertEqual(selected[0][2]["format"], "16:9")

        repo_root = Path(__file__).resolve().parents[1]
        daily_sched = json.loads((repo_root / "data" / "daily_schedule.json").read_text(encoding="utf-8"))
        yt_row = next((r for r in daily_sched.get("schedules", []) if r.get("key") == "youtube_mwnwire"), {})
        self.assertEqual(yt_row.get("slots_vn"), ["08:00", "22:00"])

    def test_sigd_normal_comments_resumed_and_link_gate_helper_preserved(self):
        import argparse
        import followup_comment2 as fc2
        import ops_rules as orules
        import signal_desk_publisher as sdp

        repo_root = Path(__file__).resolve().parents[1]
        channels = json.loads((repo_root / "channels.json").read_text(encoding="utf-8"))
        for ck in ("fw", "sigd", "geogrid"):
            if ck in channels:
                channels[ck]["enabled"] = True
        ops_rules = json.loads((repo_root / "data" / "ops_rules.json").read_text(encoding="utf-8"))

        # 1. Live config has sigd 14-day link-comment override removed (normal C1/C2 resumed)
        during_gate = datetime(2026, 12, 28, 12, 0, tzinfo=timezone.utc)
        self.assertNotIn("link_comments_paused_until", channels["sigd"])
        self.assertNotIn("channel_link_comments_paused_until", (ops_rules.get("clusters") or {}).get("acc3", {}))
        self.assertFalse(orules.is_channel_link_comments_paused("sigd", ch_cfg=channels["sigd"], rules=ops_rules, now_utc=during_gate))
        self.assertFalse(orules.is_channel_link_comments_paused("geogrid", ch_cfg=channels["geogrid"], rules=ops_rules, now_utc=during_gate))
        self.assertFalse(orules.is_channel_link_comments_paused("fw", ch_cfg=channels["fw"], rules=ops_rules, now_utc=during_gate))

        # 2. Verify live sigd config posts Comment #1 normally
        meta_bytes = json.dumps({
            "episode": "SD_TEST_01",
            "fb_title": "Why U.S. Grid Costs Rose",
            "fb_caption": "A quick look at why transformer delays are pushing utility bills higher.",
            "article_url": "https://mwnwire.live/articles/test-grid.html",
            "fb_first_comment": "Full grid breakdown: https://mwnwire.live/articles/test-grid.html",
        }).encode("utf-8")
        ready_items = [
            ({"id": "ep_folder_1", "name": "2026-12-20_SD_TEST_01"}, [
                {"id": "f_meta", "name": "meta.json"},
                {"id": "f_mp4", "name": "2026-12-20_SD_TEST_01.mp4"},
            ])
        ]
        args = argparse.Namespace(dry_run=False)
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            ep_log = tmp_path / "signal_desk_episodes.json"
            acc3_log = tmp_path / "posted_reels_acc3.json"
            with patch.dict(os.environ, {"GDRIVE_SIGNAL_DESK_QUEUE_FOLDER_ID": "q_sigd"}), \
                 patch.object(sdp, "EPISODES_LOG_PATH", ep_log), \
                 patch.object(sdp, "get_posted_log_path", return_value=acc3_log), \
                 patch.object(sdp, "get_gdrive_client", return_value={}), \
                 patch.object(sdp, "verify_drive_account", return_value=None), \
                 patch.object(sdp, "scan_ready_episodes", return_value=(ready_items, [])), \
                 patch.object(sdp, "drive_download_bytes", return_value=meta_bytes), \
                 patch.object(sdp, "drive_stream_to_file", side_effect=lambda _s, _a, _fid, fh, hasher=None: (fh.write(b"mp4bytes"), hasher.update(b"mp4bytes") if hasher else None, 8)[2]), \
                 patch.object(sdp, "upload_mp4_to_release", return_value="https://example.com/sd_test.mp4"), \
                 patch.object(sdp, "publish_reel_via_composio", return_value="fb_sigd_reel_1") as mock_pub_live, \
                 patch.object(sdp, "post_first_comment_verified", return_value="c1_live_1") as mock_c1_live, \
                 patch.object(sdp, "check_url_http_200") as mock_http200_live, \
                 patch.object(sdp, "drive_delete_folder"), \
                 patch.object(sdp, "cleanup_old_release_assets"):
                live_res = sdp._run_drive_queue_slot(
                    MagicMock(),
                    "comp_acc3",
                    "1590059920848200",
                    channels["sigd"],
                    {"own_urls": set(), "own_titles": set(), "own_episodes": set(), "own_recent_kw": [], "flagship_all_urls": set(), "flagship_all_titles": set(), "flagship_recent_kw": []},
                    args,
                    ops_rules=ops_rules,
                )
            saved_live = json.loads(acc3_log.read_text(encoding="utf-8"))
        mock_pub_live.assert_called_once()
        mock_c1_live.assert_called_once()
        mock_http200_live.assert_called_once()
        self.assertEqual(live_res["status"], "published")
        self.assertFalse(live_res["fb_comment_paused"])
        self.assertEqual(live_res["fb_comment_id"], "c1_live_1")
        self.assertTrue(saved_live[0]["has_link"])
        self.assertIn("utm_source=fb_sigd", saved_live[0]["first_comment_text"])

        # 3. Verify reusable helper is_channel_link_comments_paused() still works when explicitly configured
        paused_channels = json.loads(json.dumps(channels))
        paused_channels["sigd"]["link_comments_paused_until"] = "2027-01-03"
        paused_rules = json.loads(json.dumps(ops_rules))
        paused_rules["clusters"]["acc3"]["channel_link_comments_paused_until"] = {"sigd": "2027-01-03"}

        last_day_gate = datetime(2027, 1, 3, 23, 59, tzinfo=timezone.utc)
        after_gate = datetime(2027, 1, 4, 0, 1, tzinfo=timezone.utc)
        self.assertTrue(orules.is_channel_link_comments_paused("sigd", ch_cfg=paused_channels["sigd"], rules=paused_rules, now_utc=during_gate))
        self.assertTrue(orules.is_channel_link_comments_paused("sigd", ch_cfg=paused_channels["sigd"], rules=paused_rules, now_utc=last_day_gate))
        self.assertFalse(orules.is_channel_link_comments_paused("sigd", ch_cfg=paused_channels["sigd"], rules=paused_rules, now_utc=after_gate))

        posted_dt = (during_gate - timedelta(hours=8)).isoformat()
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            (data_dir / "posted_reels_acc3.json").write_text(
                json.dumps([
                    {
                        "channel": "sigd",
                        "page_id": "1590059920848200",
                        "post_id": "p_sigd_day11",
                        "title": "Texas Power Grid Outage",
                        "posted_at": posted_dt,
                        "metrics": {"views": 220, "likes": 1, "comments": 0, "shares": 0},
                    },
                    {
                        "channel": "geogrid",
                        "page_id": "1579920025201191",
                        "post_id": "p_geogrid_day11",
                        "title": "Grid Storage Surge",
                        "posted_at": posted_dt,
                        "metrics": {"views": 220, "likes": 1, "comments": 0, "shares": 0},
                    },
                ]),
                encoding="utf-8",
            )
            with patch.object(fc2, "get_comment_paused_account_groups", return_value={"acc1"}):
                res_c2 = fc2.run_followup_c2(
                    data_dir=data_dir,
                    channels_cfg=paused_channels,
                    comp_key="",
                    dry_run=True,
                    now_utc=during_gate,
                )
        self.assertEqual(res_c2["skipped"].get("warmup_no_link"), 1)
        self.assertEqual(res_c2["posted"], 1)
        self.assertEqual(res_c2["actions"][0]["channel"], "geogrid")

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            ep_log = tmp_path / "signal_desk_episodes.json"
            acc3_log = tmp_path / "posted_reels_acc3.json"
            with patch.dict(os.environ, {"GDRIVE_SIGNAL_DESK_QUEUE_FOLDER_ID": "q_sigd"}), \
                 patch.object(sdp, "EPISODES_LOG_PATH", ep_log), \
                 patch.object(sdp, "get_posted_log_path", return_value=acc3_log), \
                 patch.object(sdp, "get_gdrive_client", return_value={}), \
                 patch.object(sdp, "verify_drive_account", return_value=None), \
                 patch.object(sdp, "scan_ready_episodes", return_value=(ready_items, [])), \
                 patch.object(sdp, "drive_download_bytes", return_value=meta_bytes), \
                 patch.object(sdp, "drive_stream_to_file", side_effect=lambda _s, _a, _fid, fh, hasher=None: (fh.write(b"mp4bytes"), hasher.update(b"mp4bytes") if hasher else None, 8)[2]), \
                 patch.object(sdp, "upload_mp4_to_release", return_value="https://example.com/sd_test.mp4"), \
                 patch.object(sdp, "publish_reel_via_composio", return_value="fb_sigd_reel_1") as mock_pub, \
                 patch.object(sdp, "post_first_comment_verified") as mock_c1, \
                 patch.object(sdp, "check_url_http_200") as mock_http200, \
                 patch.object(sdp, "drive_delete_folder"), \
                 patch.object(sdp, "cleanup_old_release_assets"):
                pub_res = sdp._run_drive_queue_slot(
                    MagicMock(),
                    "comp_acc3",
                    "1590059920848200",
                    paused_channels["sigd"],
                    {"own_urls": set(), "own_titles": set(), "own_episodes": set(), "own_recent_kw": [], "flagship_all_urls": set(), "flagship_all_titles": set(), "flagship_recent_kw": []},
                    args,
                    ops_rules=paused_rules,
                )
            saved_acc3 = json.loads(acc3_log.read_text(encoding="utf-8"))
        mock_pub.assert_called_once()
        mock_c1.assert_not_called()
        mock_http200.assert_not_called()
        self.assertEqual(pub_res["status"], "published")
        self.assertTrue(pub_res["fb_comment_paused"])
        self.assertIsNone(pub_res["fb_comment_id"])
        self.assertFalse(saved_acc3[0]["has_link"])
        self.assertEqual(saved_acc3[0]["first_comment_text"], "")

    def test_acc2_72h_fb_pause_keeps_ig_active_and_auto_resumes_after_deadline(self):
        import auto_reply as ar
        import followup_comment2 as fc2
        import geogrid_publisher as gp
        import ops_rules as orules
        import signal_desk_publisher as sdp
        import update_dashboard as ud

        repo_root = Path(__file__).resolve().parents[1]
        channels = json.loads((repo_root / "channels.json").read_text(encoding="utf-8"))
        ops_rules = json.loads((repo_root / "data" / "ops_rules.json").read_text(encoding="utf-8"))

        self.assertTrue(orules.is_fb_disabled(ops_rules))
        self.assertTrue(channels["fw"].get("fb_disabled"))
        self.assertTrue(channels["sigd"].get("fb_disabled"))
        self.assertTrue(channels["geogrid"].get("fb_disabled"))
        self.assertFalse(channels["sigd"].get("enabled", True))
        self.assertFalse(channels["geogrid"].get("enabled", True))

        # Permanent FB disablement keeps acc1/acc2/acc3 disabled at any timestamp while Instagram remains active
        for ts in (
            datetime(2026, 12, 22, 10, 0, tzinfo=timezone.utc),
            datetime(2027, 1, 15, 12, 0, tzinfo=timezone.utc),
        ):
            paused = orules.get_paused_account_groups(rules=ops_rules, now_utc=ts)
            c_paused = orules.get_comment_paused_account_groups(rules=ops_rules, now_utc=ts)
            self.assertEqual(paused, {"acc1", "acc2", "acc3"})
            self.assertEqual(c_paused, {"acc1", "acc2", "acc3"})
            self.assertNotIn("instagram", paused)
            self.assertNotIn("instagram", c_paused)

        # followup_comment2 skips fw/sigd/geogrid cleanly
        now_utc = datetime(2026, 12, 22, 10, 0, tzinfo=timezone.utc)
        posted_dt = (now_utc - timedelta(hours=8)).isoformat()
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            (data_dir / "posted_reels_acc2.json").write_text(
                json.dumps([
                    {
                        "channel": "fw",
                        "page_id": "1509029975620907",
                        "post_id": "p_fw_paused",
                        "title": "Texas Power Grid Outage",
                        "posted_at": posted_dt,
                        "metrics": {"views": 500, "likes": 10, "comments": 2, "shares": 1},
                    }
                ]),
                encoding="utf-8",
            )
            res_c2 = fc2.run_followup_c2(
                data_dir=data_dir,
                channels_cfg=channels,
                comp_key="",
                dry_run=True,
                now_utc=now_utc,
            )
        self.assertEqual(res_c2["posted"], 0)
        self.assertEqual(res_c2["skipped"].get("fw:cluster_paused"), 1)

        # auto_reply skips Facebook when fb_disabled=True while keeping Bluesky & Instagram active
        with tempfile.TemporaryDirectory() as tmp:
            orig_cwd = Path.cwd()
            tmp_p = Path(tmp)
            (tmp_p / "data").mkdir()
            (tmp_p / "data" / "replied_comments.json").write_text("[]", encoding="utf-8")
            try:
                os.chdir(tmp_p)
                with patch.dict(os.environ, {"COMPOSIO_API_KEY": "k1", "BSKY_HANDLE": "h", "BSKY_APP_PASSWORD": "p"}, clear=False), \
                     patch.object(ar, "is_fb_disabled", return_value=True), \
                     patch.object(ar, "process_facebook", side_effect=AssertionError("Must not call process_facebook")), \
                     patch.object(ar, "process_bluesky", return_value=1) as mock_bsky, \
                     patch.object(ar, "process_instagram", return_value=1) as mock_ig, \
                     patch.object(sys, "argv", ["auto_reply.py", "--dry-run"]):
                    ar.main()
            finally:
                os.chdir(orig_cwd)
        mock_bsky.assert_called_once()
        mock_ig.assert_called_once()

        # signal_desk_publisher, geogrid_publisher, and update_dashboard exit 0 without calling FB/Composio
        with patch.object(sdp, "resolve_signal_desk_channel", side_effect=AssertionError("Must not resolve FB")), \
             patch.object(sys, "argv", ["signal_desk_publisher.py"]):
            self.assertEqual(sdp.main(), 0)
        with patch.object(gp, "resolve_geogrid_channel", side_effect=AssertionError("Must not resolve FB")), \
             patch.object(sys, "argv", ["geogrid_publisher.py"]):
            self.assertEqual(gp.main(), 0)
        with patch.object(ud, "mcp_exec", side_effect=AssertionError("Must not call FB MCP")):
            ud.main()

    def test_drive_stream_to_file_retries_without_corrupting_out_or_sha256(self):
        import hashlib
        import io
        import types
        from unittest.mock import MagicMock, call, patch

        try:
            import requests
        except ImportError:
            requests = types.ModuleType("requests")
            requests.Session = type("Session", (), {})
            requests.Response = type("Response", (), {})
            sys.modules["requests"] = requests
        if not hasattr(requests, "exceptions"):
            req_exc = types.ModuleType("requests.exceptions")
            req_exc.RequestException = type("RequestException", (Exception,), {})
            req_exc.Timeout = type("Timeout", (req_exc.RequestException,), {})
            req_exc.ReadTimeout = type("ReadTimeout", (req_exc.Timeout,), {})
            req_exc.ConnectTimeout = type("ConnectTimeout", (req_exc.Timeout,), {})
            req_exc.ConnectionError = type("ConnectionError", (req_exc.RequestException,), {})
            req_exc.ChunkedEncodingError = type("ChunkedEncodingError", (req_exc.RequestException,), {})
            requests.RequestException = req_exc.RequestException
            requests.exceptions = req_exc
            sys.modules["requests.exceptions"] = req_exc
        else:
            for exc_name in ("ReadTimeout", "ConnectTimeout", "ConnectionError", "ChunkedEncodingError"):
                if not hasattr(requests.exceptions, exc_name):
                    setattr(requests.exceptions, exc_name, type(exc_name, (Exception,), {}))

        import drive_queue_common as dqc

        class _StreamResp:
            def __init__(self, status_code, chunks=None, exc_after_first=None, text=""):
                self.status_code = status_code
                self._chunks = chunks or []
                self._exc_after_first = exc_after_first
                self.text = text

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return False

            def iter_content(self, chunk_size=0):
                for idx, chunk in enumerate(self._chunks):
                    yield chunk
                    if idx == 0 and self._exc_after_first is not None:
                        raise self._exc_after_first

        # 1. Composio mode: mid-stream ReadTimeout -> 503 -> clean 200 (fresh s3url each attempt)
        sess = MagicMock()
        sess.get.side_effect = [
            _StreamResp(200, [b"CORRUPT_PARTIAL_"], exc_after_first=requests.exceptions.ReadTimeout("mid-stream timeout")),
            _StreamResp(503, text="upstream unavailable"),
            _StreamResp(200, [b"HELLO_", b"WORLD_MP4"]),
        ]
        out_buf = io.BytesIO()
        hasher = hashlib.sha256()
        prefix = b"PREV_PART_"
        out_buf.write(prefix)
        hasher.update(prefix)

        with patch.object(
            dqc,
            "_composio_drive_download_url",
            side_effect=[
                "https://s3.example.com/presigned-1",
                "https://s3.example.com/presigned-2",
                "https://s3.example.com/presigned-3",
            ],
        ) as mock_url, patch.object(dqc.time, "sleep") as mock_sleep:
            written = dqc.drive_stream_to_file(
                sess,
                {"mode": "composio", "comp_key": "comp_k"},
                "file_123",
                out_buf,
                hasher=hasher,
            )

        expected_part = b"HELLO_WORLD_MP4"
        expected_all = prefix + expected_part
        self.assertEqual(written, len(expected_part))
        self.assertEqual(out_buf.getvalue(), expected_all)
        self.assertEqual(hasher.hexdigest(), hashlib.sha256(expected_all).hexdigest())
        self.assertEqual(mock_url.call_count, 3)
        self.assertEqual(
            [c.args[0] for c in sess.get.call_args_list],
            [
                "https://s3.example.com/presigned-1",
                "https://s3.example.com/presigned-2",
                "https://s3.example.com/presigned-3",
            ],
        )
        self.assertEqual(mock_sleep.call_args_list, [call(5.0), call(12.0)])

        # 2. OAuth mode: ChunkedEncodingError mid-stream -> clean recovery
        sess_oauth = MagicMock()
        sess_oauth.get.side_effect = [
            _StreamResp(
                200,
                [b"BAD_BYTES_"],
                exc_after_first=requests.exceptions.ChunkedEncodingError("chunk broken"),
            ),
            _StreamResp(200, [b"CLEAN_OAUTH_BYTES"]),
        ]
        out_oauth = io.BytesIO()
        hasher_oauth = hashlib.sha256()
        with patch.object(dqc.time, "sleep"):
            written_oauth = dqc.drive_stream_to_file(
                sess_oauth,
                {"mode": "oauth", "token": "tok_abc"},
                "file_oauth",
                out_oauth,
                hasher=hasher_oauth,
            )
        self.assertEqual(written_oauth, len(b"CLEAN_OAUTH_BYTES"))
        self.assertEqual(out_oauth.getvalue(), b"CLEAN_OAUTH_BYTES")
        self.assertEqual(hasher_oauth.hexdigest(), hashlib.sha256(b"CLEAN_OAUTH_BYTES").hexdigest())

        # 3. Exhausted retries leave caller out_file & hasher uncorrupted
        sess_fail = MagicMock()
        sess_fail.get.side_effect = [
            _StreamResp(200, [b"JUNK1"], exc_after_first=requests.exceptions.ReadTimeout("t1")),
            _StreamResp(200, [b"JUNK2"], exc_after_first=requests.exceptions.ConnectTimeout("t2")),
            _StreamResp(200, [b"JUNK3"], exc_after_first=requests.exceptions.ConnectionError("t3")),
        ]
        out_fail = io.BytesIO()
        hasher_fail = hashlib.sha256()
        out_fail.write(prefix)
        hasher_fail.update(prefix)
        with patch.object(dqc.time, "sleep"), self.assertRaises(requests.exceptions.ConnectionError):
            dqc.drive_stream_to_file(sess_fail, {"mode": "oauth", "token": "tok"}, "file_fail", out_fail, hasher=hasher_fail)
        self.assertEqual(out_fail.getvalue(), prefix)
        self.assertEqual(hasher_fail.hexdigest(), hashlib.sha256(prefix).hexdigest())

        # 4. Non-retryable 404 fails immediately without retry/sleep
        sess_404 = MagicMock()
        sess_404.get.return_value = _StreamResp(404, text="not found")
        with patch.object(dqc.time, "sleep") as mock_sleep_404, self.assertRaises(RuntimeError):
            dqc.drive_stream_to_file(sess_404, {"mode": "oauth", "token": "tok"}, "file_404", io.BytesIO())
        mock_sleep_404.assert_not_called()

    def test_geogrid_target_folder_and_allow_repost_remake(self):
        import hashlib
        from types import SimpleNamespace
        from unittest.mock import MagicMock, patch
        import geogrid_publisher as gp

        # manifest v2 original_filename fallback
        self.assertEqual(
            gp.resolve_manifest_totals(
                {"original_filename": "GG005_v55.mp4", "sha256": "ABC", "total_size_bytes": 100},
                {},
                "GG005_folder",
            ),
            ("GG005_v55.mp4", "abc", 100),
        )

        part_bytes = b"gg005-v55-remake-bytes"
        part_sha = hashlib.sha256(part_bytes).hexdigest()
        gg006_folder = {"id": "fld_gg006", "name": "GG006_la_wildfire_forever_chemicals_plume"}
        gg005_folder = {"id": "fld_gg005_v55", "name": "GG005_us_holiday_airport_storm_gridlock_v55"}
        gg006_files = [
            {"id": "f6_ready", "name": "_READY.txt"},
            {"id": "f6_meta", "name": "metadata.json"},
        ]
        gg005_files = [
            {"id": "f5_ready", "name": "_READY.txt"},
            {"id": "f5_meta", "name": "metadata.json"},
            {"id": "f5_man", "name": "manifest.json"},
            {"id": "f5_p0", "name": "GG005_us_holiday_airport_storm_gridlock_v55.mp4.part000"},
            {"id": "f5_th", "name": "thumbnail.jpg"},
        ]
        meta_v55 = json.dumps({
            "episode_id": "GG005_us_holiday_airport_storm_gridlock",
            "title": "Why 1 Winter Storm Can Freeze 49,000 U.S. Holiday Flights",
            "caption": "Holiday travel map breakdown caption.",
            "article_url": "https://mwnwire.live/articles/airports-prepare.html",
            "first_comment": "Full breakdown: https://mwnwire.live/articles/airports-prepare.html",
            "engine_version": "V5.5-Continuous-One-Take",
        }).encode("utf-8")
        man_v55 = json.dumps({
            "original_filename": "GG005_us_holiday_airport_storm_gridlock_v55.mp4",
            "total_size_bytes": len(part_bytes),
            "sha256": part_sha,
            "parts": [{"filename": "GG005_us_holiday_airport_storm_gridlock_v55.mp4.part000", "size_bytes": len(part_bytes), "sha256": part_sha}],
        }).encode("utf-8")

        def _fake_download(sess, auth, fid):
            if fid == "f5_meta":
                return meta_v55
            if fid == "f5_man":
                return man_v55
            raise AssertionError(f"Unexpected download for non-target file {fid}")

        def _fake_stream(sess, auth, fid, fh, hasher=None):
            if fid != "f5_p0":
                raise AssertionError(f"Unexpected stream for {fid}")
            fh.write(part_bytes)
            if hasher is not None:
                hasher.update(part_bytes)
            return len(part_bytes)

        dedup = {
            "own_urls": {"https://mwnwire.live/articles/airports-prepare.html"},
            "own_titles": {"why 1 winter storm can freeze 49 000 u s holiday flights"},
            "own_episodes": {"gg005_us_holiday_airport_storm_gridlock"},
            "own_recent_kw": [],
            "cross_recent_urls": {},
            "cross_recent_titles": {},
            "cross_recent_kw": [],
        }

        with (
            patch.dict(os.environ, {"GDRIVE_GEOGRID_QUEUE_FOLDER_ID": "q_root", "GDRIVE_TOKEN_JSON": "tok"}, clear=False),
            patch.object(gp, "get_gdrive_client", return_value={"mode": "oauth", "token": "tok"}),
            patch.object(gp, "verify_drive_account", return_value="test@example.com"),
            patch.object(gp, "scan_ready_episodes", return_value=([(gg006_folder, gg006_files), (gg005_folder, gg005_files)], [])),
            patch.object(gp, "drive_download_bytes", side_effect=_fake_download),
            patch.object(gp, "drive_stream_to_file", side_effect=_fake_stream),
        ):
            # Without allow_repost, target_folder hits dedup and raises fail-loud
            args_blocked = SimpleNamespace(
                dry_run=True,
                mode="queue",
                target_folder="GG005_us_holiday_airport_storm_gridlock_v55",
                allow_repost=False,
            )
            with self.assertRaises(RuntimeError):
                gp._run_drive_queue_slot(MagicMock(), "k", "1579920025201191", {}, dedup, args_blocked)

            # With allow_repost=True, target_folder skips GG006 and prepares GG005 V5.5 cleanly
            args_allowed = SimpleNamespace(
                dry_run=True,
                mode="queue",
                target_folder="GG005_us_holiday_airport_storm_gridlock_v55",
                allow_repost=True,
            )
            res = gp._run_drive_queue_slot(MagicMock(), "k", "1579920025201191", {}, dedup, args_allowed)
            self.assertIsNotNone(res)
            self.assertEqual(res["status"], "dry_run_ok")
            self.assertEqual(res["folder_name"], "GG005_us_holiday_airport_storm_gridlock_v55")
            self.assertEqual(res["sha256"], part_sha)
            self.assertEqual(res["bytes"], len(part_bytes))

    def test_check_site_health_checks_elesurvivor_on_guides_not_homepage(self):
        def _fake_get(url, headers=None, timeout=20):
            if url == f"{uwh.SITE_URL}/":
                return 200, 10, '<html><meta name="google-site-verification" content="ok"><script src="analytics.js"></script></html>'
            if url == f"{uwh.SITE_URL}/sitemap.xml":
                return 200, 10, "<urlset><url><loc>https://mwnwire.live/</loc></url></urlset>"
            if url == f"{uwh.SITE_URL}/robots.txt":
                return 200, 10, "User-agent: *"
            if url == f"{uwh.SITE_URL}/feed.xml":
                return 200, 10, "<rss><channel><item></item></channel></rss>"
            if url == f"{uwh.SITE_URL}/data/articles.json":
                return 200, 10, '{"articles": []}'
            if url == uwh.ELESURVIVOR_CHECK_URL:
                return 200, 15, '<a href="https://elesurvivor.com/">Kit</a>'
            return 404, 10, ""

        with patch.object(uwh, "http_get", side_effect=_fake_get):
            res = uwh.check_site_health()
        ele_check = next(c for c in res["checks"] if c["name"] == "Link cửa hàng EleSurvivor")
        self.assertTrue(ele_check["ok"])
        self.assertEqual(ele_check["status"], 200)
        self.assertEqual(ele_check["url"], uwh.ELESURVIVOR_CHECK_URL)
        self.assertEqual(res["seo_score"], 100)

    def test_youtube_queue_parse_meta_json_supports_nested_youtube_and_byte_aliases(self):
        import youtube_queue_publisher as yqp

        nested_payload = json.dumps({
            "episode_id": "SH024",
            "format": "9:16",
            "mp4_bytes": 17134298,
            "mp4_sha256": "2708bd18a0baa9156e3128a4804705ff1df50541e2948580322ede382fcc4a47",
            "article_url": "https://mwnwire.live/articles/sample.html",
            "youtube": {
                "title": "Why Your Power Bill Jumps Even With Lights Off",
                "description": "Study summary",
                "tags": ["power grid", "electric bill"],
                "category_id": "25",
                "privacy_status": "public",
                "related_video_id": "MQkLNRVvWhA",
                "pinned_comment": "Drop your state below.",
            },
        }).encode("utf-8")
        parsed = yqp.parse_meta_json(nested_payload)
        self.assertEqual(parsed["title"], "Why Your Power Bill Jumps Even With Lights Off")
        self.assertEqual(parsed["description"], "Study summary")
        self.assertEqual(parsed["tags"], ["power grid", "electric bill"])
        self.assertEqual(parsed["expected_bytes"], 17134298)
        self.assertEqual(parsed["related_video_id"], "MQkLNRVvWhA")
        self.assertEqual(parsed["first_comment"], "Drop your state below.")
        self.assertEqual(parsed["article_url"], "https://mwnwire.live/articles/sample.html")

        top_payload = json.dumps({
            "episode_id": "SH025",
            "format": "youtube_short",
            "file_size_bytes": 41784485,
            "sha256": "9618959883ee301a9e14c56874ce926cb4e1f37cc7534f460e5471b9444257a0",
            "title": "Why Faster Power Permits Won't Stop Blackouts",
            "source_article": {
                "url": "https://mwnwire.live/articles/doe-grid-equipment-rules.html",
                "category": "Readiness",
            },
        }).encode("utf-8")
        parsed_top = yqp.parse_meta_json(top_payload)
        self.assertEqual(parsed_top["format"], "9:16")
        self.assertEqual(parsed_top["expected_bytes"], 41784485)
        self.assertEqual(parsed_top["category"], "Readiness")
        self.assertEqual(parsed_top["article_url"], "https://mwnwire.live/articles/doe-grid-equipment-rules.html")

        nested_video_file_payload = json.dumps({
            "episode_id": "SH029",
            "format": "9:16",
            "title": "Why Ending State Grocery Taxes Still Taxes Your Food",
            "video_file": {
                "filename": "SH029_southern_grocery_tax.mp4",
                "size_bytes": 33598230,
                "sha256": "91766922519959cdd82fbb87fdba6e7fab7dca65f28ccccc3585ce4ad8aa950d",
                "chunk_count": 7,
            },
        }).encode("utf-8")
        parsed_vf = yqp.parse_meta_json(nested_video_file_payload)
        self.assertEqual(
            parsed_vf["expected_sha256"],
            "91766922519959cdd82fbb87fdba6e7fab7dca65f28ccccc3585ce4ad8aa950d",
        )
        self.assertEqual(parsed_vf["expected_bytes"], 33598230)

        manifest_v2_payload = json.dumps({
            "episode_id": "SH030",
            "format": "9:16",
            "title": "Grid Storage Reserve Update",
        }).encode("utf-8")
        parsed_m2 = yqp.parse_meta_json(
            manifest_v2_payload,
            manifest={
                "total_sha256": "ABCDEF0123456789",
                "total_size_bytes": 12345678,
            },
        )
        self.assertEqual(parsed_m2["expected_sha256"], "abcdef0123456789")
        self.assertEqual(parsed_m2["expected_bytes"], 12345678)

    def test_post_telegram_resolves_live_noindex_wire_articles_outside_sitemap(self):
        import post_telegram as pt

        story = {
            "url": "https://example.com/wire-story",
            "title": "Federal Reserve Signals Caution on Rate Cuts",
            "category": "Business",
        }
        slugs = {"https://example.com/wire-story": "articles/fed-caution-123456.html"}
        sitemap_articles = {"https://mwnwire.live/articles/pillar-only-abcdef.html"}
        live_articles = {"https://mwnwire.live/articles/fed-caution-123456.html"}

        resolved = pt.resolve_article_url(
            story,
            slugs,
            sitemap_articles,
            live_articles=live_articles,
            verify_live=lambda u: u.endswith("fed-caution-123456.html"),
        )
        self.assertEqual(resolved, "https://mwnwire.live/articles/fed-caution-123456.html")
        # Legacy /readiness/ or 404 URLs remain blocked
        self.assertEqual(
            pt.resolve_article_url(
                story,
                slugs,
                sitemap_articles,
                live_articles=live_articles,
                verify_live=lambda _u: False,
            ),
            "",
        )


if __name__ == "__main__":
    unittest.main()
