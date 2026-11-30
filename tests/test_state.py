"""
test_state.py — Regression suite for state.py.

Covers:
  - Signal.tp_for_position (stepped, target_tp_index, max_tp_index cap)
  - Signal.be_trigger_price
  - Signal.effective_lot (with multiplier)
  - Signal.all_filled_tickets
  - Signal.magic (by channel)
  - StateManager.add / get / latest_open / close
  - StateManager.alias (same signal under two message_ids)

Does NOT touch build_context (depends on MT5 — can be covered with mocks in a
future phase if needed; not critical today).
"""

import pytest
from datetime import datetime, timedelta

from state import Signal, StateManager
import config


# ─── Signal.tp_for_position ─────────────────────────────────────────────────

class TestTpForPosition:
    """Calculates TP for each position based on mode (stepped vs target_tp_index)."""

    def test_escalonado_market_to_tp1(self):
        sig = Signal(channel="canal2", message_id=1, direction="BUY",
                     tps=[2002, 2004, 2006, 2008, 2010])
        # market (idx 0) → tps[0] = 2002
        assert sig.tp_for_position(0) == 2002

    def test_escalonado_dca1_to_tp2(self):
        sig = Signal(channel="canal2", message_id=1, direction="BUY",
                     tps=[2002, 2004, 2006, 2008, 2010])
        assert sig.tp_for_position(1) == 2004

    def test_escalonado_all_positions(self):
        sig = Signal(channel="canal2", message_id=1, direction="BUY",
                     tps=[2002, 2004, 2006, 2008, 2010])
        for i in range(5):
            assert sig.tp_for_position(i) == sig.tps[i]

    def test_escalonado_overflow_uses_last_tp(self):
        # Position i=5 with only 5 tps → uses the last one (index 4)
        sig = Signal(channel="canal2", message_id=1, direction="BUY",
                     tps=[2002, 2004, 2006, 2008, 2010])
        assert sig.tp_for_position(5) == 2010
        assert sig.tp_for_position(10) == 2010

    def test_no_tps_returns_none(self):
        sig = Signal(channel="canal2", message_id=1, direction="BUY", tps=[])
        assert sig.tp_for_position(0) is None

    def test_target_tp_index_uniform(self):
        # If target_tp_index=3 (TP4), ALL positions go to tps[3]=2008
        sig = Signal(channel="canal2", message_id=1, direction="BUY",
                     tps=[2002, 2004, 2006, 2008, 2010],
                     target_tp_index=3)
        for i in range(5):
            assert sig.tp_for_position(i) == 2008

    def test_target_tp_index_overflow_caps(self):
        # target_tp_index=99 → cap to last available TP
        sig = Signal(channel="canal2", message_id=1, direction="BUY",
                     tps=[2002, 2004, 2006],
                     target_tp_index=99)
        for i in range(5):
            assert sig.tp_for_position(i) == 2006

    def test_max_tp_index_caps_escalonado(self):
        # max_tp_index=2 → positions >=2 all go to tps[2]=2006
        sig = Signal(channel="canal2", message_id=1, direction="BUY",
                     tps=[2002, 2004, 2006, 2008, 2010],
                     max_tp_index=2)
        assert sig.tp_for_position(0) == 2002  # idx 0 < 2 → tps[0]
        assert sig.tp_for_position(1) == 2004  # idx 1 < 2 → tps[1]
        assert sig.tp_for_position(2) == 2006  # idx 2 = max_tp_index
        assert sig.tp_for_position(3) == 2006  # idx 3 capped at 2
        assert sig.tp_for_position(4) == 2006  # idx 4 capped at 2

    def test_n_total_open_param_is_noop(self):
        # n_total_open no longer affects calculation (param kept for compat).
        sig = Signal(channel="canal2", message_id=1, direction="BUY",
                     tps=[2002, 2004, 2006, 2008, 2010])
        assert sig.tp_for_position(0, n_total_open=1) == 2002
        assert sig.tp_for_position(0, n_total_open=5) == 2002
        assert sig.tp_for_position(0, n_total_open=None) == 2002


# ─── Signal.be_trigger_price ────────────────────────────────────────────────

class TestBeTriggerPrice:
    def test_be_at_tp_index_0_returns_tp1(self):
        sig = Signal(channel="canal2", message_id=1, direction="BUY",
                     tps=[2002, 2004, 2006],
                     be_at_tp_index=0)
        assert sig.be_trigger_price() == 2002

    def test_be_at_tp_index_2_returns_tp3(self):
        sig = Signal(channel="canal2", message_id=1, direction="BUY",
                     tps=[2002, 2004, 2006],
                     be_at_tp_index=2)
        assert sig.be_trigger_price() == 2006

    def test_be_at_tp_index_overflow_caps(self):
        sig = Signal(channel="canal2", message_id=1, direction="BUY",
                     tps=[2002, 2004],
                     be_at_tp_index=10)
        assert sig.be_trigger_price() == 2004

    def test_no_be_returns_none(self):
        sig = Signal(channel="canal2", message_id=1, direction="BUY",
                     tps=[2002, 2004])
        # be_at_tp_index = None default
        assert sig.be_trigger_price() is None

    def test_no_tps_returns_none(self):
        sig = Signal(channel="canal2", message_id=1, direction="BUY",
                     be_at_tp_index=0)
        assert sig.be_trigger_price() is None


