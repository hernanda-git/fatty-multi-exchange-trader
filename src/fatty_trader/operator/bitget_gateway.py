"""Synchronous, fail-closed Bitget gateway for authenticated operator commands.

The Telegram command service is synchronous.  This adapter owns the narrow bridge to
Bitget's asynchronous REST client; it refuses to run from an already-active event
loop instead of silently spawning background work with an unknown lifecycle.
"""

from __future__ import annotations

import asyncio
import inspect
from collections.abc import Callable, Coroutine, Mapping, Sequence
from contextlib import suppress
from decimal import Decimal, InvalidOperation
from typing import Any, Protocol
from uuid import UUID, uuid4

from fatty_trader.exchanges.bitget.client import BitgetApiError, BitgetUnknownResultError
from fatty_trader.exchanges.bitget.live import LiveIntentRecord, LiveIntentStoreProtocol
from fatty_trader.exchanges.bitget.metadata import find_contract, metadata_from_contract
from fatty_trader.exchanges.bitget.reconciliation_live import (
    NativeProtectionExpectation,
    confirm_native_protection,
)
from fatty_trader.execution.protection import ProtectionState
from fatty_trader.operator.health import normalize_account_snapshot
from fatty_trader.risk.sizing import round_price_to_tick, round_qty_to_step


class BitgetOperatorClient(Protocol):
    def get_ticker(self, symbol: str) -> Any: ...
    def get_account(self) -> Any: ...
    def get_all_positions(self) -> Any: ...
    def get_pending_orders(self, symbol: str | None = None) -> Any: ...
    def get_contracts(self) -> Any: ...
    def get_pending_plan_orders(self, symbol: str) -> Any: ...
    def modify_position_stop_loss(
        self, *, symbol: str, order_id: str, client_oid: str, trigger_price: str
    ) -> Any: ...
    def place_market_close(
        self, *, symbol: str, side: str, quantity: str, client_oid: str
    ) -> Any: ...
    def cancel_all_orders(self, symbol: str | None = None) -> Any: ...
    def cancel_order(self, *, symbol: str, order_id: str) -> Any: ...
    def place_position_tpsl(
        self,
        *,
        symbol: str,
        hold_side: str,
        quantity: str,
        stop_loss: str | None,
        take_profit: str | None,
    ) -> Any: ...
    def aclose(self) -> Any: ...


class PendingEntryExecution(Protocol):
    async def cancel_pending_entries(
        self, symbol: str, management_id: UUID, *, reconciliation_only: bool = False
    ) -> bool: ...


def _decimal(value: object, field: str) -> Decimal:
    try:
        return Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise ValueError(f"Bitget {field} is invalid") from exc


def _optional_decimal(value: object, field: str) -> Decimal | None:
    if value is None or str(value).strip() in {"", "0", "0.0"}:
        return None
    return _decimal(value, field)


def _rows(value: object, field: str) -> Sequence[Mapping[str, Any]]:
    if not isinstance(value, list) or not all(isinstance(row, Mapping) for row in value):
        raise ValueError(f"Bitget {field} response is invalid")
    return value


