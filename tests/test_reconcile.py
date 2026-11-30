"""
test_reconcile.py — Regression suite for reconcile.py.

Covers the reconciler's pure functions:
  - parse_sig_role: from an MT5 deal's comment → (sig_id, role)
  - close_reason_from_comment: close reason
  - reconcile_signal: cross-check journal + MT5 → ledger row

And the sync-wait against the MT5 history race:
  - _fetch_deals_synced: retries history_deals_get until the MT5
    terminal finishes syncing (mocks of mt5 + time.sleep).

reconcile.py is the source of truth for the logging system — its correctness
is critical. These tests use REAL MT5 comment cases.
"""

import json
from types import SimpleNamespace

import pytest

import reconcile
from reconcile import (
    parse_sig_role,
    close_reason_from_comment,
    reconcile_signal,
)


# ─── parse_sig_role ─────────────────────────────────────────────────────────

class TestParseSigRole:
    def test_market_a(self):
        assert parse_sig_role("c2_12497") == ("canal2_12497", "market_a")

    def test_market_b(self):
        # Real double-market case
        assert parse_sig_role("c2_12497_B") == ("canal2_12497", "market_b")

    def test_rescue(self):
        assert parse_sig_role("c2_12015_rescue") == ("canal2_12015", "rescue")

    def test_dca_nuevo(self):
        # New DCA format: carries sig_id
        assert parse_sig_role("DCA_c1_19569_4593.5") == ("canal1_19569", "dca")

    def test_canal1(self):
        assert parse_sig_role("c1_19717") == ("canal1_19717", "market_a")

    def test_basura_descartada(self):
        # comments from old tests with a short message_id → None
        assert parse_sig_role("c2_55") == (None, None)
        assert parse_sig_role("c2_57") == (None, None)

    def test_dca_viejo_sin_sigid(self):
        # Old DCA format: NO sig_id → cannot be parsed
        assert parse_sig_role("DCA_4572.0") == (None, None)

    def test_cierre_no_es_sig(self):
        assert parse_sig_role("[tp 4682.00]") == (None, None)
        assert parse_sig_role("[sl 4694.00]") == (None, None)
        assert parse_sig_role("bot_close") == (None, None)

    def test_vacio(self):
        assert parse_sig_role("") == (None, None)
        assert parse_sig_role(None) == (None, None)

    def test_scale_out_legs(self):
        # scale_out mode legs: c2_<id>_B1..B4 → role 'scale_out_leg',
        # with the correct sig_id.
        assert parse_sig_role("c2_12497_B1") == ("canal2_12497", "scale_out_leg")
        assert parse_sig_role("c2_12497_B4") == ("canal2_12497", "scale_out_leg")
        assert parse_sig_role("c1_19717_B3") == ("canal1_19717", "scale_out_leg")

    def test_market_b_legacy_no_es_leg(self):
        # _B without a number (legacy double market) must NOT be confused with a
        # scale_out leg.
        assert parse_sig_role("c2_12497_B") == ("canal2_12497", "market_b")


# ─── close_reason_from_comment ──────────────────────────────────────────────

class TestCloseReason:
    def test_sl(self):
        assert close_reason_from_comment("[sl 4694.00]") == "sl"

    def test_tp(self):
        assert close_reason_from_comment("[tp 4682.00]") == "tp"

    def test_be(self):
        assert close_reason_from_comment("[be 4700.00]") == "be"

    def test_bot_close(self):
        assert close_reason_from_comment("bot_close") == "bot_close"

    def test_other(self):
        assert close_reason_from_comment("algo raro") == "other"
        assert close_reason_from_comment("") == "other"


# ─── reconcile_signal ───────────────────────────────────────────────────────

def _pos(role, pnl, closed=True):
    """Helper: builds a minimal position dict."""
    return {
        "position_id": hash(role) % 10000,
        "ticket": hash(role) % 10000,
        "role": role,
        "open_price": 4700.0, "open_dt_utc": "2026-05-15T12:00:00",
        "close_price": 4702.0,
        "close_dt_utc": "2026-05-15T12:10:00" if closed else None,
        "close_reason": "tp" if closed else None,
        "is_closed": closed,
        "pnl_net": pnl, "volume": 0.01,
    }