# ─── Signal.effective_lot ───────────────────────────────────────────────────

class TestEffectiveLot:
    def test_default_multiplier(self):
        sig = Signal(channel="canal2", message_id=1, direction="BUY")
        # config.LOT_SIZE × 1.0
        assert sig.effective_lot == max(0.01, round(config.LOT_SIZE * 1.0, 2))

    def test_high_risk_half_lot(self):
        sig = Signal(channel="canal2", message_id=1, direction="BUY",
                     lot_multiplier=0.5)
        expected = max(0.01, round(config.LOT_SIZE * 0.5, 2))
        assert sig.effective_lot == expected

    def test_min_lot_cap(self):
        # A very low multiplier never falls below 0.01
        sig = Signal(channel="canal2", message_id=1, direction="BUY",
                     lot_multiplier=0.0)
        assert sig.effective_lot == 0.01

    def test_double_lot(self):
        sig = Signal(channel="canal2", message_id=1, direction="BUY",
                     lot_multiplier=2.0)
        expected = max(0.01, round(config.LOT_SIZE * 2.0, 2))
        assert sig.effective_lot == expected


# ─── Signal.all_filled_tickets ──────────────────────────────────────────────

class TestAllFilledTickets:
    def test_only_market(self):
        sig = Signal(channel="canal2", message_id=1, direction="BUY",
                     market_ticket=100)
        assert sig.all_filled_tickets == [100]

    def test_market_and_dcas(self):
        sig = Signal(channel="canal2", message_id=1, direction="BUY",
                     market_ticket=100,
                     dca_tickets=[101, 102, 103])
        assert sig.all_filled_tickets == [100, 101, 102, 103]

    def test_no_market_only_dcas(self):
        # Rare case: market failed but DCAs did (should not happen but defensive)
        sig = Signal(channel="canal2", message_id=1, direction="BUY",
                     dca_tickets=[101, 102])
        assert sig.all_filled_tickets == [101, 102]

    def test_no_tickets(self):
        sig = Signal(channel="canal2", message_id=1, direction="BUY")
        assert sig.all_filled_tickets == []

    # ─── Double Market: extra_market_tickets in all_filled_tickets ─────
    def test_double_market_includes_extra(self):
        """When there is a Market B (double_market), all_filled_tickets
        includes it after the market_ticket and before the DCAs."""
        sig = Signal(channel="canal2", message_id=1, direction="BUY",
                     market_ticket=100,
                     extra_market_tickets=[200],
                     dca_tickets=[101, 102])
        assert sig.all_filled_tickets == [100, 200, 101, 102]

    def test_double_market_only(self):
        """Market A + Market B with no DCAs filled yet."""
        sig = Signal(channel="canal2", message_id=1, direction="BUY",
                     market_ticket=100,
                     extra_market_tickets=[200])
        assert sig.all_filled_tickets == [100, 200]

    def test_double_market_with_tp_override(self):
        """Market B uses tp_overrides to assign a different staggered TP.
        Here we validate that the override works as in rescue_market."""
        sig = Signal(channel="canal2", message_id=1, direction="BUY",
                     tps=[2002, 2004, 2006, 2008, 2010],
                     market_ticket=100,
                     extra_market_tickets=[200],
                     tp_overrides={200: 2})  # Market B → TP3 (idx=2)
        # Market position (i=0): staggered → tps[0] = 2002 (TP1)
        assert sig.tp_for_position(0) == 2002
        # tp_overrides acts at ticket level in listener's _apply_sl_tp,
        # NOT directly in tp_for_position. Here we only validate that the dict
        # is stored correctly.
        assert sig.tp_overrides[200] == 2

    def test_pending_correction_field_default_empty(self):
        """signal.pending_correction defaults to empty dict (no rejection active)."""
        sig = Signal(channel="canal2", message_id=1, direction="BUY")
        assert sig.pending_correction == {}

    def test_double_market_dca_skip_b_slot_idx(self):
        """Override calculation logic for DCAs when double market is active.

        Mirrors `dca_monitor` (lines assigning tp_override_idx):
        Without double market: DCA[0]=tps[1]=TP2, DCA[1]=tps[2]=TP3.
        With double market (B at TP3=idx2): DCA[0]=tps[1]=TP2, DCA[1]=tps[3]=TP4
        (skip B's slot to avoid duplicate).
        """
        # Replica of dca_monitor's _compute_tp_idx logic (inline):
        def compute_dca_override(tps, position_index, b_idx, has_double_market):
            if not has_double_market or not tps:
                return None
            target_idx = position_index
            if target_idx >= b_idx:
                target_idx += 1
            return min(target_idx, len(tps) - 1)

        tps = [2002, 2004, 2006, 2008, 2010]
        b_idx = 2  # Market B at TP3

        # Without double market → None (natural staggering)
        assert compute_dca_override(tps, 1, b_idx, False) is None

        # With double market:
        # DCA[0] (position_index=1): 1 < 2 → target=1 → tps[1]=TP2 ✓
        assert compute_dca_override(tps, 1, b_idx, True) == 1
        # DCA[1] (position_index=2): 2 >= 2 → target=3 → tps[3]=TP4 ✓
        assert compute_dca_override(tps, 2, b_idx, True) == 3
        # DCA[2] (position_index=3): 3 >= 2 → target=4 → tps[4]=TP5
        assert compute_dca_override(tps, 3, b_idx, True) == 4
        # DCA[3] (position_index=4): 4 >= 2 → target=5 → capped at tps[4]=TP5
        assert compute_dca_override(tps, 4, b_idx, True) == 4


