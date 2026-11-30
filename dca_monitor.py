"""
Real-time price-based DCA monitor.
Scans the tick every 0.5s and opens market orders when the price
reaches each level within the range, instead of using limit orders.

Implements three defensive mechanisms:

  1. DCA fill: opens market at each level when price touches it.

  2. BE move (validated IS/OOS 2026 for Channel 2):
     When price touches the TP indicated by `signal.be_at_tp_index`,
     moves the SL of ALL positions to their respective entry price.
     Reduces OOS DD from $1050 → $893 on intra_dca/4p TP4 (Gold Standard).

  3. Defensive TIME-STOP (point 7 of the original analysis):
     If the signal is still open after `signal.time_stop_at` UTC without having
     hit SL or TP, there are two modes:

       a) STRATEGY_TIME_STOP_NOTIFY_ONLY=1 (default, trial week):
          NOTIFIES the user via Telegram with a situation summary
          and a contextual recommendation. Does NOT close. The user decides.

       b) STRATEGY_TIME_STOP_NOTIFY_ONLY=0 (legacy):
          Closes ALL accumulated positions. Historical data:
          TIME-STOP 60min over 1492 signals 2025+ → +$5,552 vs +$1,710.
"""

import asyncio
from datetime import datetime

import MetaTrader5 as mt5

import config
import executor
import pending_actions
import strategies
from state import Signal


# Batch E: if the monitor sees N consecutive None ticks from mt5.symbol_info_tick,
# the broker or MT5 is down. Before it spun indefinitely without anomaly. Now
# after reaching threshold it emits a warning once per episode.
NULL_TICK_STREAK_THRESHOLD = 3000   # ~30s at 10ms per cycle


def _should_alert_null_tick_streak(streak: int, already_alerted: bool,
                                    threshold: int) -> bool:
    """True only if N consecutive None ticks and we haven't alerted yet.

    Same semantics as pending_actions._should_alert_null_tick_streak —
    intentionally duplicated to avoid odd cross-import (pending_actions
    imports from dca_monitor indirectly via listener).
    """
    return (streak >= threshold) and (not already_alerted)


def _signal_still_alive(signal: Signal) -> bool:
    """True if the signal is still open and has positions to watch."""
    return signal.status == "open"


def _close_all_positions(signal: Signal, reason: str):
    """Enqueues closing ALL positions of the signal with a reason."""
    print(f"[DCA Monitor] [TIME-STOP] {reason} -> closing all positions for "
          f"signal {signal.message_id}")

    for t in signal.all_filled_tickets:
        pending_actions.enqueue_close_position(
            signal, t, label=f"{reason} #{t}"
        )
    for t in signal.pending_tickets:
        pending_actions.enqueue_cancel_pending(
            signal, t, label=f"{reason} pend #{t}"
        )
    signal.status = "closed"


def _decide_close_tag(exit_price: float, ticket_entry: float, direction: str,
                      tps: list, effective_sl,
                      be_armed: bool) -> tuple[str, "float | None"]:
    """Decides the close reason for ONE position. PURE FUNCTION (testable).

    DIRECTIONAL: a TP/SL only counts if price CROSSED it in the correct
    direction (not just "got close"). Tolerance $0.5 (spread + slippage).

    `effective_sl` must be the REAL SL of THIS ticket: if a management
    message moved it (BE, MOVE_SL_TO_PRICE, trailing) that value must be passed,
    NOT the provider's SL — otherwise a close by the moved SL was
    tagged "MANUAL" (bug 2026-05-18: canal1_19754 and canal1_19759).

    Returns (tag, distance_to_tag):
      TP1..TPn  — closed at a take-profit.
      SL        — closed at a stop (provider or moved by management).
      LOSS_BE   — closed at breakeven (SL ~at the ticket's own entry).
      MANUAL    — neither TP nor SL nor BE → unknown external close.
    """
    TOL = 0.5

    def _tp_crossed(price, tp_level):
        if direction == "SELL":
            return price <= tp_level + TOL
        return price >= tp_level - TOL   # BUY

    def _sl_crossed(price, sl_level):
        if direction == "SELL":
            return price >= sl_level - TOL
        return price <= sl_level + TOL   # BUY

    tag = "UNKNOWN"
    best_dist = float("inf")

    for i, tp in enumerate(tps or []):
        if _tp_crossed(exit_price, tp):
            d = abs(exit_price - tp)
            if d < best_dist:
                tag, best_dist = f"TP{i + 1}", d

    if effective_sl is not None and _sl_crossed(exit_price, effective_sl):
        d = abs(exit_price - effective_sl)
        if d < best_dist:
            # If the effective SL is ~at the ticket's entry, it was a BE move
            # and the close is a breakeven, not a stop loss.
            tag = "LOSS_BE" if abs(effective_sl - ticket_entry) <= 1.0 else "SL"
            best_dist = d

    if tag == "UNKNOWN":
        # Fallback: close to the ticket's own entry with BE armed = breakeven.
        if be_armed and abs(exit_price - ticket_entry) <= 1.5:
            tag = "LOSS_BE"
        else:
            tag = "MANUAL"
        return tag, None

    return tag, round(best_dist, 3)


