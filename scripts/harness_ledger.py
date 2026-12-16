#!/usr/bin/env python3
"""Standalone Harness2 Ledger & 80/20 Experiment CLI helper for MWN.

Read-only by default (--status / --check) and safe against live GitHub Actions or
publishing crons. Supports --log-result to record experiment evaluations.
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_LESSONS_PATH = REPO_ROOT / "data" / "harness_lessons.json"
DEFAULT_EXPERIMENTS_PATH = REPO_ROOT / "data" / "harness_experiments.json"
DEFAULT_EVAL_LOG_PATH = REPO_ROOT / "data" / "harness_eval_log.jsonl"
DEFAULT_OPS_RULES_PATH = REPO_ROOT / "data" / "ops_rules.json"

REQUIRED_LESSON_FIELDS = ("id", "rule", "root_cause", "enforced_in", "added_at", "active")
ALLOWED_SURFACES = ("web_seo", "fb_reels", "youtube")
ALLOWED_STATUSES = {"probing", "promoted", "reverted"}


def _ensure_utf8_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        if stream is not None and hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


def load_json(path: Path) -> dict[str, Any]:
    if not path.is_file():
        raise FileNotFoundError(f"Missing required ledger file: {path}")
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"Expected JSON object in {path}")
    return data


def validate_schemas(
    lessons_data: dict[str, Any],
    experiments_data: dict[str, Any],
) -> list[str]:
    errors: list[str] = []

    lessons = lessons_data.get("lessons")
    if not isinstance(lessons, list) or not lessons:
        errors.append("data/harness_lessons.json: 'lessons' must be a non-empty list")
    else:
        seen_ids: set[str] = set()
        for idx, item in enumerate(lessons):
            if not isinstance(item, dict):
                errors.append(f"lesson[{idx}] must be an object")
                continue
            for field in REQUIRED_LESSON_FIELDS:
                if field not in item:
                    errors.append(f"lesson[{idx}] missing field '{field}'")
            lid = str(item.get("id") or "").strip()
            if not lid:
                errors.append(f"lesson[{idx}] has empty id")
            elif lid in seen_ids:
                errors.append(f"duplicate lesson id '{lid}'")
            seen_ids.add(lid)
            if not isinstance(item.get("enforced_in"), list) or not item.get("enforced_in"):
                errors.append(f"lesson '{lid}' must have non-empty enforced_in list")

    surfaces = experiments_data.get("surfaces")
    if not isinstance(surfaces, dict):
        errors.append("data/harness_experiments.json: 'surfaces' must be an object")
    else:
        for surface in ALLOWED_SURFACES:
            slot = surfaces.get(surface)
            if not isinstance(slot, dict) or "active_experiment" not in slot:
                errors.append(f"surface '{surface}' missing 'active_experiment'")
                continue
            exp = slot.get("active_experiment")
            if exp is None:
                continue
            if not isinstance(exp, dict):
                errors.append(f"surface '{surface}' active_experiment must be object or null")
                continue
            for req in (
                "id",
                "surface",
                "component",
                "hypothesis",
                "change_spec",
                "started_at",
                "eval_window_hours",
                "target_kpi",
                "baseline_snapshot",
                "promote_criteria",
                "revert_criteria",
                "status",
            ):
                if req not in exp:
                    errors.append(f"surface '{surface}' experiment missing '{req}'")
            if exp.get("surface") != surface:
                errors.append(f"experiment '{exp.get('id')}' surface mismatch: {exp.get('surface')} != {surface}")
            if exp.get("status") not in ALLOWED_STATUSES:
                errors.append(f"experiment '{exp.get('id')}' invalid status: {exp.get('status')}")
            hours = exp.get("eval_window_hours")
            if not isinstance(hours, (int, float)) or not (24 <= hours <= 336):
                errors.append(f"experiment '{exp.get('id')}' invalid eval_window_hours: {hours}")

    if not isinstance(experiments_data.get("history"), list):
        errors.append("data/harness_experiments.json: 'history' must be a list")

    return errors


def check_live_invariants(lessons_data: dict[str, Any]) -> list[str]:
    """Run non-destructive code & config guardrail verification checks."""
    warnings_or_errors: list[str] = []
    active_ids = {
        str(item.get("id"))
        for item in lessons_data.get("lessons", [])
        if isinstance(item, dict) and item.get("active")
    }

    if "gsc_datastate_all" in active_ids or "gsc_rowlimit_100" in active_ids:
        fetch_gsc = REPO_ROOT / "scripts" / "fetch_gsc.py"
        if fetch_gsc.is_file():
            txt = fetch_gsc.read_text(encoding="utf-8", errors="replace")
            if "gsc_datastate_all" in active_ids and '"dataState"' not in txt and "'dataState'" not in txt:
                warnings_or_errors.append("gsc_datastate_all: scripts/fetch_gsc.py missing dataState")
            if "gsc_rowlimit_100" in active_ids and "GSC_ROW_LIMIT = 100" not in txt:
                warnings_or_errors.append("gsc_rowlimit_100: scripts/fetch_gsc.py missing GSC_ROW_LIMIT = 100")

    if DEFAULT_OPS_RULES_PATH.is_file():
        ops = load_json(DEFAULT_OPS_RULES_PATH)
        if "no_external_url_in_fb_caption" in active_ids:
            if ops.get("brand_hygiene", {}).get("allow_urls_in_reel_caption") is not False:
                warnings_or_errors.append(
                    "no_external_url_in_fb_caption: ops_rules.json allow_urls_in_reel_caption is not false"
                )
        if "fb_reach_protection_threshold" in active_ids:
            rp = ops.get("facebook_reels_policy", {}).get("reach_protection", {})
            if rp.get("low_reach_threshold_7d") != 50 or rp.get("consecutive_low_days_trigger") != 3:
                warnings_or_errors.append(
                    "fb_reach_protection_threshold: unexpected threshold in ops_rules.json"
                )
        if "two_internal_links_per_article" in active_ids:
            if int(ops.get("seo_rules", {}).get("internal_links_per_article") or 0) < 2:
                warnings_or_errors.append(
                    "two_internal_links_per_article: ops_rules.json internal_links_per_article < 2"
                )

        channels_path = REPO_ROOT / "channels.json"
        if channels_path.is_file():
            ch_data = load_json(channels_path)
            ch_groups: dict[str, set[str]] = {}
            for ch_key, ch_cfg in ch_data.items():
                if isinstance(ch_cfg, dict) and ch_cfg.get("account_group"):
                    ch_groups.setdefault(str(ch_cfg["account_group"]), set()).add(ch_key)
            for grp, gcfg in (ops.get("clusters") or {}).items():
                if isinstance(gcfg, dict) and "channels" in gcfg:
                    expected = {str(c) for c in (gcfg.get("channels") or [])}
                    actual = ch_groups.get(grp, set())
                    if expected != actual:
                        warnings_or_errors.append(
                            f"channel_matrix_mismatch:{grp}: ops_rules={sorted(expected)} != channels.json={sorted(actual)}"
                        )

        if "instagram_independent_from_acc1_health" in active_ids or "ig_mwnwire_independent_from_acc1_meta" in active_ids:
            if (ops.get("clusters") or {}).get("instagram", {}).get("independent_from_acc1_meta") is not True:
                warnings_or_errors.append(
                    "instagram_independent_from_acc1_health: ops_rules.json clusters.instagram.independent_from_acc1_meta is not true"
                )
            uwh = REPO_ROOT / "scripts" / "update_web_health.py"
            if uwh.is_file():
                uwh_txt = uwh.read_text(encoding="utf-8", errors="replace")
                if 'key == "instagram" and "acc1" in paused_groups' in uwh_txt:
                    warnings_or_errors.append(
                        "instagram_independent_from_acc1_health: update_web_health.py still masks instagram with acc1 pause"
                    )

    if "ast_nameerror_and_fail_loud_guard" in active_ids:
        if not (REPO_ROOT / "scripts" / "check_undefined_names.py").is_file():
            warnings_or_errors.append("ast_nameerror_and_fail_loud_guard: missing scripts/check_undefined_names.py")
        if not (REPO_ROOT / ".github" / "workflows" / "ci-guard.yml").is_file():
            warnings_or_errors.append("ast_nameerror_and_fail_loud_guard: missing .github/workflows/ci-guard.yml")

    return warnings_or_errors


def print_status(lessons_data: dict[str, Any], experiments_data: dict[str, Any]) -> None:
    lessons = [l for l in lessons_data.get("lessons", []) if isinstance(l, dict)]
    active_lessons = [l for l in lessons if l.get("active")]
    print(f"=== MWN Harness2 Lesson Ledger ({len(active_lessons)}/{len(lessons)} active) ===")
    for lesson in active_lessons:
        surf = lesson.get("surface", "general")
        print(f"  - [{surf}] {lesson['id']}: {lesson['rule']}")

    print("\n=== Propose -> Probe -> Compose Experiments (max 1 active per surface) ===")
    surfaces = experiments_data.get("surfaces", {})
    for surface in ALLOWED_SURFACES:
        exp = (surfaces.get(surface) or {}).get("active_experiment")
        if not exp:
            print(f"  - [{surface}] <idle>")
            continue
        print(
            f"  - [{surface}] {exp['id']} | status={exp['status']} | "
            f"window={exp['eval_window_hours']}h | kpi={exp['target_kpi']}"
        )
        print(f"      hypothesis: {exp['hypothesis']}")

    history = experiments_data.get("history") or []
    print(f"\nCompleted experiment history entries: {len(history)}")


def log_experiment_result(
    experiments_path: Path,
    *,
    surface: str,
    experiment_id: str,
    outcome: str,
    kpi_summary: str,
    notes: str = "",
) -> dict[str, Any]:
    data = load_json(experiments_path)
    slot = (data.get("surfaces") or {}).get(surface)
    if not isinstance(slot, dict):
        raise ValueError(f"Unknown surface: {surface}")
    active = slot.get("active_experiment")
    if not isinstance(active, dict) or active.get("id") != experiment_id:
        raise ValueError(f"Active experiment on '{surface}' is not '{experiment_id}'")

    now_iso = datetime.now(timezone.utc).isoformat()
    record = {
        "logged_at": now_iso,
        "surface": surface,
        "experiment_id": experiment_id,
        "outcome": outcome,
        "kpi_summary": kpi_summary,
        "notes": notes,
    }
    DEFAULT_EVAL_LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    with DEFAULT_EVAL_LOG_PATH.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False) + "\n")

    active["last_eval_at"] = now_iso
    active["last_kpi_summary"] = kpi_summary
    if outcome in ("promoted", "reverted"):
        finished = dict(active)
        finished["status"] = outcome
        finished["completed_at"] = now_iso
        finished["notes"] = notes
        data.setdefault("history", []).append(finished)
        slot["active_experiment"] = None
    else:
        active["status"] = outcome

    data["updated_at"] = now_iso
    experiments_path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return record


def main() -> int:
    _ensure_utf8_stdio()
    parser = argparse.ArgumentParser(description="MWN Harness2 Lesson Ledger & 80/20 Experiment CLI")
    parser.add_argument("--status", action="store_true", help="Validate schemas and print active guardrails & experiments.")
    parser.add_argument("--check", action="store_true", help="Validate schemas and verify code/config invariants.")
    parser.add_argument("--log-result", action="store_true", help="Record an evaluation result for an active experiment.")
    parser.add_argument("--surface", choices=ALLOWED_SURFACES, help="Target experiment surface for --log-result.")
    parser.add_argument("--experiment-id", help="Experiment ID for --log-result.")
    parser.add_argument("--outcome", choices=sorted(ALLOWED_STATUSES), default="probing", help="Outcome status.")
    parser.add_argument("--kpi-summary", default="", help="Observed KPI measurement summary.")
    parser.add_argument("--notes", default="", help="Optional evaluation notes.")
    args = parser.parse_args()

    if not (args.status or args.check or args.log_result):
        args.status = True

    lessons_data = load_json(DEFAULT_LESSONS_PATH)
    experiments_data = load_json(DEFAULT_EXPERIMENTS_PATH)

    schema_errors = validate_schemas(lessons_data, experiments_data)
    if schema_errors:
        print("[FAIL] Schema validation errors:", file=sys.stderr)
        for err in schema_errors:
            print(f"  - {err}", file=sys.stderr)
        return 1

    if args.status:
        print_status(lessons_data, experiments_data)

    if args.check:
        invariant_errors = check_live_invariants(lessons_data)
        if invariant_errors:
            print("[FAIL] Invariant check errors:", file=sys.stderr)
            for err in invariant_errors:
                print(f"  - {err}", file=sys.stderr)
            return 1
        print("[OK] Schema and live invariant checks passed.")

    if args.log_result:
        if not args.surface or not args.experiment_id or not args.kpi_summary:
            print(
                "[FAIL] --log-result requires --surface, --experiment-id, and --kpi-summary",
                file=sys.stderr,
            )
            return 2
        rec = log_experiment_result(
            DEFAULT_EXPERIMENTS_PATH,
            surface=args.surface,
            experiment_id=args.experiment_id,
            outcome=args.outcome,
            kpi_summary=args.kpi_summary,
            notes=args.notes,
        )
        print(f"[OK] Logged experiment result: {json.dumps(rec, ensure_ascii=False)}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
