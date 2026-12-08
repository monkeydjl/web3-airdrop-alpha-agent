"""今日行动队列 —— 跨项目聚合的可执行清单。

评分决策引擎产出上百个 FARM/WATCH 项目后，此前没有任何视图回答「今天该做
什么」：参与清单只在单个项目详情页存在。本路由把它跨项目聚合并排序。

完成状态**复用 interactions 表**（不新建状态表），所以这里只提供读取；
标记「已做」走既有的 `POST /api/v1/interactions`。
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any

import structlog
from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field

from app.auth import get_current_user, resolve_scoped_user_id
from app.config import settings
from app.db import connection_scope
from app.repository import ProjectRepository
from app.services.action_queue import build_action_queue
from app.services.action_reconciliation import (
    BreakpointKind,
    DedupScope,
    ReconciliationConfig,
    ReconciliationInputError,
    ReconciliationReport,
    compare_batches,
    reconcile_batch,
    reconcile_from_connection,
    render_comparison_markdown,
    render_markdown_report,
)
from app.services.project_signals import parse_meta, signals_of
from app.services.user_scope import DEFAULT_USER, owned_project_ids

logger = structlog.get_logger(__name__)
router = APIRouter(tags=["action-queue"])

# 候选池上限：只取分数最高的若干项目做候选，避免为了 5 条建议把整库 JSON
# 解析一遍。按 score 降序取样已足够覆盖 FARM/WATCH。
#
# 这个固定上限也是本端点的性能保证：耗时只与 _CANDIDATE_POOL 相关，
# **与库里项目总数无关**。实测（288 项目库）端到端中位数 26ms，比
# /dashboard/overview（46ms）还快；纯聚合计算约 0.04ms/项目、线性增长，
# 即 60 个候选约 2.6ms。因此这里刻意**不加缓存** —— 缓存会带来失效时机
# （标记「已做」后必须立刻反映）这一类新问题，收益却只有几毫秒。
_CANDIDATE_POOL = 60


class ActionQueueResponse(BaseModel):
    ok: bool = True
    data: dict[str, Any] = Field(default_factory=dict)


def _build_evidence_snapshot(project_row: dict[str, Any] | None) -> str:
    """Capture verifiable activity/site evidence at recommendation emission time."""
    if not project_row:
        return json.dumps({}, ensure_ascii=False)
    meta = parse_meta(project_row.get("meta"))
    sig = signals_of(meta)
    curation_evidence = meta.get("curation_evidence")
    snapshot: dict[str, Any] = {
        "site_alive": sig.get("site_alive"),
        "site_checked_at": sig.get("site_checked_at"),
        "site_http_status": sig.get("site_http_status"),
        "curation_evidence": curation_evidence if isinstance(curation_evidence, list) else [],
        "veto": project_row.get("veto"),
        "stage": project_row.get("stage"),
        "confidence": project_row.get("confidence"),
        "project_updated_at": (str(project_row["updated_at"]) if project_row.get("updated_at") is not None else None),
    }
    return json.dumps(snapshot, ensure_ascii=False, default=str)


def _record_emitted_recommendations(
    conn: Any,
    *,
    user_id: str,
    items: list[dict[str, Any]],
    projects_by_id: dict[str, dict[str, Any]],
) -> str | None:
    """Append actually emitted recommendations for same-batch reconciliation.

    Best-effort side-channel write: never blocks or alters the action queue response.
    """
    if not items:
        return None
    batch_id = f"aq-{uuid.uuid4().hex[:12]}"
    recommended_at = datetime.now(UTC).isoformat()
    rows = []
    for item in items:
        pid = str(item.get("project_id") or "")
        tid = str(item.get("task_id") or "")
        if not pid or not tid:
            continue
        proj = projects_by_id.get(pid)
        rows.append(
            (
                batch_id,
                user_id,
                pid,
                item.get("project_name"),
                tid,
                item.get("title"),
                item.get("category"),
                item.get("label"),
                item.get("stage"),
                item.get("project_score"),
                item.get("rank_score"),
                item.get("link") or item.get("url"),
                (proj.get("source") if proj else None),
                _build_evidence_snapshot(proj),
                recommended_at,
            )
        )
    if not rows:
        return None
    conn.executemany(
        """
        INSERT INTO action_queue_recommendations (
            batch_id, user_id, project_id, project_name, task_id, task_title,
            category, label, stage, project_score, rank_score, entry_url,
            project_source, evidence_snapshot, recommended_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        rows,
    )
    conn.commit()
    return batch_id


