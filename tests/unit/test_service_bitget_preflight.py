from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
from uuid import uuid4

import pytest

from fatty_trader.domain.enums import MarginMode
from fatty_trader.exchanges.bitget.async_venue import (
    BitgetActivePositionSnapshot,
    BitgetPreflightSnapshot,
)
from fatty_trader.exchanges.bitget.read_model import BitgetAccountState
from fatty_trader.execution.bitget_dispatch_repository import BitgetDispatch
from fatty_trader.risk.sizing import MMTier, SymbolMetadata
from fatty_trader.service import _bitget_dispatch_preflight


class Venue:
    def __init__(self, available: str) -> None:
        self.snapshot = BitgetPreflightSnapshot(
            account=BitgetAccountState(
                available=Decimal(available),
                total_balance=Decimal(available),
                equity=Decimal(available),
                margin_coin="USDT",
                observed_at=datetime.now(UTC),
                margin_mode="isolated",
                position_mode="one_way_mode",
                long_leverage=Decimal("20"),
                short_leverage=Decimal("20"),
            ),
            position=None,
            metadata=SymbolMetadata(
                symbol="PENDLEUSDT",
                price_precision=4,
                price_tick=Decimal("0.0001"),
                size_step=Decimal("1"),
                min_order_qty=Decimal("1"),
                max_leverage=50,
            ),
            current_price=Decimal("2.32"),
        )

    async def preflight(self, symbol: str, *, read_only: bool = False) -> BitgetPreflightSnapshot:
        assert symbol == "PENDLEUSDT"
        return self.snapshot

    async def active_position_snapshot(self) -> BitgetActivePositionSnapshot:
        return BitgetActivePositionSnapshot((), datetime.now(UTC))


@pytest.mark.asyncio
async def test_stop_only_preflight_preview_does_not_invent_a_take_profit() -> None:
    venue = Venue("100")
    venue.snapshot = replace(
        venue.snapshot,
        metadata=venue.snapshot.metadata.model_copy(
            update={"mm_tiers": (MMTier(mmr=Decimal("0.005"), upper_bound_notional=None),)}
        ),
    )
    dispatch = BitgetDispatch(
        uuid4(),
        "QUEUED",
        "worker",
        1,
        "PENDLEUSDT",
        "LONG",
        Decimal("2.32"),
        Decimal("2.25"),
        (),
        source_received_at=datetime.now(UTC),
        source_text="$PENDLE longing here at daily support\nSL: 2.25",
    )
    preview = await _bitget_dispatch_preflight(
        venue, {"BITGET_MAX_MARGIN_PER_TRADE_USDT": "1.1"}, preview_only=True
    )(dispatch)

    assert Decimal(preview["stop_loss"]) == Decimal("2.25")
    assert preview["take_profit"] is None
    assert dispatch.take_profits == ()


@pytest.mark.asyncio
async def test_zero_live_balance_is_rejected_before_pydantic_risk_config() -> None:
    preflight = _bitget_dispatch_preflight(
        Venue("0"),
        {
            "BITGET_MIN_LEVERAGE": "20",
            "BITGET_MAX_LEVERAGE": "20",
            "BITGET_MAX_MARGIN_PER_TRADE_USDT": "1.1",
        },
    )

    with pytest.raises(ValueError, match="available USDT margin is zero"):
        await preflight("PENDLEUSDT")


@pytest.mark.asyncio
async def test_positive_live_balance_is_capped_to_the_pinned_margin_cap() -> None:
    preflight = _bitget_dispatch_preflight(
        Venue("100"), {"BITGET_MAX_MARGIN_PER_TRADE_USDT": "1.1"}
    )

    spec, risk = await preflight("PENDLEUSDT")

    # 100 USDT available * 20% = 20 USDT, but the hard cap is 1.1 USDT.
    assert spec.symbol == "PENDLEUSDT"
    assert risk.base_margin_usdt == Decimal("1.1")
    assert risk.max_auto_margin_usdt == Decimal("1.1")
    assert risk.max_position_notional_usdt == Decimal("22.0")
    assert risk.margin_mode is MarginMode.ISOLATED


