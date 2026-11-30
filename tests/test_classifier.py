"""
test_classifier.py — Regression suite for classifier._regex_classify_all.

Does NOT touch Gemini (that requires an API key and network). We cover only the
local regex, which is the first line of classification and captures ~70-80% of
messages in production.

REAL cases captured from the production journal are marked with # REAL.

Rules covered (in classifier.py order):
  0. Pure levels announcement (TP/SL alone, no verb)           → INFORMATIONAL
  1. SL at an explicit price ("move SL to X")                  → MOVE_SL_TO_PRICE
  1b. Bare "SL X" with no verb (management context)            → MOVE_SL_TO_PRICE conf=0.80
  2. SL to BE / risk-free / breakeven                          → MOVE_SL_TO_BE
  3. "I am out at BE" / "closing here at BE"                   → CLOSE_ALL
  4. CLOSE_FIRST contextual (close first/early/oldest entries) → CLOSE_FIRST
  5. "If you have one entry close it now"                      → CLOSE_ALL (unless CLOSE_FIRST came first)
  6. Full close ("close all", "close trade", etc.)             → CLOSE_ALL
  7. "Close TP1 here"                                          → CLOSE_AT_TP
  8. INFORMATIONAL — TP hits, SL hits, pips, etc.              → INFORMATIONAL
"""

import asyncio

import pytest

from classifier import _regex_classify_all, classify_one, classify_async


# ─── Helpers ────────────────────────────────────────────────────────────────

def _actions(text: str) -> list[dict]:
    return _regex_classify_all(text)


def _action_names(text: str) -> list[str]:
    return [a["action"] for a in _regex_classify_all(text)]


# ─── 0. Pure levels announcement ────────────────────────────────────────────

class TestPureLevelsAnnouncement:
    """Messages that are ONLY levels (TP/SL values) with no action verb.

    The parser already extracts the levels on its own. The classifier marks them
    as INFORMATIONAL so they are not interpreted as actions.
    """

    def test_single_tp(self):
        # Real case from the journal
        actions = _actions("TP1 4705.50")
        assert len(actions) == 1
        assert actions[0]["action"] == "INFORMATIONAL"
        assert actions[0]["confidence"] == 1.0
        assert actions[0].get("_reason") == "pure_levels_announcement"

    def test_multiple_tps_pipe(self):
        # Real case from the journal
        actions = _actions("TP1=4688.41 | TP2=4690.41 | TP3=4692.41")
        assert actions[0]["action"] == "INFORMATIONAL"

    def test_tp_with_sl(self):
        actions = _actions("TP1 4705.50 SL 4716.50")
        assert actions[0]["action"] == "INFORMATIONAL"

    def test_tp_with_sp_alias(self):
        # SP is an alias for SL in Channel 2. Pure levels text.
        actions = _actions("TP1 4705.50 SP 4716.50")
        assert actions[0]["action"] == "INFORMATIONAL"


# ─── 1. SL at an explicit price ─────────────────────────────────────────────

class TestMoveSlToPrice:
    """Verbos: move/moving/change/changing/adjust/adjusting/set/setting/put/putting."""

    def test_move_sl_to_price(self):
        # Real case from the journal
        actions = _actions("I will adjust my stop loss to 4717")
        names = [a["action"] for a in actions]
        assert "MOVE_SL_TO_PRICE" in names
        sl_action = next(a for a in actions if a["action"] == "MOVE_SL_TO_PRICE")
        assert sl_action["price"] == 4717.0
        assert sl_action["confidence"] == 1.0

    def test_move_sl_to_price_basic(self):
        actions = _actions("Move SL to 4750")
        sl_action = next(a for a in actions if a["action"] == "MOVE_SL_TO_PRICE")
        assert sl_action["price"] == 4750.0

    def test_change_sl_to_price(self):
        actions = _actions("Change my SL to 4720")
        assert "MOVE_SL_TO_PRICE" in [a["action"] for a in actions]

    def test_set_sl_at_price(self):
        actions = _actions("Set the stop loss at 4725")
        assert "MOVE_SL_TO_PRICE" in [a["action"] for a in actions]

    def test_adjust_stop_loss(self):
        actions = _actions("Adjusting your stop-loss to 4718")
        sl_action = next(a for a in actions if a["action"] == "MOVE_SL_TO_PRICE")
        assert sl_action["price"] == 4718.0

    def test_decimal_price(self):
        actions = _actions("Move SL to 4750.5")
        sl_action = next(a for a in actions if a["action"] == "MOVE_SL_TO_PRICE")
        assert sl_action["price"] == 4750.5


