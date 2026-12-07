from dataclasses import dataclass, field
from datetime import datetime
from typing import Optional

import config


@dataclass
class TradeContext:
    """Complete snapshot of a trade's state at a given moment.

    Ensures that any decision (message classification, TP assignment,
    BE move, close, notify) has access to the REAL STATE instead of
    applying blind rules. Built via Signal.build_context() by querying
    MT5 for live data (n_open, P&L floating, current_price).

    Fields:
      • channel, signal_id, direction, entry_price : identification
      • tps, sl                                   : configured levels
      • n_initial, n_open                          : counts (in-memory vs MT5)
      • open_tickets_pnl                           : floating P&L per open ticket
      • floating_pnl_total                         : sum
      • elapsed_min                                : time since signal_received
      • current_price                              : relevant bid/ask
      • be_armed                                   : whether BE has already fired
    """
    channel: str
    signal_id: str
    direction: str
    entry_price: Optional[float]
    tps: list
    sl: Optional[float]
    n_initial: int             # how many positions were opened in total
    n_open: int                # how many are still open in MT5 now
    open_tickets_pnl: list     # [(ticket, pnl_floating), ...]
    floating_pnl_total: float
    elapsed_min: float
    current_price: Optional[float]
    be_armed: bool

    def summary_oneline(self) -> str:
        """One-line summary for logs."""
        return (f"{self.channel} {self.direction} entry={self.entry_price} "
                f"open={self.n_open}/{self.n_initial} "
                f"pl={self.floating_pnl_total:+.2f} "
                f"price={self.current_price} elapsed={self.elapsed_min:.1f}min")


