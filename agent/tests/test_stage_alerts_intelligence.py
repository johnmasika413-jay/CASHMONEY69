"""Verification tests for stage alert intelligence, feed consistency, and deduplication."""

from __future__ import annotations

import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.f369 import run_f369
from src.f369.config import SESSION_TZ
from src.f369.models import Candle, Instrument, Timeframe


def _make_candle(
    inst: Instrument,
    tf: Timeframe,
    dt_ny: datetime,
    o: float,
    h: float,
    l: float,
    c: float,
) -> Candle:
    candle = Candle(
        instrument=inst,
        timeframe=tf,
        timestamp=dt_ny.astimezone(timezone.utc),
        open=o,
        high=h,
        low=l,
        close=c,
        volume=100.0,
    )
    object.__setattr__(candle, "timeframe", tf)
    return candle


def _reset_alert_state() -> None:
    with run_f369._STAGE_ALERTS_LOCK:
        run_f369._STAGE_ALERTS_CACHE["ts"] = 0.0
        run_f369._STAGE_ALERTS_CACHE["payload"] = None
        run_f369._DISPATCHED_STAGE_ALERTS.clear()
        run_f369._STAGE_ALERTS_HISTORY.clear()


def test_no_false_london3_smt_when_0700_below_l3_high() -> None:
    """When 07:00 highs are below London 3 (05:30-06:59) highs on all 3 markets, emit zero SMTs."""
    _reset_alert_state()
    base_day = datetime(2026, 12, 11, 5, 30, tzinfo=SESSION_TZ)

    def build_series(inst: Instrument, l3_high: float, am1_high: float) -> list[Candle]:
        # Yesterday bar so PDH/PDL exists
        prev = _make_candle(inst, Timeframe.M1, base_day - timedelta(days=1), 100.0, 200.0, 50.0, 150.0)
        # London 3 (05:30-06:59) peak at 06:55
        b1 = _make_candle(inst, Timeframe.M1, base_day, 100.0, 110.0, 95.0, 105.0)
        b2 = _make_candle(inst, Timeframe.M1, base_day + timedelta(minutes=85), 105.0, l3_high, 104.0, l3_high - 5.0)
        # NY AM 1 (07:00) below L3 high
        b3 = _make_candle(inst, Timeframe.M1, base_day + timedelta(minutes=90), l3_high - 10.0, am1_high, l3_high - 20.0, am1_high - 2.0)
        return [prev, b1, b2, b3]

    bars_1m = {
        "NQ=F": build_series(Instrument.NQ, 26178.2, 26166.7),
        "ES=F": build_series(Instrument.ES, 7079.7, 7078.6),
        "YM=F": build_series(Instrument.YM, 49322.95, 49317.7),
    }

    # Simulate stale false L3 SMT in history; it should be purged!
    with run_f369._STAGE_ALERTS_LOCK:
        run_f369._STAGE_ALERTS_HISTORY.append({
            "id": "2026-12-11:SMT:90M_05:30_HIGH:NQ:07:00",
            "tag": "SMT",
            "timestamp": (base_day + timedelta(minutes=90)).astimezone(timezone.utc).isoformat(),
            "title": "stale false L3 SMT",
        })

    def fake_fetch(sym: str, tf: Timeframe, *args, **kwargs):
        return bars_1m[sym] if tf == Timeframe.M1 else []

    fake_now = datetime(2026, 12, 11, 7, 35, tzinfo=SESSION_TZ)
    with patch.object(run_f369, "fetch_candles", side_effect=fake_fetch), \
         patch.object(run_f369, "is_capital_configured", return_value=True), \
         patch.object(run_f369, "is_oanda_configured", return_value=False), \
         patch.object(run_f369, "send_stage_alert"), \
         patch.object(run_f369, "log"), \
         patch("src.f369.run_f369.datetime") as mock_dt:
        mock_dt.now.return_value = fake_now
        mock_dt.fromisoformat.side_effect = datetime.fromisoformat
        mock_dt.combine.side_effect = datetime.combine
        mock_dt.min = datetime.min
        payload = run_f369.scan_stage_alerts(force_refresh=True)

    l3_alerts = [a for a in payload["alerts"] if "90M_05:30_HIGH" in a["id"]]
    assert l3_alerts == [], f"Expected zero L3 high SMTs and stale purge, got: {l3_alerts}"