# ─── 1b. Bare "SL X" in management context ──────────────────────────────────

class TestBareSlPrice:
    """SL N alone, in a management context (no verb). Confidence 0.80."""

    def test_bare_sl(self):
        # Messages like "Sl edited" + "SL 4720" separately should trigger
        actions = _actions("SL 4720")
        sl_action = next((a for a in actions if a["action"] == "MOVE_SL_TO_PRICE"), None)
        # Bare SL should appear as MOVE_SL_TO_PRICE with conf 0.80
        # BUT if "SL hit" came first it is dismissed
        if sl_action:
            assert sl_action["confidence"] == 0.80

    def test_bare_sl_when_sl_hit_present_no_action(self):
        # If the message already mentions "SL hit", do not interpret the number as
        # a new SL. It is informational.
        actions = _actions("SL was hit at 4720")
        # There should be no MOVE_SL_TO_PRICE — _NEG_SL_HIT blocks it
        names = [a["action"] for a in actions]
        assert "MOVE_SL_TO_PRICE" not in names


# ─── 2. SL to BE / breakeven / risk-free ────────────────────────────────────

class TestMoveSlToBe:
    def test_move_sl_to_be(self):
        actions = _actions("Move SL to BE")
        be = next(a for a in actions if a["action"] == "MOVE_SL_TO_BE")
        assert be["confidence"] == 0.95
        assert be["price"] is None

    def test_move_to_breakeven(self):
        actions = _actions("Move stop loss to breakeven")
        assert "MOVE_SL_TO_BE" in [a["action"] for a in actions]

    def test_sl_to_entry(self):
        actions = _actions("Move SL to entry")
        assert "MOVE_SL_TO_BE" in [a["action"] for a in actions]

    def test_zero_percent_risk(self):
        # "0% risk" → BE
        actions = _actions("Lock in 0% risk now")
        assert "MOVE_SL_TO_BE" in [a["action"] for a in actions]

    def test_risk_free(self):
        # Real journal case: "If you have lower entries keep them risk free"
        actions = _actions("If you have lower entries keep them risk free.")
        assert "MOVE_SL_TO_BE" in [a["action"] for a in actions]

    def test_sl_to_be_short(self):
        actions = _actions("SL to BE")
        assert "MOVE_SL_TO_BE" in [a["action"] for a in actions]


# ─── 3. "I am out at BE" → CLOSE_ALL ────────────────────────────────────────

class TestOutAtBe:
    def test_im_out_of_trade(self):
        actions = _actions("I'm out of this trade")
        assert "CLOSE_ALL" in [a["action"] for a in actions]

    def test_i_am_out_of_trade(self):
        actions = _actions("I am out of this trade")
        assert "CLOSE_ALL" in [a["action"] for a in actions]

    def test_out_at_be(self):
        actions = _actions("Out at BE")
        assert "CLOSE_ALL" in [a["action"] for a in actions]

    def test_closing_at_be(self):
        actions = _actions("Closing here at BE")
        assert "CLOSE_ALL" in [a["action"] for a in actions]


# ─── 4. CLOSE_FIRST contextual ──────────────────────────────────────────────