def _classify_closures(signal: Signal) -> list[dict]:
    """For each signal ticket: reads MT5 history, identifies close price/PnL,
    and determines whether it was TP1/TP2/.../SL/MANUAL/UNKNOWN.

    DIRECTIONAL: a TP is only considered hit if the price CROSSED the TP
    in the expected direction (not just "got close within tolerance").

      • SELL TP X (X < entry): valid close if exit_price <= X + tolerance
        (can be X itself or below; never above X+tol)
      • BUY  TP X (X > entry): valid close if exit_price >= X - tolerance

    Without this, a manual close at a price "near" a TP but on the WRONG
    side was classified as TP. Real example (canal1_19236 SELL):
      TP4 = 4525, exit_price = 4525.94 → ABOVE the TP (TP not hit),
      but TOL=1.5 labeled it TP4. It was a manual user close.

    Tolerance $0.5 (back to original) covers normal slippage when
    the TP IS crossed (broker fills a few ticks past the TP).

    Returns: [{ticket, exit_price, pnl, closed_by_tag, distance_to_tag}, ...]
    """
    out = []
    try:
        for ticket in signal.all_filled_tickets:
            deals = mt5.history_deals_get(position=ticket)
            if not deals:
                continue
            # The last deal of the position is the close (the first is the open)
            close_deal = max(deals, key=lambda d: d.time_msc)
            # The first deal is the open — without it there is no realized PnL
            open_deal = min(deals, key=lambda d: d.time_msc)
            if close_deal.ticket == open_deal.ticket:
                # Only 1 deal → position still open or something odd
                continue
            exit_price = close_deal.price
            ticket_entry = open_deal.price  # real open price of THIS ticket (not necessarily = market fill)
            # Realized PnL of ALL deals of this position (open+close)
            pnl_total = sum(d.profit + d.commission + d.swap for d in deals)

            # ── CLOSE_FIRST: ticket explicitly closed by a management action ──
            # This close does not correspond to any TP or SL; it is intentional.
            # Registered before the TP/SL block to avoid false positives
            # when the price at that moment is near a level.
            if ticket in signal.close_first_tickets:
                out.append({
                    "ticket": int(ticket),
                    "exit_price": round(exit_price, 2),
                    "pnl": round(pnl_total, 2),
                    "closed_by_tag": "CLOSE_FIRST",
                    "distance_to_tag": None,
                })
                continue

            # EFFECTIVE SL of this ticket: if a management message moved its
            # SL (BE, MOVE_SL_TO_PRICE, trailing) we use the real SL that
            # pending_actions recorded in sl_by_ticket when confirming it in MT5;
            # otherwise, the provider's SL. Without this a close by a moved SL
            # was tagged "MANUAL" (bug 2026-05-18).
            effective_sl = signal.sl_by_ticket.get(int(ticket), signal.sl)
            tag, dist = _decide_close_tag(
                exit_price, ticket_entry, signal.direction,
                signal.tps, effective_sl, signal.be_armed)

            out.append({
                "ticket": int(ticket),
                "exit_price": round(exit_price, 2),
                "pnl": round(pnl_total, 2),
                "closed_by_tag": tag,
                "distance_to_tag": dist,
            })
    except Exception as e:
        print(f"[DCA Monitor] _classify_closures error: {e}")
    return out


def _floating_pl_summary(signal: Signal) -> dict:
    """Calculates current floating P/L + position metrics.

    Returns dict with: pl, n_open, avg_entry, current_price.
    If tick or positions cannot be read, returns dict with None.
    """
    out = {"pl": 0.0, "n_open": 0, "avg_entry": None, "current_price": None,
           "lots_total": 0.0}
    tick = mt5.symbol_info_tick(config.MT5_SYMBOL)
    if tick:
        # For BUY the "relevant current price" for closing is bid; for SELL ask.
        out["current_price"] = (tick.bid if signal.direction == "BUY" else tick.ask)

    weighted_entry = 0.0
    for t in signal.all_filled_tickets:
        pos = mt5.positions_get(ticket=t)
        if not pos:
            continue
        p = pos[0]
        out["pl"] += p.profit
        out["n_open"] += 1
        out["lots_total"] += p.volume
        weighted_entry += p.price_open * p.volume

    if out["lots_total"] > 0:
        out["avg_entry"] = weighted_entry / out["lots_total"]

    return out


def _next_tp_for_signal(signal: Signal) -> float | None:
    """Returns the next relevant TP: the next ticket's TP in stepped
    order, or target_tp_index if fixed.

    Useful so the recommendation includes how far we are from the next
    trade target.
    """
    if not signal.tps:
        return None
    n_open = len(signal.all_filled_tickets)
    # If the TP is fixed (target_tp_index), they all go to the same level
    if signal.target_tp_index is not None:
        idx = min(signal.target_tp_index, len(signal.tps) - 1)
        return signal.tps[idx]
    # Stepped: the next TP is the one of the last open ticket (its assigned tp)
    idx = min(max(0, n_open - 1), len(signal.tps) - 1)
    return signal.tps[idx]


