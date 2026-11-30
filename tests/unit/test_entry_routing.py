from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from fatty_trader.analyzer.deterministic_parser import source_market_entry
from fatty_trader.domain.enums import Direction
from fatty_trader.execution.entry_routing import (
    EntryMode,
    LimitEntryContext,
    route_entry,
)


def test_long_at_or_under_entry_rests_a_full_limit_at_entry() -> None:
    route = route_entry(
        direction=Direction.LONG,
        signal_entry=Decimal("100"),
        market_price=Decimal("99.9"),
        total_quantity=Decimal("10"),
        late_threshold_pct=Decimal("0.005"),
    )

    assert route.mode is EntryMode.LIMIT_ONLY
    assert route.market_quantity == Decimal("0")
    assert route.limit_quantity == Decimal("10")
    assert route.limit_price == Decimal("100")


@pytest.mark.parametrize(
    "direction,market_price", [(Direction.LONG, "100.4"), (Direction.SHORT, "99.6")]
)
def test_recent_point_entry_just_passed_splits_exactly_25_75(direction, market_price) -> None:
    now = datetime.now(UTC)
    route = route_entry(
        direction=direction,
        signal_entry=Decimal("100"),
        market_price=Decimal(market_price),
        total_quantity=Decimal("10"),
        late_threshold_pct=Decimal("0.005"),
        source_received_at=now - timedelta(seconds=60),
        now=now,
    )
    assert route.mode is EntryMode.SPLIT_MARKET_LIMIT
    assert route.market_quantity == Decimal("2.5")
    assert route.limit_quantity == Decimal("7.5")
    assert route.limit_price == Decimal("100")


@pytest.mark.parametrize("age", [None, -1, 61])
def test_passed_entry_without_confirmed_recency_rests_the_full_limit(age) -> None:
    now = datetime.now(UTC)
    route = route_entry(
        direction=Direction.LONG,
        signal_entry=Decimal("100"),
        market_price=Decimal("100.4"),
        total_quantity=Decimal("10"),
        late_threshold_pct=Decimal("0.005"),
        source_received_at=None if age is None else now - timedelta(seconds=age),
        now=now,
    )
    assert route.mode is EntryMode.LIMIT_ONLY
    assert route.market_quantity == 0
    assert route.limit_quantity == Decimal("10")
    assert route.limit_price == Decimal("100")


def test_long_far_past_entry_rests_a_full_limit_instead_of_chasing() -> None:
    route = route_entry(
        direction=Direction.LONG,
        signal_entry=Decimal("100"),
        market_price=Decimal("100.5"),
        total_quantity=Decimal("10"),
        late_threshold_pct=Decimal("0.005"),
        source_received_at=datetime.now(UTC),
    )

    assert route.mode is EntryMode.LIMIT_ONLY
    assert route.market_quantity == Decimal("0")
    assert route.limit_quantity == Decimal("10")
    assert route.limit_price == Decimal("100")


def test_short_far_past_entry_rests_a_full_limit_instead_of_chasing() -> None:
    route = route_entry(
        direction=Direction.SHORT,
        signal_entry=Decimal("100"),
        market_price=Decimal("99.5"),
        total_quantity=Decimal("10"),
        late_threshold_pct=Decimal("0.005"),
        source_received_at=datetime.now(UTC),
    )

    assert route.mode is EntryMode.LIMIT_ONLY
    assert route.market_quantity == Decimal("0")
    assert route.limit_quantity == Decimal("10")
    assert route.limit_price == Decimal("100")


def test_context_without_prior_limit_preserves_pullback_wait() -> None:
    route = route_entry(
        direction=Direction.LONG,
        signal_entry=Decimal("100"),
        market_price=Decimal("100.2"),
        total_quantity=Decimal("10"),
        late_threshold_pct=Decimal("0.005"),
        limit_context=LimitEntryContext(
            provider_acknowledged=False,
            was_working=False,
            observed_at=datetime.now(UTC),
            near_entry_mark=Decimal("100"),
            prior_mark=Decimal("100"),
        ),
    )
    assert route.mode is EntryMode.LIMIT_ONLY
    assert route.market_quantity == Decimal("0")
    assert route.limit_quantity == Decimal("10")
    assert route.limit_price == Decimal("100")