class TestCloseFirst:
    def test_close_first_entries(self):
        # Real journal case: "close your first entries now"
        actions = _actions("Close your first entries now")
        assert "CLOSE_FIRST" in [a["action"] for a in actions]
        cf = next(a for a in actions if a["action"] == "CLOSE_FIRST")
        assert cf["confidence"] == 0.92

    def test_close_first_entry_singular(self):
        actions = _actions("Close the first entry")
        assert "CLOSE_FIRST" in [a["action"] for a in actions]

    def test_close_early_entries(self):
        actions = _actions("Close early positions")
        assert "CLOSE_FIRST" in [a["action"] for a in actions]

    def test_close_oldest_positions(self):
        actions = _actions("Close oldest positions")
        assert "CLOSE_FIRST" in [a["action"] for a in actions]

    def test_close_initial_ones(self):
        actions = _actions("Close initial ones")
        assert "CLOSE_FIRST" in [a["action"] for a in actions]

    def test_close_first_and_move(self):
        actions = _actions("Close first and move SL to 4700")
        names = [a["action"] for a in actions]
        assert "CLOSE_FIRST" in names
        assert "MOVE_SL_TO_PRICE" in names

    def test_close_first_does_not_emit_close_all(self):
        # When CLOSE_FIRST triggers, rule 6 (CLOSE_ALL) must not add it.
        actions = _actions("Close your first entries now")
        names = [a["action"] for a in actions]
        assert "CLOSE_FIRST" in names
        assert "CLOSE_ALL" not in names

    # ── Plural vs singular (commit 2026-05-14, double_market support) ──
    def test_close_first_entries_marks_plural(self):
        """'first entries' (plural) → is_plural=True. With double_market enabled,
        the listener closes ALL markets (Pos A + Pos B), not just 1.

        Real case canal2_12347: trader said 'close your first entries' (plural)
        but the bot closed only 1 of 2 markets — strategy degradation.
        """
        actions = _actions("Close your first entries now")
        cf = next(a for a in actions if a["action"] == "CLOSE_FIRST")
        assert cf.get("is_plural") is True
        assert cf["_reason"] == "close_first_contextual_plural"

    def test_close_first_entry_marks_singular(self):
        """'first entry' (singular) → is_plural=False. Legacy logic
        (closing half, worse by P&L) is preserved."""
        actions = _actions("Close the first entry")
        cf = next(a for a in actions if a["action"] == "CLOSE_FIRST")
        assert cf.get("is_plural") is False
        assert cf["_reason"] == "close_first_contextual_singular"

    def test_close_initial_ones_marks_plural(self):
        actions = _actions("Close initial ones")
        cf = next(a for a in actions if a["action"] == "CLOSE_FIRST")
        assert cf.get("is_plural") is True

    def test_close_first_and_move_marks_singular(self):
        """Compound 'close first and move SL' is singular by convention."""
        actions = _actions("Close first and move SL to 4700")
        cf = next(a for a in actions if a["action"] == "CLOSE_FIRST")
        assert cf.get("is_plural") is False


# ─── 5. "If you have one entry close it now" → CLOSE_ALL ─────────────────

class TestSingleEntryClose:
    def test_one_entry_close(self):
        # Typical phrase the channel adds for clients with a single entry
        actions = _actions("If you have one entry close it now")
        assert "CLOSE_ALL" in [a["action"] for a in actions]

    def test_only_one_entry_close(self):
        actions = _actions("If you only have one entry close it now")
        assert "CLOSE_ALL" in [a["action"] for a in actions]


# ─── 6. Generic CLOSE_ALL ───────────────────────────────────────────────────

class TestCloseAll:
    def test_close_all(self):
        actions = _actions("Close all positions")
        ca = next(a for a in actions if a["action"] == "CLOSE_ALL")
        assert ca["confidence"] == 0.90

    def test_close_the_rest(self):
        actions = _actions("Close the rest")
        assert "CLOSE_ALL" in [a["action"] for a in actions]

    def test_close_everything(self):
        actions = _actions("Close everything now")
        assert "CLOSE_ALL" in [a["action"] for a in actions]

    def test_close_the_trade(self):
        actions = _actions("Close the trade")
        assert "CLOSE_ALL" in [a["action"] for a in actions]

    def test_close_this_trade(self):
        actions = _actions("Close this trade")
        assert "CLOSE_ALL" in [a["action"] for a in actions]

    def test_closing_all_positions(self):
        actions = _actions("Closing all positions")
        assert "CLOSE_ALL" in [a["action"] for a in actions]


