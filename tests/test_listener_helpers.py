"""
test_listener_helpers.py — Tests for PURE helpers extracted from listener.py.

Testing the whole listener requires mocking Telethon + MT5 (a God module,
~2000 lines, deferred to a later refactor). Here we cover the extracted PURE
functions, which hold the decision logic without side effects.

Covers:
  - _should_accept_canal1_text (fix C6 — 5min cutoff after restart)
"""

import pytest
from datetime import datetime, timedelta

from listener import _should_accept_canal1_text, _standalone_mgmt_route
from state import Signal


class TestShouldAcceptCanal1Text:
    """Decides whether Channel 1 text should be associated with the open sticker.

    Before fix C6, the condition rejected text if timestamp < 5min cutoff
    REGARDLESS of whether the signal already had TPs. After a restart, resync
    recreates Signal with timestamp = MT5 position.time (possibly hours old),
    so the following text was rejected → Channel 1 position with no TPs/SL
    (real case canal1_19439, 2026-05-06 session).

    Fix: always accept if there are no TPs yet; apply the cutoff only when TPs
    are already present.
    """

    def test_sig_none_rejected(self):
        # No open signal → nothing to associate it with
        assert _should_accept_canal1_text(None) is False

    def test_no_tps_recent_accepted(self):
        # New signal with no TPs yet (normal Channel 1 case: sticker → text in ~2min)
        sig = Signal(channel="canal1", message_id=1, direction="BUY",
                     timestamp=datetime.utcnow() - timedelta(minutes=2))
        assert _should_accept_canal1_text(sig) is True

    def test_no_tps_old_accepted_after_restart(self):
        # FIX C6: a signal rebuilt by resync has an old timestamp but
        # no TPs (MT5 had no saved SL/TP). It must accept the text.
        sig = Signal(channel="canal1", message_id=1, direction="BUY",
                     timestamp=datetime.utcnow() - timedelta(hours=2),
                     tps=[])
        assert _should_accept_canal1_text(sig) is True, (
            "REGRESSION C6: a signal with no TPs and an old timestamp "
            "(post-resync) must accept text arriving after the restart, "
            "otherwise it stays naked indefinitely."
        )

    def test_no_tps_canal1_text_late_accepted(self):
        # Channel 1 taking 10min to send the text (not a bot bug,
        # it's the channel's). Accept it — better late than never.
        sig = Signal(channel="canal1", message_id=1, direction="BUY",
                     timestamp=datetime.utcnow() - timedelta(minutes=10))
        assert _should_accept_canal1_text(sig) is True

    def test_tps_recent_accepted(self):
        # Signal with TPs already applied but a recent sticker: accept extra
        # text (it may be a channel edit with new TPs). _update_signal_
        # from_parsed handles update/no-op according to the difference.
        sig = Signal(channel="canal1", message_id=1, direction="BUY",
                     timestamp=datetime.utcnow() - timedelta(minutes=2),
                     tps=[2010.0, 2015.0])
        assert _should_accept_canal1_text(sig) is True

    def test_tps_old_rejected(self):
        # Signal with TPs already applied and an old sticker (>5min): reject text.
        # Probably old Channel 1 text wrongly linked to a newer sticker
        # (e.g. when picking up history in the poller's initial scan).
        sig = Signal(channel="canal1", message_id=1, direction="BUY",
                     timestamp=datetime.utcnow() - timedelta(minutes=10),
                     tps=[2010.0, 2015.0])
        assert _should_accept_canal1_text(sig) is False

    def test_tps_exactly_5min_boundary(self):
        # Edge case: timestamp exactly at the cutoff. Accept (>=).
        now = datetime(2026, 5, 7, 14, 0, 0)
        sig = Signal(channel="canal1", message_id=1, direction="BUY",
                     timestamp=now - timedelta(minutes=5),
                     tps=[2010.0])
        assert _should_accept_canal1_text(sig, now=now) is True

    def test_tps_just_over_5min_rejected(self):
        # 5min and 1s old with TPs → reject (strict cutoff)
        now = datetime(2026, 5, 7, 14, 0, 0)
        sig = Signal(channel="canal1", message_id=1, direction="BUY",
                     timestamp=now - timedelta(minutes=5, seconds=1),
                     tps=[2010.0])
        assert _should_accept_canal1_text(sig, now=now) is False

    def test_now_param_optional_uses_utcnow(self):
        # If `now` isn't passed, it uses datetime.utcnow() — verify the
        # function runs without crashing on this path.
        sig = Signal(channel="canal1", message_id=1, direction="BUY")
        # No TPs → True regardless of time
        assert _should_accept_canal1_text(sig) is True


class TestStandaloneMgmtRoute:
    """Routing rule for a Channel 1 management message WITHOUT a reply.

    A standalone message doesn't say which signal it targets. The action is
    only EXECUTED if the target is unambiguous (exactly 1 open Channel 1
    signal); with several → notify the user; with no actionable action
    (chatter) → just log it.
    """

    def test_no_actionable_always_logs(self):
        # Chatter / informational → log, regardless of how many open signals.
        assert _standalone_mgmt_route(0, has_actionable=False) == "log"
        assert _standalone_mgmt_route(1, has_actionable=False) == "log"
        assert _standalone_mgmt_route(3, has_actionable=False) == "log"

    def test_actionable_one_open_applies(self):
        # Unambiguous target → apply.
        assert _standalone_mgmt_route(1, has_actionable=True) == "apply"

    def test_actionable_multiple_open_notifies(self):
        # Ambiguous → notify, do NOT act.
        assert _standalone_mgmt_route(2, has_actionable=True) == "notify"
        assert _standalone_mgmt_route(5, has_actionable=True) == "notify"

    def test_actionable_zero_open_logs(self):
        # No open signal → nothing to manage.
        assert _standalone_mgmt_route(0, has_actionable=True) == "log"