@router.get(
    "/action-queue",
    response_model=ActionQueueResponse,
    summary="今日行动清单",
    description=(
        "把 FARM/WATCH 项目的参与清单跨项目聚合，按「任务优先级 × 项目分数 × "
        "是否必做 × 是否已收藏」排序，默认排除已有交互记录的项目。\n\n"
        "这是只读聚合，不产生新评分；标记完成请调用 POST /api/v1/interactions。"
    ),
)
def get_action_queue(
    req: Request,
    limit: int = Query(5, ge=1, le=50, description="返回条数"),
    per_project_limit: int = Query(2, ge=1, le=10, description="同一项目最多贡献几条"),
    include_engaged: bool = Query(False, description="是否包含已有交互记录的项目"),
    user_id: str | None = Query(None, max_length=64, description="用户标识（仅管理员可指定，缺省 default）"),
) -> ActionQueueResponse:
    """返回一份有限、有序、可执行的今日行动清单。"""
    current_user = get_current_user(req)
    uid = resolve_scoped_user_id(
        current_user,
        user_id,
        default_user=DEFAULT_USER,
        admin_default_to_self=False,
    )
    repo = ProjectRepository()

    try:
        # 按分数降序取候选池；行动价值与项目分强相关，低分项目基本不会入选前 N。
        projects, _total = repo.list_projects(
            page=1,
            page_size=_CANDIDATE_POOL,
            sort_by="score",
            sort_order="desc",
        )

        with connection_scope() as conn:
            engaged = owned_project_ids(conn, "interactions", uid)
            watched = owned_project_ids(conn, "watchlist", uid)

        data = build_action_queue(
            projects,
            engaged_project_ids=engaged,
            watchlisted_project_ids=watched,
            limit=limit,
            per_project_limit=per_project_limit,
            include_engaged=include_engaged,
        )
        if data.get("items"):
            projects_by_id = {str(p.get("id") or ""): p for p in projects if p.get("id")}
            try:
                with connection_scope() as log_conn:
                    _record_emitted_recommendations(
                        log_conn,
                        user_id=uid,
                        items=data["items"],
                        projects_by_id=projects_by_id,
                    )
            except Exception as log_exc:  # pragma: no cover - defensive side-channel
                logger.warning("action_queue.failed", stage="impression_log", error=str(log_exc)[:200])
    except Exception as e:  # pragma: no cover - defensive
        logger.error("action_queue.failed", error=str(e), exc_info=True)
        raise HTTPException(
            status_code=500,
            detail={"code": "INTERNAL_ERROR", "message": "Failed to build action queue"},
        ) from e

    data["user_id"] = uid
    logger.info(
        "action_queue.built",
        user_id=uid,
        returned=data["summary"]["returned"],
        candidates=data["summary"]["candidates"],
        skipped_engaged=data["summary"]["projects_skipped_engaged"],
    )
    return ActionQueueResponse(data=data)


