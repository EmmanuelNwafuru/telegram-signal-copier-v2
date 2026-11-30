"""
reconcile.py — Reconciler: bot journal + MT5 history → truth ledger.

PROBLEM IT SOLVES
─────────────────
The bot has TWO realities:
  • What the bot THINKS happened  → data/trade_events.jsonl (the journal)
  • What ACTUALLY happened        → MT5 (the broker, immutable history)

The journal is the bot's "diary" and is fallible: it loses positions on
resyncs, records incomplete P&L, corrupts timestamps. Real audits
(15-May 2026) found the journal off by $12.56 in one week.

This script builds `data/ledger.jsonl` — ONE row per trade, with the
TRUTH verified against MT5. The ledger:
  • Pulls ALL positions from MT5 by comment pattern (not by what
    the bot thought it had) → captures lost Market B, etc.
  • Real P&L per deal (profit + swap + commission + fee).
  • Flags journal vs MT5 discrepancies.
  • Is IDEMPOTENT and REGENERABLE: it can be fully rebuilt from scratch at
    any time. No bot bug can lose data — MT5 is immutable.

USAGE
─────
  python reconcile.py                  # reconcile everything, write ledger.jsonl
  python reconcile.py --since 2026-05-01   # only from a date
  python reconcile.py --quiet          # no console summary

The watcher runs it at session close. It can also be run manually.
"""

import json
import re
import sys
import time
from collections import defaultdict
from datetime import datetime, timezone, timedelta
from pathlib import Path

from journal import health_verdict

if sys.platform == "win32":
    sys.stdout.reconfigure(encoding="utf-8")

try:
    import MetaTrader5 as mt5
except ImportError:
    print("ERROR: pip install MetaTrader5")
    sys.exit(1)

DATA_DIR = Path(__file__).parent / "data"
JOURNAL_FILE = DATA_DIR / "trade_events.jsonl"
LEDGER_FILE = DATA_DIR / "ledger.jsonl"

# Tolerance (USD) for considering the journal and MT5 to "match".
RECONCILE_TOLERANCE_USD = 0.50


# ─── Parsing MT5 comments ──────────────────────────────────────────────────────

# c1_19569 / c2_12497 / c2_12497_B / c2_12497_B1..B4 / c2_12015_rescue /
# DCA_c1_19569_4593.5. The Telegram message_id has >=4 digits.
# Require \d{4,} to discard old test-noise comments (c2_55, c2_57...).
# Suffix _B = legacy double market; _B1.._B4 = scale_out mode legs.
_RX_SIG = re.compile(r"^(DCA_)?c([12])_(\d{4,})(_B\d*|_rescue)?")
# OLD DCA format (April 2026): "DCA_4572.0" — no sig_id. These DCAs were
# associated with the same-magic market opened just before (temporal proximity),
# same heuristic as executor.list_open_positions_grouped.
_RX_DCA_OLD = re.compile(r"^DCA_[\d.]+$")


def parse_sig_role(comment: str):
    """From a deal's comment, returns (sig_id, role).

    role: market_a | market_b | scale_out_leg | rescue | dca | None.
    """
    m = _RX_SIG.match(comment or "")
    if not m:
        return None, None
    sig_id = f"canal{m.group(2)}_{m.group(3)}"
    if m.group(1):                       # "DCA_" prefix
        return sig_id, "dca"
    suf = m.group(4)
    if suf == "_B":                      # legacy double market (Pos B)
        return sig_id, "market_b"
    if suf and suf.startswith("_B"):     # _B1.._B4 → scale_out mode leg
        return sig_id, "scale_out_leg"
    if suf == "_rescue":
        return sig_id, "rescue"
    return sig_id, "market_a"


def close_reason_from_comment(comment: str) -> str:
    """Classifies the close reason from the exit deal's comment."""
    c = (comment or "").lower()
    if c.startswith("[sl"):
        return "sl"
    if c.startswith("[tp"):
        return "tp"
    if c.startswith("[be"):
        return "be"
    if "bot_close" in c:
        return "bot_close"
    return "other"


def _ticket_key(ticket) -> str | None:
    if ticket is None:
        return None
    try:
        return str(int(ticket))
    except (TypeError, ValueError):
        return str(ticket)


def _level_history_bucket(journal_row: dict, ticket) -> dict | None:
    key = _ticket_key(ticket)
    if key is None:
        return None
    all_hist = journal_row.setdefault("ticket_level_history", {})
    return all_hist.setdefault(key, {"sl_history": [], "tp_history": []})


