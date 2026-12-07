"""
Entry point. Starts MT5 and the Telegram listener.

Usage:
    python main.py

First run (no Channel 1 sticker IDs yet):
    The bot will start and print each sticker's ID to the console when one arrives.
    Copy those IDs into .env and restart.
"""

import asyncio
import builtins
import io
import sys
from datetime import datetime
from pathlib import Path

# Reconfigure stdout/stderr to UTF-8 on Windows so accented characters and
# symbols like -> / 'signal' / emojis don't break the cp1252 console.
if sys.platform == "win32":
    try:
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    except Exception:
        sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
        sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding="utf-8", errors="replace")

# ─── Monkey-patch print() to add a timestamp to ALL output ──────────────────
# Without this the terminal was a jumble of lines with no time order, impossible
# to correlate with journal events or with your Telegram. Now every print in
# the project comes out as [HH:MM:SS.mmm] (LOCAL system time, matching what you
# see in Telegram). The journal still uses UTC by convention.
_original_print = builtins.print


def _timestamped_print(*args, **kwargs):
    ts = datetime.now().strftime("%H:%M:%S.%f")[:-3]
    _original_print(f"[{ts}]", *args, **kwargs)


builtins.print = _timestamped_print

import config
import executor
import instance_lock
import journal
from listener import client, poll_loop


def _should_alert_sustained_disconnect(connected: bool,
                                        last_state,
                                        age_s: float,
                                        already_alerted: bool,
                                        threshold_s: float) -> bool:
    """PURE decision: should we emit a sustained-disconnect anomaly?

    True only if — disconnected NOW, also disconnected on the previous
    observation (not a newly detected transition), we've been in this state
    for >= threshold_s, and no alert has been emitted for this disconnect yet.
    Used by _telegram_connection_monitor and _mt5_connection_monitor.
    """
    return (connected is False
            and last_state is False
            and age_s >= threshold_s
            and not already_alerted)


async def _heartbeat(interval_sec: int = 300):
    """Writes a 'heartbeat' event to the journal every N seconds.
    If the bot dies silently, the log shows exactly when it stopped."""
    await asyncio.sleep(interval_sec)   # first beat after startup
    while True:
        from state import state
        open_signals = sum(
            1 for s in state._signals.values() if s.status == "open"
        )
        journal.event("bot", "heartbeat",
                      open_signals=open_signals,
                      utc=datetime.utcnow().isoformat(timespec="seconds"))
        await asyncio.sleep(interval_sec)


async def _naked_signal_watchdog(check_interval_s: int = 60,
                                  alert_after_s: int = 120):
    """Watches open signals with no SL/TP applied by the bot.

    For each signal with status=open, if more than alert_after_s seconds have
    passed since entry and it has NO tps and NO sl in internal state, send an
    URGENT push notification so the user can apply them manually or close the
    position in MT5.

    Defense against scenarios where the normal flow failed:
      - canal1 text never arrived or wasn't applied (2026-05-07 session,
        canal1_19484 and canal1_19498 were left NAKED and we only noticed
        when reviewing logs the next day).
      - canal2 edits the bot didn't process due to some edge case.
      - _handle_canal1_text rejected for an unexpected reason.

    Marks each alerted signal with _naked_alerted=True (a dynamic attribute
    on the dataclass) so we don't spam notifications every minute.
    """
    from state import state
    print(f"[Watchdog] naked_signal active. Check every {check_interval_s}s, "
          f"alert after {alert_after_s}s with no TPs/SL.")

    while True:
        try:
            now = datetime.utcnow()
            for sig_id, sig in list(state._signals.items()):
                if sig.status != "open":
                    continue
                if sig.tps or sig.sl:
                    continue
                # Age since entry
                elapsed = (now - sig.timestamp).total_seconds()
                if elapsed < alert_after_s:
                    continue
                # Already alerted — don't spam
                if getattr(sig, "_naked_alerted", False):
                    continue

                # URGENT notify
                full_sig_id = f"{sig.channel}_{sig.message_id}"
                print(f"[Watchdog] 🚨 NAKED detected: {full_sig_id} "
                      f"({elapsed:.0f}s with no tps/sl)")
                journal.event(full_sig_id, "naked_signal_detected",
                              channel=sig.channel,
                              direction=sig.direction,
                              ticket=sig.market_ticket,
                              entry=sig.market_fill_price,
                              elapsed_s=round(elapsed, 1))
                # Migrated to anomaly() — _notify_critical triggers the
                # Telegram alert automatically (plan item T3). The manual
                # notify block has been removed.
                journal.anomaly(full_sig_id, "naked", "critical",
                                f"position open for {elapsed/60:.0f} min with "
                                f"no TPs or SL applied by the bot",
                                channel=sig.channel,
                                direction=sig.direction,
                                ticket=sig.market_ticket,
                                entry=sig.market_fill_price,
                                elapsed_s=round(elapsed, 1))

                # Mark so we don't re-alert
                sig._naked_alerted = True
        except Exception as e:
            print(f"[Watchdog] error iterating signals: {e}")

        await asyncio.sleep(check_interval_s)


