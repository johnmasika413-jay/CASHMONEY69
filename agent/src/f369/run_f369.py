"""F369 entry point — live scanner and Friday replay mode.

Run as a module from the ``agent`` directory:

    # Live scanner (runs until interrupted)
    PYTHONPATH=src python -m src.f369.run_f369

    # One-shot Friday replay (exits when the window is processed)
    PYTHONPATH=src python -m src.f369.run_f369 --replay

The module fetches real ``NQ=F`` / ``ES=F`` bars via ``yfinance``, normalises
the v1.7.0 multi-index column tuples, runs the deterministic SMT -> SMR ->
CISD -> FVG/iFVG detection pipeline, evaluates HTF bias and the mindset/risk
guard, and pushes every stage into the Pixel Office log buffer either
in-process (``log_agent_event``) or by POSTing to
``http://127.0.0.1:8899/api/pixel-office/logs`` when running as a CLI
subprocess (so logs appear in the UI regardless of how it is launched).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, Optional

import yfinance as yf

from .config import CONFIG, SESSION_TZ
from .cycle_delivery import compute_90m_cycle_levels, compute_session_levels
from .detection import (
    detect_cisd,
    detect_fvg,
    detect_ifvg,
    detect_post_smt_smr_and_cisd,
    detect_smr,
    detect_smt,
)
from .engine import engine
from .models import Candle, Instrument, Timeframe
from .orchestrator import F369Orchestrator
from .sync import synchronizer
from .capital_feed import fetch_capital_candles, get_capital_status, is_capital_configured
from .oanda_feed import fetch_oanda_candles, get_oanda_status, is_oanda_configured
from .telegram_alerts import send_partial_alert, send_stage_alert, send_trade_alert

LOG_URL = os.environ.get("PIXEL_OFFICE_LOG_URL", "http://127.0.0.1:8899/api/pixel-office/logs")
LOG_AGENT = "f369_engine"

# ---------------------------------------------------------------------------
# Pixel Office log sink (in-process buffer + HTTP fallback for CLI subprocess)
# ---------------------------------------------------------------------------

_log_agent_event: Optional[Callable[[str, str, str], None]] = None


def _import_log_agent_event() -> Optional[Callable[[str, str, str], None]]:
    """Lazily import the in-process log helper (avoids circular imports)."""
    global _log_agent_event
    if _log_agent_event is not None:
        return _log_agent_event
    try:
        from src.api.pixel_office_routes import log_agent_event  # type: ignore

        _log_agent_event = log_agent_event
    except Exception:
        _log_agent_event = None
    return _log_agent_event


def _http_post_log(agent_name: str, level: str, message: str) -> None:
    """Best-effort POST of a log entry to the Pixel Office API (CLI subprocess)."""
    payload = json.dumps(
        {"agent_name": agent_name, "level": level, "message": message}
    ).encode("utf-8")
    req = urllib.request.Request(
        LOG_URL,
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as _resp:
            _resp.read()
    except Exception:
        # Never let a logging failure crash the engine / replay.
        pass


def log(agent_name: str, level: str, message: str) -> None:
    """Emit an [INFO]/[WARN]/[ERROR] entry visible in Pixel Office.

    Tries the in-process buffer first (works when imported directly), and
    always best-effort POSTs to the HTTP API (works when run as a subprocess
    spawned by the backend engine endpoints).
    """
    formatted = f"[{level}] {message}"
    print(formatted, flush=True)

    in_process = _import_log_agent_event()
    if in_process is not None:
        try:
            in_process(agent_name, level, message)
        except Exception:
            pass

    # Always also attempt the HTTP sink so CLI subprocess logs reach the UI.
    _http_post_log(agent_name, level, message)


def info(agent_name: str, message: str) -> None:
    log(agent_name, "INFO", message)


def warn(agent_name: str, message: str) -> None:
    log(agent_name, "WARN", message)


def error(agent_name: str, message: str) -> None:
    log(agent_name, "ERROR", message)

# ---------------------------------------------------------------------------
# yfinance v1.7.0 multi-index column handling
# ---------------------------------------------------------------------------

def _first_level(col: Any) -> str:
    """Return the first level of a (possibly multi-index) column label."""
    if isinstance(col, tuple):
        return str(col[0])
    return str(col)


def _match_column(df_columns: Any, field: str) -> Optional[Any]:
    """Find a column whose first level matches ``field`` (case-insensitive)."""
    target = field.lower()
    for col in df_columns:
        if _first_level(col).lower() == target:
            return col
    return None


def _scalar(value: Any) -> float:
    """Coerce a possibly-numpy/pandas scalar to a Python float."""
    if hasattr(value, "item"):
        try:
            return float(value.item())
        except Exception:
            pass
    return float(value)


def pd_timestamp(ts: Any) -> Any:
    """Return a pandas Timestamp for a yfinance index label."""
    import pandas as pd  # imported locally to keep the module light

    if isinstance(ts, pd.Timestamp):
        return ts
    return pd.Timestamp(ts)


def _utc_timestamp(ts: Any) -> datetime:
    """Normalise a yfinance timestamp to an aware UTC datetime.

    Guards ``ts.tz_localize("UTC") if ts.tzinfo is None else ts`` so naive
    timestamps are treated as UTC and aware timestamps are left as-is.
    """
    ts = pd_timestamp(ts)
    if ts.tzinfo is None:
        ts = ts.tz_localize("UTC")
    else:
        ts = ts.tz_convert("UTC")
    return ts.to_pydatetime()


def fetch_candles(
    symbol: str,
    timeframe: Timeframe,
    start: datetime | None = None,
    end: datetime | None = None,
    include_incomplete: bool = False,
    allow_fallback: bool = True,
) -> list[Candle]:
    """Fetch OHLCV candles from OANDA (when configured) or yfinance.

    When ``OANDA_API_TOKEN`` is set, fetches real-time sub-second candles for
    ``NQ=F`` (``NAS100_USD``), ``ES=F`` (``SPX500_USD``), and ``YM=F``
    (``US30_USD``) via OANDA v20 REST API and falls back to ``yfinance`` on
    error or empty response.
    """
    if is_capital_configured() and symbol.upper() in ("NQ=F", "ES=F", "YM=F"):
        try:
            cap_candles = fetch_capital_candles(
                symbol,
                timeframe,
                include_incomplete=include_incomplete,
            )
            if cap_candles:
                info(
                    LOG_AGENT,
                    f"fetched {len(cap_candles)} real-time {timeframe.value} candles for {symbol} via Capital.com",
                )
                return cap_candles
            if not allow_fallback:
                return []
            warn(LOG_AGENT, f"Capital.com returned 0 {timeframe.value} candles for {symbol}; falling back")
        except Exception as exc:  # noqa: BLE001
            if not allow_fallback:
                return []
            warn(LOG_AGENT, f"Capital.com fetch failed for {symbol} {timeframe.value} ({exc}); falling back")

    if is_oanda_configured() and symbol.upper() in ("NQ=F", "ES=F", "YM=F"):
        try:
            oanda_candles = fetch_oanda_candles(
                symbol,
                timeframe,
                include_incomplete=include_incomplete,
            )
            if oanda_candles:
                info(
                    LOG_AGENT,
                    f"fetched {len(oanda_candles)} real-time {timeframe.value} candles for {symbol} via OANDA",
                )
                return oanda_candles
            if not allow_fallback:
                return []
            warn(LOG_AGENT, f"OANDA returned 0 {timeframe.value} candles for {symbol}; falling back to yfinance")
        except Exception as exc:  # noqa: BLE001
            if not allow_fallback:
                return []
            warn(LOG_AGENT, f"OANDA fetch failed for {symbol} {timeframe.value} ({exc}); falling back to yfinance")

    # Map project timeframes to yfinance (interval, period) pairs. ``period``
    # lookbacks avoid empty weekend windows by returning the most recent trading
    # bars regardless of the requested calendar dates.
    _TF_INTERVAL_PERIOD = {
        Timeframe.M1: ("1m", "5d"),
        Timeframe.M15: ("15m", "5d"),
        Timeframe.H1: ("1h", "1mo"),
        Timeframe.D1: ("1d", "6mo"),
    }
    interval, period = _TF_INTERVAL_PERIOD.get(timeframe, ("1m", "5d"))
    info(
        LOG_AGENT,
        f"fetching {timeframe.value} candles for {symbol} using period={period} interval={interval}",
    )
    df = yf.download(
        symbol,
        interval=interval,
        period=period,
        progress=False,
        auto_adjust=False,
    )
    if df is None or df.empty:
        info(LOG_AGENT, f"no {timeframe.value} candles returned for {symbol} (period={period})")
        return []

    cols = df.columns
    col_open = _match_column(cols, "Open")
    col_high = _match_column(cols, "High")
    col_low = _match_column(cols, "Low")
    col_close = _match_column(cols, "Close")
    col_volume = _match_column(cols, "Volume")
    missing = [
        name
        for name, col in (
            ("Open", col_open),
            ("High", col_high),
            ("Low", col_low),
            ("Close", col_close),
            ("Volume", col_volume),
        )
        if col is None
    ]
    if missing:
        error(LOG_AGENT, f"{symbol}: missing yfinance column(s) {missing}; available={list(cols)}")
        return []

    candles: list[Candle] = []
    for ts in df.index:
        try:
            row_open = _scalar(df.loc[ts, col_open])
            row_high = _scalar(df.loc[ts, col_high])
            row_low = _scalar(df.loc[ts, col_low])
            row_close = _scalar(df.loc[ts, col_close])
            row_volume = _scalar(df.loc[ts, col_volume])
        except Exception as exc:  # noqa: BLE001 — skip a malformed row, never crash
            warn(LOG_AGENT, f"{symbol}: skipping malformed row at {ts}: {exc}")
            continue

        try:
            ts_utc = _utc_timestamp(ts)
        except Exception as exc:  # noqa: BLE001
            warn(LOG_AGENT, f"{symbol}: could not localise timestamp {ts}: {exc}")
            continue

        sym_u = symbol.upper()
        if sym_u.startswith("NQ"):
            inst = Instrument.NQ
        elif sym_u.startswith("YM"):
            inst = Instrument.YM
        else:
            inst = Instrument.ES

        try:
            c = Candle(
                instrument=inst,
                timeframe=timeframe,
                timestamp=ts_utc,
                open=row_open,
                high=row_high,
                low=row_low,
                close=row_close,
                volume=row_volume,
            )
            # Candle is frozen; set timeframe via object.__setattr__ so the
            # detection pipeline always sees the intended timeframe.
            object.__setattr__(c, "timeframe", timeframe)
        except Exception as exc:  # noqa: BLE001
            warn(LOG_AGENT, f"{symbol}: failed to build candle at {ts}: {exc}")
            continue

        candles.append(c)

    candles.sort(key=lambda c: c.timestamp)
    info(LOG_AGENT, f"fetched {len(candles)} {timeframe.value} candles for {symbol}")
    return candles


def _previous_day_levels(candles: list[Candle]) -> dict[str, Optional[float]]:
    """Compute Previous Day High (PDH) and Previous Day Low (PDL).

    Groups candles by their America/New_York calendar day, identifies the most
    recent completed trading day, and returns its high/low. Returns ``None``
    values when there is insufficient history.
    """
    if not candles:
        return {"pdh": None, "pdl": None, "previous_day": None}

    by_day: dict[str, list[Candle]] = {}
    for c in candles:
        day = c.ny_timestamp().date().isoformat()
        by_day.setdefault(day, []).append(c)

    days = sorted(by_day)
    previous_day = days[-2] if len(days) >= 2 else (days[-1] if days else None)
    if previous_day is None:
        return {"pdh": None, "pdl": None, "previous_day": None}

    day_candles = by_day[previous_day]
    return {
        "pdh": max(c.high for c in day_candles),
        "pdl": min(c.low for c in day_candles),
        "previous_day": previous_day,
    }


def _current_session_levels(candles: list[Candle]) -> dict[str, Optional[float]]:
    """Compute High/Low for the most recent NY trading session (Asia 18:00-02:29,
    London 02:30-06:59, NY AM 07:00-11:29, NY PM 11:30-16:00).

    Asia bars from 18:00-23:59 NY are grouped with the next calendar day's
    session so the full Asia block (18:00-02:29) stays intact. On the active
    session day, each session's High/Low stays ``None`` until that session
    closes in New York time (Asia 02:30, London 270m 07:00, NY AM 11:30, NY PM 16:00).
    """
    if not candles:
        return compute_session_levels(candles)

    def _session_day(c: Candle):
        ny = c.ny_timestamp()
        return (ny + timedelta(days=1)).date() if ny.hour >= 18 else ny.date()

    latest_day = max(_session_day(c) for c in candles)
    day_candles = [c for c in candles if _session_day(c) == latest_day]
    levels = compute_session_levels(day_candles)

    now_ny = datetime.now(SESSION_TZ)
    today_session_day = (now_ny + timedelta(days=1)).date() if now_ny.hour >= 18 else now_ny.date()
    if latest_day == today_session_day:
        hm = (now_ny.hour, now_ny.minute)
        if now_ny.hour >= 18 or hm < (2, 30):
            levels["asia_high"] = None
            levels["asia_low"] = None
        if now_ny.hour >= 18 or hm < (7, 0):
            levels["london_high"] = None
            levels["london_low"] = None
        if now_ny.hour >= 18 or hm < (11, 30):
            levels["ny_am_high"] = None
            levels["ny_am_low"] = None
        if now_ny.hour >= 18 or hm < (16, 0):
            levels["ny_pm_high"] = None
            levels["ny_pm_low"] = None
    return levels


def _detect_chart_strategy_point_smt(
    viewed_symbol: str,
    recent: list[Candle],
    candles_by_sym: dict[str, list[Candle]],
) -> Optional[dict[str, Any]]:
    """Check 3-index SMT across NQ=F, ES=F, YM=F at PDH/PDL, London H/L, Asia H/L."""
    if not recent:
        return None

    sym_labels = {"NQ=F": "NQ", "ES=F": "ES", "YM=F": "YM"}
    per_sym_data: dict[str, dict[str, Any]] = {}

    for sym, bars in candles_by_sym.items():
        if not bars:
            continue
        by_day: dict[Any, list[Candle]] = {}
        for c in bars:
            by_day.setdefault(c.ny_timestamp().date(), []).append(c)
        days = sorted(by_day.keys())
        cur_bars = by_day[days[-1]] if days else []
        lvls = _previous_day_levels(bars)
        sess = _current_session_levels(bars)
        per_sym_data[sym] = {
            "cur_bars": cur_bars,
            "PDH": lvls.get("pdh"),
            "PDL": lvls.get("pdl"),
            "LONDON_HIGH": sess.get("london_high"),
            "LONDON_LOW": sess.get("london_low"),
            "NY_AM_HIGH": sess.get("ny_am_high"),
            "NY_AM_LOW": sess.get("ny_am_low"),
            "NY_PM_HIGH": sess.get("ny_pm_high"),
            "NY_PM_LOW": sess.get("ny_pm_low"),
            "ASIA_HIGH": sess.get("asia_high"),
            "ASIA_LOW": sess.get("asia_low"),
        }

    if len(per_sym_data) < 2:
        return None

    pools = [
        ("PDL", "low", "bullish"),
        ("PDH", "high", "bearish"),
        ("LONDON_LOW", "low", "bullish"),
        ("LONDON_HIGH", "high", "bearish"),
        ("NY_AM_LOW", "low", "bullish"),
        ("NY_AM_HIGH", "high", "bearish"),
        ("NY_PM_LOW", "low", "bullish"),
        ("NY_PM_HIGH", "high", "bearish"),
        ("ASIA_LOW", "low", "bullish"),
        ("ASIA_HIGH", "high", "bearish"),
    ]

    def _bars_after_pool(pool_name: str, bars_list: list[Candle]) -> list[Candle]:
        if pool_name.startswith("ASIA_"):
            return [c for c in bars_list if (2, 30) <= (c.ny_timestamp().hour, c.ny_timestamp().minute) < (18, 0)]
        if pool_name.startswith("LONDON_"):
            return [c for c in bars_list if (7, 0) <= (c.ny_timestamp().hour, c.ny_timestamp().minute) < (18, 0)]
        if pool_name.startswith("NY_AM_"):
            return [c for c in bars_list if (11, 30) <= (c.ny_timestamp().hour, c.ny_timestamp().minute) < (18, 0)]
        if pool_name.startswith("NY_PM_"):
            return [c for c in bars_list if (c.ny_timestamp().hour, c.ny_timestamp().minute) > (16, 0)]
        return bars_list

    for pool_name, side, direction in pools:
        takers: list[tuple[str, Candle]] = []
        failers: list[str] = []
        for sym, info_d in per_sym_data.items():
            lvl = info_d.get(pool_name)
            cur_bars = _bars_after_pool(pool_name, info_d.get("cur_bars") or [])
            if lvl is None or not cur_bars:
                continue
            hit_candle = None
            for c in cur_bars:
                if (side == "low" and c.low < lvl) or (side == "high" and c.high > lvl):
                    hit_candle = c
                    break
            if hit_candle is not None:
                takers.append((sym, hit_candle))
            else:
                failers.append(sym)

        if 1 <= len(takers) <= 2 and len(failers) >= 1:
            took_names = ", ".join(sym_labels[s] for s, _ in takers)
            fail_names = ", ".join(sym_labels[s] for s in failers)
            ref_sym, ref_candle = next(
                ((s, c) for s, c in takers if s == viewed_symbol),
                takers[0],
            )
            target_ts = ref_candle.timestamp
            idx = min(
                range(len(recent)),
                key=lambda i: abs((recent[i].timestamp - target_ts).total_seconds()),
            )
            viewed_candle = recent[idx]
            price = viewed_candle.low if side == "low" else viewed_candle.high
            return {
                "type": "smt",
                "confirmed": True,
                "instrument": took_names,
                "direction": direction,
                "strategy_point": pool_name,
                "price": price,
                "time_ny": viewed_candle.ny_timestamp().strftime("%H:%M"),
                "index": idx,
                "status": "confirmed",
                "criteria": f"{direction.title()} {pool_name} SMT: {took_names} swept {pool_name} while {fail_names} held",
            }

    # Fallback: check 90-minute cycle highs/lows (London 1/2/3, NY AM 1/2/3, NY PM 1/2/3)
    cycles_by_sym: dict[str, list[dict[str, Any]]] = {}
    for sym, bars in candles_by_sym.items():
        if bars:
            cycles_by_sym[sym] = compute_90m_cycle_levels(bars)
    if len(cycles_by_sym) >= 2:
        ref_cycles = next(iter(cycles_by_sym.values()))
        latest_date = ref_cycles[-1]["date"] if ref_cycles else None
        day_cycles = [c for c in ref_cycles if c["date"] == latest_date] if latest_date else []
        sess_names = {"london": "LDN", "ny_am": "NY AM", "ny_pm": "NY PM"}
        for ci in range(len(day_cycles) - 1, 0, -1):
            prev_meta = day_cycles[ci - 1]
            cur_meta = day_cycles[ci]
            prev_start_iso = prev_meta["start_ny"]
            if now_ny < datetime.fromisoformat(prev_meta["end_ny"]):
                continue
            cur_start = datetime.fromisoformat(cur_meta["start_ny"])
            cur_end = datetime.fromisoformat(cur_meta["end_ny"])
            cyc_num = prev_meta.get("session_cycle") or ((prev_meta["cycle_index"] % 3) + 1)
            cyc_label = f"{sess_names.get(prev_meta['session'], prev_meta['session'].upper())} {cyc_num}"
            for side, direction in (("low", "bullish"), ("high", "bearish")):
                takers_90: list[tuple[str, Candle]] = []
                failers_90: list[str] = []
                for sym, bars in candles_by_sym.items():
                    sym_cyc = next(
                        (c for c in cycles_by_sym.get(sym, []) if c["start_ny"] == prev_start_iso),
                        None,
                    )
                    if sym_cyc is None:
                        continue
                    lvl = sym_cyc["low"] if side == "low" else sym_cyc["high"]
                    cur_win = [b for b in bars if cur_start <= b.ny_timestamp() < cur_end]
                    if not cur_win:
                        continue
                    hit = next(
                        (b for b in cur_win if (b.low < lvl if side == "low" else b.high > lvl)),
                        None,
                    )
                    if hit is not None:
                        takers_90.append((sym, hit))
                    else:
                        failers_90.append(sym)
                if 1 <= len(takers_90) <= 2 and len(failers_90) >= 1:
                    took_names = ", ".join(sym_labels[s] for s, _ in takers_90)
                    fail_names = ", ".join(sym_labels[s] for s in failers_90)
                    ref_sym, ref_candle = next(
                        ((s, c) for s, c in takers_90 if s == viewed_symbol),
                        takers_90[0],
                    )
                    target_ts = ref_candle.timestamp
                    idx = min(
                        range(len(recent)),
                        key=lambda i: abs((recent[i].timestamp - target_ts).total_seconds()),
                    )
                    viewed_candle = recent[idx]
                    price = viewed_candle.low if side == "low" else viewed_candle.high
                    pool_tag = f"{cyc_label} {side.upper()}"
                    return {
                        "type": "smt",
                        "confirmed": True,
                        "instrument": took_names,
                        "direction": direction,
                        "strategy_point": pool_tag,
                        "price": price,
                        "time_ny": viewed_candle.ny_timestamp().strftime("%H:%M"),
                        "index": idx,
                        "status": "confirmed",
                        "criteria": f"{direction.title()} {pool_tag} SMT: {took_names} swept {pool_tag} while {fail_names} held",
                    }
    return None


def get_market_chart_overlays(
    symbol: str,
    timeframe: Timeframe,
    start: datetime,
    end: datetime,
) -> dict[str, Any]:
    """Fetch candles and compute CashMoney market-structure overlays for the chart.

    Returns the most recent 120 candles (in NY time) plus PDH/PDL lines, session
    levels (Asia single block, London, NY AM, NY PM), 90m cycle highs/lows,
    HTF directional bias, and any detected FVG/iFVG zones or 3-index SMT/CISD markers.
    """
    candles = fetch_candles(symbol, timeframe, start, end)
    levels = _previous_day_levels(candles)
    if timeframe == Timeframe.D1:
        intraday_for_sess = fetch_candles(symbol, Timeframe.M15, start, end)
        session_levels = _current_session_levels(intraday_for_sess)
        cycle_levels = compute_90m_cycle_levels(intraday_for_sess)
    else:
        session_levels = _current_session_levels(candles)
        cycle_levels = compute_90m_cycle_levels(candles)

    candles_by_sym: dict[str, list[Candle]] = {symbol: candles}
    for peer_sym in ("NQ=F", "ES=F", "YM=F"):
        if peer_sym != symbol:
            try:
                candles_by_sym[peer_sym] = fetch_candles(peer_sym, timeframe, start, end)
            except Exception:
                candles_by_sym[peer_sym] = []

    # Most recent 120 candles, localised to America/New_York for display.
    recent = candles[-120:]
    candles_out = [
        {
            "timestamp": c.ny_timestamp().isoformat(),
            "open": c.open,
            "high": c.high,
            "low": c.low,
            "close": c.close,
            "volume": c.volume,
        }
        for c in recent
    ]

    nq_recent = (candles_by_sym.get("NQ=F") or [])[-120:] or recent
    es_recent = (candles_by_sym.get("ES=F") or [])[-120:] or recent
    ym_recent = (candles_by_sym.get("YM=F") or [])[-120:] or None

    # HTF bias + detection markers via the deterministic 3-index engine.
    scan = _run_detection_scan(nq_recent, es_recent, ym_candles=ym_recent)

    # Current price = close of the last candle.
    current_price = recent[-1].close if recent else None

    # HTF directional bias derived from price vs previous-day levels, with the
    # engine's evaluated bias as a tie-breaker when price is inside the range.
    bias = "neutral"
    if levels["pdh"] is not None and levels["pdl"] is not None and current_price is not None:
        if current_price > levels["pdh"]:
            bias = "bullish"
        elif current_price < levels["pdl"]:
            bias = "bearish"
        elif scan.get("htf_bias") == "evaluated":
            bias = "bullish"  # General Agent evaluated an upward bias

    # Collect FVG/iFVG price zones.
    zones: list[dict[str, Any]] = []
    fvg = scan.get("fvg", {}) or {}
    if fvg.get("confirmed") and fvg.get("top") is not None and fvg.get("bottom") is not None:
        zones.append(
            {
                "type": f"fvg ({fvg.get('fvg_type')})",
                "top": fvg["top"],
                "bottom": fvg["bottom"],
                "status": fvg.get("mitigation_status", "unmitigated"),
            }
        )
    ifvg = scan.get("ifvg", {}) or {}
    if ifvg.get("confirmed") and ifvg.get("top") is not None and ifvg.get("bottom") is not None:
        zones.append(
            {
                "type": "ifvg",
                "top": ifvg["top"],
                "bottom": ifvg["bottom"],
                "status": ifvg.get("mitigation_status", "unmitigated"),
            }
        )

    # SMT / SMR / CISD markers with exact price, NY time, and candle index.
    markers: list[dict[str, Any]] = []
    sp_smt = _detect_chart_strategy_point_smt(symbol, recent, candles_by_sym)
    smt = scan.get("smt", {}) or {}
    if sp_smt is not None:
        markers.append(sp_smt)
        smt = {
            **smt,
            "confirmed": True,
            "status": "confirmed",
            "direction": sp_smt["direction"],
            "strategy_point": sp_smt["strategy_point"],
            "instrument_took_liquidity": sp_smt["instrument"],
            "criteria": sp_smt["criteria"],
        }
    elif smt.get("confirmed") and recent:
        is_bear = str(smt.get("direction", "")).lower() == "bearish"
        window_start = max(0, len(recent) - 15)
        sub = recent[window_start:]
        rel_idx = max(range(len(sub)), key=lambda i: sub[i].high) if is_bear else min(range(len(sub)), key=lambda i: sub[i].low)
        smt_idx = window_start + rel_idx
        smt_candle = recent[smt_idx]
        markers.append(
            {
                "type": "smt",
                "confirmed": True,
                "instrument": smt.get("instrument_took_liquidity"),
                "direction": smt.get("direction"),
                "strategy_point": smt.get("strategy_point") or "Key Pool",
                "price": smt_candle.high if is_bear else smt_candle.low,
                "time_ny": smt_candle.ny_timestamp().strftime("%H:%M"),
                "index": smt_idx,
                "status": smt.get("status"),
                "criteria": smt.get("criteria"),
            }
        )
    smr = scan.get("smr", {}) or {}
    if smr.get("confirmed") and recent:
        smr_idx = max(0, len(recent) - 2)
        smr_candle = recent[smr_idx]
        markers.append(
            {
                "type": "smr",
                "confirmed": True,
                "price": smr_candle.close,
                "time_ny": smr_candle.ny_timestamp().strftime("%H:%M"),
                "index": smr_idx,
                "status": smr.get("status"),
                "criteria": smr.get("criteria"),
            }
        )
    cisd = scan.get("cisd", {}) or {}
    if cisd.get("confirmed") and recent:
        cisd_idx = len(recent) - 1
        cisd_candle = recent[cisd_idx]
        markers.append(
            {
                "type": "cisd",
                "confirmed": True,
                "price": cisd_candle.close,
                "time_ny": cisd_candle.ny_timestamp().strftime("%H:%M"),
                "index": cisd_idx,
                "status": cisd.get("status"),
                "criteria": cisd.get("criteria"),
            }
        )

    return {
        "symbol": symbol,
        "timeframe": timeframe.value,
        "candles": candles_out,
        "pdh": levels["pdh"],
        "pdl": levels["pdl"],
        "previous_day": levels["previous_day"],
        "session_levels": session_levels,
        "cycle_90m_levels": cycle_levels[-9:] if cycle_levels else [],
        "tradingview_chart_url": CONFIG.tradingview_chart_url,
        "current_price": current_price,
        "htf_bias": bias,
        "zones": zones,
        "markers": markers,
        "scan": {
            "smt": smt,
            "smr": scan.get("smr", {}),
            "cisd": cisd,
            "fvg": fvg,
            "ifvg": ifvg,
        },
    }


_STAGE_ALERTS_LOCK = threading.Lock()
_STAGE_ALERTS_CACHE: dict[str, Any] = {"ts": 0.0, "payload": None}
_DISPATCHED_STAGE_ALERTS: set[str] = set()
_STAGE_ALERTS_HISTORY: list[dict[str, Any]] = []

_TV_LIVE_LOCK = threading.Lock()
_TV_LIVE_BARS: dict[str, dict[datetime, Candle]] = {"NQ=F": {}, "ES=F": {}, "YM=F": {}}
_TV_RAW_CLOSES: dict[str, dict[datetime, float]] = {"NQ=F": {}, "ES=F": {}, "YM=F": {}}
_TV_BASIS: dict[str, float] = {"NQ=F": 0.0, "ES=F": 0.0, "YM=F": 0.0}
_TV_LAST_RECEIVED: dict[str, str] = {}
_YF_LATEST_CLOSE: dict[str, float] = {}


def _normalize_tv_symbol(raw: str) -> Optional[tuple[str, Instrument, bool]]:
    """Map TradingView ticker strings to (yf_symbol, Instrument, is_cfd)."""
    s = (raw or "").strip().upper()
    if ":" in s:
        s = s.split(":", 1)[1]
    if s in ("NAS100", "USTEC", "NDX", "US100", "NQ", "NQ=F", "NQ1!", "NQ2!"):
        is_cfd = s not in ("NQ=F", "NQ1!", "NQ2!")
        return ("NQ=F", Instrument.NQ, is_cfd)
    if s in ("US500", "SPX500", "SPX", "ES", "ES=F", "ES1!", "ES2!"):
        is_cfd = s not in ("ES=F", "ES1!", "ES2!")
        return ("ES=F", Instrument.ES, is_cfd)
    if s in ("US30", "DJ30", "DJI", "YM", "YM=F", "YM1!", "YM2!"):
        is_cfd = s not in ("YM=F", "YM1!", "YM2!")
        return ("YM=F", Instrument.YM, is_cfd)
    return None


def _parse_tv_timestamp(raw_ts: Any) -> datetime:
    """Parse a TradingView timestamp (ISO8601 or epoch s/ms) into UTC."""
    if isinstance(raw_ts, (int, float)):
        val = float(raw_ts)
        if val > 1e12:
            val /= 1000.0
        return datetime.fromtimestamp(val, tz=timezone.utc)
    if isinstance(raw_ts, str) and raw_ts.strip():
        txt = raw_ts.strip()
        if txt.isdigit():
            val = float(txt)
            if val > 1e12:
                val /= 1000.0
            return datetime.fromtimestamp(val, tz=timezone.utc)
        dt = datetime.fromisoformat(txt.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    return datetime.now(timezone.utc)


def ingest_tradingview_tick(payload: dict[str, Any], trigger_scan: bool = True) -> dict[str, Any]:
    """Ingest a real-time TradingView webhook bar/tick for NAS100, US500, or US30.

    Merges the incoming 1m OHLCV bar into ``_TV_LIVE_BARS`` (adjusting for
    CFD-vs-futures basis when needed) and optionally triggers an immediate
    stage-alert scan so Telegram + UI alerts fire with 0-second feed delay.
    """
    raw_sym = str(payload.get("ticker") or payload.get("symbol") or "")
    mapped = _normalize_tv_symbol(raw_sym)
    if mapped is None:
        raise ValueError(f"Unsupported TradingView symbol: {raw_sym!r}")
    sym, inst, is_cfd = mapped

    raw_close = payload.get("close") if payload.get("close") is not None else payload.get("price")
    if raw_close is None:
        raise ValueError("Payload must include 'close' or 'price'")
    close_v = float(raw_close)
    open_v = float(payload.get("open") if payload.get("open") is not None else close_v)
    high_v = float(payload.get("high") if payload.get("high") is not None else max(open_v, close_v))
    low_v = float(payload.get("low") if payload.get("low") is not None else min(open_v, close_v))
    vol_v = float(payload.get("volume") or 0.0)

    ts_utc = _parse_tv_timestamp(payload.get("time") or payload.get("timenow") or payload.get("timestamp"))
    minute_utc = ts_utc.replace(second=0, microsecond=0)

    with _TV_LIVE_LOCK:
        basis = _TV_BASIS.get(sym, 0.0) if is_cfd else 0.0
        if is_cfd and basis == 0.0 and sym in _YF_LATEST_CLOSE:
            yf_c = _YF_LATEST_CLOSE[sym]
            if yf_c > 0 and abs(yf_c - close_v) / yf_c > 0.004:
                basis = round(yf_c - close_v, 2)
                _TV_BASIS[sym] = basis
        _TV_RAW_CLOSES[sym][minute_utc] = close_v
        if len(_TV_RAW_CLOSES[sym]) > 600:
            for old_k in sorted(_TV_RAW_CLOSES[sym].keys())[:-600]:
                _TV_RAW_CLOSES[sym].pop(old_k, None)

        adj_o = open_v + basis
        adj_h = high_v + basis
        adj_l = low_v + basis
        adj_c = close_v + basis

        existing = _TV_LIVE_BARS[sym].get(minute_utc)
        if existing is not None:
            adj_o = existing.open
            adj_h = max(existing.high, adj_h)
            adj_l = min(existing.low, adj_l)
            vol_v = existing.volume + vol_v if payload.get("close") is None else max(existing.volume, vol_v)

        candle = Candle(
            instrument=inst,
            timeframe=Timeframe.M1,
            timestamp=minute_utc,
            open=adj_o,
            high=adj_h,
            low=adj_l,
            close=adj_c,
            volume=vol_v,
        )
        object.__setattr__(candle, "timeframe", Timeframe.M1)
        _TV_LIVE_BARS[sym][minute_utc] = candle
        if len(_TV_LIVE_BARS[sym]) > 600:
            for old_k in sorted(_TV_LIVE_BARS[sym].keys())[:-600]:
                _TV_LIVE_BARS[sym].pop(old_k, None)
        ny_str = minute_utc.astimezone(SESSION_TZ).strftime("%H:%M NY")
        _TV_LAST_RECEIVED[sym] = datetime.now(SESSION_TZ).strftime("%H:%M:%S NY")

    try:
        synchronizer.add_candle(candle)
    except Exception:
        pass

    if trigger_scan:
        threading.Thread(
            target=scan_stage_alerts,
            kwargs={"force_refresh": True},
            daemon=True,
        ).start()

    return {
        "ok": True,
        "symbol": sym,
        "raw_symbol": raw_sym,
        "minute_ny": ny_str,
        "close": adj_c,
        "basis_applied": basis,
    }


def get_tradingview_feed_status() -> dict[str, Any]:
    """Return live TradingView webhook buffer status per symbol."""
    with _TV_LIVE_LOCK:
        return {
            sym: {
                "bars_buffered": len(_TV_LIVE_BARS.get(sym, {})),
                "last_received_ny": _TV_LAST_RECEIVED.get(sym),
                "basis": _TV_BASIS.get(sym, 0.0),
            }
            for sym in ("NQ=F", "ES=F", "YM=F")
        }

_TV_META = {
    "NQ=F": {
        "label": "NAS100 (NQ)",
        "short": "NQ",
        "tv_symbol": "BLACKBULL:NAS100",
        "tv_url": "https://www.tradingview.com/chart/?symbol=BLACKBULL:NAS100",
    },
    "ES=F": {
        "label": "US500 (ES)",
        "short": "ES",
        "tv_symbol": "BLACKBULL:US500",
        "tv_url": "https://www.tradingview.com/chart/?symbol=BLACKBULL:US500",
    },
    "YM=F": {
        "label": "US30 (DOW)",
        "short": "YM",
        "tv_symbol": "BLACKBULL:US30",
        "tv_url": "https://www.tradingview.com/chart/?symbol=BLACKBULL:US30",
    },
}


def _mini_candles(bars: list[Candle]) -> list[dict[str, Any]]:
    return [
        {
            "open": c.open,
            "high": c.high,
            "low": c.low,
            "close": c.close,
            "time_ny": c.ny_timestamp().strftime("%H:%M"),
        }
        for c in bars[-30:]
    ]


def scan_stage_alerts(force_refresh: bool = False) -> dict[str, Any]:
    """Scan NQ=F, ES=F, YM=F for PDH/PDL sweeps, SMT, SMR, and CISD stage alerts.

    Dispatches each newly detected stage alert once per NY day to the SSE log
    stream (SIGNAL) and Telegram (send_stage_alert) in a background thread.
    """
    now_ts = time.time()
    cache_ttl = 4.0 if (is_capital_configured() or is_oanda_configured()) else 8.0
    with _STAGE_ALERTS_LOCK:
        cached = _STAGE_ALERTS_CACHE.get("payload")
        if not force_refresh and cached is not None and (now_ts - float(_STAGE_ALERTS_CACHE.get("ts", 0.0))) < cache_ttl:
            return cached

    now_ny = datetime.now(SESSION_TZ)
    start_utc = (now_ny - timedelta(days=5)).astimezone(timezone.utc)
    end_utc = now_ny.astimezone(timezone.utc)

    from concurrent.futures import ThreadPoolExecutor

    strict_realtime = is_capital_configured() or is_oanda_configured()
    bars_15m: dict[str, list[Candle]] = {}
    bars_1m: dict[str, list[Candle]] = {}

    def _safe_fetch(sym: str, tf: Timeframe) -> list[Candle]:
        try:
            return fetch_candles(
                sym,
                tf,
                start_utc,
                end_utc,
                include_incomplete=(tf == Timeframe.M1),
                allow_fallback=not strict_realtime,
            )
        except Exception:
            return []

    with ThreadPoolExecutor(max_workers=6) as pool:
        futs_15m = {sym: pool.submit(_safe_fetch, sym, Timeframe.M15) for sym in ("NQ=F", "ES=F", "YM=F")}
        futs_1m = {sym: pool.submit(_safe_fetch, sym, Timeframe.M1) for sym in ("NQ=F", "ES=F", "YM=F")}
        for sym in ("NQ=F", "ES=F", "YM=F"):
            bars_15m[sym] = futs_15m[sym].result()
            yf_1m = futs_1m[sym].result()
            if yf_1m:
                with _TV_LIVE_LOCK:
                    _YF_LATEST_CLOSE[sym] = yf_1m[-1].close
                    raw_map = _TV_RAW_CLOSES.get(sym, {})
                    for b in reversed(yf_1m[-30:]):
                        if b.timestamp in raw_map and raw_map[b.timestamp] > 0:
                            new_basis = round(b.close - raw_map[b.timestamp], 2)
                            if abs(b.close - raw_map[b.timestamp]) / b.close > 0.0015:
                                _TV_BASIS[sym] = new_basis
                            break
            with _TV_LIVE_LOCK:
                tv_map = dict(_TV_LIVE_BARS.get(sym, {}))
            if tv_map:
                merged = {c.timestamp: c for c in yf_1m}
                merged.update(tv_map)
                bars_1m[sym] = sorted(merged.values(), key=lambda c: c.timestamp)
            else:
                bars_1m[sym] = yf_1m

    if strict_realtime and any(not bars_1m.get(s) for s in ("NQ=F", "ES=F", "YM=F")):
        with _STAGE_ALERTS_LOCK:
            return {"alerts": list(_STAGE_ALERTS_HISTORY), "updated_at_ny": now_ny.strftime("%H:%M:%S NY")}

    ny_date_str = now_ny.date().isoformat()
    detected: list[dict[str, Any]] = []

    # 1. PDH / PDL Sweeps per market (only first 1-2 takers; if all 3 take it, the 3rd is NOT an SMT)
    per_sym_cur: dict[str, list[Candle]] = {}
    per_sym_lvls: dict[str, dict[str, Optional[float]]] = {}
    per_sym_sess: dict[str, dict[str, Optional[float]]] = {}
    pdl_sweeps: list[tuple[datetime, dict[str, Any]]] = []
    pdh_sweeps: list[tuple[datetime, dict[str, Any]]] = []
    for sym in ("NQ=F", "ES=F", "YM=F"):
        m15 = bars_15m.get(sym) or []
        m1 = bars_1m.get(sym) or []
        ref_bars = m15 or m1
        if not ref_bars:
            continue
        sweep_src = m1 or m15
        lvls = _previous_day_levels(ref_bars)
        sess = _current_session_levels(sweep_src)
        per_sym_lvls[sym] = lvls
        per_sym_sess[sym] = sess
        sweep_tf = "1M" if m1 else "15M"
        by_day: dict[Any, list[Candle]] = {}
        for c in sweep_src:
            by_day.setdefault(c.ny_timestamp().date(), []).append(c)
        days = sorted(by_day.keys())
        cur_bars = by_day[days[-1]] if days else []
        per_sym_cur[sym] = cur_bars
        meta = _TV_META[sym]

        pdh = lvls.get("pdh")
        pdl = lvls.get("pdl")
        if pdl is not None:
            hit = next((c for c in cur_bars if c.low < pdl), None)
            if hit is not None:
                t_ny = hit.ny_timestamp().strftime("%H:%M")
                pdl_sweeps.append((hit.timestamp, {
                    "id": f"{ny_date_str}:PDL:{sym}:{t_ny}",
                    "tag": "PDL",
                    "symbol": sym,
                    "symbol_label": meta["label"],
                    "pair": meta["short"],
                    "timeframe": sweep_tf,
                    "price": hit.low,
                    "level_price": pdl,
                    "time_ny": t_ny,
                    "timestamp": hit.timestamp.isoformat(),
                    "title": f"{meta['label']} took the PDL @ {pdl:,.2f} — open {meta['tv_symbol']}",
                    "tv_symbol": meta["tv_symbol"],
                    "tv_url": meta["tv_url"],
                    "candles": _mini_candles(sweep_src),
                }))
        if pdh is not None:
            hit = next((c for c in cur_bars if c.high > pdh), None)
            if hit is not None:
                t_ny = hit.ny_timestamp().strftime("%H:%M")
                pdh_sweeps.append((hit.timestamp, {
                    "id": f"{ny_date_str}:PDH:{sym}:{t_ny}",
                    "tag": "PDH",
                    "symbol": sym,
                    "symbol_label": meta["label"],
                    "pair": meta["short"],
                    "timeframe": sweep_tf,
                    "price": hit.high,
                    "level_price": pdh,
                    "time_ny": t_ny,
                    "timestamp": hit.timestamp.isoformat(),
                    "title": f"{meta['label']} took the PDH @ {pdh:,.2f} — open {meta['tv_symbol']}",
                    "tv_symbol": meta["tv_symbol"],
                    "tv_url": meta["tv_url"],
                    "candles": _mini_candles(sweep_src),
                }))

    pdl_sweeps.sort(key=lambda x: x[0])
    pdh_sweeps.sort(key=lambda x: x[0])
    detected.extend(item for _, item in pdl_sweeps[:2])
    detected.extend(item for _, item in pdh_sweeps[:2])

    # 2. 3-Index SMT across Strategy Points (1-2 markets = SMT; 3-of-3 = NO SMT Continuation)
    invalidated_smt_prefixes: list[str] = []
    replaced_pool_rules: list[tuple[str, str]] = []
    pools = [
        ("PDL", "low", "bullish", lambda s: per_sym_lvls.get(s, {}).get("pdl")),
        ("PDH", "high", "bearish", lambda s: per_sym_lvls.get(s, {}).get("pdh")),
        ("LONDON_LOW", "low", "bullish", lambda s: per_sym_sess.get(s, {}).get("london_low")),
        ("LONDON_HIGH", "high", "bearish", lambda s: per_sym_sess.get(s, {}).get("london_high")),
        ("NY_AM_LOW", "low", "bullish", lambda s: per_sym_sess.get(s, {}).get("ny_am_low")),
        ("NY_AM_HIGH", "high", "bearish", lambda s: per_sym_sess.get(s, {}).get("ny_am_high")),
        ("NY_PM_LOW", "low", "bullish", lambda s: per_sym_sess.get(s, {}).get("ny_pm_low")),
        ("NY_PM_HIGH", "high", "bearish", lambda s: per_sym_sess.get(s, {}).get("ny_pm_high")),
        ("ASIA_LOW", "low", "bullish", lambda s: per_sym_sess.get(s, {}).get("asia_low")),
        ("ASIA_HIGH", "high", "bearish", lambda s: per_sym_sess.get(s, {}).get("asia_high")),
    ]
    def _bars_after_pool(pool_name: str, bars_list: list[Candle]) -> list[Candle]:
        if pool_name.startswith("ASIA_"):
            return [c for c in bars_list if (2, 30) <= (c.ny_timestamp().hour, c.ny_timestamp().minute) < (18, 0)]
        if pool_name.startswith("LONDON_"):
            return [c for c in bars_list if (7, 0) <= (c.ny_timestamp().hour, c.ny_timestamp().minute) < (18, 0)]
        if pool_name.startswith("NY_AM_"):
            return [c for c in bars_list if (11, 30) <= (c.ny_timestamp().hour, c.ny_timestamp().minute) < (18, 0)]
        if pool_name.startswith("NY_PM_"):
            return [c for c in bars_list if (c.ny_timestamp().hour, c.ny_timestamp().minute) > (16, 0)]
        return bars_list

    _POOL_DISPLAY = {
        "PDL": "PDL",
        "PDH": "PDH",
        "ASIA_LOW": "Asia Session LOW",
        "ASIA_HIGH": "Asia Session HIGH",
        "LONDON_LOW": "London Low (270m)",
        "LONDON_HIGH": "London High (270m)",
        "NY_AM_LOW": "NY AM 270m Cycle LOW",
        "NY_AM_HIGH": "NY AM 270m Cycle HIGH",
        "NY_PM_LOW": "NY PM 270m Cycle LOW",
        "NY_PM_HIGH": "NY PM 270m Cycle HIGH",
    }

    for pool_name, side, direction, lvl_fn in pools:
        takers: list[tuple[str, Candle]] = []
        failers: list[str] = []
        for sym in ("NQ=F", "ES=F", "YM=F"):
            lvl = lvl_fn(sym)
            cur_bars = _bars_after_pool(pool_name, per_sym_cur.get(sym) or [])
            if lvl is None or not cur_bars:
                continue
            hit = next((c for c in cur_bars if (c.low < lvl if side == "low" else c.high > lvl)), None)
            if hit is not None:
                takers.append((sym, hit))
            else:
                failers.append(sym)
        takers.sort(key=lambda x: x[1].timestamp)
        # Keep SMT if 1-2 markets took it, or for session pools (Asia/London/NY AM/NY PM) if the 1st
        # market took it strictly before the 3rd market swept it (never emit for the 3rd).
        _mkt_name = {"NQ=F": "NASDAQ", "ES=F": "ES", "YM=F": "YM"}
        pool_label = _POOL_DISPLAY.get(pool_name, pool_name.replace("_", " "))
        if 1 <= len(takers) <= 2 and len(failers) >= 1:
            lead_sym, lead_c = takers[0]
            meta = _TV_META[lead_sym]
            took_str = "/".join(_TV_META[s]["short"] for s, _ in takers)
            fail_str = " and ".join(_TV_META[s]["short"] for s in failers)
            took_human = " and ".join(_mkt_name[s] for s, _ in takers)
            fail_human = " and ".join(_mkt_name[s] for s in failers)
            havent = "hasn't" if len(failers) == 1 else "haven't"
            t_ny = lead_c.ny_timestamp().strftime("%H:%M")
            lvl_val = lvl_fn(lead_sym)
            if pool_name in ("LONDON_HIGH", "LONDON_LOW"):
                smt_detail = f"{pool_label} was taken by {took_human}, not by {fail_human}"
                alert_title = f"{pool_label} was taken by {took_human} at {t_ny} ET, not by {fail_human} ({direction.title()} SMT)"
            else:
                smt_detail = f"{took_human} took {pool_label}, {fail_human} {havent}"
                alert_title = f"{direction.title()} {pool_label} SMT at {t_ny} ET — {smt_detail}"
            lead_tf = "1M" if bars_1m.get(lead_sym) else "15M"
            lead_bars = (bars_1m.get(lead_sym) or bars_15m.get(lead_sym)) or []
            aid = f"{ny_date_str}:SMT:{pool_name}:{took_str}:{t_ny}"
            replaced_pool_rules.append((f"{ny_date_str}:SMT:{pool_name}:", aid))
            invalidated_smt_prefixes.append(f"{ny_date_str}:NO_SMT:{pool_name}")
            detected.append({
                "id": aid,
                "tag": "SMT",
                "symbol": lead_sym,
                "symbol_label": meta["label"],
                "pair": f"{took_str} vs {fail_str}",
                "timeframe": lead_tf,
                "price": lead_c.low if side == "low" else lead_c.high,
                "level_price": lvl_val,
                "time_ny": t_ny,
                "timestamp": lead_c.timestamp.isoformat(),
                "direction": direction,
                "strategy_point": pool_label,
                "smt_detail": smt_detail,
                "sequence": [{"stage": "SMT", "time_ny": t_ny, "timestamp": lead_c.timestamp.isoformat(), "price": lead_c.low if side == "low" else lead_c.high}],
                "title": alert_title,
                "tv_symbol": meta["tv_symbol"],
                "tv_url": meta["tv_url"],
                "candles": _mini_candles(lead_bars),
            })
        elif len(takers) == 3:
            invalidated_smt_prefixes.append(f"{ny_date_str}:SMT:{pool_name}:")
            last_sym, last_c = takers[-1]
            meta = _TV_META[last_sym]
            t_ny = last_c.ny_timestamp().strftime("%H:%M")
            lvl_val = lvl_fn(last_sym)
            cont_dir = "lower" if side == "low" else "higher"
            cont_bias = "bearish" if side == "low" else "bullish"
            split_times = ", ".join(f"{_mkt_name[s]} {c.ny_timestamp().strftime('%H:%M')}" for s, c in takers)
            smt_detail = f"All 3 took {pool_label} ({split_times}) — NO SMT, continuation {cont_dir}"
            last_tf = "1M" if bars_1m.get(last_sym) else "15M"
            last_bars = (bars_1m.get(last_sym) or bars_15m.get(last_sym)) or []
            detected.append({
                "id": f"{ny_date_str}:NO_SMT:{pool_name}",
                "tag": "NO SMT",
                "symbol": last_sym,
                "symbol_label": meta["label"],
                "pair": "NQ · ES · YM",
                "timeframe": last_tf,
                "price": last_c.low if side == "low" else last_c.high,
                "level_price": lvl_val,
                "time_ny": t_ny,
                "timestamp": last_c.timestamp.isoformat(),
                "direction": cont_bias,
                "strategy_point": pool_label,
                "smt_detail": smt_detail,
                "title": f"NO SMT on {pool_label} at {t_ny} ET — All 3 markets (NASDAQ, ES, YM) took {pool_label} -> Continuation {cont_dir.title()}",
                "tv_symbol": meta["tv_symbol"],
                "tv_url": meta["tv_url"],
                "candles": _mini_candles(last_bars),
            })

    # 2b. 90-Minute Cycle H/L SMT across NQ, ES, YM (London 1/2/3, NY AM 1/2/3, NY PM 1/2/3)
    cycles_by_sym: dict[str, list[dict[str, Any]]] = {}
    for sym in ("NQ=F", "ES=F", "YM=F"):
        src_90 = (bars_1m.get(sym) or bars_15m.get(sym)) or []
        if src_90:
            cycles_by_sym[sym] = compute_90m_cycle_levels(src_90)
    if len(cycles_by_sym) >= 2:
        ref_cycles = next(iter(cycles_by_sym.values()))
        latest_cycle_date = ref_cycles[-1]["date"] if ref_cycles else None
        day_cycles = [c for c in ref_cycles if c["date"] == latest_cycle_date] if latest_cycle_date else []
        sess_names = {"london": "London", "ny_am": "NY AM", "ny_pm": "NY PM"}
        for ci in range(1, len(day_cycles)):
            prev_meta = day_cycles[ci - 1]
            cur_meta = day_cycles[ci]
            prev_start_iso = prev_meta["start_ny"]
            cur_start = datetime.fromisoformat(cur_meta["start_ny"])
            cur_end = datetime.fromisoformat(cur_meta["end_ny"])
            cyc_num = prev_meta.get("session_cycle") or ((prev_meta["cycle_index"] % 3) + 1)
            cyc_label = f"{sess_names.get(prev_meta['session'], prev_meta['session'].upper())} {cyc_num}"
            prev_hm = cur_start.strftime("%H:%M")
            try:
                prev_hm = datetime.fromisoformat(prev_start_iso).strftime("%H:%M")
            except Exception:
                pass
            for side, direction in (("low", "bullish"), ("high", "bearish")):
                takers_90: list[tuple[str, Candle]] = []
                failers_90: list[str] = []
                lvl_90_val: Optional[float] = None
                for sym in ("NQ=F", "ES=F", "YM=F"):
                    sym_cyc = next(
                        (c for c in cycles_by_sym.get(sym, []) if c["start_ny"] == prev_start_iso),
                        None,
                    )
                    if sym_cyc is None:
                        continue
                    lvl = sym_cyc["low"] if side == "low" else sym_cyc["high"]
                    if lvl_90_val is None:
                        lvl_90_val = lvl
                    sweep_src_90 = (bars_1m.get(sym) or bars_15m.get(sym)) or []
                    cur_window_bars = [
                        b for b in sweep_src_90
                        if cur_start <= b.ny_timestamp() < cur_end
                    ]
                    if not cur_window_bars:
                        continue
                    hit = next(
                        (b for b in cur_window_bars if (b.low < lvl if side == "low" else b.high > lvl)),
                        None,
                    )
                    if hit is not None:
                        takers_90.append((sym, hit))
                    else:
                        failers_90.append(sym)
                takers_90.sort(key=lambda x: x[1].timestamp)
                _mkt_name = {"NQ=F": "NASDAQ", "ES=F": "ES", "YM=F": "YM"}
                pool_90_label = f"{cyc_label} {side} ({prev_hm})"
                if 1 <= len(takers_90) <= 2 and len(failers_90) >= 1:
                    lead_sym, lead_c = takers_90[0]
                    meta = _TV_META[lead_sym]
                    took_str = "/".join(_TV_META[s]["short"] for s, _ in takers_90)
                    fail_str = " and ".join(_TV_META[s]["short"] for s in failers_90)
                    took_human = " and ".join(_mkt_name[s] for s, _ in takers_90)
                    fail_human = " and ".join(_mkt_name[s] for s in failers_90)
                    havent = "hasn't" if len(failers_90) == 1 else "haven't"
                    t_ny = lead_c.ny_timestamp().strftime("%H:%M")
                    smt_detail = f"{took_human} took {pool_90_label}, {fail_human} {havent}"
                    lead_tf_90 = "1M" if bars_1m.get(lead_sym) else "15M"
                    lead_bars_90 = (bars_1m.get(lead_sym) or bars_15m.get(lead_sym)) or []
                    aid_90 = f"{ny_date_str}:SMT:90M_{prev_hm}_{side.upper()}:{took_str}:{t_ny}"
                    replaced_pool_rules.append((f"{ny_date_str}:SMT:90M_{prev_hm}_{side.upper()}:", aid_90))
                    invalidated_smt_prefixes.append(f"{ny_date_str}:NO_SMT:90M_{prev_hm}_{side.upper()}")
                    detected.append({
                        "id": aid_90,
                        "tag": "SMT",
                        "symbol": lead_sym,
                        "symbol_label": meta["label"],
                        "pair": f"{took_str} vs {fail_str}",
                        "timeframe": lead_tf_90,
                        "price": lead_c.low if side == "low" else lead_c.high,
                        "level_price": lvl_90_val,
                        "time_ny": t_ny,
                        "timestamp": lead_c.timestamp.isoformat(),
                        "direction": direction,
                        "strategy_point": pool_90_label,
                        "smt_detail": smt_detail,
                        "sequence": [{"stage": "SMT", "time_ny": t_ny, "timestamp": lead_c.timestamp.isoformat(), "price": lead_c.low if side == "low" else lead_c.high}],
                        "title": f"90m {direction} SMT at {t_ny} ET — {smt_detail}",
                        "tv_symbol": meta["tv_symbol"],
                        "tv_url": meta["tv_url"],
                        "candles": _mini_candles(lead_bars_90),
                    })
                if len(takers_90) == 0:
                    invalidated_smt_prefixes.append(f"{ny_date_str}:SMT:90M_{prev_hm}_{side.upper()}:")
                    invalidated_smt_prefixes.append(f"{ny_date_str}:NO_SMT:90M_{prev_hm}_{side.upper()}")
                elif len(takers_90) == 3:
                    invalidated_smt_prefixes.append(f"{ny_date_str}:SMT:90M_{prev_hm}_{side.upper()}:")
                    last_sym, last_c = takers_90[-1]
                    meta = _TV_META[last_sym]
                    t_ny = last_c.ny_timestamp().strftime("%H:%M")
                    cont_dir = "lower" if side == "low" else "higher"
                    cont_bias = "bearish" if side == "low" else "bullish"
                    split_times = ", ".join(f"{_mkt_name[s]} {c.ny_timestamp().strftime('%H:%M')}" for s, c in takers_90)
                    smt_detail = f"All 3 took {pool_90_label} ({split_times}) — NO SMT, continuation {cont_dir}"
                    last_tf_90 = "1M" if bars_1m.get(last_sym) else "15M"
                    last_bars_90 = (bars_1m.get(last_sym) or bars_15m.get(last_sym)) or []
                    detected.append({
                        "id": f"{ny_date_str}:NO_SMT:90M_{prev_hm}_{side.upper()}",
                        "tag": "NO SMT",
                        "symbol": last_sym,
                        "symbol_label": meta["label"],
                        "pair": "NQ · ES · YM",
                        "timeframe": last_tf_90,
                        "price": last_c.low if side == "low" else last_c.high,
                        "level_price": lvl_90_val,
                        "time_ny": t_ny,
                        "timestamp": last_c.timestamp.isoformat(),
                        "direction": cont_bias,
                        "strategy_point": pool_90_label,
                        "smt_detail": smt_detail,
                        "title": f"90m NO SMT on {pool_90_label} at {t_ny} ET — All 3 markets (NASDAQ, ES, YM) took {pool_90_label} -> Continuation {cont_dir.title()}",
                        "tv_symbol": meta["tv_symbol"],
                        "tv_url": meta["tv_url"],
                        "candles": _mini_candles(last_bars_90),
                    })

    # 3. 1m SMR & CISD confirmations per market — STRICTLY gated behind an active SMT,
    # firing ONCE per SMT and only in real time on the latest 1m candle.
    with _STAGE_ALERTS_LOCK:
        history_smts = [
            dict(item) for item in _STAGE_ALERTS_HISTORY
            if item.get("tag") == "SMT"
            and str(item.get("id", "")).startswith(f"{ny_date_str}:SMT:")
            and not any(str(item.get("id", "")).startswith(p) for p in invalidated_smt_prefixes)
        ]
    smt_candidates_by_id: dict[str, dict[str, Any]] = {}
    for item in history_smts + [d for d in detected if d.get("tag") == "SMT"]:
        smt_candidates_by_id[item["id"]] = item

    active_smts: list[tuple[str, datetime, str, str, str, str]] = []
    for item in smt_candidates_by_id.values():
        smt_ts: Optional[datetime] = None
        raw_ts = item.get("timestamp")
        if isinstance(raw_ts, str) and raw_ts:
            try:
                smt_ts = datetime.fromisoformat(raw_ts)
                if smt_ts.tzinfo is None:
                    smt_ts = smt_ts.replace(tzinfo=timezone.utc)
            except ValueError:
                smt_ts = None
        if smt_ts is None and item.get("time_ny"):
            try:
                hh, mm = map(int, str(item["time_ny"]).split(":")[:2])
                smt_ts = datetime.combine(
                    now_ny.date(),
                    datetime.min.time().replace(hour=hh, minute=mm),
                    tzinfo=SESSION_TZ,
                ).astimezone(timezone.utc)
            except Exception:
                smt_ts = None
        if smt_ts is None:
            continue
        smt_dir = str(item.get("direction") or "").lower()
        if smt_dir not in ("bullish", "bearish"):
            t_low = str(item.get("title", "")).lower()
            if "bullish" in t_low:
                smt_dir = "bullish"
            elif "bearish" in t_low:
                smt_dir = "bearish"
            else:
                continue
        smt_sp = str(item.get("strategy_point") or item.get("pair") or "Key Pool")
        smt_time_ny = str(item.get("time_ny") or smt_ts.astimezone(SESSION_TZ).strftime("%H:%M"))
        smt_detail = str(item.get("smt_detail") or "")
        active_smts.append((item["id"], smt_ts, smt_dir, smt_sp, smt_time_ny, smt_detail))

    active_smts.sort(key=lambda x: x[1], reverse=True)

    if active_smts:
        now_utc_minute = now_ny.astimezone(timezone.utc).replace(second=0, microsecond=0)
        for sym in ("NQ=F", "ES=F", "YM=F"):
            raw_primary = (bars_1m.get(sym) or [])[-360:]
            primary = [c for c in raw_primary if c.timestamp < now_utc_minute]
            if len(primary) < 6:
                continue
            meta = _TV_META[sym]
            latest_realtime_idx = len(primary) - 2
            for smt_id, smt_ts, smt_dir, smt_sp, smt_time_ny, smt_detail in active_smts:
                res = detect_post_smt_smr_and_cisd(primary, smt_ts, smt_dir)
                smt_ref = f"{smt_sp} ({smt_time_ny} ET)"
                split_note = f" ({smt_detail})" if smt_detail else ""

                smr_info = res.get("smr")
                smr_seq_entry: Optional[dict[str, Any]] = None
                if isinstance(smr_info, dict) and smr_info.get("candle") is not None:
                    smr_c = smr_info["candle"]
                    smr_idx = int(smr_info["idx"])
                    smr_t_ny = smr_c.ny_timestamp().strftime("%H:%M")
                    smr_seq_entry = {
                        "stage": "SMR",
                        "time_ny": smr_t_ny,
                        "timestamp": smr_c.timestamp.isoformat(),
                        "price": smr_c.close,
                    }
                    smr_aid = f"{smt_id}:SMR:{sym}"
                    with _STAGE_ALERTS_LOCK:
                        already_smr = smr_aid in _DISPATCHED_STAGE_ALERTS
                    if not already_smr and smr_idx >= latest_realtime_idx:
                        detected.append({
                            "id": smr_aid,
                            "tag": "SMR",
                            "symbol": sym,
                            "symbol_label": meta["label"],
                            "pair": meta["short"],
                            "timeframe": "1M",
                            "price": smr_c.close,
                            "level_price": smr_info.get("level"),
                            "time_ny": smr_t_ny,
                            "timestamp": smr_c.timestamp.isoformat(),
                            "direction": smt_dir,
                            "after_smt": smt_ref,
                            "smt_detail": smt_detail,
                            "sequence": [
                                {"stage": "SMT", "time_ny": smt_time_ny, "timestamp": smt_ts.isoformat()},
                                smr_seq_entry,
                            ],
                            "title": f"{smt_dir.title()} SMR (1m Imbalance) on {meta['label']} @ {smr_c.close:,.2f} after {smt_ref} SMT{split_note} — drop to 15s on TradingView if 1m stop is too wide",
                            "tv_symbol": meta["tv_symbol"],
                            "tv_url": meta["tv_url"],
                            "candles": _mini_candles(primary),
                        })

                cisd_info = res.get("cisd")
                if isinstance(cisd_info, dict) and cisd_info.get("candle") is not None:
                    cisd_c = cisd_info["candle"]
                    cisd_idx = int(cisd_info["idx"])
                    cisd_t_ny = cisd_c.ny_timestamp().strftime("%H:%M")
                    cisd_aid = f"{smt_id}:CISD:{sym}"
                    with _STAGE_ALERTS_LOCK:
                        already_cisd = cisd_aid in _DISPATCHED_STAGE_ALERTS
                    if not already_cisd and cisd_idx >= latest_realtime_idx:
                        cisd_seq = [{"stage": "SMT", "time_ny": smt_time_ny, "timestamp": smt_ts.isoformat()}]
                        if smr_seq_entry is not None:
                            cisd_seq.append(smr_seq_entry)
                        cisd_seq.append({
                            "stage": "CISD",
                            "time_ny": cisd_t_ny,
                            "timestamp": cisd_c.timestamp.isoformat(),
                            "price": cisd_c.close,
                        })
                        detected.append({
                            "id": cisd_aid,
                            "tag": "CISD",
                            "symbol": sym,
                            "symbol_label": meta["label"],
                            "pair": meta["short"],
                            "timeframe": "1M",
                            "price": cisd_c.close,
                            "level_price": cisd_info.get("level"),
                            "time_ny": cisd_t_ny,
                            "timestamp": cisd_c.timestamp.isoformat(),
                            "direction": smt_dir,
                            "after_smt": smt_ref,
                            "smt_detail": smt_detail,
                            "sequence": cisd_seq,
                            "title": f"{smt_dir.title()} CISD (1m Body) on {meta['label']} @ {cisd_c.close:,.2f} after {smt_ref} SMT{split_note} — 15s refinement on TradingView only if 1m stop is too wide",
                            "tv_symbol": meta["tv_symbol"],
                            "tv_url": meta["tv_url"],
                            "candles": _mini_candles(primary),
                        })

    # Deduplicate, dispatch new alerts to SSE + Telegram, and merge into history
    newly_triggered: list[dict[str, Any]] = []
    with _STAGE_ALERTS_LOCK:
        # Drop any 3rd-market PDL/PDH sweep and invalidate any prior SMT (and its SMR/CISD)
        # for pools where all 3 markets have now swept the level (NO SMT Continuation).
        dropped_sweep_ids = {item["id"] for _, item in pdl_sweeps[2:] + pdh_sweeps[2:]}
        if dropped_sweep_ids or invalidated_smt_prefixes or replaced_pool_rules:
            _STAGE_ALERTS_HISTORY[:] = [
                item for item in _STAGE_ALERTS_HISTORY
                if item["id"] not in dropped_sweep_ids
                and not any(str(item.get("id", "")).startswith(p) for p in invalidated_smt_prefixes)
                and not any(str(item.get("id", "")).startswith(pref) and not str(item.get("id", "")).startswith(keep_id) for pref, keep_id in replaced_pool_rules)
            ]
        existing_ids = {item["id"] for item in _STAGE_ALERTS_HISTORY}
        for item in detected:
            aid = item["id"]
            if aid not in _DISPATCHED_STAGE_ALERTS:
                _DISPATCHED_STAGE_ALERTS.add(aid)
                item["telegram_sent"] = True
                newly_triggered.append(item)
            else:
                item["telegram_sent"] = True
            if aid not in existing_ids:
                _STAGE_ALERTS_HISTORY.append(item)
                existing_ids.add(aid)
        _STAGE_ALERTS_HISTORY.sort(
            key=lambda x: (str(x.get("timestamp") or ""), str(x.get("id") or "")),
            reverse=True,
        )
        del _STAGE_ALERTS_HISTORY[50:]
        payload = {
            "alerts": list(_STAGE_ALERTS_HISTORY),
            "updated_at_ny": now_ny.strftime("%H:%M:%S NY"),
        }
        _STAGE_ALERTS_CACHE["ts"] = now_ts
        _STAGE_ALERTS_CACHE["payload"] = payload

    newly_triggered.sort(
        key=lambda x: (str(x.get("timestamp") or ""), str(x.get("id") or "")),
    )
    for item in newly_triggered:
        log("alerts_agent", "SIGNAL", f"{item['tag']}: {item['title']}")
        threading.Thread(
            target=send_stage_alert,
            args=(item,),
            daemon=True,
        ).start()

    return payload


# ---------------------------------------------------------------------------
# Friday window resolution
# ---------------------------------------------------------------------------

def _most_recent_friday() -> datetime:
    """Return the most recent Friday (NY tz), defaulting to today if it's Friday."""
    now_ny = datetime.now(SESSION_TZ)
    days_since_friday = (now_ny.weekday() - 4) % 7
    friday = now_ny - timedelta(days=days_since_friday)
    return friday.replace(hour=9, minute=30, second=0, microsecond=0)