def _append_level_history(journal_row: dict, event: dict, status: str):
    """Capture SL/TP request/confirm/failure events by ticket."""
    bucket = _level_history_bucket(journal_row, event.get("ticket"))
    if bucket is None:
        return
    source = event.get("label") or event.get("ev") or "mt5"
    base = {
        "ts": event.get("ts"),
        "source": source,
        "status": status,
    }
    retcode = event.get("retcode", event.get("last_retcode"))
    if retcode is not None:
        base["retcode"] = retcode
    if event.get("attempts") is not None:
        base["attempts"] = event.get("attempts")
    if event.get("new_sl") is not None:
        bucket["sl_history"].append({**base, "sl": event.get("new_sl")})
    if event.get("new_tp") is not None:
        bucket["tp_history"].append({**base, "tp": event.get("new_tp")})


def _parse_iso(ts: str | None):
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


def _derive_post_time_stop_outcome(journal: dict, positions: list[dict],
                                   status: str) -> str | None:
    timeline = journal.get("timeline") or []
    ts_events = [e for e in timeline if e.get("event") == "time_stop_notified"]
    if not ts_events:
        return None
    ts = _parse_iso(ts_events[-1].get("ts"))
    if status in ("open", "partial"):
        return "open_after_time_stop"
    if status == "no_position":
        return "no_position_after_time_stop"

    closed_after = []
    for p in positions:
        close_dt = _parse_iso(p.get("close_dt_utc"))
        if ts is None or close_dt is None or close_dt >= ts:
            closed_after.append(p)
    if not closed_after:
        return "closed_before_time_stop_reconcile_gap"
    reasons = {p.get("close_reason") for p in closed_after}
    pnl = sum(p.get("pnl_net") or 0 for p in closed_after)
    if reasons == {"sl"}:
        return "sl_after_time_stop"
    if any(r == "bot_close" for r in reasons):
        return "manual_or_bot_close_after_time_stop"
    if pnl > 0:
        return "profit_after_time_stop"
    if pnl < 0:
        return "loss_after_time_stop"
    return "flat_after_time_stop"


def _with_forensic_position_history(positions: list[dict],
                                    journal: dict) -> list[dict]:
    histories = journal.get("ticket_level_history") or {}
    out = []
    for p in positions:
        row = dict(p)
        key = _ticket_key(row.get("ticket")) or ""
        hist = histories.get(key)
        if hist is None and key.isdigit():
            hist = histories.get(int(key))
        hist = hist or {}
        row["sl_history"] = hist.get("sl_history", row.get("sl_history", []))
        row["tp_history"] = hist.get("tp_history", row.get("tp_history", []))
        out.append(row)
    return out


# ─── Journal loading ───────────────────────────────────────────────────────────

def _attach_bot_version(index: dict, sessions: list[dict]):
    """Associates each signal with the bot session that was running when it
    was received. For each sig in the index, finds the `session_started` whose
    `started_utc <= signal_dt_utc < next_session_started`. Mutate-in-place:
    sets `d["bot_version"] = {...}` when there is a match.

    Enables slicing metrics by code version: 'after deploy X,
    Y% improved'. If there are no sessions (old journal), no-op.
    """
    if not sessions:
        return
    sessions_sorted = sorted(sessions, key=lambda s: s.get("started_utc") or "")
    for sid, d in index.items():
        sig_ts = d.get("signal_dt_utc") or ""
        if not sig_ts:
            continue
        # Last session started at or before the signal time.
        match = None
        for s in sessions_sorted:
            if (s.get("started_utc") or "") <= sig_ts:
                match = s
            else:
                break
        if match:
            d["bot_version"] = {
                "git_commit": match.get("git_commit"),
                "git_branch": match.get("git_branch"),
                "git_dirty": match.get("git_dirty"),
                "session_started_utc": match.get("started_utc"),
            }


