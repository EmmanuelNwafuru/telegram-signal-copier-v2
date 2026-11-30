"""
Pending action queue with per-tick retries.

When MT5 rejects an action due to "invalid stops" (e.g. BE with adverse price),
we do not discard it: we enqueue it and retry on each tick until it:
  - succeeds,
  - the signal closes,
  - or the action expires by timeout.
"""

import asyncio
import time
from dataclasses import dataclass, field
from typing import Callable, Optional

import MetaTrader5 as mt5

import config
import executor
import mt5_errors
from state import Signal


# Default timeout: one hour. If after that time the action could not be
# executed, it is discarded to avoid accumulating garbage indefinitely.
DEFAULT_TIMEOUT_S = 3600

# Defensive cap for structural STOPS errors. If retcode 10016 (INVALID_STOPS)
# persists during this time, it is an SL/TP configuration error (on the wrong
# side of the price for the current entry), not a temporary edge case: no
# retry will fix it. Drop and notify the user for manual action.
# Session 2026-05-06: 3 invalid actions caused 27,000+ retries in 173 min,
# saturating the event loop and freezing the bot for 115 min. This prevents it.
STOPS_STRUCTURAL_THRESHOLD_S = 30

# Batch E: when a pending action stays in TRANSIENT >5min, the queue
# is stuck on something structural (autotrading off, broker disconnected).
# Unlike STOPS we do not drop — the market may come back and we want
# the action to execute when it does. We only emit a warning once
# so the user knows.
TRANSIENT_STUCK_THRESHOLD_S = 300

# Batch E: when _run() sees N consecutive None ticks from mt5.symbol_info_tick,
# it is a strong indication of broker/MT5 down. We emit a critical anomaly.
NULL_TICK_STREAK_THRESHOLD = 500   # ~5s at 10ms per cycle


# ─── PURE Batch E helpers (stuck async loop alerts) ──────────────────────

def _should_alert_null_tick_streak(streak: int, already_alerted: bool,
                                    threshold: int) -> bool:
    """True only if the consecutive None-tick streak reaches the
    threshold and an anomaly has not yet been emitted for this episode.

    Same pattern as main._should_alert_sustained_disconnect: it resets
    to False when the broker starts giving ticks again (in the caller).
    """
    return (streak >= threshold) and (not already_alerted)


def _stuck_transient_severity(retcode: int, age_s: float,
                               threshold_s: float,
                               already_warned: bool):
    """Severity for a TRANSIENT pending action stuck in the queue.

    Only applies to TRANSIENT (10004/10008/10018/10021/10027) — STOPS
    are dropped at STOPS_STRUCTURAL_THRESHOLD_S (30s) by another path. Here
    we cover the rest: if a TRANSIENT retcode persists >threshold_s,
    we emit a warning once so the user knows something is blocking the
    queue.
    """
    import mt5_errors as _mt5e_b
    if _mt5e_b.classify(retcode) != "TRANSIENT":
        return None
    if already_warned:
        return None
    if age_s < threshold_s:
        return None
    return "warning"


@dataclass
class PendingAction:
    kind: str                       # "MODIFY_SLTP" | "CLOSE_POSITION" | "CANCEL_PENDING"
    ticket: int
    signal: Signal
    new_sl: Optional[float] = None  # only for MODIFY_SLTP (None = keep)
    new_tp: Optional[float] = None  # only for MODIFY_SLTP (None = keep)
    created_at: float = field(default_factory=time.time)
    timeout_s: float = DEFAULT_TIMEOUT_S
    attempts: int = 0
    last_retcode: Optional[int] = None
    label: str = ""                 # human-readable description for logs

    def expired(self) -> bool:
        return (time.time() - self.created_at) > self.timeout_s


