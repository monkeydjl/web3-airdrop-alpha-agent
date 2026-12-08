"""Same-batch real recommendation reconciliation, breakpoint selection, and retest engine.

Read-only analytics layer for answering one verifiable question on a fixed batch
of emitted "Today's Actions" recommendations:
which single step causes the largest number of evidenced, fixable drop-offs?

Design principles (user-confirmed 2026-12-08):
- Never alters scoring, weights, curation gates, or backfill writes.
- Uses actually emitted real recommendations as the batch denominator (never
  reconstructs historical queues from current state or participated items).
- Excludes backtest / historical_backfill records from both denominator and outcomes.
- Default dedup unit: (normalized_user_id, project_id, task_id) across the
  entire observation window.
- Default window & per-item observation duration: 7 days.
- Loss = count of evidenced, first fixable drop-offs (active skips and pending
  or late settlements are NOT losses).
- Concentration gate: min_comparable_samples=10, min_concentration_ratio=0.60,
  min_lead_count=2, plus worst-case unknown sensitivity check.
"""

from __future__ import annotations

import csv
import json
import sqlite3
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal

from app.services.project_signals import evidence_time, parse_meta, valid_evidence_url
from app.services.user_scope import DEFAULT_USER

DedupScope = Literal["window", "day"]
BreakpointKind = Literal["entry_expired", "backfill_broken"]

_BACKTEST_SOURCES = frozenset({"historical_backfill", "backtest"})
_EXPIRED_CAMPAIGN_STATUSES = frozenset({"ended", "expired", "closed", "inactive", "cancelled", "canceled"})
_TERMINAL_INTERACTION_OUTCOMES = frozenset({"airdropped", "not_airdropped", "profit", "loss", "breakeven"})
_SETTLED_META_OUTCOMES = frozenset({"airdropped", "not_airdropped", "campaign_ended", "token_launched"})
_SETTLED_ROI_EVENTS = frozenset({"airdrop_received", "airdrop_missed", "campaign_ended", "token_launched"})
_BACKFILL_ROI_EVENTS = frozenset({"airdrop_received", "airdrop_missed"})


class ReconciliationInputError(ValueError):
    """Structured error naming exactly which required reconciliation inputs are missing or unreadable."""

    def __init__(self, missing_inputs: Sequence[str], message: str | None = None) -> None:
        self.missing_inputs: tuple[str, ...] = tuple(missing_inputs)
        default_msg = "缺少或无法读取必要对账输入：" + "、".join(self.missing_inputs)
        self.message = message or default_msg
        super().__init__(self.message)

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": "MISSING_RECONCILIATION_INPUT",
            "message": self.message,
            "missing_inputs": list(self.missing_inputs),
        }


@dataclass(frozen=True)
class ReconciliationConfig:
    """Confirmed methodology parameters for a single reconciliation batch."""

    window_start: datetime
    window_end: datetime
    observation_cutoff: datetime | None = None
    observation_days: int = 7
    dedup_scope: DedupScope = "window"
    min_comparable_samples: int = 10
    min_concentration_ratio: float = 0.60
    min_lead_count: int = 2
    composition_shift_threshold: float = 0.35
    source_shift_threshold: float = 0.35
    valid_volume_drop_ratio: float = 0.50

    def __post_init__(self) -> None:
        if self.window_end <= self.window_start:
            raise ValueError("window_end must be strictly after window_start")
        if self.observation_days <= 0:
            raise ValueError("observation_days must be positive")
        if not 0.0 < self.min_concentration_ratio <= 1.0:
            raise ValueError("min_concentration_ratio must be in (0, 1]")
        if self.min_lead_count < 1:
            raise ValueError("min_lead_count must be >= 1")
        if not 0.0 < self.composition_shift_threshold <= 1.0:
            raise ValueError("composition_shift_threshold must be in (0, 1]")
        if not 0.0 < self.source_shift_threshold <= 1.0:
            raise ValueError("source_shift_threshold must be in (0, 1]")
        if not 0.0 < self.valid_volume_drop_ratio <= 1.0:
            raise ValueError("valid_volume_drop_ratio must be in (0, 1]")

    @property
    def effective_cutoff(self) -> datetime:
        if self.observation_cutoff is not None:
            return _ensure_utc(self.observation_cutoff)
        return _ensure_utc(self.window_end) + timedelta(days=self.observation_days)

    @property
    def window_days(self) -> float:
        delta = _ensure_utc(self.window_end) - _ensure_utc(self.window_start)
        return round(delta.total_seconds() / 86400.0, 4)


@dataclass(frozen=True)
class ReconciledItem:
    """Single deduplicated recommendation traced through entry, participation, and backfill."""

    dedup_key: str
    user_id: str
    project_id: str
    project_name: str | None
    task_id: str
    task_title: str | None
    category: str | None
    stage_at_rec: str | None
    project_source: str | None
    entry_url: str | None
    recommended_at: str
    item_observation_deadline: str
    observation_complete: bool
    emission_count: int

    executable_status: Literal["executable", "expired_at_recommendation", "not_yet_started", "unknown"]
    executable_evidence: str

    participation_status: Literal["participated", "active_skip", "not_participated", "unknown"]
    participation_linkage: Literal["linked", "ambiguous", "missing_linkage", "none"]
    interaction_id: int | None

    settlement_status: Literal[
        "settled_within_window",
        "pending_settlement",
        "late_settlement",
        "unknown",
        "not_applicable",
    ]
    settlement_evidence: str

    backfill_status: Literal[
        "backfilled",
        "backfill_missing",
        "backfill_unlinked",
        "backfill_failed",
        "pending_settlement",
        "unknown",
        "not_applicable",
    ]
    backfill_evidence: str

    first_fixable_breakpoint: BreakpointKind | None
    unknown_could_be: BreakpointKind | None
    unknown_could_be_reasons: tuple[BreakpointKind, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "dedup_key": self.dedup_key,
            "user_id": self.user_id,
            "project_id": self.project_id,
            "project_name": self.project_name,
            "task_id": self.task_id,
            "task_title": self.task_title,
            "category": self.category,
            "stage_at_rec": self.stage_at_rec,
            "project_source": self.project_source,
            "entry_url": self.entry_url,
            "recommended_at": self.recommended_at,
            "item_observation_deadline": self.item_observation_deadline,
            "observation_complete": self.observation_complete,
            "emission_count": self.emission_count,
            "executable_status": self.executable_status,
            "executable_evidence": self.executable_evidence,
            "participation_status": self.participation_status,
            "participation_linkage": self.participation_linkage,
            "interaction_id": self.interaction_id,
            "settlement_status": self.settlement_status,
            "settlement_evidence": self.settlement_evidence,
            "backfill_status": self.backfill_status,
            "backfill_evidence": self.backfill_evidence,
            "first_fixable_breakpoint": self.first_fixable_breakpoint,
            "unknown_could_be": self.unknown_could_be,
            "unknown_could_be_reasons": list(self.unknown_could_be_reasons),
        }


@dataclass(frozen=True)
class StepRatio:
    numerator: int
    denominator: int
    unknown_count: int
    rate: float | None
    rate_display: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "numerator": self.numerator,
            "denominator": self.denominator,
            "unknown_count": self.unknown_count,
            "rate": self.rate,
            "rate_display": self.rate_display,
        }


@dataclass(frozen=True)
class BreakpointDecision:
    selected_breakpoint: BreakpointKind | None
    decision_reason: str
    fixable_loss_counts: dict[str, int]
    unknown_counts_by_breakpoint: dict[str, int]
    total_fixable_losses: int
    total_unknown_items: int
    top_concentration_ratio: float | None
    lead_over_second: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "selected_breakpoint": self.selected_breakpoint,
            "decision_reason": self.decision_reason,
            "fixable_loss_counts": dict(self.fixable_loss_counts),
            "unknown_counts_by_breakpoint": dict(self.unknown_counts_by_breakpoint),
            "total_fixable_losses": self.total_fixable_losses,
            "total_unknown_items": self.total_unknown_items,
            "top_concentration_ratio": self.top_concentration_ratio,
            "lead_over_second": self.lead_over_second,
        }


@dataclass(frozen=True)
class ReconciliationReport:
    window_start: str
    window_end: str
    observation_cutoff: str
    window_days: float
    observation_days: int
    dedup_scope: DedupScope
    observation_complete: bool
    items: tuple[ReconciledItem, ...]
    executable_step: StepRatio
    participation_step: StepRatio
    backfill_step: StepRatio
    active_skip_count: int
    pending_settlement_count: int
    late_settlement_count: int
    decision: BreakpointDecision
    diagnostics: dict[str, Any] = field(default_factory=dict)
    source_breakdown: dict[str, dict[str, Any]] = field(default_factory=dict)
    earliest_comparable_at: str | None = None

    @property
    def total_recommendations(self) -> int:
        return len(self.items)

    def to_dict(self) -> dict[str, Any]:
        return {
            "window_start": self.window_start,
            "window_end": self.window_end,
            "observation_cutoff": self.observation_cutoff,
            "window_days": self.window_days,
            "observation_days": self.observation_days,
            "dedup_scope": self.dedup_scope,
            "observation_complete": self.observation_complete,
            "earliest_comparable_at": self.earliest_comparable_at,
            "total_recommendations": self.total_recommendations,
            "source_breakdown": dict(self.source_breakdown),
            "funnel": {
                "executable_over_total": self.executable_step.to_dict(),
                "participated_over_executable": self.participation_step.to_dict(),
                "backfilled_over_engaged_settled": self.backfill_step.to_dict(),
                "active_skip_count": self.active_skip_count,
                "pending_settlement_count": self.pending_settlement_count,
                "late_settlement_count": self.late_settlement_count,
            },
            "decision": self.decision.to_dict(),
            "diagnostics": dict(self.diagnostics),
            "items": [item.to_dict() for item in self.items],
        }


