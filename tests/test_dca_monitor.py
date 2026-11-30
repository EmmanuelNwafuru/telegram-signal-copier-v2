"""
test_dca_monitor.py — Regression suite for dca_monitor._decide_close_tag.

_decide_close_tag decides the close reason for ONE position (TP / SL /
LOSS_BE / MANUAL) by crossing exit price with levels. Feeds the
`closed_by_tag` of positions_closed_by_mt5 and the `tag` of signal_closed.

KEY REGRESSION (bug 2026-05-18): when a channel message moved the SL,
`signal.sl` became stale and _classify_closures compared the close against
the provider's old SL → it labeled as "MANUAL" closes that were actually
SL closes (canal1_19754 and canal1_19759). The fix records the real SL per
ticket in `signal.sl_by_ticket` and passes it as `effective_sl`. These tests
use the REAL numbers from those two operations.
"""

import pytest

from dca_monitor import _decide_close_tag


class TestDecideCloseTag:

    # ─── Normal TP / SL ─────────────────────────────────────────────────────
    def test_buy_closes_at_tp1(self):
        tag, dist = _decide_close_tag(
            exit_price=4565.0, ticket_entry=4563.35, direction="BUY",
            tps=[4565.0, 4570.0, 4575.0, 4580.0], effective_sl=4545.0,
            be_armed=False)
        assert tag == "TP1"
        assert dist == 0.0

    def test_sell_closes_at_tp2(self):
        tag, _ = _decide_close_tag(
            exit_price=4561.0, ticket_entry=4571.16, direction="SELL",
            tps=[4566.0, 4561.0, 4556.0, 4551.0], effective_sl=4594.0,
            be_armed=False)
        assert tag == "TP2"

    def test_buy_closes_at_provider_sl(self):
        # No management movement: effective_sl = provider's SL.
        tag, _ = _decide_close_tag(
            exit_price=4530.0, ticket_entry=4546.0, direction="BUY",
            tps=[4551.0, 4556.0], effective_sl=4530.0, be_armed=False)
        assert tag == "SL"

    def test_sell_close_above_tp_is_not_tp(self):
        # SELL: a close 0.8 ABOVE TP1 did NOT cross the TP (directional).
        tag, _ = _decide_close_tag(
            exit_price=4534.80, ticket_entry=4540.0, direction="SELL",
            tps=[4534.0, 4530.0, 4525.0, 4520.0], effective_sl=4555.0,
            be_armed=False)
        assert tag != "TP1"
        assert tag == "MANUAL"

    # ─── BE: close at breakeven ────────────────────────────────────────────
    def test_be_close_at_entry_is_loss_be(self):
        # canal1_19762: BE moved SL to entry; the leg closed ~at entry.
        tag, _ = _decide_close_tag(
            exit_price=4542.39, ticket_entry=4542.40, direction="BUY",
            tps=[4548.0, 4553.0, 4561.0, 4566.0], effective_sl=4542.40,
            be_armed=True)
        assert tag == "LOSS_BE"

    def test_fallback_loss_be_no_match_but_be_armed(self):
        # Neither TP nor SL crossed, but BE armed and close ~at entry → LOSS_BE.
        tag, dist = _decide_close_tag(
            exit_price=4545.5, ticket_entry=4546.0, direction="BUY",
            tps=[4551.0, 4556.0], effective_sl=4530.0, be_armed=True)
        assert tag == "LOSS_BE"
        assert dist is None

    def test_fallback_manual_no_match_no_be(self):
        tag, dist = _decide_close_tag(
            exit_price=4540.0, ticket_entry=4546.0, direction="BUY",
            tps=[4551.0, 4556.0], effective_sl=4530.0, be_armed=False)
        assert tag == "MANUAL"
        assert dist is None

    # ─── REGRESSION of bug 2026-05-18 ──────────────────────────────────────
    def test_canal1_19754_sl_moved_by_management_is_not_manual(self):
        """canal1_19754: channel sent 'move SL to 4544'. All 4 legs
        closed at 4544. With the EFFECTIVE SL (4544) the tag is 'SL', not
        'MANUAL'. Real numbers from the market_a leg (entry 4545.42)."""
        tag, _ = _decide_close_tag(
            exit_price=4544.0, ticket_entry=4545.42, direction="BUY",
            tps=[4551.0, 4556.0, 4561.0, 4566.0], effective_sl=4544.0,
            be_armed=False)
        assert tag == "SL"

    def test_canal1_19759_be_trailing_is_not_manual(self):
        """canal1_19759: BE impossible (price already below entry) → bot
        moved SL to a trailing 4543.81. All 3 legs closed there. With the
        EFFECTIVE SL (4543.81) the tag is 'SL', not 'MANUAL'."""
        tag, _ = _decide_close_tag(
            exit_price=4543.81, ticket_entry=4546.97, direction="BUY",
            tps=[4549.0, 4554.0, 4561.0, 4566.0], effective_sl=4543.81,
            be_armed=True)
        assert tag == "SL"

    def test_bug_with_stale_sl_would_have_returned_manual(self):
        """Documents the bug: SAME numbers as canal1_19754 but passing the
        provider's STALE SL (4530) instead of the effective one (4544) → the
        close is labeled 'MANUAL'. This is what happened before the fix; now
        _classify_closures passes signal.sl_by_ticket as effective_sl."""
        tag, _ = _decide_close_tag(
            exit_price=4544.0, ticket_entry=4545.42, direction="BUY",
            tps=[4551.0, 4556.0, 4561.0, 4566.0], effective_sl=4530.0,
            be_armed=False)
        assert tag == "MANUAL"   # the bug, reproduced with the old input
