"""
Classifies trade management messages.

Returns a LIST of actions (one message may contain several):
  - "TP1 hit. Move SL to BE" → [INFORMATIONAL, MOVE_SL_TO_BE]
  - "Move SL to 4750"        → [MOVE_SL_TO_PRICE]
  - "Close all"              → [CLOSE_ALL]

Pipeline:
  1. Local regex (free, expanded battery with real phrases from history).
  2. If the regex finds NOTHING, fall back to Gemini 2.5 Flash with retry+backoff.
  3. If Gemini fails all attempts → we return INFORMATIONAL but
     mark `_gemini_failed` so the journal records it.
"""

import asyncio
import re
import json
import time
from google import genai
import config

_client = genai.Client(api_key=config.GOOGLE_API_KEY)

# ───────────────────────────────────────────────────────────────────────────
# LEGACY prompt (no context) — used when classify() is called without a signal.
# Kept for backward compatibility, but CONTEXTUAL is the preferred path.
# ───────────────────────────────────────────────────────────────────────────
_PROMPT_TEMPLATE = """You are a trading signal classifier for a gold (XAUUSD) Telegram channel.
The message MAY contain MULTIPLE actions. Return a JSON ARRAY of every action present.
Respond ONLY with valid JSON, no extra text or markdown.

Message: "{msg}"

Available actions:
- CLOSE_ALL        → close ALL positions for this trade
- CLOSE_FIRST      → close the FIRST/EARLIEST entries
- CLOSE_AT_TP      → close position at specific TP (price = tp number 1..5)
- MOVE_SL_TO_BE    → move stop loss to breakeven / entry / 0% risk
- MOVE_SL_TO_PRICE → move stop loss to specific price (price = the number)
- INFORMATIONAL    → no action needed (TP/SL hit announcements, status, commentary)

JSON format: [{{"action": "ACTION", "price": null_or_number, "confidence": 0.0_to_1.0}}, ...]

If purely informational, return [{{"action": "INFORMATIONAL", "price": null, "confidence": 1.0}}].
If you cannot understand the message, return []."""


