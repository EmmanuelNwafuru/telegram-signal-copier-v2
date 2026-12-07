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
import os
import re
import threading
import time
from pathlib import Path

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

# Prompts are versioned files under prompts/. Never edit a version in place
# once it has been evaluated: add pipcommander_v2.txt and switch
# AI_PROMPT_VERSION so every journal entry keeps pointing at the exact
# prompt that produced it.
PROMPT_VERSION = os.getenv("AI_PROMPT_VERSION", "pipcommander_v1")
_PROMPTS_DIR = Path(__file__).parent / "prompts"


def _load_prompt(version: str) -> str:
    path = _PROMPTS_DIR / f"{version}.txt"
    try:
        return path.read_text(encoding="utf-8")
    except Exception as e:
        print(f"[AIIntent] ERROR: cannot load prompt {path}: {e}")
        return ""


PROMPT = _load_prompt(PROMPT_VERSION)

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


SCHEMA_VERSION = "ai_action_v1"

_LEVEL_ACTIONS = {"SET_SL", "SET_TP"}
_OPEN_ACTIONS = {"OPEN_BUY", "OPEN_SELL", "ADD_BUY", "ADD_SELL"}


def _informational(reasoning: str, rejected: str | None = None) -> dict:
    item = {"action": "INFORMATIONAL", "price": None, "fraction": None,
            "confidence": 0.0, "reasoning": reasoning[:200]}
    if rejected:
        item["_rejected"] = rejected
    return item


def _parse_price(raw) -> float | None:
    if raw in (None, ""):
        return None
    try:
        value = float(str(raw).replace(",", "").strip())
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


def _normalize(items: list[dict]) -> list[dict]:
    """Validates the model output against the action schema.

    Invalid entries are never executed: they become INFORMATIONAL with a
    `_rejected` reason so the journal shows exactly what the model got wrong.
    """
    out = []
    for item in items:
        if not isinstance(item, dict):
            out.append(_informational("rejected: item is not an object",
                                      "not_an_object"))
            continue
        raw_action = str(item.get("action", "")).upper().strip()
        if raw_action not in ALLOWED:
            out.append(_informational(f"rejected: unknown action {raw_action!r}",
                                      "unknown_action"))
            continue
        action = raw_action
        try:
            conf = float(item.get("confidence"))
        except (TypeError, ValueError):
            out.append(_informational(f"rejected: {action} has invalid confidence",
                                      "invalid_confidence"))
            continue
        if not (0.0 <= conf <= 1.0):
            out.append(_informational(
                f"rejected: {action} confidence {conf} out of range",
                "confidence_out_of_range"))
            continue

        price = _parse_price(item.get("price"))
        if action in _LEVEL_ACTIONS and price is None:
            out.append(_informational(f"rejected: {action} without a valid price",
                                      "missing_price"))
            continue

        raw_fraction = item.get("fraction")
        fraction = None
        if raw_fraction not in (None, ""):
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
            "confidence": conf,
            "reasoning": str(item.get("reasoning", ""))[:200],
        })

    # Conflict guard: one message cannot simultaneously open/add both a BUY
    # and a SELL. Executing both would hedge (or double-spend) by accident.
    has_buy = any(i["action"] in ("OPEN_BUY", "ADD_BUY") for i in out)
    has_sell = any(i["action"] in ("OPEN_SELL", "ADD_SELL") for i in out)
    if has_buy and has_sell:
        for i in out:
            if i["action"] in _OPEN_ACTIONS:
                i.update({"action": "INFORMATIONAL", "confidence": 0.0,
                          "reasoning": "rejected: conflicting BUY and SELL "
                                       "in one message",
                          "_rejected": "conflicting_direction"})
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

    if not PROMPT.strip():
        print(f"[AIIntent] prompt {PROMPT_VERSION} is unavailable - "
              f"message NOT classified")
        return [{"action": "INFORMATIONAL", "price": None, "fraction": None,
                 "confidence": 0.0, "reasoning": "Prompt unavailable",
                 "_gemini_failed": True}]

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
