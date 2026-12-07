"""
Telethon handlers for Channel 1 and Channel 2.

Channel 2 flow:
  NewMessage (without reply)  → initial signal → immediate market order
  MessageEdited               → adds range/TPs/SL → places DCA limits
  NewMessage (with reply)     → management message → action

Channel 1 flow:
  NewMessage sticker          → immediate market order (direction by file_id)
  NewMessage text             → adds range/TPs/SL → places DCA limits
  NewMessage (with reply)     → management message → action
"""

import asyncio
from datetime import datetime, timedelta

from telethon import TelegramClient, events

import config
import executor
import ai_intent
import journal
import logger
import dca_monitor
import pending_actions
import strategies
from classifier import classify, classify_async
from parser import (
    correct_tp_typos,
    dca_equispaced_prices,
    far_extreme_price,
    is_canal1_signal_text,
    is_canal2_entry,
    levels_consistent_with_direction,
    parse_canal1_text,
    parse_canal2,
    predict_levels,
    predict_sl_from_entry,
    validate_range_vs_entry,
)
from state import Signal, state
from market_context import compute_market_context


def _sig_id(signal: Signal) -> str:
    """Unique identifier for the journal. Same format as state._key()."""
    return f"{signal.channel}_{signal.message_id}"


def _log_strategy_snapshot(signal: Signal, *, num_entries: int | None = None,
                           time_stop_min: int | None = None):
    """Logs the effective config of the signal for later analysis."""
    try:
        journal.event(
            _sig_id(signal), "strategy_snapshot",
            entry_mode=signal.entry_mode,
            num_entries=num_entries,
            target_tp_index=signal.target_tp_index,
            be_at_tp_index=signal.be_at_tp_index,
            time_stop_min=time_stop_min,
            time_stop_at=signal.time_stop_at,
            adverse_action=signal.adverse_action,
            effective_lot=signal.effective_lot,
            magic=signal.magic,
        )
    except Exception:
        pass


def _realized_pl(signal: Signal):
    """Best-effort: realized PnL of this signal's tickets via MT5 history_deals.

    Returns a float or None if it cannot be calculated. Used by finalize_trade
    to record the final PnL when the signal closes.

    Implementation: query by `position=ticket` instead of a time window.
    In MT5, the ticket of the opening deal becomes position_id, and
    history_deals_get(position=...) returns ALL deals (open+close) for that
    position regardless of timezone. This avoids the naive UTC vs local time
    bug that left the window offset and returned an empty list
    (the canal2_40/46 deals from 2026-04-23 ended up with pnl=None because of it).
    """
    try:
        import MetaTrader5 as mt5
        tickets = signal.all_filled_tickets
        if not tickets:
            return None
        total = 0.0
        found_any = False
        for ticket in tickets:
            deals = mt5.history_deals_get(position=ticket)
            if not deals:
                continue
            for d in deals:
                # Defensive magic filter: if the ticket were recycled due to
                # some error, discard deals belonging to other signals.
                if d.magic == signal.magic:
                    total += d.profit + d.commission + d.swap
                    found_any = True
        return round(total, 2) if found_any else None
    except Exception as e:
        print(f"[Journal] Realized PnL not calculable: {e}")
        return None


async def _finalize_signal(signal: Signal, closed_by: str, notes: str = ""):
    """Closes the trade in the journal with the available information.

    Called when the signal moves to status="closed" through a known path
    (CLOSE_ALL, detected SL hit, legacy time-stop). PnL is calculated via
    MT5 history_deals if possible; if that fails it stays None and can be
    completed manually from the JSONL.

    Before finalize_trade it emits a `pos_summary` event with details for
    each position (type, assigned TP, individual P&L). Useful for later
    diagnostics — especially for validating the double_market strategy.
    """
    try:
        sig_id = _sig_id(signal)
        now = datetime.utcnow()
        duration_s = (now - signal.timestamp).total_seconds()
        # Brief wait so the closing deal reaches MT5 history
        await asyncio.sleep(0.5)

        # ── pos_summary: detail per position (type + assigned TP + P&L) ──
        try:
            import MetaTrader5 as _mt5
            is_scale_out = (signal.entry_mode == "scale_out")
            positions_info = []
            for ticket in signal.all_filled_tickets:
                if ticket == signal.market_ticket:
                    pos_type = "market_a"
                elif ticket in signal.extra_market_tickets:
                    # In scale_out the extras are legs (1 per TP); in legacy
                    # double market it is Pos B.
                    pos_type = "scale_out_leg" if is_scale_out else "market_b"
                else:
                    pos_type = "dca"
                tp_override = signal.tp_overrides.get(ticket)
                # Sum the ticket's P&L via history_deals
                deals = _mt5.history_deals_get(position=ticket)
                pl_ticket = sum(d.profit for d in deals) if deals else None
                close_price = next((d.price for d in (deals or [])
                                   if getattr(d, "entry", None) == 1), None)
                positions_info.append({
                    "ticket": ticket,
                    "type": pos_type,
                    "tp_override_idx": tp_override,
                    "pl": round(pl_ticket, 2) if pl_ticket is not None else None,
                    "close_price": close_price,
                })
            journal.event(sig_id, "pos_summary",
                          n_positions=len(positions_info),
                          positions=positions_info,
                          entry_mode=signal.entry_mode,
                          had_double_market=bool(signal.extra_market_tickets)
                                             and not is_scale_out)
        except Exception as e:
            print(f"[Journal] pos_summary error (non-critical): {e}")

        pnl = _realized_pl(signal)
        journal.finalize_trade(
            sig_id,
            closed_at_utc=now.isoformat(timespec="milliseconds"),
            closed_by=closed_by,
            duration_sec=round(duration_s, 1),
            total_pnl_usd=pnl,
            sl_final=signal.sl,
            n_tickets_opened=len(signal.all_filled_tickets),
            notes=notes,
        )
    except Exception as e:
        print(f"[Journal] _finalize_signal error: {e}")

client = TelegramClient(config.TELEGRAM_SESSION_NAME, config.TELEGRAM_API_ID, config.TELEGRAM_API_HASH)


# ─── Conditional handler registration ───────────────────────────────────────
# In AI mode only one channel exists (CANAL_1_ID). CANAL_2_ID=0 disables its
# handlers. We don't pass empty lists to Telethon: an empty list could be
# interpreted as "no filter" and fire in ALL chats.
def _active_chats(*ids: int) -> list[int]:
    return [i for i in ids if i]


def _on_new_message(*ids: int):
    chats = _active_chats(*ids)
    return client.on(events.NewMessage(chats=chats)) if chats else (lambda fn: fn)


def _on_edited_message(*ids: int):
    chats = _active_chats(*ids)
    return client.on(events.MessageEdited(chats=chats)) if chats else (lambda fn: fn)


def _on_deleted_message(*ids: int):
    chats = _active_chats(*ids)
    return client.on(events.MessageDeleted(chats=chats)) if chats else (lambda fn: fn)


# ─── async→sync MT5 helper ────────────────────────────────────────────────────

async def _run(fn, *args, **kwargs):
    """Runs a synchronous MT5 function in a thread pool."""
    loop = asyncio.get_event_loop()
    return await loop.run_in_executor(None, lambda: fn(*args, **kwargs))


# ─── Telegram notifications to the user ──────────────────────────────────────

# _notify_peer: legacy (Telethon fallback without a bot token). Kept for
# compatibility with test_notifications.py, which resets it with _ln._notify_peer=None.
_notify_peer = None