# ───────────────────────────────────────────────────────────────────────────
# CONTEXTUAL prompt — used when there is an associated Signal (the normal case
# in production for management messages during an active trade).
#
# Differences vs LEGACY:
#  • Includes trade state (direction, P&L, positions, TPs/SL, time)
#  • Has examples of typical trader phrases (both channels)
#  • Extended actions: PROTECT_AND_NOTIFY, HIGH_RISK_WARNING, SIGNAL_UPDATED
#  • Asks for reasoning on each action for debugging/journaling
#  • Explicit conservative bias
# ───────────────────────────────────────────────────────────────────────────
_PROMPT_CONTEXTUAL = """You are a trading assistant for XAUUSD signals on Telegram.
The trader writes both NARRATIVE messages (Channel 1, e.g. DT Investing) and
STRUCTURED notifications (Channel 2). Your job: extract any actionable trading
instruction. Respond ONLY with valid JSON, no markdown.

═══ CURRENT TRADE CONTEXT ═══
Channel:        {channel}
Direction:      {direction}
Entry price:    {entry_price}
Current TPs:    {tps}
Current SL:     {sl}
Open positions: {n_open} of {n_initial} originally opened
Time elapsed:   {elapsed_min} min
Floating P&L:   {floating_pnl} USD
Current price:  {current_price}
BE armed:       {be_armed}

═══ TRADER'S TYPICAL PHRASES ═══
EXPLICIT ACTIONS:
  "Move SL to BE" / "0% risk" / "secure the trade" → MOVE_SL_TO_BE (high conf)
  "Close all" / "out of trade" / "closing our last entries" → CLOSE_ALL (high conf)
  "Move SL to 4750" / "adjust stop to 4750" → MOVE_SL_TO_PRICE (price=4750)
  "Close first entry" / "close early entries" → CLOSE_FIRST (high conf)
  "Setup is no longer valid" / "trade invalidated" → CLOSE_ALL (high conf)

CHANGED LEVELS (signal still active but TPs/SL different):
  "Entries have changed, check them again" → SIGNAL_UPDATED (medium conf)
  "New entry zones" / "different SL now" → SIGNAL_UPDATED

WARNINGS (no direct action, just info):
  "High risk trade 🚨" → HIGH_RISK_WARNING (the bot already labeled at signal start)
  "Don't add more entries" / "stay out for now" → INFORMATIONAL
    (the bot doesn't add positions on its own; future signals processed normally)

INFORMATIONAL (no action):
  "TP1 hit" / "+50 pips secured" / "running" → INFORMATIONAL
  "Gold reacted from our zone" / market commentary → INFORMATIONAL
  "BE has been hit" / "we played it safe" → INFORMATIONAL

CONDITIONAL (CRITICAL — never auto-act on conditions):
  Any message with structure "If X then Y" / "Watch X, then we will Y" /
  "If 15M closes above N, we will close" → CONDITIONAL → INFORMATIONAL.

  The bot CANNOT watch sub-timeframe candle closes, sub-second price
  triggers, or any other condition that's not a direct order. The trader
  WILL send a follow-up message with the actual order if the condition
  triggers. UNTIL that follow-up arrives, treat the conditional as
  pure information.

  Examples (all → INFORMATIONAL, conf 0.95):
    "If 15M closes above 4700, we will close this trade"
    "Watch the 15M candle close now"
    "If gold breaks 4700, setup invalid"
    "If price closes above X, we will reverse"
    "If we lose this level we exit"

  KEY DISTINCTION:
    "we will close" + condition (If/Watch/When) → CONDITIONAL → INFORMATIONAL
    "we are closing" / "closing now" / "close" (imperative) → CLOSE_ALL

CRITICAL EXAMPLE (real case canal1_19649, session 2026-05-13):
  Trader message:
    "Guys, watch the 15M candle close now.
     If the 15M closes above 4700, we will close this trade around entry
     and wait for a better re-entry."

  CORRECT:
    [{{"action": "INFORMATIONAL", "price": null, "confidence": 0.95,
      "reasoning": "CONDITIONAL: 'If 15M closes above 4700 then we will close' — wait for follow-up order if condition triggers"}}]

  WRONG (what the bot's regex did, lost -$9.94):
    [{{"action": "CLOSE_ALL", "confidence": 0.90}}]
  Why wrong: the regex matched "close this trade" but ignored the "If"
  prefix. There's NO unconditional close order here — the trader is
  setting up a watching scenario. The bot must NOT pre-empt the condition.

═══ AMBIGUOUS / PROTECTIVE ═══
"Secure profits if you're satisfied" / "protect your trade" without explicit
action → PROTECT_AND_NOTIFY (medium conf, the bot will notify user with
trade context to decide).

═══ IMPERATIVE vs OPTIONAL (CRITICAL — read carefully) ═══
The trader sometimes mixes ORDERS and SUGGESTIONS in the same message.
Distinguish them carefully:

  ORDER (must execute, strong verb):
    "Set SL at 4685" → MOVE_SL_TO_PRICE (price=4685)
    "Move SL to BE" → MOVE_SL_TO_BE
    "Close all now" → CLOSE_ALL
    "Closing the trade" → CLOSE_ALL

  OPTIONAL (suggested to a subset of traders, DO NOT execute):
    "you can close now"  → IGNORE this, NOT a CLOSE_ALL order
    "feel free to close"  → IGNORE
    "if you want, exit"  → IGNORE
    "for those who don't want more risk, you can ..."  → IGNORE the suggestion
    "anyone who is uncomfortable can close"  → IGNORE
    "members who are out, ..."  → IGNORE the conditional

KEY RULE: Phrases starting with "you can / if you want / feel free / for
anyone / for those who" indicate OPTIONAL action for SOME traders, NOT a
universal order. Extract ONLY the imperative actions, ignore the optional
suggestions.

CRITICAL EXAMPLE (real case session 2026-05-12, lost -$8.58):
  Trader message:
    "Give gold a bit more room now.
     Set SL at **4685.00**.
     For anyone who doesn't want to take more risk, you can close now."

  CORRECT classification:
    [{{"action": "MOVE_SL_TO_PRICE", "price": 4685.00, "confidence": 0.95,
      "reasoning": "Imperative: Set SL at 4685"}}]

  WRONG (what the bot did before this fix):
    [{{"action": "CLOSE_ALL", ...}}]
  Why wrong: "you can close" is a suggestion for traders who want out,
  NOT an order to close all positions. The order is "Set SL at 4685"
  (give the trade more room).

If a message has both an imperative AND an optional close suggestion,
ALWAYS prioritize the imperative. The optional close is just info for
risk-averse subscribers; the bot follows the trader's main directive.

═══ MESSAGE TO CLASSIFY ═══
"{msg}"

Return JSON array (max 3 actions). Each:
{{"action": "X", "price": null_or_number, "confidence": 0.0_to_1.0,
  "reasoning": "brief why (10-15 words)"}}

ACTIONS ALLOWED:
- CLOSE_ALL, CLOSE_FIRST, CLOSE_AT_TP, MOVE_SL_TO_BE, MOVE_SL_TO_PRICE
- INFORMATIONAL, PROTECT_AND_NOTIFY, SIGNAL_UPDATED, HIGH_RISK_WARNING

═══ CONFIDENCE GUIDELINES ═══
- Explicit instruction matching trader's typical phrase: 0.85 - 1.0
- Implied action / context-dependent: 0.5 - 0.8 (will trigger user notify)
- Pure commentary: INFORMATIONAL with conf 0.9+
- Unsure: INFORMATIONAL with conf 0.5

CONSERVATIVE BIAS: when in doubt, INFORMATIONAL > acting wrongly.
The bot trusts MT5 for actual TP/SL fills — don't suggest closures on
"TP hit" messages because MT5 already handles those.

If you cannot parse, return [].
"""


