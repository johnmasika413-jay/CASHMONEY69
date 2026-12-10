"""Backtest Agent — Chart Vision + Historical Date Replay.

Reuses the exact deterministic detection engine (SMT -> SMR -> CISD -> FVG/iFVG)
across NAS100 (NQ=F), US500 (ES=F), and US30 (YM=F).

Supports:
  1. Continuous tick() validation against synchronized candles.
  2. replay_date(target_date, image_path=None, csv_dir=None):
     - Optionally reads an uploaded chart image (if a vision model / path is provided)
     - Loads historical Daily, 1H, 15m, and 1m OHLCV data for NQ, ES, YM via
       free yfinance feeds (recent days) or local CSV/MT5 exports (older dates)
     - Replays London, NY AM, and NY PM 90-minute cycles (plus Asia single block)
       using CashMoney rules down to 1m SMT -> SMR -> CISD body-close confirmation
     - Outputs the highest-probability trade setup of that day.
"""

from __future__ import annotations

import csv
import os
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from ..bus import MessageBus
from ..config import SESSION_TZ
from ..cycle_delivery import compute_90m_cycle_levels, compute_session_levels
from ..detection import detect_cisd, detect_fvg, detect_smr, detect_smt
from ..models import Candle, Instrument, Timeframe
from ..sync import synchronizer
from .base import BaseAgent