async def _pending_correction_watchdog(check_interval_s: int = 30,
                                        alert_after_s: int = 60):
    """Watches signals with inconsistent values pending correction.

    When _update_signal_from_parsed detects that the channel sent SL/TPs
    inconsistent with the direction (a trader typo), it sets
    signal.pending_correction and keeps the previous values. This watchdog
    sends an URGENT notification if more than alert_after_s seconds pass
    without the channel correcting it.

    Real cases that motivated this (2026-05-13 session):
      - canal2_12334: SL=4796 for BUY @ 4704 (typo, corrected in 12s)
      - canal2_12338: absurd range for SELL (typo, corrected in 43s)

    In both cases the channel corrected quickly, but if it doesn't, the user
    needs to know soon so they can decide manually.

    Sets pending_correction["notified_urgent"]=True after notifying so we
    don't spam every 30s.
    """
    from state import state
    print(f"[Watchdog] pending_correction active. Check every {check_interval_s}s, "
          f"URGENT after {alert_after_s}s with no correction.")

    while True:
        try:
            now = datetime.utcnow()
            for sig_id, sig in list(state._signals.items()):
                if sig.status != "open":
                    continue
                pc = getattr(sig, "pending_correction", None)
                if not pc:
                    continue
                if pc.get("notified_urgent"):
                    continue
                # Age since the typo was detected
                try:
                    since = datetime.fromisoformat(pc["since_utc"])
                except Exception:
                    continue
                elapsed = (now - since).total_seconds()
                if elapsed < alert_after_s:
                    continue

                # URGENT notify
                full_sig_id = f"{sig.channel}_{sig.message_id}"
                print(f"[Watchdog] 🚨 PENDING CORRECTION unresolved: {full_sig_id} "
                      f"({elapsed:.0f}s)")
                journal.event(full_sig_id, "pending_correction_urgent",
                              channel=sig.channel,
                              direction=sig.direction,
                              ticket=sig.market_ticket,
                              entry=sig.market_fill_price,
                              field=pc.get("field"),
                              received_tps=pc.get("received_tps"),
                              received_sl=pc.get("received_sl"),
                              kept_tps=pc.get("kept_tps"),
                              kept_sl=pc.get("kept_sl"),
                              reason=pc.get("reason"),
                              elapsed_s=round(elapsed, 1))
                try:
                    from listener import notify
                    received_str = (
                        f"  TPs received: {pc.get('received_tps')}\n"
                        if pc.get("received_tps") else ""
                    ) + (
                        f"  SL received: {pc.get('received_sl')}\n"
                        if pc.get("received_sl") is not None else ""
                    )
                    kept_str = (
                        f"  TPs in use: {pc.get('kept_tps')}\n"
                        if pc.get("kept_tps") else ""
                    ) + (
                        f"  SL in use: {pc.get('kept_sl')}\n"
                        if pc.get("kept_sl") is not None else ""
                    )
                    await notify(
                        f"🚨 [URGENT] Pending correction unresolved — {full_sig_id}\n"
                        f"\n"
                        f"{elapsed:.0f}s ago the channel sent values inconsistent with\n"
                        f"the direction ({sig.direction} entry={sig.market_fill_price}).\n"
                        f"The bot did NOT apply them, waiting for a channel correction.\n"
                        f"No correction has arrived.\n"
                        f"\n"
                        f"Problem: {pc.get('reason')}\n"
                        f"\n"
                        f"Received from the channel:\n{received_str}\n"
                        f"In use by the bot:\n{kept_str}\n"
                        f"Ticket: #{sig.market_ticket}\n"
                        f"\n"
                        f"ACTION: review the channel manually and apply/correct\n"
                        f"SL/TP in MT5 if appropriate. The position is still open\n"
                        f"with the 'In use' values (predictor or previous)."
                    )
                except Exception as e:
                    print(f"[Watchdog] notify error: {e}")

                pc["notified_urgent"] = True
        except Exception as e:
            print(f"[Watchdog] pending_correction iteration: {e}")

        await asyncio.sleep(check_interval_s)


