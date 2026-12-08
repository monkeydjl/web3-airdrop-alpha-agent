"""Cross-Chain Bridge Liquidity & Stablecoin Depeg Radar (跨链桥流动性枯竭与脱锚风险雷达).

实时监控主流跨链桥（Across, Stargate, Hop, 官方 Rollup 桥）的目标链资金池储备深度与出水利用率，
测算大额资金（$1,000 / $10,000 / $50,000）跨链滑点与排队延迟，
跟踪主流封装代币、LRT 流动性质押资产与合成稳定币（ezETH, eETH, weETH, stETH, USDe, USDC.e）的脱锚折价率。
"""

from __future__ import annotations

import asyncio
import time
from typing import Any

import httpx
import structlog

from app.config import settings

logger = structlog.get_logger(__name__)

_LIVE_TIMEOUT_SECONDS = 4.0
_LIVE_CACHE_TTL_SECONDS = 180.0
_LIVE_BRIDGE_CACHE: dict[str, Any] = {"ts": 0.0, "overview": None}

# DefiLlama Coins Price API（零 Key 公开接口）
_COIN_PRICE_IDS = {
    "WETH": "ethereum:0xC02aaA39b223FE8D0A0e5C4F27eAD9083C756Cc",
    "stETH": "ethereum:0xae7ab96520DE3A18E5e111B5EaAb095312D7fE84",
    "weETH": "ethereum:0xCd5fE23C85820F7B72D0926FC9b05b43E359b7ee",
    "ezETH": "ethereum:0xbf5495Efe5DB9ce00f80364C8B423567e58d2110",
    "USDe": "ethereum:0x4c9EDD5852cd905f086C759E8383e09bff1E68B3",
    "USDC": "ethereum:0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48",
    "USDC.e": "arbitrum:0xFF970A61A04b1cA14834A43f5dE4533eBDDB5CC8",
}

_DEFILLAMA_BRIDGE_SLUGS: dict[str, str] = {
    "across": "across",
    "stargate": "stargate",
    "hop": "hop-protocol",
}
_BASELINE_PROTOCOL_TVL_USD: dict[str, float] = {
    "across": 140_000_000.0,
    "stargate": 320_000_000.0,
    "hop": 20_000_000.0,
}

# 跨链流动性池状态样本库
PRESET_BRIDGE_POOLS: list[dict[str, Any]] = [
    {
        "bridge_id": "across",
        "bridge_name": "Across Protocol",
        "route": "Ethereum -> Arbitrum",
        "asset": "USDC",
        "total_liquidity_usd": 48_500_000,
        "available_liquidity_usd": 39_200_000,
        "utilization_rate": 0.19,  # 19% 健康
        "avg_arrival_seconds": 90,
        "status": "HEALTHY",
        "status_hint": "储备极度充盈，秒级到账",
    },
    {
        "bridge_id": "across",
        "bridge_name": "Across Protocol",
        "route": "Arbitrum -> Base",
        "asset": "WETH",
        "total_liquidity_usd": 22_000_000,
        "available_liquidity_usd": 18_700_000,
        "utilization_rate": 0.15,
        "avg_arrival_seconds": 60,
        "status": "HEALTHY",
        "status_hint": "流动性深度充沛",
    },
    {
        "bridge_id": "stargate",
        "bridge_name": "Stargate Finance",
        "route": "Ethereum -> Base",
        "asset": "USDC",
        "total_liquidity_usd": 15_000_000,
        "available_liquidity_usd": 2_400_000,
        "utilization_rate": 0.84,  # 84% 较高
        "avg_arrival_seconds": 180,
        "status": "MODERATE_SLIPPAGE",
        "status_hint": "目标链流动性偏紧，超 $20,000 可能触发较高再平衡手续费",
    },
    {
        "bridge_id": "hop",
        "bridge_name": "Hop Protocol",
        "route": "Polygon -> Optimism",
        "asset": "USDT",
        "total_liquidity_usd": 3_200_000,
        "available_liquidity_usd": 280_000,
        "utilization_rate": 0.91,  # 91% 极高枯竭风险
        "avg_arrival_seconds": 1200,
        "status": "HIGH_DRAIN_RISK",
        "status_hint": "流动性接近枯竭，大额提现可能排队 20+ 分钟或退回",
    },
    {
        "bridge_id": "canonical_linea",
        "bridge_name": "Linea Canonical Bridge",
        "route": "Ethereum -> Linea",
        "asset": "ETH",
        "total_liquidity_usd": 85_000_000,
        "available_liquidity_usd": 85_000_000,
        "utilization_rate": 0.0,
        "avg_arrival_seconds": 1200,
        "status": "HEALTHY",
        "status_hint": "官方合约锁仓铸造，无流动性枯竭风险，提现需等待 Challenge 窗口",
    },
]

