import hashlib
import re
from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

from fatty_trader.analyzer.source_guard import entry_stands_down
from fatty_trader.domain.enums import Direction
from fatty_trader.domain.models import CanonicalSignal

_PRICE = r"\d+(?:\.\d+)?"
# Historical source fixtures can carry a literal "\n" before a price label.
_LABEL_START = r"(?:\b|(?<=\\n))"
_STOP = r"(?:STOPLOSS|STOP\s*LOSS|STOPPOSS|SL)"
_SIDE = r"LONGED|SHORTED|LONGING|SHORTING|LONG|SHORT"
_PAIR_FIRST = (
    r"(?:#|\$)?(?P<pair>[A-Z0-9]{1,20})(?:\s+[\$#](?P<pair2>[A-Z0-9]{1,20}))?"
)
_NATURAL_HEAD = (
    rf"(?:(?P<direction>{_SIDE})\s+(?:here\s+)?\$?(?P<pair>[A-Z0-9]{{1,20}})"
    rf"|(?:\$|#)?(?P<pair3>[A-Z0-9]{{1,20}})\s+(?P<direction2>{_SIDE}))\b"
)
_LIMIT_HEAD = (
    rf"{_PAIR_FIRST}\s+(?:limit\s+|placing\s+|placed\s+)?(?P<direction>{_SIDE})\b"
)
_AT_ENTRY = r"at|around|near|@|between"
_TARGET_PRICES = rf"{_PRICE}(?:\s*[-–—,/]\s*{_PRICE}){{0,4}}"
_LABELED_TARGET = re.compile(
    rf"{_LABEL_START}(?:TARGETS?|TPS?)\s*:?\s*(?P<tps>{_TARGET_PRICES})", re.I
)
_LABELED_STOP = re.compile(
    rf"{_LABEL_START}{_STOP}\b\s*:?\s*(?:(?:at|below|above)\s*:?\s*)?(?P<sl>{_PRICE})(?![\w.])",
    re.I,
)
_CANDLE_STOP = re.compile(
    rf"{_LABEL_START}{_STOP}\b[^\r\n;]*"
    rf"\b(?:clos(?:e|es|ing)\s+(?:above|below|over|under)|or\s+hard\s+{_STOP})\b",
    re.I,
)
_SIZE_POLICY = re.compile(
    r"\b(?:do\s+not|don['’]t|dont)\s+(?:go|enter|use|take)\s+(?:at\s+)?full\s+size\b",
    re.I,
)
_FRESH_PRICE_SCALP = re.compile(
    rf"(?ims)^\s*(?:@everyone\s+)?[\$#](?P<pair>[A-Z0-9]{{1,20}})\b[^\r\n$#]*\r?\n"
    rf"[^$#]*?^[ \t]*currently[ \t]+I[ \t]+took[ \t]+a[ \t]+"
    rf"(?P<direction>(?P<long>long)|short)[ \t]+"
    rf"scalp[ \t]+from[ \t]+(?:the[ \t]+)?(?P<entry>{_PRICE})[ \t]+level"
    rf"(?:[ \t]+we[ \t]+mentioned)?[.!]?[ \t]*\r?\n"
    rf"\s*{_STOP}\b[ \t]+(?(long)below|above)[ \t]+(?P<sl>{_PRICE})[.!]?\s*\Z",
)
_SCALP_RECAP_OR_WATCH = re.compile(
    r"\b(?:I\s+took\s+a\s+(?:long|short)\s+scalp|watch\s+zone"
    r"|watching\s+next\b[^\n]*\bfor\s+a\s+possible\b)\b",
    re.I,
)
_DIRECTIONS = {
    "LONGED": Direction.LONG,
    "LONGING": Direction.LONG,
    "LONG": Direction.LONG,
    "SHORTED": Direction.SHORT,
    "SHORTING": Direction.SHORT,
    "SHORT": Direction.SHORT,
}

