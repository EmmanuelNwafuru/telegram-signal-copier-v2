"""market_context.py — market snapshot when a signal is received.

Captured in the entry handler so every ledger trade carries
the context at opening (ATR M5×14, recent 5m range, current price).
This lets later analysis separate bot EXECUTION failures from an
adverse market REGIME. Without this, "trade X lost" cannot distinguish
between "the bot executed badly" and "gold went crazy at that moment".

DEFENSIVE: if MT5 is disconnected or something fails, returns None. The
caller records a null context and the opening proceeds as usual.

Spec: docs/superpowers/specs/2026-05-19-registro-anomalias-design.md
Plan: docs/superpowers/plans/2026-05-19-registro-anomalias.md (T4)
"""
from typing import Optional

import MetaTrader5 as mt5


# MT5 timeframe constants are not clean enums — the value 5 corresponds
# to TIMEFRAME_M5. We extract it by name with a fallback to the literal number
# so it does not break if the enum changes its import path.
_TF_M5 = getattr(mt5, "TIMEFRAME_M5", 5)


def compute_market_context(symbol: str) -> Optional[dict]:
    """Snapshot {atr_m5_14, recent_5m_range, current_price_at_signal}.

    Simplified ATR as the average of (high-low) over the last 14 M5 bars
    — sufficient to classify the volatility regime without the complexity
    of True Range with the previous close. For qualitative analysis of
    "high vs low volatility" it is equivalent.

    Returns None if MT5 is disconnected, returns no bars, or any
    unexpected exception occurs.
    """
    try:
        bars = mt5.copy_rates_from_pos(symbol, _TF_M5, 0, 14)
        if not bars:
            return None
        # List or NumPy array — len() works for both.
        if len(bars) < 2:
            return None

        atr = sum((b.high - b.low) for b in bars) / len(bars)
        last = bars[-1]
        recent_range = [round(last.low, 2), round(last.high, 2)]

        # Current price: bid/ask midpoint. If the tick fails, we return None
        # ONLY for current_price (not for the whole ctx) — ATR + range are still
        # useful for analysis.
        cur = None
        try:
            tick = mt5.symbol_info_tick(symbol)
            if tick is not None:
                cur = round((tick.bid + tick.ask) / 2, 2)
        except Exception:
            pass

        return {
            "atr_m5_14": round(atr, 3),
            "recent_5m_range": recent_range,
            "current_price_at_signal": cur,
        }
    except Exception:
        return None