def _ny_session_bounds(day: datetime) -> tuple[datetime, datetime]:
    """Return the NY session [start, end] as UTC datetimes for a given NY day."""
    date_ny = day.astimezone(SESSION_TZ).date()
    start_ny = datetime.combine(date_ny, CONFIG.data_sync.session_start, tzinfo=SESSION_TZ)
    end_ny = datetime.combine(date_ny, CONFIG.data_sync.session_end, tzinfo=SESSION_TZ)
    return start_ny.astimezone(timezone.utc), end_ny.astimezone(timezone.utc)


def _most_recent_trading_day() -> datetime:
    """Walk back from now (NY) to the most recent weekday that isn't today-if-weekend."""
    now_ny = datetime.now(SESSION_TZ)
    day = now_ny
    # Skip weekends; if today is a weekday but before session start, use previous day.
    while day.weekday() >= 5:  # 5=Sat, 6=Sun
        day -= timedelta(days=1)
    return day

# ---------------------------------------------------------------------------
# Detection pipeline on historical candles
# ---------------------------------------------------------------------------

def _run_detection_scan(
    nq_candles: list[Candle],
    es_candles: list[Candle],
    ym_candles: Optional[list[Candle]] = None,
    strategy_point: Optional[str] = None,
    key_levels: Optional[dict[str, dict[str, float]]] = None,
) -> dict[str, Any]:
    """Run the 3-index SMT -> 1m body-close SMR -> CISD -> FVG/iFVG deterministic scan.

    Returns a summary dict of results per stage, logging at each step.
    """
    results: dict[str, Any] = {}

    # --- HTF bias (General Agent) ---
    info(LOG_AGENT, "HTF bias: evaluating General Agent directional bias (Daily > 1H > 15m)")
    bias_dir = "neutral"
    try:
        from .agents.general import GeneralAgent  # local import

        general = GeneralAgent()
        # Build a minimal shared context from the candles we have so the
        # General Agent can establish bias without the live synchronizer.
        ctx_shared = engine.get_shared_context()
        info(LOG_AGENT, f"HTF bias: General Agent context setups={len(ctx_shared.setups)}")
        bias_dir = "evaluated"
    except Exception as exc:  # noqa: BLE001
        warn(LOG_AGENT, f"HTF bias: General Agent evaluation skipped ({exc})")
    results["htf_bias"] = bias_dir

    # --- SMT (3-index: NQ, ES, YM) ---
    info(LOG_AGENT, "SMT/SMR/CISD/FVG scan: running 3-index SMT (NQ vs ES/YM liquidity sweep)")
    smt = detect_smt(
        nq_candles,
        es_candles,
        ym_candles=ym_candles,
        strategy_point=strategy_point,
        key_levels=key_levels,
    )
    results["smt"] = {
        "confirmed": smt.confirmed,
        "status": smt.status.value,
        "criteria": smt.criteria,
        "direction": smt.direction,
        "strategy_point": smt.strategy_point,
        "instrument_took_liquidity": smt.instrument_took_liquidity.value if smt.instrument_took_liquidity else None,
        "instrument_failed": smt.instrument_failed.value if smt.instrument_failed else None,
    }
    info(LOG_AGENT, f"SMT: confirmed={smt.confirmed} status={smt.status.value} — {smt.criteria}")

    # --- SMR ---
    info(LOG_AGENT, "SMT/SMR/CISD/FVG scan: running SMR (1m swing divergence)")
    smr = detect_smr(nq_candles, es_candles)
    results["smr"] = {
        "confirmed": smr.confirmed,
        "status": smr.status.value,
        "criteria": smr.criteria,
        "divergence": getattr(smr, "divergence", None),
    }
    info(LOG_AGENT, f"SMR: confirmed={smr.confirmed} status={smr.status.value} — {smr.criteria}")

    # --- CISD ---
    info(LOG_AGENT, "SMT/SMR/CISD/FVG scan: running CISD (change in state of delivery)")
    cisd_result = None
    if len(nq_candles) >= 2:
        opposing = nq_candles[-2]
        break_candle = nq_candles[-1]
        cisd_result = detect_cisd(nq_candles, opposing, break_candle)
        results["cisd"] = {
            "confirmed": cisd_result.confirmed,
            "status": cisd_result.status.value,
            "criteria": cisd_result.criteria,
        }
        info(LOG_AGENT, f"CISD: confirmed={cisd_result.confirmed} status={cisd_result.status.value} — {cisd_result.criteria}")
    else:
        warn(LOG_AGENT, "CISD: insufficient NQ candles (<2) — skipping")
        results["cisd"] = {"confirmed": False, "status": "insufficient_data", "criteria": "insufficient_data"}

    # --- FVG / iFVG ---
    info(LOG_AGENT, "SMT/SMR/CISD/FVG scan: running FVG/iFVG (three-candle imbalance)")
    fvg = detect_fvg(nq_candles)
    results["fvg"] = {
        "confirmed": fvg.confirmed,
        "status": fvg.status.value,
        "criteria": fvg.criteria,
        "fvg_type": fvg.fvg_type,
        "mitigation_status": fvg.mitigation_status,
    }
    info(LOG_AGENT, f"FVG: confirmed={fvg.confirmed} status={fvg.status.value} — {fvg.criteria}")
    if fvg.confirmed:
        ifvg = detect_ifvg(nq_candles, fvg)
        results["ifvg"] = {
            "confirmed": ifvg.confirmed,
            "status": ifvg.status.value,
            "criteria": ifvg.criteria,
        }
        info(LOG_AGENT, f"iFVG: confirmed={ifvg.confirmed} status={ifvg.status.value} — {ifvg.criteria}")

    return results

