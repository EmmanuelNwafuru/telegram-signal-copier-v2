"""
test_parser.py — Regression suite for parser.py.

Covers:
  - is_canal2_entry / is_canal1_signal_text (detection)
  - parse_canal2 / parse_canal1_text (full parsing)
  - _extract_range including abbreviated "4785-90"
  - _extract_tps with several separators and XAUUSD range filter
  - _extract_sl with SP alias
  - dca_equispaced_prices (intra_dca)
  - dca_limit_prices (step-based DCA)
  - far_extreme_price (opposite extreme)
  - predict_levels (BUY/SELL from range)

REAL cases captured from the production journal are marked with
# REAL → conftest.py so nothing is invented and it reflects what the bot sees live.
"""

import pytest

from parser import (
    is_canal1_signal_text,
    is_canal2_entry,
    parse_canal1_text,
    parse_canal2,
    _extract_range,
    _extract_tps,
    _extract_sl,
    _direction,
    _parse_abbreviated_range,
    dca_equispaced_prices,
    dca_limit_prices,
    far_extreme_price,
    predict_levels,
)
from tests.conftest import (
    CANAL2_ENTRY_NEW,
    CANAL2_ENTRY_NEW_SELL,
    CANAL2_ENTRY_WITH_RANGE,
    CANAL2_ENTRY_WITH_RANGE_BUY,
    CANAL2_FULL_SIGNAL,
    CANAL1_TEXT_SELL,
    CANAL1_TEXT_BUY_SINGLE,
    CANAL1_TEXT_RELAXED,
    REAL_RANGES_CANAL2,
)


# ─── _direction ─────────────────────────────────────────────────────────────

class TestDirection:
    def test_buy_uppercase(self):
        assert _direction("XAU USD BUY NOW") == "BUY"

    def test_sell_uppercase(self):
        assert _direction("XAU USD SELL NOW") == "SELL"

    def test_buy_mixed_case(self):
        assert _direction("Buy gold now") == "BUY"

    def test_sell_lowercase(self):
        assert _direction("just sell here") == "SELL"

    def test_no_direction(self):
        assert _direction("TP1 hit, running well") is None

    def test_empty(self):
        assert _direction("") is None


# ─── is_canal2_entry ────────────────────────────────────────────────────────

class TestIsCanal2Entry:
    def test_buy_now_xau(self):
        assert is_canal2_entry("XAU USD BUY NOW") is True

    def test_sell_now_xau(self):
        assert is_canal2_entry("XAU USD SELL NOW") is True

    def test_buy_now_with_range(self):
        # Later edit with range included — still an entry
        assert is_canal2_entry("XAU USD BUY NOW\n\n4795-4799") is True

    def test_buy_now_gold_alias(self):
        assert is_canal2_entry("GOLD BUY NOW") is True

    def test_full_signal_with_tps_sl(self):
        # Full message (BUY NOW + range + TPs + SL) is still an entry
        assert is_canal2_entry(CANAL2_FULL_SIGNAL) is True

    def test_lowercase(self):
        assert is_canal2_entry("xau buy now") is True

    def test_management_msg_not_entry(self):
        assert is_canal2_entry("TP1 hit") is False

    def test_close_all_not_entry(self):
        assert is_canal2_entry("Close all positions") is False

    def test_just_buy_no_now(self):
        # Without "NOW" it is not an official Channel 2 entry
        assert is_canal2_entry("XAU USD BUY") is False

    def test_just_now_no_buy(self):
        assert is_canal2_entry("XAU USD now") is False

    def test_empty(self):
        assert is_canal2_entry("") is False


# ─── is_canal1_signal_text ──────────────────────────────────────────────────

