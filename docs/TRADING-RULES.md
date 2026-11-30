# Trading rules and durable management safety

This document records the owner-selected behavior and the local implementation contract. It is not evidence of deployment, successful tests, provider-side order placement or a healthy live account. Historical audit documents describe the source at their audit point; use the integrated code and separately collected runtime evidence for current capability.

## Entry and automatic protection

- When a recent source signal has just passed a single quoted entry in the trade direction, enter 25% at market and leave 75% at the posted limit. The crossing must be within the configured lateness bound and source-receipt window. Otherwise rest the full limit at the quoted entry. Explicit immediate-market instructions without a price band can still use market.
- Both legs need stable child client order IDs rooted in the canonical dispatch and persisted ownership, order type, price and quantity before submission. Working LIMIT/partially filled legs remain owned and reconcilable across restart. They are not an excuse to bypass pending-order admission globally.
- If venue quantity step, minimum size/notional or maximum quantity cannot support the exact 25%/75% split, fail closed with a clear reason. Do not silently convert the split into a full-market order or invent target allocations.
- The total split quantity is sized on `4 * size_step`, with each child's own price minimum and market/LIMIT maximum checked before reservation. Admitted margin/notional use the final quantized total under the existing conservative valuation. Route selection and sizing share one observation time; a delayed account/position read must not convert a split-sized total into a different order route.
- A posted entry band is read from the original source revision. Submit a full limit at the adverse edge rounded inward, never an uncapped market order. Venue price improvement can fill a marketable limit at a more favorable price. An explicit limit order keeps its limit throughout sizing and submission.
- Keep native SL covering the entire live quantity. A single source target is the native TP; for multiple posted targets, reserve source TP1 booking for management and use only the final posted target as native full-residual TP. Persist the selected target, so restarts and existing position plans do not reinterpret the original list. An explicit stop-only setup has no synthetic TP.
- Existing account-baseline exposure is not bot-owned entry exposure. Preserve its exclusion from bot admission, lifecycle accounting and protection ownership.
- If a chart-equipped entry needs a target and neither the caption nor the chart supplies a readable one, send it for review. Do the same for unsupported candle-close stops; do not replace either price with a guess.
- Resting limits receive their initial native protection on dispatcher readback after a proved fill. The order has no native stop until the dispatcher observes that fill and verifies the plan. A claimed protection placement is never replayed by lifecycle recovery.

## Source booking and CLOSE

Source messages are management instructions, not new entry setups. A nonconditional/nonnegated instruction is required; an explicit, unambiguous symbol is required for every action except `SL_TO_ENTRY` and a booking instruction (see below). A symbol-less stop reminder ("don't forget to move your stoploss to entry") expands to one durable update per open position instead of being silently dropped. The analyzer durably queues management before marking a message analyzed; `(source_message_id, revision, symbol, action)` deduplicates the same instruction.

A booking with no fraction and no TP label ("$TIA 2.5R Up so far, book some profits here",
"Book some profits also") is an instruction, not commentary. It maps to `TP1_BOOKED` — half
close, then stop to entry — because that is the channel's own TP1 meaning. The symbol-less
form expands to every open position under owner policy, and the executor books only the
positions already in profit; the rest finish `failed` with `not-in-profit` and one operator
card. A barer target line ("TAKE PROFIT 1.2") is a target, never a half close. Past
narration ("booked profits last week") is not an instruction.

A management clause that names several targets ("$WLD $BTC TP2 booked") yields one update per
named symbol. Only symbols bound to a close instruction are closed; a recap of unrelated
symbols never expands its scope. Actions deduplicate independently by `(source_message_id, revision, symbol, action)`.

An owned close ("closed my $PUMP long will wait for momentum to settle") is an instruction even when the same line adds the author's next intention. The trailing clause is not a condition on the close; "wait" must not veto a close that already names its position (LIVE 2026-11-23, message #16585, 96 minutes and -1.26 USDT late).

