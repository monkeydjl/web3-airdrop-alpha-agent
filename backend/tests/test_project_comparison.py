"""Unit tests for Project Comparison Service."""

import pytest

from app.db import get_connection, init_db
from app.services.project_comparison import compare_projects


@pytest.fixture(autouse=True)
def setup_comparison_data():
    init_db()
    conn = get_connection()
    try:
        conn.execute(
            """
            INSERT OR REPLACE INTO projects (
                id, name, sector, stage, score, label, confidence, sub_scores, reason, meta
            ) VALUES
            (
                'pk-test-01', 'HyperChain L1', 'Layer 1', 'testnet', 88, 'FARM', 0.9,
                '{"narrative": 85, "team": 90, "funding": 95, "execution": 80, "tokenomics": 85, "sybil_resistance": 80, "viability": 90, "capital_efficiency": 75}',
                '["Tier-1 VC backed", "High TVL"]',
                '{"signals": {"funding_total_usd": 120000000, "has_testnet": true}}'
            ),
            (
                'pk-test-02', 'MicroDEX Protocol', 'DeFi', 'mainnet', 76, 'WATCH', 0.8,
                '{"narrative": 75, "team": 70, "funding": 60, "execution": 85, "tokenomics": 75, "sybil_resistance": 85, "viability": 75, "capital_efficiency": 90}',
                '["Community driven", "Low gas cost"]',
                '{"signals": {"funding_total_usd": 8000000, "has_testnet": false}}'
            )
            """
        )
        conn.commit()
    finally:
        conn.close()


def test_compare_two_projects():
    res = compare_projects(["pk-test-01", "pk-test-02"])
    assert res["ok"] is True
    assert len(res["projects"]) == 2
    assert len(res["dimensions"]) == 8
    assert len(res["radar_axes"]) == 8
    assert res["verdict"]["winner_overall_id"] == "pk-test-01"
    assert "best_for_low_capital_name" in res["verdict"]
    assert len(res["verdict"]["tradeoffs"]) >= 2


def test_compare_empty_raises():
    with pytest.raises(ValueError):
        compare_projects([])


def test_compare_scorer_v12_subscores_and_missing_dimensions():
    """Scorer v1.2 真实子分键应被正确映射，未采集维度诚实标 0 而非填充默认安慰分。"""
    conn = get_connection()
    try:
        conn.execute(
            """
            INSERT OR REPLACE INTO projects (
                id, name, sector, stage, score, label, confidence, sub_scores, meta
            ) VALUES
            (
                'pk-v12-scored', 'ScorerV12Proj', 'Layer 2', 'testnet', 82, 'FARM', 0.85,
                '{"narrative_timing": 84, "team_reputation": 78, "execution": 88, "tokenomics": 72, "risk": 81, "transparency": 76, "airdrop_signal": 80, "competition": 70}',
                '{"signals": {"funding_total_usd": 60000000, "has_testnet": true}}'
            ),
            (
                'pk-v12-empty', 'UnscoredProj', 'DeFi', 'ideation', 30, 'IGNORE', 0.35,
                '{}',
                '{}'
            )
            """
        )
        conn.commit()
    finally:
        conn.close()

    res = compare_projects(["pk-v12-scored", "pk-v12-empty"])
    by_id = {p["id"]: p for p in res["projects"]}

    scored = by_id["pk-v12-scored"]
    assert scored["dimension_scores"]["narrative"] == 84.0
    assert scored["dimension_scores"]["team"] == 78.0
    assert scored["dimension_scores"]["funding"] == 85.0
    assert scored["dimension_scores"]["sybil_barrier"] == 81.0
    assert scored["dimension_scores"]["viability"] == 82.0
    assert scored["dimension_scores"]["capital_eff"] == 85.0  # (80+70)/2 + 10 testnet
    assert scored["missing_dimensions"] == []
    assert scored["scored_dimensions_count"] == 8

    empty = by_id["pk-v12-empty"]
    assert all(v == 0.0 for v in empty["dimension_scores"].values())
    assert len(empty["missing_dimensions"]) == 8
    assert empty["scored_dimensions_count"] == 0
