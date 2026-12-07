import os
from dataclasses import dataclass
from dotenv import load_dotenv

load_dotenv()

def _require(key: str) -> str:
    val = os.getenv(key)
    if not val:
        raise RuntimeError(f"Required environment variable not configured: {key}")
    return val

def _int(key: str) -> int:
    return int(_require(key))

def _float(key: str, default: float) -> float:
    val = os.getenv(key)
    return float(val) if val else default

# Telegram
TELEGRAM_API_ID   = _int("TELEGRAM_API_ID")
TELEGRAM_API_HASH = _require("TELEGRAM_API_HASH")
TELEGRAM_PHONE    = _require("TELEGRAM_PHONE")
# Session file base name (without .session). A second, temporary instance must
# use its OWN copy so it never fights the persistent instance over one file.
TELEGRAM_SESSION_NAME = os.getenv("TELEGRAM_SESSION_NAME", "signal_session")

CANAL_1_ID = _int("CANAL_1_ID")
CANAL_2_ID = _int("CANAL_2_ID")

# Google Gemini
GOOGLE_API_KEY = _require("GOOGLE_API_KEY")
# AI intent parser used for the single PipCommander channel.
AI_MODEL          = os.getenv("AI_MODEL", "gemini-2.5-flash-lite")
# Free-tier quota is per MODEL (20 requests/day). On 429, rotate to the next
# model instead of waiting hours for the daily reset.
AI_FALLBACK_MODELS = [m.strip() for m in os.getenv(
    "AI_FALLBACK_MODELS", "gemini-2.5-flash,gemini-flash-lite-latest"
).split(",") if m.strip()]
AI_DRY_RUN        = os.getenv("AI_DRY_RUN", "1") == "1"
AI_MIN_CONFIDENCE = _float("AI_MIN_CONFIDENCE", 0.85)
# Single-channel AI mode: Gemini interprets every new message from CANAL_1_ID.
AI_INTENT_MODE    = os.getenv("AI_INTENT_MODE", "1") == "1"
# PipCommander sends SL/TP after the entry, so entries start naked on purpose.
AI_ALLOW_NAKED    = os.getenv("AI_ALLOW_NAKED", "1") == "1"
# Shadow mode: AI classifies and journals every message but NEVER executes.
# Use it to evaluate a prompt/model on real traffic before trusting it.
AI_SHADOW_MODE    = os.getenv("AI_SHADOW_MODE", "0") == "1"

# ─── Deterministic risk guards (checked before every AI entry) ──────────────
# 0 = unlimited. These are hard limits: the AI can never override them.
MAX_OPEN_POSITIONS     = int(os.getenv("MAX_OPEN_POSITIONS", "0"))
MAX_DAILY_LOSS_PERCENT = _float("MAX_DAILY_LOSS_PERCENT", 3.0)
MAX_SPREAD_USD         = _float("MAX_SPREAD_USD", 1.0)
# If this file exists, no new entries are allowed (manual kill switch).
KILL_SWITCH_FILE       = os.getenv("KILL_SWITCH_FILE", "data/KILL_SWITCH")

# MT5
MT5_LOGIN    = _int("MT5_LOGIN")
MT5_PASSWORD = _require("MT5_PASSWORD")
MT5_SERVER   = _require("MT5_SERVER")
# VTMarkets does not expose a plain "XAUUSD" symbol; the tradeable gold
# contract is XAUUSD-ECNc (min 0.01 lot, live tick). Override via .env if the
# broker uses a different name.
MT5_SYMBOL   = os.getenv("MT5_SYMBOL", "XAUUSD-ECNc")
# Path to the terminal executable. IMPORTANT when more than one MT5 terminal is
# open on the machine: without it the Python package may attach to the wrong
# one. Empty = the package's default behavior.
MT5_TERMINAL_PATH = os.getenv("MT5_TERMINAL_PATH", "").strip()

# ─── Risk-based sizing (AI/PipCommander mode) ────────────────────────────────
# LOT_SIZE below is legacy-only: AI trades are sized from account equity.
RISK_PERCENT             = _float("RISK_PERCENT", 1.0)   # risk per single trade
MAX_RISK_PERCENT         = _float("MAX_RISK_PERCENT", 3.0)  # cap for the whole stack
# Price distance used to size a trade before the channel sends its SL.
AI_FALLBACK_SL_DISTANCE  = _float("AI_FALLBACK_SL_DISTANCE", 2.0)
# "Start closing" without an explicit fraction means close half the stack.
AI_PARTIAL_DEFAULT_FRACTION = _float("AI_PARTIAL_DEFAULT_FRACTION", 0.5)