class ActionReconcileBatchRequest(BaseModel):
    """只读单批对账请求（提交脱敏推荐快照、对应参与与结算记录，不写库）。"""

    model_config = ConfigDict(
        json_schema_extra={
            "example": {
                "window_start": "2026-11-01T00:00:00Z",
                "window_end": "2026-11-08T00:00:00Z",
                "observation_cutoff": "2026-11-15T00:00:00Z",
                "observation_days": 7,
                "dedup_scope": "window",
                "min_comparable_samples": 2,
                "recommendations": [
                    {
                        "id": 1,
                        "user_id": "default",
                        "project_id": "proj-alpha",
                        "project_name": "Alpha Protocol",
                        "task_id": "official-task-portal",
                        "task_title": "完成官方任务门户",
                        "category": "official",
                        "stage": "testnet",
                        "project_source": "defillama",
                        "recommended_at": "2026-11-02T10:00:00Z",
                        "evidence_snapshot": {
                            "site_alive": True,
                            "site_http_status": 200,
                            "curation_evidence": [
                                {
                                    "kind": "campaign",
                                    "source": "galxe",
                                    "url": "https://galxe.com/alpha/campaign/1",
                                    "status": "active",
                                    "checked_at": "2026-11-02T09:00:00Z",
                                    "ends_at": "2026-11-01T23:59:59Z",
                                }
                            ],
                        },
                    },
                    {
                        "id": 2,
                        "user_id": "default",
                        "project_id": "proj-alpha",
                        "project_name": "Alpha Protocol",
                        "task_id": "testnet-faucet-guide",
                        "task_title": "领取测试网水龙头",
                        "category": "testnet",
                        "stage": "testnet",
                        "project_source": "defillama",
                        "recommended_at": "2026-11-02T10:05:00Z",
                        "evidence_snapshot": {
                            "site_alive": True,
                            "site_http_status": 200,
                            "curation_evidence": [
                                {
                                    "kind": "campaign",
                                    "source": "galxe",
                                    "url": "https://galxe.com/alpha/campaign/2",
                                    "status": "active",
                                    "checked_at": "2026-11-02T09:00:00Z",
                                }
                            ],
                        },
                    },
                ],
                "interactions": [
                    {
                        "id": 101,
                        "user_id": "default",
                        "project_id": "proj-alpha",
                        "status": "done",
                        "activities": "testnet-faucet-guide",
                        "outcome": "pending",
                        "created_at": "2026-11-03T12:00:00Z",
                    }
                ],
                "roi_outcomes": [],
                "projects": [{"id": "proj-alpha", "name": "Alpha Protocol", "stage": "testnet", "source": "defillama"}],
                "skips": [],
                "include_markdown": True,
            }
        }
    )

    window_start: str | None = Field(None, description="观察窗开始时间（UTC ISO-8601 或 YYYY-MM-DD）")
    window_end: str | None = Field(None, description="观察窗结束时间（UTC ISO-8601 或 YYYY-MM-DD）")
    observation_cutoff: str | None = Field(None, description="观察截止时间（缺省为 window_end + observation_days）")
    observation_days: int = Field(7, ge=1, le=90, description="单条推荐统一观察时长（天）")
    dedup_scope: DedupScope = Field("window", description="去重口径：window（整个观察窗）或 day（按天）")
    min_comparable_samples: int = Field(10, ge=1, le=10000, description="最少可比样本数")
    min_concentration_ratio: float = Field(0.60, gt=0.0, le=1.0, description="首位原因最低集中度")
    min_lead_count: int = Field(2, ge=1, le=1000, description="首位原因相对次高原因的最低领先条数")
    recommendations: list[dict[str, Any]] | None = Field(
        None, max_length=10_000, description="脱敏推荐快照列表（必填，空批次传 []，上限 10000 条）"
    )
    interactions: list[dict[str, Any]] | None = Field(
        None, max_length=10_000, description="对应参与记录列表（必填，无参与传 []，上限 10000 条）"
    )
    settlements: list[dict[str, Any]] | None = Field(
        None, max_length=10_000, description="对应结算记录列表（与 roi_outcomes 等价，上限 10000 条）"
    )
    roi_outcomes: list[dict[str, Any]] | None = Field(
        None, max_length=10_000, description="对应 ROI 结算事件列表（上限 10000 条）"
    )
    feedback_rows: list[dict[str, Any]] | None = Field(
        None, max_length=10_000, description="对应真实反馈结算记录列表（上限 10000 条）"
    )
    projects: list[dict[str, Any]] | dict[str, dict[str, Any]] | None = Field(
        None, description="对应项目状态快照（列表或按 project_id 映射的字典）"
    )
    skips: list[dict[str, Any]] = Field(
        default_factory=list, max_length=10_000, description="主动跳过记录列表（可选，上限 10000 条）"
    )
    include_markdown: bool = Field(True, description="是否附带可读 Markdown 对账报告")