Before any recognized booking TP or CLOSE is executed, stop all bot-owned remaining entry legs for that symbol, including when there is no open position. Use only exact durable ENTRY ownership and client order IDs. Never call symbol-wide cancel-all and never cancel native SL/TP, reduce-only closes, plan protection or unrelated/manual orders to accomplish this.

`cancel_pending_entries(symbol, management_id) -> bool` is the boundary: true means every owned remaining entry leg is proved terminal by provider readback. The entry execution lifecycle durably claims each cancellation before its POST. A repeated claim, crash or ambiguous response uses GET-only reconciliation; no blind cancel POST retry. Missing adapter wiring or an unproved result leaves management `reconciliation-pending`, never successful.

After proved cancellation, read provider positions again. A fill can race cancellation, so do not size a close from a pre-cancel position snapshot. The source mutation gate applies before cancellation as well as close/SL mutations.

### Action distinctions

- `CLOSE`: after cancellation, close the freshly observed full position reduce-only and require flat readback.
- `TP1_BOOKED`: after cancellation, close half of the freshly observed position, confirm reduction, then request SL at remaining entry. The final native target remains in place for the residual. The gateway fails closed when native SL replacement lacks a verified adapter.
- `TP_BOOKED`: generic TP and later numbered TP booked/taken/hit messages cancel the remainder only. They do not authorize another allocation, a partial/full close or SL replacement. TP1-specific parsing takes precedence. Numbered TP labels are not trade symbols.
- `SL_TO_ENTRY`: retains its existing stop-management behavior; it does not itself authorize cancellation of waiting entry. A symbol-less instruction enrolls one update per symbol whose newest dispatch is still `FILLED`/`PARTIALLY_FILLED`. A symbol that is already flat finishes `cancelled-flat`, never a false `failed` alert.

### Honest terminal outcomes

- `cancelled-flat`: cancellation was proved and a fresh position read found no open position, with no existing close POST intent for that management update. No close/TP execution is claimed or fabricated. A `SL_TO_ENTRY` on an already flat symbol also finishes here: the stop is moot, not a failure.
- `entries-cancelled`: a generic/later TP booking proved entry cancellation while an actual position remains; no close/TP fill is claimed.
- `reconciled`: the requested position mutation completed its existing provider readback contract.
- `reconciliation-pending`: cancellation or an existing/ambiguous mutation needs durable reconciliation. An earlier close intent plus a currently flat position alone must not be relabeled as cancellation-only success.

A source relay says management was detected/queued; it is not a provider execution confirmation. Duplicate messages and restart must not repost claimed cancels or previously intended closes.

### Enrollment, failure evidence, and the local lane

- Enrollment is durable or it is reported. Migration 35 requires every non-terminal
  `source_management_updates` row to carry a deadline, so the analyzer insert sets one
  (30 minutes: the execution budget, not the source window; the executor still re-checks
  the source revision before any mutation). Execution does not share the entry clock:
  analysis selection is decoupled from entry admission (60-minute backfill window), and
  management source age is capped by `BITGET_MANAGEMENT_MAX_SOURCE_AGE_SECONDS`
  (default 1800; set 300 for the old five-minute behaviour). An insert that cannot be
  proven is a failed
  message, not a silent one: `intake_state='FAILED'`, `entry_rejection_reason` records
  `analysis-failed:<Type>`, and one deduplicated `system-event` card is queued per
  message revision. A deterministic management instruction is re-enrolled after a
  failure that occurs later in the same message transaction.
- R is the price distance from entry to the signal's own stop (`entry - stop` for a SHORT,
  `stop - entry` for a LONG) times the bot's filled quantity. A source post's "2R" is
  informational: the bot never resizes or re-books from it, and a single-target signal has
  no TP1 level beyond that one target.
