import pytest

from fatty_trader.analyzer.trade_management import (
    ManagementAction,
    is_symbol_less_booking_text,
    looks_like_entry_signal,
    parse_source_management,
    parse_source_managements,
)


def test_tp1_booked_is_recognized_as_wld_partial_profit_management() -> None:
    update = parse_source_management("$WLD TP1 booked here at 2R")

    assert update is not None
    assert update.symbol == "WLDUSDT"
    assert update.action is ManagementAction.TP1_BOOKED


def test_sl_to_entry_is_recognized_as_stop_management() -> None:
    update = parse_source_management("$WLD SL to entry")

    assert update is not None
    assert update.symbol == "WLDUSDT"
    assert update.action is ManagementAction.SL_TO_ENTRY


def test_plain_comment_is_not_management_instruction() -> None:
    assert parse_source_management("WLD looks strong today") is None


@pytest.mark.parametrize(
    "text",
    [
        "$WLD TP booked",
        "book TP on $WLD",
        "$WLD TP2 booked",
        "taken TP 3 on WLDUSDT",
        "$WLD second TP hit",
        "$WLD take profit booked",
        "$WLD #TP2 booked",
        "$WLD TP2 taken #TP27USDT",
        "Full tp on $BONK 🔥",
        "#PEPE TP2 DONE ✅",
        "#INJ TP3 DONE ✅",
        "$BONK full tped",
    ],
)
def test_generic_and_later_tp_booking_is_cancellation_only(text: str) -> None:
    update = parse_source_management(text)

    assert update is not None
    assert update.action is ManagementAction.TP_BOOKED


@pytest.mark.parametrize(
    "text",
    [
        "$WLD do not book TP2",
        "$WLD TP2 not hit",
        "$WLD if TP2 hit",
        "$WLD waiting for TP booked",
        "$WLD $BTC TP2 booked",
        "TP2 booked",
        "$TP2 booked",
        "$WLD TP2 pending",
        "$BONK look for long after 4h hold and close above 0.00484",
        "daily close above support on $BTC",
    ],
)
def test_generic_booking_requires_explicit_unambiguous_nonconditional_symbol(text: str) -> None:
    assert parse_source_management(text) is None


def test_tp1_keeps_existing_specific_management_precedence() -> None:
    update = parse_source_management("$WLD first TP booked")

    assert update is not None
    assert update.action is ManagementAction.TP1_BOOKED


@pytest.mark.parametrize(
    ("text", "expected_symbol"),
    [
        ("tp1 on $ENA", "ENAUSDT"),
        ("tp 1 on $ENA", "ENAUSDT"),
        ("$ENA tp1", "ENAUSDT"),
        ("#PEPE TP1 DONE ❤️", "PEPEUSDT"),
        ("#WIF TP1 SMASHED🔥", "WIFUSDT"),
        ("#FET TP1 SMASHED🔥", "FETUSDT"),
        ("$WLD tp1 here❤️", "WLDUSDT"),
        ("booked my first tp on $PENGU", "PENGUUSDT"),
        ("$CLO 5% up and tp1 taken❤️", "CLOUSDT"),
        ("$INJ tp1 done", "INJUSDT"),
        ("Book tp1 here on $KAITO", "KAITOUSDT"),
    ],
)
def test_channel_tp1_variations_are_recognized(text: str, expected_symbol: str) -> None:
    update = parse_source_management(text)

    assert update is not None
    assert update.symbol == expected_symbol
    assert update.action is ManagementAction.TP1_BOOKED


@pytest.mark.parametrize(
    ("text", "expected_symbol"),
    [
        ("move sl to entry on $ENA 1R up already", "ENAUSDT"),
        ("my sl moved to entry $FLOW", "FLOWUSDT"),
        ("moving my $MAGIC sl to entry", "MAGICUSDT"),
        ("Stoploss to entry on $APEX ❤️", "APEXUSDT"),
    ],
)
def test_channel_sl_to_entry_variations_are_recognized(text: str, expected_symbol: str) -> None:
    update = parse_source_management(text)

    assert update is not None
    assert update.symbol == expected_symbol
    assert update.action is ManagementAction.SL_TO_ENTRY


@pytest.mark.parametrize(
    ("text", "expected_symbol"),
    [
        ("Fully closed $ENA", "ENAUSDT"),
        ("Closed here fully $NEAR", "NEARUSDT"),
        ("close $INJ at entry", "INJUSDT"),
        ("close $WLD in small profit", "WLDUSDT"),
        ("$WLD close here", "WLDUSDT"),
        ("$JASMY TRADE CLOSED", "JASMYUSDT"),
        ("$BONK trade Closed for 4R profit", "BONKUSDT"),
        ("closed $PUMP for challenge +20$", "PUMPUSDT"),
        ("closed $PUMP for challenge", "PUMPUSDT"),
        ("closed $PUMP", "PUMPUSDT"),
    ],
)
def test_channel_close_variations_are_recognized(text: str, expected_symbol: str) -> None:
    update = parse_source_management(text)

    assert update is not None
    assert update.symbol == expected_symbol
    assert update.action is ManagementAction.CLOSE