def load_journal_index(path: Path) -> dict:
    """Indexes the journal by sig_id. Returns {sig_id: {...fields...}}.

    Extracts what is needed to reconcile: signal metadata, levels,
    tp_hits, signal_closed, categorized anomalies, entry_quality from
    layered_decision, market_context at entry, and bot_version of the
    running session.
    """
    index = {}
    sessions = []  # session_started events (sig='bot'): for _attach_bot_version
    if not path.exists():
        return index

    # T6: key events that go into each trade's `timeline`.
    # Batch C adds: time_stop_notified + edits/deletes + scale_out legs.
    # Without these, important operational context was missing from the ledger.
    _TIMELINE_EVS = {
        "signal_received", "market_filled", "range_arrived", "tp_hit",
        "signal_closed", "naked_signal_detected", "mt5_action_failed",
        "canal1_parser_incomplete", "canal1_text_processed_but_naked",
        "anomaly",
        # Batch C — operational events that tell the trade's story
        "time_stop_notified",
        "channel_msg_deleted",
        "canal1_text_edited",
        "scale_out_leg_filled",
        "scale_out_leg_fill_failed",
        "strategy_snapshot",
        "mt5_order_requested",
        "mt5_order_result",
        "mt5_modify_requested",
        "mt5_modify_confirmed",
        "mt5_close_requested",
        "mt5_close_result",
        "mt5_cancel_requested",
        "mt5_cancel_result",
    }

    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            e = json.loads(line)
        except json.JSONDecodeError:
            continue
        # session_started is outside the channel sig filter (sig='bot').
        # We collect it separately to later associate it with each signal by time.
        if e.get("ev") == "session_started":
            sessions.append({
                "started_utc": e.get("started_utc"),
                "git_commit": e.get("git_commit"),
                "git_branch": e.get("git_branch"),
                "git_dirty": e.get("git_dirty"),
            })
            continue
        sid = e.get("sig")
        ev = e.get("ev")
        if not sid or not sid.startswith("canal") or not ev:
            continue

        d = index.setdefault(sid, {
            "sig_id": sid,
            "channel": sid.split("_")[0],
            "direction": None,
            "signal_dt_utc": None,
            "range": None,
            "tps": None,
            "sl": None,
            "tp_hit_indices": set(),
            "journal_tag": None,
            "journal_total_pl": None,
            "has_signal_closed": False,
            "n_resyncs": 0,
            # Count of positions the JOURNAL says the signal had.
            # Used to detect when MT5 (by comment) identifies fewer
            # → old signal with old-format DCAs not reconcilable.
            "n_market_filled": 0,
            "n_market_b_filled": 0,
            "n_dca_filled": 0,
            "n_scale_out_legs": 0,
            # ── T5: per-trade dossier enrichment ──
            "anomalies": [],          # rollup of ev='anomaly' by sig
            "entry_quality": None,    # from layered_decision
            "market_context": None,   # from market_context event
            "bot_version": None,      # via _attach_bot_version
            # ── T6: full dossier (signal, management, chronology) ──
            "signal_text": None,      # raw_text from signal_received (canal2)
                                      # or text_preview from canal1_text_processing
            "management": [],         # each mgmt_msg with classification + applied
            "timeline": [],           # key trade milestones
            "ticket_level_history": {},
            "strategy_snapshot": None,
            "order_lifecycle": [],
        })

        if ev == "signal_received":
            d["direction"] = e.get("direction")
            d["signal_dt_utc"] = e.get("ts")
            # T6: signal_text — canal2 provides raw_text; canal1 fills it
            # below from canal1_text_processing (fallback).
            if e.get("raw_text") and not d.get("signal_text"):
                d["signal_text"] = e.get("raw_text")
        elif ev == "market_filled":
            d["n_market_filled"] += 1
        elif ev == "market_b_filled":
            d["n_market_b_filled"] += 1
        elif ev == "dca_filled":
            d["n_dca_filled"] += 1
        elif ev == "scale_out_leg_filled":
            d["n_scale_out_legs"] += 1
        elif ev == "range_arrived":
            lo, hi = e.get("range_low"), e.get("range_high")
            if lo is not None and hi is not None:
                d["range"] = [lo, hi]
        elif ev in ("tps_updated", "tps_arrived"):
            if e.get("tps"):
                d["tps"] = list(e["tps"])
        elif ev in ("sl_updated", "sl_arrived"):
            if e.get("sl") is not None:
                d["sl"] = e.get("sl")
        elif ev == "tp_hit":
            ti = e.get("tp_index")
            if ti is not None:
                d["tp_hit_indices"].add(ti)
        elif ev == "signal_closed":
            d["has_signal_closed"] = True
            d["journal_tag"] = e.get("tag")
            d["journal_total_pl"] = e.get("total_pl")
        elif ev == "signal_resync_from_mt5":
            d["n_resyncs"] += 1
        # ── T5: anomaly layer + context at entry ──
        elif ev == "anomaly":
            d["anomalies"].append({
                "ts": e.get("ts"),
                "category": e.get("category"),
                "severity": e.get("severity"),
                "detail": e.get("detail"),
                # additional ctx (ticket, retcode, …) preserved as-is
                **{k: v for k, v in e.items()
                   if k not in ("ts", "sig", "ev", "category", "severity",
                                "detail")},
            })
        elif ev == "layered_decision":
            d["entry_quality"] = {
                "case": e.get("case"),
                "entry": e.get("entry"),
                "range_low": e.get("range_low"),
                "range_high": e.get("range_high"),
                "action_planned": e.get("action_planned"),
            }
        elif ev == "market_context":
            d["market_context"] = {
                "atr_m5_14": e.get("atr_m5_14"),
                "recent_5m_range": e.get("recent_5m_range"),
                "current_price_at_signal": e.get("current_price_at_signal"),
            }
        # ── T6: complete dossier per trade ──
        elif ev == "canal1_text_processing":
            # signal_text fallback for canal1 (whose signal_received
            # does not carry raw_text — only trigger/sticker_id).
            if not d.get("signal_text"):
                d["signal_text"] = e.get("text_preview")
        elif ev == "mgmt_msg":
            d["management"].append({
                "ts": e.get("ts"),
                "raw_text": e.get("raw_snippet"),
                "classified": e.get("action"),
                "confidence": e.get("confidence"),
                "applied": e.get("will_apply", False),
                "skip_reason": ("ambiguous_notified"
                                if e.get("ambiguous_notified") else None),
            })

        # T6: timeline — key trade events (OUTSIDE the elif chain,
        # applied to EVERY matching event, including ones already handled
        # by earlier branches).
        if ev == "strategy_snapshot":
            d["strategy_snapshot"] = {
                k: v for k, v in e.items()
                if k not in ("ts", "sig", "ev")
            }
        elif ev == "mt5_modify_requested":
            _append_level_history(d, e, "requested")
        elif ev == "mt5_modify_confirmed":
            _append_level_history(d, e, "confirmed")
        elif ev == "mt5_action_failed":
            _append_level_history(d, e, "failed")

        if ev.startswith("mt5_"):
            d["order_lifecycle"].append({
                k: v for k, v in e.items()
                if k not in ("sig",)
            })

        if ev in _TIMELINE_EVS:
            d["timeline"].append({"ts": e.get("ts"), "event": ev})

    # Associates each sig with the session (session_started) that was running
    # when it was received → each ledger row carries its bot_version.
    _attach_bot_version(index, sessions)

    # Only return sig_ids that had signal_received — these are REAL signals
    # the bot attempted to trade. The other journal sig_ids are
    # management messages, msg_dropped, handler_entry of non-signals, etc.
    return {s: d for s, d in index.items() if d.get("signal_dt_utc")}


