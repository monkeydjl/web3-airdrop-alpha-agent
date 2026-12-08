#!/usr/bin/env python3
"""Read-only CLI for same-batch Today's Actions reconciliation and two-batch comparison.

Examples:
    # 1. Read-only SQLite baseline check
    python scripts/reconcile_action_queue.py --db backend/data/airdrop.db --window-days 7 --observation-days 7

    # 2. Sanitized real-batch files (bundle or separate JSON/JSONL/CSV files)
    python scripts/reconcile_action_queue.py --bundle baseline.json --format markdown
    python scripts/reconcile_action_queue.py --recommendations recs.json --interactions inters.json \\
        --settlements roi.json --window-start 2026-11-01 --window-end 2026-11-08 --observation-cutoff 2026-11-15

    # 3. Same-methodology two-batch comparison
    python scripts/reconcile_action_queue.py --compare --before-bundle baseline.json --after-bundle retest.json \\
        --target-breakpoint entry_expired --format markdown
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
BACKEND_DIR = REPO_ROOT / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.services.action_reconciliation import (
    ReconciliationConfig,
    ReconciliationInputError,
    ReconciliationReport,
    compare_batches,
    load_sanitized_batch_from_files,
    reconcile_batch,
    reconcile_from_sqlite_ro,
    render_comparison_markdown,
    render_markdown_report,
)


def _parse_iso_utc(raw: str, *, field_name: str) -> datetime:
    text = raw.strip()
    try:
        if len(text) == 10:
            return datetime.fromisoformat(text).replace(tzinfo=UTC)
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)
    except ValueError as exc:
        raise ReconciliationInputError([f"{field_name}（时间格式无效：{raw}，需 ISO-8601 或 YYYY-MM-DD）"]) from exc


def _build_config(
    *,
    window_start_raw: str | None,
    window_end_raw: str | None,
    observation_cutoff_raw: str | None,
    window_days: int,
    observation_days: int,
    dedup_scope: str,
    min_samples: int,
    min_concentration: float,
    min_lead: int,
    composition_shift_threshold: float,
    source_shift_threshold: float,
    volume_drop_ratio: float,
    require_explicit_window: bool = False,
) -> ReconciliationConfig:
    now_utc = datetime.now(UTC)
    if require_explicit_window:
        missing: list[str] = []
        if not window_start_raw:
            missing.append("window_start（观察窗开始时间）")
        if not window_end_raw:
            missing.append("window_end（观察窗结束时间）")
        if missing:
            raise ReconciliationInputError(missing)
    window_end = _parse_iso_utc(window_end_raw, field_name="window_end") if window_end_raw else now_utc
    window_start = (
        _parse_iso_utc(window_start_raw, field_name="window_start")
        if window_start_raw
        else (window_end - timedelta(days=window_days))
    )
    obs_cutoff = (
        _parse_iso_utc(observation_cutoff_raw, field_name="observation_cutoff") if observation_cutoff_raw else now_utc
    )
    return ReconciliationConfig(
        window_start=window_start,
        window_end=window_end,
        observation_cutoff=obs_cutoff,
        observation_days=observation_days,
        dedup_scope="day" if dedup_scope == "day" else "window",
        min_comparable_samples=min_samples,
        min_concentration_ratio=min_concentration,
        min_lead_count=min_lead,
        composition_shift_threshold=composition_shift_threshold,
        source_shift_threshold=source_shift_threshold,
        valid_volume_drop_ratio=volume_drop_ratio,
    )


def _run_from_bundle(
    bundle_path: str,
    *,
    args: argparse.Namespace,
    cutoff_override: str | None = None,
    start_override: str | None = None,
    end_override: str | None = None,
) -> ReconciliationReport:
    loaded = load_sanitized_batch_from_files(bundle_path=bundle_path)
    meta: dict[str, Any] = loaded["meta"]
    cfg = _build_config(
        window_start_raw=start_override or meta.get("window_start"),
        window_end_raw=end_override or meta.get("window_end"),
        observation_cutoff_raw=cutoff_override or meta.get("observation_cutoff"),
        window_days=args.window_days,
        observation_days=int(meta.get("observation_days") or args.observation_days),
        dedup_scope=str(meta.get("dedup_scope") or args.dedup_scope),
        min_samples=args.min_samples,
        min_concentration=args.min_concentration,
        min_lead=args.min_lead,
        composition_shift_threshold=args.composition_shift_threshold,
        source_shift_threshold=args.source_shift_threshold,
        volume_drop_ratio=args.volume_drop_ratio,
        require_explicit_window=True,
    )
    report = reconcile_batch(
        recommendations=loaded["recommendations"],
        interactions=loaded["interactions"],
        skips=loaded["skips"],
        feedback_rows=loaded["feedback_rows"],
        roi_outcomes=loaded["roi_outcomes"],
        projects_by_id=loaded["projects_by_id"],
        config=cfg,
    )
    report.diagnostics["input_mode"] = "sanitized_bundle"
    return report


def _emit_error(exc: ReconciliationInputError | ValueError, fmt: str) -> int:
    if isinstance(exc, ReconciliationInputError):
        payload = exc.to_dict()
    else:
        payload = {"code": "INVALID_RECONCILIATION_CONFIG", "message": str(exc), "missing_inputs": []}
    if fmt == "json":
        print(json.dumps({"ok": False, "error": payload}, ensure_ascii=False, indent=2), file=sys.stderr)
    else:
        print(f"读取或参数核验失败：{payload['message']}", file=sys.stderr)
        if payload["missing_inputs"]:
            print("缺失/异常输入项：", file=sys.stderr)
            for item in payload["missing_inputs"]:
                print(f"  - {item}", file=sys.stderr)
    return 2


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Read-only same-batch action queue reconciliation and two-batch comparison."
    )
    parser.add_argument("--db", default="backend/data/airdrop.db", help="Path to SQLite database (opened read-only).")
    parser.add_argument(
        "--strict-inputs",
        action="store_true",
        help="Fail with missing-input report if required SQLite tables (e.g., action_queue_recommendations) are absent.",
    )
    parser.add_argument("--bundle", help="Sanitized single-batch JSON bundle file.")
    parser.add_argument("--recommendations", help="Sanitized recommendations snapshot file (JSON/JSONL/CSV).")
    parser.add_argument("--interactions", help="Sanitized participation/interactions file (JSON/JSONL/CSV).")
    parser.add_argument("--settlements", help="Sanitized settlement/roi_outcomes file (JSON/JSONL/CSV).")
    parser.add_argument("--feedback", help="Sanitized feedback outcomes file (JSON/JSONL/CSV).")
    parser.add_argument("--projects", help="Sanitized project status snapshot file (JSON/JSONL/CSV).")
    parser.add_argument("--skips", help="Sanitized active skips file (JSON/JSONL/CSV).")

    parser.add_argument("--window-start", help="Window start UTC ISO timestamp or YYYY-MM-DD.")
    parser.add_argument("--window-end", help="Window end UTC ISO timestamp or YYYY-MM-DD (default: now UTC).")
    parser.add_argument("--window-days", type=int, default=7, help="Window length in days if --window-start omitted.")
    parser.add_argument("--observation-days", type=int, default=7, help="Per-recommendation observation days.")
    parser.add_argument("--observation-cutoff", help="Global observation cutoff UTC ISO timestamp (default: now UTC).")
    parser.add_argument("--dedup-scope", choices=("window", "day"), default="window", help="Dedup unit scope.")
    parser.add_argument("--min-samples", type=int, default=10, help="Minimum comparable real recommendations.")
    parser.add_argument("--min-concentration", type=float, default=0.60, help="Minimum concentration ratio.")
    parser.add_argument("--min-lead", type=int, default=2, help="Minimum count lead over runner-up.")

    parser.add_argument("--compare", action="store_true", help="Compare two batches on one target breakpoint.")
    parser.add_argument("--before-bundle", help="Baseline batch JSON bundle for --compare.")
    parser.add_argument("--after-bundle", help="Follow-up batch JSON bundle for --compare.")
    parser.add_argument("--before-start", help="Baseline window start UTC ISO (SQLite --compare).")
    parser.add_argument("--before-end", help="Baseline window end UTC ISO (SQLite --compare).")
    parser.add_argument("--before-cutoff", help="Baseline observation cutoff UTC ISO.")
    parser.add_argument("--after-start", help="Follow-up window start UTC ISO (SQLite --compare).")
    parser.add_argument("--after-end", help="Follow-up window end UTC ISO (SQLite --compare).")
    parser.add_argument("--after-cutoff", help="Follow-up observation cutoff UTC ISO.")
    parser.add_argument(
        "--target-breakpoint",
        choices=("entry_expired", "backfill_broken"),
        default="entry_expired",
        help="Target breakpoint for --compare.",
    )
    parser.add_argument(
        "--composition-shift-threshold",
        type=float,
        default=0.35,
        help="Max allowed category/stage TVD shift before marking incomparable.",
    )
    parser.add_argument(
        "--source-shift-threshold",
        type=float,
        default=0.35,
        help="Max allowed source TVD shift before marking incomparable.",
    )
    parser.add_argument(
        "--volume-drop-ratio",
        type=float,
        default=0.50,
        help="Max allowed volume/denominator drop ratio before marking incomparable.",
    )
    parser.add_argument("--format", choices=("markdown", "json"), default="markdown", help="Output format.")
    args = parser.parse_args(argv)

    try:
        if args.compare:
            if args.before_bundle or args.after_bundle:
                missing_cmp: list[str] = []
                if not args.before_bundle:
                    missing_cmp.append("before_bundle（基线批次文件）")
                if not args.after_bundle:
                    missing_cmp.append("after_bundle（复测批次文件）")
                if missing_cmp:
                    raise ReconciliationInputError(missing_cmp)
                before_report = _run_from_bundle(
                    args.before_bundle,
                    args=args,
                    start_override=args.before_start,
                    end_override=args.before_end,
                    cutoff_override=args.before_cutoff,
                )
                after_report = _run_from_bundle(
                    args.after_bundle,
                    args=args,
                    start_override=args.after_start,
                    end_override=args.after_end,
                    cutoff_override=args.after_cutoff,
                )
            else:
                before_cfg = _build_config(
                    window_start_raw=args.before_start,
                    window_end_raw=args.before_end,
                    observation_cutoff_raw=args.before_cutoff or args.observation_cutoff,
                    window_days=args.window_days,
                    observation_days=args.observation_days,
                    dedup_scope=args.dedup_scope,
                    min_samples=args.min_samples,
                    min_concentration=args.min_concentration,
                    min_lead=args.min_lead,
                    composition_shift_threshold=args.composition_shift_threshold,
                    source_shift_threshold=args.source_shift_threshold,
                    volume_drop_ratio=args.volume_drop_ratio,
                    require_explicit_window=True,
                )
                after_cfg = _build_config(
                    window_start_raw=args.after_start,
                    window_end_raw=args.after_end,
                    observation_cutoff_raw=args.after_cutoff or args.observation_cutoff,
                    window_days=args.window_days,
                    observation_days=args.observation_days,
                    dedup_scope=args.dedup_scope,
                    min_samples=args.min_samples,
                    min_concentration=args.min_concentration,
                    min_lead=args.min_lead,
                    composition_shift_threshold=args.composition_shift_threshold,
                    source_shift_threshold=args.source_shift_threshold,
                    volume_drop_ratio=args.volume_drop_ratio,
                    require_explicit_window=True,
                )
                before_report = reconcile_from_sqlite_ro(args.db, config=before_cfg, strict_inputs=args.strict_inputs)
                after_report = reconcile_from_sqlite_ro(args.db, config=after_cfg, strict_inputs=args.strict_inputs)

            comparison = compare_batches(
                before_report,
                after_report,
                target_breakpoint=args.target_breakpoint,
                min_comparable_samples=args.min_samples,
                composition_shift_threshold=args.composition_shift_threshold,
                source_shift_threshold=args.source_shift_threshold,
                valid_volume_drop_ratio=args.volume_drop_ratio,
            )
            if args.format == "json":
                print(json.dumps(comparison, ensure_ascii=False, indent=2))
            else:
                print(render_comparison_markdown(comparison))
            return 0

        has_file_inputs = any(
            getattr(args, name) is not None
            for name in ("bundle", "recommendations", "interactions", "settlements", "feedback", "projects", "skips")
        )
        if has_file_inputs:
            loaded = load_sanitized_batch_from_files(
                bundle_path=args.bundle,
                recommendations_path=args.recommendations,
                interactions_path=args.interactions,
                settlements_path=args.settlements,
                feedback_path=args.feedback,
                projects_path=args.projects,
                skips_path=args.skips,
            )
            meta = loaded["meta"]
            cfg = _build_config(
                window_start_raw=args.window_start or meta.get("window_start"),
                window_end_raw=args.window_end or meta.get("window_end"),
                observation_cutoff_raw=args.observation_cutoff or meta.get("observation_cutoff"),
                window_days=args.window_days,
                observation_days=int(meta.get("observation_days") or args.observation_days),
                dedup_scope=str(meta.get("dedup_scope") or args.dedup_scope),
                min_samples=args.min_samples,
                min_concentration=args.min_concentration,
                min_lead=args.min_lead,
                composition_shift_threshold=args.composition_shift_threshold,
                source_shift_threshold=args.source_shift_threshold,
                volume_drop_ratio=args.volume_drop_ratio,
                require_explicit_window=True,
            )
            report = reconcile_batch(
                recommendations=loaded["recommendations"],
                interactions=loaded["interactions"],
                skips=loaded["skips"],
                feedback_rows=loaded["feedback_rows"],
                roi_outcomes=loaded["roi_outcomes"],
                projects_by_id=loaded["projects_by_id"],
                config=cfg,
            )
            report.diagnostics["input_mode"] = "sanitized_files"
        else:
            cfg = _build_config(
                window_start_raw=args.window_start,
                window_end_raw=args.window_end,
                observation_cutoff_raw=args.observation_cutoff,
                window_days=args.window_days,
                observation_days=args.observation_days,
                dedup_scope=args.dedup_scope,
                min_samples=args.min_samples,
                min_concentration=args.min_concentration,
                min_lead=args.min_lead,
                composition_shift_threshold=args.composition_shift_threshold,
                source_shift_threshold=args.source_shift_threshold,
                volume_drop_ratio=args.volume_drop_ratio,
                require_explicit_window=False,
            )
            report = reconcile_from_sqlite_ro(args.db, config=cfg, strict_inputs=args.strict_inputs)

        if args.format == "json":
            print(json.dumps(report.to_dict(), ensure_ascii=False, indent=2))
        else:
            print(render_markdown_report(report))
        return 0
    except (ReconciliationInputError, ValueError) as exc:
        return _emit_error(exc, args.format)


if __name__ == "__main__":
    raise SystemExit(main())
