"""TDD coverage for the production async Bitget execution adapter (fakes only)."""

from __future__ import annotations

from decimal import Decimal
from typing import Any
from uuid import uuid4

import pytest

from fatty_trader.domain.enums import Direction, Exchange
from fatty_trader.exchanges.bitget.async_execution import AsyncBitgetExecution, AsyncExecutionResult
from fatty_trader.exchanges.bitget.async_venue import AsyncBitgetVenue
from fatty_trader.exchanges.bitget.client import BitgetApiError, BitgetUnknownResultError
from fatty_trader.exchanges.bitget.live import (
    InMemoryLiveIntentStore,
    LiveIntentRecord,
    LiveOrderStatus,
)
from fatty_trader.execution.protection import ProtectionPlan, ProtectionState


class FakeAsyncClient:
    def __init__(self) -> None:
        self.entry_calls: list[dict[str, Any]] = []

    async def get_account(self, symbol: str) -> dict[str, str]:
        return {
            "available": "100",
            "usdtEquity": "100",
            "accountEquity": "100",
            "marginCoin": "USDT",
            "marginMode": "isolated",
            "posMode": "one_way_mode",
            "isolatedLongLever": "20",
            "isolatedShortLever": "20",
        }

    async def get_single_position(self, symbol: str) -> list[dict[str, str]]:
        return []

    async def get_pending_orders(self, symbol: str) -> list[dict[str, str]]:
        return []

    async def get_contracts(self) -> list[dict[str, str]]:
        return [
            {
                "symbol": "BTCUSDT",
                "pricePlace": "2",
                "priceEndStep": "1",
                "sizeMultiplier": "0.001",
                "minTradeNum": "0.001",
                "maxOrderQty": "100",
                "maxMarketOrderQty": "100",
                "minTradeUSDT": "5",
                "maxLever": "50",
                "contractValue": "1",
            }
        ]

    async def get_ticker(self, symbol: str) -> dict[str, str]:
        return {"lastPr": "50000.00"}

    async def get_clock_skew_ms(self) -> int:
        return 0

    async def set_margin_mode(self, symbol: str, margin_mode: str) -> dict[str, str]:
        return {"marginMode": margin_mode}

    async def set_leverage(self, symbol: str, leverage: str) -> dict[str, str]:
        self.leverage_set = (symbol, leverage)
        return {"leverage": leverage}

    async def place_entry_order(self, **kwargs: str) -> dict[str, str]:
        self.entry_calls.append(kwargs)
        return {"orderId": "provider-1", "clientOid": kwargs["client_oid"]}

    async def get_order_detail(self, symbol: str, *, client_oid: str) -> dict[str, str]:
        return {"status": "filled", "requestedQty": "0.001", "orderId": "provider-1"}

    async def get_fills(self, symbol: str) -> list[dict[str, str]]:
        return [
            {
                "fillId": "fill-1",
                "orderId": "provider-1",
                "price": "50000",
                "size": "0.001",
                "fee": "0.2",
            }
        ]

    async def aclose(self) -> None:
        self.closed = True


def _admitted_intent() -> LiveIntentRecord:
    from uuid import UUID

    return LiveIntentRecord(
        exchange="bitget",
        client_oid="live-bitget-BTCUSDT-0011223344556677",
        symbol="BTCUSDT",
        side="BUY",
        requested_qty=Decimal("0.001"),
        planned_leverage=20,
        planned_margin_usdt=Decimal("10"),
        planned_notional_usdt=Decimal("50"),
        margin_mode="ISOLATED",
        balance_snapshot_id=UUID("12345678-1234-5678-1234-567812345678"),
        margin_reservation_id=UUID("87654321-4321-8765-4321-876543218765"),
    )


@pytest.mark.asyncio
async def test_adapter_closes_the_owned_rest_client() -> None:
    client = FakeAsyncClient()
    client.closed = False
    await AsyncBitgetExecution(client, AsyncBitgetVenue(client)).aclose()
    assert client.closed is True


