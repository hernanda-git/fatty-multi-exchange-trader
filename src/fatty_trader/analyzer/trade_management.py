"""Recognize source-channel trade-management instructions without provider mutation."""

from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from enum import StrEnum

_EXPLICIT_SYMBOL = re.compile(r"[$#]([A-Z0-9]{1,15})\b", re.I)
_FULL_SYMBOL = re.compile(r"\b([A-Z0-9]{1,15}USDT)\b", re.I)
_NAMED_SYMBOL = r"(?:[$#][A-Z0-9]{1,15}\b|[A-Z0-9]{1,15}USDT\b)"
_SYMBOL_SEPARATOR = r"(?:\s*[,/&]\s*|\s+and\s+|\s+)"
_NAMED_SYMBOL_GROUP = rf"{_NAMED_SYMBOL}(?:{_SYMBOL_SEPARATOR}{_NAMED_SYMBOL})*"
_SYMBOL_HEADING = re.compile(
    rf"^(?:{_NAMED_SYMBOL_GROUP}\s*:?|"
    rf"(?P<caption>(?:long|short|longed|shorted)\s+{_NAMED_SYMBOL_GROUP}\s+here))$",
    re.I,
)
_RESERVED_SYMBOL_TOKENS = {
    "BE",
    "CLOSE",
    "ENTRY",
    "EXIT",
    "LONG",
    "SHORT",
    "SL",
    "STOPLOSS",
    "TARGET",
    "TARGETS",
    "TO",
    "TP",
    "TP1",
    "TRADE",
}
_TP_ACTION = r"(?:book(?:ed|ing)?|take(?:n)?|hit|done|smashed|here)"
_TP1_LEVEL = r"(?:tp\s*1|first\s+tp)"

_TP1 = re.compile(
    rf"(?:"
    rf"\b{_TP1_LEVEL}\b\s+(?:{_TP_ACTION}|on)\b"
    rf"|\b{_TP_ACTION}\b.*\b{_TP1_LEVEL}\b"
    rf"|^(?:{_NAMED_SYMBOL_GROUP}\s+)?#?{_TP1_LEVEL}(?:\s*[.!]|[^\x00-\x7F\w\s])*\s*$"
    rf"|\b(?:close|closed|closing|exit|exited|take|taken|took|book|booked|booking)\b.*(?:\b(?:half|partial)\b|50%)"
    rf"|(?:\b(?:half|partial)\b|50%).*\b(?:close|closed|closing|exit|exited|position|trade|booked|booking|profit)\b"
    rf")",
    re.I,
)

_TP_BOOKED = re.compile(
    rf"(?:"
    rf"\b(?:tp(?:\s*\d+)?|(?:first|second|third|fourth|fifth)\s+tp|take\s*profit(?:\s*\d+)?|full\s+tp)\b.*\b(?:{_TP_ACTION}|on\b)\b"
    rf"|\b(?:{_TP_ACTION}|on\b).*\b(?:tp(?:\s*\d+)?|(?:first|second|third|fourth|fifth)\s+tp|take\s*profit(?:\s*\d+)?|full\s+tp)\b"
    rf"|\bfull\s+tped\b"
    rf")",
    re.I,
)

_SL_TO_ENTRY = re.compile(
    r"\b(?:sl|stop\s*loss)\b.*\b(?:to|at)\s+(?:entry|be|breakeven)\b"
    r"|\b(?:move|moving|moved)\b.*\b(?:sl|stop\s*loss)\b.*\b(?:to|at)\s+(?:entry|be|breakeven)\b",
    re.I,
)