@pytest.mark.asyncio
async def test_unset_leverage_env_defaults_to_20x_not_the_old_50x() -> None:
    """An unset leverage environment must cap the spec at 20x, never 50x.

    The venue below advertises ``max_leverage=50``, so a regression to the old
    50 default would show up as 50 here instead of 20.
    """
    preflight = _bitget_dispatch_preflight(
        Venue("1000"), {"BITGET_MAX_MARGIN_PER_TRADE_USDT": "1.1"}
    )

    spec, risk = await preflight("PENDLEUSDT")

    assert spec.max_leverage == 20
    assert risk.default_leverage == 20
    assert risk.max_leverage == 20


@pytest.mark.asyncio
async def test_env_margin_cap_and_fixed_leverage_reach_venue_risk_config() -> None:
    preflight = _bitget_dispatch_preflight(
        Venue("1000"),
        {
            "BITGET_MIN_LEVERAGE": "20",
            "BITGET_MAX_LEVERAGE": "20",
            "BITGET_MAX_MARGIN_PER_TRADE_USDT": "1.1",
            "BITGET_ALLOCATION_PCT": "0.20",
        },
    )

    spec, risk = await preflight("PENDLEUSDT")

    assert risk.default_leverage == 20
    assert risk.max_leverage == 20
    assert risk.base_margin_usdt == Decimal("1.1")
    assert risk.max_auto_margin_usdt == Decimal("1.1")
    assert risk.max_position_notional_usdt == Decimal("22.0")
    assert spec.max_leverage == 20


@pytest.mark.asyncio
async def test_env_margin_cap_never_exceeds_cap_at_large_balance() -> None:
    preflight = _bitget_dispatch_preflight(
        Venue("100000"),
        {
            "BITGET_MIN_LEVERAGE": "20",
            "BITGET_MAX_LEVERAGE": "20",
            "BITGET_MAX_MARGIN_PER_TRADE_USDT": "1.1",
        },
    )

    _spec, risk = await preflight("PENDLEUSDT")

    assert risk.base_margin_usdt == Decimal("1.1")
    assert risk.max_auto_margin_usdt == Decimal("1.1")


@pytest.mark.asyncio
async def test_invalid_margin_cap_is_rejected_fail_closed() -> None:
    with pytest.raises(ValueError, match="BITGET_MAX_MARGIN_PER_TRADE_USDT"):
        _bitget_dispatch_preflight(
            Venue("100"),
            {
                "BITGET_MIN_LEVERAGE": "20",
                "BITGET_MAX_LEVERAGE": "20",
                "BITGET_MAX_MARGIN_PER_TRADE_USDT": "0",
            },
        )


@pytest.mark.asyncio
async def test_negative_margin_cap_is_rejected_fail_closed() -> None:
    with pytest.raises(ValueError, match="BITGET_MAX_MARGIN_PER_TRADE_USDT"):
        _bitget_dispatch_preflight(
            Venue("100"),
            {
                "BITGET_MIN_LEVERAGE": "20",
                "BITGET_MAX_LEVERAGE": "20",
                "BITGET_MAX_MARGIN_PER_TRADE_USDT": "-1",
            },
        )


@pytest.mark.asyncio
async def test_leverage_above_twenty_is_rejected_fail_closed() -> None:
    with pytest.raises(ValueError, match="fixed at 20x"):
        _bitget_dispatch_preflight(
            Venue("100"),
            {
                "BITGET_MIN_LEVERAGE": "20",
                "BITGET_MAX_LEVERAGE": "50",
                "BITGET_MAX_MARGIN_PER_TRADE_USDT": "1.1",
            },
        )


@pytest.mark.asyncio
async def test_missing_margin_cap_is_rejected_fail_closed() -> None:
    with pytest.raises(ValueError, match="BITGET_MAX_MARGIN_PER_TRADE_USDT is required"):
        _bitget_dispatch_preflight(
            Venue("100"),
            {"BITGET_MIN_LEVERAGE": "20", "BITGET_MAX_LEVERAGE": "20"},
        )


@pytest.mark.asyncio
async def test_blank_margin_cap_is_rejected_fail_closed() -> None:
    with pytest.raises(ValueError, match="BITGET_MAX_MARGIN_PER_TRADE_USDT is required"):
        _bitget_dispatch_preflight(
            Venue("100"),
            {
                "BITGET_MIN_LEVERAGE": "20",
                "BITGET_MAX_LEVERAGE": "20",
                "BITGET_MAX_MARGIN_PER_TRADE_USDT": "   ",
            },
        )
