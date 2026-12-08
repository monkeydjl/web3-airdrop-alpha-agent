"""Unified Scheduler — merges collection + analysis into a single APScheduler instance.

ADR-005 双调度模型的归并实现。此前 `CollectionScheduler` 和 `AnalysisScheduler`
各自持有独立的 `AsyncIOScheduler` 实例，造成：
1. 两个调度线程池、两套 misfire 配置、两套 shutdown 逻辑
2. 生命周期管理分散（第二个启动失败需手动回收第一个）
3. skip-if-running 语义隐式（靠 `QueueDrainInProgressError` 异常捕获），
   无法在触发前显式判断

本模块用单个 `AsyncIOScheduler` 注册全部 job，并在分析触发前**显式检查**
`active_runs()` 实现跳过——§11「前一次未完成则跳过」语义。

2026-08-22 补入归档 job：`app/archive.py` 的归档逻辑此前只有手动脚本调用，
没有任何调度，等于保留期配置从未生效过。

Reference:
- ENGINEERING_ROADMAP.md §11 调度
- ADR-005 APScheduler 内嵌调度
- V2_TASKS.md B3
- DATABASE_DDL.md §6 数据保留策略
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import structlog
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger

from app.collectors.base import CollectorResult
from app.collectors.metrics import CollectionMetrics
from app.config import settings
from app.inflight import QUEUE_DRAIN_KEY, QueueDrainInProgressError, active_runs, claim_run, collect_key
from app.metrics import (
    COLLECTION_DUPLICATES,
    COLLECTION_DURATION,
    COLLECTION_ITEMS,
    COLLECTION_RUNS,
)
from app.pipeline_run import execute_analysis_pipeline, record_pipeline_run

if TYPE_CHECKING:
    from app.collectors.registry import CollectorRegistry

logger = structlog.get_logger(__name__)

CollectionCallback = Callable[[str, "CollectorResult"], Awaitable[None]]


class UnifiedScheduler:
    """统一调度器：采集 + 分析共用一个 APScheduler 实例。

    取代此前分离的 `CollectionScheduler` + `AnalysisScheduler`，提供：
    - 单一 `AsyncIOScheduler`（一个线程池、一套 misfire 配置）
    - 显式 skip-if-running：分析触发前检查 `QUEUE_DRAIN_KEY` 是否在飞
    - 统一生命周期管理（start/shutdown 一次调用覆盖全部 job）
    """

    def __init__(
        self,
        registry: CollectorRegistry,
        on_collection: CollectionCallback | None = None,
    ) -> None:
        self.registry = registry
        self.on_collection = on_collection
        self.scheduler = AsyncIOScheduler(timezone=settings.timezone)
        self.metrics = CollectionMetrics()
        self._logger = logger.bind(component="unified_scheduler")

    # ── 生命周期 ──────────────────────────────────

    def start(self) -> None:
        """启动统一调度器：注册全部采集 job + 分析 job + 归档 job + 推送 job + 活性探测，然后启动。"""
        if (
            not settings.scheduler_enabled
            and not settings.collection_scheduler_enabled
            and not settings.archive_scheduler_enabled
            and not settings.notify_enabled
            and not settings.vitals_scheduler_enabled
            and not settings.launch_review_scheduler_enabled
            and not settings.alpha_digest_scheduler_enabled
        ):
            self._logger.info("unified_scheduler.disabled")
            return

        # 复位关停标志（2026-11-13 / P2-4）：HA 场景 demote→promote 时，
        # 上一次 shutdown() 已安排销毁旧 AsyncIOScheduler 的内部执行器，直接 start() 会失败；
        # 只要经历过 shutdown，无论旧实例的异步停机回调是否已跑完，都必须重建干净实例。
        if getattr(self, "_has_been_shutdown", False):
            self.scheduler = AsyncIOScheduler(timezone=settings.timezone)
        self._is_shutting_down = False
        self._has_been_shutdown = False

        self._register_collection_jobs()
        self._register_analysis_job()
        self._register_archive_job()
        self._register_notify_job()
        self._register_vitals_job()
        self._register_launch_review_job()
        self._register_alpha_digest_job()
        self.scheduler.start()
        self._logger.info("unified_scheduler.started")

    def shutdown(self, wait: bool = True) -> None:
        """停止调度器（未启动时为 no-op，避免 SchedulerNotRunningError）。"""
        if getattr(self, "_is_shutting_down", False):
            return
        if self.scheduler.running:
            self._is_shutting_down = True
            self._has_been_shutdown = True
            import contextlib

            from apscheduler.schedulers.base import SchedulerNotRunningError

            with contextlib.suppress(SchedulerNotRunningError):
                self.scheduler.shutdown(wait=wait)
                self._logger.info("unified_scheduler.shutdown")

    # ── 采集 job 注册 ──────────────────────────────

    def _register_collection_jobs(self) -> None:
        """注册各采集源任务（吸收自 CollectionScheduler）。"""
        if not settings.collection_scheduler_enabled:
            self._logger.info("unified_scheduler.collection_disabled")
            return

        cron_map = {
            "defillama": settings.defillama_cron,
            "github": settings.github_cron,
            "github_curated": settings.github_curated_cron,
            "coingecko": settings.coingecko_cron,
            "cryptorank": settings.cryptorank_cron,
            "rootdata": settings.rootdata_cron,
            "twitter_kol": settings.twitter_kol_cron,
            "twitter_keyword": settings.twitter_keyword_cron,
            "etherscan": settings.etherscan_cron,
            "galxe": settings.galxe_cron,
            "layer3": settings.layer3_cron,
            "discord": settings.discord_cron,
            "reddit": settings.reddit_cron,
            "medium": settings.medium_cron,
            "mirror": settings.mirror_cron,
            "telegram": settings.telegram_cron,
            "farcaster": settings.farcaster_cron,
        }

        for source_id, cron in cron_map.items():
            collector = self.registry.get(source_id)
            if collector and collector.is_enabled():
                self.scheduler.add_job(
                    self._run_collection,
                    trigger=CronTrigger.from_crontab(cron, timezone=settings.timezone),
                    id=f"collect_{source_id}",
                    name=f"Collect {source_id}",
                    replace_existing=True,
                    args=(source_id,),
                    misfire_grace_time=settings.scheduler_misfire_grace_seconds,
                    coalesce=True,
                    max_instances=1,
                )
                self._logger.info(
                    "unified_scheduler.collection_job_added",
                    source_id=source_id,
                    cron=cron,
                    timezone=settings.timezone,
                )

    async def _run_collection(self, source_id: str) -> None:
        """执行单个采集任务（吸收自 CollectionScheduler）。"""
        collector = self.registry.get(source_id)
        if not collector or not collector.is_enabled():
            self._logger.warning("unified_scheduler.skip_disabled", source_id=source_id)
            return

        try:
            from app.db import connection_scope

            def _check_op() -> bool:
                with connection_scope() as conn:
                    row = conn.execute(
                        "SELECT enabled FROM data_sources WHERE source_id = ?",
                        (source_id,),
                    ).fetchone()
                    return row is None or bool(row["enabled"])

            # P1-4: 同步 DB 读取移出主事件循环
            if not await asyncio.to_thread(_check_op):
                self._logger.info(
                    "unified_scheduler.skip_operator_disabled",
                    source_id=source_id,
                )
                return
        except Exception as exc:
            self._logger.warning(
                "unified_scheduler.operator_flag_check_failed",
                source_id=source_id,
                error_type=type(exc).__name__,
                error=str(exc)[:160],
            )

        # 与手动 /collections/{source_id}/trigger 共享同一把源级在飞锁，防定时任务与手动触发并发重入
        with claim_run(collect_key(source_id)) as acquired:
            if not acquired:
                self._logger.info(
                    "unified_scheduler.skip_disabled",
                    source_id=source_id,
                    reason="collection_in_progress",
                )
                return

            started_at = datetime.now(UTC)
            self._logger.info(
                "unified_scheduler.collection_started",
                source_id=source_id,
                started_at=started_at.isoformat(),
            )

            try:
                result = await collector.collect()
            except Exception as e:
                result = CollectorResult(
                    source_id=source_id,
                    status="error",
                    error_message=str(e),
                )
                result.started_at = started_at
                result.finished_at = datetime.now(UTC)
                self._logger.error(
                    "unified_scheduler.collection_failed",
                    source_id=source_id,
                    error=str(e),
                )

            if not result.started_at:
                result.started_at = started_at
            if not result.finished_at:
                result.finished_at = datetime.now(UTC)

            duration = (result.finished_at - result.started_at).total_seconds()
            COLLECTION_RUNS.labels(source_id=source_id, status=result.status).inc()
            COLLECTION_DURATION.labels(source_id=source_id).observe(duration)
            COLLECTION_ITEMS.labels(source_id=source_id).inc(len(result.items))

            if self.on_collection:
                try:
                    await self.on_collection(source_id, result)
                except Exception as e:
                    self._logger.error(
                        "unified_scheduler.collection_callback_failed",
                        source_id=source_id,
                        error=str(e),
                    )

            COLLECTION_DUPLICATES.labels(source_id=source_id).inc(result.items_duplicate or 0)

            try:
                # 告警评估涉及多条聚合查询与 JSON 解析，放线程池避免阻塞事件循环
                await asyncio.to_thread(self.metrics.check_alerts, window_hours=24)
            except Exception as e:
                self._logger.error("unified_scheduler.metrics_alert_failed", error=str(e))

            self._logger.info(
                "unified_scheduler.collection_completed",
                source_id=source_id,
                status=result.status,
                items=len(result.items),
            )

    async def trigger_collection_now(self, source_id: str) -> dict[str, Any]:
        """手动立即触发一次采集。"""
        await self._run_collection(source_id)
        return {"source_id": source_id, "triggered_at": datetime.now(UTC).isoformat()}

    # ── 分析 job 注册 + skip-if-running ────────────

    def _register_analysis_job(self) -> None:
        """注册分析排空 job（吸收自 AnalysisScheduler）。"""
        if not settings.scheduler_enabled:
            self._logger.info("unified_scheduler.analysis_disabled")
            return

        self.scheduler.add_job(
            self._run_analysis,
            trigger=CronTrigger.from_crontab(settings.cron_expression, timezone=settings.timezone),
            id="analysis_run_queue",
            name="Analyze unprocessed raw_projects",
            replace_existing=True,
            misfire_grace_time=settings.scheduler_misfire_grace_seconds,
            coalesce=True,
            max_instances=1,
        )
        self._logger.info(
            "unified_scheduler.analysis_job_added",
            cron=settings.cron_expression,
            timezone=settings.timezone,
            misfire_grace_seconds=settings.scheduler_misfire_grace_seconds,
        )

    async def _run_analysis(self) -> None:
        """执行分析排空，带显式 skip-if-running 检查。

        §11「前一次未完成则跳过」语义：
        在调用 `execute_analysis_pipeline` 之前**显式检查** `QUEUE_DRAIN_KEY`
        是否已在 `active_runs()` 中。若在飞则跳过并记日志，不触发 pipeline。

        这比此前"先调用再捕获 `QueueDrainInProgressError`"更高效：
        避免了无意义的 `claim_run` 争抢与异常构造/捕获开销。
        仍保留 except 兜底以防竞态（检查与调用之间有其他入口抢到锁）。
        """
        # ── 显式 skip-if-running ──
        if QUEUE_DRAIN_KEY in active_runs():
            self._logger.info(
                "unified_scheduler.analysis_skipped",
                reason="queue_drain_in_progress",
                guard_key=QUEUE_DRAIN_KEY,
            )
            return

        self._logger.info("unified_scheduler.analysis_started")
        started = time.perf_counter()
        run_id = f"cron-run-{datetime.now(UTC).strftime('%Y%m%d-%H%M%S-%f')}"
        try:
            result = await execute_analysis_pipeline(trigger="cron")
            self._logger.info(
                "unified_scheduler.analysis_completed",
                project_count=result.get("project_count"),
                scored_count=result.get("scored_count"),
                persisted_count=result.get("persisted_count"),
                status=result.get("status"),
            )
        except QueueDrainInProgressError:
            # 竞态兜底：显式检查通过后，调用 execute_analysis_pipeline 之前
            # 另一个入口（如 collection auto-run）抢到了锁。跳过即可。
            self._logger.info(
                "unified_scheduler.analysis_skipped",
                reason="queue_drain_in_progress_race",
                guard_key=QUEUE_DRAIN_KEY,
            )
        except Exception as e:
            self._logger.error("unified_scheduler.analysis_failed", error=str(e), exc_info=True)
            record_pipeline_run(
                run_id=run_id,
                trigger="cron",
                duration_ms=int((time.perf_counter() - started) * 1000),
                summary={"status": "failed"},
                error=str(e),
            )

    async def trigger_analysis_now(self) -> dict[str, Any]:
        """手动立即触发一次分析。"""
        return await execute_analysis_pipeline(trigger="manual")

    # ── 归档 job 注册 ──────────────────────────────

    def _register_archive_job(self) -> None:
        """注册归档清理 job。

        归档逻辑（`app/archive.py`）此前只有手动脚本会调用，**没有任何调度**，
        所以保留期配置实际上从未生效过。默认 03:00 跑，在所有采集 job
        （08:00–10:30）之前完成，避免和写入争锁。
        """
        if not settings.archive_scheduler_enabled:
            self._logger.info("unified_scheduler.archive_disabled")
            return

        self.scheduler.add_job(
            self._run_archive,
            trigger=CronTrigger.from_crontab(settings.archive_cron, timezone=settings.timezone),
            id="archive_cleanup",
            name="Archive expired raw collection data",
            replace_existing=True,
            misfire_grace_time=settings.scheduler_misfire_grace_seconds,
            coalesce=True,
            max_instances=1,
        )
        self._logger.info(
            "unified_scheduler.archive_job_added",
            cron=settings.archive_cron,
            timezone=settings.timezone,
        )

    def _run_archive(self) -> None:
        """执行一次归档清理并记入 `archive_runs`。

        同步函数：归档全是 SQL，没有 await 点；APScheduler 会把它丢到线程池里，
        因此不会阻塞事件循环。异常不外抛 —— 归档失败不该让调度器停掉，
        失败已经作为一行 `status=failed` 记进历史了。
        """
        from app.archive import RawDataArchiver
        from app.db import connection_scope
        from app.repositories.archive_runs import TRIGGER_SCHEDULER

        archiver = RawDataArchiver()
        with connection_scope() as conn:
            try:
                result = archiver.run_and_record(conn, trigger=TRIGGER_SCHEDULER)
                self._logger.info(
                    "unified_scheduler.archive_completed",
                    **result.to_dict(),
                )
            except Exception as e:
                self._logger.error("unified_scheduler.archive_failed", error=str(e), exc_info=True)

            # audit_logs / opportunity_economic_snapshots / action_queue_recommendations 的保留期清理。
            # 单独一个事务：它们失败不该回滚上面已提交的归档，反之归档失败也不该挡住这里。
            try:
                audit_pruned = archiver.prune_audit_logs(conn)
                snapshots_pruned = archiver.prune_opportunity_economic_snapshots(conn)
                recs_pruned = archiver.prune_action_queue_recommendations(conn)
                conn.commit()
                self._logger.info(
                    "unified_scheduler.retention_prune_completed",
                    audit_logs_pruned=audit_pruned,
                    economic_snapshots_pruned=snapshots_pruned,
                    action_recommendations_pruned=recs_pruned,
                )
            except Exception as e:
                conn.rollback()
                self._logger.error("unified_scheduler.retention_prune_failed", error=str(e), exc_info=True)

    # ── 官网活性探测 job（vitals，2026-09-08）──────
    #
    #    探测的是「这项目官网还活着吗」—— Goose 这类僵尸项目的官网域名
    #    往往早已停服，而一个还活着的站点是「想做这个项目的人摸着官网
    #    能能走」的前提。曾经的漏检：采集不知道它，分析也当它是活的。

    def _register_vitals_job(self) -> None:
        """注册官网活性探测 job（每天空闲时段跑一轮）。"""
        if not settings.vitals_scheduler_enabled:
            self._logger.info("unified_scheduler.vitals_disabled")
            return

        self.scheduler.add_job(
            self._run_vitals,
            trigger=CronTrigger.from_crontab(settings.vitals_cron, timezone=settings.timezone),
            id="vitals_probe",
            name="Probe project site liveness",
            replace_existing=True,
            misfire_grace_time=3600,
            coalesce=True,
            max_instances=1,
        )
        self._logger.info(
            "unified_scheduler.vitals_job_added",
            cron=settings.vitals_cron,
            timezone=settings.timezone,
        )

    async def _run_vitals(self) -> None:
        """执行一轮探测：异步探测，结果写回 meta.signals；状态变了才写库，
        不会为「没变化」反复推高 updated_at 进而毁连 AI 简报缓存。"""
        from app.services.vitals import run_vitals_probe

        try:
            stats = await run_vitals_probe()
            # 只在统计里的 down 非零时额外 warning —— 让监控能看到
            # 「今天有项目官网挂了」，正常日子推 info 就够
            log = self._logger.warning if stats["down"] else self._logger.info
            log("unified_scheduler.vitals_completed", **stats)
        except Exception as e:
            self._logger.error("unified_scheduler.vitals_failed", error=str(e), exc_info=True)

    # ── 已发币复查 job（2026-10-08，ADR-015 补充）──────
    #
    #    入库门只拦新原始行，库里已入库的已发币项目不会自己消失。这里每天
    #    复查一遍：确认已发币且无后续空投路径 → 隐藏；路径出现 → 恢复。

    def _register_launch_review_job(self) -> None:
        """注册已发币复查 job（采集之后跑，用当天最新原始行）。"""
        if not settings.launch_review_scheduler_enabled:
            self._logger.info("unified_scheduler.launch_review_disabled")
            return

        self.scheduler.add_job(
            self._run_launch_review,
            trigger=CronTrigger.from_crontab(settings.launch_review_cron, timezone=settings.timezone),
            id="launch_review",
            name="Hide launched projects without airdrop path",
            replace_existing=True,
            misfire_grace_time=3600,
            coalesce=True,
            max_instances=1,
        )
        self._logger.info(
            "unified_scheduler.launch_review_job_added",
            cron=settings.launch_review_cron,
            timezone=settings.timezone,
        )

    async def _run_launch_review(self) -> None:
        """执行一轮复查（同步 DB 读写，放线程池不阻塞事件循环）。

        先按需刷新 CoinGecko 币表（超过 7 天才真的出网）。刷新失败不挡复查：
        旧缓存照用，从没刷成功过就是空表、核实不生效。
        """
        from app.services.launch_review import run_launch_review
        from app.services.token_registry import refresh_registry

        try:
            await refresh_registry()
            stats = await asyncio.to_thread(run_launch_review)
            self._logger.info("unified_scheduler.launch_review_completed", **stats)
        except Exception as e:
            self._logger.error("unified_scheduler.launch_review_failed", error=str(e), exc_info=True)

    # ── 推送 job 注册（ACTION_LOOP_DESIGN §2）──────

    def _register_notify_job(self) -> None:
        """注册每日摘要推送 job（决策推送 F1）。

        默认 09:00 UTC，排在采集（08:00-10:30）与分析（08:00）之后：
        摘要说的是「今天新增了什么」，太早跑会把当天还没采到的算漏。
        """
        if not settings.notify_enabled:
            self._logger.info("unified_scheduler.notify_disabled")
            return

        self.scheduler.add_job(
            self._run_notify_digest,
            trigger=CronTrigger.from_crontab(settings.notify_digest_cron, timezone=settings.timezone),
            id="notify_digest",
            name="Decision push daily digest",
            replace_existing=True,
            misfire_grace_time=settings.scheduler_misfire_grace_seconds,
            coalesce=True,
            max_instances=1,
        )
        self._logger.info(
            "unified_scheduler.notify_job_added",
            cron=settings.notify_digest_cron,
            timezone=settings.timezone,
        )

    async def _run_notify_digest(self) -> None:
        """执行一次每日摘要评估与发送。失败不外抛 —— 推送失败不该停调度器。"""
        from app.notify.service import run_daily_digest

        self._logger.info("unified_scheduler.notify_started")
        try:
            stats = await run_daily_digest()
        except Exception as e:
            self._logger.error("unified_scheduler.notify_failed", error=str(e), exc_info=True)
            return
        self._logger.info("unified_scheduler.notify_completed", **stats)

    # ── Alpha 投研速递 job 注册 ────────────────────

    def _register_alpha_digest_job(self) -> None:
        """注册每日 Alpha 投研周报与动态速递定时任务。"""
        if not settings.alpha_digest_scheduler_enabled:
            self._logger.info("unified_scheduler.alpha_digest_disabled")
            return

        cron = settings.alpha_digest_cron
        self.scheduler.add_job(
            self._run_alpha_digest_job,
            trigger=CronTrigger.from_crontab(cron, timezone=settings.timezone),
            id="daily_alpha_digest",
            name="Daily Alpha Digest Generator",
            replace_existing=True,
            misfire_grace_time=settings.scheduler_misfire_grace_seconds,
            coalesce=True,
            max_instances=1,
        )
        self._logger.info("unified_scheduler.alpha_digest_job_added", cron=cron)

    async def _run_alpha_digest_job(self) -> None:
        """生成每日 Alpha 动态与周报快照，并将摘要落库（logs 表）留痕。"""
        try:
            from app.repository import LogRepository
            from app.services.alpha_digest import generate_alpha_digest

            digest = await asyncio.to_thread(generate_alpha_digest, window_days=7, min_score=70.0, limit=15)
            run_id = f"alpha-digest-{datetime.now(UTC).strftime('%Y%m%d-%H%M%S')}"
            summary_payload = {
                "generated_at": digest.get("generated_at"),
                "window_days": digest.get("window_days", 7),
                "total_projects": len(digest.get("top_projects") or digest.get("projects") or []),
                "headline": digest.get("headline") or digest.get("summary"),
            }
            await asyncio.to_thread(
                LogRepository().log_run,
                run_id=run_id,
                agent_name="alpha_digest",
                output_data=summary_payload,
            )
            self._logger.info(
                "unified_scheduler.alpha_digest_completed",
                run_id=run_id,
                total_projects=summary_payload["total_projects"],
            )
        except Exception as e:
            self._logger.error("unified_scheduler.alpha_digest_failed", error=str(e))

    # ── 诊断 ──────────────────────────────────────

    def get_jobs(self) -> list[dict[str, Any]]:
        """获取已注册任务列表（采集 + 分析统一视图）。"""
        return [
            {
                "id": job.id,
                "name": job.name,
                "next_run_time": job.next_run_time.isoformat() if job.next_run_time else None,
            }
            for job in self.scheduler.get_jobs()
        ]
