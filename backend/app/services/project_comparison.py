"""Project Comparison & Head-to-Head PK Engine (多项目竞品多维对比与决策矩阵).

支持 2~3 个项目的 8 维指标标准化提取、雷达图对齐计算与差异化策略裁决。
100% 确定性算法，零外部商业 API 成本。
"""

from __future__ import annotations

import json
from typing import Any

from app.db import connection_scope, dict_from_row
from app.services.project_signals import signals_of

DIMENSIONS = [
    {"key": "narrative", "name": "叙事热度", "description": "赛道风口契合度与行业讨论度"},
    {"key": "team", "name": "团队实力", "description": "团队公开度、一线 VC 背书与历史成功退出"},
    {"key": "funding", "name": "融资金额", "description": "公开融资金额与资本跑道充裕度"},
    {"key": "execution", "name": "开发执行", "description": "GitHub 提交活跃度与测试网迭代速度"},
    {"key": "tokenomics", "name": "代币预期", "description": "代币分配公平性与空投预期释放比例"},
    {"key": "sybil_barrier", "name": "防女巫度", "description": "防女巫洗劫难度，高壁垒保护真实猎人"},
    {"key": "viability", "name": "项目存活", "description": "抗跑路风险、资金库健康度与长期发展"},
    {"key": "capital_eff", "name": "资金效率", "description": "低资金低 Gas 磨损换取高积分回报"},
]


def _safe_json_loads(val: Any) -> Any:
    if isinstance(val, (dict, list)):
        return val
    if not val:
        return {}
    try:
        return json.loads(val)
    except Exception:
        return {}


def _pick_float(mapping: dict[str, Any], *keys: str) -> float | None:
    """Return first non-null numeric value from mapping for the given keys."""
    for key in keys:
        val = mapping.get(key)
        if val is not None and not isinstance(val, bool):
            try:
                return float(val)
            except (TypeError, ValueError):
                continue
    return None


def _scale_funding_score(amount_usd: float) -> float:
    """Map public funding USD to a 0–100 score deterministically without comfort defaults."""
    if amount_usd >= 100_000_000:
        return 95.0
    if amount_usd >= 50_000_000:
        return 85.0
    if amount_usd >= 20_000_000:
        return 74.0
    if amount_usd >= 5_000_000:
        return 60.0
    if amount_usd >= 1_000_000:
        return 45.0
    return 30.0


def _extract_project_dimensions(p: dict[str, Any]) -> tuple[dict[str, float], list[str]]:
    """Extract 8 comparison axes honestly from Scorer v1.2 sub_scores & signals.

    Uncollected dimensions strictly report 0.0 and appear in ``missing_dimensions``
    instead of injecting hardcoded 60–80 comfort defaults.
    """
    sub = _safe_json_loads(p.get("sub_scores"))
    meta = _safe_json_loads(p.get("meta"))
    team_json = _safe_json_loads(p.get("team_json"))
    risk_json = _safe_json_loads(p.get("risk_json"))
    signals = signals_of(meta)

    missing: list[str] = []

    # 1. 叙事热度
    narrative_val = _pick_float(sub, "narrative_timing", "narrative")
    if narrative_val is None:
        missing.append("narrative")
        narrative_val = 0.0

    # 2. 团队实力
    team_val = _pick_float(sub, "team_reputation", "team")
    if team_val is None and isinstance(team_json, dict) and team_json.get("team_score") is not None:
        try:
            team_val = float(team_json["team_score"]) * 100.0
        except (TypeError, ValueError):
            team_val = None
    if team_val is None:
        missing.append("team")
        team_val = 0.0

    # 3. 融资金额
    funding_raw = _pick_float(signals, "funding_total_usd", "total_raised_usd", "funding_usd", "funding_amount")
    funding_sub = _pick_float(sub, "funding")
    if funding_sub is not None:
        funding_val = funding_sub
        if funding_raw and funding_raw > 50_000_000:
            funding_val = min(98.0, funding_val + 15.0)
    elif funding_raw is not None and funding_raw > 0:
        funding_val = _scale_funding_score(funding_raw)
    else:
        missing.append("funding")
        funding_val = 0.0

    # 4. 开发执行
    exec_val = _pick_float(sub, "execution")
    if exec_val is None:
        missing.append("execution")
        exec_val = 0.0

    # 5. 代币预期
    token_val = _pick_float(sub, "tokenomics")
    if token_val is None:
        missing.append("tokenomics")
        token_val = 0.0

    # 6. 防女巫度
    sybil_val = _pick_float(sub, "sybil_resistance", "risk")
    if sybil_val is None and isinstance(risk_json, dict):
        diff = str(risk_json.get("sybil_difficulty") or "").strip().lower()
        sybil_val = {"high": 88.0, "medium": 68.0, "low": 42.0}.get(diff)
    if sybil_val is None:
        missing.append("sybil_barrier")
        sybil_val = 0.0

    # 7. 项目存活
    viability_val = _pick_float(sub, "viability")
    if viability_val is None:
        parts = [v for v in (_pick_float(sub, "execution"), _pick_float(sub, "transparency")) if v is not None]
        if parts:
            viability_val = sum(parts) / len(parts)
    if viability_val is None:
        missing.append("viability")
        viability_val = 0.0

    # 8. 资金效率
    cap_val = _pick_float(sub, "capital_efficiency")
    if cap_val is None:
        parts = [v for v in (_pick_float(sub, "airdrop_signal"), _pick_float(sub, "competition")) if v is not None]
        if parts:
            cap_val = sum(parts) / len(parts)
    if cap_val is None:
        missing.append("capital_eff")
        cap_val = 0.0
    elif signals.get("has_testnet"):
        cap_val = min(95.0, cap_val + 10.0)

    scores = {
        "narrative": round(max(0.0, min(100.0, narrative_val)), 1),
        "team": round(max(0.0, min(100.0, team_val)), 1),
        "funding": round(max(0.0, min(100.0, funding_val)), 1),
        "execution": round(max(0.0, min(100.0, exec_val)), 1),
        "tokenomics": round(max(0.0, min(100.0, token_val)), 1),
        "sybil_barrier": round(max(0.0, min(100.0, sybil_val)), 1),
        "viability": round(max(0.0, min(100.0, viability_val)), 1),
        "capital_eff": round(max(0.0, min(100.0, cap_val)), 1),
    }
    return scores, missing