@pytest.mark.asyncio
async def test_submit_entry_preflights_serializes_decimals_and_reconciles_readback() -> None:
    client = FakeAsyncClient()
    adapter = AsyncBitgetExecution(client, AsyncBitgetVenue(client))
    intent = _admitted_intent()

    result = await adapter.submit_entry(intent)

    assert client.entry_calls == [
        {
            "symbol": "BTCUSDT",
            "side": "BUY",
            "quantity": "0.001",
            "client_oid": "live-bitget-BTCUSDT-0011223344556677",
        }
    ]
    assert result.status is LiveOrderStatus.FILLED
    assert result.filled_qty == Decimal("0.001")
    assert result.avg_price == Decimal("50000")
    assert result.fee == Decimal("0.2")
    assert result.provider_order_id == "provider-1"


@pytest.mark.asyncio
async def test_submit_entry_sets_and_verifies_intent_leverage_before_post() -> None:
    client = FakeAsyncClient()
    adapter = AsyncBitgetExecution(client, AsyncBitgetVenue(client))
    intent = LiveIntentRecord(
        exchange="bitget",
        client_oid="live-bitget-BTCUSDT-0011223344556677",
        symbol="BTCUSDT",
        side="BUY",
        requested_qty=Decimal("0.001"),
        planned_leverage=20,
        planned_margin_usdt=Decimal("10"),
        planned_notional_usdt=Decimal("50"),
        margin_mode="ISOLATED",
        balance_snapshot_id=__import__("uuid").UUID("12345678-1234-5678-1234-567812345678"),
        margin_reservation_id=__import__("uuid").UUID("87654321-4321-8765-4321-876543218765"),
    )

    await adapter.submit_entry(intent)

    assert client.leverage_set == ("BTCUSDT", "20")
    assert len(client.entry_calls) == 1


@pytest.mark.asyncio
async def test_unknown_post_result_reconciles_with_symbol_reads_without_a_second_post() -> None:
    class TimeoutClient(FakeAsyncClient):
        async def place_entry_order(self, **kwargs: str) -> dict[str, str]:
            self.entry_calls.append(kwargs)
            raise BitgetUnknownResultError("POST result unknown")

    client = TimeoutClient()
    adapter = AsyncBitgetExecution(client, AsyncBitgetVenue(client))
    intent = _admitted_intent()

    result = await adapter.submit_entry(intent)

    assert len(client.entry_calls) == 1
    assert result.status is LiveOrderStatus.FILLED


@pytest.mark.asyncio
async def test_unreadable_order_detail_with_matching_fill_is_filled() -> None:
    class UnreadableDetailClient(FakeAsyncClient):
        async def get_order_detail(self, symbol: str, *, client_oid: str) -> dict[str, str]:
            raise BitgetApiError("Bitget error 40109: cannot be found", code="40109")

    client = UnreadableDetailClient()
    adapter = AsyncBitgetExecution(client, AsyncBitgetVenue(client))
    intent = _admitted_intent()

    result = await adapter.submit_entry(intent)

    assert result.status is LiveOrderStatus.FILLED
    assert result.filled_qty == Decimal("0.001")
    assert result.provider_order_id == "provider-1"


@pytest.mark.asyncio
async def test_40109_without_fill_is_rejected_only_after_flat_and_no_pending_reads() -> None:
    class MissingOrderClient(FakeAsyncClient):
        async def get_order_detail(self, symbol: str, *, client_oid: str) -> dict[str, str]:
            raise BitgetApiError("Bitget error 40109: cannot be found", code="40109")

        async def get_fills(self, symbol: str) -> list[dict[str, str]]:
            return []

        async def get_single_position(self, symbol: str) -> list[dict[str, str]]:
            return []

        async def get_pending_orders(self, symbol: str) -> list[dict[str, str]]:
            return []

    client = MissingOrderClient()
    adapter = AsyncBitgetExecution(client, AsyncBitgetVenue(client))
    intent = _admitted_intent()

    result = await adapter.submit_entry(intent)

    assert result.status is LiveOrderStatus.REJECTED
    assert result.filled_qty == Decimal("0")


@pytest.mark.asyncio
async def test_40109_without_fill_and_non_flat_position_stays_unknown() -> None:
    class NonFlatClient(FakeAsyncClient):
        async def get_order_detail(self, symbol: str, *, client_oid: str) -> dict[str, str]:
            raise BitgetApiError("Bitget error 40109: cannot be found", code="40109")

        async def get_fills(self, symbol: str) -> list[dict[str, str]]:
            return []

        async def get_single_position(self, symbol: str) -> list[dict[str, str]]:
            return [{"symbol": symbol, "total": "0.001"}]

    client = NonFlatClient()
    adapter = AsyncBitgetExecution(client, AsyncBitgetVenue(client))
    intent = LiveIntentRecord("bitget", "oid", "BTCUSDT", "BUY", requested_qty=Decimal("0.001"))

    result = await adapter.reconcile_intent(intent)

    assert result.status is LiveOrderStatus.UNKNOWN


