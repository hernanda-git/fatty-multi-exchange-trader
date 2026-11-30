# ruff: noqa: E501
"""Versioned, additive, idempotent migrations for durable trading state.

Convention: ``MIGRATIONS`` is an append-only list of ``(version, sql)``
tuples with strictly increasing versions starting at 1. Version 0 is the
frozen ``INITIAL_SCHEMA_SQL`` that is already deployed. Each migration SQL
must be additive (``CREATE TABLE IF NOT EXISTS`` /
``CREATE UNIQUE INDEX IF NOT EXISTS``; future column additions via a
PostgreSQL ``DO`` block that checks ``information_schema`` first, or via the
per-statement tolerate-already-exists handling in :func:`apply_migrations`)
and must never drop tables, columns, or data.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import Any, Final, Protocol

from fatty_trader.console.schema import CONSOLE_SCHEMA_SQL
from fatty_trader.console.web_push_schema import WEB_PUSH_SCHEMA_SQL
from fatty_trader.storage.bitget_baseline_schema import BITGET_BASELINE_SCHEMA_SQL
from fatty_trader.storage.fallback_schema import FALLBACK_OWNERSHIP_SCHEMA_SQL
from fatty_trader.storage.intake_schema import INTAKE_COVERAGE_SCHEMA_SQL
from fatty_trader.storage.schema import (
    ADMISSION_CONSTRAINTS_SCHEMA_SQL,
    BITGET_DISPATCH_SCHEMA_SQL,
    DURABLE_ADMISSION_SCHEMA_SQL,
    LIVE_SCHEMA_SQL,
)
from fatty_trader.storage.verified_close_schema import VERIFIED_CLOSE_SCHEMA_SQL
from fatty_trader.storage.worker_privileges import WORKER_PRIVILEGES_SQL


class MigrationCursor(Protocol):
    def execute(self, statement: str) -> object: ...
    def fetchall(self) -> Sequence[object]: ...


SCHEMA_MIGRATIONS_SQL: Final = """
CREATE TABLE IF NOT EXISTS schema_migrations (
    version INTEGER PRIMARY KEY,
    applied_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
);
"""

PAPER_KAKA_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS paper_kaka_trades (
    id UUID PRIMARY KEY,
    source_message_id BIGINT NOT NULL UNIQUE,
    symbol TEXT NOT NULL,
    side TEXT NOT NULL CHECK (side IN ('LONG','SHORT')),
    entry_price NUMERIC NOT NULL,
    stop_loss NUMERIC NOT NULL,
    take_profit NUMERIC,
    dca_level NUMERIC,
    notional_usdt NUMERIC NOT NULL,
    margin_usdt NUMERIC NOT NULL,
    leverage INT NOT NULL,
    legs INT NOT NULL DEFAULT 1,
    state TEXT NOT NULL CHECK (state IN ('open','closed','cancelled')),
    close_price NUMERIC,
    close_reason TEXT,
    realized_pnl_usdt NUMERIC,
    opened_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    closed_at TIMESTAMPTZ
);

CREATE INDEX IF NOT EXISTS paper_kaka_trades_open_symbol
    ON paper_kaka_trades (symbol) WHERE state = 'open';

CREATE TABLE IF NOT EXISTS paper_kaka_events (
    id UUID PRIMARY KEY,
    trade_id UUID REFERENCES paper_kaka_trades(id),
    source_message_id BIGINT NOT NULL,
    event_type TEXT NOT NULL,
    parse_path TEXT NOT NULL,
    parsed_json JSONB NOT NULL DEFAULT '{}',
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (source_message_id, event_type)
);
"""

