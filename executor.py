"""
MT5 wrapper. All functions are synchronous.
The listener runs them in an executor thread to avoid blocking the async loop.
"""

import math
import os
import re
import uuid
from datetime import datetime, timezone

import MetaTrader5 as mt5
from typing import Optional
import config
import mt5_errors


# ─── PURE Batch D helpers (executor anomalies) ───────────────────────────

def _slippage_severity(slip_pts: float, deviation_pts: float):
    """Severity of slippage between tick price and res.price of the fill.

    > 50% of allowed deviation → warning (heavily degraded fill).
    Measures MAGNITUDE (abs), not direction — market noise is what
    matters, not whether the slip was for or against.

    deviation_pts == 0 → None (likely config bug, do not alert).
    """
    if deviation_pts <= 0:
        return None
    if abs(slip_pts) > deviation_pts / 2:
        return "warning"
    return None


def _classify_position_pnls_query(raw):
    """Classifies the result of mt5.positions_get() to distinguish
    'no positions' from 'MT5 IPC down'. Critical: silently treating None as []
    (pre-Batch-D bug) makes CLOSE_FIRST think there is nothing open when
    in reality MT5 is not responding.

    Returns: "ok" | "empty" | "mt5_down".
    """
    if raw is None:
        return "mt5_down"
    if not raw:                 # [] or () or any empty iterable
        return "empty"
    return "ok"


_RX_ORDER_SIG = re.compile(r"^(DCA_)?c(\d+)_(\d+)(?:_[A-Za-z0-9.]+)?")


def _sig_id_from_order_comment(comment: str | None) -> Optional[str]:
    """Extracts the sig_id from the MT5 comment used by the bot."""
    if not comment:
        return None
    m = _RX_ORDER_SIG.match(comment)
    if not m:
        return None
    return f"{_channel_from_prefix(int(m.group(2)))}_{m.group(3)}"


def _emit_event(sig_id: Optional[str], ev: str, **ctx):
    """Defensive wrapper: the executor must never fail because of logging."""
    if not sig_id:
        return
    try:
        import journal as _j_exe
        _j_exe.event(sig_id, ev, **ctx)
    except Exception:
        pass


def _result_ctx(res) -> dict:
    """Serializable MqlTradeResult fields for the forensic journal."""
    if res is None:
        return {"retcode": None}
    return {
        "retcode": getattr(res, "retcode", None),
        "comment": getattr(res, "comment", None),
        "order": getattr(res, "order", None),
        "deal": getattr(res, "deal", None),
        "volume": getattr(res, "volume", None),
        "price": getattr(res, "price", None),
        "bid": getattr(res, "bid", None),
        "ask": getattr(res, "ask", None),
        "request_id": getattr(res, "request_id", None),
    }


def _emit_anomaly(sig_id: str, category: str, severity: str,
                  detail: str, **ctx):
    """Defensive wrapper: never-raise. journal.anomaly may not be
    available in tests; the executor must NOT break because of that."""
    try:
        import journal as _j_exe
        _j_exe.anomaly(sig_id, category, severity, detail, **ctx)
    except Exception:
        pass


def init() -> bool:
    # Pin the terminal when several MT5 instances are open: the Python package
    # otherwise attaches to whichever terminal it finds, which could be a
    # different account's terminal on the same machine.
    term_path = getattr(config, "MT5_TERMINAL_PATH", "")
    if term_path:
        ok = mt5.initialize(path=term_path)
        print(f"[MT5] initialize(path={term_path}) -> {ok}")
    else:
        ok = mt5.initialize()
    if not ok:
        print(f"[MT5] initialize() failed: {mt5.last_error()}")
        return False
    # By default use the account already logged in in the open terminal. Calling
    # mt5.login() to switch servers hangs with this broker/build; manual login
    # in the terminal is reliable. Set MT5_SKIP_LOGIN=0 to restore the old path.
    if os.getenv("MT5_SKIP_LOGIN", "1") == "1":
        info = mt5.account_info()
        if not info or info.login != config.MT5_LOGIN:
            have = info.login if info else "none"
            print(f"[MT5] Expected login {config.MT5_LOGIN}, terminal has {have}. "
                  f"Log in to MT5 manually before starting the bot.")
            return False
        print(f"[MT5] Using already connected account: {info.login} {info.server}")
    else:
        if not mt5.login(config.MT5_LOGIN, password=config.MT5_PASSWORD, server=config.MT5_SERVER):
            print(f"[MT5] login() failed: {mt5.last_error()}")
            return False
    # Ensure the symbol is in Market Watch. Without this, symbol_info_tick()
    # returns None even if the symbol exists at the broker. Real cause of the crash
    # "Cannot get price for XAUUSD" after a terminal restart.
    if not mt5.symbol_select(config.MT5_SYMBOL, True):
        print(f"[MT5] Could not add {config.MT5_SYMBOL} to Market Watch: {mt5.last_error()}")
        return False
    info = mt5.account_info()
    print(f"[MT5] Connected: {info.name} | Balance: {info.balance} {info.currency}")
    print(f"[MT5] {config.MT5_SYMBOL} added to Market Watch")
    return True


def shutdown():
    mt5.shutdown()


# ─── Prices ───────────────────────────────────────────────────────────────────

def current_tick() -> dict:
    """Returns the current XAUUSD tick: {bid, ask, mid}.
    Useful for simulation or monitoring helpers without sending an order.
    """
    tick = mt5.symbol_info_tick(config.MT5_SYMBOL)
    if tick is None:
        mt5.symbol_select(config.MT5_SYMBOL, True)
        tick = mt5.symbol_info_tick(config.MT5_SYMBOL)
        if tick is None:
            raise RuntimeError(f"Cannot get price for {config.MT5_SYMBOL}")
    return {"bid": tick.bid, "ask": tick.ask, "mid": (tick.bid + tick.ask) / 2}


def current_tick_safe() -> Optional[dict]:
    """Like current_tick but NEVER raises an exception.

    Returns dict {bid, ask, mid, spread} or None if MT5 does not respond.
    Used in enriched logging (non-critical path) — we prefer not to break
    the bot flow due to a tick failure.

    Batch D: the except logged nothing (not even print). If MT5 was in a
    weird state we lost all info. Now prints type+msg for diagnosis, but
    no anomaly (it is a non-critical path; mt5 monitor handles MT5 down).
    """
    try:
        tick = mt5.symbol_info_tick(config.MT5_SYMBOL)
        if tick is None:
            return None
        return {
            "bid": round(tick.bid, 2),
            "ask": round(tick.ask, 2),
            "mid": round((tick.bid + tick.ask) / 2, 2),
            "spread": round(tick.ask - tick.bid, 2),
        }
    except Exception as e:
        print(f"[MT5] current_tick_safe exception: {type(e).__name__}: {e}")
        return None


# ─── Risk-based position sizing (AI / PipCommander mode) ──────────────────────

# MetaTrader cents accounts use a modified currency code: USC means USD cents,
# EUC means EUR cents, and so on. Never rely on a broker symbol tick for this
# fixed 100:1 relationship — the cross can be unavailable for a moment, and a
# silent 1:1 fallback would size every trade 100x too large.
_CENTS_TO_BASE = {
    "USC": "USD", "EUC": "EUR", "GBC": "GBP", "AUC": "AUD",
    "NZC": "NZD", "CAC": "CAD", "CHC": "CHF", "JPC": "JPY",
}


