"""Automated tests for same-batch reconciliation, breakpoint selection, and comparable retest.

Covers every verification item for:
- 【同批对账】cross-window, duplicate recommendations, same-project different tasks,
  missing/ambiguous linkage, real vs backtest mixing, deterministic repeatability.
- 【断点选择】zero denominators, deadline boundaries, transient/post-hoc failures,
  late settlement, active skip, unknowns flipping ranking, ties, at-most-one
  first fixable breakpoint per item.
- 【同口径复测】equal observation duration & dedup scope, denominator/volume drop
  guard, composition shift guard, and read-only SQLite audit preserving scores/labels.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from app.db import init_db
from app.services.action_reconciliation import (
    ReconciliationConfig,
    ReconciliationInputError,
    compare_batches,
    load_sanitized_batch_from_files,
    reconcile_batch,
    reconcile_from_sanitized_files,
    reconcile_from_sqlite_ro,
    render_comparison_markdown,
    render_markdown_report,
)

T0 = datetime(2026, 11, 1, 0, 0, 0, tzinfo=UTC)


def _active_snapshot(
    *,
    starts_at: datetime | None = None,
    ends_at: datetime | None = None,
    status: str = "active",
    checked_at: datetime | None = None,
    site_alive: bool | None = True,
    site_http_status: int | None = 200,
    site_checked_at: datetime | None = None,
) -> str:
    camp: dict[str, Any] = {
        "kind": "campaign",
        "source": "galxe",
        "url": "https://galxe.com/demo/campaign/1",
        "status": status,
        "checked_at": (checked_at or T0).isoformat(),
    }
    if starts_at is not None:
        camp["starts_at"] = starts_at.isoformat()
    if ends_at is not None:
        camp["ends_at"] = ends_at.isoformat()
    return json.dumps(
        {
            "site_alive": site_alive,
            "site_http_status": site_http_status,
            "site_checked_at": (site_checked_at or T0).isoformat(),
            "curation_evidence": [camp],
        },
        ensure_ascii=False,
    )


def _rec(
    pid: str,
    task_id: str = "official-task-portal",
    *,
    rec_at: datetime = T0 + timedelta(hours=1),
    user_id: str = "default",
    category: str = "official",
    stage: str = "testnet",
    project_source: str = "defillama",
    evidence_snapshot: str | None = None,
    rec_id: int | None = None,
    **extra: Any,
) -> dict[str, Any]:
    row: dict[str, Any] = {
        "id": rec_id,
        "user_id": user_id,
        "project_id": pid,
        "project_name": f"Proj {pid}",
        "task_id": task_id,
        "task_title": f"Task {task_id}",
        "category": category,
        "stage": stage,
        "entry_url": f"https://{pid}.example/task",
        "project_source": project_source,
        "evidence_snapshot": (
            evidence_snapshot if evidence_snapshot is not None else _active_snapshot(checked_at=rec_at)
        ),
        "recommended_at": rec_at.isoformat(),
    }
    row.update(extra)
    return row


def _default_cfg(*, cutoff: datetime | None = None) -> ReconciliationConfig:
    return ReconciliationConfig(
        window_start=T0,
        window_end=T0 + timedelta(days=7),
        observation_cutoff=cutoff or (T0 + timedelta(days=14)),
        observation_days=7,
        dedup_scope="window",
        min_comparable_samples=10,
        min_concentration_ratio=0.60,
        min_lead_count=2,
    )


class TestSameBatchReconciliation:
    def test_window_dedup_same_project_diff_tasks_and_backtest_exclusion(self):
        cfg = _default_cfg()
        recs = [
            # Before window -> excluded
            _rec("p-before", rec_at=T0 - timedelta(seconds=1), rec_id=1),
            # At exact window_end -> excluded (half-open [start, end))
            _rec("p-at-end", rec_at=T0 + timedelta(days=7), rec_id=2),
            # Backtest source -> excluded
            _rec("hist-1", project_source="historical_backfill", rec_at=T0 + timedelta(days=1), rec_id=3),
            # Real rec emitted twice in window -> collapsed to 1 (earliest timestamp kept)
            _rec("p1", "task-a", rec_at=T0 + timedelta(days=1, hours=2), rec_id=4),
            _rec("p1", "task-a", rec_at=T0 + timedelta(days=3), rec_id=5),
            # Same project, DIFFERENT task -> kept as separate item!
            _rec("p1", "task-b", rec_at=T0 + timedelta(days=2), rec_id=6),
            # Real rec with NO interaction at all -> MUST stay in denominator
            _rec("p-no-touch", "task-c", rec_at=T0 + timedelta(days=2, hours=5), rec_id=7),
        ]
        # Backtest roi_outcomes MUST NOT count as live backfill
        roi_outcomes = [
            {
                "id": 99,
                "user_id": "historical_backfill",
                "project_id": "p1",
                "event": "airdrop_received",
                "source": "backtest",
                "recorded_at": (T0 + timedelta(days=3)).isoformat(),
            }
        ]
        projects = {
            "p1": {"id": "p1", "name": "P1", "stage": "testnet", "source": "defillama"},
            "p-no-touch": {"id": "p-no-touch", "name": "NoTouch", "stage": "testnet", "source": "defillama"},
        }

        report_a = reconcile_batch(
            recommendations=recs,
            roi_outcomes=roi_outcomes,
            projects_by_id=projects,
            config=cfg,
        )
        # Reversed input order must yield identical deterministic output
        report_b = reconcile_batch(
            recommendations=list(reversed(recs)),
            roi_outcomes=roi_outcomes,
            projects_by_id=projects,
            config=cfg,
        )

        assert report_a.to_dict() == report_b.to_dict()
        assert report_a.total_recommendations == 3
        assert report_a.diagnostics["excluded_out_of_window"] == 2
        assert report_a.diagnostics["excluded_backtest_recommendations"] == 1
        assert report_a.diagnostics["duplicate_emissions_collapsed"] == 1
        assert report_a.diagnostics["excluded_backtest_outcomes"] == 1

        by_key = {(i.project_id, i.task_id): i for i in report_a.items}
        assert by_key[("p1", "task-a")].emission_count == 2
        assert by_key[("p1", "task-a")].recommended_at == (T0 + timedelta(days=1, hours=2)).isoformat()
        assert ("p1", "task-b") in by_key
        no_touch = by_key[("p-no-touch", "task-c")]
        assert no_touch.participation_status == "not_participated"
        assert no_touch.entry_url == "https://p-no-touch.example/task"
        assert no_touch.recommended_at == (T0 + timedelta(days=2, hours=5)).isoformat()

    def test_missing_and_ambiguous_linkage_never_borrows_other_project_outcome(self):
        cfg = _default_cfg()
        recs = [
            _rec("p-multi", "task-1", rec_at=T0 + timedelta(days=1), rec_id=1),
            _rec("p-multi", "task-2", rec_at=T0 + timedelta(days=1, hours=1), rec_id=2),
            _rec("p-single", "task-x", rec_at=T0 + timedelta(days=1), rec_id=3),
        ]
        interactions = [
            # Interaction on p-multi has NO task_id/task_title -> ambiguous across task-1 & task-2
            {
                "id": 10,
                "project_id": "p-multi",
                "user_id": None,
                "status": "active",
                "outcome": "pending",
                "activities": "generic action",
                "created_at": (T0 + timedelta(days=2)).isoformat(),
            },
            # Interaction on p-single is cleanly linked
            {
                "id": 11,
                "project_id": "p-single",
                "user_id": "default",
                "status": "done",
                "outcome": "pending",
                "activities": "Task task-x",
                "created_at": (T0 + timedelta(days=2)).isoformat(),
            },
        ]
        # Outcome belongs to ANOTHER project (p-other), MUST NOT fill p-single!
        roi_outcomes = [
            {
                "id": 20,
                "user_id": "default",
                "project_id": "p-other",
                "event": "airdrop_received",
                "source": "manual",
                "recorded_at": (T0 + timedelta(days=3)).isoformat(),
            }
        ]
        projects = {
            "p-multi": {"id": "p-multi", "name": "Multi", "stage": "testnet"},
            "p-single": {
                "id": "p-single",
                "name": "Single",
                "stage": "ended",
                "meta": json.dumps({"outcome": "airdropped", "ended_at": (T0 + timedelta(days=3)).isoformat()}),
            },
        }

        report = reconcile_batch(
            recommendations=recs,
            interactions=interactions,
            roi_outcomes=roi_outcomes,
            projects_by_id=projects,
            config=cfg,
        )
        by_key = {(i.project_id, i.task_id): i for i in report.items}
        assert by_key[("p-multi", "task-1")].participation_status == "unknown"
        assert by_key[("p-multi", "task-1")].participation_linkage == "ambiguous"
        assert by_key[("p-multi", "task-2")].participation_status == "unknown"
        # p-single settled in window, did NOT borrow p-other's outcome -> backfill_missing
        assert by_key[("p-single", "task-x")].backfill_status == "backfill_missing"
        assert by_key[("p-single", "task-x")].first_fixable_breakpoint == "backfill_broken"


class TestBreakpointSelection:
    def test_zero_denominators_report_not_applicable(self):
        cfg = _default_cfg()
        report = reconcile_batch(recommendations=[], config=cfg)
        assert report.executable_step.rate is None
        assert report.executable_step.rate_display == "不适用"
        assert report.participation_step.rate is None
        assert report.participation_step.rate_display == "不适用"
        assert report.backfill_step.rate is None
        assert report.backfill_step.rate_display == "不适用"
        assert report.decision.selected_breakpoint is None
        assert report.decision.decision_reason == "insufficient_sample_size"

    def test_deadline_boundary_transient_error_post_hoc_skip_and_late_settlement(self):
        cfg = _default_cfg()
        rec_time = T0 + timedelta(days=1)
        recs = [
            # Exact boundary: ends_at == rec_time -> expired at recommendation!
            _rec(
                "p-exact-end",
                rec_at=rec_time,
                evidence_snapshot=_active_snapshot(ends_at=rec_time, checked_at=rec_time),
            ),
            # Still open at rec_time (ends 1 second later) -> executable (NOT pre-expired!)
            _rec(
                "p-ended-later",
                rec_at=rec_time,
                evidence_snapshot=_active_snapshot(ends_at=rec_time + timedelta(seconds=1), checked_at=rec_time),
            ),
            # Single temporary 503 error -> unknown (NEVER marked expired!)
            _rec(
                "p-temp-err",
                rec_at=rec_time,
                evidence_snapshot=_active_snapshot(site_alive=False, site_http_status=503, site_checked_at=rec_time),
            ),
            # Post-hoc observation with no pre-rec expiry timestamp -> unknown (NOT pre-expired!)
            _rec(
                "p-posthoc",
                rec_at=rec_time,
                evidence_snapshot=json.dumps({}),
                entry_check={"status": "expired_at_recommendation", "evidence": "closed when checked today"},
            ),
            # Active skip -> NOT counted as loss
            _rec("p-skip", rec_at=rec_time),
            # Pending settlement -> NOT counted as backfill failure
            _rec("p-pending", rec_at=rec_time),
            # Late settlement (settled at rec_time + 8 days > 7-day observation window) -> NOT backfill failure
            _rec("p-late", rec_at=rec_time),
        ]
        interactions = [
            {
                "id": 1,
                "project_id": "p-pending",
                "user_id": "default",
                "status": "done",
                "outcome": "pending",
                "created_at": (rec_time + timedelta(days=1)).isoformat(),
            },
            {
                "id": 2,
                "project_id": "p-late",
                "user_id": "default",
                "status": "done",
                "outcome": "pending",
                "created_at": (rec_time + timedelta(days=1)).isoformat(),
            },
        ]
        skips = [
            {"project_id": "p-skip", "user_id": "default", "created_at": (rec_time + timedelta(hours=2)).isoformat()}
        ]
        projects = {
            "p-pending": {"id": "p-pending", "stage": "testnet"},
            "p-late": {
                "id": "p-late",
                "stage": "ended",
                "meta": json.dumps({"ended_at": (rec_time + timedelta(days=8)).isoformat()}),
            },
        }

        report = reconcile_batch(
            recommendations=recs,
            interactions=interactions,
            skips=skips,
            projects_by_id=projects,
            config=cfg,
        )
        by_pid = {i.project_id: i for i in report.items}
        assert by_pid["p-exact-end"].executable_status == "expired_at_recommendation"
        assert by_pid["p-exact-end"].first_fixable_breakpoint == "entry_expired"

        assert by_pid["p-ended-later"].executable_status == "executable"
        assert by_pid["p-ended-later"].first_fixable_breakpoint is None

        assert by_pid["p-temp-err"].executable_status == "unknown"
        assert by_pid["p-temp-err"].first_fixable_breakpoint is None

        assert by_pid["p-posthoc"].executable_status == "unknown"
        assert by_pid["p-posthoc"].first_fixable_breakpoint is None

        assert by_pid["p-skip"].participation_status == "active_skip"
        assert by_pid["p-skip"].first_fixable_breakpoint is None
        assert report.active_skip_count == 1

        assert by_pid["p-pending"].settlement_status == "pending_settlement"
        assert by_pid["p-pending"].first_fixable_breakpoint is None
        assert report.pending_settlement_count == 1

        assert by_pid["p-late"].settlement_status == "late_settlement"
        assert by_pid["p-late"].first_fixable_breakpoint is None
        assert report.late_settlement_count == 1

    def test_at_most_one_first_fixable_breakpoint_per_item(self):
        """Even if an expired recommendation also has a settled unbackfilled interaction, only entry_expired counts."""
        cfg = _default_cfg()
        rec_time = T0 + timedelta(days=1)
        recs = [
            _rec(
                "p-both",
                rec_at=rec_time,
                evidence_snapshot=_active_snapshot(ends_at=rec_time - timedelta(hours=1), checked_at=rec_time),
            )
        ]
        interactions = [
            {
                "id": 1,
                "project_id": "p-both",
                "user_id": "default",
                "status": "done",
                "outcome": "pending",
                "created_at": (rec_time + timedelta(hours=2)).isoformat(),
            }
        ]
        projects = {
            "p-both": {
                "id": "p-both",
                "stage": "ended",
                "meta": json.dumps({"ended_at": (rec_time + timedelta(days=2)).isoformat()}),
            }
        }
        report = reconcile_batch(
            recommendations=recs,
            interactions=interactions,
            projects_by_id=projects,
            config=cfg,
        )
        assert report.items[0].first_fixable_breakpoint == "entry_expired"
        assert report.decision.fixable_loss_counts == {"entry_expired": 1, "backfill_broken": 0}
        assert report.decision.total_fixable_losses == 1

    def test_tied_causes_and_unknowns_flipping_ranking_refuse_selection(self):
        cfg = _default_cfg()
        rec_time = T0 + timedelta(days=1)

        # Case 1: Tie (4 entry_expired vs 4 backfill_broken + 2 healthy = 10 items)
        recs_tie: list[dict[str, Any]] = []
        inters_tie: list[dict[str, Any]] = []
        projs_tie: dict[str, dict[str, Any]] = {}
        for i in range(4):
            recs_tie.append(
                _rec(
                    f"exp-{i}",
                    rec_at=rec_time,
                    evidence_snapshot=_active_snapshot(ends_at=rec_time - timedelta(hours=2)),
                )
            )
        for i in range(4):
            pid = f"bf-{i}"
            recs_tie.append(_rec(pid, rec_at=rec_time))
            inters_tie.append(
                {
                    "id": i + 1,
                    "project_id": pid,
                    "user_id": "default",
                    "status": "done",
                    "outcome": "pending",
                    "created_at": (rec_time + timedelta(hours=4)).isoformat(),
                }
            )
            projs_tie[pid] = {
                "id": pid,
                "stage": "ended",
                "meta": json.dumps({"ended_at": (rec_time + timedelta(days=2)).isoformat()}),
            }
        for i in range(2):
            recs_tie.append(_rec(f"ok-{i}", rec_at=rec_time))

        rep_tie = reconcile_batch(
            recommendations=recs_tie,
            interactions=inters_tie,
            projects_by_id=projs_tie,
            config=cfg,
        )
        assert rep_tie.decision.selected_breakpoint is None
        assert rep_tie.decision.decision_reason == "tied_causes"

        # Case 2: Clear leader (6 entry_expired vs 1 backfill_broken), BUT 5 backfill unknowns -> can flip!
        recs_unk: list[dict[str, Any]] = []
        inters_unk: list[dict[str, Any]] = []
        projs_unk: dict[str, dict[str, Any]] = {}
        for i in range(6):
            recs_unk.append(
                _rec(
                    f"exp-{i}",
                    rec_at=rec_time,
                    evidence_snapshot=_active_snapshot(ends_at=rec_time - timedelta(hours=2)),
                )
            )
        # 1 evidenced backfill broken
        recs_unk.append(_rec("bf-0", rec_at=rec_time))
        inters_unk.append(
            {
                "id": 100,
                "project_id": "bf-0",
                "user_id": "default",
                "status": "done",
                "outcome": "pending",
                "created_at": (rec_time + timedelta(hours=4)).isoformat(),
            }
        )
        projs_unk["bf-0"] = {
            "id": "bf-0",
            "stage": "ended",
            "meta": json.dumps({"ended_at": (rec_time + timedelta(days=2)).isoformat()}),
        }
        # 5 participated items with unknown settlement (missing project record) -> unknown_could_be="backfill_broken"
        for i in range(5):
            pid = f"unk-bf-{i}"
            recs_unk.append(_rec(pid, rec_at=rec_time))
            inters_unk.append(
                {
                    "id": 200 + i,
                    "project_id": pid,
                    "user_id": "default",
                    "status": "done",
                    "outcome": "pending",
                    "created_at": (rec_time + timedelta(hours=4)).isoformat(),
                }
            )

        rep_unk = reconcile_batch(
            recommendations=recs_unk,
            interactions=inters_unk,
            projects_by_id=projs_unk,
            config=cfg,
        )
        assert rep_unk.decision.fixable_loss_counts == {"entry_expired": 6, "backfill_broken": 1}
        assert rep_unk.decision.unknown_counts_by_breakpoint["backfill_broken"] == 5
        assert rep_unk.decision.selected_breakpoint is None
        assert rep_unk.decision.decision_reason == "unknowns_could_flip_ranking"

        # Case 3: Remove unknowns so leader is robust -> selects "entry_expired"
        for i in range(5):
            projs_unk[f"unk-bf-{i}"] = {"id": f"unk-bf-{i}", "stage": "testnet"}  # active -> pending_settlement
        rep_clear = reconcile_batch(
            recommendations=recs_unk,
            interactions=inters_unk,
            projects_by_id=projs_unk,
            config=cfg,
        )
        assert rep_clear.decision.selected_breakpoint == "entry_expired"
        assert rep_clear.decision.decision_reason == "selected"


class TestComparableRetest:
    def _build_batch(
        self,
        *,
        start: datetime,
        total: int,
        expired: int,
        unknown_entry: int = 0,
        category: str = "official",
        stage: str = "testnet",
        window_days: int = 7,
        observation_days: int = 7,
        obs_cutoff: datetime | None = None,
    ):
        cfg = ReconciliationConfig(
            window_start=start,
            window_end=start + timedelta(days=window_days),
            observation_cutoff=obs_cutoff or (start + timedelta(days=window_days + observation_days)),
            observation_days=observation_days,
            dedup_scope="window",
            min_comparable_samples=10,
        )
        recs = []
        rec_time = start + timedelta(days=1)
        for i in range(total):
            if i < expired:
                snap = _active_snapshot(ends_at=rec_time - timedelta(hours=1), checked_at=rec_time)
            elif i < expired + unknown_entry:
                snap = json.dumps({})
            else:
                snap = _active_snapshot(checked_at=rec_time)
            recs.append(_rec(f"p-{i}", rec_at=rec_time, category=category, stage=stage, evidence_snapshot=snap))
        return reconcile_batch(recommendations=recs, config=cfg)

    def test_genuine_improvement_on_equal_methodology(self):
        before = self._build_batch(start=T0, total=12, expired=6)
        after = self._build_batch(start=T0 + timedelta(days=7), total=12, expired=1)
        cmp = compare_batches(before, after, target_breakpoint="entry_expired")
        assert cmp["methodology_equal"] is True
        assert cmp["verdict"] == "improved"
        assert cmp["before"]["drop_count"] == 6
        assert cmp["after"]["drop_count"] == 1
        assert cmp["before"]["drop_rate"] == 0.5
        assert cmp["after"]["drop_rate"] == round(1 / 12, 4)

    def test_fewer_recommendations_or_composition_shift_does_not_claim_improvement(self):
        before = self._build_batch(start=T0, total=20, expired=8, category="official")
        # After batch has half as many valid recommendations -> volume collapsed
        after_small = self._build_batch(start=T0 + timedelta(days=7), total=10, expired=5, category="official")
        cmp_vol = compare_batches(before, after_small, target_breakpoint="entry_expired")
        assert cmp_vol["verdict"] == "report_diff_only"

        # After batch completely changed category mix (official -> mainnet)
        after_shift = self._build_batch(start=T0 + timedelta(days=7), total=20, expired=2, category="mainnet")
        cmp_shift = compare_batches(before, after_shift, target_breakpoint="entry_expired")
        assert cmp_shift["verdict"] == "report_diff_only"
        assert cmp_shift["composition_shift"]["category_tvd"] == 1.0

    def test_methodology_mismatch_and_incomplete_observation_are_guarded(self):
        before = self._build_batch(start=T0, total=12, expired=6, observation_days=7)
        after_diff_obs = self._build_batch(start=T0 + timedelta(days=7), total=12, expired=1, observation_days=14)
        cmp_mis = compare_batches(before, after_diff_obs, target_breakpoint="entry_expired")
        assert cmp_mis["methodology_equal"] is False
        assert cmp_mis["verdict"] == "incomparable_methodology"

        # Observation cutoff before rec_time + 7 days -> observation incomplete
        after_immature = self._build_batch(
            start=T0 + timedelta(days=7),
            total=12,
            expired=1,
            obs_cutoff=T0 + timedelta(days=10),
        )
        cmp_imm = compare_batches(before, after_immature, target_breakpoint="entry_expired")
        assert cmp_imm["verdict"] == "observation_incomplete"


def test_read_only_sqlite_audit_leaves_scores_and_labels_untouched(tmp_path: Path):
    db_file = tmp_path / "ro_audit.db"
    conn = sqlite3.connect(str(db_file))
    conn.row_factory = sqlite3.Row
    from app.db import DbConnection

    wrapped = DbConnection(conn, kind="sqlite")
    init_db(wrapped)
    wrapped.execute(
        """
        INSERT INTO projects (id, name, sector, stage, score, label, confidence, url, source, meta)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        ("p-ro", "RO Project", "ZK", "testnet", 86, "FARM", 0.92, "https://ro.example", "defillama", "{}"),
    )
    wrapped.execute(
        """
        INSERT INTO action_queue_recommendations (
            batch_id, user_id, project_id, project_name, task_id, task_title,
            category, label, stage, project_score, rank_score, entry_url,
            project_source, evidence_snapshot, recommended_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            "aq-test",
            "default",
            "p-ro",
            "RO Project",
            "official-task-portal",
            "完成官方任务/积分门户",
            "official",
            "FARM",
            "testnet",
            86.0,
            79.9,
            "https://ro.example",
            "defillama",
            _active_snapshot(checked_at=T0 + timedelta(hours=2)),
            (T0 + timedelta(hours=2)).isoformat(),
        ),
    )
    wrapped.commit()
    wrapped.close()

    report = reconcile_from_sqlite_ro(db_file, config=_default_cfg())
    assert report.total_recommendations == 1
    assert report.executable_step.numerator == 1
    assert report.diagnostics["recommendation_log_table_present"] is True

    md = render_markdown_report(report)
    assert "今日行动同批真实推荐对账报告" in md
    assert "p-ro" in md

    # Verify DB projects score & label untouched
    verify = sqlite3.connect(str(db_file))
    row = verify.execute("SELECT score, label FROM projects WHERE id = 'p-ro'").fetchone()
    verify.close()
    assert row == (86, "FARM")


class TestNorthPlanAlignmentGuards:
    """Tests covering the confirmed North-plan gaps:
    - Ambiguous settlement linkage classified as unknown (never confirmed loss)
    - Source breakdown & source shift guard
    - Rising rate with decreasing absolute next-step count blocked from 'improved'
    - Early comparison returning verifiable earliest_comparable_at deadline
    - Sanitized file loader missing-input errors & read-only immutability
    - CLI single-batch, missing-input exit code, and two-batch comparison
    """

    def test_ambiguous_settlement_linkage_classified_as_unknown_not_loss(self):
        cfg = _default_cfg()
        rec_time = T0 + timedelta(days=1)
        recs = [
            _rec("p-multi-inter", "task-1", rec_at=rec_time, rec_id=1, project_source="defillama"),
            _rec("p-conflict", "task-2", rec_at=rec_time, rec_id=2, project_source=""),
        ]
        interactions = [
            # Two interactions on p-multi-inter, neither has terminal outcome yet
            {
                "id": 10,
                "project_id": "p-multi-inter",
                "user_id": "default",
                "status": "done",
                "outcome": "pending",
                "activities": "task-1",
                "created_at": (rec_time + timedelta(hours=3)).isoformat(),
            },
            {
                "id": 11,
                "project_id": "p-multi-inter",
                "user_id": "default",
                "status": "done",
                "outcome": "pending",
                "activities": "other-action",
                "created_at": (rec_time + timedelta(hours=6)).isoformat(),
            },
            # Single interaction on p-conflict, but two conflicting ROI outcomes exist
            {
                "id": 12,
                "project_id": "p-conflict",
                "user_id": "default",
                "status": "done",
                "outcome": "pending",
                "activities": "task-2",
                "created_at": (rec_time + timedelta(hours=4)).isoformat(),
            },
        ]
        roi_outcomes = [
            {
                "id": 100,
                "user_id": "default",
                "project_id": "p-multi-inter",
                "event": "airdrop_received",
                "source": "manual",
                "recorded_at": (rec_time + timedelta(days=2)).isoformat(),
            },
            {
                "id": 101,
                "user_id": "default",
                "project_id": "p-conflict",
                "event": "airdrop_received",
                "source": "manual",
                "recorded_at": (rec_time + timedelta(days=2)).isoformat(),
            },
            {
                "id": 102,
                "user_id": "default",
                "project_id": "p-conflict",
                "event": "airdrop_missed",
                "source": "manual",
                "recorded_at": (rec_time + timedelta(days=2, hours=1)).isoformat(),
            },
        ]
        projects = {
            "p-multi-inter": {
                "id": "p-multi-inter",
                "stage": "ended",
                "source": "defillama",
                "meta": json.dumps({"ended_at": (rec_time + timedelta(days=2)).isoformat()}),
            },
            "p-conflict": {
                "id": "p-conflict",
                "stage": "ended",
                "source": "rootdata",
                "meta": json.dumps({"ended_at": (rec_time + timedelta(days=2)).isoformat()}),
            },
        }

        report = reconcile_batch(
            recommendations=recs,
            interactions=interactions,
            roi_outcomes=roi_outcomes,
            projects_by_id=projects,
            config=cfg,
        )
        by_pid = {i.project_id: i for i in report.items}
        assert by_pid["p-multi-inter"].backfill_status == "unknown"
        assert by_pid["p-multi-inter"].first_fixable_breakpoint is None
        assert by_pid["p-multi-inter"].unknown_could_be == "backfill_broken"

        assert by_pid["p-conflict"].backfill_status == "unknown"
        assert by_pid["p-conflict"].first_fixable_breakpoint is None
        assert by_pid["p-conflict"].unknown_could_be == "backfill_broken"

        assert report.decision.fixable_loss_counts["backfill_broken"] == 0
        assert report.decision.unknown_counts_by_breakpoint["backfill_broken"] == 2
        assert report.source_breakdown["defillama"]["count"] == 1
        assert report.source_breakdown["rootdata"]["count"] == 1

    def test_rate_up_but_absolute_next_step_count_down_blocks_improved(self):
        """When denominator shrinks moderately (e.g., 20 -> 12) so rate rises (50% -> 66.7%),
        yet absolute next-step count drops (10 -> 8), verdict MUST NOT be 'improved'."""
        rec_before = T0 + timedelta(days=1)
        rec_after = T0 + timedelta(days=8)

        cfg_before = ReconciliationConfig(
            window_start=T0,
            window_end=T0 + timedelta(days=7),
            observation_cutoff=T0 + timedelta(days=14),
            observation_days=7,
            dedup_scope="window",
            min_comparable_samples=10,
        )
        cfg_after = ReconciliationConfig(
            window_start=T0 + timedelta(days=7),
            window_end=T0 + timedelta(days=14),
            observation_cutoff=T0 + timedelta(days=21),
            observation_days=7,
            dedup_scope="window",
            min_comparable_samples=10,
        )

        # Before: 20 total -> 10 executable (50%), 10 expired (50%)
        before_recs = [
            _rec(
                f"b-{i}",
                rec_at=rec_before,
                project_source="defillama",
                evidence_snapshot=(
                    _active_snapshot(ends_at=rec_before - timedelta(hours=1), checked_at=rec_before)
                    if i < 10
                    else _active_snapshot(checked_at=rec_before)
                ),
            )
            for i in range(20)
        ]
        # After: 12 total (only 40% drop, below 50% threshold!) -> 8 executable (66.7%), 4 expired (33.3%)
        after_recs = [
            _rec(
                f"a-{i}",
                rec_at=rec_after,
                project_source="defillama",
                evidence_snapshot=(
                    _active_snapshot(ends_at=rec_after - timedelta(hours=1), checked_at=rec_after)
                    if i < 4
                    else _active_snapshot(checked_at=rec_after)
                ),
            )
            for i in range(12)
        ]

        rep_before = reconcile_batch(recommendations=before_recs, config=cfg_before)
        rep_after = reconcile_batch(recommendations=after_recs, config=cfg_after)
        cmp = compare_batches(rep_before, rep_after, target_breakpoint="entry_expired")

        assert cmp["before"]["next_step_count"] == 10
        assert cmp["after"]["next_step_count"] == 8
        assert cmp["delta"]["next_step_count"] == -2
        assert cmp["after"]["next_step_rate"] > cmp["before"]["next_step_rate"]
        assert cmp["verdict"] == "report_diff_only"
        assert "next_step_count_decreased" in cmp["incomparable_reasons"]

        md = render_comparison_markdown(cmp)
        assert "绝对数量下降" in md
        assert "10 (50.0%)" in md
        assert "8 (66.7%)" in md

    def test_source_shift_exceeding_threshold_marks_incomparable_and_explains_why(self):
        rec_before = T0 + timedelta(days=1)
        rec_after = T0 + timedelta(days=8)

        cfg_before = ReconciliationConfig(
            window_start=T0,
            window_end=T0 + timedelta(days=7),
            observation_cutoff=T0 + timedelta(days=14),
        )
        cfg_after = ReconciliationConfig(
            window_start=T0 + timedelta(days=7),
            window_end=T0 + timedelta(days=14),
            observation_cutoff=T0 + timedelta(days=21),
        )

        # Before: 12 items all from defillama (6 expired, 6 executable)
        before_recs = [
            _rec(
                f"bs-{i}",
                rec_at=rec_before,
                project_source="defillama",
                evidence_snapshot=(
                    _active_snapshot(ends_at=rec_before - timedelta(hours=1), checked_at=rec_before)
                    if i < 6
                    else _active_snapshot(checked_at=rec_before)
                ),
            )
            for i in range(12)
        ]
        # After: 12 items all from rootdata (1 expired, 11 executable) -> source TVD = 1.0
        after_recs = [
            _rec(
                f"as-{i}",
                rec_at=rec_after,
                project_source="rootdata",
                evidence_snapshot=(
                    _active_snapshot(ends_at=rec_after - timedelta(hours=1), checked_at=rec_after)
                    if i < 1
                    else _active_snapshot(checked_at=rec_after)
                ),
            )
            for i in range(12)
        ]

        rep_before = reconcile_batch(recommendations=before_recs, config=cfg_before)
        rep_after = reconcile_batch(recommendations=after_recs, config=cfg_after)
        cmp = compare_batches(rep_before, rep_after, target_breakpoint="entry_expired", source_shift_threshold=0.35)

        assert cmp["composition_shift"]["source_tvd"] == 1.0
        assert cmp["verdict"] == "report_diff_only"
        assert "source_shift_exceeded" in cmp["incomparable_reasons"]
        assert any("来源构成偏移" in w for w in cmp["warnings"])
        md = render_comparison_markdown(cmp)
        assert "defillama" in md and "rootdata" in md
        assert "source_shift_exceeded" in md

    def test_early_comparison_returns_verifiable_maturity_deadline(self):
        rec_before = T0 + timedelta(days=1)
        rec_after = T0 + timedelta(days=8)
        expected_deadline = (rec_after + timedelta(days=7)).isoformat()

        cfg_before = ReconciliationConfig(
            window_start=T0,
            window_end=T0 + timedelta(days=7),
            observation_cutoff=T0 + timedelta(days=14),
        )
        cfg_after = ReconciliationConfig(
            window_start=T0 + timedelta(days=7),
            window_end=T0 + timedelta(days=14),
            observation_cutoff=T0 + timedelta(days=11),  # Too early!
        )

        rep_before = reconcile_batch(
            recommendations=[_rec(f"eb-{i}", rec_at=rec_before) for i in range(12)],
            config=cfg_before,
        )
        rep_after = reconcile_batch(
            recommendations=[_rec(f"ea-{i}", rec_at=rec_after) for i in range(12)],
            config=cfg_after,
        )
        cmp = compare_batches(rep_before, rep_after, target_breakpoint="entry_expired")

        assert cmp["verdict"] == "observation_incomplete"
        assert cmp["earliest_comparable_at"] == expected_deadline
        assert any(expected_deadline in w for w in cmp["warnings"])
        assert expected_deadline in render_comparison_markdown(cmp)

    def test_sanitized_files_missing_inputs_and_read_only_immutability(self, tmp_path: Path):
        # Missing recommendations snapshot -> clear missing_inputs error
        interactions_file = tmp_path / "interactions.json"
        settlements_file = tmp_path / "settlements.json"
        interactions_file.write_text("[]", encoding="utf-8")
        settlements_file.write_text("[]", encoding="utf-8")

        try:
            load_sanitized_batch_from_files(
                interactions_path=interactions_file,
                settlements_path=settlements_file,
            )
            raise AssertionError("Expected ReconciliationInputError when recommendations file is omitted")
        except ReconciliationInputError as exc:
            assert any("recommendations" in item for item in exc.missing_inputs)

        # Complete sanitized files -> succeeds and leaves original files byte-identical
        recs_file = tmp_path / "recommendations.json"
        recs_payload = [
            _rec("p-file", "task-1", rec_at=T0 + timedelta(days=1), project_source="defillama", rec_id=1),
            _rec("p-file", "task-2", rec_at=T0 + timedelta(days=1, hours=1), project_source="defillama", rec_id=2),
        ]
        recs_file.write_text(json.dumps(recs_payload, ensure_ascii=False), encoding="utf-8")
        original_bytes = recs_file.read_bytes()

        report = reconcile_from_sanitized_files(
            config=_default_cfg(),
            recommendations_path=recs_file,
            interactions_path=interactions_file,
            settlements_path=settlements_file,
        )
        assert report.total_recommendations == 2
        assert report.source_breakdown == {"defillama": {"count": 2, "share": 1.0, "share_display": "100.0%"}}
        assert recs_file.read_bytes() == original_bytes

        # Strict SQLite mode on DB missing action_queue_recommendations fails clearly
        bare_db = tmp_path / "bare.db"
        conn = sqlite3.connect(str(bare_db))
        conn.execute("CREATE TABLE projects (id TEXT PRIMARY KEY)")
        conn.commit()
        conn.close()
        try:
            reconcile_from_sqlite_ro(bare_db, config=_default_cfg(), strict_inputs=True)
            raise AssertionError("Expected ReconciliationInputError on missing snapshot table")
        except ReconciliationInputError as exc:
            assert any("action_queue_recommendations" in item for item in exc.missing_inputs)

    def test_cli_single_batch_missing_input_and_compare_bundles(self, tmp_path: Path, capsys):
        import importlib.util

        cli_path = Path(__file__).resolve().parents[2] / "scripts" / "reconcile_action_queue.py"
        spec = importlib.util.spec_from_file_location("reconcile_action_queue_cli", cli_path)
        assert spec is not None and spec.loader is not None
        cli = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cli)

        # 1. Missing recommendations in bundle -> exit code 2 and explicit missing input message
        bad_bundle = tmp_path / "bad.json"
        bad_bundle.write_text(
            json.dumps(
                {
                    "window_start": T0.isoformat(),
                    "window_end": (T0 + timedelta(days=7)).isoformat(),
                    "interactions": [],
                    "roi_outcomes": [],
                }
            ),
            encoding="utf-8",
        )
        rc_bad = cli.main(["--bundle", str(bad_bundle), "--format", "json"])
        captured_bad = capsys.readouterr()
        assert rc_bad == 2
        err_payload = json.loads(captured_bad.err)
        assert err_payload["ok"] is False
        assert any("recommendations" in m for m in err_payload["error"]["missing_inputs"])

        # 2. Valid before/after bundles -> --compare returns exit code 0 and 'improved'
        before_bundle = tmp_path / "before.json"
        after_bundle = tmp_path / "after.json"
        rec_b = T0 + timedelta(days=1)
        rec_a = T0 + timedelta(days=8)
        before_bundle.write_text(
            json.dumps(
                {
                    "window_start": T0.isoformat(),
                    "window_end": (T0 + timedelta(days=7)).isoformat(),
                    "observation_cutoff": (T0 + timedelta(days=14)).isoformat(),
                    "observation_days": 7,
                    "dedup_scope": "window",
                    "recommendations": [
                        _rec(
                            f"cb-{i}",
                            rec_at=rec_b,
                            project_source="defillama",
                            evidence_snapshot=(
                                _active_snapshot(ends_at=rec_b - timedelta(hours=1), checked_at=rec_b)
                                if i < 6
                                else _active_snapshot(checked_at=rec_b)
                            ),
                        )
                        for i in range(12)
                    ],
                    "interactions": [],
                    "roi_outcomes": [],
                }
            ),
            encoding="utf-8",
        )
        after_bundle.write_text(
            json.dumps(
                {
                    "window_start": (T0 + timedelta(days=7)).isoformat(),
                    "window_end": (T0 + timedelta(days=14)).isoformat(),
                    "observation_cutoff": (T0 + timedelta(days=21)).isoformat(),
                    "observation_days": 7,
                    "dedup_scope": "window",
                    "recommendations": [
                        _rec(
                            f"ca-{i}",
                            rec_at=rec_a,
                            project_source="defillama",
                            evidence_snapshot=(
                                _active_snapshot(ends_at=rec_a - timedelta(hours=1), checked_at=rec_a)
                                if i < 1
                                else _active_snapshot(checked_at=rec_a)
                            ),
                        )
                        for i in range(12)
                    ],
                    "interactions": [],
                    "roi_outcomes": [],
                }
            ),
            encoding="utf-8",
        )
        rc_cmp = cli.main(
            [
                "--compare",
                "--before-bundle",
                str(before_bundle),
                "--after-bundle",
                str(after_bundle),
                "--target-breakpoint",
                "entry_expired",
                "--format",
                "json",
            ]
        )
        captured_cmp = capsys.readouterr()
        assert rc_cmp == 0
        cmp_out = json.loads(captured_cmp.out)
        assert cmp_out["verdict"] == "improved"
        assert cmp_out["before"]["next_step_count"] == 6
        assert cmp_out["after"]["next_step_count"] == 11
        assert cmp_out["delta"]["next_step_count"] == 5