def _build_time_stop_recommendation(signal: Signal, summary: dict, mfe: float | None,
                                    mae: float | None) -> str:
    """Builds a contextual recommendation for the user.

    Rules (priority order):
      • P/L > +5      → "in profit, consider closing to lock in"
      • P/L >= -2     → "near BE, consider closing and freeing margin"
      • P/L < -2 with MFE > +5 → "we lost past profit, consider closing"
      • P/L < -2 no MFE → "bad signal from start, consider limiting"
      • Near SL       → "price near SL, consider closing to avoid full loss"
    """
    pl = summary["pl"]
    cur = summary["current_price"]
    sl = signal.sl

    # Proximity to SL (60% or more of the entry→SL path already consumed)
    near_sl = False
    if cur is not None and sl is not None and summary["avg_entry"] is not None:
        sl_dist = abs(cur - sl)
        entry_sl_dist = abs(summary["avg_entry"] - sl)
        if entry_sl_dist > 0 and sl_dist / entry_sl_dist < 0.4:
            near_sl = True

    if pl > 5:
        return ("Floating in profit. Consider closing manually to lock it in "
                "before it can reverse.")
    if pl >= -2:
        return ("Trade near break-even after the time-stop. Consider closing and freeing "
                "margin — momentum has not arrived.")
    if near_sl:
        return ("Price near SL. Consider closing manually to limit the "
                "loss before the full SL.")
    if mfe is not None and mfe > 5:
        return ("We reached profit but it has reversed. If you think it comes back, "
                "let it run; if not, close to limit.")
    return ("Signal without having seen significant profit. Consider closing to "
            "avoid hitting the SL.")


async def _notify_time_stop(signal: Signal, elapsed_min: float):
    """Sends a notification to the user with summary + recommendation.

    Does NOT close. Sets `signal.time_stop_at = None` to avoid re-notifying.
    """
    # Lazy import to avoid a circular dependency: dca_monitor ↔ listener
    try:
        from listener import notify
    except Exception as e:
        print(f"[DCA Monitor] Could not import notify(): {e}")
        notify = None

    summary = _floating_pl_summary(signal)
    next_tp = _next_tp_for_signal(signal)

    # MFE/MAE from the journal, if available
    mfe = mae = None
    try:
        import journal
        sig_id = f"{signal.channel}_{signal.message_id}"
        trade = journal.get_trade(sig_id)
        if trade:
            mfe = trade.get("mfe_usd")
            mae = trade.get("mae_usd")
    except Exception:
        pass

    rec = _build_time_stop_recommendation(signal, summary, mfe, mae)

    cur = summary["current_price"]
    avg = summary["avg_entry"]
    cur_str = f"{cur:.2f}" if cur is not None else "n/a"
    avg_str = f"{avg:.2f}" if avg is not None else "n/a"
    next_tp_str = (f"{next_tp:.2f} ({(next_tp-cur):+.2f}$ from current price)"
                   if next_tp is not None and cur is not None else "n/a")
    sl_str = f"{signal.sl:.2f}" if signal.sl is not None else "no SL"
    mfe_str = f"${mfe:+.2f}" if mfe is not None else "n/a"
    mae_str = f"${mae:+.2f}" if mae is not None else "n/a"

    text = (
        f"⏰ TIME-STOP {elapsed_min:.0f}min — {signal.channel} {signal.direction} #{signal.message_id}\n"
        f"\n"
        f"Floating P/L: ${summary['pl']:+.2f} | Open tickets: {summary['n_open']} | Lots: {summary['lots_total']:.2f}\n"
        f"Price: {cur_str} | Avg entry: {avg_str}\n"
        f"Next TP: {next_tp_str}\n"
        f"SL: {sl_str}\n"
        f"MFE during trade: {mfe_str} | MAE: {mae_str}\n"
        f"\n"
        f"💡 {rec}\n"
        f"\n"
        f"_(The bot will NOT close automatically — you decide.)_"
    )
    print(f"[DCA Monitor] [TIME-STOP NOTIFY] signal {signal.message_id} elapsed={elapsed_min:.1f}min "
          f"pl=${summary['pl']:+.2f}")
    if notify is not None:
        await notify(text)

    # Disable the time-stop to avoid re-notifying.
    signal.time_stop_at = None

    # Journal hook (best-effort)
    try:
        import journal
        sig_id = f"{signal.channel}_{signal.message_id}"
        journal.event(sig_id, "time_stop_notified",
                      elapsed_min=round(elapsed_min, 1),
                      pl=round(summary["pl"], 2),
                      n_open=summary["n_open"],
                      recommendation=rec)
        journal.anomaly(sig_id, "outcome", "warning",
                        "notify-only time-stop fired; trade left open for "
                        "post-trade analysis",
                        elapsed_min=round(elapsed_min, 1),
                        pl=round(summary["pl"], 2),
                        n_open=summary["n_open"])
    except Exception as e:
        print(f"[DCA Monitor] journal.event time_stop_notified error: {e}")


