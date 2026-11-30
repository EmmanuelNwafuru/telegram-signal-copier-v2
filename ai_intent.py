"""Gemini-based trade-intent parser for the PipCommander channel.

The channel does not post rigid structured signals. This module asks Gemini to
infer the trader's intent from the message plus live MT5 context and returns a
normalized list of actions for the executor.

Actions:
    OPEN_BUY / OPEN_SELL / ADD_BUY / ADD_SELL
    SET_SL / SET_TP / CLOSE_ALL / INFORMATIONAL
"""

import asyncio
import json
import re
import threading
import time

from google import genai

import config

_client = genai.Client(api_key=config.GOOGLE_API_KEY)

# Free-tier Gemini allows 10 generate_content requests/minute per model. A
# PipCommander burst can exceed that, and a 429 must NOT be treated as a signal.
# Space calls out proactively and honor the server's retryDelay on 429.
_RATE_LOCK = threading.Lock()
_MIN_INTERVAL = 6.5          # seconds between calls -> ~9 requests/minute
_last_call = 0.0
_MAX_RETRY_WAIT = 90.0


def _throttle():
    global _last_call
    with _RATE_LOCK:
        now = time.monotonic()
        wait = _MIN_INTERVAL - (now - _last_call)
        if wait > 0:
            time.sleep(wait)
        _last_call = time.monotonic()


def _retry_delay(exc: Exception) -> float:
    """Extract the retryDelay advertised by the Gemini 429 error, if any."""
    text = str(exc)
    match = re.search(r"retry in (\d+(?:\.\d+)?)s", text)
    if match:
        return min(float(match.group(1)), _MAX_RETRY_WAIT)
    match = re.search(r"retryDelay[^0-9]*(\d+(?:\.\d+)?)s", text)
    if match:
        return min(float(match.group(1)), _MAX_RETRY_WAIT)
    return 0.0


ALLOWED = {
    "OPEN_BUY", "OPEN_SELL", "ADD_BUY", "ADD_SELL",
    "SET_SL", "SET_TP", "CLOSE_PARTIAL", "CLOSE_ALL", "INFORMATIONAL",
}

PROMPT = """You are the trade-intent parser for an MT5 XAUUSD Telegram copier.
The channel is PipCommander VIP. Messages are short and informal. The AI is the
source of truth: infer the trader's intent from context, not rigid templates.

Return ONLY a JSON array. Each item:
{"action": "ACTION", "price": null_or_number, "fraction": null_or_0_to_1, "confidence": 0.0_to_1.0, "reasoning": "brief"}

ALLOWED ACTIONS:
- OPEN_BUY / OPEN_SELL: a NEW market trade is being called now.
  Examples: "BUY XAUUSD", "SELL XAUUSD", "SELL XAUUSD AGIAN", "New sells" when no position is open.
- ADD_BUY / ADD_SELL: increase exposure in the SAME direction as open positions.
  Examples: "Add more sells now", "You can add more sells", "New sells" when already short,
  "Stack more", "Keep adding", "Add another".
- SET_SL: set stop loss for open positions. price = the number after SL.
  Example: "SL - 3492.216" -> price 3492.216
- SET_TP: set take profit for open positions. price = the number after TP.
  Examples: "TP - 3600.78", "My TP: 3548.77" -> price 3600.78 / 3548.77
- CLOSE_PARTIAL: reduce exposure but KEEP the rest of the stack open.
  fraction = portion to close (0.5 = half, 0.25 = a quarter).
  Examples: "Start closing", "Start closing trades", "Start closing your positions",
  "Close some", "Close half", "Close a quarter". If no fraction is stated, use 0.5.
- CLOSE_ALL: ONLY a direct command to close everything.
  Examples: "Close all", "Close all positions", "Close everything",
  "TP HIT / We are done for the week". Never use CLOSE_ALL for "start closing".
- INFORMATIONAL: no executable action. Progress chatter, results, requests to send results,
  greetings, warnings without a direct order, optional suggestions for other traders.
  Examples: "+100 pips running", "Good morning traders", "Send results to @pipcommander",
  "Don't be greedy", "If you are still holding make sure you have adjusted SL",
  "You can secure some positions", "Gold is having momentum", "Still on the sell".

STACKING RULES (important):
- PipCommander STACKS trades. One signal does NOT mean the whole stack opens at once.
- On OPEN_* open exactly ONE position. On every later ADD_* message add exactly ONE
  more position in the same direction. Never invent several positions from one message.
- Stacking often happens over minutes or hours as price keeps moving; each add arrives
  as its own message. "New sells" while already short is an ADD, not a new trend.
- Total exposure is limited by the account risk settings. The copier sizes each
  position itself and will skip an add when the risk budget is exhausted.
- "Start closing" trims the stack (CLOSE_PARTIAL) while the trader waits for price to
  keep moving. Only an explicit "close all" / "we are done" flattens everything.

CRITICAL RULES:
- Conservative bias: if unsure, INFORMATIONAL. Never invent a trade.
- Optional phrases ("you can", "feel free", "if you want", "for anyone who") are INFORMATIONAL, not orders.
- Conditional phrases ("if X then Y", "watch X") are INFORMATIONAL until a direct follow-up order arrives.
- "AGIAN" is a typo for "AGAIN" and still means open/add in that direction.
- Use context to distinguish OPEN vs ADD: if no open positions, "New sells" = OPEN_SELL;
  if there are already short positions, "New sells" = ADD_SELL.
- Numbers with commas are prices: "3,548.77" -> 3548.77.

CONTEXT:
Current XAUUSD price: {price}
Open positions: {positions}

MESSAGE: "{msg}"
"""

