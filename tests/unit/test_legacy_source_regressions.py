from __future__ import annotations

import json
from decimal import Decimal

import pytest

from fatty_trader.analyzer.codex_runner import CodexRunResult
from fatty_trader.analyzer.deterministic_parser import (
    parse_explicit_signal,
    source_entry_range,
    source_market_entry,
)
from fatty_trader.analyzer.image_analysis import signal_from_image_json
from fatty_trader.analyzer.integration import AnalysisStatus, analyze_with_fallback
from fatty_trader.analyzer.trade_management import ManagementAction, parse_source_management


def test_shorting_sentence_with_stop_only_is_fallback_parseable() -> None:
    signal = parse_explicit_signal(
        "Shorting $WLD here around 0.385\\n\\nStoploss: 0.3938",
        message_id=16133,
    )

    assert signal is not None
    assert signal.pair_token == "WLD"
    assert signal.direction.value == "SHORT"
    assert signal.entry_price == Decimal("0.385")
    assert signal.stop_loss == Decimal("0.3938")
    assert signal.take_profits == ()


def test_longing_sentence_with_stop_only_is_fallback_parseable() -> None:
    signal = parse_explicit_signal(
        "Longing $BTC here around 64000\\n\\nStoploss: 63000",
        message_id=16134,
    )

    assert signal is not None
    assert signal.pair_token == "BTC"
    assert signal.direction.value == "LONG"
    assert signal.entry_price == Decimal("64000")
    assert signal.stop_loss == Decimal("63000")
    assert signal.take_profits == ()


def test_placing_limit_entry_syntax_is_parseable() -> None:
    signal = parse_explicit_signal(
        "$PUMP placing short limit at 0.004195\n\nSl: 0.004285",
        message_id=16358,
    )
    assert signal is not None
    assert signal.pair_token == "PUMP"
    assert signal.direction.value == "SHORT"
    assert signal.entry_price == Decimal("0.004195")
    assert signal.stop_loss == Decimal("0.004285")
    assert signal.take_profits == ()


def test_single_character_ticker_explicit_setup_is_fallback_parseable() -> None:
    signal = parse_explicit_signal(
        "#Q $Q SHORT TRADE\n\nENTRY: 0.0707\n\nTARGET: 0.0494\n\nSTOPLOSS: 0.0733",
        message_id=16319,
    )

    assert signal is not None
    assert signal.pair_token == "Q"
    assert signal.direction.value == "SHORT"
    assert signal.entry_price == Decimal("0.0707")
    assert signal.stop_loss == Decimal("0.0733")
    assert signal.take_profits == (Decimal("0.0494"),)


def test_codex_failure_falls_back_to_stop_only_short_setup() -> None:
    result = analyze_with_fallback(
        text="Shorting $WLD here around 0.385\\n\\nStoploss: 0.3938",
        message_id=16133,
        codex_runner=lambda _: CodexRunResult(
            succeeded=False,
            terminal_failure=True,
            timed_out=False,
            exit_code=1,
            failure_reason="codex exited with status 1",
            stdout="",
            stderr="",
        ),
    )

    assert result.status is AnalysisStatus.FALLBACK_ACCEPTED
    assert result.signal is not None
    assert result.signal.pair_token == "WLD"
    assert result.signal.direction.value == "SHORT"
    assert result.signal.entry_price == Decimal("0.385")
    assert result.signal.stop_loss == Decimal("0.3938")
    assert result.signal.take_profits == ()


def test_explicit_entry_range_and_plural_targets_are_fallback_parseable() -> None:
    signal = parse_explicit_signal(
        "#XPL $XPL LONG TRADE ENTRY: 0.098 - 0.096 TARGET: 0.117 Stoploss: 0.09475",
        message_id=16108,
    )

    assert signal is not None
    assert signal.pair_token == "XPL"
    assert signal.entry_price == Decimal("0.098")
    assert signal.stop_loss == Decimal("0.09475")
    assert signal.take_profits == (Decimal("0.117"),)


def test_plural_targets_preserve_every_target() -> None:
    signal = parse_explicit_signal(
        "#PUMP $PUMP LONG TRADE ENTRY: 0.00427 TARGETS: 0.004438 - 0.004915 STOPLOSS: 0.00416",
        message_id=16090,
    )

    assert signal is not None
    assert signal.take_profits == (Decimal("0.004438"), Decimal("0.004915"))