async def _position_reconciler(check_interval_s: int = 60,
                                stale_alert_h: float = 12.0):
    """Reconciles the bot's internal state with MT5 — ROOT CAUSE of
    orphan trades.

    Problem: dca_monitor's auto-finalize only fires on exactly n_open==0
    AND depends on that signal's monitor still being alive. If the monitor
    died (crash/restart) or a close slipped through, the signal stays 'open'
    forever in the journal. Real case canal1_19684: the trader announced
    FULL TARGET, positions closed in MT5, but the journal never recorded
    signal_closed (marked open for 21h+).

    This reconciler is INDEPENDENT of the individual monitor: every
    check_interval_s it queries MT5 directly. For each open signal:
      - If it has registered tickets but NONE are still open in MT5
        (and >90s since entry) → the signal closed → _finalize_signal.
      - If it has been open for >stale_alert_h hours → URGENT notify
        (defensive backup in case the main fix has a hole).
    """
    import MetaTrader5 as _mt5
    from state import state
    print(f"[Reconciler] active. Check every {check_interval_s}s, "
          f"stale alert at {stale_alert_h}h.")

    while True:
        try:
            now = datetime.utcnow()
            for sig_id, sig in list(state._signals.items()):
                if sig.status != "open":
                    continue
                tickets = list(sig.all_filled_tickets)
                if not tickets:
                    continue  # market not open yet — nothing to reconcile
                age_s = (now - sig.timestamp).total_seconds()
                if age_s < 90:
                    continue  # too recent — give the normal flow room

                # How many tickets are still REALLY open in MT5?
                n_open_mt5 = 0
                for t in tickets:
                    try:
                        pos = await asyncio.to_thread(_mt5.positions_get, ticket=t)
                        if pos:
                            n_open_mt5 += 1
                    except Exception:
                        n_open_mt5 += 1  # when in doubt, assume open (don't close)

                full_sig_id = f"{sig.channel}_{sig.message_id}"

                if n_open_mt5 == 0:
                    # MT5 closed all positions but the bot didn't record it.
                    print(f"[Reconciler] {full_sig_id}: 0/{len(tickets)} tickets "
                          f"open in MT5 → finalize (close not detected)")
                    journal.event(full_sig_id, "reconciler_closed_detected",
                                  n_tickets=len(tickets),
                                  age_s=round(age_s, 1))
                    sig.status = "closed"  # stops that signal's monitor
                    try:
                        from listener import _finalize_signal
                        await _finalize_signal(
                            sig, closed_by="RECONCILER",
                            notes="MT5 close detected by reconciler "
                                  "(monitor didn't record it)")
                    except Exception as e:
                        print(f"[Reconciler] error finalizing {full_sig_id}: {e}")
                elif age_s > stale_alert_h * 3600:
                    # Backup: open for too long. Notify (once).
                    if not getattr(sig, "_stale_alerted", False):
                        print(f"[Reconciler] 🚨 {full_sig_id} STALE "
                              f"({age_s/3600:.1f}h open, {n_open_mt5} pos)")
                        journal.event(full_sig_id, "stale_signal_detected",
                                      age_h=round(age_s / 3600, 1),
                                      n_open_mt5=n_open_mt5)
                        try:
                            from listener import notify
                            await notify(
                                f"🚨 [URGENT] Trade STALE — {full_sig_id}\n"
                                f"\n"
                                f"Open for {age_s/3600:.1f}h with {n_open_mt5} "
                                f"position(s) still in MT5.\n"
                                f"The channel hasn't sent a close and no TP/SL\n"
                                f"has been touched.\n"
                                f"\n"
                                f"ACTION: review the position in MT5 — it may be\n"
                                f"a forgotten trade or a management failure."
                            )
                        except Exception as e:
                            print(f"[Reconciler] notify error: {e}")
                        sig._stale_alerted = True
        except Exception as e:
            print(f"[Reconciler] error iterating signals: {e}")

        await asyncio.sleep(check_interval_s)


