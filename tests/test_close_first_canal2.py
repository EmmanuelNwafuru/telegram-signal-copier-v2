"""
test_close_first_canal2.py — Strategy C: TP=BE + time-stop.

When CLOSE_FIRST arrives on Channel 2:
  - If price is in profit by > +0.5 pts from entry: apply the classic logic
    (close n//2 at market, already validated in other tests).
  - If there's NO profit (price <= entry+0.5): BE RESCUE branch:
        1. Set TP=BE on ALL 5 positions (don't close anything at market).
        2. 60s time-stop: if positions are still open when it expires,
           close them at market.

Designed after analyzing 5 losing CLOSE_FIRST signals (May 19+20):
in canal2_12691 (the worst of the session, −$26.55) price bounced back to
entry within 7 seconds, but the current logic had already closed the 2 with
the smallest move at a loss, and the remaining 3 hit the provider's SL.

Tests cover:
  1) _close_first_decision (pure decision maker)
  2) _safe_tp_be (TP=BE respecting the broker's stops_level)
"""
import pytest

import journal
import listener
from listener import (_close_first_decision, _safe_tp_be,
                      _close_first_be_timeout, _close_first_be_rescue)
from state import Signal


class TestCloseFirstDecision:
    """Decides the CLOSE_FIRST branch for Channel 2:
       'close_half'    → classic logic (close half at market + BE the rest).
       'set_tp_be_all' → rescue branch (TP=BE on all + time-stop).
    """

    def test_profit_significativo_close_half(self):
        # +1.5 pts in profit → classic logic wins (lock in partials)
        assert _close_first_decision(price_vs_entry_pts=1.5) == "close_half"

    def test_profit_justo_en_threshold_close_half(self):
        # Exactly +0.5 pts: not strictly >, so it falls through to rescue
        # Decision note: strict ">" → at the exact threshold it is NOT
        # considered sufficient profit. This is the safe branch.
        assert _close_first_decision(price_vs_entry_pts=0.5) == "set_tp_be_all"

    def test_profit_pequeno_set_tp_be(self):
        # +0.3 pts isn't enough — use rescue
        assert _close_first_decision(price_vs_entry_pts=0.3) == "set_tp_be_all"

    def test_be_exacto_set_tp_be(self):
        # 0.0 pts (price == entry) → rescue
        assert _close_first_decision(price_vs_entry_pts=0.0) == "set_tp_be_all"

    def test_loss_set_tp_be(self):
        # Clearly at a loss → rescue (case canal2_12691)
        assert _close_first_decision(price_vs_entry_pts=-0.41) == "set_tp_be_all"

    def test_loss_grande_set_tp_be(self):
        # Large loss → rescue (case canal2_12631 with -3.06)
        assert _close_first_decision(price_vs_entry_pts=-3.06) == "set_tp_be_all"

    def test_threshold_configurable(self):
        # Allow a threshold override (default 0.5)
        # With threshold=1.0, +0.7 must go to rescue (not close_half)
        assert _close_first_decision(price_vs_entry_pts=0.7,
                                      profit_threshold_pts=1.0) == "set_tp_be_all"
        assert _close_first_decision(price_vs_entry_pts=1.5,
                                      profit_threshold_pts=1.0) == "close_half"


