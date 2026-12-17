import json
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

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
        self._write_json(data_dir / "posted_reels_acc2.json", [{"channel": "mwnd", "posted_at": iso_now}])
        self._write_json(data_dir / "folded_world_episodes.json", [{"published_at": iso_now}])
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
                        "acc2": {"status": "active", "channels": ["mwnd", "fw"]},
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

    def test_ops_summary_flags_stale_mwn_dispatch_and_folded_world(self):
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
                        "acc2": {"status": "active", "channels": ["mwnd", "fw"]},
                        "acc3": {"status": "retired", "channels": []},
                        "instagram": {"status": "active"},
                    }
                },
            )
            self._write_json(data_dir / "posted_reels_acc2.json", [{"channel": "mwnd", "posted_at": stale_50h}])
            self._write_json(data_dir / "folded_world_episodes.json", [{"published_at": stale_50h}])
            with patch.object(uwh, "fetch_telegram_member_count", return_value=None):
                summary = uwh.build_ops_summary(data_dir, now_utc=now_utc)
        by_key = {p["key"]: p for p in summary["pipelines"]}
        self.assertNotIn("fb_reels_acc2", by_key)
        self.assertNotIn("fb_reels_acc3", by_key)
        self.assertEqual(by_key["mwn_dispatch"]["status"], "stale")
        self.assertEqual(by_key["folded_world"]["status"], "stale")
        self.assertEqual(summary["overall_status"], "stale")

    def test_ops_summary_healthy_flagships_mwnd_and_folded_world(self):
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
                        "acc2": {"status": "active", "channels": ["mwnd", "fw"]},
                        "acc3": {"status": "retired", "channels": []},
                        "instagram": {"status": "active"},
                    }
                },
            )
            self._write_json(
                data_dir / "posted_reels_acc2.json",
                [
                    {"channel": "mwnd", "posted_at": recent_2h},
                    {"channel": "am", "posted_at": recent_2h},
                ],
            )
            self._write_json(data_dir / "folded_world_episodes.json", [{"published_at": recent_2h}])
            with patch.object(uwh, "fetch_telegram_member_count", return_value=12):
                summary = uwh.build_ops_summary(data_dir, now_utc=now_utc)
        by_key = {p["key"]: p for p in summary["pipelines"]}
        self.assertEqual(by_key["mwn_dispatch"]["status"], "ok")
        self.assertEqual(by_key["folded_world"]["status"], "ok")
        self.assertEqual(summary["social_counts"]["mwnd_24h"], 1)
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

        retired = {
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
            self.assertNotIn(f"fb_{ck}", fgm.TRACKED_UTM_CHANNELS)

        self.assertEqual((ops_rules.get("clusters") or {}).get("acc2", {}).get("channels"), ["mwnd", "fw"])
        self.assertEqual((ops_rules.get("clusters") or {}).get("acc3", {}).get("channels"), [])
        self.assertEqual((ops_rules.get("clusters") or {}).get("acc3", {}).get("status"), "retired")

        for page in metrics_hist.get("pages", []):
            self.assertIn(page.get("channel"), {"mwnd", "fw"})
            self.assertNotIn(page.get("channel"), retired)
            self.assertNotIn(str(page.get("page_id")), set(retired.values()))

        pipe_keys = {p.get("key") for p in ops_summary.get("pipelines", [])}
        self.assertNotIn("fb_reels_acc2", pipe_keys)
        self.assertNotIn("fb_reels_acc3", pipe_keys)
        self.assertIn("mwn_dispatch", pipe_keys)
        self.assertIn("folded_world", pipe_keys)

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


if __name__ == "__main__":
    unittest.main()