def _build_context_block(signal) -> dict:
    """Builds the context dict for formatting the contextual prompt.

    If the signal has build_context() (the normal case), uses it.
    Otherwise, returns a dict of minimal placeholders.
    """
    try:
        ctx = signal.build_context()
        return {
            "channel": ctx.channel,
            "direction": ctx.direction,
            "entry_price": ctx.entry_price if ctx.entry_price else "n/a",
            "tps": ctx.tps if ctx.tps else "[]",
            "sl": ctx.sl if ctx.sl else "n/a",
            "n_open": ctx.n_open,
            "n_initial": ctx.n_initial,
            "elapsed_min": ctx.elapsed_min,
            "floating_pnl": f"{ctx.floating_pnl_total:+.2f}",
            "current_price": ctx.current_price if ctx.current_price else "n/a",
            "be_armed": "yes" if ctx.be_armed else "no",
        }
    except Exception as e:
        print(f"[Classifier] _build_context_block error: {e} — using placeholders")
        return {
            "channel": "unknown", "direction": "?", "entry_price": "n/a",
            "tps": "[]", "sl": "n/a", "n_open": 0, "n_initial": 0,
            "elapsed_min": 0, "floating_pnl": "0.00",
            "current_price": "n/a", "be_armed": "no",
        }


# ─── Local regex ────────────────────────────────────────────────────────────

_NEG_SL_HIT = ("sl hit", "stop loss hit", "sl was", "sl reached")


