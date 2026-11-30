"""
test_notifications.py — Tests the 3 kinds of user notification.

Usage:
    python tools/test_notifications.py

Sends via Telegram (to NOTIFY_CHAT_ID, default "me" = Saved Messages):
  1. Simple generic notification
  2. Time-stop notify (with a realistic fake signal)
  3. Ambiguous decision notify (with a fake signal + simulated Gemini classification)

Opens no real positions. Changes nothing in MT5.
"""

import asyncio
import sys
import os

# Add the project root directory to the path
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import config
import executor
from state import Signal
from telethon import TelegramClient
from datetime import datetime, timedelta


# ─── Realistic fake signal ───────────────────────────────────────────────────

def _make_fake_signal() -> Signal:
    """Builds a test Signal with plausible data."""
    sig = Signal(
        channel="canal2",
        message_id=99999,
        direction="BUY",
        timestamp=datetime.utcnow() - timedelta(minutes=67),
    )
    sig.market_ticket     = None          # no real ticket
    sig.market_fill_price = 4571.50
    sig.tps  = [4574.0, 4577.0, 4580.0, 4583.0, 4587.0]
    sig.sl   = 4562.0
    sig.be_armed = False
    sig.time_stop_at = datetime.utcnow() - timedelta(minutes=7)  # already expired
    sig.be_at_tp_index = 0
    sig.entry_mode = "intra_dca"
    sig.dca_tickets = []
    return sig


# ─── Notify 1: generic ───────────────────────────────────────────────────────

async def test_notify_generic(client, notify_fn):
    print("\n[TEST 1] Generic notification...")
    await notify_fn(
        "🔔 GENERIC NOTIFICATION TEST\n"
        "\n"
        "The bot can send you messages directly on Telegram.\n"
        "This is the channel that will receive:\n"
        "  • Time-stop alerts\n"
        "  • Ambiguous decisions (Gemini not confident)\n"
        "  • Future critical events\n"
        "\n"
        "If you see this message, generic notifications work ✅"
    )
    print("[TEST 1] Sent.")


# ─── Notify 2: time-stop ─────────────────────────────────────────────────────

async def test_notify_timestop(notify_fn):
    print("\n[TEST 2] Time-stop notify...")

    # Import the internal function from dca_monitor
    from dca_monitor import _notify_time_stop, _floating_pl_summary

    sig = _make_fake_signal()
    elapsed_min = (datetime.utcnow() - sig.timestamp).total_seconds() / 60

    # _notify_time_stop needs `notify` imported from listener.
    # Since we are outside the bot, temporarily monkey-patch it.
    import dca_monitor as _dm
    import listener as _ln
    _ln._notify_peer = None   # force re-resolution of the peer

    # Run the notification directly (no real signal in MT5)
    # Patch _floating_pl_summary to return fake data
    _real_fpl = _dm._floating_pl_summary

    def _fake_fpl(signal):
        return {
            "pl": -4.32,
            "n_open": 1,
            "avg_entry": 4571.50,
            "current_price": 4569.80,
            "lots_total": 0.01,
        }

    _dm._floating_pl_summary = _fake_fpl
    try:
        await _notify_time_stop(sig, elapsed_min)
        print("[TEST 2] Sent.")
    finally:
        _dm._floating_pl_summary = _real_fpl


# ─── Notify 3: ambiguous decision ────────────────────────────────────────────

async def test_notify_ambiguous(notify_fn):
    print("\n[TEST 3] Ambiguous decision notify...")

    from listener import notify_ambiguous_decision
    from state import TradeContext

    sig = _make_fake_signal()
    sig.market_ticket = 9999999   # fake ticket for build_context

    # Monkey-patch Signal.build_context to return fake data without MT5
    fake_ctx = TradeContext(
        channel="canal2",
        signal_id="canal2_99999",
        direction="BUY",
        entry_price=4571.50,
        tps=[4574.0, 4577.0, 4580.0, 4583.0, 4587.0],
        sl=4562.0,
        n_initial=1,
        n_open=1,
        open_tickets_pnl=[(9999999, -4.32)],
        floating_pnl_total=-4.32,
        elapsed_min=67.3,
        current_price=4569.80,
        be_armed=False,
    )

    original_bc = Signal.build_context
    Signal.build_context = lambda self: fake_ctx

    fake_classification = {
        "action": "MOVE_SL_TO_BE",
        "confidence": 0.62,
        "reasoning": "The trader says 'protect capital' but does not specify a price. "
                     "It could be BE or CLOSE_FIRST. Medium confidence.",
    }
    raw_text = (
        "Gold traders, the market is moving fast.\n"
        "Please protect your capital now.\n"
        "Move to breakeven if possible."
    )

    try:
        await notify_ambiguous_decision(sig, fake_classification, raw_text)
        print("[TEST 3] Sent.")
    finally:
        Signal.build_context = original_bc


# ─── Main ─────────────────────────────────────────────────────────────────────

async def main():
    print("=" * 55)
    print("  Notification Test")
    print("=" * 55)
    print(f"  Destino: NOTIFY_CHAT_ID = {config.NOTIFY_CHAT_ID!r}")
    print()

    # Start the Telethon client (uses the bot's session)
    client = TelegramClient(
        "../signal_session",
        config.TELEGRAM_API_ID,
        config.TELEGRAM_API_HASH,
    )
    await client.start(phone=config.TELEGRAM_PHONE)
    me = await client.get_me()
    print(f"Connected as: {me.first_name} (@{me.username})")

    # Inject the client into listener so notify() works
    import listener as _ln
    _ln.client = client
    _ln._notify_peer = None

    async def notify_fn(text: str):
        await _ln.notify(text)

    # Run the 3 tests
    await test_notify_generic(client, notify_fn)
    await asyncio.sleep(1)
    await test_notify_timestop(notify_fn)
    await asyncio.sleep(1)
    await test_notify_ambiguous(notify_fn)

    print("\n" + "=" * 55)
    print("  Tests completed. Check Telegram.")
    print("=" * 55)

    await client.disconnect()


if __name__ == "__main__":
    asyncio.run(main())