- The local fallback lane follows a verified venue stop move. After `TP1_BOOKED` (half
  close, stop to remaining entry) or `SL_TO_ENTRY`, the gateway updates the durable
  `fallback_protection` row to the same stop and residual quantity for a close-capable
  registration (proven epoch and environment). A legacy/absent row is untouched; a
  registry write failure parks the update for a GET-only retry. Without this sync the
  local lane would keep closing at the previous trigger.

### Kill-switch grain

A transient provider read failure (`provider-*-read-failed`,
`verified-close-evidence-unavailable`, an unavailable venue clock, or a failed
unknown-intent read) does not close the entry lane on one cycle: it must repeat
`BITGET_LATCH_TRANSIENT_STRIKES` times (default 3) and auto-releases on the first
clean cycle unless `BITGET_LATCH_TRANSIENT_AUTORELEASE=0`. Malformed provider
payloads and durable divergences (`unexpected-order`, `unexpected-position`, a
post-fill mismatch that has not been released) still latch immediately and only an
operator with an approval reference clears them.

## Evidence and verification responsibilities

Implementation boundaries: `analyzer/trade_management.py`, `execution/source_management.py`, `operator/bitget_gateway.py`, the dispatch entry execution adapter, live-intent storage and schema migration 25. Source-management storage reclaims pending updates for readback recovery, and orders by last update time so one unresolved item does not permanently starve later instructions.

Local regressions cover flat accounts with waiting entry, fills racing cancellation, unknown cancellation/restart, duplicate updates, mutation gates, generic/later booking semantics and truthful notification rendering. The entry lifecycle regressions must additionally prove exact-owned cancellation, protective-order survival and no cancellation POST retry after a persisted claim. The integration owner runs checks after all slices land. No verification or deployment claim is made by this document.

See [AGENTS.md](../AGENTS.md) for the agentic workflow and [PRODUCTION-LIVE-POLICY.md](PRODUCTION-LIVE-POLICY.md) for production admission/deployment constraints. Live enablement never clears safety gates or authorizes live mutations without the applicable approvals.

## Durable console trading

Console and private Telegram mutations use the same typed preview, authorization,
password-session digest-bound consent, durable job and worker authority. Telegram
cannot manufacture login/consent or maintain process-local confirmation tokens. Read-only operator
cards retain no provider mutation methods.

Manual MARKET and LIMIT entries have genuine `console_manual` dispatch provenance
bound to the authorized job and a short database-clock eligibility window; they
never create a fake Telegram message or claim source freshness. Explicit LIMIT
orders retain exact ENTRY ownership and cancellation claims. Optional manual margin
may only narrow the pinned 1-USDT cap; requested leverage is constrained to 5–20x,
venue bounds and the same liquidation guard. Source routing and its 25/75 policy are
unchanged. Preview reads only persisted, fresh, account-bound provider observations
and worker effective configuration, calls the same sizing policy without reservation,
and never prepares margin mode or leverage.

Selected closes cancel owned waiting entries, observe the position again, validate
the exact owned residual and persist a stable reduce-only close intent and verified
reservation binding before POST. The shared advisory-locked binding excludes a
second unresolved exit for the same reservation, including source-management exits.
Partial close evidence requires real provider fills and matching residual readback;
full close release additionally retains the existing authenticated flat/economic
contract. Ambiguous claims are GET-only on restart.

Native SL/TP modification retains the opposite exact plan, uses canonical root
`-sl`/`-tp` identities, persists intent before POST and requires strict full-quantity
readback. Repair places only missing plans. Immutable provider epochs can be recorded
only from initial owned entry readback or already-proved native/fallback ownership;
they are not an external-position adoption path. Fallback registration/update stays
behind its existing mutation gate and exact epoch. Disabling fallback additionally
requires proved native protection. External/baseline and account-wide close/cancel,
protective-plan cancellation, stream-mutation enablement and blind POST retry remain
policy-prohibited.

The dedicated account/environment console admission pause is checked at final ENTRY
eligibility, including automatic entries. It never disables required protection,
readback, cancellation or closes and never clears another safety latch. These are
source implementation contracts, not live execution or deployment evidence.
