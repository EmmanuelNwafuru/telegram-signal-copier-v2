"""
Parses text signals from Channel 1 and Channel 2.

Channel 1 (DT Investing):
  Sticker → immediate market
  Text: "SELL GOLD NOW  4785-90\n🎯 TP1: 4780.00 ... ❌ SL: 4798.00"

Channel 2 (Gold Standard):
  Initial message: "XAU USD BUY NOW"  → immediate market
  Edit 1: "XAU USD BUY NOW\n\n4799-4795"  → range
  Edit 2: full text with TPs and SL
"""

import re
from typing import Optional


# ─── Helpers ──────────────────────────────────────────────────────────────────

def _parse_abbreviated_range(raw: str) -> Optional[tuple[float, float]]:
    """
    Converts abbreviated ranges like '4785-90' or '4745/50' into two floats.
    Returns (low, high) or None if it cannot be parsed.
    """
    raw = raw.strip().replace("/", "-")
    parts = raw.split("-")
    if len(parts) != 2:
        return None
    try:
        a = float(parts[0].strip())
        b_str = parts[1].strip()
        b = float(b_str)

        # If b looks abbreviated (≤2 integer digits, no decimal point)
        if b < 100 and "." not in b_str:
            base = int(a / 100) * 100
            b_full = base + b
            # Adjust if the difference would be > 50 (wrong hundreds-place sign)
            if abs(b_full - a) > 50:
                b_full += 100 if b_full < a else -100
            b = b_full

        lo, hi = (a, b) if a <= b else (b, a)
        return lo, hi
    except ValueError:
        return None


def _extract_range(text: str) -> Optional[tuple[float, float]]:
    """Finds the first range pattern in the text.

    Filters out ranges with prices outside the reasonable XAUUSD range (1000-9999).
    Avoids capturing typos like '33319' that should be '3331.9'.
    """
    pattern = r"(\d{3,5}(?:\.\d+)?)\s*[-/]\s*(\d{2,5}(?:\.\d+)?)"
    for m in re.finditer(pattern, text):
        result = _parse_abbreviated_range(f"{m.group(1)}-{m.group(2)}")
        if result is None:
            continue
        lo, hi = result
        # Filter out prices outside the reasonable range for XAUUSD
        if 1000 <= lo <= 9999 and 1000 <= hi <= 9999:
            return lo, hi
    return None


def _extract_tps(text: str) -> list[float]:
    """Extracts TP1…TP5 in order.

    Strict pattern: 3-5 integer digits + up to 3 optional decimal places.
    Discards IPs, URLs, and any number that is not a trading price
    (e.g. '52.88.50' does not match because it has more than one dot).
    """
    # \d{3,5} → price between 100 and 99999 (XAUUSD around 2000-4000)
    # (?:\.\d{1,3})? → up to 3 optional decimal places
    pattern = r"TP\s*\d+\s*[:\s=\s]\s*(\d{3,5}(?:\.\d{1,3})?)\b"
    results = []
    for m in re.finditer(pattern, text, re.IGNORECASE):
        try:
            results.append(float(m.group(1)))
        except ValueError:
            pass
    return results


def _extract_sl(text: str) -> Optional[float]:
    """Extracts the SL using the same strict price pattern.

    Accepts the real aliases used by the channels:
      • SL  — standard
      • SP  — "stop price", seen in Channel 2 (e.g. 'TP1 4705.50  SP 4716.50')
    If the channel uses another alias in the future, add it here rather than in
    the classifier — the parser is the canonical source for level extraction.
    """
    m = re.search(r"\b(?:SL|SP)\s*[:\s]\s*(\d{3,5}(?:\.\d{1,3})?)\b",
                  text, re.IGNORECASE)
    if not m:
        return None
    try:
        return float(m.group(1))
    except ValueError:
        return None


def _direction(text: str) -> Optional[str]:
    t = text.upper()
    if "BUY" in t:
        return "BUY"
    if "SELL" in t:
        return "SELL"
    return None


# ─── Message type detection ───────────────────────────────────────────────────

def is_canal2_entry(text: str) -> bool:
    t = text.upper()
    return ("XAU" in t or "GOLD" in t) and ("BUY NOW" in t or "SELL NOW" in t)


