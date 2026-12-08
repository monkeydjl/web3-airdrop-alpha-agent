"""Tests for UnifiedScheduler (B3, §11).

Covers:
- Skip-if-running: when a queue drain is in progress, the second trigger is skipped + logged
- No overlap: concurrent analysis triggers never produce overlapping runs
- Unified lifecycle: single start/shutdown covers both collection + analysis jobs
- Job registration: both collection and analysis jobs registered on single scheduler
- Manual trigger: trigger_analysis_now / trigger_collection_now work

Reference:
- V2_TASKS.md B3
- ENGINEERING_ROADMAP.md §11 调度
- ADR-005 APScheduler 内嵌调度
"""

from __future__ import annotations

import asyncio
from unittest.mock import MagicMock

import pytest

from app.config import settings
from app.inflight import QUEUE_DRAIN_KEY, active_runs, claim_run, reset_active_runs
from app.scheduler import UnifiedScheduler

# ── Fixtures ──────────────────────────────────


@pytest.fixture(autouse=True)
def _clean_inflight():
    reset_active_runs()
    yield
    reset_active_runs()


def _make_fake_registry():
    """Build a fake registry with no enabled collectors (tests focus on analysis)."""
    registry = MagicMock()
    registry.list_enabled.return_value = []
    registry.get.return_value = None
    return registry


# ── Skip-if-running ─────────────────────────────


@pytest.mark.asyncio
async def test_skip_if_running_when_drain_in_progress(monkeypatch):
    """When QUEUE_DRAIN_KEY is in active_runs(), _run_analysis skips and logs."""
    registry = _make_fake_registry()
    sched = UnifiedScheduler(registry)

    # Simulate a drain already in progress
    with claim_run(QUEUE_DRAIN_KEY) as acquired:
        assert acquired
        assert QUEUE_DRAIN_KEY in active_runs()

        events: list[str] = []
        mock_logger = MagicMock(
            info=lambda event, **kw: events.append(event),
            warning=lambda event, **kw: events.append(event),
            error=lambda event, **kw: events.append(event),
        )
        # _logger is bound in __init__; must patch the instance attribute
        monkeypatch.setattr(sched, "_logger", mock_logger)

        await sched._run_analysis()

    assert "unified_scheduler.analysis_skipped" in events
    # execute_analysis_pipeline should NOT have been called
    assert "unified_scheduler.analysis_started" not in events


@pytest.mark.asyncio
async def test_skip_if_running_logs_reason(monkeypatch):
    """The skip log includes the reason and guard key."""
    registry = _make_fake_registry()
    sched = UnifiedScheduler(registry)

    captured: list[dict] = []
    mock_logger = MagicMock(
        info=lambda event, **kw: captured.append({"event": event, **kw}),
        warning=lambda event, **kw: captured.append({"event": event, **kw}),
        error=lambda event, **kw: captured.append({"event": event, **kw}),
    )
    monkeypatch.setattr(sched, "_logger", mock_logger)

    with claim_run(QUEUE_DRAIN_KEY):
        await sched._run_analysis()

    skip_logs = [e for e in captured if e["event"] == "unified_scheduler.analysis_skipped"]
    assert len(skip_logs) == 1
    assert skip_logs[0]["reason"] == "queue_drain_in_progress"
    assert skip_logs[0]["guard_key"] == QUEUE_DRAIN_KEY