# ─── Load MT5 positions ────────────────────────────────────────────────────────

def _fetch_deals_synced(t_from: datetime, t_to: datetime,
                        expected_sigs: set | None, *, quiet: bool = False):
    """history_deals_get, waiting for the MT5 terminal to finish syncing.

    PROBLEM (bug observed 2026-05-18)
    ───────────────────────────────────
    After mt5.initialize() the terminal keeps downloading the recent
    history from the server ASYNCHRONOUSLY. Calling history_deals_get
    immediately returns an INCOMPLETE history: today's deals are missing and
    its signals are reconciled as 'no_position' → erroneous ledger. That day
    the watcher reconciled the session's 20 signals as having no position;
    re-running reconcile (with MT5 already synced) fixed it.

    SOLUTION
    ────────
    history_deals_get is retried until TWO conditions are met:
      1. Oracle — all signals the JOURNAL says recently filled a
         position already appear in the history. The journal is a local
         file, always up to date; MT5 is the side that arrives late.
         If the journal knows a fill MT5 does not, sync is missing.
      2. Stability — deal count does not grow between two reads
         (covers the rare case of a close deal still in flight, with no
         oracle if there are no recent signals to expect).
    If retries are exhausted, reconcile with whatever is available and warn
    loudly: better a ledger with a warning than a silently false ledger.
    """
    RETRIES, PAUSE = 12, 2.5
    expected = expected_sigs or set()
    deals = mt5.history_deals_get(t_from, t_to) or ()
    prev_count = None
    for attempt in range(RETRIES):
        present = {parse_sig_role(d.comment)[0] for d in deals}
        present.discard(None)
        missing = expected - present
        stable = prev_count is not None and len(deals) == prev_count
        if not missing and stable:
            if not quiet and attempt >= 2:
                print(f"  MT5: history synced after "
                      f"~{attempt * PAUSE:.0f}s ({len(deals)} deals)")
            return deals
        prev_count = len(deals)
        time.sleep(PAUSE)
        deals = mt5.history_deals_get(t_from, t_to) or ()
    if not quiet:
        still = expected - {parse_sig_role(d.comment)[0] for d in deals}
        still.discard(None)
        extra = (f"; {len(still)} journal signal(s) not appearing in MT5"
                 if still else "")
        print(f"  ⚠ MT5: sync NOT confirmed after {RETRIES * PAUSE:.0f}s — "
              f"reconciling with {len(deals)} available deals{extra}")
    return deals