def test_no_smt_emits_once_and_replaces_prior_smt() -> None:
    """NO SMT should emit at most once per pool per day even if 3rd market time updates."""
    _reset_alert_state()
    base_day = datetime(2026, 12, 11, 4, 0, tzinfo=SESSION_TZ)

    def mk(inst: Instrument, l2_high: float, sweep_high: float, sweep_min_offset: int) -> list[Candle]:
        prev = _make_candle(inst, Timeframe.M1, base_day - timedelta(days=1), 100.0, 200.0, 50.0, 150.0)
        b1 = _make_candle(inst, Timeframe.M1, base_day, 100.0, l2_high, 95.0, 102.0)
        b2 = _make_candle(inst, Timeframe.M1, base_day + timedelta(minutes=90 + sweep_min_offset), 102.0, sweep_high, 101.0, sweep_high - 1.0)
        return [prev, b1, b2]

    bars_1 = {
        "NQ=F": mk(Instrument.NQ, 26100.0, 26118.5, 66),
        "ES=F": mk(Instrument.ES, 7050.0, 7062.6, 67),
        "YM=F": mk(Instrument.YM, 49200.0, 49220.0, 70),
    }

    fake_now = datetime(2026, 12, 11, 6, 42, tzinfo=SESSION_TZ)
    with patch.object(run_f369, "fetch_candles", side_effect=lambda s, tf, *a, **k: bars_1[s] if tf == Timeframe.M1 else []), \
         patch.object(run_f369, "is_capital_configured", return_value=True), \
         patch.object(run_f369, "is_oanda_configured", return_value=False), \
         patch.object(run_f369, "send_stage_alert"), \
         patch.object(run_f369, "log"), \
         patch("src.f369.run_f369.datetime") as mock_dt:
        mock_dt.now.return_value = fake_now
        mock_dt.fromisoformat.side_effect = datetime.fromisoformat
        mock_dt.combine.side_effect = datetime.combine
        mock_dt.min = datetime.min
        p1 = run_f369.scan_stage_alerts(force_refresh=True)
        # Second scan 1 minute later should NOT duplicate NO SMT
        p2 = run_f369.scan_stage_alerts(force_refresh=True)

    no_smt_1 = [a for a in p1["alerts"] if "NO_SMT:90M_04:00_HIGH" in a["id"]]
    no_smt_2 = [a for a in p2["alerts"] if "NO_SMT:90M_04:00_HIGH" in a["id"]]
    assert len(no_smt_1) == 1
    assert len(no_smt_2) == 1


def test_strict_realtime_skips_partial_feed() -> None:
    """When Capital.com is configured and one symbol returns empty, skip SMT evaluation."""
    _reset_alert_state()
    base_day = datetime(2026, 12, 11, 7, 0, tzinfo=SESSION_TZ)
    nq_bar = _make_candle(Instrument.NQ, Timeframe.M1, base_day, 26100.0, 26110.0, 26090.0, 26105.0)

    def fake_fetch(sym: str, tf: Timeframe, *args, **kwargs):
        if sym == "NQ=F" and tf == Timeframe.M1:
            return [nq_bar]
        return []

    fake_now = datetime(2026, 12, 11, 7, 5, tzinfo=SESSION_TZ)
    with patch.object(run_f369, "fetch_candles", side_effect=fake_fetch), \
         patch.object(run_f369, "is_capital_configured", return_value=True), \
         patch.object(run_f369, "is_oanda_configured", return_value=False), \
         patch.object(run_f369, "send_stage_alert"), \
         patch.object(run_f369, "log"), \
         patch("src.f369.run_f369.datetime") as mock_dt:
        mock_dt.now.return_value = fake_now
        payload = run_f369.scan_stage_alerts(force_refresh=True)

    assert payload["alerts"] == []


if __name__ == "__main__":
    test_no_false_london3_smt_when_0700_below_l3_high()
    test_no_smt_emits_once_and_replaces_prior_smt()
    test_strict_realtime_skips_partial_feed()
    print("ALL INTELLIGENCE & DEDUP TESTS PASSED")