def test_management_symbol_prefers_explicit_ethfi_token() -> None:
    result = parse_source_management("sl to entry $ETHFI")

    assert result is not None
    assert result.action is ManagementAction.SL_TO_ENTRY
    assert result.symbol == "ETHFIUSDT"


def test_management_symbol_supports_single_character_ticker() -> None:
    result = parse_source_management("$Q TP1 booked here")

    assert result is not None
    assert result.action is ManagementAction.TP1_BOOKED
    assert result.symbol == "QUSDT"


def test_management_symbol_supports_both_word_orders() -> None:
    before = parse_source_management("$WLD TP1 booked here")
    after = parse_source_management("book TP1 on $WLD")

    assert before is not None and before.symbol == "WLDUSDT"
    assert after is not None and after.symbol == "WLDUSDT"
    assert before.action is ManagementAction.TP1_BOOKED
    assert after.action is ManagementAction.TP1_BOOKED


def test_management_without_position_is_not_reported_as_reconciled() -> None:
    from fatty_trader.execution.source_management import (
        InMemorySourceManagementStore,
        SourceManagementExecutor,
        SourceManagementUpdate,
    )

    class Gateway:
        def get_positions(self, symbol: str) -> list[dict[str, object]]:
            return []

        def close_reduce_only(self, **_: object) -> None:
            raise AssertionError("no provider POST expected")

        def replace_stop_loss(self, **_: object) -> None:
            raise AssertionError("no provider POST expected")

    update = SourceManagementUpdate.new("a" * 64, "ETHFIUSDT", ManagementAction.SL_TO_ENTRY)
    store = InMemorySourceManagementStore([update])

    assert (
        SourceManagementExecutor(store, Gateway(), mutations_enabled=True).run_once("worker")
        == "cancelled-flat"
    )
    assert store.get(update.id).state == "cancelled-flat"


def test_codex_no_signal_falls_back_to_explicit_xpl_setup() -> None:
    result = analyze_with_fallback(
        text=("#XPL $XPL LONG TRADE ENTRY: 0.098 - 0.096 TARGET: 0.117 Stoploss: 0.09475"),
        message_id=16108,
        codex_runner=lambda _: CodexRunResult(
            succeeded=True,
            terminal_failure=False,
            timed_out=False,
            exit_code=0,
            failure_reason=None,
            stdout='{"actionable": false}',
            stderr="",
        ),
    )

    assert result.status is AnalysisStatus.FALLBACK_ACCEPTED
    assert result.signal is not None
    assert result.signal.pair_token == "XPL"


def test_management_symbol_rejects_reserved_prefix_candidates() -> None:
    for text in ("$SL to entry $ETHFI", "#SL to entry #ETHFI"):
        result = parse_source_management(text)
        assert result is not None
        assert result.symbol == "ETHFIUSDT"
    assert parse_source_management("SLUSDT to entry") is None


def test_limit_placed_announcement_with_stop_only_is_fallback_parseable() -> None:
    """LIVE 2026-11-18 #16545: "$WLD LONG LIMIT PLACED @ 0.257 / Sl below 0.2512".

    The channel's limit announcement puts "LIMIT" right after the side, which the
    previous pattern rejected, so a valid entry became NO_ACTION while the vision
    path was unavailable.
    """
    signal = parse_explicit_signal(
        "$WLD LONG LIMIT PLACED @ 0.257\n\nSl below 0.2512",
        message_id=16545,
    )

    assert signal is not None
    assert signal.pair_token == "WLD"
    assert signal.direction.value == "LONG"
    assert signal.entry_price == Decimal("0.257")
    assert signal.stop_loss == Decimal("0.2512")
    assert signal.take_profits == ()


def test_limit_before_side_is_fallback_parseable() -> None:
    signal = parse_explicit_signal(
        "$WLD LIMIT LONG @ 0.257\n\nSl below 0.2512",
        message_id=16546,
    )

    assert signal is not None
    assert signal.entry_price == Decimal("0.257")
    assert signal.stop_loss == Decimal("0.2512")


def test_plain_commentary_is_still_not_a_signal() -> None:
    assert parse_explicit_signal("Gm gm new week new trades", message_id=16547) is None