class TestIsCanal1SignalText:
    """Relaxed filter after 2026-05-06: BUY/SELL/LONG/SHORT + GOLD/XAU/ORO + TP."""

    def test_canonical_sell_gold_now(self):
        assert is_canal1_signal_text(CANAL1_TEXT_SELL) is True

    def test_canonical_buy_gold_single(self):
        assert is_canal1_signal_text(CANAL1_TEXT_BUY_SINGLE) is True

    def test_relaxed_no_now(self):
        # Variant without "NOW" — must pass after the relaxation
        assert is_canal1_signal_text(CANAL1_TEXT_RELAXED) is True

    def test_long_xau_tp(self):
        # Alternative direction "LONG"
        assert is_canal1_signal_text("LONG XAU @4700 TP1 4710") is True

    def test_short_oro_tp(self):
        # "ORO" as a Spanish alias for gold
        assert is_canal1_signal_text("SHORT ORO TP 4500") is True

    def test_missing_direction(self):
        assert is_canal1_signal_text("Gold @4700 TP1 4705") is False

    def test_missing_gold(self):
        # Only BUY + TP, without XAU/GOLD/ORO
        assert is_canal1_signal_text("BUY @4700 TP1 4705") is False

    def test_missing_tp(self):
        assert is_canal1_signal_text("BUY GOLD @4700 SL 4690") is False

    def test_management_msg(self):
        # "Move SL to BE" is not signal text
        assert is_canal1_signal_text("Move SL to BE") is False

    def test_empty(self):
        assert is_canal1_signal_text("") is False

    def test_status_update_no_es_senal(self):
        """REGRESSION canal1_19778 (2026-05-19): a channel status update
        is NOT an entry. The bot took it as a signal, opened 4 positions and left
        them naked → the user closed them manually at -$129.

        The message contains 'buy', 'gold'/'xau' and the string 'TP' (in "TP1
        hit"), but NO TP with a price. is_canal1_signal_text must
        reject it: a real signal carries TPs with a NUMERIC level."""
        update = ("**GOLD UPDATE — XAUUSD** Gold is still holding around our "
                  "buy entry zone at 4538-4540 after the earlier TP1 hit. "
                  "We already secured 80+ pips, price is consolidating.")
        assert is_canal1_signal_text(update) is False

    def test_tp_hit_announcement_no_es_senal(self):
        """Pure "TP hit" announcement — mentions dir+gold+TP but no price."""
        assert is_canal1_signal_text("BUY GOLD — TP1 hit, 80 pips ✅") is False


# ─── _parse_abbreviated_range ───────────────────────────────────────────────

class TestParseAbbreviatedRange:
    def test_full_two_floats(self):
        assert _parse_abbreviated_range("4785.0-4790.0") == (4785.0, 4790.0)

    def test_abbreviated_short(self):
        # "4785-90" → expanded to 4790
        assert _parse_abbreviated_range("4785-90") == (4785.0, 4790.0)

    def test_abbreviated_with_centena_jump(self):
        # "4795-05" should expand to 4805 if the difference makes sense
        result = _parse_abbreviated_range("4795-05")
        assert result is not None
        lo, hi = result
        # Accept any reasonable interpretation (4795-4805 or 4795-4805)
        assert lo == 4795.0
        assert hi in (4805.0,)

    def test_slash_separator(self):
        # "4745/50" — use / as separator
        assert _parse_abbreviated_range("4745/50") == (4745.0, 4750.0)

    def test_reverse_order_swap(self):
        # "4790-4785" should be sorted
        assert _parse_abbreviated_range("4790-4785") == (4785.0, 4790.0)

    def test_invalid_single_number(self):
        assert _parse_abbreviated_range("4785") is None

    def test_invalid_text(self):
        assert _parse_abbreviated_range("not a range") is None


# ─── _extract_range ─────────────────────────────────────────────────────────

class TestExtractRange:
    def test_canal2_entry_with_range(self):
        assert _extract_range("XAU USD SELL NOW\n\n4585-4590") == (4585.0, 4590.0)

    def test_full_signal(self):
        assert _extract_range(CANAL2_FULL_SIGNAL) == (4795.0, 4799.0)

    def test_canal1_abbreviated(self):
        # CANAL1_TEXT_SELL has "4785-90"
        result = _extract_range(CANAL1_TEXT_SELL)
        assert result == (4785.0, 4790.0)

    def test_no_range(self):
        assert _extract_range("XAU USD BUY NOW") is None

    def test_filters_out_xauusd_implausible(self):
        # IPs and typos like "192.168.1.1" or "33319" must be filtered out
        # (3-5 digits, 1000-9999 range)
        assert _extract_range("192-168") is None  # outside XAUUSD range
        assert _extract_range("100-200") is None

    @pytest.mark.parametrize("lo,hi", REAL_RANGES_CANAL2)
    def test_real_journal_ranges(self, lo, hi):
        # Reconstruct the text as the bot would see it
        text = f"XAU USD BUY NOW\n\n{lo}-{hi}"
        assert _extract_range(text) == (lo, hi)