class TestReconcileSignal:
    def test_trade_normal_reconciliado(self):
        """Journal and MT5 agree → reconciled_ok=True, no flags."""
        journal = {
            "channel": "canal2", "direction": "BUY",
            "signal_dt_utc": "2026-05-15T12:00:00",
            "journal_total_pl": 8.0, "has_signal_closed": True,
            "n_market_filled": 1, "n_market_b_filled": 1, "n_dca_filled": 0,
            "tp_hit_indices": {0, 1},
        }
        mt5_pos = [_pos("market_a", 3.0), _pos("market_b", 5.0)]
        row = reconcile_signal("canal2_99999", journal, mt5_pos)
        assert row["status"] == "closed"
        assert row["pnl_real_mt5"] == 8.0
        assert row["reconciled_ok"] is True
        assert row["pnl_mt5_complete"] is True
        assert row["max_tp_idx_touched"] == 1
        assert row["flags"] == []

    def test_discrepancia_pnl(self):
        """Journal reports a P&L different from MT5 → discrepancy flag.
        Reproduces canal2_12497 (journal -1.27, MT5 +4.78)."""
        journal = {
            "channel": "canal2", "direction": "BUY",
            "signal_dt_utc": "2026-05-15T12:39:00",
            "journal_total_pl": -1.27, "has_signal_closed": True,
            "n_market_filled": 1, "n_market_b_filled": 1, "n_dca_filled": 0,
            "tp_hit_indices": set(),
        }
        mt5_pos = [_pos("market_a", -1.27), _pos("market_b", 6.05)]
        row = reconcile_signal("canal2_12497", journal, mt5_pos)
        assert row["pnl_real_mt5"] == 4.78
        assert row["reconciled_ok"] is False
        assert row["pnl_discrepancy"] == 6.05
        assert any("PNL_DISCREPANCY" in f for f in row["flags"])

    def test_huerfano(self):
        """Journal without signal_closed but MT5 shows a close → HUERFANO."""
        journal = {
            "channel": "canal1", "direction": "SELL",
            "signal_dt_utc": "2026-05-14T13:00:00",
            "journal_total_pl": None, "has_signal_closed": False,
            "n_market_filled": 1, "n_market_b_filled": 1, "n_dca_filled": 0,
            "tp_hit_indices": set(),
        }
        mt5_pos = [_pos("market_a", 1.5), _pos("market_b", 2.2)]
        row = reconcile_signal("canal1_19684", journal, mt5_pos)
        assert row["status"] == "closed"
        assert row["pnl_real_mt5"] == 3.7
        assert any("HUERFANO" in f for f in row["flags"])

    def test_formato_viejo_pnl_parcial(self):
        """Journal says 5 positions but MT5 identifies only 1 (old-format
        DCAs without sig_id) → pnl_mt5_complete=False, no discrepancy is
        evaluated."""
        journal = {
            "channel": "canal2", "direction": "BUY",
            "signal_dt_utc": "2026-04-29T11:55:00",
            "journal_total_pl": 26.19, "has_signal_closed": True,
            "n_market_filled": 1, "n_market_b_filled": 0, "n_dca_filled": 4,
            "tp_hit_indices": set(),
        }
        mt5_pos = [_pos("market_a", 2.12)]   # only 1 of 5
        row = reconcile_signal("canal2_12015", journal, mt5_pos)
        assert row["pnl_mt5_complete"] is False
        assert row["reconciled_ok"] is None  # not evaluated
        assert any("PNL_PARCIAL" in f for f in row["flags"])

    def test_market_b_perdido(self):
        """Journal recorded market_b but MT5 does not have it → specific flag."""
        journal = {
            "channel": "canal2", "direction": "BUY",
            "signal_dt_utc": "2026-05-15T12:00:00",
            "journal_total_pl": -1.27, "has_signal_closed": True,
            "n_market_filled": 1, "n_market_b_filled": 1, "n_dca_filled": 0,
            "tp_hit_indices": set(),
        }
        mt5_pos = [_pos("market_a", -1.27)]   # market_b is missing
        row = reconcile_signal("canal2_12497", journal, mt5_pos)
        # n_pos (1) < n_pos_journal (2) → partial P&L
        assert row["pnl_mt5_complete"] is False
        assert any("MARKET_B_PERDIDO" in f for f in row["flags"])

    def test_sin_posicion(self):
        """Signal received but never opened in MT5."""
        journal = {
            "channel": "canal2", "direction": "SELL",
            "signal_dt_utc": "2026-05-14T05:57:00",
            "journal_total_pl": None, "has_signal_closed": False,
            "n_market_filled": 0, "n_market_b_filled": 0, "n_dca_filled": 0,
            "tp_hit_indices": set(),
        }
        row = reconcile_signal("canal2_12359", journal, [])
        assert row["status"] == "no_position"
        assert row["n_positions"] == 0

    def test_scale_out_5_legs_completas(self):
        """scale_out: the journal counts 1 market + 4 legs = 5 positions;
        MT5 has all 5 → complete P&L, n_positions_journal = 5."""
        journal = {
            "channel": "canal2", "direction": "BUY",
            "signal_dt_utc": "2026-05-19T10:00:00",
            "journal_total_pl": 13.0, "has_signal_closed": True,
            "n_market_filled": 1, "n_market_b_filled": 0, "n_dca_filled": 0,
            "n_scale_out_legs": 4,
            "tp_hit_indices": set(),
        }
        mt5_pos = [_pos("m", 3.0), _pos("l1", 3.0), _pos("l2", 3.0),
                   _pos("l3", 2.0), _pos("l4", 2.0)]
        row = reconcile_signal("canal2_99999", journal, mt5_pos)
        assert row["n_positions_journal"] == 5
        assert row["pnl_mt5_complete"] is True

    def test_scale_out_leg_perdida_detectada(self):
        """REGRESSION: if a scale_out leg never reaches MT5, the journal
        counts 5 and MT5 only 4 → pnl_mt5_complete=False and PNL_PARCIAL flag.
        Before the fix reconcile counted 1 (ignoring scale_out_leg_filled)
        and the lost leg went unnoticed."""
        journal = {
            "channel": "canal2", "direction": "BUY",
            "signal_dt_utc": "2026-05-19T10:00:00",
            "journal_total_pl": 9.0, "has_signal_closed": True,
            "n_market_filled": 1, "n_market_b_filled": 0, "n_dca_filled": 0,
            "n_scale_out_legs": 4,
            "tp_hit_indices": set(),
        }
        mt5_pos = [_pos("m", 3.0), _pos("l1", 3.0),
                   _pos("l2", 2.0), _pos("l3", 1.0)]   # only 4 of 5
        row = reconcile_signal("canal2_99999", journal, mt5_pos)
        assert row["n_positions_journal"] == 5
        assert row["pnl_mt5_complete"] is False
        assert any("PNL_PARCIAL" in f for f in row["flags"])


