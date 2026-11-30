"""
test_channel_msg_detectors.py — PURE helpers from the Batch B detectors.

Batch B covers three silent failures related to channel messages:

  B1. MessageDeleted: the channel deletes a message we already processed.
      If it was a signal with an open position → high risk (the provider
      retracts the trade but we still have it live). If it was already-applied
      management or a closed signal → informational only.

  B2. Channel 1 MessageEdited: Channel 1 had NO edit handler. If the provider
      edited the text message to correct TPs/SL after the initial text, we'd
      miss it and the position kept the old levels. Compare the newly parsed
      values with the live Signal and emit an anomaly if anything material
      changed.

  B3. parser silent-failure: after tightening is_canal1_signal_text to close
      the canal1_19778 bug, we want visibility into the difference between
      the LOOSE (previous) and STRICT (current) filters — if the strict version
      ever rejects a real signal, we'll see it in the logs.
"""
import pytest
from datetime import datetime, timedelta

from listener import (
    _classify_deleted_msg_impact,
    _diff_canal1_edit,
    _strict_vs_loose_canal1_filter,
)
from state import Signal, StateManager


# ────────────────────────── B1 — MessageDeleted ──────────────────────────

class TestClassifyDeletedMsgImpact:
    """Classifies the impact of a deleted message:
       - signal_open: it was a signal with an OPEN position. Critical.
       - signal_closed: it was an already closed signal. Informational.
       - management: it was a Channel 1 alias (text/management message).
       - unknown: not in state — chatter or pre-bot.
    """

    def _state_con_signal(self, channel, msg_id, status="open",
                          alias_id=None):
        st = StateManager()
        sig = Signal(channel=channel, message_id=msg_id,
                     direction="BUY", status=status)
        st.add(sig)
        if alias_id:
            st.alias(sig, alias_id)
        return st

    def test_signal_open_es_critico(self):
        st = self._state_con_signal("canal2", 12345, status="open")
        result = _classify_deleted_msg_impact("canal2", 12345, st)
        assert result["kind"] == "signal_open"
        assert result["sig_id"] == "canal2_12345"

    def test_signal_closed_es_informativo(self):
        st = self._state_con_signal("canal1", 9999, status="closed")
        result = _classify_deleted_msg_impact("canal1", 9999, st)
        assert result["kind"] == "signal_closed"
        assert result["sig_id"] == "canal1_9999"

    def test_management_alias_canal1(self):
        # Channel 1 opens with a sticker (msg=10), then text (msg=11) that
        # registers an alias. If the channel deletes msg=11, it is NOT the
        # main signal but the management alias.
        st = self._state_con_signal("canal1", 10, alias_id=11)
        result = _classify_deleted_msg_impact("canal1", 11, st)
        # Alias 11 points to the same Signal (msg_id=10). We classify it
        # as "management" to distinguish it from the main signal.
        assert result["kind"] == "management"
        # The sig_id we return is the real SIGNAL's (main msg_id) so the log
        # can correlate it with the signal.
        assert result["sig_id"] == "canal1_10"

    def test_unknown_msg(self):
        st = StateManager()
        result = _classify_deleted_msg_impact("canal1", 77777, st)
        assert result["kind"] == "unknown"
        assert result["sig_id"] is None


# ─────────────────── B2 — Channel 1 MessageEdited diff ─────────────────────