@pytest.mark.asyncio
async def test_no_overlap_concurrent_triggers(monkeypatch):
    """Two concurrent _run_analysis calls: one runs, the other is skipped."""
    registry = _make_fake_registry()
    sched = UnifiedScheduler(registry)

    drain_started = asyncio.Event()
    release_drain = asyncio.Event()
    call_count = 0

    async def fake_pipeline(**kwargs):
        nonlocal call_count
        call_count += 1
        # Simulate the real pipeline's claim_run behavior so the guard works
        from app.inflight import QUEUE_DRAIN_KEY as QDK

        with claim_run(QDK) as acquired:
            assert acquired
            drain_started.set()
            await release_drain.wait()
        return {
            "run_id": "test-run",
            "status": "completed",
            "project_count": 0,
            "scored_count": 0,
            "persisted_count": 0,
        }

    # 只需替换 pipeline：指标 gauge 由 pipeline_run 内部更新，scheduler 自己
    # 并不引用 update_db_gauges（此前这里 patch 的是一个已失效的残留符号）。
    monkeypatch.setattr("app.scheduler.execute_analysis_pipeline", fake_pipeline)

    # Start first analysis (will block on release_drain)
    task1 = asyncio.create_task(sched._run_analysis())
    await asyncio.wait_for(drain_started.wait(), timeout=5)

    # While first is running, start second — should be skipped
    task2 = asyncio.create_task(sched._run_analysis())
    result2 = await asyncio.wait_for(task2, timeout=5)

    # Second should have returned None (skipped, no exception)
    assert result2 is None
    assert call_count == 1  # Only one pipeline execution

    # Release the first
    release_drain.set()
    await asyncio.wait_for(task1, timeout=5)

    assert call_count == 1  # Still only one


# ── Unified lifecycle ──────────────────────────


@pytest.mark.asyncio
async def test_start_registers_both_collection_and_analysis_jobs(monkeypatch):
    """Unified scheduler registers collection jobs + analysis job on a single AsyncIOScheduler."""
    # Build a fake registry with one enabled collector
    fake_collector = MagicMock()
    fake_collector.is_enabled.return_value = True
    fake_collector.source_id = "defillama"

    registry = MagicMock()
    registry.list_enabled.return_value = [fake_collector]
    registry.get.return_value = fake_collector

    monkeypatch.setattr(settings, "scheduler_enabled", True)
    monkeypatch.setattr(settings, "collection_scheduler_enabled", True)

    sched = UnifiedScheduler(registry)
    sched.start()

    try:
        jobs = sched.scheduler.get_jobs()
        job_ids = [j.id for j in jobs]

        # Collection job registered
        assert any(j.startswith("collect_") for j in job_ids), f"No collection jobs: {job_ids}"
        # Analysis job registered
        assert "analysis_run_queue" in job_ids, f"No analysis job: {job_ids}"
    finally:
        sched.shutdown(wait=False)


@pytest.mark.asyncio
async def test_start_disabled_when_all_flags_off(monkeypatch):
    """三个开关（采集 / 分析 / 归档）全关时才不启动调度器。

    归档是 2026-08-22 加入的第三个独立开关，所以这里从"两个"变成"三个" ——
    少关一个就会启动，这正是 test_archive_alone_still_starts_scheduler 要的行为。
    """
    registry = _make_fake_registry()
    monkeypatch.setattr(settings, "scheduler_enabled", False)
    monkeypatch.setattr(settings, "collection_scheduler_enabled", False)
    monkeypatch.setattr(settings, "archive_scheduler_enabled", False)
    monkeypatch.setattr(settings, "notify_enabled", False)
    monkeypatch.setattr(settings, "vitals_scheduler_enabled", False)
    monkeypatch.setattr(settings, "launch_review_scheduler_enabled", False)
    monkeypatch.setattr(settings, "alpha_digest_scheduler_enabled", False)

    sched = UnifiedScheduler(registry)
    sched.start()

    assert not sched.scheduler.running


@pytest.mark.asyncio
async def test_shutdown_is_noop_when_not_started():
    """shutdown() on a non-started scheduler is a no-op (no SchedulerNotRunningError)."""
    registry = _make_fake_registry()
    sched = UnifiedScheduler(registry)
    sched.shutdown()  # Should not raise


