"""Regression tests for the single-channel PipCommander AI-intent mode.

Guards the two things that could place duplicate or phantom trades:
  1. A disabled channel ID (0) must never be registered as a Telegram chat
     filter — an empty list would make Telethon listen to *every* chat.
  2. In AI mode, every new canal1 message must go through Gemini exactly once,
     and a dry-run must never call MT5 order placement.
"""
import asyncio

import pytest

import ai_intent
import config
import executor
import listener
from state import Signal, StateManager


class TestActiveChats:
    def test_zero_id_is_dropped(self):
        assert listener._active_chats(0) == []

    def test_mixed_ids_keep_only_enabled(self):
        assert listener._active_chats(-1001879787725, 0) == [-1001879787725]

    def test_all_disabled_is_empty(self):
        assert listener._active_chats(0, 0) == []


class TestAIRouting:
    @pytest.mark.asyncio
    async def test_new_message_routes_to_ai_before_legacy_parser(self, monkeypatch):
        calls = []

        async def fake_ai(msg, sig_id):
            calls.append((msg.id, sig_id))

        monkeypatch.setattr(listener, "_process_ai_intent", fake_ai)
        monkeypatch.setattr(config, "AI_INTENT_MODE", True)
        monkeypatch.setattr(listener, "_new_msg_already_seen", lambda ch, mid: False)

        class Msg:
            id = 4242
            message = "SELL XAUUSD"

        await listener._process_canal1_new(Msg())

        assert calls == [(4242, "canal1_4242")]

    @pytest.mark.asyncio
    async def test_legacy_mode_does_not_call_ai(self, monkeypatch):
        calls = []

        async def fake_ai(msg, sig_id):
            calls.append(sig_id)

        monkeypatch.setattr(listener, "_process_ai_intent", fake_ai)
        monkeypatch.setattr(config, "AI_INTENT_MODE", False)
        monkeypatch.setattr(listener, "_new_msg_already_seen", lambda ch, mid: False)

        class Msg:
            id = 4243
            message = "not a signal"
            text = "not a signal"
            sticker = None
            reply_to = None
            file = None

        await listener._process_canal1_new(Msg())
        assert calls == []


class TestAIDryRun:
    @pytest.mark.asyncio
    async def test_open_intent_does_not_place_order(self, monkeypatch):
        notifications = []

        async def fake_notify(text):
            notifications.append(text)

        async def fake_classify(text, price=None, positions="none"):
            return [{"action": "OPEN_SELL", "price": None, "confidence": 0.97,
                     "reasoning": "direct SELL call"}]

        def fail_open(*args, **kwargs):
            raise AssertionError("MT5 order placement must not run in dry-run")

        monkeypatch.setattr(listener, "notify", fake_notify)
        monkeypatch.setattr(listener.ai_intent, "classify_intent_async", fake_classify)
        monkeypatch.setattr(listener.executor, "current_tick_safe", lambda: {
            "bid": 3500.0, "ask": 3500.2, "mid": 3500.1,
        })
        monkeypatch.setattr(listener.executor, "open_market_with_fill", fail_open)
        monkeypatch.setattr(listener.journal, "event", lambda *a, **k: None)
        monkeypatch.setattr(listener.state, "open_signals", lambda ch: [])
        monkeypatch.setattr(config, "AI_DRY_RUN", True)
        monkeypatch.setattr(config, "AI_MIN_CONFIDENCE", 0.85)

        class Msg:
            id = 5001
            message = "SELL XAUUSD"

        await listener._process_ai_intent(Msg(), "canal1_5001")

        assert any("DRY RUN" in n and "SELL" in n for n in notifications)

    @pytest.mark.asyncio
    async def test_set_sl_without_positions_does_not_touch_mt5(self, monkeypatch):
        notifications = []

        async def fake_notify(text):
            notifications.append(text)

        async def fake_classify(text, price=None, positions="none"):
            return [{"action": "SET_SL", "price": 3492.216, "confidence": 1.0,
                     "reasoning": "explicit SL"}]

        def fail_enqueue(*args, **kwargs):
            raise AssertionError("pending action must not be queued without a signal")

        monkeypatch.setattr(listener, "notify", fake_notify)
        monkeypatch.setattr(listener.ai_intent, "classify_intent_async", fake_classify)
        monkeypatch.setattr(listener.executor, "current_tick_safe", lambda: {
            "bid": 3500.0, "ask": 3500.2, "mid": 3500.1,
        })
        monkeypatch.setattr(listener.pending_actions, "enqueue_modify_sl", fail_enqueue)
        monkeypatch.setattr(listener.journal, "event", lambda *a, **k: None)
        monkeypatch.setattr(listener.state, "open_signals", lambda ch: [])
        monkeypatch.setattr(config, "AI_DRY_RUN", False)

        class Msg:
            id = 5002
            message = "SL - 3492.216"

        await listener._process_ai_intent(Msg(), "canal1_5002")

        assert any("no open positions" in n for n in notifications)


class TestFractionSchema:
    def test_normalize_keeps_valid_fraction(self):
        out = ai_intent._normalize([{
            "action": "CLOSE_PARTIAL", "fraction": 0.25, "confidence": 1.0,
        }])
        assert out[0]["action"] == "CLOSE_PARTIAL"
        assert out[0]["fraction"] == 0.25

    def test_normalize_rejects_bad_fraction(self):
        out = ai_intent._normalize([{
            "action": "CLOSE_PARTIAL", "fraction": 1.5, "confidence": 1.0,
        }])
        assert out[0]["fraction"] is None