# ─── _fetch_deals_synced (sync-wait against the MT5 history race) ──────────

def _deal(comment):
    """Fake MT5 deal. _fetch_deals_synced only reads the .comment field."""
    return SimpleNamespace(comment=comment)


class TestFetchDealsSynced:
    """Reconcile's sync-wait against the MT5 synchronization race.

    After mt5.initialize() the terminal downloads recent history from the
    server ASYNCHRONOUSLY; calling history_deals_get immediately can return
    an INCOMPLETE history. _fetch_deals_synced retries until (1) the signals
    the journal says filled a position appear in the history and (2) the
    deal count stabilizes.

    The tests mock mt5.history_deals_get (the list GROWS between calls,
    simulating sync) and time.sleep (to avoid real waiting).
    """

    @staticmethod
    def _patch(monkeypatch, snapshots):
        """Mocks history_deals_get: returns snapshots[i] on each call
        (the last one repeats indefinitely) and disables time.sleep.
        Returns the list of calls so they can be counted."""
        calls = []

        def fake_get(_t_from, _t_to):
            i = min(len(calls), len(snapshots) - 1)
            calls.append(i)
            return snapshots[i]

        monkeypatch.setattr(reconcile.mt5, "history_deals_get", fake_get)
        monkeypatch.setattr(reconcile.time, "sleep", lambda *_a: None)
        return calls

    def test_race_espera_y_devuelve_el_set_completo(self, monkeypatch):
        """REGRESSION of the 2026-05-18 bug: the 1st query does NOT bring
        today's signal. _fetch_deals_synced must wait and return the COMPLETE
        history — never the partial one that would reconcile the signal as
        'no_position'."""
        old = _deal("c1_11111")          # old signal, already in local cache
        today = _deal("c1_99999")        # today's signal, sync brings it late
        calls = self._patch(monkeypatch, [
            (old,),                      # call 1: today's signal is missing
            (old, today),                # call 2: it appears, but the count grew
            (old, today),                # call 3: stable count → accepted
        ])
        result = reconcile._fetch_deals_synced(
            None, None, {"canal1_99999"}, quiet=True)
        assert len(result) == 2          # COMPLETE set, not the partial set of 1
        assert {parse_sig_role(d.comment)[0] for d in result} == {
            "canal1_11111", "canal1_99999"}
        assert len(calls) == 3           # 1 initial + 2 retries: as expected

    def test_ya_sincronizado_devuelve_rapido(self, monkeypatch):
        """History already complete → returns after a single confirmation
        read (oracle satisfied + stable count)."""
        full = (_deal("c1_11111"), _deal("c2_22222"))
        calls = self._patch(monkeypatch, [full, full])
        result = reconcile._fetch_deals_synced(
            None, None, {"canal2_22222"}, quiet=True)
        assert len(result) == 2
        assert len(calls) == 2           # 1 initial + 1 confirmation

    def test_sin_oraculo_corta_por_estabilidad_de_conteo(self, monkeypatch):
        """Without expected_sigs (no recent signal to wait for), the only
        stopping criterion is that the deal count stops growing."""
        deals = (_deal("c1_11111"),)
        calls = self._patch(monkeypatch, [deals, deals])
        result = reconcile._fetch_deals_synced(None, None, None, quiet=True)
        assert len(result) == 1
        assert len(calls) == 2

    def test_sync_nunca_completa_degrada_sin_colgarse(self, monkeypatch):
        """If MT5 never brings the expected signal (connection dropped,
        position genuinely lost), it exhausts retries and returns what's
        available — no exception and no infinite loop."""
        partial = (_deal("c1_11111"),)   # canal1_99999 NEVER appears
        calls = self._patch(monkeypatch, [partial])
        result = reconcile._fetch_deals_synced(
            None, None, {"canal1_99999"}, quiet=True)
        assert len(result) == 1          # returns what's available, does not hang
        assert len(calls) >= 12          # exhausted retries


