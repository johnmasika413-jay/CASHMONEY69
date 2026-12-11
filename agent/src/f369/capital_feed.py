"""Capital.com public REST API real-time candle feed (Kenya-supported, free Demo).

Provides sub-second real-time 1m / 15m / 1h / 1d candles for US100 (NQ=F),
US500 (ES=F), and US30 (YM=F) 24/5 across Asia, London, and NY sessions
using only Python stdlib (no extra packages required).

Environment variables:
    CAPITAL_API_KEY      API key from Capital.com Settings > API integrations
    CAPITAL_IDENTIFIER   Capital.com login email
    CAPITAL_PASSWORD     Custom password set when generating the API key
    CAPITAL_ENV          "demo" (default) or "live"
"""

from __future__ import annotations

import json
import os
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from .models import Candle, Instrument, Timeframe

_CAPITAL_INSTRUMENTS: dict[str, tuple[str, Instrument]] = {
    "NQ=F": ("US100", Instrument.NQ),
    "ES=F": ("US500", Instrument.ES),
    "YM=F": ("US30", Instrument.YM),
}

_RESOLUTION_MAX: dict[Timeframe, tuple[str, int]] = {
    Timeframe.M1: ("MINUTE", 1000),
    Timeframe.M15: ("MINUTE_15", 500),
    Timeframe.H1: ("HOUR", 500),
    Timeframe.D1: ("DAY", 120),
}

_SESSION_LOCK = threading.Lock()
_SESSION_CACHE: dict[str, Any] = {
    "cst": "",
    "security_token": "",
    "last_used": 0.0,
    "base_url": "",
}


def _ensure_env_loaded() -> None:
    if os.environ.get("CAPITAL_API_KEY", "").strip():
        return
    try:
        from dotenv import load_dotenv

        env_path = Path(__file__).resolve().parents[2] / ".env"
        if env_path.is_file():
            load_dotenv(env_path, override=False)
    except Exception:
        pass


def is_capital_configured() -> bool:
    """Return True when Capital.com API credentials are present in the environment."""
    _ensure_env_loaded()
    return bool(
        os.environ.get("CAPITAL_API_KEY", "").strip()
        and os.environ.get("CAPITAL_IDENTIFIER", "").strip()
        and os.environ.get("CAPITAL_PASSWORD", "").strip()
    )


def _ssl_context() -> ssl.SSLContext:
    try:
        import certifi

        return ssl.create_default_context(cafile=certifi.where())
    except Exception:
        return ssl.create_default_context()


def _capital_base_url() -> str:
    env = os.environ.get("CAPITAL_ENV", "demo").strip().lower()
    if env == "live":
        return "https://api-capital.backend-capital.com"
    return "https://demo-api-capital.backend-capital.com"


