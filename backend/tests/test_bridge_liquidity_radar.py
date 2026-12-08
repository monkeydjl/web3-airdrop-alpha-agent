"""Tests for Bridge Liquidity & Peg Radar."""

import pytest

from app.services.bridge_liquidity_radar import get_bridge_liquidity_overview, simulate_bridge_route


def test_bridge_liquidity_overview() -> None:
    overview = get_bridge_liquidity_overview()
    assert "summary" in overview
    assert overview["summary"]["total_pools_monitored"] >= 4
    assert len(overview["bridge_pools"]) >= 4
    assert len(overview["pegged_assets"]) >= 4

    # Verify LRT / stablecoin tracking
    symbols = [a["symbol"] for a in overview["pegged_assets"]]
    assert "stETH" in symbols
    assert "ezETH" in symbols
    assert "USDe" in symbols


def test_simulate_bridge_route_small_amount() -> None:
    res = simulate_bridge_route(
        from_chain="Ethereum",
        to_chain="Arbitrum",
        asset="USDC",
        amount_usd=1500.0,
    )
    assert res["risk_tier"] == "SAFE"
    assert res["estimated_slippage_pct"] < 0.1
    assert res["net_received_usd"] > 1495.0


def test_simulate_bridge_route_large_amount() -> None:
    res = simulate_bridge_route(
        from_chain="Ethereum",
        to_chain="Arbitrum",
        asset="USDC",
        amount_usd=100000.0,
    )
    assert res["risk_tier"] == "HIGH_SLIPPAGE"
    assert res["estimated_slippage_pct"] >= 1.0
    assert "建议分多批次" in res["guidance"]


@pytest.mark.asyncio
async def test_bridge_liquidity_overview_live_parses_defillama(monkeypatch) -> None:
    import app.services.bridge_liquidity_radar as mod

    mod._LIVE_BRIDGE_CACHE["ts"] = 0.0
    mod._LIVE_BRIDGE_CACHE["overview"] = None

    class _FakeResp:
        def __init__(self, *, json_data=None, text_data=""):
            self._json = json_data
            self.text = text_data

        def raise_for_status(self) -> None:
            return None

        def json(self):
            return self._json

    class _FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def get(self, url: str):
            if "coins.llama.fi" in url:
                return _FakeResp(
                    json_data={
                        "coins": {
                            mod._COIN_PRICE_IDS["WETH"]: {"price": 3000.0, "confidence": 0.99},
                            mod._COIN_PRICE_IDS["stETH"]: {"price": 2997.0, "confidence": 0.99},
                            mod._COIN_PRICE_IDS["weETH"]: {"price": 3180.0, "confidence": 0.99},
                            mod._COIN_PRICE_IDS["ezETH"]: {"price": 3120.0, "confidence": 0.99},
                            mod._COIN_PRICE_IDS["USDe"]: {"price": 0.9995, "confidence": 0.99},
                            mod._COIN_PRICE_IDS["USDC"]: {"price": 1.0, "confidence": 0.99},
                            mod._COIN_PRICE_IDS["USDC.e"]: {"price": 0.999, "confidence": 0.99},
                        }
                    }
                )
            if url.endswith("/across"):
                return _FakeResp(text_data="280000000")
            if url.endswith("/stargate"):
                return _FakeResp(text_data="320000000")
            return _FakeResp(text_data="10000000")

    monkeypatch.setattr(mod.httpx, "AsyncClient", _FakeClient)

    overview, is_live = await mod.get_bridge_liquidity_overview_live(allow_live=True)
    assert is_live is True
    assert overview["summary"]["live_protocol_tvls_count"] == 3
    assert overview["summary"]["live_coin_prices_count"] == 7
    steth = next(a for a in overview["pegged_assets"] if a["symbol"] == "stETH")
    assert steth["current_rate"] == 0.999
    assert steth["deviation_pct"] == -0.1
    # Reward-accruing LRT shows live exchange rate > 1.0 without false depeg alarm
    weeth = next(a for a in overview["pegged_assets"] if a["symbol"] == "weETH")
    assert weeth["current_rate"] == 1.06
    assert weeth["status"] == "PEGGED"


@pytest.mark.asyncio
async def test_bridge_liquidity_overview_live_falls_back_on_error(monkeypatch) -> None:
    import app.services.bridge_liquidity_radar as mod

    mod._LIVE_BRIDGE_CACHE["ts"] = 0.0
    mod._LIVE_BRIDGE_CACHE["overview"] = None

    class _BrokenClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def get(self, url: str):
            raise RuntimeError("network down")

    monkeypatch.setattr(mod.httpx, "AsyncClient", _BrokenClient)
    overview, is_live = await mod.get_bridge_liquidity_overview_live(allow_live=True)
    assert is_live is False
    assert overview["summary"]["total_pools_monitored"] == len(mod.PRESET_BRIDGE_POOLS)