# ─── enriched reconcile_signal (T5 — Layer 2 Pt.1) ──────────────────────────

class TestReconcileSignalEnrichedV1:
    """Rollup of anomalies+health+entry_quality+market_context+bot_version
    in each ledger row. The journal dict is already enriched by
    load_journal_index (covered by integration when running reconcile.py)."""

    def _base_journal(self, **overrides):
        base = {
            "channel": "canal2", "direction": "BUY",
            "signal_dt_utc": "2026-05-20T10:00:00",
            "journal_total_pl": None, "has_signal_closed": False,
            "n_market_filled": 1, "n_market_b_filled": 0,
            "n_dca_filled": 0, "tp_hit_indices": set(),
            "anomalies": [],
        }
        base.update(overrides)
        return base

    def test_health_ok_sin_anomalias(self):
        row = reconcile_signal("canal2_99", self._base_journal(), [])
        assert row["health"] == "ok"
        assert row["anomalies"] == []

    def test_health_failed_con_critical(self):
        anomalies = [{"ts": "2026-05-20T10:00:05", "category": "naked",
                      "severity": "critical", "detail": "no SL"}]
        row = reconcile_signal(
            "canal2_88", self._base_journal(anomalies=anomalies), [])
        assert row["anomalies"] == anomalies
        assert row["health"] == "failed"

    def test_health_degraded_con_warning(self):
        anomalies = [{"ts": "...", "category": "sl_be",
                      "severity": "warning", "detail": "BE imposible"}]
        row = reconcile_signal(
            "canal2_77", self._base_journal(anomalies=anomalies), [])
        assert row["health"] == "degraded"

    def test_entry_quality_se_propaga(self):
        eq = {"case": "A_inside", "distance_to_zone_usd": 0.0}
        row = reconcile_signal(
            "canal2_55", self._base_journal(entry_quality=eq), [])
        assert row["entry_quality"] == eq

    def test_market_context_se_propaga(self):
        mc = {"atr_m5_14": 1.85, "recent_5m_range": [2000.0, 2002.0],
              "current_price_at_signal": 2001.0}
        row = reconcile_signal(
            "canal2_44", self._base_journal(market_context=mc), [])
        assert row["market_context"] == mc

    def test_bot_version_se_propaga(self):
        bv = {"git_commit": "abc1234", "git_branch": "main",
              "git_dirty": False,
              "session_started_utc": "2026-05-20T09:00:00"}
        row = reconcile_signal(
            "canal2_33", self._base_journal(bot_version=bv), [])
        assert row["bot_version"] == bv

    def test_defaults_para_journals_viejos(self):
        """Compatibility with old journals (without the new fields): clean defaults."""
        old = {"channel": "canal2", "direction": "BUY",
               "signal_dt_utc": "2026-05-20T10:00:00",
               "journal_total_pl": None, "has_signal_closed": False,
               "n_market_filled": 0, "n_market_b_filled": 0,
               "n_dca_filled": 0, "tp_hit_indices": set()}
        row = reconcile_signal("canal2_22", old, [])
        assert row["anomalies"] == []
        assert row["health"] == "ok"
        assert row["entry_quality"] is None
        assert row["market_context"] is None
        assert row["bot_version"] is None