def _to_profit_currency(amount: float, from_currency: str) -> float:
    """Convert an account-currency amount into the symbol's profit currency.

    This account uses USC (US cents): 547.71 USC is $5.4771. Without this
    conversion a 1% risk would be 100x too large.
    """
    sym = mt5.symbol_info(config.MT5_SYMBOL)
    target = getattr(sym, "currency_profit", "USD") if sym else "USD"
    if not from_currency or from_currency == target:
        return amount
    if _CENTS_TO_BASE.get(from_currency) == target:
        return amount / 100.0
    tick = mt5.symbol_info_tick(f"{target}{from_currency}")
    if tick and tick.bid and tick.bid > 0:
        return amount / tick.bid
    tick = mt5.symbol_info_tick(f"{from_currency}{target}")
    if tick and tick.ask and tick.ask > 0:
        return amount * tick.ask
    # Unknown cross: stay conservative and assume 1:1.
    return amount


def risk_amount(percent: float) -> float:
    """Cash risk for `percent` of account equity, in profit currency."""
    acc = mt5.account_info()
    if not acc:
        return 0.0
    return _to_profit_currency(acc.equity * percent / 100.0, acc.currency)


def open_risk_used() -> float:
    """Risk already used by our stacked AI positions, in profit currency.

    Positions without an SL are measured with the configured fallback
    distance, which is the same distance used to size them at entry.
    """
    sym = mt5.symbol_info(config.MT5_SYMBOL)
    if not sym:
        return 0.0
    contract = sym.trade_contract_size or 1.0
    used = 0.0
    for p in (mt5.positions_get(symbol=config.MT5_SYMBOL) or []):
        if p.magic != config.MT5_MAGIC_CANAL1:
            continue
        distance = abs(p.price_open - p.sl) if p.sl else config.AI_FALLBACK_SL_DISTANCE
        if distance <= 0:
            distance = config.AI_FALLBACK_SL_DISTANCE
        used += p.volume * contract * distance
    return used


def risk_sizing_info(direction: str, adding: bool = False,
                     sl_price=None) -> dict:
    """Compute lot size from risk percentage. Never raises.

    Single trade: RISK_PERCENT. An ADD uses the same per-trade risk but is
    capped by MAX_RISK_PERCENT minus the risk already used by the stack.
    """
    info = {"ok": False, "lot": None, "reason": None}
    try:
        acc = mt5.account_info()
        sym = mt5.symbol_info(config.MT5_SYMBOL)
        tick = mt5.symbol_info_tick(config.MT5_SYMBOL)
        if not acc or not sym or not tick:
            info["reason"] = "no account/symbol/tick"
            return info

        budget = risk_amount(config.RISK_PERCENT)
        used = open_risk_used()
        cap = 0.0
        if adding:
            cap = risk_amount(config.MAX_RISK_PERCENT) - used
            budget = min(budget, cap)
        info.update({
            "equity": acc.equity, "currency": acc.currency,
            "risk_percent": config.RISK_PERCENT,
            "max_risk_percent": config.MAX_RISK_PERCENT,
            "budget": budget, "used": used, "cap": cap,
        })
        if budget <= 0:
            info["reason"] = "risk budget exhausted"
            return info

        contract = sym.trade_contract_size or 1.0
        entry = tick.ask if direction == "BUY" else tick.bid
        distance = abs(entry - sl_price) if sl_price else config.AI_FALLBACK_SL_DISTANCE
        if distance <= 0:
            distance = config.AI_FALLBACK_SL_DISTANCE
        info["distance"] = distance

        step = sym.volume_step or 0.01
        min_vol = sym.volume_min or step
        max_vol = sym.volume_max or 100.0

        lot = budget / (distance * contract)
        order_type = mt5.ORDER_TYPE_BUY if direction == "BUY" else mt5.ORDER_TYPE_SELL
        margin_one = mt5.order_calc_margin(order_type, config.MT5_SYMBOL, 1.0, entry)
        if margin_one and margin_one > 0:
            max_by_margin = (acc.margin_free * 0.9) / margin_one
            lot = min(lot, max_by_margin)
        lot = min(lot, max_vol)
        # Always round DOWN: never exceed the risk the user agreed to.
        lot = round(math.floor(lot / step + 1e-9) * step, 8)
        if lot < min_vol:
            info["reason"] = "lot below broker minimum"
            return info
        info.update({"ok": True, "lot": lot, "entry": entry})
        print(f"[Risk] equity={acc.equity} {acc.currency} "
              f"risk={config.RISK_PERCENT}% budget={budget:.4f} "
              f"used={used:.4f} dist={distance} lot={lot}")
        return info
    except Exception as e:
        info["reason"] = f"{type(e).__name__}: {e}"
        return info


def lot_for_risk(direction: str, adding: bool = False,
                 sl_price=None) -> Optional[float]:
    """Convenience wrapper: just the lot, or None when no budget exists."""
    return risk_sizing_info(direction, adding, sl_price).get("lot")


# ─── Stacking ────────────────────────────────────────────────────────────────

def split_stack(total_lot: float, step: float = 0.01, min_lot: float = 0.01,
                max_legs: int = 10, leg_max: float = 0.0) -> list[float]:
    """PURE: splits an authorized total lot into stack legs.

    Rules:
      * sum(legs) <= total_lot   (never exceeds what the risk engine allowed)
      * every leg is a multiple of `step` and >= `min_lot`
      * at most `max_legs` legs
      * no leg above `leg_max` when leg_max > 0 (the total is capped instead)
      * [] when even one minimum leg does not fit

    Example: 0.05 with step=min=0.01 -> [0.01, 0.01, 0.01, 0.01, 0.01].
    """
    if total_lot <= 0 or step <= 0:
        return []
    total_lot = math.floor(total_lot / step + 1e-9) * step
    if total_lot < min_lot - 1e-9:
        return []
    max_legs = max(1, int(max_legs or 1))

    n = min(max_legs, max(1, int(math.floor(total_lot / min_lot + 1e-9))))
    if leg_max > 0:
        n = max(n, int(math.ceil(total_lot / leg_max - 1e-9)))
        n = min(n, max_legs)
        if n * leg_max < total_lot - 1e-9:
            # Cannot respect the per-leg cap within max_legs: execute less
            # than authorized rather than exceed the cap.
            total_lot = math.floor((n * leg_max) / step + 1e-9) * step

    base = math.floor((total_lot / n) / step + 1e-9) * step
    if base < min_lot - 1e-9:
        n = max(1, int(math.floor(total_lot / min_lot + 1e-9)))
        base = math.floor((total_lot / n) / step + 1e-9) * step
    if base < min_lot - 1e-9:
        return []

    legs = [round(base, 8)] * n
    remainder = round(total_lot - base * n, 8)
    i = 0
    while remainder >= step - 1e-9 and i < n * 2:
        legs[i % n] = round(legs[i % n] + step, 8)
        remainder = round(remainder - step, 8)
        i += 1
    return legs