#: A stop move to an explicit price ("sl moved to 4.14 on $SNXX"). The parser
#: demands a management cue (move/shift/raise/trail or "now at") so an entry
#: template's "STOPLOSS 4.072" line can never be mistaken for a stop mutation.
#: Entry-signal markers are vetoed separately below.
_SL_MOVE = re.compile(
    r"(?is)"
    r"\b(?:sl|stop\s*loss|stoploss)\b[^\n]{0,30}?"
    r"\b(?:moved|move|moving|shift(?:ed|ing)?|raise[ds]?|raising|trail(?:ed|ing)?|"
    r"is\s+now|now)\b[^\n0-9]{0,15}?(?P<price1>\d+(?:\.\d+)?)"
    r"|\b(?:moved|move|moving|shift(?:ed|ing)?|raise[ds]?|raising|trail(?:ed|ing)?)\b"
    r"[^\n]{0,30}?\b(?:sl|stop\s*loss|stoploss)\b[^\n0-9]{0,15}?(?P<price2>\d+(?:\.\d+)?)"
    r"|\b(?:sl|stop\s*loss|stoploss)\b\s*(?:is\s+)?(?:now\s+)?(?:at|to)\s*"
    r"(?P<price3>\d+(?:\.\d+)?)"
)
_ENTRY_SIGNAL_MARKER = re.compile(
    r"(?is)\bENTRY\s*:|\bTARGETS?\s*:|\b(?:LONG|SHORT)\b[^\n]{0,50}\bSTOP\s*LOSS\b"
)

#: Entry announcements that a management fast path must never swallow. The
#: parser's own veto covers the full templates; the shorter "longed $TIA here |
#: Sl at 0.3902" form carries its stop on the entry line and would otherwise
#: look like an SL_MOVE.
_ENTRY_ANNOUNCEMENT = re.compile(
    r"(?is)\bENTRY\s*:|\bTARGETS?\s*:|\bSTOP\s*LOSS\b"
    r"|\b(?:LONG|SHORT)\s+TRADE\b"
    r"|\b(?:longed|shorted)\b[^\n]{0,40}\b(?:here|at|around|entry)\b"
    r"|\b(?:LONG|SHORT)\b[^\n]{0,20}\bENTRY\b"
)


def looks_like_entry_signal(text: str) -> bool:
    """Whether the message announces an entry and must reach the analyzer."""
    return bool(_ENTRY_ANNOUNCEMENT.search(text or ""))