def test_multiparagraph_commentary_preserves_close_action() -> None:
    text = (
        "$PUMP up more than 3R on my main account and closed here\n\n"
        "But from now on when I close the trade on the challenge then its "
        "same as I close it in normal trade to not make things complicated"
    )
    update = parse_source_management(text)
    assert update is not None
    assert update.symbol == "PUMPUSDT"
    assert update.action is ManagementAction.CLOSE


@pytest.mark.parametrize(
    ("text", "expected_symbol"),
    [
        (
            "closed half $ONE position\n\nWill keep it running with half size",
            "ONEUSDT",
        ),
        ("close half $ONE", "ONEUSDT"),
        ("closing half $BTC", "BTCUSDT"),
        ("took half profit on $ONE", "ONEUSDT"),
        ("booked half on $SOL", "SOLUSDT"),
        ("partial close on $ONE", "ONEUSDT"),
        ("closed partial $ETH", "ETHUSDT"),
        ("close 50% on $ONE", "ONEUSDT"),
        ("50% close on $DOGE", "DOGEUSDT"),
    ],
)
def test_half_and_partial_close_instructions_are_recognized_as_tp1(
    text: str, expected_symbol: str
) -> None:
    update = parse_source_management(text)
    assert update is not None
    assert update.symbol == expected_symbol
    assert update.action is ManagementAction.TP1_BOOKED


def test_symbol_less_stop_to_entry_targets_every_open_position() -> None:
    update = parse_source_management(
        "Going to sleep now, goodnight guys and dont forget to move your stoploss to entry❤️"
    )

    assert update is not None
    assert update.symbol is None
    assert update.action is ManagementAction.SL_TO_ENTRY


@pytest.mark.parametrize(
    "text",
    [
        "close everything now",
        "close half here",
        "if price comes back move stoploss to entry",
        "never move your stoploss to entry",
    ],
)
def test_symbol_less_closes_and_conditional_stops_stay_ambiguous(text: str) -> None:
    assert parse_source_management(text) is None


def test_bare_booking_with_symbol_maps_to_the_tp1_booking() -> None:
    update = parse_source_management(
        "$TIA 2.5R Up so far, book some profits here\n\n"
        "Timing is key remember, pick your entry right"
    )

    assert update is not None
    assert update.symbol == "TIAUSDT"
    assert update.action is ManagementAction.TP1_BOOKED


def test_symbol_less_booking_reaches_every_open_position() -> None:
    update = parse_source_management("Book some profits also❤️")

    assert update is not None
    assert update.symbol is None
    assert update.action is ManagementAction.TP1_BOOKED


@pytest.mark.parametrize(
    "text",
    [
        "booked profits on $TIA last week",
        "I booked some profits yesterday",
        "already booked profits on $WLD",
    ],
)
def test_historical_booking_narration_is_not_an_instruction(text: str) -> None:
    assert parse_source_management(text) is None


@pytest.mark.parametrize(
    "text",
    [
        "TAKE PROFIT 1.2 on $WLD",
        "$WLD LONGED @ 1.0 TAKE PROFIT 1.2 STOPLOSS 0.95",
    ],
)
def test_entry_template_targets_are_not_bookings(text: str) -> None:
    update = parse_source_management(text)

    # A target line must never authorize a half close. (The pre-existing
    # TP_BOOKED reading of "take profit ... on $SYM" only cancels owned pending
    # entries and is deliberately left unchanged here.)
    assert update is None or update.action is not ManagementAction.TP1_BOOKED


@pytest.mark.parametrize(
    "text",
    [
        "$PEPE close around entry  Will wait for better opportunity",
        "$PEPE close around entry",
        "$WLD close near entry",
        "$ENA close at be",
        "$WIF close it",
        "close it $WIF",
    ],
)
def test_close_around_entry_is_an_instruction_not_chatter(text: str) -> None:
    update = parse_source_management(text)

    assert update is not None
    assert update.action is ManagementAction.CLOSE


def test_negated_close_around_entry_stays_silent() -> None:
    assert parse_source_management("do not close $WIF around entry") is None


def test_half_close_at_entry_stays_a_tp1_booking() -> None:
    update = parse_source_management("closed half at entry $ONE")

    assert update is not None
    assert update.action is ManagementAction.TP1_BOOKED


