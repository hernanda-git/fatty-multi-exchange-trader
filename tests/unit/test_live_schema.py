"""Durable live-trading schema + migrations (Plan Task 3, TDD).

Fresh-schema test: INITIAL + LIVE applied from scratch exposes every live table.
Migration tests: real PostgreSQL, isolated per-test schemas. INITIAL applied
(simulating the deployed DB), rows inserted, then migrations run — data must
survive and new tables must appear. SQLite is only used for fresh-schema checks.
"""

from __future__ import annotations

import os
import sqlite3
from collections.abc import Iterator
from typing import Any
from uuid import uuid4

import pytest


@pytest.fixture
def postgres_db() -> Iterator[Any]:
    """Run migrations unmodified in a unique, disposable PostgreSQL schema."""
    dsn = os.environ.get("FATTY_TEST_POSTGRES_DSN")
    if not dsn:
        pytest.skip("set FATTY_TEST_POSTGRES_DSN to run PostgreSQL migration proofs")
    psycopg = pytest.importorskip("psycopg")
    schema = f"fatty_live_schema_{uuid4().hex}"
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute(psycopg.sql.SQL("CREATE SCHEMA {}").format(psycopg.sql.Identifier(schema)))
        try:
            conn.execute(
                psycopg.sql.SQL("SET search_path TO {}").format(psycopg.sql.Identifier(schema))
            )
            # Migration SQL uses SAVEPOINTs and therefore requires a transaction.
            conn.autocommit = False
            yield conn
        finally:
            conn.rollback()
            conn.autocommit = True
            conn.execute("SET search_path TO public")
            conn.execute(
                psycopg.sql.SQL("DROP SCHEMA {} CASCADE").format(psycopg.sql.Identifier(schema))
            )


class SqliteCursorAdapter:
    """Adapt sqlite3 to the (execute/fetchall) cursor protocols in storage.

    Two sqlite-only shims, both confined to tests: multi-statement scripts go
    through ``executescript``, and the frozen v0 DDL's Postgres
    ``DEFAULT now()`` is rewritten to ``DEFAULT CURRENT_TIMESTAMP``
    (production DDL is untouched).
    """

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn
        self._cur = conn.cursor()

    def execute(self, statement: str) -> object:
        script = statement.replace("DEFAULT now()", "DEFAULT CURRENT_TIMESTAMP")
        # PostgreSQL can replace named CHECK constraints in-place. SQLite has
        # no ALTER CONSTRAINT syntax; fresh v1 DDL already carries the widened
        # constraints, so this test-only adapter can safely model those DDLs
        # as no-ops while exercising migration bookkeeping and row retention.
        if script.lstrip().startswith("ALTER TABLE live_order_intents") and "CONSTRAINT" in script:
            return None
        if "venue_kill_switches" in script and "bitget_kill_switch_alert_only" in script:
            return None
        parts = [part.strip() for part in script.split(";") if part.strip()]
        if len(parts) > 1:
            self._conn.executescript(script)
        else:
            self._cur.execute(script)
        return None

    def fetchall(self) -> list[Any]:
        return self._cur.fetchall()


def make_db() -> tuple[sqlite3.Connection, SqliteCursorAdapter]:
    conn = sqlite3.connect(":memory:")
    return conn, SqliteCursorAdapter(conn)


def table_names(conn: sqlite3.Connection) -> set[str]:
    rows = conn.execute("SELECT name FROM sqlite_master WHERE type IN ('table', 'view')").fetchall()
    return {row[0] for row in rows}


def column_names(conn: sqlite3.Connection, table: str) -> set[str]:
    return {row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}


LIVE_TABLES = {
    "live_order_intents",
    "fills",
    "balance_snapshots",
    "position_snapshots",
    "protection_states",
    "reconciliation_state",
}


def test_fresh_schema_contains_all_live_tables() -> None:
    from fatty_trader.storage.schema import apply_initial_schema, apply_live_schema

    conn, cur = make_db()
    try:
        apply_initial_schema(cur)
        apply_live_schema(cur)
        names = table_names(conn)
        assert names >= LIVE_TABLES, f"missing: {LIVE_TABLES - names}"
    finally:
        conn.close()