class TestDiffCanal1Edit:
    """Compares the newly parsed values with what the Signal already has.

    If anything material changed (TPs, SL, range, direction), the bot must
    alert because the position lives in MT5 with the OLD values. The operator
    has to decide whether to adjust manually.
    """

    def _sig(self, tps=None, sl=None, range_low=None, range_high=None,
             direction="BUY"):
        return Signal(channel="canal1", message_id=1, direction=direction,
                      tps=tps or [], sl=sl,
                      range_low=range_low, range_high=range_high)

    def test_nada_cambia(self):
        sig = self._sig(tps=[4700, 4710, 4720], sl=4680)
        parsed = {"tps": [4700, 4710, 4720], "sl": 4680, "direction": "BUY"}
        diff = _diff_canal1_edit(sig, parsed)
        assert diff["material_change"] is False

    def test_sl_cambia(self):
        sig = self._sig(tps=[4700, 4710], sl=4680)
        parsed = {"tps": [4700, 4710], "sl": 4670, "direction": "BUY"}
        diff = _diff_canal1_edit(sig, parsed)
        assert diff["material_change"] is True
        assert diff["sl_changed"] is True
        assert diff["previous"]["sl"] == 4680
        assert diff["new"]["sl"] == 4670

    def test_tps_cambia(self):
        sig = self._sig(tps=[4700, 4710], sl=4680)
        parsed = {"tps": [4700, 4715, 4725], "sl": 4680, "direction": "BUY"}
        diff = _diff_canal1_edit(sig, parsed)
        assert diff["material_change"] is True
        assert diff["tps_changed"] is True
        assert diff["new"]["tps"] == [4700, 4715, 4725]

    def test_direction_cambia_es_critico(self):
        # Changing BUY → SELL is a fatal provider error: the MT5 position
        # is in the wrong direction. Flagged specially.
        sig = self._sig(tps=[4700], sl=4680, direction="BUY")
        parsed = {"tps": [4700], "sl": 4680, "direction": "SELL"}
        diff = _diff_canal1_edit(sig, parsed)
        assert diff["material_change"] is True
        assert diff["direction_changed"] is True

    def test_parsed_sin_tps_no_cuenta_como_cambio(self):
        # If the new parser extracted no TPs, we must not assume they
        # changed to [] — the edit may contain only an SL or different text
        # from which the parser extracts less information.
        sig = self._sig(tps=[4700, 4710], sl=4680)
        parsed = {"sl": 4680, "direction": "BUY"}   # no "tps"
        diff = _diff_canal1_edit(sig, parsed)
        assert diff["tps_changed"] is False

    def test_parsed_sin_sl_no_cuenta_como_cambio(self):
        sig = self._sig(tps=[4700, 4710], sl=4680)
        parsed = {"tps": [4700, 4710], "direction": "BUY"}   # no "sl"
        diff = _diff_canal1_edit(sig, parsed)
        assert diff["sl_changed"] is False


# ─────────── B3 — strict vs loose Channel 1 signal-text filter ─────────

class TestStrictVsLooseCanal1Filter:
    """After tightening is_canal1_signal_text (commit d4bf1a6 — bug
    canal1_19778), we have a STRICT filter that requires a TP with a numeric
    level. Logging when text would pass LOOSE but fails STRICT gives us
    visibility into:
      a) how much chatter the strict filter rejects that loose passed (good).
      b) whether it ever rejects a real signal (bad — would need adjusting).
    """

    def test_chatter_caso_real_canal1_19778(self):
        # The exact text that opened 4 naked positions and lost $129
        # before fix d4bf1a6. STRICT rejects it; LOOSE accepted it.
        text = ("GOLD UPDATE\n"
                "After the earlier TP1 hit we expect a buy continuation "
                "soon. Stay tuned for the next trade.")
        result = _strict_vs_loose_canal1_filter(text)
        assert result["strict"] is False
        assert result["loose"] is True
        assert result["strict_blocked_loose_signal"] is True

    def test_real_signal_pasa_ambos(self):
        # A real signal with numeric TPs passes both filters, no anomaly.
        text = ("BUY GOLD @ 4700\n"
                "TP1 4710  TP2 4720\n"
                "SL 4685")
        result = _strict_vs_loose_canal1_filter(text)
        assert result["strict"] is True
        assert result["loose"] is True
        assert result["strict_blocked_loose_signal"] is False

    def test_texto_ajeno_falla_ambos(self):
        # Message with no direction or gold → both reject it, not interesting.
        text = "Good morning everyone."
        result = _strict_vs_loose_canal1_filter(text)
        assert result["strict"] is False
        assert result["loose"] is False
        assert result["strict_blocked_loose_signal"] is False