def is_canal1_signal_text(text: str) -> bool:
    """The text message that arrives ~2 min after the sticker on Channel 1.

    History: the strict filter ("BUY/SELL GOLD NOW" + "TP") missed channel
    variants (e.g. "Buy Gold @4700 TP1 4695 SL 4710" without a literal "NOW").
    In the 2026-05-06 session, canal1_19440 ended up with no TPs/SL applied
    because of this; the position stayed naked and was closed by an external
    cause for -$7.97.

    The current relaxed filter requires the 3 ingredients of a gold signal:
      - Direction keyword: BUY/SELL/LONG/SHORT
      - Gold mention: XAU/GOLD/ORO
      - At least one TP WITH A NUMERIC LEVEL (not just the string "TP")

    The numeric TP is critical: previously `"TP" in t` was enough, and a channel
    status update ("GOLD UPDATE… after the earlier TP1 hit") passed the
    filter. Downstream, `_open_canal1_from_text` opened a market from that
    text with no levels → naked position (canal1_19778 bug, 2026-05-19: 4
    naked positions, −$129). A real signal ALWAYS includes TPs with their
    price; a comment does not.
    """
    t = text.upper()
    has_dir  = ("BUY" in t) or ("SELL" in t) or ("LONG" in t) or ("SHORT" in t)
    has_gold = ("XAU" in t) or ("GOLD" in t) or ("ORO" in t)
    # TP with a level: "TP1: 4545", "TP 4500", "TP1 4695" → yes. "TP1 hit" → no.
    has_tp   = bool(re.search(r"TP\s*\d*\s*[:=]?\s*\d{3,5}", t))
    return has_dir and has_gold and has_tp


# ─── Main parsers ──────────────────────────────────────────────────────────────

def parse_canal2(text: str) -> dict:
    """
    Parses any state of the Channel 2 message.
    Returns a dict with the keys present: direction, range, tps, sl.
    """
    result = {}
    d = _direction(text)
    if d:
        result["direction"] = d

    rng = _extract_range(text)
    if rng:
        result["range"] = rng

    tps = _extract_tps(text)
    if tps:
        result["tps"] = tps

    sl = _extract_sl(text)
    if sl:
        result["sl"] = sl

    return result


def parse_canal1_text(text: str) -> dict:
    """
    Parses the Channel 1 text message (arrives after the sticker).
    Same format as Channel 2 but with 4 TPs and a frequently abbreviated range.
    """
    return parse_canal2(text)  # same logic, different emojis but identical structure


# ─── Predicting TPs/SL from the range ─────────────────────────────────────────
#
# Pattern observed in Gold Standard (Channel 2) across 10 signals:
#   BUY  → entry = range_high | TPs = entry+[3,5,7,9] | SL = range_low - 4
#   SELL → entry = range_low  | TPs = entry-[3,5,7,9] | SL = range_high + 4
#
# TP5 is not predicted because it varies between +12 and +15 (variable).
# Allows opening positions with an SL from the first tick without waiting for the real edit.

# Offsets RE-CALIBRATED on 2026-05-15 using analysis of 56 real signals from the
# production journal (event prediction_validated):
#
#   TP1: the previous offset was +2, but the channel's real median is
#        +2.82 USD (p25=2.34, p75=3.55). The +2 fell short 40% of
#        the time. Changed to +3 — centers the predictor on the real
#        distribution (error goes from +0.82 to -0.18 USD relative to the median).
#
#   TP2-TP5: +5, +7, +9 progression maintaining the channel's typical ~$2
#        spacing between TPs. Consistent with the new TP1=+3.
#
#   SL: edge-4 is still correct (57% exact, median=4). No change.
#
# Note: the predictor is PROVISIONAL — it is overwritten when the edit
# with the real TPs arrives. TP1 is the most critical because it triggers the
# fast close of market position A.
#
_TP_OFFSETS = (3, 5, 7, 9)   # re-calibrated: TP1 +3 (real median 2.82)
_SL_OFFSET  = 4               # edge-4 (57% exact, median=4)


