"""
parse_export.py — Analyzes the Telegram Desktop export JSON.

Extracts signals from Channel 1 and Channel 2, parses them with the existing
parser, and generates statistics plus a CSV with all signals and their levels.

Usage:
    # First, list all chats in the export to confirm IDs:
    python parse_export.py --json "C:/ruta/result.json" --list-chats

    # Full analysis + CSV:
    python parse_export.py --json "C:/ruta/result.json"

    # Save CSV to a specific path:
    python parse_export.py --json "C:/ruta/result.json" --output mi_analisis.csv
"""

import argparse
import csv
import json
import os
import sys
from pathlib import Path
from datetime import datetime
from typing import Optional

# Import the parser from this project
PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

try:
    from dotenv import load_dotenv
except ImportError:  # pragma: no cover - optional helper dependency
    load_dotenv = None

if load_dotenv:
    load_dotenv(PROJECT_ROOT / ".env")

from parser import (
    is_canal2_entry,
    is_canal1_signal_text,
    parse_canal2,
    parse_canal1_text,
    predict_levels,
)


# ─── Helpers ──────────────────────────────────────────────────────────────────

def extract_text(field) -> str:
    """Telegram may export text as a string or as a list of entities."""
    if isinstance(field, str):
        return field
    if isinstance(field, list):
        return "".join(
            item if isinstance(item, str) else item.get("text", "")
            for item in field
        )
    return ""


def is_sticker(msg: dict) -> bool:
    return msg.get("media_type") == "sticker" or "sticker_emoji" in msg


def telegram_export_id_from_env(value: str) -> int:
    """Convert a Telethon channel ID into the chat ID used by Telegram exports."""
    raw = str(value).strip()
    if not raw:
        raise ValueError("empty Telegram channel ID")

    numeric = abs(int(raw))
    digits = str(numeric)
    if digits.startswith("100") and len(digits) > 10:
        return int(digits[3:])
    return numeric


def resolve_channel_id(label: str, cli_value: str | None, env_key: str) -> int | None:
    """Read a channel ID from CLI or .env without hardcoding private channel IDs."""
    raw = cli_value or os.getenv(env_key)
    if not raw:
        return None
    try:
        return telegram_export_id_from_env(raw)
    except ValueError as exc:
        raise SystemExit(f"{label}: invalid channel ID in {env_key}: {exc}") from exc


def load_channel(data: dict, channel_id: int) -> list[dict]:
    """Extracts messages for a specific channel from the global export."""
    for chat in data.get("chats", {}).get("list", []):
        if chat.get("id") == channel_id:
            msgs = chat.get("messages", [])
            print(f"  Found: '{chat.get('name', '?')}' — {len(msgs)} messages")
            return msgs
    return []


# ─── Channel 2 ────────────────────────────────────────────────────────────────

def extract_canal2_signals(messages: list[dict]) -> list[dict]:
    """
    Extracts signals from Channel 2.

    NOTE: the Telegram Desktop export only saves the FINAL version of each
    edited message, not the edit history. Therefore each signal's text already
    contains its range + TPs + SL in final form when present.
    """
    # Replies index: message_id → [replying messages]
    replies: dict[int, list[dict]] = {}
    for msg in messages:
        if msg.get("type") != "message":
            continue
        rid = msg.get("reply_to_message_id")
        if rid:
            replies.setdefault(rid, []).append(msg)

    signals = []
    for msg in messages:
        if msg.get("type") != "message":
            continue
        if msg.get("reply_to_message_id"):
            continue  # skip replies, they are management messages

        text = extract_text(msg.get("text", ""))
        if not is_canal2_entry(text):
            continue

        parsed = parse_canal2(text)
        if "direction" not in parsed:
            continue

        rng = parsed.get("range")
        tps = parsed.get("tps", [])
        sl  = parsed.get("sl")

        # Tentative prediction if SL or TPs are missing but a range exists
        tps_pred = sl_pred = None
        if rng and (not sl or not tps):
            pred = predict_levels(parsed["direction"], rng[0], rng[1])
            if not tps:
                tps_pred = pred["tps"]
            if not sl:
                sl_pred = pred["sl"]

        reply_msgs = replies.get(msg["id"], [])

        signals.append({
            "channel":      "canal2",
            "message_id":   msg["id"],
            "date":         msg.get("date", ""),
            "was_edited":   "edited" in msg,
            "direction":    parsed["direction"],
            "range_low":    rng[0] if rng else None,
            "range_high":   rng[1] if rng else None,
            "tps":          tps,
            "sl":           sl,
            "tps_predicted": tps_pred,
            "sl_predicted":  sl_pred,
            "num_replies":  len(reply_msgs),
            "reply_texts":  [extract_text(r.get("text", "")) for r in reply_msgs],
            "raw_text":     text,
        })

    return signals