class BitgetOperatorGateway:
    """Provider adapter that exposes only sanitized operator DTOs.

    Every close persists its ``CLOSE`` intent before the reduce-only market POST.
    An ambiguous result remains ``reconciliation-pending``; it is never presented
    as a successful close.
    """

    def __init__(
        self,
        client: BitgetOperatorClient,
        intent_store: LiveIntentStoreProtocol,
        *,
        client_oid_factory: Callable[[], str] | None = None,
        entry_execution: PendingEntryExecution | None = None,
    ) -> None:
        self._client = client
        self._intent_store = intent_store
        self._entry_execution = entry_execution
        self._client_oid_factory = client_oid_factory or (lambda: f"operator-close-{uuid4().hex}")
        self._loop: asyncio.AbstractEventLoop | None = None
        self._closed = False

    def _run(self, value: Any) -> Any:
        if not inspect.isawaitable(value):
            return value
        if not isinstance(value, Coroutine):
            raise RuntimeError("operator gateway requires a coroutine provider client")
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            if self._closed:
                value.close()
                raise RuntimeError("operator gateway is closed") from None
            if self._loop is None:
                self._loop = asyncio.new_event_loop()
            return self._loop.run_until_complete(value)
        value.close()
        raise RuntimeError("synchronous operator gateway cannot run inside an active event loop")

    def close(self) -> None:
        """Close the async HTTP client on its owning loop."""
        if self._closed:
            return
        self._closed = True
        if self._loop is None:
            return
        try:
            self._loop.run_until_complete(self._client.aclose())
        finally:
            self._loop.close()

    def get_price(self, symbol: str) -> Decimal:
        payload = self._run(self._client.get_ticker(symbol.upper()))
        if not isinstance(payload, Mapping):
            raise ValueError("Bitget ticker response is invalid")
        return _decimal(payload.get("lastPr", payload.get("last")), "ticker price")

    def get_balance(self) -> Decimal:
        payload = self._run(self._client.get_account())
        if not isinstance(payload, Mapping):
            raise ValueError("Bitget account response is invalid")
        return _decimal(
            payload.get("available", payload.get("availableBalance")), "available balance"
        )

    def get_account_snapshot(self) -> dict[str, Any]:
        payload = self._run(self._client.get_account())
        if not isinstance(payload, Mapping):
            raise ValueError("Bitget account response is invalid")
        return normalize_account_snapshot(
            payload, environment=str(getattr(self._client, "environment", "UNKNOWN"))
        )

    def get_positions(self, symbol: str | None = None) -> list[dict[str, Any]]:
        payload = self._run(self._client.get_all_positions())
        expected_symbol = symbol.upper() if symbol else None
        positions: list[dict[str, Any]] = []
        for row in _rows(payload, "positions"):
            row_symbol = str(row.get("symbol", "")).upper()
            if expected_symbol is not None and row_symbol != expected_symbol:
                continue
            size = _decimal(row.get("total", row.get("size")), "position size")
            if not size.is_finite() or size < 0 or not row_symbol:
                raise ValueError("Bitget position quantity/symbol is invalid")
            if size == 0:
                continue
            hold_side = str(row.get("holdSide", row.get("side", ""))).lower()
            if hold_side not in {"long", "short"}:
                raise ValueError("Bitget position side is invalid")
            positions.append(
                {
                    "symbol": row_symbol,
                    "side": hold_side.upper(),
                    "size": size,
                    "entry": _decimal(
                        row.get("openPriceAvg", row.get("entryPrice", "0")), "position entry"
                    ),
                    "stop_loss": _optional_decimal(
                        row.get("stopLossTriggerPrice")
                        or row.get("presetStopLossPrice")
                        or row.get("stopLoss")
                        or row.get("stopLossPrice"),
                        "position stop loss",
                    ),
                    "take_profit": _optional_decimal(
                        row.get("stopSurplusTriggerPrice")
                        or row.get("presetStopSurplusPrice")
                        or row.get("takeProfit")
                        or row.get("takeProfitPrice"),
                        "position take profit",
                    ),
                    "mark": row.get("markPrice"),
                    "unrealized_pl": row.get("unrealizedPL"),
                    "leverage": row.get("leverage"),
                    "margin_mode": row.get("marginMode"),
                    "margin_used": row.get("marginSize", row.get("margin")),
                    "liquidation_price": row.get("liquidationPrice"),
                    "stop_loss_id": row.get("stopLossId"),
                    "take_profit_id": row.get("takeProfitId"),
                }
            )
        return positions

    def get_orders(self, symbol: str | None = None) -> list[dict[str, Any]]:
        payload = self._run(self._client.get_pending_orders(symbol.upper() if symbol else None))
        orders: list[dict[str, Any]] = []
        for row in _rows(payload, "orders"):
            side = str(row.get("side", "")).upper()
            if side not in {"BUY", "SELL"}:
                raise ValueError("Bitget order side is invalid")
            orders.append(
                {
                    "symbol": str(row.get("symbol", "")).upper(),
                    "order_id": str(row.get("orderId", "")),
                    "side": side,
                    "price": _decimal(row.get("price", "0"), "order price"),
                    "size": _decimal(row.get("size", "0"), "order size"),
                    "role": str(row.get("role", row.get("orderType", "ORDER"))).upper(),
                    "state": str(row.get("status", row.get("state", "UNKNOWN"))).upper(),
                }
            )
        return orders

    def close_position(self, target: str) -> dict[str, Any]:
        if target.startswith("position_id="):
            raise ValueError("Bitget close requires a symbol")
        symbol = target.upper()
        positions = self.get_positions(symbol)
        if not positions:
            return {"closed": symbol, "state": "not-open"}
        if len(positions) != 1:
            raise ValueError("Bitget close target resolves to multiple positions")
        position = positions[0]
        close_side = "SELL" if position["side"] == "LONG" else "BUY"
        client_oid = self._client_oid_factory()
        intent = LiveIntentRecord(
            exchange="bitget",
            client_oid=client_oid,
            symbol=symbol,
            side=close_side,
            role="CLOSE",
            state="requested",
            requested_qty=position["size"],
        )
        self._intent_store.save(intent)
        lifecycle = getattr(self._intent_store, "verified_close_lifecycle", None)
        if lifecycle is not None:
            lifecycle.bind_requested_close(self._client, client_oid)
        try:
            submitted = self._run(
                self._client.place_market_close(
                    symbol=symbol,
                    side=close_side,
                    quantity=str(position["size"]),
                    client_oid=client_oid,
                )
            )
        except (BitgetUnknownResultError, TimeoutError):
            intent.state = "unknown"
            self._intent_store.update(intent)
            return {"closed": symbol, "state": "reconciliation-pending"}
        if not isinstance(submitted, Mapping):
            intent.state = "unknown"
            self._intent_store.update(intent)
            return {"closed": symbol, "state": "reconciliation-pending"}
        order_id = submitted.get("orderId")
        if order_id is not None:
            intent.provider_order_id = str(order_id)
        self._intent_store.update(intent)
        if self.get_positions(symbol):
            return {"closed": symbol, "state": "reconciliation-pending"}
        intent.state = "reconciled"
        intent.filled_qty = position["size"]
        self._intent_store.update(intent)
        return {"closed": symbol, "state": "closed"}

    def cancel_pending_entries(
        self, symbol: str, management_id: UUID, *, reconciliation_only: bool = False
    ) -> bool:
        """Cancel only durable bot entry legs, never symbol-wide/protective orders.

        The entry execution adapter owns the intent-first cancellation fence and
        terminal provider readback. Missing wiring is not evidence of no orders.
        """
        from fatty_trader.execution.source_management import SourceManagementReconciliationPending

        if self._entry_execution is None:
            raise SourceManagementReconciliationPending("owned entry cancellation is not wired")
        try:
            result = self._run(
                self._entry_execution.cancel_pending_entries(
                    symbol.upper(), management_id, reconciliation_only=True
                )
                if reconciliation_only
                else self._entry_execution.cancel_pending_entries(symbol.upper(), management_id)
            )
        except (BitgetUnknownResultError, TimeoutError) as exc:
            raise SourceManagementReconciliationPending(
                "owned entry cancellation result is unknown"
            ) from exc
        return result is True

    def close_reduce_only(
        self, *, symbol: str, side: str, quantity: Decimal, client_oid: str
    ) -> None:
        """Intent-first partial close used by durable source-management execution."""
        from fatty_trader.execution.source_management import SourceManagementReconciliationPending

        if self._intent_store.get(client_oid) is not None:
            raise SourceManagementReconciliationPending(
                "existing close intent requires reconciliation"
            )
        intent = LiveIntentRecord(
            "bitget", client_oid, symbol, side, "CLOSE", "requested", quantity
        )
        self._intent_store.save(intent)
        lifecycle = getattr(self._intent_store, "verified_close_lifecycle", None)
        if lifecycle is not None and not lifecycle.bind_requested_close(self._client, client_oid):
            raise SourceManagementReconciliationPending(
                "exact close ownership binding is unconfirmed"
            )
        try:
            submitted = self._run(
                self._client.place_market_close(
                    symbol=symbol, side=side, quantity=str(quantity), client_oid=client_oid
                )
            )
        except (BitgetUnknownResultError, TimeoutError) as exc:
            intent.state = "unknown"
            self._intent_store.update(intent)
            raise SourceManagementReconciliationPending("close result is unknown") from exc
        if not isinstance(submitted, Mapping):
            intent.state = "unknown"
            self._intent_store.update(intent)
            raise SourceManagementReconciliationPending("close acknowledgement is invalid")
        if submitted.get("orderId") is not None:
            intent.provider_order_id = str(submitted["orderId"])
        intent.state = "submitted"
        self._intent_store.update(intent)
        if lifecycle is not None and hasattr(lifecycle, "reconcile"):
            import time

            for _ in range(5):
                self._run(lifecycle.reconcile(self._client))
                rechecked = self._intent_store.get(client_oid)
                if rechecked is not None and rechecked.state in {"filled", "reconciled"}:
                    break
                time.sleep(0.2)

    def normalize_tp1_close_quantity(self, symbol: str, quantity: Decimal) -> Decimal:
        """Floor the existing half policy to lot steps; never close the residual."""
        metadata = self._symbol_metadata(symbol)
        if not quantity.is_finite() or quantity <= 0:
            raise ValueError("TP1 position quantity is invalid")
        close = round_qty_to_step(quantity / Decimal("2"), metadata.size_step)
        residual = quantity - close
        if (
            close < metadata.min_order_qty
            or residual < metadata.size_step
            or residual % metadata.size_step != 0
            or (metadata.max_market_order_qty is not None and close > metadata.max_market_order_qty)
        ):
            raise ValueError("TP1 half close cannot preserve a nonzero lot-safe residual")
        return close

    def _symbol_metadata(self, symbol: str) -> Any:
        contracts = [
            dict(row) for row in _rows(self._run(self._client.get_contracts()), "contracts")
        ]
        matching = [
            row for row in contracts if str(row.get("symbol", "")).upper() == symbol.upper()
        ]
        if len(matching) != 1:
            raise ValueError("Bitget contract must resolve uniquely")
        return metadata_from_contract(find_contract(matching, symbol))

    def _confirm_stop_protection(
        self, expectation: NativeProtectionExpectation, *, plans: Any = None
    ) -> bool:
        positions = self._run(self._client.get_all_positions())
        rows = [
            dict(row)
            for row in _rows(positions, "positions")
            if str(row.get("symbol", "")).upper() == expectation.symbol
        ]
        pending = (
            self._run(self._client.get_pending_plan_orders(expectation.symbol))
            if plans is None
            else plans
        )

        async def read_position() -> Any:
            return rows

        async def read_plans() -> Any:
            return pending

        report = self._run(
            confirm_native_protection(read_position, read_plans, expectation=expectation)
        )
        return bool(report.state == ProtectionState.VENUE_PROTECTED)

    def _native_plan_client_oid(self, root: LiveIntentRecord, role: str) -> str:
        candidate = self._intent_store.get(root.client_oid + ("-sl" if role == "SL" else "-tp"))
        if (
            candidate is not None
            and candidate.role == role
            and candidate.protection_root_oid == root.client_oid
        ):
            return candidate.client_oid
        return root.client_oid

    def _reconcile_stop_intent(self, intent: LiveIntentRecord) -> None:
        from fatty_trader.execution.source_management import SourceManagementReconciliationPending

        root = self._intent_store.get(intent.stop_mutation_root_oid or "")
        if (
            intent.role != "SL"
            or root is None
            or root.role != "ENTRY"
            or not intent.provider_order_id
            or bool(intent.planned_take_profits) != bool(intent.stop_mutation_take_profit_id)
            or intent.planned_stop_loss is None
            or intent.planned_take_profits is None
        ):
            raise SourceManagementReconciliationPending("stop mutation ownership is unconfirmed")
        expectation = NativeProtectionExpectation(
            symbol=intent.symbol,
            hold_side="long" if intent.side == "SELL" else "short",
            quantity=intent.requested_qty,
            stop_loss=intent.planned_stop_loss,
            take_profit=intent.planned_take_profits[0] if intent.planned_take_profits else None,
            stop_loss_client_oid=self._native_plan_client_oid(root, "SL"),
            take_profit_client_oid=self._native_plan_client_oid(root, "TP"),
            stop_loss_provider_order_id=intent.provider_order_id,
            take_profit_provider_order_id=intent.stop_mutation_take_profit_id,
        )
        try:
            confirmed = self._confirm_stop_protection(expectation)
        except Exception as exc:
            raise SourceManagementReconciliationPending("stop-loss readback failed") from exc
        if not confirmed:
            raise SourceManagementReconciliationPending("stop-loss readback is unconfirmed")
        self._intent_store.update_active_stop(
            intent.symbol, root.client_oid, intent.planned_stop_loss, intent.client_oid
        )
        intent.state = "reconciled"
        self._intent_store.update(intent)
        self._sync_local_management_levels(root, intent)

    def _sync_local_management_levels(
        self, root: LiveIntentRecord, intent: LiveIntentRecord
    ) -> None:
        """Keep the local price lane on the stop/residual the venue now holds.

        A source-managed stop move (TP1 booking or SL to entry) is only complete
        when the fallback registration follows: otherwise the local lane would
        close the remaining position at the previous trigger. Only a close-capable
        row (proven epoch + environment) moves; an absent/legacy row is a no-op.
        A registry failure parks the update for a GET-only retry.
        """
        from fatty_trader.execution.bitget_fallback_protection import update_fallback_levels
        from fatty_trader.execution.source_management import SourceManagementReconciliationPending

        if intent.planned_stop_loss is None or intent.requested_qty <= 0:
            raise SourceManagementReconciliationPending("managed stop levels are incomplete")
        try:
            update_fallback_levels(
                position_key=root.client_oid,
                stop_loss=intent.planned_stop_loss,
                quantity=intent.requested_qty,
                environment=getattr(self._client, "environment", None),
            )
        except Exception as exc:  # noqa: BLE001 - the retry repeats only GET readbacks
            raise SourceManagementReconciliationPending("local lane level sync failed") from exc

    def reconcile_stop_loss(self, client_oid: str) -> None:
        """Recover a previous management claim using GET evidence only."""
        from fatty_trader.execution.source_management import SourceManagementReconciliationPending

        intent = self._intent_store.get(client_oid)
        if intent is None:
            raise SourceManagementReconciliationPending("claimed stop intent is not available")
        self._reconcile_stop_intent(intent)

    def replace_stop_loss(
        self,
        *,
        symbol: str,
        side: str,
        quantity: Decimal,
        stop_loss: Decimal,
        client_oid: str,
    ) -> None:
        """Modify one owned position SL in place, preserving the original full TP."""
        from fatty_trader.execution.source_management import SourceManagementReconciliationPending

        existing = self._intent_store.get(client_oid)
        if existing is not None:
            if existing.symbol != symbol.upper() or existing.side != (
                "SELL" if side == "LONG" else "BUY"
            ):
                raise SourceManagementReconciliationPending("stop mutation intent conflicts")
            self._reconcile_stop_intent(existing)
            return
        symbol = symbol.upper()
        if side not in {"LONG", "SHORT"} or not stop_loss.is_finite() or stop_loss <= 0:
            raise ValueError("stop-loss request is invalid")
        normalized_stop = round_price_to_tick(stop_loss, self._symbol_metadata(symbol).price_tick)
        positions = self.get_positions(symbol)
        if len(positions) != 1 or positions[0]["side"] != side or positions[0]["size"] != quantity:
            raise ValueError("Bitget position changed before stop-loss modification")
        position = positions[0]
        mark = _optional_decimal(position.get("mark"), "position mark price")
        if mark is not None and mark > 0:
            if side == "LONG" and normalized_stop >= mark:
                raise SourceManagementReconciliationPending(
                    f"mark price {mark} is at or below stop {normalized_stop}"
                )
            if side == "SHORT" and normalized_stop <= mark:
                raise SourceManagementReconciliationPending(
                    f"mark price {mark} is at or above stop {normalized_stop}"
                )
        sl_id = str(position["stop_loss_id"] or "").strip()
        tp_id = str(position["take_profit_id"] or "").strip() or None
        if not sl_id:
            raise ValueError("owned native SL identity is required")
        pending = self._run(self._client.get_pending_plan_orders(symbol))
        plans = [dict(row) for row in _rows(pending, "pending protection")]
        candidates = [
            row
            for row in plans
            if str(row.get("orderId", row.get("planOrderId", row.get("id", "")))) == sl_id
            and str(row.get("planType", row.get("type", ""))).lower() == "pos_loss"
        ]
        if len(candidates) != 1:
            raise ValueError("native SL plan was not found uniquely")
        plan = candidates[0]
        root_oid = str(
            plan.get("stopLossClientOid")
            or plan.get("clientOid")
            or plan.get("clientOrderId")
            or ""
        ).strip()
        root = self._intent_store.get(root_oid)
        plan_client_oid = root_oid
        if root is not None and root.role == "SL" and root.protection_root_oid:
            root_oid = root.protection_root_oid
            root = self._intent_store.get(root_oid)
        if (
            root is None
            or root.role != "ENTRY"
            or root.symbol.upper() != symbol
            or root.side.upper() not in ({"BUY", "LONG"} if side == "LONG" else {"SELL", "SHORT"})
            or root.planned_stop_loss is None
        ):
            # A position opened outside the dispatcher has no bot-owned ENTRY root.
            # Say so precisely: the operator has to manage it by hand, and this text
            # is the only thing that tells them why the instruction was refused.
            # A limit entry is still a bot-owned ENTRY, and a target-less signal is
            # still owned, so neither may be rejected here.
            raise ValueError(f"position-not-owned:{plan_client_oid or 'unknown'}")
        remaining_owned = self._intent_store.remaining_owned_quantity(root_oid)
        if remaining_owned != quantity:
            lifecycle = getattr(self._intent_store, "verified_close_lifecycle", None)
            if lifecycle is not None and hasattr(lifecycle, "reconcile"):
                self._run(lifecycle.reconcile(self._client))
                with suppress(Exception):
                    remaining_owned = self._intent_store.remaining_owned_quantity(root_oid)
        if remaining_owned != quantity:
            raise ValueError("native SL quantity does not match the live residual")
        old_stop = root.active_stop_loss_price or root.planned_stop_loss
        venue_stop = position.get("stop_loss")
        if isinstance(venue_stop, Decimal) and venue_stop > 0:
            old_stop = venue_stop
        if (side == "LONG" and normalized_stop < old_stop) or (
            side == "SHORT" and normalized_stop > old_stop
        ):
            # Tick rounding happens above this point; re-check the normalized
            # price so a rounded target can never widen the venue stop.
            raise ValueError("stop modification would widen the current venue stop")
        expectation = NativeProtectionExpectation(
            symbol=symbol,
            hold_side=side.lower(),
            quantity=quantity,
            stop_loss=old_stop,
            take_profit=(
                root.active_take_profit_price
                or (root.planned_take_profits[0] if root.planned_take_profits else None)
            ),
            stop_loss_client_oid=plan_client_oid,
            take_profit_client_oid=self._native_plan_client_oid(root, "TP"),
            stop_loss_provider_order_id=sl_id,
            take_profit_provider_order_id=tp_id,
        )
        if not self._confirm_stop_protection(expectation, plans=pending):
            raise ValueError("owned native protection strict pre-readback failed")
        intent = LiveIntentRecord(
            "bitget",
            client_oid,
            symbol,
            "SELL" if side == "LONG" else "BUY",
            "SL",
            "requested",
            quantity,
            provider_order_id=sl_id,
            planned_stop_loss=normalized_stop,
            planned_take_profits=(root.active_take_profit_price,)
            if root.active_take_profit_price
            else root.planned_take_profits,
            stop_mutation_root_oid=root_oid,
            stop_mutation_take_profit_id=tp_id,
        )
        if not self._intent_store.claim(intent):
            previous = self._intent_store.get(client_oid)
            if previous is None:
                raise SourceManagementReconciliationPending("stop intent claim was lost")
            self._reconcile_stop_intent(previous)
            return
        try:
            submitted = self._run(
                self._client.modify_position_stop_loss(
                    symbol=symbol,
                    order_id=sl_id,
                    client_oid=plan_client_oid,
                    trigger_price=str(normalized_stop),
                )
            )
        except BitgetApiError as exc:
            if isinstance(exc, BitgetUnknownResultError):
                intent.state = "unknown"
                self._intent_store.update(intent)
                raise SourceManagementReconciliationPending(
                    "stop modification result is unknown"
                ) from exc
            intent.state = "rejected"
            self._intent_store.update(intent)
            raise ValueError(f"Bitget rejected stop modification: {exc}") from exc
        except Exception as exc:
            intent.state = "unknown"
            self._intent_store.update(intent)
            raise SourceManagementReconciliationPending(
                "stop modification result is unknown"
            ) from exc
        if (
            not isinstance(submitted, Mapping)
            or str(submitted.get("orderId") or "") != sl_id
            or str(submitted.get("clientOid") or "") != plan_client_oid
        ):
            intent.state = "unknown"
            self._intent_store.update(intent)
            raise SourceManagementReconciliationPending(
                "stop modification acknowledgement is invalid"
            )
        intent.state = "acknowledged"
        self._intent_store.update(intent)
        self._reconcile_stop_intent(intent)