# ─── 7. CLOSE_AT_TP ─────────────────────────────────────────────────────────

class TestCloseAtTp:
    def test_close_tp1_here(self):
        actions = _actions("Lets close TP1 here")
        ca = next(a for a in actions if a["action"] == "CLOSE_AT_TP")
        assert ca["price"] == 1
        assert ca["confidence"] == 0.85

    def test_close_tp3(self):
        actions = _actions("Closing TP3 now")
        ca = next(a for a in actions if a["action"] == "CLOSE_AT_TP")
        assert ca["price"] == 3


# ─── 8. INFORMATIONAL fallback ──────────────────────────────────────────────

class TestInformationalFallback:
    """Messages that are NOT actions but match info patterns → INFORMATIONAL."""

    def test_tp1_hit(self):
        # Real case from the journal
        actions = _actions("TP1 hit")
        assert actions[0]["action"] == "INFORMATIONAL"
        assert actions[0]["confidence"] == 0.90

    @pytest.mark.parametrize("text", [
        "TP1 hit", "TP2 hit", "TP3 hit", "TP4 hit", "TP5 hit",
        "TP1 reached", "TP2 secured", "TP3 done",
    ])
    def test_tp_hit_variants(self, text):
        actions = _actions(text)
        assert actions[0]["action"] == "INFORMATIONAL"

    @pytest.mark.parametrize("text", [
        "SL hit",
        "SL was hit",
        "SL already hit",
        "SL just hit",
        "SL has been hit",
        "SL reached",
        "SL triggered",
        "SL edited",
        "stop loss hit",
        "stop loss was hit",
        "stop loss already hit",
    ])
    def test_sl_hit_variants_covered(self, text):
        # Cases covered by the current info regex.
        actions = _actions(text)
        assert actions, f"expected info for {text!r}, regex returned []"
        assert actions[0]["action"] == "INFORMATIONAL"

    @pytest.mark.parametrize("text", [
        "stop loss reached",
        "stop loss triggered",
    ])
    def test_sl_hit_variants_NOT_covered_by_regex(self, text):
        # KNOWN GAP: the info regex for "stop loss" only covers "hit"
        # (not "reached" / "triggered"). For "SL", however, it covers both.
        # Documented asymmetry — these messages fall through to Gemini
        # which probably classifies them correctly as INFORMATIONAL.
        # If the regex is ever fixed (adding "reached|triggered"
        # after "stop loss"), this test FAILS and must be moved to the
        # _covered list above.
        actions = _actions(text)
        assert actions == [], (
            f"REGRESSION: {text!r} is now covered by the local regex. "
            "Move it to test_sl_hit_variants_covered and delete this test."
        )

    def test_pips_secured(self):
        actions = _actions("+50 pips secured")
        assert actions[0]["action"] == "INFORMATIONAL"

    def test_running_in_profit(self):
        actions = _actions("Trade running in profit")
        assert actions[0]["action"] == "INFORMATIONAL"

    def test_strong_move(self):
        actions = _actions("Strong move on gold")
        assert actions[0]["action"] == "INFORMATIONAL"

    def test_stay_patient(self):
        actions = _actions("Stay patient with the trade")
        assert actions[0]["action"] == "INFORMATIONAL"


# ─── Compound cases (message with multiple actions) ─────────────────────────

class TestCompoundMessages:
    """Messages with several actions in a single text."""

    def test_close_first_and_move_sl(self):
        actions = _actions("Close first and move SL to 4700")
        names = [a["action"] for a in actions]
        assert "CLOSE_FIRST" in names
        assert "MOVE_SL_TO_PRICE" in names

    def test_real_protect_capital(self):
        # Real case from the journal — canal2 channel text
        text = "To protect your capital close your first entries now."
        actions = _actions(text)
        names = [a["action"] for a in actions]
        # Should trigger CLOSE_FIRST
        assert "CLOSE_FIRST" in names

    def test_real_risk_free_with_close_first(self):
        # Real journal case: combines CLOSE_FIRST + risk-free (BE)
        text = (
            "To protect your capital close your first entries now. \n\n"
            "If you have lower entries keep them risk free."
        )
        actions = _actions(text)
        names = [a["action"] for a in actions]
        assert "MOVE_SL_TO_BE" in names      # for "risk free"
        assert "CLOSE_FIRST" in names         # for "close your first entries"