# ─── Channel 1 ────────────────────────────────────────────────────────────────

def extract_canal1_signals(messages: list[dict]) -> list[dict]:
    """
    Extracts Channel 1 signals by pairing stickers with the following text.

    Flow: BUY/SELL sticker → ~2 min later, a text message with range+TPs+SL.
    The export does not distinguish BUY/SELL for the sticker (file_id is not
    saved), but it does include the sticker emoji. Direction comes from the
    following text.
    """
    replies: dict[int, list[dict]] = {}
    for msg in messages:
        if msg.get("type") != "message":
            continue
        rid = msg.get("reply_to_message_id")
        if rid:
            replies.setdefault(rid, []).append(msg)

    signals = []
    pending: Optional[dict] = None  # sticker with no associated text yet

    for msg in sorted(messages, key=lambda m: m.get("id", 0)):
        if msg.get("type") != "message":
            continue
        if msg.get("reply_to_message_id"):
            continue  # skip replies

        text = extract_text(msg.get("text", ""))

        if is_sticker(msg):
            # New sticker → start of a Channel 1 signal
            pending = {
                "channel":      "canal1",
                "message_id":   msg["id"],
                "date":         msg.get("date", ""),
                "sticker_emoji": msg.get("sticker_emoji", "?"),
                "direction":    None,
                "range_low":    None,
                "range_high":   None,
                "tps":          [],
                "sl":           None,
                "tps_predicted": None,
                "sl_predicted":  None,
                "num_replies":  len(replies.get(msg["id"], [])),
                "reply_texts":  [extract_text(r.get("text", "")) for r in replies.get(msg["id"], [])],
                "raw_text":     "",
                "was_edited":   False,
            }
            signals.append(pending)

        elif is_canal1_signal_text(text) and pending is not None:
            # Text following the sticker → completes the signal
            parsed = parse_canal1_text(text)
            pending["direction"] = parsed.get("direction")
            pending["raw_text"]  = text
            rng = parsed.get("range")
            if rng:
                pending["range_low"], pending["range_high"] = rng
            pending["tps"] = parsed.get("tps", [])
            pending["sl"]  = parsed.get("sl")
            pending = None  # signal completed

    # Discard signals without a direction (stickers with no following text)
    complete   = [s for s in signals if s["direction"]]
    incomplete = [s for s in signals if not s["direction"]]
    if incomplete:
        print(f"  [Channel1] {len(incomplete)} sticker(s) with no following text (ignored)")

    return complete


# ─── Statistics ───────────────────────────────────────────────────────────────