def _regex_classify_all(text: str) -> list[dict]:
    """Detects ALL actions present in the text. Empty list if none."""
    t = text.lower()
    actions: list[dict] = []

    # 0. Pure level announcement (TP alone or TP+SL/SP combined).
    # Prevents Gemini from interpreting "TP1 4705.50" as CLOSE_AT_TP @4705.5.
    # The parser already extracts the levels via parse_canal2 before classify,
    # so these messages are INFORMATIONAL from the actions standpoint —
    # the SL/TPs were already applied through the correct path.
    # Covered formats:
    #   "TP1=4688.41 | TP2=4690.41 | TP3=4692.41"
    #   "TP1 4688.41"
    #   "TP1 4705.50  SP 4716.50"  (the SP line is captured by the parser, not here)
    #   "TP1 4705.50  SL 4716.50"
    if re.fullmatch(r"(?:(?:tp\s*\d+|s[lp])\s*[=:\s]+[\d.]+\s*[|,\s]*)+",
                    t.strip()):
        return [{"action": "INFORMATIONAL", "price": None, "confidence": 1.0,
                 "_reason": "pure_levels_announcement"}]

    # 1. SL at an explicit price — extended verbs (move/change/adjust/set/put)
    m = re.search(
        r"(?:moving?|move|chang(?:e|ing)|adjust(?:ing)?|set(?:ting)?|put(?:ting)?)"
        r"\s+(?:my\s+|the\s+|your\s+)?(?:stop.?loss|sl)\s+(?:to|at)\s+([\d.]+)",
        t,
    )
    if m:
        actions.append({"action": "MOVE_SL_TO_PRICE",
                        "price": float(m.group(1)), "confidence": 1.0})

    # 1b. Bare "SL 4700" / "SL: 4700" — no verb, management context
    if not any(a["action"] == "MOVE_SL_TO_PRICE" for a in actions):
        m = re.search(r"\bsl\s*[:=]?\s*(\d{3,5}(?:\.\d{1,3})?)\b", t)
        if m and not any(neg in t for neg in _NEG_SL_HIT):
            actions.append({"action": "MOVE_SL_TO_PRICE",
                            "price": float(m.group(1)), "confidence": 0.80})

    # 2. SL to BE / risk-free / breakeven
    be_phrases = [
        r"move\s+(?:my\s+|your\s+)?sl\s+to\s+be\b",
        r"move\s+(?:my\s+|your\s+|the\s+)?stop.?loss\s+to\s+(?:be|breakeven|entry)",
        r"sl\s+to\s+(?:be|breakeven|entry)\b",
        r"\b0\s*%?\s*risk\b",
        r"risk.?free",
        r"move.*stop.*above.*lowest",
        r"move.*stop.*below.*highest",
        r"to\s+breakeven\b",
        r"\bbe\s+risk.?free\b",
    ]
    if any(re.search(p, t) for p in be_phrases):
        actions.append({"action": "MOVE_SL_TO_BE",
                        "price": None, "confidence": 0.95})

    # 3. "I am out at BE" / "closing here at BE" → trader closes everything at BE
    out_be_phrases = [
        r"\bout\s+(?:of\s+)?(?:this\s+)?trade\s+at\s+(?:be|breakeven)",
        r"clos(?:e|ing)\s+(?:here\s+)?at\s+(?:be|breakeven)",
        r"\bout\s+at\s+(?:be|breakeven)\b",
        r"\bi\s+am\s+out\s+(?:of\s+)?this\s+trade\b",
        r"\bi'm\s+out\s+(?:of\s+)?this\s+trade\b",
    ]
    if any(re.search(p, t) for p in out_be_phrases):
        actions.append({"action": "CLOSE_ALL", "price": None,
                        "confidence": 0.95, "_reason": "out_at_be"})

    # 4. Contextual CLOSE_FIRST.
    # Detects singular vs plural — DISTINCT semantics with double_market active:
    #   "close first entry"   (singular) → close 1 position (the worst by P&L)
    #   "close first entries" (plural)   → close ALL kind=market positions
    #                                      (Pos A + Pos B), leave DCAs running
    # The latter is what the trader asks for: "secure the first ones (markets) and
    # let the lower DCAs run, where there is more room to go".
    # Real case canal2_12347 (session 2026-05-13): the bot closed only 1 of 2
    # markets, leaving Pos A at a terrible P&L when it should have closed
    # both and left the DCAs (which had not filled yet).
    plural_match = re.search(
        r"close\s+(?:the\s+|your\s+|my\s+)?"
        r"(?:first|early|oldest|initial)\s+"
        r"(?:entries|positions|ones)\b", t)
    singular_match = re.search(
        r"close\s+(?:the\s+|your\s+|my\s+)?"
        r"(?:first|early|oldest|initial)\s+"
        r"(?:entry|position)\b", t)
    compound_match = re.search(
        r"close\s+(?:the\s+|your\s+|my\s+)?"
        r"(?:first|early|oldest|initial)\s+and\s+(?:move|adjust|set)", t)
    if plural_match:
        actions.append({"action": "CLOSE_FIRST", "price": None,
                        "confidence": 0.92, "is_plural": True,
                        "_reason": "close_first_contextual_plural"})
    elif singular_match or compound_match:
        actions.append({"action": "CLOSE_FIRST", "price": None,
                        "confidence": 0.92, "is_plural": False,
                        "_reason": "close_first_contextual_singular"})

    # 5. "If you have one entry close it now" → CLOSE_ALL.
    # Typical companion message when the channel sends "close your first entries
    # now. If you have one entry close it now." If CLOSE_FIRST already triggered
    # above, we do NOT add CLOSE_ALL — the CLOSE_FIRST executor covers the
    # n=1 case (closes that single position = same effect).
    if (re.search(
            r"if\s+you\s+(?:have|got|only\s+have)\s+one\s+entry.*clos(?:e|ing)", t)
        and not any(a["action"] == "CLOSE_FIRST" for a in actions)):
        actions.append({"action": "CLOSE_ALL", "price": None,
                        "confidence": 0.95, "_reason": "single_entry_close"})

    # 6. Full close — generic phrasings.
    # IMPORTANT: if CLOSE_FIRST was already detected, do NOT add CLOSE_ALL here.
    # "close your first entries now" matches both "first entries" (rule 4)
    # and "close.*entries.*now" (this rule). The channel's intent is
    # partial, not total — CLOSE_FIRST takes priority by specificity.
    close_all_phrases = [
        "close the rest", r"close\s+all\b", "close your entries",
        r"close.*entries.*now", r"gold\s+is\s+back.*entry",
        r"close\s+everything", r"close\s+the\s+trade\b",
        r"close\s+this\s+trade\b", r"close\s+now\b",
        r"clos(?:e|ing)\s+all\s+positions",
    ]
    if any(re.search(p, t) for p in close_all_phrases):
        if not any(a["action"] in ("CLOSE_ALL", "CLOSE_FIRST") for a in actions):
            actions.append({"action": "CLOSE_ALL", "price": None, "confidence": 0.90})

    # 7. "Let's close TP1 here" / "Close TP3 here" → CLOSE_AT_TP
    m = re.search(r"clos(?:e|ing)\s+(?:the\s+)?tp\s*(\d)", t)
    if m:
        actions.append({"action": "CLOSE_AT_TP",
                        "price": int(m.group(1)), "confidence": 0.85})

    # 8. INFORMATIONAL — only if we detected NO real action above.
    # SL-hit variants ("already", "just", "was", "has been") are left
    # as info: the bot detects the real close via the dca_monitor's MT5
    # auto-finalize (when n_open=0). Defense in depth: the listener's
    # _SL_HIT_RE also detects these same variants and triggers
    # _finalize_signal in case MT5 is slow to report the close.
    if not actions:
        info_phrases = [
            r"tp\s*\d+\s*(?:hit|reached|secured|done)",
            r"\bsl\s+(?:was\s+|already\s+|just\s+|has\s+been\s+)?hit\b",
            r"stop\s+loss\s+(?:was\s+|already\s+|just\s+|has\s+been\s+)?hit",
            r"\bsl\s+(?:reached|triggered|edited)\b",
            r"pips?\s+(?:profit|secured|gained|locked)",
            r"pips?\s+from\s+entry",
            r"target.*down", r"running\s+in\s+profit",
            r"strong\s+move", r"stay\s+patient",
            r"keep\s+the\s+same", r"let.*trade\s+develop",
            r"trade\s+is\s+now\s+risky",
            r"secur(?:e|ing)\s+some\s+profits?",
            r"clos(?:e|ing)\s+some\s+profits?",
            r"i\s+am\s+clos(?:e|ing)\s+some",
            r"let.*secure",
            r"\bin\s+profit\b", r"good\s+move", r"nice\s+move",
        ]
        if any(re.search(p, t) for p in info_phrases):
            actions.append({"action": "INFORMATIONAL",
                            "price": None, "confidence": 0.90})

    return actions


