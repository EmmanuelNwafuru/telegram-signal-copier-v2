"""
strategies.py — Core logic for signal filters and modifiers.

Concentrates ALL decisions derived from JSON analysis (1492 signals 2025+):

  • Skip RE-ENTER          → +$328 EV vs baseline (point 2)
  • HIGH RISK lot/2        → keeps EV positive with lower variance (point 1)
  • TIME-STOP 60min        → +$3.842 EV vs baseline, cuts losers (point 7)
  • Post-SL momentum TP4   → P(TP5)=29% but EV is better when capping at TP4 (point 4)

All are toggleable in config.py so they can be disabled individually
if needed (quick rollback without touching code).
"""

from __future__ import annotations

import re
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Optional

import config


# ─── Lightweight global memory of recent events ──────────────────────────────

@dataclass
class _SLEvent:
    timestamp: datetime
    duration_s: float       # seconds from opening to SL
    channel: str


# Deque with a maximum size so it does not grow indefinitely
_recent_sl_hits: deque[_SLEvent] = deque(maxlen=20)


def _purge_old(events: deque, window_min: int):
    """Removes events older than `window_min` minutes."""
    cutoff = datetime.utcnow() - timedelta(minutes=window_min)
    while events and events[0].timestamp < cutoff:
        events.popleft()


# ─── Signal type detection ────────────────────────────────────────────────────

# Patterns learned from analysis of Channel 2 messages (1492 signals 2025+).
# Match real phrases detected in bursts/HIGH RISK/re-enter.

_REENTER_PATTERNS = [
    r"\bre[-\s]?enter\b",
    r"\bre[-\s]?entry\b",
    r"\breentry\b",
    r"\breenter\b",
    r"\benter\s+again\b",
    r"\b(?:another|second|2nd)\s+entry\b",
]

_HIGH_RISK_PATTERNS = [
    r"\bhigh[-\s]?risk\b",
    r"\bhigh[-\s]?risky\b",
    r"\b⚠.*risk\b",
    r"\brisky\s+entry\b",
]


def is_reenter_signal(text: str) -> bool:
    """True if the message contains a re-entry marker."""
    if not text:
        return False
    t = text.lower()
    return any(re.search(p, t) for p in _REENTER_PATTERNS)


def is_high_risk_signal(text: str) -> bool:
    """True if the message marks the signal as HIGH RISK."""
    if not text:
        return False
    t = text.lower()
    return any(re.search(p, t) for p in _HIGH_RISK_PATTERNS)


# ─── Entry filters ────────────────────────────────────────────────────────────

def should_skip_signal(text: str, direction: str, channel: str,
                       now: Optional[datetime] = None) -> tuple[bool, str]:
    """Decides whether to skip the signal entirely. Returns (skip, reason)."""
    if now is None:
        now = datetime.utcnow()

    # 1. Re-enter: WR drops 13pp and SL rises 14pp (2025+ data)
    if config.STRATEGY_SKIP_REENTER and is_reenter_signal(text):
        return True, "RE-ENTER (WR 52% vs 65% baseline)"

    return False, ""


def lot_multiplier_for_signal(text: str) -> tuple[float, str]:
    """Returns the lot multiplier for this signal and the reason.

    HIGH RISK → lot/2 (config.STRATEGY_HIGH_RISK_LOT_MULT, default 0.5)
                Avg $+5.88/sig in the HIGH RISK sample vs $+11.75 with a full lot.
                We keep the conservative value due to sample size (n=16).

    Default → 1.0 (base lot unchanged).
    """
    if is_high_risk_signal(text):
        mult = config.STRATEGY_HIGH_RISK_LOT_MULT
        return mult, f"HIGH RISK (lot x{mult})"
    return 1.0, ""


# ─── Post-SL momentum (point 4) ───────────────────────────────────────────────

def is_post_sl_momentum(channel: str,
                        window_min: Optional[int] = None,
                        max_sl_duration_s: Optional[int] = None,
                        now: Optional[datetime] = None) -> bool:
    """True if the previous signal closed by SL in <N seconds <M minutes ago.

    Data: P(TP5 | SL<10min) = 29% vs base 14% (2x). But going straight to TP5 does not work
    (see POST-SL in the analysis, it loses -$400). The optimal strategy is:
      - Open the normal staggered DCA
      - Cap the maximum TP at TP4 (never use TP5 in post-SL)
      → +$1.078 vs +$422 without the filter (Avg $+18.28/sig, MaxDD only $56)

    This function only reports the state; the listener decides max_tp_index.
    """
    if window_min is None:
        window_min = config.STRATEGY_POST_SL_WINDOW_MIN
    if max_sl_duration_s is None:
        max_sl_duration_s = config.STRATEGY_POST_SL_MAX_DURATION_S
    if now is None:
        now = datetime.utcnow()

    _purge_old(_recent_sl_hits, window_min)

    for sl in reversed(_recent_sl_hits):
        if sl.channel != channel:
            continue
        if sl.duration_s <= max_sl_duration_s:
            return True
    return False


def record_sl_hit(channel: str, duration_s: float,
                  timestamp: Optional[datetime] = None):
    """Records an SL hit event. Called from the close monitor.

    In test mode → not recorded (so as not to contaminate the post-SL momentum tracker).
    """
    import journal as _j
    if _j.is_test_mode():
        return
    if timestamp is None:
        timestamp = datetime.utcnow()
    _recent_sl_hits.append(_SLEvent(
        timestamp=timestamp,
        duration_s=duration_s,
        channel=channel,
    ))
    print(f"[Strategies] SL recorded on {channel} (duration {duration_s:.0f}s)")


def max_tp_index_for_signal(channel: str) -> Optional[int]:
    """Maximum allowed TP (index). None = no limit.

    Post-SL momentum → cap at TP4 (index 3).
    Otherwise → no limit.
    """
    if not config.STRATEGY_POST_SL_TP_CAP_ENABLED:
        return None
    if is_post_sl_momentum(channel):
        cap = config.STRATEGY_POST_SL_TP_CAP_INDEX
        print(f"[Strategies] Post-SL momentum detected -> TP cap at index {cap}")
        return cap
    return None


# ─── Time-stop ─────────────────────────────────────────────────────────────────

def time_stop_for_signal(opened_at: datetime) -> Optional[datetime]:
    """Returns the timestamp at which this signal must be force-closed.

    If STRATEGY_TIME_STOP_MIN <= 0 → None (disabled).
    """
    if config.STRATEGY_TIME_STOP_MIN <= 0:
        return None
    return opened_at + timedelta(minutes=config.STRATEGY_TIME_STOP_MIN)