@pytest.mark.asyncio
async def test_shutdown_resets_flag_so_restart_can_stop_again(monkeypatch):
    """HA 降级→提升→再降级：shutdown 必须可重入（2026-11-13 P1）。

    修复前 `_is_shutting_down` 一旦置位永不复位（start() 也不清零）：
    第二次 demote 调 shutdown() 直接 early return，降级实例继续跑采集/分析
    job，与新旧主双跑 —— 选主本身有租约，但降级后 job 停不掉等于白选。
    """
    registry = _make_fake_registry()
    monkeypatch.setattr(settings, "scheduler_enabled", True)
    monkeypatch.setattr(settings, "collection_scheduler_enabled", True)

    sched = UnifiedScheduler(registry)
    sched.start()
    sched.shutdown(wait=False)
    # APScheduler 3.11 的 AsyncIOScheduler._shutdown 经 call_soon_threadsafe
    # 延迟到下一轮事件循环 —— 让出一次循环再断言。
    await asyncio.sleep(0)
    assert not sched.scheduler.running

    sched.start()  # demote → promote：重新注册并启动
    assert sched.scheduler.running

    sched.shutdown(wait=False)  # 第二次 demote：修复前是 no-op
    await asyncio.sleep(0)
    assert not sched.scheduler.running, (
        "restart 后第二次 shutdown 未生效 —— 关停标志被首次 shutdown 永久置位，降级实例会继续跑 job 与新主双跑"
    )


# ── Analysis execution ─────────────────────────


@pytest.mark.asyncio
async def test_analysis_runs_when_not_in_progress(monkeypatch):
    """When no drain is in progress, _run_analysis executes the pipeline."""
    registry = _make_fake_registry()
    sched = UnifiedScheduler(registry)

    called = False

    async def fake_pipeline(**kwargs):
        nonlocal called
        called = True
        return {
            "run_id": "test-run",
            "status": "completed",
            "project_count": 5,
            "scored_count": 3,
            "persisted_count": 3,
        }

    # 同上：gauge 更新在 pipeline_run 内，scheduler 不引用该符号
    monkeypatch.setattr("app.scheduler.execute_analysis_pipeline", fake_pipeline)

    await sched._run_analysis()

    assert called


@pytest.mark.asyncio
async def test_analysis_failure_records_pipeline_run(monkeypatch):
    """When _run_analysis catches an exception (not QueueDrainInProgressError), it records the run."""
    registry = _make_fake_registry()
    sched = UnifiedScheduler(registry)

    async def boom(**kwargs):
        raise RuntimeError("pipeline exploded")

    monkeypatch.setattr("app.scheduler.execute_analysis_pipeline", boom)

    recorded: list[dict] = []

    def fake_record(*, run_id, trigger, duration_ms, summary, error=None, **kw):
        recorded.append(
            {
                "run_id": run_id,
                "trigger": trigger,
                "error": error,
                "summary": summary,
            }
        )

    monkeypatch.setattr("app.scheduler.record_pipeline_run", fake_record)

    await sched._run_analysis()

    assert len(recorded) == 1
    assert recorded[0]["trigger"] == "cron"
    assert "pipeline exploded" in recorded[0]["error"]


@pytest.mark.asyncio
async def test_race_condition_falls_back_to_exception(monkeypatch):
    """If QUEUE_DRAIN_KEY is acquired between the check and the call, QueueDrainInProgressError is caught."""
    registry = _make_fake_registry()
    sched = UnifiedScheduler(registry)

    from app.inflight import QueueDrainInProgressError

    call_count = 0

    async def fake_pipeline(**kwargs):
        nonlocal call_count
        call_count += 1
        raise QueueDrainInProgressError("race condition")

    monkeypatch.setattr("app.scheduler.execute_analysis_pipeline", fake_pipeline)

    events: list[str] = []
    mock_logger = MagicMock(
        info=lambda event, **kw: events.append(event),
        warning=lambda event, **kw: events.append(event),
        error=lambda event, **kw: events.append(event),
    )
    monkeypatch.setattr(sched, "_logger", mock_logger)

    await sched._run_analysis()

    assert call_count == 1
    assert "unified_scheduler.analysis_skipped" in events


