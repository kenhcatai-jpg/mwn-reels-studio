import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import fetch_gsc as fg


class _FakeResponse:
    def __init__(self, status_code: int, payload: dict):
        self.status_code = status_code
        self._payload = payload
        self.text = json.dumps(payload)

    def json(self) -> dict:
        return self._payload


class _FakeCreds:
    def __init__(self):
        self.token = "fake-token"

    def refresh(self, _req) -> None:
        return None


class TestFetchGsc(unittest.TestCase):
    def test_constants_and_datastate_invariant(self):
        self.assertEqual(fg.GSC_ROW_LIMIT, 100)
        self.assertEqual(fg.GSC_PAIRED_ROW_LIMIT, 5000)
        self.assertEqual(fg.GSC_PAIRED_EXPORT_LIMIT, 1500)
        self.assertEqual(fg.GSC_PAGES_EXPORT_LIMIT, 1000)

        captured = []

        def fake_post(url, headers=None, json=None, timeout=None):
            captured.append({"url": url, "json": json})
            return _FakeResponse(200, {"rows": []})

        req_mod = SimpleNamespace(post=fake_post)
        status, _ = fg._query_gsc(req_mod, "tok", "2026-01-01", "2026-01-28", ["query"], fg.GSC_ROW_LIMIT)
        self.assertEqual(status, 200)
        self.assertEqual(captured[0]["json"]["dataState"], "all")
        self.assertEqual(captured[0]["json"]["rowLimit"], 100)

    def test_missing_credentials_graceful_fallback(self):
        with patch.dict(os.environ, {"GA4_SERVICE_ACCOUNT_JSON": ""}, clear=False):
            metrics, striking = fg.collect_gsc_bundle("")
        self.assertEqual(metrics["status"], "not_configured")
        self.assertFalse(metrics["has_data"])
        self.assertEqual(set(metrics["windows"].keys()), {"7d", "28d"})

        self.assertEqual(striking["status"], "not_configured")
        self.assertFalse(striking["has_data"])
        self.assertEqual(striking["row_limit"], 5000)
        self.assertEqual(striking["export_pair_limit"], 1500)
        self.assertEqual(set(striking["windows"].keys()), {"28d", "90d"})
        self.assertEqual(striking["windows"]["28d"]["pairs"], [])
        self.assertEqual(striking["windows"]["90d"]["pages"], [])

    def test_collect_gsc_bundle_paired_queries_and_sorting(self):
        calls = []

        def fake_post(url, headers=None, json=None, timeout=None):
            dims = json.get("dimensions") or []
            row_limit = json.get("rowLimit")
            calls.append((tuple(dims), row_limit, json.get("startDate"), json.get("endDate"), json.get("dataState")))
            if not dims:
                return _FakeResponse(200, {"rows": [{"clicks": 10, "impressions": 200, "ctr": 0.05, "position": 11.2}]})
            if dims == ["query"]:
                return _FakeResponse(
                    200,
                    {"rows": [{"keys": ["texas freeze"], "clicks": 3, "impressions": 50, "ctr": 0.06, "position": 12.4}]},
                )
            if dims == ["page"]:
                if row_limit == fg.GSC_ROW_LIMIT:
                    return _FakeResponse(
                        200,
                        {"rows": [{"keys": ["https://mwnwire.live/readiness.html"], "clicks": 2, "impressions": 40, "ctr": 0.05, "position": 9.1}]},
                    )
                return _FakeResponse(
                    200,
                    {
                        "rows": [
                            {"keys": ["https://mwnwire.live/a.html"], "clicks": 5, "impressions": 100, "ctr": 0.05, "position": 8.0},
                            {"keys": ["https://mwnwire.live/b.html"], "clicks": 2, "impressions": 300, "ctr": 0.0067, "position": 14.5},
                            {"keys": ["https://mwnwire.live/c.html"], "clicks": 9, "impressions": 100, "ctr": 0.09, "position": 7.0},
                        ]
                    },
                )
            if dims == ["query", "page"]:
                return _FakeResponse(
                    200,
                    {
                        "rows": [
                            {
                                "keys": ["low imp high click", "https://mwnwire.live/guides/winter.html"],
                                "clicks": 10,
                                "impressions": 50,
                                "ctr": 0.2,
                                "position": 5.2,
                            },
                            {
                                "keys": ["tie imp low click", "https://mwnwire.live/guides/water.html"],
                                "clicks": 1,
                                "impressions": 200,
                                "ctr": 0.005,
                                "position": 13.4,
                            },
                            {
                                "keys": ["tie imp high click", "https://mwnwire.live/guides/water.html"],
                                "clicks": 4,
                                "impressions": 200,
                                "ctr": 0.02,
                                "position": 11.0,
                            },
                        ]
                    },
                )
            return _FakeResponse(200, {"rows": []})

        fake_requests = SimpleNamespace(post=fake_post)
        fake_sa_mod = SimpleNamespace(
            Credentials=SimpleNamespace(from_service_account_info=lambda info, scopes=None: _FakeCreds())
        )
        fake_sa_json = json.dumps({"client_email": "gsc@example.iam.gserviceaccount.com", "project_id": "proj-1"})

        with patch.dict(
            sys.modules,
            {
                "requests": fake_requests,
                "google.oauth2": SimpleNamespace(service_account=fake_sa_mod),
                "google.oauth2.service_account": fake_sa_mod,
                "google.auth.transport.requests": SimpleNamespace(Request=lambda: None),
            },
        ):
            metrics, striking = fg.collect_gsc_bundle(fake_sa_json)

        self.assertEqual(metrics["status"], "ok")
        self.assertTrue(metrics["has_data"])
        self.assertEqual(set(metrics["windows"].keys()), {"7d", "28d"})

        self.assertEqual(striking["status"], "ok")
        self.assertTrue(striking["has_data"])
        self.assertEqual(set(striking["windows"].keys()), {"28d", "90d"})

        # Verify paired & page calls used rowLimit=5000 and dataState=all
        paired_calls = [c for c in calls if c[0] == ("query", "page")]
        self.assertEqual(len(paired_calls), 2)
        for c in paired_calls:
            self.assertEqual(c[1], 5000)
            self.assertEqual(c[4], "all")

        page_5000_calls = [c for c in calls if c[0] == ("page",) and c[1] == 5000]
        self.assertEqual(len(page_5000_calls), 2)

        # Verify sorting: impressions DESC, clicks DESC
        pairs_28 = striking["windows"]["28d"]["pairs"]
        self.assertEqual(striking["windows"]["28d"]["total_raw_pairs"], 3)
        self.assertEqual(
            [p["query"] for p in pairs_28],
            ["tie imp high click", "tie imp low click", "low imp high click"],
        )
        self.assertEqual(pairs_28[0]["path"], "/guides/water.html")

        pages_90 = striking["windows"]["90d"]["pages"]
        self.assertEqual(striking["windows"]["90d"]["total_raw_pages"], 3)
        self.assertEqual(
            [p["path"] for p in pages_90],
            ["/b.html", "/c.html", "/a.html"],
        )

    def test_main_writes_both_outputs(self):
        with tempfile.TemporaryDirectory() as tmp:
            out_m = Path(tmp) / "gsc_metrics.json"
            out_s = Path(tmp) / "gsc_striking_distance.json"
            with patch.dict(os.environ, {"GA4_SERVICE_ACCOUNT_JSON": ""}, clear=False):
                with patch.object(
                    sys,
                    "argv",
                    ["fetch_gsc.py", "--output", str(out_m), "--striking-output", str(out_s)],
                ):
                    rc = fg.main()
            self.assertEqual(rc, 0)
            self.assertTrue(out_m.is_file())
            self.assertTrue(out_s.is_file())
            m_data = json.loads(out_m.read_text(encoding="utf-8"))
            s_data = json.loads(out_s.read_text(encoding="utf-8"))
            self.assertEqual(set(m_data["windows"].keys()), {"7d", "28d"})
            self.assertEqual(set(s_data["windows"].keys()), {"28d", "90d"})


if __name__ == "__main__":
    unittest.main()