async def _arm_be(signal: Signal):
    """Moves the SL of ALL filled positions to their respective entry price.

    Enqueues the modification through pending_actions so it uses the
    per-tick retry system. Does not wait for the result: the queue handles it.

    Anti-Invalid-stops GUARD (session 2026-05-12, ticket 1291100284):
      For SELL: valid BE requires SL > current_ask + stops_level.
                If current_ask is already >= entry, MT5 rejects with 10016.
      For BUY:  valid BE requires SL < current_bid - stops_level.
                If current_bid is already <= entry, MT5 rejects with 10016.

      Without this guard, the queue retries 340+ times until the 30s cap,
      floods the log with "Invalid stops" and blocks the event loop. On
      the next _apply_sl_tp it re-enqueues and fails again for another 30s.

      If the position is already worse than its entry, DO NOT move SL — we keep
      the provider's SL (which is still valid). BE is protection
      against future adversity, not rescue from past adversity.
    """
    loop = asyncio.get_event_loop()
    # Read current tick once for all tickets
    try:
        import MetaTrader5 as _mt5
        tick = await loop.run_in_executor(
            None, lambda: _mt5.symbol_info_tick(config.MT5_SYMBOL))
        si = await loop.run_in_executor(
            None, lambda: _mt5.symbol_info(config.MT5_SYMBOL))
        # stops_level in points → in USD: points * point_size
        # For XAUUSD digits=2, point=0.01. stops_level=20 points = $0.20
        min_dist = (si.trade_stops_level * si.point) if si else 0.20
    except Exception:
        tick = None
        min_dist = 0.30  # conservative fallback

    moved = 0
    skipped_invalid = 0
    for t in signal.all_filled_tickets:
        entry = await loop.run_in_executor(None, lambda tt=t: executor.entry_price(tt))
        if entry is None:
            print(f"[DCA Monitor] BE: ticket {t} has no readable entry price, skipped")
            continue

        # Validate BE against current price before enqueuing
        if tick is not None:
            if signal.direction == "SELL":
                # Valid BE: entry > current_ask + min_dist
                if entry <= tick.ask + min_dist:
                    print(f"[DCA Monitor] BE SKIP ticket {t}: SELL entry={entry:.2f} "
                          f"<= ask {tick.ask:.2f} + {min_dist:.2f} (MT5 would reject). "
                          f"Keeping provider SL.")
                    skipped_invalid += 1
                    continue
            else:  # BUY
                # Valid BE: entry < current_bid - min_dist
                if entry >= tick.bid - min_dist:
                    print(f"[DCA Monitor] BE SKIP ticket {t}: BUY entry={entry:.2f} "
                          f">= bid {tick.bid:.2f} - {min_dist:.2f} (MT5 would reject). "
                          f"Keeping provider SL.")
                    skipped_invalid += 1
                    continue

        pending_actions.enqueue_modify_sl(
            signal, t, entry, label=f"BE→{entry:.2f} #{t}"
        )
        moved += 1
    print(f"[DCA Monitor] BE armed: {moved} positions moved to entry "
          f"({skipped_invalid} skipped due to adverse price)")
    try:
        import journal
        sig_id = f"{signal.channel}_{signal.message_id}"
        journal.event(sig_id, "be_armed", n_moved=moved,
                      n_skipped_invalid=skipped_invalid,
                      trigger_tp_idx=signal.be_at_tp_index)
    except Exception as e:
        print(f"[DCA Monitor] journal.event be_armed error: {e}")