def predict_levels(direction: str, range_low: float, range_high: float) -> dict:
    """Provisional prediction of TPs and SL based on the channel's statistical pattern.

    Applied until the edit with the real values arrives. Real values always
    override the prediction (see listener._update_signal_from_parsed).
    """
    if direction == "BUY":
        entry = range_high
        tps = [round(entry + off, 2) for off in _TP_OFFSETS]
        sl  = round(range_low - _SL_OFFSET, 2)
    else:
        entry = range_low
        tps = [round(entry - off, 2) for off in _TP_OFFSETS]
        sl  = round(range_high + _SL_OFFSET, 2)
    return {"tps": tps, "sl": sl}


# ─── RANGE vs current price validation ────────────────────────────────────────
#
# The channel sometimes sends ranges absurdly far from the current price (a
# trader typo, e.g. "4780-4785" when they meant "4680-4685"). If we accept the
# absurd range, the predictor generates TPs/SL on the wrong side and MT5 rejects.
#
# Real case (canal2_12338, session 2026-05-13):
#   SELL @ 4680.41 / channel sent range 4780-4785 (+$100 from the entry)
#   → predictor generated tps=[4778,4776,4774,4772] sl=4789 (all inverted)
#   → 357 retries until cap, premature BE, etc.
#
# This function validates that the range is "reasonably close" to the entry.
# If it differs by >max_dist_usd, reject it.

def validate_range_vs_entry(direction: str, entry: float,
                             range_low: float, range_high: float,
                             max_dist_usd: float = 30.0) -> dict:
    """Validates that the range is close to the entry. Detects channel typos.

    For BUY/SELL on gold (XAUUSD), typical ranges are 4-10 USD and always
    close to the current price. If the minimum distance from the range to the entry
    exceeds max_dist_usd, we assume a trader typo.

    Returns dict:
      {
        "ok": bool,
        "reason": str | None,    # rejection reason (for log/notify)
        "min_dist_usd": float,   # minimum distance from the range to the entry
      }
    """
    # Minimum distance from the range to the entry: 0 if the entry is inside the range,
    # otherwise the difference to the nearest extreme.
    if range_low <= entry <= range_high:
        min_dist = 0.0
    else:
        min_dist = min(abs(range_low - entry), abs(range_high - entry))

    if min_dist > max_dist_usd:
        reason = (f"range [{range_low}-{range_high}] is "
                  f"{min_dist:.2f} USD from entry={entry} "
                  f"(maximum allowed {max_dist_usd}). Likely channel typo.")
        return {"ok": False, "reason": reason, "min_dist_usd": min_dist}

    return {"ok": True, "reason": None, "min_dist_usd": min_dist}


# ─── SL predictor from entry (no range needed) ────────────────────────────────
#
# When we reject the channel's range as absurd (typo), we still want to
# protect the position. predict_sl_from_entry gives a reasonable SL based on
# the ENTRY (not the range), so the position is not left uncovered.
#
# The $10 offset is calibrated to the channel pattern (the predictor uses range_low-4,
# and a typical range is 5 USD from the entry, ~9 USD total from the entry).

_SL_OFFSET_FROM_ENTRY_USD = 10.0


def predict_sl_from_entry(direction: str, entry: float,
                          offset_usd: float = _SL_OFFSET_FROM_ENTRY_USD) -> float:
    """Provisional SL when we have no valid range (channel typo).

    Protects the position during the window between opening and
    the arrival of consistent TPs/SL from the channel. Keeps the same order
    of magnitude as predict_levels (~$10) so it is neither too close
    (would close on noise) nor too far (large loss).
    """
    if direction == "BUY":
        return round(entry - offset_usd, 2)
    return round(entry + offset_usd, 2)


# ─── TP typo correction ────────────────────────────────────────────────────────
#
# The channel trader sometimes makes typos when entering TPs: an extra
# digit, an extra 0, etc. Real case canal2_12382 (2026-05-14): TP3 arrived as
# "46700" when they meant "4700" (BUY @ 4694, neighbors TP2=4698 and TP4=4702).
#
# Instead of rejecting the TP (losing the information), we try to CORRECT
# the typo logically: generate correction candidates for the number and
# choose the one that best fits the ladder of neighboring valid TPs.