# ─── Stacking ────────────────────────────────────────────────────────────────
# The risk engine authorizes ONE total lot per action. Instead of opening it
# as a single position, split it into several legs (e.g. 0.05 -> 5 x 0.01).
# Benefits: partial closes can take whole legs off, and each leg has its own
# ticket. The SUM of the legs never exceeds the authorized lot.
STACKING_ENABLED   = os.getenv("STACKING_ENABLED", "1") == "1"
STACK_MAX_LEGS     = int(os.getenv("STACK_MAX_LEGS", "10"))
# 0 = broker minimum lot / no per-leg maximum.
STACK_LEG_MIN_LOT  = _float("STACK_LEG_MIN_LOT", 0.0)
STACK_LEG_MAX_LOT  = _float("STACK_LEG_MAX_LOT", 0.0)

# Magic numbers separated by channel. Lets the bot tell, when modifying/
# closing, which trade came from which channel, and never touch the other channel's
# trades (nor manual trades, which have a different magic).
# Base magic for this deployment. A second bot instance trading the SAME MT5
# account must use a different base so positions never get attributed to the
# wrong instance (e.g. MT5_MAGIC_BASE=20269900 for a temporary test instance).
MT5_MAGIC_BASE   = int(os.getenv("MT5_MAGIC_BASE", "20260421"))
MT5_MAGIC_CANAL1 = MT5_MAGIC_BASE
MT5_MAGIC_CANAL2 = MT5_MAGIC_BASE + 1
MT5_MAGIC = MT5_MAGIC_CANAL2  # compatibility alias (old code)


# ─── Channel registry ────────────────────────────────────────────────────────
# The bot used to hardcode exactly two channels (CANAL_1_ID / CANAL_2_ID).
# This registry keeps those two working while allowing any number of extra
# channels via EXTRA_CHANNELS.
#
# EXTRA_CHANNELS format (comma separated):
#     name:chat_id[:mode]
#   name    unique short name, used in signal ids and MT5 comments
#   chat_id Telegram chat id (negative for groups/channels)
#   mode    "ai" (default) | "legacy" | "shadow"
#           ai     → every message goes through the AI intent pipeline
#           legacy → the deterministic canal1/canal2 flows
#           shadow → observe and journal only, never trade
#
# Example:
#     EXTRA_CHANNELS=test:-1001234567890:ai,backup:-1009876543210:shadow
#
# Comment prefixes are c1, c2, c3... and magics are assigned per channel so
# positions can always be traced back to their source channel.

@dataclass(frozen=True)
class ChannelSpec:
    name: str
    chat_id: int
    mode: str = "ai"       # "ai" | "legacy" | "shadow"
    magic: int = 0
    prefix: str = ""      # MT5 comment prefix, e.g. "c1"

    @property
    def enabled(self) -> bool:
        return bool(self.chat_id)


def _parse_extra_channels(raw: str) -> list[tuple[str, int, str]]:
    out = []
    for item in (raw or "").split(","):
        item = item.strip()
        if not item:
            continue
        parts = item.split(":")
        if len(parts) < 2:
            continue
        name = parts[0].strip()
        try:
            chat_id = int(parts[1])
        except ValueError:
            continue
        mode = (parts[2].strip().lower() if len(parts) > 2 else "ai")
        if mode not in ("ai", "legacy", "shadow"):
            mode = "ai"
        if chat_id and name:
            out.append((name, chat_id, mode))
    return out


def _build_channels() -> list[ChannelSpec]:
    specs: list[ChannelSpec] = []
    extra_count = 0

    def add(name: str, chat_id: int, mode: str) -> None:
        nonlocal extra_count
        # Prefixes/magics are FIXED per name, not per position in the list.
        # Otherwise disabling canal2 would make the next channel reuse its
        # "c2" prefix and old canal2 positions would be mis-attributed.
        if name == "canal1":
            magic, prefix = MT5_MAGIC_CANAL1, "c1"
        elif name == "canal2":
            magic, prefix = MT5_MAGIC_CANAL2, "c2"
        else:
            magic = MT5_MAGIC_BASE + 9 + extra_count
            prefix = f"c{3 + extra_count}"
            extra_count += 1
        specs.append(ChannelSpec(name=name, chat_id=chat_id, mode=mode,
                                 magic=magic, prefix=prefix))

    # Channel 1 keeps its original meaning: PipCommander / AI source when
    # AI_INTENT_MODE is on, otherwise the legacy deterministic flow.
    add("canal1", CANAL_1_ID, "ai" if AI_INTENT_MODE else "legacy")
    if CANAL_2_ID:
        add("canal2", CANAL_2_ID, "legacy")
    for name, chat_id, mode in _parse_extra_channels(
            os.getenv("EXTRA_CHANNELS", "")):
        if name in {s.name for s in specs}:
            continue
        add(name, chat_id, mode)
    return specs