def stack_plan(total_lot: float) -> list[float]:
    """Splits `total_lot` using the broker's step/min lot and the config."""
    if not config.STACKING_ENABLED:
        return [total_lot] if total_lot > 0 else []
    sym = mt5.symbol_info(config.MT5_SYMBOL)
    step = getattr(sym, "volume_step", 0.01) or 0.01
    min_lot = getattr(sym, "volume_min", 0.01) or 0.01
    leg_min = config.STACK_LEG_MIN_LOT or min_lot
    leg_min = max(leg_min, min_lot)
    return split_stack(total_lot, step=step, min_lot=leg_min,
                       max_legs=config.STACK_MAX_LEGS,
                       leg_max=config.STACK_LEG_MAX_LOT)


def position_volumes(tickets: list[int]) -> dict[int, float]:
    """Current volume per open ticket (missing tickets are omitted)."""
    out: dict[int, float] = {}
    for t in tickets:
        try:
            pos = mt5.positions_get(ticket=t)
            if pos:
                out[int(t)] = float(pos[0].volume)
        except Exception:
            continue
    return out


# ─── Deterministic entry guards (AI cannot override these) ──────────────────

def entry_guard(direction: str) -> dict:
    """Hard pre-trade checks. Returns {ok, reason, ...details}.

    These checks are deliberately simple and deterministic: kill switch,
    fresh tick, spread, open positions and rolling 24h realized loss. The AI
    only decides intent; this decides whether the account is allowed to act.
    Never raises: on an MT5 error it blocks (fail closed).
    """
    info = {"ok": False, "reason": None}
    try:
        from pathlib import Path as _Path
        if _Path(config.KILL_SWITCH_FILE).exists():
            info["reason"] = f"kill switch active ({config.KILL_SWITCH_FILE})"
            return info

        tick = mt5.symbol_info_tick(config.MT5_SYMBOL)
        if tick is None or not tick.bid or not tick.ask:
            info["reason"] = "no fresh tick"
            return info
        spread = round(tick.ask - tick.bid, 3)
        info["spread"] = spread
        if config.MAX_SPREAD_USD > 0 and spread > config.MAX_SPREAD_USD:
            info["reason"] = (f"spread {spread} > max {config.MAX_SPREAD_USD}")
            return info

        positions = mt5.positions_get() or []
        ours = [p for p in positions if p.magic in config.CHANNEL_MAGICS]
        info["open_positions"] = len(ours)
        if (config.MAX_OPEN_POSITIONS > 0
                and len(ours) >= config.MAX_OPEN_POSITIONS):
            info["reason"] = (f"max open positions reached "
                              f"({len(ours)}/{config.MAX_OPEN_POSITIONS})")
            return info

        acc = mt5.account_info()
        if not acc:
            info["reason"] = "no account info"
            return info
        if config.MAX_DAILY_LOSS_PERCENT > 0:
            from datetime import timedelta
            since = datetime.now(timezone.utc) - timedelta(hours=24)
            deals = mt5.history_deals_get(since, datetime.now(timezone.utc)) or []
            realized = sum((d.profit or 0.0) + (d.swap or 0.0)
                           + (d.commission or 0.0)
                           for d in deals if d.entry == 1)
            limit = -abs(acc.balance * config.MAX_DAILY_LOSS_PERCENT / 100.0)
            info["realized_24h"] = round(realized, 2)
            info["daily_loss_limit"] = round(limit, 2)
            if realized <= limit:
                info["reason"] = (f"24h realized loss {realized:.2f} reached "
                                  f"limit {limit:.2f}")
                return info

        info["ok"] = True
        return info
    except Exception as e:
        info["reason"] = f"guard error: {type(e).__name__}: {e}"
        return info


def _intent_begin(req: dict, label: str) -> Optional[str]:
    """Durably records an order intent BEFORE sending it to MT5.

    If the process dies (crash, kill, reboot, network loss) between sending
    the order and recording its result, this entry is the only trace that an
    order may exist in MT5. The startup reconciliation
    (reconcile_unresolved_intents) matches these entries against MT5
    positions/orders/history so a trade is never placed twice after a
    restart.

    Returns the intent id, or None when the journal is unavailable (the
    order still proceeds: never block trading because logging failed).
    """
    intent_id = uuid.uuid4().hex
    sig_id = _sig_id_from_order_comment(req.get("comment"))
    try:
        import journal as _j_exe
        _j_exe.event(sig_id or "bot", "mt5_order_intent",
                     intent_id=intent_id, label=label,
                     action=req.get("action"), order_type=req.get("type"),
                     symbol=req.get("symbol"), volume=req.get("volume"),
                     price=req.get("price"), sl=req.get("sl"),
                     tp=req.get("tp"), magic=req.get("magic"),
                     comment=req.get("comment"),
                     position=req.get("position") or None,
                     order=req.get("order") or None,
                     utc=datetime.now(timezone.utc).isoformat(timespec="seconds"))
    except Exception:
        return None
    return intent_id


def _intent_finish(intent_id: Optional[str], label: str, res=None,
                   error: Optional[str] = None) -> None:
    if not intent_id:
        return
    try:
        import journal as _j_exe
        _j_exe.event("bot", "mt5_order_intent_result",
                     intent_id=intent_id, label=label, error=error,
                     **_result_ctx(res))
    except Exception:
        pass


def _send_safe(req: dict, label: str):
    """mt5.order_send with a None guard and an execution-intent ledger.

    mt5.order_send can return None in disconnection / IPC error
    scenarios with the MT5 terminal. Without this guard, callers doing
    `res.retcode` directly crash with AttributeError and the operation
    is left in an undefined state (seen in place_limit before fix C2).

    Returns the original res or None. Caller must check and return
    a TRANSIENT retcode (e.g. 10018 MARKET_CLOSED) so pending_actions
    retries, instead of crashing.

    Batch D: when order_send returns None we emit a critical anomaly
    so the failure is recorded in the ledger (previously only print).
    """
    intent_id = _intent_begin(req, label)
    try:
        res = mt5.order_send(req)
    except Exception as e:
        _intent_finish(intent_id, label, error=f"{type(e).__name__}: {e}")
        raise
    _intent_finish(intent_id, label, res=res)
    if res is None:
        last_err = mt5.last_error()
        print(f"[MT5] {label}: order_send returned None — "
              f"last_error={last_err}")
        _emit_anomaly("bot", "mt5", "critical",
                      f"mt5.order_send returned None ({label}) — IPC with "
                      f"MT5 terminal failed, operation in undefined state",
                      label=label, last_error=str(last_err),
                      action=req.get("action"), symbol=req.get("symbol"))
    return res


def _ask_bid(direction: str) -> float:
    tick = mt5.symbol_info_tick(config.MT5_SYMBOL)
    if tick is None:
        # Defensive: if MT5 lost the symbol subscription (can happen after
        # terminal reconnection or weekend rollover), retry once
        # after adding it back to Market Watch. If it fails again, it's real.
        mt5.symbol_select(config.MT5_SYMBOL, True)
        tick = mt5.symbol_info_tick(config.MT5_SYMBOL)
        if tick is None:
            raise RuntimeError(f"Cannot get price for {config.MT5_SYMBOL} (last_error={mt5.last_error()})")
    return tick.ask if direction == "BUY" else tick.bid