_CHANNEL = re.compile(
    r"(?is)^\s*(?:#|\$)?(?P<pair>[A-Z0-9]{1,20})(?:\s+[\$#]?(?P<pair2>[A-Z0-9]{1,20}))?\s+"
    rf"(?P<direction>LONG|SHORT)\b\s+(?:TRADE\s+)?(?:ENTRY\s*:\s*|MARKET\s+)(?P<entry>{_PRICE}).*?"
    rf"(?:(?:TARGETS?|TPS?)\s*:?\s*(?P<tps>{_TARGET_PRICES}).*?)?"
    rf"{_LABEL_START}{_STOP}\b[^0-9]*(?P<sl>{_PRICE})\b.*?$",
    re.IGNORECASE | re.DOTALL,
)
_NATURAL_STOP_ONLY = re.compile(
    rf"^\s*{_NATURAL_HEAD}\s+(?:here\s+)?(?:{_AT_ENTRY})?\s*"
    rf"(?P<entry>{_PRICE}).*?{_LABEL_START}{_STOP}\b[^0-9]*(?P<sl>{_PRICE})\b.*?$",
    re.IGNORECASE | re.DOTALL,
)
_RIGID = re.compile(
    r"^\s*(?P<pair>[A-Z0-9]{1,20})\s+(?P<direction>LONG|SHORT)\s+MARKET\s+"
    r"SL\s+(?P<sl>\d+(?:\.\d+)?)\s+TP\s+(?P<tp>\d+(?:\.\d+)?)\s*$",
    re.IGNORECASE,
)
_LIMIT_ENTRY = re.compile(
    # "LIMIT LONG @", "LONG LIMIT PLACED @", "PLACED LONG LIMIT AT", "LONG @"
    rf"^\s*{_LIMIT_HEAD}\s*(?:limits?\s*)?(?:order\s*)?(?:placed\s*)?"
    rf"(?:{_AT_ENTRY})?\s*(?P<entry>{_PRICE}).*?"
    rf"(?:(?:TARGETS?|TPS?)\b[^0-9]*(?P<tps>{_TARGET_PRICES}).*?)?"
    rf"{_LABEL_START}{_STOP}\b[^0-9]*(?P<sl>{_PRICE})\b.*?$",
    re.IGNORECASE | re.DOTALL,
)
# The source also posts the same idea without any scalp/here marker:
#   "$ENA long, sl below 0.27845"
# so the shape required is: pair + a long/short verb first, and a stop-loss clause with a
# number last. Anything that merely mentions a stop mid-sentence stays unparsed, and an
# entry price in the text always wins (that path is tried before this one).
# The source occasionally splits a decimal ("TARGET: 0. 2037"); rejoining it stops
# the target parsing as zero. Kept separate from matching so no price is invented.
_SPLIT_DECIMAL = re.compile(r"(\d)\.\s+(\d)")


_SCALP_MARKET_STOP_ONLY = re.compile(
    rf"^\s*{_PAIR_FIRST}\s+(?P<direction>{_SIDE})\b(?:\s+trade|\s+scalp)?"
    rf"(?:\s+here(?:\s+at\s+(?:daily\s+)?(?:support|resistance))?)?\s*[,.:|]?\s*"
    rf"{_STOP}\b[^0-9]*(?P<sl>{_PRICE})\s*$",
    re.I,
)
_LABELED_ENTRY = re.compile(
    rf"(?im)(?:^[ \t]*ENTRY[ \t]*:|^\s*{_LIMIT_HEAD}(?:\s+TRADE)?\s+ENTRY[ \t]*:)"
    rf"\s*(?P<entry>{_PRICE})(?![\w.])"
)
_MARKET_HEAD = re.compile(rf"^\s*{_LIMIT_HEAD}\s+(?:TRADE\s+)?MARKET\b", re.I)
_HERE_HEAD = re.compile(
    rf"^\s*{_NATURAL_HEAD}(?:\s+scalp)?\s+here\b(?!\s+limit\b)", re.I
)
_MARKED_NATURAL_ENTRY = re.compile(
    rf"^\s*(?:{_LIMIT_HEAD}\s+(?:limits?\b\s*(?:order\s*)?(?:placed\s*)?"
    rf"(?:{_AT_ENTRY})?|(?:here\s+)?(?:{_AT_ENTRY})\s*)"
    rf"|(?P<verb>{_SIDE})\s+(?:here\s+)?[\$#](?P<asset>[A-Z0-9]{{1,20}})\s+"
    rf"(?:here\s+)?(?:{_AT_ENTRY})\s*)\s*(?P<entry>{_PRICE})(?![\w.])",
    re.I,
)
_SIDE_HEADER = re.compile(rf"^\s*{_NATURAL_HEAD}", re.I)
_LIMIT_SIDE_HEADER = re.compile(rf"^\s*{_LIMIT_HEAD}", re.I)
_RANGE_END = re.compile(rf"\s*(?:[-–—]|\bto\b|\band\b)\s*(?P<edge>{_PRICE})(?![\w.])", re.I)
_ADDITIONAL_EDGE = re.compile(r"\s*(?:[-–—,/]|to\b|and\b)\s*[-+]?\d", re.I)