def print_stats(signals: list[dict], channel: str):
    total = len(signals)
    if not total:
        print(f"\n[{channel.upper()}] No signals found.")
        return

    buys       = sum(1 for s in signals if s["direction"] == "BUY")
    sells      = sum(1 for s in signals if s["direction"] == "SELL")
    with_range = sum(1 for s in signals if s["range_low"])
    with_tps   = sum(1 for s in signals if s["tps"])
    with_sl    = sum(1 for s in signals if s["sl"])
    with_reply = sum(1 for s in signals if s["num_replies"] > 0)

    print(f"\n{'='*55}")
    print(f"  {channel.upper()} — {total} signals")
    print(f"{'='*55}")
    print(f"  BUY:  {buys:>3} ({buys/total*100:>4.0f}%)  |  SELL: {sells:>3} ({sells/total*100:>4.0f}%)")
    print(f"  With range:    {with_range:>3}/{total}")
    print(f"  With TPs:      {with_tps:>3}/{total}")
    print(f"  With SL:       {with_sl:>3}/{total}")
    print(f"  With management: {with_reply:>3}/{total}  (at least 1 management reply)")

    # Distribution by UTC hour
    hours: dict[int, int] = {}
    for s in signals:
        try:
            h = datetime.fromisoformat(s["date"]).hour
            hours[h] = hours.get(h, 0) + 1
        except Exception:
            pass

    if hours:
        print(f"\n  Distribution by UTC hour:")
        for h in sorted(hours):
            bar = "█" * hours[h]
            print(f"    {h:02d}h  {bar} ({hours[h]})")

    # TP/SL pattern verification (Channel 2 only)
    if channel == "canal2":
        print(f"\n  TP/SL pattern check (entry = range edge):")
        print(f"    BUY:  entry=range_high | TPs = entry+3, +5, +7, +9 | SL = range_low-4")
        print(f"    SELL: entry=range_low  | TPs = entry-3, -5, -7, -9 | SL = range_high+4")

        verifiable = [
            s for s in signals
            if s["range_low"] and s["tps"] and s["sl"]
        ]
        print(f"\n    Signals with range+TPs+SL (verifiable): {len(verifiable)}/{total}")

        if verifiable:
            tp1_hits = tp2_hits = sl_hits = 0
            tp1_diffs = []
            sl_diffs  = []

            for s in verifiable:
                direction = s["direction"]
                sign = 1 if direction == "BUY" else -1
                entry    = s["range_high"] if direction == "BUY" else s["range_low"]
                sl_edge  = s["range_low"]  if direction == "BUY" else s["range_high"]

                # TP1
                exp_tp1 = round(entry + sign * 3, 2)
                diff_tp1 = abs(s["tps"][0] - exp_tp1)
                tp1_diffs.append(diff_tp1)
                if diff_tp1 < 1.0:
                    tp1_hits += 1

                # TP2 (if present)
                if len(s["tps"]) >= 2:
                    exp_tp2 = round(entry + sign * 5, 2)
                    if abs(s["tps"][1] - exp_tp2) < 1.0:
                        tp2_hits += 1

                # SL
                exp_sl = round(sl_edge - sign * 4, 2)
                diff_sl = abs(s["sl"] - exp_sl)
                sl_diffs.append(diff_sl)
                if diff_sl < 1.0:
                    sl_hits += 1

            n = len(verifiable)
            n2 = sum(1 for s in verifiable if len(s["tps"]) >= 2)
            avg_tp1 = sum(tp1_diffs) / len(tp1_diffs) if tp1_diffs else 0
            avg_sl  = sum(sl_diffs)  / len(sl_diffs)  if sl_diffs  else 0

            print(f"\n    TP1 ≈ entry±3:  {tp1_hits}/{n} ({tp1_hits/n*100:.0f}%)  — mean deviation: {avg_tp1:.2f}$")
            if n2:
                print(f"    TP2 ≈ entry±5:  {tp2_hits}/{n2} ({tp2_hits/n2*100:.0f}%)")
            print(f"    SL  ≈ edge±4:   {sl_hits}/{n}  ({sl_hits/n*100:.0f}%)  — mean deviation: {avg_sl:.2f}$")

            # Show the ones that do NOT fit, for manual analysis
            outliers = [
                s for s in verifiable
                if abs((s["range_high"] if s["direction"]=="BUY" else s["range_low"])
                       + (1 if s["direction"]=="BUY" else -1) * 3 - s["tps"][0]) >= 1.0
            ]
            if outliers:
                print(f"\n    Signals where TP1 does NOT fit entry±3 (review manually):")
                for s in outliers[:10]:
                    entry = s["range_high"] if s["direction"]=="BUY" else s["range_low"]
                    sign  = 1 if s["direction"]=="BUY" else -1
                    print(f"      msg={s['message_id']} {s['direction']} "
                          f"range=[{s['range_low']},{s['range_high']}] "
                          f"entry={entry} "
                          f"TP1_real={s['tps'][0]} TP1_expected={round(entry+sign*3,2)} "
                          f"diff={abs(s['tps'][0]-round(entry+sign*3,2)):.2f}")


