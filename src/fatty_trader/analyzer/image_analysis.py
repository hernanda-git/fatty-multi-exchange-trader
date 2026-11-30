"""Image-plus-caption analysis with a deliberately small JSON contract."""

from __future__ import annotations

import hashlib
import json
import logging
import math
import re
from collections.abc import Callable, Sequence
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from fatty_trader.analyzer.codex_runner import CodexRunResult
from fatty_trader.analyzer.deterministic_parser import (
    caption_terms,
    source_entry_rejection,
    source_scalp_stands_down,
)
from fatty_trader.analyzer.source_guard import entry_stands_down
from fatty_trader.analyzer.trade_management import ManagementAction, SourceManagement
from fatty_trader.domain.enums import Direction
from fatty_trader.domain.models import CanonicalSignal


def image_source_revision(
    *,
    image_path: str,
    channel_id: int,
    message_id: int,
    text: str,
    canonical_revision: str | None = None,
    media_sha256: str | None = None,
) -> str:
    """Use intake's canonical identity, or hash real source identity and media bytes."""
    from fatty_trader.intake.media import MAX_MEDIA_BYTES

    with Path(image_path).open("rb") as image:
        content = image.read(MAX_MEDIA_BYTES + 1)
    if not content or len(content) > MAX_MEDIA_BYTES:
        raise ValueError("media is empty or exceeds its bound")
    digest = hashlib.sha256(content).hexdigest()
    if media_sha256 is not None and digest != media_sha256:
        raise ValueError("media does not match intake hash")
    if canonical_revision is not None:
        if re.fullmatch(r"[0-9a-f]{64}", canonical_revision) is None:
            raise ValueError("invalid canonical source revision")
        return canonical_revision
    identity = {
        "channel_id": channel_id,
        "message_id": message_id,
        "raw_text": text,
        "media_sha256": digest,
    }
    return hashlib.sha256(
        json.dumps(identity, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def image_classifier_prompt(text: str) -> str:
    return (
        "Analyze the attached trading chart together with the caption. Return ONLY a JSON object "
        "with exactly these top-level keys: message and setup. The message is a concise summary. "
        "The setup is an object with action (ENTER or CLOSE), asset, side, entry, stop_loss, "
        "take_profits, and any clearly marked levels; use null or [] when absent or unreadable. "
        "Only include an explicit, legible take-profit level in take_profits, not generic "
        "support or resistance. Never invent prices, timeframe, stop loss, or targets. "
        "Do not return a status, decision, or execution instruction.\nCAPTION:\n" + text
    )


def analyze_image_json(
    *,
    text: str,
    message_id: int,
    image_path: str,
    runner: Callable[[str, Sequence[str]], CodexRunResult] | Any,
) -> dict[str, Any]:
    del message_id  # retained in the API for traceable callers
    if not Path(image_path).is_file():
        return {"message": "Image analysis unavailable", "setup": {}}
    prompt = image_classifier_prompt(text)
    result = (
        runner(prompt, (image_path,))
        if callable(runner)
        else runner.run(prompt, image_paths=(image_path,))
    )
    if not result.succeeded:
        # A failing runner used to collapse into the same opaque payload as a missing
        # file, so a dead credential looked like "no signals" for days. The stderr is
        # already redacted and bounded by CodexRunner.
        logging.getLogger(__name__).warning(
            "image analysis failed: exit=%s timeout=%s reason=%s stderr=%s",
            result.exit_code,
            result.timed_out,
            result.failure_reason or "none",
            (result.stderr or "").strip().replace("\n", " ")[:300] or "none",
        )
        return {"message": "Image analysis unavailable", "setup": {}}
    try:
        raw = result.stdout.strip()
        start, end = raw.find("{"), raw.rfind("}")
        data = json.loads(raw[start : end + 1])
        if not isinstance(data, dict):
            raise ValueError("result is not an object")
        setup = data.get("setup")
        if not isinstance(setup, dict):
            setup = {}
        return {"message": str(data.get("message") or ""), "setup": setup}
    except (ValueError, TypeError, json.JSONDecodeError):
        return {"message": "Image analysis returned invalid JSON", "setup": {}}


_IMAGE_PRICE = r"\d+(?:\.\d+)?(?:[eE][+-]?\d+)?"
_IMAGE_ENTRY = re.compile(rf"({_IMAGE_PRICE})(?:\s*[-–—]\s*{_IMAGE_PRICE})?")
_IMAGE_TARGET = re.compile(_IMAGE_PRICE)


def _extract_first_decimal(value: Any) -> Decimal | None:
    match = _IMAGE_ENTRY.fullmatch(str(value).strip())
    return Decimal(match.group(1)) if match is not None else None


def _extract_targets(values: Any) -> tuple[Decimal, ...]:
    if values is None:
        return ()
    if not isinstance(values, (list, tuple)):
        values = (values,)
    prices = tuple(str(value).strip() for value in values)
    if not all(_IMAGE_TARGET.fullmatch(price) for price in prices):
        return ()
    return tuple(Decimal(price) for price in prices)


def signal_from_image_json(
    data: dict[str, Any], *, message_id: int, source_revision: str, original_text: str = ""
) -> CanonicalSignal | None:
    if (
        entry_stands_down(original_text)
        or source_entry_rejection(original_text)
        or source_scalp_stands_down(original_text)
    ):
        return None
    setup = data.get("setup")
    if not isinstance(setup, dict) or str(setup.get("action", "")).upper() != "ENTER":
        return None
    caption = str(data.get("message") or "").casefold()
    if entry_stands_down(caption) or source_entry_rejection(caption):
        return None
    try:
        source = caption_terms(original_text)
        model_pair = str(setup.get("asset") or setup.get("pair") or "").upper()
        model_pair = model_pair.replace("#", "").replace("$", "").removesuffix("USDT")
        model_side = str(setup.get("side") or setup.get("direction") or "").upper()
        # Do not apply levels from a chart interpreted as another asset or side.
        if (source.pair and model_pair and source.pair != model_pair) or (
            source.direction and model_side and source.direction.value != model_side
        ):
            return None
        pair = source.pair or model_pair
        direction = source.direction or Direction(model_side)

        entry = source.entry
        if entry is None:
            entry = _extract_first_decimal(setup.get("entry") or setup.get("entry_price"))
        if entry is None and isinstance(setup.get("levels"), dict):
            entry = _extract_first_decimal(setup["levels"].get("chart_entry_zone"))
        stop = source.stop
        if stop is None:
            stop = _extract_first_decimal(setup.get("stop_loss") or setup.get("stop"))
        if entry is None or stop is None or entry <= 0 or stop <= 0:
            return None

        targets = source.targets
        if not targets:
            chart_targets = _extract_targets(setup.get("take_profits") or setup.get("targets"))
            # Some charts label targets in a different decimal scale than the caption.
            aligned: list[Decimal] = []
            for target in chart_targets:
                if target <= 0:
                    return None
                scale = round(math.log10(float(entry / target)))
                aligned.append(target * (Decimal(10) ** scale) if 0 < abs(scale) <= 8 else target)
            targets = tuple(aligned)
        if not targets:
            return None

        return CanonicalSignal(
            source_message_id=message_id,
            source_revision=source_revision,
            pair_token=pair,
            direction=direction,
            entry_price=entry,
            stop_loss=stop,
            take_profits=targets,
        )
    except (InvalidOperation, OverflowError, TypeError, ValueError):
        return None


def management_from_image_json(data: dict[str, Any]) -> SourceManagement | None:
    setup = data.get("setup")
    if not isinstance(setup, dict) or str(setup.get("action", "")).upper() != "CLOSE":
        return None
    asset = str(setup.get("asset") or setup.get("pair") or "").upper()
    asset = asset.replace("#", "").replace("$", "").removesuffix("USDT")
    if not asset:
        return None
    return SourceManagement(symbol=f"{asset}USDT", action=ManagementAction.CLOSE)