def _create_session(timeout: float = 8.0) -> tuple[str, str]:
    """Authenticate with Capital.com /api/v1/session and cache CST + X-SECURITY-TOKEN."""
    api_key = os.environ.get("CAPITAL_API_KEY", "").strip()
    identifier = os.environ.get("CAPITAL_IDENTIFIER", "").strip()
    password = os.environ.get("CAPITAL_PASSWORD", "").strip()
    base_url = _capital_base_url()

    payload = json.dumps(
        {
            "identifier": identifier,
            "password": password,
            "encryptedPassword": False,
        }
    ).encode("utf-8")

    req = urllib.request.Request(
        f"{base_url}/api/v1/session",
        data=payload,
        headers={
            "X-CAP-API-KEY": api_key,
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout, context=_ssl_context()) as resp:
        resp.read()
        hdrs = {k.lower(): v for k, v in resp.headers.items()}

    cst = hdrs.get("cst", "").strip()
    sec_token = hdrs.get("x-security-token", "").strip()
    if not cst or not sec_token:
        raise RuntimeError("Capital.com /api/v1/session did not return CST / X-SECURITY-TOKEN headers")

    _SESSION_CACHE["cst"] = cst
    _SESSION_CACHE["security_token"] = sec_token
    _SESSION_CACHE["last_used"] = time.time()
    _SESSION_CACHE["base_url"] = base_url
    return cst, sec_token


def _get_session_tokens(force_refresh: bool = False, timeout: float = 8.0) -> tuple[str, str]:
    base_url = _capital_base_url()
    with _SESSION_LOCK:
        now = time.time()
        if (
            not force_refresh
            and _SESSION_CACHE["cst"]
            and _SESSION_CACHE["security_token"]
            and _SESSION_CACHE["base_url"] == base_url
            and (now - float(_SESSION_CACHE["last_used"])) < 480.0
        ):
            _SESSION_CACHE["last_used"] = now
            return _SESSION_CACHE["cst"], _SESSION_CACHE["security_token"]
        return _create_session(timeout=timeout)


def _parse_capital_time(raw: str) -> datetime:
    cleaned = raw.strip()
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    dt = datetime.fromisoformat(cleaned)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _mid_price(price_obj: Any) -> Optional[float]:
    if not isinstance(price_obj, dict):
        return None
    bid = price_obj.get("bid")
    ask = price_obj.get("ask")
    if bid is not None and ask is not None:
        return (float(bid) + float(ask)) / 2.0
    if bid is not None:
        return float(bid)
    if ask is not None:
        return float(ask)
    return None


def fetch_capital_candles(
    symbol: str,
    timeframe: Timeframe,
    include_incomplete: bool = False,
    timeout: float = 8.0,
) -> list[Candle]:
    """Fetch real-time OHLCV candles from Capital.com REST API."""
    if not is_capital_configured():
        return []

    mapped = _CAPITAL_INSTRUMENTS.get(symbol.upper())
    if mapped is None:
        return []
    epic, inst_enum = mapped

    resolution, max_bars = _RESOLUTION_MAX.get(timeframe, ("MINUTE", 1000))
    params = urllib.parse.urlencode(
        {
            "resolution": resolution,
            "max": str(max_bars),
        }
    )
    url = f"{_capital_base_url()}/api/v1/prices/{urllib.parse.quote(epic)}?{params}"

    raw_json = ""
    for attempt in range(3):
        cst, sec_token = _get_session_tokens(force_refresh=(attempt > 0), timeout=timeout)
        req = urllib.request.Request(
            url,
            headers={
                "CST": cst,
                "X-SECURITY-TOKEN": sec_token,
                "Accept": "application/json",
            },
            method="GET",
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout, context=_ssl_context()) as resp:
                raw_json = resp.read().decode("utf-8")
            with _SESSION_LOCK:
                _SESSION_CACHE["last_used"] = time.time()
            break
        except urllib.error.HTTPError as exc:
            if exc.code in (401, 403, 429, 500, 502, 503, 504) and attempt < 2:
                time.sleep(0.25 * (attempt + 1))
                continue
            raise
        except urllib.error.URLError:
            if attempt < 2:
                time.sleep(0.25 * (attempt + 1))
                continue
            raise

    data: dict[str, Any] = json.loads(raw_json)
    now_minute_utc = datetime.now(timezone.utc).replace(second=0, microsecond=0)

    candles: list[Candle] = []
    for item in data.get("prices", []):
        raw_ts = item.get("snapshotTimeUTC") or item.get("snapshotTime")
        if not raw_ts:
            continue
        ts_utc = _parse_capital_time(str(raw_ts))
        if not include_incomplete and timeframe == Timeframe.M1 and ts_utc >= now_minute_utc:
            continue

        o = _mid_price(item.get("openPrice"))
        h = _mid_price(item.get("highPrice"))
        l = _mid_price(item.get("lowPrice"))
        c = _mid_price(item.get("closePrice"))
        if o is None or h is None or l is None or c is None:
            continue

        cdl = Candle(
            instrument=inst_enum,
            timeframe=timeframe,
            timestamp=ts_utc,
            open=o,
            high=h,
            low=l,
            close=c,
            volume=float(item.get("lastTradedVolume") or 0.0),
        )
        object.__setattr__(cdl, "timeframe", timeframe)
        candles.append(cdl)

    candles.sort(key=lambda c: c.timestamp)
    return candles


def get_capital_status() -> dict[str, Any]:
    """Return Capital.com feed configuration status (without exposing credentials)."""
    return {
        "configured": is_capital_configured(),
        "env": os.environ.get("CAPITAL_ENV", "demo").strip().lower() or "demo",
        "instruments": {k: v[0] for k, v in _CAPITAL_INSTRUMENTS.items()},
    }