async def _telegram_connection_monitor(interval_sec: int = 5):
    """Monitors Telethon's connection state and logs changes.

    Why: when Telethon loses its connection (network jitter, Telegram
    time-out, OS sleep, etc.) channel messages pile up on the server. On
    reconnect, Telegram delivers them ALL at once — and the bot processes
    them with an old `msg.date` vs the current `datetime.utcnow()`.
    Result: 30-60s spikes in tg→bot delay.

    Seen in the Apr 28 session: 2 signals with ~57s delay (canal2_11986 and
    canal2_11989). Without this monitor it was a hypothesis; with it, data.

    Journal events:
      • telegram_connection_change : edge-trigger when is_connected() changes
      • telegram_connection_beat   : hourly if there was no change (= still OK)

    A 5s interval is enough to catch most real disconnects without flooding
    the log (one beat every 720 cycles).
    """
    last_state = None
    last_change = datetime.utcnow()
    last_periodic_beat = datetime.utcnow()
    alerted_disconnect = False
    DISCONNECT_ALERT_THRESHOLD_S = 300   # 5 min — previously silent
    PERIODIC_BEAT_S = 3600  # hourly "still in this state""

    while True:
        try:
            connected = client.is_connected()
        except Exception as e:
            print(f"[Telegram Monitor] error checking is_connected(): {e}")
            await asyncio.sleep(interval_sec)
            continue

        now = datetime.utcnow()

        if connected != last_state:
            duration_s = ((now - last_change).total_seconds()
                          if last_state is not None else None)
            label = "CONNECTED" if connected else "DISCONNECTED"
            extra = f" (previous state lasted {duration_s:.1f}s)" if duration_s else ""
            print(f"[Telegram Monitor] {label}{extra}")
            journal.event("bot", "telegram_connection_change",
                          connected=connected,
                          previous_state=last_state,
                          previous_state_duration_sec=
                              round(duration_s, 1) if duration_s else None,
                          utc=now.isoformat(timespec="seconds"))
            # Reset the flag on reconnect → allows alerting the next drop
            if connected:
                alerted_disconnect = False
            last_state = connected
            last_change = now
            last_periodic_beat = now

        elif (now - last_periodic_beat).total_seconds() >= PERIODIC_BEAT_S:
            uptime_in_state = (now - last_change).total_seconds()
            journal.event("bot", "telegram_connection_beat",
                          connected=connected,
                          uptime_in_state_sec=round(uptime_in_state, 0),
                          utc=now.isoformat(timespec="seconds"))
            last_periodic_beat = now

        # SUSTAINED-disconnect detector (>5min): critical anomaly so that
        # missing channel messages don't go unnoticed.
        age_in_state = (now - last_change).total_seconds()
        if _should_alert_sustained_disconnect(
                connected, last_state, age_in_state,
                alerted_disconnect, DISCONNECT_ALERT_THRESHOLD_S):
            journal.anomaly("bot", "channel_msg", "critical",
                            f"Telegram disconnected >{DISCONNECT_ALERT_THRESHOLD_S//60}min "
                            f"— channel signals piling up on the server",
                            disconnect_age_s=round(age_in_state, 1))
            alerted_disconnect = True

        await asyncio.sleep(interval_sec)


async def _mt5_connection_monitor(interval_sec: int = 10):
    """Monitors the MT5 terminal connection just like its Telethon twin.

    Before: an MT5 drop was only detected when an operation failed
    (attempting modify/open). Silent gap between the drop and the first
    attempt → potentially naked positions, no management, no alert.

    Now: polls terminal_info().connected every {interval_sec}s, logs changes
    (mt5_connection_change), and emits a critical anomaly if disconnected for
    >60s. Lower threshold than Telegram because MT5 down means "nothing can
    be executed" — much more serious.
    """
    import MetaTrader5 as _mt5
    last_state = None
    last_change = datetime.utcnow()
    last_periodic_beat = datetime.utcnow()
    alerted_disconnect = False
    DISCONNECT_ALERT_THRESHOLD_S = 60   # 1 min — MT5 down is more serious
    PERIODIC_BEAT_S = 3600

    print(f"[MT5 Monitor] active. Check every {interval_sec}s, alert after "
          f"{DISCONNECT_ALERT_THRESHOLD_S}s disconnected.")

    while True:
        try:
            info = await asyncio.to_thread(_mt5.terminal_info)
            connected = bool(info and getattr(info, "connected", False))
        except Exception as e:
            print(f"[MT5 Monitor] error terminal_info: {e}")
            await asyncio.sleep(interval_sec)
            continue

        now = datetime.utcnow()

        if connected != last_state:
            duration_s = ((now - last_change).total_seconds()
                          if last_state is not None else None)
            label = "CONNECTED" if connected else "DISCONNECTED"
            extra = f" (previous state lasted {duration_s:.1f}s)" if duration_s else ""
            print(f"[MT5 Monitor] {label}{extra}")
            journal.event("bot", "mt5_connection_change",
                          connected=connected,
                          previous_state=last_state,
                          previous_state_duration_sec=
                              round(duration_s, 1) if duration_s else None,
                          utc=now.isoformat(timespec="seconds"))
            if connected:
                alerted_disconnect = False
            last_state = connected
            last_change = now
            last_periodic_beat = now

        elif (now - last_periodic_beat).total_seconds() >= PERIODIC_BEAT_S:
            uptime = (now - last_change).total_seconds()
            journal.event("bot", "mt5_connection_beat",
                          connected=connected,
                          uptime_in_state_sec=round(uptime, 0),
                          utc=now.isoformat(timespec="seconds"))
            last_periodic_beat = now

        age_in_state = (now - last_change).total_seconds()
        if _should_alert_sustained_disconnect(
                connected, last_state, age_in_state,
                alerted_disconnect, DISCONNECT_ALERT_THRESHOLD_S):
            journal.anomaly("bot", "mt5", "critical",
                            f"MT5 disconnected >{DISCONNECT_ALERT_THRESHOLD_S}s — "
                            f"bot operations blocked",
                            disconnect_age_s=round(age_in_state, 1))
            alerted_disconnect = True

        await asyncio.sleep(interval_sec)


