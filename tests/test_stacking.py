"""Stacking: split an authorized lot into legs without ever exceeding it."""
import pytest

import executor


class TestSplitStack:
    def test_example_005_becomes_five_legs(self):
        assert executor.split_stack(0.05, step=0.01, min_lot=0.01) == \
            [0.01] * 5

    def test_003_becomes_three_legs(self):
        assert executor.split_stack(0.03, step=0.01, min_lot=0.01) == \
            [0.01] * 3

    def test_below_min_returns_empty(self):
        assert executor.split_stack(0.005, step=0.01, min_lot=0.01) == []

    def test_max_legs_caps_the_count(self):
        legs = executor.split_stack(0.10, step=0.01, min_lot=0.01, max_legs=5)
        assert len(legs) == 5
        assert sum(legs) == pytest.approx(0.10)

    def test_leg_max_caps_total_instead_of_exceeding(self):
        legs = executor.split_stack(0.50, step=0.01, min_lot=0.01,
                                    max_legs=5, leg_max=0.02)
        assert len(legs) == 5
        assert all(l <= 0.02 + 1e-9 for l in legs)
        assert sum(legs) == pytest.approx(0.10)
        assert sum(legs) <= 0.50

    def test_never_exceeds_authorized(self):
        for total in (0.011, 0.019, 0.099, 0.1234, 2.73):
            legs = executor.split_stack(total, step=0.01, min_lot=0.01,
                                        max_legs=10)
            assert sum(legs) <= total + 1e-9
            assert all(l >= 0.01 - 1e-9 for l in legs)
            assert all(abs((l / 0.01) - round(l / 0.01)) < 1e-6 for l in legs)

    def test_non_multiple_is_rounded_down(self):
        legs = executor.split_stack(0.055, step=0.01, min_lot=0.01)
        assert sum(legs) == pytest.approx(0.05)

    def test_zero_or_negative(self):
        assert executor.split_stack(0) == []
        assert executor.split_stack(-1) == []

    def test_single_leg_when_total_equals_min(self):
        assert executor.split_stack(0.01, step=0.01, min_lot=0.01) == [0.01]


class TestStackComments:
    def test_stack_leg_comment_maps_to_signal(self):
        assert executor._parse_signal_id_from_comment("c1_123_S2") == \
            ("canal1", 123)
        assert executor._parse_signal_id_from_comment("c1_123_S10") == \
            ("canal1", 123)

    def test_stack_leg_is_not_a_duplicate_market(self):
        # The base leg and its _S legs are one signal, not duplicates.
        assert executor._parse_signal_id_from_comment("c1_123") == \
            executor._parse_signal_id_from_comment("c1_123_S2")