def test_context_with_acknowledged_limit_does_not_replace_it_at_market() -> None:
    route = route_entry(
        direction=Direction.LONG,
        signal_entry=Decimal("100"),
        market_price=Decimal("100.2"),
        total_quantity=Decimal("10"),
        late_threshold_pct=Decimal("0.005"),
        source_received_at=datetime.now(UTC),
        limit_context=LimitEntryContext(
            provider_acknowledged=True,
            was_working=True,
            observed_at=datetime.now(UTC),
            near_entry_mark=Decimal("100"),
            prior_mark=Decimal("100.1"),
        ),
    )
    assert route.mode is EntryMode.LIMIT_ONLY
    assert route.market_quantity == Decimal("0")
    assert route.limit_quantity == Decimal("10")
    assert route.limit_price == Decimal("100")


def test_context_without_prior_limit_does_not_split_far_adverse_move() -> None:
    route = route_entry(
        direction=Direction.LONG,
        signal_entry=Decimal("100"),
        market_price=Decimal("101"),
        total_quantity=Decimal("10"),
        late_threshold_pct=Decimal("0.005"),
        limit_context=LimitEntryContext(
            provider_acknowledged=False,
            was_working=False,
            observed_at=datetime.now(UTC),
            near_entry_mark=None,
            prior_mark=None,
        ),
    )
    assert route.mode is EntryMode.LIMIT_ONLY
    assert route.market_quantity == Decimal("0")


def test_source_market_entry_distinguishes_explicit_market_from_point_limit() -> None:
    assert source_market_entry("$SNDK longing here at daily support\nSL: 50")
    assert source_market_entry("Longing $BTC here around 64000\nSL: 62000")
    assert source_market_entry("Shorting $WLD here around 0.385\nSL: 0.40")
    assert source_market_entry("$PENGU shorted here\nSL: 0.0040")
    assert source_market_entry("#Q $Q SHORT TRADE MARKET\nSL: 10")
    assert not source_market_entry("$PUMP placing short limit here at 0.004195\nSL: 0.00425")
    assert not source_market_entry("#XPL $XPL LONG TRADE ENTRY: 0.098\nSL: 0.09")


def test_force_market_always_uses_full_market_and_zero_limit() -> None:
    # A forced market signal stays full-market even inside the recent window.
    route = route_entry(
        direction=Direction.LONG,
        signal_entry=Decimal("100"),
        market_price=Decimal("105"),
        total_quantity=Decimal("10"),
        late_threshold_pct=Decimal("0.005"),
        source_received_at=datetime.now(UTC),
        force_market=True,
    )
    assert route.mode is EntryMode.FULL_MARKET
    assert route.market_quantity == Decimal("10")
    assert route.limit_quantity == Decimal("0")
    assert route.limit_price is None
    assert route.reason == "explicit-market-signal"


@pytest.mark.parametrize(
    "direction,market,limit,reason",
    [
        (Direction.LONG, "100", "101", "entry-range-marketable-limit"),
        (Direction.LONG, "101.1", "101", "entry-range-guarded-limit"),
        (Direction.SHORT, "100", "99", "entry-range-marketable-limit"),
        (Direction.SHORT, "98.9", "99", "entry-range-guarded-limit"),
    ],
)
def test_range_caps_execution_even_with_explicit_market_intent(direction, market, limit, reason):
    route = route_entry(
        direction=direction,
        signal_entry=Decimal("100"),
        market_price=Decimal(market),
        total_quantity=Decimal("10"),
        late_threshold_pct=Decimal("0.005"),
        source_received_at=datetime.now(UTC),
        force_market=True,
        entry_range=(Decimal("99"), Decimal("101")),
    )
    assert route.mode is EntryMode.LIMIT_ONLY
    assert route.market_quantity == Decimal("0")
    assert route.limit_quantity == Decimal("10")
    assert route.limit_price == Decimal(limit)
    assert route.reason == reason


def test_explicit_manual_limit_beats_a_market_hint() -> None:
    route = route_entry(
        direction=Direction.LONG,
        signal_entry=Decimal("100"),
        market_price=Decimal("100.2"),
        total_quantity=Decimal("10"),
        late_threshold_pct=Decimal("0.005"),
        source_received_at=datetime.now(UTC),
        force_market=True,
        force_limit=True,
    )
    assert route.mode is EntryMode.LIMIT_ONLY
    assert route.limit_quantity == Decimal("10")
    assert route.limit_price == Decimal("100")