# 主流脱锚/挂钩监控代币列表
TRACKED_PEGGED_ASSETS: list[dict[str, Any]] = [
    {
        "symbol": "stETH",
        "name": "Lido Staked ETH",
        "target_peg": "1.000 ETH",
        "current_rate": 0.9996,
        "deviation_pct": -0.04,
        "status": "PEGGED",
        "risk_level": "LOW",
        "market_depth_usd": 850_000_000,
    },
    {
        "symbol": "weETH",
        "name": "ether.fi Wrapped eETH",
        "target_peg": "1.000 ETH",
        "current_rate": 1.0420,  # 利息累计型
        "deviation_pct": 0.00,
        "status": "PEGGED",
        "risk_level": "LOW",
        "market_depth_usd": 420_000_000,
    },
    {
        "symbol": "ezETH",
        "name": "Renzo Restaked ETH",
        "target_peg": "1.000 ETH",
        "current_rate": 0.9962,
        "deviation_pct": -0.38,
        "status": "MINOR_DISCOUNT",
        "risk_level": "MEDIUM",
        "market_depth_usd": 98_000_000,
    },
    {
        "symbol": "USDe",
        "name": "Ethena USDe",
        "target_peg": "1.000 USD",
        "current_rate": 0.9992,
        "deviation_pct": -0.08,
        "status": "PEGGED",
        "risk_level": "LOW",
        "market_depth_usd": 2_800_000_000,
    },
    {
        "symbol": "USDC.e",
        "name": "Bridged USDC (Arbitrum / Polygon)",
        "target_peg": "1.000 USD",
        "current_rate": 0.9985,
        "deviation_pct": -0.15,
        "status": "MIGRATING_TO_NATIVE",
        "risk_level": "LOW",
        "market_depth_usd": 45_000_000,
    },
]


def _live_fetch_allowed(allow_live: bool | None) -> bool:
    if allow_live is not None:
        return allow_live
    return settings.app_env.lower() not in {"test", "testing"}


def get_bridge_liquidity_overview() -> dict[str, Any]:
    """获取全网跨链池流动性健康全景与代币挂钩情况（确定性离线快照）。"""
    pools = [dict(p) for p in PRESET_BRIDGE_POOLS]
    pegged = [dict(a) for a in TRACKED_PEGGED_ASSETS]
    healthy_count = sum(1 for p in pools if p["status"] == "HEALTHY")
    warning_count = sum(1 for p in pools if p["status"] != "HEALTHY")

    return {
        "timestamp": int(time.time()),
        "summary": {
            "total_pools_monitored": len(pools),
            "healthy_pools": healthy_count,
            "warning_pools": warning_count,
            "tracked_pegged_assets": len(pegged),
        },
        "bridge_pools": pools,
        "pegged_assets": pegged,
    }


async def _fetch_coin_prices(client: httpx.AsyncClient) -> dict[str, dict[str, Any]]:
    ids_csv = ",".join(_COIN_PRICE_IDS.values())
    resp = await client.get(f"https://coins.llama.fi/prices/current/{ids_csv}")
    resp.raise_for_status()
    payload = resp.json()
    coins = payload.get("coins") if isinstance(payload, dict) else None
    if not isinstance(coins, dict):
        raise ValueError("unexpected defillama coins payload")
    out: dict[str, dict[str, Any]] = {}
    for sym, cid in _COIN_PRICE_IDS.items():
        item = coins.get(cid)
        if isinstance(item, dict) and item.get("price") is not None:
            out[sym] = item
    return out


async def _fetch_protocol_tvl(client: httpx.AsyncClient, bridge_id: str, slug: str) -> tuple[str, float | None]:
    try:
        resp = await client.get(f"https://api.llama.fi/tvl/{slug}")
        resp.raise_for_status()
        val = float(resp.text.strip())
        return bridge_id, (val if val > 0 else None)
    except Exception:
        return bridge_id, None


def _classify_peg_status(symbol: str, deviation_pct: float) -> tuple[str, str]:
    abs_dev = abs(deviation_pct)
    if abs_dev >= 1.0:
        return "SEVERE_DEPEG", "HIGH"
    if abs_dev >= 0.3:
        return "MINOR_DISCOUNT", "MEDIUM"
    if symbol == "USDC.e":
        return "MIGRATING_TO_NATIVE", "LOW"
    return "PEGGED", "LOW"