def source_entry_rejection(text: str) -> str | None:
    """Safety conditions the canonical price-only entry cannot represent."""
    if _CANDLE_STOP.search(text):
        return "unsupported-source-stop-condition"
    if _SIZE_POLICY.search(text):
        return "unsupported-source-size-policy"
    return None


def source_scalp_stands_down(text: str) -> bool:
    return _SCALP_RECAP_OR_WATCH.search(text) is not None and (
        _FRESH_PRICE_SCALP.match(_SPLIT_DECIMAL.sub(r"\1.\2", text)) is None
    )


def is_declared_stop_only_scalp(text: str) -> bool:
    """The live first-person scalp announcement carries its own complete stop-only plan."""
    return (
        not entry_stands_down(text)
        and source_entry_rejection(text) is None
        and _FRESH_PRICE_SCALP.match(_SPLIT_DECIMAL.sub(r"\1.\2", text)) is not None
    )


def source_entry_range(text: str) -> tuple[Decimal, Decimal] | None:
    """Recover two unambiguous source entry edges, in the order they were written."""
    text = _SPLIT_DECIMAL.sub(r"\1.\2", text)
    if entry_stands_down(text) or source_entry_rejection(text) is not None:
        return None
    labeled = list(_LABELED_ENTRY.finditer(text))
    natural = _MARKED_NATURAL_ENTRY.match(text)
    if len(labeled) > 1 or (labeled and natural):
        return None
    entry = labeled[0] if labeled else natural
    if entry is None:
        return None
    edge = _RANGE_END.match(text, entry.end())
    if edge is None or _ADDITIONAL_EDGE.match(text, edge.end()):
        return None
    if edge.group().lstrip().casefold().startswith("and") and not re.search(
        r"\bbetween\s+", entry.group(), re.I
    ):
        return None
    first, second = Decimal(entry["entry"]), Decimal(edge["edge"])
    return (first, second) if first > 0 and second > 0 else None


def source_market_entry(text: str) -> bool:
    """Identify unbounded market declarations, including immediate 'here' entries."""
    if entry_stands_down(text) or source_entry_rejection(text) or source_entry_range(text):
        return False
    text = _SPLIT_DECIMAL.sub(r"\1.\2", text)
    return (
        _MARKET_HEAD.match(text) is not None
        or _HERE_HEAD.match(text) is not None
        or _SCALP_MARKET_STOP_ONLY.match(text) is not None
    )


@dataclass(frozen=True)
class CaptionTerms:
    pair: str | None
    direction: Direction | None
    entry: Decimal | None
    stop: Decimal | None
    targets: tuple[Decimal, ...]


def caption_terms(text: str) -> CaptionTerms:
    """Read explicit caption fields independently, for a chart that fills missing fields."""
    text = _SPLIT_DECIMAL.sub(r"\1.\2", text)
    full = _explicit_match(text)
    marked = _MARKED_NATURAL_ENTRY.match(text)
    header = full or marked or _LIMIT_SIDE_HEADER.match(text) or _SIDE_HEADER.match(text)
    fields = header.groupdict() if header is not None else {}
    pair = fields.get("pair2") or fields.get("pair3") or fields.get("pair") or fields.get("asset")
    side = fields.get("direction") or fields.get("direction2") or fields.get("verb")
    entry_match = _LABELED_ENTRY.search(text)
    stop_match = _LABELED_STOP.search(text)
    entry = fields.get("entry") or (entry_match["entry"] if entry_match is not None else None)
    stop = fields.get("sl") or (stop_match["sl"] if stop_match is not None else None)
    return CaptionTerms(
        pair.upper().removesuffix("USDT") if pair else None,
        _DIRECTIONS[side.upper()] if side else None,
        Decimal(entry) if entry is not None else None,
        Decimal(stop) if stop is not None else None,
        _take_profits(text, fields),
    )