# ── Manual triggers ─────────────────────────────


@pytest.mark.asyncio
async def test_trigger_analysis_now(monkeypatch):
    """trigger_analysis_now calls execute_analysis_pipeline with trigger='manual'."""
    registry = _make_fake_registry()
    sched = UnifiedScheduler(registry)

    captured_trigger = None

    async def fake_pipeline(*, trigger=None, **kwargs):
        nonlocal captured_trigger
        captured_trigger = trigger
        return {"run_id": "manual", "status": "completed", "project_count": 0}

    monkeypatch.setattr("app.scheduler.execute_analysis_pipeline", fake_pipeline)

    result = await sched.trigger_analysis_now()

    assert captured_trigger == "manual"
    assert result["status"] == "completed"


# ── Job diagnostics ─────────────────────────────


@pytest.mark.asyncio
async def test_get_jobs_returns_unified_list(monkeypatch):
    """get_jobs() returns both collection and analysis jobs in a single list."""
    fake_collector = MagicMock()
    fake_collector.is_enabled.return_value = True
    fake_collector.source_id = "github"

    registry = MagicMock()
    registry.list_enabled.return_value = [fake_collector]
    registry.get.return_value = fake_collector

    monkeypatch.setattr(settings, "scheduler_enabled", True)
    monkeypatch.setattr(settings, "collection_scheduler_enabled", True)

    sched = UnifiedScheduler(registry)
    sched.start()
    try:
        jobs = sched.get_jobs()
        job_ids = [j["id"] for j in jobs]

        assert "collect_github" in job_ids
        assert "analysis_run_queue" in job_ids
    finally:
        sched.shutdown(wait=False)


# ── 归档 job ────────────────────────────────────
#
# 归档逻辑（app/archive.py）此前**没有任何调度会调用它** —— 只有手动脚本。
# 也就是说保留期配置写了却从未生效。这一组测试锁住"归档确实被调度了"。


@pytest.mark.asyncio
async def test_archive_job_is_registered(monkeypatch):
    """启动后归档 job 必须在 job 列表里。"""
    monkeypatch.setattr(settings, "archive_scheduler_enabled", True)
    monkeypatch.setattr(settings, "archive_cron", "0 3 * * *")

    sched = UnifiedScheduler(_make_fake_registry())
    sched.start()
    try:
        assert "archive_cleanup" in [j["id"] for j in sched.get_jobs()]
    finally:
        sched.shutdown(wait=False)


@pytest.mark.asyncio
async def test_archive_job_absent_when_disabled(monkeypatch):
    monkeypatch.setattr(settings, "archive_scheduler_enabled", False)

    sched = UnifiedScheduler(_make_fake_registry())
    sched.start()
    try:
        assert "archive_cleanup" not in [j["id"] for j in sched.get_jobs()]
    finally:
        sched.shutdown(wait=False)


@pytest.mark.asyncio
async def test_archive_alone_still_starts_scheduler(monkeypatch):
    """采集与分析都关掉、只开归档时，调度器仍要起来。

    否则 `start()` 会在"全都关了"的判断里直接 return，归档静默失效 ——
    正是归档此前从未运行的那类问题。
    """
    monkeypatch.setattr(settings, "scheduler_enabled", False)
    monkeypatch.setattr(settings, "collection_scheduler_enabled", False)
    monkeypatch.setattr(settings, "archive_scheduler_enabled", True)
    # vitals 是第五个独立开关，不符合这条测试的假设（无关维度应该关掉）
    monkeypatch.setattr(settings, "vitals_scheduler_enabled", False)
    monkeypatch.setattr(settings, "launch_review_scheduler_enabled", False)

    sched = UnifiedScheduler(_make_fake_registry())
    sched.start()
    try:
        assert sched.scheduler.running
        # 02d8708 起无条件注册 daily_alpha_digest（自身无独立开关），
        # 单开归档时实际 jobs = archive_cleanup + daily_alpha_digest。
        # APScheduler 的 get_jobs() 顺序不保证（下一次触发时间排序，与注册顺序
        # 和触发间隔有关），断言集合而非列表，避免顺序耦合的随机红。
        assert {j["id"] for j in sched.get_jobs()} == {"archive_cleanup", "daily_alpha_digest"}
    finally:
        sched.shutdown(wait=False)