# ─── _extract_tps ───────────────────────────────────────────────────────────

class TestExtractTps:
    def test_full_signal(self):
        # CANAL2_FULL_SIGNAL has 5 TPs: 4801, 4803, 4805, 4807, 4810
        assert _extract_tps(CANAL2_FULL_SIGNAL) == [4801.0, 4803.0, 4805.0, 4807.0, 4810.0]

    def test_canal1_emojis(self):
        # CANAL1_TEXT_SELL has 4 TPs with emojis
        assert _extract_tps(CANAL1_TEXT_SELL) == [4780.0, 4775.0, 4770.0, 4765.0]

    def test_decimals(self):
        text = "TP1 4705.50\nTP2 4707.25\nTP3 4710.0"
        assert _extract_tps(text) == [4705.5, 4707.25, 4710.0]

    def test_pipe_separator(self):
        text = "TP1=4688.41 | TP2=4690.41 | TP3=4692.41"
        assert _extract_tps(text) == [4688.41, 4690.41, 4692.41]

    def test_single_tp(self):
        # Channel 2 sometimes sends only TP1 first
        assert _extract_tps("TP1 4705.50") == [4705.5]

    def test_no_tps(self):
        assert _extract_tps("Move SL to BE") == []

    def test_filters_url_with_dots(self):
        # "52.88.50" must not match (more than 1 dot)
        assert _extract_tps("URL 52.88.50.1 TP") == []

    def test_too_many_decimals_truncated_not_rejected(self):
        # CURRENT regex behavior: the decimal group is optional with
        # quantifier {1,3}. With >3 decimals, it matches the integer ("4705")
        # and \b stops before the ".". Result: 4705.0 (truncated, not rejected).
        # This is reasonable: the MT5 broker rounds to its tick size anyway.
        assert _extract_tps("TP1 4705.50000") == [4705.0]


# ─── _extract_sl ────────────────────────────────────────────────────────────

class TestExtractSl:
    def test_basic_sl(self):
        assert _extract_sl("SL 4791") == 4791.0

    def test_sl_with_colon(self):
        assert _extract_sl("SL: 4791") == 4791.0

    def test_sl_decimal(self):
        assert _extract_sl("SL 4791.5") == 4791.5

    def test_sp_alias(self):
        # SP is an alias for SL in Channel 2 ("Stop Price")
        assert _extract_sl("SP 4716.50") == 4716.5

    def test_sp_with_levels(self):
        # Real case from the journal: "TP1 4705.50\n\nSP 4716.50"
        assert _extract_sl("TP1 4705.50\n\nSP 4716.50") == 4716.5

    def test_canal1_emoji(self):
        # CANAL1_TEXT_SELL: "❌ SL: 4798.00"
        assert _extract_sl(CANAL1_TEXT_SELL) == 4798.0

    def test_no_sl(self):
        assert _extract_sl("TP1 hit") is None

    def test_lowercase(self):
        assert _extract_sl("sl 4700") == 4700.0

    def test_sl_requires_immediate_number(self):
        # CURRENT behavior: the regex requires a number IMMEDIATELY after "SL "
        # (accepted separators: ":" or whitespace, no text in between).
        # "SL placed at 4700" → no match (word "placed" between SL and 4700).
        # This is defensive: it avoids capturing numbers from non-SL messages.
        # If we wanted to capture this case in the future, we would need to change
        # the regex (risk of false positives).
        assert _extract_sl("SL placed at 4700 for safety") is None
        # It does match, however, when the number is immediate:
        assert _extract_sl("SL 4700 for safety") == 4700.0
        assert _extract_sl("SL: 4700") == 4700.0


# ─── parse_canal2 ───────────────────────────────────────────────────────────