# ─── enriched reconcile_signal (T6 — Layer 2 Pt.2) ──────────────────────────

class TestReconcileSignalEnrichedV2:
    """Rollup of signal_text + management + timeline in each ledger row.
    Completes the per-trade dossier (T6 of the plan)."""

    def _base(self, **overrides):
        base = {
            "channel": "canal2", "direction": "BUY",
            "signal_dt_utc": "2026-05-20T10:00:00",
            "journal_total_pl": None, "has_signal_closed": False,
            "n_market_filled": 1, "n_market_b_filled": 0,
            "n_dca_filled": 0, "tp_hit_indices": set(),
            "anomalies": [],
            "signal_text": None,
            "management": [],
            "timeline": [],
        }
        base.update(overrides)
        return base

    def test_signal_text_se_propaga(self):
        row = reconcile_signal("c2_44", self._base(
            signal_text="XAU USD BUY NOW"), [])
        assert row["signal_text"] == "XAU USD BUY NOW"

    def test_timeline_se_propaga(self):
        timeline = [
            {"ts": "2026-05-20T10:00:00", "event": "signal_received"},
            {"ts": "2026-05-20T10:00:01", "event": "market_filled"},
            {"ts": "2026-05-20T10:00:30", "event": "tp_hit"},
            {"ts": "2026-05-20T10:00:31", "event": "signal_closed"},
        ]
        row = reconcile_signal("c2_55", self._base(timeline=timeline), [])
        assert row["timeline"] == timeline
        assert len(row["timeline"]) == 4

    def test_management_se_propaga(self):
        mgmt = [{"ts": "2026-05-20T10:05:00",
                 "raw_text": "Move SL to BE",
                 "classified": "MOVE_SL_TO_BE", "confidence": 0.95,
                 "applied": True, "skip_reason": None}]
        row = reconcile_signal("c2_33", self._base(management=mgmt), [])
        assert row["management"] == mgmt
        assert row["management"][0]["classified"] == "MOVE_SL_TO_BE"

    def test_defaults_T6_para_journals_viejos(self):
        old = {"channel": "canal2", "direction": "BUY",
               "signal_dt_utc": "2026-05-20T10:00:00",
               "journal_total_pl": None, "has_signal_closed": False,
               "n_market_filled": 0, "n_market_b_filled": 0,
               "n_dca_filled": 0, "tp_hit_indices": set()}
        row = reconcile_signal("c2_22", old, [])
        assert row["signal_text"] is None
        assert row["management"] == []
        assert row["timeline"] == []