class PendingQueue:
    def __init__(self):
        self._actions: list[PendingAction] = []
        self._task: Optional[asyncio.Task] = None

    def add(self, action: PendingAction):
        self._actions.append(action)
        print(f"[Pending] Enqueued: {action.label} (ticket={action.ticket})")
        self._log_request(action)
        self._ensure_runner()

    def _ensure_runner(self):
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._run())
            # Batch E: runner crash detector. If _run() throws an
            # unhandled exception, the task dies and the queue stays
            # blocked until the next add(). More serious than a DCA monitor
            # crash (affects ALL bot management, not one signal).
            self._task.add_done_callback(_runner_done_callback)

    async def _run(self):
        """Scans the queue on every new tick until it is empty.

        Batch E: instrumented against the 2 silent stall modes:
          1) Null-tick streak — mt5.symbol_info_tick returning None
             repeatedly (broker/MT5 down): emits anomaly after
             NULL_TICK_STREAK_THRESHOLD consecutive Nones.
          2) Stuck transient retcode — an action has been in queue >5min with
             TRANSIENT retcode (10018/10027): emits warning once.
        """
        symbol = config.MT5_SYMBOL
        last_tick_ms = 0
        null_tick_streak = 0
        null_tick_alerted = False

        while self._actions:
            tick = await asyncio.to_thread(mt5.symbol_info_tick, symbol)
            if not tick:
                null_tick_streak += 1
                if _should_alert_null_tick_streak(
                        null_tick_streak, null_tick_alerted,
                        NULL_TICK_STREAK_THRESHOLD):
                    try:
                        import journal as _j_pa
                        _j_pa.anomaly("bot", "mt5", "critical",
                                      f"pending_actions: {null_tick_streak} "
                                      f"consecutive None ticks from MT5 — "
                                      f"broker/terminal disconnected, queue "
                                      f"of {len(self._actions)} actions blocked",
                                      streak=null_tick_streak,
                                      n_queued=len(self._actions),
                                      last_error=str(mt5.last_error()))
                    except Exception:
                        pass
                    null_tick_alerted = True
                await asyncio.sleep(0)
                continue
            if null_tick_alerted:
                # Recovery — the broker came back. Reset to allow alerting
                # the next episode.
                try:
                    import journal as _j_pa
                    _j_pa.event("bot", "mt5_tick_recovered",
                                streak_resolved=null_tick_streak)
                except Exception:
                    pass
            null_tick_streak = 0
            null_tick_alerted = False
            if tick.time_msc == last_tick_ms:
                await asyncio.sleep(0)
                continue
            last_tick_ms = tick.time_msc

            still_pending: list[PendingAction] = []
            for act in self._actions:
                # MODIFY_SLTP makes no sense if the signal is already closed: the position
                # may have been closed by SL/TP, or by a CLOSE_ALL order.
                # CLOSE_POSITION and CANCEL_PENDING, on the other hand, are precisely the
                # actions that close the signal → they remain valid even if it is "closed".
                if act.kind == "MODIFY_SLTP" and act.signal.status != "open":
                    print(f"[Pending] Discarded (signal closed): {act.label}")
                    self._log_failure(act, reason="signal_closed_during_retry")
                    continue
                if act.expired():
                    print(f"[Pending] Discarded (timeout {act.timeout_s}s): {act.label}")
                    self._log_failure(act, reason="timeout")
                    continue

                # Batch E: wrap _try_once in try/except. If executor crashes
                # (e.g. MT5 timeout inside run_in_executor), before the
                # exception bubbled up to _run and killed the ENTIRE queue — the
                # add_done_callback in _ensure_runner did not even detect it
                # consistently (Python does not re-raise task exceptions). Here
                # we catch it so the item is retried and the rest of the
                # queue keeps running.
                try:
                    result = await self._try_once(act)
                except Exception as e:
                    print(f"[Pending] _try_once exception {type(e).__name__}: "
                          f"{e} → retry (attempts={act.attempts})")
                    try:
                        import journal as _j_pa
                        sig_id = f"{act.signal.channel}_{act.signal.message_id}"
                        _j_pa.anomaly(sig_id, "mt5", "warning",
                                      f"pending_actions._try_once exception in "
                                      f"{act.kind}: {type(e).__name__}: "
                                      f"{str(e)[:200]}",
                                      kind=act.kind, ticket=act.ticket,
                                      attempts=act.attempts,
                                      exc_type=type(e).__name__)
                    except Exception:
                        pass
                    # Mark RETRY so the queue continues
                    result = "RETRY"

                # Batch E: stuck transient warning. If the retcode is TRANSIENT
                # and the action has been in queue >5min, something structural is blocking
                # (autotrading permanently disabled, broker disconnected
                # >5min, etc). Warning once per action to avoid spamming.
                if result == "RETRY" and act.last_retcode is not None:
                    age = time.time() - act.created_at
                    stuck_sev = _stuck_transient_severity(
                        act.last_retcode, age, TRANSIENT_STUCK_THRESHOLD_S,
                        getattr(act, "_stuck_warned", False))
                    if stuck_sev:
                        try:
                            import journal as _j_pa
                            sig_id = f"{act.signal.channel}_{act.signal.message_id}"
                            _j_pa.anomaly(sig_id, "mt5", stuck_sev,
                                          f"{act.kind} stuck with TRANSIENT "
                                          f"retcode {act.last_retcode} "
                                          f">{int(age)}s — possible autotrading "
                                          f"OFF, broker disconnected, etc. "
                                          f"Queue keeps retrying.",
                                          kind=act.kind, ticket=act.ticket,
                                          retcode=act.last_retcode,
                                          age_s=int(age),
                                          attempts=act.attempts)
                        except Exception:
                            pass
                        act._stuck_warned = True

                if result == "DONE":
                    print(f"[Pending] ✓ Resolved after {act.attempts} attempts: {act.label}")
                    # SL moved and CONFIRMED in MT5 → record the real SL of
                    # this ticket in the signal. Without this, signal.sl (the provider's SL)
                    # becomes stale and _classify_closures tags the
                    # close as "MANUAL" instead of "SL". Only on real
                    # success (retcode OK): if it was POSITION_GONE the modify was not
                    # applied (the position was already closed).
                    if (act.kind == "MODIFY_SLTP" and act.new_sl is not None
                            and mt5_errors.classify(act.last_retcode) == "OK"):
                        act.signal.sl_by_ticket[act.ticket] = act.new_sl
                    if (act.kind != "MODIFY_SLTP"
                            or mt5_errors.classify(act.last_retcode) == "OK"):
                        self._log_done(act)
                elif result == "DROP":
                    print(f"[Pending] Discarded (permanent error {act.last_retcode}): {act.label}")
                    self._log_failure(act, reason=f"permanent_error_retcode_{act.last_retcode}")
                elif result == "DROP_STOPS_STRUCTURAL":
                    # Retcode 10016/10017/10015 stuck >30s — structural error,
                    # not temporary. Log and send urgent notification.
                    age_s = int(time.time() - act.created_at)
                    print(f"[Pending] ⚠ Structural STOPS ({act.last_retcode}) after "
                          f"{act.attempts} attempts in {age_s}s: {act.label}")
                    self._log_failure(
                        act,
                        reason=f"stops_structural_after_{act.attempts}_attempts_{age_s}s"
                    )
                    asyncio.create_task(self._notify_structural_failure(act, age_s))
                else:
                    still_pending.append(act)

            self._actions = still_pending
            await asyncio.sleep(0)

    async def _notify_structural_failure(self, act: PendingAction, age_s: int):
        """Notifies the user via Telegram that MT5 is rejecting the action.

        Best-effort: if notify() or the import fails, log and continue.
        """
        try:
            from listener import notify
        except Exception as e:
            print(f"[Pending] No pude importar notify(): {e}")
            return

        sl_str = f"{act.new_sl}" if act.new_sl is not None else "(no change)"
        tp_str = f"{act.new_tp}" if act.new_tp is not None else "(no change)"
        text = (
            f"🚨 MT5 ACTION BLOCKED — {act.signal.channel} #{act.signal.message_id}\n"
            f"\n"
            f"Type: {act.kind}\n"
            f"Ticket: {act.ticket}\n"
            f"New SL: {sl_str} | New TP: {tp_str}\n"
            f"\n"
            f"MT5 rejected {act.attempts} attempts in {age_s}s with retcode "
            f"{act.last_retcode} (invalid STOPS).\n"
            f"\n"
            f"Likely cause: SL/TP on the wrong side of the price for the current "
            f"entry. Check position #{act.ticket} in MT5 and adjust it "
            f"manually. The bot stopped retrying to avoid blocking."
        )
        try:
            await notify(text)
        except Exception as e:
            print(f"[Pending] notify() error: {e}")

    def _log_failure(self, act: PendingAction, reason: str):
        """Logs a definitive pending action failure to the journal.

        Critical for diagnosis: if BE moves fail repeatedly because
        the price already passed, or if a CLOSE_POSITION fails due to MT5 disconnection,
        we previously had no visibility. Now it stays in logs for analysis.

        NOTE: Do NOT reset self._task here (bug C4). The runner stays active
        processing other actions in the queue when one fails. Resetting
        self._task = None while _run is still running created a race: the
        next add() saw self._task is None and _ensure_runner started
        a SECOND runner coexisting with the first -> 2 runners
        processing the same queue, possible double-execution. The task
        self-cleans when _run ends due to an empty queue (Python GC on losing
        reference, or the if self._task.done() in _ensure_runner).
        """
        try:
            import journal
            sig_id = f"{act.signal.channel}_{act.signal.message_id}"
            journal.event(sig_id, "mt5_action_failed",
                          kind=act.kind,
                          ticket=act.ticket,
                          attempts=act.attempts,
                          last_retcode=act.last_retcode,
                          reason=reason,
                          label=act.label,
                          new_sl=act.new_sl,
                          new_tp=act.new_tp,
                          age_seconds=round(time.time() - act.created_at, 1))
            # Structured anomaly layer (T3 of the plan). Severity by retcode:
            #   10036 (POSITION_CLOSED): position already closed → info (benign).
            #   reason='stops_structural_*': MT5 has been blocked >30s unable to
            #       apply the modify → critical (money potentially at risk).
            #   rest (timeout, other permanent_errors): warning.
            if act.last_retcode == 10036:
                sev = "info"
            elif reason.startswith("stops_structural"):
                sev = "critical"
            else:
                sev = "warning"
            journal.anomaly(sig_id, "mt5", sev,
                            f"{act.kind} failed: {reason}",
                            ticket=act.ticket, retcode=act.last_retcode,
                            attempts=act.attempts, label=act.label,
                            age_seconds=round(time.time() - act.created_at, 1))
        except Exception as e:
            print(f"[Pending] _log_failure error: {e}")

    def _log_request(self, act: PendingAction):
        """Forensic journal: MT5 action enqueued by the bot."""
        try:
            import journal
            sig_id = f"{act.signal.channel}_{act.signal.message_id}"
            if act.kind == "MODIFY_SLTP":
                journal.event(sig_id, "mt5_modify_requested",
                              ticket=act.ticket, new_sl=act.new_sl,
                              new_tp=act.new_tp, label=act.label)
            elif act.kind == "CLOSE_POSITION":
                journal.event(sig_id, "mt5_close_requested",
                              ticket=act.ticket, label=act.label)
            elif act.kind == "CANCEL_PENDING":
                journal.event(sig_id, "mt5_cancel_requested",
                              ticket=act.ticket, label=act.label)
        except Exception:
            pass

    def _log_done(self, act: PendingAction):
        """Forensic journal: MT5 action confirmed or already unnecessary."""
        try:
            import journal
            sig_id = f"{act.signal.channel}_{act.signal.message_id}"
            payload = {
                "ticket": act.ticket,
                "attempts": act.attempts,
                "retcode": act.last_retcode,
                "label": act.label,
            }
            if act.kind == "MODIFY_SLTP":
                journal.event(sig_id, "mt5_modify_confirmed",
                              new_sl=act.new_sl, new_tp=act.new_tp,
                              **payload)
            elif act.kind == "CLOSE_POSITION":
                journal.event(sig_id, "mt5_close_result", **payload)
            elif act.kind == "CANCEL_PENDING":
                journal.event(sig_id, "mt5_cancel_result", **payload)
        except Exception:
            pass

    async def _try_once(self, act: PendingAction) -> str:
        """Executes the attempt. Returns 'DONE', 'RETRY' or 'DROP'.

        All actions verify the channel magic (act.signal.magic):
        if the ticket belongs to another channel or a manual operation, the
        executor returns INVALID and the action is discarded without touching anything."""
        act.attempts += 1
        loop = asyncio.get_event_loop()
        expected_magic = act.signal.magic

        if act.kind == "MODIFY_SLTP":
            retcode = await loop.run_in_executor(
                None, lambda: executor.modify_sltp_rc(
                    act.ticket, act.new_sl, act.new_tp, expected_magic=expected_magic
                )
            )
        elif act.kind == "CLOSE_POSITION":
            retcode = await loop.run_in_executor(
                None, lambda: executor.close_position_rc(act.ticket, expected_magic=expected_magic)
            )
        elif act.kind == "CANCEL_PENDING":
            retcode = await loop.run_in_executor(
                None, lambda: executor.cancel_pending_rc(act.ticket, expected_magic=expected_magic)
            )
        else:
            return "DROP"

        act.last_retcode = retcode
        cls = mt5_errors.classify(retcode)

        if cls == "OK":
            return "DONE"
        if cls == "POSITION_GONE":
            # The position no longer exists → nothing to do, implicit success
            return "DONE"
        if cls == "TRANSIENT":
            return "RETRY"
        if cls == "STOPS":
            # SL/TP invalid relative to current price. If it has been queued briefly,
            # the price probably moved temporarily near the level and the retry will resolve it.
            # If it has been >30s, it is structural (SL on the wrong side of the price for the
            # current entry): no retry will fix it. We cut it to avoid blocking the event loop.
            age = time.time() - act.created_at
            if age > STOPS_STRUCTURAL_THRESHOLD_S:
                return "DROP_STOPS_STRUCTURAL"
            return "RETRY"
        return "DROP"