# Obvious chatter is filtered locally to protect the free-tier Gemini quota
# (10 requests/minute on gemini-2.5-flash-lite). Anything that could be a trade
# still goes to Gemini.
_CHATTER = (
    r"^\+?\s*\d[\d,.]*\s*(pips?)?\b",
    r"\bgood morning\b", r"\bgood evening\b", r"\bcongratulations\b",
    r"\bdrop reactions\b", r"\bsend (?:your )?results\b",
    r"\bare we all good\b", r"\bcurrently on the chart\b",
    r"\bweekly pipcommander vip results\b", r"\bget ready\b",
    r"\b1 more signal\b", r"\bcalling a signal soon\b",
)


def _fast_informational(text: str) -> bool:
    t = (text or "").lower().strip()
    return bool(t) and any(re.search(p, t) for p in _CHATTER)


def _parse_json(raw: str) -> list[dict]:
    raw = (raw or "").strip()
    if raw.startswith("```"):
        raw = re.sub(r"^```(?:json)?\s*", "", raw)
        raw = re.sub(r"\s*```$", "", raw)
    parsed = json.loads(raw.strip())
    if isinstance(parsed, dict):
        return [parsed]
    if isinstance(parsed, list):
        return parsed
    raise ValueError(f"Unexpected Gemini response type: {type(parsed).__name__}")


def _normalize(items: list[dict]) -> list[dict]:
    out = []
    for item in items:
        if not isinstance(item, dict):
            continue
        action = str(item.get("action", "")).upper()
        if action not in ALLOWED:
            action = "INFORMATIONAL"
        price = item.get("price")
        try:
            price = float(str(price).replace(",", "")) if price not in (None, "") else None
        except (TypeError, ValueError):
            price = None
        try:
            conf = float(item.get("confidence", 0.5))
        except (TypeError, ValueError):
            conf = 0.5
        raw_fraction = item.get("fraction")
        if raw_fraction in (None, ""):
            fraction = None
        else:
            try:
                fraction = float(raw_fraction)
                if not (0.0 < fraction <= 1.0):
                    fraction = None
            except (TypeError, ValueError):
                fraction = None
        out.append({
            "action": action,
            "price": price,
            "fraction": fraction,
            "confidence": max(0.0, min(1.0, conf)),
            "reasoning": str(item.get("reasoning", ""))[:200],
        })
    return out


def classify_intent(text: str, price=None, positions: str = "none",
                    max_retries: int = 4) -> list[dict]:
    """Synchronous Gemini intent classification. Use via asyncio.to_thread()."""
    if not text or not text.strip():
        return []

    if _fast_informational(text):
        return [{"action": "INFORMATIONAL", "price": None, "fraction": None,
                 "confidence": 0.99,
                 "reasoning": "Local fast-path: obvious chatter"}]

    prompt = (PROMPT.replace("{price}", str(price if price is not None else "n/a"))
                    .replace("{positions}", positions or "none")
                    .replace("{msg}", text.replace('"', "'")))

    models = [config.AI_MODEL] + list(config.AI_FALLBACK_MODELS)
    attempts = max(max_retries, len(models))
    last_error = None
    for attempt in range(attempts):
        model = models[min(attempt, len(models) - 1)]
        try:
            _throttle()
            resp = _client.models.generate_content(model=model, contents=prompt)
            return _normalize(_parse_json(resp.text or ""))
        except Exception as e:
            last_error = e
            quota = "RESOURCE_EXHAUSTED" in str(e) or "429" in str(e)
            if quota:
                if attempt + 1 < len(models):
                    print(f"[AIIntent] {model} out of quota — trying "
                          f"{models[attempt+1]}")
                    continue  # rotate immediately, no 14h wait
                print("[AIIntent] All models out of daily quota — "
                      "message NOT classified, no operation")
                break
            if attempt < attempts - 1:
                wait = max(2.0 * (2 ** attempt), _retry_delay(e))
                print(f"[AIIntent] attempt {attempt+1}/{attempts} failed "
                      f"({type(e).__name__}) — retry in {wait:.0f}s")
                time.sleep(wait)

    print(f"[AIIntent] Gemini failed after {attempts} attempts: {last_error}")
    return [{"action": "INFORMATIONAL", "price": None, "fraction": None,
             "confidence": 0.0, "reasoning": "Gemini failed",
             "_gemini_failed": True}]


async def classify_intent_async(text: str, price=None, positions: str = "none") -> list[dict]:
    return await asyncio.to_thread(classify_intent, text, price, positions)