async def notify(text: str):
    """Sends a notification to the user via Telegram.

    If config.TELEGRAM_BOT_TOKEN is set, use the Bot HTTP API:
    the crab bot sends the message to the NOTIFY_CHAT_ID group → real mobile push.

    If there is no token (or it fails), fall back to the legacy method with
    client.send_message() (the user's own messages don't generate a push).

    Never raises: if Telegram fails, log it and continue.

    INSTRUMENTATION (2026-05-14): every attempt is logged to the journal as
    notify_sent (OK) or notify_failed (with the error). This lets us diagnose
    later whether notifications arrived without watching the live console.
    """
    token = getattr(config, "TELEGRAM_BOT_TOKEN", None)
    text_preview = text[:120].replace("\n", " | ")

    if token:
        import urllib.request
        import urllib.error
        import json as _json

        # Resolve chat_id: "me" → numeric ID of the user via Telethon.
        # The Bot API doesn't understand "me"; it needs the recipient's user_id.
        chat_id = config.NOTIFY_CHAT_ID
        if isinstance(chat_id, str) and chat_id.strip().lower() == "me":
            try:
                me = await client.get_me()
                chat_id = me.id
            except Exception as exc:
                print(f"[Notify] Could not resolve 'me': {exc}")
                journal.event("bot", "notify_failed",
                              method="bot_api", reason=f"resolve_me: {exc}",
                              text_preview=text_preview)
                return

        def _http_send():
            url = f"https://api.telegram.org/bot{token}/sendMessage"
            payload = _json.dumps({
                "chat_id": chat_id,
                "text": text,
            }).encode("utf-8")
            req = urllib.request.Request(
                url, data=payload,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            try:
                with urllib.request.urlopen(req, timeout=10) as resp:
                    return resp.status
            except urllib.error.HTTPError as exc:
                body = exc.read().decode("utf-8", errors="replace")
                raise RuntimeError(f"HTTP {exc.code}: {body}") from exc

        try:
            status = await asyncio.to_thread(_http_send)
            journal.event("bot", "notify_sent",
                          method="bot_api", chat_id=str(chat_id),
                          status=status, text_preview=text_preview,
                          text_len=len(text))
        except Exception as e:
            print(f"[Notify] ERROR sending notification (Bot API): {e} | text={text[:80]!r}")
            journal.event("bot", "notify_failed",
                          method="bot_api", chat_id=str(chat_id),
                          error=str(e)[:300], text_preview=text_preview,
                          text_len=len(text))
        return

    # Fallback: user's Telethon (no mobile push notification)
    global _notify_peer
    try:
        if _notify_peer is None:
            chat = config.NOTIFY_CHAT_ID
            if isinstance(chat, str) and chat.lstrip("-").isdigit():
                chat = int(chat)
            _notify_peer = await client.get_entity(chat)
        await client.send_message(_notify_peer, text)
        journal.event("bot", "notify_sent",
                      method="telethon_fallback", text_preview=text_preview,
                      text_len=len(text),
                      warning="NO push notification on mobile (telethon fallback)")
    except Exception as e:
        print(f"[Notify] ERROR sending notification (Telethon fallback): {e} | text={text[:80]!r}")
        journal.event("bot", "notify_failed",
                      method="telethon_fallback", error=str(e)[:300],
                      text_preview=text_preview, text_len=len(text))


# ─── Contextual notify: ambiguous decision ───────────────────────────────────
#
# When the classifier (Gemini) returns a non-INFO action with confidence
# 0.5-0.8 (ambiguous zone), we don't apply it automatically — we send the user
# a full summary of the trade state + what the trader says + Gemini's proposal
# so they can decide. Mobile-friendly, everything on one screen.

async def notify_ambiguous_decision(signal: "Signal", classification: dict,
                                    raw_text: str):
    """Contextual summary to the user when there's doubt about what to do.

    Gathers a fresh TradeContext (queries MT5), formats key info +
    a quote of the trader's message + Gemini's proposal with its reasoning,
    and sends it via notify(). The bot does NOT act — it waits for the user's decision.

    Non-blocking: if Telegram fails, log it and continue.
    """
    try:
        ctx = signal.build_context()

        # Mark hit TPs (price crossed in the favorable direction)
        def _tp_hit_marker(tp_value: float) -> str:
            cur = ctx.current_price
            if cur is None or tp_value is None:
                return ""
            if ctx.direction == "BUY" and cur >= tp_value:
                return "✅"
            if ctx.direction == "SELL" and cur <= tp_value:
                return "✅"
            return ""

        tps_str = " ".join(
            f"TP{i+1}({tp:.1f}){_tp_hit_marker(tp)}"
            for i, tp in enumerate(ctx.tps[:5])
        ) if ctx.tps else "(no TPs)"

        sl_str = f"{ctx.sl:.2f}" if ctx.sl else "(no SL)"
        if ctx.be_armed and ctx.sl is not None:
            sl_str += " [BE armed]"

        cur_str = f"{ctx.current_price:.2f}" if ctx.current_price else "n/a"
        action = classification.get("action", "?")
        conf = classification.get("confidence", 0)
        reasoning = classification.get("reasoning") or classification.get("_reason") or "-"

        # Trim the trader's message so it doesn't inflate
        trader_msg = (raw_text or "").strip().replace("\n\n", "\n")
        if len(trader_msg) > 250:
            trader_msg = trader_msg[:247] + "..."

        text = (
            f"⚠️ DECISION REQUIRED — {ctx.signal_id}\n"
            f"\n"
            f"📊 {ctx.direction} @{ctx.entry_price} ({ctx.elapsed_min:.0f} min ago)\n"
            f"💰 Floating P&L: ${ctx.floating_pnl_total:+.2f}\n"
            f"🎯 Positions: {ctx.n_open} open of {ctx.n_initial} original\n"
            f"\n"
            f"📈 TPs: {tps_str}\n"
            f"🛡️ SL: {sl_str}\n"
            f"📍 Current price: {cur_str}\n"
            f"\n"
            f"💬 Trader says:\n"
            f"\"{trader_msg}\"\n"
            f"\n"
            f"🤖 Gemini proposes: {action}\n"
            f"   Confidence: {conf:.2f} (ambiguous zone 0.5-0.8)\n"
            f"   Reason: {reasoning}\n"
            f"\n"
            f"❓ Options:\n"
            f"  1️⃣ Close all now → secure ${ctx.floating_pnl_total:+.2f}\n"
            f"  2️⃣ Let it run according to current TPs/SL\n"
            f"  3️⃣ Move SL to the current price ({cur_str}) to secure\n"
            f"\n"
            f"(Bot will NOT act — you decide and execute in MT5.\n"
            f"Automatic replies will be added in a future phase)"
        )
        print(f"[Notify Ambig] summary sent for {ctx.signal_id} "
              f"action={action} conf={conf:.2f}")
        try:
            journal.event(ctx.signal_id, "ambiguous_decision_notified",
                          action=action, confidence=conf, reasoning=reasoning,
                          n_open=ctx.n_open, floating_pnl=ctx.floating_pnl_total,
                          current_price=ctx.current_price)
        except Exception:
            pass
        await notify(text)
    except Exception as e:
        print(f"[Notify Ambig] error sending notify: {e}")


# ─── Edit event deduplication ──────────────────────────────────────────────────
#
# Telethon sometimes emits the same MessageEdited more than once (same
# message_id, same edit_date) after a reconnection or because of latency.
# Without dedup, every repetition calls the parser again and, if the TPs differ
# from the previous ones (they don't, but the bot doesn't know that), it applies
# SL/TP again unnecessarily. Worse: if the edit coincides with the arrival of
# the range, _handle_range_arrival_safety would run twice
# (range_safety_applied prevents the logic, but this saves us the work).
#
# Key: (channel, message_id, edit_date_isoformat). Bounded set so it doesn't
# grow indefinitely — only the latest N entries are kept.

_seen_edits: set[tuple] = set()
_seen_edits_order: list[tuple] = []
_SEEN_EDITS_MAX = 1000

# ─── New message deduplication (poller + event system) ────────────────────────
#
# The active poller and the Telethon handlers can see the same new message.
# _new_msg_already_seen guarantees that only one of them processes it.
# Same mechanism as _seen_edits but without edit_date (new messages don't have one).

_seen_new_msg_ids: set[tuple] = set()
_seen_new_msgs_order: list[tuple] = []
_SEEN_NEW_MAX = 500


def _new_msg_already_seen(channel: str, msg_id: int) -> bool:
    """True if this new message was already dispatched. Marks it as seen otherwise."""
    key = (channel, msg_id)
    if key in _seen_new_msg_ids:
        return True
    _seen_new_msg_ids.add(key)
    _seen_new_msgs_order.append(key)
    if len(_seen_new_msgs_order) > _SEEN_NEW_MAX:
        old = _seen_new_msgs_order.pop(0)
        _seen_new_msg_ids.discard(old)
    return False


def _edit_already_seen(channel: str, msg) -> bool:
    """True if this edit was already processed. Marks it as seen otherwise."""
    edit_date = getattr(msg, "edit_date", None)
    if edit_date is None:
        return False  # without edit_date we can't dedup — always process
    key = (channel, msg.id, edit_date.isoformat())
    if key in _seen_edits:
        return True
    _seen_edits.add(key)
    _seen_edits_order.append(key)
    if len(_seen_edits_order) > _SEEN_EDITS_MAX:
        old = _seen_edits_order.pop(0)
        _seen_edits.discard(old)
    return False


# ─── Per-channel configuration helpers ───────────────────────────────────────

def _num_entries_for_channel(channel: str) -> int:
    """Number of entries (market + limits) configured for this channel."""
    if channel == "canal1":
        return config.STRATEGY_C1_NUM_ENTRIES
    return config.STRATEGY_C2_NUM_ENTRIES


# ─── DCA ──────────────────────────────────────────────────────────────────────

async def _place_dca(signal: Signal):
    """Places the additional entries according to the signal's `entry_mode`.

    Strategies validated IS/OOS 2026 (analyze_real_price_2026.py):

      • "extremes"  (Channel 1 with a range): only 1 limit at the opposite extreme.
                    The 2nd entry opens only if price moves against us.
                    Validated: $+1187 IS / $+1509 OOS (DT Investing).

      • "intra_dca" (Channel 2): N-1 evenly spaced limits within the range.
                    The monitor opens them as market orders when price touches them.
                    Validated: $+901 IS / $+611 OOS with BE@TP1 (Gold Standard).

      • "market_only" or no range: no DCA is placed. The monitor only starts if
                                   time_stop or BE is configured.

    The monitor also watches the BE move (move SL→entry when TP_be is hit) and
    the time-stop (forced close if TP1 hasn't been hit within N min).

    IMPORTANT — race condition: this function can be called simultaneously from
    the edit handler and the reply handler (Channel 2). We set dca_placed=True
    SYNCHRONOUSLY before any `await` so that if two coroutines arrive at once,
    only the first one proceeds and the second returns immediately.
    (asyncio is cooperatively single-threaded: what happens before the first await
    is atomic from the point of view of other coroutines.)
    """
    if signal.dca_placed:
        return
    signal.dca_placed = True  # ← ATOMIC: before any await

    needs_monitor_anyway = (
        signal.time_stop_at is not None or signal.be_at_tp_index is not None
    )

    # No range: nothing to stagger. Start the monitor only if BE/time-stop is active.
    if signal.range_low is None:
        if needs_monitor_anyway:
            print(f"[DCA Monitor] No range. Monitor only for BE/time-stop "
                  f"(be@idx={signal.be_at_tp_index}, ts={signal.time_stop_at})")
            dca_monitor.start(signal, [])
        return

    # Read the actual price of the initial market order (filters adverse levels)
    entry = await _run(executor.entry_price, signal.market_ticket) if signal.market_ticket else None

    # Determine levels according to entry_mode
    mode = signal.entry_mode or "market_only"

    if mode == "extremes":
        far = far_extreme_price(signal.direction, signal.range_low, signal.range_high)
        # Only add the far extreme if the entry isn't already there
        if entry is not None:
            adverse = (signal.direction == "BUY" and far < entry) or \
                      (signal.direction == "SELL" and far > entry)
            levels = [far] if adverse else []
        else:
            levels = [far]
        kind_label = "EXTREMES (1 limit at the opposite extreme)"

    elif mode == "intra_dca":
        n_entries = _num_entries_for_channel(signal.channel)
        # ── DO NOT cap n_entries by len(signal.tps) ───────────────────────────
        # Change 2026-05-15 (Commit C DCA restructuring):
        # BEFORE we capped n_entries to the actual number of TPs from the channel
        # to "avoid positions with a duplicate TP". BUT the channel sends TPs in
        # waves (first TP1 alone, then all 5). If we capped when only 1 TP was
        # present -> we calculated 0 DCAs -> once the full TPs arrived the levels
        # were already frozen. canal2_12379 lost -$16.49 that way
        # (1 TP -> 0 DCAs -> full SL with no averaging).
        #
        # NOW: we ALWAYS calculate the full n_entries. The monitor handles missing
        # TPs with the dca_deferred_dup_tp guard, which now has a timeout
        # (if no more TPs arrive after Xs, it still opens with the last available
        # TP — a duplicate is preferable to losing the DCA).
        levels = dca_equispaced_prices(
            signal.direction, signal.range_low, signal.range_high,
            n_entries, entry_price=entry,
        )
        kind_label = f"INTRA-DCA ({n_entries} evenly spaced entries, ch={signal.channel})"

    else:  # market_only or unknown fallback
        levels = []
        kind_label = "MARKET-ONLY (no DCA)"

    if not levels and not needs_monitor_anyway:
        print(f"[DCA Monitor] {kind_label}: no adverse levels "
              f"(entry={entry}, range={signal.range_low}-{signal.range_high}). "
              f"No BE/TS configured → monitor not started.")
        return

    print(f"[DCA Monitor] {kind_label} | Entry={entry} | Levels: {levels} "
          f"| time_stop={signal.time_stop_at} | be_at_tp_idx={signal.be_at_tp_index}")
    dca_monitor.start(signal, levels)


async def _open_extra_legs(sig: Signal, msg_id: int) -> None:
    """Opens ADDITIONAL market positions beyond the initial one, depending on the mode.

    "scale_out" mode (test week 2026-05-17): opens N-1 extra market positions
    at once (N = STRATEGY_Cx_NUM_ENTRIES), all at LOT_SIZE, with NO tp_override.
    The normal staggering in _apply_sl_tp assigns position k -> TPk
    => one position per TP, closed in partials as price touches each TP.
    No DCA, no Pos B with an override.

    Legacy "double market" mode (STRATEGY_DOUBLE_MARKET_ENABLED): a single
    extra position (Pos B) with a TP override to STRATEGY_DOUBLE_MARKET_TP_INDEX.

    Called right after opening the initial market order, before the levels arrive:
    the legs open "naked" and _apply_sl_tp sets their SL/TP when the range arrives
    (same pattern as the initial market order).

    The mode is read from config (not sig.entry_mode) because in Channel 1 the
    entry_mode is not yet set at this point in the flow.
    """
    channel = sig.channel
    entry_mode = (config.STRATEGY_C1_ENTRY_MODE if channel == "canal1"
                  else config.STRATEGY_C2_ENTRY_MODE)
    magic = config.magic_for(channel)
    cprefix = "c1" if channel == "canal1" else "c2"
    sig_id = _sig_id(sig)

    # ── scale_out mode: N-1 market legs, natural staggering (no override) ──
    if entry_mode == "scale_out":
        n_legs = _num_entries_for_channel(channel)
        opened = 0
        n_attempted = max(0, n_legs - 1)
        for n in range(1, n_legs):   # n = 1..N-1 (leg 0 is the initial market order)
            result = await _run(executor.open_market_with_fill, sig.direction,
                                config.LOT_SIZE, None, None,
                                f"{cprefix}_{msg_id}_B{n}", magic)
            if not result:
                journal.event(sig_id, "scale_out_leg_fill_failed", leg=n)
                print(f"[{channel}] Scale-out leg B{n} FAILED")
                continue
            ticket_l, fill_l = result
            sig.extra_market_tickets.append(ticket_l)
            sig.extra_market_fill_prices.append(fill_l)
            opened += 1
            journal.event(sig_id, "scale_out_leg_filled",
                          ticket=ticket_l, price=fill_l, leg=n,
                          fill_a=sig.market_fill_price)
        print(f"[{channel}] Scale-out: {opened + 1}/{n_legs} market positions "
              f"opened (1 initial + {opened} legs), staggered TPs")

        # C1 (Batch C): if legs were missing due to a fill failure, emit an anomaly
        # according to severity. Before, only the per-leg `*_fill_failed` events
        # were logged and the signal stayed degraded silently.
        summary = _scale_out_fill_summary(n_attempted, opened)
        if summary["severity"]:
            journal.anomaly(sig_id, "fill", summary["severity"],
                            f"scale_out partial fill — {opened}/{n_attempted} "
                            f"extra legs (1 initial + {opened} of "
                            f"{n_attempted} extra = {opened+1}/{n_legs} total)",
                            channel=channel,
                            n_legs_expected=n_legs,
                            n_legs_filled=opened + 1,
                            n_extra_attempted=n_attempted,
                            n_extra_filled=opened,
                            fill_ratio=round(summary["fill_ratio"], 2))
        return

    # ── Legacy double market mode: 1 Pos B with TP override ──
    if not config.STRATEGY_DOUBLE_MARKET_ENABLED:
        return

    result_b = await _run(executor.open_market_with_fill, sig.direction,
                          config.LOT_SIZE, None, None,
                          f"{cprefix}_{msg_id}_B", magic)
    if not result_b:
        journal.event(sig_id, "market_b_fill_failed",
                      reason="executor.open_market returned None")
        print(f"[{channel}] Market B FAILED — operating with Market A only")
        return

    ticket_b, fill_price_b = result_b
    sig.extra_market_tickets.append(ticket_b)
    sig.extra_market_fill_prices.append(fill_price_b)
    sig.tp_overrides[ticket_b] = config.STRATEGY_DOUBLE_MARKET_TP_INDEX

    journal.event(sig_id, "market_b_filled",
                  ticket=ticket_b, price=fill_price_b,
                  tp_index=config.STRATEGY_DOUBLE_MARKET_TP_INDEX,
                  fill_a=sig.market_fill_price,
                  spread_a_to_b=(fill_price_b - sig.market_fill_price)
                                 if sig.market_fill_price else None)
    print(f"[{channel}] Market B opened: ticket={ticket_b} @ {fill_price_b} "
          f"(TP override → TP{config.STRATEGY_DOUBLE_MARKET_TP_INDEX + 1})")


async def _apply_sl_tp(signal: Signal):
    """Applies a common SL and per-position TP to ALL entries already open.

    TP assignment modes (delegated to Signal.tp_for_position):
      - target_tp_index None: STAGGERED. Position i → tps[i] (market→TP1,
        DCA1→TP2, etc.), with an optional cap via max_tp_index.
      - target_tp_index N: ALL positions close at the same fixed TP.
      - tp_overrides[ticket]: per-ticket override (used by rescue_market
        and double_market to assign a specific TP).

    SL: if BE is already armed (signal.be_armed=True), preserve each ticket's BE
    (SL = its own entry) instead of re-applying the provider's signal.sl.
    Without this, every time a channel edit arrives with new TPs/SL, _apply_sl_tp
    UNDID the BE by moving SL back to the provider's value (seen in the 2026-05-12 session).

    TP CHASING (commit 2026-05-15): if the current price has already passed a
    position's target TP, MT5 would reject that TP with error 10016 (wrong side).
    Instead of retrying 600 times (real case canal2_12405: the position ended up
    without a TP and closed at BE=$0 while price was heading to TP5):
      - if there is a higher TP STILL ahead of price → use that one
        (the position chases a more ambitious target).
      - if price has passed ALL TPs → close the position at market
        (capture the current price, better than any TP).

    Each modify goes through the queue with tick-by-tick retries."""
    if signal.sl is None and not signal.tps:
        return

    # Current tick + stops_level — for the TP chasing logic.
    tick = None
    min_dist = 0.30
    try:
        import MetaTrader5 as _mt5
        tick = await _run(_mt5.symbol_info_tick, config.MT5_SYMBOL)
        si = await _run(_mt5.symbol_info, config.MT5_SYMBOL)
        if si:
            min_dist = si.trade_stops_level * si.point
    except Exception:
        pass
    direction = signal.direction

    for i, t in enumerate(signal.all_filled_tickets):
        # TP according to override or staggered assignment
        if t in signal.tp_overrides and signal.tps:
            override_idx = signal.tp_overrides[t]
            override_idx = max(0, min(override_idx, len(signal.tps) - 1))
            tp_i = signal.tps[override_idx]
        else:
            tp_i = signal.tp_for_position(i)

        # ── TP CHASING ────────────────────────────────────────────────────
        if tp_i is not None and tick is not None and signal.tps:
            if direction == "BUY":
                # Valid TP if it is > min_dist above the current bid
                tp_valido = tp_i > tick.bid + min_dist
                tps_por_delante = [tp for tp in signal.tps
                                   if tp > tick.bid + min_dist]
                next_tp = max(tps_por_delante) if tps_por_delante else None
                cur_price = tick.bid
            else:  # SELL
                tp_valido = tp_i < tick.ask - min_dist
                tps_por_delante = [tp for tp in signal.tps
                                   if tp < tick.ask - min_dist]
                next_tp = min(tps_por_delante) if tps_por_delante else None
                cur_price = tick.ask

            if not tp_valido:
                if next_tp is not None:
                    # Chase: use the most ambitious TP still ahead of price
                    print(f"[TP-chase] #{t}: price {cur_price:.2f} already passed "
                          f"TP={tp_i} → chasing ahead TP = {next_tp}")
                    journal.event(_sig_id(signal), "tp_chase_advanced",
                                  ticket=t, old_tp=tp_i, new_tp=next_tp,
                                  current_price=cur_price, direction=direction)
                    tp_i = next_tp
                else:
                    # Price passed the last KNOWN TP. But is the list
                    # COMPLETE, or will the channel send more TPs?
                    #
                    # Fix 2026-05-16 (point 3, layer B): the channel sends TPs in
                    # waves. Closing at market as soon as the last known TP is
                    # passed is premature if the list is incomplete.
                    # Real case canal2_12513: it closed 2 markets with just [4529].
                    #
                    # We only close at market if the list looks DEFINITIVE:
                    #   - they are NOT predictor TPs (levels_predicted=False), AND
                    #   - there are >=4 TPs (Channel 2 sends 4-5; with 4+ we assume
                    #     the list is reasonably complete).
                    # If the list looks incomplete → DO NOT close: leave the trailing
                    # protective SL and wait for the missing TPs (tp_chase will
                    # pick them up on the next call).
                    lista_completa = (not signal.levels_predicted
                                      and len(signal.tps) >= 4)
                    if lista_completa:
                        print(f"[TP-chase] #{t}: price {cur_price:.2f} passed ALL "
                              f"TPs (complete list of {len(signal.tps)} TPs) "
                              f"→ closing at market")
                        journal.event(_sig_id(signal), "tp_chase_close_market",
                                      ticket=t, last_tp_objetivo=tp_i,
                                      current_price=cur_price, direction=direction,
                                      tps=list(signal.tps))
                        pending_actions.enqueue_close_position(
                            signal, t,
                            label=f"TP_CHASE_CLOSE #{t} (price passed all TPs)")
                        continue  # don't enqueue modify — this position is already closed
                    else:
                        # Incomplete list → protective trailing + wait
                        if direction == "BUY":
                            trailing_sl = round(tick.bid - min_dist - 0.5, 2)
                        else:
                            trailing_sl = round(tick.ask + min_dist + 0.5, 2)
                        print(f"[TP-chase] #{t}: price passed last known TP "
                              f"but list INCOMPLETE ({len(signal.tps)} TPs, "
                              f"predicted={signal.levels_predicted}) → NOT closing, "
                              f"trailing SL {trailing_sl} + waiting for more TPs")
                        journal.event(_sig_id(signal), "tp_chase_hold_incomplete",
                                      ticket=t, current_price=cur_price,
                                      n_tps=len(signal.tps),
                                      levels_predicted=signal.levels_predicted,
                                      trailing_sl=trailing_sl)
                        pending_actions.enqueue_modify_sl(
                            signal, t, trailing_sl,
                            label=f"TP_CHASE_TRAIL #{t}→{trailing_sl} (incomplete TP list)")
                        continue  # don't enqueue the normal modify

        # SL: if BE is armed, use this ticket's entry. Otherwise, signal.sl.
        if signal.be_armed:
            sl_to_apply = await _run(executor.entry_price, t)
            if sl_to_apply is None:
                # No readable entry: apply TP only (don't touch the existing SL)
                if tp_i is not None:
                    pending_actions.enqueue_modify_tp(
                        signal, t, tp_i, label=f"TP[{i}]→{tp_i} #{t} (BE preserved)"
                    )
                continue
        else:
            sl_to_apply = signal.sl

        if sl_to_apply is not None and tp_i is not None:
            label_suffix = " (BE)" if signal.be_armed else ""
            pending_actions.enqueue_modify_sltp(
                signal, t, sl_to_apply, tp_i,
                label=f"SL/TP[{i}]→{tp_i} #{t}{label_suffix}"
            )
        elif sl_to_apply is not None:
            pending_actions.enqueue_modify_sl(signal, t, sl_to_apply, label=f"SL #{t}")
        elif tp_i is not None:
            pending_actions.enqueue_modify_tp(signal, t, tp_i, label=f"TP[{i}]→{tp_i} #{t}")


# ─── Full signal management ───────────────────────────────────────────────────

async def _handle_range_arrival_safety(signal: Signal, lo: float, hi: float) -> bool:
    """Stage 2 of the layered logic: decision when the range arrives.

    Returns True if the signal was closed (the caller must abort the rest of the flow)
    or False if it should continue (apply SL/TPs and limits).

    Tolerance: if |entry - range extreme| ≤ STRATEGY_RANGE_TOLERANCE_USD,
    treat it as A_inside (avoids false positives from spread noise when the entry
    is just outside the range — seen in real logs with a $0.45 difference
    classified as B_favorable and applying the wrong logic).

    Cases:
      A_inside     → continue normally (return False).
      B_favorable  → continue normally: the DCA limits sit on the adverse side
                     (filtered by entry_price in _place_dca), ready to average
                     if price pulls back into the range.
      C_adverse    → apply `signal.adverse_action`:
        - rescue_market      → keep the original market order + open a new market
                                order at the current price (optimal rescue entry);
                                common SL; the rescue gets the LAST TP via
                                tp_overrides (better entry → larger move).
                                ⭐ Agreed default.
        - close              → close the market order + cancel pending. No DCA. (legacy)
        - hold_with_limits   → keep the market order and open limits from the range
        - hold_no_limits     → keep the market order with no DCA. Provider's SL.
        - hold_sl_to_extreme → keep the market order with SL moved to the extreme
    """
    if signal.range_safety_applied:
        return False  # already decided in an earlier edit
    signal.range_safety_applied = True

    if not signal.market_ticket:
        return False  # nothing to evaluate (no market order was opened)

    entry = await _run(executor.entry_price, signal.market_ticket)
    if entry is None:
        return False  # can't evaluate — let the normal flow continue

    # Determine case A/B/C with tolerance
    tol = config.STRATEGY_RANGE_TOLERANCE_USD
    if (lo - tol) <= entry <= (hi + tol):
        case = "A_inside"
    else:
        if signal.direction == "BUY":
            favorable = entry > hi  # entered above → already in profit on BUY
        else:  # SELL
            favorable = entry < lo  # entered below → already in profit on SELL
        case = "B_favorable" if favorable else "C_adverse"

    print(f"[Layered] entry={entry:.2f} range=[{lo}-{hi}] dir={signal.direction} "
          f"tol=±{tol} → case {case}")

    sig_id = _sig_id(signal)
    journal.event(sig_id, "layered_decision",
                  case=case, entry=entry, range_low=lo, range_high=hi,
                  tolerance=tol, action_planned=signal.adverse_action if case == "C_adverse" else "normal_flow")
    journal.update_trade(sig_id, range_decision=case)

    if case in ("A_inside", "B_favorable"):
        return False  # normal flow: apply SL/TP, open entry_mode limits

    # ── Adverse case C ──
    action = signal.adverse_action

    if action == "rescue_market":
        # Keep the original + open a new market order at the current price.
        # The rescue is the optimal entry (adverse price = better for BUY/SELL).
        # Common SL, rescue TP = last available TP (largest potential move).
        try:
            tick = await _run(executor.current_tick)
        except Exception as e:
            print(f"[Layered] rescue_market: could not read tick ({e}) → fallback close")
            action = "close"
        else:
            current_price = (tick["ask"] if signal.direction == "BUY"
                             else tick["bid"])
            # Sanity: the current price MUST be adverse vs the original entry
            adverse_now = ((signal.direction == "BUY" and current_price < entry)
                           or (signal.direction == "SELL" and current_price > entry))
            if not adverse_now:
                # Price has already moved favorably → no rescue needed. BUT the
                # provider's SL was calculated for an entry inside the range,
                # while OUR entry is displaced. If it ended up on the wrong side,
                # MT5 will reject it 27,000 times and block the event loop
                # (seen in the 2026-05-06 session, canal2_12161). We adapt:
                # preserve the SL distance the trader gave us but apply it from
                # OUR displaced entry.
                sl_invalid = (signal.sl is not None and (
                    (signal.direction == "BUY" and signal.sl >= entry) or
                    (signal.direction == "SELL" and signal.sl <= entry)
                ))
                if sl_invalid:
                    original_sl = signal.sl
                    if signal.direction == "BUY":
                        # Trader's SL was below the range → distance = lo - sl
                        sl_dist = max(0.0, lo - original_sl)
                        new_sl = entry - sl_dist
                    else:  # SELL
                        # Trader's SL was above the range → distance = sl - hi
                        sl_dist = max(0.0, original_sl - hi)
                        new_sl = entry + sl_dist
                    print(f"[Layered] rescue skipped (favorable price). Provider SL "
                          f"{original_sl} invalid for entry "
                          f"{entry:.2f} → adapted to {new_sl:.2f} "
                          f"(preserved distance ${sl_dist:.2f})")
                    signal.sl = new_sl
                    journal.event(sig_id, "sl_adapted_for_displaced_entry",
                                  original_sl=original_sl,
                                  new_sl=round(new_sl, 2),
                                  sl_dist_usd=round(sl_dist, 2),
                                  entry=round(entry, 2),
                                  range_low=lo, range_high=hi,
                                  direction=signal.direction)
                else:
                    print(f"[Layered] rescue skipped (favorable price). Provider SL "
                          f"{signal.sl} is already valid for entry "
                          f"{entry:.2f} → keeping it.")
                signal.entry_mode = "market_only"  # no DCA — original only
                return False

            effective_lot = signal.effective_lot
            magic = signal.magic
            comment = f"c{signal.channel[-1]}_{signal.message_id}_rescue"
            rescue_ticket = await _run(
                executor.open_market, signal.direction, effective_lot,
                signal.sl, None, comment, magic,
            )
            if rescue_ticket:
                signal.dca_tickets.append(rescue_ticket)
                # Override: rescue ticket → last available TP (when the real
                # TPs arrive, _apply_sl_tp respects this override).
                # Use a large index; _apply_sl_tp will clamp it to len-1.
                signal.tp_overrides[rescue_ticket] = 99
                signal.entry_mode = "market_only"  # DO NOT open additional DCAs
                print(f"[Layered] case C → rescue_market #{rescue_ticket} at "
                      f"{current_price:.2f} (TP override=last, lot={effective_lot})")
                journal.event(sig_id, "rescue_market_opened",
                              ticket=rescue_ticket, price=current_price,
                              original_entry=entry, original_ticket=signal.market_ticket,
                              tp_override="last")
                return False  # normal flow applies SL/TP to both tickets
            else:
                print(f"[Layered] rescue_market: open_market failed → fallback close")
                journal.event(sig_id, "rescue_market_failed",
                              reason="open_market returned None")
                action = "close"

    if action == "close":
        print(f"[Layered] case C → close market {signal.market_ticket}")
        pending_actions.enqueue_close_position(
            signal, signal.market_ticket,
            label=f"layered C close: entry {entry:.2f} outside [{lo}-{hi}]"
        )
        for t in signal.pending_tickets:
            pending_actions.enqueue_cancel_pending(
                signal, t, label=f"layered C close pend #{t}"
            )
        signal.status = "closed"
        signal.dca_placed = True  # prevents _place_dca from starting the monitor
        return True

    elif action == "hold_with_limits":
        print(f"[Layered] case C → hold + limits ({signal.entry_mode})")
        return False  # normal flow applies SL/TP and opens limits

    elif action == "hold_no_limits":
        print(f"[Layered] case C → hold without limits")
        signal.entry_mode = "market_only"  # blocks DCA in _place_dca
        return False  # provider's SL/TP are applied normally

    elif action == "hold_sl_to_extreme":
        # Range extreme closest to price (adverse BUY → range_low,
        # adverse SELL → range_high). Overrides the provider's SL.
        extreme_sl = lo if signal.direction == "BUY" else hi
        print(f"[Layered] case C → hold with SL→extreme {extreme_sl} (overrides "
              f"provider {signal.sl})")
        signal.sl = extreme_sl
        signal.entry_mode = "market_only"  # no DCA
        return False

    else:
        print(f"[Layered] unknown adverse_action '{action}' → close case (fallback)")
        pending_actions.enqueue_close_position(
            signal, signal.market_ticket,
            label=f"layered C unknown action {action}: entry {entry:.2f}"
        )
        signal.status = "closed"
        signal.dca_placed = True
        return True


async def _update_signal_from_parsed(signal: Signal, parsed: dict,
                                     tg_ts: str | None = None):
    sltp_changed = False
    sig_id = _sig_id(signal)

    if "range" in parsed and signal.range_low is None:
        lo, hi = parsed["range"]

        # ── RANGE vs ENTRY VALIDATION (anti-typo from the channel) ───────────
        # Real case canal2_12338 (2026-05-13 session): the channel sent a range
        # of 4780-4785 for SELL @ 4680.41 (a +$100 typo). Without this guard,
        # the predictor generates TPs/SL on the wrong side and MT5 rejects them
        # 357 times until the cap.
        entry_for_range = signal.market_fill_price
        range_validation = None
        if entry_for_range is not None:
            range_validation = validate_range_vs_entry(
                signal.direction, entry_for_range, lo, hi)

        if range_validation is not None and not range_validation["ok"]:
            # Absurd range: DO NOT apply it, mark pending, but DO set a
            # provisional SL from the entry so the position isn't left uncovered.
            print(f"[Validator] ⚠ {sig_id}: RANGE rechazado — {range_validation['reason']}")
            journal.event(sig_id, "range_rejected_inconsistent",
                          received_range_low=lo, received_range_high=hi,
                          entry=entry_for_range,
                          direction=signal.direction,
                          min_dist_usd=range_validation["min_dist_usd"],
                          reason=range_validation["reason"])

            # Protective SL from entry (trade isn't left uncovered)
            sl_was_none = signal.sl is None
            if sl_was_none:
                provisional_sl = predict_sl_from_entry(
                    signal.direction, entry_for_range)
                signal.sl = provisional_sl
                signal.levels_predicted = True
                journal.event(sig_id, "protective_sl_from_entry",
                              sl=provisional_sl,
                              entry=entry_for_range,
                              reason="range_rejected_inconsistent")
                print(f"[Validator] protective SL from entry: {provisional_sl} "
                      f"(entry={entry_for_range}, direction={signal.direction})")
                sltp_changed = True

            # Mark pending_correction (same mechanism as SL/TPs)
            signal.pending_correction = {
                "since_utc": datetime.utcnow().isoformat(timespec="seconds"),
                "field": "range",
                "received_range": [lo, hi],
                "kept_sl": signal.sl,
                "kept_tps": list(signal.tps) if signal.tps else None,
                "reason": range_validation["reason"],
                "notified_urgent": False,
            }

            # Send an INFO notification to the user
            try:
                asyncio.create_task(notify(
                    f"⚠ {sig_id}: inconsistent channel range REJECTED\n"
                    f"\n"
                    f"Direction: {signal.direction}  Entry: {entry_for_range}\n"
                    f"Range received: [{lo}-{hi}] ({range_validation['min_dist_usd']:.0f}$ from entry)\n"
                    f"\n"
                    f"Bot is NOT using this range for prediction.\n"
                    f"Protective SL applied: {signal.sl} (from entry).\n"
                    f"Waiting for a channel correction or consistent TPs/SL.\n"
                    f"If it doesn't arrive within 60s you'll receive an URGENT alert."
                ))
            except Exception:
                pass
            # Do NOT continue with range_arrived, layered_decision or predictor.
            # Exit the "range" block but keep processing any tps/sl from the parsed
            # data in this same edit (the validator handles that).
        else:
            signal.range_low, signal.range_high = lo, hi

            # ── JOURNAL: range_arrived ──
            range_arrived_utc = datetime.utcnow()
            range_delay_sec = (range_arrived_utc - signal.timestamp).total_seconds()
            journal.event(sig_id, "range_arrived",
                          range_low=lo, range_high=hi,
                          delay_sec=round(range_delay_sec, 1),
                          tg_ts=tg_ts)
            journal.update_trade(sig_id,
                                 range_arrived_utc=range_arrived_utc.isoformat(timespec="milliseconds"),
                                 range_delay_sec=round(range_delay_sec, 1),
                                 range_low=lo, range_high=hi)

            # ── Layered stage 2: decision when the range arrives ──
            closed = await _handle_range_arrival_safety(signal, lo, hi)
            if closed:
                await _finalize_signal(signal, closed_by="LAYERED_C_CLOSE",
                                       notes="adverse_action=close in case C")
                return

            # No channel SL/TPs yet → apply a provisional prediction
            if signal.sl is None and not signal.tps:
                pred = predict_levels(signal.direction, lo, hi)
                signal.tps = pred["tps"]
                signal.sl = pred["sl"]
                signal.levels_predicted = True
                print(f"[Predictor] {signal.direction} provisional → "
                      f"TPs={pred['tps']} SL={pred['sl']}")
                journal.event(sig_id, "predictor_levels",
                              tps=pred["tps"], sl=pred["sl"])
                sltp_changed = True

    # ── DIRECTIONAL COHERENCE VALIDATION before accepting TPs/SL ────────────
    # If the channel sends values inconsistent with the direction (trader typo:
    # SL on the wrong side, TPs on the wrong side), we DO NOT apply them.
    # We keep the previous values (predictor or last valid edit) and mark
    # signal.pending_correction so the watchdog sends an URGENT alert if the
    # channel doesn't correct it within 60s.
    #
    # Real cases (2026-05-13 session):
    #   canal2_12334: channel sent "SL 4796" for BUY @ 4704.84 (typo: 4696)
    #   canal2_12338: channel sent range 4780-4785 for SELL @ 4680.41 (typo: 4680)
    entry_for_validation = signal.market_fill_price
    new_tps_candidate = parsed.get("tps") if "tps" in parsed else None
    new_sl_candidate = parsed.get("sl") if "sl" in parsed else None

    # ── TP TYPO CORRECTION before validating ──────────────────────────────
    # If the channel sends a TP with an obvious typo (absurd magnitude, e.g.
    # "46700" instead of "4700"), we try to CORRECT it logically by interpolating
    # from the valid neighbors — instead of rejecting it and losing the
    # information. Real case canal2_12382 (2026-05-14).
    if new_tps_candidate and entry_for_validation is not None:
        corrected_tps, corrections = correct_tp_typos(
            signal.direction, entry_for_validation, new_tps_candidate)
        if corrections:
            for c in corrections:
                print(f"[TypoFix] {sig_id}: TP{c['index']+1} typo "
                      f"{c['original']} → corrected to {c['corrected']} "
                      f"(interpolated {c['target_interpolado']})")
            journal.event(sig_id, "tp_typo_corrected",
                          corrections=corrections,
                          original_tps=list(new_tps_candidate),
                          corrected_tps=corrected_tps,
                          entry=entry_for_validation)
            new_tps_candidate = corrected_tps
            # Reflect the correction in parsed so it is applied below
            parsed["tps"] = corrected_tps

    validation = None
    if entry_for_validation is not None and (new_tps_candidate or new_sl_candidate is not None):
        validation = levels_consistent_with_direction(
            signal.direction, entry_for_validation,
            tps=new_tps_candidate, sl=new_sl_candidate,
        )

    # Detect whether there IS a problem and WHICH field it affects
    tps_rejected = (validation is not None and new_tps_candidate
                    and not validation["tps_ok"])
    sl_rejected = (validation is not None and new_sl_candidate is not None
                   and not validation["sl_ok"])

    if tps_rejected or sl_rejected:
        # Mark pending correction and emit a journal event
        field_label = "both" if (tps_rejected and sl_rejected) else \
                     ("tps" if tps_rejected else "sl")
        problem_str = validation.get("any_problem", "incoherent")
        signal.pending_correction = {
            "since_utc": datetime.utcnow().isoformat(timespec="seconds"),
            "field": field_label,
            "received_tps": new_tps_candidate if tps_rejected else None,
            "received_sl": new_sl_candidate if sl_rejected else None,
            "kept_tps": list(signal.tps) if signal.tps else None,
            "kept_sl": signal.sl,
            "reason": problem_str,
            "notified_urgent": False,
        }
        journal.event(sig_id, "levels_rejected_inconsistent",
                      field=field_label,
                      received_tps=new_tps_candidate if tps_rejected else None,
                      received_sl=new_sl_candidate if sl_rejected else None,
                      kept_tps=list(signal.tps) if signal.tps else None,
                      kept_sl=signal.sl,
                      tps_problems=validation["tps_problems"],
                      sl_problem=validation["sl_problem"],
                      entry=entry_for_validation,
                      direction=signal.direction)
        print(f"[Validator] ⚠ {sig_id}: inconsistent values REJECTED — "
              f"field={field_label} | {problem_str}")
        # Notify the user with INFO (not urgent — the watchdog escalates after 60s)
        try:
            asyncio.create_task(notify(
                f"⚠ {sig_id}: the channel sent inconsistent values\n"
                f"\n"
                f"Direction: {signal.direction}  Entry: {entry_for_validation}\n"
                f"Problem: {problem_str}\n"
                f"\n"
                f"Bot is NOT applying the invalid values. Waiting for a correction\n"
                f"from the channel. If none arrives within 60s you'll receive an URGENT alert."
            ))
        except Exception:
            pass
    else:
        # If consistent values arrive NOW and there was a pending_correction before,
        # clear the pending state and log the correction.
        if signal.pending_correction:
            journal.event(sig_id, "levels_corrected",
                          previous_field=signal.pending_correction.get("field"),
                          new_tps=new_tps_candidate, new_sl=new_sl_candidate,
                          elapsed_s=round(
                              (datetime.utcnow() - datetime.fromisoformat(
                                  signal.pending_correction["since_utc"])
                              ).total_seconds(), 1))
            print(f"[Validator] ✓ {sig_id}: correction received, applying consistent values")
            signal.pending_correction = {}

    # Real parser values always win. If we were in "predicted" mode, we note it
    # in the logs so we know the real values came in.
    # GUARD: only apply if they weren't rejected by the validator.
    if "tps" in parsed and parsed["tps"] != signal.tps and not tps_rejected:
        # Validate predictor accuracy: if we had predicted TPs and real ones now
        # arrive, compare them and log the accuracy. This lets us analyze whether
        # the predictor is well calibrated or needs readjustment.
        if signal.levels_predicted and signal.tps:
            real_tps = parsed["tps"]
            predicted = list(signal.tps)
            n_compare = min(len(predicted), len(real_tps))
            diffs = [round(real_tps[i] - predicted[i], 2) for i in range(n_compare)]
            max_diff = max((abs(d) for d in diffs), default=0)
            journal.event(sig_id, "prediction_validated",
                          predicted_tps=predicted,
                          real_tps=real_tps,
                          diffs_per_tp=diffs,
                          max_diff_usd=max_diff,
                          accurate_within_2usd=(max_diff <= 2.0))
            print(f"[Predictor] real TPs: {parsed['tps']} (replacing provisional) "
                  f"max_diff=${max_diff:.2f}")
        # Only log as "tps_arrived" the first time (when there were none)
        first_tps = not signal.tps

        # ── Anti-shrink FUSION (fix 2026-05-16, point 3 layer A) ───────────
        # The channel sends TPs in WAVES: first TP1 alone, then all 4-5.
        # If the channel sends [4529] and we already had 4 TPs (predictor or an
        # earlier edit), replacing outright SHRINKS the list to 1 — and tp_chase
        # thinks "price passed all TPs".
        # Real case canal2_12513 (2026-05-15): it closed 2 markets prematurely.
        #
        # FUSION: channel TPs replace the first N (they are the real ones), but we
        # keep the extra TPs we already had as estimates until the channel sends
        # the complete list.
        new_tps = parsed["tps"]
        if signal.tps and len(new_tps) < len(signal.tps):
            fused = list(new_tps) + list(signal.tps[len(new_tps):])
            print(f"[TPs] {sig_id}: channel sent {len(new_tps)} TPs, merging "
                  f"with the {len(signal.tps)} previous ones → {fused} "
                  f"(channel sends in waves, we don't shrink the list)")
            journal.event(sig_id, "tps_fused_partial",
                          channel_tps=list(new_tps),
                          previous_tps=list(signal.tps),
                          fused_tps=fused)
            signal.tps = fused
        else:
            signal.tps = list(new_tps)
        sltp_changed = True
        if first_tps:
            tps_arrived_utc = datetime.utcnow()
            journal.event(sig_id, "tps_arrived", tps=signal.tps, tg_ts=tg_ts)
            journal.update_trade(sig_id,
                                 tps_arrived_utc=tps_arrived_utc.isoformat(timespec="milliseconds"),
                                 tps_initial=list(signal.tps))
        else:
            journal.event(sig_id, "tps_updated", tps=signal.tps)

    if "sl" in parsed and parsed["sl"] != signal.sl and not sl_rejected:
        if signal.levels_predicted:
            print(f"[Predictor] real SL: {parsed['sl']} (replacing provisional)")
        first_sl = signal.sl is None
        signal.sl = parsed["sl"]
        sltp_changed = True
        if first_sl:
            journal.event(sig_id, "sl_arrived", sl=signal.sl)
            journal.update_trade(sig_id, sl_initial=signal.sl)
        else:
            journal.event(sig_id, "sl_updated", sl=signal.sl)

    # Once the real SL arrives, exit predicted mode
    if signal.levels_predicted and "sl" in parsed:
        signal.levels_predicted = False

    # ── Safety fallback: SL without TPs → avoid TP=0 in MT5 ─────────────────
    # If after processing the update we have an SL but no TPs, try to predict.
    # Priority: (1) range available → statistical predict_levels for the channel.
    #           (2) fill price available → TPs by R:R ratio (0.5R/1R/1.5R/2R).
    # If neither is available, leave TP=0 and warn (the SL limits the loss).
    if signal.sl is not None and not signal.tps:
        if signal.range_low is not None:
            pred = predict_levels(signal.direction, signal.range_low, signal.range_high)
            signal.tps = pred["tps"]
            signal.levels_predicted = True
            sltp_changed = True
            print(f"[Predictor] ⚠️ TPs missing → fallback from range: {signal.tps}")
            journal.event(sig_id, "predictor_tp_fallback",
                          source="range", tps=signal.tps)
        elif signal.market_fill_price is not None:
            dist = abs(signal.market_fill_price - signal.sl)
            if dist > 0:
                mult = 1.0 if signal.direction == "BUY" else -1.0
                signal.tps = [
                    round(signal.market_fill_price + mult * dist * r, 2)
                    for r in (0.5, 1.0, 1.5, 2.0)
                ]
                signal.levels_predicted = True
                sltp_changed = True
                print(f"[Predictor] ⚠️ TPs missing → R:R fallback from fill "
                      f"{signal.market_fill_price}: {signal.tps}")
                journal.event(sig_id, "predictor_tp_fallback",
                              source="rr_ratio", tps=signal.tps,
                              fill_price=signal.market_fill_price)
        else:
            print(f"[Predictor] ⚠️ TPs missing and no range or fill — TP=0 in MT5. "
                  f"SL={signal.sl} limits the loss.")

    if sltp_changed:
        await _apply_sl_tp(signal)

    # Start the DCA monitor as soon as we have the range
    if not signal.dca_placed and signal.range_low is not None:
        await _place_dca(signal)


# ─── Management actions ───────────────────────────────────────────────────────

# Detects "SL hit" variants in channel messages. Defense in depth:
# if MT5 closes first due to its SL, dca_monitor.run() detects it via n_open=0
# and finalizes. If the channel message arrives before MT5 reports the close
# (or if MT5 never applied the SL because of a freeze level), this regex triggers
# _finalize_signal here. Covers the real phrasings seen in the JSONL:
#   "SL hit", "SL already hit", "SL was hit", "SL just hit", "SL has been hit"
#   "stop loss hit", "stop loss reached", "stop loss triggered"
#   "❌" red emoji (DT Investing phrasing)
_SL_HIT_RE = __import__("re").compile(
    r"\bsl\s+(?:was\s+|already\s+|just\s+|has\s+been\s+)?hit\b"
    r"|\bsl\s+(?:reached|triggered)\b"
    r"|❌"
    r"|\bstop\s+loss\s+(?:was\s+|already\s+|just\s+|has\s+been\s+)?hit\b"
    r"|\bstop\s+loss\s+(?:reached|triggered)\b",
    __import__("re").IGNORECASE,
)


async def _close_first_be_rescue(signal: Signal, pos_info: list,
                                 cur_price: float, entry_avg: float):
    """Strategy C — BE RESCUE branch of CLOSE_FIRST (canal2 with no profit).

    Instead of closing at market at a loss, set TP=BE on ALL open positions
    and arm a time-stop. If price bounces back to the entry (case canal2_12691,
    it bounced in 7s) the positions close cleanly at BE. If it doesn't bounce,
    the time-stop closes them at market after N seconds.

    pos_info: list of {ticket, pnl, entry, tp, recorrido} dicts for the open
              positions (built in the CLOSE_FIRST branch).
    cur_price: relevant current price (bid for BUY, ask for SELL).
    entry_avg: average entry of the open positions.
    """
    sig_id = _sig_id(signal)

    # Idempotence: if the channel sends CLOSE_FIRST twice, the BE branch is
    # already armed — don't arm another time-stop (avoids duplicate tasks).
    if signal.close_first_be_armed:
        print(f"[CLOSE_FIRST BE] {sig_id} already has a BE rescue armed — ignored")
        journal.event(sig_id, "close_first_be_rearm_skipped")
        return

    # Broker stops_level so the TP isn't rejected with INVALID_STOPS
    try:
        import mt5_errors
        stops_level_pts = await _run(mt5_errors.get_stops_level_pts)
    except Exception:
        stops_level_pts = 0.0

    tp_be = _safe_tp_be(signal.direction, entry_avg, cur_price,
                        stops_level_pts or 0.0)

    tickets = [p["ticket"] for p in pos_info]
    for t in tickets:
        pending_actions.enqueue_modify_tp(
            signal, t, tp_be,
            label=f"CLOSE_FIRST BE rescue #{t} tp={tp_be:.2f}")

    # Arm the time-stop. The task sleeps for the timeout and then closes at market
    # whatever is still open. close_first_be_armed coordinates with CLOSE_ALL:
    # if the channel asks to close everything first, _finalize_signal disarms it
    # and the timeout does nothing.
    timeout_s = config.STRATEGY_C2_CLOSE_FIRST_BE_TIMEOUT_S
    signal.close_first_be_armed = True
    signal.close_first_be_deadline = datetime.utcnow() + timedelta(seconds=timeout_s)
    asyncio.ensure_future(_close_first_be_timeout(signal, timeout_s))

    journal.event(sig_id, "close_first_be_armed",
                  n_positions=len(tickets), tickets=tickets,
                  tp_be=round(tp_be, 2), entry_avg=round(entry_avg, 2),
                  current_price=round(cur_price, 2),
                  price_vs_entry=round(
                      (cur_price - entry_avg) if signal.direction == "BUY"
                      else (entry_avg - cur_price), 2),
                  timeout_s=timeout_s, stops_level_pts=stops_level_pts)
    # Info anomaly — to audit how often the rescue branch is triggered.
    journal.anomaly(sig_id, "channel_msg", "info",
                    f"CLOSE_FIRST with no profit — BE rescue branch: TP=BE "
                    f"({tp_be:.2f}) on {len(tickets)} positions, time-stop "
                    f"{timeout_s}s",
                    n_positions=len(tickets), tp_be=round(tp_be, 2),
                    timeout_s=timeout_s)

    try:
        asyncio.create_task(notify(
            f"🛟 Channel 2 {sig_id}: CLOSE_FIRST with no profit\n"
            f"\n"
            f"The channel asked to close the first entries but the position is NOT "
            f"in profit (price {cur_price:.2f} vs entry "
            f"{entry_avg:.2f}).\n"
            f"\n"
            f"Instead of closing at a loss, TP=BE ({tp_be:.2f}) has been set "
            f"on the {len(tickets)} positions. If price bounces back to the entry "
            f"they close cleanly; otherwise they close at market in {timeout_s}s."
        ))
    except Exception:
        pass


async def _close_first_be_timeout(signal: Signal, timeout_s: int):
    """Time-stop for the BE RESCUE branch. After `timeout_s` seconds, closes at
    market any positions still open (price didn't bounce back to BE).

    Defensive: never raises an exception to the caller (it's fire-and-forget).
    Cancels itself if signal.close_first_be_armed was disarmed (the channel
    sent CLOSE_ALL, or all positions closed via TP-BE).
    """
    sig_id = _sig_id(signal)
    try:
        await asyncio.sleep(timeout_s)

        # Disarmed while we were sleeping → nothing to do (CLOSE_ALL, finalize)
        if not signal.close_first_be_armed:
            return
        if signal.status != "open":
            signal.close_first_be_armed = False
            return

        # What is still open?
        all_tickets = list(signal.all_filled_tickets)
        open_positions = await _run(executor.position_pnls, all_tickets)
        still_open = [t for t, _ in open_positions] if open_positions else []

        if not still_open:
            # Price bounced: all closed via TP-BE. Success.
            journal.event(sig_id, "close_first_be_timeout_resolved",
                          outcome="all_closed_by_be_before_timeout",
                          timeout_s=timeout_s)
            signal.close_first_be_armed = False
            signal.close_first_be_deadline = None
            return

        # Positions remain open → close at market (price didn't bounce)
        for t in still_open:
            pending_actions.enqueue_close_position(
                signal, t,
                label=f"CLOSE_FIRST BE-timeout #{t} ({timeout_s}s)")
        signal.close_first_tickets.extend(still_open)
        journal.event(sig_id, "close_first_be_timeout_executed",
                      n_closed_at_market=len(still_open),
                      closed_tickets=still_open, timeout_s=timeout_s)
        journal.anomaly(sig_id, "channel_msg", "info",
                        f"CLOSE_FIRST BE rescue: time-stop {timeout_s}s "
                        f"expired without a bounce — {len(still_open)} positions "
                        f"closed at market",
                        n_closed=len(still_open), timeout_s=timeout_s)
        signal.close_first_be_armed = False
        signal.close_first_be_deadline = None
    except Exception as e:
        print(f"[CLOSE_FIRST BE-timeout] error: {type(e).__name__}: {e}")
        try:
            journal.anomaly(sig_id, "channel_msg", "warning",
                            f"_close_first_be_timeout crashed: "
                            f"{type(e).__name__}: {str(e)[:200]}",
                            exc_type=type(e).__name__)
        except Exception:
            pass


async def _execute_actions(signal: Signal, classifications, raw_text: str = "",
                           tg_ts: str | None = None):
    """Orchestrates execution of ALL actions detected in a message.

    classify() can now return several actions per message (e.g.
    "TP1 hit. Move SL to BE" → [INFORMATIONAL, MOVE_SL_TO_BE]). We iterate in
    the returned order. If an action closes the signal (CLOSE_ALL), the rest are
    discarded defensively to avoid touching tickets we already sent to close.

    Also accepts a single dict for compatibility with older code.
    """
    if isinstance(classifications, dict):
        classifications = [classifications]
    if not classifications:
        return

    sig_id = _sig_id(signal)
    sl_hit_detected = False

    # Capture SL hit for post-SL momentum (point 4): only once even if there are
    # several actions in the same message.
    if raw_text and _SL_HIT_RE.search(raw_text):
        duration_s = (datetime.utcnow() - signal.timestamp).total_seconds()
        strategies.record_sl_hit(signal.channel, duration_s)
        signal.status = "closed"
        sl_hit_detected = True
        journal.event(sig_id, "sl_hit_detected",
                      raw_text=raw_text[:200], duration_s=round(duration_s, 1))

    for cl in classifications:
        # If an earlier action closed the signal, skip the remaining ones
        # (except INFORMATIONAL, which only logs).
        will_apply = (signal.status == "open"
                      or cl.get("action") == "INFORMATIONAL")

        action_name = cl.get("action", "")
        confidence = cl.get("confidence") or 0.0

        # ── GEMINI FAILED GATE (fix C1) ──────────────────────────────────
        # If Gemini failed all 3 retries and returned the INFORMATIONAL fallback
        # with _gemini_failed=True, the message was left UNCLASSIFIED. Before it
        # was silently ignored (INFORMATIONAL = no-op); now we notify the user
        # with the [REVIEW] prefix so they can decide manually. This accounts for
        # the 18% of 503 errors observed during the 2026-05-07 measurement.
        if cl.get("_gemini_failed"):
            print(f"[REVIEW] Gemini failed all retries for {_sig_id(signal)} "
                  f"— notifying the user, message left unclassified.")
            try:
                await notify(
                    f"[REVIEW] Gemini could not classify — {_sig_id(signal)}\n"
                    f"\n"
                    f"Trader message:\n"
                    f"\"{(raw_text or '')[:300]}\"\n"
                    f"\n"
                    f"The bot tried to classify 3 times and Gemini failed "
                    f"(likely 503/timeout). Decide manually and execute in MT5."
                )
            except Exception as e:
                print(f"[Notify gemini_failed] error: {e}")
            journal.append_mgmt(sig_id, classified="GEMINI_FAILED", applied=False)
            journal.event(sig_id, "mgmt_msg",
                          action="GEMINI_FAILED", price=None,
                          confidence=0.0,
                          gemini_failed=True,
                          will_apply=False,
                          gemini_failed_notified=True,
                          raw_snippet=raw_text[:120],
                          tg_ts=tg_ts)
            # Structured anomaly layer — lets us query "how many messages
            # Gemini has lost today" without grepping logs (silent T1 batch A).
            journal.anomaly(sig_id, "channel_msg", "warning",
                            "Gemini classifier failed all 3 retries — channel "
                            "message left unclassified, requires manual "
                            "review",
                            raw_snippet=raw_text[:120])
            continue

        # ── LOW CONFIDENCE GATE (fix C1) ─────────────────────────────────
        # If Gemini returns a non-INFO action with very low confidence (<0.5),
        # even Gemini isn't sure. Notify and DO NOT execute. More urgent than the
        # ambiguous gate (0.5-0.8) that remains active below.
        # Not applied to regex matches (they always have _reason or conf >= 0.85).
        is_low_confidence = (
            will_apply
            and action_name not in ("INFORMATIONAL",)
            and confidence < 0.5
            and not cl.get("_reason")  # regex match → conf alta, skip
        )
        if is_low_confidence:
            print(f"[REVIEW] {action_name} CONF={confidence:.2f} LOW — "
                  f"notifying the user, NOT executing automatically.")
            try:
                await notify(
                    f"[REVIEW] Low confidence ({confidence:.2f}) — "
                    f"{_sig_id(signal)}\n"
                    f"\n"
                    f"Gemini proposes: {action_name}"
                    + (f" @ {cl.get('price')}" if cl.get('price') else "") + "\n"
                    f"Reason: {cl.get('reasoning') or '(no reason)'}\n"
                    f"\n"
                    f"Trader message:\n"
                    f"\"{(raw_text or '')[:200]}\"\n"
                    f"\n"
                    f"The bot did NOT execute. Decide and apply manually in MT5 "
                    f"if you deem it correct."
                )
            except Exception as e:
                print(f"[Notify low_conf] error: {e}")
            journal.append_mgmt(sig_id, classified=f"{action_name}_LOWCONF",
                                applied=False)
            journal.event(sig_id, "mgmt_msg",
                          action=action_name, price=cl.get("price"),
                          confidence=confidence,
                          will_apply=False,
                          low_confidence_notified=True,
                          raw_snippet=raw_text[:120],
                          tg_ts=tg_ts)
            continue

        # ── AMBIGUOUS DECISION GATE ─────────────────────────────────────
        # If Gemini returns a non-INFO action with ambiguous confidence
        # (0.5-0.8), we DO NOT apply it automatically — we ask the user to
        # decide via a contextual notification with a full summary.
        is_ambiguous = (
            will_apply
            and action_name not in ("INFORMATIONAL",)
            and 0.5 <= confidence < 0.8
            and not cl.get("_reason")  # regex match (always high confidence) → not applied
        )
        if is_ambiguous:
            print(f"[Action] {action_name} CONF={confidence:.2f} AMBIGUOUS — "
                  f"notifying the user, NOT executing automatically.")
            try:
                await notify_ambiguous_decision(signal, cl, raw_text)
            except Exception as e:
                print(f"[Notify Ambig] error: {e}")
            # Mark in the journal as pending a human decision
            journal.append_mgmt(sig_id, classified=f"{action_name}_AMBIG", applied=False)
            journal.event(sig_id, "mgmt_msg",
                          action=action_name, price=cl.get("price"),
                          confidence=confidence,
                          will_apply=False,
                          ambiguous_notified=True,
                          raw_snippet=raw_text[:120],
                          tg_ts=tg_ts)
            continue  # do not execute this action

        journal.append_mgmt(sig_id, classified=cl.get("action", "UNKNOWN"), applied=will_apply)
        # Action details to the journal
        journal.event(sig_id, "mgmt_msg",
                      action=cl.get("action"), price=cl.get("price"),
                      confidence=cl.get("confidence"),
                      gemini_failed=bool(cl.get("_gemini_failed")),
                      will_apply=will_apply,
                      raw_snippet=raw_text[:120],
                      tg_ts=tg_ts)
        if not will_apply:
            print(f"[Action] {cl.get('action')} ignored — signal {signal.message_id} already closed")
            continue
        await _execute_one_action(signal, cl, raw_text=raw_text)

    if sl_hit_detected:
        await _finalize_signal(signal, closed_by="SL",
                               notes="SL hit detected in channel message")


async def _execute_one_action(signal: Signal, classification: dict, raw_text: str = ""):
    """Executes a single action on the signal."""
    action = classification.get("action", "INFORMATIONAL")
    price  = classification.get("price")
    conf   = classification.get("confidence", 0)

    if action == "INFORMATIONAL":
        # If Gemini failed and returned INFORMATIONAL as a fallback, log a warning
        # so journal/forensics capture the lost information.
        if classification.get("_gemini_failed"):
            print(f"[Action] ⚠ Gemini failed — message unclassified, assumed "
                  f"INFORMATIONAL: {raw_text[:80]!r}")
        return

    print(f"[Action] {action} (confidence={conf:.2f}) on signal {signal.message_id}")

    # ── DECISION CONTEXT SNAPSHOT ──────────────────────────────────────
    # BEFORE executing any management action, capture the trade's full state.
    # This lets us analyze afterwards: what situation the trade was in when each
    # action was applied, and whether it was a good moment or not. Critical for
    # distinguishing SKILL vs LUCK in the analysis.
    try:
        ctx = signal.build_context()
        journal.event(_sig_id(signal), "decision_context",
                      action=action,
                      price=price,
                      confidence=conf,
                      gemini_reasoning=classification.get("reasoning"),
                      regex_reason=classification.get("_reason"),
                      ctx_n_open=ctx.n_open,
                      ctx_n_initial=ctx.n_initial,
                      ctx_floating_pl=ctx.floating_pnl_total,
                      ctx_current_price=ctx.current_price,
                      ctx_elapsed_min=ctx.elapsed_min,
                      ctx_be_armed=ctx.be_armed,
                      ctx_summary=ctx.summary_oneline())
    except Exception as e:
        print(f"[Action] decision_context error: {e}")

    if action == "CLOSE_ALL":
        # The close is queued with retries — if it fails transiently, retry;
        # if there is no position (already closed by SL/TP), consider it done.
        for t in signal.all_filled_tickets:
            pending_actions.enqueue_close_position(signal, t, label=f"CLOSE_ALL #{t}")
        for t in signal.pending_tickets:
            pending_actions.enqueue_cancel_pending(signal, t, label=f"CANCEL_PENDING #{t}")
        signal.status = "closed"
        logger.log_action(signal, action)
        await _finalize_signal(signal, closed_by="CLOSE_ALL",
                               notes=f"reason={classification.get('_reason', 'classifier')}")

    elif action == "CLOSE_FIRST":
        # CONTEXTUAL by REMAINING MOVE (commit 2026-05-15).
        #
        # The trader asks to "close your first entries / make risk free": close
        # some positions to secure gains and let the rest run. The key rule
        # (agreed with the user): "look at the trades with the LARGEST remaining
        # move and leave those open".
        #
        # A position's REMAINING MOVE = distance from current price to its target
        # TP. Position with a distant TP = lots of potential → KEEP.
        # Position with a nearly reached TP = little potential → CLOSE (secure).
        #
        # ZONES: positions with the same entry (±$0.3) AND same TP are "identical"
        # — they are all closed together or all kept together, never half a zone
        # (real user complaint: "why close 1 of 2 at the same price").
        #
        # Replaces the previous logic (closing market positions blindly), which
        # cut the upside — cases canal2_12347 / 12390 (2026-05-13/14 sessions).
        all_tickets = list(signal.all_filled_tickets)
        open_positions = await _run(executor.position_pnls, all_tickets)
        if not open_positions:
            print(f"[Action] CLOSE_FIRST: no open positions — nothing to close")
            return
        open_set = {t for t, _ in open_positions}

        # Current price used to calculate the remaining move
        tick_ctx = await _run(executor.current_tick_safe)
        cur_price = None
        if tick_ctx:
            cur_price = (tick_ctx.get("bid") if signal.direction == "BUY"
                         else tick_ctx.get("ask"))

        # Info per position: ticket, pnl, entry, target tp, remaining move
        pos_info = []
        for idx, t in enumerate(all_tickets):
            if t not in open_set:
                continue
            pnl = next((p for tk, p in open_positions if tk == t), 0.0)
            entry = await _run(executor.entry_price, t)
            if t in signal.tp_overrides and signal.tps:
                tp_idx = max(0, min(signal.tp_overrides[t], len(signal.tps) - 1))
                tp_obj = signal.tps[tp_idx]
            else:
                tp_obj = signal.tp_for_position(idx)
            if tp_obj is not None and cur_price is not None:
                recorrido = abs(tp_obj - cur_price)
            else:
                recorrido = 0.0
            pos_info.append({"ticket": t, "pnl": pnl, "entry": entry,
                             "tp": tp_obj, "recorrido": recorrido})

        # ── Strategy C: canal2 branch — BE rescue when there is NO profit ────
        # Analysis of May 19+20: when canal2 sends CLOSE_FIRST while the position
        # isn't in profit, closing at market realizes the loss (canal2_12691:
        # −$26.55). Instead we set TP=BE + a time-stop: if price bounces back to
        # the entry, the positions close cleanly.
        # Channel 1 does NOT apply (CLOSE_FIRST there closes a single market position).
        entries_known = [p["entry"] for p in pos_info if p["entry"] is not None]
        entry_avg = (sum(entries_known) / len(entries_known)
                     if entries_known else None)
        if (signal.channel == "canal2"
                and config.STRATEGY_C2_CLOSE_FIRST_BE_ENABLED
                and entry_avg is not None and cur_price is not None):
            price_vs_entry = (cur_price - entry_avg
                              if signal.direction == "BUY"
                              else entry_avg - cur_price)
            decision = _close_first_decision(
                price_vs_entry, config.STRATEGY_C2_CLOSE_FIRST_PROFIT_PTS)
            print(f"[Action] CLOSE_FIRST canal2: price vs entry "
                  f"{price_vs_entry:+.2f} pts → decision={decision}")
            if decision == "set_tp_be_all":
                await _close_first_be_rescue(signal, pos_info,
                                             cur_price, entry_avg)
                logger.log_action(signal, action)
                return
            # decision == "close_half" → real profit, fall through to the classic
            # logic below (close half at market, secure partial profits).

        # Sort by remaining move ASC (smallest move = close first)
        pos_info.sort(key=lambda p: p["recorrido"])

        # n_close = floor(n/2) — KEEP MORE (aligned with "let it run"),
        # minimum 1 (the trader asked to close something).
        n_total = len(pos_info)
        n_close = max(1, n_total // 2)

        # Adjustment for identical ZONES: if the boundary splits a block of
        # identical positions (same entry ±0.3 and same TP), include the whole
        # block in to_close (never close half a zone).
        def _identicas(a, b):
            same_tp = (a["tp"] is not None and b["tp"] is not None
                       and abs(a["tp"] - b["tp"]) < 0.05)
            same_entry = (a["entry"] is not None and b["entry"] is not None
                          and abs(a["entry"] - b["entry"]) <= 0.3)
            return same_tp and same_entry

        while (0 < n_close < n_total
               and _identicas(pos_info[n_close - 1], pos_info[n_close])):
            n_close += 1  # extend so we don't split the identical zone

        to_close = pos_info[:n_close]
        to_keep = pos_info[n_close:]

        print(f"[Action] CLOSE_FIRST by remaining move: {n_total} open → "
              f"closing {len(to_close)} with the smallest move "
              f"{[round(p['recorrido'],2) for p in to_close]} | "
              f"keeping {len(to_keep)} with the largest move "
              f"{[round(p['recorrido'],2) for p in to_keep]}")
        for p in to_close:
            pending_actions.enqueue_close_position(
                signal, p["ticket"],
                label=f"CLOSE_FIRST #{p['ticket']} move={p['recorrido']:.2f}"
            )
        signal.close_first_tickets.extend([p["ticket"] for p in to_close])
        journal.event(_sig_id(signal), "close_first_executed",
                      n_total_open=n_total,
                      n_closed=len(to_close),
                      closed_tickets=[p["ticket"] for p in to_close],
                      closed_recorridos=[round(p["recorrido"], 2) for p in to_close],
                      kept_tickets=[p["ticket"] for p in to_keep],
                      kept_recorridos=[round(p["recorrido"], 2) for p in to_keep],
                      current_price=cur_price,
                      mode="contextual_recorrido")
        logger.log_action(signal, action)

    elif action == "CLOSE_AT_TP" and price:
        # price comes as a TP number (1..5). In staggered mode, position i
        # closes at tps[i], so TP_n closes the ticket at position n-1.
        tp_idx = int(price) - 1
        tickets = signal.all_filled_tickets
        if 0 <= tp_idx < len(tickets):
            target = tickets[tp_idx]
            pending_actions.enqueue_close_position(
                signal, target, label=f"CLOSE_AT_TP{tp_idx+1} #{target}"
            )
            logger.log_action(signal, action, float(price))
        else:
            # No ticket is assigned to that TP (e.g. the channel closes TP4 but
            # only 2 tickets are open). Log it without touching anything — the
            # channel is probably reporting that it ALREADY closed that TP.
            print(f"[Action] CLOSE_AT_TP{int(price)} with no assigned ticket "
                  f"(tickets={len(tickets)}). Ignored.")

    elif action == "MOVE_SL_TO_BE":
        if signal.market_ticket:
            # BE per ticket: each position moves to ITS OWN entry, not to the
            # original market order's entry. This is correct when there are DCAs
            # with different entries (intra_dca).
            #
            # Anti-Invalid-stops guard (2026-05-13 session, canal2_12347):
            # same guard as dca_monitor._arm_be. If the position is on the adverse
            # side of BE (e.g. SELL with ask >= entry), MT5 rejects with 10016
            # and the queue retries up to the 30s cap. Real case after a
            # "Make your trade risk free" message when price was already worse
            # than entry: 382 Invalid-stops spam retries.
            try:
                import MetaTrader5 as _mt5
                tick = await _run(_mt5.symbol_info_tick, config.MT5_SYMBOL)
                si = await _run(_mt5.symbol_info, config.MT5_SYMBOL)
                min_dist = (si.trade_stops_level * si.point) if si else 0.30
            except Exception:
                tick = None
                min_dist = 0.30

            # ── Strategy C+D for impossible BE ─────────────────────────────
            # When the trader asks for MOVE_SL_TO_BE but the current price is
            # already on the adverse side of the entry (e.g. SELL @ 4677 with
            # ask=4680), MT5 rejects SL=entry. Instead of simply SKIPPING (keeping
            # the provider's distant SL), we apply:
            #
            #   C. TIGHT TRAILING SL from the current price:
            #      SELL: new_sl = ask + min_dist + buffer (e.g. ask+0.5)
            #      BUY:  new_sl = bid - min_dist - buffer
            #      Only if it IMPROVES (closer to price than the current SL);
            #      if the provider's SL is already closer, don't touch it.
            #
            #   D. URGENT NOTIFY: immediate alert so the user can decide manually
            #      whether the bot's tight trailing choice is acceptable (because
            #      a literal BE was impossible).
            #
            # This limits the loss (vs the provider's distant SL) without closing
            # the position (which would lose upside if price bounces), and keeps
            # the user informed about the non-standard situation.
            BUFFER_USD = 0.5
            moved_be = 0
            moved_trailing = 0
            skipped_no_improvement = 0
            trailing_details = []
            for t in signal.all_filled_tickets:
                entry = await _run(executor.entry_price, t)
                if entry is None:
                    continue

                # Validate BE against the current price
                be_valid = True
                if tick is not None:
                    if signal.direction == "SELL":
                        if entry <= tick.ask + min_dist:
                            be_valid = False
                    else:  # BUY
                        if entry >= tick.bid - min_dist:
                            be_valid = False

                if be_valid:
                    # Normal path: BE = entry
                    pending_actions.enqueue_modify_sl(
                        signal, t, entry, label=f"BE #{t} → {entry:.2f}"
                    )
                    moved_be += 1
                    continue

                # BE impossible → strategy C: tight trailing from the current price
                if tick is None:
                    # Without a tick we can't calculate trailing → defensive SKIP
                    skipped_no_improvement += 1
                    continue

                # Actual REAL SL for this ticket: if management already moved it,
                # sl_by_ticket has it; otherwise use the provider's SL. Before this
                # read signal.sl (provider), which becomes stale when an earlier
                # message moved the SL → it could apply a WORSE SL than the one
                # already on the order (2026-05-18 bug, consequence B).
                current_sl = signal.sl_by_ticket.get(t, signal.sl)
                if signal.direction == "SELL":
                    trailing_sl = round(tick.ask + min_dist + BUFFER_USD, 2)
                    # Only apply if it improves the current SL (closer = lower)
                    improves = current_sl is None or trailing_sl < current_sl
                else:  # BUY
                    trailing_sl = round(tick.bid - min_dist - BUFFER_USD, 2)
                    improves = current_sl is None or trailing_sl > current_sl

                if not improves:
                    print(f"[Action] BE→TRAILING SKIP ticket {t}: trailing "
                          f"{trailing_sl} does not improve current SL {current_sl}")
                    skipped_no_improvement += 1
                    continue

                pending_actions.enqueue_modify_sl(
                    signal, t, trailing_sl,
                    label=f"BE_TRAILING #{t} → {trailing_sl:.2f} (entry={entry:.2f} adverse)"
                )
                moved_trailing += 1
                trailing_details.append({
                    "ticket": t, "entry": entry, "trailing_sl": trailing_sl,
                    "current_ask": tick.ask, "current_bid": tick.bid,
                    "previous_sl": current_sl,
                })
                print(f"[Action] BE→TRAILING ticket {t}: BE impossible "
                      f"(entry={entry:.2f}, adverse ask/bid) → trailing SL "
                      f"{trailing_sl} (improves on previous {current_sl})")

            total_moved = moved_be + moved_trailing
            journal.event(_sig_id(signal), "be_armed_classifier",
                          n_moved_be=moved_be,
                          n_moved_trailing=moved_trailing,
                          n_skipped_no_improvement=skipped_no_improvement,
                          trailing_details=trailing_details,
                          source="MOVE_SL_TO_BE_action")

            # Migrated to anomaly() — severity=warning, does NOT trigger notify
            # (the bot ALREADY applied trailing as the best option; kills the
            # spam on the 19th, where 8 impossible BEs generated 8 URGENT pushes).
            # It will appear in the session report without interrupting at the time.
            if moved_trailing > 0:
                journal.anomaly(_sig_id(signal), "sl_be", "warning",
                                f"Impossible BE — trailing SL applied to "
                                f"{moved_trailing} positions",
                                direction=signal.direction,
                                n_moved_be=moved_be,
                                n_moved_trailing=moved_trailing,
                                n_skipped=skipped_no_improvement)

            if total_moved:
                signal.be_armed = True  # consistent with the monitor's be_armed
                logger.log_action(signal, action,
                                  await _run(executor.entry_price, signal.market_ticket))

    elif action == "MOVE_SL_TO_PRICE" and price:
        for t in signal.all_filled_tickets:
            pending_actions.enqueue_modify_sl(
                signal, t, price, label=f"SL→{price} #{t}"
            )
        for t in signal.pending_tickets:
            pending_actions.enqueue_modify_sl(
                signal, t, price, label=f"SL→{price} pending #{t}"
            )
        logger.log_action(signal, action, price)

    elif action == "PROTECT_AND_NOTIFY":
        # Notify the user with full trade context. DO NOT act automatically —
        # the bot only shows the situation; the user decides in MT5. This covers
        # the trader saying ambiguous things like "secure profits if you're satisfied".
        try:
            await notify_ambiguous_decision(signal, classification, raw_text)
        except Exception as e:
            print(f"[Action] PROTECT_AND_NOTIFY error: {e}")

    elif action == "SIGNAL_UPDATED":
        # Trader said "entries changed". Logic agreed with the user:
        #   • If profit > $0.5: close everything (secure the gains)
        #   • If flat (between -2 and +0.5): move SL to current price (don't touch TPs)
        #   • If loss < -$2: DO NOT TOUCH, notify the user
        # In any case, also notify so the user can decide whether to wait for the
        # new signal or ignore it.
        try:
            ctx = signal.build_context()
            pl = ctx.floating_pnl_total
            cur = ctx.current_price
            print(f"[Action] SIGNAL_UPDATED: P&L={pl:+.2f} cur={cur} → "
                  f"{'close' if pl > 0.5 else 'SL→price' if pl > -2 else 'do not touch'}")

            if pl > 0.5:
                # Close everything — secure the profit
                for t in signal.all_filled_tickets:
                    pending_actions.enqueue_close_position(
                        signal, t, label=f"SIGNAL_UPDATED close (profit) #{t}"
                    )
                signal.status = "closed"
                await _finalize_signal(signal, closed_by="SIGNAL_UPDATED",
                                       notes=f"profit secured P&L={pl:+.2f}")
            elif pl > -2 and cur is not None:
                # Move SL to current price (secure BE+, don't lose what little
                # we have). Keep the existing TPs.
                for t in signal.all_filled_tickets:
                    pending_actions.enqueue_modify_sl(
                        signal, t, cur,
                        label=f"SIGNAL_UPDATED SL→{cur:.2f} (BE+) #{t}"
                    )
            # If pl < -2: don't touch anything. Only notify below.

            # Always notify (the user decides what to do now)
            await notify_ambiguous_decision(signal, classification, raw_text)
            journal.event(_sig_id(signal), "signal_updated_handled",
                          floating_pnl=pl, current_price=cur,
                          action_taken=("close" if pl > 0.5
                                        else "sl_to_current" if pl > -2
                                        else "no_action"))
        except Exception as e:
            print(f"[Action] SIGNAL_UPDATED error: {e}")

    elif action == "HIGH_RISK_WARNING":
        # Only notify — don't touch the trade. The strategy already has
        # high-risk filters in strategies.py when the signal arrives.
        # This handler covers the rare case of high-risk announced AFTER
        # the fill (uncommon, but the trader does it sometimes).
        try:
            await notify(
                f"⚠️ HIGH RISK WARNING — {_sig_id(signal)}\n"
                f"Trader marks this trade as high risk:\n"
                f"\"{(raw_text or '')[:200]}\"\n"
                f"Consider reducing the lot manually if you want."
            )
        except Exception as e:
            print(f"[Action] HIGH_RISK_WARNING notify error: {e}")


# Backwards-compatible alias: old code calling _execute_action(sig, dict)
# still works because _execute_actions detects the dict and wraps it.
_execute_action = _execute_actions


# ─── Channel 2 processing (reusable) ──────────────────────────────────────────

async def _process_canal2_new(msg, label: str = "Channel2"):
    # Dedup: the active poller and the event handler can see the same message.
    # _new_msg_already_seen marks it as seen atomically — whoever arrives first
    # processes it; the second one returns here without doing anything.
    if _new_msg_already_seen("canal2", msg.id):
        return

    text = msg.text or ""

    # Management message (reply to a signal)
    if msg.reply_to and msg.reply_to.reply_to_msg_id:
        reply_id = msg.reply_to.reply_to_msg_id
        sig = state.get("canal2", reply_id) or state.get("canal1", reply_id)
        if sig and sig.status == "open":
            # FIRST: if the reply carries real TPs/SL (typical Channel 2 format:
            # "TP1 4689.50\nSL 4701"), update the signal with those values.
            # Without this, the bot keeps the provisional predict_levels values
            # and the TP in MT5 ends up out of sync with the channel.
            parsed_in_reply = parse_canal2(text)
            _tg_ts = msg.date.isoformat(timespec="seconds") if msg.date else None
            if parsed_in_reply.get("tps") or parsed_in_reply.get("sl"):
                print(f"[{label}] Reply with real levels: {[k for k in ('tps','sl') if k in parsed_in_reply]}")
                await _update_signal_from_parsed(sig, parsed_in_reply, tg_ts=_tg_ts)
            # THEN: pass through the classifier (with trade CONTEXT so Gemini
            # decides using live info: direction, P&L, open positions, TPs, SL,
            # etc.). The local regex still runs first.
            cl = await classify_async(text, signal=sig)
            await _execute_action(sig, cl, raw_text=text, tg_ts=_tg_ts)
        return

    if not is_canal2_entry(text):
        return

    parsed = parse_canal2(text)
    if "direction" not in parsed:
        return

    direction = parsed["direction"]

    # ── FILTER 1: Skip RE-ENTER / 14h SELL (strategies from the analysis) ──
    skip, reason = strategies.should_skip_signal(text, direction, "canal2")
    if skip:
        print(f"\n[{label}] ❌ SIGNAL IGNORED ({direction}, msg={msg.id}): {reason}")
        return

    # ── FILTER 2: Lot multiplier (HIGH RISK → lot/2) ──
    lot_mult, lot_reason = strategies.lot_multiplier_for_signal(text)
    if lot_mult <= 0:
        print(f"\n[{label}] ❌ SIGNAL IGNORED ({direction}, msg={msg.id}): lot_mult=0")
        return

    # ── POST-SL momentum (point 4) — TP cap ──
    max_tp_idx = strategies.max_tp_index_for_signal("canal2")

    print(f"\n[{label}] New signal: {direction} (msg={msg.id})"
          f"{f' [{lot_reason}]' if lot_reason else ''}"
          f"{f' [post-SL: TP cap idx {max_tp_idx}]' if max_tp_idx is not None else ''}")

    # Calculate the effective lot (minimum 0.01)
    effective_lot = max(0.01, round(config.LOT_SIZE * lot_mult, 2))

    # ── JOURNAL: signal_received before the fill to measure latency ──
    sig_id_pre = f"canal2_{msg.id}"
    signal_received_utc = datetime.utcnow()
    # tg_to_bot_ms: Telegram→bot delay (computed field for quick analysis).
    # Negative or very high = possible Telethon reconnection, stale message.
    tg_to_bot_ms = None
    if msg.date:
        # msg.date is timezone-aware (UTC); utcnow() is naive UTC. Force both
        # to naive UTC by stripping tzinfo so we don't mix them.
        tg_naive = msg.date.replace(tzinfo=None)
        tg_to_bot_ms = int((signal_received_utc - tg_naive).total_seconds() * 1000)
        if tg_to_bot_ms > 10000:
            print(f"[Channel2] ⚠ high tg→bot delay: {tg_to_bot_ms}ms "
                  f"(msg.date={msg.date}). Possible Telethon reconnection — "
                  f"signal may be stale.")
    journal.event(sig_id_pre, "signal_received",
                  channel="canal2", direction=direction,
                  raw_text=text[:500], lot_mult=lot_mult,
                  effective_lot=effective_lot,
                  tg_ts=msg.date.isoformat(timespec="seconds") if msg.date else None,
                  tg_to_bot_ms=tg_to_bot_ms)

    # Market context (ATR M5x14 + recent range + price): lets later analysis
    # separate execution failures from adverse market conditions.
    ctx = await _run(compute_market_context, config.MT5_SYMBOL)
    if ctx:
        journal.event(sig_id_pre, "market_context", **ctx)

    magic = config.magic_for("canal2")
    # open_market_with_fill returns (ticket, fill_price) in a single MT5 call
    # — avoids the extra entry_price() round-trip (~5ms saved on the hot path).
    result = await _run(executor.open_market_with_fill, direction, effective_lot,
                        parsed.get("sl"), parsed["tps"][0] if parsed.get("tps") else None,
                        f"c2_{msg.id}", magic)
    if not result:
        journal.event(sig_id_pre, "market_fill_failed",
                      reason="executor.open_market returned None")
        journal.anomaly(sig_id_pre, "fill", "critical",
                        "executor.open_market returned None — the signal "
                        "did not open a position",
                        channel="canal2", direction=direction)
        return
    ticket, fill_price = result

    # Timestamp right after MT5 returns (more precise than after an extra call)
    market_filled_utc = datetime.utcnow()
    fill_latency_ms = int((market_filled_utc - signal_received_utc).total_seconds() * 1000)
    # Tick context: bid/ask/spread immediately after the fill — so we can later
    # analyze real slippage and market conditions at entry.
    tick_ctx = await _run(executor.current_tick_safe)
    journal.event(sig_id_pre, "market_filled",
                  ticket=ticket, price=fill_price, latency_ms=fill_latency_ms,
                  bid=tick_ctx.get("bid") if tick_ctx else None,
                  ask=tick_ctx.get("ask") if tick_ctx else None,
                  spread=tick_ctx.get("spread") if tick_ctx else None)

    # ── Channel 2 strategy (test week): intra_dca, staggered TPs ───────────
    # N evenly spaced entries within the range. TPs by opening order
    # (ticket i → tps[i]); -1 in config → None here to enable staggering.
    # BE_TP_INDEX -1 → no automatic BE (channel messages handle it via the
    # classifier). Time-stop only notifies (doesn't close), per
    # STRATEGY_TIME_STOP_NOTIFY_ONLY.
    c2_be_idx = config.STRATEGY_C2_BE_TP_INDEX if config.STRATEGY_C2_BE_TP_INDEX >= 0 else None
    c2_target_tp = (config.STRATEGY_C2_TARGET_TP_INDEX
                    if config.STRATEGY_C2_TARGET_TP_INDEX >= 0 else None)
    c2_time_stop = (datetime.utcnow() + timedelta(minutes=config.STRATEGY_C2_TIME_STOP_MIN)
                    if config.STRATEGY_C2_TIME_STOP_MIN > 0 else None)

    sig = Signal(
        channel="canal2",
        message_id=msg.id,
        direction=direction,
        market_ticket=ticket,
        market_fill_price=fill_price,
        lot_multiplier=lot_mult,
        max_tp_index=max_tp_idx,
        is_high_risk=(lot_mult != 1.0),
        time_stop_at=c2_time_stop,
        entry_mode=config.STRATEGY_C2_ENTRY_MODE,
        target_tp_index=c2_target_tp,
        be_at_tp_index=c2_be_idx,
        adverse_action=config.STRATEGY_C2_ADVERSE_ACTION,
    )
    state.add(sig)
    journal.begin_trade(
        _sig_id(sig),
        channel="canal2",
        direction=direction,
        signal_received_utc=signal_received_utc.isoformat(timespec="milliseconds"),
        market_filled_utc=market_filled_utc.isoformat(timespec="milliseconds"),
        fill_latency_ms=fill_latency_ms,
        market_entry_price=fill_price,
        adverse_action=config.STRATEGY_C2_ADVERSE_ACTION,
    )
    _log_strategy_snapshot(
        sig,
        num_entries=config.STRATEGY_C2_NUM_ENTRIES,
        time_stop_min=config.STRATEGY_C2_TIME_STOP_MIN,
    )
    # Open extra market positions (scale_out mode, or legacy double market).
    await _open_extra_legs(sig, msg.id)
    await _update_signal_from_parsed(sig, parsed)
    logger.log_signal(sig, parsed)


async def _process_canal2_edit(msg, label: str = "Channel2"):
    text = msg.text or ""
    sig  = state.get("canal2", msg.id)

    if sig is None or sig.status != "open":
        return
    if not is_canal2_entry(text):
        return

    # Dedup: Telethon sometimes re-emits the same MessageEdited (same edit_date).
    # Without this, we'd parse and re-apply SL/TP for nothing.
    if _edit_already_seen("canal2", msg):
        print(f"[{label}] Duplicate edit msg={msg.id} edit_date={msg.edit_date} — ignored")
        return

    parsed = parse_canal2(text)
    _tg_edit_ts = msg.edit_date.isoformat(timespec="seconds") if msg.edit_date else None
    print(f"[{label}] Signal edit {msg.id}: {list(parsed.keys())} tg_edit={_tg_edit_ts}")
    await _update_signal_from_parsed(sig, parsed, tg_ts=_tg_edit_ts)


# ─── Channel 2 handlers ───────────────────────────────────────────────────────
#
# DIAGNOSTIC: we add a timestamp right when entering the handler, before ANY
# processing. This separates:
#   • Telegram→Telethon→handler time (external delay, out of our control)
#   • handler→signal_received event time (our processing)
# Sessions 04-29..05-04 showed Channel 2 with a median tg→bot delay of 21s vs
# Channel 1 at 1s. We need to know exactly where it happens.

def _msg_diag(msg, channel: str, kind: str):
    """Logs handler_entry with full message info for diagnostics.

    Captures message type (sticker/text/photo/other), sticker_id if applicable,
    a text preview, and reply context. Without this it's impossible to tell why
    a message didn't generate signal_received (seen in the 2026-05-06 session:
    canal1_19442 arrived but wasn't processed, with no clue in the logs about
    its type or why).
    """
    import journal as _j
    try:
        handler_entry = datetime.utcnow()
        tg_ts = msg.date or msg.edit_date
        if tg_ts:
            tg_naive = tg_ts.replace(tzinfo=None)
            delay_ms = int((handler_entry - tg_naive).total_seconds() * 1000)
        else:
            delay_ms = None

        # Detect the type and capture useful info
        msg_type = "unknown"
        sticker_id = None
        text_preview = None
        has_reply = False
        reply_to = None

        if getattr(msg, "sticker", None):
            msg_type = "sticker"
            try:
                sticker_id = msg.sticker.id
            except Exception:
                sticker_id = None
        elif getattr(msg, "photo", None):
            msg_type = "photo"
            text_preview = (msg.text or msg.message or "")[:120] if (msg.text or msg.message) else None
        elif getattr(msg, "document", None):
            msg_type = "document"
        else:
            msg_type = "text"
            txt = msg.text or msg.message or ""
            text_preview = txt[:120].replace("\n", " | ") if txt else None

        if getattr(msg, "reply_to", None) and getattr(msg.reply_to, "reply_to_msg_id", None):
            has_reply = True
            reply_to = msg.reply_to.reply_to_msg_id

        _j.event(f"{channel}_{msg.id}", "handler_entry",
                 kind=kind,
                 channel=channel,
                 msg_type=msg_type,
                 sticker_id=sticker_id,
                 text_preview=text_preview,
                 has_reply=has_reply,
                 reply_to_msg_id=reply_to,
                 tg_ts=tg_ts.isoformat(timespec="seconds") if tg_ts else None,
                 handler_entry_ts=handler_entry.isoformat(timespec="milliseconds"),
                 telegram_to_handler_ms=delay_ms)
    except Exception as e:
        print(f"[DIAG] error _msg_diag: {e}")


@_on_new_message(config.CANAL_2_ID)
async def canal2_new(event):
    _msg_diag(event.message, "canal2", "new")
    await _process_canal2_new(event.message)


@_on_edited_message(config.CANAL_2_ID)
async def canal2_edit(event):
    _msg_diag(event.message, "canal2", "edit")
    await _process_canal2_edit(event.message)


# ─── PURE helpers for strategy C — CLOSE_FIRST Channel 2 (BE rescue) ───────
# Analysis of 5 losing CLOSE_FIRST signals (May 19+20): the worst case
# (canal2_12691, −$26.55) had price bouncing back to the entry within 7 seconds,
# but the classic logic had already closed 2 at market at a loss and left the
# other 3 to hit the provider's SL. Strategy C exploits the bounce:
# it sets TP=BE on ALL 5 when there is NO profit, plus a defensive 60s time-stop.

def _close_first_decision(price_vs_entry_pts: float,
                          profit_threshold_pts: float = 0.5) -> str:
    """Decides the CLOSE_FIRST branch for canal2:

      "close_half"    → classic logic (close half at market, BE on the rest).
                        Only applied when there is REAL profit (> threshold).
      "set_tp_be_all" → BE RESCUE branch for all positions + time-stop.
                        For loss or BE cases where the provider is closing due
                        to an imminent reversal, not profit.

    Pure — only decides the branch. Application happens in _execute_actions.

    profit_threshold_pts: how much profit (in points) we consider "real".
        +0.5 covers typical XAUUSD spread + commissions on Vantage.
        Strictly '>' — at the exact threshold it goes to the safe branch.
    """
    if price_vs_entry_pts > profit_threshold_pts:
        return "close_half"
    return "set_tp_be_all"


def _safe_tp_be(direction: str, entry: float, current_price: float,
                stops_level_pts: float, padding_pts: float = 0.05) -> float:
    """Safe TP=BE that respects the broker's stops_level.

    MT5 rejects with INVALID_STOPS (10016) if the TP is too close to the
    current price. We calculate:
        - ideal candidate: entry ± padding (we want to close at exact BE)
        - minimum legal: current_price ± (stops_level + padding)
    We return whichever is FARTHER in the favorable direction (BUY: max;
    SELL: min), guaranteeing MT5 accepts the MODIFY.

    For BUY the TP must be ABOVE current price + stops_level.
    For SELL the TP must be BELOW current price − stops_level.

    Pure — usable from tests without MT5.
    """
    if direction == "BUY":
        candidate = entry + padding_pts
        min_legal = current_price + stops_level_pts + padding_pts
        return max(candidate, min_legal)
    else:
        candidate = entry - padding_pts
        max_legal = current_price - stops_level_pts - padding_pts
        return min(candidate, max_legal)


# ─── PURE helpers for Batch C detectors (silent state failures) ───────────

def _scale_out_fill_summary(n_legs_attempted: int,
                            n_legs_filled: int) -> dict:
    """Severity of fill failures in _open_extra_legs (scale_out mode).

    Before, we only logged each `scale_out_leg_fill_failed` separately.
    If ALL extra legs failed, the signal was left with a SINGLE position
    instead of N — silent degradation.

    Rules (based on how many legs were missing):
      - 0 attempts              → None (not scale_out)
      - filled == 0             → "critical" (all failed)
      - filled / attempts < 0.5 → "critical" (severe degradation)
      - filled / attempts < 1.0 → "warning"  (reasonable partial fill)
      - 100% filled             → None (normal case)
    """
    if n_legs_attempted == 0:
        return {"severity": None, "fill_ratio": 1.0}
    ratio = n_legs_filled / n_legs_attempted
    if ratio == 1.0:
        severity = None
    elif ratio < 0.5:
        severity = "critical"
    else:
        severity = "warning"
    return {"severity": severity, "fill_ratio": ratio}


def _dca_monitor_task_anomaly_severity(exc):
    """Decides whether a finished dca_monitor.run() task deserves an anomaly.

    asyncio.create_task() does NOT re-raise exceptions — the task dies silently
    and the signal is left unmonitored (TPs, SL, time-stop). This is the check
    the callback uses to decide whether to emit an anomaly.

      - None  (finished normally)            → None  (signal closed well)
      - CancelledError (orderly shutdown)    → None
      - any other exception                  → "critical"
    """
    if exc is None:
        return None
    import asyncio as _aio_b3
    if isinstance(exc, _aio_b3.CancelledError):
        return None
    return "critical"


def _detect_state_add_overwrite(new_signal, state_mgr) -> bool:
    """Are we about to overwrite an existing key in state._signals?

    StateManager.add uses `(channel, msg_id)` as the key. If that key already
    exists and points to a DIFFERENT Signal object, the old one is silently lost
    (bad resync, rare double-process bug, etc.). Re-adding the same object
    (idempotence) is NOT an overwrite.

    Pure — doesn't mutate state. Called BEFORE state.add() by the caller.
    """
    key = f"{new_signal.channel}_{new_signal.message_id}"
    existing = state_mgr._signals.get(key)
    if existing is None:
        return False
    return existing is not new_signal


# ─── PURE helpers for Batch B detectors (silent channel failures) ──────────

def _classify_deleted_msg_impact(channel: str, msg_id: int,
                                  state_mgr) -> dict:
    """Decides the impact of a message DELETED by the channel.

    When the channel deletes a message we already processed:
      - signal_open: it was a signal with an OPEN position → high risk, the
        provider is retracting a trade that we still have live.
      - signal_closed: it was an already closed signal → informational only.
      - management: it was a canal1 alias (a text message that triggers
        management) — the main position is still active under another msg_id.
      - unknown: the msg_id wasn't in state — chatter, info, or pre-bot.

    Distinguishing "management" from "signal_open" requires comparing against
    the Signal's MAIN msg_id — if it matches, it's the signal; if it differs
    but points to the same object, it's an alias.
    """
    key = f"{channel}_{msg_id}"
    sig = state_mgr._signals.get(key)
    if sig is None:
        return {"kind": "unknown", "sig_id": None}

    sig_id_real = f"{sig.channel}_{sig.message_id}"

    # Alias: the deleted msg_id is NOT the main one but points to the same Signal.
    if sig.message_id != msg_id:
        return {"kind": "management", "sig_id": sig_id_real}

    # It's the main msg_id → depends on status
    if sig.status == "open":
        return {"kind": "signal_open", "sig_id": sig_id_real}
    return {"kind": "signal_closed", "sig_id": sig_id_real}


def _diff_canal1_edit(prev_signal, new_parsed: dict) -> dict:
    """Compares the newly parsed edit against the live Signal.

    Channel 1 previously had NO MessageEdited handler (only Channel 2 did). If the
    provider edited the text message to correct TPs/SL, we'd miss the change —
    the MT5 position kept the old levels. This helper returns what changed so
    the bot can decide whether to alert.

    Absence of a field in `new_parsed` (the parser didn't find it in the edited
    text) does NOT count as a change — the parser can extract less info from an
    edit than from the original text without anything needing an update.
    """
    sl_changed = ("sl" in new_parsed
                  and new_parsed["sl"] != prev_signal.sl)
    tps_changed = ("tps" in new_parsed
                   and list(new_parsed["tps"]) != list(prev_signal.tps))
    direction_changed = ("direction" in new_parsed
                         and new_parsed["direction"] != prev_signal.direction)
    range_low_changed = False
    range_high_changed = False
    if "range" in new_parsed and new_parsed["range"]:
        new_lo, new_hi = new_parsed["range"]
        range_low_changed = (new_lo != prev_signal.range_low)
        range_high_changed = (new_hi != prev_signal.range_high)
    range_changed = range_low_changed or range_high_changed

    return {
        "material_change": bool(sl_changed or tps_changed
                                or direction_changed or range_changed),
        "sl_changed": sl_changed,
        "tps_changed": tps_changed,
        "direction_changed": direction_changed,
        "range_changed": range_changed,
        "previous": {
            "sl": prev_signal.sl,
            "tps": list(prev_signal.tps),
            "direction": prev_signal.direction,
            "range_low": prev_signal.range_low,
            "range_high": prev_signal.range_high,
        },
        "new": {
            "sl": new_parsed.get("sl"),
            "tps": list(new_parsed.get("tps", [])),
            "direction": new_parsed.get("direction"),
            "range": new_parsed.get("range"),
        },
    }


def _strict_vs_loose_canal1_filter(text: str) -> dict:
    """Compares is_canal1_signal_text (current STRICT) with the previous LOOSE logic.

    After commit d4bf1a6 we tightened the filter to require a TP with a numeric
    level (closing the canal1_19778 bug, which opened 4 naked positions on a
    "GOLD UPDATE"). Logging cases where LOOSE passed but STRICT rejects gives
    us two benefits:
      a) Visibility into how many chatter messages strict filters out correctly.
      b) Quick detection if STRICT ever rejects a real signal
         (filter regression — the regex would need adjusting).

    LOOSE = (BUY|SELL|LONG|SHORT) + (XAU|GOLD|ORO) + 'TP' as a substring.
    STRICT = same but 'TP' with a numeric level (regex).
    """
    import re as _re_b3
    t = (text or "").upper()
    has_dir = ("BUY" in t) or ("SELL" in t) or ("LONG" in t) or ("SHORT" in t)
    has_gold = ("XAU" in t) or ("GOLD" in t) or ("ORO" in t)
    loose_has_tp = "TP" in t
    loose = has_dir and has_gold and loose_has_tp
    strict = is_canal1_signal_text(text)
    return {
        "loose": loose,
        "strict": strict,
        "strict_blocked_loose_signal": (loose and not strict),
    }


# ─── Channel 1 handlers ───────────────────────────────────────────────────────

def _standalone_mgmt_route(n_open_signals: int, has_actionable: bool) -> str:
    """Decides what to do with a canal1 management message WITHOUT a reply.

    A standalone (no-reply) message doesn't explicitly say which signal it
    refers to. Rule agreed with the user: an action is only EXECUTED when the
    target is UNAMBIGUOUS — exactly one open canal1 signal. With more than one
    open, the bot can't tell which one → it notifies the user to decide.
    With no actionable content (chatter / informational) → just log it.

    Returns: "apply" | "notify" | "log".
    """
    if not has_actionable:
        return "log"
    if n_open_signals == 1:
        return "apply"
    if n_open_signals >= 2:
        return "notify"
    return "log"   # 0 open signals → nothing to manage


async def _handle_canal1_standalone(msg, text: str, sig_id: str):
    """Processes a standalone (no-reply, non-signal) canal1 message.

    Previously these messages were ALWAYS discarded as 'text_not_canal1_signal'
    — along with them, management orders the channel sends without replying to
    the signal ("close in profits", "move sl..."). Now they are classified.
    See _standalone_mgmt_route for the target rule.
    """
    txt_preview = (text or "")[:120].replace("\n", " | ")
    open_c1 = state.open_signals("canal1")

    if not open_c1:
        # With no open canal1 signal there's nothing to manage — just log it.
        journal.event(sig_id, "msg_dropped",
                      reason="text_not_canal1_signal",
                      text_preview=txt_preview)
        return

    # Classify using the most recent signal as trade context.
    cl = await classify_async(text, signal=open_c1[0])
    actionable = [a for a in cl
                  if a.get("action") not in ("INFORMATIONAL", None)]
    route = _standalone_mgmt_route(len(open_c1), bool(actionable))

    if route == "log":
        journal.event(sig_id, "msg_dropped",
                      reason="standalone_text_not_actionable",
                      text_preview=txt_preview)
    elif route == "apply":
        target = open_c1[0]
        journal.event(sig_id, "standalone_mgmt_applied",
                      target=_sig_id(target),
                      actions=[a.get("action") for a in actionable],
                      text_preview=txt_preview)
        await _execute_action(target, cl, raw_text=text)
    else:  # notify — ambiguous target (>1 open canal1 signal)
        open_ids = [_sig_id(s) for s in open_c1]
        journal.event(sig_id, "standalone_mgmt_ambiguous",
                      n_open=len(open_c1), open_signals=open_ids,
                      actions=[a.get("action") for a in actionable],
                      text_preview=txt_preview)
        # Structured anomaly layer for the ledger (plan item T3).
        # warning → no auto-notify; the rich notify below is kept because this
        # case REQUIRES human action and the rich text is more useful than the
        # generic one from _notify_critical.
        journal.anomaly(sig_id, "channel_msg", "warning",
                        f"actionable canal1 message with ambiguous target "
                        f"({len(open_c1)} open signals) — requires "
                        f"human action",
                        n_open=len(open_c1), open_signals=open_ids,
                        actions=[a.get("action") for a in actionable])
        try:
            asyncio.create_task(notify(
                f"⚠ Channel 1: management message WITHOUT reply, AMBIGUOUS target.\n\n"
                f"Text: {text[:200]}\n"
                f"Action(s) detected: "
                f"{[a.get('action') for a in actionable]}\n"
                f"Open canal1 signals ({len(open_c1)}): "
                f"{', '.join(open_ids)}\n\n"
                f"The bot did NOT act — it can't tell which one is meant. Review it in "
                f"MT5 and apply the management manually if appropriate."
            ))
        except Exception:
            pass


# ─── PipCommander: Gemini as the source of truth ─────────────────────────────
# A single handler (canal1) receives ALL new messages and Gemini decides the
# intent. We don't use stickers or structured TP/SL parsing.

def _all_open_signals() -> list:
    """Open signals across every configured channel, deduplicated.

    Extra channels (beyond canal1/canal2) can only reach the AI pipeline, so
    account-level actions (SL/TP/close) must see them too.
    """
    seen: set[int] = set()
    out = []
    for name in config.channel_names():
        for s in state.open_signals(name):
            if id(s) not in seen:
                seen.add(id(s))
                out.append(s)
    return out


async def _ai_context() -> tuple[str, list]:
    sigs = _all_open_signals()
    if not sigs:
        return "none", []
    parts = []
    for s in sigs:
        parts.append(f"{s.direction} {_sig_id(s)} tickets={s.all_filled_tickets}")
    return "; ".join(parts), sigs


async def _ai_open_position(sig_id: str, action: str, msg, raw_text: str,
                            cl: dict, positions: str, channel: str = "canal1"):
    direction = "BUY" if action.endswith("BUY") else "SELL"
    adding = action.startswith("ADD_")
    sigs = _all_open_signals()
    if adding and not sigs:
        adding = False  # defense: ADD with no open signal is treated as OPEN
    label = "ADD" if adding else "OPEN"
    conf = float(cl.get("confidence") or 0.0)
    reason = cl.get("reasoning") or ""

    journal.event(sig_id, "ai_action", action=action, label=label,
                  direction=direction, confidence=conf, reasoning=reason,
                  dry_run=config.AI_DRY_RUN, positions_before=positions,
                  channel=channel)

    # Deterministic guards have the final say, even over a confident AI.
    guard = await _run(executor.entry_guard, direction)
    journal.event(sig_id, "ai_entry_guard", action=action, channel=channel,
                  **guard)

    # Size from account equity + RISK_PERCENT (capped by MAX_RISK_PERCENT for
    # stacked ADDs). No fixed lot size in AI mode.
    sizing = await _run(executor.risk_sizing_info, direction, adding, None)
    lot = sizing.get("lot")
    journal.event(sig_id, "ai_risk_sizing", action=action, adding=adding, **sizing)

    if config.AI_DRY_RUN:
        lot_text = f"lot={lot}" if lot else "lot=n/a (no MT5 data)"
        guard_text = ("guard ok" if guard.get("ok")
                      else f"guard would block: {guard.get('reason')}")
        await notify(f"🤖 AI DRY RUN — would {label} {direction} XAUUSD {lot_text}\n"
                     f"{guard_text}\n"
                     f"Msg: {(raw_text or '')[:140]}\n"
                     f"Reason: {reason} (conf {conf:.2f})")
        return

    if not guard.get("ok"):
        await notify(f"⛔ AI {label} {direction} blocked by risk guard: "
                     f"{guard.get('reason')}")
        return

    if not lot:
        why = sizing.get("reason") or "no risk budget"
        await notify(f"⛔ AI {label} {direction} NOT executed — {why}. "
                     f"Msg: {(raw_text or '')[:140]}")
        return

    # Split the authorized lot into stack legs (0.05 -> 5 x 0.01). The sum of
    # the legs never exceeds `lot`, which the risk engine already capped.
    legs = await _run(executor.stack_plan, lot)
    journal.event(sig_id, "ai_stack_plan", action=action, authorized_lot=lot,
                  legs=legs, n_legs=len(legs),
                  max_legs=config.STACK_MAX_LEGS)
    if not legs:
        journal.event(sig_id, "ai_open_failed", action=action,
                      direction=direction, reason="no_stackable_lot")
        await notify(f"❌ AI {label} {direction} NOT executed — authorized lot "
                     f"{lot} is below the broker minimum after stacking.")
        return

    prefix = config.comment_prefix_for(channel)
    magic = config.magic_for(channel)
    opened: list[tuple[int, float]] = []
    opened_lots: list[float] = []
    for i, leg_lot in enumerate(legs, start=1):
        # Leg 1 keeps the historical comment exactly (c1_123); extra legs get
        # _S2, _S3... so a restart can tell intentional stacking apart from a
        # duplicate order.
        comment = f"{prefix}_{msg.id}" + (f"_S{i}" if i > 1 else "")
        result = await _run(executor.open_market_with_fill, direction, leg_lot,
                            None, None, comment, magic)
        journal.event(sig_id, "ai_stack_leg", leg=i, n_legs=len(legs),
                      lot=leg_lot, comment=comment,
                      ticket=result[0] if result else None,
                      fill=result[1] if result else None,
                      ok=bool(result))
        if result:
            opened.append(result)
            opened_lots.append(leg_lot)
        else:
            # Keep what was filled: a partial stack is still managed by the
            # signal. Never retry blindly here.
            await notify(f"⚠️ AI {label} {direction}: leg {i}/{len(legs)} "
                         f"failed — continuing with {len(opened)} leg(s).")
            break

    if not opened:
        journal.event(sig_id, "ai_open_failed", action=action, direction=direction)
        await notify(f"❌ AI {label} {direction} failed — MT5 returned no fill. "
                     f"Check the terminal.")
        return

    ticket, fill = opened[0]
    stack_tickets = [t for t, _ in opened[1:]]
    now = datetime.utcnow()
    sig = Signal(
        channel=channel,
        message_id=msg.id,
        direction=direction,
        market_ticket=ticket,
        market_fill_price=fill,
        stack_tickets=stack_tickets,
        entry_mode="market_only",
        time_stop_at=None,
        adverse_action=config.STRATEGY_C1_ADVERSE_ACTION,
    )
    state.add(sig)
    journal.begin_trade(
        _sig_id(sig),
        channel=channel,
        direction=direction,
        signal_received_utc=now.isoformat(timespec="milliseconds"),
        market_filled_utc=now.isoformat(timespec="milliseconds"),
        fill_latency_ms=0,
        market_entry_price=fill,
        adverse_action=config.STRATEGY_C1_ADVERSE_ACTION,
    )
    opened_lot = round(sum(opened_lots), 2)
    await notify(f"✅ AI {label} {direction} XAUUSD lot={opened_lot} "
                 f"({len(opened)} leg(s)) — ticket {ticket} @ {fill}\n"
                 f"Riesgo: {sizing.get('risk_percent')}% "
                 f"(cap {sizing.get('max_risk_percent')}%)\n"
                 f"Reason: {reason} (conf {conf:.2f})")


async def _ai_apply_level(sig_id: str, action: str, price, raw_text: str,
                          cl: dict, positions: str):
    conf = float(cl.get("confidence") or 0.0)
    reason = cl.get("reasoning") or ""
    if price is None:
        journal.event(sig_id, "ai_action_skipped", action=action,
                      reason="missing_price", confidence=conf)
        await notify(f"⚠️ AI detected {action} but gave no price — not applied.\n"
                     f"Msg: {(raw_text or '')[:140]}")
        return

    sigs = _all_open_signals()
    journal.event(sig_id, "ai_action", action=action, price=price,
                  confidence=conf, reasoning=reason,
                  dry_run=config.AI_DRY_RUN, positions_before=positions)

    if not sigs:
        await notify(f"⚠️ AI detected {action} {price} but there are no open "
                     f"positions — ignored.")
        return
    if config.AI_DRY_RUN:
        await notify(f"🤖 AI DRY RUN — would {action} {price} on "
                     f"{len(sigs)} signal(s)\nReason: {reason} (conf {conf:.2f})")
        return

    for s in sigs:
        for t in s.all_filled_tickets:
            if action == "SET_SL":
                pending_actions.enqueue_modify_sl(
                    s, t, price, label=f"AI SL→{price} #{t}")
            else:
                pending_actions.enqueue_modify_tp(
                    s, t, price, label=f"AI TP→{price} #{t}")
        logger.log_action(s, "MOVE_SL_TO_PRICE" if action == "SET_SL" else "SET_TP",
                          price)
    await notify(f"✅ AI {action} {price} queued for {len(sigs)} signal(s)\n"
                 f"Reason: {reason} (conf {conf:.2f})")


async def _ai_close_partial(sig_id: str, raw_text: str, cl: dict, positions: str):
    """Trim a stacked position. "Start closing" never flattens the whole stack."""
    conf = float(cl.get("confidence") or 0.0)
    reason = cl.get("reasoning") or ""
    raw_fraction = cl.get("fraction")
    try:
        fraction = (float(raw_fraction) if raw_fraction is not None
                    else config.AI_PARTIAL_DEFAULT_FRACTION)
    except (TypeError, ValueError):
        fraction = config.AI_PARTIAL_DEFAULT_FRACTION
    fraction = max(0.01, min(1.0, fraction))

    sigs = _all_open_signals()
    journal.event(sig_id, "ai_action", action="CLOSE_PARTIAL", fraction=fraction,
                  confidence=conf, reasoning=reason, dry_run=config.AI_DRY_RUN,
                  n_open=len(sigs), positions_before=positions)

    if not sigs:
        await notify("ℹ️ AI requested CLOSE_PARTIAL but there are no open positions.")
        return
    if config.AI_DRY_RUN:
        await notify(f"🤖 AI DRY RUN — would CLOSE_PARTIAL {fraction:.0%} "
                     f"({len(sigs)} signal(s))\nReason: {reason} (conf {conf:.2f})")
        return

    ok = 0
    failed = 0
    for s in sigs:
        tickets = s.all_filled_tickets
        if len(tickets) <= 1:
            # Single position: trim by volume as before.
            for t in tickets:
                rc = await _run(executor.close_position_partial_rc, t,
                                fraction, s.magic)
                journal.event(_sig_id(s), "ai_partial_close", ticket=t,
                              fraction=fraction, retcode=rc, mode="volume")
                if rc == executor.mt5.TRADE_RETCODE_DONE:
                    ok += 1
                else:
                    failed += 1
            continue

        # Stacked position: take WHOLE legs off (a 0.01 leg cannot be halved
        # without the broker rounding it to a full close anyway). Round DOWN:
        # never close more than the fraction the trader asked for.
        vols = await _run(executor.position_volumes, tickets)
        total = sum(vols.values())
        target = total * fraction
        closed_vol = 0.0
        for t in tickets:
            v = vols.get(t, 0.0)
            if v <= 0:
                continue
            remaining = target - closed_vol
            if remaining + 1e-9 < v:
                continue  # this whole leg does not fit in the target
            rc = await _run(executor.close_position_rc, t, s.magic)
            journal.event(_sig_id(s), "ai_partial_close", ticket=t,
                          fraction=fraction, retcode=rc, mode="whole_leg",
                          leg_volume=v, target_volume=round(target, 4))
            if rc == executor.mt5.TRADE_RETCODE_DONE:
                ok += 1
                closed_vol += v
            else:
                failed += 1
    # The signal stays OPEN: the rest of the stack keeps running until
    # PipCommander says "close all".
    await notify(f"✅ AI CLOSE_PARTIAL {fraction:.0%} — {ok} position(s) reduced"
                 + (f", {failed} failed" if failed else "") + "\n"
                 + f"Reason: {reason} (conf {conf:.2f})")


async def _ai_close_all(sig_id: str, raw_text: str, cl: dict, positions: str):
    conf = float(cl.get("confidence") or 0.0)
    reason = cl.get("reasoning") or ""
    sigs = _all_open_signals()
    journal.event(sig_id, "ai_action", action="CLOSE_ALL", confidence=conf,
                  reasoning=reason, dry_run=config.AI_DRY_RUN,
                  n_open=len(sigs), positions_before=positions)

    if not sigs:
        await notify("ℹ️ AI requested CLOSE_ALL but there are no open positions.")
        return
    if config.AI_DRY_RUN:
        await notify(f"🤖 AI DRY RUN — would CLOSE_ALL ({len(sigs)} signal(s))\n"
                     f"Reason: {reason} (conf {conf:.2f})")
        return

    for s in sigs:
        await _execute_actions(
            s,
            [{"action": "CLOSE_ALL", "confidence": conf, "reasoning": reason}],
            raw_text=raw_text,
        )
    await notify(f"✅ AI CLOSE_ALL queued for {len(sigs)} signal(s)\n"
                 f"Reason: {reason} (conf {conf:.2f})")


async def _process_ai_intent(msg, sig_id: str, channel: str = "canal1"):
    raw_text = (msg.message or msg.text or "").strip()
    if not raw_text:
        journal.event(sig_id, "msg_dropped", reason="ai_empty_message")
        return

    tick = await _run(executor.current_tick_safe)
    price = tick.get("mid") if tick else None
    positions, _ = await _ai_context()

    actions = await ai_intent.classify_intent_async(raw_text, price=price,
                                                    positions=positions)
    journal.event(sig_id, "ai_intent", price=price, positions=positions,
                  actions=[a.get("action") for a in actions],
                  fractions=[a.get("fraction") for a in actions],
                  confidences=[a.get("confidence") for a in actions],
                  reasonings=[a.get("reasoning") for a in actions],
                  rejected=[a.get("_rejected") for a in actions
                            if a.get("_rejected")],
                  prompt_version=ai_intent.PROMPT_VERSION,
                  schema_version=ai_intent.SCHEMA_VERSION,
                  model=config.AI_MODEL,
                  channel=channel,
                  dry_run=config.AI_DRY_RUN,
                  shadow=config.AI_SHADOW_MODE)

    if config.AI_SHADOW_MODE:
        journal.event(sig_id, "ai_shadow_decision", channel=channel,
                      actions=[a.get("action") for a in actions],
                      confidences=[a.get("confidence") for a in actions],
                      prompt_version=ai_intent.PROMPT_VERSION,
                      text_preview=(raw_text or "")[:200])
        return

    for cl in actions:
        action = cl.get("action", "INFORMATIONAL")
        conf = float(cl.get("confidence") or 0.0)
        if cl.get("_rejected"):
            journal.event(sig_id, "ai_schema_rejected", channel=channel,
                          reason=cl["_rejected"], action=action,
                          reasoning=cl.get("reasoning"))
            continue
        if action == "INFORMATIONAL":
            if cl.get("_gemini_failed"):
                await notify(f"⚠️ Gemini failed — message left unclassified: "
                             f"{(raw_text or '')[:140]}")
            continue
        if cl.get("_gemini_failed") or conf < config.AI_MIN_CONFIDENCE:
            await notify(f"⚠️ AI low confidence ({conf:.2f}) for {action} — "
                         f"NOT executed. Msg: {(raw_text or '')[:140]}")
            continue

        if action in ("OPEN_BUY", "OPEN_SELL", "ADD_BUY", "ADD_SELL"):
            await _ai_open_position(sig_id, action, msg, raw_text, cl, positions,
                                    channel=channel)
        elif action in ("SET_SL", "SET_TP"):
            await _ai_apply_level(sig_id, action, cl.get("price"), raw_text,
                                  cl, positions)
        elif action == "CLOSE_PARTIAL":
            await _ai_close_partial(sig_id, raw_text, cl, positions)
        elif action == "CLOSE_ALL":
            await _ai_close_all(sig_id, raw_text, cl, positions)


async def _process_canal1_new(msg):
    sig_id = f"canal1_{msg.id}"

    # Dedup: poller + event handler share dispatch.
    if _new_msg_already_seen("canal1", msg.id):
        return

    # AI mode (PipCommander): one message, one classification.
    if config.AI_INTENT_MODE:
        await _process_ai_intent(msg, sig_id)
        return

    # Sticker → immediate entry
    if msg.sticker:
        await _handle_canal1_sticker(msg)
        return

    text = msg.text or ""

    # Management message (reply to a signal)
    if msg.reply_to and msg.reply_to.reply_to_msg_id:
        reply_id = msg.reply_to.reply_to_msg_id
        sig = state.get("canal1", reply_id) or state.get("canal2", reply_id)
        if sig and sig.status == "open":
            # Gemini with trade context (direction, P&L, positions, etc.)
            cl = await classify_async(text, signal=sig)
            await _execute_action(sig, cl, raw_text=text)
        else:
            journal.event(sig_id, "msg_dropped",
                          reason="reply_to_unknown_signal",
                          reply_to_msg_id=reply_id,
                          text_preview=(text or "")[:120].replace("\n", " | "))
        return

    # Text with TP/SL that follows the sticker
    if is_canal1_signal_text(text):
        await _handle_canal1_text(msg, text)
    else:
        # B3 (Batch B): detect if STRICT rejects text that LOOSE would have
        # accepted. Without this, tightening the is_canal1_signal_text filter
        # (commit d4bf1a6 — closed the canal1_19778 bug) is invisible in logs.
        # We want to:
        #   1) Confirm STRICT blocks chatter as expected.
        #   2) Immediately detect if STRICT blocks a real signal
        #      (filter regression — the regex would need adjusting).
        try:
            cmp = _strict_vs_loose_canal1_filter(text)
            if cmp["strict_blocked_loose_signal"]:
                journal.anomaly(sig_id, "channel_msg", "info",
                                "canal1 STRICT filter rejected text that "
                                "LOOSE accepted — check that it isn't a real "
                                "signal in a different format",
                                text_preview=text[:200].replace("\n", " | "))
        except Exception:
            pass

        # Standalone canal1 text that is NOT a signal: chatter ("Gold crazy today")
        # or management without a reply ("close in profits"). Previously it was
        # always discarded — management orders sent without replying to the signal
        # were lost. Now it's classified and, if the target is unambiguous,
        # applied (see _handle_canal1_standalone).
        await _handle_canal1_standalone(msg, text, sig_id)


@client.on(events.NewMessage(chats=[config.CANAL_1_ID]))
async def canal1_new(event):
    _msg_diag(event.message, "canal1", "new")
    await _process_canal1_new(event.message)


async def _process_canal1_edit(msg):
    """Processes MessageEdited for canal1.

    Previously canal1 had NO edit handler (only canal2 did). If the provider
    edited a signal's text to correct TPs/SL, we'd miss the change and the MT5
    position kept the old levels. That's exactly the kind of silent failure
    Batch B covers — the bot doesn't learn the levels changed and only reacts
    to the old SL/TP.

    Behavior:
      1. Only if the msg_id belongs to a live canal1 signal/alias.
      2. Re-parse the edited text.
      3. _diff_canal1_edit decides whether there was a material change.
      4. If so → emit a warning anomaly (no auto-apply: changing SL/TP remotely
         in MT5 without user confirmation is risky; the provider may have made
         a typo). The operator decides in MT5.
    """
    sig = state.get("canal1", msg.id)
    if sig is None or sig.status != "open":
        return

    text = msg.text or msg.message or ""
    if not text:
        return

    # Telethon dedup: it sometimes re-emits the same edit
    if _edit_already_seen("canal1", msg):
        return

    parsed = parse_canal1_text(text)
    diff = _diff_canal1_edit(sig, parsed)

    sig_id = _sig_id(sig)
    journal.event(sig_id, "canal1_text_edited",
                  source_msg_id=msg.id,
                  material_change=diff["material_change"],
                  sl_changed=diff["sl_changed"],
                  tps_changed=diff["tps_changed"],
                  direction_changed=diff["direction_changed"],
                  range_changed=diff["range_changed"],
                  text_preview=text[:250].replace("\n", " | "))

    if not diff["material_change"]:
        return

    # Material change → anomaly + rich notify (the MT5 position still has the
    # OLD levels, so the operator must decide whether to readjust)
    severity = "critical" if diff["direction_changed"] else "warning"
    journal.anomaly(sig_id, "channel_msg", severity,
                    "canal1 edited the signal message — levels changed after "
                    "entry, MT5 is NOT updated automatically",
                    source_msg_id=msg.id,
                    previous=diff["previous"], new=diff["new"],
                    sl_changed=diff["sl_changed"],
                    tps_changed=diff["tps_changed"],
                    direction_changed=diff["direction_changed"])

    # Rich notify: human context about what changed and what to do
    changes = []
    if diff["sl_changed"]:
        changes.append(f"SL: {diff['previous']['sl']} → {diff['new']['sl']}")
    if diff["tps_changed"]:
        changes.append(
            f"TPs: {diff['previous']['tps']} → {diff['new']['tps']}")
    if diff["direction_changed"]:
        changes.append(
            f"⚠ DIRECTION: {diff['previous']['direction']} → "
            f"{diff['new']['direction']} (review URGENTLY)")
    if diff["range_changed"]:
        prev_rng = (diff["previous"]["range_low"],
                    diff["previous"]["range_high"])
        changes.append(
            f"Range: {prev_rng} → {diff['new']['range']}")

    try:
        asyncio.create_task(notify(
            f"📝 Channel 1: signal message edit {sig_id}\n"
            f"\n"
            f"Changes: \n  • " + "\n  • ".join(changes) + "\n"
            f"\n"
            f"The MT5 position has NOT been updated automatically.\n"
            f"Review ticket #{sig.market_ticket} and adjust if appropriate."
        ))
    except Exception:
        pass


@_on_edited_message(*([] if config.AI_INTENT_MODE else [config.CANAL_1_ID]))
async def canal1_edit(event):
    _msg_diag(event.message, "canal1", "edit")
    await _process_canal1_edit(event.message)


@_on_deleted_message(*(c.chat_id for c in config.CHANNELS if c.enabled))
async def channel_message_deleted(event):
    """The channel deletes a message we already processed.

    Previously the bot had no idea — if the provider retracted a signal
    (deleting the original message) we kept the open position with no alert.
    Now we classify the impact and notify according to severity.

    Telethon notes:
      - event.deleted_ids: list of ints (deleted msg_ids).
      - event.chat_id: chat ID. Telethon sometimes can't resolve the channel
        from deleted_ids, so we check BOTH channels for each id.
    """
    try:
        chat_id = event.chat_id
    except Exception:
        chat_id = None

    # Determine the channel by chat_id, falling back to checking all
    candidate_channels = []
    spec = config.channel_by_id(chat_id) if chat_id else None
    if spec:
        candidate_channels = [spec.name]
    else:
        # Telethon sometimes doesn't resolve it correctly, so try every channel
        candidate_channels = config.channel_names()

    for msg_id in (event.deleted_ids or []):
        impact = None
        impact_channel = None
        for ch in candidate_channels:
            cand = _classify_deleted_msg_impact(ch, msg_id, state)
            if cand["kind"] != "unknown":
                impact = cand
                impact_channel = ch
                break
        if impact is None:
            # Deleted channel message we did NOT process — chatter, info, or a
            # pre-bot message. Only log it with low detail (no anomaly).
            journal.event(f"{candidate_channels[0]}_{msg_id}",
                          "channel_msg_deleted",
                          chat_id=chat_id, kind="unknown")
            continue

        sig_id = impact["sig_id"]
        kind = impact["kind"]
        journal.event(sig_id, "channel_msg_deleted",
                      chat_id=chat_id, kind=kind, msg_id=msg_id,
                      channel=impact_channel)

        if kind == "signal_open":
            # CRITICAL: the provider retracted a signal with a live position
            journal.anomaly(sig_id, "channel_msg", "critical",
                            "channel deleted the message of a signal with an "
                            "OPEN position — provider retracted the trade, "
                            "MT5 still has the live position",
                            msg_id=msg_id, channel=impact_channel)
        elif kind == "signal_closed":
            # Historical, not urgent, but still recorded in the journal
            journal.anomaly(sig_id, "channel_msg", "info",
                            "channel deleted the message of an already "
                            "closed signal — informational only",
                            msg_id=msg_id, channel=impact_channel)
        elif kind == "management":
            # They deleted a management message we already applied — they may be
            # correcting something. Warning so we review the context.
            journal.anomaly(sig_id, "channel_msg", "warning",
                            "channel deleted a signal message (alias) — "
                            "may be a management correction",
                            msg_id=msg_id, channel=impact_channel)


async def _handle_canal1_sticker(msg):
    sticker_id = msg.sticker.id
    sig_id = f"canal1_{msg.id}"

    if sticker_id == config.CANAL1_BUY_STICKER_ID:
        direction = "BUY"
    elif sticker_id == config.CANAL1_SELL_STICKER_ID:
        direction = "SELL"
    else:
        # Sticker isn't one of the configured BUY/SELL IDs. Previously it was
        # only printed to the console and the event was lost — no trace in the
        # journal, making it impossible to diagnose later "why this trade didn't
        # open" (seen in the 2026-05-06 session). We now log it so new sticker
        # variants can be detected.
        print(f"[Channel1] Unknown sticker ID={sticker_id} (msg={msg.id})")
        print(f"         → If BUY:  add CANAL1_BUY_STICKER_ID={sticker_id} to .env")
        print(f"         → If SELL: add CANAL1_SELL_STICKER_ID={sticker_id} to .env")
        journal.event(sig_id, "sticker_unknown",
                      sticker_id=sticker_id,
                      configured_buy=config.CANAL1_BUY_STICKER_ID,
                      configured_sell=config.CANAL1_SELL_STICKER_ID,
                      tg_ts=msg.date.isoformat(timespec="seconds") if msg.date else None)
        # Notify the user so they can add the sticker to .env if it corresponds
        # to a new entry — otherwise signals are lost silently.
        try:
            asyncio.create_task(notify(
                f"⚠ Channel 1: unknown sticker (ID={sticker_id}).\n"
                f"If it was a BUY/SELL entry, add the ID to .env "
                f"as CANAL1_BUY_STICKER_ID or CANAL1_SELL_STICKER_ID."
            ))
        except Exception:
            pass
        return

    # ── FILTER: RE-ENTER doesn't apply to stickers (nor does HIGH RISK) ──
    skip, reason = strategies.should_skip_signal("", direction, "canal1")
    if skip:
        print(f"\n[Channel1] ❌ SIGNAL IGNORED ({direction}, msg={msg.id}): {reason}")
        return

    # ── POST-SL for Channel 1 ──
    max_tp_idx = strategies.max_tp_index_for_signal("canal1")

    print(f"\n[Channel1] Sticker {direction} (msg={msg.id})"
          f"{f' [post-SL: TP cap idx {max_tp_idx}]' if max_tp_idx is not None else ''}")

    # ── JOURNAL: signal_received before the fill ──
    sig_id_pre = f"canal1_{msg.id}"
    signal_received_utc = datetime.utcnow()
    # tg_to_bot_ms: see canal2_new above for the explanation
    tg_to_bot_ms = None
    if msg.date:
        tg_naive = msg.date.replace(tzinfo=None)
        tg_to_bot_ms = int((signal_received_utc - tg_naive).total_seconds() * 1000)
        if tg_to_bot_ms > 10000:
            print(f"[Channel1] ⚠ high tg→bot delay: {tg_to_bot_ms}ms "
                  f"(msg.date={msg.date}). Possible Telethon reconnection.")
    journal.event(sig_id_pre, "signal_received",
                  channel="canal1", direction=direction,
                  trigger="sticker", sticker_id=sticker_id,
                  tg_ts=msg.date.isoformat(timespec="seconds") if msg.date else None,
                  tg_to_bot_ms=tg_to_bot_ms)

    # Market context on entry — see the comment in canal2_new.
    ctx = await _run(compute_market_context, config.MT5_SYMBOL)
    if ctx:
        journal.event(sig_id_pre, "market_context", **ctx)

    magic = config.magic_for("canal1")
    # A single MT5 call returning (ticket, fill_price) — saves an extra round-trip
    result = await _run(executor.open_market_with_fill, direction, config.LOT_SIZE,
                        None, None, f"c1_{msg.id}", magic)
    if not result:
        journal.event(sig_id_pre, "market_fill_failed",
                      reason="executor.open_market returned None")
        journal.anomaly(sig_id_pre, "fill", "critical",
                        "executor.open_market returned None — sticker "
                        "received but the bot did not open a position",
                        channel="canal1", direction=direction)
        return
    ticket, fill_price = result

    market_filled_utc = datetime.utcnow()
    fill_latency_ms = int((market_filled_utc - signal_received_utc).total_seconds() * 1000)
    tick_ctx = await _run(executor.current_tick_safe)
    journal.event(sig_id_pre, "market_filled",
                  ticket=ticket, price=fill_price, latency_ms=fill_latency_ms,
                  bid=tick_ctx.get("bid") if tick_ctx else None,
                  ask=tick_ctx.get("ask") if tick_ctx else None,
                  spread=tick_ctx.get("spread") if tick_ctx else None)

    sig = Signal(
        channel="canal1",
        message_id=msg.id,
        direction=direction,
        market_ticket=ticket,
        market_fill_price=fill_price,
        max_tp_index=max_tp_idx,
        time_stop_at=strategies.time_stop_for_signal(datetime.utcnow()),
        adverse_action=config.STRATEGY_C1_ADVERSE_ACTION,
    )
    state.add(sig)
    journal.begin_trade(
        _sig_id(sig),
        channel="canal1",
        direction=direction,
        signal_received_utc=signal_received_utc.isoformat(timespec="milliseconds"),
        market_filled_utc=market_filled_utc.isoformat(timespec="milliseconds"),
        fill_latency_ms=fill_latency_ms,
        market_entry_price=fill_price,
        adverse_action=config.STRATEGY_C1_ADVERSE_ACTION,
    )
    _log_strategy_snapshot(
        sig,
        num_entries=config.STRATEGY_C1_NUM_ENTRIES,
        time_stop_min=config.STRATEGY_C1_TIME_STOP_MIN,
    )
    # Open extra market positions (scale_out mode, or legacy double market).
    await _open_extra_legs(sig, msg.id)
    print(f"[Channel1] Market open, waiting for text with TP/SL...")


def _should_accept_canal1_text(sig, now=None) -> bool:
    """Decides whether Channel 1 text should be associated with the open sticker.

    Rules:
      - sig None: reject (no open signal).
      - sig WITHOUT TPs: ALWAYS accept, regardless of the timestamp. This covers:
          * Channel 1 taking more than 5min to send the text.
          * After a bot restart, signal.timestamp = MT5 position.time
            (which may be hours old). Without this exception, text arriving
            after the restart was rejected and the position was left naked
            without TPs/SL (seen in the 2026-05-06 session, canal1_19439).
      - sig WITH TPs: apply the 5min cutoff. Additional text for a live signal
        may update TPs/SL if it arrives soon, but if it arrives very late it's
        probably old Channel 1 text wrongly associated with a more recent sticker
        (e.g. when picking up history at startup).

    Pure function (no side effects) so it can be tested without mocking the
    entire listener.
    """
    if sig is None:
        return False
    if not sig.tps:
        return True
    if now is None:
        now = datetime.utcnow()
    cutoff = now - timedelta(minutes=5)
    return sig.timestamp >= cutoff


async def _open_canal1_from_text(msg, parsed: dict):
    """Opens a Channel 1 market order from a TEXT message (with no prior sticker).

    Case: the sticker didn't reach the bot (Telethon rate-limit, reconnection,
    first message after a restart, etc.) but the text did. The Channel 1 text
    contains direction + range + TPs + SL — enough info to open the position
    without waiting for the sticker.

    Real cases lost before this fix:
      - 2026-05-08 session: canal1_19511, 19515, 19521, 19531
      - 2026-05-12 session: canal1_19574

    Returns the created Signal (registered in state), or None if it couldn't be
    created (strategy filter, executor failure, etc.). The caller continues its
    normal flow with sig=None and the text is rejected with the usual defensive
    log ("no_open_canal1_signal").
    """
    direction = parsed.get("direction")
    if direction not in ("BUY", "SELL"):
        return None

    sig_id_pre = f"canal1_{msg.id}"

    # ── GUARD: the text must carry LEVELS, not just a direction ─────────────
    # A real entry carries TPs (or a range to derive them from). Without levels
    # it's a comment, not a signal — opening a market here leaves a naked position.
    # Defense in depth after is_canal1_signal_text (canal1_19778 bug,
    # 2026-05-19: the bot opened 4 positions on a "GOLD UPDATE" and never set
    # their SL → −$129 when closed manually).
    if not parsed.get("tps") and not parsed.get("range"):
        print(f"[Channel1] ❌ TEXT-only without levels — NOT opening (msg={msg.id})")
        journal.event(sig_id_pre, "signal_skipped",
                      reason="text_only_sin_niveles_no_es_senal",
                      trigger="text_only", direction=direction,
                      parsed_keys=sorted(parsed.keys()))
        return None

    # ── FILTER: RE-ENTER doesn't apply to text-only (nor does HIGH RISK) ──
    skip, reason = strategies.should_skip_signal("", direction, "canal1")
    if skip:
        print(f"\n[Channel1] ❌ TEXT IGNORED ({direction}, msg={msg.id}): {reason}")
        journal.event(sig_id_pre, "signal_skipped",
                      reason=reason, trigger="text_only", direction=direction)
        return None

    # ── POST-SL for Channel 1 ──
    max_tp_idx = strategies.max_tp_index_for_signal("canal1")

    print(f"\n[Channel1] Text-only {direction} (msg={msg.id}, sticker didn't arrive)"
          f"{f' [post-SL: TP cap idx {max_tp_idx}]' if max_tp_idx is not None else ''}")

    # ── JOURNAL: signal_received before the fill ──
    signal_received_utc = datetime.utcnow()
    tg_to_bot_ms = None
    if msg.date:
        tg_naive = msg.date.replace(tzinfo=None)
        tg_to_bot_ms = int((signal_received_utc - tg_naive).total_seconds() * 1000)
        if tg_to_bot_ms > 10000:
            print(f"[Channel1] ⚠ high tg→bot delay: {tg_to_bot_ms}ms "
                  f"(msg.date={msg.date}). Possible Telethon reconnection.")
    journal.event(sig_id_pre, "signal_received",
                  channel="canal1", direction=direction,
                  trigger="text_only",
                  tg_ts=msg.date.isoformat(timespec="seconds") if msg.date else None,
                  tg_to_bot_ms=tg_to_bot_ms)

    # Market context on entry — see the comment in canal2_new.
    ctx = await _run(compute_market_context, config.MT5_SYMBOL)
    if ctx:
        journal.event(sig_id_pre, "market_context", **ctx)

    magic = config.magic_for("canal1")
    result = await _run(executor.open_market_with_fill, direction, config.LOT_SIZE,
                        None, None, f"c1_{msg.id}", magic)
    if not result:
        journal.event(sig_id_pre, "market_fill_failed",
                      reason="executor.open_market returned None (text-only path)")
        journal.anomaly(sig_id_pre, "fill", "critical",
                        "executor.open_market returned None on the canal1 "
                        "text-only path",
                        channel="canal1", direction=direction)
        return None
    ticket, fill_price = result

    market_filled_utc = datetime.utcnow()
    fill_latency_ms = int((market_filled_utc - signal_received_utc).total_seconds() * 1000)
    tick_ctx = await _run(executor.current_tick_safe)
    journal.event(sig_id_pre, "market_filled",
                  ticket=ticket, price=fill_price, latency_ms=fill_latency_ms,
                  bid=tick_ctx.get("bid") if tick_ctx else None,
                  ask=tick_ctx.get("ask") if tick_ctx else None,
                  spread=tick_ctx.get("spread") if tick_ctx else None)

    sig = Signal(
        channel="canal1",
        message_id=msg.id,
        direction=direction,
        market_ticket=ticket,
        market_fill_price=fill_price,
        max_tp_index=max_tp_idx,
        time_stop_at=strategies.time_stop_for_signal(datetime.utcnow()),
        adverse_action=config.STRATEGY_C1_ADVERSE_ACTION,
    )
    state.add(sig)
    journal.begin_trade(
        _sig_id(sig),
        channel="canal1",
        direction=direction,
        signal_received_utc=signal_received_utc.isoformat(timespec="milliseconds"),
        market_filled_utc=market_filled_utc.isoformat(timespec="milliseconds"),
        fill_latency_ms=fill_latency_ms,
        market_entry_price=fill_price,
        adverse_action=config.STRATEGY_C1_ADVERSE_ACTION,
        trigger="text_only",
    )
    _log_strategy_snapshot(
        sig,
        num_entries=config.STRATEGY_C1_NUM_ENTRIES,
        time_stop_min=config.STRATEGY_C1_TIME_STOP_MIN,
    )
    # Open extra market positions (scale_out mode, or legacy double market).
    await _open_extra_legs(sig, msg.id)
    print(f"[Channel1] Market opened from text-only (no sticker), applying TPs/SL...")

    # Notify the user that this happened (it may indicate a problem with sticker
    # reception that's worth investigating).
    try:
        asyncio.create_task(notify(
            f"ℹ️ Channel 1: signal opened from TEXT without a prior sticker\n"
            f"\n"
            f"Direction: {direction}\n"
            f"MT5 ticket: #{ticket}\n"
            f"Entry: {fill_price}\n"
            f"\n"
            f"The sticker didn't reach the bot (rate-limit, reconnection, etc.).\n"
            f"The text contained all the info so it opened anyway.\n"
            f"Verify in MT5."
        ))
    except Exception:
        pass

    return sig


async def _handle_canal1_text(msg, text: str):
    sig = state.latest_open("canal1")
    msg_sig_id = f"canal1_{msg.id}"

    # ── NEW: text-only rescue when there is no open sticker ───────────────
    # Real cases (2026-05-08 and 2026-05-12 sessions): the sticker didn't reach
    # the bot but the text did. Previously the bot rejected with
    # "no_open_canal1_signal" and the signal was lost. Now, if the text carries
    # a valid direction, we open a market order from the text itself.
    if sig is None:
        parsed_pre = parse_canal1_text(text)
        if parsed_pre.get("direction") in ("BUY", "SELL"):
            sig = await _open_canal1_from_text(msg, parsed_pre)
            # If _open_canal1_from_text failed (filter, executor), sig remains
            # None and is rejected below with the usual defensive log.

    # ── Defensive logging: why we rejected the text (if we reject it) ─────
    # 2026-05-07 session: canal1_19484 and canal1_19498 were left NAKED because
    # the Channel 1 text (a different msg_id from the sticker) wasn't applied.
    # Without this log we couldn't tell whether it was the cutoff,
    # latest_open=None, or the parser filter. Now we leave an explicit trace
    # in the journal.
    if not _should_accept_canal1_text(sig):
        if sig is None:
            reason = "no_open_canal1_signal"
            extra = {}
        elif sig.tps:
            elapsed_s = (datetime.utcnow() - sig.timestamp).total_seconds()
            reason = "linked_signal_already_has_tps_and_old"
            extra = {
                "linked_signal_id": _sig_id(sig),
                "linked_n_tps": len(sig.tps),
                "linked_elapsed_s": round(elapsed_s, 1),
            }
        else:
            reason = "rejected_by_should_accept_unknown"
            extra = {"linked_signal_id": _sig_id(sig) if sig else None}
        journal.event(msg_sig_id, "canal1_text_rejected",
                      reason=reason,
                      text_preview=text[:250].replace("\n", " | "),
                      **extra)
        print(f"[Channel1] Text rejected msg={msg.id}: {reason}")
        return

    # ── CRITICAL ALIAS ─────────────────────────────────────────────────────
    # In Channel 1, all later management messages (photos with captions like
    # "TP1 HIT, Move SL to BE", "Close all", etc.) are REPLIES to this TEXT
    # message (msg.id), NOT to the original sticker.
    state.alias(sig, msg.id)
    sig_id = _sig_id(sig)
    print(f"[Channel1] Alias registered: msg.id {msg.id} → sticker signal #{sig.message_id}")

    # Log that we ARE processing the text. If tps_arrived/sl_arrived don't appear
    # after this, the problem is in the parser or in _update_signal_from_parsed
    # (not in _handle_canal1_text). Critical for future diagnosis of bugs like
    # the canal1_19498 one (2026-05-07).
    journal.event(sig_id, "canal1_text_processing",
                  source_msg_id=msg.id,
                  text_preview=text[:250].replace("\n", " | "))

    parsed = parse_canal1_text(text)

    # If the parser didn't extract tps/sl from the channel text, there's a parser
    # bug for this particular format. Log before applying so we have exact
    # evidence of the text and what the parser extracted.
    if "tps" not in parsed or "sl" not in parsed:
        journal.event(sig_id, "canal1_parser_incomplete",
                      parsed_keys=list(parsed.keys()),
                      has_tps="tps" in parsed,
                      has_sl="sl" in parsed,
                      text_preview=text[:300].replace("\n", " | "))

    # ── Channel 1 routing ──────────────────────────────────────────────────
    sig.target_tp_index = (config.STRATEGY_C1_TARGET_TP_INDEX
                           if config.STRATEGY_C1_TARGET_TP_INDEX >= 0 else None)
    sig.entry_mode = config.STRATEGY_C1_ENTRY_MODE if "range" in parsed else "market_only"
    sig.be_at_tp_index = (config.STRATEGY_C1_BE_TP_INDEX
                          if config.STRATEGY_C1_BE_TP_INDEX >= 0 else None)
    if config.STRATEGY_C1_TIME_STOP_MIN > 0:
        sig.time_stop_at = sig.timestamp + timedelta(
            minutes=config.STRATEGY_C1_TIME_STOP_MIN
        )

    print(f"[Channel1] Signal text {sig.message_id}: {list(parsed.keys())} | "
          f"entry_mode={sig.entry_mode} target_tp_idx={sig.target_tp_index} "
          f"time_stop={sig.time_stop_at}")
    _log_strategy_snapshot(
        sig,
        num_entries=config.STRATEGY_C1_NUM_ENTRIES,
        time_stop_min=config.STRATEGY_C1_TIME_STOP_MIN,
    )
    _tg_ts = msg.date.isoformat(timespec="seconds") if msg.date else None
    await _update_signal_from_parsed(sig, parsed, tg_ts=_tg_ts)
    logger.log_signal(sig, parsed)

    # ── POST-PROCESSING DEFENSE ──────────────────────────────────────────
    # If after processing the text the signal still has NO tps and NO sl, the
    # position is NAKED in MT5 without protection. Critical bug — send an URGENT
    # notification to the user for immediate manual action. 2026-05-07 session:
    # canal1_19484 and canal1_19498 were left like that with no bot warning.
    if not sig.tps and not sig.sl:
        print(f"[Channel1] 🚨 NAKED after processing text — signal {sig_id} "
              f"with no TPs or SL, ticket={sig.market_ticket}")
        journal.event(sig_id, "canal1_text_processed_but_naked",
                      parsed_keys=list(parsed.keys()),
                      ticket=sig.market_ticket,
                      text_preview=text[:250].replace("\n", " | "))
        # Migrated to anomaly() — _notify_critical triggers the Telegram
        # alert automatically (plan item T3).
        journal.anomaly(sig_id, "naked", "critical",
                        "canal1 text processed but parser extracted no "
                        "TPs/SL — open position without protection",
                        ticket=sig.market_ticket,
                        direction=sig.direction,
                        entry=sig.market_fill_price,
                        parsed_keys=list(parsed.keys()),
                        text_preview=text[:250].replace("\n", " | "))


# ─── Simulation helper: generates ready-to-copy text blocks ─────────────────
#
# Trigger: message in TEST_CHANNEL starting with "(c1)", "(c2)", "[c1]" or
# "[c2]" (case-insensitive) and containing BUY or SELL.
#
# The bot reads the current XAUUSD price via MT5, builds a ±1.5 range around
# the mid, calculates TPs/SL with the channel's calibrated pattern, and replies
# with ready-to-copy-paste text blocks. It does NOT open any order.

import re as _re_helper

# Accepts "(c1) buy", "[c1] buy" and also "c1 buy" without brackets.
# Previously it only accepted brackets — logs showed "c2 buy" as ignored even
# though it was a valid trigger for the simulation helper.
# NOTE: does NOT capture "/c1 buy" (that's the /c1 prefix branch below).
_SIM_PREFIX = _re_helper.compile(
    r"^\s*[\(\[]?\s*c([12])\s*[\)\]]?\s+",
    _re_helper.IGNORECASE,
)


async def _maybe_handle_sim_helper(event, text: str) -> bool:
    """If the message is a simulation trigger, reply with data and return True.
    Otherwise return False so normal test-channel routing continues.

    Optional modifiers after BUY/SELL to test the 3 layered cases:
      • (none)            → case A (in-range): range centered on current price.
      • adverse / adv / a → case C: SHIFTED range so the market order ends up
                            outside the range in the adverse direction. Lets us
                            test the `rescue_market` branch when price moves.
      • favor / fav / f   → case B: SHIFTED range so the market order ends up
                            outside the range but in profit (DCAs as pullback
                            averaging).
    """
    m = _SIM_PREFIX.match(text)
    if not m:
        return False
    canal_num = m.group(1)
    body = text[m.end():].strip().upper()

    # Detect direction
    if "BUY" in body:
        direction = "BUY"
    elif "SELL" in body:
        direction = "SELL"
    else:
        await event.respond(
            "Sim helper: specify BUY or SELL. E.g. `(c2) buy`, "
            "`(c2) buy adverse`, `(c1) sell favor`."
        )
        return True

    # Detect the layered scenario (standalone word, not part of another)
    tokens = set(_re_helper.findall(r"\b[A-Z]+\b", body))
    if tokens & {"ADVERSE", "ADV", "A"}:
        scenario = "adverse"
    elif tokens & {"FAVOR", "FAV", "F"}:
        scenario = "favor"
    else:
        scenario = "inrange"

    return await _send_sim_data(event, canal_num, direction, scenario)


# REALISTIC Channel 2 offsets calibrated on 490 signals (2026):
#   Range width = 4 pts (median, p25-p75 all at 4)
#   TPs (median from entry): +3, +5, +7, +9, +14 (TP5 appears in 99.8% of signals)
#   SL = opposite extreme ±4 (median=4, p75=5)
#
# These differ from the parser's _TP_OFFSETS=(2,4,6,8), which is deliberately
# CONSERVATIVE for use as a production fallback. Here we want
# mimic what the channel typically publishes.
_SIM_RANGE_HALF = 2.0                  # mid ±2 → width 4
_SIM_TP_OFFSETS = (3, 5, 7, 9, 14)
_SIM_SL_OFFSET  = 4
# Range shift distance used to force cases B/C (range width = 4;
# shifting +4 leaves the near edge $2 away from the current price, outside
# the ±$1 tolerance of _handle_range_arrival_safety).
_SIM_SCENARIO_SHIFT = 4.0


def _sim_range_for_scenario(direction: str, mid: float, scenario: str
                            ) -> tuple[float, float]:
    """Returns (range_low, range_high) shifted according to the scenario.

    So the A/B/C classifier comes out as intended when the range arrives:
      • inrange → range centered on mid → entry IN range  → case A.
      • favor   → range shifted so mid ends up on the FAVORABLE side of
                  the range (BUY: range BELOW, mid ABOVE → entry > hi → favor).
      • adverse → range shifted so mid ends up on the ADVERSE side
                  (BUY: range ABOVE, mid BELOW → entry < lo → adverse).
    """
    half = _SIM_RANGE_HALF
    shift = _SIM_SCENARIO_SHIFT

    if direction == "BUY":
        # favor: range below the price (mid > range_high)
        # adverse: range above the price (mid < range_low)
        center_offset = {"inrange": 0.0, "favor": -shift, "adverse": +shift}[scenario]
    else:  # SELL
        # favor: range above the price (mid < range_low)
        # adverse: range below the price (mid > range_high)
        center_offset = {"inrange": 0.0, "favor": +shift, "adverse": -shift}[scenario]

    center = mid + center_offset
    return round(center - half, 2), round(center + half, 2)


async def _send_sim_data(event, canal_num: str, direction: str,
                         scenario: str = "inrange") -> bool:
    # Current price from MT5 (read-only, no order)
    try:
        tick = await _run(executor.current_tick)
    except Exception as e:
        await event.respond(f"Sim helper: could not read price from MT5: {e}")
        return True

    mid = tick["mid"]
    range_low, range_high = _sim_range_for_scenario(direction, mid, scenario)

    if direction == "BUY":
        entry = range_high
        tps = [round(entry + off, 2) for off in _SIM_TP_OFFSETS]
        sl  = round(range_low - _SIM_SL_OFFSET, 2)
        # In the real channel the BUY range is written high-low (e.g. "4703-4698")
        range_str = f"{range_high:.2f}-{range_low:.2f}"
    else:  # SELL
        entry = range_low
        tps = [round(entry - off, 2) for off in _SIM_TP_OFFSETS]
        sl  = round(range_high + _SIM_SL_OFFSET, 2)
        # In the real channel the SELL range is written low-high (e.g. "4720-4725")
        range_str = f"{range_low:.2f}-{range_high:.2f}"

    tps_block = "\n".join(f"TP{i+1} {tp:.2f}" for i, tp in enumerate(tps))

    # Informative label for the layered scenario being tested
    scenario_label = {
        "inrange": "🅰️ Case A (in-range) — normal flow, market inside the range",
        "favor":   "🅱️ Case B (favor) — market OUTSIDE the range but in our favor; "
                   "DCAs stay on the adverse side in case price pulls back",
        "adverse": "🆘 Case C (adverse) — market OUTSIDE the range against us; "
                   "it will try `rescue_market` IF price keeps moving "
                   "adversely between the entry and the range edit",
    }[scenario]

    if canal_num == "1":
        block_c1 = (
            f"{direction} GOLD NOW  {range_str}\n"
            f"{tps_block}\n"
            f"SL {sl:.2f}"
        )
        reply = (
            f"**SIM Channel 1** | bid={tick['bid']:.2f} ask={tick['ask']:.2f} | "
            f"scenario={scenario}\n\n"
            f"{scenario_label}\n\n"
            f"You need the {direction} sticker from the real channel to trigger the "
            f"market. Alternative with the `/c1` prefix:\n\n"
            f"```\n/c1 {block_c1}\n```\n\n"
            f"Or the clean block to paste after the real sticker:\n\n"
            f"```\n{block_c1}\n```"
        )
    else:  # Channel 2 — real flow: NEW → EDIT (range) → REPLY (TP1+SL)
        block_entry = f"XAU USD {direction} NOW"
        block_edit = f"{block_entry}\n\n{range_str}"
        block_reply = f"TP1 {tps[0]:.2f}\n\nSL {sl:.2f}"
        # Informational block with all TPs (TP2-TP5 are usually added later by
        # the channel in additional edits/replies — useful for your reference)
        all_tps_info = " | ".join(f"TP{i+1}={tp:.2f}" for i, tp in enumerate(tps))
        reply = (
            f"**SIM Channel 2** | bid={tick['bid']:.2f} ask={tick['ask']:.2f} | "
            f"scenario={scenario}\n\n"
            f"{scenario_label}\n\n"
            f"**Step 1** — send this message (triggers the market order):\n\n"
            f"```\n{block_entry}\n```\n\n"
            f"**Step 2** — EDIT that same message, adding the range:\n\n"
            f"```\n{block_edit}\n```\n\n"
            f"**Step 3** — REPLY to that message with TP1 and SL "
            f"(real channel format for protection):\n\n"
            f"```\n{block_reply}\n```\n\n"
            f"_Reference (all TPs in case you want to add them in edits "
            f"or additional replies):_ {all_tps_info}"
        )

    await event.respond(reply)
    return True


# ─── Active poller — bypass Telethon's updateChannelTooLong ──────────────────
#
# Diagnosis (2026-05-05): Channel 2 suffers exactly 60s batching in update
# delivery because Telegram sends updateChannelTooLong when the client has
# >N pending channel events. Telethon then calls channels.getChannelDifference
# and sleeps 60s between calls. Result:
#   • Channel 2 new messages: p50=12s, p90=43s, max=58s delay
#   • Channel 2 edits (range/TPs/SL): p50=63s, p90=133s, max=605s (10 min!)
#   • Channel 1 new messages: p50=1.3s, p90=1.7s — no problem
#
# Solution: an active poller that calls client.get_messages() every second for
# both channels. It detects new messages and edits directly, without going
# through Telethon's event mechanism. Resulting latency: ~1s.
#
# Telethon event handlers REMAIN active as fallback. Deduplication
# (_new_msg_already_seen + _edit_already_seen) guarantees whoever arrives first
# (the poller, almost always) processes the message, and the late one is a
# silent no-op.

_POLL_INTERVAL_S = 0.5   # seconds to sleep between poll cycles
_POLL_MSG_LIMIT  = 10    # last N messages to check per channel each cycle

# Poller state: (channel, msg_id) → edit_date of the last version seen.
# "UNSEEN" means the message hasn't been registered in the first scan yet.
# We use a sentinel instead of None to distinguish "not seen yet" from
# "seen and unedited" (edit_date=None is valid for unedited messages).
_POLLER_UNSEEN = object()
_poller_msg_state: dict[tuple, object] = {}  # (channel, msg_id) → edit_date


async def _poll_channel(channel_id: int, channel_name: str,
                        mode: str = "legacy"):
    """Fetches the latest channel messages and dispatches new ones and edits.

    Only dispatches what is genuinely new since the last poll:
      • msg not in _poller_msg_state  → dispatch new
      • msg in _poller_msg_state with a different edit_date → dispatch edit
      • msg seen and unchanged → no-op

    Global dedup (_new_msg_already_seen, _edit_already_seen) guarantees that
    if Telethon also fires the same event, it's discarded without work.
    """
    try:
        msgs = await client.get_messages(channel_id, limit=_POLL_MSG_LIMIT)
    except Exception as e:
        print(f"[Poller] Error get_messages {channel_name}: {e}")
        return

    for msg in reversed(msgs):  # oldest-first = natural chronological order
        key = (channel_name, msg.id)
        edit_date = msg.edit_date
        prev = _poller_msg_state.get(key, _POLLER_UNSEEN)

        if prev is _POLLER_UNSEEN:
            # First time we've seen this message from the poller.
            _poller_msg_state[key] = edit_date
            # CRITICAL FIX (2026-05-08 session): do NOT pre-mark via
            # _new_msg_already_seen here. Root-cause bug: pre-marking made
            # the _process_canal1_new handler (which has its own dedup check)
            # see the message already marked and return without processing it
            # -> the sticker was discarded. Seen in canal1_19510,
            # 19514, 19520, 19530 (2026-05-08 session): handler_entry was
            # logged but signal_received was never emitted.
            #
            # Now we always call the handler. Dedup against the Telethon event
            # handler happens INSIDE _process_canalN_new (the only place that
            # calls _new_msg_already_seen). That guarantees single-processing
            # without a race against the poller.
            _msg_diag(msg, channel_name, "poll_new")
            if mode == "shadow":
                journal.event(f"{channel_name}_{msg.id}", "shadow_message",
                              text_preview=(msg.message or "")[:200],
                              has_sticker=bool(msg.sticker))
            elif mode == "ai" and channel_name != "canal1":
                await _process_ai_intent(msg, f"{channel_name}_{msg.id}",
                                         channel=channel_name)
            elif channel_name == "canal2":
                await _process_canal2_new(msg, label="Channel2_poll")
            else:
                await _process_canal1_new(msg)

        elif edit_date != prev:
            # Message edited since the last poll
            _poller_msg_state[key] = edit_date
            if mode == "shadow":
                journal.event(f"{channel_name}_{msg.id}", "shadow_message_edit",
                              text_preview=(msg.message or "")[:200])
            elif mode == "ai" and channel_name != "canal1":
                # A message that already produced an open signal must not be
                # executed again just because it was edited (that could open a
                # duplicate position). Journal the edit and move on.
                existing = state.get(channel_name, msg.id)
                if existing is not None:
                    journal.event(f"{channel_name}_{msg.id}", "ai_edit_ignored",
                                  reason="signal already tracked",
                                  status=existing.status)
                else:
                    await _process_ai_intent(msg, f"{channel_name}_{msg.id}",
                                             channel=channel_name)
            elif channel_name == "canal2":
                _msg_diag(msg, channel_name, "poll_edit")
                await _process_canal2_edit(msg, label="Channel2_poll")
            # Channel 1 doesn't use edits for signals → no dispatch needed


async def poll_loop():
    """Active polling loop for Channel 1 and Channel 2.

    Runs alongside the Telethon event handlers (doesn't replace them).
    Fixes Channel 2's structural delay caused by updateChannelTooLong.

    Phase 1 — initial scan (no processing):
        Reads recent messages from both channels and marks them as "already
        seen" without dispatching them. This prevents the bot from re-processing
        active or historical signals on startup/restart. Edits are also marked
        as seen so previous signals' SL/TPs aren't re-applied.

    Phase 2 — active polling:
        Checks both channels every POLL_INTERVAL_S seconds. Only processes
        what is new since phase 1.
    """
    # Brief wait so Telethon can finish the session handshake
    await asyncio.sleep(4)

    # Every configured channel is polled. canal2 comes first historically;
    # order does not matter because the cycle polls them in parallel.
    watched = [(c.chat_id, c.name, c.mode) for c in config.CHANNELS if c.enabled]
    watched.sort(key=lambda item: 0 if item[1] == "canal2" else 1)

    # ── Phase 1: initial scan ───────────────────────────────────────────────
    print("[Poller] Initial scan — marking recent messages as seen...")
    for channel_id, channel_name, _mode in watched:
        try:
            msgs = await client.get_messages(channel_id, limit=_POLL_MSG_LIMIT)
            for msg in msgs:
                key = (channel_name, msg.id)
                _poller_msg_state[key] = msg.edit_date
                # Mark as "seen" in the global dedup sets
                _new_msg_already_seen(channel_name, msg.id)
                if msg.edit_date:
                    _edit_already_seen(channel_name, msg)
            print(f"[Poller] {channel_name}: {len(msgs)} messages marked "
                  f"(not processed — previous signals)")
        except Exception as e:
            print(f"[Poller] Error in initial scan {channel_name}: {e}")

    print(f"[Poller] Active. Polling every {_POLL_INTERVAL_S}s | "
          f"channels: {[c for _, c, _ in watched]} | limit={_POLL_MSG_LIMIT}")
    journal.event("bot", "poller_started",
                  interval_s=_POLL_INTERVAL_S,
                  msg_limit=_POLL_MSG_LIMIT,
                  channels=[c for _, c, _ in watched])

    # ── Phase 2: active polling ─────────────────────────────────────────────
    # Both channels are polled IN PARALLEL with asyncio.gather. This removes
    # the accumulated wait of sequential API calls (~150ms × N channels) and
    # reduces the effective cycle to sleep + max(RTT_canal1, RTT_canal2) instead
    # of sleep + RTT_canal1 + RTT_canal2. With 0.5s sleep: cycle ~0.65s, 185 calls/min.
    _poll_count = 0
    while True:
        await asyncio.sleep(_POLL_INTERVAL_S)
        await asyncio.gather(*[
            _poll_channel(channel_id, channel_name, mode)
            for channel_id, channel_name, mode in watched
        ])

        # Periodic cleanup of internal state (every 7200 polls ≈ 1 hour)
        # to prevent _poller_msg_state from growing without bound.
        _poll_count += 1
        if _poll_count % 7200 == 0:
            if len(_poller_msg_state) > 1000:
                # Discard the 500 oldest entries (dict is ordered in 3.7+)
                keys = list(_poller_msg_state.keys())
                for k in keys[:500]:
                    del _poller_msg_state[k]
                print(f"[Poller] State cleanup: {len(keys)} → {len(_poller_msg_state)}")


# ─── Test channel ─────────────────────────────────────────────────────────────
#
# Usage: create a private Telegram channel/group and put its ID in TEST_CHANNEL_ID
# in .env. The bot routes messages by content:
#
#   • Channel 1 BUY/SELL sticker           → Channel 1 flow (sticker)
#   • Text starting with "/c1 ..."         → Channel 1 flow (post-sticker text)
#   • Channel 2 entry text                 → Channel 2 flow (new signal)
#   • Channel 2 message edit               → Channel 2 flow (add TPs/SL)
#   • Reply to a signal                    → management action (BE, close, etc.)
#
# This lets you simulate any scenario by sending messages yourself.

if config.TEST_CHANNEL_ID:
    print(f"[Test] Test channel active: {config.TEST_CHANNEL_ID}")

    @client.on(events.NewMessage(chats=[config.TEST_CHANNEL_ID]))
    async def test_channel_new(event):
        # ContextVar: marks this whole async chain as TEST. Any
        # journal.event/begin_trade/finalize_trade triggered below will route to
        # trade_events_TEST.jsonl / trade_journal_TEST.csv instead of the
        # production files. asyncio.create_task copies the context, so
        # dca_monitor inherits the flag automatically.
        token = journal._test_context.set(True)
        try:
            msg  = event.message
            text = msg.text or ""

            # 0) SIMULATION helper: "(c1) buy" or "(c2) sell" →
            #    the bot reads the current XAUUSD price and replies with a
            #    formatted block ready to copy-paste as a real signal. Executes nothing.
            if await _maybe_handle_sim_helper(event, text):
                return

            # 1) Sticker → Channel 1
            if msg.sticker:
                await _handle_canal1_sticker(msg)
                return

            # 2) Reply → levels (Channel 2-format TP/SL) and/or management action.
            # We replicate the real Channel 2 flow (_process_canal2_new): first
            # parse levels and apply them if present, then classify for actions.
            # Without this, a "TP1 4750\nSL 4720" reply in the test channel only
            # triggered MOVE_SL_TO_PRICE and the TPs were never updated — the
            # tickets kept the predictor's provisional TPs.
            if msg.reply_to and msg.reply_to.reply_to_msg_id:
                reply_id = msg.reply_to.reply_to_msg_id
                sig = state.get("canal1", reply_id) or state.get("canal2", reply_id)
                if sig and sig.status == "open":
                    parsed_in_reply = parse_canal2(text)
                    _tg_ts = msg.date.isoformat(timespec="seconds") if msg.date else None
                    if parsed_in_reply.get("tps") or parsed_in_reply.get("sl"):
                        print(f"[Test] Reply with real levels: "
                              f"{[k for k in ('tps','sl') if k in parsed_in_reply]}")
                        await _update_signal_from_parsed(sig, parsed_in_reply, tg_ts=_tg_ts)
                    cl = await classify_async(text, signal=sig)
                    await _execute_action(sig, cl, raw_text=text, tg_ts=_tg_ts)
                return

            # 3) /c1 prefix → Channel 1 text (after a simulated sticker)
            if text.lower().startswith("/c1 "):
                body = text[4:]
                # pretend it's a Channel 1 text message
                msg.text = body
                await _handle_canal1_text(msg, body)
                return

            # 4) Channel 2 entry text
            if is_canal2_entry(text):
                await _process_canal2_new(msg, label="Test→Channel2")
                return

            print(f"[Test] Message ignored (doesn't match any format): {text[:60]}")
        finally:
            journal._test_context.reset(token)

    @client.on(events.MessageEdited(chats=[config.TEST_CHANNEL_ID]))
    async def test_channel_edit(event):
        # Same wrapper as test_channel_new — edits must also route journal
        # entries to the TEST files. Also, journal.is_test_signal() would already
        # be True for this signal because begin_trade fired under contextvar=True;
        # the extra contextvar covers edits that fire events for a signal not yet
        # marked (defense in depth).
        token = journal._test_context.set(True)
        try:
            await _process_canal2_edit(event.message, label="Test→Channel2")
        finally:
            journal._test_context.reset(token)