@dataclass
class Signal:
    channel: str          # "canal1" | "canal2"
    message_id: int
    direction: str        # "BUY" | "SELL"
    timestamp: datetime = field(default_factory=datetime.utcnow)

    # Signal data (filled when the full text arrives)
    range_low:  Optional[float] = None
    range_high: Optional[float] = None
    tps:  list = field(default_factory=list)
    sl:   Optional[float] = None

    # MT5 tickets
    market_ticket:      Optional[int]   = None  # first market order
    market_fill_price:  Optional[float] = None  # market fill price
    dca_tickets:     list = field(default_factory=list)   # filled limit orders
    pending_tickets: list = field(default_factory=list)   # pending limit orders
    # Extra legs of a STACKED entry (the risk engine authorized one total lot
    # and it was split into several smaller market positions). The first leg
    # lives in market_ticket; every additional leg is listed here.
    stack_tickets:   list = field(default_factory=list)

    # ─── Double Market: ADDITIONAL market tickets beyond market_ticket ───────
    # When STRATEGY_DOUBLE_MARKET_ENABLED is active, we open a second
    # market position simultaneously with a different TP (TP3 by default).
    # The extra ticket goes here and is included in `all_filled_tickets`.
    # tp_overrides[ticket] maps each ticket to its specific TP.
    extra_market_tickets:    list = field(default_factory=list)
    extra_market_fill_prices: list = field(default_factory=list)

    # Flags
    dca_placed: bool = False
    levels_predicted: bool = False  # TPs/SL come from the predictor, not the channel
    status: str = "open"  # "open" | "closed"

    # ─── Per-signal strategies (point 1, 4, 7) ──────────────────────────────
    # Lot size multiplier (1.0 normal, 0.5 HIGH RISK)
    lot_multiplier: float = 1.0

    # Cap for the TP index in stepped mode (None = no cap, use highest TP).
    # Post-SL momentum: cap=3 → all positions >=3 use tps[3] (TP4),
    # never tps[4] (TP5) which has a bad EV/exposure ratio.
    max_tp_index: Optional[int] = None

    # Timestamp at which the position must be force-closed (defensive TIME-STOP).
    # None = disabled (no time stop).
    time_stop_at: Optional[datetime] = None

    # Is this a HIGH RISK signal? (logging and debug)
    is_high_risk: bool = False

    # ─── Per-channel strategies (validated IS/OOS 2026 with real M1) ─────────
    # Entry mode (None = legacy):
    #   "market_only" → 1 single market position (channel 1 without range)
    #   "extremes"    → 1 market + 1 limit at the opposite range extreme (channel 1 with range)
    #   "intra_dca"   → N positions equally spaced within the range (channel 2)
    entry_mode: Optional[str] = None

    # Index (0-based) of the TP that closes ALL positions (single TP per channel).
    # None = legacy stepped behavior (pos i → tps[i]).
    # Channel 1: TP3 (idx=2) | Channel 2: TP4 (idx=3)
    target_tp_index: Optional[int] = None

    # Index (0-based) of the TP that triggers the BE move (move SL to entry).
    # None = no automatic BE.
    # Channel 2: TP1 (idx=0) protects OOS drawdown from $1050 → $893
    be_at_tp_index: Optional[int] = None

    # Has BE already fired for this signal? (internal, do not touch)
    be_armed: bool = False

    # Tickets explicitly closed by a CLOSE_FIRST action.
    # Filled in listener.py when executing the action. Used in
    # _classify_closures to tag those closes as "CLOSE_FIRST"
    # instead of "MANUAL" (they are not TPs or SL, they are management closes).
    close_first_tickets: list = field(default_factory=list)

    # ─── Strategy C — CLOSE_FIRST BE rescue (canal2) ─────────────────────────
    # When CLOSE_FIRST arrives WITHOUT profit, instead of closing at market at
    # a loss we set TP=BE on all positions and arm a time-stop.
    # These fields coordinate the rescue branch with its time-stop task.
    #   close_first_be_armed   : True while the BE-rescue branch is active.
    #   close_first_be_deadline: UTC datetime when the time-stop should close
    #                            at market whatever remains open. None = inactive.
    close_first_be_armed: bool = False
    close_first_be_deadline: Optional[datetime] = None

    # TP override per ticket. Mapping ticket_id → TP index in self.tps.
    # Used by `rescue_market` logic (adverse case C) to assign TP4/TP5
    # to the rescue ticket (optimal entry at an adverse price) without breaking
    # the stepped TP of the rest. When _apply_sl_tp processes a ticket present in
    # this dict, it uses tps[tp_overrides[ticket]] instead of tp_for_position(i).
    tp_overrides: dict = field(default_factory=dict)

    # REAL SL per ticket after it was moved by a channel management message
    # (MOVE_SL_TO_BE, MOVE_SL_TO_PRICE, BE-trailing). Mapping ticket → sl.
    # `sl` (above) is the PROVIDER's SL. When the channel moves a position's SL,
    # MT5 is updated but `sl` is NOT — and then
    # _classify_closures compared the close against the old SL and tagged it
    # "MANUAL", and the BE-trailing logic used a stale baseline when deciding
    # whether a new SL "improves". pending_actions fills this dict when
    # CONFIRMING the MODIFY_SLTP in MT5 (retcode OK), not when enqueuing it —
    # so it only reflects SLs that were actually applied.
    sl_by_ticket: dict = field(default_factory=dict)

    # ─── Layered logic Stage 2 ──────────────────────────────────────────────
    # Action to apply when the range arrives and the market position ended up
    # ADVERSELY outside the range (case C). Set from config.STRATEGY_Cx_ADVERSE_ACTION
    # in the listener when creating the signal. Default "close" (= legacy safety).
    #   "close"               — close market, do not open limits.
    #   "hold_with_limits"    — keep market + open limits (pure DCA).
    #   "hold_no_limits"      — keep market without limits.
    #   "hold_sl_to_extreme"  — keep market with SL at the range extreme.
    adverse_action: str = "close"

    # Internal flag: has the Stage 2 decision already been applied? (prevents
    # re-applying when the next edit re-calls _update_signal_from_parsed)
    range_safety_applied: bool = False

    # ─── Pending correction after channel typo ──────────────────────────────
    # When the channel sends values inconsistent with the direction (trader typo,
    # e.g. SL=4796 for BUY @ 4704), the listener RECORDS here that it is
    # waiting for a correction instead of applying the inconsistent value.
    # Structure:
    #   {
    #     "since_utc": datetime,        # when the typo was detected
    #     "field": "sl" | "tps" | "both",
    #     "received_value": value,
    #     "kept_value": value,           # what we keep (predictor or previous)
    #     "reason": str,                 # from the levels_consistent_with_direction helper
    #     "notified_urgent": bool,       # already notified user as URGENT?
    #   }
    # The watchdog (main._pending_correction_watchdog) checks every 30s and
    # sends an URGENT notify after 60s without correction. When a consistent
    # correction arrives, this dict is cleared.
    pending_correction: dict = field(default_factory=dict)

    @property
    def all_filled_tickets(self) -> list:
        """All open tickets: main market + extra markets + DCAs.

        Order: [market_ticket, *extra_market_tickets, *dca_tickets].
        The index within this list is used in tp_for_position() to assign
        the stepped TP, unless the ticket is in tp_overrides (case
        rescue_market or double_market).
        """
        tickets = []
        if self.market_ticket:
            tickets.append(self.market_ticket)
        tickets.extend(self.extra_market_tickets)
        tickets.extend(self.stack_tickets)
        tickets.extend(self.dca_tickets)
        return tickets

    @property
    def magic(self) -> int:
        """MT5 magic number corresponding to this signal's channel."""
        return config.magic_for(self.channel)

    @property
    def effective_lot(self) -> float:
        """Actual lot size applying the multiplier. Minimum 0.01 (minimum lot)."""
        raw = config.LOT_SIZE * self.lot_multiplier
        # Round to the broker's minimum lot (0.01 on Vantage Standard)
        return max(0.01, round(raw, 2))

    def tp_for_position(self, position_index: int,
                        n_total_open: Optional[int] = None) -> Optional[float]:
        """TP that closes each position.

        target_tp_index mode: ALL to the same fixed TP.

        Stepped mode (default): position i → tps[i] with optional cap.
            market → TP1, DCA1 → TP2, DCA2 → TP3, etc.

        position_index: 0 = market, 1+ = DCAs.
        n_total_open: reserved (no longer used), kept for compatibility.
        """
        if not self.tps:
            return None

        # target_tp_index mode: single TP, ignores context
        if self.target_tp_index is not None:
            idx = min(self.target_tp_index, len(self.tps) - 1)
            return self.tps[idx]

        # Stepped: pos i → tps[i] with optional cap
        idx = position_index
        if self.max_tp_index is not None:
            idx = min(idx, self.max_tp_index)

        if idx >= len(self.tps):
            return self.tps[-1]
        return self.tps[idx]

    def be_trigger_price(self) -> Optional[float]:
        """Price of the TP that triggers the BE move (move SL to entry).

        Returns None if BE is not configured or there are no TPs.
        """
        if self.be_at_tp_index is None or not self.tps:
            return None
        idx = min(self.be_at_tp_index, len(self.tps) - 1)
        return self.tps[idx]

    def build_context(self) -> TradeContext:
        """Builds a snapshot of the current trade state by querying MT5.

        SAFE: if MT5 does not respond, returns a TradeContext with partial data
        (n_open=0, current_price=None) instead of crashing.

        Use to feed Gemini, TP allocation decisions, BE, notify.
        """
        try:
            import MetaTrader5 as mt5
            import config as _config

            # Open positions in MT5 among those we originally opened
            open_pnls = []
            n_open = 0
            for ticket in self.all_filled_tickets:
                pos = mt5.positions_get(ticket=ticket)
                if pos:
                    open_pnls.append((int(ticket), float(pos[0].profit)))
                    n_open += 1
            floating_total = sum(p for _, p in open_pnls)

            # Current tick
            current_price = None
            try:
                tick = mt5.symbol_info_tick(_config.MT5_SYMBOL)
                if tick:
                    # For BUY the relevant close price is bid; for SELL ask
                    current_price = float(tick.bid if self.direction == "BUY" else tick.ask)
            except Exception:
                pass

            elapsed_s = (datetime.utcnow() - self.timestamp).total_seconds()

            return TradeContext(
                channel=self.channel,
                signal_id=f"{self.channel}_{self.message_id}",
                direction=self.direction,
                entry_price=self.market_fill_price,
                tps=list(self.tps),
                sl=self.sl,
                n_initial=len(self.all_filled_tickets),
                n_open=n_open,
                open_tickets_pnl=open_pnls,
                floating_pnl_total=round(floating_total, 2),
                elapsed_min=round(elapsed_s / 60, 1),
                current_price=current_price,
                be_armed=self.be_armed,
            )
        except Exception as e:
            # Defensive: never crash, return minimal context
            print(f"[TradeContext] error build_context: {e}")
            return TradeContext(
                channel=self.channel,
                signal_id=f"{self.channel}_{self.message_id}",
                direction=self.direction,
                entry_price=self.market_fill_price,
                tps=list(self.tps),
                sl=self.sl,
                n_initial=len(self.all_filled_tickets),
                n_open=0,
                open_tickets_pnl=[],
                floating_pnl_total=0.0,
                elapsed_min=0.0,
                current_price=None,
                be_armed=self.be_armed,
            )


