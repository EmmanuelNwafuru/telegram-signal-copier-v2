"""
check_mt5_ticket.py — Checks what MT5 actually reports about a ticket.

Usage:
    python tools/check_mt5_ticket.py 1266500881

When the bot logs `market_filled ticket=X` but the position does not show up
in the MT5 GUI, this script helps determine where the truth lies:

  1. Connects to MT5 with the SAME account as the bot (.env MT5_LOGIN).
  2. Prints account info so you can verify it is the right one.
  3. Searches for the ticket in open positions, pending orders,
     and in ALL recent history (24h, deals + orders).
  4. If found, shows all details. If not, confirms that it is absent.

Typical result:
  - "Found in positions_get" → the position exists; check the GUI.
  - "Found in history_deals" → it opened and closed (check the deal_out).
  - "NOT found in MT5" → critical bug: the bot logged a phantom ticket.
"""

import os
import sys
from pathlib import Path

# Allow importing config from the project root
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import MetaTrader5 as mt5
from datetime import datetime, timedelta

import config


def main(ticket: int) -> int:
    print(f"\n=== check_mt5_ticket: searching for #{ticket} ===\n")

    # MT5 connection identical to the bot's
    if not mt5.initialize(
        login=config.MT5_LOGIN,
        password=config.MT5_PASSWORD,
        server=config.MT5_SERVER,
    ):
        print(f"[!] mt5.initialize failed: {mt5.last_error()}")
        return 1

    try:
        # Account info to verify it is the one we expect
        info = mt5.account_info()
        term = mt5.terminal_info()
        if info:
            print(f"MT5 account: login={info.login} server={info.server!r} "
                  f"name={info.name!r} balance={info.balance} equity={info.equity}")
        if term:
            print(f"Terminal:   path={term.path!r} connected={term.connected} "
                  f"trade_allowed={term.trade_allowed}")
        print(f"Configured symbol: {config.MT5_SYMBOL}")
        print()

        found_anywhere = False

        # 1) Open positions
        pos = mt5.positions_get(ticket=ticket)
        if pos:
            found_anywhere = True
            for p in pos:
                print(f"[OPEN] ticket={p.ticket} {p.symbol} "
                      f"{'BUY' if p.type==0 else 'SELL'} {p.volume} "
                      f"@{p.price_open} sl={p.sl} tp={p.tp} profit={p.profit} "
                      f"magic={p.magic} comment={p.comment!r} "
                      f"opened={datetime.utcfromtimestamp(p.time).isoformat()}")
        else:
            print(f"[OPEN] Not found as an open position.")

        # 2) Pending orders
        ord_pend = mt5.orders_get(ticket=ticket)
        if ord_pend:
            found_anywhere = True
            for o in ord_pend:
                print(f"[PENDING] ticket={o.ticket} {o.symbol} type={o.type} "
                      f"volume={o.volume_initial} price={o.price_open} "
                      f"magic={o.magic} comment={o.comment!r}")
        else:
            print(f"[PENDING] Not found as a pending order.")

        # 3) History — 7-day window
        date_from = datetime.now() - timedelta(days=7)
        date_to = datetime.now() + timedelta(hours=1)

        # 3a) Deals by position id
        deals_by_pos = mt5.history_deals_get(position=ticket)
        if deals_by_pos:
            found_anywhere = True
            print(f"\n[DEAL HISTORY by position={ticket}]")
            for d in deals_by_pos:
                ts = datetime.utcfromtimestamp(d.time).isoformat()
                print(f"  deal={d.ticket} order={d.order} {d.symbol} "
                      f"type={d.type} entry={d.entry} volume={d.volume} "
                      f"price={d.price} profit={d.profit} comm={d.commission} "
                      f"swap={d.swap} magic={d.magic} comment={d.comment!r} "
                      f"time={ts}")
        else:
            print(f"\n[DEAL HISTORY by position={ticket}] No deals.")

        # 3b) Order history by ticket
        orders_hist = mt5.history_orders_get(ticket=ticket)
        if orders_hist:
            found_anywhere = True
            print(f"\n[ORDER HISTORY ticket={ticket}]")
            for o in orders_hist:
                ts_setup = datetime.utcfromtimestamp(o.time_setup).isoformat()
                ts_done = datetime.utcfromtimestamp(o.time_done).isoformat() if o.time_done else "(not completed)"
                print(f"  order={o.ticket} {o.symbol} type={o.type} state={o.state} "
                      f"volume={o.volume_initial}/{o.volume_current} "
                      f"price={o.price_open} magic={o.magic} "
                      f"reason={o.reason} comment={o.comment!r} "
                      f"setup={ts_setup} done={ts_done}")
        else:
            print(f"\n[ORDER HISTORY ticket={ticket}] No orders.")

        # 3c) Search deals/orders in a time window in case the ticket
        #     received by the bot was "transformed" into another id in history
        print(f"\n=== Deals in the last 24h for symbol {config.MT5_SYMBOL} ===")
        deals_window = mt5.history_deals_get(date_from, date_to)
        if deals_window:
            recent = [d for d in deals_window if d.symbol == config.MT5_SYMBOL][-15:]
            for d in recent:
                ts = datetime.utcfromtimestamp(d.time).isoformat()
                print(f"  [{ts}] deal={d.ticket} order={d.order} pos={d.position_id} "
                      f"type={d.type} entry={d.entry} vol={d.volume} price={d.price} "
                      f"profit={d.profit} magic={d.magic} comment={d.comment!r}")
        else:
            print("  (no deals)")

        print(f"\n=== Summary ===")
        if found_anywhere:
            print(f"✓ Ticket {ticket} EXISTS in MT5 (see above for details).")
        else:
            print(f"✗ Ticket {ticket} does NOT EXIST anywhere in MT5.")
            print(f"  This means mt5.order_send returned DONE but the")
            print(f"  order never reached the broker, or the bot is connected to a")
            print(f"  DIFFERENT account from the one you are checking.")
            print(f"  Verify that the account above (login={info.login if info else '?'}) "
                  f"is the same one you see in your MT5 GUI.")
        return 0
    finally:
        mt5.shutdown()


if __name__ == "__main__":
    if len(sys.argv) != 2:
        print("Usage: python tools/check_mt5_ticket.py <ticket>")
        sys.exit(1)
    try:
        ticket = int(sys.argv[1])
    except ValueError:
        print(f"Ticket must be numeric, received: {sys.argv[1]!r}")
        sys.exit(1)
    sys.exit(main(ticket))