async def run(signal: Signal, levels: list[float]):
    """
    Launches the background monitor for an active signal.
    levels: prices where the monitor will open market when price touches them.
      • "intra_dca" mode (Channel 2): N-1 equally spaced levels within the range.
      • "extremes" mode (Channel 1 with range): 1 single level (opposite extreme).
      • "market_only" mode or legacy with [] : no levels, monitor only for BE/TS.

    The monitor ends when:
      - All DCAs have been opened AND BE is not pending AND there is no time-stop
      - The signal moves to status='closed' (SL hit, CLOSE_ALL, time-stop)
      - The defensive TIME-STOP fires → closes everything
    """
    if not levels and signal.time_stop_at is None and signal.be_at_tp_index is None:
        return

    pending = list(levels)
    direction = signal.direction
    symbol = config.MT5_SYMBOL
    be_trigger = signal.be_trigger_price()

    print(f"[DCA Monitor] Started for signal {signal.message_id}. "
          f"Levels: {pending} | time_stop={signal.time_stop_at} | "
          f"be_trigger={be_trigger} (idx={signal.be_at_tp_index})")

    last_tick_ms = 0
    # update_extremes throttle: every 5s updates MFE/MAE in the journal.
    # More frequent would be excessive I/O; less frequent would miss brief extremes.
    last_extremes_ts = 0.0
    EXTREMES_INTERVAL_S = 5.0

    # Batch E: track null-tick streak to detect broker/MT5 down inside
    # the monitor. Before it spun silently.
    null_tick_streak = 0
    null_tick_alerted = False

    # Track of TPs already touched (set local to the monitor). Useful to emit the
    # `tp_hit` event ONCE per TP, not on every tick the price
    # crosses. Enables later analysis like: "price touched TP3 at X
    # seconds, but the position had already closed at TP1 — this is exactly
    # the regret that double market tries to capture".
    tps_touched: set[int] = set()

    # Track of when each DCA level started being deferred (anti-duplicate-TP defer).
    # Allows the timeout: if a level has been deferring for more than
    # STRATEGY_DCA_DEFER_TIMEOUT_S, it opens anyway with duplicate TP.
    defer_since: dict = {}  # level (float) -> timestamp of first defer

    # Floating P&L snapshot every 30s to reconstruct the trade curve
    # — essential to distinguish "skill win" (low drawdown, clean) from
    # "lucky win" (deep drawdown, recovered by luck).
    last_pl_snapshot_ts = 0.0
    PL_SNAPSHOT_INTERVAL_S = 30.0

    # Monitor polling rate: 10ms (was 50ms before).
    # XAUUSD generates ticks every 50-200ms in active hours. With 50ms sleep
    # we skipped intermediate ticks when the market moved fast. At 10ms
    # we capture practically all with negligible CPU cost (~0.1%).
    # Wicks < ~150ms are still invisible to the bot (network latency
    # broker→your MT5 + market order round-trip is the hard barrier).
    # To catch ultra-short wicks we would need to switch to LIMIT orders on
    # the broker — an architectural change that was discussed and postponed.

    # The monitor stays alive WHILE the signal is open — not only
    # while DCA levels remain pending. This is necessary so
    # TIME-STOP and BE move can fire even when there are no
    # DCAs left to open.
    while _signal_still_alive(signal):
        # ── Defensive TIME-STOP (only if BE is NOT armed yet) ──
        # If BE already fired, SL is at entry and risk is controlled:
        # we let the position run until TP or SL=BE. We do not want to cut
        # winners with the time-stop.
        if (signal.time_stop_at is not None
                and not signal.be_armed
                and datetime.utcnow() >= signal.time_stop_at):
            elapsed_min = (datetime.utcnow() - signal.timestamp).total_seconds() / 60
            if config.STRATEGY_TIME_STOP_NOTIFY_ONLY:
                # New mode: notify the user and keep watching.
                # _notify_time_stop clears signal.time_stop_at to avoid re-notifying.
                await _notify_time_stop(signal, elapsed_min)
                # Continue the loop — the monitor keeps running for BE/DCAs/normal close
            else:
                # Legacy mode: closes automatically
                _close_all_positions(
                    signal,
                    f"TIME-STOP (elapsed {elapsed_min:.1f}min)"
                )
                # Journal finalize via lazy import (avoids a circular import)
                try:
                    from listener import _finalize_signal
                    await _finalize_signal(
                        signal, closed_by="TIMESTOP",
                        notes=f"elapsed={elapsed_min:.1f}min legacy auto-close"
                    )
                except Exception as e:
                    print(f"[DCA Monitor] _finalize_signal time-stop error: {e}")
                break

        tick = await asyncio.to_thread(mt5.symbol_info_tick, symbol)

        # Batch E: null-tick streak detector (broker/MT5 down)
        if not tick:
            null_tick_streak += 1
            if _should_alert_null_tick_streak(
                    null_tick_streak, null_tick_alerted,
                    NULL_TICK_STREAK_THRESHOLD):
                try:
                    import journal as _j_nt
                    sig_id_nt = f"{signal.channel}_{signal.message_id}"
                    _j_nt.anomaly(sig_id_nt, "mt5", "warning",
                                  f"DCA monitor: {null_tick_streak} consecutive "
                                  f"None ticks — broker/MT5 disconnected, "
                                  f"signal left unmonitored until it returns",
                                  streak=null_tick_streak,
                                  last_error=str(mt5.last_error()))
                except Exception:
                    pass
                null_tick_alerted = True
            await asyncio.sleep(0.01)
            continue
        if null_tick_alerted:
            try:
                import journal as _j_nt
                sig_id_nt = f"{signal.channel}_{signal.message_id}"
                _j_nt.event(sig_id_nt, "mt5_tick_recovered_monitor",
                            streak_resolved=null_tick_streak)
            except Exception:
                pass
        null_tick_streak = 0
        null_tick_alerted = False

        # Only process if it is a new tick (time_msc changes on every real tick)
        if tick.time_msc == last_tick_ms:
            await asyncio.sleep(0.01)  # yield to event loop, minimum wait
            continue

        last_tick_ms = tick.time_msc

        # ── Track MFE/MAE + auto-finalize (throttled every 5s) ──
        now_ts = datetime.utcnow().timestamp()
        if now_ts - last_extremes_ts >= EXTREMES_INTERVAL_S:
            last_extremes_ts = now_ts
            try:
                summary = await asyncio.to_thread(_floating_pl_summary, signal)
                if summary["n_open"] > 0:
                    import journal as _j
                    sig_id = f"{signal.channel}_{signal.message_id}"
                    _j.update_extremes(sig_id, summary["pl"])

                    # ── Floating P&L snapshot every 30s ──
                    # To reconstruct the trade curve tick-by-tick and
                    # distinguish SKILL from LUCK. A win with a deep drawdown
                    # is NOT the same as a clean win. This quantifies it.
                    if now_ts - last_pl_snapshot_ts >= PL_SNAPSHOT_INTERVAL_S:
                        last_pl_snapshot_ts = now_ts
                        _j.event(sig_id, "floating_pl_snapshot",
                                 pl=round(summary["pl"], 2),
                                 n_open=summary["n_open"],
                                 current_price=summary.get("current_price"),
                                 avg_entry=round(summary["avg_entry"], 2)
                                     if summary.get("avg_entry") else None,
                                 elapsed_s=round((datetime.utcnow() - signal.timestamp).total_seconds(), 0))
                elif (signal.all_filled_tickets and
                      (datetime.utcnow() - signal.timestamp).total_seconds() > 30):
                    # n_open == 0 but there are registered tickets → MT5 closed all
                    # positions via TP or SL without the channel sending a message.
                    # The listener never knew about the close → never called _finalize_signal.
                    # We detect it here and finalize so the journal stays complete.
                    closures = _classify_closures(signal)
                    by_tag = {}
                    for c in closures:
                        by_tag[c["closed_by_tag"]] = by_tag.get(c["closed_by_tag"], 0) + 1
                    summary_str = ", ".join(f"{tag}×{n}" for tag, n in by_tag.items())
                    print(f"[DCA Monitor] Auto-finalize signal {signal.message_id}: "
                          f"n_open=0 ({summary_str if summary_str else 'no_history'})")
                    signal.status = "closed"
                    try:
                        import journal as _j
                        sig_id = f"{signal.channel}_{signal.message_id}"
                        # Detailed event: what closed each ticket exactly
                        _j.event(sig_id, "positions_closed_by_mt5",
                                 closures=closures,
                                 summary_by_tag=by_tag)
                        from listener import _finalize_signal
                        # closed_by uses the dominant tag (majority of tickets)
                        dominant_tag = max(by_tag.items(), key=lambda x: x[1])[0] \
                                       if by_tag else "MT5_AUTO"
                        await _finalize_signal(
                            signal, closed_by=dominant_tag,
                            notes=f"auto-finalize: {summary_str}"
                        )
                    except Exception as fe:
                        print(f"[DCA Monitor] auto-finalize error: {fe}")
                        # Batch E: the signal is marked status=closed but
                        # _finalize_signal failed → positions_closed_by_mt5
                        # is not logged, no PnL, the trade
                        # disappears from analytics. Critical.
                        try:
                            import journal as _j_af
                            sig_id_af = f"{signal.channel}_{signal.message_id}"
                            _j_af.anomaly(sig_id_af, "mt5", "critical",
                                          f"auto-finalize failed after "
                                          f"status=closed: "
                                          f"{type(fe).__name__}: "
                                          f"{str(fe)[:200]} — trade will not "
                                          f"appear in the daily ledger",
                                          exc_type=type(fe).__name__)
                        except Exception:
                            pass
                    break
            except Exception as e:
                # Errors here must not kill the monitor — just log and continue
                print(f"[DCA Monitor] update_extremes error: {e}")

        # ── TP HIT INSTRUMENTATION ──────────────────────────────────────
        # Emits `tp_hit` event the first time price touches each available TP
        # — regardless of whether the position was open or
        # had already closed. Allows answering questions like:
        #   "Price touched TP3 at X seconds. Did my Pos B with TP=TP3
        #    capture it or had it already closed?"
        # Needed to empirically validate the double_market strategy
        # and future ones (trailing, partial close).
        if signal.tps:
            price_for_tp = tick.bid if direction == "BUY" else tick.ask
            for tp_idx, tp_price in enumerate(signal.tps):
                if tp_idx in tps_touched:
                    continue
                hit = ((direction == "BUY" and price_for_tp >= tp_price) or
                       (direction == "SELL" and price_for_tp <= tp_price))
                if hit:
                    tps_touched.add(tp_idx)
                    elapsed_s = round(
                        (datetime.utcnow() - signal.timestamp).total_seconds(), 1)
                    try:
                        import journal as _j
                        sig_id = f"{signal.channel}_{signal.message_id}"
                        _j.event(sig_id, "tp_hit",
                                 tp_index=tp_idx,
                                 tp_price=tp_price,
                                 hit_price=price_for_tp,
                                 elapsed_s=elapsed_s,
                                 n_pos_open=len(signal.all_filled_tickets))
                    except Exception:
                        pass

        # ── BE MOVE: if price touches the indicated TP, move SL to entry ──
        # Refresh be_trigger in case TPs arrived later (channel 2 edits).
        if not signal.be_armed and signal.be_at_tp_index is not None:
            be_trigger = signal.be_trigger_price()
            if be_trigger is not None:
                # For BUY: TP is above entry, touched when price rises → look at bid
                # For SELL: TP is below, touched when price falls → look at ask
                price_for_tp = tick.bid if direction == "BUY" else tick.ask
                tp_hit = ((direction == "BUY"  and price_for_tp >= be_trigger) or
                          (direction == "SELL" and price_for_tp <= be_trigger))
                if tp_hit:
                    print(f"[DCA Monitor] BE TRIGGER touched @ {price_for_tp:.2f} "
                          f"(TP{signal.be_at_tp_index+1}={be_trigger}) → arming BE")
                    await _arm_be(signal)
                    signal.be_armed = True

        # If DCA levels remain, check whether it's time to open one
        if pending:
            current = tick.ask if direction == "BUY" else tick.bid
            next_level = pending[0]

            hit = (direction == "BUY"  and current <= next_level) or \
                  (direction == "SELL" and current >= next_level)

            if hit:
                # ── ANTI-DUPLICATE TP GUARD (deferring fix session 2026-05-12) ─
                # If the position to open would have position_index >= len(tps),
                # its TP would be duplicate of the last. But channel TPs
                # arrive in waves (channel 2 edits TP1 first, then full
                # TPs 20-30s later). If we pop the level when
                # only TP1 exists, we lose the opportunity forever.
                #
                # FIX: DO NOT pop. Defer and re-evaluate on next iteration
                # when real TPs may have arrived complete.
                # 0.5s backoff to avoid spamming log/journal.
                #
                # Real lost case: canal2_12279 (-$13.72) opened only 2
                # DCAs instead of 4 because it popped the first level when
                # only TP1 had arrived yet.
                next_position_index = 1 + len(signal.dca_tickets)
                if signal.tps and next_position_index >= len(signal.tps):
                    # ── DEFER WITH TIMEOUT (change 2026-05-15, Commit C) ──
                    # Defer waiting for more channel TPs. BUT
                    # with timeout: if after STRATEGY_DCA_DEFER_TIMEOUT_S none
                    # arrive, open ANYWAY with the last TP (duplicate). Without
                    # timeout, canal2_12379 lost -$16.49: the channel sent
                    # TP1 only, the bot deferred forever, 0 DCAs, SL.
                    now_t = datetime.utcnow().timestamp()
                    if next_level not in defer_since:
                        defer_since[next_level] = now_t
                    elapsed_defer = now_t - defer_since[next_level]

                    if elapsed_defer < config.STRATEGY_DCA_DEFER_TIMEOUT_S:
                        print(f"[DCA Monitor] DEFER level {next_level} "
                              f"({elapsed_defer:.1f}s): position "
                              f"#{next_position_index} without its own TP "
                              f"({len(signal.tps)} TPs, waiting for more).")
                        try:
                            import journal as _j
                            sig_id = f"{signal.channel}_{signal.message_id}"
                            _j.event(sig_id, "dca_deferred_dup_tp",
                                     level=next_level,
                                     position_index=next_position_index,
                                     n_tps_available=len(signal.tps),
                                     elapsed_defer_s=round(elapsed_defer, 1))
                        except Exception:
                            pass
                        # NO pending.pop(0) — re-evaluate after backoff.
                        await asyncio.sleep(0.5)
                        continue
                    else:
                        # Timeout — open anyway with the last available TP.
                        print(f"[DCA Monitor] DEFER TIMEOUT level {next_level} "
                              f"({elapsed_defer:.1f}s without new TPs) → opening "
                              f"anyway with duplicate TP (better than losing the DCA)")
                        try:
                            import journal as _j
                            sig_id = f"{signal.channel}_{signal.message_id}"
                            _j.event(sig_id, "dca_defer_timeout",
                                     level=next_level,
                                     position_index=next_position_index,
                                     n_tps_available=len(signal.tps),
                                     elapsed_defer_s=round(elapsed_defer, 1))
                        except Exception:
                            pass
                        # NO continue — falls through to normal open below.

                # ── PROXIMITY GUARD ─────────────────────────────────────────
                # When price moves very fast (dump/spike), several
                # consecutive levels can execute on the same or adjacent ticks
                # → fills $0.06 apart, averaging nothing and
                # multiplying the loss if the direction is wrong.
                # Seen in session 28-Apr (canal2_12003 and 12006).
                #
                # Policy: if the fill we would get NOW would be less than
                # STRATEGY_DCA_MIN_SEPARATION_USD from the PREVIOUS fill (last
                # DCA or the original market), DISCARD this level — pop without
                # opening an order. More distant levels continue to be watched.
                # DYNAMIC MIN_SEPARATION (change 2026-05-15, Commit C):
                # threshold = max(floor USD, range_width * PCT). The previous
                # fixed 0.5 missed legitimate wicks; the dynamic one (~0.25
                # for $4-5 ranges) captures double without redundant fills.
                _floor = config.STRATEGY_DCA_MIN_SEPARATION_USD
                _pct = config.STRATEGY_DCA_MIN_SEPARATION_PCT
                if signal.range_high is not None and signal.range_low is not None:
                    _range_width = abs(signal.range_high - signal.range_low)
                else:
                    _range_width = 5.0  # fallback typical range
                min_sep = max(_floor, _range_width * _pct)
                if min_sep > 0:
                    # Last known fill: the previous DCA one, if any,
                    # otherwise the original market.
                    if signal.dca_tickets:
                        last_ticket = signal.dca_tickets[-1]
                        last_fill = await asyncio.get_event_loop().run_in_executor(
                            None, lambda: executor.entry_price(last_ticket)
                        )
                    else:
                        last_fill = signal.market_fill_price
                    if last_fill is not None:
                        gap = abs(current - last_fill)
                        if gap < min_sep:
                            print(f"[DCA Monitor] SKIP level {next_level}: fill"
                                  f" would be @{current:.2f}, gap ${gap:.2f} vs "
                                  f"last fill {last_fill:.2f} (< ${min_sep} "
                                  f"min). More distant levels remain active.")
                            try:
                                import journal as _j
                                sig_id = f"{signal.channel}_{signal.message_id}"
                                _j.event(sig_id, "dca_skipped_proximity",
                                         level=next_level,
                                         current_price=round(current, 2),
                                         last_fill=round(last_fill, 2),
                                         gap=round(gap, 2),
                                         min_separation=min_sep)
                            except Exception:
                                pass
                            pending.pop(0)
                            await asyncio.sleep(0.01)
                            continue

                # Position index: 0 = initial market, 1+ = DCAs in open order.
                position_index = 1 + len(signal.dca_tickets)
                # ── DCA TP: with or without double market ─────────────────
                # Without double market (legacy): natural stepping.
                #   DCA[0] → tps[1] = TP2, DCA[1] → tps[2] = TP3.
                # WITH double market active (Market B on TP3 via override):
                #   Skip Market B slot so DCAs don't share TP.
                #   DCA[0] → tps[1] = TP2  (first free slot)
                #   DCA[1] → tps[3] = TP4  (skipping tps[2] which is B's)
                # This is stored as override in signal.tp_overrides[ticket]
                # after fill, so _apply_sl_tp respects it when
                # real TPs arrive (they replace the provisional ones).
                tp_override_idx = None
                if (signal.extra_market_tickets and signal.tps):
                    b_idx = config.STRATEGY_DOUBLE_MARKET_TP_INDEX
                    target_idx = position_index
                    if target_idx >= b_idx:
                        target_idx += 1  # skip Market B slot
                    tp_override_idx = min(target_idx, len(signal.tps) - 1)
                    tp = signal.tps[tp_override_idx]
                else:
                    # Natural stepping (no double market): pos i → tps[i]
                    tp = signal.tp_for_position(position_index)

                # If BE is already armed, the new DCA's SL is its own entry
                # (the level), not the original SL — consistent with BE move.
                sl_for_dca = next_level if signal.be_armed else signal.sl

                print(f"[DCA Monitor] Level reached: {next_level} @ {current:.2f} "
                      f"({tick.time_msc}ms) | pos#{position_index} -> TP={tp} SL={sl_for_dca}")
                loop = asyncio.get_event_loop()
                lv = next_level  # capture for lambda
                # Use the signal's effective lot size (HIGH RISK → x0.5)
                lot = signal.effective_lot
                # Comment with embedded signal_id — essential for resync on
                # startup. Format "DCA_c1_12345_4593.5" (max 31 chars MT5).
                # Backward compat: resync detects both old format
                # ("DCA_4593.5") and new.
                dca_comment = f"DCA_c{signal.channel[-1]}_{signal.message_id}_{lv}"
                ticket = await loop.run_in_executor(
                    None,
                    lambda: executor.open_market(
                        direction,
                        lot,
                        sl=sl_for_dca,
                        tp=tp,
                        comment=dca_comment,
                        magic=signal.magic,
                    )
                )
                if ticket:
                    signal.dca_tickets.append(ticket)
                    # If we calculated an override due to double market, record it on
                    # the signal so _apply_sl_tp respects it when the real
                    # TPs arrive (they replace the provisional ones).
                    if tp_override_idx is not None:
                        signal.tp_overrides[ticket] = tp_override_idx
                    try:
                        import journal
                        sig_id = f"{signal.channel}_{signal.message_id}"
                        # DCA slippage: difference between the planned level
                        # and the actual fill (current). For BUY positive if we fill
                        # CHEAPER; for SELL positive if we fill at a MORE EXPENSIVE price.
                        slip = (lv - current) if direction == "BUY" else (current - lv)
                        journal.event(sig_id, "dca_filled",
                                      ticket=ticket, level=lv, fill_price=current,
                                      position_index=position_index, lot=lot,
                                      tp=tp, sl=sl_for_dca,
                                      tp_override_idx=tp_override_idx,
                                      slippage_favorable_usd=round(slip, 3),
                                      bid=round(tick.bid, 2),
                                      ask=round(tick.ask, 2),
                                      spread=round(tick.ask - tick.bid, 2))
                        journal.increment_dca_filled(sig_id)
                    except Exception as e:
                        print(f"[DCA Monitor] journal.event dca_filled error: {e}")

                    # ── REAPPLY SL/TP AFTER NEW DCA ───────────────────────
                    # After adding a DCA, call _apply_sl_tp so the
                    # new ticket receives its corresponding SL/TP without waiting
                    # for the next signal update. Also re-applies
                    # previous tickets (idempotent: MT5 returns NO_CHANGES if
                    # values already match, classified as OK).
                    try:
                        import listener as _ln
                        await _ln._apply_sl_tp(signal)
                    except Exception as e:
                        print(f"[DCA Monitor] reapply SL/TP after DCA error: {e}")
                        # Batch E: the DCA just opened WITHOUT SL/TP. If this
                        # fails, the ticket lives naked until the next
                        # update — critical anomaly for urgent review.
                        try:
                            import journal as _j_dca
                            sig_id_b = f"{signal.channel}_{signal.message_id}"
                            _j_dca.anomaly(sig_id_b, "naked", "critical",
                                           f"reapply SL/TP after DCA fill "
                                           f"FAILED ({type(e).__name__}: "
                                           f"{str(e)[:200]}) — ticket "
                                           f"{ticket} opened WITHOUT protection",
                                           ticket=ticket,
                                           exc_type=type(e).__name__)
                        except Exception:
                            pass
                    pending.pop(0)
                else:
                    # Batch E: ticket None means executor.open_market
                    # returned None (it already emits its own anomaly via _send_safe).
                    # Here we do NOT pop the level: we want to retry if the
                    # broker comes back. But we emit an event for audit.
                    try:
                        import journal as _j_dca
                        sig_id_b = f"{signal.channel}_{signal.message_id}"
                        _j_dca.event(sig_id_b, "dca_fill_returned_none",
                                     level=lv, retry_pending=True)
                    except Exception:
                        pass
                    # NO pop — we will try again on next tick.
                    break  # do not process more levels this tick to avoid stacking failures

        await asyncio.sleep(0.01)

    print(f"[DCA Monitor] Finished for signal {signal.message_id}")


