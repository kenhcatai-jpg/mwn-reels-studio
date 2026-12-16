import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import auto_pipeline as ap
import followup_comment2 as fc2
import ops_rules as opr
import update_web_health as uwh

VN_TZ = timezone(timedelta(hours=7))


class TestAcc1AutoReopen(unittest.TestCase):
    def setUp(self):
        self.rules = json.loads((REPO_ROOT / "data" / "ops_rules.json").read_text(encoding="utf-8"))
        self.channels = json.loads((REPO_ROOT / "channels.json").read_text(encoding="utf-8"))
        self.acc1_channels = ["mwn", "atw", "msp", "sd"]

    def test_live_config_has_expected_acc1_reopen_settings(self):
        acc1 = self.rules["clusters"]["acc1"]
        self.assertEqual(acc1["paused_until"], "2027-01-14")
        self.assertEqual(acc1["auto_reopen_date"], "2027-01-15")
        self.assertEqual(acc1["sd_photo_paused_until"], "2027-01-24")
        self.assertEqual(acc1["allowed_slots_vn"], [0, 5, 8, 20])
        for ck in self.acc1_channels:
            ch = self.channels[ck]
            self.assertEqual(ch["launch_date"], "2027-01-15", ck)
            self.assertEqual(ch["ramp_timezone"], "Asia/Ho_Chi_Minh", ck)
            self.assertEqual(float(ch["link_comment_prob"]), 1.0, ck)
            self.assertEqual(len(ch["ramp_schedule"]), 3, ck)

    def test_pause_boundary_in_vn_timezone(self):
        # 2027-01-14 23:59 VN = 2027-01-14T16:59Z -> paused
        dt_before = datetime(2027, 1, 14, 16, 59, tzinfo=timezone.utc)
        today_before = dt_before.astimezone(VN_TZ).strftime("%Y-%m-%d")
        self.assertEqual(today_before, "2027-01-14")
        self.assertIn("acc1", opr.get_paused_account_groups(rules=self.rules, today_iso=today_before))

        # 2027-01-15 00:17 VN = 2027-01-14T17:17Z (still Jan 14 UTC, already Jan 15 VN) -> unpaused
        dt_after = datetime(2027, 1, 14, 17, 17, tzinfo=timezone.utc)
        today_after = dt_after.astimezone(VN_TZ).strftime("%Y-%m-%d")
        self.assertEqual(today_after, "2027-01-15")
        self.assertNotIn("acc1", opr.get_paused_account_groups(rules=self.rules, today_iso=today_after))

    def test_sd_photo_gate_boundary(self):
        self.assertTrue(opr.is_sd_photo_paused(rules=self.rules, today_iso="2027-01-14"))
        self.assertTrue(opr.is_sd_photo_paused(rules=self.rules, today_iso="2027-01-15"))
        self.assertTrue(opr.is_sd_photo_paused(rules=self.rules, today_iso="2027-01-24"))
        self.assertFalse(opr.is_sd_photo_paused(rules=self.rules, today_iso="2027-01-25"))

    def test_gate_cli_outputs_github_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            out_file = Path(tmp) / "gh_out.txt"
            for gate, dt_str, expected in [
                ("acc1", "2027-01-14", "should_run=false"),
                ("acc1", "2027-01-15", "should_run=true"),
                ("sd_photo", "2027-01-24", "should_run=false"),
                ("sd_photo", "2027-01-25", "should_run=true"),
            ]:
                out_file.unlink(missing_ok=True)
                res = subprocess.run(
                    [
                        sys.executable,
                        str(SCRIPTS_DIR / "ops_rules.py"),
                        "--gate",
                        gate,
                        "--date",
                        dt_str,
                        "--github-output",
                        str(out_file),
                    ],
                    cwd=str(REPO_ROOT),
                    capture_output=True,
                    text=True,
                    check=True,
                )
                self.assertIn(expected, out_file.read_text(encoding="utf-8"), res.stdout)

    def test_three_stage_ramp_and_vn_daily_counting(self):
        ch_mwn = self.channels["mwn"]
        # Day 1..5: 2027-01-15 .. 2027-01-19 VN -> max_daily=1, link_comment_prob=1.0
        for day_vn in ("2027-01-15", "2027-01-19"):
            d = datetime.strptime(day_vn, "%Y-%m-%d").replace(hour=8, minute=17, tzinfo=VN_TZ).astimezone(timezone.utc)
            with patch.object(ap, "_check_reach_protection", return_value=(True, 10.0, 5, 5)):
                st = ap.get_warmup_state(
                    ch_mwn,
                    [],
                    "mwn",
                    now_utc=d,
                    cluster_channels=self.acc1_channels,
                    ignore_slot_schedule=True,
                )
            self.assertEqual(st["max_daily_posts"], 1)
            self.assertEqual(st["link_comment_prob"], 1.0)
            self.assertFalse(st["reach_protection"])

        # Day 6..10: 2027-01-20 .. 2027-01-24 VN -> max_daily=2, link_comment_prob=1.0
        for day_vn in ("2027-01-20", "2027-01-24"):
            d = datetime.strptime(day_vn, "%Y-%m-%d").replace(hour=8, minute=17, tzinfo=VN_TZ).astimezone(timezone.utc)
            with patch.object(ap, "_check_reach_protection", return_value=(True, 10.0, 5, 5)):
                st = ap.get_warmup_state(
                    ch_mwn,
                    [],
                    "mwn",
                    now_utc=d,
                    cluster_channels=self.acc1_channels,
                    ignore_slot_schedule=True,
                )
            self.assertEqual(st["max_daily_posts"], 2)
            self.assertEqual(st["link_comment_prob"], 1.0)

        # Day 11+: 2027-01-25 VN -> max_daily=4, link_comment_prob=1.0
        d11 = datetime(2027, 1, 25, 8, 17, tzinfo=VN_TZ).astimezone(timezone.utc)
        with patch.object(ap, "_check_reach_protection", return_value=(True, 10.0, 5, 5)):
            st11 = ap.get_warmup_state(
                ch_mwn,
                [],
                "mwn",
                now_utc=d11,
                cluster_channels=self.acc1_channels,
                ignore_slot_schedule=False,
            )
        self.assertEqual(st11["max_daily_posts"], 4)
        self.assertEqual(st11["link_comment_prob"], 1.0)
        self.assertFalse(st11["skip"])

        # Posting at 2027-01-15 00:17 VN (2027-01-14T17:17:00+00:00) counts toward 2027-01-15 VN at 08:17 VN
        posted = [{"channel": "mwn", "posted_at": "2027-01-14T17:17:00+00:00"}]
        d_morning = datetime(2027, 1, 15, 8, 17, tzinfo=VN_TZ).astimezone(timezone.utc)
        with patch.object(ap, "_check_reach_protection", return_value=(False, 0.0, 0, 0)):
            st_dup = ap.get_warmup_state(
                ch_mwn,
                posted,
                "mwn",
                now_utc=d_morning,
                cluster_channels=self.acc1_channels,
                ignore_slot_schedule=True,
            )
        self.assertEqual(st_dup["recent_24h"], 1)
        self.assertTrue(st_dup["skip"])

    def test_random_slot_distribution_and_catchup(self):
        allowed = [0, 5, 8, 20]
        # Days 1-5 (k=1): all 4 pages get 1 distinct slot per day, and plans vary across days
        seen_plans_k1 = set()
        for day in range(15, 20):
            d_str = f"2027-01-{day:02d}"
            plan = opr.compute_daily_random_slots(d_str, self.acc1_channels, allowed, 1, group_key="acc1")
            assigned_slots = [plan[ck][0] for ck in sorted(self.acc1_channels)]
            self.assertEqual(sorted(assigned_slots), [0, 1, 2, 3])
            seen_plans_k1.add(tuple(assigned_slots))
        self.assertGreater(len(seen_plans_k1), 1)

        # Days 6-10 (k=2): each page gets 2 distinct slots, every slot has 2 pages, plans vary across days
        seen_plans_k2 = set()
        for day in range(20, 25):
            d_str = f"2027-01-{day:02d}"
            plan = opr.compute_daily_random_slots(d_str, self.acc1_channels, allowed, 2, group_key="acc1")
            slot_counts = {0: 0, 1: 0, 2: 0, 3: 0}
            for ck in self.acc1_channels:
                self.assertEqual(len(plan[ck]), 2)
                self.assertEqual(len(set(plan[ck])), 2)
                for s in plan[ck]:
                    slot_counts[s] += 1
            self.assertEqual(slot_counts, {0: 2, 1: 2, 2: 2, 3: 2})
            seen_plans_k2.add(tuple((ck, tuple(plan[ck])) for ck in sorted(self.acc1_channels)))
        self.assertGreater(len(seen_plans_k2), 1)

        # Catch-up at final slot (20:17 VN -> slot_idx=3) when posted_today == 0
        dt_final = datetime(2027, 1, 15, 20, 17, tzinfo=VN_TZ).astimezone(timezone.utc)
        ok, info = opr.should_run_in_current_slot(
            "mwn", "2027-01-15", dt_final, self.acc1_channels, allowed, max_daily_posts=1, posted_today=0
        )
        self.assertTrue(ok)
        self.assertIn(info["reason"], ("assigned_slot", "catchup_slot"))

    def test_comment2_and_web_health_acc1_reopen(self):
        # Comment #2 must NOT be blocked on acc1 during reopen stages (d1, d6, d11)
        for day_vn in ("2027-01-15", "2027-01-20", "2027-01-25"):
            now_utc = datetime.strptime(day_vn, "%Y-%m-%d").replace(hour=12, tzinfo=VN_TZ).astimezone(timezone.utc)
            for ck in self.acc1_channels:
                self.assertFalse(
                    fc2.is_channel_in_nolink_warmup(ck, {"channel": ck, "has_link": True}, self.channels, now_utc),
                    f"{ck} blocked on {day_vn}",
                )

        # Day-3 acc2 channel still blocked by warmup_d1_7
        now_acc2_d3 = datetime(2026, 12, 14, 12, 0, tzinfo=VN_TZ).astimezone(timezone.utc)
        self.assertTrue(fc2.is_channel_in_nolink_warmup("am", {"channel": "am"}, self.channels, now_acc2_d3))

        # update_web_health respects paused_until in VN date
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            now_jan15_vn = datetime(2027, 1, 15, 1, 0, tzinfo=VN_TZ).astimezone(timezone.utc)
            iso_now = now_jan15_vn.isoformat()
            for fname, payload in [
                ("web_health.json", {"updated_at": iso_now, "health": {"status_code": 200, "seo_score": 100}}),
                ("ga4_metrics.json", {"updated_at": iso_now, "status": "ok"}),
                ("metrics_history.json", {"updated_at": iso_now}),
                ("youtube_metrics.json", {"updated_at": iso_now}),
                ("winning_strategy.json", {"updated_at": iso_now}),
                ("bsky_posted.json", [{"posted_at": iso_now}]),
                ("tg_posted.json", [{"posted_at": iso_now}]),
                ("followup_c2_log.json", {"posted": [{"posted_c2_at": iso_now}]}),
                ("posted_reels_acc2.json", [{"posted_at": iso_now}]),
                ("posted_reels_acc3.json", [{"posted_at": iso_now}]),
                ("folded_world_episodes.json", [{"published_at": iso_now}]),
                ("ig_posted.json", [{"posted_at": iso_now}]),
                ("ops_rules.json", self.rules),
            ]:
                (data_dir / fname).write_text(json.dumps(payload), encoding="utf-8")
            with patch.object(uwh, "fetch_telegram_member_count", return_value=10):
                summary = uwh.build_ops_summary(data_dir, now_utc=now_jan15_vn)
        self.assertNotIn("acc1", summary.get("paused_groups", []))


if __name__ == "__main__":
    unittest.main()