def test_live_order_intents_columns_and_constraints() -> None:
    from fatty_trader.storage.schema import LIVE_SCHEMA_SQL, apply_live_schema

    for col in (
        "exchange",
        "client_order_id",
        "provider_order_id",
        "symbol",
        "side",
        "role",
        "requested_qty",
        "acknowledged_qty",
        "filled_qty",
        "requested_price",
        "acknowledged_price",
        "filled_price",
        "leverage",
        "margin_mode",
        "state",
    ):
        assert col in LIVE_SCHEMA_SQL, f"live_order_intents missing column {col}"
    assert "UNIQUE (exchange, client_order_id)" in LIVE_SCHEMA_SQL
    assert "UNIQUE (exchange, provider_order_id)" in LIVE_SCHEMA_SQL
    for state in (
        "requested",
        "acknowledged",
        "submitted",
        "partially_filled",
        "filled",
        "cancelled",
        "rejected",
        "unknown",
        "reconciled",
    ):
        assert state in LIVE_SCHEMA_SQL, f"state {state!r} not in live schema"

    conn, cur = make_db()
    try:
        apply_live_schema(cur)
        assert {
            "exchange",
            "client_order_id",
            "provider_order_id",
            "symbol",
            "side",
            "role",
            "requested_qty",
            "filled_qty",
            "leverage",
            "margin_mode",
            "state",
        } <= column_names(conn, "live_order_intents")
    finally:
        conn.close()


def test_live_schema_supports_fills_balances_positions_protection_reconcile() -> None:
    from fatty_trader.storage.schema import LIVE_SCHEMA_SQL, apply_live_schema

    for col in ("price", "quantity", "fee", "fee_ccy", "realized_pnl"):
        assert col in LIVE_SCHEMA_SQL, f"fills missing column {col}"
    for col in ("total_balance", "available_balance", "equity", "margin_coin", "captured_at"):
        assert col in LIVE_SCHEMA_SQL, f"balance_snapshots missing column {col}"
    for col in (
        "symbol",
        "side",
        "size",
        "entry_price",
        "mark_price",
        "liquidation_price",
        "leverage",
        "margin_mode",
        "unrealized_pnl",
        "captured_at",
    ):
        assert col in LIVE_SCHEMA_SQL, f"position_snapshots missing column {col}"
    for col in ("sl_order_id", "tp_order_id", "state", "updated_at"):
        assert col in LIVE_SCHEMA_SQL, f"protection_states missing column {col}"
    for col in ("last_run_at", "last_success_at", "mismatch_count"):
        assert col in LIVE_SCHEMA_SQL, f"reconciliation_state missing column {col}"

    conn, cur = make_db()
    try:
        apply_live_schema(cur)
        names = table_names(conn)
        assert names >= LIVE_TABLES
        assert {"price", "quantity", "fee", "realized_pnl"} <= column_names(conn, "fills")
        assert {"total_balance", "available_balance", "equity"} <= column_names(
            conn, "balance_snapshots"
        )
    finally:
        conn.close()


def test_order_intent_state_validator() -> None:
    from fatty_trader.storage.schema import ORDER_INTENT_STATES, validate_order_intent_state

    assert {
        "requested",
        "acknowledged",
        "submitted",
        "partially_filled",
        "filled",
        "cancelled",
        "rejected",
        "unknown",
        "reconciled",
    } == ORDER_INTENT_STATES
    for state in ORDER_INTENT_STATES:
        assert validate_order_intent_state(state) == state
    for bad in ("QUEUED", "", "FILLED", "pending"):
        try:
            validate_order_intent_state(bad)
        except ValueError:
            continue
        raise AssertionError(f"expected ValueError for {bad!r}")


def test_live_schema_accepts_every_state_and_role_written_by_runtime() -> None:
    """Durable storage must accept the exact values runtime persists."""
    from fatty_trader.storage.schema import (
        ORDER_INTENT_ROLES,
        ORDER_INTENT_STATES,
        apply_live_schema,
    )

    assert {"partially_filled", "submitted"} <= ORDER_INTENT_STATES
    assert "EMERGENCY_CLOSE" in ORDER_INTENT_ROLES

    conn, cur = make_db()
    try:
        apply_live_schema(cur)
        for index, state in enumerate(ORDER_INTENT_STATES):
            for role in ORDER_INTENT_ROLES:
                conn.execute(
                    "INSERT INTO live_order_intents (id, exchange, client_order_id, symbol, "
                    "side, role, state, requested_qty) VALUES (?, 'bitget', ?, 'BTCUSDT', "
                    "'BUY', ?, ?, 1)",
                    (f"{index}-{role}", f"intent-{index}-{role}", role, state),
                )
    finally:
        conn.close()