class StateManager:
    def __init__(self):
        self._signals: dict[str, Signal] = {}

    def _key(self, channel: str, message_id: int) -> str:
        return f"{channel}_{message_id}"

    def add(self, signal: Signal) -> str:
        key = self._key(signal.channel, signal.message_id)
        # Batch C detector: silent overwrite. If the key already exists and
        # points to ANOTHER Signal object, the old one is lost without trace. This
        # should only happen with subtle bugs (incorrect resync, double
        # processing of the same signal, etc.). Re-adding the same object (the
        # idempotent case) is not considered an overwrite.
        existing = self._signals.get(key)
        if existing is not None and existing is not signal:
            try:
                import journal as _j_so
                _j_so.anomaly(key, "naked", "warning",
                              "state.add overwrote a live Signal — "
                              "lost the previous reference (possible "
                              "orphan MT5 tickets in the old one)",
                              previous_status=existing.status,
                              previous_tickets=existing.all_filled_tickets,
                              previous_message_id=existing.message_id,
                              new_message_id=signal.message_id,
                              new_direction=signal.direction)
            except Exception:
                pass
        self._signals[key] = signal
        return key

    def alias(self, signal: Signal, alt_message_id: int) -> str:
        """Registers this signal under an ADDITIONAL message_id.

        Use case: channel 1 first sends a sticker (msg_id=A) that triggers
        the market entry. Then, ~30-90s later, it sends a TEXT message
        with TPs/SL (msg_id=B). All subsequent management messages
        (photos with captions like 'Move SL to BE', 'TP1 HIT', etc.) are
        REPLIES to message B, not to sticker A.

        Without this function, state.get(channel, B) would return None and the bot
        would silently ignore all channel 1 management. Calling
        alias(signal, B) in _handle_canal1_text solves the problem.

        The signal remains the SAME object (no copy) — its mutations
        are visible under any of its aliases. When it is closed, it stays
        closed for all of them.
        """
        key = self._key(signal.channel, alt_message_id)
        self._signals[key] = signal
        return key

    def get(self, channel: str, message_id: int) -> Optional[Signal]:
        return self._signals.get(self._key(channel, message_id))

    def latest_open(self, channel: str) -> Optional[Signal]:
        candidates = [
            s for s in self._signals.values()
            if s.channel == channel and s.status == "open"
        ]
        return max(candidates, key=lambda s: s.timestamp) if candidates else None

    def open_signals(self, channel: str) -> list[Signal]:
        """Open signals for a channel, DEDUPLICATED and from most recent to
        oldest.

        The same Signal can be registered under several message_ids in
        _signals (channel 1 registers an alias for the text message in addition to the
        sticker — see alias()). Without deduplicating by object identity, a
        signal with an alias would be counted twice. Used by the listener to know
        whether a management message without a reply has an unambiguous target.
        """
        seen: set[int] = set()
        out: list[Signal] = []
        for s in self._signals.values():
            if (s.channel == channel and s.status == "open"
                    and id(s) not in seen):
                seen.add(id(s))
                out.append(s)
        out.sort(key=lambda s: s.timestamp, reverse=True)
        return out

    def close(self, channel: str, message_id: int):
        sig = self.get(channel, message_id)
        if sig:
            sig.status = "closed"


state = StateManager()
