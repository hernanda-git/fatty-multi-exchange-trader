"""Exercise the real worker/image parser through fake model results, never providers."""

from __future__ import annotations

import json
from decimal import Decimal

import pytest
from test_analyzer_worker import Connection, media_message_cursor
from test_legacy_source_regressions import BTC_SCALP, MMT_CONDITIONAL

from fatty_trader.analyzer.codex_runner import CodexRunResult
from fatty_trader.analyzer.postgres_worker import process_received_batch
from fatty_trader.notifications import format_notification_html, should_deliver_to_telegram

CAPTION = "#WLD LONG ENTRY: 1 TARGET: 1.1 STOPLOSS: 0.95"
SETUP = {
    "action": "ENTER",
    "asset": "WLD",
    "side": "LONG",
    "entry": "1",
    "stop_loss": "0.95",
    "take_profits": ["1.1"],
}


def run_worker(
    tmp_path, caption, model_result, *, message_id=42, vision="enabled", expected_calls=1
):
    image = tmp_path / "chart.png"
    if vision != "missing":
        image.write_bytes(b"fake image; model runner does not read this")
    cursor = media_message_cursor(media_path=str(image) if vision != "absent" else None)
    row = cursor.rows[0]
    cursor.rows[0] = (*row[:2], message_id, row[3], caption, *row[5:])
    calls = []

    def runner(prompt, image_paths):
        calls.append((prompt, image_paths))
        if isinstance(model_result, Exception):
            raise model_result
        return model_result

    assert (
        process_received_batch(
            lambda: Connection(cursor),
            runner=runner,
            image_analysis_enabled=vision != "disabled",
            exchanges=("bitget",),
        )
        == 1
    )
    assert len(calls) == expected_calls
    return cursor


def payload(cursor):
    return json.loads(
        next(
            params[2]
            for statement, params in cursor.executed
            if "INSERT INTO notifications_outbox" in statement
            and not str(params[1]).startswith("vision-failed:")
        )
    )


def writes(cursor, table):
    return [params for statement, params in cursor.executed if f"INSERT INTO {table}" in statement]


@pytest.mark.parametrize(
    "result",
    [
        CodexRunResult(False, True, False, 1, "timeout", "", ""),
        CodexRunResult(True, False, False, 0, None, "not JSON", ""),
        OSError("image runner unavailable"),
    ],
)
def test_failed_image_preserves_explicit_text_and_truthful_notification(tmp_path, result):
    cursor = run_worker(tmp_path, CAPTION, result)
    assert len(writes(cursor, "canonical_signals")) == 1
    assert len(writes(cursor, "dispatches")) == 1
    note = payload(cursor)
    assert note["status"] == "FALLBACK_ACCEPTED"
    assert note["failure_class"] != "none"
    assert note["canonical_signal"] is True
    assert note["dispatches"] == 1
    assert note["image_analysis_status"] == "FAILED"


def test_failed_chart_only_abstains_and_reports_review(tmp_path):
    cursor = run_worker(tmp_path, "", CodexRunResult(False, True, False, 1, "timeout", "", ""))
    assert not writes(cursor, "canonical_signals")
    assert not writes(cursor, "source_management_updates")
    note = payload(cursor)
    assert note["status"] == "MANUAL_REVIEW"
    assert note["image_analysis_status"] == "FAILED"
    assert note["dispatches"] == 0


@pytest.mark.parametrize(
    "action,caption",
    [
        ("ENTER", CAPTION + " wait for confirmation"),
        ("ENTER", CAPTION + " do not enter"),
        ("CLOSE", "#WLD wait, do not close all position"),
        ("CLOSE", "#WLD do not close all position"),
        ("CLOSE", "#WLD don't book TP1; don't move SL to entry"),
    ],
)
def test_original_caption_veto_cannot_be_erased_by_image_summary(tmp_path, action, caption):
    setup = {**SETUP, "action": action}
    result = CodexRunResult(
        True, False, False, 0, None, json.dumps({"message": "Confirmed trade", "setup": setup}), ""
    )
    cursor = run_worker(tmp_path, caption, result)
    assert not writes(cursor, "canonical_signals")
    assert not writes(cursor, "source_management_updates")
    assert not writes(cursor, "dispatches")
    assert payload(cursor)["canonical_signal"] is False
    assert payload(cursor)["management_action"] is None


def test_successful_image_reports_actual_fanout_and_keeps_summary(tmp_path):
    result = CodexRunResult(
        True, False, False, 0, None, json.dumps({"message": "Confirmed trade", "setup": SETUP}), ""
    )
    cursor = run_worker(tmp_path, CAPTION, result)
    assert len(writes(cursor, "dispatches")) == 1
    note = payload(cursor)
    assert note["message"] == "Confirmed trade"
    assert note["status"] == "CODEX_SUCCEEDED"
    assert note["image_analysis_status"] == "SUCCEEDED"
    assert note["dispatches"] == 1


def vision_setup(setup):
    return CodexRunResult(
        True, False, False, 0, None, json.dumps({"message": "Chart read", "setup": setup}), ""
    )