def _correction_candidates(bad_value: float) -> set:
    """Generates candidate values from a mistyped number.

    Typo strategies covered:
      - Extra digit: remove each digit ("46700" -> 6700, 4700, 4670, ...)
      - Extra trailing zero: divide by 10 ("47000" -> 4700)
      - Misplaced decimal point: divide/multiply by 10
    """
    candidates = set()
    # Integer representation if the value is an integer
    s = str(int(bad_value)) if bad_value == int(bad_value) else str(bad_value)
    digits_only = s.replace(".", "")
    # Remove each digit one by one
    for i in range(len(digits_only)):
        c = digits_only[:i] + digits_only[i + 1:]
        if c and c.isdigit():
            candidates.add(float(c))
    # Divide by 10 / 100 (extra zeros)
    candidates.add(round(bad_value / 10, 2))
    candidates.add(round(bad_value / 100, 2))
    candidates.discard(bad_value)
    return candidates


def correct_tp_typos(direction: str, entry: float, tps: list,
                     max_dist_usd: float = 50.0) -> tuple:
    """Detects mistyped TPs and corrects them by interpolation with neighbors.

    A TP is "absurd" if it is on the wrong side of the entry or more than
    max_dist_usd away. For each absurd TP, generate correction candidates and pick
    the one that best fits the ladder (among valid neighboring TPs).

    Returns (corrected_tps, corrections):
      corrected_tps: list with typos fixed (uncorrectable ones keep
                     their original value).
      corrections: list of dicts {index, original, corrected} for logging.
    """
    if not tps or entry is None:
        return list(tps), []

    direction = (direction or "").upper()

    def es_valido(tp):
        if tp is None:
            return False
        if direction == "BUY" and tp <= entry:
            return False
        if direction == "SELL" and tp >= entry:
            return False
        return abs(tp - entry) <= max_dist_usd

    corregidos = list(tps)
    correcciones = []

    for i, tp in enumerate(tps):
        if es_valido(tp):
            continue
        # Absurd TP — look for valid neighbors to interpolate
        prev_valid = next((tps[j] for j in range(i - 1, -1, -1)
                           if es_valido(tps[j])), None)
        next_valid = next((tps[j] for j in range(i + 1, len(tps))
                           if es_valido(tps[j])), None)

        # Expected target from the ladder
        if prev_valid is not None and next_valid is not None:
            target = (prev_valid + next_valid) / 2
        elif prev_valid is not None:
            # Continue the progression: ~$2 beyond the previous
            target = prev_valid + (2 if direction == "BUY" else -2)
        elif next_valid is not None:
            target = next_valid + (-2 if direction == "BUY" else 2)
        else:
            target = entry  # no neighbors: anchor to the entry

        # Generate candidates and filter to plausible ones
        plausibles = [c for c in _correction_candidates(tp) if es_valido(c)]
        if not plausibles:
            continue  # cannot correct — keep the original

        best = min(plausibles, key=lambda c: abs(c - target))
        corregidos[i] = best
        correcciones.append({"index": i, "original": tp, "corrected": best,
                              "target_interpolado": round(target, 2)})

    return corregidos, correcciones


# ─── Directional consistency validation ───────────────────────────────────────