_CLOSE_VERB = r"(?:close|closed|closing|exit|exited|exiting)"
_CLOSE_INTRO = r"(?:I\s+)?(?:(?:just|now|fully)\s+)*"
_CLOSE_OUTCOME = (
    r"(?:in\s+(?:(?:small|slight)\s+)?(?:profit|loss)"
    r"|(?:at|near|around)\s+(?:entry|be|breakeven)|for\s+[+-]?\d+(?:\.\d+)?R)\b"
)
_CLOSE_TAIL = (
    rf"(?=\s*(?:$|[,.:!]|[^\x00-\x7F\w\s]|{_CLOSE_OUTCOME}|[+-]?\d+(?:\.\d+)?R\b|"
    r"(?:all|full|fully|here|now|it|this\s+one|(?:the\s+)?(?:position|trade)|long|short|for)\b))"
)
_CLOSE_PREDICATE = rf"{_CLOSE_INTRO}{_CLOSE_VERB}\b{_CLOSE_TAIL}"
_NAMED_POSITION = rf"{_NAMED_SYMBOL}(?:\s+(?:long|short|position|trade)\b)?"
_CLOSE_DIRECT = re.compile(
    rf"^{_CLOSE_INTRO}{_CLOSE_VERB}\s+(?:(?:all|fully|here)\s+)*"
    rf"(?:(?:my|our|the|it|this\s+one|the\s+trade|on)\s+|{_CLOSE_OUTCOME}\s+(?:on\s+)?)?"
    rf"(?P<symbols>{_NAMED_POSITION}(?:{_SYMBOL_SEPARATOR}(?:(?:my|our|the)\s+)?"
    rf"{_NAMED_POSITION})*){_CLOSE_TAIL}",
    re.I,
)
_CLOSE_SUBJECT = re.compile(
    rf"^(?P<symbols>{_NAMED_SYMBOL_GROUP})\s*[:,–-]?\s*"
    # "$PUMP up more than 3R on my main account and closed here"
    rf"(?:(?:up|down)\b(?:(?!{_NAMED_SYMBOL}).)*?\band\s+)?"
    rf"(?:(?:trade|position|long|short|was|is)\s+)?{_CLOSE_PREDICATE}",
    re.I,
)
_CLOSE_FROM_HEADING = re.compile(rf"^{_CLOSE_PREDICATE}", re.I)
# A fresh source-confirmed stop-out invalidates the same owned exposure as
# an explicit close, including entry orders that have not filled yet.
_STOP_HIT_LABEL = r"(?:sl|stop\s*loss)"
_STOP_HIT_PRICE = r"(?:\s+at\s+(?:\$?\d[\d,]*(?:\.\d+)?|entry|be|breakeven)\b)?"
_STOP_HIT_DIRECT = re.compile(
    rf"^{_STOP_HIT_LABEL}\s+(?:was\s+)?hit{_STOP_HIT_PRICE}\s+on\s+"
    rf"(?P<symbols>{_NAMED_SYMBOL_GROUP}){_CLOSE_TAIL}",
    re.I,
)
_STOP_HIT_SUBJECT = re.compile(
    rf"^(?P<symbols>{_NAMED_SYMBOL_GROUP})\s*[:,–-]?\s*"
    rf"(?:hit\s+(?:(?:my|the)\s+)?{_STOP_HIT_LABEL}|{_STOP_HIT_LABEL}\s+(?:was\s+)?hit)"
    rf"\b{_STOP_HIT_PRICE}{_CLOSE_TAIL}",
    re.I,
)
# A bare lowercase ticker ("close sndk in small profit") needs an adjacent
# trading outcome. A bare object or ownership noun is not a symbol.
_CLOSE_BARE = re.compile(
    rf"^(?:close|exit)\s+(?P<symbol>[A-Z0-9]{{1,15}})\s+{_CLOSE_OUTCOME}",
    re.I,
)
_AMBIGUOUS_BARE_OBJECTS = {
    "ALL",
    "BOTH",
    "EVERYTHING",
    "FULL",
    "FULLY",
    "HERE",
    "IT",
    "LONGS",
    "MY",
    "NOW",
    "ON",
    "OUR",
    "POSITION",
    "POSITIONS",
    "SHORTS",
    "SOME",
    "THAT",
    "THE",
    "THEM",
    "THESE",
    "THIS",
    "THOSE",
    "TRADES",
    "YOUR",
}
# "closed my $PUMP long will wait for momentum to settle": the wait is the
# author's next intention, not a condition on the named close.
_CLOSE_FOLLOWUP = re.compile(r"(?:[,.!]\s*|\s+)(?:I\s+)?will\s+wait\b.*$", re.I)
_HALF_OR_PARTIAL = re.compile(r"\b(?:half|partial)\b|50%", re.I)
#: A booking instruction with no fraction and no TP label: the channel's
#: "$TIA 2.5R Up so far, book some profits here" and "Book some profits also".
#: Owner policy maps it to the existing TP1 booking (half close, stop to entry);
#: it is never a full close.
_BARE_BOOKING = re.compile(
    r"\b(?:book|booking|booked)\b[^\n]{0,30}?\bprofits?\b"
    r"|\bprofits?\b[^\n]{0,20}?\bbook(?:ed|ing)?\b"
    # "take some profit" must carry "some": a bare "take profit 1.2" is an entry
    # template target, not an instruction to close.
    r"|\b(?:take|took|taking)\s+some\s+profits?\b",
    re.I,
)
# A historical trade report is not an instruction.
_HISTORICAL_MANAGEMENT = re.compile(
    r"(?<![$#])\b(?:last\s+(?:week|month|night|time|day|year|monday|tuesday|wednesday|thursday|"
    r"friday|saturday|sunday)|yesterday|previous(?:ly)?|earlier|ago|"
    r"already\s+(?:booked|closed|exited|hit|taken)|the\s+other\s+day)\b",
    re.I,
)
_CONDITIONAL = re.compile(
    r"(?<![$#])\b(?:not|never|don['’]?t|if|when|unless|wait|waiting|"
    r"would|could|should|might|maybe|may)\b",
    re.I,
)
_CONDITION_HEADER = re.compile(
    rf"^(?:{_NAMED_SYMBOL_GROUP}\s+)?(?:if|when|unless|wait|waiting)\b", re.I
)
# "don't forget to move your stoploss to entry" is an instruction, not a veto.
_AFFIRMATIVE_REDIRECT = re.compile(r"\b(?:do\s+not|don['’]?t|never)\s+forget\s+to\b", re.I)


