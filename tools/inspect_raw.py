"""
inspect_raw.py — Inspects the RAW STRUCTURE of the JSON to detect
                 patterns we are not extracting.

Looks at:
- Message edits (how many, what changes?)
- Full text of replies (are there keywords I am ignoring?)
- "Signal-like" messages that do not fit the current parser
- Special formats (forwards, media, polls)
- Odd channel messages that are not signals (announcements, recaps)
"""

import json
import sys
import io
from collections import Counter
from pathlib import Path

if sys.platform == "win32":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")

CANAL_1_ID = 1642806869
CANAL_2_ID = 2614601304

JSON_PATH = r"C:\Users\josea\Downloads\Telegram Desktop\DataExport_2026-04-22\result.json"


def extract_text(field) -> str:
    if isinstance(field, str):
        return field
    if isinstance(field, list):
        out = []
        for p in field:
            if isinstance(p, str):
                out.append(p)
            elif isinstance(p, dict):
                out.append(p.get("text", ""))
        return "".join(out)
    return ""


def main():
    with open(JSON_PATH, encoding="utf-8") as f:
        data = json.load(f)

    chats = data.get("chats", {}).get("list", [])
    canal1 = next((c for c in chats if c.get("id") == CANAL_1_ID), None)
    canal2 = next((c for c in chats if c.get("id") == CANAL_2_ID), None)

    for name, canal in [("CHANNEL 1", canal1), ("CHANNEL 2", canal2)]:
        if not canal:
            continue
        msgs = canal.get("messages", [])
        print(f"\n{'='*70}")
        print(f"  {name} — {len(msgs)} raw messages")
        print(f"{'='*70}\n")

        # 1. Message types
        types = Counter()
        with_edit = 0
        with_reply = 0
        with_media = 0
        with_sticker = 0
        with_photo = 0
        with_forward = 0
        only_emoji = 0
        empty = 0

        for m in msgs:
            t = m.get("type", "?")
            types[t] += 1
            if "edited" in m:
                with_edit += 1
            if "reply_to_message_id" in m:
                with_reply += 1
            if "media_type" in m:
                with_media += 1
            if "sticker_emoji" in m or m.get("media_type") == "sticker":
                with_sticker += 1
            if "photo" in m:
                with_photo += 1
            if "forwarded_from" in m:
                with_forward += 1
            txt = extract_text(m.get("text", "")).strip()
            if not txt:
                empty += 1
            elif len(txt) <= 4 and not any(c.isalnum() for c in txt):
                only_emoji += 1

        print(f"  Types: {dict(types)}")
        print(f"  Edited: {with_edit}")
        print(f"  With reply_to: {with_reply}")
        print(f"  With media: {with_media}")
        print(f"  Stickers: {with_sticker}")
        print(f"  Photos: {with_photo}")
        print(f"  Forwards: {with_forward}")
        print(f"  Empty / emoji-only: {empty} / {only_emoji}")

        # 2. Keywords in messages (top 50)
        print(f"\n  Top 30 keywords (>=4 chars, uppercase):")
        words = Counter()
        for m in msgs:
            txt = extract_text(m.get("text", "")).upper()
            for w in txt.split():
                w = "".join(c for c in w if c.isalnum())
                if len(w) >= 4 and not w.isdigit():
                    words[w] += 1
        for w, c in words.most_common(30):
            print(f"    {w:20s} {c}")

        # 3. Look for "odd" message patterns (not a signal, not a TP reply)
        print(f"\n  Messages that are NOT standard signals (sample of 10):")
        non_signals = []
        for m in msgs:
            txt = extract_text(m.get("text", "")).strip()
            if not txt:
                continue
            t_upper = txt.upper()
            # Not a standard signal if:
            is_signal = ("BUY NOW" in t_upper or "SELL NOW" in t_upper or
                        "BUY GOLD" in t_upper or "SELL GOLD" in t_upper)
            is_tp_reply = ("TP" in t_upper and ("HIT" in t_upper or "✅" in txt or "PIPS" in t_upper))
            is_sl_reply = "SL" in t_upper and ("HIT" in t_upper or "❌" in txt)
            is_be = "BE" in t_upper or "BREAK" in t_upper or "BREAKEVEN" in t_upper
            if not (is_signal or is_tp_reply or is_sl_reply or is_be):
                if 20 < len(txt) < 200:
                    non_signals.append(txt)

        seen_first_lines = set()
        unique_samples = []
        for txt in non_signals:
            first_line = txt.split("\n")[0][:80]
            if first_line not in seen_first_lines:
                seen_first_lines.add(first_line)
                unique_samples.append(txt)

        for txt in unique_samples[:15]:
            preview = txt.replace("\n", " | ")[:150]
            print(f"    • {preview}")

        # 4. Edits: see what changes
        print(f"\n  Message edits (5 samples):")
        edits_shown = 0
        for m in msgs:
            if "edited" not in m or edits_shown >= 5:
                continue
            txt = extract_text(m.get("text", "")).strip()
            if not txt or len(txt) > 300:
                continue
            print(f"    Message {m.get('id')} (edited at {m['edited']}):")
            print(f"      {txt[:200]}")
            edits_shown += 1


if __name__ == "__main__":
    main()
