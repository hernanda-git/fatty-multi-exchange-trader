"""Live position sizing policy for the Bitget USDT-FUTURES venue.

Pipeline (fail-closed, deterministic):

1. Position cap: ``active_positions >= risk.max_normal_positions`` -> skip.
2. Margin: ``allocation_pct * available_usdt``, capped by the resolved per-trade
   budget in ``risk.max_margin_per_trade_usdt``. Configured automated percentage
   and fixed budgets are resolved by admission, which supplies allocation_pct=1.
   The budget is enforced twice: on requested margin and the step-rounded quantity,
   since rounding can push realized margin back above the ceiling.
3. Leverage: candidates are walked from ``min(_MAX_LIVE_LEVERAGE, risk.max_leverage,
   data.desired_leverage, meta.max_leverage)`` DOWN to
   ``max(_MIN_LIVE_LEVERAGE, risk.min_leverage)``. Each
   candidate must be exchange-legal (route-rounded quantity with every child at or
   above its minimum size/notional and within its maximum) and within the margin
   cap, and must clear ``check_sl_before_liquidation``. The
   highest such leverage wins, so an ordinary signal trades at its desired ceiling
   (20x by default) and a wide-stop signal backs off only as far as its own stop
   geometry requires. Neither the desired nor the hard ceiling is exceeded.
4. Min-notional is enforced AFTER rounding. When no leverage meets it:
   all-in fallback (margin = full balance, still capped) ONLY when
   ``active_positions == 0`` (``fallback_used=True``); otherwise skip with reason.
   Margin size cannot rescue a liquidation-guard failure (the margin ratio is
   ``1/leverage``), so that case is terminal.
5. SL: explicit ``stop_loss`` or ``derive_sl_tp(entry, direction, atr)``;
   neither available -> skip. SL must pass ``check_sl_before_liquidation``
   against the estimated liq price, else skip. Missing MM tiers raises
   (hard failure from the liquidation module).
6. Exact 25/75 routes use a total quantity quantum of ``4 * size_step`` and each
   child's planned price for its minimum notional. The conservative ``entry``
   values combined margin, while the worst leg for the trade side guards SL.
"""

from __future__ import annotations

from decimal import Decimal, InvalidOperation

from pydantic import BaseModel, ConfigDict, Field, model_validator

from fatty_trader.domain.enums import Direction
from fatty_trader.domain.models import BitgetLiveRiskConfig
from fatty_trader.risk.liquidation import (
    check_sl_before_liquidation,
    estimate_liquidation_price,
)
from fatty_trader.risk.sizing import (
    SymbolMetadata,
    derive_sl_tp,
    round_price_to_tick,
    round_qty_to_step,
)

_MIN_LIVE_LEVERAGE = 5
# Ceiling pinned to 20: a live trade is never above 20x. The floor above is only the
# absolute lower bound of the downward search; the configured ``min_leverage``
# (BITGET_MIN_LEVERAGE, default 5) is what actually permits backing off.
_MAX_LIVE_LEVERAGE = 20

# Failure tags for one leverage candidate, used to pick the skip reason.
_MIN_NOTIONAL_FAILURE = "min-notional"
_CAP_FAILURE = "margin-cap"
_GUARD_FAILURE = "sl-guard"

# One accepted plan: (leverage, quantity, margin, notional, liquidation price).
_Plan = tuple[int, Decimal, Decimal, Decimal, Decimal]


def _safe_divide(numerator: Decimal, denominator: Decimal | int) -> Decimal | None:
    """Divide for diagnostic purposes only, returning ``None`` instead of raising.

    A near-zero (or otherwise extreme) configured cap makes the quotient exceed
    the decimal context, which raises ``decimal.Overflow``. That happens while
    *computing the argument*, so formatting it defensively is not enough: the
    division itself must be guarded. ``None`` means "not representable", and the
    caller simply omits that clause from the message.
    """
    try:
        if denominator == 0:
            return None
        return numerator / denominator
    except (ArithmeticError, ValueError):
        return None


def _safe_number(value: Decimal, exp: str) -> str:
    """Format a diagnostic number without ever raising.

    This runs on a rejection path, so it must not turn a clean "trade skipped"
    into an unhandled ``InvalidOperation``. An absurd cap (a near-zero value, or
    one whose quotient overflows the context precision) degrades to the raw
    value, which is still accurate even if long.
    """
    try:
        return str(value.quantize(Decimal(exp)))
    except (InvalidOperation, ValueError, ArithmeticError):
        return str(value)