# ─── Open orders ──────────────────────────────────────────────────────────────

def open_market(direction: str, lot: float,
                sl: Optional[float] = None,
                tp: Optional[float] = None,
                comment: str = "",
                magic: Optional[int] = None) -> Optional[int]:
    """Opens a market position and returns the ticket.

    To also get the real fill price (including slippage), use
    open_market_with_fill() — saves a second MT5 call to entry_price().
    """
    result = open_market_with_fill(direction, lot, sl, tp, comment, magic)
    return result[0] if result else None


def open_market_with_fill(direction: str, lot: float,
                          sl: Optional[float] = None,
                          tp: Optional[float] = None,
                          comment: str = "",
                          magic: Optional[int] = None
                          ) -> Optional[tuple[int, float]]:
    """Like open_market but returns (ticket, fill_price) in a single call.

    mt5.order_send() already returns `res.price` with the real fill price
    (including any slippage). Before we discarded it and called
    entry_price(ticket) separately, spending an extra round-trip to MT5
    (~5ms). This version takes advantage of it.
    """
    order_type = mt5.ORDER_TYPE_BUY if direction == "BUY" else mt5.ORDER_TYPE_SELL
    # _ask_bid can raise RuntimeError if MT5 is disconnected. Without
    # try/except, the exception bubbles up to the Telethon handler and the signal
    # is lost without a failure journal entry. Better: log + return None, the caller
    # in listener will see the None and record market_fill_failed.
    try:
        price = _ask_bid(direction)
    except RuntimeError as e:
        print(f"[MT5] open_market: could not read tick ({e}) -> abort")
        return None

    # If SL falls within the broker's stops_level, adjust it to the legal minimum
    # so the order is not rejected with "invalid stops".
    sl = safe_sl(direction, sl)

    req = {
        "action":      mt5.TRADE_ACTION_DEAL,
        "symbol":      config.MT5_SYMBOL,
        "volume":      lot,
        "type":        order_type,
        "price":       price,
        "deviation":   30,
        "magic":       magic if magic is not None else config.MT5_MAGIC,
        "comment":     comment[:31],
        "type_time":   mt5.ORDER_TIME_GTC,
        "type_filling": mt5.ORDER_FILLING_IOC,
    }
    if sl:
        req["sl"] = sl
    if tp:
        req["tp"] = tp

    sig_id = _sig_id_from_order_comment(req.get("comment"))
    _emit_event(sig_id, "mt5_order_requested",
                order_kind="market",
                direction=direction,
                lot=lot,
                requested_price=price,
                sl=req.get("sl"),
                tp=req.get("tp"),
                magic=req.get("magic"),
                comment=req.get("comment"),
                deviation=req.get("deviation"))
    res = _send_safe(req, f"open_market {direction} lot={lot}")
    _emit_event(sig_id, "mt5_order_result",
                order_kind="market",
                direction=direction,
                requested_price=price,
                **_result_ctx(res))
    if res is None:
        return None
    if res.retcode != mt5.TRADE_RETCODE_DONE:
        # Log the FULL response for diagnosis (sometimes MT5
        # returns unusual retcodes like DONE_PARTIAL, REJECT, etc.).
        print(f"[MT5] market order failed: retcode={res.retcode} comment={res.comment!r} "
              f"deal={res.deal} order={res.order} volume={res.volume} price={res.price} "
              f"bid={res.bid} ask={res.ask}")
        # Batch D: DONE_PARTIAL = 10009 does NOT exist in MT5 (DONE is 10009).
        # But retcodes 10008 (PLACED) and 10010 (real DONE_PARTIAL) can
        # mean partial volume opened and we lose the
        # reference → orphan position without our tracking.
        # Check if there is a real associated deal.
        try:
            if res.order:
                deals = mt5.history_deals_get(position=res.order)
                if deals and len(deals) > 0:
                    _emit_anomaly("bot", "fill", "critical",
                                  f"market order non-DONE retcode={res.retcode} "
                                  f"BUT history_deals has {len(deals)} deals — "
                                  f"possible position open without our tracking "
                                  f"(potential orphan ticket={res.order})",
                                  retcode=res.retcode,
                                  comment=getattr(res, "comment", None),
                                  order=res.order, volume=res.volume,
                                  n_deals=len(deals))
        except Exception:
            pass
        return None
    # res.price is the REAL fill (may differ from price if there was slippage)
    fill_price = res.price if res.price else price
    print(f"[MT5] Market {direction} {lot} @ {fill_price:.2f} | "
          f"ticket={res.order} deal={res.deal} volume={res.volume} | "
          f"magic={req['magic']} comment={res.comment!r}")

    # Batch D: slippage warning if the fill is far from the price read
    # when we built the order. Useful to detect volatile markets where
    # the bot operates at degraded prices.
    if fill_price and price:
        slip = fill_price - price
        sev = _slippage_severity(slip, req.get("deviation", 30))
        if sev:
            _emit_anomaly("bot", "fill", sev,
                          f"high slippage on market {direction}: "
                          f"tick={price:.2f} fill={fill_price:.2f} "
                          f"slip={slip:+.2f} (deviation={req.get('deviation')})",
                          tick_price=round(price, 2),
                          fill_price=round(fill_price, 2),
                          slip_pts=round(slip, 2),
                          deviation=req.get("deviation"),
                          ticket=res.order, direction=direction)

    # Best-effort verification: the position must exist after fill.
    # If MT5 confirmed DONE but positions_get cannot find it, something very
    # odd happened (broker bug, IOC without fill, position closed in the same tick by
    # some broker rule, etc). Log it so we do not lose it silently.
    # (Ticket same name as order id in MT5: res.order.)
    try:
        pos = mt5.positions_get(ticket=res.order)
        if not pos:
            # Maybe it exists as a deal in history without an open position:
            deals = mt5.history_deals_get(position=res.order)
            n_deals = len(deals) if deals else 0
            print(f"[MT5] ⚠ Order DONE but positions_get(ticket={res.order}) empty. "
                  f"history_deals: {n_deals}. Possible instant close or "
                  f"deal without position (rejected/canceled after ack).")
            # Batch D: phantom fill. Order ack DONE but the position does not
            # exist → bot may be losing money without a trace.
            _emit_anomaly("bot", "fill", "critical",
                          f"order DONE but positions_get empty (phantom fill) — "
                          f"ticket={res.order}, deals={n_deals}, "
                          f"possible instant close or post-ack reject",
                          ticket=res.order, n_deals=n_deals,
                          direction=direction, lot=lot,
                          fill_price=round(fill_price, 2))
    except Exception as e:
        print(f"[MT5] post-fill verification failed: {e}")
        _emit_anomaly("bot", "mt5", "warning",
                      f"post-fill verification crashed: {type(e).__name__}: "
                      f"{str(e)[:200]}",
                      ticket=res.order, exc_type=type(e).__name__)

    return (res.order, float(fill_price))