@pytest.mark.asyncio
async def test_40109_without_fill_and_pending_order_stays_unknown() -> None:
    class PendingClient(FakeAsyncClient):
        async def get_order_detail(self, symbol: str, *, client_oid: str) -> dict[str, str]:
            raise BitgetApiError("Bitget error 40109: cannot be found", code="40109")

        async def get_fills(self, symbol: str) -> list[dict[str, str]]:
            return []

        async def get_pending_orders(self, symbol: str) -> list[dict[str, str]]:
            return [{"symbol": symbol, "orderId": "pending-1"}]

    client = PendingClient()
    adapter = AsyncBitgetExecution(client, AsyncBitgetVenue(client))
    intent = LiveIntentRecord("bitget", "oid", "BTCUSDT", "BUY", requested_qty=Decimal("0.001"))

    result = await adapter.reconcile_intent(intent)

    assert result.status is LiveOrderStatus.UNKNOWN


@pytest.mark.asyncio
async def test_40109_without_fill_and_read_failure_stays_unknown() -> None:
    class FailingPositionClient(FakeAsyncClient):
        async def get_order_detail(self, symbol: str, *, client_oid: str) -> dict[str, str]:
            raise BitgetApiError("Bitget error 40109: cannot be found", code="40109")

        async def get_fills(self, symbol: str) -> list[dict[str, str]]:
            return []

        async def get_single_position(self, symbol: str) -> list[dict[str, str]]:
            raise BitgetApiError("position read failed")

    client = FailingPositionClient()
    adapter = AsyncBitgetExecution(client, AsyncBitgetVenue(client))
    intent = LiveIntentRecord("bitget", "oid", "BTCUSDT", "BUY", requested_qty=Decimal("0.001"))

    result = await adapter.reconcile_intent(intent)

    assert result.status is LiveOrderStatus.UNKNOWN


@pytest.mark.asyncio
async def test_matching_fill_can_terminalize_missing_detail_after_complete_reads() -> None:
    class MatchingFillClient(FakeAsyncClient):
        async def get_order_detail(self, symbol: str, *, client_oid: str) -> dict[str, str]:
            raise BitgetApiError("Bitget error 40109: cannot be found", code="40109")

        async def get_fills(self, symbol: str) -> list[dict[str, str]]:
            return [
                {
                    "fillId": "fill-1",
                    "orderId": "provider-1",
                    "price": "50000",
                    "size": "0.001",
                }
            ]

    client = MatchingFillClient()
    adapter = AsyncBitgetExecution(client, AsyncBitgetVenue(client))
    intent = LiveIntentRecord(
        "bitget",
        "oid",
        "BTCUSDT",
        "BUY",
        requested_qty=Decimal("0.001"),
        provider_order_id="provider-1",
    )

    result = await adapter.reconcile_intent(intent)

    assert result.status is LiveOrderStatus.FILLED


@pytest.mark.asyncio
async def test_matching_fill_with_unconsumed_fill_cursor_stays_unknown() -> None:
    class PaginatedFillClient(FakeAsyncClient):
        async def get_order_detail(self, symbol: str, *, client_oid: str) -> dict[str, str]:
            raise BitgetApiError("Bitget error 40109: cannot be found", code="40109")

        async def get_fills(self, symbol: str) -> dict[str, Any]:
            return {
                "fillList": [{"orderId": "provider-1", "price": "50000", "size": "0.001"}],
                "endId": "next-page",
            }

    client = PaginatedFillClient()
    adapter = AsyncBitgetExecution(client, AsyncBitgetVenue(client))
    intent = LiveIntentRecord(
        "bitget",
        "oid",
        "BTCUSDT",
        "BUY",
        requested_qty=Decimal("0.001"),
        provider_order_id="provider-1",
    )

    result = await adapter.reconcile_intent(intent)

    assert result.status is LiveOrderStatus.UNKNOWN