class ManagementAction(StrEnum):
    TP1_BOOKED = "TP1_BOOKED"
    TP_BOOKED = "TP_BOOKED"
    SL_TO_ENTRY = "SL_TO_ENTRY"
    SL_MOVE = "SL_MOVE"
    CLOSE = "CLOSE"


@dataclass(frozen=True)
class SourceManagement:
    """``symbol`` is None only for instructions that safely scope to every position."""

    symbol: str | None
    action: ManagementAction
    target_price: Decimal | None = None


def is_bare_booking_text(text: str) -> bool:
    """True when the text books profit without a fraction or a TP label.

    The channel writes "$TIA 2.5R Up so far, book some profits here" and
    "Book some profits also". Neither names how much, so the owner policy maps
    it to the existing TP1 booking (half close, stop to entry) instead of
    silently dropping the instruction.
    """
    for raw_line in (text or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if _is_noninstruction(line):
            continue
        if _HALF_OR_PARTIAL.search(line):
            # "booked half" is the explicit TP1 form and is matched earlier.
            continue
        if _BARE_BOOKING.search(line):
            return True
    return False


def is_symbol_less_booking_text(text: str) -> bool:
    """True when a booking instruction names no symbol and therefore fans out.

    Only this form is narrowed to positions already in profit at execution time;
    an instruction that names its symbol is executed exactly as written.
    """
    if not is_bare_booking_text(text):
        return False
    candidate = text or ""
    return not (_EXPLICIT_SYMBOL.search(candidate) or _FULL_SYMBOL.search(candidate))


def _symbol_candidates(text: str) -> set[str]:
    candidates = [match.group(1).upper() for match in _EXPLICIT_SYMBOL.finditer(text)]
    candidates.extend(match.group(1).upper() for match in _FULL_SYMBOL.finditer(text))
    return {
        _normalize_symbol(token)
        for token in candidates
        if _is_symbol_candidate(token)
    }


def _normalize_symbol(token: str) -> str:
    return token if token.endswith("USDT") else f"{token}USDT"


def parse_source_management(text: str) -> SourceManagement | None:
    """Return the single scoped management instruction, if there is exactly one."""
    updates = parse_source_managements(text)
    return updates[0] if len(updates) == 1 else None


def parse_source_managements(text: str) -> list[SourceManagement]:
    """Return the first scoped management instruction for each named position."""
    cleaned = _AFFIRMATIVE_REDIRECT.sub("please", text or "")
    allow_generic = not _symbol_candidates(cleaned)
    generic: SourceManagement | None = None
    updates: dict[str, SourceManagement] = {}
    heading: set[str] = set()
    conditional_paragraph = False
    for raw_line in cleaned.splitlines():
        line = raw_line.strip()
        if not line:
            heading.clear()
            conditional_paragraph = False
            continue
        conditional_paragraph |= _CONDITION_HEADER.match(line) is not None
        if conditional_paragraph:
            continue
        clauses = line.split(";")
        # A semicolon cannot lift a condition from a neighboring clause.
        if len(clauses) > 1 and any(
            _CONDITIONAL.search(_CLOSE_FOLLOWUP.sub("", clause)) for clause in clauses
        ):
            heading.clear()
            continue
        for raw_clause in clauses:
            clause = raw_clause.strip()
            close_symbols = _close_symbols(clause, heading)
            if close_symbols:
                for symbol in close_symbols:
                    updates.setdefault(symbol, SourceManagement(symbol, ManagementAction.CLOSE))
            elif not _is_noninstruction(clause):
                symbols = _symbol_candidates(clause) or heading
                if symbols and (action := _named_management(clause)) is not None:
                    kind, price = action
                    for symbol in symbols:
                        updates.setdefault(symbol, SourceManagement(symbol, kind, price))
                elif not symbols and allow_generic and generic is None:
                    generic = _generic_stop_management(clause)
            # Consecutive standalone ticker headings may scope the same action.
            scope = _SYMBOL_HEADING.fullmatch(clause)
            if scope is None or scope["caption"] is not None:
                heading.clear()
            if scope is not None:
                heading.update(_symbol_candidates(clause))

    if updates:
        return [updates[symbol] for symbol in sorted(updates)]
    return [generic] if generic is not None else []


def _is_noninstruction(text: str) -> bool:
    return "?" in text or bool(_CONDITIONAL.search(text) or _HISTORICAL_MANAGEMENT.search(text))


def _close_symbols(text: str, heading: set[str]) -> set[str]:
    """Extract only the symbols that are grammatical subjects or objects of a close."""
    clause = _CLOSE_FOLLOWUP.sub("", text)
    if _is_noninstruction(clause) or _HALF_OR_PARTIAL.search(clause):
        return set()
    match = (
        _CLOSE_DIRECT.match(clause)
        or _CLOSE_SUBJECT.match(clause)
        or _STOP_HIT_DIRECT.match(clause)
        or _STOP_HIT_SUBJECT.match(clause)
    )
    if match is not None:
        return _symbol_candidates(match["symbols"])
    bare = _CLOSE_BARE.match(clause)
    if bare is not None:
        token = bare["symbol"].upper()
        if (
            not token.isdigit()
            and token not in _AMBIGUOUS_BARE_OBJECTS
            and _is_symbol_candidate(token)
        ):
            return {_normalize_symbol(token)}
    if heading and not _symbol_candidates(clause) and _CLOSE_FROM_HEADING.match(clause):
        return heading
    return set()


def _named_management(text: str) -> tuple[ManagementAction, Decimal | None] | None:
    if _TP1.search(text):
        return ManagementAction.TP1_BOOKED, None
    if _TP_BOOKED.search(text):
        return ManagementAction.TP_BOOKED, None
    if _SL_TO_ENTRY.search(text):
        return ManagementAction.SL_TO_ENTRY, None
    stop_move = _stop_move_price(text)
    if stop_move is not None:
        return ManagementAction.SL_MOVE, stop_move
    if is_bare_booking_text(text):
        return ManagementAction.TP1_BOOKED, None
    return None


def _stop_move_price(text: str) -> Decimal | None:
    """Return the explicit stop price when the text is a stop-move instruction."""
    if _ENTRY_SIGNAL_MARKER.search(text):
        return None
    match = _SL_MOVE.search(text)
    if match is None:
        return None
    raw = match.group("price1") or match.group("price2") or match.group("price3")
    try:
        price = Decimal(raw)
    except (InvalidOperation, TypeError):
        return None
    return price if price.is_finite() and price > 0 else None


def _generic_stop_management(text: str) -> SourceManagement | None:
    """Honor a symbol-less stop or booking instruction for every open position.

    A symbol-less close stays ambiguous and is ignored. A symbol-less booking
    ("Book some profits also") reaches every open position because the owner
    made that policy explicit; the executor then books only the positions that
    are already in profit and records ``not-in-profit`` for the rest. Moving
    stops to entry is safe because every owned position already trades with a
    stop. Symbol-less parsing keeps the live lane from silently dropping the
    channel's most common reminder.
    """
    if _SL_TO_ENTRY.search(text):
        return SourceManagement(symbol=None, action=ManagementAction.SL_TO_ENTRY)
    if is_bare_booking_text(text):
        return SourceManagement(symbol=None, action=ManagementAction.TP1_BOOKED)
    return None


def _is_symbol_candidate(token: str) -> bool:
    base = token[:-4] if token.endswith("USDT") else token
    return (
        token not in _RESERVED_SYMBOL_TOKENS
        and base not in _RESERVED_SYMBOL_TOKENS
        and re.fullmatch(r"TP\d+", base) is None
    )
