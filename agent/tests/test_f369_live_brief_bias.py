"""Regression tests for LiveAgent readiness brief: cache refresh & Daily/1H/15m bias rules."""

from __future__ import annotations

from datetime import datetime, timezone
from unittest.mock import patch
from zoneinfo import ZoneInfo

from src.f369.agents.live import LiveAgent
from src.f369.models import Candle, Instrument, Timeframe
from src.f369.sync import synchronizer

NY = ZoneInfo("America/New_York")


def _mk(inst: Instrument, tf: Timeframe, ts_ny: datetime, o: float, h: float, l: float, c: float) -> Candle:
    return Candle(
        instrument=inst,
        timeframe=tf,
        timestamp=ts_ny.astimezone(timezone.utc),
        open=o,
        high=h,
        low=l,
        close=c,
        volume=100.0,
    )


def _build_map(
    day1: datetime,
    day2_prev: datetime,
    day2: datetime,
    *,
    nq_low: float,
    es_low: float,
    ym_low: float,
    nq_high: float = 26950.0,
    es_high: float = 7260.0,
    ym_high: float = 50750.0,
):
    return {
        ("NQ=F", Timeframe.D1): [
            _mk(Instrument.NQ, Timeframe.D1, day1, 26692.75, 27058.0, 26310.0, 26884.25),
            _mk(Instrument.NQ, Timeframe.D1, day2, 26884.25, nq_high, nq_low, nq_low + 30.0),
        ],
        ("NQ=F", Timeframe.H1): [
            _mk(Instrument.NQ, Timeframe.H1, day1, 26692.75, 27058.0, 26310.0, 26884.25),
            _mk(Instrument.NQ, Timeframe.H1, day2_prev, 26090.25, 26100.0, nq_low, 26003.50),
            _mk(Instrument.NQ, Timeframe.H1, day2, 26003.50, 26010.0, nq_low, 25988.75),
        ],
        ("NQ=F", Timeframe.M15): [
            _mk(Instrument.NQ, Timeframe.M15, day1, 26692.75, 27058.0, 26310.0, 26884.25),
            _mk(Instrument.M15 if False else Instrument.NQ, Timeframe.M15, day2_prev, 26126.75, nq_high, nq_low, 26003.50),
            _mk(Instrument.NQ, Timeframe.M15, day2, 26003.50, 26010.0, nq_low, 25988.75),
        ],
        ("ES=F", Timeframe.D1): [
            _mk(Instrument.ES, Timeframe.D1, day1, 7200.0, 7302.0, 7136.5, 7250.0),
            _mk(Instrument.ES, Timeframe.D1, day2, 7250.0, es_high, es_low, es_low + 10.0),
        ],
        ("ES=F", Timeframe.H1): [
            _mk(Instrument.ES, Timeframe.H1, day1, 7200.0, 7302.0, 7136.5, 7250.0),
            _mk(Instrument.ES, Timeframe.H1, day2_prev, 7080.0, es_high, es_low, 7048.75),
            _mk(Instrument.ES, Timeframe.H1, day2, 7048.75, 7055.0, es_low, 7048.75),
        ],
        ("ES=F", Timeframe.M15): [
            _mk(Instrument.ES, Timeframe.M15, day1, 7200.0, 7302.0, 7136.5, 7250.0),
            _mk(Instrument.ES, Timeframe.M15, day2_prev, 7080.0, es_high, es_low, 7048.75),
            _mk(Instrument.ES, Timeframe.M15, day2, 7048.75, 7055.0, es_low, 7048.75),
        ],
        ("YM=F", Timeframe.D1): [
            _mk(Instrument.YM, Timeframe.D1, day1, 50500.0, 51031.0, 50185.0, 50700.0),
            _mk(Instrument.YM, Timeframe.D1, day2, 50700.0, ym_high, ym_low, ym_low + 40.0),
        ],
        ("YM=F", Timeframe.H1): [
            _mk(Instrument.YM, Timeframe.H1, day1, 50500.0, 51031.0, 50185.0, 50700.0),
            _mk(Instrument.YM, Timeframe.H1, day2_prev, 49300.0, ym_high, ym_low, 49147.0),
            _mk(Instrument.YM, Timeframe.H1, day2, 49147.0, 49160.0, ym_low, 49147.0),
        ],
        ("YM=F", Timeframe.M15): [
            _mk(Instrument.YM, Timeframe.M15, day1, 50500.0, 51031.0, 50185.0, 50700.0),
            _mk(Instrument.YM, Timeframe.M15, day2_prev, 49300.0, ym_high, ym_low, 49147.0),
            _mk(Instrument.YM, Timeframe.M15, day2, 49147.0, 49160.0, ym_low, 49147.0),
        ],
    }