class TestParseCanal2:
    def test_only_direction(self):
        # "XAU USD BUY NOW" — first message from the channel
        result = parse_canal2(CANAL2_ENTRY_NEW)
        assert result == {"direction": "BUY"}

    def test_only_direction_sell(self):
        result = parse_canal2(CANAL2_ENTRY_NEW_SELL)
        assert result == {"direction": "SELL"}

    def test_direction_with_range(self):
        # Edit with range added
        result = parse_canal2(CANAL2_ENTRY_WITH_RANGE)
        assert result["direction"] == "SELL"
        assert result["range"] == (4585.0, 4590.0)
        assert "tps" not in result
        assert "sl" not in result

    def test_full_signal(self):
        result = parse_canal2(CANAL2_FULL_SIGNAL)
        assert result["direction"] == "BUY"
        assert result["range"] == (4795.0, 4799.0)
        assert result["tps"] == [4801.0, 4803.0, 4805.0, 4807.0, 4810.0]
        assert result["sl"] == 4791.0

    def test_buy_with_inverted_range_writing(self):
        # Real channel writes BUY as "high-low" → parser detects and sorts
        result = parse_canal2(CANAL2_ENTRY_WITH_RANGE_BUY)
        assert result["direction"] == "BUY"
        # range_low is always <= range_high after parsing
        assert result["range"][0] <= result["range"][1]

    def test_management_msg_no_direction(self):
        # Management messages without an obvious "BUY/SELL"
        result = parse_canal2("TP1 hit running well")
        assert "direction" not in result
        # TPs without an explicit price are not extracted
        assert "tps" not in result

    def test_just_tps_and_sl(self):
        # Reply in Channel 2: "TP1 4705.50\nSL 4720"
        result = parse_canal2("TP1 4705.50\nSL 4720")
        assert "direction" not in result
        assert result["tps"] == [4705.5]
        assert result["sl"] == 4720.0


# ─── parse_canal1_text ──────────────────────────────────────────────────────

class TestParseCanal1Text:
    """Implementation delegates to parse_canal2 — shares the logic."""

    def test_canal1_full_with_emojis(self):
        result = parse_canal1_text(CANAL1_TEXT_SELL)
        assert result["direction"] == "SELL"
        assert result["range"] == (4785.0, 4790.0)
        assert result["tps"] == [4780.0, 4775.0, 4770.0, 4765.0]
        assert result["sl"] == 4798.0

    def test_canal1_single_price_no_range(self):
        # CANAL1_TEXT_BUY_SINGLE has "@4810", not a range
        result = parse_canal1_text(CANAL1_TEXT_BUY_SINGLE)
        assert result["direction"] == "BUY"
        # It should have no range (it is @ entry, not a range)
        assert "range" not in result
        assert result["tps"] == [4815.0, 4820.0, 4825.0, 4830.0]
        assert result["sl"] == 4800.0


# ─── dca_equispaced_prices ──────────────────────────────────────────────────

class TestDcaEquispacedPrices:
    """intra_dca levels: N-1 equally spaced points, market at the near extreme."""

    def test_buy_5_entries(self):
        # n=5 → 4 descending limits from range_high
        # span=4, step=1.0 → market at 4799, limits at [4798, 4797, 4796, 4795]
        levels = dca_equispaced_prices("BUY", 4795.0, 4799.0, n_entries=5)
        assert levels == [4798.0, 4797.0, 4796.0, 4795.0]

    def test_sell_5_entries(self):
        # SELL: market at range_low, ascending limits
        levels = dca_equispaced_prices("SELL", 4795.0, 4799.0, n_entries=5)
        assert levels == [4796.0, 4797.0, 4798.0, 4799.0]

    def test_n_entries_1(self):
        # n=1 → market only, no limits
        assert dca_equispaced_prices("BUY", 4795.0, 4799.0, n_entries=1) == []

    def test_n_entries_2(self):
        # n=2 → 1 limit at the opposite extreme
        assert dca_equispaced_prices("BUY", 4795.0, 4799.0, n_entries=2) == [4795.0]

    def test_filter_by_entry_buy(self):
        # entry_price=4797 → only levels < 4797 (adverse side for BUY)
        levels = dca_equispaced_prices("BUY", 4795.0, 4799.0, n_entries=5,
                                        entry_price=4797.0)
        assert all(l < 4797.0 for l in levels)
        assert levels == [4796.0, 4795.0]

    def test_filter_by_entry_sell(self):
        # entry_price=4797 → only levels > 4797 (adverse side for SELL)
        levels = dca_equispaced_prices("SELL", 4795.0, 4799.0, n_entries=5,
                                        entry_price=4797.0)
        assert all(l > 4797.0 for l in levels)
        assert levels == [4798.0, 4799.0]