def load_mt5_positions(t_from: datetime, t_to: datetime,
                       expected_sigs: set | None = None, *,
                       quiet: bool = False) -> dict:
    """Groups MT5 deal history by sig_id.

    Returns {sig_id: [position_dict, ...]} where each position_dict has
    real P&L (profit+swap+commission+fee) and open/close metadata.

    A "position" = all deals sharing position_id (open
    DEAL_ENTRY_IN entry=0 + close DEAL_ENTRY_OUT entry=1, or
    DEAL_ENTRY_OUT_BY entry=3 when closed "by" an opposite position).

    `expected_sigs`: sig_ids the journal says recently filled a position.
    If provided, waits for the MT5 terminal to finish syncing history
    before trusting it (see _fetch_deals_synced).
    """
    deals = _fetch_deals_synced(t_from, t_to, expected_sigs, quiet=quiet)

    # ── Deal type tripwire ─────────────────────────────────────────────
    # The entry=3 bug slipped in because code assumed "close = entry==1"
    # and NOBODY checked whether MT5 returned other types. Here we verify
    # every deal is a type this function handles explicitly:
    #   0 = DEAL_ENTRY_IN     (open)
    #   1 = DEAL_ENTRY_OUT    (normal close)
    #   3 = DEAL_ENTRY_OUT_BY (close "by" an opposite position)
    # If another appears (2 = INOUT/reverse, or anything else), WARN loudly:
    # P&L for those positions would not be reliable and this code must be extended.
    # That way a new case never gets silently lost again.
    _HANDLED_ENTRIES = {0, 1, 3}
    _unknown = sorted({d.entry for d in deals} - _HANDLED_ENTRIES)
    if _unknown:
        print(f"\n{'!' * 70}\n"
              f"!! RECONCILER: MT5 returned deals with unhandled entry {_unknown}.\n"
              f"!! P&L for those positions is NOT reliable. "
              f"Extend load_mt5_positions().\n"
              f"{'!' * 70}\n")

    # Group deals by position_id
    by_pos = defaultdict(list)
    for d in deals:
        by_pos[d.position_id].append(d)

    result = defaultdict(list)

    for pos_id, dl in by_pos.items():
        dl_sorted = sorted(dl, key=lambda d: d.time_msc)
        open_deal = next((d for d in dl_sorted if d.entry == 0), None)
        # Close = entry=1 (DEAL_ENTRY_OUT, normal close) or entry=3
        # (DEAL_ENTRY_OUT_BY, close "by" an opposite position — hedging).
        # Without 3, positions closed by close-by would be treated as
        # open and their P&L would not enter pnl_real_mt5.
        close_deal = next((d for d in dl_sorted if d.entry in (1, 3)), None)

        # Identify sig_id and role: the open deal carries the useful comment.
        # ONLY by comment with explicit sig_id — NO proximity heuristic.
        # Old-format DCAs ("DCA_4572.0", without sig_id) CANNOT be
        # reliably associated: the data does not exist in MT5. reconcile_signal
        # detects those cases by comparing with journal count and marks the
        # row as not-100%-reconcilable instead of guessing.
        sig_id = role = None
        for d in dl_sorted:
            s, r = parse_sig_role(d.comment)
            if s:
                sig_id, role = s, r
                break
        if not sig_id:
            continue  # position without identifiable sig_id — ignored

        # Net P&L = profit + swap + commission + fee of ALL deals
        pnl_net = sum(d.profit + d.swap + d.commission + getattr(d, "fee", 0.0)
                      for d in dl_sorted)

        result[sig_id].append({
            "position_id": pos_id,
            "ticket": open_deal.ticket if open_deal else dl_sorted[0].ticket,
            "role": role,
            "open_price": open_deal.price if open_deal else None,
            "open_dt_utc": (datetime.fromtimestamp(open_deal.time, tz=timezone.utc)
                            .isoformat(timespec="seconds")) if open_deal else None,
            "close_price": close_deal.price if close_deal else None,
            "close_dt_utc": (datetime.fromtimestamp(close_deal.time, tz=timezone.utc)
                             .isoformat(timespec="seconds")) if close_deal else None,
            "close_reason": (close_reason_from_comment(close_deal.comment)
                             if close_deal else None),
            "is_closed": close_deal is not None,
            "pnl_net": round(pnl_net, 2),
            "volume": open_deal.volume if open_deal else None,
            # T6: per-leg chronology — minimal v1 (empty). Detailed
            # reconstruction from sl_by_ticket events is a follow-up: the
            # field is here already so consumers can rely on its shape.
            "sl_history": [],
            "tp_history": [],
        })

    return dict(result)