def test_unique_client_order_id_per_exchange_enforced() -> None:
    import sqlite3 as _sqlite3

    from fatty_trader.storage.schema import apply_live_schema

    conn, cur = make_db()
    try:
        apply_live_schema(cur)
        conn.execute(
            "INSERT INTO live_order_intents (id, exchange, client_order_id, symbol, side,"
            " role, state, requested_qty) VALUES ('a', 'binance', 'c1', 'BTCUSDT', 'BUY',"
            " 'ENTRY', 'requested', 1)"
        )
        try:
            conn.execute(
                "INSERT INTO live_order_intents (id, exchange, client_order_id, symbol, side,"
                " role, state, requested_qty) VALUES ('b', 'binance', 'c1', 'BTCUSDT', 'BUY',"
                " 'ENTRY', 'requested', 1)"
            )
        except _sqlite3.IntegrityError:
            pass
        else:
            raise AssertionError("duplicate (exchange, client_order_id) was accepted")
        # Same client id on the other exchange is fine.
        conn.execute(
            "INSERT INTO live_order_intents (id, exchange, client_order_id, symbol, side,"
            " role, state, requested_qty) VALUES ('c', 'bitget', 'c1', 'BTCUSDT', 'BUY',"
            " 'ENTRY', 'requested', 1)"
        )
    finally:
        conn.close()


def test_provider_order_id_unique_where_present_nulls_allowed() -> None:
    import sqlite3 as _sqlite3

    from fatty_trader.storage.schema import apply_live_schema

    conn, cur = make_db()
    try:
        apply_live_schema(cur)
        conn.execute(
            "INSERT INTO live_order_intents (id, exchange, client_order_id, symbol, side,"
            " role, state, requested_qty) VALUES ('a', 'binance', 'c1', 'BTCUSDT', 'BUY',"
            " 'ENTRY', 'requested', 1)"
        )
        conn.execute(
            "INSERT INTO live_order_intents (id, exchange, client_order_id, symbol, side,"
            " role, state, requested_qty) VALUES ('b', 'binance', 'c2', 'BTCUSDT', 'BUY',"
            " 'ENTRY', 'requested', 1)"
        )
        conn.execute("UPDATE live_order_intents SET provider_order_id = 'p1' WHERE id = 'a'")
        try:
            conn.execute("UPDATE live_order_intents SET provider_order_id = 'p1' WHERE id = 'b'")
        except _sqlite3.IntegrityError:
            pass
        else:
            raise AssertionError("duplicate (exchange, provider_order_id) was accepted")
    finally:
        conn.close()


def test_invalid_intent_state_rejected_by_check_constraint() -> None:
    import sqlite3 as _sqlite3

    from fatty_trader.storage.schema import apply_live_schema

    conn, cur = make_db()
    try:
        apply_live_schema(cur)
        try:
            conn.execute(
                "INSERT INTO live_order_intents (id, exchange, client_order_id, symbol, side,"
                " role, state, requested_qty) VALUES ('a', 'binance', 'c1', 'BTCUSDT', 'BUY',"
                " 'ENTRY', 'BOGUS', 1)"
            )
        except _sqlite3.IntegrityError:
            pass
        else:
            raise AssertionError("invalid intent state was accepted")
    finally:
        conn.close()