def test_longed_here_with_at_marker_is_fallback_parseable() -> None:
    """LIVE 2026-11-18 #16541: "$PENGU longed here @0.00473 Sl below 0.004635".

    The natural stop-only pattern accepted at/around/near but not "@", so a real
    entry became NO_ACTION and the trade was never opened.
    """
    signal = parse_explicit_signal(
        "$PENGU longed here @0.00473 Sl below 0.004635",
        message_id=16541,
    )

    assert signal is not None
    assert signal.pair_token == "PENGU"
    assert signal.direction.value == "LONG"
    assert signal.entry_price == Decimal("0.00473")
    assert signal.stop_loss == Decimal("0.004635")


def test_repeated_longing_with_at_marker_is_fallback_parseable() -> None:
    signal = parse_explicit_signal(
        "$TRUMP LONG @1.683 longing again here with sl below 1.652",
        message_id=16434,
    )

    assert signal is not None
    assert signal.pair_token == "TRUMP"
    assert signal.entry_price == Decimal("1.683")
    assert signal.stop_loss == Decimal("1.652")


def test_split_decimal_target_is_rejoined() -> None:
    """LIVE 2026-10-31 #16421: "TARGET: 0. 2037" must not parse as a zero target."""
    signal = parse_explicit_signal(
        "#ENA $ENA LONG TRADE ENTRY: 0.192 TARGET: 0. 2037 STOPLOSS: 0.18815",
        message_id=16421,
    )

    assert signal is not None
    assert signal.entry_price == Decimal("0.192")
    assert signal.take_profits == (Decimal("0.2037"),)
    assert signal.stop_loss == Decimal("0.18815")


BTC_SCALP = (
    "$BTC dumped faster than expected\n\nThe plan still played out\n\n"
    "Currently I took a long scalp from the 59900 level we mentioned\n\nSl below 59067"
)
MMT_CONDITIONAL = (
    "$MMT shorted here @ 0.202\n\nSl 15 min close above 0.203 or hard sl at 0.2095"
    "\n\nDon’t go full size so you are able to dca if needed"
)


@pytest.mark.parametrize("prefix", ["", "@everyone "])
def test_current_btc_scalp_is_an_explicit_stop_only_entry(prefix: str) -> None:
    result = analyze_with_fallback(
        text=prefix + BTC_SCALP,
        message_id=16633,
        codex_runner=lambda _: CodexRunResult(False, True, False, 1, "unavailable", "", ""),
    )
    assert result.status is AnalysisStatus.FALLBACK_ACCEPTED
    signal = result.signal
    assert signal is not None
    assert (signal.pair_token, signal.direction.value) == ("BTC", "LONG")
    assert (signal.entry_price, signal.stop_loss) == (Decimal("59900"), Decimal("59067"))
    assert signal.take_profits == ()
    assert not source_market_entry(prefix + BTC_SCALP)


@pytest.mark.parametrize(
    "text",
    [
        "$BTC watch zone for a possible long at 59900\n\nSl below 59067",
        BTC_SCALP.replace("Currently I took", "Yesterday I took"),
        BTC_SCALP.replace("Currently I took", "$ETH update\nCurrently I took"),
    ],
)
def test_watch_and_recap_are_not_entries_even_if_the_model_uses_their_prices(text: str) -> None:
    model = {"actionable": True, "pair": "BTC", "side": "LONG", "entry": 59900, "stop_loss": 59067}
    assert parse_explicit_signal(text, message_id=16633) is None
    result = analyze_with_fallback(
        text=text,
        message_id=16633,
        codex_runner=lambda _: CodexRunResult(True, False, False, 0, None, json.dumps(model), ""),
    )
    assert result.signal is None


