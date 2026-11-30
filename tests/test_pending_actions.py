"""
test_pending_actions.py — Minimal tests for the pending actions queue.

We do NOT test the full cycle (requires asyncio + MT5 + ticks mocks).
We only cover the runner task management INVARIANTS, which is where
bug C4 was.

Covers:
  - PendingAction.expired (default and custom timeout)
  - PendingQueue._ensure_runner (does not duplicate if a live task exists)
  - REGRESSION C4: _log_failure does NOT reset self._task (race with active runner)
"""

import asyncio
import time
import pytest

from pending_actions import (
    PendingQueue,
    PendingAction,
    DEFAULT_TIMEOUT_S,
)
from state import Signal


def _make_action(label="test", new_sl=None, new_tp=None, kind="MODIFY_SLTP"):
    sig = Signal(channel="canal2", message_id=1, direction="BUY")
    return PendingAction(
        kind=kind,
        ticket=12345,
        signal=sig,
        new_sl=new_sl,
        new_tp=new_tp,
        label=label,
    )


# ─── PendingAction.expired ──────────────────────────────────────────────────

class TestPendingActionExpired:
    def test_fresh_not_expired(self):
        act = _make_action()
        assert act.expired() is False

    def test_default_timeout_is_one_hour(self):
        assert DEFAULT_TIMEOUT_S == 3600

    def test_old_action_expired(self):
        act = _make_action()
        # Force created_at to 2h ago
        act.created_at = time.time() - 7200
        assert act.expired() is True

    def test_custom_timeout(self):
        act = _make_action()
        act.timeout_s = 60
        act.created_at = time.time() - 120  # 2min ago, 1min timeout
        assert act.expired() is True


# ─── PendingQueue._ensure_runner ────────────────────────────────────────────

class TestEnsureRunner:
    """Must not start a second runner if one is already alive."""

    def test_no_runner_initially(self):
        q = PendingQueue()
        assert q._task is None

    @pytest.mark.asyncio
    async def test_ensure_runner_creates_task_when_none(self):
        # Setup: patch _run with a trivial one that finishes immediately
        # (we cannot use the real one because it calls MT5).
        q = PendingQueue()
        run_called = []

        async def trivial_run():
            run_called.append(True)

        q._run = trivial_run  # type: ignore
        q._ensure_runner()
        assert q._task is not None
        await asyncio.wait_for(q._task, timeout=2.0)
        assert run_called == [True]

    @pytest.mark.asyncio
    async def test_ensure_runner_does_not_create_second_if_alive(self):
        q = PendingQueue()
        # Queue an action the runner would try to process — but since
        # there is no MT5, _try_once would fail. To avoid that, monkey-patch
        # _run with one that sleeps (simulates an active runner processing).
        async def fake_run():
            await asyncio.sleep(0.5)
        q._run = fake_run  # type: ignore
        q._ensure_runner()
        first_task = q._task
        assert first_task is not None
        # Call again while the runner is still running
        q._ensure_runner()
        # It must not have been replaced by a new one
        assert q._task is first_task
        # Wait for it to finish
        await asyncio.wait_for(q._task, timeout=2.0)


# ─── REGRESSION C4 ──────────────────────────────────────────────────────────

class TestC4LogFailureDoesNotResetTask:
    """Bug C4: _log_failure reset self._task = None while _run was still
    active. Race: the next add() saw None and started a SECOND runner."""

    @pytest.mark.asyncio
    async def test_log_failure_preserves_task_reference(self):
        q = PendingQueue()
        # Minimal setup: simulate an active runner with a dummy task
        async def dummy_run():
            await asyncio.sleep(1.0)
        q._task = asyncio.create_task(dummy_run())
        original_task = q._task

        # Simulate an action that will fail — queue it and call
        # _log_failure manually with any reason
        act = _make_action()
        q._log_failure(act, reason="test_regression_c4")

        # CRITICAL: _log_failure MUST NOT have touched self._task
        assert q._task is original_task, (
            "REGRESSION C4: _log_failure reset self._task, creating a "
            "race condition while the runner is still active and add() "
            "starts a second runner that coexists."
        )

        # Cleanup: cancel the dummy task
        original_task.cancel()
        try:
            await original_task
        except asyncio.CancelledError:
            pass


class TestForensicLifecycleLogging:
    def test_log_request_records_modify_payload(self, monkeypatch):
        events = []
        import journal
        monkeypatch.setattr(
            journal, "event",
            lambda sig, ev, **fields: events.append((sig, ev, fields)))

        q = PendingQueue()
        act = _make_action(label="BE #12345", new_sl=4700.0)
        q._log_request(act)

        assert events == [(
            "canal2_1",
            "mt5_modify_requested",
            {
                "ticket": 12345,
                "new_sl": 4700.0,
                "new_tp": None,
                "label": "BE #12345",
            },
        )]

    def test_log_done_records_close_result(self, monkeypatch):
        events = []
        import journal
        monkeypatch.setattr(
            journal, "event",
            lambda sig, ev, **fields: events.append((sig, ev, fields)))

        q = PendingQueue()
        act = _make_action(label="close bad leg", kind="CLOSE_POSITION")
        act.attempts = 3
        act.last_retcode = 10009
        q._log_done(act)

        assert events == [(
            "canal2_1",
            "mt5_close_result",
            {
                "ticket": 12345,
                "attempts": 3,
                "retcode": 10009,
                "label": "close bad leg",
            },
        )]