def _resync_orphan_positions():
    """Recovers orphan positions in MT5 when the bot starts.

    When the bot crashes or restarts, state.py is lost (in-memory). MT5
    positions, however, remain open with their TPs/SL configured.

    This function:
      1. Queries MT5 for positions with our magic numbers
      2. Groups them by signal_id (parsing comments c1_X / c2_X / DCA_cN_X)
      3. Rebuilds minimal Signal skeletons in state
      4. Starts dca_monitor for each → auto-finalize detects closes

    This fixes ghost signals (signals left open forever because the bot
    restarted between entry and a TP/SL close in MT5).
    """
    import dca_monitor
    from state import Signal, state

    try:
        groups = executor.list_open_positions_grouped()
    except Exception as e:
        print(f"[Resync] error querying MT5: {e}")
        return

    try:
        pending_orders = executor.list_pending_orders_grouped()
    except Exception as e:
        print(f"[Resync] error querying pending orders: {e}")
        pending_orders = {}

    if not groups:
        print("[Resync] no orphan positions in MT5. OK.")
        _recover_pending_orders({}, pending_orders)
        return

    from datetime import datetime, timezone, timedelta
    import config

    # ── MT5 server time → UTC offset (fix 2026-05-16) ────────────────────
    # MT5 position.time comes in the broker's SERVER time (Vantage =
    # UTC+2/+3 depending on DST), NOT UTC. Resync used to treat it as plain
    # UTC → the timestamp ended up +2/+3h in the FUTURE → negative elapsed
    # → broken time-stop. Real case canal2_12497 (May 15): elapsed_min=-177.
    # We compute the offset by comparing the current server tick with UTC.
    server_offset_h = 0
    try:
        _tick = executor.mt5.symbol_info_tick(config.MT5_SYMBOL)
        if _tick and _tick.time:
            _srv_now = datetime.fromtimestamp(_tick.time, tz=timezone.utc).replace(tzinfo=None)
            server_offset_h = round((_srv_now - datetime.utcnow()).total_seconds() / 3600)
            print(f"[Resync] MT5 server offset detected: UTC+{server_offset_h}h")
    except Exception as e:
        print(f"[Resync] could not calculate server offset ({e}), assuming 0")

    print(f"[Resync] found {len(groups)} orphan signals in MT5:")
    resynced: dict[str, object] = {}
    for sig_id, g in groups.items():
        # Rebuild the real entry timestamp from MT5 (not datetime.utcnow,
        # which reset the clock and broke the time-stop). Without this, a
        # position opened 2h ago got timestamp=now and never triggered the
        # 60min time-stop (seen in the 2026-05-06 session, canal2_12161).
        # The server offset is SUBTRACTED to obtain real UTC.
        if g.get("market_open_time"):
            opened_at = (datetime.fromtimestamp(
                g["market_open_time"], tz=timezone.utc
            ).replace(tzinfo=None) - timedelta(hours=server_offset_h))
            # Sanity: if the timestamp ends up in the future (bad offset or
            # odd clock), fall back to utcnow so the time-stop isn't broken.
            if opened_at > datetime.utcnow():
                print(f"[Resync] ⚠ {sig_id}: opened_at in the future after offset "
                      f"({opened_at}) → falling back to utcnow")
                opened_at = datetime.utcnow()
        else:
            opened_at = datetime.utcnow()

        # Re-apply per-channel defenses: time-stop notify and auto BE.
        # Without this, orphan positions had no time-stop or BE after a
        # restart, exposed indefinitely. AI-mode channels manage positions
        # from the channel messages, exactly like _ai_open_position does
        # (time_stop_at=None, no BE), so no strategy clock is re-armed.
        _spec = config.channel_by_name(g["channel"])
        if _spec is not None and _spec.mode == "ai":
            ts_min = 0
            be_idx_cfg = -1
        elif g["channel"] == "canal2":
            ts_min = config.STRATEGY_C2_TIME_STOP_MIN
            be_idx_cfg = config.STRATEGY_C2_BE_TP_INDEX
        else:
            ts_min = config.STRATEGY_C1_TIME_STOP_MIN
            be_idx_cfg = config.STRATEGY_C1_BE_TP_INDEX
        time_stop_at = (opened_at + timedelta(minutes=ts_min)) if ts_min > 0 else None
        be_at_tp_index = be_idx_cfg if be_idx_cfg >= 0 else None

        extra_markets = list(g.get("extra_market_tickets", []))
        sig = Signal(
            channel=g["channel"],
            message_id=g["message_id"],
            direction=g["direction"],
            timestamp=opened_at,
            market_ticket=g["market_ticket"],
            market_fill_price=g["market_price"],
            sl=g["market_sl"],
            tps=[g["market_tp"]] if g["market_tp"] else [],
            dca_tickets=list(g["dca_tickets"]),
            stack_tickets=list(g.get("stack_tickets", [])),
            extra_market_tickets=extra_markets,
            time_stop_at=time_stop_at,
            be_at_tp_index=be_at_tp_index,
        )
        # Rebuild Market B tp_overrides (double market): Market B closes at
        # TP3 (STRATEGY_DOUBLE_MARKET_TP_INDEX). Without this, after resync
        # Market B lost its override entirely (canal2_12497 — fix 2026-05-16).
        for tk in extra_markets:
            sig.tp_overrides[tk] = config.STRATEGY_DOUBLE_MARKET_TP_INDEX
        sig.dca_placed = True  # already open, don't open more
        sig.status = "open"
        state.add(sig)
        resynced[sig_id] = sig
        duplicates = g.get("duplicate_market_tickets") or []
        if duplicates:
            journal.anomaly(
                sig_id, "recovery", "critical",
                f"multiple MARKET positions for the same signal after restart "
                f"(tickets={duplicates}). All were adopted so they stay "
                f"managed, but this usually means a duplicate entry.",
                duplicate_tickets=duplicates,
                market_ticket=sig.market_ticket,
                n_extra_markets=len(extra_markets))
        elapsed_min = (datetime.utcnow() - opened_at).total_seconds() / 60
        print(f"  • {sig_id}: {sig.direction} entry={sig.market_fill_price} "
              f"market={sig.market_ticket} marketB={len(extra_markets)} "
              f"stack={len(sig.stack_tickets)} "
              f"dcas={len(sig.dca_tickets)} "
              f"opened={opened_at.strftime('%H:%M:%S')} "
              f"({elapsed_min:.0f}min ago) time_stop={time_stop_at} "
              f"be_idx={be_at_tp_index}")
        # Start the monitor only so auto-finalize detects when MT5 closes
        # the positions. No pending DCA levels (all are already open).
        try:
            dca_monitor.start(sig, [])
        except Exception as e:
            print(f"  ! error starting monitor for {sig_id}: {e}")

        # Journal: record the resync for later analysis
        try:
            journal.event(sig_id, "signal_resync_from_mt5",
                          market_ticket=sig.market_ticket,
                          extra_market_tickets=extra_markets,
                          market_price=sig.market_fill_price,
                          n_dcas=len(sig.dca_tickets),
                          sl=sig.sl,
                          tp=sig.tps[0] if sig.tps else None,
                          opened_at=opened_at.isoformat(timespec="seconds"),
                          elapsed_min=round(elapsed_min, 1),
                          time_stop_at=time_stop_at.isoformat(timespec="seconds")
                          if time_stop_at else None,
                          be_at_tp_index=be_at_tp_index)
        except Exception:
            pass

    _recover_pending_orders(resynced, pending_orders)


