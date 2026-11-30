"""
Classification of MT5 error codes and handling of the broker's stops_level.
"""

import MetaTrader5 as mt5
import config

# Codes that justify retrying immediately
TRANSIENT = {
    10004,  # TRADE_RETCODE_REQUOTE           — requote
    10008,  # TRADE_RETCODE_PLACED            — placed but not executed yet
    10021,  # TRADE_RETCODE_PRICE_OFF         — stale price
    10018,  # TRADE_RETCODE_MARKET_CLOSED     — market closed (may reopen)
    10027,  # TRADE_RETCODE_CLIENT_DISABLES_AT — algorithm temporarily disabled
}

# Price/stops-related codes — queue for retry on every tick
STOPS_RELATED = {
    10016,  # TRADE_RETCODE_INVALID_STOPS     — invalid SL/TP (too close to price)
    10017,  # TRADE_RETCODE_TRADE_DISABLED    — trading disabled
    10015,  # TRADE_RETCODE_INVALID_PRICE     — invalid price
}

# Codes indicating the position no longer exists
POSITION_GONE = {
    10013,  # TRADE_RETCODE_INVALID            — invalid operation (position closed)
    10011,  # TRADE_RETCODE_ERROR              — general error (sometimes position closed)
}

# Permanent codes — do not retry
PERMANENT = {
    10019,  # TRADE_RETCODE_NO_MONEY           — no margin
    10014,  # TRADE_RETCODE_INVALID_VOLUME     — invalid lot
    10020,  # TRADE_RETCODE_PRICE_CHANGED      — (sometimes worth retrying)
    10030,  # TRADE_RETCODE_INVALID_FILL       — invalid fill
}


def classify(retcode: int) -> str:
    if retcode == mt5.TRADE_RETCODE_DONE:
        return "OK"
    # 10025 = TRADE_RETCODE_NO_CHANGES — the position already had exactly those values.
    # Not a failure: the goal was already achieved. Treat as OK so it is not logged
    # as mt5_action_failed in pending_actions and does not contaminate execution quality.
    if retcode == 10025:
        return "OK"
    if retcode in STOPS_RELATED:
        return "STOPS"
    if retcode in TRANSIENT:
        return "TRANSIENT"
    if retcode in POSITION_GONE:
        return "POSITION_GONE"
    if retcode in PERMANENT:
        return "PERMANENT"
    return "UNKNOWN"


def get_stops_level_pts() -> float:
    """Returns the minimum distance between the current price and SL/TP, in XAUUSD dollars."""
    info = mt5.symbol_info(config.MT5_SYMBOL)
    if not info:
        return 0.0
    # stops_level is expressed in symbol points. For XAUUSD one point = 0.01
    return info.trade_stops_level * info.point


def adjust_sl_to_legal(direction: str, desired_sl: float) -> float | None:
    """
    If the desired SL is inside stops_level, adjusts it to the legal minimum.
    Returns None if a tick cannot be obtained.
    """
    tick = mt5.symbol_info_tick(config.MT5_SYMBOL)
    if not tick:
        return None
    min_dist = get_stops_level_pts()
    if direction == "BUY":
        # For BUY, SL < bid. Legal maximum = bid - min_dist
        max_legal = tick.bid - min_dist
        return min(desired_sl, max_legal)
    else:
        # For SELL, SL > ask. Legal minimum = ask + min_dist
        min_legal = tick.ask + min_dist
        return max(desired_sl, min_legal)