CHANNELS: list[ChannelSpec] = _build_channels()
CHANNELS_BY_NAME: dict[str, ChannelSpec] = {c.name: c for c in CHANNELS}
CHANNELS_BY_ID: dict[int, ChannelSpec] = {
    c.chat_id: c for c in CHANNELS if c.enabled
}
# Always include the two historical magics: old positions from a channel that
# is currently disabled must still be adopted after a restart.
CHANNEL_MAGICS: tuple[int, ...] = tuple(
    dict.fromkeys([MT5_MAGIC_CANAL1, MT5_MAGIC_CANAL2] + [c.magic for c in CHANNELS])
)


def channel_by_name(name: str):
    return CHANNELS_BY_NAME.get(name)


def channel_by_id(chat_id: int):
    return CHANNELS_BY_ID.get(chat_id)


def channel_for_prefix(prefix: str):
    """Maps a comment prefix ("c1", "c3") to its ChannelSpec."""
    return next((c for c in CHANNELS if c.prefix == prefix), None)


def magic_for(channel: str) -> int:
    """Returns the channel's magic number. Default = canal2 (the more active one)."""
    spec = CHANNELS_BY_NAME.get(channel)
    if spec:
        return spec.magic
    if channel == "canal1":
        return MT5_MAGIC_CANAL1
    return MT5_MAGIC_CANAL2


def comment_prefix_for(channel: str) -> str:
    spec = CHANNELS_BY_NAME.get(channel)
    if spec:
        return spec.prefix
    return "c1" if channel == "canal1" else "c2"


def channel_names() -> list[str]:
    return [c.name for c in CHANNELS]

# Trading
LOT_SIZE = _float("LOT_SIZE", 0.01)


# ─── Strategies derived from JSON analysis ──────────────────────────────────
#
# Toggles to enable/disable each filter individually. Default values
# MAXIMIZE EV per analyze_dca_deep.py over 1492 real signals (2025+). For a
# quick rollback, change the value to False or 0 without touching the code.
#
# Expected results with EVERYTHING enabled (see analyze_dca_deep.py):
#   • Baseline 4-pos without filters:           $+1.710 ($+1,52/sig, MaxDD $3.584)
#   • + skip RE-ENTER + HR/2:                   $+2.005 ($+1,86/sig)
#   • + TIME-STOP 60min (4-pos same lot):        $+5.552 ($+4,93/sig) ⭐
#

# Skip RE-ENTER signals (point 2): WR=52% vs 65% baseline → +$328 EV
STRATEGY_SKIP_REENTER = os.getenv("STRATEGY_SKIP_REENTER", "1") == "1"

# HIGH RISK lot multiplier (point 1):
#   1.0 = full lot (avg $+11.75/sig, n=16, high variance)
#   0.5 = lot/2 (avg $+5.88/sig, recommended due to small sample) ⭐
#   0.0 = ignore HIGH RISK signal
STRATEGY_HIGH_RISK_LOT_MULT = _float("STRATEGY_HIGH_RISK_LOT_MULT", 0.5)

# Defensive TIME-STOP in minutes (point 7): closes positions that have
# run for >N min without touching TP/SL → cuts losers before they turn into
# a full SL. 60min is the analysis optimum (+$3.842 EV vs baseline).
#   60 = optimal (+$5.552 total)
#   90 = +$5.644 total (better by $92, practically the same)
#   30 = +$5.250 (more aggressive)
#    0 = disabled
STRATEGY_TIME_STOP_MIN = int(os.getenv("STRATEGY_TIME_STOP_MIN", "60"))