# ─── Signal.magic ───────────────────────────────────────────────────────────

class TestMagic:
    def test_canal1_magic(self):
        sig = Signal(channel="canal1", message_id=1, direction="BUY")
        assert sig.magic == config.MT5_MAGIC_CANAL1

    def test_canal2_magic(self):
        sig = Signal(channel="canal2", message_id=1, direction="BUY")
        assert sig.magic == config.MT5_MAGIC_CANAL2

    def test_canal1_canal2_magics_distinct(self):
        # Critical so the bot does not mix positions between channels
        assert config.MT5_MAGIC_CANAL1 != config.MT5_MAGIC_CANAL2


# ─── StateManager.add / get ─────────────────────────────────────────────────

class TestStateManagerBasic:
    def test_add_and_get(self, fresh_state):
        sig = Signal(channel="canal2", message_id=42, direction="BUY")
        fresh_state.add(sig)
        retrieved = fresh_state.get("canal2", 42)
        assert retrieved is sig  # same object

    def test_get_missing_returns_none(self, fresh_state):
        assert fresh_state.get("canal2", 99999) is None

    def test_get_wrong_channel_returns_none(self, fresh_state):
        sig = Signal(channel="canal2", message_id=42, direction="BUY")
        fresh_state.add(sig)
        # Same message_id but different channel → no match
        assert fresh_state.get("canal1", 42) is None


# ─── StateManager.alias ─────────────────────────────────────────────────────

class TestStateManagerAlias:
    """Critical for channel 1: the sticker (msg_id A) opens the position, but
    the later text (msg_id B) and mgmt msgs are replies to B, not A.
    Without alias, B's mgmts cannot find the signal."""

    def test_alias_makes_signal_findable_under_two_ids(self, fresh_state):
        sig = Signal(channel="canal1", message_id=100, direction="BUY")
        fresh_state.add(sig)
        fresh_state.alias(sig, 200)
        # Both message_ids return the same object
        assert fresh_state.get("canal1", 100) is sig
        assert fresh_state.get("canal1", 200) is sig

    def test_alias_mutations_visible_under_both_ids(self, fresh_state):
        sig = Signal(channel="canal1", message_id=100, direction="BUY")
        fresh_state.add(sig)
        fresh_state.alias(sig, 200)
        # Mutation under one ID is visible under the other (no copy)
        sig.market_ticket = 9999
        assert fresh_state.get("canal1", 100).market_ticket == 9999
        assert fresh_state.get("canal1", 200).market_ticket == 9999

    def test_close_via_alias(self, fresh_state):
        sig = Signal(channel="canal1", message_id=100, direction="BUY")
        fresh_state.add(sig)
        fresh_state.alias(sig, 200)
        fresh_state.close("canal1", 200)  # close via alias
        # Both end up closed (it is the same object)
        assert fresh_state.get("canal1", 100).status == "closed"
        assert fresh_state.get("canal1", 200).status == "closed"


# ─── StateManager.latest_open ───────────────────────────────────────────────