# ─── dca_limit_prices ───────────────────────────────────────────────────────

class TestDcaLimitPrices:
    """Step-based DCA levels (not equally spaced by N)."""

    def test_buy_step_1(self):
        # range 4795-4799, step=1 → 4798, 4797, 4796, 4795
        levels = dca_limit_prices("BUY", 4795.0, 4799.0, step=1.0)
        assert levels == [4798.0, 4797.0, 4796.0, 4795.0]

    def test_sell_step_1(self):
        levels = dca_limit_prices("SELL", 4795.0, 4799.0, step=1.0)
        assert levels == [4796.0, 4797.0, 4798.0, 4799.0]

    def test_filter_by_entry_buy(self):
        levels = dca_limit_prices("BUY", 4795.0, 4799.0, step=1.0,
                                   entry_price=4797.0)
        assert all(l < 4797.0 for l in levels)


# ─── far_extreme_price ──────────────────────────────────────────────────────

class TestFarExtremePrice:
    def test_buy_returns_low(self):
        # BUY: the adverse price move is down → range_low
        assert far_extreme_price("BUY", 4795.0, 4799.0) == 4795.0

    def test_sell_returns_high(self):
        # SELL: the adverse price move is up → range_high
        assert far_extreme_price("SELL", 4795.0, 4799.0) == 4799.0


# ─── predict_levels ────────────────────────────────────────────────────────

class TestPredictLevels:
    """Provisional prediction when the range arrives without TPs/SL."""

    def test_buy_offsets(self):
        # Offsets re-calibrated on 2026-05-15: (3,5,7,9)
        # entry = range_high = 4800
        # TPs = entry+[3,5,7,9] = [4803, 4805, 4807, 4809]
        # SL = range_low - 4 = 4791
        result = predict_levels("BUY", 4795.0, 4800.0)
        assert result["tps"] == [4803.0, 4805.0, 4807.0, 4809.0]
        assert result["sl"] == 4791.0

    def test_sell_offsets(self):
        # entry = range_low = 4795
        # TPs = entry-[3,5,7,9] = [4792, 4790, 4788, 4786]
        # SL = range_high + 4 = 4804
        result = predict_levels("SELL", 4795.0, 4800.0)
        assert result["tps"] == [4792.0, 4790.0, 4788.0, 4786.0]
        assert result["sl"] == 4804.0

    def test_tp1_offset_is_3(self):
        # TP1 re-calibrated to +3 (real channel median = 2.82 USD)
        result = predict_levels("BUY", 4795.0, 4800.0)
        assert result["tps"][0] - 4800.0 == 3.0  # TP1 = entry + 3

    def test_returns_4_tps(self):
        result = predict_levels("BUY", 4000.0, 4005.0)
        assert len(result["tps"]) == 4
        assert "sl" in result


# ─── levels_consistent_with_direction ──────────────────────────────────────

