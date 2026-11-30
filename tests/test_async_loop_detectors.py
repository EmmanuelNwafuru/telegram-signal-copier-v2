"""
test_async_loop_detectors.py — PURE helpers from Batch E.

Batch E covers silent failures of the async loops (pending_actions and
dca_monitor) — places where the bot can spin indefinitely without executing
anything and without an alert:

  - Null-tick streak: if mt5.symbol_info_tick keeps returning None
    (broker disconnected, delisted symbol, etc.), the loops spin without
    progress. A PURE helper decides when to emit an anomaly.

  - Stuck transient retcode: if a pending action has a TRANSIENT retcode that
    persists for >5min (autotrading permanently disabled, market closed for
    days), the queue gets stuck. A PURE helper decides when to emit a warning.
"""
import pytest

from pending_actions import _should_alert_null_tick_streak
from dca_monitor import _should_alert_null_tick_streak as _dca_should_alert


class TestPendingActionsNullTickStreak:
    """Same pattern as main._should_alert_sustained_disconnect:
       True only if — we're above the threshold AND haven't alerted yet.
    """

    def test_streak_bajo_no_alerta(self):
        assert _should_alert_null_tick_streak(
            streak=50, already_alerted=False, threshold=300) is False

    def test_streak_alto_no_alertado(self):
        assert _should_alert_null_tick_streak(
            streak=400, already_alerted=False, threshold=300) is True

    def test_streak_alto_ya_alertado_no_re_alerta(self):
        assert _should_alert_null_tick_streak(
            streak=500, already_alerted=True, threshold=300) is False

    def test_streak_exacto_en_threshold(self):
        assert _should_alert_null_tick_streak(
            streak=300, already_alerted=False, threshold=300) is True


class TestDcaMonitorNullTickStreak:
    """Same pattern — the helper in dca_monitor is identical (extracted
    as shared). Tests here to confirm."""

    def test_streak_bajo_no_alerta(self):
        assert _dca_should_alert(
            streak=10, already_alerted=False, threshold=100) is False

    def test_streak_alto_no_alertado(self):
        assert _dca_should_alert(
            streak=150, already_alerted=False, threshold=100) is True

    def test_ya_alertado_no_re_alerta(self):
        assert _dca_should_alert(
            streak=200, already_alerted=True, threshold=100) is False


class TestStuckTransientRetcode:
    """If a pending action has a TRANSIENT retcode and has been queued for
    >X seconds without progressing, it's a sign of something structural
    (autotrading off, broker disconnected). The helper decides whether to
    emit a warning (not DROP — we want to keep retrying, just notify the user).
    """

    def test_recien_creada_no_warning(self):
        from pending_actions import _stuck_transient_severity
        # 10s with threshold 300 → no warning
        assert _stuck_transient_severity(
            retcode=10027, age_s=10, threshold_s=300,
            already_warned=False) is None

    def test_atascada_por_encima_threshold_warning(self):
        from pending_actions import _stuck_transient_severity
        assert _stuck_transient_severity(
            retcode=10027, age_s=400, threshold_s=300,
            already_warned=False) == "warning"

    def test_atascada_ya_warned_no_re_warning(self):
        from pending_actions import _stuck_transient_severity
        assert _stuck_transient_severity(
            retcode=10027, age_s=500, threshold_s=300,
            already_warned=True) is None

    def test_retcode_no_transient_no_warning(self):
        # 10016 INVALID_STOPS is not TRANSIENT (it's STOPS) — it has its own
        # threshold (STOPS_STRUCTURAL_THRESHOLD_S=30s) already applied as a
        # DROP. Here we only cover retcodes that would otherwise be retried
        # indefinitely without that protection.
        from pending_actions import _stuck_transient_severity
        assert _stuck_transient_severity(
            retcode=10016, age_s=500, threshold_s=300,
            already_warned=False) is None
