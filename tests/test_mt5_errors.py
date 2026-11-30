"""
test_mt5_errors.py — Regression suite for mt5_errors.classify().

Covers ALL MT5 retcodes known to the classifier. This is
critical because pending_actions uses the returned category to decide
RETRY / DROP / DONE, and a misclassification can cause:
  - Infinite retries (TRANSIENT/STOPS category for something permanent)
  - Missed opportunity (DROP category for something temporary)
  - Event loop blockage (seen in the 2026-05-06 session with retcode 10016
    without a cap → already fixed, but the classifier is the first filter)

Does NOT cover adjust_sl_to_legal or get_stops_level_pts (they require an MT5 mock).
"""

import pytest

import MetaTrader5 as mt5
from mt5_errors import classify, TRANSIENT, STOPS_RELATED, POSITION_GONE, PERMANENT


# ─── Category OK ────────────────────────────────────────────────────────────

class TestOk:
    def test_done_is_ok(self):
        # 10009 = TRADE_RETCODE_DONE
        assert classify(mt5.TRADE_RETCODE_DONE) == "OK"

    def test_no_changes_is_ok(self):
        # 10025 = TRADE_RETCODE_NO_CHANGES — the position already had those
        # values. NOT a failure, the goal is achieved. Treat as OK.
        # Without this, idempotent modify_sltp generated mt5_action_failed.
        assert classify(10025) == "OK"


# ─── Category STOPS ─────────────────────────────────────────────────────────

class TestStops:
    """Invalid SL/TP relative to the current price. pending_actions retries
    tick-by-tick. If stuck for >30s → DROP_STOPS_STRUCTURAL + notify."""

    @pytest.mark.parametrize("retcode,name", [
        (10016, "TRADE_RETCODE_INVALID_STOPS"),
        (10017, "TRADE_RETCODE_TRADE_DISABLED"),
        (10015, "TRADE_RETCODE_INVALID_PRICE"),
    ])
    def test_classified_as_stops(self, retcode, name):
        assert classify(retcode) == "STOPS", \
            f"expected STOPS for {name} ({retcode})"

    def test_stops_set_membership(self):
        assert STOPS_RELATED == {10016, 10017, 10015}


# ─── Category TRANSIENT ─────────────────────────────────────────────────────

class TestTransient:
    """Errors that justify an immediate retry (requote, market temporarily
    closed, etc.)."""

    @pytest.mark.parametrize("retcode,name", [
        (10004, "TRADE_RETCODE_REQUOTE"),
        (10008, "TRADE_RETCODE_PLACED"),
        (10021, "TRADE_RETCODE_PRICE_OFF"),
        (10018, "TRADE_RETCODE_MARKET_CLOSED"),
        (10027, "TRADE_RETCODE_CLIENT_DISABLES_AT"),
    ])
    def test_classified_as_transient(self, retcode, name):
        assert classify(retcode) == "TRANSIENT", \
            f"expected TRANSIENT for {name} ({retcode})"

    def test_transient_set_membership(self):
        assert TRANSIENT == {10004, 10008, 10021, 10018, 10027}


# ─── Category POSITION_GONE ─────────────────────────────────────────────────

class TestPositionGone:
    """The position no longer exists (closed by SL/TP/manually). Treat as
    DONE in pending_actions — nothing to do."""

    @pytest.mark.parametrize("retcode,name", [
        (10013, "TRADE_RETCODE_INVALID"),
        (10011, "TRADE_RETCODE_ERROR"),
    ])
    def test_classified_as_position_gone(self, retcode, name):
        assert classify(retcode) == "POSITION_GONE", \
            f"expected POSITION_GONE for {name} ({retcode})"


# ─── Category PERMANENT ─────────────────────────────────────────────────────

class TestPermanent:
    """Structural errors with no retry solution (no margin, invalid
    volume, etc.). Immediate DROP."""

    @pytest.mark.parametrize("retcode,name", [
        (10019, "TRADE_RETCODE_NO_MONEY"),
        (10014, "TRADE_RETCODE_INVALID_VOLUME"),
        (10020, "TRADE_RETCODE_PRICE_CHANGED"),
        (10030, "TRADE_RETCODE_INVALID_FILL"),
    ])
    def test_classified_as_permanent(self, retcode, name):
        assert classify(retcode) == "PERMANENT", \
            f"expected PERMANENT for {name} ({retcode})"


# ─── Category UNKNOWN ───────────────────────────────────────────────────────

class TestUnknown:
    """Unmapped retcodes. pending_actions treats them as DROP (no retry)
    to avoid infinite loops on unexpected errors."""

    def test_zero_is_unknown(self):
        assert classify(0) == "UNKNOWN"

    def test_negative_is_unknown(self):
        assert classify(-1) == "UNKNOWN"

    def test_large_unmapped_is_unknown(self):
        assert classify(99999) == "UNKNOWN"

    def test_close_unmapped_codes(self):
        # 10010, 10012, 10022, etc. are unmapped (gaps in the range)
        for rc in (10010, 10012, 10022, 10023, 10024, 10026):
            assert classify(rc) == "UNKNOWN", \
                f"retcode {rc} unexpectedly classified as {classify(rc)}"


# ─── Categories are disjoint ─────────────────────────────────────────────

class TestCategoriesDisjoint:
    """Verifies that no retcode belongs to two categories.
    If two sets overlap, the result of classify() depends on the order
    of the if statements (silent bug)."""

    def test_no_overlap(self):
        all_sets = {
            "TRANSIENT": TRANSIENT,
            "STOPS_RELATED": STOPS_RELATED,
            "POSITION_GONE": POSITION_GONE,
            "PERMANENT": PERMANENT,
        }
        seen: dict[int, str] = {}
        for name, codes in all_sets.items():
            for rc in codes:
                assert rc not in seen, (
                    f"retcode {rc} in {name} and in {seen[rc]} — ambiguous"
                )
                seen[rc] = name

    def test_done_and_no_changes_not_in_any_set(self):
        # 10009 (DONE) and 10025 (NO_CHANGES) are OK by hard coding,
        # they must NOT appear in any of the sets.
        for rc in (mt5.TRADE_RETCODE_DONE, 10025):
            assert rc not in TRANSIENT
            assert rc not in STOPS_RELATED
            assert rc not in POSITION_GONE
            assert rc not in PERMANENT


# ─── Expected behavior of pending_actions ───────────────────────────────

class TestPendingActionsContract:
    """Summary of the contract pending_actions._try_once expects:

      OK            → DONE
      POSITION_GONE → DONE (implicit success)
      TRANSIENT     → RETRY
      STOPS         → RETRY if <30s, DROP_STOPS_STRUCTURAL if ≥30s
      PERMANENT     → DROP
      UNKNOWN       → DROP
    """

    def test_ok_actionable(self):
        assert classify(mt5.TRADE_RETCODE_DONE) == "OK"

    def test_position_gone_actionable(self):
        # POSITION_GONE → pending_actions treats as DONE (no retry)
        for rc in POSITION_GONE:
            assert classify(rc) == "POSITION_GONE"

    def test_transient_actionable(self):
        for rc in TRANSIENT:
            assert classify(rc) == "TRANSIENT"

    def test_stops_actionable(self):
        for rc in STOPS_RELATED:
            assert classify(rc) == "STOPS"

    def test_permanent_actionable(self):
        for rc in PERMANENT:
            assert classify(rc) == "PERMANENT"