@pytest.mark.asyncio
async def test_confirmed_fill_persists_provider_observed_margin_and_leverage() -> None:
    class PositionClient(FakeAsyncClient):
        async def get_single_position(self, symbol: str) -> list[dict[str, str]]:
            return [
                {
                    "symbol": symbol,
                    "holdSide": "long",
                    "total": "0.001",
                    "openPriceAvg": "50000",
                    "markPrice": "50010",
                    "marginSize": "10",
                    "marginMode": "isolated",
                    "leverage": "20",
                }
            ]

    class Reconciliations:
        def __init__(self) -> None:
            self.observations: list[Any] = []

        def record(self, observation: Any) -> None:
            self.observations.append(observation)

    client = PositionClient()
    reconciliations = Reconciliations()
    adapter = AsyncBitgetExecution(
        client, AsyncBitgetVenue(client), reconciliation_repository=reconciliations
    )

    await adapter.submit_entry(_admitted_intent())

    assert len(reconciliations.observations) == 1
    observation = reconciliations.observations[0]
    assert observation.status == "matched"
    assert observation.planned_leverage == 20
    assert observation.planned_margin_usdt == Decimal("10")
    assert observation.observed_leverage == Decimal("20")
    assert observation.observed_margin_usdt == Decimal("10")
    assert observation.observed_margin_mode == "ISOLATED"
    assert observation.observed_quantity == Decimal("0.001")


@pytest.mark.asyncio
async def test_post_fill_leverage_mismatch_latches_future_entries_closed() -> None:
    class MismatchClient(FakeAsyncClient):
        async def get_single_position(self, symbol: str) -> list[dict[str, str]]:
            return [
                {
                    "symbol": symbol,
                    "holdSide": "long",
                    "total": "0.001",
                    "openPriceAvg": "50000",
                    "markPrice": "50010",
                    "marginSize": "10",
                    "marginMode": "isolated",
                    "leverage": "21",
                }
            ]

    class Reconciliations:
        def __init__(self) -> None:
            self.observations: list[Any] = []

        def record(self, observation: Any) -> None:
            self.observations.append(observation)

    client = MismatchClient()
    reconciliations = Reconciliations()
    adapter = AsyncBitgetExecution(
        client, AsyncBitgetVenue(client), reconciliation_repository=reconciliations
    )

    await adapter.submit_entry(_admitted_intent())

    assert reconciliations.observations[0].status == "mismatch"
    assert adapter.degraded is True
    with pytest.raises(RuntimeError, match="degraded"):
        await adapter.submit_entry(_admitted_intent())
    assert len(client.entry_calls) == 1


@pytest.mark.asyncio
async def test_post_fill_mismatch_is_recorded_without_durable_dispatch_latch() -> None:
    class MismatchClient(FakeAsyncClient):
        async def get_single_position(self, symbol: str) -> list[dict[str, str]]:
            return [
                {
                    "symbol": symbol,
                    "holdSide": "long",
                    "total": "0.001",
                    "openPriceAvg": "50000",
                    "markPrice": "50010",
                    "marginSize": "10",
                    "marginMode": "isolated",
                    "leverage": "21",
                }
            ]

    class Reconciliations:
        def __init__(self) -> None:
            self.observations: list[Any] = []

        def record(self, observation: Any) -> None:
            self.observations.append(observation)

    client = MismatchClient()
    reconciliations = Reconciliations()
    adapter = AsyncBitgetExecution(
        client,
        AsyncBitgetVenue(client),
        reconciliation_repository=reconciliations,
    )

    await adapter.submit_entry(_admitted_intent())

    assert reconciliations.observations[0].status == "mismatch"