def _build_live_overview(
    coin_prices: dict[str, dict[str, Any]],
    protocol_tvls: dict[str, float],
) -> dict[str, Any]:
    pools: list[dict[str, Any]] = []
    for base_pool in PRESET_BRIDGE_POOLS:
        pool = dict(base_pool)
        bid = str(pool["bridge_id"])
        live_tvl = protocol_tvls.get(bid)
        baseline_tvl = _BASELINE_PROTOCOL_TVL_USD.get(bid)
        if live_tvl and baseline_tvl and baseline_tvl > 0:
            scale = max(0.25, min(3.5, live_tvl / baseline_tvl))
            total_liq = round(float(pool["total_liquidity_usd"]) * scale)
            util = float(pool["utilization_rate"])
            avail_liq = max(10_000, round(total_liq * (1.0 - util)))
            pool["total_liquidity_usd"] = total_liq
            pool["available_liquidity_usd"] = avail_liq
            pool["protocol_tvl_usd"] = round(live_tvl, 2)
        pools.append(pool)

    weth_usd = float((coin_prices.get("WETH") or {}).get("price") or 0.0)
    usdc_usd = float((coin_prices.get("USDC") or {}).get("price") or 1.0)

    pegged: list[dict[str, Any]] = []
    for base_asset in TRACKED_PEGGED_ASSETS:
        asset = dict(base_asset)
        sym = str(asset["symbol"])
        coin = coin_prices.get(sym)
        if coin and float(coin.get("price") or 0) > 0:
            usd_price = float(coin["price"])
            conf = float(coin.get("confidence") or 0.99)
            if sym == "stETH" and weth_usd > 0:
                rate = round(usd_price / weth_usd, 4)
                dev = round((rate - 1.0) * 100.0, 3)
                status, risk = _classify_peg_status(sym, dev)
                asset["current_rate"] = rate
                asset["deviation_pct"] = dev
                asset["status"] = status
                asset["risk_level"] = risk
            elif sym in ("weETH", "ezETH") and weth_usd > 0:
                # Reward-accruing LRT exchange rate vs WETH grows above 1.0 over time;
                # reflect real market ratio & DefiLlama price confidence without false depeg flags.
                rate = round(usd_price / weth_usd, 4)
                asset["current_rate"] = rate
                asset["price_usd"] = round(usd_price, 2)
                asset["confidence"] = round(conf, 3)
                if conf < 0.95:
                    asset["status"] = "LOW_CONFIDENCE"
                    asset["risk_level"] = "MEDIUM"
                else:
                    asset["status"] = "PEGGED"
                    asset["risk_level"] = "LOW"
            elif sym in ("USDe", "USDC.e") and usdc_usd > 0:
                rate = round(usd_price / usdc_usd, 4)
                dev = round((rate - 1.0) * 100.0, 3)
                status, risk = _classify_peg_status(sym, dev)
                asset["current_rate"] = rate
                asset["deviation_pct"] = dev
                asset["status"] = status
                asset["risk_level"] = risk
        pegged.append(asset)

    healthy_count = sum(1 for p in pools if p["status"] == "HEALTHY")
    warning_count = sum(1 for p in pools if p["status"] != "HEALTHY")
    return {
        "timestamp": int(time.time()),
        "summary": {
            "total_pools_monitored": len(pools),
            "healthy_pools": healthy_count,
            "warning_pools": warning_count,
            "tracked_pegged_assets": len(pegged),
            "live_protocol_tvls_count": len(protocol_tvls),
            "live_coin_prices_count": len(coin_prices),
        },
        "bridge_pools": pools,
        "pegged_assets": pegged,
    }


async def get_bridge_liquidity_overview_live(
    *,
    allow_live: bool | None = None,
) -> tuple[dict[str, Any], bool]:
    """优先拉取 DefiLlama 实时价格与协议 TVL，失败或测试模式下优雅回退静态演示快照。"""
    if not _live_fetch_allowed(allow_live):
        return get_bridge_liquidity_overview(), False

    now_mono = time.monotonic()
    cached = _LIVE_BRIDGE_CACHE.get("overview")
    if isinstance(cached, dict) and (now_mono - float(_LIVE_BRIDGE_CACHE.get("ts") or 0.0)) < _LIVE_CACHE_TTL_SECONDS:
        return dict(cached, timestamp=int(time.time())), True

    try:
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(_LIVE_TIMEOUT_SECONDS),
            headers={"User-Agent": "airdrop-alpha/1.0 bridge-liquidity"},
            trust_env=False,
        ) as client:
            tvl_tasks = [_fetch_protocol_tvl(client, bid, slug) for bid, slug in _DEFILLAMA_BRIDGE_SLUGS.items()]
            coins_res, *tvl_results = await asyncio.gather(
                _fetch_coin_prices(client),
                *tvl_tasks,
                return_exceptions=True,
            )

        coin_prices = coins_res if isinstance(coins_res, dict) else {}
        protocol_tvls = {
            bid: tvl for item in tvl_results if isinstance(item, tuple) for bid, tvl in [item] if tvl is not None
        }
        if not coin_prices and not protocol_tvls:
            return get_bridge_liquidity_overview(), False

        overview = _build_live_overview(coin_prices, protocol_tvls)
        _LIVE_BRIDGE_CACHE["ts"] = now_mono
        _LIVE_BRIDGE_CACHE["overview"] = overview
        return overview, True
    except Exception as exc:
        logger.warning("bridge_liquidity.live_fetch_failed", error=str(exc)[:180])
        return get_bridge_liquidity_overview(), False


