"""
journal.py — The bot's trade logging system.

Two complementary artifacts (both append-only, thread-safe):

  • data/trade_events.jsonl
        One line per atomic event. Used for forensics: filtering by
        signal_id reconstructs the complete timeline of any trade.

  • data/trade_journal.csv
        One row per signal when it closes. Used for macro analysis
        in pandas/Excel: win rate, tag distribution, PnL by channel, etc.

Auto-tagging: every closed trade receives a semantic tag (WIN_CLEAN,
LOSS_REVERSAL, TIMESTOP, etc.) that allows filtering and comparing groups of
trades without having to read the JSONL.

Typical usage from the listener:

    journal.event(sig_id, "signal_received", raw="XAU USD SELL NOW")
    journal.begin_trade(sig_id, channel="canal2", direction="SELL", ...)
    journal.event(sig_id, "market_filled", ticket=12345, price=4692.05)
    journal.update_trade(sig_id, market_filled_utc="...", market_entry=4692.05)
    journal.append_mgmt(sig_id, classified="MOVE_SL_TO_PRICE", applied=True)
    journal.update_extremes(sig_id, current_pl=-22.5, ts="...")
    journal.event(sig_id, "ticket_closed", ticket=12345, reason="SL", pl=-22.5)
    journal.finalize_trade(sig_id, closed_by="SL", total_pnl_usd=-22.5, ...)
"""

import contextvars
import csv
import json
from datetime import datetime, timezone
from pathlib import Path
from threading import Lock
from typing import Optional

# ─── Paths ──────────────────────────────────────────────────────────────────
DATA_DIR = Path(__file__).parent / "data"
DATA_DIR.mkdir(exist_ok=True)

EVENTS_FILE = DATA_DIR / "trade_events.jsonl"
JOURNAL_FILE = DATA_DIR / "trade_journal.csv"

# Separate files for signals from the test channel. Same format, but
# isolated from real ones so performance analysis is not contaminated.
EVENTS_TEST_FILE = DATA_DIR / "trade_events_TEST.jsonl"
JOURNAL_TEST_FILE = DATA_DIR / "trade_journal_TEST.csv"

# ─── Test mode isolation ────────────────────────────────────────────────────
# ContextVar: the listener wraps the test-channel handlers with
# `_test_context.set(True)`. Any call to journal/logger/strategies
# within that async stack sees is_test=True. asyncio.create_task() copies the
# context, so background tasks (dca_monitor) inherit the flag.
_test_context: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "journal_is_test", default=False
)
# Persistent registry by signal_id: once a signal is marked as
# test (when the first event/begin_trade arrives with contextvar=True), the
# flag is stored here so later calls (which may come from
# contexts without the contextvar) keep routing to the TEST file.
_test_signals: set[str] = set()
_test_signals_lock = Lock()


def is_test_mode() -> bool:
    """True if the current code is running under the test contextvar."""
    return _test_context.get()


def is_test_signal(signal_id: str) -> bool:
    """True if this specific signal was marked as a test."""
    with _test_signals_lock:
        return signal_id in _test_signals


def _mark_and_get_test(signal_id: str) -> bool:
    """Lazy-mark + lookup: if the signal is already in the registry it is a test;
    otherwise, check the contextvar — and if active, add it to the registry and
    return True. Idempotent, thread-safe.
    """
    with _test_signals_lock:
        if signal_id in _test_signals:
            return True
        if _test_context.get():
            _test_signals.add(signal_id)
            return True
        return False


def _forget_test_signal(signal_id: str):
    """Called from finalize_trade so memory does not grow indefinitely."""
    with _test_signals_lock:
        _test_signals.discard(signal_id)

# CSV schema — fixed column order
CSV_FIELDS = [
    "signal_id", "channel", "direction",
    "signal_received_utc", "market_filled_utc", "fill_latency_ms",
    "range_arrived_utc", "range_delay_sec",
    "tps_arrived_utc",
    "range_low", "range_high",
    "market_entry_price",
    "tps_initial", "sl_initial", "sl_final",
    "range_decision", "adverse_action",
    "n_tickets_opened", "n_dca_filled", "total_lot",
    "mfe_usd", "mae_usd", "mfe_at", "mae_at",
    "n_mgmt_msgs", "mgmt_msgs_classified", "mgmt_msgs_applied",
    "closed_at_utc", "closed_by", "duration_sec",
    "total_pnl_usd", "tag",
    "notes",
]

# ─── Internal state ─────────────────────────────────────────────────────────
_file_lock = Lock()         # protects disk writes
_trades_lock = Lock()       # protects the in-memory dict
_trades: dict[str, dict] = {}   # signal_id -> accumulator dict


# ─── Helpers ────────────────────────────────────────────────────────────────

def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def _serialize(value):
    """Converts non-JSON-friendly types (datetime, set, etc.) to strings."""
    if isinstance(value, datetime):
        return value.isoformat(timespec="milliseconds")
    if isinstance(value, (set, frozenset)):
        return list(value)
    return value


# ─── API: atomic events (JSONL) ─────────────────────────────────────────────