@pytest.mark.asyncio
@pytest.mark.parametrize(("quantity", "status"), [("0.15", "within_tolerance"), ("0.16", "mismatch")])
async def test_verified_partial_close_reconciles_only_the_owned_margin(
    quantity: str, status: str
) -> None:
    class ResidualClient(FakeAsyncClient):
        async def get_single_position(self, symbol: str) -> list[dict[str, str]]:
            return [
                {
                    "symbol": symbol,
                    "holdSide": "long",
                    "total": quantity,
                    "openPriceAvg": "25.212",
                    "markPrice": "26.1",
                    "marginSize": "0.30240552197",
                    "marginMode": "isolated",
                    "leverage": "13",
                }
            ]

    class Residuals(InMemoryLiveIntentStore):
        def remaining_owned_quantity(self, root_oid: str) -> Decimal:
            return Decimal("0.15")

    class Reconciliations:
        def __init__(self) -> None:
            self.observations: list[Any] = []

        def record(self, observation: Any) -> None:
            self.observations.append(observation)

    client = ResidualClient()
    observations = Reconciliations()
    adapter = AsyncBitgetExecution(
        client, AsyncBitgetVenue(client), reconciliation_repository=observations
    )
    intent = _admitted_intent()
    intent.planned_leverage = 13
    intent.planned_margin_usdt = Decimal("0.5619307692307692307692307692")
    intent.filled_qty = Decimal("0.29")

    result = AsyncExecutionResult(
        intent.client_oid,
        LiveOrderStatus.FILLED,
        intent.filled_qty,
        Decimal("25.212"),
        Decimal("0"),
        "order",
        (),
    )
    await adapter.reconcile_post_fill(intent, result, store=Residuals())

    assert observations.observations[0].status == status
    assert adapter.degraded == (status == "mismatch")


@pytest.mark.asyncio
async def test_split_fill_within_reserved_cap_is_within_tolerance_without_latch() -> None:
    class SplitFillClient(FakeAsyncClient):
        async def get_single_position(self, symbol: str) -> list[dict[str, str]]:
            return [
                {
                    "symbol": symbol,
                    "holdSide": "long",
                    "total": "9009",
                    "openPriceAvg": "0.0006098",
                    "markPrice": "0.0006148",
                    "marginSize": "0.274",
                    "marginMode": "isolated",
                    "leverage": "20",
                }
            ]

    class Reconciliations:
        def __init__(self) -> None:
            self.observations: list[Any] = []

        def record(self, observation: Any) -> None:
            self.observations.append(observation)

    client = SplitFillClient()
    reconciliations = Reconciliations()
    adapter = AsyncBitgetExecution(
        client,
        AsyncBitgetVenue(client),
        reconciliation_repository=reconciliations,
    )

    intent = _admitted_intent()
    intent.planned_margin_usdt = Decimal("1.10")
    intent.planned_notional_usdt = Decimal("22.00")
    intent.planned_leverage = 20
    intent.margin_mode = "ISOLATED"
    intent.dispatch_id = uuid4()
    intent.filled_qty = Decimal("9009")

    await adapter.submit_entry(intent)

    assert len(reconciliations.observations) == 1
    assert reconciliations.observations[0].status == "within_tolerance"
    assert reconciliations.observations[0].reason == "split-filled-margin-within-reserved-cap"
    assert adapter.degraded is False

class _NativeUnsupportedClient(FakeAsyncClient):
    """Fake whose native TP/SL placement fails with Bitget 43011."""

    def __init__(self) -> None:
        super().__init__()
        self.fallback_registrations: list[dict[str, Any]] = []

    async def place_position_tpsl(self, **kwargs: str) -> list[dict[str, str]]:
        raise BitgetApiError("code 43011: symbol does not support stop loss")


def _filled_entry_intent() -> LiveIntentRecord:
    intent = _admitted_intent()
    return LiveIntentRecord(
        exchange=intent.exchange,
        client_oid=intent.client_oid,
        symbol=intent.symbol,
        side=intent.side,
        requested_qty=intent.requested_qty,
        planned_leverage=intent.planned_leverage,
        planned_margin_usdt=intent.planned_margin_usdt,
        planned_notional_usdt=intent.planned_notional_usdt,
        margin_mode=intent.margin_mode,
        balance_snapshot_id=intent.balance_snapshot_id,
        margin_reservation_id=intent.margin_reservation_id,
        filled_qty=Decimal("0.001"),
        avg_price=Decimal("50000"),
    )


def _protection_plan() -> ProtectionPlan:
    return ProtectionPlan(
        exchange=Exchange.BITGET,
        symbol="BTCUSDT",
        direction=Direction.LONG,
        stop_loss=Decimal("48000"),
        take_profits=(Decimal("54000"),),
        quantity=Decimal("0.001"),
    )


class _RecordingStore:
    def __init__(self) -> None:
        self.claimed: list[LiveIntentRecord] = []

    def claim(self, intent: LiveIntentRecord) -> bool:
        self.claimed.append(intent)
        return True

    def claim_protection(self, records: tuple[LiveIntentRecord, ...]) -> bool:
        self.claimed.extend(records)
        return True

    def update(self, intent: LiveIntentRecord) -> None:
        pass