# Post-SL momentum (point 4): after a fast SL (<10 min), the next signal
# has P(TP5)=29% (vs 14% baseline). BUT sending EVERYTHING to TP5 loses -$400.
# The optimal strategy is normal staggered DCA but capping the maximum TP
# at TP4, avoiding the wait for TP5 which rarely arrives → +$1.078 vs +$422 without cap.
STRATEGY_POST_SL_TP_CAP_ENABLED = os.getenv("STRATEGY_POST_SL_TP_CAP", "1") == "1"
STRATEGY_POST_SL_TP_CAP_INDEX   = int(os.getenv("STRATEGY_POST_SL_TP_CAP_INDEX", "3"))  # TP4
STRATEGY_POST_SL_WINDOW_MIN     = int(os.getenv("STRATEGY_POST_SL_WINDOW_MIN", "30"))
STRATEGY_POST_SL_MAX_DURATION_S = int(os.getenv("STRATEGY_POST_SL_MAX_DURATION_S", "600"))


# ─── Per-channel strategies (validated IS/OOS 2026 with real M1) ────────────
#
# Tick-by-tick analysis result from analyze_real_price_2026.py (308+490 2026 signals,
# split IS=Jan-Feb / OOS=Mar-Apr, spread+slippage costs=$0.80/trade, 0.01 lot):
#
# CHANNEL 1 — extremes/2p TP3+TS60 (best robust):
#   IS  : $+1187 avg$+8.48 WR 63% DD$70  Sharpe+0.277 n=140
#   OOS : $+1509 avg$+8.98 WR 70% DD$119 Sharpe+0.421 n=168
#
# CHANNEL 2 — intra_dca/4p TP4+BE1 (more robust, BE protects DD):
#   IS  : $+901  avg$+3.92 WR 76% DD$220 Sharpe+0.226 n=230
#   OOS : $+611  avg$+2.35 WR 79% DD$893 Sharpe+0.042 n=260
#
# WARNING: The catastrophic TP2 strategies in OOS (-$4200) confirm that the
# March-April 2026 regime differs from January-February. TP3/TP4 survive
# but with reduced OOS expectation vs IS. Four months is not a large sample.

# ─── Consensus strategy for trial week (Thu Apr 23 → Wed Apr 29) ────────────
#
# Decisions agreed after discarding the large-scale simulation:
#   • Conservative 0.01 lot (no partial close for now)
#   • Both channels with intra_dca and max 5 entries (market + 4 limits in range)
#   • STAGGERED TPs by opening order (target_tp_index=-1):
#       ticket 1 → TP1, ticket 2 → TP2, …, ticket 5 → TP5
#   • No automatic BE: the classifier applies the channel's management messages
#   • Time-stop 60min: does NOT close on its own, NOTIFIES the user via Telegram with
#     a contextual recommendation; the user decides what to do
#   • Adverse case C: new action "rescue_market" — keep the original + open a
#     market at the adverse price (optimal entry); shared SL; TPs by entry
#     quality (original→TP1, rescue→last available TP)

# CHANNEL 1 — scale_out mode (trial week 2026-05-17).
# When the signal arrives, NUM_ENTRIES market positions of LOT_SIZE are
# opened at once (no DCA, no double market). Staggered TPs: position k -> TPk. Each
# position closes at its TP -> "scaling out" / partial closes.
# Channel 1 usually has 4 TPs -> 4 legs -> 0.04 lot total.
# Rollback: STRATEGY_C1_ENTRY_MODE=intra_dca restores DCA behavior.
STRATEGY_C1_ENTRY_MODE      = os.getenv("STRATEGY_C1_ENTRY_MODE", "scale_out")
STRATEGY_C1_NUM_ENTRIES     = int(os.getenv("STRATEGY_C1_NUM_ENTRIES", "4"))
STRATEGY_C1_TARGET_TP_INDEX = int(os.getenv("STRATEGY_C1_TARGET_TP_INDEX", "-1"))  # -1 = staggered
STRATEGY_C1_TIME_STOP_MIN   = int(os.getenv("STRATEGY_C1_TIME_STOP_MIN", "60"))    # notify only
STRATEGY_C1_BE_TP_INDEX     = int(os.getenv("STRATEGY_C1_BE_TP_INDEX", "-1"))      # -1 = no BE