class ActionReconcileCompareRequest(BaseModel):
    """只读两批同口径复测对比请求（不写库、不修改评分或历史记录）。"""

    model_config = ConfigDict(
        json_schema_extra={
            "example": {
                "target_breakpoint": "entry_expired",
                "min_comparable_samples": 2,
                "composition_shift_threshold": 0.35,
                "source_shift_threshold": 0.35,
                "valid_volume_drop_ratio": 0.50,
                "before": {
                    "window_start": "2026-11-01T00:00:00Z",
                    "window_end": "2026-11-08T00:00:00Z",
                    "observation_cutoff": "2026-11-15T00:00:00Z",
                    "observation_days": 7,
                    "dedup_scope": "window",
                    "min_comparable_samples": 2,
                    "recommendations": [
                        {
                            "id": 1,
                            "user_id": "default",
                            "project_id": "p1",
                            "task_id": "t1",
                            "category": "official",
                            "stage": "testnet",
                            "project_source": "defillama",
                            "recommended_at": "2026-11-02T00:00:00Z",
                            "evidence_snapshot": {
                                "site_alive": True,
                                "site_http_status": 200,
                                "curation_evidence": [
                                    {
                                        "kind": "campaign",
                                        "url": "https://galxe.com/p1/1",
                                        "status": "active",
                                        "checked_at": "2026-11-02T00:00:00Z",
                                        "ends_at": "2026-11-01T12:00:00Z",
                                    }
                                ],
                            },
                        },
                        {
                            "id": 2,
                            "user_id": "default",
                            "project_id": "p2",
                            "task_id": "t2",
                            "category": "official",
                            "stage": "testnet",
                            "project_source": "defillama",
                            "recommended_at": "2026-11-02T00:00:00Z",
                            "evidence_snapshot": {
                                "site_alive": True,
                                "site_http_status": 200,
                                "curation_evidence": [
                                    {
                                        "kind": "campaign",
                                        "url": "https://galxe.com/p2/1",
                                        "status": "active",
                                        "checked_at": "2026-11-02T00:00:00Z",
                                    }
                                ],
                            },
                        },
                    ],
                    "interactions": [],
                    "roi_outcomes": [],
                },
                "after": {
                    "window_start": "2026-11-08T00:00:00Z",
                    "window_end": "2026-11-15T00:00:00Z",
                    "observation_cutoff": "2026-11-22T00:00:00Z",
                    "observation_days": 7,
                    "dedup_scope": "window",
                    "min_comparable_samples": 2,
                    "recommendations": [
                        {
                            "id": 3,
                            "user_id": "default",
                            "project_id": "p3",
                            "task_id": "t3",
                            "category": "official",
                            "stage": "testnet",
                            "project_source": "defillama",
                            "recommended_at": "2026-11-09T00:00:00Z",
                            "evidence_snapshot": {
                                "site_alive": True,
                                "site_http_status": 200,
                                "curation_evidence": [
                                    {
                                        "kind": "campaign",
                                        "url": "https://galxe.com/p3/1",
                                        "status": "active",
                                        "checked_at": "2026-11-09T00:00:00Z",
                                    }
                                ],
                            },
                        },
                        {
                            "id": 4,
                            "user_id": "default",
                            "project_id": "p4",
                            "task_id": "t4",
                            "category": "official",
                            "stage": "testnet",
                            "project_source": "defillama",
                            "recommended_at": "2026-11-09T00:00:00Z",
                            "evidence_snapshot": {
                                "site_alive": True,
                                "site_http_status": 200,
                                "curation_evidence": [
                                    {
                                        "kind": "campaign",
                                        "url": "https://galxe.com/p4/1",
                                        "status": "active",
                                        "checked_at": "2026-11-09T00:00:00Z",
                                    }
                                ],
                            },
                        },
                    ],
                    "interactions": [],
                    "roi_outcomes": [],
                },
                "include_markdown": True,
            }
        }
    )

    before: ActionReconcileBatchRequest
    after: ActionReconcileBatchRequest
    target_breakpoint: BreakpointKind = Field(
        "entry_expired", description="目标核验环节：entry_expired 或 backfill_broken"
    )
    min_comparable_samples: int = Field(10, ge=1, le=10000, description="每批最少可比样本数")
    composition_shift_threshold: float = Field(0.35, gt=0.0, le=1.0, description="类别/阶段偏移上限（TVD）")
    source_shift_threshold: float = Field(0.35, gt=0.0, le=1.0, description="来源构成偏移上限（TVD）")
    valid_volume_drop_ratio: float = Field(0.50, gt=0.0, le=1.0, description="推荐量或分母允许最大降幅")
    require_non_decreasing_next_step: bool = Field(True, description="是否要求进入下一步绝对数量不得下降（默认启用）")
    include_markdown: bool = Field(True, description="是否附带可读 Markdown 对比报告")