def place_limit(direction: str, price: float, lot: float,
                sl: Optional[float] = None,
                tp: Optional[float] = None,
                comment: str = "",
                magic: Optional[int] = None) -> Optional[int]:
    order_type = mt5.ORDER_TYPE_BUY_LIMIT if direction == "BUY" else mt5.ORDER_TYPE_SELL_LIMIT

    req = {
        "action":      mt5.TRADE_ACTION_PENDING,
        "symbol":      config.MT5_SYMBOL,
        "volume":      lot,
        "type":        order_type,
        "price":       price,
        "deviation":   30,
        "magic":       magic if magic is not None else config.MT5_MAGIC,
        "comment":     comment[:31],
        "type_time":   mt5.ORDER_TIME_GTC,
        "type_filling": mt5.ORDER_FILLING_IOC,
    }
    if sl:
        req["sl"] = sl
    if tp:
        req["tp"] = tp

    sig_id = _sig_id_from_order_comment(req.get("comment"))
    _emit_event(sig_id, "mt5_order_requested",
                order_kind="pending_limit",
                direction=direction,
                lot=lot,
                requested_price=price,
                sl=req.get("sl"),
                tp=req.get("tp"),
                magic=req.get("magic"),
                comment=req.get("comment"),
                deviation=req.get("deviation"))
    res = _send_safe(req, f"place_limit {direction} @ {price}")
    _emit_event(sig_id, "mt5_order_result",
                order_kind="pending_limit",
                direction=direction,
                requested_price=price,
                **_result_ctx(res))
    if res is None:
        return None
    if res.retcode != mt5.TRADE_RETCODE_DONE:
        print(f"[MT5] limit order failed @ {price}: retcode={res.retcode} "
              f"comment={res.comment!r}")
        return None
    print(f"[MT5] Limit {direction} {lot} @ {price:.2f} | ticket={res.order}")
    return res.order


# ─── Modify ───────────────────────────────────────────────────────────────────

def _assert_magic(ticket: int, actual_magic: int, expected_magic: Optional[int]) -> bool:
    """Safety: verifies the operation belongs to the expected magic.
    Prevents accidentally touching operations from the other channel or manual ones.

    Batch D: magic mismatch is a safety NEAR-MISS — it means we were
    about to touch a foreign position (other channel or manual).
    Emits a critical anomaly so it is clear in the ledger.
    """
    if expected_magic is None:
        return True
    if actual_magic != expected_magic:
        print(f"[MT5][SAFETY] ticket={ticket} magic mismatch: "
              f"expected={expected_magic} actual={actual_magic}. ABORT.")
        _emit_anomaly("bot", "mt5", "critical",
                      f"safety abort: magic mismatch on ticket={ticket} "
                      f"(expected={expected_magic}, actual={actual_magic}) — "
                      f"bot was about to touch a foreign position",
                      ticket=ticket, expected_magic=expected_magic,
                      actual_magic=actual_magic)
        return False
    return True


def modify_sltp_rc(ticket: int, new_sl: Optional[float] = None,
                    new_tp: Optional[float] = None,
                    expected_magic: Optional[int] = None) -> int:
    """Modifies SL and/or TP. If one is None, keeps the current value.
    If expected_magic is not None, verifies the position has that magic.
    Returns the MT5 retcode so it can be classified."""
    pos = mt5.positions_get(ticket=ticket)
    if pos:
        p = pos[0]
        if not _assert_magic(ticket, p.magic, expected_magic):
            return mt5.TRADE_RETCODE_INVALID
        sl_final = new_sl if new_sl is not None else p.sl
        tp_final = new_tp if new_tp is not None else p.tp
        req = {
            "action":   mt5.TRADE_ACTION_SLTP,
            "position": ticket,
            "sl":       sl_final,
            "tp":       tp_final,
        }
        res = _send_safe(req, f"modify_sltp position={ticket}")
        if res is None:
            return mt5.TRADE_RETCODE_MARKET_CLOSED  # TRANSIENT -> RETRY
        tag = f"SL={sl_final} TP={tp_final}"
        if res.retcode == mt5.TRADE_RETCODE_DONE:
            print(f"[MT5] SLTP modified ticket={ticket} → {tag}")
        else:
            print(f"[MT5] modify_sltp ticket={ticket} → {tag}: {res.retcode} — {res.comment}")
        return res.retcode

    orders = mt5.orders_get(ticket=ticket)
    if orders:
        o = orders[0]
        if not _assert_magic(ticket, o.magic, expected_magic):
            return mt5.TRADE_RETCODE_INVALID
        sl_final = new_sl if new_sl is not None else o.sl
        tp_final = new_tp if new_tp is not None else o.tp
        req = {
            "action": mt5.TRADE_ACTION_MODIFY,
            "order":  ticket,
            "price":  o.price_open,
            "sl":     sl_final,
            "tp":     tp_final,
        }
        res = _send_safe(req, f"modify_sltp pending order={ticket}")
        if res is None:
            return mt5.TRADE_RETCODE_MARKET_CLOSED  # TRANSIENT -> RETRY
        tag = f"SL={sl_final} TP={tp_final}"
        if res.retcode == mt5.TRADE_RETCODE_DONE:
            print(f"[MT5] SLTP limit modified ticket={ticket} → {tag}")
        else:
            print(f"[MT5] modify_sltp pending ticket={ticket}: {res.retcode} — {res.comment}")
        return res.retcode

    print(f"[MT5] modify_sltp: ticket {ticket} not found")
    return mt5.TRADE_RETCODE_INVALID


def modify_sl_rc(ticket: int, new_sl: float, expected_magic: Optional[int] = None) -> int:
    """Wrapper: SL only, keeps TP."""
    return modify_sltp_rc(ticket, new_sl=new_sl, new_tp=None, expected_magic=expected_magic)


def modify_tp_rc(ticket: int, new_tp: float, expected_magic: Optional[int] = None) -> int:
    """Wrapper: TP only, keeps SL."""
    return modify_sltp_rc(ticket, new_sl=None, new_tp=new_tp, expected_magic=expected_magic)


def modify_sl(ticket: int, new_sl: float, expected_magic: Optional[int] = None) -> bool:
    return modify_sl_rc(ticket, new_sl, expected_magic) == mt5.TRADE_RETCODE_DONE


def modify_tp(ticket: int, new_tp: float, expected_magic: Optional[int] = None) -> bool:
    return modify_tp_rc(ticket, new_tp, expected_magic) == mt5.TRADE_RETCODE_DONE


# ─── Close / cancel ───────────────────────────────────────────────────────────