def test_migration_from_deployed_schema_preserves_data(postgres_db: Any) -> None:
    from fatty_trader.storage.migrations import apply_migrations
    from fatty_trader.storage.schema import apply_initial_schema

    conn = postgres_db
    with conn.cursor() as cur:
        apply_initial_schema(cur)  # what is currently deployed
        conn.execute(
            "INSERT INTO telegram_messages (id, channel_id, message_id, revision_hash,"
            " raw_text, intake_state) VALUES ('11111111-1111-1111-1111-111111111111', 1, 2,"
            " 'ab', 'hello', 'RECEIVED')"
        )
        conn.execute(
            "INSERT INTO orders (id, exchange, client_order_id, role, state)"
            " VALUES ('22222222-2222-2222-2222-222222222222', 'binance', 'keep-me',"
            " 'ENTRY', 'requested')"
        )
        orders_before = conn.execute("SELECT * FROM orders").fetchall()
        messages_before = conn.execute(
            "SELECT row_to_json(telegram_messages) FROM telegram_messages"
        ).fetchone()[0]
        conn.commit()
        applied = apply_migrations(cur)
        conn.commit()
        assert conn.execute("SELECT * FROM orders").fetchall() == orders_before
        messages_after = conn.execute(
            "SELECT row_to_json(telegram_messages) FROM telegram_messages"
        ).fetchone()[0]
        # Additive migrations introduce metadata; every original field survives.
        assert {key: messages_after[key] for key in messages_before} == messages_before
        assert applied, "expected pending migrations to be applied"
        names = {
            row[0]
            for row in conn.execute(
                "SELECT table_name FROM information_schema.tables "
                "WHERE table_schema = current_schema()"
            ).fetchall()
        }
        assert names >= LIVE_TABLES, f"missing after migrate: {LIVE_TABLES - names}"
        kept = conn.execute(
            "SELECT client_order_id FROM orders WHERE exchange = 'binance'"
        ).fetchall()
        assert kept == [("keep-me",)]
        msgs = conn.execute("SELECT COUNT(*) FROM telegram_messages").fetchone()
        assert msgs == (1,)


def test_migrations_are_idempotent_and_pending_only(postgres_db: Any) -> None:
    from fatty_trader.storage.migrations import MIGRATIONS, apply_migrations
    from fatty_trader.storage.schema import apply_initial_schema

    assert [v for v, _ in MIGRATIONS] == sorted(v for v, _ in MIGRATIONS)
    assert MIGRATIONS[0][0] >= 1

    conn = postgres_db
    with conn.cursor() as cur:
        apply_initial_schema(cur)
        first = apply_migrations(cur)
        assert first == [v for v, _ in MIGRATIONS]
        # New live row written between committed runs must survive the second run.
        conn.execute(
            "INSERT INTO live_order_intents (id, exchange, client_order_id, symbol, side,"
            " role, state, requested_qty) VALUES "
            "('33333333-3333-3333-3333-333333333333', 'binance', 'c1', 'BTCUSDT', 'BUY',"
            " 'ENTRY', 'requested', 1)"
        )
        live_before = conn.execute("SELECT * FROM live_order_intents").fetchall()
        ledger_before = conn.execute(
            "SELECT version, applied_at FROM schema_migrations ORDER BY version"
        ).fetchall()
        conn.commit()
        second = apply_migrations(cur)
        conn.commit()
        assert conn.execute("SELECT * FROM live_order_intents").fetchall() == live_before
        assert (
            conn.execute(
                "SELECT version, applied_at FROM schema_migrations ORDER BY version"
            ).fetchall()
            == ledger_before
        )
        assert second == []
        kept = conn.execute(
            "SELECT COUNT(*) FROM live_order_intents WHERE client_order_id = 'c1'"
        ).fetchone()
        assert kept == (1,)
        versions = conn.execute("SELECT version FROM schema_migrations ORDER BY version").fetchall()
        assert [row[0] for row in versions] == [v for v, _ in MIGRATIONS]


def test_stop_only_native_plan_is_distinct_from_missing_plan(postgres_db: Any) -> None:
    from fatty_trader.storage.migrations import apply_migrations
    from fatty_trader.storage.schema import apply_initial_schema

    conn = postgres_db
    with conn.cursor() as cur:
        apply_initial_schema(cur)
        apply_migrations(cur)
    conn.execute(
        "INSERT INTO live_order_intents (id, exchange, client_order_id, symbol, side, role,"
        " state, requested_qty, planned_stop_loss, planned_take_profits)"
        " VALUES (%s, 'bitget', 'stop-only', 'BTCUSDT', 'BUY', 'ENTRY', 'requested', 1,"
        " 59067, '[]'::jsonb)",
        (uuid4(),),
    )
    assert conn.execute(
        "SELECT planned_take_profits FROM live_order_intents WHERE client_order_id='stop-only'"
    ).fetchone() == ([],)
    with pytest.raises(Exception, match="intent_protection_plan_pair"), conn.transaction():
        conn.execute(
            "UPDATE live_order_intents SET planned_take_profits=NULL"
            " WHERE client_order_id='stop-only'"
        )