# ─── Reconcile a signal ────────────────────────────────────────────────────────

def reconcile_signal(sig_id: str, journal: dict | None,
                     mt5_positions: list | None) -> dict:
    """Produces one ledger row by cross-checking journal and MT5 for a signal."""
    journal = journal or {}
    mt5_positions = mt5_positions or []

    flags = []

    # ── Position status ──
    n_pos = len(mt5_positions)
    n_closed = sum(1 for p in mt5_positions if p["is_closed"])
    n_open = n_pos - n_closed

    if n_pos == 0:
        status = "no_position"   # signal received but never opened in MT5
    elif n_open == 0:
        status = "closed"
    elif n_closed == 0:
        status = "open"
    else:
        status = "partial"      # some closed, others open

    # ── Did MT5 capture ALL positions the journal recorded? ──
    # If MT5 identifies FEWER positions than the journal counted, the
    # pnl_real_mt5 is PARTIAL — not the complete truth. Possible causes:
    #   • old signal with old-format DCAs ("DCA_4572.0" without sig_id)
    #   • a scale_out leg that never reached MT5 or had a corrupted comment
    # Flagged and NOT used to balance accounting.
    n_pos_journal = (journal.get("n_market_filled", 0)
                     + journal.get("n_market_b_filled", 0)
                     + journal.get("n_dca_filled", 0)
                     + journal.get("n_scale_out_legs", 0))
    pnl_mt5_complete = True
    if n_pos_journal > 0 and n_pos < n_pos_journal:
        pnl_mt5_complete = False
        flags.append(f"PNL_PARCIAL_mt5_identifico_{n_pos}_de_{n_pos_journal}_pos"
                      f" (journal positions not found in MT5)")

    # ── P&L: truth (MT5) vs what the bot believed ──
    pnl_real = round(sum(p["pnl_net"] for p in mt5_positions if p["is_closed"]), 2)
    pnl_journal = journal.get("journal_total_pl")

    pnl_discrepancy = None
    reconciled_ok = None
    # Only evaluate discrepancy if MT5 P&L is COMPLETE (reliable).
    if pnl_journal is not None and status == "closed" and pnl_mt5_complete:
        pnl_discrepancy = round(pnl_real - pnl_journal, 2)
        reconciled_ok = abs(pnl_discrepancy) < RECONCILE_TOLERANCE_USD
        if not reconciled_ok:
            flags.append(f"PNL_DISCREPANCY_{pnl_discrepancy:+.2f}")

    # ── Anomaly detection ──
    if journal and not journal.get("has_signal_closed") and status == "closed":
        flags.append("HUERFANO_journal_sin_signal_closed")
    if journal and journal.get("has_signal_closed") and status == "open":
        flags.append("journal_cerro_pero_MT5_tiene_pos_abierta")
    if not journal and mt5_positions:
        flags.append("posicion_MT5_sin_senal_en_journal")
    if journal.get("n_resyncs", 0) > 0:
        flags.append(f"vivio_{journal['n_resyncs']}_resync(s)")
    # Lost Market B: ONLY an anomaly if the JOURNAL recorded a
    # market_b_filled but MT5 cannot find it. Signals before double market
    # (14-May) do not have Market B and that is normal — no flag.
    roles = {p["role"] for p in mt5_positions}
    if journal.get("n_market_b_filled", 0) > 0 and "market_b" not in roles:
        flags.append("MARKET_B_PERDIDO_journal_lo_registro_MT5_no")

    # ── Highest TP touched (from journal tp_hit) ──
    tp_hits = journal.get("tp_hit_indices") or set()
    max_tp_touched = max(tp_hits) if tp_hits else None

    # ── Timestamps ──
    open_dts = [p["open_dt_utc"] for p in mt5_positions if p["open_dt_utc"]]
    close_dts = [p["close_dt_utc"] for p in mt5_positions if p["close_dt_utc"]]
    open_dt = min(open_dts) if open_dts else None
    close_dt = max(close_dts) if close_dts else None
    duration_min = None
    if open_dt and close_dt:
        o = _parse_iso(open_dt)
        c = _parse_iso(close_dt)
        if o is not None and c is not None:
            duration_min = round((c - o).total_seconds() / 60, 1)

    positions_for_ledger = _with_forensic_position_history(mt5_positions, journal)
    post_time_stop_outcome = _derive_post_time_stop_outcome(
        journal, positions_for_ledger, status)
    anomalies = list(journal.get("anomalies", []))
    if post_time_stop_outcome == "sl_after_time_stop":
        anomalies.append({
            "ts": close_dt,
            "category": "outcome",
            "severity": "warning",
            "detail": "trade closed at SL after notify-only time-stop fired",
            "derived": True,
            "outcome": post_time_stop_outcome,
        })

    return {
        "sig_id": sig_id,
        "channel": journal.get("channel") or sig_id.split("_")[0],
        "direction": journal.get("direction"),
        "signal_dt_utc": journal.get("signal_dt_utc"),
        "open_dt_utc": open_dt,
        "close_dt_utc": close_dt,
        "duration_min": duration_min,
        "status": status,
        # Real MT5 positions
        "n_positions": n_pos,
        "n_closed": n_closed,
        "n_open": n_open,
        "positions": positions_for_ledger,
        # P&L: truth vs journal
        "pnl_real_mt5": pnl_real,
        "pnl_journal": pnl_journal,
        "pnl_discrepancy": pnl_discrepancy,
        "reconciled_ok": reconciled_ok,
        "pnl_mt5_complete": pnl_mt5_complete,   # False = old DCAs not associated
        "n_positions_journal": n_pos_journal,
        # Levels
        "range": journal.get("range"),
        "tps": journal.get("tps"),
        "sl": journal.get("sl"),
        "max_tp_idx_touched": max_tp_touched,
        # Journal state
        "journal_tag": journal.get("journal_tag"),
        "journal_has_signal_closed": journal.get("has_signal_closed", False),
        # Detected anomalies (legacy flags + structured T5 layer)
        "flags": flags,
        "anomalies": anomalies,
        "health": health_verdict(anomalies),
        "post_time_stop_outcome": post_time_stop_outcome,
        "entry_quality": journal.get("entry_quality"),
        "market_context": journal.get("market_context"),
        "bot_version": journal.get("bot_version"),
        "strategy_snapshot": journal.get("strategy_snapshot"),
        "order_lifecycle": journal.get("order_lifecycle", []),
        # Complete dossier per trade (T6)
        "signal_text": journal.get("signal_text"),
        "management": journal.get("management", []),
        "timeline": journal.get("timeline", []),
        "reconciled_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }


# ─── Orchestration ────────────────────────────────────────────────────────────

def main():
    quiet = "--quiet" in sys.argv
    since = None
    for i, a in enumerate(sys.argv):
        if a == "--since" and i + 1 < len(sys.argv):
            since = sys.argv[i + 1]

    if not quiet:
        print("=" * 70)
        print("  RECONCILER — bot journal + MT5 → truth ledger")
        print("=" * 70)

    # 1. Load journal
    journal_index = load_journal_index(JOURNAL_FILE)
    if not quiet:
        print(f"\nJournal: {len(journal_index)} signals indexed")

    # 2. Date range for MT5: from the first journal event
    if since:
        t_from = datetime.fromisoformat(since).replace(tzinfo=timezone.utc)
    else:
        all_dts = [d["signal_dt_utc"] for d in journal_index.values()
                   if d.get("signal_dt_utc")]
        if all_dts:
            earliest = min(all_dts)
            t_from = (datetime.fromisoformat(earliest.replace("Z", "+00:00"))
                      - timedelta(days=1))
        else:
            t_from = datetime.now(timezone.utc) - timedelta(days=30)
    t_to = datetime.now(timezone.utc) + timedelta(hours=2)

    # Signals the journal says filled a position in the last 48h.
    # These are the only ones subject to MT5 history sync race:
    # older deals are already in the terminal's local cache. The
    # sync-wait in load_mt5_positions waits for ALL of them to appear in MT5.
    _recent = (datetime.now(timezone.utc) - timedelta(days=2)).strftime("%Y-%m-%d")
    expected_sigs = {
        sid for sid, d in journal_index.items()
        if (d.get("signal_dt_utc") or "")[:10] >= _recent
        and (d.get("n_market_filled", 0) + d.get("n_market_b_filled", 0)
             + d.get("n_dca_filled", 0) + d.get("n_scale_out_legs", 0)) > 0
    }
    if not quiet and expected_sigs:
        print(f"Recent signals with position (journal): {len(expected_sigs)} "
              f"→ will wait for MT5 sync before reconciling")

    # 3. Load MT5
    if not mt5.initialize():
        print(f"ERROR MT5 init: {mt5.last_error()}")
        sys.exit(1)
    try:
        mt5_positions = load_mt5_positions(t_from, t_to, expected_sigs,
                                           quiet=quiet)
    finally:
        mt5.shutdown()
    if not quiet:
        n_pos_total = sum(len(v) for v in mt5_positions.values())
        print(f"MT5: {len(mt5_positions)} signals with positions "
              f"({n_pos_total} positions, since {t_from.date()})")

    # 4. Reconcile.
    # The ledger reflects what the bot consciously OPERATED → its base is
    # the JOURNAL signals. Each is cross-checked against MT5.
    # MT5 positions whose sig_id is NOT in the journal are reported
    # separately (they may be real bot orphans or old test noise)
    # — they do not pollute the ledger unless they have a plausible format.
    journal_sigs = set(journal_index)
    mt5_sigs = set(mt5_positions)
    unmatched_mt5 = sorted(mt5_sigs - journal_sigs)

    all_sigs = sorted(journal_sigs,
                      key=lambda s: journal_index.get(s, {}).get("signal_dt_utc")
                      or "z")
    rows = []
    for sid in all_sigs:
        jd = journal_index.get(sid)
        if since and jd and jd.get("signal_dt_utc"):
            if jd["signal_dt_utc"] < since:
                continue
        row = reconcile_signal(sid, jd, mt5_positions.get(sid))
        rows.append(row)

    if not quiet and unmatched_mt5:
        print(f"\n⚠ {len(unmatched_mt5)} sig_ids with positions in MT5 WITHOUT "
              f"a signal in the journal (not included in ledger):")
        print(f"  {unmatched_mt5[:15]}{' ...' if len(unmatched_mt5) > 15 else ''}")
        print(f"  → likely old test noise or comments in another format.")

    # 5. Write ledger (regenerates entirely — idempotent)
    LEDGER_FILE.parent.mkdir(parents=True, exist_ok=True)
    with open(LEDGER_FILE, "w", encoding="utf-8") as f:
        for row in rows:
            # set() is not JSON-serializable — already converted in reconcile_signal
            f.write(json.dumps(row, default=str) + "\n")

    if not quiet:
        _print_summary(rows)
    print(f"\n>>> Ledger written: {LEDGER_FILE} ({len(rows)} trades)")
    return rows


def _print_summary(rows):
    closed = [r for r in rows if r["status"] == "closed"]
    open_r = [r for r in rows if r["status"] == "open"]
    partial = [r for r in rows if r["status"] == "partial"]
    no_pos = [r for r in rows if r["status"] == "no_position"]

    # Separate reliable closed trades (complete MT5 P&L) from old-format ones
    closed_reliable = [r for r in closed if r["pnl_mt5_complete"]]
    closed_partial = [r for r in closed if not r["pnl_mt5_complete"]]

    print(f"\n{'─'*70}")
    print(f"SUMMARY")
    print(f"{'─'*70}")
    print(f"  Closed trades:     {len(closed)}  "
          f"({len(closed_reliable)} reconcilable, "
          f"{len(closed_partial)} old partial format)")
    print(f"  Open:              {len(open_r)}")
    print(f"  Partial:           {len(partial)}")
    print(f"  No position:       {len(no_pos)}")

    pnl_reliable = sum(r["pnl_real_mt5"] for r in closed_reliable)
    print(f"\n  REAL P&L (MT5) — reconcilable trades: ${pnl_reliable:+.2f}")
    if closed_partial:
        print(f"  ({len(closed_partial)} old-format trades not included in "
              f"total — DCAs without sig_id, incomplete MT5 P&L)")

    # Discrepancies (reliable only)
    discrep = [r for r in closed_reliable if r["reconciled_ok"] is False]
    if discrep:
        print(f"\n  ⚠ {len(discrep)} RECONCILABLE trades with journal vs MT5 DISCREPANCY:")
        for r in discrep:
            print(f"    {r['sig_id']:22s} journal=${r['pnl_journal']:+.2f}  "
                  f"MT5=${r['pnl_real_mt5']:+.2f}  diff=${r['pnl_discrepancy']:+.2f}")
        total_disc = sum(abs(r["pnl_discrepancy"]) for r in discrep)
        print(f"    Total mismatch: ${total_disc:.2f}")
    else:
        print(f"\n  ✓ No discrepancies in reconcilable trades")

    # Orphans
    orphans = [r for r in closed if not r["journal_has_signal_closed"]]
    if orphans:
        print(f"\n  ⚠ {len(orphans)} ORPHANS (closed in MT5, journal did not record it):")
        for r in orphans:
            tag = "" if r["pnl_mt5_complete"] else "  (partial P&L, old format)"
            print(f"    {r['sig_id']:22s} Real MT5 P&L = ${r['pnl_real_mt5']:+.2f}{tag}")


if __name__ == "__main__":
    main()
