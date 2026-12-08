"""Operations Maintenance Router (全库数据维护与审计运维端点).

Provides admin-only endpoints for database-wide tasks:
- POST /api/v1/ops/sync-funding: Sync DefiLlama protocol funding data across projects.
- POST /api/v1/ops/audit-viability: Batch audit project viability and runway health.
- GET /api/v1/ops/audit-logs: Query redacted admin mutation security audit logs.
- GET/POST /api/v1/ops/prompts, POST /api/v1/ops/prompts/{prompt_id}/activate:
  manage versioned LLM role instructions stored in `prompt_versions`.

Protected by `ADMIN_ONLY_PREFIXES` in `app.auth`.
"""

from __future__ import annotations

import asyncio
import sqlite3
from collections.abc import Callable
from typing import Any, TypeVar

import structlog
from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, Field

from app.auth import get_current_user
from app.repositories.v2 import PromptVersionsRepository
from app.services.audit_log import list_admin_audit_logs
from app.services.ops_tasks import audit_database_viability, sync_database_defillama_raises

_T = TypeVar("_T")

logger = structlog.get_logger(__name__)

router = APIRouter(prefix="/ops", tags=["ops"])


class OpsSyncFundingRequest(BaseModel):
    apply_changes: bool = Field(
        default=False,
        description="是否真实写入数据库。为 false 时仅进行 dry-run 匹配与预览。",
    )
    limit: int = Field(
        default=0,
        ge=0,
        description="限制扫描的项目数量，0 表示扫描全库。",
    )


class OpsAuditViabilityRequest(BaseModel):
    apply_changes: bool = Field(
        default=False,
        description="是否真实更新数据库与降级 FARM 项目。为 false 时仅输出审计报告。",
    )


class OpsTaskResponse(BaseModel):
    ok: bool = Field(True, description="任务是否成功执行")
    data: dict[str, Any] = Field(..., description="任务执行结果详情")


class AuditLogEntry(BaseModel):
    id: int = Field(..., description="审计记录自增 ID")
    action: str = Field(..., description="管理员写操作标识（例如 POST /api/v1/ops/audit-viability）")
    user: str = Field(..., description="执行操作的管理员或本机主体标识")
    detail: str | None = Field(default=None, description="已脱敏的上下文详情 JSON 字符串")
    ip: str | None = Field(default=None, description="请求来源客户端 IP")
    created_at: str | None = Field(default=None, description="审计记录写入时间")


class AuditLogListData(BaseModel):
    items: list[AuditLogEntry] = Field(default_factory=list, description="按时间倒序排列的审计日志列表")
    total: int = Field(..., description="本次返回的记录条数")


class AuditLogListResponse(BaseModel):
    ok: bool = Field(True, description="查询是否成功")
    data: AuditLogListData = Field(..., description="审计日志查询结果")


@router.post(
    "/sync-funding",
    response_model=OpsTaskResponse,
    summary="批量同步全库 DefiLlama 免费融资数据",
    description="扫描数据库中现有项目，匹配 DefiLlama 协议详情并抽取免费融资历史，可预览或持久化写入。",
)
async def ops_sync_funding(req: OpsSyncFundingRequest | None = None) -> OpsTaskResponse:
    request = req or OpsSyncFundingRequest()
    result = await sync_database_defillama_raises(
        apply_changes=request.apply_changes,
        limit=request.limit,
    )
    return OpsTaskResponse(ok=bool(result.get("ok", True)), data=result)


@router.post(
    "/audit-viability",
    response_model=OpsTaskResponse,
    summary="全库存活率与跑道健康度批量审计",
    description="全量执行存活率与跑道硬检验，识别纯积分盘、低融资与跑道耗尽项目，支持 dry-run 诊断或一键降级洗牌。",
)
def ops_audit_viability(req: OpsAuditViabilityRequest | None = None) -> OpsTaskResponse:
    request = req or OpsAuditViabilityRequest()
    result = audit_database_viability(apply_changes=request.apply_changes)
    return OpsTaskResponse(ok=bool(result.get("ok", True)), data=result)


@router.get(
    "/audit-logs",
    response_model=AuditLogListResponse,
    summary="查询管理员写操作安全审计日志",
    description="按操作类型或管理员标识倒序查询 `audit_logs` 表记录（所有写入均已完成密钥脱敏）。",
)
async def ops_list_audit_logs(
    request: Request,
    action: str | None = Query(default=None, description="按动作精确过滤，例如 POST /api/v1/ops/audit-viability"),
    user: str | None = Query(default=None, description="按操作者标识精确过滤"),
    limit: int = Query(default=50, ge=1, le=500, description="返回记录数上限"),
) -> AuditLogListResponse:
    override_conn = getattr(request.app.state, "db_override", None)
    if override_conn is not None:
        rows = list_admin_audit_logs(action=action, user=user, limit=limit, conn=override_conn)
    else:
        rows = await asyncio.to_thread(
            list_admin_audit_logs,
            action=action,
            user=user,
            limit=limit,
        )
    entries = [AuditLogEntry.model_validate(row) for row in rows]
    return AuditLogListResponse(ok=True, data=AuditLogListData(items=entries, total=len(entries)))


# ── Prompt 版本管理（prompt_versions）───────────────────────────────────────


