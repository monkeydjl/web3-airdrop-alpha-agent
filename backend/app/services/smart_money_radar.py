"""Smart Money Radar & Social Heat Service (聪明钱监控目标与社交热度榜).

诚实口径（2026-09-23 审计，docs/EXPANSION_AUDIT_REPORT.md）：

此服务历史上返回**编造的巨鲸动态**（「Vitalik 向 Farcaster 签名信令 12 小时前」
「Paradigm 存入 500 stETH」等）与硬编码的社交增速数组，全部以实时口吻呈现。
巨鲸链上监控需要真实的链上数据供给（索引器/Alchemy 事件流等），在没有数据源
之前，如实表现为 0 条动态，而不是编故事：

- ``smart_money_activities``：**恒为空列表**——占位形态保留，待接入真实
  数据源后填充。
- ``tracked_whales``：公开、可验证的知名地址白名单（Vitalik 等公开人物地址
  是链上事实），性质是静态知识清单，不是动态情报。
- ``social_velocity_spikes``：返回数据库中的真实高分项目，但**不再编造增速
  百分比**——排序与「热度榜」位置直接采用项目综合评分（真实数据），缺失的
  社交增速字段如实为 ``None`` 并在 ``note`` 中说明。
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import structlog

from app.db import connection_scope, dict_from_row

logger = structlog.get_logger(__name__)

# 公开可验证的知名地址白名单（静态知识，非动态情报）。
# 仅收录地址本身是公开事实的对象；任何「该地址最近做了什么」的描述
# 在接入真实链上数据源之前一律不出。
TRACKED_WHALE_PROFILES: list[dict[str, Any]] = [
    {
        "address": "0xd8dA6BF26964aF9D7eEd9e03E53415D37aA96045",
        "label": "Vitalik Buterin (以太坊创始人)",
        "tier": "public_figure",
    },
]


def _query_signal_velocity(conn: Any) -> dict[str, float]:
    """基于 project_signals 统计各项目近 24h 相对前 6 日日均信号的真实环比增速（%）。"""
    now = datetime.now(UTC)
    cutoff_24h = (now - timedelta(days=1)).strftime("%Y-%m-%d %H:%M:%S")
    cutoff_7d = (now - timedelta(days=7)).strftime("%Y-%m-%d %H:%M:%S")

    rows = conn.execute(
        """
        SELECT
            project_id,
            SUM(CASE WHEN captured_at >= ? THEN 1 ELSE 0 END) AS cnt_24h,
            SUM(CASE WHEN captured_at >= ? AND captured_at < ? THEN 1 ELSE 0 END) AS cnt_prev_6d
        FROM project_signals
        WHERE captured_at >= ? AND project_id IS NOT NULL
        GROUP BY project_id
        """,
        (cutoff_24h, cutoff_7d, cutoff_24h, cutoff_7d),
    ).fetchall()

    growth_by_pid: dict[str, float] = {}
    for row in rows:
        item = dict_from_row(row)
        pid = str(item.get("project_id") or "").strip()
        cnt_prev_6d = int(item.get("cnt_prev_6d") or 0)
        cnt_24h = int(item.get("cnt_24h") or 0)
        if pid and cnt_prev_6d > 0:
            daily_avg_6d = cnt_prev_6d / 6.0
            growth_pct = round(((cnt_24h - daily_avg_6d) / daily_avg_6d) * 100.0, 1)
            growth_by_pid[pid] = growth_pct
    return growth_by_pid


def get_smart_money_and_social_feed() -> dict[str, Any]:
    """返回聪明钱监控目标清单与基于真实信号增速/综合评分的项目热度榜.

    - 巨鲸动态恒为空列表（不暴露管理员私有 watched_wallets，也不编造链上动作）。
    - 当库内 project_signals 存在前 6 日基线样本时，计算真实 24h/6d 信号环比增速；
      否则严格保持 ``social_velocity_growth_pct=None``，退回 ``score DESC`` 排序。
    """
    # 1. 巨鲸动态：无真实公开链上事件流数据源，如实为空
    activities: list[dict[str, Any]] = []

    # 2. 热度榜：真实高分项目 + 真实 project_signals 增速（有基线才算，无基线不编造）
    with connection_scope() as conn:
        rows = conn.execute(
            """
            SELECT id, name, sector, score, label, stage, narrative_json
            FROM projects
            WHERE (source != 'historical_backfill' OR source IS NULL) AND hidden_reason IS NULL
            ORDER BY score DESC LIMIT 8
            """
        ).fetchall()
        projects = [dict_from_row(r) for r in rows]
        velocity_map = _query_signal_velocity(conn)

    has_real_velocity = any(p["id"] in velocity_map for p in projects)

    social_spikes = []
    for p in projects:
        growth_pct = velocity_map.get(p["id"])
        social_spikes.append(
            {
                "project_id": p["id"],
                "project_name": p["name"],
                "sector": p.get("sector") or "Web3",
                "score": p.get("score"),
                "label": p.get("label"),
                "social_velocity_growth_pct": growth_pct,
                "velocity_rank_basis": "project_signals_24h_vs_6d" if growth_pct is not None else "project_score",
                "primary_narrative": None,
            }
        )

    if has_real_velocity:
        social_spikes.sort(
            key=lambda s: (
                1 if s["social_velocity_growth_pct"] is not None else 0,
                float(s["social_velocity_growth_pct"] or 0.0),
                float(s.get("score") or 0.0),
            ),
            reverse=True,
        )

    return {
        "ok": True,
        "smart_money_activities": activities,
        "tracked_whales": TRACKED_WHALE_PROFILES,
        "social_velocity_spikes": social_spikes,
        "tracked_whales_count": len(TRACKED_WHALE_PROFILES),
        "has_real_velocity": has_real_velocity,
    }