# CHANNEL 2 — scale_out mode (trial week 2026-05-17). Same as C1:
# NUM_ENTRIES market positions at once, staggered TPs (position k -> TPk),
# partial closes as price touches each TP. No DCA, no double market.
# Channel 2 usually has 5 TPs -> 5 legs -> 0.05 lot total.
# BE@TP1 ENABLED (default 0): on touching TP1, BE moves the SL of the remaining
# legs to their entry -> secures TP1 and the rest runs risk-free. Staggering
# is activated by target_tp_index=-1.
# Rollback: STRATEGY_C2_ENTRY_MODE=intra_dca restores DCA behavior.
STRATEGY_C2_ENTRY_MODE      = os.getenv("STRATEGY_C2_ENTRY_MODE", "scale_out")
STRATEGY_C2_NUM_ENTRIES     = int(os.getenv("STRATEGY_C2_NUM_ENTRIES", "5"))
STRATEGY_C2_TARGET_TP_INDEX = int(os.getenv("STRATEGY_C2_TARGET_TP_INDEX", "-1"))  # -1 = staggered
STRATEGY_C2_BE_TP_INDEX     = int(os.getenv("STRATEGY_C2_BE_TP_INDEX", "0"))       # 0 = BE at TP1
STRATEGY_C2_TIME_STOP_MIN   = int(os.getenv("STRATEGY_C2_TIME_STOP_MIN", "60"))    # notify only

# ─── Strategy C: CLOSE_FIRST on Channel 2 — BE rescue ───────────────────────
# When Channel 2 sends "close first entries" WITHOUT the position being in
# profit, instead of closing at market at a loss we set TP=BE on all
# positions (to catch quick bounces to entry) and arm a time-stop:
# if positions are still open after N seconds, they are closed at market.
# May 19+20 analysis: rescues canal2_12691 (−$26.55 → ~−$0.50).
#   STRATEGY_C2_CLOSE_FIRST_BE_ENABLED   : 1 enables the rescue branch.
#   STRATEGY_C2_CLOSE_FIRST_BE_TIMEOUT_S : seconds before the market close.
#   STRATEGY_C2_CLOSE_FIRST_PROFIT_PTS   : profit (pts) above which the
#       classic logic (close half) is used instead of the BE rescue.
STRATEGY_C2_CLOSE_FIRST_BE_ENABLED   = os.getenv("STRATEGY_C2_CLOSE_FIRST_BE_ENABLED", "1") == "1"
STRATEGY_C2_CLOSE_FIRST_BE_TIMEOUT_S = int(os.getenv("STRATEGY_C2_CLOSE_FIRST_BE_TIMEOUT_S", "60"))
STRATEGY_C2_CLOSE_FIRST_PROFIT_PTS   = float(os.getenv("STRATEGY_C2_CLOSE_FIRST_PROFIT_PTS", "0.5"))

# ─── Double Market: double initial entry with different TPs ─────────────────
#
# Change on 2026-05-13. User concern: "often price reaches TP1, TP2
# or TP3 but only one trade was opened. Increasing the lot and letting them
# run could earn more."
#
# Real journal data (74 trades): only 4 of 41 wins (10%) captured more
# than TP1. The other 90% took a small profit and watched as price
# kept rising.
#
# New structure (when the flag is on):
#   Pos A market (LOT_SIZE) → TP=TP1 (secures quick profit)
#   Pos B market (LOT_SIZE) → TP=TP_INDEX_B (runs for the medium term)
#   DCAs limit (NUM_ENTRIES-1) → staggered TPs (catch wicks)
#
# When price touches TP1 → BE@TP1 moves the SL of ALL positions to their entry.
#
# Pos B uses the `tp_overrides` mechanism (same pattern as rescue_market).
# If the flag is off, legacy behavior (a single market position).
# 2026-05-17: OFF by default — replaced by scale_out mode (see above).
STRATEGY_DOUBLE_MARKET_ENABLED  = os.getenv("STRATEGY_DOUBLE_MARKET_ENABLED", "0") == "1"
STRATEGY_DOUBLE_MARKET_TP_INDEX = int(os.getenv("STRATEGY_DOUBLE_MARKET_TP_INDEX", "2"))  # TP3 (0-indexed)

# Time-stop behavior: 1 = only notify the user (do not close);
#                     0 = close automatically (legacy mode).
STRATEGY_TIME_STOP_NOTIFY_ONLY = os.getenv("STRATEGY_TIME_STOP_NOTIFY_ONLY", "1") == "1"

# Tolerance (in USD) for classifying A_inside when the entry is close to
# a range extreme. If |entry - range| ≤ tolerance → treat as A.
# Prevents a $0.45 spread-noise difference from falling into B_favorable or
# C_adverse and applying the wrong logic.
STRATEGY_RANGE_TOLERANCE_USD = _float("STRATEGY_RANGE_TOLERANCE_USD", 1.0)