@pytest.mark.parametrize("flattened_stop", ["15", "0.203", "0.2095"])
def test_unsupported_stop_condition_cannot_be_flattened_by_text_or_vision(flattened_stop: str):
    parsed = {"asset": "MMT", "side": "SHORT", "entry": "0.202", "stop_loss": flattened_stop}
    model = {"actionable": True, "pair": "MMT", **parsed}
    result = analyze_with_fallback(
        text=MMT_CONDITIONAL,
        message_id=16625,
        codex_runner=lambda _: CodexRunResult(True, False, False, 0, None, json.dumps(model), ""),
    )
    assert result.status is AnalysisStatus.MANUAL_REVIEW
    assert result.failure_class == "unsupported-source-stop-condition"
    assert result.signal is None
    assert parse_explicit_signal(MMT_CONDITIONAL, message_id=16625) is None
    assert (
        signal_from_image_json(
            {"setup": {"action": "ENTER", **parsed, "take_profits": ["0.18"]}},
            message_id=16625,
            source_revision="a" * 64,
            original_text=MMT_CONDITIONAL,
        )
        is None
    )


def test_unsupported_source_size_policy_is_not_automated_even_with_a_hard_stop():
    text = MMT_CONDITIONAL.replace("15 min close above 0.203 or hard sl at", "at")

    def runner(_):
        pytest.fail("a model cannot implement the unsupported source sizing policy")

    result = analyze_with_fallback(text=text, message_id=16625, codex_runner=runner)
    assert result.status is AnalysisStatus.MANUAL_REVIEW
    assert result.failure_class == "unsupported-source-size-policy"
    assert result.signal is None


@pytest.mark.parametrize(
    "text,edges",
    [
        ("#INIT $INIT LONG TRADE\nENTRY: 0.1375 - 0.136\nTP: 0.192\nSL: 0.13185", ("0.1375", "0.136")),
        ("$ENA SHORT TRADE ENTRY: 0.1036 – 0.105 TARGET: 0.0928 SL: 0.1062", ("0.1036", "0.105")),
        ("$PEPE short limit around 0.51—0.513\nStoploss at 0.521", ("0.51", "0.513")),
        ("$PEPE short between 0.51 and 0.513\nStoploss at 0.521", ("0.51", "0.513")),
    ],
)
def test_source_entry_range_keeps_both_prices_in_written_order(text, edges):
    assert source_entry_range(text) == tuple(map(Decimal, edges))
    signal = parse_explicit_signal(text, message_id=16629)
    assert signal is not None
    assert signal.entry_price == Decimal(edges[0])


@pytest.mark.parametrize(
    "text",
    [
        "$VVV LONG TRADE ENTRY: 25 TARGET: 26.8 - 31 STOPLOSS: 24.115",
        "$BTC LTF: watching the range between 59900 - 63200",
        "$PEPE short here @ 0.51\nSL 0.521 - 0.525",
        "$PEPE short between 0.51 and 0.513 and 0.516\nSL 0.521",
        "$PEPE short between 0 and 0.513\nSL 0.521",
    ],
)
def test_non_entry_or_ambiguous_range_does_not_become_a_routing_band(text):
    assert source_entry_range(text) is None


@pytest.mark.parametrize(
    "text",
    [
        "$ENA long, sl below 0.27845",
        "$PENGU shorted here @ 0.004285 area\n\nSL above 0.004372",
        "$SNDK longing here at daily support\n\nSl below 2.25",
        "Longing $BTC here around 64000\n\nStoploss: 63000",
        "#Q $Q SHORT TRADE MARKET",
    ],
)
def test_immediate_market_declarations_are_not_bounded_point_entries(text):
    assert source_market_entry(text)


def test_codex_cannot_replace_range_first_price_or_drop_explicit_target():
    text = "$VVV LONG TRADE ENTRY: 25 - 24.9 TARGET: 26.8 - 31 STOPLOSS: 24.115"
    model = {
        "actionable": True,
        "pair": "VVV",
        "side": "LONG",
        "entry": 24.9,
        "stop_loss": 24.115,
        "take_profits": [26.8],
    }
    result = analyze_with_fallback(
        text=text,
        message_id=16611,
        codex_runner=lambda _: CodexRunResult(True, False, False, 0, None, json.dumps(model), ""),
    )
    assert result.status is AnalysisStatus.FALLBACK_ACCEPTED
    assert result.signal is not None
    assert result.signal.entry_price == Decimal("25")
    assert result.signal.take_profits == (Decimal("26.8"), Decimal("31"))


def test_repeated_positive_range_edge_stays_a_bounded_price():
    text = "$PEPE shorted here at 0.51 - 0.51\nSL above 0.52"
    assert source_entry_range(text) == (Decimal("0.51"), Decimal("0.51"))
    assert not source_market_entry(text)