MIGRATIONS: Final = [
    (1, LIVE_SCHEMA_SQL),
    (
        2,
        """
        ALTER TABLE canonical_signals
        ADD COLUMN take_profits JSONB NOT NULL DEFAULT '[]';
        ALTER TABLE live_order_intents
        ADD COLUMN fee NUMERIC NOT NULL DEFAULT 0;
        ALTER TABLE live_order_intents
        ADD COLUMN provider_fill_ids JSONB NOT NULL DEFAULT '[]';
        """,
    ),
    (
        3,
        BITGET_DISPATCH_SCHEMA_SQL,
    ),
    (
        4,
        """
        CREATE TABLE IF NOT EXISTS venue_kill_switches (
            scope TEXT PRIMARY KEY,
            active BOOLEAN NOT NULL DEFAULT FALSE,
            reason TEXT,
            latched_at TIMESTAMPTZ,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        """,
    ),
    (
        5,
        """
        ALTER TABLE notifications_outbox ADD COLUMN claimed_by TEXT;
        ALTER TABLE notifications_outbox ADD COLUMN lease_until TIMESTAMPTZ;
        ALTER TABLE notifications_outbox ADD COLUMN next_attempt_at TIMESTAMPTZ;
        ALTER TABLE notifications_outbox ADD COLUMN failed_at TIMESTAMPTZ;
        CREATE INDEX IF NOT EXISTS notifications_outbox_pending
        ON notifications_outbox (created_at, id)
        WHERE sent_at IS NULL AND failed_at IS NULL;
        """,
    ),
    (
        6,
        """
        ALTER TABLE live_order_intents
        DROP CONSTRAINT IF EXISTS live_order_intents_role_check;
        ALTER TABLE live_order_intents
        ADD CONSTRAINT live_order_intents_role_check CHECK (
            role IN ('ENTRY', 'SL', 'TP', 'CLOSE', 'EMERGENCY_CLOSE')
        );
        ALTER TABLE live_order_intents
        DROP CONSTRAINT IF EXISTS live_order_intents_state_check;
        ALTER TABLE live_order_intents
        ADD CONSTRAINT live_order_intents_state_check CHECK (
            state IN (
                'requested', 'acknowledged', 'submitted', 'partially_filled', 'filled',
                'cancelled', 'rejected', 'unknown', 'reconciled'
            )
        );
        """,
    ),
    (
        7,
        """
        CREATE TABLE IF NOT EXISTS canary_entry_reservations (
            dispatch_id UUID PRIMARY KEY REFERENCES dispatches(id),
            exchange TEXT NOT NULL CHECK (exchange IN ('binance', 'bitget')),
            created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE INDEX IF NOT EXISTS canary_entry_reservations_exchange
        ON canary_entry_reservations (exchange);
        """,
    ),
    (
        8,
        """
        CREATE TABLE IF NOT EXISTS operator_telegram_updates (
            update_id BIGINT PRIMARY KEY,
            claimed_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        """,
    ),
    (
        9,
        """
        CREATE TABLE IF NOT EXISTS intent_reconciliation_audit (
            id UUID PRIMARY KEY,
            exchange TEXT NOT NULL,
            client_order_id TEXT NOT NULL,
            prior_state TEXT NOT NULL,
            resolved_state TEXT NOT NULL,
            provider_snapshot JSONB NOT NULL,
            approval_reference TEXT NOT NULL,
            reconciled_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
            UNIQUE (exchange, client_order_id, resolved_state)
        );
        """,
    ),
    (
        10,
        """
        CREATE TABLE IF NOT EXISTS source_management_updates (
            id UUID PRIMARY KEY,
            source_message_id UUID NOT NULL REFERENCES telegram_messages(id),
            revision TEXT NOT NULL,
            symbol TEXT NOT NULL,
            action TEXT NOT NULL CHECK (action IN ('TP1_BOOKED', 'SL_TO_ENTRY', 'CLOSE')),
            state TEXT NOT NULL CHECK (state IN (
                'queued', 'claimed', 'reconciliation-pending', 'failed', 'reconciled'
            )),
            claimed_by TEXT,
            claimed_at TIMESTAMPTZ,
            created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
            UNIQUE (source_message_id, revision, symbol, action)
        );
        CREATE INDEX IF NOT EXISTS source_management_updates_claim
        ON source_management_updates (created_at, id) WHERE state = 'queued';
        CREATE TABLE IF NOT EXISTS source_management_provider_intents (
            management_update_id UUID NOT NULL REFERENCES source_management_updates(id),
            client_order_id TEXT NOT NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (management_update_id, client_order_id)
        );
        """,
    ),
    (
        11,
        """
        CREATE TABLE IF NOT EXISTS bitget_protection_capabilities (
            exchange TEXT NOT NULL CHECK (exchange IN ('binance', 'bitget')),
            environment TEXT NOT NULL CHECK (environment IN ('DEMO', 'LIVE')),
            symbol TEXT NOT NULL,
            position_mode TEXT NOT NULL,
            margin_mode TEXT NOT NULL,
            native_state TEXT NOT NULL CHECK (
                native_state IN ('UNKNOWN', 'VERIFIED', 'UNSUPPORTED', 'FAILED')
            ),
            fallback_allowed BOOLEAN NOT NULL DEFAULT FALSE,
            payload_profile TEXT NOT NULL,
            last_verified_at TIMESTAMPTZ,
            last_error TEXT,
            stream_state TEXT NOT NULL CHECK (
                stream_state IN ('DISABLED', 'CONNECTING', 'HEALTHY', 'STALE', 'FAILED')
            ),
            last_stream_at TIMESTAMPTZ,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (exchange, environment, symbol)
        );
        CREATE INDEX IF NOT EXISTS bitget_protection_capabilities_symbol
        ON bitget_protection_capabilities (exchange, environment, symbol);
        """,
    ),
    (
        12,
        """
        CREATE TABLE IF NOT EXISTS provider_reconciliation_events (
            id UUID PRIMARY KEY,
            exchange TEXT NOT NULL CHECK (exchange IN ('binance', 'bitget')),
            provider_order_id TEXT,
            provider_fill_id TEXT NOT NULL,
            client_order_id TEXT NOT NULL,
            symbol TEXT NOT NULL,
            side TEXT NOT NULL CHECK (side IN ('BUY', 'SELL')),
            source TEXT NOT NULL CHECK (source IN (
                'SYSTEM_LIQUIDATION', 'BOT_FALLBACK_CLOSE', 'NATIVE_SL', 'PROVIDER_EXIT'
            )),
            quantity NUMERIC NOT NULL CHECK (quantity > 0),
            price NUMERIC NOT NULL CHECK (price > 0),
            fee NUMERIC NOT NULL DEFAULT 0 CHECK (fee >= 0),
            realized_pnl NUMERIC NOT NULL DEFAULT 0,
            state TEXT NOT NULL CHECK (state IN ('reconciled', 'unknown')),
            observed_at TIMESTAMPTZ,
            created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
            UNIQUE (exchange, provider_fill_id),
            FOREIGN KEY (exchange, client_order_id)
                REFERENCES live_order_intents (exchange, client_order_id)
        );
        CREATE INDEX IF NOT EXISTS provider_reconciliation_events_symbol_time
        ON provider_reconciliation_events (exchange, symbol, created_at);
        """,
    ),
    (
        13,
        """
        ALTER TABLE telegram_messages ADD COLUMN has_media BOOLEAN NOT NULL DEFAULT FALSE;
        ALTER TABLE telegram_messages ADD COLUMN media_path TEXT;
        ALTER TABLE telegram_messages ADD COLUMN media_sha256 CHAR(64);
        ALTER TABLE telegram_messages ADD COLUMN media_mime_type TEXT;
        ALTER TABLE telegram_messages ADD COLUMN media_size_bytes INTEGER;
        """,
    ),
    (
        14,
        """
        ALTER TABLE live_order_intents ADD COLUMN planned_margin_usdt NUMERIC;
        ALTER TABLE live_order_intents ADD COLUMN planned_notional_usdt NUMERIC;
        ALTER TABLE live_order_intents ADD COLUMN balance_snapshot_id UUID;
        ALTER TABLE live_order_intents ADD COLUMN margin_reservation_id UUID;
        CREATE TABLE IF NOT EXISTS bitget_margin_reservations (
            id UUID PRIMARY KEY,
            exchange TEXT NOT NULL CHECK (exchange = 'bitget'),
            dispatch_id UUID NOT NULL REFERENCES dispatches(id),
            client_order_id TEXT NOT NULL,
            balance_snapshot_id UUID NOT NULL REFERENCES balance_snapshots(id),
            planned_margin_usdt NUMERIC NOT NULL CHECK (planned_margin_usdt > 0),
            state TEXT NOT NULL CHECK (state IN ('reserved', 'consumed', 'released', 'unknown')),
            expires_at TIMESTAMPTZ NOT NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
            resolved_at TIMESTAMPTZ,
            resolution_reason TEXT,
            UNIQUE (exchange, client_order_id)
        );
        CREATE UNIQUE INDEX IF NOT EXISTS bitget_margin_reservations_active_dispatch
        ON bitget_margin_reservations (exchange, dispatch_id)
        WHERE state IN ('reserved', 'unknown');
        CREATE INDEX IF NOT EXISTS bitget_margin_reservations_expiry
        ON bitget_margin_reservations (exchange, state, expires_at);
        """,
    ),
    (
        15,
        (
            "\n"
            "        CREATE TABLE IF NOT EXISTS bitget_post_fill_reconciliations (\n"
            "            id UUID PRIMARY KEY,\n"
            "            exchange TEXT NOT NULL CHECK (exchange = 'bitget'), "
            "client_order_id TEXT NOT NULL,\n"
            "            planned_leverage NUMERIC NOT NULL, planned_margin_usdt "
            "NUMERIC NOT NULL,\n"
            "            planned_notional_usdt NUMERIC, observed_leverage NUMERIC, "
            "observed_margin_mode TEXT,\n"
            "            observed_quantity NUMERIC, observed_entry_price NUMERIC, "
            "observed_mark_price NUMERIC,\n"
            "            observed_margin_usdt NUMERIC, status TEXT NOT NULL CHECK "
            "(status IN ('matched','within_tolerance','mismatch','unavailable')),\n"
            "            reason TEXT, observed_at TIMESTAMPTZ NOT NULL, created_at "
            "TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP\n"
            "        );\n"
            "        CREATE INDEX IF NOT EXISTS bitget_post_fill_reconciliations_la"
            "test\n"
            "        ON bitget_post_fill_reconciliations (exchange, created_at "
            "DESC);\n"
            "        "
        ),
    ),
    # Migration 16 (later removed) pinned the Bitget kill switch to alert-only with
    # a CHECK constraint. It is deliberately absent from MIGRATIONS: on a database
    # that still holds an ``active = TRUE`` bitget row it would abort the whole
    # migrate transaction (a CHECK validates existing rows), and fresh installs
    # should never create a constraint that makes ``latch_kill_switch()`` impossible.
    # Migration 17 removes it from databases where it was already applied.
    (
        17,
        """
        ALTER TABLE venue_kill_switches
        DROP CONSTRAINT IF EXISTS bitget_kill_switch_alert_only;
        """,
    ),
    (
        18,
        PAPER_KAKA_SCHEMA_SQL,
    ),
    (19, DURABLE_ADMISSION_SCHEMA_SQL),
    (20, ADMISSION_CONSTRAINTS_SCHEMA_SQL),
    (21, INTAKE_COVERAGE_SCHEMA_SQL),
    (22, FALLBACK_OWNERSHIP_SCHEMA_SQL),
    (23, VERIFIED_CLOSE_SCHEMA_SQL),
    (24, BITGET_BASELINE_SCHEMA_SQL),
    (
        25,
        """
        ALTER TABLE live_order_intents ADD COLUMN IF NOT EXISTS dispatch_id UUID REFERENCES dispatches(id);
        ALTER TABLE live_order_intents ADD COLUMN IF NOT EXISTS entry_leg TEXT;
        ALTER TABLE live_order_intents ADD COLUMN IF NOT EXISTS order_type TEXT NOT NULL DEFAULT 'market';
        ALTER TABLE live_order_intents ADD COLUMN IF NOT EXISTS limit_price NUMERIC;
        ALTER TABLE live_order_intents ADD COLUMN IF NOT EXISTS cancel_requested_by UUID;
        ALTER TABLE live_order_intents ADD COLUMN IF NOT EXISTS provider_terminal BOOLEAN NOT NULL DEFAULT FALSE;
        ALTER TABLE live_order_intents ADD COLUMN IF NOT EXISTS cancel_post_claimed BOOLEAN NOT NULL DEFAULT FALSE;
        ALTER TABLE live_order_intents ADD COLUMN IF NOT EXISTS active_stop_loss_price NUMERIC;
        ALTER TABLE live_order_intents ADD COLUMN IF NOT EXISTS stop_mutation_root_oid TEXT;
        ALTER TABLE live_order_intents ADD COLUMN IF NOT EXISTS stop_mutation_take_profit_id TEXT;
        ALTER TABLE live_order_intents ADD COLUMN IF NOT EXISTS protection_root_oid TEXT;
        ALTER TABLE live_order_intents DROP CONSTRAINT live_order_intents_state_check;
        ALTER TABLE live_order_intents ADD CONSTRAINT live_order_intents_state_check CHECK
            (state IN ('staged','requested','acknowledged','submitted','partially_filled',
                       'filled','cancelled','rejected','unknown','reconciled'));
        ALTER TABLE live_order_intents ADD CONSTRAINT bitget_entry_leg_shape CHECK (
            entry_leg IS NULL OR (
                exchange='bitget' AND role='ENTRY' AND dispatch_id IS NOT NULL
                AND ((entry_leg='market' AND order_type='market' AND limit_price IS NULL)
                  OR (entry_leg='limit' AND order_type='limit' AND limit_price>0))
            )
        );
        CREATE UNIQUE INDEX IF NOT EXISTS bitget_dispatch_entry_leg
            ON live_order_intents (dispatch_id, entry_leg) WHERE entry_leg IS NOT NULL;
        CREATE INDEX IF NOT EXISTS bitget_waiting_entries
            ON live_order_intents (symbol) WHERE entry_leg='limit' AND NOT provider_terminal;
        ALTER TABLE source_management_updates DROP CONSTRAINT source_management_updates_state_check;
        ALTER TABLE source_management_updates ADD CONSTRAINT source_management_updates_state_check
            CHECK (state IN ('queued','claimed','reconciliation-pending','failed','reconciled','cancelled-flat','entries-cancelled'));
        ALTER TABLE source_management_updates DROP CONSTRAINT source_management_updates_action_check;
        ALTER TABLE source_management_updates ADD CONSTRAINT source_management_updates_action_check
            CHECK (action IN ('TP1_BOOKED','TP_BOOKED','SL_TO_ENTRY','CLOSE'));
        """,
    ),
    (26, CONSOLE_SCHEMA_SQL),
    (
        27,
        """
        ALTER TABLE dispatch_transitions
            ADD COLUMN IF NOT EXISTS evidence JSONB NOT NULL DEFAULT '{}'::jsonb;
        ALTER TABLE telegram_messages ADD COLUMN IF NOT EXISTS ingested_at TIMESTAMPTZ;
        ALTER TABLE telegram_messages ALTER COLUMN ingested_at SET DEFAULT clock_timestamp();
        ALTER TABLE telegram_messages
            ADD COLUMN IF NOT EXISTS edit_veto_recorded_at TIMESTAMPTZ;
        """,
    ),
    (28, WEB_PUSH_SCHEMA_SQL),
    (
        29,
        """
        GRANT SELECT, INSERT, UPDATE ON web_push_subscriptions TO fatty_console_web;
        GRANT INSERT ON notifications_outbox TO fatty_console_web;
        """,
    ),
    (30, WORKER_PRIVILEGES_SQL),
    (
        31,
        """
        CREATE INDEX IF NOT EXISTS console_snapshot_retention
            ON console_snapshots(collected_at,id);
        CREATE INDEX IF NOT EXISTS console_snapshot_retention_latest
            ON console_snapshots(kind,account_id,environment,collected_at DESC,id DESC);
        CREATE INDEX IF NOT EXISTS console_snapshot_retention_good
            ON console_snapshots(kind,account_id,environment,collected_at DESC,id DESC)
            WHERE error IS NULL AND data IS NOT NULL AND observed_at IS NOT NULL;
        CREATE INDEX IF NOT EXISTS console_event_retention
            ON console_event_outbox(created_at,id);
        CREATE INDEX IF NOT EXISTS console_events_replay_bounds
            ON console_event_outbox((scope->>'account_id'),(scope->>'environment'),id)
            INCLUDE(created_at);
        DROP INDEX IF EXISTS console_events_scope;
        """,
    ),
    (
        32,
        """
        ALTER TABLE telegram_messages
            ADD COLUMN IF NOT EXISTS source_edited_at TIMESTAMPTZ;
        """,
    ),
    (
        33,
        """
        -- Both legs of a 25/75 split bind to one reservation: the LIMIT child is
        -- named `<root>-limit`, so the admission binding must compare the derived
        -- root identity instead of the child's own client order id.
        ALTER TABLE live_order_intents ADD COLUMN IF NOT EXISTS binding_client_order_id TEXT
        GENERATED ALWAYS AS (regexp_replace(client_order_id, '-(limit|market)$', '')) STORED;
        ALTER TABLE live_order_intents
            DROP CONSTRAINT IF EXISTS admission_intent_reservation_binding;
        ALTER TABLE live_order_intents ADD CONSTRAINT admission_intent_reservation_binding
        FOREIGN KEY (margin_reservation_id, exchange, binding_client_order_id,
                     balance_snapshot_id, symbol, planned_margin_usdt)
        REFERENCES bitget_margin_reservations
            (id, exchange, client_order_id, balance_snapshot_id, binding_symbol,
             planned_margin_usdt);
        """,
    ),
    (
        34,
        """
        -- Deploy/maintenance windows are recorded so any source message that
        -- lapsed while the pipeline was down is accounted for instead of
        -- silently expiring. Observability only: no trading path reads them.
        CREATE TABLE IF NOT EXISTS maintenance_windows (
            id TEXT PRIMARY KEY,
            started_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
            ended_at TIMESTAMPTZ,
            revision TEXT,
            reason TEXT NOT NULL,
            opened_by TEXT NOT NULL DEFAULT 'rollout'
        );
        CREATE INDEX IF NOT EXISTS maintenance_windows_open
            ON maintenance_windows (started_at DESC) WHERE ended_at IS NULL;
        CREATE TABLE IF NOT EXISTS missed_signals (
            message_id UUID PRIMARY KEY REFERENCES telegram_messages(id),
            window_id TEXT REFERENCES maintenance_windows(id),
            message_ref INTEGER,
            received_at TIMESTAMPTZ,
            entry_expires_at TIMESTAMPTZ,
            reason TEXT NOT NULL,
            recorded_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp()
        );
        CREATE INDEX IF NOT EXISTS missed_signals_window
            ON missed_signals (window_id, recorded_at DESC);
        """,
    ),
    (
        35,
        """
        -- Reconciliation kernel, slice 1: a parked update counts its attempts and
        -- carries a deadline, so it dead-letters with an alert instead of retrying
        -- forever. NOT VALID: existing parked rows keep working until they are parked
        -- again (none are expected, but the migration must never fail on data).
        ALTER TABLE source_management_updates
            ADD COLUMN IF NOT EXISTS attempts INTEGER NOT NULL DEFAULT 0;
        ALTER TABLE source_management_updates
            ADD COLUMN IF NOT EXISTS last_error TEXT;
        ALTER TABLE source_management_updates
            ADD COLUMN IF NOT EXISTS deadline_at TIMESTAMPTZ;
        ALTER TABLE source_management_updates
            DROP CONSTRAINT IF EXISTS source_management_updates_parked_deadline;
        ALTER TABLE source_management_updates
            ADD CONSTRAINT source_management_updates_parked_deadline CHECK (
                state IN ('reconciled','failed','cancelled-flat','entries-cancelled')
                OR deadline_at IS NOT NULL) NOT VALID;
        """,
    ),
    (
        36,
        """
        -- Operator re-admission of a late signal. A signal whose five-minute window
        -- lapsed while the lane was down can be re-opened by an explicit operator
        -- reference; nothing else may set this, and the dispatcher's own gates
        -- (cap, canary, protection, price-vs-stop) still apply to the entry.
        ALTER TABLE telegram_messages
            ADD COLUMN IF NOT EXISTS re_admission_reference TEXT;
        ALTER TABLE telegram_messages
            ADD COLUMN IF NOT EXISTS re_admitted_at TIMESTAMPTZ;
        """,
    ),
    (
        37,
        """
        -- Allow stop mutation intents to reference existing provider order IDs
        -- while preserving uniqueness for primary entry, exit, and initial protection orders.
        ALTER TABLE live_order_intents
            DROP CONSTRAINT IF EXISTS live_order_intents_exchange_provider_order_id_key;
        DROP INDEX IF EXISTS live_order_intents_exchange_provider_order_id_key;
        CREATE UNIQUE INDEX IF NOT EXISTS live_order_intents_exchange_provider_order_id_key
            ON live_order_intents (exchange, provider_order_id)
            WHERE stop_mutation_root_oid IS NULL;
        """,
    ),
    (
        38,
        """
        -- Durable cause for an intent that cannot be classified. Nullable and
        -- additive: older workers ignore it and never interpret it as evidence.
        ALTER TABLE live_order_intents
            ADD COLUMN IF NOT EXISTS last_error TEXT;
        -- Admission and monitor scans filter exchange/role/state every cycle.
        CREATE INDEX IF NOT EXISTS live_order_intents_nonterminal
            ON live_order_intents (exchange, role, state)
            WHERE state NOT IN ('filled', 'rejected', 'cancelled', 'reconciled');
        CREATE INDEX IF NOT EXISTS dispatch_transitions_recent
            ON dispatch_transitions (created_at DESC);
        """,
    ),
    (
        39,
        """
        -- Source management mirrors explicit stop moves ("sl moved to 4.14").
        -- The price is pinned by the source instruction; execution still refuses
        -- any move that would widen the venue stop (tighten-only invariant).
        ALTER TABLE source_management_updates
            ADD COLUMN IF NOT EXISTS target_price NUMERIC;
        ALTER TABLE source_management_updates
            DROP CONSTRAINT IF EXISTS source_management_updates_action_check;
        ALTER TABLE source_management_updates
            ADD CONSTRAINT source_management_updates_action_check
            CHECK (action IN ('TP1_BOOKED','TP_BOOKED','SL_TO_ENTRY','SL_MOVE','CLOSE'));
        ALTER TABLE source_management_updates
            ADD CONSTRAINT source_management_updates_target_price_check
            CHECK (action <> 'SL_MOVE' OR (target_price IS NOT NULL AND target_price > 0));
        """,
    ),
    (
        40,
        """
        -- Vision outcomes were invisible: a dead Codex token only surfaced as a
        -- per-message fallback. Persist the verdict so an outage is auditable.
        ALTER TABLE telegram_messages
            ADD COLUMN IF NOT EXISTS image_status TEXT;
        """,
    ),
    (
        41,
        """
        -- X intake cursor: one row per followed handle. since_id is TEXT so a
        -- future id format cannot overflow the column.
        CREATE TABLE IF NOT EXISTS x_poll_state (
            handle TEXT PRIMARY KEY,
            user_id TEXT,
            since_id TEXT,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
        );
        """,
    ),
    (
        42,
        """
        -- An empty array is an explicit stop-only plan, unlike a missing plan.
        ALTER TABLE live_order_intents DROP CONSTRAINT intent_protection_plan_pair;
        ALTER TABLE live_order_intents ADD CONSTRAINT intent_protection_plan_pair CHECK (
            (planned_stop_loss IS NULL AND planned_take_profits IS NULL) OR
            (planned_stop_loss IS NOT NULL AND planned_stop_loss > 0
             AND planned_stop_loss < 'Infinity'::numeric
             AND planned_take_profits IS NOT NULL
             AND jsonb_typeof(planned_take_profits)='array')
        );
        """,
    ),
]
# Error fragments that mean "this DDL was already applied" on PostgreSQL
# (psycopg raises them as UniqueViolation/DuplicateTable etc.) and SQLite.
# Anything else is re-raised so real failures stay loud.
_IDEMPOTENT_ERROR_MARKERS: Final = (
    "already exists",
    "duplicate",
)