# Minimum separation (USD) between ONE DCA fill and the PREVIOUS fill (market
# or earlier DCA) for the entry to count as useful. When price moves
# very fast (dump/spike), several consecutive levels can execute in
# the same tick → fills $0.06 apart, without improving the average at all.
# Seen in the Apr 28 session: canal2_12006 opened 2 positions $0.06 apart and canal2_12003
# opened 2 positions $0.32 apart. These "redundant" fills double the loss
# without improving the average entry.
#
# Behavior: if the next DCA fill would be < SEPARATION from the previous fill,
# that level is DISCARDED (pop from pending without opening an order).
# The monitor keeps watching the more distant levels.
#
# MIN_SEPARATION is now DYNAMIC (change 2026-05-15, Commit C):
# Effective threshold = max(SEPARATION_USD floor, range_width * SEPARATION_PCT).
# Reason: a fixed 0.5 was too strict — it skipped legitimate wicks
# $0.40 away. With typical $4-5 ranges, the dynamic value comes out ~0.25,
# catching twice as many wicks without reintroducing redundant fills.
#
# 0 in the floor = disabled (legacy: any consecutive fill is accepted).
STRATEGY_DCA_MIN_SEPARATION_USD = _float("STRATEGY_DCA_MIN_SEPARATION_USD", 0.25)
STRATEGY_DCA_MIN_SEPARATION_PCT = _float("STRATEGY_DCA_MIN_SEPARATION_PCT", 0.05)

# Timeout (seconds) for the anti-duplicate-TP defer in dca_monitor. When a
# DCA level is touched but there is not yet a staggered TP for that position (the
# channel sends TPs in waves), the monitor DEFERS the opening while waiting for more TPs.
# If none arrive after this timeout, it opens ANYWAY with the last available TP
# (a duplicate TP is better than losing the DCA — canal2_12379 lost -$16.49
# by not opening DCAs when the channel first sent TP1 only).
STRATEGY_DCA_DEFER_TIMEOUT_S = _float("STRATEGY_DCA_DEFER_TIMEOUT_S", 3.0)

# ─── Layered logic Stage 2 — what to do when the range arrives ──────────────
#
# When the range arrives (C1 text ~2min after the sticker, C2 edits seconds
# after "BUY NOW"), we evaluate where the price ended up relative to the range:
#
#   • Case A (inside the range ± STRATEGY_RANGE_TOLERANCE_USD):
#     apply real SL/TPs, open the entry_mode limits (intra_dca).
#
#   • Case B (outside, FAVORABLE — the position is already in profit):
#     same action as A for C1 and C2 (b1) — open DCAs and apply SL/TPs.
#     We accept the risk of an adjusted TP1 in C2.
#
#   • Case C (outside, ADVERSE — the position is at a loss):
#     - "rescue_market"      → keep the original + open a market at the
#                              current price (optimal entry); shared SL; TPs by
#                              quality: original→TP1, rescue→last TP.
#                              ⭐ Agreed default for the trial week.
#     - "close"              → close the market, open no limits (legacy safety)
#     - "hold_with_limits"   → keep the market + open range limits
#     - "hold_no_limits"     → keep the market with no limits (broker's SL)
#     - "hold_sl_to_extreme" → keep the market with SL at the range extreme
STRATEGY_C1_ADVERSE_ACTION = os.getenv("STRATEGY_C1_ADVERSE_ACTION", "rescue_market")
STRATEGY_C2_ADVERSE_ACTION = os.getenv("STRATEGY_C2_ADVERSE_ACTION", "rescue_market")

# Channel 1 stickers (optional until the first startup)
CANAL1_BUY_STICKER_ID  = int(os.getenv("CANAL1_BUY_STICKER_ID"))  if os.getenv("CANAL1_BUY_STICKER_ID")  else None
CANAL1_SELL_STICKER_ID = int(os.getenv("CANAL1_SELL_STICKER_ID")) if os.getenv("CANAL1_SELL_STICKER_ID") else None

# Test channel (optional) — if configured, the bot processes messages from that
# channel as if they came from Channel 1 or Channel 2 based on content/prefix.
TEST_CHANNEL_ID = int(os.getenv("TEST_CHANNEL_ID")) if os.getenv("TEST_CHANNEL_ID") else None

# Channel/user for the bot's notifications (time-stop, critical events, etc.).
# If not configured, the bot sends to "me" (the user's own Saved Messages).
# Accepts a numeric ID (-100xxxx for channels) or "me".
NOTIFY_CHAT_ID = os.getenv("NOTIFY_CHAT_ID", "me")

# Token of the Telegram bot that sends notifications (the crab bot).
# If configured, notify() uses the Bot HTTP API instead of client.send_message().
# Advantage: a bot does trigger mobile push notifications; the Telethon client does not.
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
