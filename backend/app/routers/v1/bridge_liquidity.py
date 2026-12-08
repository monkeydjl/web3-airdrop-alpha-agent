"""Cross-Chain Bridge Liquidity & Depeg Radar API Router.

GET  /api/v1/bridge-liquidity/overview
POST /api/v1/bridge-liquidity/simulate-route
"""

from typing import Any

import structlog
from fastapi import APIRouter
from pydantic import BaseModel, Field

from app.services.bridge_liquidity_radar import (
    get_bridge_liquidity_overview_live,
    simulate_bridge_route_live,
)
from app.utils.data_quality import mark_real, mark_simulated

_BRIDGE_LIQ_REAL_NOTE = (
    "脱锚资产价格比率与 Across/Stargate/Hop 协议 TVL 来自 DefiLlama 实时行情，单池可用流动性按协议实时 TVL 比例估算。"
)
_BRIDGE_LIQ_NOTE = "跨链池流动性、脱锚汇率与滑点推演为静态演示快照（离线/测试模式回退）。"

logger = structlog.get_logger(__name__)
router = APIRouter(prefix="/bridge-liquidity", tags=["bridge-liquidity"])


class BridgeRouteSimulateRequest(BaseModel):
    from_chain: str = Field(default="Ethereum", description="源链名称")
    to_chain: str = Field(default="Arbitrum", description="目标链名称")
    asset: str = Field(default="USDC", description="跨链资产币种")
    amount_usd: float = Field(default=10000.0, ge=1.0, description="跨链资金金额 (USD)")
    bridge_preference: str = Field(default="across", description="跨链桥偏好")


@router.get("/overview", summary="获取全网跨链池流动性健康与代币脱锚大盘")
async def get_liquidity_overview() -> dict[str, Any]:
    data, is_live = await get_bridge_liquidity_overview_live()
    if is_live:
        return mark_real({"ok": True, "data": data}, note=_BRIDGE_LIQ_REAL_NOTE)
    return mark_simulated({"ok": True, "data": data}, note=_BRIDGE_LIQ_NOTE)


@router.post("/simulate-route", summary="精确推演指定路径的跨链滑点与枯竭风险")
async def simulate_route(req: BridgeRouteSimulateRequest) -> dict[str, Any]:
    result, is_live = await simulate_bridge_route_live(
        from_chain=req.from_chain,
        to_chain=req.to_chain,
        asset=req.asset,
        amount_usd=req.amount_usd,
        bridge_preference=req.bridge_preference,
    )
    if is_live:
        return mark_real({"ok": True, "data": result}, note=_BRIDGE_LIQ_REAL_NOTE)
    return mark_simulated({"ok": True, "data": result}, note=_BRIDGE_LIQ_NOTE)
