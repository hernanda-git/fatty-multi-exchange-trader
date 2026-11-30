"""Choose an entry route without crossing source or lifecycle price bounds."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from enum import StrEnum

from fatty_trader.domain.enums import Direction


class EntryMode(StrEnum):
    LIMIT_ONLY = "LIMIT_ONLY"
    FULL_MARKET = "FULL_MARKET"
    SPLIT_MARKET_LIMIT = "SPLIT_MARKET_LIMIT"


@dataclass(frozen=True)
class LimitEntryContext:
    """Read-only evidence about an existing provider-limit lifecycle."""

    provider_acknowledged: bool
    was_working: bool
    observed_at: datetime
    near_entry_mark: Decimal | None
    prior_mark: Decimal | None
    departure_window_seconds: int = 60


@dataclass(frozen=True)
class EntryRoute:
    mode: EntryMode
    market_quantity: Decimal
    limit_quantity: Decimal
    limit_price: Decimal | None
    reason: str = "legacy-price-route"


def route_entry(
    *,
    direction: Direction,
    signal_entry: Decimal,
    market_price: Decimal,
    total_quantity: Decimal,
    late_threshold_pct: Decimal,
    limit_context: LimitEntryContext | None = None,
    now: datetime | None = None,
    source_received_at: datetime | None = None,
    recent_window_seconds: int = 60,
    force_market: bool = False,
    force_limit: bool = False,
    entry_range: tuple[Decimal, Decimal] | None = None,
) -> EntryRoute:
    """Split only a recent, bounded departure from a new point entry.

    A range always gets a price-capped limit, including when the source says
    market. A limit already in its own lifecycle must not be replaced with a
    market leg.
    """
    if not all(
        value.is_finite() and value > 0
        for value in (signal_entry, market_price, total_quantity)
    ):
        raise ValueError("entry, market price, and quantity must be finite and positive")

    zero = Decimal("0")
    if entry_range is not None:
        low, high = entry_range
        if not zero < low <= high:
            raise ValueError("entry range must contain a positive venue tick")
        limit_price = high if direction is Direction.LONG else low
        beyond_range = market_price > high if direction is Direction.LONG else market_price < low
        return EntryRoute(
            EntryMode.LIMIT_ONLY,
            zero,
            total_quantity,
            limit_price,
            "entry-range-guarded-limit" if beyond_range else "entry-range-marketable-limit",
        )
    if force_limit or limit_context is not None:
        return EntryRoute(
            EntryMode.LIMIT_ONLY,
            zero,
            total_quantity,
            signal_entry,
            "explicit-manual-limit" if force_limit else "existing-limit-lifecycle",
        )
    if force_market:
        return EntryRoute(
            EntryMode.FULL_MARKET, total_quantity, zero, None, "explicit-market-signal"
        )
    if not late_threshold_pct.is_finite() or not zero < late_threshold_pct < 1:
        raise ValueError("late threshold must be between zero and one")

    adverse_move = market_price - signal_entry
    if direction is Direction.SHORT:
        adverse_move = -adverse_move
    if adverse_move <= zero:
        reason = "awaiting-entry-limit"
    elif adverse_move >= signal_entry * late_threshold_pct:
        reason = "frontrun-beyond-threshold-limit"
    else:
        reason = "passed-entry-not-recent"
        if source_received_at is not None:
            if source_received_at.utcoffset() is None or recent_window_seconds <= 0:
                raise ValueError("recent signal route requires aware source time and positive window")
            age = ((now or datetime.now(UTC)) - source_received_at).total_seconds()
            if 0 <= age <= recent_window_seconds:
                market_quantity = total_quantity / 4
                return EntryRoute(
                    EntryMode.SPLIT_MARKET_LIMIT,
                    market_quantity,
                    total_quantity - market_quantity,
                    signal_entry,
                    "recent-source-passed-entry",
                )
    return EntryRoute(EntryMode.LIMIT_ONLY, zero, total_quantity, signal_entry, reason)