def close_position_rc(ticket: int, expected_magic: Optional[int] = None) -> int:
    pos = mt5.positions_get(ticket=ticket)
    if not pos:
        print(f"[MT5] close_position: ticket {ticket} not found")
        return mt5.TRADE_RETCODE_INVALID

    p = pos[0]
    if not _assert_magic(ticket, p.magic, expected_magic):
        return mt5.TRADE_RETCODE_INVALID
    close_dir = "SELL" if p.type == mt5.POSITION_TYPE_BUY else "BUY"
    order_type = mt5.ORDER_TYPE_SELL if p.type == mt5.POSITION_TYPE_BUY else mt5.ORDER_TYPE_BUY
    # _ask_bid can raise RuntimeError if MT5 lost the tick (disconnection
    # or weekend). Without this try/except, the exception bubbles up to
    # pending_actions._try_once, is not a retcode -> action gets stuck.
    # We return a TRANSIENT retcode so the queue retries when
    # MT5 responds again.
    try:
        price = _ask_bid(close_dir)
    except RuntimeError as e:
        print(f"[MT5] close_position ticket={ticket}: could not read tick "
              f"({e}) -> returning TRANSIENT for retry")
        return mt5.TRADE_RETCODE_MARKET_CLOSED

    # Preserve the position's original magic so the close deal
    # is attributed to the same channel that opened it.
    req = {
        "action":      mt5.TRADE_ACTION_DEAL,
        "symbol":      config.MT5_SYMBOL,
        "volume":      p.volume,
        "type":        order_type,
        "position":    ticket,
        "price":       price,
        "deviation":   30,
        "magic":       p.magic,
        "comment":     "bot_close",
        "type_time":   mt5.ORDER_TIME_GTC,
        "type_filling": mt5.ORDER_FILLING_IOC,
    }
    res = _send_safe(req, f"close_position ticket={ticket}")
    if res is None:
        return mt5.TRADE_RETCODE_MARKET_CLOSED  # TRANSIENT -> RETRY
    if res.retcode == mt5.TRADE_RETCODE_DONE:
        print(f"[MT5] Position closed ticket={ticket}")
    else:
        print(f"[MT5] close_position failed ticket={ticket}: {res.retcode} — {res.comment}")
    return res.retcode


def close_position(ticket: int, expected_magic: Optional[int] = None) -> bool:
    return close_position_rc(ticket, expected_magic) == mt5.TRADE_RETCODE_DONE


def close_position_partial_rc(ticket: int, fraction: float,
                              expected_magic: Optional[int] = None) -> int:
    """Close `fraction` of one position, leaving the rest of the stack open.

    PipCommander's "start closing trades" trims a stacked position; only
    "close all" flattens everything. Volume is rounded DOWN to the broker's
    step so we never close more than the trader asked for.
    """
    pos = mt5.positions_get(ticket=ticket)
    if not pos:
        return mt5.TRADE_RETCODE_INVALID
    p = pos[0]
    if not _assert_magic(ticket, p.magic, expected_magic):
        return mt5.TRADE_RETCODE_INVALID

    fraction = max(0.0, min(1.0, float(fraction)))
    if fraction <= 0:
        return mt5.TRADE_RETCODE_INVALID

    sym = mt5.symbol_info(p.symbol)
    step = (sym.volume_step if sym else 0.01) or 0.01
    min_vol = (sym.volume_min if sym else step) or step
    volume = round(math.floor(p.volume * fraction / step + 1e-9) * step, 8)
    if volume < min_vol:
        volume = p.volume if p.volume <= min_vol else min_vol
    volume = min(volume, p.volume)

    order_type = mt5.ORDER_TYPE_SELL if p.type == mt5.POSITION_TYPE_BUY else mt5.ORDER_TYPE_BUY
    close_dir = "SELL" if p.type == mt5.POSITION_TYPE_BUY else "BUY"
    try:
        price = _ask_bid(close_dir)
    except RuntimeError:
        return mt5.TRADE_RETCODE_MARKET_CLOSED  # transient -> caller notifies

    req = {
        "action":       mt5.TRADE_ACTION_DEAL,
        "symbol":       p.symbol,
        "volume":       volume,
        "type":         order_type,
        "position":     ticket,
        "price":        price,
        "deviation":    30,
        "magic":        p.magic,
        "comment":      "ai_partial",
        "type_time":    mt5.ORDER_TIME_GTC,
        "type_filling": mt5.ORDER_FILLING_IOC,
    }
    res = _send_safe(req, f"close_position_partial ticket={ticket}")
    if res is None:
        return mt5.TRADE_RETCODE_MARKET_CLOSED
    if res.retcode == mt5.TRADE_RETCODE_DONE:
        print(f"[MT5] Partial close ticket={ticket} vol={volume} "
              f"({fraction:.0%}) — remaining {round(p.volume - volume, 8)}")
    else:
        print(f"[MT5] close_partial failed ticket={ticket}: {res.retcode} — {res.comment}")
    return res.retcode


def cancel_pending_rc(ticket: int, expected_magic: Optional[int] = None) -> int:
    if expected_magic is not None:
        orders = mt5.orders_get(ticket=ticket)
        if not orders:
            print(f"[MT5] cancel_pending: ticket {ticket} not found")
            return mt5.TRADE_RETCODE_INVALID
        if not _assert_magic(ticket, orders[0].magic, expected_magic):
            return mt5.TRADE_RETCODE_INVALID

    res = _send_safe(
        {"action": mt5.TRADE_ACTION_REMOVE, "order": ticket},
        f"cancel_pending ticket={ticket}",
    )
    if res is None:
        return mt5.TRADE_RETCODE_MARKET_CLOSED  # TRANSIENT -> RETRY
    if res.retcode == mt5.TRADE_RETCODE_DONE:
        print(f"[MT5] Pending order canceled ticket={ticket}")
    else:
        print(f"[MT5] cancel_pending failed ticket={ticket}: {res.retcode} — {res.comment}")
    return res.retcode


def cancel_pending(ticket: int, expected_magic: Optional[int] = None) -> bool:
    return cancel_pending_rc(ticket, expected_magic) == mt5.TRADE_RETCODE_DONE


# ─── Open with illegal SL adjustment ──────────────────────────────────────────

def safe_sl(direction: str, desired_sl: Optional[float]) -> Optional[float]:
    """Adjusts SL to the broker's legal minimum. None if there is no tick.

    Batch D: if desired_sl WAS set but adjust_sl_to_legal returns
    None (broker does not return tick), WE RETURN None and the caller drops
    the SL from the request → the position opens WITHOUT STOP LOSS. Emits a
    critical anomaly in that case so the unprotected open is
    recorded.
    """
    if desired_sl is None:
        return None
    adjusted = mt5_errors.adjust_sl_to_legal(direction, desired_sl)
    if adjusted is None:
        _emit_anomaly("bot", "naked", "critical",
                      f"safe_sl(adjusted=None) — broker did not return tick "
                      f"to adjust SL={desired_sl}. The position will "
                      f"open WITHOUT STOP LOSS",
                      desired_sl=desired_sl, direction=direction)
        return None
    if abs(adjusted - desired_sl) > 0.001:
        print(f"[MT5] SL {desired_sl} adjusted to {adjusted:.2f} (broker stops_level)")
    return adjusted


def entry_price(ticket: int) -> Optional[float]:
    pos = mt5.positions_get(ticket=ticket)
    return pos[0].price_open if pos else None


def position_pnls(tickets: list[int]) -> list[tuple[int, float]]:
    """Returns [(ticket, floating_pnl), ...] for tickets that are STILL open.

    Makes 1 single MT5 call (positions_get without filter) and filters in Python,
    avoiding N round-trips when there are several tickets to query. Used by
    contextual CLOSE_FIRST (sort by P&L to close the worst half).

    Batch D: distinguish None (MT5 IPC FAILURE) from [] (no positions). Before
    both returned [], and CLOSE_FIRST assumed "nothing open" when in
    reality MT5 was not responding → management decisions on empty data.
    """
    if not tickets:
        return []
    all_open = mt5.positions_get()  # 1 IPC to terminal, returns ALL positions
    classification = _classify_position_pnls_query(all_open)
    if classification == "mt5_down":
        _emit_anomaly("bot", "mt5", "warning",
                      "mt5.positions_get() returned None — IPC with terminal "
                      "failed. CLOSE_FIRST/PnL decisions will walk over empty "
                      "data until it comes back.",
                      tickets_querid=tickets[:10],
                      n_tickets=len(tickets))
        return []
    if classification == "empty":
        return []
    wanted = set(tickets)
    return [(p.ticket, p.profit) for p in all_open if p.ticket in wanted]