class TestReconcileForensicLifecycle:
    """Black-box fields for per-ticket replay and outcome analysis."""

    def _base(self, **overrides):
        base = {
            "channel": "canal1", "direction": "BUY",
            "signal_dt_utc": "2026-05-21T11:23:11+00:00",
            "journal_total_pl": None, "has_signal_closed": True,
            "n_market_filled": 1, "n_market_b_filled": 0,
            "n_dca_filled": 0, "n_scale_out_legs": 0,
            "tp_hit_indices": set(),
            "anomalies": [],
            "signal_text": "BUY GOLD NOW",
            "management": [],
            "timeline": [],
        }
        base.update(overrides)
        return base

    def test_ticket_sl_tp_history_is_attached_to_matching_position(self):
        journal = self._base(ticket_level_history={
            111: {
                "sl_history": [
                    {"ts": "2026-05-21T11:24:00+00:00",
                     "sl": 4525.0, "source": "SL #111",
                     "status": "confirmed"}
                ],
                "tp_history": [
                    {"ts": "2026-05-21T11:24:00+00:00",
                     "tp": 4548.0, "source": "TP[0]->4548 #111",
                     "status": "confirmed"}
                ],
            }
        })
        mt5_pos = [_pos("market_a", -10.0)]
        mt5_pos[0]["ticket"] = 111
        row = reconcile_signal("canal1_19822", journal, mt5_pos)
        assert row["positions"][0]["sl_history"][0]["sl"] == 4525.0
        assert row["positions"][0]["tp_history"][0]["tp"] == 4548.0

    def test_strategy_snapshot_is_propagated_to_ledger_row(self):
        snapshot = {"entry_mode": "scale_out", "num_entries": 4,
                    "time_stop_min": 60, "adverse_action": "rescue_market"}
        row = reconcile_signal("canal1_19822",
                               self._base(strategy_snapshot=snapshot), [])
        assert row["strategy_snapshot"] == snapshot

    def test_sl_after_time_stop_adds_derived_outcome_anomaly(self):
        timeline = [
            {"ts": "2026-05-21T12:23:11+00:00",
             "event": "time_stop_notified"}
        ]
        mt5_pos = [_pos("market_a", -68.81)]
        mt5_pos[0]["ticket"] = 222
        mt5_pos[0]["close_reason"] = "sl"
        mt5_pos[0]["close_dt_utc"] = "2026-05-21T12:55:00+00:00"
        row = reconcile_signal("canal1_19822",
                               self._base(timeline=timeline), mt5_pos)
        assert row["post_time_stop_outcome"] == "sl_after_time_stop"
        assert any(a.get("category") == "outcome"
                   and a.get("derived") is True
                   for a in row["anomalies"])

    def test_post_time_stop_outcome_tolerates_naive_close_timestamp(self):
        timeline = [
            {"ts": "2026-05-21T12:23:11+00:00",
             "event": "time_stop_notified"}
        ]
        mt5_pos = [_pos("market_a", -12.5)]
        mt5_pos[0]["close_reason"] = "sl"
        mt5_pos[0]["close_dt_utc"] = "2026-05-21T12:55:00"
        row = reconcile_signal("canal1_19822",
                               self._base(timeline=timeline), mt5_pos)
        assert row["post_time_stop_outcome"] == "sl_after_time_stop"


class TestLoadJournalForensicEvents:
    def test_failed_modify_keeps_legacy_last_retcode_in_level_history(
            self, tmp_path):
        path = tmp_path / "events.jsonl"
        rows = [
            {"ts": "2026-05-21T11:00:00+00:00", "sig": "canal2_12747",
             "ev": "signal_received", "direction": "BUY"},
            {"ts": "2026-05-21T11:01:00+00:00", "sig": "canal2_12747",
             "ev": "mt5_modify_requested", "ticket": 111,
             "new_sl": 4525.0, "label": "BE #111"},
            {"ts": "2026-05-21T11:01:02+00:00", "sig": "canal2_12747",
             "ev": "mt5_action_failed", "ticket": 111,
             "new_sl": 4525.0, "last_retcode": 10016,
             "label": "BE #111"},
        ]
        path.write_text("\n".join(json.dumps(r) for r in rows),
                        encoding="utf-8")

        idx = reconcile.load_journal_index(path)
        hist = idx["canal2_12747"]["ticket_level_history"]["111"]

        assert hist["sl_history"][0]["status"] == "requested"
        assert hist["sl_history"][1]["status"] == "failed"
        assert hist["sl_history"][1]["retcode"] == 10016