def _monitor_done_callback(signal: Signal):
    """Factory: callback that receives the finished task and emits anomaly if
    it crashed. asyncio.create_task() does NOT re-raise exceptions — without this the
    monitor task could die silently leaving the signal without
    supervision (TPs, SL, time-stop) and nobody would know until the
    daily reconcile.

    CancelledError → no anomaly (orderly bot shutdown).
    Any other exception → critical (bug in run()).
    """
    sig_id = f"{signal.channel}_{signal.message_id}"

    def _cb(task):
        try:
            exc = task.exception()
        except asyncio.CancelledError:
            return
        except Exception:
            return
        if exc is None:
            return
        if isinstance(exc, asyncio.CancelledError):
            return
        # Serious bug: the task died. Lazy import journal to avoid
        # circular with state.py (dca_monitor imports Signal from state).
        try:
            import journal as _j_dca
            _j_dca.anomaly(sig_id, "mt5", "critical",
                           f"DCA monitor CRASHED with {type(exc).__name__}: "
                           f"{str(exc)[:200]} — signal is left without "
                           f"supervision (TPs/SL/time-stop do not execute)",
                           exc_type=type(exc).__name__,
                           exc_msg=str(exc)[:300])
        except Exception:
            pass

    return _cb


def start(signal: Signal, levels: list[float]) -> asyncio.Task:
    """Launches the monitor as an asyncio background task.

    If there are no DCA levels but there IS TIME-STOP, it also starts to watch.
    Attaches done_callback that detects monitor crash (silent failure
    pre-Batch-C: the task died without trace).
    """
    task = asyncio.create_task(run(signal, levels))
    task.add_done_callback(_monitor_done_callback(signal))
    return task
