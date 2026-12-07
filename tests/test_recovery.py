"""Startup recovery: unresolved order intents and deterministic entry guards."""
import json
import os
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import MetaTrader5 as mt5
import pytest

import config
import executor
import instance_lock

MAGIC = config.MT5_MAGIC_CANAL1


def _intent(**kw):
    base = {"intent_id": "i1", "comment": "c1_123", "magic": MAGIC,
            "action": mt5.TRADE_ACTION_DEAL, "volume": 0.02}
    base.update(kw)
    return base


def _pos(ticket=111, comment="c1_123", magic=MAGIC):
    return SimpleNamespace(ticket=ticket, comment=comment, magic=magic)


def _order(ticket=222, comment="c1_123", magic=MAGIC):
    return SimpleNamespace(ticket=ticket, comment=comment, magic=magic)


def _deal(position_id=111, comment="c1_123", magic=MAGIC):
    return SimpleNamespace(position_id=position_id, comment=comment,
                           magic=magic)


def _hist_order(ticket=333, comment="c1_123", magic=MAGIC, state=None):
    return SimpleNamespace(ticket=ticket, comment=comment, magic=magic,
                           state=state)


class TestClassifyIntentTrace:
    def test_open_position_is_filled_open(self):
        assert executor.classify_intent_trace(
            _intent(), positions=[_pos()]) == "filled_open"

    def test_position_by_ticket_without_comment(self):
        assert executor.classify_intent_trace(
            _intent(comment=None, position=111), positions=[_pos()]) == "filled_open"

    def test_pending_order(self):
        assert executor.classify_intent_trace(
            _intent(), orders=[_order()]) == "pending_open"

    def test_closed_deal(self):
        assert executor.classify_intent_trace(
            _intent(), deals=[_deal()]) == "filled_closed"

    def test_rejected_order(self):
        assert executor.classify_intent_trace(
            _intent(),
            history_orders=[_hist_order(state=mt5.ORDER_STATE_REJECTED)],
        ) == "rejected_no_trace"

    def test_canceled_order(self):
        assert executor.classify_intent_trace(
            _intent(),
            history_orders=[_hist_order(state=mt5.ORDER_STATE_CANCELED)],
        ) == "rejected_no_trace"

    def test_no_trace_is_unknown(self):
        assert executor.classify_intent_trace(_intent()) == "unknown"

    def test_other_magic_is_ignored(self):
        assert executor.classify_intent_trace(
            _intent(), positions=[_pos(magic=999)]) == "unknown"

    def test_different_comment_is_ignored(self):
        assert executor.classify_intent_trace(
            _intent(), positions=[_pos(comment="c1_999")]) == "unknown"

    def test_empty_intent_is_unknown(self):
        assert executor.classify_intent_trace({}) == "unknown"


class TestUnresolvedIntentReading:
    def _write(self, path, events):
        path.write_text(
            "\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8")

    def test_result_removes_intent(self, tmp_path):
        now = datetime.now(timezone.utc)
        f = tmp_path / "events.jsonl"
        self._write(f, [
            {"ev": "mt5_order_intent", "intent_id": "a", "utc": now.isoformat()},
            {"ev": "mt5_order_intent", "intent_id": "b", "utc": now.isoformat()},
            {"ev": "mt5_order_intent_result", "intent_id": "b"},
        ])
        unresolved = executor._read_unresolved_intents(
            f, now - timedelta(hours=1))
        assert list(unresolved) == ["a"]

    def test_old_intents_are_ignored(self, tmp_path):
        now = datetime.now(timezone.utc)
        f = tmp_path / "events.jsonl"
        self._write(f, [
            {"ev": "mt5_order_intent", "intent_id": "old",
             "utc": (now - timedelta(days=10)).isoformat()},
            {"ev": "mt5_order_intent", "intent_id": "new",
             "utc": now.isoformat()},
        ])
        unresolved = executor._read_unresolved_intents(
            f, now - timedelta(hours=72))
        assert list(unresolved) == ["new"]

    def test_missing_file_is_empty(self, tmp_path):
        assert executor._read_unresolved_intents(
            tmp_path / "nope.jsonl", datetime.now(timezone.utc)) == {}


class TestInstanceLock:
    def test_pid_alive_for_self(self):
        assert instance_lock.pid_alive(os.getpid()) is True

    def test_pid_alive_for_bogus_pid(self):
        assert instance_lock.pid_alive(999999999) is False

    def test_acquire_and_release(self, tmp_path):
        lock = tmp_path / "bot.lock"
        assert instance_lock.acquire(lock) == lock
        assert lock.exists()
        instance_lock.release(lock)
        assert not lock.exists()

    def test_live_other_instance_is_refused(self, tmp_path, monkeypatch):
        lock = tmp_path / "bot.lock"
        lock.write_text("424242", encoding="utf-8")
        monkeypatch.setattr(instance_lock, "pid_alive", lambda pid: pid == 424242)
        assert instance_lock.acquire(lock) is None

    def test_stale_lock_is_replaced(self, tmp_path, monkeypatch):
        lock = tmp_path / "bot.lock"
        lock.write_text("424242", encoding="utf-8")
        monkeypatch.setattr(instance_lock, "pid_alive", lambda pid: False)
        assert instance_lock.acquire(lock) == lock
        assert lock.read_text(encoding="utf-8") == str(os.getpid())