# ─── Orphan position resync (on startup) ──────────────────────────────────────

import re as _re_resync

# Regex to parse bot position comments:
#   "c1_19236"               → market channel 1, signal 19236
#   "c2_12015"               → market channel 2, signal 12015
#   "c2_12015_rescue"        → rescue market channel 2 signal 12015
#   "c2_12015_B"             → Market B of double market (commit 2026-05-14)
#   "c2_12015_B1".."_B4"     → extra legs of scale_out mode (2026-05-17)
#   "DCA_c1_19236_4593.5"    → new DCA (with signal_id) — current format
#   "DCA_4593.5"             → old DCA (without signal_id) — backward compat
# _RX_MARKET accepts suffix _rescue or _B/_BN. Without _B resync ignored
# Market B of double market (canal2_12497 lost +$6.05); _BN covers
# scale_out mode legs (one market position per TP).
# _S2, _S3... are the extra legs of a stacked entry (split by the risk engine).
_RX_MARKET = _re_resync.compile(r"^c(\d+)_(\d+)(?:_rescue|_B\d*|_S\d+)?$")
_RX_DCA_NEW = _re_resync.compile(r"^DCA_c(\d+)_(\d+)_")
_RX_DCA_OLD = _re_resync.compile(r"^DCA_[\d.]+$")


def _channel_from_prefix(prefix_num: int) -> str:
    """Maps the numeric comment prefix (c1, c2, c3...) to a channel name.

    The registry assigns prefixes in order, so c1=canal1, c2=canal2, c3=the
    first extra channel, etc. Falls back to the historical canal1/canal2 names
    when the registry has no such entry (old positions from a removed channel).
    """
    spec = config.channel_for_prefix(f"c{prefix_num}")
    if spec:
        return spec.name
    return f"canal{prefix_num}" if prefix_num in (1, 2) else f"channel{prefix_num}"


def _parse_signal_id_from_comment(comment: str) -> Optional[tuple[str, int]]:
    """Parses a position comment and returns (channel, message_id)
    if it recognizes the format. None if it is not a bot position or if it is
    an old DCA without signal_id (those are grouped by temporal proximity).
    """
    if not comment:
        return None
    m = _RX_MARKET.match(comment)
    if m:
        return (_channel_from_prefix(int(m.group(1))), int(m.group(2)))
    m = _RX_DCA_NEW.match(comment)
    if m:
        return (_channel_from_prefix(int(m.group(1))), int(m.group(2)))
    return None


def list_open_positions_grouped() -> dict[str, dict]:
    """Returns dict {signal_id: {market_ticket, market_price, market_sl,
    market_tp, dca_tickets, direction, magic, channel, message_id}}.

    For resync on startup: finds ALL open positions with
    our magic numbers, groups by signal_id (parsing comments),
    and identifies which is the market vs DCAs.

    Old DCAs (comment "DCA_X" without signal_id) are associated with the market
    closest in open time (same magic, opened before the DCA).

    Only returns groups that have at least 1 market position. Orphan DCAs
    without an identifiable market are ignored (we cannot know which
    signal they belong to).
    """
    positions = mt5.positions_get()
    if not positions:
        return {}

    our_magics = config.CHANNEL_MAGICS
    our_positions = [p for p in positions if p.magic in our_magics]
    if not our_positions:
        return {}

    # Step 1: identify markets (with signal_id in comment)
    groups: dict[str, dict] = {}
    dcas_old_format = []  # DCAs without signal_id, associate later

    for p in our_positions:
        parsed = _parse_signal_id_from_comment(p.comment)
        if parsed is None and _RX_DCA_OLD.match(p.comment or ""):
            # Old format DCA — associate later by time
            dcas_old_format.append(p)
            continue
        if parsed is None:
            continue
        channel, message_id = parsed
        sig_id = f"{channel}_{message_id}"

        comment = p.comment or ""
        # _B (double market) or _B1.._B4 (scale_out legs) → extra position
        is_market_b = bool(_re_resync.search(r"_B\d*$", comment))
        # _S2, _S3... → extra legs of a stacked entry
        is_stack = bool(_re_resync.search(r"_S\d+$", comment))
        is_rescue = "_rescue" in comment
        is_market = (bool(_RX_MARKET.match(comment))
                     and not is_rescue and not is_market_b and not is_stack)
        is_dca = bool(_RX_DCA_NEW.match(comment))

        if sig_id not in groups:
            groups[sig_id] = {
                "channel": channel,
                "message_id": message_id,
                "magic": p.magic,
                "direction": "BUY" if p.type == mt5.ORDER_TYPE_BUY else "SELL",
                "market_ticket": None,
                "market_price": None,
                "market_sl": None,
                "market_tp": None,
                "market_open_time": None,  # epoch UTC (MT5 position.time)
                "extra_market_tickets": [],   # Market B of double market
                "stack_tickets": [],          # extra legs of a stacked entry
                "dca_tickets": [],
            }

        if is_market:
            if groups[sig_id]["market_ticket"] is None:
                groups[sig_id]["market_ticket"] = p.ticket
                groups[sig_id]["market_price"] = p.price_open
                groups[sig_id]["market_sl"] = p.sl if p.sl > 0 else None
                groups[sig_id]["market_tp"] = p.tp if p.tp > 0 else None
                # p.time is the UTC epoch of the position open time in MT5.
                # We need it to reconstruct signal.timestamp after a restart
                # so the time-stop fires after the correct elapsed time.
                groups[sig_id]["market_open_time"] = int(p.time) if p.time else None
            else:
                # A second "market" position for the same signal: keep it
                # managed instead of silently overwriting the first one.
                groups[sig_id].setdefault("duplicate_market_tickets", []).append(
                    p.ticket)
                groups[sig_id]["extra_market_tickets"].append(p.ticket)
        elif is_market_b:
            # Market B of double market — previously ignored (did not match
            # any regex). canal2_12497 lost +$6.05 because of this.
            groups[sig_id]["extra_market_tickets"].append(p.ticket)
        elif is_stack:
            groups[sig_id]["stack_tickets"].append(p.ticket)
        elif is_rescue or is_dca:
            groups[sig_id]["dca_tickets"].append(p.ticket)

    # Step 2: associate old DCAs with the closest market of the same magic
    # opened before the DCA. Simple but sufficient heuristic.
    for dca in dcas_old_format:
        candidate_groups = [
            (sid, g) for sid, g in groups.items()
            if g["magic"] == dca.magic and g["market_ticket"]
            and g["market_ticket"] < dca.ticket  # market opened before (ascending ticket)
        ]
        if not candidate_groups:
            continue
        # Closest = highest market_ticket among those before the DCA
        best_sid, best_g = max(candidate_groups, key=lambda x: x[1]["market_ticket"])
        best_g["dca_tickets"].append(dca.ticket)

    # Step 3: filter groups without a market (we cannot reconstruct a signal without it)
    return {sid: g for sid, g in groups.items() if g["market_ticket"]}