def _recover_pending_orders(resynced: dict, pending_orders: dict):
    """Re-attaches pending MT5 orders to their signals after a restart.

    Limit entries left waiting in MT5 survive a bot restart, but the bot's
    in-memory signal (and its pending_tickets) does not. Attaching them back
    means management messages (time-stop, close) can cancel them too.
    Orders that cannot be tied to a tracked signal are reported, never
    silently ignored.
    """
    if not pending_orders:
        return
    for sig_id, orders in pending_orders.items():
        tickets = [o["ticket"] for o in orders]
        sig = resynced.get(sig_id)
        if sig is not None:
            for t in tickets:
                if t not in sig.pending_tickets:
                    sig.pending_tickets.append(t)
            print(f"[Resync] {sig_id}: re-attached {len(tickets)} pending order(s)")
            try:
                journal.event(sig_id, "startup_pending_orders_attached",
                              tickets=tickets)
            except Exception:
                pass
        else:
            print(f"[Resync] ⚠ {sig_id}: pending order(s) {tickets} with no "
                  f"tracked signal")
            try:
                journal.anomaly(
                    sig_id, "recovery", "warning",
                    f"pending order(s) in MT5 without a tracked signal after "
                    f"restart: {tickets}. They can still fill unmanaged.",
                    tickets=tickets)
            except Exception:
                pass