def event(signal_id: str, ev: str, **fields):
    """Writes one line to the JSONL event log.

    Routes to EVENTS_TEST_FILE if the signal is marked as a test (via contextvar
    or registry). Does not block the listener flow on an I/O error.
    """
    is_test = _mark_and_get_test(signal_id)
    target_file = EVENTS_TEST_FILE if is_test else EVENTS_FILE
    record = {"ts": _now_iso(), "sig": signal_id, "ev": ev}
    if is_test:
        record["test"] = True  # explicit mark in case they ever get mixed
    record.update(fields)
    try:
        with _file_lock:
            with open(target_file, "a", encoding="utf-8") as f:
                f.write(json.dumps(record, default=_serialize) + "\n")
    except Exception as e:
        # Never kill the listener because of a journal I/O failure
        print(f"[journal] ERROR writing event {ev} for {signal_id}: {e}")


# ─── API: anomalies (structured layer over event()) ───────────────────────

SEVERITIES = ("info", "warning", "critical")
CATEGORIES = (
    "naked", "sl_be", "fill", "channel_msg", "levels", "mt5", "outcome"
)


def anomaly(signal_id: str, category: str, severity: str,
            detail: str, **ctx):
    """Records a structured anomaly (layer over event()).

    Writes ev='anomaly' to the journal with a fixed schema
    {category, severity, detail, **ctx}. If severity='critical', it triggers
    notify() automatically via _notify_critical().

    Previously there were ~6 hardcoded sites doing journal.event() + notify()
    by hand with ad-hoc text. This unifies them: Telegram alerts
    become a by-product — any critical anomaly notifies, with
    category and severity serialized in notify_sent (filterable).

    Spec: docs/superpowers/specs/2026-05-19-registro-anomalias-design.md
    """
    if severity not in SEVERITIES:
        raise ValueError(
            f"severity '{severity}' is invalid; must be one of {SEVERITIES}")
    if category not in CATEGORIES:
        raise ValueError(
            f"category '{category}' is invalid; must be one of {CATEGORIES}")
    event(signal_id, "anomaly", category=category, severity=severity,
          detail=detail, **ctx)
    if severity == "critical":
        _notify_critical(signal_id, category, detail, ctx)


def _notify_critical(signal_id: str, category: str, detail: str, ctx: dict):
    """Triggers notify() for a critical anomaly. Defensive: never raises
    to the caller (try/except). Lazy import of listener.notify to avoid
    a circular journal→listener import (listener imports journal)."""
    try:
        import asyncio
        from listener import notify
        lines = "\n".join(f"  {k}: {v}" for k, v in ctx.items()) if ctx else ""
        text = (f"🚨 [CRITICAL] {category} — {signal_id}\n"
                f"{detail}\n"
                f"{lines}".rstrip())
        asyncio.create_task(notify(text))
    except Exception as e:
        print(f"[journal.anomaly] _notify_critical failed: {e}")


def health_verdict(anomalies: list[dict]) -> str:
    """Health verdict for a trade based on the maximum severity of its
    anomalies. PURE function — basis of the ledger's `health` field.

    failed   ← any severity='critical'
    degraded ← any severity='warning' (and no critical)
    ok       ← no anomalies or only 'info'
    """
    if any(a.get("severity") == "critical" for a in anomalies):
        return "failed"
    if any(a.get("severity") == "warning" for a in anomalies):
        return "degraded"
    return "ok"


# ─── API: cumulative in-memory tracking ────────────────────────────────────

def begin_trade(signal_id: str, **initial_fields):
    """Initializes in-memory tracking for a signal.

    Call this when the Signal is created in the listener (upon receiving the
    C1 sticker / C2 "BUY NOW"). From here on update_trade/append_mgmt/
    update_extremes will accumulate data.
    """
    with _trades_lock:
        _trades[signal_id] = {
            "signal_id": signal_id,
            "mgmt_msgs_classified": [],
            "mgmt_msgs_applied": [],
            "mfe_usd": 0.0,
            "mae_usd": 0.0,
            "n_dca_filled": 0,
            **initial_fields,
        }


def update_trade(signal_id: str, **fields):
    """Updates trade fields in memory (does not write to disk)."""
    with _trades_lock:
        if signal_id in _trades:
            _trades[signal_id].update(fields)


def append_mgmt(signal_id: str, classified: str, applied: bool):
    """Records that a management message was received and whether it was applied."""
    with _trades_lock:
        if signal_id in _trades:
            t = _trades[signal_id]
            t["mgmt_msgs_classified"].append(classified)
            t["mgmt_msgs_applied"].append(bool(applied))


def update_extremes(signal_id: str, current_pl: float, ts: Optional[str] = None):
    """Tracks MFE (maximum favorable excursion) and MAE (maximum adverse excursion) of floating PnL."""
    if ts is None:
        ts = _now_iso()
    with _trades_lock:
        t = _trades.get(signal_id)
        if t is None:
            return
        if current_pl > (t.get("mfe_usd") or 0):
            t["mfe_usd"] = current_pl
            t["mfe_at"] = ts
        if current_pl < (t.get("mae_usd") or 0):
            t["mae_usd"] = current_pl
            t["mae_at"] = ts