def _notional_floor_diagnosis(
    *,
    meta: SymbolMetadata,
    rounded_entry: Decimal,
    required: Decimal,
    cap: Decimal | None,
    low: int,
    high: int,
) -> str:
    """Explain a margin-cap rejection in numbers, not a generic label.

    A skip happens when the cap cannot buy a single exchange-legal lot. The
    operator needs the two quantities that decide it: the per-lot notional the
    symbol demands, and what the cap can buy at the leverage ceiling. Reporting
    both, plus the smallest cap (or leverage) that would have worked, keeps every
    high-price symbol distinguishable instead of logging one opaque line.
    """
    per_qty = rounded_entry * meta.contract_value
    min_lot_notional = meta.min_order_qty * per_qty
    parts = [
        f"margin-cap: min order for {meta.symbol} is {required} USDT notional "
        f"(min_qty={meta.min_order_qty} x {per_qty}"
        + (
            f" > venue minTradeUSDT={meta.min_notional}"
            if min_lot_notional > meta.min_notional
            else ""
        )
        + ")"
    ]
    if cap is None:
        parts.append("no per-trade margin cap configured")
    else:
        affordable = cap * high
        parts.append(
            f"cap {cap} USDT buys only {affordable} USDT notional at {high}x "
            f"(lev range {low}-{high})"
        )
        if high > 0:
            min_cap = _safe_divide(required, high)
            if min_cap is not None:
                shown = _safe_number(min_cap, "0.0001")
                parts.append(f"needs margin >= {shown} at {high}x to clear the floor")
    if cap is not None and cap > 0:
        min_lev = _safe_divide(required, cap)
        if min_lev is not None:
            parts.append(f"or leverage >= {_safe_number(min_lev, '0.01')} at cap {cap}")
    return "; ".join(parts)


class LiveSizingInput(BaseModel):
    """Inputs for one live sizing decision.

    Supply both split prices only for the exact 25/75 route; ``entry`` remains
    the conservative combined reservation price. ``limit_only`` selects the
    limit-order quantity ceiling for a single leg.
    """

    model_config = ConfigDict(arbitrary_types_allowed=True, frozen=True)

    meta: SymbolMetadata
    risk: BitgetLiveRiskConfig = Field(default_factory=BitgetLiveRiskConfig)
    available_usdt: Decimal = Field(gt=0)
    desired_leverage: int = Field(default=20, ge=5, le=20, strict=True)
    entry: Decimal = Field(gt=0)
    direction: Direction
    active_positions: int = Field(ge=0)
    stop_loss: Decimal | None = Field(default=None, gt=0)
    atr: Decimal | None = Field(default=None, gt=0)
    taker_fee_rate: Decimal = Field(default=Decimal("0.0006"), ge=0)
    limit_only: bool = False
    split_market_price: Decimal | None = Field(default=None, gt=0, allow_inf_nan=False)
    split_limit_price: Decimal | None = Field(default=None, gt=0, allow_inf_nan=False)

    @model_validator(mode="after")
    def validate_split_prices(self) -> LiveSizingInput:
        if (self.split_market_price is None) != (self.split_limit_price is None):
            raise ValueError("split market and limit prices must be supplied together")
        if self.limit_only and self.split_market_price is not None:
            raise ValueError("limit-only sizing cannot use split prices")
        return self


class LiveSizingDecision(BaseModel):
    """Outcome of ``plan_live_position`` (accepted plan or skip reason)."""

    model_config = ConfigDict(frozen=True)

    accepted: bool
    reason: str
    leverage: int | None = None
    margin_usdt: Decimal | None = None
    quantity: Decimal | None = None
    rounded_entry: Decimal | None = None
    notional_usdt: Decimal | None = None
    liquidation_price: Decimal | None = None
    stop_loss: Decimal | None = None
    fallback_used: bool = False


def _skip(reason: str, *, fallback_used: bool = False) -> LiveSizingDecision:
    return LiveSizingDecision(accepted=False, reason=reason, fallback_used=fallback_used)


def _leverage_bounds(meta: SymbolMetadata, risk: BitgetLiveRiskConfig) -> tuple[int, int]:
    low = max(_MIN_LIVE_LEVERAGE, risk.min_leverage)
    high = min(_MAX_LIVE_LEVERAGE, risk.max_leverage, meta.max_leverage)
    return low, high