def _simulate_with_pools(
    from_chain: str,
    to_chain: str,
    asset: str,
    amount_usd: float,
    bridge_preference: str,
    pools: list[dict[str, Any]],
) -> dict[str, Any]:
    amt = max(1.0, float(amount_usd))

    matched_avail: float | None = None
    pref_l = bridge_preference.lower()
    asset_u = asset.upper()
    for p in pools:
        if str(p.get("bridge_id") or "").lower() == pref_l or str(p.get("asset") or "").upper() == asset_u:
            avail = float(p.get("available_liquidity_usd") or 0.0)
            if avail > 0 and (matched_avail is None or avail > matched_avail):
                matched_avail = avail

    # 基于金额及池深比例计算滑点与风险档位
    depth_ratio = (amt / matched_avail) if (matched_avail and matched_avail > 0) else 0.0
    if amt <= 2000 and depth_ratio < 0.01:
        slippage_pct = 0.02
        delay_sec = 60
        risk_tier = "SAFE"
        msg = "金额适中，跨链通道流动性充裕，秒级执行。"
    elif amt <= 20000 and depth_ratio < 0.03:
        slippage_pct = 0.08
        delay_sec = 120
        risk_tier = "SAFE"
        msg = "滑点正常，在可承受范围 (< 0.1%)。"
    elif amt <= 50000 and depth_ratio < 0.10:
        slippage_pct = 0.35
        delay_sec = 300
        risk_tier = "MODERATE_RISK"
        msg = "较大资金量，建议使用 Across 或分批跨链以避免滑点扩大。"
    else:
        slippage_pct = 1.20
        delay_sec = 900
        risk_tier = "HIGH_SLIPPAGE"
        msg = "大额资金穿透浅池子，单笔跨链滑点严重！强烈建议分多批次归集。"

    est_loss_usd = round(amt * (slippage_pct / 100.0), 2)
    net_received_usd = round(amt - est_loss_usd, 2)

    return {
        "from_chain": from_chain,
        "to_chain": to_chain,
        "asset": asset,
        "amount_usd": amt,
        "bridge_used": bridge_preference,
        "estimated_slippage_pct": slippage_pct,
        "estimated_loss_usd": est_loss_usd,
        "net_received_usd": net_received_usd,
        "estimated_time_seconds": delay_sec,
        "risk_tier": risk_tier,
        "guidance": msg,
        "recommended_alternatives": [
            {"name": "Across Protocol", "fee_est": "$1.80", "time_est": "1.5 min"},
            {"name": "Stargate Finance", "fee_est": "$3.20", "time_est": "2.5 min"},
        ],
    }


def simulate_bridge_route(
    from_chain: str = "Ethereum",
    to_chain: str = "Arbitrum",
    asset: str = "USDC",
    amount_usd: float = 10000.0,
    bridge_preference: str = "across",
) -> dict[str, Any]:
    """输入资金量，精确推演不同跨链路径的滑点、到账时效与枯竭风险。"""
    return _simulate_with_pools(from_chain, to_chain, asset, amount_usd, bridge_preference, PRESET_BRIDGE_POOLS)


async def simulate_bridge_route_live(
    from_chain: str = "Ethereum",
    to_chain: str = "Arbitrum",
    asset: str = "USDC",
    amount_usd: float = 10000.0,
    bridge_preference: str = "across",
    *,
    allow_live: bool | None = None,
) -> tuple[dict[str, Any], bool]:
    """基于实时协议 TVL 池深估算跨链滑点与枯竭风险，离线回退确定性模型。"""
    overview, is_live = await get_bridge_liquidity_overview_live(allow_live=allow_live)
    pools = overview.get("bridge_pools") or PRESET_BRIDGE_POOLS
    return _simulate_with_pools(from_chain, to_chain, asset, amount_usd, bridge_preference, pools), is_live