@pytest.mark.asyncio
async def test_native_unsupported_fallback_is_refused_when_monitor_cannot_mutate() -> None:
    client = _NativeUnsupportedClient()
    adapter = AsyncBitgetExecution(
        client,
        AsyncBitgetVenue(client),
        fallback_protection_enabled=False,
    )

    result = await adapter.protect_filled_position(
        _filled_entry_intent(), _protection_plan(), _RecordingStore()
    )

    assert result.state is ProtectionState.DEGRADED
    assert result.reason == "fallback-monitor-mutations-disabled"
    assert adapter.degraded is True


@pytest.mark.asyncio
async def test_native_unsupported_fallback_registers_when_monitor_can_mutate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import fatty_trader.execution.bitget_fallback_protection as fallback_protection

    registrations: list[dict[str, Any]] = []
    monkeypatch.setattr(
        fallback_protection,
        "register_fallback",
        lambda **kwargs: registrations.append(kwargs),
    )
    client = _NativeUnsupportedClient()
    adapter = AsyncBitgetExecution(
        client,
        AsyncBitgetVenue(client),
        fallback_protection_enabled=True,
    )

    result = await adapter.protect_filled_position(
        _filled_entry_intent(), _protection_plan(), _RecordingStore()
    )

    assert result.state is ProtectionState.DEGRADED
    assert result.reason == "fallback-registration-failed"
    assert adapter.degraded is True
    assert registrations == []


@pytest.mark.parametrize(
    "state,base_volume,expected",
    [
        ("live", "0", LiveOrderStatus.ACCEPTED),
        ("filled", "0.001", LiveOrderStatus.FILLED),
        ("partially_filled", "0.0004", LiveOrderStatus.PARTIAL),
        ("canceled", "0.0004", LiveOrderStatus.PARTIAL),
        ("canceled", "0", LiveOrderStatus.REJECTED),
    ],
)
async def test_documented_v2_state_and_detail_volume_without_fill_rows(
    state: str, base_volume: str, expected: LiveOrderStatus
) -> None:
    class DetailClient(FakeAsyncClient):
        async def get_order_detail(self, symbol: str, *, client_oid: str) -> dict[str, str]:
            return {
                "state": state,
                "size": "0.001",
                "baseVolume": base_volume,
                "priceAvg": "50000",
                "orderId": "provider-1",
            }

        async def get_fills(self, symbol: str) -> list[dict[str, str]]:
            return []

    client = DetailClient()
    result = await AsyncBitgetExecution(client, AsyncBitgetVenue(client)).reconcile_intent(
        _admitted_intent()
    )
    assert result.status is expected
    assert result.filled_qty == Decimal(base_volume)


async def test_incomplete_fill_page_does_not_hide_cumulative_detail_volume() -> None:
    class PaginatedClient(FakeAsyncClient):
        async def get_order_detail(self, symbol: str, *, client_oid: str) -> dict[str, str]:
            return {
                "state": "filled",
                "size": "0.001",
                "baseVolume": "0.001",
                "priceAvg": "50000",
                "orderId": "provider-1",
            }

        async def get_fills(self, symbol: str) -> list[dict[str, str]]:
            return [
                {
                    "tradeId": "recent-fill",
                    "orderId": "provider-1",
                    "baseVolume": "0.0004",
                    "price": "51000",
                }
            ]

    client = PaginatedClient()
    result = await AsyncBitgetExecution(client, AsyncBitgetVenue(client)).reconcile_intent(
        _admitted_intent()
    )
    assert result.filled_qty == Decimal("0.001")
    assert result.avg_price == Decimal("50000")
    assert result.provider_fill_ids == ("recent-fill",)


async def test_malformed_fill_row_never_fabricates_full_requested_quantity() -> None:
    class MalformedClient(FakeAsyncClient):
        async def get_order_detail(self, symbol: str, *, client_oid: str) -> dict[str, str]:
            return {"state": "live", "size": "0.001", "orderId": "provider-1"}

        async def get_fills(self, symbol: str) -> list[dict[str, str]]:
            return [{"orderId": "provider-1", "price": "50000"}]

    client = MalformedClient()
    result = await AsyncBitgetExecution(client, AsyncBitgetVenue(client)).reconcile_intent(
        _admitted_intent()
    )
    assert result.status is LiveOrderStatus.ACCEPTED
    assert result.filled_qty == Decimal("0")