class ActionReconcileResponse(BaseModel):
    ok: bool = True
    data: dict[str, Any] = Field(default_factory=dict)


class ActionReconcileCompareResponse(BaseModel):
    ok: bool = True
    data: dict[str, Any] = Field(default_factory=dict)


def _parse_api_ts(raw: str | None, field_name: str, missing: list[str]) -> datetime | None:
    if not raw or not raw.strip():
        missing.append(field_name)
        return None
    text = raw.strip()
    try:
        if len(text) == 10:
            return datetime.fromisoformat(text).replace(tzinfo=UTC)
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)
    except ValueError:
        missing.append(f"{field_name}（时间格式无效：{raw}）")
        return None


def _run_batch_reconcile_payload(
    payload: ActionReconcileBatchRequest,
    *,
    prefix: str = "",
) -> ReconciliationReport:
    """Validate and run a single strictly read-only batch reconciliation."""
    missing: list[str] = []
    win_start = _parse_api_ts(payload.window_start, f"{prefix}window_start（观察窗开始时间）", missing)
    win_end = _parse_api_ts(payload.window_end, f"{prefix}window_end（观察窗结束时间）", missing)
    obs_cutoff: datetime | None = None
    if payload.observation_cutoff is not None:
        obs_cutoff = _parse_api_ts(payload.observation_cutoff, f"{prefix}observation_cutoff（观察截止时间）", missing)

    if payload.recommendations is None:
        missing.append(f"{prefix}recommendations（脱敏推荐快照）")
    if payload.interactions is None:
        missing.append(f"{prefix}interactions（对应参与记录）")
    has_settlement_input = (
        payload.settlements is not None
        or payload.roi_outcomes is not None
        or payload.feedback_rows is not None
        or payload.projects is not None
    )
    if not has_settlement_input:
        missing.append(
            f"{prefix}settlements（对应结算/结果记录，至少提供 settlements / roi_outcomes / feedback_rows / projects 之一）"
        )
    if missing:
        raise ReconciliationInputError(missing)

    assert win_start is not None and win_end is not None
    cfg = ReconciliationConfig(
        window_start=win_start,
        window_end=win_end,
        observation_cutoff=obs_cutoff,
        observation_days=payload.observation_days,
        dedup_scope=payload.dedup_scope,
        min_comparable_samples=payload.min_comparable_samples,
        min_concentration_ratio=payload.min_concentration_ratio,
        min_lead_count=payload.min_lead_count,
    )

    projects_by_id: dict[str, dict[str, Any]] = {}
    if isinstance(payload.projects, dict):
        projects_by_id = {str(k): dict(v) for k, v in payload.projects.items()}
    elif isinstance(payload.projects, list):
        for row in payload.projects:
            pid = str(row.get("id") or row.get("project_id") or "").strip()
            if pid:
                projects_by_id[pid] = dict(row)

    roi_outcomes = list(payload.roi_outcomes or [])
    if payload.settlements:
        roi_outcomes.extend(payload.settlements)

    report = reconcile_batch(
        recommendations=payload.recommendations or [],
        interactions=payload.interactions or [],
        skips=payload.skips,
        feedback_rows=payload.feedback_rows or [],
        roi_outcomes=roi_outcomes,
        projects_by_id=projects_by_id,
        config=cfg,
    )
    report.diagnostics["input_mode"] = "api_sanitized_payload"
    return report


