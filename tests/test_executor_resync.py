"""
test_executor_resync.py — Regression for the comment parser used by resync.

executor._parse_signal_id_from_comment recognizes an MT5 position comment
and returns (channel, message_id). This is the piece resync uses on startup
to reconstruct signals after a bot restart.

Critical: scale_out mode (2026-05-17) opens several market positions per
signal with comments c2_<id>_B1 .. _B4. If the regex does not recognize them,
resync ignores them and they remain as orphan positions. These tests lock
that contract.
"""

from executor import _parse_signal_id_from_comment


class TestParseSignalIdFromComment:
    # ── Initial market (no suffix) ──
    def test_market_canal2(self):
        assert _parse_signal_id_from_comment("c2_12015") == ("canal2", 12015)

    def test_market_canal1(self):
        assert _parse_signal_id_from_comment("c1_19236") == ("canal1", 19236)

    # ── Legacy double market ──
    def test_market_b_double_market(self):
        assert _parse_signal_id_from_comment("c2_12015_B") == ("canal2", 12015)

    # ── scale_out mode legs (the NEW case) ──
    def test_scale_out_leg_b1(self):
        assert _parse_signal_id_from_comment("c2_12015_B1") == ("canal2", 12015)

    def test_scale_out_leg_b4(self):
        assert _parse_signal_id_from_comment("c2_12015_B4") == ("canal2", 12015)

    def test_scale_out_leg_canal1(self):
        assert _parse_signal_id_from_comment("c1_19569_B3") == ("canal1", 19569)

    def test_all_scale_out_legs_recognized(self):
        # A canal2 signal in scale_out opens market + B1..B4: all 5 must
        # resolve to the SAME signal_id so resync groups them together.
        comments = ["c2_12015", "c2_12015_B1", "c2_12015_B2",
                    "c2_12015_B3", "c2_12015_B4"]
        for c in comments:
            assert _parse_signal_id_from_comment(c) == ("canal2", 12015), (
                f"REGRESSION: the {c!r} leg of scale_out is not recognized — "
                f"resync would ignore it and leave it orphaned."
            )

    # ── Rescue market ──
    def test_rescue_market(self):
        assert _parse_signal_id_from_comment("c2_12015_rescue") == ("canal2", 12015)

    # ── New DCA (with signal_id) ──
    def test_dca_new_format(self):
        assert _parse_signal_id_from_comment("DCA_c2_12015_4700.5") == ("canal2", 12015)

    # ── Not recognized ──
    def test_dca_old_format_not_parsed(self):
        # Old DCA without signal_id → None (grouped by temporal proximity)
        assert _parse_signal_id_from_comment("DCA_4700.5") is None

    def test_garbage_comment(self):
        assert _parse_signal_id_from_comment("bot_close") is None
        assert _parse_signal_id_from_comment("c2_12015_X") is None

    def test_empty_comment(self):
        assert _parse_signal_id_from_comment("") is None
        assert _parse_signal_id_from_comment(None) is None