def _ensure_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _parse_ts(value: Any) -> datetime | None:
    """Parse ISO timestamps or SQLite YYYY-MM-DD[ HH:MM:SS] strings into UTC datetimes."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return _ensure_utc(value)
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    if len(text) == 10 and text[4] == "-" and text[7] == "-":
        try:
            return datetime.fromisoformat(text).replace(tzinfo=UTC)
        except ValueError:
            return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        return _ensure_utc(parsed)
    except ValueError:
        return None


def _normalize_user_id(user_id: Any) -> str:
    if user_id is None:
        return DEFAULT_USER
    text = str(user_id).strip()
    if not text or text == "anonymous":
        return DEFAULT_USER
    return text


def _is_backtest_row(row: Mapping[str, Any]) -> bool:
    source = str(row.get("source") or row.get("project_source") or "").strip().lower()
    uid = str(row.get("user_id") or "").strip().lower()
    return source in _BACKTEST_SOURCES or uid in _BACKTEST_SOURCES


def _make_ratio(numerator: int, denominator: int, unknown_count: int) -> StepRatio:
    if denominator <= 0:
        return StepRatio(
            numerator=numerator,
            denominator=0,
            unknown_count=unknown_count,
            rate=None,
            rate_display="不适用",
        )
    rate = round(numerator / denominator, 4)
    return StepRatio(
        numerator=numerator,
        denominator=denominator,
        unknown_count=unknown_count,
        rate=rate,
        rate_display=f"{rate * 100:.1f}%",
    )


def _evaluate_entry_status(
    rec: Mapping[str, Any],
    rec_time: datetime,
) -> tuple[Literal["executable", "expired_at_recommendation", "not_yet_started", "unknown"], str]:
    """Classify entry executability strictly using evidence valid AT recommendation time.

    Never infer pre-recommendation expiry from a single transient access error or
    a post-hoc closure occurring after rec_time.
    """
    manual_check = rec.get("entry_check")
    if isinstance(manual_check, Mapping):
        verdict = str(manual_check.get("status") or "").strip().lower()
        checked_at = _parse_ts(manual_check.get("checked_at"))
        ended_at = _parse_ts(manual_check.get("ended_at"))
        evidence_note = str(manual_check.get("evidence") or verdict or "manual_check")
        if verdict == "temp_unavailable":
            return "unknown", f"temporary_access_error_not_expired:{evidence_note}"
        if verdict == "executable":
            return "executable", f"manual_verified_executable:{evidence_note}"
        if verdict == "expired_at_recommendation":
            if ended_at is not None and ended_at > rec_time:
                # Expired AFTER recommendation -> valid at recommendation time unless proven otherwise
                return "unknown", f"ended_after_recommendation_not_pre_expired:{ended_at.isoformat()}"
            if ended_at is not None and ended_at <= rec_time:
                return "expired_at_recommendation", f"manual_verified_expired_at:{ended_at.isoformat()}"
            if checked_at is not None and checked_at <= rec_time:
                return "expired_at_recommendation", f"manual_checked_expired_at_rec:{evidence_note}"
            # Post-hoc observation with no pre-recommendation expiry timestamp cannot prove expiry at rec_time
            return "unknown", f"post_hoc_expiry_without_pre_rec_proof:{evidence_note}"
        if verdict == "expired_after_recommendation":
            return "executable", f"valid_at_rec_ended_later:{evidence_note}"

    snapshot = parse_meta(rec.get("evidence_snapshot"))
    if not snapshot:
        return "unknown", "missing_evidence_snapshot"

    if snapshot.get("site_alive") is False:
        checked_at = _parse_ts(snapshot.get("site_checked_at"))
        http_status = snapshot.get("site_http_status")
        # Single 5xx/timeout/429 is temporary, not proof of permanent expiry.
        if http_status in (408, 429, 500, 502, 503, 504, None):
            return "unknown", f"temporary_or_unverified_site_error(status={http_status})"
        if checked_at is not None and checked_at <= rec_time and http_status in (404, 410):
            return "expired_at_recommendation", f"site_dead_at_rec(status={http_status})"
        return "unknown", f"site_unavailable_without_rec_time_proof(status={http_status})"

    raw_evidence = snapshot.get("curation_evidence")
    campaigns = [
        item
        for item in (raw_evidence if isinstance(raw_evidence, list) else [])
        if isinstance(item, Mapping) and item.get("kind") == "campaign" and valid_evidence_url(item.get("url"))
    ]
    if not campaigns:
        return "unknown", "no_campaign_evidence_in_snapshot"

    has_active_valid = False
    has_expired_at_rec = False
    has_not_started = False
    expired_reasons: list[str] = []

    for camp in campaigns:
        status = str(camp.get("status") or "").strip().lower()
        starts = evidence_time(camp.get("starts_at"))
        ends = evidence_time(camp.get("ends_at"))
        checked = evidence_time(camp.get("checked_at"))

        if status in _EXPIRED_CAMPAIGN_STATUSES:
            if (ends is not None and ends <= rec_time) or (checked is not None and checked <= rec_time):
                has_expired_at_rec = True
                expired_reasons.append(f"campaign_status={status}")
            continue

        if ends is not None and ends <= rec_time:
            has_expired_at_rec = True
            expired_reasons.append(f"campaign_ended_at={ends.isoformat()}")
            continue

        if starts is not None and starts > rec_time:
            has_not_started = True
            continue

        if status == "active":
            has_active_valid = True

    if has_active_valid:
        return "executable", "active_campaign_evidence_valid_at_rec"
    if has_expired_at_rec:
        return "expired_at_recommendation", ";".join(expired_reasons)
    if has_not_started:
        return "not_yet_started", "campaign_not_started_at_rec"
    return "unknown", "campaign_evidence_inconclusive"


def _match_interaction(
    rec: Mapping[str, Any],
    rec_time: datetime,
    item_cutoff: datetime,
    *,
    same_project_rec_count: int,
    user_project_interactions: Sequence[Mapping[str, Any]],
) -> tuple[
    Literal["participated", "not_participated", "unknown"],
    Literal["linked", "ambiguous", "missing_linkage", "none"],
    Mapping[str, Any] | None,
]:
    """Match an emitted recommendation to its real participation interaction within [rec_time, item_cutoff]."""
    in_window: list[tuple[datetime, Mapping[str, Any]]] = []
    for inter in user_project_interactions:
        ts = _parse_ts(inter.get("created_at")) or _parse_ts(inter.get("started_at"))
        if ts is None:
            continue
        if rec_time <= ts <= item_cutoff:
            in_window.append((ts, inter))

    if not in_window:
        return "not_participated", "none", None

    in_window.sort(key=lambda pair: (pair[0], int(pair[1].get("id") or 0)))

    rec_id = rec.get("id")
    task_id = str(rec.get("task_id") or "").strip().lower()
    task_title = str(rec.get("task_title") or rec.get("title") or "").strip().lower()

    # 1. Explicit recommendation_id linkage
    if rec_id is not None:
        for _ts, inter in in_window:
            if inter.get("recommendation_id") == rec_id:
                return "participated", "linked", inter

    # 2. Task-level textual match (activities or note carries task_id / task_title)
    task_matches: list[Mapping[str, Any]] = []
    for _ts, inter in in_window:
        haystack = f"{inter.get('activities') or ''} {inter.get('note') or ''}".lower()
        if (task_id and task_id in haystack) or (task_title and task_title in haystack):
            task_matches.append(inter)
    if len(task_matches) == 1:
        return "participated", "linked", task_matches[0]
    if len(task_matches) > 1:
        return "participated", "linked", task_matches[0]

    # 3. Single recommendation for this (user, project) in window: unambiguous project-level link
    if same_project_rec_count == 1:
        return "participated", "linked", in_window[0][1]

    # 4. Multiple distinct tasks recommended for the same project, interaction lacks task reference
    return "unknown", "ambiguous", None


def _evaluate_settlement_and_backfill(
    rec: Mapping[str, Any],
    interaction: Mapping[str, Any],
    item_cutoff: datetime,
    *,
    project: Mapping[str, Any] | None,
    project_interaction_count: int,
    live_feedback_rows: Sequence[Mapping[str, Any]],
    live_roi_outcomes: Sequence[Mapping[str, Any]],
) -> tuple[
    Literal["settled_within_window", "pending_settlement", "late_settlement", "unknown"],
    str,
    Literal["backfilled", "backfill_missing", "backfill_unlinked", "backfill_failed", "pending_settlement", "unknown"],
    str,
]:
    """Determine whether result should be available by item_cutoff and whether backfill succeeded."""
    # Optional explicit manual settlement/backfill verification record
    settlement_check = rec.get("settlement_check")
    manual_settled_status: str | None = None
    manual_settled_at: datetime | None = None
    manual_settlement_evidence: str | None = None
    if isinstance(settlement_check, Mapping):
        manual_settled_status = str(settlement_check.get("status") or "").strip().lower() or None
        manual_settled_at = _parse_ts(settlement_check.get("settled_at"))
        manual_settlement_evidence = str(settlement_check.get("evidence") or manual_settled_status or "")

    backfill_check = rec.get("backfill_check")
    manual_backfill_error: str | None = None
    if isinstance(backfill_check, Mapping):
        bf_status = str(backfill_check.get("status") or "").strip().lower()
        if bf_status in ("failed", "unlinked", "duplicate_error"):
            manual_backfill_error = str(backfill_check.get("evidence") or bf_status)

    # Check interaction's own live outcome (already linked to this exact interaction row!)
    inter_outcome = str(interaction.get("outcome") or "").strip().lower()
    inter_obs_at = (
        _parse_ts(interaction.get("outcome_observed_at"))
        or _parse_ts(interaction.get("updated_at"))
        or _parse_ts(interaction.get("created_at"))
    )
    has_interaction_terminal = (
        inter_outcome in _TERMINAL_INTERACTION_OUTCOMES or interaction.get("reward_received_usd") is not None
    )
    interaction_backfilled_in_window = (
        has_interaction_terminal and inter_obs_at is not None and inter_obs_at <= item_cutoff
    )

    # Check project-level live feedback/roi_outcomes (strictly non-backtest) within <= item_cutoff
    in_window_feedback = [
        fb
        for fb in live_feedback_rows
        if fb.get("outcome") and (_parse_ts(fb.get("created_at")) or datetime.max.replace(tzinfo=UTC)) <= item_cutoff
    ]
    in_window_roi = [
        ro
        for ro in live_roi_outcomes
        if str(ro.get("event") or "").strip().lower() in _BACKFILL_ROI_EVENTS
        and (_parse_ts(ro.get("recorded_at")) or datetime.max.replace(tzinfo=UTC)) <= item_cutoff
    ]
    in_window_roi_any_settlement = [
        ro
        for ro in live_roi_outcomes
        if str(ro.get("event") or "").strip().lower() in _SETTLED_ROI_EVENTS
        and (_parse_ts(ro.get("recorded_at")) or datetime.max.replace(tzinfo=UTC)) <= item_cutoff
    ]

    # Step A: Determine settlement_status at item_cutoff (confirmed criterion #5)
    settlement_status: Literal["settled_within_window", "pending_settlement", "late_settlement", "unknown"]
    settlement_evidence: str

    if manual_settled_status == "unknown":
        settlement_status = "unknown"
        settlement_evidence = manual_settlement_evidence or "manual_settlement_unknown"
    elif manual_settled_status == "pending":
        settlement_status = "pending_settlement"
        settlement_evidence = manual_settlement_evidence or "manual_pending_settlement"
    elif manual_settled_status == "settled":
        if manual_settled_at is not None and manual_settled_at > item_cutoff:
            settlement_status = "late_settlement"
            settlement_evidence = f"settled_after_observation_cutoff:{manual_settled_at.isoformat()}"
        else:
            settlement_status = "settled_within_window"
            settlement_evidence = manual_settlement_evidence or "manual_settled_within_window"
    else:
        # Derive from project & live outcome records
        settled_ts: datetime | None = None
        settled_src: str | None = None

        if project is not None:
            p_meta = parse_meta(project.get("meta"))
            p_stage = str(project.get("stage") or "").strip().lower()
            p_outcome = str(p_meta.get("outcome") or "").strip().lower()
            p_closed_at = (
                _parse_ts(p_meta.get("settled_at"))
                or _parse_ts(p_meta.get("airdropped_at"))
                or _parse_ts(p_meta.get("ended_at"))
                or _parse_ts(project.get("updated_at"))
            )
            if p_stage == "ended" or p_outcome in _SETTLED_META_OUTCOMES:
                settled_ts = p_closed_at
                settled_src = f"project_stage={p_stage or 'none'},meta_outcome={p_outcome or 'none'}"

        if settled_src is None and interaction_backfilled_in_window:
            settled_ts = inter_obs_at
            settled_src = f"interaction_outcome={inter_outcome}"
        elif settled_src is None and in_window_roi_any_settlement:
            settled_ts = _parse_ts(in_window_roi_any_settlement[0].get("recorded_at"))
            settled_src = f"roi_outcome_event={in_window_roi_any_settlement[0].get('event')}"
        elif settled_src is None and in_window_feedback:
            settled_ts = _parse_ts(in_window_feedback[0].get("created_at"))
            settled_src = f"feedback_outcome={in_window_feedback[0].get('outcome')}"

        if settled_src is not None:
            if settled_ts is not None and settled_ts > item_cutoff:
                settlement_status = "late_settlement"
                settlement_evidence = f"late_settlement({settled_src},at={settled_ts.isoformat()})"
            else:
                settlement_status = "settled_within_window"
                settlement_evidence = settled_src
        elif project is None:
            settlement_status = "unknown"
            settlement_evidence = "missing_project_record"
        else:
            settlement_status = "pending_settlement"
            settlement_evidence = f"project_active(stage={project.get('stage') or 'unknown'})"

    # Step B: If not settled within this observation window, never count as backfill loss
    if settlement_status in ("pending_settlement", "late_settlement"):
        return settlement_status, settlement_evidence, "pending_settlement", "not_yet_settled_in_window"
    if settlement_status == "unknown":
        return settlement_status, settlement_evidence, "unknown", "settlement_status_unknown"

    # Step C: Settled within window -> check whether backfill succeeded and is cleanly linked
    if manual_backfill_error is not None:
        return settlement_status, settlement_evidence, "backfill_failed", f"backfill_error:{manual_backfill_error}"

    if interaction_backfilled_in_window:
        return (
            settlement_status,
            settlement_evidence,
            "backfilled",
            f"interaction_id={interaction.get('id')},outcome={inter_outcome}",
        )

    # Project-level live outcome exists (feedback or manual roi_outcomes)
    if in_window_roi or in_window_feedback:
        if project_interaction_count > 1:
            # Multiple participations on the same project cannot be uniquely linked to a
            # project-level feedback/roi row when the interaction row itself is still pending.
            # Per confirmed rule: non-unique settlement linkage is classified as unknown,
            # never as a confirmed backfill failure or confirmed backfill success.
            return (
                settlement_status,
                settlement_evidence,
                "unknown",
                "ambiguous_settlement_linkage:multi_participation_project_level_outcome_only",
            )
        distinct_roi_events = {str(r.get("event") or "").strip().lower() for r in in_window_roi}
        distinct_fb_outcomes = {str(f.get("outcome") or "").strip().lower() for f in in_window_feedback}
        if len(distinct_roi_events) > 1 or len(distinct_fb_outcomes) > 1:
            return (
                settlement_status,
                settlement_evidence,
                "unknown",
                "ambiguous_settlement_linkage:conflicting_outcome_records",
            )
        if in_window_roi:
            return (
                settlement_status,
                settlement_evidence,
                "backfilled",
                f"roi_outcome_id={in_window_roi[0].get('id')},event={in_window_roi[0].get('event')}",
            )
        return (
            settlement_status,
            settlement_evidence,
            "backfilled",
            f"feedback_id={in_window_feedback[0].get('id')},outcome={in_window_feedback[0].get('outcome')}",
        )

    # Settled within observation window, yet no live backfill exists for this participation
    return settlement_status, settlement_evidence, "backfill_missing", "settled_without_linked_live_backfill"


def select_breakpoint(
    items: Sequence[ReconciledItem],
    *,
    min_comparable_samples: int = 10,
    min_concentration_ratio: float = 0.60,
    min_lead_count: int = 2,
) -> BreakpointDecision:
    """Select at most ONE fixable breakpoint strictly by evidenced count and robustness gates."""
    loss_counts: dict[str, int] = {"entry_expired": 0, "backfill_broken": 0}
    unknown_counts: dict[str, int] = {"entry_expired": 0, "backfill_broken": 0}
    total_unknowns = 0

    for item in items:
        if item.first_fixable_breakpoint in loss_counts:
            loss_counts[item.first_fixable_breakpoint] += 1
        else:
            reasons = item.unknown_could_be_reasons or (
                (item.unknown_could_be,) if item.unknown_could_be is not None else ()
            )
            counted_any = False
            for reason in reasons:
                if reason in unknown_counts:
                    unknown_counts[reason] += 1
                    counted_any = True
            if counted_any:
                total_unknowns += 1

    total_losses = sum(loss_counts.values())

    ranked = sorted(loss_counts.items(), key=lambda kv: (-kv[1], kv[0]))
    top_reason, top_count = ranked[0]
    second_reason, second_count = ranked[1]
    lead = top_count - second_count
    concentration = round(top_count / total_losses, 4) if total_losses > 0 else None

    if len(items) < min_comparable_samples:
        return BreakpointDecision(
            selected_breakpoint=None,
            decision_reason="insufficient_sample_size",
            fixable_loss_counts=loss_counts,
            unknown_counts_by_breakpoint=unknown_counts,
            total_fixable_losses=total_losses,
            total_unknown_items=total_unknowns,
            top_concentration_ratio=concentration,
            lead_over_second=lead,
        )

    if total_losses == 0:
        return BreakpointDecision(
            selected_breakpoint=None,
            decision_reason="no_fixable_loss",
            fixable_loss_counts=loss_counts,
            unknown_counts_by_breakpoint=unknown_counts,
            total_fixable_losses=0,
            total_unknown_items=total_unknowns,
            top_concentration_ratio=None,
            lead_over_second=0,
        )

    if top_count == second_count:
        return BreakpointDecision(
            selected_breakpoint=None,
            decision_reason="tied_causes",
            fixable_loss_counts=loss_counts,
            unknown_counts_by_breakpoint=unknown_counts,
            total_fixable_losses=total_losses,
            total_unknown_items=total_unknowns,
            top_concentration_ratio=concentration,
            lead_over_second=0,
        )

    if concentration is None or concentration < min_concentration_ratio or lead < min_lead_count:
        return BreakpointDecision(
            selected_breakpoint=None,
            decision_reason="insufficient_concentration",
            fixable_loss_counts=loss_counts,
            unknown_counts_by_breakpoint=unknown_counts,
            total_fixable_losses=total_losses,
            total_unknown_items=total_unknowns,
            top_concentration_ratio=concentration,
            lead_over_second=lead,
        )

    # Worst-case unknown sensitivity check: if unknowns that could belong to the
    # runner-up would tie or overtake the top cause, refuse to pick a fix point.
    adversarial_unknowns = unknown_counts.get(second_reason, 0)
    if second_count + adversarial_unknowns >= top_count:
        return BreakpointDecision(
            selected_breakpoint=None,
            decision_reason="unknowns_could_flip_ranking",
            fixable_loss_counts=loss_counts,
            unknown_counts_by_breakpoint=unknown_counts,
            total_fixable_losses=total_losses,
            total_unknown_items=total_unknowns,
            top_concentration_ratio=concentration,
            lead_over_second=lead,
        )

    selected: BreakpointKind = "entry_expired" if top_reason == "entry_expired" else "backfill_broken"
    return BreakpointDecision(
        selected_breakpoint=selected,
        decision_reason="selected",
        fixable_loss_counts=loss_counts,
        unknown_counts_by_breakpoint=unknown_counts,
        total_fixable_losses=total_losses,
        total_unknown_items=total_unknowns,
        top_concentration_ratio=concentration,
        lead_over_second=lead,
    )


def reconcile_batch(
    *,
    recommendations: Sequence[Mapping[str, Any]],
    interactions: Sequence[Mapping[str, Any]] = (),
    skips: Sequence[Mapping[str, Any]] = (),
    feedback_rows: Sequence[Mapping[str, Any]] = (),
    roi_outcomes: Sequence[Mapping[str, Any]] = (),
    projects_by_id: Mapping[str, Mapping[str, Any]] | None = None,
    config: ReconciliationConfig,
) -> ReconciliationReport:
    """Reconcile one fixed-window batch of real emitted recommendations end-to-end."""
    window_start = _ensure_utc(config.window_start)
    window_end = _ensure_utc(config.window_end)
    global_cutoff = config.effective_cutoff
    projects_map = projects_by_id or {}

    excluded_out_of_window = 0
    excluded_backtest_recs = 0
    excluded_invalid_recs = 0

    in_window_recs: list[tuple[datetime, str, str, str, int, Mapping[str, Any]]] = []
    for idx, rec in enumerate(recommendations):
        pid = str(rec.get("project_id") or "").strip()
        tid = str(rec.get("task_id") or "").strip()
        rec_ts = _parse_ts(rec.get("recommended_at"))
        if not pid or not tid or rec_ts is None:
            excluded_invalid_recs += 1
            continue
        proj = projects_map.get(pid)
        if _is_backtest_row(rec) or (proj is not None and _is_backtest_row(proj)):
            excluded_backtest_recs += 1
            continue
        if not (window_start <= rec_ts < window_end):
            excluded_out_of_window += 1
            continue
        uid = _normalize_user_id(rec.get("user_id"))
        rec_id_sort = int(rec.get("id") or idx)
        in_window_recs.append((rec_ts, uid, pid, tid, rec_id_sort, rec))

    # Deterministic order regardless of input row order
    in_window_recs.sort(key=lambda t: (t[0], t[1], t[2], t[3], t[4]))

    # Deduplicate by confirmed unit: default (user_id, project_id, task_id) across window
    deduped: dict[str, tuple[datetime, Mapping[str, Any], int]] = {}
    duplicate_emissions = 0
    for rec_ts, uid, pid, tid, _rid, rec in in_window_recs:
        dkey = f"{uid}|{pid}|{tid}|{rec_ts.date().isoformat()}" if config.dedup_scope == "day" else f"{uid}|{pid}|{tid}"
        if dkey in deduped:
            first_ts, first_rec, count = deduped[dkey]
            deduped[dkey] = (first_ts, first_rec, count + 1)
            duplicate_emissions += 1
        else:
            deduped[dkey] = (rec_ts, rec, 1)

    # Count how many deduplicated tasks exist per (user, project) in this batch
    tasks_per_user_project: Counter[tuple[str, str]] = Counter()
    for _dkey, (_ts, rec, _cnt) in deduped.items():
        tasks_per_user_project[(_normalize_user_id(rec.get("user_id")), str(rec["project_id"]))] += 1

    # Index live interactions, skips, live feedback, and live roi_outcomes
    interactions_by_up: dict[tuple[str, str], list[Mapping[str, Any]]] = {}
    for inter in interactions:
        if _is_backtest_row(inter):
            continue
        pid = str(inter.get("project_id") or "").strip()
        if not pid:
            continue
        key = (_normalize_user_id(inter.get("user_id")), pid)
        interactions_by_up.setdefault(key, []).append(inter)

    skips_by_up: dict[tuple[str, str], list[datetime]] = {}
    for sk in skips:
        pid = str(sk.get("project_id") or "").strip()
        if not pid:
            continue
        key = (_normalize_user_id(sk.get("user_id")), pid)
        ts = _parse_ts(sk.get("created_at"))
        skips_by_up.setdefault(key, []).append(ts or window_start)

    feedback_by_up: dict[tuple[str, str], list[Mapping[str, Any]]] = {}
    excluded_backtest_outcomes = 0
    for fb in feedback_rows:
        if _is_backtest_row(fb):
            excluded_backtest_outcomes += 1
            continue
        pid = str(fb.get("project_id") or "").strip()
        if not pid:
            continue
        key = (_normalize_user_id(fb.get("user_id")), pid)
        feedback_by_up.setdefault(key, []).append(fb)

    roi_by_up: dict[tuple[str, str], list[Mapping[str, Any]]] = {}
    for ro in roi_outcomes:
        if _is_backtest_row(ro):
            excluded_backtest_outcomes += 1
            continue
        pid = str(ro.get("project_id") or "").strip()
        if not pid:
            continue
        key = (_normalize_user_id(ro.get("user_id")), pid)
        roi_by_up.setdefault(key, []).append(ro)

    reconciled_items: list[ReconciledItem] = []

    for dkey, (rec_ts, rec, emission_count) in sorted(deduped.items(), key=lambda kv: (kv[1][0], kv[0])):
        uid = _normalize_user_id(rec.get("user_id"))
        pid = str(rec["project_id"])
        tid = str(rec["task_id"])
        proj = projects_map.get(pid)

        per_item_deadline = rec_ts + timedelta(days=config.observation_days)
        effective_item_cutoff = min(global_cutoff, per_item_deadline)
        obs_complete = global_cutoff >= per_item_deadline

        # Step 1: Executability at recommendation time
        exec_status, exec_evidence = _evaluate_entry_status(rec, rec_ts)

        # Step 2: Participation / Active Skip
        up_key = (uid, pid)
        user_proj_interactions = interactions_by_up.get(up_key, [])
        matched_part_status, part_linkage, matched_interaction = _match_interaction(
            rec,
            rec_ts,
            effective_item_cutoff,
            same_project_rec_count=tasks_per_user_project[up_key],
            user_project_interactions=user_proj_interactions,
        )
        part_status: Literal["participated", "active_skip", "not_participated", "unknown"] = matched_part_status

        if part_status == "not_participated":
            user_skipped_flag = bool(rec.get("user_skipped"))
            skip_times = skips_by_up.get(up_key, [])
            has_skip_in_window = any(rec_ts <= st <= effective_item_cutoff for st in skip_times)
            if user_skipped_flag or has_skip_in_window:
                part_status = "active_skip"

        # Step 3: Settlement & Backfill (only for participated items)
        settlement_status: Literal[
            "settled_within_window",
            "pending_settlement",
            "late_settlement",
            "unknown",
            "not_applicable",
        ] = "not_applicable"
        settlement_evidence = "not_participated"
        backfill_status: Literal[
            "backfilled",
            "backfill_missing",
            "backfill_unlinked",
            "backfill_failed",
            "pending_settlement",
            "unknown",
            "not_applicable",
        ] = "not_applicable"
        backfill_evidence = "not_participated"

        if part_status == "participated" and matched_interaction is not None:
            # Count distinct interactions for this (user, project) up to item_cutoff
            project_inter_count = sum(
                1
                for it in user_proj_interactions
                if (_parse_ts(it.get("created_at")) or _parse_ts(it.get("started_at")) or rec_ts)
                <= effective_item_cutoff
            )
            (
                settlement_status,
                settlement_evidence,
                backfill_status,
                backfill_evidence,
            ) = _evaluate_settlement_and_backfill(
                rec,
                matched_interaction,
                effective_item_cutoff,
                project=proj,
                project_interaction_count=project_inter_count,
                live_feedback_rows=feedback_by_up.get(up_key, []),
                live_roi_outcomes=roi_by_up.get(up_key, []),
            )

        # Step 4: Assign AT MOST ONE first fixable breakpoint (strict funnel order)
        first_bp: BreakpointKind | None = None
        unknown_reasons: list[BreakpointKind] = []

        if exec_status == "expired_at_recommendation":
            first_bp = "entry_expired"
        elif (
            part_status == "participated"
            and settlement_status == "settled_within_window"
            and backfill_status in ("backfill_missing", "backfill_unlinked", "backfill_failed")
        ):
            first_bp = "backfill_broken"
        else:
            if exec_status == "unknown":
                unknown_reasons.append("entry_expired")
            if part_status == "unknown" or (
                part_status == "participated" and (settlement_status == "unknown" or backfill_status == "unknown")
            ):
                unknown_reasons.append("backfill_broken")

        unknown_bucket: BreakpointKind | None = unknown_reasons[0] if unknown_reasons else None
        raw_source = str(
            rec.get("project_source") or rec.get("source") or (proj.get("source") if proj else "") or ""
        ).strip()

        reconciled_items.append(
            ReconciledItem(
                dedup_key=dkey,
                user_id=uid,
                project_id=pid,
                project_name=str(rec.get("project_name") or (proj.get("name") if proj else "") or "") or None,
                task_id=tid,
                task_title=str(rec.get("task_title") or rec.get("title") or "") or None,
                category=str(rec.get("category") or "") or None,
                stage_at_rec=str(rec.get("stage") or (proj.get("stage") if proj else "") or "") or None,
                project_source=raw_source or None,
                entry_url=str(rec.get("entry_url") or rec.get("link") or (proj.get("url") if proj else "") or "")
                or None,
                recommended_at=rec_ts.isoformat(),
                item_observation_deadline=per_item_deadline.isoformat(),
                observation_complete=obs_complete,
                emission_count=emission_count,
                executable_status=exec_status,
                executable_evidence=exec_evidence,
                participation_status=part_status,
                participation_linkage=part_linkage,
                interaction_id=(
                    int(matched_interaction["id"])
                    if matched_interaction is not None and matched_interaction.get("id") is not None
                    else None
                ),
                settlement_status=settlement_status,
                settlement_evidence=settlement_evidence,
                backfill_status=backfill_status,
                backfill_evidence=backfill_evidence,
                first_fixable_breakpoint=first_bp,
                unknown_could_be=unknown_bucket,
                unknown_could_be_reasons=tuple(unknown_reasons),
            )
        )

    total_recs = len(reconciled_items)
    executable_count = sum(1 for i in reconciled_items if i.executable_status == "executable")
    executable_unknown = sum(1 for i in reconciled_items if i.executable_status == "unknown")

    participated_from_executable = sum(
        1 for i in reconciled_items if i.executable_status == "executable" and i.participation_status == "participated"
    )
    participation_unknown = sum(
        1 for i in reconciled_items if i.executable_status == "executable" and i.participation_status == "unknown"
    )
    active_skip_count = sum(1 for i in reconciled_items if i.participation_status == "active_skip")

    engaged_settled = sum(
        1
        for i in reconciled_items
        if i.participation_status == "participated" and i.settlement_status == "settled_within_window"
    )
    backfilled_count = sum(
        1
        for i in reconciled_items
        if i.participation_status == "participated"
        and i.settlement_status == "settled_within_window"
        and i.backfill_status == "backfilled"
    )
    backfill_unknown = sum(
        1
        for i in reconciled_items
        if i.participation_status == "participated"
        and (i.settlement_status == "unknown" or i.backfill_status == "unknown")
    )
    pending_settlement_count = sum(
        1
        for i in reconciled_items
        if i.participation_status == "participated" and i.settlement_status == "pending_settlement"
    )
    late_settlement_count = sum(
        1
        for i in reconciled_items
        if i.participation_status == "participated" and i.settlement_status == "late_settlement"
    )

    decision = select_breakpoint(
        reconciled_items,
        min_comparable_samples=config.min_comparable_samples,
        min_concentration_ratio=config.min_concentration_ratio,
        min_lead_count=config.min_lead_count,
    )

    all_obs_complete = all(i.observation_complete for i in reconciled_items) if reconciled_items else True
    earliest_comparable: str | None = None
    if reconciled_items:
        deadlines = [_parse_ts(i.item_observation_deadline) for i in reconciled_items]
        valid_deadlines = [d for d in deadlines if d is not None]
        if valid_deadlines:
            earliest_comparable = max(valid_deadlines).isoformat()
    else:
        earliest_comparable = (window_end + timedelta(days=config.observation_days)).isoformat()

    source_breakdown = _build_source_breakdown(reconciled_items)

    return ReconciliationReport(
        window_start=window_start.isoformat(),
        window_end=window_end.isoformat(),
        observation_cutoff=global_cutoff.isoformat(),
        window_days=config.window_days,
        observation_days=config.observation_days,
        dedup_scope=config.dedup_scope,
        observation_complete=all_obs_complete,
        items=tuple(reconciled_items),
        executable_step=_make_ratio(executable_count, total_recs, executable_unknown),
        participation_step=_make_ratio(participated_from_executable, executable_count, participation_unknown),
        backfill_step=_make_ratio(backfilled_count, engaged_settled, backfill_unknown),
        active_skip_count=active_skip_count,
        pending_settlement_count=pending_settlement_count,
        late_settlement_count=late_settlement_count,
        decision=decision,
        diagnostics={
            "raw_recommendations_input": len(recommendations),
            "excluded_out_of_window": excluded_out_of_window,
            "excluded_backtest_recommendations": excluded_backtest_recs,
            "excluded_invalid_recommendations": excluded_invalid_recs,
            "duplicate_emissions_collapsed": duplicate_emissions,
            "excluded_backtest_outcomes": excluded_backtest_outcomes,
        },
        source_breakdown=source_breakdown,
        earliest_comparable_at=earliest_comparable,
    )


def _build_source_breakdown(items: Sequence[ReconciledItem]) -> dict[str, dict[str, Any]]:
    """Compute per-source counts and shares; returns empty dict for empty batches (no zero-denominator %)."""
    if not items:
        return {}
    counts = Counter((it.project_source or "unknown") for it in items)
    total = float(len(items))
    ordered = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
    return {
        src: {
            "count": cnt,
            "share": round(cnt / total, 4),
            "share_display": f"{(cnt / total) * 100:.1f}%",
        }
        for src, cnt in ordered
    }


def _distribution_tvd(items_a: Sequence[ReconciledItem], items_b: Sequence[ReconciledItem], attr: str) -> float:
    """Total variation distance between two categorical distributions in [0, 1]."""
    if not items_a or not items_b:
        return 0.0
    ca = Counter(getattr(it, attr) or "unknown" for it in items_a)
    cb = Counter(getattr(it, attr) or "unknown" for it in items_b)
    keys = set(ca) | set(cb)
    na = float(len(items_a))
    nb = float(len(items_b))
    return round(0.5 * sum(abs(ca[k] / na - cb[k] / nb) for k in keys), 4)


def compare_batches(
    before: ReconciliationReport,
    after: ReconciliationReport,
    *,
    target_breakpoint: BreakpointKind,
    min_comparable_samples: int = 10,
    composition_shift_threshold: float = 0.35,
    source_shift_threshold: float | None = None,
    valid_volume_drop_ratio: float = 0.50,
    require_non_decreasing_next_step: bool = True,
) -> dict[str, Any]:
    """Compare two equal-methodology batches on the chosen breakpoint without false positives."""

    def _extract_metrics(report: ReconciliationReport) -> dict[str, Any]:
        drop_count = report.decision.fixable_loss_counts.get(target_breakpoint, 0)
        if target_breakpoint == "entry_expired":
            stage_reached = report.executable_step.denominator
            next_step_count = report.executable_step.numerator
            unknown_count = report.executable_step.unknown_count
        else:
            stage_reached = report.backfill_step.denominator
            next_step_count = report.backfill_step.numerator
            unknown_count = report.backfill_step.unknown_count
        drop_ratio = _make_ratio(drop_count, stage_reached, unknown_count)
        next_ratio = _make_ratio(next_step_count, stage_reached, unknown_count)
        return {
            "total_recommendations": report.total_recommendations,
            "valid_recommendations": report.executable_step.numerator,
            "stage_reached": stage_reached,
            "next_step_count": next_step_count,
            "next_step_rate": next_ratio.rate,
            "next_step_rate_display": next_ratio.rate_display,
            "drop_count": drop_count,
            "drop_rate": drop_ratio.rate,
            "drop_rate_display": drop_ratio.rate_display,
            "unknown_count": unknown_count,
            "total_unknown_items": report.decision.total_unknown_items,
            "source_breakdown": dict(report.source_breakdown),
            "observation_complete": report.observation_complete,
            "earliest_comparable_at": report.earliest_comparable_at,
        }

    b_metrics = _extract_metrics(before)
    a_metrics = _extract_metrics(after)

    effective_source_threshold = (
        composition_shift_threshold if source_shift_threshold is None else source_shift_threshold
    )
    source_shift = _distribution_tvd(before.items, after.items, "project_source")
    category_shift = _distribution_tvd(before.items, after.items, "category")
    stage_shift = _distribution_tvd(before.items, after.items, "stage_at_rec")
    max_composition_shift = max(category_shift, stage_shift)

    drop_rate_delta: float | None = None
    if b_metrics["drop_rate"] is not None and a_metrics["drop_rate"] is not None:
        drop_rate_delta = round(a_metrics["drop_rate"] - b_metrics["drop_rate"], 4)

    next_step_rate_delta: float | None = None
    if b_metrics["next_step_rate"] is not None and a_metrics["next_step_rate"] is not None:
        next_step_rate_delta = round(a_metrics["next_step_rate"] - b_metrics["next_step_rate"], 4)

    methodology_equal = (
        abs(before.window_days - after.window_days) < 1e-6
        and before.observation_days == after.observation_days
        and before.dedup_scope == after.dedup_scope
    )

    incomplete_deadlines = [
        ts
        for r in (before, after)
        if not r.observation_complete
        for ts in [_parse_ts(r.earliest_comparable_at)]
        if ts is not None
    ]
    all_deadlines = [ts for r in (before, after) for ts in [_parse_ts(r.earliest_comparable_at)] if ts is not None]
    earliest_comparable_at = (
        max(incomplete_deadlines).isoformat()
        if incomplete_deadlines
        else (max(all_deadlines).isoformat() if all_deadlines else None)
    )

    warnings: list[str] = []
    incomparable_reasons: list[str] = []
    verdict: str

    if not methodology_equal:
        verdict = "incomparable_methodology"
        incomparable_reasons.append("methodology_mismatch")
        warnings.append("前后两批的窗口长度、观察时长或去重口径不一致，不可直接对比。")
    elif not before.observation_complete or not after.observation_complete:
        verdict = "observation_incomplete"
        incomparable_reasons.append("observation_incomplete")
        deadline_hint = f"（最早可复核截止时间：{earliest_comparable_at}）" if earliest_comparable_at else ""
        warnings.append(f"观察期尚未届满{deadline_hint}，暂延后判断改动效果。")
    elif (
        before.total_recommendations < min_comparable_samples
        or after.total_recommendations < min_comparable_samples
        or b_metrics["stage_reached"] == 0
        or a_metrics["stage_reached"] == 0
    ):
        verdict = "insufficient_sample_size"
        incomparable_reasons.append("insufficient_sample_size")
        warnings.append("可比样本不足或到达该步骤的分母为零，仅报告差异，不判定改动有效。")
    else:
        valid_before = b_metrics["valid_recommendations"]
        valid_after = a_metrics["valid_recommendations"]
        volume_collapsed = (
            (
                b_metrics["total_recommendations"] > 0
                and a_metrics["total_recommendations"]
                < b_metrics["total_recommendations"] * (1.0 - valid_volume_drop_ratio)
            )
            or (valid_before > 0 and valid_after < valid_before * (1.0 - valid_volume_drop_ratio))
            or (
                b_metrics["stage_reached"] > 0
                and a_metrics["stage_reached"] < b_metrics["stage_reached"] * (1.0 - valid_volume_drop_ratio)
            )
        )
        source_shifted = source_shift >= effective_source_threshold
        composition_shifted = max_composition_shift >= composition_shift_threshold
        next_step_decreased = a_metrics["next_step_count"] < b_metrics["next_step_count"]

        if volume_collapsed:
            incomparable_reasons.append("volume_or_denominator_drop")
            warnings.append("推荐总量、有效推荐或目标环节分母大幅下降，仅报告差异，不判定改动有效。")
        if source_shifted:
            incomparable_reasons.append("source_shift_exceeded")
            warnings.append(
                f"来源构成偏移超出约定界限（source TVD={source_shift:.2f} >= {effective_source_threshold:.2f}），"
                "批次不可比，仅报告差异，暂不归因。"
            )
        if composition_shifted:
            incomparable_reasons.append("composition_shift_exceeded")
            warnings.append(
                f"活动构成发生明显变化（category 偏移 {category_shift:.2f}，stage 偏移 {stage_shift:.2f}），"
                "仅报告差异，不判定改动有效。"
            )

        if volume_collapsed or source_shifted or composition_shifted or drop_rate_delta is None:
            verdict = "report_diff_only"
        elif drop_rate_delta < 0:
            if require_non_decreasing_next_step and next_step_decreased:
                incomparable_reasons.append("next_step_count_decreased")
                warnings.append(
                    f"进入下一步的任务绝对数量下降（前批 {b_metrics['next_step_count']} → "
                    f"后批 {a_metrics['next_step_count']}），即使比例上升也不判定改动有效，仅报告差异。"
                )
                verdict = "report_diff_only"
            else:
                # Check whether after-batch unknowns could erase the apparent improvement
                worst_after_rate = (a_metrics["drop_count"] + a_metrics["unknown_count"]) / a_metrics["stage_reached"]
                if worst_after_rate >= b_metrics["drop_rate"]:
                    verdict = "inconclusive_due_to_unknowns"
                    warnings.append("复测批未知项数量足以抵消表观降幅，暂不判定改动有效。")
                else:
                    verdict = "improved"
        elif drop_rate_delta > 0:
            verdict = "regressed"
        else:
            if require_non_decreasing_next_step and next_step_decreased:
                incomparable_reasons.append("next_step_count_decreased")
                warnings.append(
                    f"进入下一步的任务绝对数量下降（前批 {b_metrics['next_step_count']} → "
                    f"后批 {a_metrics['next_step_count']}），仅报告差异，不判定改动有效。"
                )
                verdict = "report_diff_only"
            else:
                verdict = "no_change"

    return {
        "target_breakpoint": target_breakpoint,
        "methodology_equal": methodology_equal,
        "verdict": verdict,
        "earliest_comparable_at": earliest_comparable_at,
        "incomparable_reasons": incomparable_reasons,
        "warnings": warnings,
        "thresholds": {
            "min_comparable_samples": min_comparable_samples,
            "composition_shift_threshold": composition_shift_threshold,
            "source_shift_threshold": effective_source_threshold,
            "valid_volume_drop_ratio": valid_volume_drop_ratio,
        },
        "composition_shift": {
            "source_tvd": source_shift,
            "category_tvd": category_shift,
            "stage_tvd": stage_shift,
        },
        "before": b_metrics,
        "after": a_metrics,
        "delta": {
            "total_recommendations": a_metrics["total_recommendations"] - b_metrics["total_recommendations"],
            "stage_reached": a_metrics["stage_reached"] - b_metrics["stage_reached"],
            "next_step_count": a_metrics["next_step_count"] - b_metrics["next_step_count"],
            "next_step_rate": next_step_rate_delta,
            "drop_count": a_metrics["drop_count"] - b_metrics["drop_count"],
            "drop_rate": drop_rate_delta,
            "valid_recommendations": a_metrics["valid_recommendations"] - b_metrics["valid_recommendations"],
            "unknown_count": a_metrics["unknown_count"] - b_metrics["unknown_count"],
        },
    }


def _read_records_file(path: str | Path, label: str) -> list[dict[str, Any]]:
    """Read a JSON array, JSON object wrapper, JSONL, or CSV file strictly read-only."""
    resolved = Path(path)
    if not resolved.is_file():
        raise ReconciliationInputError([f"{label}（文件不存在：{path}）"])
    try:
        raw = resolved.read_text(encoding="utf-8")
    except OSError as exc:
        raise ReconciliationInputError([f"{label}（无法读取：{exc}）"]) from exc

    suffix = resolved.suffix.lower()
    if suffix == ".csv":
        reader = csv.DictReader(raw.splitlines())
        return [dict(row) for row in reader]

    if suffix == ".jsonl":
        records: list[dict[str, Any]] = []
        for idx, line in enumerate(raw.splitlines(), start=1):
            stripped = line.strip()
            if not stripped:
                continue
            try:
                parsed = json.loads(stripped)
            except json.JSONDecodeError as exc:
                raise ReconciliationInputError([f"{label}（第 {idx} 行 JSON 格式无效）"]) from exc
            if not isinstance(parsed, dict):
                raise ReconciliationInputError([f"{label}（第 {idx} 行必须是对象）"])
            records.append(parsed)
        return records

    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ReconciliationInputError([f"{label}（JSON 格式无效：{exc.msg}）"]) from exc

    if isinstance(parsed, list):
        return [dict(item) for item in parsed if isinstance(item, Mapping)]
    if isinstance(parsed, dict):
        for key in ("items", "records", "rows", "data"):
            if isinstance(parsed.get(key), list):
                return [dict(item) for item in parsed[key] if isinstance(item, Mapping)]
        return [dict(parsed)]
    raise ReconciliationInputError([f"{label}（内容必须是 JSON 数组或对象）"])


def load_sanitized_batch_from_files(
    *,
    bundle_path: str | Path | None = None,
    recommendations_path: str | Path | None = None,
    interactions_path: str | Path | None = None,
    settlements_path: str | Path | None = None,
    feedback_path: str | Path | None = None,
    projects_path: str | Path | None = None,
    skips_path: str | Path | None = None,
    require_settlement_input: bool = True,
) -> dict[str, Any]:
    """Load sanitized real-batch records from a JSON bundle or separate JSON/JSONL/CSV files.

    Strictly read-only; if any required input is missing or unreadable, raises
    ReconciliationInputError enumerating every missing item so the operator can fix and rerun.
    """
    missing: list[str] = []
    bundle: dict[str, Any] = {}

    if bundle_path is not None:
        resolved = Path(bundle_path)
        if not resolved.is_file():
            raise ReconciliationInputError([f"batch_bundle（批次文件不存在：{bundle_path}）"])
        try:
            parsed = json.loads(resolved.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ReconciliationInputError([f"batch_bundle（批次文件无法读取或 JSON 无效：{exc}）"]) from exc
        if not isinstance(parsed, dict):
            raise ReconciliationInputError(["batch_bundle（批次文件根节点必须是 JSON 对象）"])
        bundle = parsed

    recs: list[dict[str, Any]] | None = None
    if recommendations_path is not None:
        try:
            recs = _read_records_file(recommendations_path, "recommendations（推荐快照）")
        except ReconciliationInputError as exc:
            missing.extend(exc.missing_inputs)
    elif "recommendations" in bundle and isinstance(bundle["recommendations"], list):
        recs = [dict(r) for r in bundle["recommendations"] if isinstance(r, Mapping)]
    else:
        missing.append("recommendations（脱敏推荐快照）")

    interactions: list[dict[str, Any]] | None = None
    if interactions_path is not None:
        try:
            interactions = _read_records_file(interactions_path, "interactions（参与记录）")
        except ReconciliationInputError as exc:
            missing.extend(exc.missing_inputs)
    elif "interactions" in bundle and isinstance(bundle["interactions"], list):
        interactions = [dict(r) for r in bundle["interactions"] if isinstance(r, Mapping)]
    else:
        missing.append("interactions（对应参与记录）")

    roi_outcomes: list[dict[str, Any]] = []
    feedback_rows: list[dict[str, Any]] = []
    projects_by_id: dict[str, dict[str, Any]] = {}
    skips: list[dict[str, Any]] = []
    has_settlement_source = False

    if settlements_path is not None:
        try:
            roi_outcomes = _read_records_file(settlements_path, "settlements（结算记录）")
            has_settlement_source = True
        except ReconciliationInputError as exc:
            missing.extend(exc.missing_inputs)
    elif "roi_outcomes" in bundle and isinstance(bundle["roi_outcomes"], list):
        roi_outcomes = [dict(r) for r in bundle["roi_outcomes"] if isinstance(r, Mapping)]
        has_settlement_source = True
    elif "settlements" in bundle and isinstance(bundle["settlements"], list):
        roi_outcomes = [dict(r) for r in bundle["settlements"] if isinstance(r, Mapping)]
        has_settlement_source = True

    if feedback_path is not None:
        try:
            feedback_rows = _read_records_file(feedback_path, "feedback（反馈/结算记录）")
            has_settlement_source = True
        except ReconciliationInputError as exc:
            missing.extend(exc.missing_inputs)
    elif "feedback_rows" in bundle and isinstance(bundle["feedback_rows"], list):
        feedback_rows = [dict(r) for r in bundle["feedback_rows"] if isinstance(r, Mapping)]
        has_settlement_source = True
    elif "feedback" in bundle and isinstance(bundle["feedback"], list):
        feedback_rows = [dict(r) for r in bundle["feedback"] if isinstance(r, Mapping)]
        has_settlement_source = True

    if projects_path is not None:
        try:
            proj_rows = _read_records_file(projects_path, "projects（项目状态快照）")
            for row in proj_rows:
                pid = str(row.get("id") or row.get("project_id") or "").strip()
                if pid:
                    projects_by_id[pid] = row
            has_settlement_source = True
        except ReconciliationInputError as exc:
            missing.extend(exc.missing_inputs)
    elif isinstance(bundle.get("projects"), dict):
        for pid, row in bundle["projects"].items():
            if isinstance(row, Mapping):
                projects_by_id[str(pid)] = dict(row)
        has_settlement_source = True
    elif isinstance(bundle.get("projects"), list):
        for row in bundle["projects"]:
            if isinstance(row, Mapping):
                pid = str(row.get("id") or row.get("project_id") or "").strip()
                if pid:
                    projects_by_id[pid] = dict(row)
        has_settlement_source = True

    if skips_path is not None:
        try:
            skips = _read_records_file(skips_path, "skips（主动跳过记录）")
        except ReconciliationInputError as exc:
            missing.extend(exc.missing_inputs)
    elif isinstance(bundle.get("skips"), list):
        skips = [dict(r) for r in bundle["skips"] if isinstance(r, Mapping)]

    if require_settlement_input and not has_settlement_source:
        missing.append("settlements（结算/结果记录，至少提供 settlements / roi_outcomes / feedback / projects 之一）")

    if missing:
        raise ReconciliationInputError(missing)

    return {
        "recommendations": recs or [],
        "interactions": interactions or [],
        "skips": skips,
        "feedback_rows": feedback_rows,
        "roi_outcomes": roi_outcomes,
        "projects_by_id": projects_by_id,
        "meta": {
            "window_start": bundle.get("window_start"),
            "window_end": bundle.get("window_end"),
            "observation_cutoff": bundle.get("observation_cutoff"),
            "observation_days": bundle.get("observation_days"),
            "dedup_scope": bundle.get("dedup_scope"),
        },
    }


def reconcile_from_sanitized_files(
    *,
    config: ReconciliationConfig,
    bundle_path: str | Path | None = None,
    recommendations_path: str | Path | None = None,
    interactions_path: str | Path | None = None,
    settlements_path: str | Path | None = None,
    feedback_path: str | Path | None = None,
    projects_path: str | Path | None = None,
    skips_path: str | Path | None = None,
    require_settlement_input: bool = True,
) -> ReconciliationReport:
    """Run strictly read-only reconciliation from sanitized batch file(s)."""
    loaded = load_sanitized_batch_from_files(
        bundle_path=bundle_path,
        recommendations_path=recommendations_path,
        interactions_path=interactions_path,
        settlements_path=settlements_path,
        feedback_path=feedback_path,
        projects_path=projects_path,
        skips_path=skips_path,
        require_settlement_input=require_settlement_input,
    )
    report = reconcile_batch(
        recommendations=loaded["recommendations"],
        interactions=loaded["interactions"],
        skips=loaded["skips"],
        feedback_rows=loaded["feedback_rows"],
        roi_outcomes=loaded["roi_outcomes"],
        projects_by_id=loaded["projects_by_id"],
        config=config,
    )
    report.diagnostics["input_mode"] = "sanitized_files"
    return report


def reconcile_from_sqlite_ro(
    db_path: str | Path,
    *,
    config: ReconciliationConfig,
    strict_inputs: bool = False,
) -> ReconciliationReport:
    """Run read-only reconciliation directly against a SQLite database file (URI mode=ro)."""
    resolved = Path(db_path).resolve()
    if not resolved.is_file():
        raise ReconciliationInputError([f"sqlite_db（数据库文件不存在：{db_path}）"])
    uri = f"{resolved.as_uri()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    try:
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        has_rec_table = "action_queue_recommendations" in tables
        if strict_inputs:
            missing_tables: list[str] = []
            if not has_rec_table:
                missing_tables.append("action_queue_recommendations（推荐快照表缺失）")
            if "interactions" not in tables:
                missing_tables.append("interactions（参与记录表缺失）")
            if "roi_outcomes" not in tables and "feedback" not in tables and "projects" not in tables:
                missing_tables.append("roi_outcomes/feedback/projects（结算记录表缺失）")
            if missing_tables:
                raise ReconciliationInputError(missing_tables)

        recs: list[dict[str, Any]] = []
        if has_rec_table:
            recs = [dict(r) for r in conn.execute("SELECT * FROM action_queue_recommendations").fetchall()]

        projects_by_id: dict[str, dict[str, Any]] = {}
        if "projects" in tables:
            for r in conn.execute("SELECT * FROM projects").fetchall():
                d = dict(r)
                projects_by_id[str(d["id"])] = d

        interactions = (
            [dict(r) for r in conn.execute("SELECT * FROM interactions").fetchall()] if "interactions" in tables else []
        )
        skips = (
            [dict(r) for r in conn.execute("SELECT * FROM project_skips").fetchall()]
            if "project_skips" in tables
            else []
        )
        feedback_rows = (
            [dict(r) for r in conn.execute("SELECT * FROM feedback").fetchall()] if "feedback" in tables else []
        )
        roi_outcomes = (
            [dict(r) for r in conn.execute("SELECT * FROM roi_outcomes").fetchall()] if "roi_outcomes" in tables else []
        )
    finally:
        conn.close()

    report = reconcile_batch(
        recommendations=recs,
        interactions=interactions,
        skips=skips,
        feedback_rows=feedback_rows,
        roi_outcomes=roi_outcomes,
        projects_by_id=projects_by_id,
        config=config,
    )
    report.diagnostics["input_mode"] = "sqlite_ro"
    report.diagnostics["recommendation_log_table_present"] = has_rec_table
    report.diagnostics["live_interactions_in_db"] = sum(1 for r in interactions if not _is_backtest_row(r))
    report.diagnostics["live_feedback_with_outcome_in_db"] = sum(
        1 for r in feedback_rows if not _is_backtest_row(r) and r.get("outcome") is not None
    )
    report.diagnostics["live_roi_outcomes_in_db"] = sum(1 for r in roi_outcomes if not _is_backtest_row(r))
    report.diagnostics["backtest_roi_outcomes_in_db"] = sum(1 for r in roi_outcomes if _is_backtest_row(r))
    return report


def _row_to_dict(row: Any) -> dict[str, Any]:
    """Convert sqlite3.Row / PgRow / dict / tuple-like row into a plain dict."""
    if isinstance(row, dict):
        return dict(row)
    from app.db import dict_from_row

    return dict_from_row(row)


def reconcile_from_connection(
    conn: Any,
    *,
    config: ReconciliationConfig,
    user_id: str | None = None,
) -> ReconciliationReport:
    """Run strictly read-only same-batch reconciliation against a live DB connection.

    Works uniformly with SQLite (`sqlite3.Connection`) and `DbConnection`
    (PostgreSQL/SQLite wrapper). Never mutates any table. When ``user_id`` is
    provided, filters recommendations, interactions, skips, feedback, and ROI
    outcomes to that normalized user scope (defaulting NULL/empty rows to
    ``DEFAULT_USER``); when ``user_id`` is ``None``, aggregates across all users.
    """
    scoped_uid = _normalize_user_id(user_id) if user_id is not None else None
    cutoff_floor = (config.window_start - timedelta(days=1)).strftime("%Y-%m-%d")

    def _query_rows(sql: str, params: tuple[Any, ...] = ()) -> tuple[list[dict[str, Any]], bool]:
        try:
            cur = conn.execute(sql, params)
            rows = cur.fetchall()
            return ([_row_to_dict(r) for r in rows], True)
        except Exception:
            return ([], False)

    if scoped_uid is None:
        recs, has_rec_table = _query_rows(
            "SELECT * FROM action_queue_recommendations WHERE recommended_at >= ?",
            (cutoff_floor,),
        )
        interactions, _ = _query_rows("SELECT * FROM interactions")
        skips, _ = _query_rows("SELECT * FROM project_skips")
        feedback_rows, _ = _query_rows("SELECT * FROM feedback")
        roi_outcomes, _ = _query_rows("SELECT * FROM roi_outcomes")
    else:
        recs, has_rec_table = _query_rows(
            "SELECT * FROM action_queue_recommendations WHERE recommended_at >= ? AND COALESCE(NULLIF(TRIM(user_id), ''), ?) = ?",
            (cutoff_floor, DEFAULT_USER, scoped_uid),
        )
        interactions, _ = _query_rows(
            "SELECT * FROM interactions WHERE COALESCE(NULLIF(TRIM(user_id), ''), ?) = ?",
            (DEFAULT_USER, scoped_uid),
        )
        skips, _ = _query_rows(
            "SELECT * FROM project_skips WHERE COALESCE(NULLIF(TRIM(user_id), ''), ?) = ?",
            (DEFAULT_USER, scoped_uid),
        )
        feedback_rows, _ = _query_rows(
            "SELECT * FROM feedback WHERE COALESCE(NULLIF(TRIM(user_id), ''), ?) = ?",
            (DEFAULT_USER, scoped_uid),
        )
        roi_outcomes, _ = _query_rows(
            "SELECT * FROM roi_outcomes WHERE COALESCE(NULLIF(TRIM(user_id), ''), ?) = ?",
            (DEFAULT_USER, scoped_uid),
        )

    projects_rows, _ = _query_rows("SELECT * FROM projects")
    projects_by_id: dict[str, dict[str, Any]] = {}
    for proj in projects_rows:
        pid = str(proj.get("id") or "").strip()
        if pid:
            projects_by_id[pid] = proj

    report = reconcile_batch(
        recommendations=recs,
        interactions=interactions,
        skips=skips,
        feedback_rows=feedback_rows,
        roi_outcomes=roi_outcomes,
        projects_by_id=projects_by_id,
        config=config,
    )
    report.diagnostics["input_mode"] = "live_db_ro"
    report.diagnostics["scoped_user_id"] = scoped_uid or "all"
    report.diagnostics["recommendation_log_table_present"] = has_rec_table
    report.diagnostics["live_interactions_in_db"] = sum(1 for r in interactions if not _is_backtest_row(r))
    report.diagnostics["live_feedback_with_outcome_in_db"] = sum(
        1 for r in feedback_rows if not _is_backtest_row(r) and r.get("outcome") is not None
    )
    report.diagnostics["live_roi_outcomes_in_db"] = sum(1 for r in roi_outcomes if not _is_backtest_row(r))
    report.diagnostics["backtest_roi_outcomes_in_db"] = sum(1 for r in roi_outcomes if _is_backtest_row(r))
    return report


def _decision_reason_zh(reason: str) -> str:
    return {
        "selected": "首位原因在最不利未知项归类下仍保持领先，可提交确认单",
        "insufficient_sample_size": "暂不改动：真实推荐样本量不足",
        "no_fixable_loss": "暂不改动：未观测到已证实的可修复流失",
        "tied_causes": "暂不改动：可修复流失首位并列",
        "insufficient_concentration": "暂不改动：首位集中度或领先条数未达门槛",
        "unknowns_could_flip_ranking": "暂不改动：将关联不明/未知任务计入次高原因即可改变首位排序",
    }.get(reason, reason)


def render_markdown_report(report: ReconciliationReport) -> str:
    """Format a ReconciliationReport as a human-readable Markdown audit summary."""
    d = report.decision
    obs_status = (
        "是"
        if report.observation_complete
        else f"否（仍有未满观察期的条目，最早可复核截止时间：`{report.earliest_comparable_at}`）"
    )
    lines = [
        "# 今日行动同批真实推荐对账报告（只读）",
        "",
        f"- **观察窗（UTC）**：`{report.window_start}` ～ `{report.window_end}`（{report.window_days:g} 天）",
        f"- **单条统一观察时长**：{report.observation_days} 天（当前观察截止：`{report.observation_cutoff}`）",
        f"- **去重口径**：`{report.dedup_scope}`（按 `user_id + project_id + task_id` 去重，同项目不同任务分开）",
        f"- **观察期是否完整**：{obs_status}",
        "",
        "## 一、漏斗与未知项汇总",
        "",
        "| 环节 | 分子 / 分母 | 比例 | 未知数 |",
        "| --- | --- | --- | --- |",
        (
            f"| 可执行数 / 全部推荐数 | {report.executable_step.numerator} / {report.executable_step.denominator} "
            f"| {report.executable_step.rate_display} | {report.executable_step.unknown_count} |"
        ),
        (
            f"| 参与数 / 可执行数 | {report.participation_step.numerator} / {report.participation_step.denominator} "
            f"| {report.participation_step.rate_display} | {report.participation_step.unknown_count} |"
        ),
        (
            f"| 已回填数 / 已参与且结果应可得数 | {report.backfill_step.numerator} / {report.backfill_step.denominator} "
            f"| {report.backfill_step.rate_display} | {report.backfill_step.unknown_count} |"
        ),
        "",
        (
            f"- 主动跳过（不计损失）：**{report.active_skip_count}** 条；"
            f"待结算（不计损失）：**{report.pending_settlement_count}** 条；"
            f"晚结算（超出观察窗，不计损失）：**{report.late_settlement_count}** 条"
        ),
        "",
        "## 二、来源构成",
        "",
    ]
    if report.source_breakdown:
        lines.extend(["| 来源 | 任务数 | 占比 |", "| --- | --- | --- |"])
        for src, info in report.source_breakdown.items():
            lines.append(f"| `{src}` | {info['count']} | {info['share_display']} |")
    else:
        lines.append("> 空批次（分母为 0，不输出占比）。")

    lines.extend(
        [
            "",
            "## 三、断点选择结论",
            "",
            f"- **选定修复点**：`{d.selected_breakpoint or '暂不改动（未选点）'}`",
            f"- **判定说明**：{_decision_reason_zh(d.decision_reason)}（`{d.decision_reason}`）",
            f"- **首次可修复中断条数**：入口已过期 `{d.fixable_loss_counts['entry_expired']}` 条 / "
            f"回填中断 `{d.fixable_loss_counts['backfill_broken']}` 条（合计 `{d.total_fixable_losses}` 条）",
            f"- **未知项潜在归因**：可能属入口 `{d.unknown_counts_by_breakpoint['entry_expired']}` 条 / "
            f"可能属回填 `{d.unknown_counts_by_breakpoint['backfill_broken']}` 条（合计未知任务 `{d.total_unknown_items}` 条）",
            "",
            "## 四、样本与诊断明细",
            "",
            f"```json\n{json.dumps(report.diagnostics, ensure_ascii=False, indent=2)}\n```",
        ]
    )
    if report.items:
        lines.extend(
            [
                "",
                "## 五、逐条推荐明细（可追溯抽查）",
                "",
                "| 推荐时间 | 来源 | 项目 | 活动 | 可执行 | 参与 | 结算 | 回填 | 首次可修复断点 | 当时判定依据 |",
                "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
            ]
        )
        for it in report.items:
            evidence_summary = (
                f"入口:{it.executable_evidence}; 结算:{it.settlement_evidence}; 回填:{it.backfill_evidence}"
            )
            lines.append(
                f"| `{it.recommended_at}` | `{it.project_source or 'unknown'}` "
                f"| {it.project_name or it.project_id} (`{it.project_id}`) "
                f"| `{it.task_id}` | {it.executable_status} | {it.participation_status} "
                f"| {it.settlement_status} | {it.backfill_status} "
                f"| `{it.first_fixable_breakpoint or 'none'}` | `{evidence_summary}` |"
            )
    else:
        lines.extend(
            [
                "",
                "> 当前观察窗内真实推荐分母为 0 条；按方案约束不用已参与记录或历史回测补齐分母，待前瞻观察期积累真实推荐后再对账。",
            ]
        )
    return "\n".join(lines) + "\n"


def _verdict_zh(verdict: str) -> str:
    return {
        "improved": "满足对比条件且进入下一步比例提升（未出现绝对数量下降或未知项抵消）",
        "regressed": "进入下一步比例下降（触发退化关注）",
        "no_change": "两批无明显变化",
        "report_diff_only": "不可比或绝对数量下降，暂不归因（仅报告差异）",
        "observation_incomplete": "观察期未满，延后比较",
        "incomparable_methodology": "统计口径不一致，不可比",
        "insufficient_sample_size": "可比样本不足或零分母，暂不归因",
        "inconclusive_due_to_unknowns": "未知项足以抵消表观变化，暂不归因",
    }.get(verdict, verdict)


def render_comparison_markdown(comparison: Mapping[str, Any]) -> str:
    """Format a compare_batches() result into a side-by-side Markdown review report."""
    b = comparison["before"]
    a = comparison["after"]
    delta = comparison["delta"]
    shift = comparison["composition_shift"]
    verdict = str(comparison["verdict"])

    lines = [
        "# 今日行动同口径前后批次对比报告（只读）",
        "",
        f"- **目标环节**：`{comparison['target_breakpoint']}`",
        f"- **对比结论**：{_verdict_zh(verdict)}（`{verdict}`）",
        f"- **口径是否一致**：{'是' if comparison['methodology_equal'] else '否'}",
    ]
    if comparison.get("earliest_comparable_at"):
        lines.append(f"- **最早可复核观察截止时间（UTC）**：`{comparison['earliest_comparable_at']}`")
    if comparison.get("incomparable_reasons"):
        lines.append(f"- **阻断归因/不可比原因**：`{', '.join(comparison['incomparable_reasons'])}`")
    if comparison.get("warnings"):
        lines.append("")
        for warn in comparison["warnings"]:
            lines.append(f"> ⚠️ {warn}")

    next_rate_delta = delta.get("next_step_rate")
    next_rate_delta_str = f"{next_rate_delta * 100:+.1f}pp" if next_rate_delta is not None else "不适用"
    drop_rate_delta = delta.get("drop_rate")
    drop_rate_delta_str = f"{drop_rate_delta * 100:+.1f}pp" if drop_rate_delta is not None else "不适用"

    lines.extend(
        [
            "",
            "## 一、两批核心指标并列对比",
            "",
            "| 指标 | 改动前（基线批） | 改动后（复测批） | 变化 |",
            "| --- | --- | --- | --- |",
            f"| 推荐总数（去重后） | {b['total_recommendations']} | {a['total_recommendations']} | {delta['total_recommendations']:+d} |",
            f"| 目标环节任务数（分母） | {b['stage_reached']} | {a['stage_reached']} | {delta['stage_reached']:+d} |",
            f"| 进入下一步任务数及占比 | {b['next_step_count']} ({b['next_step_rate_display']}) | {a['next_step_count']} ({a['next_step_rate_display']}) | {delta['next_step_count']:+d} ({next_rate_delta_str}) |",
            f"| 目标环节流失数及占比 | {b['drop_count']} ({b['drop_rate_display']}) | {a['drop_count']} ({a['drop_rate_display']}) | {delta['drop_count']:+d} ({drop_rate_delta_str}) |",
            f"| 目标环节未知数 | {b['unknown_count']} | {a['unknown_count']} | {delta['unknown_count']:+d} |",
            "",
            "## 二、各来源数量及占比对比",
            "",
            f"- **构成偏移（TVD）**：来源 `{shift['source_tvd']:.2f}` / 类别 `{shift['category_tvd']:.2f}` / 阶段 `{shift['stage_tvd']:.2f}`",
            "",
        ]
    )

    all_sources = sorted(set(b.get("source_breakdown") or {}) | set(a.get("source_breakdown") or {}))
    if all_sources:
        lines.extend(["| 来源 | 基线批数量（占比） | 复测批数量（占比） |", "| --- | --- | --- |"])
        for src in all_sources:
            bi = (b.get("source_breakdown") or {}).get(src)
            ai = (a.get("source_breakdown") or {}).get(src)
            b_cell = f"{bi['count']} ({bi['share_display']})" if bi else "0 (0.0%)"
            a_cell = f"{ai['count']} ({ai['share_display']})" if ai else "0 (0.0%)"
            lines.append(f"| `{src}` | {b_cell} | {a_cell} |")
    else:
        lines.append("> 两批均无来源记录（空批次不输出百分比）。")

    return "\n".join(lines) + "\n"