class TestStateManagerLatestOpen:
    def test_no_signals_returns_none(self, fresh_state):
        assert fresh_state.latest_open("canal1") is None

    def test_returns_only_open(self, fresh_state):
        s1 = Signal(channel="canal2", message_id=1, direction="BUY",
                    timestamp=datetime(2026, 1, 1))
        s2 = Signal(channel="canal2", message_id=2, direction="SELL",
                    timestamp=datetime(2026, 1, 2))
        s2.status = "closed"
        fresh_state.add(s1)
        fresh_state.add(s2)
        # s2 closed → returns s1 even if s2 is newer
        assert fresh_state.latest_open("canal2") is s1

    def test_returns_most_recent_open(self, fresh_state):
        s1 = Signal(channel="canal2", message_id=1, direction="BUY",
                    timestamp=datetime(2026, 1, 1))
        s2 = Signal(channel="canal2", message_id=2, direction="SELL",
                    timestamp=datetime(2026, 1, 2))
        s3 = Signal(channel="canal2", message_id=3, direction="BUY",
                    timestamp=datetime(2026, 1, 3))
        fresh_state.add(s1)
        fresh_state.add(s2)
        fresh_state.add(s3)
        assert fresh_state.latest_open("canal2") is s3

    def test_only_returns_signals_of_specified_channel(self, fresh_state):
        s1 = Signal(channel="canal1", message_id=1, direction="BUY",
                    timestamp=datetime(2026, 1, 1))
        s2 = Signal(channel="canal2", message_id=2, direction="SELL",
                    timestamp=datetime(2026, 1, 2))
        fresh_state.add(s1)
        fresh_state.add(s2)
        # Asking for canal1 returns s1 even if s2 is newer
        assert fresh_state.latest_open("canal1") is s1
        assert fresh_state.latest_open("canal2") is s2


# ─── StateManager.close ─────────────────────────────────────────────────────

class TestStateManagerClose:
    def test_close_changes_status(self, fresh_state):
        sig = Signal(channel="canal2", message_id=42, direction="BUY")
        fresh_state.add(sig)
        assert sig.status == "open"
        fresh_state.close("canal2", 42)
        assert sig.status == "closed"

    def test_close_nonexistent_does_not_raise(self, fresh_state):
        # Silent no-op
        fresh_state.close("canal2", 99999)

    def test_close_does_not_remove_from_dict(self, fresh_state):
        # close marks as closed but does not remove from dict
        # (remains in memory for history until process dies)
        sig = Signal(channel="canal2", message_id=42, direction="BUY")
        fresh_state.add(sig)
        fresh_state.close("canal2", 42)
        assert fresh_state.get("canal2", 42) is sig


# ─── StateManager.open_signals ──────────────────────────────────────────────

class TestStateManagerOpenSignals:
    """open_signals: open signals for a channel, DEDUPLICATED.

    Critical: a Signal with an alias (channel 1 registers it under the sticker AND
    text) appears under 2 keys in _signals. Without deduplicating by object
    identity it would be counted twice and the listener would think there are 2 open
    signals → marking as 'ambiguous' a destination that is actually unique.
    """

    def test_empty_returns_empty_list(self, fresh_state):
        assert fresh_state.open_signals("canal1") == []

    def test_excludes_closed(self, fresh_state):
        s1 = Signal(channel="canal1", message_id=1, direction="BUY",
                    timestamp=datetime(2026, 1, 1))
        s2 = Signal(channel="canal1", message_id=2, direction="SELL",
                    timestamp=datetime(2026, 1, 2))
        s2.status = "closed"
        fresh_state.add(s1)
        fresh_state.add(s2)
        assert fresh_state.open_signals("canal1") == [s1]

    def test_filters_by_channel(self, fresh_state):
        s1 = Signal(channel="canal1", message_id=1, direction="BUY")
        s2 = Signal(channel="canal2", message_id=2, direction="BUY")
        fresh_state.add(s1)
        fresh_state.add(s2)
        assert fresh_state.open_signals("canal1") == [s1]
        assert fresh_state.open_signals("canal2") == [s2]

    def test_aliased_signal_counted_once(self, fresh_state):
        """REGRESSION: channel 1 registers the Signal under sticker AND text.
        Without dedup, open_signals would return it twice and the listener would
        treat a unique destination as 'ambiguous'."""
        sig = Signal(channel="canal1", message_id=100, direction="BUY")
        fresh_state.add(sig)
        fresh_state.alias(sig, 200)          # same object, 2 message_ids
        result = fresh_state.open_signals("canal1")
        assert result == [sig]               # only ONCE
        assert len(result) == 1

    def test_two_distinct_signals_sorted_recent_first(self, fresh_state):
        s1 = Signal(channel="canal1", message_id=1, direction="BUY",
                    timestamp=datetime(2026, 1, 1))
        s2 = Signal(channel="canal1", message_id=2, direction="SELL",
                    timestamp=datetime(2026, 1, 2))
        fresh_state.add(s1)
        fresh_state.add(s2)
        result = fresh_state.open_signals("canal1")
        assert len(result) == 2
        assert result[0] is s2               # most recent first
        assert result[1] is s1
