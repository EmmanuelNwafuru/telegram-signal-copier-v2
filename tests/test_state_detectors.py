"""
test_state_detectors.py — PURE helpers for Batch C detectors
(silent failures at the bot's internal STATE level).

Three failure categories:

  C1. scale_out partial fill: if some scale_out mode legs fail to
      open, the signal ends up with fewer positions than expected. Before
      only `scale_out_leg_fill_failed` was logged per leg. Now we compute
      a summary and emit anomaly by severity:
        - 0 legs OK   → critical (degenerate signal)
        - <50% legs   → critical (severe degradation)
        - 50-99%      → warning  (reasonable partial, but worth review)
        - 100%        → no anomaly (normal case)

  C2. DCA monitor crash: dca_monitor.start creates an asyncio.Task that runs
      indefinitely. If run() raises an unhandled exception, the task dies
      silently (asyncio.create_task does not re-raise). Helper decides whether a
      finished task deserves an anomaly.

  C3. state.add overwrite: if we add a Signal with (channel, msg_id) that
      already exists, the old one is replaced. Before total silence; now
      we detect the overwrite. Not a common scenario but it happens with
      subtle bugs (e.g., re-add after incorrect resync).
"""
import asyncio
import pytest
from datetime import datetime

from listener import (
    _scale_out_fill_summary,
    _dca_monitor_task_anomaly_severity,
    _detect_state_add_overwrite,
)
from state import Signal, StateManager


# ───────────────────── C1 — Scale-out partial fill ──────────────────────

class TestScaleOutFillSummary:
    """Severity based on fraction of filled legs."""

    def test_all_fill_no_anomaly(self):
        result = _scale_out_fill_summary(n_legs_attempted=5, n_legs_filled=5)
        assert result["severity"] is None
        assert result["fill_ratio"] == 1.0

    def test_none_fill_is_critical(self):
        result = _scale_out_fill_summary(n_legs_attempted=5, n_legs_filled=0)
        assert result["severity"] == "critical"
        assert result["fill_ratio"] == 0.0

    def test_less_than_50_pct_is_critical(self):
        # 2/5 = 40% → severe degradation
        result = _scale_out_fill_summary(n_legs_attempted=5, n_legs_filled=2)
        assert result["severity"] == "critical"

    def test_between_50_and_99_is_warning(self):
        # 3/5 = 60% → reasonable partial
        result = _scale_out_fill_summary(n_legs_attempted=5, n_legs_filled=3)
        assert result["severity"] == "warning"

    def test_4_of_5_is_warning(self):
        # 4/5 = 80% → reasonable partial
        result = _scale_out_fill_summary(n_legs_attempted=5, n_legs_filled=4)
        assert result["severity"] == "warning"

    def test_n_legs_attempted_0_no_anomaly(self):
        # Nothing was attempted (e.g., n_entries=1 → no extra legs). Must not
        # alert.
        result = _scale_out_fill_summary(n_legs_attempted=0, n_legs_filled=0)
        assert result["severity"] is None


# ────────────── C2 — DCA monitor task crash detector ──────────────

class TestDcaMonitorTaskAnomalySeverity:
    """When a dca_monitor.run() task finishes, decide whether to emit an
    anomaly. We only emit if there WAS an unexpected exception (CancelledError
    is ignored because it is orderly shutdown)."""

    def test_normal_completion_no_anomaly(self):
        # No exception → run() finished normally. The signal closed fine.
        assert _dca_monitor_task_anomaly_severity(None) is None

    def test_cancelled_is_normal(self):
        # CancelledError is bot shutdown, not a bug.
        exc = asyncio.CancelledError()
        assert _dca_monitor_task_anomaly_severity(exc) is None

    def test_other_exceptions_are_critical(self):
        # Any other exception during run() = serious bug, the monitor
        # died and the signal is left without supervision (TPs/SL/time-stop).
        exc = RuntimeError("MT5 connection refused")
        assert _dca_monitor_task_anomaly_severity(exc) == "critical"

    def test_value_error_critical(self):
        exc = ValueError("bad ticket id")
        assert _dca_monitor_task_anomaly_severity(exc) == "critical"


# ───────── C3 — state.add overwrite detector ─────────

class TestDetectStateAddOverwrite:
    """state.add(s) with (s.channel, s.message_id) already in _signals replaces
    silently. Detector compares against the current dict BEFORE adding.
    """

    def test_first_time_no_overwrite(self):
        st = StateManager()
        new_sig = Signal(channel="canal1", message_id=10, direction="BUY")
        assert _detect_state_add_overwrite(new_sig, st) is False

    def test_same_key_different_object_is_overwrite(self):
        st = StateManager()
        existing = Signal(channel="canal1", message_id=10, direction="BUY",
                          status="open")
        st.add(existing)
        # Another Signal with the same key → overwrite
        new_sig = Signal(channel="canal1", message_id=10, direction="SELL")
        assert _detect_state_add_overwrite(new_sig, st) is True

    def test_same_key_same_object_no_overwrite(self):
        # re-add of the same object (idempotent) → not a real overwrite
        st = StateManager()
        sig = Signal(channel="canal1", message_id=10, direction="BUY")
        st.add(sig)
        assert _detect_state_add_overwrite(sig, st) is False

    def test_different_channel_same_msg_id_no_overwrite(self):
        # canal1_10 and canal2_10 are distinct keys
        st = StateManager()
        sig_c1 = Signal(channel="canal1", message_id=10, direction="BUY")
        st.add(sig_c1)
        sig_c2 = Signal(channel="canal2", message_id=10, direction="BUY")
        assert _detect_state_add_overwrite(sig_c2, st) is False