class BacktestAgent(BaseAgent):
    def __init__(self, bus: Optional[MessageBus] = None) -> None:
        super().__init__("backtest_agent", bus)

    async def tick(self) -> None:
        self.refresh_context()
        await self._run_backtest()

    async def _run_backtest(self) -> None:
        nq = synchronizer.nq_candles.get(Timeframe.M1, [])
        es = synchronizer.es_candles.get(Timeframe.M1, [])
        ym = synchronizer.ym_candles.get(Timeframe.M1, [])
        if len(nq) < 50 or len(es) < 50:
            return

        smt = detect_smt(nq[-50:], es[-50:], ym[-50:] if len(ym) >= 50 else None)
        smr = detect_smr(nq[-50:], es[-50:])
        fvg = detect_fvg(nq[-20:])

        signals_detected = sum(
            1
            for s in (smt, smr, fvg)
            if getattr(s, "confirmed", False)
        )

        metrics = {
            "window_candles": len(nq),
            "smt_confirmed": smt.confirmed,
            "smr_confirmed": smr.confirmed,
            "fvg_confirmed": fvg.confirmed,
            "signals_detected": signals_detected,
            "smr_divergence": smr.divergence,
            "fvg_type": fvg.fvg_type,
        }

        await self.publish(
            "backtest.result",
            {"metrics": metrics, "detector": "deterministic", "symbols": ["NQ", "ES", "YM"]},
        )

    def _load_csv_candles(
        self, csv_path: str, instrument: Instrument, timeframe: Timeframe
    ) -> List[Candle]:
        """Load OHLCV candles from a local CSV / MT5 export."""
        candles: List[Candle] = []
        if not os.path.isfile(csv_path):
            return candles
        with open(csv_path, "r", encoding="utf-8") as fh:
            reader = csv.DictReader(fh)
            for row in reader:
                ts_raw = row.get("timestamp") or row.get("time") or row.get("Date") or ""
                if not ts_raw:
                    continue
                try:
                    dt = datetime.fromisoformat(ts_raw.replace("Z", "+00:00"))
                    if dt.tzinfo is None:
                        dt = dt.replace(tzinfo=SESSION_TZ)
                    dt_utc = dt.astimezone(timezone.utc)
                    candles.append(
                        Candle(
                            instrument=instrument,
                            timeframe=timeframe,
                            timestamp=dt_utc,
                            open=float(row.get("open") or row.get("Open") or 0.0),
                            high=float(row.get("high") or row.get("High") or 0.0),
                            low=float(row.get("low") or row.get("Low") or 0.0),
                            close=float(row.get("close") or row.get("Close") or 0.0),
                            volume=float(row.get("volume") or row.get("Volume") or 0.0),
                        )
                    )
                except Exception:
                    continue
        candles.sort(key=lambda c: c.timestamp)
        return candles

    def replay_date(
        self,
        target_date: str,
        image_path: Optional[str] = None,
        csv_dir: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Replay a specific date (YYYY-MM-DD) cycle-by-cycle using CashMoney rules.

        Args:
            target_date: Date string in YYYY-MM-DD (America/New_York).
            image_path: Optional path to uploaded chart image for multimodal context.
            csv_dir: Optional directory containing MT5/CSV exports (e.g. NQ_1m.csv).
        """
        from ..run_f369 import fetch_candles

        ny_date = datetime.strptime(target_date, "%Y-%m-%d").date()
        start_ny = datetime.combine(ny_date - timedelta(days=1), datetime.min.time(), tzinfo=SESSION_TZ)
        end_ny = datetime.combine(ny_date + timedelta(days=1), datetime.min.time(), tzinfo=SESSION_TZ)
        start_utc = start_ny.astimezone(timezone.utc)
        end_utc = end_ny.astimezone(timezone.utc)

        data: Dict[str, Dict[str, List[Candle]]] = {"NQ": {}, "ES": {}, "YM": {}}
        sym_map = {"NQ": ("NQ=F", Instrument.NQ), "ES": ("ES=F", Instrument.ES), "YM": ("YM=F", Instrument.YM)}

        for key, (yf_sym, inst) in sym_map.items():
            for tf in (Timeframe.D1, Timeframe.H1, Timeframe.M15, Timeframe.M1):
                loaded: List[Candle] = []
                if csv_dir:
                    candidate = os.path.join(csv_dir, f"{key}_{tf.value}.csv")
                    loaded = self._load_csv_candles(candidate, inst, tf)
                if not loaded:
                    loaded = fetch_candles(yf_sym, tf, start_utc, end_utc)
                if tf != Timeframe.D1:
                    loaded = [c for c in loaded if c.ny_timestamp().date() in (ny_date, ny_date - timedelta(days=1))]
                data[key][tf.value] = loaded

        nq_15m = data["NQ"]["15m"]
        nq_1m = data["NQ"]["1m"]
        es_1m = data["ES"]["1m"]
        ym_1m = data["YM"]["1m"]

        session_levels = compute_session_levels(nq_15m or nq_1m, ny_date)
        cycles_90m = compute_90m_cycle_levels(nq_15m or nq_1m, ny_date)

        # Evaluate deterministic 1m setups across the target date
        day_nq_1m = [c for c in nq_1m if c.ny_timestamp().date() == ny_date]
        day_es_1m = [c for c in es_1m if c.ny_timestamp().date() == ny_date]
        day_ym_1m = [c for c in ym_1m if c.ny_timestamp().date() == ny_date]

        best_setup: Optional[Dict[str, Any]] = None
        if len(day_nq_1m) >= 10 and len(day_es_1m) >= 10:
            # Sliding scan across 1m bars for highest-confluence SMT -> SMR -> CISD -> FVG
            for i in range(10, len(day_nq_1m)):
                w_nq = day_nq_1m[max(0, i - 30) : i + 1]
                ts = w_nq[-1].timestamp
                w_es = [c for c in day_es_1m if c.timestamp <= ts][-31:]
                w_ym = [c for c in day_ym_1m if c.timestamp <= ts][-31:]
                if len(w_es) < 2:
                    continue
                smt = detect_smt(w_nq, w_es, w_ym or None)
                smr = detect_smr(w_nq, w_es)
                cisd = detect_cisd(w_nq, w_nq[-2], w_nq[-1])
                fvg = detect_fvg(w_nq)
                score = int(smt.confirmed) + int(smr.confirmed) + int(cisd.confirmed) + int(fvg.confirmed)
                candidate_setup = {
                    "timestamp_ny": w_nq[-1].ny_timestamp().isoformat(),
                    "score": score,
                    "smt": {"confirmed": smt.confirmed, "direction": smt.direction, "criteria": smt.criteria},
                    "smr": {"confirmed": smr.confirmed, "divergence": smr.divergence, "criteria": smr.criteria},
                    "cisd": {"confirmed": cisd.confirmed, "criteria": cisd.criteria},
                    "fvg": {"confirmed": fvg.confirmed, "type": fvg.fvg_type, "top": fvg.top, "bottom": fvg.bottom},
                }
                if best_setup is None or score > best_setup["score"]:
                    best_setup = candidate_setup
                    if score == 4:
                        break

        vision_note = (
            f"Chart image attached at {image_path}; deterministic OHLCV replay prioritized."
            if image_path
            else "No chart image attached; pure deterministic OHLCV replay."
        )

        return {
            "target_date": target_date,
            "vision_context": vision_note,
            "bars_loaded": {
                k: {tf: len(v) for tf, v in tfs.items()}
                for k, tfs in data.items()
            },
            "session_levels": session_levels,
            "cycles_90m": cycles_90m,
            "highest_probability_setup": best_setup,
        }

    def describe(self) -> Dict[str, Any]:
        return {
            "agent_id": self.agent_id,
            "name": "Backtest Agent",
            "role": "backtesting",
            "responsibility": (
                "Chart Vision + Historical Date Replay: replay Daily->1H->15m->1m across "
                "NAS100, US500, US30 cycle-by-cycle and output the highest-probability setup."
            ),
            "output": "BacktestResult -> Central Engine -> Data Analysis Agent",
            "enabled": self.enabled,
        }