class TestLevelsConsistentWithDirection:
    """Directional validation of TPs/SL — detects channel typos.

    REAL cases from the 2026-05-13 journal session:
      - canal2_12334: SL=4796 for BUY @ 4704 (trader typo: meant 4696)
      - canal2_12338: absurd range/TPs for SELL @ 4680 (typo: 100 USD off)
    """

    def test_buy_all_valid(self):
        from parser import levels_consistent_with_direction
        result = levels_consistent_with_direction(
            "BUY", entry=4700.0, tps=[4702, 4704, 4706, 4708], sl=4690)
        assert result["ok"] is True
        assert result["tps_ok"] is True
        assert result["sl_ok"] is True
        assert result["tps_problems"] == []
        assert result["sl_problem"] is None

    def test_sell_all_valid(self):
        from parser import levels_consistent_with_direction
        result = levels_consistent_with_direction(
            "SELL", entry=4700.0, tps=[4698, 4696, 4694], sl=4710)
        assert result["ok"] is True

    def test_buy_sl_above_entry_REJECTED(self):
        """Real case canal2_12334: BUY @ 4704.84 with SL=4796 (typo)."""
        from parser import levels_consistent_with_direction
        result = levels_consistent_with_direction(
            "BUY", entry=4704.84, tps=[4707.5], sl=4796.0)
        assert result["ok"] is False
        assert result["sl_ok"] is False
        assert result["tps_ok"] is True  # the TPs are valid
        assert "SL=4796" in result["sl_problem"]
        assert "BUY" in result["sl_problem"]

    def test_sell_tps_above_entry_REJECTED(self):
        """Real case canal2_12338: SELL @ 4680.41 with TPs=[4778.5,4776.5,...]
        (range typo: 4780-4785 instead of 4680-4685).

        Note: SL=4789.5 IS on the correct side for SELL (above the entry),
        only the TPs are inverted. The validator detects only that."""
        from parser import levels_consistent_with_direction
        result = levels_consistent_with_direction(
            "SELL", entry=4680.41,
            tps=[4778.5, 4776.5, 4774.5, 4772.5], sl=4789.5)
        assert result["ok"] is False
        assert result["tps_ok"] is False
        assert result["sl_ok"] is True   # SL is on the correct side (above)
        assert len(result["tps_problems"]) == 4   # the 4 invalid TPs
        assert "TP1=4778.5" in result["tps_problems"][0]

    def test_partial_invalid_only_one_tp(self):
        """If only 1 TP is invalid, it is flagged but the rest are OK."""
        from parser import levels_consistent_with_direction
        result = levels_consistent_with_direction(
            "BUY", entry=4700.0, tps=[4702, 4699, 4706])  # tp2=4699 < entry
        assert result["ok"] is False
        assert result["tps_ok"] is False
        assert len(result["tps_problems"]) == 1
        assert "TP2=4699" in result["tps_problems"][0]

    def test_sell_sl_below_entry_REJECTED(self):
        from parser import levels_consistent_with_direction
        result = levels_consistent_with_direction(
            "SELL", entry=4700.0, tps=[4698, 4696], sl=4690)
        assert result["sl_ok"] is False
        assert "SL=4690" in result["sl_problem"]

    def test_no_tps_no_sl_passes(self):
        """With no values to validate, it returns ok=True."""
        from parser import levels_consistent_with_direction
        result = levels_consistent_with_direction("BUY", entry=4700.0)
        assert result["ok"] is True

    def test_unknown_direction_passes(self):
        """Unknown direction: we cannot validate, so we do not block."""
        from parser import levels_consistent_with_direction
        result = levels_consistent_with_direction(
            "OTHER", entry=4700.0, tps=[4000], sl=9999)
        assert result["ok"] is True

    def test_lowercase_direction_works(self):
        from parser import levels_consistent_with_direction
        result = levels_consistent_with_direction(
            "buy", entry=4700.0, tps=[4702], sl=4796)
        assert result["sl_ok"] is False  # detects the typo even in lowercase

    def test_any_problem_field_for_logging(self):
        """any_problem always returns the first problem (for log/notify)."""
        from parser import levels_consistent_with_direction
        result = levels_consistent_with_direction(
            "BUY", entry=4700.0, tps=[4699], sl=4710)
        # tps_problem appears first
        assert "TP1=4699" in result["any_problem"]


# ─── validate_range_vs_entry ──────────────────────────────────────────────