# ─── Gemini with retry+backoff ──────────────────────────────────────────────

def _parse_gemini_json(raw: str) -> list[dict]:
    """Parses Gemini's response, normalizing dict/list to a list."""
    raw = raw.strip()
    # Strip markdown fences if present
    if raw.startswith("```"):
        raw = re.sub(r"^```(?:json)?\s*", "", raw)
        raw = re.sub(r"\s*```$", "", raw)
    raw = raw.strip()
    parsed = json.loads(raw)
    if isinstance(parsed, dict):
        return [parsed]
    if isinstance(parsed, list):
        return parsed
    raise ValueError(f"Gemini returned unexpected type: {type(parsed).__name__}")


def _gemini_classify(text: str, signal=None, max_retries: int = 3,
                     base_wait: float = 2.0) -> list[dict]:
    """Calls Gemini with exponential backoff (2s, 4s, 8s).

    If signal is provided, uses the CONTEXTUAL prompt (includes trade state:
    direction, P&L, positions, TPs/SL, trader examples).
    Otherwise, uses the LEGACY prompt (generic, backward compat).

    The contextual prompt produces better accuracy on Channel 1 narrative
    messages and handles cases like Channel 2 typos with state awareness.
    """
    if signal is not None:
        ctx_data = _build_context_block(signal)
        prompt = _PROMPT_CONTEXTUAL.format(msg=text, **ctx_data)
    else:
        prompt = _PROMPT_TEMPLATE.format(msg=text)

    last_error: Exception | None = None
    for attempt in range(max_retries):
        try:
            resp = _client.models.generate_content(
                model="gemini-2.5-flash",
                contents=prompt,
            )
            actions = _parse_gemini_json(resp.text or "")
            if not actions:
                # Empty list is a valid response = "I don't understand"
                return []
            return actions
        except Exception as e:  # includes 503, JSONDecodeError, ValueError
            last_error = e
            if attempt < max_retries - 1:
                wait = base_wait * (2 ** attempt)
                print(f"[Classifier] Gemini attempt {attempt+1}/{max_retries} "
                      f"failed ({type(e).__name__}): {e} — retry in {wait:.0f}s")
                time.sleep(wait)
            else:
                print(f"[Classifier] Gemini exhausted {max_retries} attempts. "
                      f"Last error: {e}")

    # Final fallback: mark it so the journal knows we lost information
    return [{"action": "INFORMATIONAL", "price": None, "confidence": 0.0,
             "_gemini_failed": True,
             "_last_error": str(last_error) if last_error else "unknown"}]