class TestInitTerminalPath:
    def test_init_pins_terminal_path(self, monkeypatch):
        seen = {}
        acc = SimpleNamespace(login=123, server="S", name="N", balance=1.0,
                              currency="USD")
        monkeypatch.setattr(config, "MT5_TERMINAL_PATH",
                            r"C:\MT5\terminal64.exe", raising=False)
        monkeypatch.setattr(config, "MT5_LOGIN", 123, raising=False)
        monkeypatch.setenv("MT5_SKIP_LOGIN", "1")
        monkeypatch.setattr(executor.mt5, "initialize",
                            lambda **kw: seen.update(kw) or True, raising=False)
        monkeypatch.setattr(executor.mt5, "account_info",
                            lambda: acc, raising=False)
        monkeypatch.setattr(executor.mt5, "symbol_select",
                            lambda s, e: True, raising=False)

        assert executor.init() is True
        assert seen["path"] == r"C:\MT5\terminal64.exe"

    def test_init_without_path_uses_default(self, monkeypatch):
        seen = {}
        acc = SimpleNamespace(login=123, server="S", name="N", balance=1.0,
                              currency="USD")
        monkeypatch.setattr(config, "MT5_TERMINAL_PATH", "", raising=False)
        monkeypatch.setattr(config, "MT5_LOGIN", 123, raising=False)
        monkeypatch.setenv("MT5_SKIP_LOGIN", "1")
        monkeypatch.setattr(executor.mt5, "initialize",
                            lambda **kw: seen.update(kw) or True, raising=False)
        monkeypatch.setattr(executor.mt5, "account_info",
                            lambda: acc, raising=False)
        monkeypatch.setattr(executor.mt5, "symbol_select",
                            lambda s, e: True, raising=False)

        assert executor.init() is True
        assert seen == {}


class TestEntryGuard:
    def _patch_ok(self, monkeypatch, positions=None):
        tick = SimpleNamespace(bid=3600.0, ask=3600.2)
        acc = SimpleNamespace(balance=1000.0, equity=1000.0)
        monkeypatch.setattr(executor.mt5, "symbol_info_tick",
                            lambda s: tick, raising=False)
        monkeypatch.setattr(executor.mt5, "positions_get",
                            lambda *a, **k: positions or [], raising=False)
        monkeypatch.setattr(executor.mt5, "account_info",
                            lambda: acc, raising=False)
        monkeypatch.setattr(executor.mt5, "history_deals_get",
                            lambda *a, **k: [], raising=False)
        monkeypatch.setattr(config, "KILL_SWITCH_FILE",
                            "definitely-missing-kill-switch", raising=False)
        monkeypatch.setattr(config, "MAX_SPREAD_USD", 1.0, raising=False)
        monkeypatch.setattr(config, "MAX_OPEN_POSITIONS", 0, raising=False)
        monkeypatch.setattr(config, "MAX_DAILY_LOSS_PERCENT", 3.0, raising=False)

    def test_ok(self, monkeypatch):
        self._patch_ok(monkeypatch)
        guard = executor.entry_guard("BUY")
        assert guard["ok"] is True
        assert guard["spread"] == pytest.approx(0.2)

    def test_kill_switch_blocks(self, monkeypatch, tmp_path):
        self._patch_ok(monkeypatch)
        kill = tmp_path / "KILL"
        kill.write_text("stop")
        monkeypatch.setattr(config, "KILL_SWITCH_FILE", str(kill), raising=False)
        guard = executor.entry_guard("BUY")
        assert guard["ok"] is False
        assert "kill switch" in guard["reason"]

    def test_spread_blocks(self, monkeypatch):
        self._patch_ok(monkeypatch)
        tick = SimpleNamespace(bid=3600.0, ask=3602.0)
        monkeypatch.setattr(executor.mt5, "symbol_info_tick",
                            lambda s: tick, raising=False)
        guard = executor.entry_guard("BUY")
        assert guard["ok"] is False
        assert "spread" in guard["reason"]

    def test_max_positions_blocks(self, monkeypatch):
        self._patch_ok(monkeypatch, positions=[_pos(), _pos(ticket=112)])
        monkeypatch.setattr(config, "MAX_OPEN_POSITIONS", 2, raising=False)
        guard = executor.entry_guard("BUY")
        assert guard["ok"] is False
        assert "max open positions" in guard["reason"]

    def test_daily_loss_blocks(self, monkeypatch):
        self._patch_ok(monkeypatch)
        losing = SimpleNamespace(profit=-40.0, swap=0.0, commission=0.0, entry=1)
        monkeypatch.setattr(executor.mt5, "history_deals_get",
                            lambda *a, **k: [losing], raising=False)
        guard = executor.entry_guard("BUY")
        assert guard["ok"] is False
        assert "realized loss" in guard["reason"]

    def test_no_tick_blocks(self, monkeypatch):
        self._patch_ok(monkeypatch)
        monkeypatch.setattr(executor.mt5, "symbol_info_tick",
                            lambda s: None, raising=False)
        guard = executor.entry_guard("BUY")
        assert guard["ok"] is False
        assert guard["reason"] == "no fresh tick"
