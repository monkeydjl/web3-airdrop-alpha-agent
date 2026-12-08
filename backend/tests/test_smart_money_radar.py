"""Tests for Smart Money Radar — 诚实口径契约.

2026-09-23 审计后，此服务不再编造巨鲸动态与社交增速：
- smart_money_activities 恒为空（无真实链上数据源时如实为 0 条）
- tracked_whales 是公开可验证的静态白名单
- social_velocity_spikes 排序基于真实项目评分，增速字段不编造
"""

import pytest

from app.services.smart_money_radar import get_smart_money_and_social_feed


@pytest.fixture(autouse=True)
def _ensure_db_schema():
    from app.db import init_db

    init_db()


def test_feed_returns_empty_activities_honestly():
    """无真实数据源时，巨鲸动态必须为空——禁止编造动态冒充实时情报."""
    feed = get_smart_money_and_social_feed()
    assert feed["ok"] is True
    assert feed["smart_money_activities"] == []


def test_feed_tracked_whales_are_public_whitelist():
    """监控目标是公开人物地址白名单（静态知识），不含编造的动态描述."""
    feed = get_smart_money_and_social_feed()
    whales = feed["tracked_whales"]
    assert isinstance(whales, list)
    for w in whales:
        assert w["address"].startswith("0x")
        assert w["tier"] == "public_figure"
        # 白名单条目不得包含"最近做了什么"类的编造动态
        assert "action" not in w
        assert "time_ago" not in w


def test_feed_social_spikes_use_real_score_not_fabricated_growth():
    """热度榜基于真实项目评分；增速字段为 None 而非编造的百分比."""
    feed = get_smart_money_and_social_feed()
    spikes = feed["social_velocity_spikes"]
    assert isinstance(spikes, list)
    scores = [s["score"] for s in spikes if s["score"] is not None]
    # 真实评分必须非升序排列（按 score DESC 查询）
    assert scores == sorted(scores, reverse=True)
    for s in spikes:
        assert s["social_velocity_growth_pct"] is None
        assert s["velocity_rank_basis"] == "project_score"


def test_feed_computes_real_signal_velocity_when_baseline_exists():
    """当 project_signals 存在前 6 日基线与近 24h 信号时，计算真实增速且不虚构巨鲸动态。"""
    from datetime import UTC, datetime, timedelta

    from app.db import connection_scope
    from app.routers.v1.smart_money import get_feed

    now = datetime.now(UTC)
    prev_ts = (now - timedelta(days=3)).strftime("%Y-%m-%d %H:%M:%S")
    recent_ts = (now - timedelta(hours=2)).strftime("%Y-%m-%d %H:%M:%S")
    pid = "sm-velocity-real-01"

    with connection_scope() as conn:
        conn.execute(
            """
            INSERT OR REPLACE INTO projects (id, name, sector, stage, score, label, source)
            VALUES (?, 'VelocityProj', 'DeFi', 'testnet', 99, 'FARM', 'defillama')
            """,
            (pid,),
        )
        # 6 signals in previous 6 days -> daily avg = 1.0; 3 signals in last 24h -> +200.0%
        for i in range(6):
            conn.execute(
                """
                INSERT OR REPLACE INTO project_signals (
                    signal_id, project_id, signal_type, signal_source, signal_data, captured_at
                ) VALUES (?, ?, 'social', 'github', '{}', ?)
                """,
                (f"sig-prev-{i}", pid, prev_ts),
            )
        for i in range(3):
            conn.execute(
                """
                INSERT OR REPLACE INTO project_signals (
                    signal_id, project_id, signal_type, signal_source, signal_data, captured_at
                ) VALUES (?, ?, 'social', 'github', '{}', ?)
                """,
                (f"sig-rec-{i}", pid, recent_ts),
            )
        conn.commit()

    try:
        feed = get_feed()
        assert feed["smart_money_activities"] == []
        assert feed["has_real_velocity"] is True
        assert feed["data_quality"]["quality"] == "real"
        item = next(s for s in feed["social_velocity_spikes"] if s["project_id"] == pid)
        assert item["social_velocity_growth_pct"] == 200.0
        assert item["velocity_rank_basis"] == "project_signals_24h_vs_6d"
    finally:
        with connection_scope() as conn:
            conn.execute("DELETE FROM project_signals WHERE project_id = ?", (pid,))
            conn.execute("DELETE FROM projects WHERE id = ?", (pid,))
            conn.commit()