@pytest.mark.asyncio
async def test_archive_job_next_run_follows_cron(monkeypatch):
    """cron 表达式真的生效（改成 4 点，下次运行就应落在 4 点）。"""
    monkeypatch.setattr(settings, "archive_scheduler_enabled", True)
    monkeypatch.setattr(settings, "archive_cron", "0 4 * * *")
    monkeypatch.setattr(settings, "timezone", "UTC")

    sched = UnifiedScheduler(_make_fake_registry())
    sched.start()
    try:
        job = next(j for j in sched.get_jobs() if j["id"] == "archive_cleanup")
        assert job["next_run_time"] is not None
        assert "T04:00:00" in job["next_run_time"]
    finally:
        sched.shutdown(wait=False)


def test_run_archive_records_a_run(monkeypatch, tmp_path):
    """_run_archive 跑完必须留下一条 archive_runs 记录，trigger=scheduler。"""
    from app.db import get_connection
    from app.repositories.archive_runs import ArchiveRunRepository

    monkeypatch.setattr(settings, "db_path", str(tmp_path / "sched_archive.db"))
    from app.db import init_db

    with get_connection() as conn:
        init_db(conn)

    UnifiedScheduler(_make_fake_registry())._run_archive()

    with get_connection() as conn:
        runs = ArchiveRunRepository(conn).list_recent()
    assert len(runs) == 1
    assert runs[0]["trigger"] == "scheduler"
    assert runs[0]["status"] == "success"


def test_run_archive_swallows_errors(monkeypatch, tmp_path):
    """归档失败不能让调度器崩掉 —— 失败已记进历史，下一个 cron 还要照跑。"""
    from app.db import get_connection, init_db

    monkeypatch.setattr(settings, "db_path", str(tmp_path / "sched_archive_fail.db"))
    with get_connection() as conn:
        init_db(conn)

    def boom(self, conn, *, trigger):
        raise RuntimeError("archive exploded")

    monkeypatch.setattr("app.archive.RawDataArchiver.run_and_record", boom)

    events: list[str] = []
    sched = UnifiedScheduler(_make_fake_registry())
    monkeypatch.setattr(
        sched,
        "_logger",
        MagicMock(
            info=lambda event, **kw: events.append(event),
            warning=lambda event, **kw: events.append(event),
            error=lambda event, **kw: events.append(event),
        ),
    )

    sched._run_archive()  # 不应抛出

    assert "unified_scheduler.archive_failed" in events
    # 归档失败不能挡住保留期清理
    assert "unified_scheduler.retention_prune_completed" in events


