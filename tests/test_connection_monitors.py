"""
test_connection_monitors.py — Pure decision logic of the connection monitors.

The Telegram and MT5 monitors detect sustained disconnects and emit a critical
anomaly. We encapsulate the "should I alert yet?" logic in a pure function so
it can be tested without async loops or Telethon/MT5 mocks.
"""
import pytest

import main


class TestShouldAlertSustainedDisconnect:
    """Alerter rules:
       True only if — disconnected NOW, also disconnected on the previous
       observation (sustained, not a transition), >= threshold seconds in this
       state, and no alert has been emitted for this disconnect yet."""

    def test_alert_cuando_desconectado_largo_sin_alertar(self):
        assert main._should_alert_sustained_disconnect(
            connected=False, last_state=False, age_s=400,
            already_alerted=False, threshold_s=300) is True

    def test_no_alert_si_conectado(self):
        assert main._should_alert_sustained_disconnect(
            connected=True, last_state=True, age_s=400,
            already_alerted=False, threshold_s=300) is False

    def test_no_alert_si_recien_desconectado(self):
        # Still below the threshold
        assert main._should_alert_sustained_disconnect(
            connected=False, last_state=False, age_s=100,
            already_alerted=False, threshold_s=300) is False

    def test_no_alert_si_ya_alertado(self):
        assert main._should_alert_sustained_disconnect(
            connected=False, last_state=False, age_s=400,
            already_alerted=True, threshold_s=300) is False

    def test_no_alert_durante_la_transicion(self):
        # Was CONNECTED and now appears disconnected: this is the first
        # detection, not sustained — last_state must be False as well.
        assert main._should_alert_sustained_disconnect(
            connected=False, last_state=True, age_s=400,
            already_alerted=False, threshold_s=300) is False

    def test_no_alert_si_last_state_none(self):
        # First loop cycle: last_state stays None until the first reading.
        assert main._should_alert_sustained_disconnect(
            connected=False, last_state=None, age_s=400,
            already_alerted=False, threshold_s=300) is False

    def test_alert_exacto_en_threshold(self):
        # >= threshold → True
        assert main._should_alert_sustained_disconnect(
            connected=False, last_state=False, age_s=300.0,
            already_alerted=False, threshold_s=300.0) is True