def _finalize_journal_orphans():
    """Finalizes ORPHAN signals in the journal using MT5 history.

    Root cause (audit 2026-05-16): if the bot restarts and a signal's
    positions have ALREADY closed in MT5, _resync_orphan_positions doesn't
    recover them (it only rebuilds OPEN positions). The signal stays as
    'signal_received' with no 'signal_closed' forever — the journal's
    accounting no longer balances.

    This function (runs at startup, after the resync):
      1. Reads the journal, detects recent orphans (received without closed).
      2. Queries MT5 history_deals.
      3. If all of an orphan's positions closed in MT5 → emits the
         retroactive signal_closed with the REAL MT5 P&L.

    Only looks at the last 7 days — older orphans don't affect current
    trading.
    """
    import json as _json
    import re as _re
    from collections import defaultdict
    from datetime import datetime, timezone, timedelta
    from pathlib import Path

    events_file = Path(__file__).parent / "data" / "trade_events.jsonl"
    if not events_file.exists():
        return

    # 1. Detect journal orphans
    received = {}
    closed = set()
    try:
        for line in events_file.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            e = _json.loads(line)
            ev, sid = e.get("ev"), e.get("sig")
            if ev == "signal_received":
                received[sid] = e.get("ts", "")
            elif ev == "signal_closed":
                closed.add(sid)
    except Exception as e:
        print(f"[OrphanFinalizer] error reading journal: {e}")
        return

    cutoff_iso = (datetime.utcnow() - timedelta(days=7)).isoformat()
    orphans = {s: t for s, t in received.items()
               if s not in closed and s and s.startswith("canal")
               and t >= cutoff_iso}
    if not orphans:
        print("[OrphanFinalizer] no recent orphans in the journal. OK.")
        return

    print(f"[OrphanFinalizer] {len(orphans)} recent orphans in journal: "
          f"{sorted(orphans.keys())}")

    # 2. Query MT5 history
    t_from = datetime.now(timezone.utc) - timedelta(days=7)
    t_to = datetime.now(timezone.utc) + timedelta(hours=1)
    try:
        deals = mt5.history_deals_get(t_from, t_to) or []
    except Exception as e:
        print(f"[OrphanFinalizer] error querying MT5: {e}")
        return

    rx = _re.compile(r"(?:DCA_)?c(\d+)_(\d+)")
    pos_deals = defaultdict(list)
    for d in deals:
        pos_deals[d.position_id].append(d)
    pos_to_sig = {}
    for pid, dl in pos_deals.items():
        for d in dl:
            m = rx.match(d.comment or "")
            if m:
                pos_to_sig[pid] = (f"{executor._channel_from_prefix(int(m.group(1)))}"
                                   f"_{m.group(2)}")
                break

    # P&L and status per signal
    sig_pnl = defaultdict(float)
    sig_has_open = defaultdict(bool)
    sig_has_deals = set()
    for pid, dl in pos_deals.items():
        sig = pos_to_sig.get(pid)
        if not sig:
            continue
        sig_has_deals.add(sig)
        if any(d.entry == 1 for d in dl):
            sig_pnl[sig] += sum(d.profit for d in dl if d.entry == 1)
        else:
            sig_has_open[sig] = True

    # 3. Finalize orphans whose positions ALL closed in MT5
    n_fixed = 0
    for sid in orphans:
        if sid not in sig_has_deals:
            # Never opened a position (e.g. market_fill_failed) — don't finalize
            continue
        if sig_has_open.get(sid):
            # Still has open positions — the resync/reconciler handles it
            continue
        pnl = round(sig_pnl.get(sid, 0.0), 2)
        try:
            journal.event(sid, "journal_orphan_finalized",
                          total_pl=pnl, source="mt5_history_startup")
            journal.event(sid, "signal_closed",
                          tag="ORPHAN_RECONCILED", total_pl=pnl)
            print(f"  • {sid}: retroactively finalized P&L=${pnl:+.2f} "
                  f"(close detected in MT5 history)")
            n_fixed += 1
        except Exception as e:
            print(f"  ! error finalizing {sid}: {e}")

    print(f"[OrphanFinalizer] {n_fixed} orphans finalized with MT5 P&L.")


def _git_info() -> dict:
    """Returns git info for the current session (commit, branch, dirty).
    Best-effort: returns None for each field if git fails. Included in the
    session_started event so every ledger trade knows which code version
    executed it (rollup in reconcile.py)."""
    import subprocess

    def _run(args):
        try:
            return subprocess.check_output(
                args, cwd=Path(__file__).parent,
                stderr=subprocess.DEVNULL, text=True).strip()
        except Exception:
            return None

    commit = _run(["git", "rev-parse", "--short", "HEAD"])
    branch = _run(["git", "rev-parse", "--abbrev-ref", "HEAD"])
    dirty_out = _run(["git", "status", "--porcelain"])
    dirty = bool(dirty_out) if dirty_out is not None else None
    return {"git_commit": commit, "git_branch": branch, "git_dirty": dirty}