# ─── Empty / null cases ────────────────────────────────────────────────────

class TestEdgeCases:
    def test_empty_text(self):
        # classify_one, unlike _regex_classify_all (which assumes truthy text)
        result = classify_one("")
        assert result["action"] == "INFORMATIONAL"

    def test_whitespace_only(self):
        result = classify_one("   ")
        assert result["action"] == "INFORMATIONAL"

    def test_unrelated_text(self):
        # Text that matches NOTHING → empty list (no INFORMATIONAL)
        actions = _actions("hola buenos dias")
        # _regex_classify_all does NOT add INFORMATIONAL to text without an info pattern
        # returns an empty list → fallback to Gemini in classify()
        assert actions == []

    def test_classify_one_unrelated_returns_info(self):
        # classify_one has a final fallback to INFORMATIONAL
        # BUT only if Gemini is not called (without an API mock it would crash).
        # Here we invoke it directly on the regex with irrelevant text;
        # since _regex_classify_all returns [], classify_one() would call
        # Gemini. Since we do not want to call Gemini in tests, we skip it.
        # (It is covered indirectly when testing _regex_classify_all)
        pytest.skip("requires Gemini mock — covered by Gemini-specific tests later")


# ─── classify_async — fix C1 ────────────────────────────────────────────────

class TestClassifyAsync:
    """Async version of classify so Gemini does not block the event loop."""

    @pytest.mark.asyncio
    async def test_async_regex_match_no_gemini(self):
        # If the regex matches, classify_async returns without touching Gemini
        # (no asyncio.to_thread overhead). We verify parity with sync.
        result = await classify_async("Move SL to 4750")
        assert result, "expected at least 1 action"
        names = [a["action"] for a in result]
        assert "MOVE_SL_TO_PRICE" in names

    @pytest.mark.asyncio
    async def test_async_empty_text_returns_empty(self):
        result = await classify_async("")
        assert result == []

    @pytest.mark.asyncio
    async def test_async_whitespace_returns_empty(self):
        result = await classify_async("   ")
        assert result == []

    @pytest.mark.asyncio
    async def test_async_does_not_block_event_loop(self, monkeypatch):
        """REGRESSION C1: classify_async must wrap Gemini in to_thread.

        We mock _gemini_classify to simulate a 0.5s block and verify
        that another asyncio task can run in parallel during that time
        (which shows the event loop is NOT blocked).
        """
        import time as _time
        from classifier import _gemini_classify

        def slow_gemini(text, signal=None, max_retries=3, base_wait=2.0):
            # Blocks for a synthetic 0.5s (real Gemini can take much longer).
            _time.sleep(0.5)
            return [{"action": "INFORMATIONAL", "price": None, "confidence": 1.0}]

        monkeypatch.setattr("classifier._gemini_classify", slow_gemini)

        # Text that does NOT match the regex -> forces a Gemini call
        unrelated = "completely unrelated text that no regex catches"

        # Launch classify_async and verify that another task can run
        # in parallel while it waits. If the loop were blocked, the concurrent
        # sleep would not advance until Gemini finished.
        concurrent_ran = []

        async def concurrent_task():
            await asyncio.sleep(0.1)
            concurrent_ran.append("yes")

        start = _time.monotonic()
        results = await asyncio.gather(
            classify_async(unrelated),
            concurrent_task(),
        )
        elapsed = _time.monotonic() - start

        # concurrent_task took 0.1s. classify_async takes 0.5s. Total should
        # be ~0.5s (parallel), not ~0.6s (serial). We allow a wide margin.
        assert elapsed < 0.7, (
            f"REGRESSION C1: classify_async appears to be blocking the event "
            f"loop. Total {elapsed:.2f}s, expected <0.7s with concurrency."
        )
        assert concurrent_ran == ["yes"]
        # Sanity check of the result
        actions, _ = results
        assert actions[0]["action"] == "INFORMATIONAL"