def test_multi_symbol_management_yields_one_instruction_per_symbol() -> None:
    updates = parse_source_managements("$WLD $BTC TP2 booked")

    assert {update.symbol for update in updates} == {"WLDUSDT", "BTCUSDT"}
    assert all(update.action is ManagementAction.TP_BOOKED for update in updates)


def test_single_symbol_plural_parse_matches_the_singular_contract() -> None:
    text = "closed half $ONE position\n\nWill keep it running with half size"

    assert parse_source_managements(text) == [parse_source_management(text)]


def test_symbol_less_booking_is_the_only_form_that_fans_out() -> None:
    assert is_symbol_less_booking_text("Book some profits also❤️")
    assert not is_symbol_less_booking_text("$TIA 2.5R Up so far, book some profits here")


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("sl moved to 4.14 on $SNXX | Current risk 0.5R at sl", "4.14"),
        ("SL is now at 4.14 on $SNXX", "4.14"),
        ("moved stop loss to 4.14 $SNXX", "4.14"),
        ("stop loss at 4.14 on #SNXX", "4.14"),
        ("moving my $SNXX sl to 4.14", "4.14"),
    ],
)
def test_explicit_stop_move_carries_the_pinned_price(text: str, expected: str) -> None:
    from decimal import Decimal

    update = parse_source_management(text)

    assert update is not None
    assert update.symbol == "SNXXUSDT"
    assert update.action is ManagementAction.SL_MOVE
    assert update.target_price == Decimal(expected)


@pytest.mark.parametrize(
    "text",
    [
        "$SNXX LONG TRADE | ENTRY: 4.24 | TARGET: 5.26 | STOPLOSS: 4.072",
        "sl moved to 4.14 on $SNXX, if price holds",
        "$SNXX sl risk 0.5R at sl",
        "SL is below 4.14 on $SNXX",
    ],
)
def test_stop_move_requires_unconditional_management_cue(text: str) -> None:
    assert parse_source_management(text) is None


def test_stop_to_entry_still_wins_over_an_explicit_price_move() -> None:
    update = parse_source_management("move sl to entry on $SNXX, then trail to 4.14")

    assert update is not None
    assert update.action is ManagementAction.SL_TO_ENTRY
    assert update.target_price is None


def test_rave_close_signal_is_deterministic_management() -> None:
    updates = parse_source_managements("close $RAVE here -0.5R")

    assert len(updates) == 1
    assert updates[0].symbol == "RAVEUSDT"
    assert updates[0].action is ManagementAction.CLOSE
    assert looks_like_entry_signal("close $RAVE here -0.5R") is False


@pytest.mark.parametrize(
    "text",
    [
        "#RAVE $RAVE LONG TRADE\n\nENTRY: 0.128\nTARGET: 0.161\nSTOPLOSS: 0.1228",
        "longed $TIA here | Sl at 0.3902",
        "$PEPE LONG entry 0.000385",
        "BTCUSDT SHORT TRADE\nENTRY: 60000\nSTOPLOSS: 61000",
    ],
)
def test_management_fast_path_never_swallows_entry_announcements(text: str) -> None:
    assert looks_like_entry_signal(text) is True


def test_owned_close_with_a_trailing_intention_is_close_management() -> None:
    """LIVE 2026-11-23 #16585: "closed my $PUMP long will wait for momentum to settle".

    The message names the owned position and then describes the author's next
    move. The conditional guard treated "will wait" as a condition on the close,
    so the analyzer logged NO_ACTION and the bot held the position to its own
    stop 96 minutes later (-1.26 USDT).
    """
    text = "closed my $PUMP long will wait for momentum to settle"

    updates = parse_source_managements(text)

    assert len(updates) == 1
    assert updates[0].symbol == "PUMPUSDT"
    assert updates[0].action is ManagementAction.CLOSE
    assert looks_like_entry_signal(text) is False


@pytest.mark.parametrize(
    "text",
    [
        "closed my $WLD long",
        "I closed my $WLD long",
        "close my $WLD long now",
        "closed the $WLD position",
    ],
)
def test_owned_close_without_a_trailing_clause_is_close_management(text: str) -> None:
    updates = parse_source_managements(text)

    assert len(updates) == 1
    assert updates[0].symbol == "WLDUSDT"
    assert updates[0].action is ManagementAction.CLOSE


@pytest.mark.parametrize(
    "text",
    [
        "don't close my $PUMP long",
        "do not close my $PUMP long",
        "closed my laptop, watching $BTC",
        "closed my laptop while $BTC pumps",
    ],
)
def test_owned_close_negation_and_chatter_are_not_management(text: str) -> None:
    assert parse_source_managements(text) == []