@router.post(
    "/action-queue/reconcile",
    response_model=ActionReconcileResponse,
    summary="只读同批真实推荐对账",
    description=(
        "对指定观察窗内的脱敏真实推荐快照、对应参与和结算记录做一次只读对账，输出逐环节任务数、未知项、"
        "来源构成、断点选择结论与可追溯明细。\n\n"
        "严格只读：不写入数据库、不改动项目评分或标签；缺少必填输入时明确返回缺项列表。"
    ),
)
def reconcile_action_queue_batch(
    payload: ActionReconcileBatchRequest,
) -> ActionReconcileResponse:
    """Strictly read-only same-batch reconciliation endpoint."""
    try:
        report = _run_batch_reconcile_payload(payload)
    except ReconciliationInputError as exc:
        raise HTTPException(status_code=400, detail=exc.to_dict()) from exc
    except ValueError as exc:
        raise HTTPException(
            status_code=400,
            detail={"code": "INVALID_RECONCILIATION_CONFIG", "message": str(exc)},
        ) from exc

    data: dict[str, Any] = {"report": report.to_dict()}
    if payload.include_markdown:
        data["markdown"] = render_markdown_report(report)
    return ActionReconcileResponse(data=data)


@router.post(
    "/action-queue/reconcile/compare",
    response_model=ActionReconcileCompareResponse,
    summary="只读两批同口径复测对比",
    description=(
        "按固定观察时长、去重口径与进入下一步定义，并列对比改动前后两批真实推荐。\n\n"
        "若观察期未满返回可复核截止时间；若进入下一步绝对数量下降、推荐量/分母骤降或来源偏移超限，"
        "仅报告差异与不可比原因，不判定改动有效。严格只读，不写库。"
    ),
)
def compare_action_queue_batches(
    payload: ActionReconcileCompareRequest,
) -> ActionReconcileCompareResponse:
    """Strictly read-only two-batch comparable retest endpoint."""
    try:
        before_report = _run_batch_reconcile_payload(payload.before, prefix="before.")
        after_report = _run_batch_reconcile_payload(payload.after, prefix="after.")
        comparison = compare_batches(
            before_report,
            after_report,
            target_breakpoint=payload.target_breakpoint,
            min_comparable_samples=payload.min_comparable_samples,
            composition_shift_threshold=payload.composition_shift_threshold,
            source_shift_threshold=payload.source_shift_threshold,
            valid_volume_drop_ratio=payload.valid_volume_drop_ratio,
            require_non_decreasing_next_step=payload.require_non_decreasing_next_step,
        )
    except ReconciliationInputError as exc:
        raise HTTPException(status_code=400, detail=exc.to_dict()) from exc
    except ValueError as exc:
        raise HTTPException(
            status_code=400,
            detail={"code": "INVALID_RECONCILIATION_CONFIG", "message": str(exc)},
        ) from exc

    data: dict[str, Any] = {
        "comparison": comparison,
        "before_report": before_report.to_dict(),
        "after_report": after_report.to_dict(),
    }
    if payload.include_markdown:
        data["markdown"] = render_comparison_markdown(comparison)
    return ActionReconcileCompareResponse(data=data)


def _parse_optional_utc_query(raw: str | None, field_name: str) -> datetime | None:
    if raw is None or not str(raw).strip():
        return None
    missing: list[str] = []
    parsed = _parse_api_ts(raw, field_name, missing)
    if missing or parsed is None:
        raise HTTPException(
            status_code=400,
            detail={
                "code": "INVALID_RECONCILIATION_CONFIG",
                "message": missing[0] if missing else f"{field_name} 时间格式无效",
            },
        )
    return parsed


