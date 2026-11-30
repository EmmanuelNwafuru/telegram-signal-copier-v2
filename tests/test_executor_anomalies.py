"""
test_executor_anomalies.py — PURE helpers for Batch D detectors (executor).

Batch D instruments executor.py to emit anomalies on surfaces that were
previously print-only:
  - order_send → None (IPC failure)
  - phantom fill (DONE but positions_get empty)
  - safe_sl with adjusted=None (trade would open WITHOUT STOP LOSS)
  - magic mismatch (near-miss safety)
  - position_pnls: None (MT5 down) vs [] (no positions)
  - high slippage between tick read and fill price

Most fixes are point anomaly emissions. Here we cover the few PURE
helpers with decision logic:
  - _slippage_severity(slip_pts, deviation_pts): None | "warning"
  - _classify_position_pnls_query(raw): "ok" | "empty" | "mt5_down"
"""
import pytest

from executor import (
    _slippage_severity,
    _classify_position_pnls_query,
    _sig_id_from_order_comment,
)


class TestSlippageSeverity:
    """Decides whether slippage between the price snapshot and res.price fill
    deserves an anomaly. Threshold: > deviation_pts / 2 = warning (half of the
    allowed deviation is already a very degraded fill).
    """

    def test_zero_slip(self):
        assert _slippage_severity(slip_pts=0.0, deviation_pts=30) is None

    def test_small_slip_no_anomaly(self):
        # 5pts with deviation=30 → ratio 0.16 → OK
        assert _slippage_severity(slip_pts=5.0, deviation_pts=30) is None

    def test_half_deviation_slip_warning(self):
        # >50% of the allowed deviation = warning
        assert _slippage_severity(slip_pts=16.0, deviation_pts=30) == "warning"

    def test_negative_slip_treated_as_absolute(self):
        # res.price < tick.price is favorable slippage, but the detector
        # must measure MAGNITUDE (anomaly is for market noise, not for
        # slip direction).
        assert _slippage_severity(slip_pts=-16.0, deviation_pts=30) == "warning"

    def test_slip_deviation_0_no_anomaly(self):
        # Degenerate case: deviation=0 → any slip would be warning, but
        # better not to alert in that case (probably config bug).
        assert _slippage_severity(slip_pts=5.0, deviation_pts=0) is None


class TestClassifyPositionPnlsQuery:
    """positions_get() can return None (MT5 IPC down), [] (no open
    positions), or a list of positions. Today we treat None as [] silently
    → CLOSE_FIRST can think nothing is open when MT5 is not responding.
    """

    def test_non_empty_list(self):
        # A dummy position (only matters that it is a non-empty iterable)
        assert _classify_position_pnls_query([1, 2, 3]) == "ok"

    def test_empty_list(self):
        assert _classify_position_pnls_query([]) == "empty"

    def test_none_is_mt5_down(self):
        # CRITICAL: None means mt5.positions_get FAILED, not that there
        # are no positions. Treating it as "empty" without alerting is the bug.
        assert _classify_position_pnls_query(None) == "mt5_down"

    def test_empty_tuple_is_also_empty(self):
        # MT5 can sometimes return a tuple
        assert _classify_position_pnls_query(()) == "empty"


class TestSigIdFromOrderComment:
    def test_market_comment(self):
        assert _sig_id_from_order_comment("c2_12747") == "canal2_12747"

    def test_scale_out_leg_comment(self):
        assert _sig_id_from_order_comment("c1_19822_B3") == "canal1_19822"

    def test_rescue_comment(self):
        assert _sig_id_from_order_comment("c2_12161_rescue") == "canal2_12161"

    def test_new_dca_comment(self):
        assert _sig_id_from_order_comment("DCA_c1_19569_4593.5") == "canal1_19569"

    def test_close_comment_has_no_signal_id(self):
        assert _sig_id_from_order_comment("bot_close") is None