class PromptVersionEntry(BaseModel):
    id: int = Field(..., description="Prompt 版本自增 ID")
    agent_name: str = Field(..., description="使用方标识（如 ai_brief、narrative）")
    prompt_key: str = Field(..., description="同一使用方下的指令用途键（如 brief、analysis）")
    version: str = Field(..., description="版本号字符串（如 v1.2）")
    content: str = Field(..., description="角色指令正文")
    is_default: bool = Field(..., description="是否为当前生效版本")
    created_by: str | None = Field(default=None, description="创建者")
    created_at: str | None = Field(default=None, description="创建时间")


class PromptVersionListData(BaseModel):
    items: list[PromptVersionEntry] = Field(default_factory=list)
    total: int = Field(..., description="本次返回条数")


class PromptVersionListResponse(BaseModel):
    ok: bool = True
    data: PromptVersionListData


class PromptVersionCreateRequest(BaseModel):
    agent_name: str = Field(..., min_length=1, max_length=64, description="使用方标识")
    prompt_key: str = Field(..., min_length=1, max_length=64, description="指令用途键")
    version: str = Field(..., min_length=1, max_length=32, description="版本号")
    content: str = Field(..., min_length=10, max_length=20000, description="角色指令正文")
    is_default: bool = Field(default=False, description="创建后是否立即设为生效版本")


class PromptVersionSingleResponse(BaseModel):
    ok: bool = True
    data: PromptVersionEntry


def _to_entry(row: dict[str, Any]) -> PromptVersionEntry:
    created_at = row.get("created_at")
    return PromptVersionEntry(
        id=int(row["id"]),
        agent_name=str(row["agent_name"]),
        prompt_key=str(row["prompt_key"]),
        version=str(row["version"]),
        content=str(row["content"]),
        is_default=bool(row.get("is_default")),
        created_by=(str(row["created_by"]) if row.get("created_by") is not None else None),
        created_at=(str(created_at) if created_at is not None else None),
    )


async def _with_prompt_repo(request: Request, fn: Callable[[PromptVersionsRepository], _T]) -> _T:
    """在测试注入连接或线程池中执行 prompt_versions 仓储操作，避免阻塞事件循环。"""
    override_conn = getattr(request.app.state, "db_override", None)
    if override_conn is not None:
        return fn(PromptVersionsRepository(override_conn))

    def _run() -> _T:
        from app.db import connection_scope

        with connection_scope() as conn:
            return fn(PromptVersionsRepository(conn))

    return await asyncio.to_thread(_run)


@router.get(
    "/prompts",
    response_model=PromptVersionListResponse,
    summary="列出 LLM 角色指令版本",
    description="按使用方与指令键列出 `prompt_versions` 表记录，可按 agent_name 过滤。",
)
async def ops_list_prompts(
    request: Request,
    agent_name: str | None = Query(default=None, max_length=64, description="按使用方过滤"),
    limit: int = Query(default=100, ge=1, le=200, description="返回条数上限"),
) -> PromptVersionListResponse:
    rows = await _with_prompt_repo(request, lambda repo: repo.list_versions(agent_name=agent_name, limit=limit))
    entries = [_to_entry(r) for r in rows]
    return PromptVersionListResponse(data=PromptVersionListData(items=entries, total=len(entries)))


@router.post(
    "/prompts",
    response_model=PromptVersionSingleResponse,
    status_code=201,
    summary="新增 LLM 角色指令版本",
    description="写入一条新的角色指令版本；is_default=true 时同时设为该 (agent_name, prompt_key) 的生效版本。",
)
async def ops_create_prompt(request: Request, payload: PromptVersionCreateRequest) -> PromptVersionSingleResponse:
    created_by = str(get_current_user(request).get("user_id") or "admin")

    def _create(repo: PromptVersionsRepository) -> dict[str, Any] | None:
        existing = repo.conn.execute(
            "SELECT id FROM prompt_versions WHERE agent_name = ? AND prompt_key = ? AND version = ?",
            (payload.agent_name, payload.prompt_key, payload.version),
        ).fetchone()
        if existing:
            return None
        new_id = repo.insert(
            agent_name=payload.agent_name,
            prompt_key=payload.prompt_key,
            version=payload.version,
            content=payload.content,
            created_by=created_by,
            is_default=payload.is_default,
        )
        return repo.get_by_id(new_id)

    try:
        row = await _with_prompt_repo(request, _create)
    except sqlite3.IntegrityError as exc:
        raise HTTPException(
            status_code=409,
            detail={"code": "PROMPT_VERSION_EXISTS", "message": "该使用方/指令键下已存在同名版本"},
        ) from exc
    if row is None:
        raise HTTPException(
            status_code=409,
            detail={"code": "PROMPT_VERSION_EXISTS", "message": "该使用方/指令键下已存在同名版本"},
        )
    return PromptVersionSingleResponse(data=_to_entry(row))


@router.post(
    "/prompts/{prompt_id}/activate",
    response_model=PromptVersionSingleResponse,
    summary="激活指定角色指令版本",
    description="把指定版本设为其 (agent_name, prompt_key) 的唯一生效版本，并取消同组其余版本的默认标记。",
)
async def ops_activate_prompt(request: Request, prompt_id: int) -> PromptVersionSingleResponse:
    def _activate(repo: PromptVersionsRepository) -> dict[str, Any] | None:
        if not repo.set_default(prompt_id):
            return None
        return repo.get_by_id(prompt_id)

    row = await _with_prompt_repo(request, _activate)
    if row is None:
        raise HTTPException(
            status_code=404,
            detail={"code": "PROMPT_VERSION_NOT_FOUND", "message": f"找不到 prompt 版本 {prompt_id}"},
        )
    return PromptVersionSingleResponse(data=_to_entry(row))