# ─── Public API ─────────────────────────────────────────────────────────────

def classify(text: str, signal=None) -> list[dict]:
    """SYNCHRONOUS version. Returns the list of actions detected in the text.

    Args:
        text: the trader's message.
        signal: optional. If provided, Gemini receives the trade context
            (live state from MT5) and uses the enriched prompt. Otherwise,
            Gemini receives only the text (legacy prompt). The local regex does NOT
            use context — it is always applied first.

    Empty list = irrelevant / unparseable message.
    List with several entries = compound message (e.g. "TP1 hit. Move SL to BE").

    WARNING: if the Gemini branch runs (regex did not match), this function
    BLOCKS for up to 14s (3 retries with 2/4/8s backoff + response time).
    In async code, use `classify_async` to avoid blocking the event loop
    (C1 bug fix). This sync version is kept for tools/scripts and for
    pure regex use (which takes <1ms).
    """
    if not text or not text.strip():
        return []

    actions = _regex_classify_all(text)
    if actions:
        return actions

    return _gemini_classify(text, signal=signal)


async def classify_async(text: str, signal=None) -> list[dict]:
    """ASYNC version of classify.

    Routing:
      - Channel 1 with a signal: ALWAYS Gemini (skip regex). Reason — Channel 1
        uses narrative/contextual language with many conditionals ("if X
        then Y", "watch the candle close") that the regex pattern-matches
        catastrophically. Real case canal1_19649 (session 2026-05-13): the
        regex matched "close this trade" inside "If 15M closes above
        4700, we will close this trade" → premature CLOSE_ALL, loss
        of -$9.94. For Channel 1 we prioritize CONTEXTUAL UNDERSTANDING over
        speed — the extra cost of ~3-5s per management message is acceptable
        because management messages are rare (~5-10 per session).

      - Channel 2 / no signal: regex first (fast, ~1ms). Channel 2 sends
        more direct, shorter orders that the regex handles well.

    If the regex matches (Channel 2) → return without Gemini.
    If it does not match or it is Channel 1 → Gemini in a thread pool (does not block the loop).
    """
    if not text or not text.strip():
        return []

    # Channel 1: contextual path — Gemini always with trade context.
    # Exception: if signal is None (no context), fall back to regex
    # to avoid a Gemini call without useful information.
    if signal is not None and getattr(signal, "channel", None) == "canal1":
        return await asyncio.to_thread(_gemini_classify, text, signal)

    # Channel 2 / signal None: regex first (fast)
    actions = _regex_classify_all(text)
    if actions:
        return actions

    return await asyncio.to_thread(_gemini_classify, text, signal)


def classify_one(text: str) -> dict:
    """Backward-compatible helper: returns only the first action.

    Useful if consuming code does not yet iterate over the list.
    If there are no actions, returns INFORMATIONAL.
    """
    actions = classify(text)
    if actions:
        return actions[0]
    return {"action": "INFORMATIONAL", "price": None, "confidence": 0.0}