def _iter_statements(sql: str) -> list[str]:
    """Split SQL without cutting quoted literals, comments or function bodies."""
    statements: list[str] = []
    start = 0
    index = 0
    quote: str | None = None
    dollar: str | None = None
    escape_string = False
    comment_depth = 0
    line_comment = False
    while index < len(sql):
        char = sql[index]
        pair = sql[index : index + 2]
        if line_comment:
            if char == "\n":
                line_comment = False
        elif comment_depth:
            if pair == "/*":
                comment_depth += 1
                index += 1
            elif pair == "*/":
                comment_depth -= 1
                index += 1
        elif dollar is not None:
            if sql.startswith(dollar, index):
                index += len(dollar) - 1
                dollar = None
        elif quote is not None:
            if char == quote:
                if index + 1 < len(sql) and sql[index + 1] == quote:
                    index += 1
                else:
                    quote = None
            elif char == "\\" and quote == "'" and escape_string:
                index += 1
        elif pair == "--":
            line_comment = True
            index += 1
        elif pair == "/*":
            comment_depth = 1
            index += 1
        elif char in ("'", '"'):
            quote = char
            escape_string = char == "'" and index > 0 and sql[index - 1] in ("e", "E")
        elif char == "$":
            match = re.match(r"\$(?:[A-Za-z_][A-Za-z_0-9]*)?\$", sql[index:])
            if match is not None:
                dollar = match.group(0)
                index += len(dollar) - 1
        elif char == ";":
            statement = sql[start:index].strip()
            if statement:
                statements.append(statement)
            start = index + 1
        index += 1
    if quote is not None or dollar is not None or comment_depth:
        raise ValueError("unterminated migration SQL literal or comment")
    remainder = sql[start:].strip()
    if remainder:
        statements.append(remainder)
    return statements