def _required_notional(meta: SymbolMetadata, rounded_entry: Decimal) -> Decimal:
    from_step = meta.min_order_qty * rounded_entry * meta.contract_value
    return max(meta.min_notional, from_step)


def _split_quantity_failure(
    *,
    meta: SymbolMetadata,
    qty: Decimal,
    market_price: Decimal,
    limit_price: Decimal,
) -> str | None:
    """Explain the first illegal child using its own planned execution price."""
    for leg, child_qty, price, maximum in (
        ("market", qty / Decimal("4"), market_price, meta.max_market_order_qty),
        ("limit", qty * Decimal("0.75"), limit_price, meta.max_order_qty),
    ):
        if child_qty < meta.min_order_qty:
            return (
                f"split-{leg}-min-qty: child {child_qty} < min_qty={meta.min_order_qty}; "
                f"market max_qty={meta.max_market_order_qty}, limit max_qty={meta.max_order_qty}"
            )
        notional = child_qty * price * meta.contract_value
        if notional < meta.min_notional:
            return (
                f"split-{leg}-min-notional: child {notional} USDT at price={price} "
                f"< min_notional={meta.min_notional}; "
                f"market max_qty={meta.max_market_order_qty}, limit max_qty={meta.max_order_qty}"
            )
        if maximum is not None and child_qty > maximum:
            return f"split-{leg}-max-qty: child {child_qty} > max_qty={maximum}"
    return None


def _plan_at_leverage(
    *,
    meta: SymbolMetadata,
    risk: BitgetLiveRiskConfig,
    leverage: int,
    margin: Decimal,
    rounded_entry: Decimal,
    guard_entry: Decimal,
    required: Decimal,
    cap: Decimal | None,
    direction: Direction,
    stop: Decimal,
    taker_fee_rate: Decimal,
    limit_only: bool,
    split_market_price: Decimal | None,
    split_limit_price: Decimal | None,
) -> tuple[Decimal, Decimal, Decimal, Decimal] | str:
    """Plan one leverage: ``(qty, margin, notional, liquidation_price)`` or a tag.

    The liquidation guard's headroom depends on the leverage, the entry, the stop and
    the maintenance-margin tiers — but *not* on the committed margin, because the
    margin ratio is ``1 / leverage`` by construction. A stop that is unsafe at a
    given leverage is therefore unsafe at every margin size, so the only cure is a
    lower leverage: the caller walks leverage downwards rather than sizing up.
    """
    per_qty = rounded_entry * meta.contract_value
    if per_qty <= 0:
        return _MIN_NOTIONAL_FAILURE
    raw_qty = (margin * leverage) / per_qty
    quantity_step = meta.size_step * (4 if split_market_price is not None else 1)
    qty = round_qty_to_step(raw_qty, quantity_step)
    maximum = meta.max_order_qty if limit_only else meta.max_market_order_qty
    if maximum is not None:
        ceiling = round_qty_to_step(maximum, meta.size_step)
        if split_market_price is not None:
            ceiling *= 4
        qty = min(qty, ceiling)
    if split_limit_price is not None and meta.max_order_qty is not None:
        # Floor the LIMIT child on 3s, then derive its matching market child.
        # This avoids an inexact 4/3 ceiling before total-grid quantization.
        limit_ceiling = round_qty_to_step(meta.max_order_qty, meta.size_step * 3)
        qty = min(qty, limit_ceiling / 3 * 4)
    # Re-derive realized margin from the capped quantity before the guard sees it.
    capped = _enforce_margin_cap(
        leverage=leverage,
        qty=qty,
        entry=rounded_entry,
        meta=meta,
        cap=cap,
        quantity_step=quantity_step,
    )
    if capped is None:
        if split_market_price is not None and split_limit_price is not None:
            return (
                _split_quantity_failure(
                    meta=meta,
                    qty=qty,
                    market_price=split_market_price,
                    limit_price=split_limit_price,
                )
                or _CAP_FAILURE
            )
        return _CAP_FAILURE
    actual_margin, qty = capped
    if split_market_price is not None and split_limit_price is not None:
        failure = _split_quantity_failure(
            meta=meta, qty=qty, market_price=split_market_price, limit_price=split_limit_price
        )
        if failure is not None:
            return failure
    notional = qty * per_qty
    if notional < required:
        return _MIN_NOTIONAL_FAILURE
    guard_margin = (
        actual_margin
        if guard_entry == rounded_entry
        else qty * guard_entry * meta.contract_value / leverage
    )
    liq = estimate_liquidation_price(
        direction=direction,
        entry=guard_entry,
        quantity=qty,
        leverage=leverage,
        margin_usdt=guard_margin,
        mm_tiers=meta.mm_tiers,
        taker_fee_rate=taker_fee_rate,
        contract_multiplier=meta.contract_value,
    )
    if not check_sl_before_liquidation(
        direction=direction,
        entry=guard_entry,
        stop_loss=stop,
        liquidation_price=liq,
        buffer=risk.liquidation_buffer,
        minimum_gap_pct=risk.minimum_liquidation_gap_pct,
        minimum_ticks=risk.minimum_liquidation_ticks,
        price_tick=meta.price_tick,
        latency_slippage_allowance=risk.latency_slippage_allowance,
    ):
        return _GUARD_FAILURE
    return qty, actual_margin, notional, liq