def test_owned_half_close_still_routes_to_tp1() -> None:
    updates = parse_source_managements("closed half of my $PUMP long")

    assert len(updates) == 1
    assert updates[0].action is ManagementAction.TP1_BOOKED


@pytest.mark.parametrize(
    ("text", "symbol"),
    [
        pytest.param(
            "$PENGU closed here for 2R\n\nSo far almost 7R this week from $TAO $BTC $PENGU",
            "PENGUUSDT",
            id="pengu-16597",
        ),
        pytest.param(
            "$VVV closed fully here at 18% up\n\n"
            "I am happy with what I made this week so far:\n\n"
            "$PENGU 2R\n$BTC 4R\n$WLD -1R\n$TAO 4R\n$PEPE -1R\n"
            "$VVV 2R at tp1 and just closed fully for 4R in total",
            "VVVUSDT",
            id="vvv-16615",
        ),
        pytest.param(
            "close sndk in small profit\n\nGoing to sleep\n\nGoodnight",
            "SNDKUSDT",
            id="sndk-16602",
        ),
        pytest.param(
            "$PENGU closed for 2R, so far almost 7R this week from $TAO and $BTC",
            "PENGUUSDT",
            id="same-line-recap",
        ),
        pytest.param(
            "closed my $PUMP long, will wait for momentum on $BTC",
            "PUMPUSDT",
            id="owned-close-with-unrelated-ticker",
        ),
    ],
)
def test_close_targets_only_the_position_in_the_instruction(text: str, symbol: str) -> None:
    updates = parse_source_managements(text)

    assert [(update.symbol, update.action) for update in updates] == [
        (symbol, ManagementAction.CLOSE)
    ]
    assert parse_source_management(text) == updates[0]


@pytest.mark.parametrize(
    "text",
    [
        "close laptop",
        "close laptop, watching $BTC",
        "$BTC close my laptop",
        "closed my $BTC chart",
        "close it at entry",
        "close everything in profit",
        "$BTC close it?",
        "$BTC probably closing soon",
        "looking at BTC, might close it later",
        "if price dips, close my $BTC long",
        "if price dips:\nclose my $BTC long",
        "close my $BTC long unless it bounces",
        "do not close sndk in small profit",
        "closed my $BTC long yesterday",
        "$BTC closed for 4R last week",
        "$BTC 4R at tp1",
        "this week I made 7R from $BTC and $TAO",
    ],
)
def test_noninstruction_close_and_performance_chatter_abstains(text: str) -> None:
    assert parse_source_managements(text) == []
    assert parse_source_management(text) is None


@pytest.mark.parametrize(
    "text",
    [
        "$BTC and $ETH closed here",
        "close my $BTC long and our $ETH short here",
        "close $BTC here\nexit ETHUSDT now",
        "close $BTC here; exit ETHUSDT now",
    ],
)
def test_explicitly_scoped_multiple_closes_preserve_all_targets(text: str) -> None:
    updates = parse_source_managements(text)

    assert [(update.symbol, update.action) for update in updates] == [
        ("BTCUSDT", ManagementAction.CLOSE),
        ("ETHUSDT", ManagementAction.CLOSE),
    ]
    assert parse_source_management(text) is None


def test_management_lines_have_independent_symbol_scope() -> None:
    updates = parse_source_managements(
        "close $SNDK here\n$WLD\n$BTC\nTP2 booked\n\n$TAO 3R this week"
    )

    assert [(update.symbol, update.action) for update in updates] == [
        ("BTCUSDT", ManagementAction.TP_BOOKED),
        ("SNDKUSDT", ManagementAction.CLOSE),
        ("WLDUSDT", ManagementAction.TP_BOOKED),
    ]


@pytest.mark.parametrize(
    ("text", "symbol"),
    [
        pytest.param("SL hit on $PEPE", "PEPEUSDT", id="pepe-16592"),
        ("$PEPE hit SL, watching $BTC next", "PEPEUSDT"),
        ("stop loss hit at 4.14 on $SNXX", "SNXXUSDT"),
    ],
)
def test_explicit_source_stop_out_is_scoped_close_management(text: str, symbol: str) -> None:
    updates = parse_source_managements(text)

    assert [(update.symbol, update.action, update.target_price) for update in updates] == [
        (symbol, ManagementAction.CLOSE, None)
    ]


@pytest.mark.parametrize(
    "text",
    [
        "SL hit",
        "We discussed an SL hit while watching $BTC",
        "SL hit on $PEPE last week",
        "If price dips, SL hit on $PEPE",
        "$PEPE did not hit SL",
        "SL hit on $PEPE?",
    ],
)
def test_generic_historical_or_conditional_stop_out_is_not_management(text: str) -> None:
    assert parse_source_managements(text) == []