def test_run_archive_prunes_retention_tables(monkeypatch, tmp_path):
    """定时归档必须顺带清理 audit_logs / opportunity_economic_snapshots 的过期行。"""
    from app.db import get_connection, init_db

    monkeypatch.setattr(settings, "db_path", str(tmp_path / "sched_prune.db"))
    with get_connection() as conn:
        init_db(conn)

    calls: list[str] = []

    def fake_audit(self, conn, retention_days=None):
        calls.append("audit")
        return 3

    def fake_snapshots(self, conn, retention_days=None):
        calls.append("snapshots")
        return 5

    def fake_recs(self, conn, retention_days=None):
        calls.append("action_recs")
        return 7

    monkeypatch.setattr("app.archive.RawDataArchiver.prune_audit_logs", fake_audit)
    monkeypatch.setattr("app.archive.RawDataArchiver.prune_opportunity_economic_snapshots", fake_snapshots)
    monkeypatch.setattr("app.archive.RawDataArchiver.prune_action_queue_recommendations", fake_recs)

    logged: dict[str, dict] = {}
    sched = UnifiedScheduler(_make_fake_registry())
    monkeypatch.setattr(
        sched,
        "_logger",
        MagicMock(
            info=lambda event, **kw: logged.__setitem__(event, kw),
            warning=lambda event, **kw: logged.__setitem__(event, kw),
            error=lambda event, **kw: logged.__setitem__(event, kw),
        ),
    )

    sched._run_archive()

    assert calls == ["audit", "snapshots", "action_recs"]
    assert logged["unified_scheduler.retention_prune_completed"] == {
        "audit_logs_pruned": 3,
        "economic_snapshots_pruned": 5,
        "action_recommendations_pruned": 7,
    }


def test_run_archive_swallows_prune_errors(monkeypatch, tmp_path):
    """保留期清理失败只记日志，不外抛，也不影响已提交的归档记录。"""
    from app.db import get_connection, init_db
    from app.repositories.archive_runs import ArchiveRunRepository

    monkeypatch.setattr(settings, "db_path", str(tmp_path / "sched_prune_fail.db"))
    with get_connection() as conn:
        init_db(conn)

    def boom(self, conn, retention_days=None):
        raise RuntimeError("prune exploded")

    monkeypatch.setattr("app.archive.RawDataArchiver.prune_audit_logs", boom)

    events: list[str] = []
    sched = UnifiedScheduler(_make_fake_registry())
    monkeypatch.setattr(
        sched,
        "_logger",
        MagicMock(
            info=lambda event, **kw: events.append(event),
            warning=lambda event, **kw: events.append(event),
            error=lambda event, **kw: events.append(event),
        ),
    )

    sched._run_archive()  # 不应抛出

    assert "unified_scheduler.archive_completed" in events
    assert "unified_scheduler.retention_prune_failed" in events
    with get_connection() as conn:
        runs = ArchiveRunRepository(conn).list_recent()
    assert len(runs) == 1
    assert runs[0]["status"] == "success"


# ── vitals job（官网活性探测）───────────────────────────────────────────────
# 同归档 job 一组测：它是为了回答「这个项目官网还活着吗」而每天跑一次的
# 探测，独立于采集/分析。漏注册时新东西什么都不发生，所以今天它得被锁进
# 测试里（2026-09-08 新增的教训就是这类东西加了一直没被跑）。


@pytest.mark.asyncio
async def test_vitals_job_is_registered(monkeypatch):
    """vitals job 启动后必须出现在 job 列表里。"""
    monkeypatch.setattr(settings, "vitals_scheduler_enabled", True)

    sched = UnifiedScheduler(_make_fake_registry())
    sched.start()
    try:
        assert "vitals_probe" in [j["id"] for j in sched.get_jobs()]
    finally:
        sched.shutdown(wait=False)


@pytest.mark.asyncio
async def test_vitals_job_absent_when_disabled(monkeypatch):
    monkeypatch.setattr(settings, "vitals_scheduler_enabled", False)

    sched = UnifiedScheduler(_make_fake_registry())
    sched.start()
    try:
        assert "vitals_probe" not in [j["id"] for j in sched.get_jobs()]
    finally:
        sched.shutdown(wait=False)