def test_all_three_sweep_pdl_no_smt_forces_bearish_daily_even_after_bullish_prev_day():
    day1 = datetime(2026, 12, 9, 10, 0, tzinfo=NY)
    day2_prev = datetime(2026, 12, 10, 15, 0, tzinfo=NY)
    day2 = datetime(2026, 12, 10, 16, 0, tzinfo=NY)

    # Seed stale untouched candles first to ensure force_refresh overwrites them.
    stale = _build_map(day1, day2_prev, day2, nq_low=26550.0, es_low=7160.0, ym_low=49900.0)
    synchronizer.nq_candles = {Timeframe.D1: stale[("NQ=F", Timeframe.D1)], Timeframe.H1: stale[("NQ=F", Timeframe.H1)], Timeframe.M15: stale[("NQ=F", Timeframe.M15)]}
    synchronizer.es_candles = {Timeframe.D1: stale[("ES=F", Timeframe.D1)], Timeframe.H1: stale[("ES=F", Timeframe.H1)], Timeframe.M15: stale[("ES=F", Timeframe.M15)]}
    synchronizer.ym_candles = {Timeframe.D1: stale[("YM=F", Timeframe.D1)], Timeframe.H1: stale[("YM=F", Timeframe.H1)], Timeframe.M15: stale[("YM=F", Timeframe.M15)]}

    fresh = _build_map(day1, day2_prev, day2, nq_low=25950.0, es_low=7030.0, ym_low=49100.0)
    agent = LiveAgent()
    with patch("src.f369.run_f369.fetch_candles", side_effect=lambda sym, tf: fresh[(sym, tf)]):
        brief = agent.get_readiness_brief(now_utc=day2.astimezone(timezone.utc), symbol="NQ=F", force_refresh=True)

    assert brief["pdh_pdl_sweeps"]["pdl_smt"] is False
    assert set(brief["pdh_pdl_sweeps"]["pdl_taken_by"]) == {"NAS100 (NQ)", "US500 (ES)", "US30 (YM)"}
    assert brief["bias_stack"] == {"daily": "bearish", "1h": "bearish", "15m": "bearish"}


def test_pdl_smt_active_turns_daily_bullish():
    day1 = datetime(2026, 12, 9, 10, 0, tzinfo=NY)
    day2_prev = datetime(2026, 12, 10, 15, 0, tzinfo=NY)
    day2 = datetime(2026, 12, 10, 16, 0, tzinfo=NY)

    # Only YM sweeps PDL (49100 < 50185); NQ and ES hold above PDL.
    fresh = _build_map(day1, day2_prev, day2, nq_low=26400.0, es_low=7150.0, ym_low=49100.0)
    agent = LiveAgent()
    with patch("src.f369.run_f369.fetch_candles", side_effect=lambda sym, tf: fresh[(sym, tf)]):
        brief = agent.get_readiness_brief(now_utc=day2.astimezone(timezone.utc), symbol="NQ=F", force_refresh=True)

    assert brief["pdh_pdl_sweeps"]["pdl_smt"] is True
    assert brief["bias_stack"]["daily"] == "bullish"


def test_pdh_smt_active_turns_daily_bearish_and_all_three_pdh_turns_bullish():
    day1 = datetime(2026, 12, 9, 10, 0, tzinfo=NY)
    day2_prev = datetime(2026, 12, 10, 15, 0, tzinfo=NY)
    day2 = datetime(2026, 12, 10, 16, 0, tzinfo=NY)

    # Only NQ sweeps PDH (27100 > 27058); ES and YM hold below PDH -> Bearish PDH SMT.
    smt_pdh = _build_map(
        day1, day2_prev, day2,
        nq_low=26500.0, es_low=7160.0, ym_low=50300.0,
        nq_high=27100.0, es_high=7290.0, ym_high=50900.0,
    )
    agent = LiveAgent()
    with patch("src.f369.run_f369.fetch_candles", side_effect=lambda sym, tf: smt_pdh[(sym, tf)]):
        brief = agent.get_readiness_brief(now_utc=day2.astimezone(timezone.utc), symbol="NQ=F", force_refresh=True)

    assert brief["pdh_pdl_sweeps"]["pdh_smt"] is True
    assert brief["bias_stack"]["daily"] == "bearish"

    # All 3 sweep PDH with no SMT -> Bullish Daily orderflow.
    all_pdh = _build_map(
        day1, day2_prev, day2,
        nq_low=26500.0, es_low=7160.0, ym_low=50300.0,
        nq_high=27100.0, es_high=7320.0, ym_high=51100.0,
    )
    with patch("src.f369.run_f369.fetch_candles", side_effect=lambda sym, tf: all_pdh[(sym, tf)]):
        brief2 = agent.get_readiness_brief(now_utc=day2.astimezone(timezone.utc), symbol="NQ=F", force_refresh=True)

    assert brief2["pdh_pdl_sweeps"]["pdh_smt"] is False
    assert brief2["bias_stack"]["daily"] == "bullish"