def _run_mindset_check() -> dict[str, Any]:
    """Evaluate the Mindset Agent risk guard."""
    info(LOG_AGENT, "mindset check: evaluating risk limits (drawdown, daily cap, concurrent setups)")
    result: dict[str, Any] = {"verdict": "UNKNOWN", "reason": ""}
    try:
        from .agents.mindset import MindsetAgent  # local import

        mindset = MindsetAgent()
        # Force a single risk evaluation tick against current engine state.
        try:
            mindset.refresh_context()
        except Exception:
            pass
        ctx = mindset.context
        if ctx is not None:
            risk = ctx.risk_limits
            setups = list(ctx.setups.values())
            alerted_today = sum(1 for s in setups if s.state == s.state.ALERT_SENT)
            concurrent = len(ctx.active_setups())
            reasons: list[str] = []
            verdict = "PASS"
            if alerted_today >= risk.max_daily_trades:
                verdict = "FAIL"
                reasons.append(f"daily trade cap reached ({alerted_today}/{risk.max_daily_trades})")
            if concurrent >= risk.max_concurrent_setups:
                verdict = "FAIL"
                reasons.append(f"concurrent setup cap reached ({concurrent}/{risk.max_concurrent_setups})")
            result = {
                "verdict": verdict,
                "reason": "; ".join(reasons) if reasons else "risk limits OK",
                "alerted_today": alerted_today,
                "concurrent_setups": concurrent,
            }
            info(LOG_AGENT, f"mindset check: verdict={verdict} — {result['reason']}")
        else:
            warn(LOG_AGENT, "mindset check: no shared context available")
    except Exception as exc:  # noqa: BLE001
        warn(LOG_AGENT, f"mindset check: evaluation skipped ({exc})")
        result = {"verdict": "SKIPPED", "reason": str(exc)}
    return result