def levels_consistent_with_direction(direction: str, entry: float,
                                     tps: list | None = None,
                                     sl: float | None = None) -> dict:
    """Validates that TPs and SL are CONSISTENT with the direction and entry.

    For BUY: all TPs > entry, SL < entry.
    For SELL: all TPs < entry, SL > entry.

    Real cases detected (session 2026-05-13):
      - canal2_12334: channel sent "SL 4796" for BUY @ 4704.84
        (trader typo: meant 4696). MT5 rejected it 216 times before the cap.
      - canal2_12338: channel sent range 4780-4785 for SELL @ 4680.41
        (trader typo: meant 4680-4685). Generated absurd TPs.

    This function lets the listener DETECT these typos and NOT apply
    inconsistent values — preserving previous values (predictor or last
    valid edit) and waiting for the channel to correct them.

    Returns dict:
      {
        "tps_ok": bool,
        "tps_problems": list[str],
        "sl_ok": bool,
        "sl_problem": str | None,
        "ok": bool,                    # tps_ok AND sl_ok
        "any_problem": str | None,     # first problem found (for log)
      }
    """
    direction = (direction or "").upper()
    if direction not in ("BUY", "SELL"):
        # Unknown direction: cannot validate, let it pass.
        return {"tps_ok": True, "tps_problems": [],
                "sl_ok": True, "sl_problem": None,
                "ok": True, "any_problem": None}

    tps_problems = []
    if tps:
        for i, tp in enumerate(tps):
            if direction == "BUY" and tp <= entry:
                tps_problems.append(
                    f"TP{i+1}={tp} <= entry={entry} (BUY requires TP > entry)")
            elif direction == "SELL" and tp >= entry:
                tps_problems.append(
                    f"TP{i+1}={tp} >= entry={entry} (SELL requires TP < entry)")
    tps_ok = len(tps_problems) == 0

    sl_problem = None
    if sl is not None:
        if direction == "BUY" and sl >= entry:
            sl_problem = f"SL={sl} >= entry={entry} (BUY requires SL < entry)"
        elif direction == "SELL" and sl <= entry:
            sl_problem = f"SL={sl} <= entry={entry} (SELL requires SL > entry)"
    sl_ok = sl_problem is None

    any_problem = (tps_problems[0] if tps_problems else sl_problem)
    return {
        "tps_ok": tps_ok, "tps_problems": tps_problems,
        "sl_ok": sl_ok, "sl_problem": sl_problem,
        "ok": tps_ok and sl_ok,
        "any_problem": any_problem,
    }


# ─── DCA levels ───────────────────────────────────────────────────────────────

def dca_limit_prices(direction: str, range_low: float, range_high: float,
                      step: float = 1.0, entry_price: float | None = None) -> list[float]:
    """
    Returns DCA prices within the range. Acts as a "logical buy/sell limit":
    the code waits for the price TO TOUCH each level and then opens a market.

    If entry_price is provided, filters levels on the ADVERSE side of the entry:
      BUY  → levels below entry_price (price falls → DCA improves avg)
      SELL → levels above entry_price (price rises → DCA improves avg)

    Without entry_price, returns all levels in the range (legacy behavior).
    """
    levels: list[float] = []
    if direction == "BUY":
        price = range_high - step
        while price >= range_low - 0.01:
            levels.append(round(price, 2))
            price -= step
    else:
        price = range_low + step
        while price <= range_high + 0.01:
            levels.append(round(price, 2))
            price += step

    if entry_price is not None:
        if direction == "BUY":
            levels = [l for l in levels if l < entry_price]
        else:
            levels = [l for l in levels if l > entry_price]

    return levels


def dca_equispaced_prices(direction: str, range_low: float, range_high: float,
                           n_entries: int, entry_price: float | None = None) -> list[float]:
    """Returns N-1 equispaced DCA levels within the range (excludes the near
    extreme already covered by the initial market). For the Channel 2 intra_dca strategy.

    Example:  direction=BUY, rng=(2000, 2010), n_entries=4
              → step = 10/3 = 3.33
              → BUY levels: [2010-3.33, 2010-6.67, 2010-10] = [2006.67, 2003.33, 2000]
              (the market already covers 2010)

    If entry_price is provided, filters out levels on the adverse side (same as
    dca_limit_prices). For BUY → levels < entry_price. For SELL → levels > entry_price.
    """
    if n_entries <= 1:
        return []

    span = range_high - range_low
    step = span / (n_entries - 1)

    if direction == "BUY":
        # Start from range_high (near extreme), generate N equispaced points,
        # discard the first (already covered by the market).
        levels = [round(range_high - i * step, 2) for i in range(1, n_entries)]
    else:
        # SELL → start from range_low, going up
        levels = [round(range_low + i * step, 2) for i in range(1, n_entries)]

    if entry_price is not None:
        if direction == "BUY":
            levels = [l for l in levels if l < entry_price]
        else:
            levels = [l for l in levels if l > entry_price]

    return levels


def far_extreme_price(direction: str, range_low: float, range_high: float) -> float:
    """Returns the extreme OPPOSITE to the trade's natural entry side.

    For BUY  → range_low  (price would fall to there, we enter at a better price)
    For SELL → range_high (price would rise to there)

    Used by the Channel 1 "extremes" strategy: market at the near extreme +
    limit at the far extreme (the 2nd entry only if price moves against us).
    """
    return range_low if direction == "BUY" else range_high