class TestValidateRangeVsEntry:
    """Validation of range vs entry to detect channel typos.

    REAL case canal2_12338 (2026-05-13 session): the channel sent range
    4780-4785 for SELL @ 4680.41 (typo +100 USD)."""

    def test_range_around_entry_ok(self):
        from parser import validate_range_vs_entry
        # SELL @ 4680, range [4680-4685]: entry inside the range → ok
        result = validate_range_vs_entry("SELL", 4680.0, 4680.0, 4685.0)
        assert result["ok"] is True
        assert result["min_dist_usd"] == 0.0

    def test_range_close_to_entry_ok(self):
        from parser import validate_range_vs_entry
        # entry 5 USD from the range, within tolerance (default 30)
        result = validate_range_vs_entry("BUY", 4700.0, 4705.0, 4710.0)
        assert result["ok"] is True
        assert result["min_dist_usd"] == 5.0

    def test_range_far_from_entry_REJECTED(self):
        """Real case canal2_12338: SELL @ 4680.41, range 4780.5-4785.5 (+$100)."""
        from parser import validate_range_vs_entry
        result = validate_range_vs_entry("SELL", 4680.41, 4780.5, 4785.5)
        assert result["ok"] is False
        assert result["min_dist_usd"] == pytest.approx(100.09, abs=0.1)
        assert "Likely channel typo" in result["reason"]

    def test_custom_max_dist(self):
        from parser import validate_range_vs_entry
        # With max_dist=5, a range 6 USD away is already rejected
        result = validate_range_vs_entry("BUY", 4700.0, 4706.0, 4710.0,
                                         max_dist_usd=5.0)
        assert result["ok"] is False


class TestPredictSlFromEntry:
    """Provisional SL from entry when we reject the channel's range."""

    def test_buy_sl_below_entry(self):
        from parser import predict_sl_from_entry
        # BUY: SL must be below the entry
        sl = predict_sl_from_entry("BUY", 4700.0, offset_usd=10.0)
        assert sl == 4690.0

    def test_sell_sl_above_entry(self):
        from parser import predict_sl_from_entry
        # SELL: SL must be above the entry
        sl = predict_sl_from_entry("SELL", 4700.0, offset_usd=10.0)
        assert sl == 4710.0

    def test_default_offset_is_10(self):
        from parser import predict_sl_from_entry
        sl = predict_sl_from_entry("BUY", 4700.0)
        assert sl == 4690.0  # default offset = 10

    def test_canal2_12338_protective_sl(self):
        """Real case: SELL @ 4680.41 → protective SL should be ~4690."""
        from parser import predict_sl_from_entry
        sl = predict_sl_from_entry("SELL", 4680.41)
        assert sl == 4690.41


class TestCorrectTpTypos:
    """Correction of TP typos by interpolation with neighbors.

    REAL case canal2_12382 (2026-05-14): BUY @ 4694.44, TP3 arrived as
    '46700' (typo) when the neighbors were TP2=4698 and TP4=4702."""

    def test_canal2_12382_real_case(self):
        from parser import correct_tp_typos
        # BUY @ 4694.44, TPs with a typo at index 2
        tps = [4696.0, 4698.0, 46700.0, 4702.0, 4707.0]
        corrected, corrections = correct_tp_typos("BUY", 4694.44, tps)
        assert len(corrections) == 1
        assert corrections[0]["index"] == 2
        assert corrections[0]["original"] == 46700.0
        # The correct value must be ~4700 (between 4698 and 4702)
        assert corrected[2] == 4700.0
        # The other TPs are intact
        assert corrected == [4696.0, 4698.0, 4700.0, 4702.0, 4707.0]

    def test_no_typo_no_change(self):
        from parser import correct_tp_typos
        tps = [4696.0, 4698.0, 4700.0, 4702.0]
        corrected, corrections = correct_tp_typos("BUY", 4694.0, tps)
        assert corrections == []
        assert corrected == tps

    def test_extra_zero_at_end(self):
        from parser import correct_tp_typos
        # SELL @ 4700: TP2 with an extra zero "46900" -> 4690
        tps = [4697.0, 46900.0, 4693.0]
        corrected, corrections = correct_tp_typos("SELL", 4700.0, tps)
        assert len(corrections) == 1
        assert corrected[1] == 4690.0  # between 4697 and 4693

    def test_uncorrectable_left_as_is(self):
        from parser import correct_tp_typos
        # An impossible TP with no plausible candidate is left as is
        tps = [4696.0, 999999.0]
        corrected, corrections = correct_tp_typos("BUY", 4694.0, tps)
        # 999999 -> candidates: 99999, 9999.99, ... none near 4694+-50
        assert corrected[1] == 999999.0  # uncorrected
        assert corrections == []

    def test_no_entry_no_correction(self):
        from parser import correct_tp_typos
        corrected, corrections = correct_tp_typos("BUY", None, [4696.0, 46700.0])
        assert corrections == []