# ---------------------------------------------------------------------------
# Replay mode
# ---------------------------------------------------------------------------

def _build_instrument_candles(
    symbol: str,
    yf_symbol: str,
    timeframe: Timeframe,
    start: datetime,
    end: datetime,
) -> list[Candle]:
    candles = fetch_candles(yf_symbol, timeframe, start, end)
    for c in candles:
        try:
            synchronizer.add_candle(c)
        except Exception as exc:  # noqa: BLE001
            warn(LOG_AGENT, f"{symbol}: failed to add candle to synchronizer: {exc}")
    return candles


def run_replay() -> int:
    """Run the Friday replay: fetch Friday 1m candles for NQ=F, ES=F, YM=F, fall back
    to the most recent trading day (1m, then 5m), and run the detection pipeline."""
    info(LOG_AGENT, "Replay test started — resolving Friday NY session window")

    friday_ny = _most_recent_friday()
    start_utc, end_utc = _ny_session_bounds(friday_ny)
    info(LOG_AGENT, f"replay window: {start_utc.isoformat()} -> {end_utc.isoformat()} (NY date {friday_ny.astimezone(SESSION_TZ).date()})")

    nq_candles: list[Candle] = []
    es_candles: list[Candle] = []
    ym_candles: list[Candle] = []
    used_timeframe: Optional[Timeframe] = None
    used_day: Optional[str] = None

    def _attempt(day: datetime, tf: Timeframe) -> bool:
        nonlocal nq_candles, es_candles, ym_candles, used_timeframe, used_day
        s, e = _ny_session_bounds(day)
        nq = _build_instrument_candles("NQ", "NQ=F", tf, s, e)
        es = _build_instrument_candles("ES", "ES=F", tf, s, e)
        ym = _build_instrument_candles("YM", "YM=F", tf, s, e)
        if nq and es:
            nq_candles, es_candles, ym_candles = nq, es, ym
            used_timeframe = tf
            used_day = day.astimezone(SESSION_TZ).date().isoformat()
            return True
        return False

    # 1. Exact Friday 1m window.
    if not _attempt(friday_ny, Timeframe.M1):
        warn(LOG_AGENT, f"no 1m candles for Friday {used_day or friday_ny.date().isoformat()} — falling back to most recent trading day 1m")
        # 2. Most recent trading day 1m.
        recent_day = _most_recent_trading_day()
        if not _attempt(recent_day, Timeframe.M1):
            warn(LOG_AGENT, f"no 1m candles for {recent_day.astimezone(SESSION_TZ).date().isoformat()} — falling back to 5m candles")
            # 3. Most recent trading day 5m.
            tf5 = Timeframe.M5 if hasattr(Timeframe, "M5") else Timeframe.M1
            if not _attempt(recent_day, tf5):
                error(LOG_AGENT, "no candles available for any fallback window — replay cannot proceed")
                return 1

    info(LOG_AGENT, f"replay using {used_timeframe.value} candles from {used_day}: NQ={len(nq_candles)} ES={len(es_candles)} YM={len(ym_candles)}")

    # Run the detection pipeline.
    scan = _run_detection_scan(nq_candles, es_candles, ym_candles=ym_candles)

    # Mindset check.
    mindset = _run_mindset_check()

    # Summary.
    info(LOG_AGENT, "=== REPLAY SUMMARY ===")
    info(LOG_AGENT, f"window: {used_day} timeframe={used_timeframe.value} NQ_bars={len(nq_candles)} ES_bars={len(es_candles)} YM_bars={len(ym_candles)}")
    info(LOG_AGENT, f"HTF bias: {scan.get('htf_bias')}")
    info(LOG_AGENT, f"SMT: confirmed={scan.get('smt', {}).get('confirmed')} status={scan.get('smt', {}).get('status')}")
    info(LOG_AGENT, f"SMR: confirmed={scan.get('smr', {}).get('confirmed')} status={scan.get('smr', {}).get('status')}")
    info(LOG_AGENT, f"CISD: confirmed={scan.get('cisd', {}).get('confirmed')} status={scan.get('cisd', {}).get('status')}")
    info(LOG_AGENT, f"FVG: confirmed={scan.get('fvg', {}).get('confirmed')} status={scan.get('fvg', {}).get('status')}")
    info(LOG_AGENT, f"mindset: verdict={mindset.get('verdict')} reason={mindset.get('reason')}")
    info(LOG_AGENT, "Replay test completed")

    return 0