async def main():
    print("=" * 60)
    print("  Telegram Signal Copier")
    print("=" * 60)

    # One process per data directory: two instances sharing the journal and
    # ledger can corrupt data and duplicate orders.
    _lock_path = instance_lock.acquire(Path(__file__).parent / "data" / "bot.lock")
    if _lock_path is None:
        print("[Lock] Another bot instance is already running for this data "
              "directory. Exiting.")
        return

    # Session marker — code version running this startup.
    # Reconcile matches each trade with the session_started whose window
    # covers it → every ledger row carries its `bot_version`.
    journal.event("bot", "session_started", **_git_info(),
                  started_utc=datetime.utcnow().isoformat(timespec="seconds"))

    # Validate minimal configuration
    if not config.CANAL1_BUY_STICKER_ID or not config.CANAL1_SELL_STICKER_ID:
        print("\n⚠  WARNING: Channel 1 sticker IDs not configured.")
        print("   The bot will only open a market order when it recognizes the sticker.")
        print("   When a new sticker arrives, its ID will appear in the console.\n")

    # Connect MT5
    if not executor.init():
        print("[ERROR] Cannot connect to MT5. Make sure the terminal is open.")
        sys.exit(1)

    # Resync orphan positions: if the bot restarted leaving positions open
    # in MT5, pick them up so auto-finalize tracks them.
    _resync_orphan_positions()

    # Finalize journal orphans: signals that closed in MT5 while the bot
    # wasn't tracking them (restart + already closed positions). Records the
    # retroactive signal_closed with real P&L — without this the journal's
    # accounting no longer balances (audit 2026-05-16).
    _finalize_journal_orphans()

    # Reconcile order intents that were sent but whose result was never
    # recorded (crash/reboot/network loss mid-order). Without this the bot
    # cannot know whether a trade was already placed and could duplicate it.
    try:
        executor.reconcile_unresolved_intents()
    except Exception as e:
        print(f"[Recovery] reconciliation error: {e}")
        journal.anomaly("bot", "recovery", "critical",
                        f"startup intent reconciliation crashed: "
                        f"{type(e).__name__}: {e}")

    # Start Telethon
    await client.start(phone=config.TELEGRAM_PHONE)
    me = await client.get_me()
    print(f"\n[Telegram] Connected as: {me.first_name} (@{me.username})")
    for ch in config.CHANNELS:
        if ch.enabled:
            print(f"[Telegram] Listening to {ch.name} "
                  f"(ID={ch.chat_id}, mode={ch.mode})")
    if config.AI_INTENT_MODE:
        print(f"[AI] PipCommander mode active — Gemini ({config.AI_MODEL}) "
              f"interprets every message. DRY_RUN={config.AI_DRY_RUN} "
              f"MIN_CONF={config.AI_MIN_CONFIDENCE}")
    print("\n  Bot active. Press Ctrl+C to stop.\n")

    asyncio.ensure_future(_heartbeat())
    asyncio.ensure_future(_telegram_connection_monitor())
    asyncio.ensure_future(_mt5_connection_monitor())
    # Watchdog: URGENT notify if an open signal has gone >2min with no TPs/SL
    # applied. Last-resort defense for cases like canal1_19484 and
    # canal1_19498 (2026-05-07 session) where the normal flow failed and
    # positions were left NAKED in MT5 without the bot noticing.
    # In AI mode entries are opened WITHOUT SL/TP on purpose: PipCommander
    # sends those levels in later messages. The NAKED watchdog would raise
    # false alarms, so it's disabled while AI_ALLOW_NAKED=1.
    if not (config.AI_INTENT_MODE and config.AI_ALLOW_NAKED):
        asyncio.ensure_future(_naked_signal_watchdog())
    else:
        print("[AI] NAKED watchdog disabled (SL/TP arrive in later messages)")
    asyncio.ensure_future(_pending_correction_watchdog())
    asyncio.ensure_future(_position_reconciler())
    # Active poller: bypasses Telethon's updateChannelTooLong.
    # Delivers Channel 2 messages and edits in ~1s instead of 60-600s.
    asyncio.ensure_future(poll_loop())

    try:
        await client.run_until_disconnected()
    finally:
        journal.event("bot", "session_closed",
                      ended_utc=datetime.utcnow().isoformat(timespec="seconds"))
        executor.shutdown()
        instance_lock.release(_lock_path)
        print("\nBot stopped.")


if __name__ == "__main__":
    asyncio.run(main())
