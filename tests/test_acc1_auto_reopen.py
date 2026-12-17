import json
import subprocess
import sys
import tempfile
import types
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

# Stub optional third-party modules when running on bare Python CI (ci-guard.yml)
if "requests" not in sys.modules:
    try:
        import requests  # noqa: F401
    except ImportError:
        _req_stub = types.ModuleType("requests")
        _req_stub.Session = type("Session", (), {})
        _req_stub.Response = type("Response", (), {})
        _req_stub.RequestException = Exception
        _req_stub.get = lambda *a, **kw: None
        _req_stub.post = lambda *a, **kw: None
        sys.modules["requests"] = _req_stub

if "PIL" not in sys.modules:
    try:
        from PIL import Image  # noqa: F401
    except ImportError:
        _pil_pkg = types.ModuleType("PIL")
        _pil_pkg.__path__ = []
        for _sub in ("Image", "ImageDraw", "ImageFilter", "ImageFont"):
            _m = types.ModuleType(f"PIL.{_sub}")
            setattr(_m, _sub, object)
            if _sub == "ImageFont":
                _m.FreeTypeFont = object
            setattr(_pil_pkg, _sub, _m)
            sys.modules[f"PIL.{_sub}"] = _m
        sys.modules["PIL"] = _pil_pkg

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
        self.assertEqual(acc1["paused_until"], "2027-01-13")
        self.assertEqual(acc1["auto_reopen_date"], "2027-01-14")
        self.assertEqual(acc1["sd_photo_paused_until"], "2027-01-23")
        self.assertEqual(acc1["allowed_slots_vn"], [0, 5, 8, 20])
        for ck in self.acc1_channels:
            ch = self.channels[ck]
            self.assertEqual(ch["launch_date"], "2027-01-14", ck)
            self.assertEqual(ch["ramp_timezone"], "Asia/Ho_Chi_Minh", ck)
            self.assertEqual(float(ch["link_comment_prob"]), 1.0, ck)
            self.assertEqual(len(ch["ramp_schedule"]), 3, ck)

    def test_pause_boundary_in_vn_timezone_and_comments_open_jan14(self):
        # 2027-01-13 23:59 VN = 2027-01-13T16:59Z -> paused
        dt_before = datetime(2027, 1, 13, 16, 59, tzinfo=timezone.utc)
        today_before = dt_before.astimezone(VN_TZ).strftime("%Y-%m-%d")
        self.assertEqual(today_before, "2027-01-13")
        self.assertIn("acc1", opr.get_paused_account_groups(rules=self.rules, today_iso=today_before))

        # 2027-01-14 00:17 VN = 2027-01-13T17:17Z (still Jan 13 UTC, already Jan 14 VN) -> active & comments active
        dt_after = datetime(2027, 1, 13, 17, 17, tzinfo=timezone.utc)
        today_after = dt_after.astimezone(VN_TZ).strftime("%Y-%m-%d")
        self.assertEqual(today_after, "2027-01-14")
        self.assertNotIn("acc1", opr.get_paused_account_groups(rules=self.rules, today_iso=today_after))
        self.assertNotIn("acc1", opr.get_comment_paused_account_groups(rules=self.rules, today_iso=today_after))

    def test_sd_photo_gate_boundary(self):
        self.assertTrue(opr.is_sd_photo_paused(rules=self.rules, today_iso="2027-01-13"))
        self.assertTrue(opr.is_sd_photo_paused(rules=self.rules, today_iso="2027-01-14"))
        self.assertTrue(opr.is_sd_photo_paused(rules=self.rules, today_iso="2027-01-23"))
        self.assertFalse(opr.is_sd_photo_paused(rules=self.rules, today_iso="2027-01-24"))

    def test_gate_cli_outputs_github_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            out_file = Path(tmp) / "gh_out.txt"
            for gate, dt_str, expected in [
                ("acc1", "2027-01-13", "should_run=false"),
                ("acc1", "2027-01-14", "should_run=true"),
                ("sd_photo", "2027-01-23", "should_run=false"),
                ("sd_photo", "2027-01-24", "should_run=true"),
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
        # Day 1..5: 2027-01-14 .. 2027-01-18 VN -> max_daily=1, link_comment_prob=1.0
        for day_vn in ("2027-01-14", "2027-01-18"):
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

        # Day 6..10: 2027-01-19 .. 2027-01-23 VN -> max_daily=2, link_comment_prob=1.0
        for day_vn in ("2027-01-19", "2027-01-23"):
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

        # Day 11+: 2027-01-24 VN -> max_daily=4, link_comment_prob=1.0
        d11 = datetime(2027, 1, 24, 8, 17, tzinfo=VN_TZ).astimezone(timezone.utc)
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

        # Posting at 2027-01-14 00:17 VN (2027-01-13T17:17:00+00:00) counts toward 2027-01-14 VN at 08:17 VN
        posted = [{"channel": "mwn", "posted_at": "2027-01-13T17:17:00+00:00"}]
        d_morning = datetime(2027, 1, 14, 8, 17, tzinfo=VN_TZ).astimezone(timezone.utc)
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
        # Days 1-5 (2027-01-14..18, k=1): 4 distinct slots per day, no consecutive-day repeat
        prev_plan = None
        for day in range(14, 19):
            d_str = f"2027-01-{day:02d}"
            plan = opr.compute_daily_random_slots(d_str, self.acc1_channels, allowed, 1, group_key="acc1")
            assigned_slots = [plan[ck][0] for ck in sorted(self.acc1_channels)]
            self.assertEqual(sorted(assigned_slots), [0, 1, 2, 3])
            if prev_plan is not None:
                self.assertNotEqual(plan, prev_plan)
            prev_plan = plan

        # Days 6-10 (2027-01-19..23, k=2): 4 DISTINCT slot pairs per day, 2 pages/slot, no consecutive-day repeat
        prev_plan_k2 = None
        for day in range(19, 24):
            d_str = f"2027-01-{day:02d}"
            plan = opr.compute_daily_random_slots(d_str, self.acc1_channels, allowed, 2, group_key="acc1")
            slot_counts = {0: 0, 1: 0, 2: 0, 3: 0}
            pairs = set()
            for ck in self.acc1_channels:
                self.assertEqual(len(plan[ck]), 2)
                self.assertEqual(len(set(plan[ck])), 2)
                pairs.add(tuple(plan[ck]))
                for s in plan[ck]:
                    slot_counts[s] += 1
            self.assertEqual(len(pairs), 4, f"Duplicate pair on {d_str}: {plan}")
            self.assertEqual(slot_counts, {0: 2, 1: 2, 2: 2, 3: 2})
            if prev_plan_k2 is not None:
                self.assertNotEqual(plan, prev_plan_k2)
            prev_plan_k2 = plan

        # Catch-up at final slot (20:17 VN -> slot_idx=3) when posted_today == 0
        dt_final = datetime(2027, 1, 14, 20, 17, tzinfo=VN_TZ).astimezone(timezone.utc)
        ok, info = opr.should_run_in_current_slot(
            "mwn", "2027-01-14", dt_final, self.acc1_channels, allowed, max_daily_posts=1, posted_today=0
        )
        self.assertTrue(ok)
        self.assertIn(info["reason"], ("assigned_slot", "catchup_slot"))

    def test_comment2_and_web_health_acc1_reopen(self):
        # Comment #2 must NOT be blocked on acc1 during reopen stages (d1=Jan 14, d6=Jan 19, d11=Jan 24)
        for day_vn in ("2027-01-14", "2027-01-19", "2027-01-24"):
            now_utc = datetime.strptime(day_vn, "%Y-%m-%d").replace(hour=12, tzinfo=VN_TZ).astimezone(timezone.utc)
            for ck in self.acc1_channels:
                self.assertFalse(
                    fc2.is_channel_in_nolink_warmup(ck, {"channel": ck, "has_link": True}, self.channels, now_utc),
                    f"{ck} blocked on {day_vn}",
                )

        # Day-3 synthetic non-acc1 channel still blocked by warmup_d1_7
        now_d3 = datetime(2026, 12, 14, 12, 0, tzinfo=VN_TZ).astimezone(timezone.utc)
        synthetic_cfg = {
            **self.channels,
            "sample_warm": {
                "launch_date": "2026-12-12",
                "ramp_schedule": [
                    {"min_day": 1, "max_day": 7, "max_daily_posts": 2, "link_comment_prob": 0.15, "stage": "warmup_d1_7"}
                ],
            },
        }
        self.assertTrue(fc2.is_channel_in_nolink_warmup("sample_warm", {"channel": "sample_warm"}, synthetic_cfg, now_d3))

        # update_web_health respects paused_until in VN date
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            now_jan14_vn = datetime(2027, 1, 14, 1, 0, tzinfo=VN_TZ).astimezone(timezone.utc)
            iso_now = now_jan14_vn.isoformat()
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
                summary = uwh.build_ops_summary(data_dir, now_utc=now_jan14_vn)
        self.assertNotIn("acc1", summary.get("paused_groups", []))


if __name__ == "__main__":
    unittest.main()