def _explicit_match(text: str) -> re.Match[str] | None:
    return (
        _FRESH_PRICE_SCALP.match(text)
        or _CHANNEL.match(text)
        or _NATURAL_STOP_ONLY.match(text)
        or _RIGID.match(text)
        or _LIMIT_ENTRY.match(text)
    )


def _take_profits(text: str, fields: dict[str, str | None]) -> tuple[Decimal, ...]:
    targets = _LABELED_TARGET.search(text)
    value = fields.get("tps") or fields.get("tp") or (targets["tps"] if targets else None)
    return tuple(Decimal(price) for price in re.findall(_PRICE, value)) if value else ()


def parse_explicit_signal(
    text: str,
    *,
    message_id: int,
    market_price_lookup: Callable[[str], Decimal | None] | None = None,
) -> CanonicalSignal | None:
    """Accept explicit trade syntax with source prices or an observed market price.

    ``market_price_lookup`` is required whenever the source says market or states
    only a stop. Missing market data never permits an invented entry.
    """
    text = _SPLIT_DECIMAL.sub(r"\1.\2", text or "")
    if entry_stands_down(text) or source_entry_rejection(text) or source_scalp_stands_down(text):
        return None
    match = _explicit_match(text)
    if match is None:
        return _scalp_market_signal(
            text, message_id=message_id, market_price_lookup=market_price_lookup
        )
    try:
        fields = match.groupdict()
        direction = _DIRECTIONS[(fields.get("direction") or fields["direction2"]).upper()]
        stop_loss = Decimal(match["sl"])
        take_profits = _take_profits(text, fields)
        pair_token = (
            (fields.get("pair2") or fields.get("pair3") or match["pair"]).upper().removesuffix("USDT")
        )
        if not fields.get("entry") and not take_profits:
            return None
        if fields.get("entry"):
            entry = Decimal(match["entry"])
        else:
            if market_price_lookup is None:
                return None
            lookup_entry = market_price_lookup(pair_token)
            if lookup_entry is None or not lookup_entry.is_finite() or lookup_entry <= 0:
                return None
            entry = lookup_entry
        return CanonicalSignal(
            source_message_id=message_id,
            source_revision=hashlib.sha256(text.encode("utf-8")).hexdigest(),
            pair_token=pair_token,
            direction=direction,
            entry_price=entry,
            stop_loss=stop_loss,
            take_profits=take_profits,
        )
    except (InvalidOperation, ValueError):
        return None


def _scalp_market_signal(
    text: str,
    *,
    message_id: int,
    market_price_lookup: Callable[[str], Decimal | None] | None,
) -> CanonicalSignal | None:
    """Turn a stop-only scalp message into a market-entry signal, or refuse.

    Refusal is the default: without a price source, or when the current market has
    already crossed the stated stop, there is no tradable setup. CanonicalSignal's own
    geometry validator rejects a long whose stop sits at or above its entry (and the
    mirror case for shorts), so a dead scalp can never become a signal.
    """
    match = _SCALP_MARKET_STOP_ONLY.match(text)
    if match is None or market_price_lookup is None:
        return None
    pair_token = (match.groupdict().get("pair2") or match["pair"]).upper().removesuffix("USDT")
    entry = market_price_lookup(pair_token)
    if entry is None or not entry.is_finite() or entry <= 0:
        return None
    try:
        return CanonicalSignal(
            source_message_id=message_id,
            source_revision=hashlib.sha256(text.encode("utf-8")).hexdigest(),
            pair_token=pair_token,
            direction=_DIRECTIONS[match["direction"].upper()],
            entry_price=entry,
            stop_loss=Decimal(match["sl"]),
            take_profits=(),
        )
    except (InvalidOperation, ValueError):
        return None