def _select_plan(
    *,
    meta: SymbolMetadata,
    risk: BitgetLiveRiskConfig,
    margin: Decimal,
    rounded_entry: Decimal,
    guard_entry: Decimal,
    required: Decimal,
    cap: Decimal | None,
    direction: Direction,
    stop: Decimal,
    taker_fee_rate: Decimal,
    low: int,
    high: int,
    limit_only: bool,
    split_market_price: Decimal | None,
    split_limit_price: Decimal | None,
) -> tuple[_Plan | None, list[str]]:
    """Pick the highest leverage that is legal and safe; return ``(plan, tags)``.

    Highest first so an ordinary signal keeps trading at the pinned 20x, and a
    wide-stop signal backs off only as far as its own stop geometry requires.
    """
    tags: list[str] = []
    for leverage in range(high, low - 1, -1):
        attempt = _plan_at_leverage(
            meta=meta,
            risk=risk,
            leverage=leverage,
            margin=margin,
            rounded_entry=rounded_entry,
            guard_entry=guard_entry,
            required=required,
            cap=cap,
            direction=direction,
            stop=stop,
            limit_only=limit_only,
            taker_fee_rate=taker_fee_rate,
            split_market_price=split_market_price,
            split_limit_price=split_limit_price,
        )
        if isinstance(attempt, str):
            tags.append(attempt)
            continue
        qty, actual_margin, notional, liq = attempt
        return (leverage, qty, actual_margin, notional, liq), tags
    return None, tags


def _margin_cap(risk: BitgetLiveRiskConfig) -> Decimal | None:
    """Return the hard per-trade margin ceiling, or None when no cap is configured."""
    cap = risk.max_margin_per_trade_usdt
    if cap is None:
        return None
    if cap <= 0:
        raise ValueError("max_margin_per_trade_usdt must be positive when set")
    return cap


def _enforce_margin_cap(
    *,
    leverage: int,
    qty: Decimal,
    entry: Decimal,
    meta: SymbolMetadata,
    cap: Decimal | None,
    quantity_step: Decimal,
) -> tuple[Decimal, Decimal] | None:
    """Return step-rounded quantity and its actual notional/leverage margin.

    Both venue quantity ceilings and margin caps can shrink the allocation.
    Persisting the original margin after flooring misstates the reservation and
    makes post-fill reconciliation report a false mismatch.
    """
    if qty <= 0:
        return None
    per_qty = entry * meta.contract_value
    if per_qty <= 0:
        return None
    max_qty = qty if cap is None else (cap * Decimal(leverage)) / per_qty
    capped_qty = round_qty_to_step(min(qty, max_qty), quantity_step)
    if capped_qty < meta.min_order_qty:
        return None
    actual_margin = (capped_qty * per_qty) / Decimal(leverage)
    if cap is not None and actual_margin > cap:
        return None
    return actual_margin, capped_qty