class TestSafeTpBe:
    """TP=BE respecting the broker's stops_level.

    MT5 rejects with INVALID_STOPS (10016) if the TP is too close to the
    current price. We must ensure the TP is OUTSIDE stops_level on the
    correct side. If entry+padding is legal, use it; otherwise use
    current_price + stops_level + padding.
    """

    def test_buy_precio_bajo_entry_tp_en_entry_padding(self):
        # BUY @ 4488.85, current price 4488.38 (at a loss), stops_level=1
        # entry+0.05 = 4488.90 → 0.52 pts above price ✓
        # min_legal = 4488.38 + 1 + 0.05 = 4489.43 → entry+pad fails → 4489.43
        tp = _safe_tp_be("BUY", entry=4488.85, current_price=4488.38,
                          stops_level_pts=1.0, padding_pts=0.05)
        assert tp == pytest.approx(4489.43, abs=0.01)

    def test_buy_precio_bajo_entry_grande_stops_level_chico(self):
        # BUY @ 4488.85, price 4488.0 (-0.85), stops_level=0.3
        # entry+0.05 = 4488.90 → 0.90 pts above ✓
        # min_legal = 4488.0 + 0.3 + 0.05 = 4488.35
        # entry+pad (4488.90) >= min_legal (4488.35) → use entry+pad
        tp = _safe_tp_be("BUY", entry=4488.85, current_price=4488.0,
                          stops_level_pts=0.3, padding_pts=0.05)
        assert tp == pytest.approx(4488.90, abs=0.01)

    def test_buy_precio_sobre_entry_tp_min_legal(self):
        # BUY @ 4527.86, price 4529.01 (small profit), stops_level=1
        # entry+0.05 = 4527.91 (BELOW current price!) → MT5 would reject
        # min_legal = 4529.01 + 1 + 0.05 = 4530.06 → use this
        # But note: if TP > price, MT5 TREATS it as a normal TP (closes when
        # bid reaches it). In BE rescue mode we want to close FAST →
        # max(entry+pad, min_legal)
        tp = _safe_tp_be("BUY", entry=4527.86, current_price=4529.01,
                          stops_level_pts=1.0, padding_pts=0.05)
        assert tp == pytest.approx(4530.06, abs=0.01)

    def test_sell_precio_sobre_entry_tp_en_entry_padding(self):
        # SELL @ 4500.0, price 4500.5 (at a loss for SELL), stops_level=1
        # entry-0.05 = 4499.95
        # max_legal = 4500.5 - 1 - 0.05 = 4499.45
        # entry-pad (4499.95) > max_legal (4499.45) → entry-pad fails (must be <=)
        # → use max_legal = 4499.45
        tp = _safe_tp_be("SELL", entry=4500.0, current_price=4500.5,
                          stops_level_pts=1.0, padding_pts=0.05)
        assert tp == pytest.approx(4499.45, abs=0.01)

    def test_sell_precio_bajo_entry_tp_min_de_los_dos(self):
        # SELL in profit (price < entry): TP below the current price
        # entry-0.05 = 4499.95
        # max_legal = 4499.0 - 1 - 0.05 = 4497.95
        # min(entry-pad=4499.95, max_legal=4497.95) = 4497.95
        tp = _safe_tp_be("SELL", entry=4500.0, current_price=4499.0,
                          stops_level_pts=1.0, padding_pts=0.05)
        assert tp == pytest.approx(4497.95, abs=0.01)

    def test_default_padding_005(self):
        # With no explicit padding, uses 0.05
        tp = _safe_tp_be("BUY", entry=4500.0, current_price=4499.0,
                          stops_level_pts=0.5)
        # entry+0.05 = 4500.05; min_legal = 4499.0 + 0.5 + 0.05 = 4499.55
        # max(4500.05, 4499.55) = 4500.05
        assert tp == pytest.approx(4500.05, abs=0.01)

    def test_stops_level_cero(self):
        # Some brokers don't require a minimum distance
        tp = _safe_tp_be("BUY", entry=4500.0, current_price=4499.5,
                          stops_level_pts=0.0)
        # entry+0.05 = 4500.05; min_legal = 4499.5 + 0 + 0.05 = 4499.55
        # max → 4500.05
        assert tp == pytest.approx(4500.05, abs=0.01)


# ───────────────── Time-stop _close_first_be_timeout ──────────────────

@pytest.fixture
def isolated_journal(tmp_path, monkeypatch):
    """Redirects the journal to tmp so real data/ isn't polluted."""
    monkeypatch.setattr(journal, "EVENTS_FILE", tmp_path / "events.jsonl")
    monkeypatch.setattr(journal, "JOURNAL_FILE", tmp_path / "journal.csv")
    return tmp_path / "events.jsonl"


@pytest.fixture
def captured_closes(monkeypatch):
    """Captures calls to pending_actions.enqueue_close_position."""
    calls = []

    def _fake_enqueue_close(signal, ticket, label=""):
        calls.append({"ticket": ticket, "label": label})

    monkeypatch.setattr(listener.pending_actions, "enqueue_close_position",
                        _fake_enqueue_close)
    return calls


class TestCloseFirstBeTimeout:
    """The time-stop of the BE RESCUE branch. After N seconds it closes at
    market any positions the price didn't carry to BE.

    We use timeout_s=0 → asyncio.sleep(0) yields the loop but doesn't wait.
    """

    def _signal(self, status="open", be_armed=True):
        sig = Signal(channel="canal2", message_id=99001, direction="BUY",
                     market_ticket=500,
                     extra_market_tickets=[501, 502, 503, 504])
        sig.status = status
        sig.close_first_be_armed = be_armed
        return sig

    async def test_timeout_cierra_las_que_quedan_abiertas(
            self, isolated_journal, captured_closes, monkeypatch):
        sig = self._signal()
        # 3 of 5 remain open (price didn't bounce back to BE)
        monkeypatch.setattr(listener.executor, "position_pnls",
                            lambda tickets: [(502, -5.0), (503, -5.0),
                                             (504, -5.1)])
        await _close_first_be_timeout(sig, 0)
        # The 3 open ones are closed at market
        assert sorted(c["ticket"] for c in captured_closes) == [502, 503, 504]
        # They're recorded in close_first_tickets (for the correct tag)
        assert set(sig.close_first_tickets) == {502, 503, 504}
        # The branch is disarmed
        assert sig.close_first_be_armed is False
        assert sig.close_first_be_deadline is None

    async def test_timeout_no_cierra_si_todo_resuelto_por_be(
            self, isolated_journal, captured_closes, monkeypatch):
        sig = self._signal()
        # Price bounced: all closed via TP-BE before the timeout
        monkeypatch.setattr(listener.executor, "position_pnls",
                            lambda tickets: [])
        await _close_first_be_timeout(sig, 0)
        assert captured_closes == []
        assert sig.close_first_be_armed is False

    async def test_timeout_no_actua_si_desarmado(
            self, isolated_journal, captured_closes, monkeypatch):
        # close_first_be_armed=False → the channel sent CLOSE_ALL while
        # we were sleeping. It must not touch anything.
        sig = self._signal(be_armed=False)
        monkeypatch.setattr(listener.executor, "position_pnls",
                            lambda tickets: [(502, -5.0)])
        await _close_first_be_timeout(sig, 0)
        assert captured_closes == []

    async def test_timeout_no_actua_si_senal_cerrada(
            self, isolated_journal, captured_closes, monkeypatch):
        # status != open → the signal already closed. Disarm and exit.
        sig = self._signal(status="closed")
        monkeypatch.setattr(listener.executor, "position_pnls",
                            lambda tickets: [(502, -5.0)])
        await _close_first_be_timeout(sig, 0)
        assert captured_closes == []
        assert sig.close_first_be_armed is False

    async def test_timeout_nunca_lanza_excepcion(
            self, isolated_journal, captured_closes, monkeypatch):
        # Defensive: if position_pnls crashes, the time-stop must not
        # propagate the exception (it's fire-and-forget).
        sig = self._signal()

        def _boom(tickets):
            raise RuntimeError("MT5 down")

        monkeypatch.setattr(listener.executor, "position_pnls", _boom)
        # Must not raise
        await _close_first_be_timeout(sig, 0)