def list_pending_orders_grouped() -> dict[str, list[dict]]:
    """Pending (limit/stop) orders of this bot, grouped by signal id.

    Used at startup so a restart does not forget limit entries that are still
    waiting in MT5. Without this the bot could re-place the same limits or
    ignore their fills entirely.
    """
    try:
        orders = mt5.orders_get()
    except Exception:
        return {}
    if not orders:
        return {}
    grouped: dict[str, list[dict]] = {}
    for o in orders:
        if o.magic not in config.CHANNEL_MAGICS:
            continue
        parsed = _parse_signal_id_from_comment(o.comment or "")
        if parsed is None:
            continue
        channel, message_id = parsed
        grouped.setdefault(f"{channel}_{message_id}", []).append({
            "ticket": o.ticket,
            "type": o.type,
            "volume": o.volume_current,
            "price_open": o.price_open,
            "sl": o.sl if o.sl > 0 else None,
            "tp": o.tp if o.tp > 0 else None,
            "magic": o.magic,
            "comment": o.comment,
        })
    return grouped


# ─── Execution-intent reconciliation (startup) ──────────────────────────────
#
# Problem: if the process dies after mt5.order_send() but before the result is
# recorded, the next run has no idea whether a trade was placed. Resync covers
# open positions, but not every case (instant close, pending order, rejected
# request, IPC failure). _send_safe writes an mt5_order_intent BEFORE sending
# and mt5_order_intent_result after; any intent without a result is matched
# against MT5 on startup.

def classify_intent_trace(intent: dict, positions=(), orders=(),
                          history_orders=(), deals=()) -> str:
    """PURE: classify what happened to an unresolved order intent.

    Returns one of:
      filled_open    - position is open now
      pending_open   - pending order is still waiting
      filled_closed  - order filled and the position already closed
      rejected_no_trace - order was canceled/rejected/expired, nothing open
      unknown        - no trace found; do NOT retry blindly
    """
    comment = (intent.get("comment") or "").strip()
    magic = intent.get("magic")
    position = intent.get("position") or None
    order = intent.get("order") or None
    if not comment and not position and not order:
        return "unknown"

    def _match(obj) -> bool:
        c = getattr(obj, "comment", None) or ""
        m = getattr(obj, "magic", None)
        if magic is not None and m is not None and int(m) != int(magic):
            return False
        if comment:
            return c == comment or (c and comment.startswith(c)) or c.startswith(comment)
        return True

    for p in positions:
        if position and getattr(p, "ticket", None) == position:
            return "filled_open"
        if _match(p):
            return "filled_open"
    for o in orders:
        if order and getattr(o, "ticket", None) == order:
            return "pending_open"
        if _match(o):
            return "pending_open"

    closed_order_seen = False
    for ho in history_orders:
        if not ((order and getattr(ho, "ticket", None) == order) or _match(ho)):
            continue
        st = getattr(ho, "state", None)
        if st in (mt5.ORDER_STATE_CANCELED, mt5.ORDER_STATE_REJECTED,
                  mt5.ORDER_STATE_EXPIRED):
            return "rejected_no_trace"
        closed_order_seen = True

    for d in deals:
        if position and getattr(d, "position_id", None) == position:
            return "filled_closed"
        if _match(d):
            return "filled_closed"

    return "filled_closed" if closed_order_seen else "unknown"


def _read_unresolved_intents(events_file, cutoff) -> dict[str, dict]:
    """Reads mt5_order_intent events with no matching result after `cutoff`."""
    import json

    intents: dict[str, dict] = {}
    results: set[str] = set()
    try:
        text = events_file.read_text(encoding="utf-8", errors="replace")
    except Exception:
        return {}
    for line in text.splitlines():
        if not line.strip():
            continue
        try:
            e = json.loads(line)
        except Exception:
            continue
        ev = e.get("ev")
        if ev == "mt5_order_intent":
            iid = e.get("intent_id")
            if not iid:
                continue
            try:
                ts = datetime.fromisoformat(e.get("utc") or e.get("ts") or "")
            except Exception:
                continue
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=timezone.utc)
            if ts >= cutoff:
                intents[iid] = e
        elif ev == "mt5_order_intent_result":
            iid = e.get("intent_id")
            if iid:
                results.add(iid)
    return {iid: e for iid, e in intents.items() if iid not in results}


def reconcile_unresolved_intents(lookback_hours: int = 72,
                                 events_file=None) -> dict:
    """Startup check: was an order sent without us recording the result?

    Read-only with respect to MT5. Journals every finding and raises a
    critical anomaly for intents with no trace at all, so they are never
    silently retried.
    """
    from datetime import timedelta
    from pathlib import Path

    if events_file is None:
        events_file = Path(__file__).parent / "data" / "trade_events.jsonl"
    cutoff = datetime.now(timezone.utc) - timedelta(hours=lookback_hours)
    unresolved = _read_unresolved_intents(events_file, cutoff)
    if not unresolved:
        _emit_event("bot", "startup_recovery_summary", unresolved_intents=0,
                    statuses={}, ok=True)
        print("[Recovery] no unresolved order intents. OK.")
        return {"ok": True, "unresolved": 0, "statuses": {}}

    try:
        positions = mt5.positions_get() or ()
        orders = mt5.orders_get() or ()
        to_dt = datetime.now(timezone.utc) + timedelta(minutes=5)
        history_orders = mt5.history_orders_get(cutoff, to_dt) or ()
        deals = mt5.history_deals_get(cutoff, to_dt) or ()
    except Exception as e:
        print(f"[Recovery] MT5 query failed, cannot reconcile intents: {e}")
        _emit_anomaly("bot", "recovery", "critical",
                      f"cannot reconcile unresolved order intents: {e}",
                      n_unresolved=len(unresolved))
        return {"ok": False, "reason": str(e), "unresolved": len(unresolved)}

    statuses: dict[str, int] = {}
    for intent_id, intent in unresolved.items():
        status = classify_intent_trace(intent, positions, orders,
                                       history_orders, deals)
        statuses[status] = statuses.get(status, 0) + 1
        _emit_event("bot", "startup_intent_reconciled",
                    intent_id=intent_id, status=status,
                    label=intent.get("label"),
                    action=intent.get("action"),
                    comment=intent.get("comment"),
                    volume=intent.get("volume"),
                    position=intent.get("position"))
        if status == "unknown":
            _emit_anomaly(
                "bot", "recovery", "critical",
                f"unresolved order intent {intent_id} has no trace in MT5 "
                f"(comment={intent.get('comment')!r}). Do NOT retry manually "
                f"before checking the terminal's history.",
                intent_id=intent_id, comment=intent.get("comment"),
                volume=intent.get("volume"), action=intent.get("action"))

    _emit_event("bot", "startup_recovery_summary",
                unresolved_intents=len(unresolved), statuses=statuses,
                ok="unknown" not in statuses)
    print(f"[Recovery] reconciled {len(unresolved)} unresolved order intent(s): "
          f"{statuses}")
    return {"ok": "unknown" not in statuses, "unresolved": len(unresolved),
            "statuses": statuses}