# ─── CSV ──────────────────────────────────────────────────────────────────────

def save_csv(signals: list[dict], path: str):
    fieldnames = [
        "channel", "message_id", "date", "was_edited", "direction",
        "range_low", "range_high", "sl", "tps",
        "sl_predicted", "tps_predicted",
        "num_replies", "reply_texts", "raw_text",
    ]
    out = Path(path)
    with open(out, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fieldnames, extrasaction="ignore")
        w.writeheader()
        for s in signals:
            row = dict(s)
            row["tps"]           = "|".join(str(t) for t in s.get("tps", []))
            row["tps_predicted"] = "|".join(str(t) for t in s["tps_predicted"]) if s.get("tps_predicted") else ""
            row["reply_texts"]   = " /// ".join(s.get("reply_texts", []))
            w.writerow(row)
    print(f"\nCSV saved: {out.resolve()}")


# ─── Main ─────────────────────────────────────────────────────────────────────

def main():
    ap = argparse.ArgumentParser(description="Analyzes Telegram Desktop export for trading signals")
    ap.add_argument("--json",       required=True,                 help="Path to result.json")
    ap.add_argument("--output",     default="signals_export.csv",  help="Output CSV file")
    ap.add_argument("--list-chats", action="store_true",           help="Only list available chats and exit")
    ap.add_argument("--canal1-id",   help="Channel 1 ID; if omitted, uses CANAL_1_ID from .env")
    ap.add_argument("--canal2-id",   help="Channel 2 ID; if omitted, uses CANAL_2_ID from .env")
    args = ap.parse_args()

    print(f"\nLoading {args.json} ...")
    with open(args.json, encoding="utf-8") as f:
        data = json.load(f)

    # Listing mode
    if args.list_chats:
        print("\nChats available in the export:")
        print(f"  {'ID':>12}  {'Messages':>8}  Name")
        print(f"  {'-'*12}  {'-'*8}  {'-'*30}")
        for chat in data.get("chats", {}).get("list", []):
            n = len(chat.get("messages", []))
            print(f"  {chat['id']:>12}  {n:>8}  {chat.get('name', '?')}")
        return

    canal1_id = resolve_channel_id("Channel 1", args.canal1_id, "CANAL_1_ID")
    canal2_id = resolve_channel_id("Channel 2", args.canal2_id, "CANAL_2_ID")
    if canal1_id is None and canal2_id is None:
        print("\nNo channel IDs configured.")
        print("Set CANAL_1_ID/CANAL_2_ID in .env or use --canal1-id/--canal2-id.")
        print("Run with --list-chats to see the IDs available in your export.")
        return

    # Extract messages by channel
    print(f"\nSearching for channels...")
    c1_msgs = []
    if canal1_id is not None:
        print(f"  Channel 1 (ID={canal1_id}):")
        c1_msgs = load_channel(data, canal1_id)
    else:
        print("  Channel 1: not configured")

    c2_msgs = []
    if canal2_id is not None:
        print(f"  Channel 2 (ID={canal2_id}):")
        c2_msgs = load_channel(data, canal2_id)
    else:
        print("  Channel 2: not configured")

    if not c1_msgs and not c2_msgs:
        print("\nNo messages found for Channel 1 or Channel 2.")
        print("Run with --list-chats to see the IDs available in your export.")
        return

    # Parse signals
    print(f"\nParsing signals...")
    c1_signals = extract_canal1_signals(c1_msgs) if c1_msgs else []
    c2_signals = extract_canal2_signals(c2_msgs) if c2_msgs else []

    print(f"  Channel 1: {len(c1_signals)} valid signals")
    print(f"  Channel 2: {len(c2_signals)} valid signals")

    # Statistics
    if c1_signals:
        print_stats(c1_signals, "canal1")
    if c2_signals:
        print_stats(c2_signals, "canal2")

    # Save CSV
    all_signals = c1_signals + c2_signals
    if all_signals:
        save_csv(all_signals, args.output)
        print(f"Total exported: {len(all_signals)} signals")
    else:
        print("\nNo signals to export.")


if __name__ == "__main__":
    main()