def increment_dca_filled(signal_id: str):
    """Increments the filled-DCA counter."""
    with _trades_lock:
        if signal_id in _trades:
            _trades[signal_id]["n_dca_filled"] = (
                _trades[signal_id].get("n_dca_filled", 0) + 1
            )


def get_trade(signal_id: str) -> Optional[dict]:
    """Returns a copy of the current in-memory trade state."""
    with _trades_lock:
        t = _trades.get(signal_id)
        return dict(t) if t else None


# ─── API: closing and writing to the CSV ───────────────────────────────────

def finalize_trade(signal_id: str, **final_fields):
    """Closes the trade in memory and writes the final row to the CSV.

    final_fields must include at least:
        closed_at_utc, closed_by, total_pnl_usd, duration_sec
    """
    with _trades_lock:
        t = _trades.pop(signal_id, None)
    if t is None:
        # In case finalize_trade is called twice or without a prior begin_trade
        t = {"signal_id": signal_id, "mgmt_msgs_classified": [],
             "mgmt_msgs_applied": [], "mfe_usd": 0.0, "mae_usd": 0.0}

    t.update(final_fields)
    t["n_mgmt_msgs"] = len(t.get("mgmt_msgs_classified", []))
    t["tag"] = _auto_tag(t)

    # Serialize lists/dicts for the CSV
    for key in ("tps_initial", "mgmt_msgs_classified", "mgmt_msgs_applied"):
        if key in t and isinstance(t[key], (list, tuple, dict)):
            t[key] = json.dumps(t[key], default=_serialize)

    # Route to the TEST file if the signal was marked as a test
    is_test = _mark_and_get_test(signal_id)
    target_file = JOURNAL_TEST_FILE if is_test else JOURNAL_FILE

    try:
        with _file_lock:
            write_header = not target_file.exists()
            with open(target_file, "a", encoding="utf-8", newline="") as f:
                writer = csv.DictWriter(
                    f, fieldnames=CSV_FIELDS, extrasaction="ignore"
                )
                if write_header:
                    writer.writeheader()
                writer.writerow(t)
    except Exception as e:
        print(f"[journal] ERROR writing final row for {signal_id}: {e}")

    # Also leave a trace in events (routing already follows _mark_and_get_test)
    event(signal_id, "signal_closed", tag=t.get("tag"),
          total_pl=t.get("total_pnl_usd"))

    # Clean up the registry so past tests do not accumulate in memory
    if is_test:
        _forget_test_signal(signal_id)


# ─── Auto-tagging ───────────────────────────────────────────────────────────

def _auto_tag(row: dict) -> str:
    """Assigns a semantic tag to the trade based on outcome and metrics.

    Tags:
        WIN_CLEAN         — Closed at TP, mae < $5 (ideal trade)
        WIN_NORMAL        — Closed at TP, nothing unusual
        WIN_SCARY         — Closed at TP but mae > $15 (we suffered but got out)
        WIN_SHORT         — Closed at TP but mfe > pnl×1.5 (we closed early)
        LOSS_CLEAN        — Closed at SL, mfe < $3 (bad signal from the start)
        LOSS_NORMAL       — Closed at SL, no clear pattern
        LOSS_REVERSAL     — Closed at SL but mfe > $10 (BE would have saved it)
        LOSS_MGMT_IGNORED — Closed at SL and >=1 management message was ignored
        TIMESTOP          — Closed by time-stop or notification
        MANUAL            — Closed manually by the user
        OTHER             — Any other case
    """
    closed_by = (row.get("closed_by") or "").upper()
    pl = row.get("total_pnl_usd") or 0
    mfe = row.get("mfe_usd") or 0
    mae = abs(row.get("mae_usd") or 0)

    classified = row.get("mgmt_msgs_classified", [])
    applied = row.get("mgmt_msgs_applied", [])
    n_mgmt = len(classified) if isinstance(classified, list) else 0
    n_applied = sum(applied) if isinstance(applied, list) else 0
    n_ignored = max(0, n_mgmt - n_applied)

    if "TIMESTOP" in closed_by or "TIME_STOP" in closed_by:
        return "TIMESTOP"
    if "MANUAL" in closed_by:
        return "MANUAL"

    if pl > 0:
        if mae < 5:
            return "WIN_CLEAN"
        if mfe > pl * 1.5:
            return "WIN_SHORT"
        if mae > 15:
            return "WIN_SCARY"
        return "WIN_NORMAL"

    if pl < 0:
        if n_ignored > 0:
            return "LOSS_MGMT_IGNORED"
        if mfe < 3:
            return "LOSS_CLEAN"
        if mfe > 10:
            return "LOSS_REVERSAL"
        return "LOSS_NORMAL"

    return "OTHER"


# ─── Reader utility ─────────────────────────────────────────────────────────

def get_timeline(signal_id: str) -> list[dict]:
    """Reconstructs a signal's event timeline from the JSONL.

    Useful for manual forensics or for visualization tools.
    """
    if not EVENTS_FILE.exists():
        return []
    out = []
    with open(EVENTS_FILE, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            if rec.get("sig") == signal_id:
                out.append(rec)
    return out