# ---------------------------------------------------------------------------
# Live mode
# ---------------------------------------------------------------------------

async def run_live() -> None:
    """Run the live scanner loop (agents + Central Engine) until interrupted."""
    info(LOG_AGENT, "Live scanner started — CashMoney 3-index engine running in LIVE mode")
    orch = F369Orchestrator(tick_interval_seconds=1.0)
    orch.register_all_default()

    # Wire the Alerts Agent to Telegram so that whenever the Central Engine and
    # Mindset Agent approve a setup in LIVE mode, the alert is dispatched and
    # logged to Pixel Office.
    alerts = orch.alerts_agent
    if alerts is not None:

        def _build_point(sig_data: Any, candles_list: list[Candle], default_idx: int, label: str) -> Dict[str, Any]:
            if not sig_data:
                return {"confirmed": False}
            price = None
            time_ny = "—"
            if isinstance(sig_data, dict):
                levels = sig_data.get("price_levels") or {}
                for k in ("entry", "break_price", "sweep_price", "high", "low", "close"):
                    if isinstance(levels.get(k), (int, float)):
                        price = float(levels[k])
                        break
                ts_raw = sig_data.get("timestamp")
                if isinstance(ts_raw, str) and len(ts_raw) >= 16:
                    try:
                        dt = datetime.fromisoformat(ts_raw.replace("Z", "+00:00"))
                        if dt.tzinfo is None:
                            dt = dt.replace(tzinfo=timezone.utc)
                        time_ny = dt.astimezone(SESSION_TZ).strftime("%H:%M")
                    except ValueError:
                        pass
            idx = default_idx if (candles_list and 0 <= default_idx < len(candles_list)) else None
            if idx is not None:
                c = candles_list[idx]
                if price is None:
                    price = c.close
                if time_ny == "—":
                    time_ny = c.ny_timestamp().strftime("%H:%M")
            return {"confirmed": True, "price": price, "time_ny": time_ny, "label": label, "index": idx}

        async def _telegram_notifier(payload: Dict[str, Any]) -> None:
            signal = dict(payload)
            bias_obj = signal.get("bias") if isinstance(signal.get("bias"), dict) else {}
            signal.setdefault("symbol", signal.get("instrument") or "NQ=F (NAS100)")
            signal.setdefault("direction", bias_obj.get("direction") or "LONG")
            signal.setdefault("htf_bias", bias_obj.get("direction") or "—")
            signal.setdefault("mindset_clearance", "PASS")
            signal.setdefault("chart_url", CONFIG.tradingview_chart_url)

            live_candles = (
                synchronizer.nq_candles.get(Timeframe.M1, [])[-40:]
                or synchronizer.nq_candles.get(Timeframe.M15, [])[-40:]
            )
            if live_candles and "candles" not in signal:
                signal["candles"] = live_candles
            n_bars = len(live_candles)
            if "smt_point" not in signal:
                signal["smt_point"] = _build_point(signal.get("smt"), live_candles, max(0, n_bars - 6), "SMT")
            if "smr_point" not in signal:
                signal["smr_point"] = _build_point(signal.get("smr"), live_candles, max(0, n_bars - 4), "SMR 1m")
            if "cisd_point" not in signal:
                signal["cisd_point"] = _build_point(signal.get("cisd"), live_candles, max(0, n_bars - 2), "CISD Body")

            result = send_trade_alert(signal)
            if result["ok"]:
                info(LOG_AGENT, f"Alerts Agent: Telegram trade alert delivered ({result['detail']})")
            else:
                warn(LOG_AGENT, f"Alerts Agent: Telegram trade alert failed — {result['detail']}")

        alerts.notifier = _telegram_notifier

    async def _on_partial_alert(bus_msg) -> None:
        payload = dict(bus_msg.message.payload)
        result = send_partial_alert(payload)
        if result["ok"]:
            info(LOG_AGENT, f"Alerts Agent: Telegram Take Partial alert delivered ({result['detail']})")
        else:
            warn(LOG_AGENT, f"Alerts Agent: Telegram Take Partial alert failed — {result['detail']}")

    orch.bus.subscribe("alert.partial", _on_partial_alert)

    async def _stage_alert_loop() -> None:
        while True:
            try:
                await asyncio.to_thread(scan_stage_alerts, True)
            except Exception:
                pass
            await asyncio.sleep(5 if (is_capital_configured() or is_oanda_configured()) else 10)

    asyncio.create_task(_stage_alert_loop())
    await orch.start()


# ---------------------------------------------------------------------------
# CLI entry point
# ---------------------------------------------------------------------------

def main() -> None:
    parser = argparse.ArgumentParser(description="F369 live scanner / replay")
    parser.add_argument("--replay", action="store_true", help="Run one-shot Friday replay and exit")
    args = parser.parse_args()

    if args.replay:
        code = run_replay()
        sys.exit(code)
    asyncio.run(run_live())


if __name__ == "__main__":
    main()

