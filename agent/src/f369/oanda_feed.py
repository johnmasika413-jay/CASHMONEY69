"""OANDA v20 real-time candle feed (free Practice or Live account).

Provides sub-second real-time 1m / 15m / 1h / 1d candles for NAS100_USD (NQ=F),
SPX500_USD (ES=F), and US30_USD (YM=F) 24/5 across Asia, London, and NY
sessions using only Python stdlib (no extra packages required).

Environment variables:
    OANDA_API_TOKEN   Bearer token from OANDA Practice/Live Manage API Access
    OANDA_ENV         "practice" (default) or "live"
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from typing import Any, Optional

from .models import Candle, Instrument, Timeframe

_OANDA_INSTRUMENTS: dict[str, tuple[str, Instrument]] = {
    "NQ=F": ("NAS100_USD", Instrument.NQ),
    "ES=F": ("SPX500_USD", Instrument.ES),
    "YM=F": ("US30_USD", Instrument.YM),
}

_GRANULARITY_COUNT: dict[Timeframe, tuple[str, int]] = {
    Timeframe.M1: ("M1", 1500),
    Timeframe.M15: ("M15", 500),
    Timeframe.H1: ("H1", 500),
    Timeframe.D1: ("D", 120),
}


def is_oanda_configured() -> bool:
    """Return True when OANDA_API_TOKEN is present in the environment."""
    return bool(os.environ.get("OANDA_API_TOKEN", "").strip())


def _oanda_base_url() -> str:
    env = os.environ.get("OANDA_ENV", "practice").strip().lower()
    if env == "live":
        return "https://api-fxtrade.oanda.com"
    return "https://api-fxpractice.oanda.com"


def _parse_oanda_time(raw: str) -> datetime:
    # OANDA returns RFC3339 e.g. "2026-12-11T11:24:00.000000000Z"
    cleaned = raw.strip()
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    if "." in cleaned:
        head, tail = cleaned.split(".", 1)
        if "+" in tail:
            frac, tz = tail.split("+", 1)
            cleaned = f"{head}.{frac[:6]}+{tz}"
        elif "-" in tail:
            frac, tz = tail.split("-", 1)
            cleaned = f"{head}.{frac[:6]}-{tz}"
        else:
            cleaned = f"{head}.{tail[:6]}"
    dt = datetime.fromisoformat(cleaned)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def fetch_oanda_candles(
    symbol: str,
    timeframe: Timeframe,
    include_incomplete: bool = False,
    timeout: float = 8.0,
) -> list[Candle]:
    """Fetch real-time OHLCV candles from OANDA v20 REST API."""
    token = os.environ.get("OANDA_API_TOKEN", "").strip()
    if not token:
        return []

    mapped = _OANDA_INSTRUMENTS.get(symbol.upper())
    if mapped is None:
        return []
    oanda_inst, inst_enum = mapped

    granularity, count = _GRANULARITY_COUNT.get(timeframe, ("M1", 1000))
    params = urllib.parse.urlencode(
        {
            "granularity": granularity,
            "count": str(count),
            "price": "M",
        }
    )
    url = f"{_oanda_base_url()}/v3/instruments/{oanda_inst}/candles?{params}"
    req = urllib.request.Request(
        url,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/json",
        },
        method="GET",
    )

    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw_json = resp.read().decode("utf-8")
    data: dict[str, Any] = json.loads(raw_json)

    candles: list[Candle] = []
    for item in data.get("candles", []):
        if not include_incomplete and not item.get("complete", True):
            continue
        mid = item.get("mid") or {}
        if not all(k in mid for k in ("o", "h", "l", "c")):
            continue
        ts_utc = _parse_oanda_time(str(item["time"]))
        c = Candle(
            instrument=inst_enum,
            timeframe=timeframe,
            timestamp=ts_utc,
            open=float(mid["o"]),
            high=float(mid["h"]),
            low=float(mid["l"]),
            close=float(mid["c"]),
            volume=float(item.get("volume", 0.0)),
        )
        object.__setattr__(c, "timeframe", timeframe)
        candles.append(c)

    candles.sort(key=lambda c: c.timestamp)
    return candles


def get_oanda_status() -> dict[str, Any]:
    """Return OANDA feed configuration status (without exposing the token)."""
    return {
        "configured": is_oanda_configured(),
        "env": os.environ.get("OANDA_ENV", "practice").strip().lower() or "practice",
        "instruments": {k: v[0] for k, v in _OANDA_INSTRUMENTS.items()},
    }