class TestCloseFirstBeRescue:
    """The function that ARMS the rescue: sets TP=BE on all positions,
    marks the signal and launches the time-stop."""

    def _signal(self):
        sig = Signal(channel="canal2", message_id=99002, direction="BUY",
                     market_ticket=600,
                     extra_market_tickets=[601, 602, 603, 604])
        sig.status = "open"
        return sig

    def _pos_info(self):
        return [
            {"ticket": 600, "pnl": -1.0, "entry": 4488.79, "tp": 4491,
             "recorrido": 2.6},
            {"ticket": 601, "pnl": -1.0, "entry": 4488.91, "tp": 4493,
             "recorrido": 4.6},
            {"ticket": 602, "pnl": -1.0, "entry": 4488.91, "tp": 4495,
             "recorrido": 6.6},
            {"ticket": 603, "pnl": -1.0, "entry": 4488.90, "tp": 4497,
             "recorrido": 8.6},
            {"ticket": 604, "pnl": -1.0, "entry": 4489.02, "tp": 4499,
             "recorrido": 10.6},
        ]

    @pytest.fixture
    def captured_modifies(self, monkeypatch):
        calls = []
        monkeypatch.setattr(
            listener.pending_actions, "enqueue_modify_tp",
            lambda signal, ticket, new_tp, label="": calls.append(
                {"ticket": ticket, "new_tp": new_tp}))
        return calls

    @pytest.fixture
    def no_side_effects(self, monkeypatch):
        """Neutralizes task spawn + notify to test _close_first_be_rescue
        without launching the real time-stop or sending Telegram."""
        def _fake_ensure_future(coro):
            # closing the coroutine avoids 'coroutine never awaited'
            try:
                coro.close()
            except Exception:
                pass
            return None
        monkeypatch.setattr(listener.asyncio, "ensure_future",
                            _fake_ensure_future)

        async def _fake_notify(*a, **k):
            return None
        monkeypatch.setattr(listener, "notify", _fake_notify)
        # broker stops_level → fixed at 1.0 for the test
        monkeypatch.setattr(listener.mt5_errors if hasattr(listener, "mt5_errors")
                            else __import__("mt5_errors"),
                            "get_stops_level_pts", lambda: 1.0)

    async def test_rescue_pone_tp_be_en_todas(
            self, isolated_journal, captured_modifies, no_side_effects):
        sig = self._signal()
        await _close_first_be_rescue(sig, self._pos_info(),
                                     cur_price=4488.38, entry_avg=4488.91)
        # TP=BE enqueued for the 5 positions
        assert sorted(c["ticket"] for c in captured_modifies) == [
            600, 601, 602, 603, 604]
        # All at the same TP=BE (a single common level)
        tps = {c["new_tp"] for c in captured_modifies}
        assert len(tps) == 1
        # TP=BE seguro: max(entry+0.05, cur+stops+0.05)
        # = max(4488.96, 4488.38+1+0.05=4489.43) = 4489.43
        assert abs(captured_modifies[0]["new_tp"] - 4489.43) < 0.01

    async def test_rescue_arma_la_senal(
            self, isolated_journal, captured_modifies, no_side_effects):
        sig = self._signal()
        await _close_first_be_rescue(sig, self._pos_info(),
                                     cur_price=4488.38, entry_avg=4488.91)
        assert sig.close_first_be_armed is True
        assert sig.close_first_be_deadline is not None

    async def test_rescue_idempotente(
            self, isolated_journal, captured_modifies, no_side_effects):
        # Second call with the branch already armed → nothing re-enqueued
        sig = self._signal()
        await _close_first_be_rescue(sig, self._pos_info(),
                                     cur_price=4488.38, entry_avg=4488.91)
        captured_modifies.clear()
        await _close_first_be_rescue(sig, self._pos_info(),
                                     cur_price=4488.38, entry_avg=4488.91)
        assert captured_modifies == []