class TestClosePartial:
    @pytest.mark.asyncio
    async def test_dry_run_does_not_close_anything(self, monkeypatch):
        notifications = []

        async def fake_notify(text):
            notifications.append(text)

        def fail_close(*args, **kwargs):
            raise AssertionError("partial close must not run in dry-run")

        monkeypatch.setattr(listener, "notify", fake_notify)
        monkeypatch.setattr(listener.executor, "close_position_partial_rc", fail_close)
        monkeypatch.setattr(listener.journal, "event", lambda *a, **k: None)
        monkeypatch.setattr(listener.state, "open_signals", lambda ch: [object()])
        monkeypatch.setattr(config, "AI_DRY_RUN", True)

        await listener._ai_close_partial(
            "sig", "Start closing trades",
            {"action": "CLOSE_PARTIAL", "fraction": 0.5, "confidence": 1.0,
             "reasoning": "trim the stack"}, "none",
        )
        assert any("DRY RUN" in n and "50%" in n for n in notifications)

    @pytest.mark.asyncio
    async def test_dispatch_routes_partial_and_not_all(self, monkeypatch):
        calls = []

        async def fake_partial(*args):
            calls.append("partial")

        async def fake_all(*args):
            calls.append("all")

        async def fake_classify(text, price=None, positions="none"):
            return [{"action": "CLOSE_PARTIAL", "fraction": 0.5,
                     "confidence": 0.99, "reasoning": "start closing"}]

        monkeypatch.setattr(listener.ai_intent, "classify_intent_async", fake_classify)
        monkeypatch.setattr(listener, "_ai_close_partial", fake_partial)
        monkeypatch.setattr(listener, "_ai_close_all", fake_all)
        monkeypatch.setattr(listener.executor, "current_tick_safe", lambda: None)
        monkeypatch.setattr(listener.journal, "event", lambda *a, **k: None)

        class Msg:
            id = 7001
            message = "Start closing trades"

        await listener._process_ai_intent(Msg(), "canal1_7001")
        assert calls == ["partial"]


class TestQuotaFallback:
    def test_429_rotates_to_next_model_without_waiting(self, monkeypatch):
        used = []

        class FakeModels:
            def generate_content(self, model, contents):
                used.append(model)
                if len(used) == 1:
                    raise RuntimeError("429 RESOURCE_EXHAUSTED daily quota")
                return type("R", (), {"text": '[{"action":"CLOSE_ALL",'
                                              '"confidence":1.0,"reasoning":"ok"}]'})()

        monkeypatch.setattr(ai_intent, "_client",
                            type("C", (), {"models": FakeModels()})())
        monkeypatch.setattr(ai_intent, "_throttle", lambda: None)
        monkeypatch.setattr(config, "AI_MODEL", "model-a")
        monkeypatch.setattr(config, "AI_FALLBACK_MODELS", ["model-b"])

        result = ai_intent.classify_intent("Close all", 3500.0, "1 SELL")
        assert used == ["model-a", "model-b"]
        assert result[0]["action"] == "CLOSE_ALL"


class TestCentsCurrency:
    def test_usc_converts_without_broker_tick(self, monkeypatch):
        class Sym:
            currency_profit = "USD"

        monkeypatch.setattr(executor.mt5, "symbol_info", lambda s: Sym(),
                            raising=False)
        monkeypatch.setattr(executor.mt5, "symbol_info_tick", lambda s: None,
                            raising=False)

        assert executor._to_profit_currency(5.4771, "USC") == pytest.approx(0.054771)


class TestRiskSizing:
    class _Acc:
        equity = 1000.0
        currency = "USD"
        margin_free = 1000.0

    class _Sym:
        trade_contract_size = 1.0
        volume_step = 0.01
        volume_min = 0.01
        volume_max = 100.0
        currency_profit = "USD"

    class _Tick:
        bid = 3500.0
        ask = 3500.1

    def test_lot_comes_from_risk_percent_not_fixed_size(self, monkeypatch):
        monkeypatch.setattr(executor.mt5, "account_info", lambda: self._Acc(),
                            raising=False)
        monkeypatch.setattr(executor.mt5, "symbol_info", lambda s: self._Sym(),
                            raising=False)
        monkeypatch.setattr(executor.mt5, "symbol_info_tick", lambda s: self._Tick(),
                            raising=False)
        monkeypatch.setattr(executor.mt5, "order_calc_margin", lambda *a: 700.0,
                            raising=False)
        monkeypatch.setattr(executor.mt5, "positions_get", lambda **k: [],
                            raising=False)
        monkeypatch.setattr(config, "RISK_PERCENT", 2.0)
        monkeypatch.setattr(config, "AI_FALLBACK_SL_DISTANCE", 2.0)

        info = executor.risk_sizing_info("SELL", adding=False)
        # 2% of 1000 = $20 / $2 distance = 10 lots, capped by margin to 1.28.
        assert info["ok"] is True
        assert info["lot"] == 1.28
        assert info["budget"] == 20.0

    def test_add_skipped_when_stack_cap_exhausted(self, monkeypatch):
        monkeypatch.setattr(executor.mt5, "account_info", lambda: self._Acc(),
                            raising=False)
        monkeypatch.setattr(executor.mt5, "symbol_info", lambda s: self._Sym(),
                            raising=False)
        monkeypatch.setattr(executor.mt5, "symbol_info_tick", lambda s: self._Tick(),
                            raising=False)
        monkeypatch.setattr(executor, "risk_amount", lambda pct: pct * 10.0)
        monkeypatch.setattr(executor, "open_risk_used", lambda: 30.0)
        monkeypatch.setattr(config, "RISK_PERCENT", 1.0)
        monkeypatch.setattr(config, "MAX_RISK_PERCENT", 3.0)

        info = executor.risk_sizing_info("SELL", adding=True)
        assert info["lot"] is None
        assert info["reason"] == "risk budget exhausted"