@router.get(
    "/action-queue/reconcile/live",
    response_model=ActionReconcileResponse,
    summary="本库只读实时推荐批次对账",
    description=(
        "直接只读读取本系统数据库内的真实推荐留痕（action_queue_recommendations）、参与记录（interactions）、"
        "主动跳过（project_skips）、用户反馈（feedback）与结算台账（roi_outcomes），生成同批真实对账报告。\n\n"
        "严格只读：不写入数据库、不改动项目评分或标签；默认按当前用户作用域隔离，管理员可传 all_users=true 聚合全库。"
    ),
)
def reconcile_action_queue_live(
    req: Request,
    window_days: int = Query(7, ge=1, le=90, description="回溯推荐窗口天数（未显式传 window_start/end 时生效）"),
    window_start: str | None = Query(None, description="可选观察窗起点 ISO-8601 UTC"),
    window_end: str | None = Query(None, description="可选观察窗终点 ISO-8601 UTC"),
    observation_cutoff: str | None = Query(None, description="可选观察截止时间 ISO-8601 UTC（缺省为当前 UTC 时间）"),
    observation_days: int = Query(7, ge=1, le=90, description="单条推荐固定观察期天数"),
    dedup_scope: Annotated[DedupScope, Query(description="去重口径：window 或 day")] = "window",
    min_comparable_samples: int = Query(10, ge=1, le=1000, description="最小可比推荐样本数门槛"),
    user_id: str | None = Query(None, max_length=64, description="用户标识（仅管理员可指定他人，缺省当前作用域）"),
    all_users: bool = Query(False, description="是否聚合全库所有用户批次（仅管理员或本机无鉴权模式可用）"),
    include_markdown: bool = Query(True, description="是否附带 Markdown 报告文本"),
) -> ActionReconcileResponse:
    """Strictly read-only reconciliation directly against the live application database."""
    current_user = get_current_user(req)
    if all_users:
        is_admin = current_user.get("role") == "admin"
        is_mvp_auth_off = not (settings.api_key or "").strip() and current_user.get("auth_method") == "none"
        if not (is_admin or is_mvp_auth_off):
            raise HTTPException(
                status_code=403,
                detail={
                    "code": "ADMIN_REQUIRED",
                    "message": "全库跨用户批次对账仅限管理员调用",
                },
            )
        scoped_uid: str | None = None
    else:
        scoped_uid = resolve_scoped_user_id(
            current_user,
            user_id,
            default_user=DEFAULT_USER,
            admin_default_to_self=False,
        )

    now_utc = datetime.now(UTC)
    win_end = _parse_optional_utc_query(window_end, "window_end") or now_utc
    win_start = _parse_optional_utc_query(window_start, "window_start") or (win_end - timedelta(days=window_days))
    obs_cutoff = _parse_optional_utc_query(observation_cutoff, "observation_cutoff") or now_utc

    try:
        cfg = ReconciliationConfig(
            window_start=win_start,
            window_end=win_end,
            observation_cutoff=obs_cutoff,
            observation_days=observation_days,
            dedup_scope=dedup_scope,
            min_comparable_samples=min_comparable_samples,
        )
        override_conn = getattr(req.app.state, "db_override", None)
        if override_conn is not None:
            report = reconcile_from_connection(override_conn, config=cfg, user_id=scoped_uid)
        else:
            with connection_scope() as conn:
                report = reconcile_from_connection(conn, config=cfg, user_id=scoped_uid)
    except ValueError as exc:
        raise HTTPException(
            status_code=400,
            detail={"code": "INVALID_RECONCILIATION_CONFIG", "message": str(exc)},
        ) from exc

    data: dict[str, Any] = {"report": report.to_dict()}
    if include_markdown:
        data["markdown"] = render_markdown_report(report)
    return ActionReconcileResponse(data=data)