def plan_live_position(data: LiveSizingInput) -> LiveSizingDecision:
    """Plan one live isolated position or skip with a reason (never raises for skips)."""
    cap = _margin_cap(data.risk)
    if data.active_positions >= data.risk.max_normal_positions:
        return _skip(
            f"position-cap: {data.active_positions} active "
            f"(max {data.risk.max_normal_positions} normal positions)"
        )

    if len(data.meta.mm_tiers) == 0:
        # Hard failure per contract — surface via the liquidation module's error.
        estimate_liquidation_price(
            direction=data.direction,
            entry=data.entry,
            quantity=Decimal("1"),
            leverage=_MIN_LIVE_LEVERAGE,
            margin_usdt=Decimal("1"),
            mm_tiers=(),
        )
        raise AssertionError("unreachable: empty MM tiers must raise")

    low, high = _leverage_bounds(data.meta, data.risk)
    high = min(high, data.desired_leverage)
    if low > high:
        return _skip(f"no live leverage in [{low}, {high}] for symbol max")

    rounded_entry = round_price_to_tick(data.entry, data.meta.price_tick)
    guard_entry = rounded_entry
    if data.split_market_price is not None and data.split_limit_price is not None:
        # The higher price caps combined margin, but the lower execution price
        # gives a SHORT its least stop-to-liquidation headroom.
        worst_entry = max if data.direction is Direction.LONG else min
        guard_entry = worst_entry(rounded_entry, data.split_market_price, data.split_limit_price)
    required = _required_notional(data.meta, rounded_entry)
    margin = data.risk.allocation_pct * data.available_usdt
    # The cap is a ceiling on the allocation, not a substitute for it: taking the
    # smaller here means the leverage search below already plans within the cap.
    if cap is not None:
        margin = min(margin, cap)

    stop = data.stop_loss
    if stop is None:
        if data.atr is None:
            return _skip("no stop-loss and no ATR for SL/TP fallback")
        stop, _ = derive_sl_tp(data.entry, data.direction, data.atr)

    def _attempt(search_margin: Decimal) -> tuple[_Plan | None, list[str]]:
        return _select_plan(
            meta=data.meta,
            risk=data.risk,
            margin=search_margin,
            rounded_entry=rounded_entry,
            guard_entry=guard_entry,
            required=required,
            cap=cap,
            direction=data.direction,
            stop=stop,
            taker_fee_rate=data.taker_fee_rate,
            low=low,
            high=high,
            limit_only=data.limit_only,
            split_market_price=data.split_market_price,
            split_limit_price=data.split_limit_price,
        )

    plan, tags = _attempt(margin)
    fallback_used = False
    if plan is None:
        if _GUARD_FAILURE in tags:
            # Every leverage that can meet min-notional leaves this stop beyond the
            # liquidation price, and a larger margin cannot help because the margin
            # ratio is 1/leverage. Terminal, and loud: the signal itself is what does
            # not fit the configured leverage floor.
            return _skip("sl-guard: stop-loss not safely before liquidation")
        if _CAP_FAILURE in tags and _MIN_NOTIONAL_FAILURE not in tags:
            return _skip(
                _notional_floor_diagnosis(
                    meta=data.meta,
                    rounded_entry=rounded_entry,
                    required=required,
                    cap=cap,
                    low=low,
                    high=high,
                )
            )
        if data.active_positions != 0:
            split_failure = next((tag for tag in tags if tag.startswith("split-")), None)
            if split_failure is not None:
                return _skip(f"{split_failure}; no all-in fallback")
            return _skip("min-notional unmeetable at allocation margin; no all-in fallback")
        fallback_used = True
        # All-in must not bypass the cap: it is still one trade's margin.
        all_in_margin = data.available_usdt if cap is None else min(data.available_usdt, cap)
        plan, tags = _attempt(all_in_margin)
        if plan is None:
            if _GUARD_FAILURE in tags:
                return _skip(
                    "sl-guard: stop-loss not safely before liquidation",
                    fallback_used=True,
                )
            split_failure = next((tag for tag in tags if tag.startswith("split-")), None)
            if split_failure is not None:
                return _skip(f"{split_failure}; unmeetable even all-in", fallback_used=True)
            return _skip(
                "min-notional unmeetable even all-in"
                + (
                    ": "
                    + _notional_floor_diagnosis(
                        meta=data.meta,
                        rounded_entry=rounded_entry,
                        required=required,
                        cap=cap,
                        low=low,
                        high=high,
                    )
                    if cap is not None
                    else ""
                ),
                fallback_used=True,
            )

    leverage, qty, margin, notional, liq = plan
    return LiveSizingDecision(
        accepted=True,
        reason="ok",
        leverage=leverage,
        margin_usdt=margin,
        quantity=qty,
        rounded_entry=rounded_entry,
        notional_usdt=notional,
        liquidation_price=liq,
        stop_loss=stop,
        fallback_used=fallback_used,
    )