def compare_projects(project_ids: list[str]) -> dict[str, Any]:
    """对选定的 2~3 个项目进行 8 维深度量化对比与策略裁决."""
    if not project_ids:
        raise ValueError("At least one project ID must be provided")

    clean_ids = [pid.strip() for pid in project_ids if pid.strip()][:3]

    with connection_scope() as conn:
        placeholders = ",".join("?" for _ in clean_ids)
        rows = conn.execute(
            f"""
            SELECT id, name, sector, stage, score, label, confidence,
                   sub_scores, reason, meta, narrative_json, team_json, risk_json,
                   source, url
            FROM projects
            WHERE id IN ({placeholders})
            """,  # noqa: S608 — 占位符按数量生成，取值全部绑定
            clean_ids,
        ).fetchall()
        projects = [dict_from_row(r) for r in rows]

    if not projects:
        raise ValueError(f"No projects found matching IDs: {clean_ids}")

    # 规范化各项目各维度评分 (0 - 100)，缺失维度诚实标 0 并写入 missing_dimensions
    project_scores_map: dict[str, dict[str, float]] = {}
    project_missing_map: dict[str, list[str]] = {}
    for p in projects:
        scores, missing = _extract_project_dimensions(p)
        project_scores_map[p["id"]] = scores
        project_missing_map[p["id"]] = missing

    # 计算各维度雷达轴
    radar_axes = []
    for dim in DIMENSIONS:
        k = dim["key"]
        axis_entry: dict[str, Any] = {
            "key": k,
            "name": dim["name"],
            "description": dim["description"],
            "values": {},
        }
        for p in projects:
            axis_entry["values"][p["id"]] = project_scores_map[p["id"]][k]
        radar_axes.append(axis_entry)

    # 计算胜出者与裁决 (Verdict)
    sorted_by_score = sorted(projects, key=lambda p: float(p.get("score") or 0), reverse=True)
    winner_overall = sorted_by_score[0]

    # 针对小资金 (注重 capital_eff + narrative)
    best_low_capital = max(
        projects,
        key=lambda p: project_scores_map[p["id"]]["capital_eff"] + project_scores_map[p["id"]]["narrative"],
    )

    # 针对大资金 (注重 funding + viability + team)
    best_whale_staking = max(
        projects,
        key=lambda p: project_scores_map[p["id"]]["funding"] + project_scores_map[p["id"]]["viability"],
    )

    # 生成差异化对比要点
    tradeoffs = []
    if len(projects) >= 2:
        p1, p2 = projects[0], projects[1]
        p1_scores = project_scores_map[p1["id"]]
        p2_scores = project_scores_map[p2["id"]]

        if p1_scores["funding"] > p2_scores["funding"] + 10:
            tradeoffs.append(f"【融资优势】{p1['name']} 融资更强劲，资金跑道更充裕；而 {p2['name']} 更依赖社区驱动。")
        elif p2_scores["funding"] > p1_scores["funding"] + 10:
            tradeoffs.append(f"【融资优势】{p2['name']} 获顶级机构重注，抗风险能力显著优于 {p1['name']}。")

        if p1_scores["capital_eff"] > p2_scores["capital_eff"] + 10:
            tradeoffs.append(f"【参与门槛】{p1['name']} 资金门槛更低，更适合多号轻资产刷取。")
        elif p2_scores["capital_eff"] > p1_scores["capital_eff"] + 10:
            tradeoffs.append(f"【参与门槛】{p2['name']} 支持测试网或低摩擦交互，散户投入产出比更优。")

        tradeoffs.append(
            f"【战术建议】若资金充裕首选 {best_whale_staking['name']}；若追求高杠杆散户赔率首选 {best_low_capital['name']}。"
        )

    return {
        "ok": True,
        "projects": [
            {
                "id": p["id"],
                "name": p["name"],
                "sector": p.get("sector") or "Web3",
                "stage": p.get("stage") or "mainnet",
                "score": p.get("score") or 0,
                "label": p.get("label") or "WATCH",
                "url": p.get("url") or "",
                "dimension_scores": project_scores_map[p["id"]],
                "missing_dimensions": project_missing_map[p["id"]],
                "scored_dimensions_count": len(DIMENSIONS) - len(project_missing_map[p["id"]]),
            }
            for p in projects
        ],
        "dimensions": DIMENSIONS,
        "radar_axes": radar_axes,
        "verdict": {
            "winner_overall_id": winner_overall["id"],
            "winner_overall_name": winner_overall["name"],
            "best_for_low_capital_id": best_low_capital["id"],
            "best_for_low_capital_name": best_low_capital["name"],
            "best_for_whale_staking_id": best_whale_staking["id"],
            "best_for_whale_staking_name": best_whale_staking["name"],
            "tradeoffs": tradeoffs,
        },
    }