def _is_idempotent_error(exc: Exception) -> bool:
    # A data uniqueness violation is NOT duplicate DDL. Never record a migration
    # as applied after CREATE UNIQUE INDEX fails on conflicting existing rows.
    sqlstate = getattr(exc, "sqlstate", None)
    if sqlstate is not None:
        return sqlstate in {"42710", "42P07", "42701"}
    message = str(exc).lower()
    if "duplicate key" in message or "unique constraint" in message:
        return False
    return any(marker in message for marker in _IDEMPOTENT_ERROR_MARKERS)


def _applied_versions(cursor: MigrationCursor) -> set[int]:
    cursor.execute("SELECT version FROM schema_migrations ORDER BY version")
    versions: set[int] = set()
    for row in cursor.fetchall():
        raw: Any
        if isinstance(row, dict):
            raw = row["version"]
        elif isinstance(row, (tuple, list)):
            raw = row[0]
        else:
            raw = row
        versions.add(int(raw))
    return versions


def apply_migrations(cursor: MigrationCursor) -> list[int]:
    """Apply pending migrations in version order; return versions applied.

    Creates ``schema_migrations`` on first use, skips versions already
    recorded, and records each newly applied version. Never drops data:
    every statement is additive, and already-applied DDL is tolerated.
    """
    cursor.execute(SCHEMA_MIGRATIONS_SQL)
    applied = _applied_versions(cursor)
    newly_applied: list[int] = []
    for version, sql in MIGRATIONS:
        if version in applied:
            continue
        if version == 20:
            # Audit under exclusive locks BEFORE adding financial constraints.
            # Existing invalid evidence aborts migration; never rewrite live rows.
            cursor.execute("""LOCK TABLE live_order_intents, bitget_margin_reservations,
                bitget_post_fill_reconciliations, balance_snapshots IN ACCESS EXCLUSIVE MODE""")
            for table, columns in (
                ("live_order_intents", ("planned_margin_usdt", "planned_notional_usdt")),
                ("bitget_margin_reservations", ("planned_margin_usdt",)),
                (
                    "bitget_post_fill_reconciliations",
                    ("planned_margin_usdt", "planned_notional_usdt", "planned_leverage"),
                ),
            ):
                invalid = " OR ".join(
                    f"""({(column)} IS NOT NULL AND NOT ({(column)} > 0 AND {
                        (column)
                    } < 'Infinity'::numeric))"""
                    for column in columns
                )
                cursor.execute(f"SELECT count(*) FROM {table} WHERE {invalid}")
                row: Any = cursor.fetchall()[0]
                count = next(iter(row.values())) if isinstance(row, dict) else row[0]
                if count:
                    raise ValueError(
                        f"""admission migration preflight: {(table)} has {
                            (count)
                        } invalid planned-amount rows"""
                    )
        for statement in _iter_statements(sql):
            # PostgreSQL marks the whole transaction failed after duplicate DDL.
            # Contain tolerated replays in a savepoint so subsequent statements and
            # migration bookkeeping still execute in the outer transaction.
            cursor.execute("SAVEPOINT fatty_migration_statement")
            try:
                cursor.execute(statement)
            except Exception as exc:
                cursor.execute("ROLLBACK TO SAVEPOINT fatty_migration_statement")
                if not _is_idempotent_error(exc):
                    raise
            finally:
                cursor.execute("RELEASE SAVEPOINT fatty_migration_statement")
        cursor.execute(f"INSERT INTO schema_migrations (version) VALUES ({version})")
        newly_applied.append(version)
    return newly_applied