@pytest.mark.asyncio
async def test_vitals_alone_still_starts_scheduler(monkeypatch):
    """vitals 是归档那种的服务—— 它了别的都关了也应该能跑起来。

    否则会跟归档 job 一样被「全都关了所以不起调度器」的诊断碾过去，
    恰恰 vitals 本来就是「托管维护」（装上就没声那类）。
    """
    monkeypatch.setattr(settings, "scheduler_enabled", False)
    monkeypatch.setattr(settings, "collection_scheduler_enabled", False)
    monkeypatch.setattr(settings, "archive_scheduler_enabled", False)
    monkeypatch.setattr(settings, "notify_enabled", False)
    monkeypatch.setattr(settings, "vitals_scheduler_enabled", True)
    monkeypatch.setattr(settings, "launch_review_scheduler_enabled", False)

    sched = UnifiedScheduler(_make_fake_registry())
    sched.start()
    try:
        assert sched.scheduler.running
        # 同上：daily_alpha_digest 无条件注册，单开 vitals 时实际两个 job。
        # 同上：APScheduler get_jobs() 顺序不保证，断言集合避免顺序耦合随机红。
        assert {j["id"] for j in sched.get_jobs()} == {"vitals_probe", "daily_alpha_digest"}
    finally:
        sched.shutdown(wait=False)


# ── launch_review job（已发币复查，2026-10-08）──────────────────────────────


@pytest.mark.asyncio
async def test_launch_review_job_is_registered(monkeypatch):
    monkeypatch.setattr(settings, "launch_review_scheduler_enabled", True)

    sched = UnifiedScheduler(_make_fake_registry())
    sched.start()
    try:
        assert "launch_review" in [j["id"] for j in sched.get_jobs()]
    finally:
        sched.shutdown(wait=False)


@pytest.mark.asyncio
async def test_launch_review_job_absent_when_disabled(monkeypatch):
    monkeypatch.setattr(settings, "launch_review_scheduler_enabled", False)

    sched = UnifiedScheduler(_make_fake_registry())
    sched.start()
    try:
        assert "launch_review" not in [j["id"] for j in sched.get_jobs()]
    finally:
        sched.shutdown(wait=False)


@pytest.mark.asyncio
async def test_launch_review_alone_still_starts_scheduler(monkeypatch):
    """同 vitals：别的开关全关时复查仍要跑，否则会被「全关不起调度器」吞掉。"""
    monkeypatch.setattr(settings, "scheduler_enabled", False)
    monkeypatch.setattr(settings, "collection_scheduler_enabled", False)
    monkeypatch.setattr(settings, "archive_scheduler_enabled", False)
    monkeypatch.setattr(settings, "notify_enabled", False)
    monkeypatch.setattr(settings, "vitals_scheduler_enabled", False)
    monkeypatch.setattr(settings, "launch_review_scheduler_enabled", True)

    sched = UnifiedScheduler(_make_fake_registry())
    sched.start()
    try:
        assert sched.scheduler.running
        assert {j["id"] for j in sched.get_jobs()} == {"launch_review", "daily_alpha_digest"}
    finally:
        sched.shutdown(wait=False)


@pytest.mark.asyncio
async def test_run_launch_review_swallows_errors(monkeypatch):
    """复查失败只记日志，不能把调度器带崩。"""

    def boom(*_a, **_k):
        raise RuntimeError("db down")

    async def no_refresh(**_k):
        return {"status": "fresh"}

    monkeypatch.setattr("app.services.token_registry.refresh_registry", no_refresh)
    monkeypatch.setattr("app.services.launch_review.run_launch_review", boom)
    sched = UnifiedScheduler(_make_fake_registry())
    await sched._run_launch_review()


@pytest.mark.asyncio
async def test_run_launch_review_refreshes_registry_first(monkeypatch):
    """复查前先按需刷新 CoinGecko 币表，刷新与复查的先后顺序不能反。"""
    calls: list[str] = []

    async def fake_refresh(**_k):
        calls.append("refresh")
        return {"status": "refreshed", "coins": 1}

    def fake_review(*_a, **_k):
        calls.append("review")
        return {"reviewed": 0}

    monkeypatch.setattr("app.services.token_registry.refresh_registry", fake_refresh)
    monkeypatch.setattr("app.services.launch_review.run_launch_review", fake_review)
    sched = UnifiedScheduler(_make_fake_registry())
    await sched._run_launch_review()

    assert calls == ["refresh", "review"]