def assert_review(cursor, reason):
    assert not writes(cursor, "canonical_signals")
    assert not writes(cursor, "dispatches")
    assert not writes(cursor, "source_management_updates")
    note = payload(cursor)
    assert note["status"] == "MANUAL_REVIEW"
    assert note["failure_class"] == reason
    assert note["dispatches"] == 0
    assert any(
        "entry_rejection_reason = COALESCE" in statement and params[0] == reason
        for statement, params in cursor.executed
    )
    review = next(
        json.loads(params[2])
        for statement, params in cursor.executed
        if "INSERT INTO notifications_outbox" in statement
        and str(params[1]).startswith("analysis-review:")
    )
    assert should_deliver_to_telegram(review)
    assert reason in format_notification_html(review)


@pytest.mark.parametrize("vision", ["enabled", "disabled"])
def test_mmt_condition_fails_closed_before_vision_or_text_can_flatten_it(tmp_path, vision):
    image_setup = {
        "action": "ENTER",
        "asset": "MMT",
        "side": "SHORT",
        "entry": "0.202",
        "stop_loss": "0.2095",
        "take_profits": ["0.19"],
    }
    cursor = run_worker(
        tmp_path,
        MMT_CONDITIONAL,
        vision_setup(image_setup),
        vision=vision,
        message_id=16625,
        expected_calls=0,
    )
    assert_review(cursor, "unsupported-source-stop-condition")


@pytest.mark.parametrize("prefix", ["@everyone ", ""])
@pytest.mark.parametrize(
    "vision,result,calls",
    [
        ("enabled", CodexRunResult(False, True, False, 1, "timeout", "", ""), 1),
        ("enabled", vision_setup({**SETUP, "asset": "BTC", "take_profits": ["63200"]}), 1),
        ("absent", None, 0),
    ],
)
def test_verified_btc_scalp_remains_stop_only_with_or_without_media(
    tmp_path, prefix, vision, result, calls
):
    cursor = run_worker(
        tmp_path, prefix + BTC_SCALP, result, message_id=16633, vision=vision, expected_calls=calls
    )
    assert len(writes(cursor, "dispatches")) == 1
    assert writes(cursor, "canonical_signals")[0][3:] == (
        "BTC",
        "LONG",
        Decimal("59900"),
        Decimal("59067"),
        "[]",
    )
    assert payload(cursor)["take_profits"] == []


@pytest.mark.parametrize(
    "asset,caption,entry,stop",
    [
        ("PENGU", "$PENGU shorted here @ 0.004285 area\n\nSL above 0.004372", "0.004285", "0.004372"),
        ("ZEC", "$ZEC SHORTED @ 690\n\nSl above 703.5", "690", "703.5"),
    ],
)
@pytest.mark.parametrize("case", ["missing", "disabled", "failed", "unreadable", "only-support"])
def test_chart_captions_need_a_readable_express_target(tmp_path, asset, caption, entry, stop, case):
    setup = {"action": "ENTER", "asset": asset, "side": "SHORT", "entry": entry, "stop_loss": stop}
    target = str(Decimal(entry) * Decimal("0.9"))
    result = {
        "failed": CodexRunResult(False, True, False, 1, "timeout", "", ""),
        "unreadable": vision_setup({**setup, "take_profits": [f"unreadable (near {target})"]}),
        "only-support": vision_setup({**setup, "levels": {"lower_marked_level": target}}),
    }.get(case)
    vision = case if case in {"missing", "disabled"} else "enabled"
    cursor = run_worker(
        tmp_path, caption, result, vision=vision, expected_calls=int(vision == "enabled")
    )
    assert_review(cursor, "missing-source-chart-target")


def test_complete_caption_survives_conflicting_vision(tmp_path):
    model = {**SETUP, "side": "SHORT", "entry": "1.5", "stop_loss": "2", "take_profits": ["1.3"]}
    cursor = run_worker(tmp_path, CAPTION, vision_setup(model))
    assert writes(cursor, "canonical_signals")[0][3:] == (
        "WLD", "LONG", Decimal("1"), Decimal("0.95"), '["1.1"]'
    )
    assert len(writes(cursor, "dispatches")) == 1
    assert payload(cursor)["status"] == "FALLBACK_ACCEPTED"


def test_readable_chart_only_supplements_missing_caption_fields(tmp_path):
    caption = "$PENGU shorted here @ 0.004285 area\n\nSL above 0.004372"
    model = {
        "action": "ENTER",
        "asset": "PENGU",
        "side": "SHORT",
        "entry": "0.0046",
        "stop_loss": "0.0048",
        "take_profits": ["0.00412", "0.0039"],
    }
    cursor = run_worker(tmp_path, caption, vision_setup(model))
    assert writes(cursor, "canonical_signals")[0][3:] == (
        "PENGU",
        "SHORT",
        Decimal("0.004285"),
        Decimal("0.004372"),
        '["0.00412", "0.0039"]',
    )
    assert payload(cursor)["status"] == "CODEX_SUCCEEDED"
    assert len(writes(cursor, "dispatches")) == 1


def test_chart_cannot_reverse_a_partial_caption_direction(tmp_path):
    caption = "#WLD LONG TRADE\n\nSL below 0.95"
    model = {**SETUP, "side": "SHORT", "entry": "1.5", "stop_loss": "2", "take_profits": ["1.3"]}
    cursor = run_worker(tmp_path, caption, vision_setup(model))
    assert_review(cursor, "missing-source-chart-target")