def _runner_done_callback(task):
    """Batch E: if the PendingQueue runner dies from an unhandled
    exception (not CancelledError), emit a critical anomaly — the queue
    stays BLOCKED until the next add(), no management is executed.
    """
    try:
        exc = task.exception()
    except asyncio.CancelledError:
        return
    except Exception:
        return
    if exc is None or isinstance(exc, asyncio.CancelledError):
        return
    try:
        import journal as _j_runner
        _j_runner.anomaly("bot", "mt5", "critical",
                          f"PendingQueue runner CRASHED with "
                          f"{type(exc).__name__}: {str(exc)[:200]} — the MT5 "
                          f"management queue is blocked until the next "
                          f"enqueue. Queued actions will not execute.",
                          exc_type=type(exc).__name__, exc_msg=str(exc)[:300])
    except Exception:
        pass


queue = PendingQueue()


# ─── High-level helpers ───────────────────────────────────────────────────────

def enqueue_modify_sl(signal: Signal, ticket: int, new_sl: float, label: str = ""):
    queue.add(PendingAction(
        kind="MODIFY_SLTP",
        ticket=ticket,
        signal=signal,
        new_sl=new_sl,
        label=label or f"modify SL→{new_sl}",
    ))


def enqueue_modify_tp(signal: Signal, ticket: int, new_tp: float, label: str = ""):
    queue.add(PendingAction(
        kind="MODIFY_SLTP",
        ticket=ticket,
        signal=signal,
        new_tp=new_tp,
        label=label or f"modify TP→{new_tp}",
    ))


def enqueue_modify_sltp(signal: Signal, ticket: int, new_sl: float, new_tp: float, label: str = ""):
    queue.add(PendingAction(
        kind="MODIFY_SLTP",
        ticket=ticket,
        signal=signal,
        new_sl=new_sl,
        new_tp=new_tp,
        label=label or f"modify SL→{new_sl} TP→{new_tp}",
    ))


def enqueue_close_position(signal: Signal, ticket: int, label: str = ""):
    queue.add(PendingAction(
        kind="CLOSE_POSITION",
        ticket=ticket,
        signal=signal,
        label=label or "close position",
    ))


def enqueue_cancel_pending(signal: Signal, ticket: int, label: str = ""):
    queue.add(PendingAction(
        kind="CANCEL_PENDING",
        ticket=ticket,
        signal=signal,
        label=label or "cancel pending",
    ))
