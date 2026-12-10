"""
Zeussy Time & Price — 90-Minute & 30-Minute Cycle Delivery Logic.

All time boundaries strictly evaluate in New York time (America/New_York).

Session boundaries:
    Asia:     18:00 - 02:29 NY
    London:   02:30 - 06:59 NY
    NY AM:    07:00 - 11:29 NY
    NY PM:    11:30 - 16:00 NY

Cycle period: 02:30 - 16:00 NY, divided into 90-minute cycles, each
subdivided into three 30-minute cycles.

Delivery Laws:
    - 90-Minute Delivery Law: previous 90m cycle dictates how the new 90m cycle delivers.
    - 30-Minute Delivery Law: previous 30m cycle dictates how the new 30m cycle delivers.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass, field
from datetime import datetime, time, timedelta
from enum import Enum
from typing import Any, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

from .config import (
    ASIA_SESSION_END,
    ASIA_SESSION_START,
    CONFIG,
    CYCLE_PERIOD_END,
    CYCLE_PERIOD_START,
    LONDON_SESSION_END,
    LONDON_SESSION_START,
    NY_AM_SESSION_END,
    NY_AM_SESSION_START,
    NY_PM_SESSION_END,
    NY_PM_SESSION_START,
    SESSION_TZ,
    THIRTY_MIN_CYCLE_MINUTES,
    NINETY_MIN_CYCLE_MINUTES,
)
from .models import Instrument  # noqa: F401  (reserved for future cycle-candle correlation)


# ---------------------------------------------------------------------------
# Session / Cycle Enums
# ---------------------------------------------------------------------------


class SessionName(str, Enum):
    ASIA = "asia"
    LONDON = "london"
    NY_AM = "ny_am"
    NY_PM = "ny_pm"


class CycleUrgency(str, Enum):
    HIGHEST = "highest"   # PWH/PWL, PDH/PDL, London H/L, Asia H/L
    SECONDARY = "secondary"  # 90m Cycle Highs/Lows
    TERTIARY = "tertiary"   # 30m cycle (conditional only)


# ---------------------------------------------------------------------------
# Session Helpers
# ---------------------------------------------------------------------------


def _to_ny(ts: datetime) -> datetime:
    """Convert any aware datetime to New York time."""
    return ts.astimezone(SESSION_TZ)


def get_session(ny_time: datetime) -> SessionName:
    """Determine the current NY session for a given New York datetime."""
    t = ny_time.time()

    # Asia: 18:00 - 02:29 (spans midnight)
    if t >= ASIA_SESSION_START or t <= ASIA_SESSION_END:
        return SessionName.ASIA

    # London: 02:30 - 06:59
    if LONDON_SESSION_START <= t <= LONDON_SESSION_END:
        return SessionName.LONDON

    # NY AM: 07:00 - 11:29
    if NY_AM_SESSION_START <= t <= NY_AM_SESSION_END:
        return SessionName.NY_AM

    # NY PM: 11:30 - 16:00
    if NY_PM_SESSION_START <= t <= NY_PM_SESSION_END:
        return SessionName.NY_PM

    # Default fallback (outside defined sessions)
    return SessionName.ASIA



# ---------------------------------------------------------------------------
# 90-Minute / 30-Minute Cycle Math
# ---------------------------------------------------------------------------


def _cycle_start_of_day(ny_date) -> datetime:
    """Return the NY datetime of CYCLE_PERIOD_START (02:30) on the given date."""
    return datetime.combine(ny_date, CYCLE_PERIOD_START, tzinfo=SESSION_TZ)


def _compute_cycle_indices(ny_time: datetime) -> Tuple[int, int]:
    """
    Compute the 90m cycle index and 30m cycle index for a given NY time.

    The cycle period runs from 02:30 to 16:00 NY.
    Each 90m cycle contains three 30m cycles.
    """
    day_start = _cycle_start_of_day(ny_time.date())
    if ny_time < day_start:
        # Before cycle period starts — use previous day's last cycle
        prev_day = ny_time.date() - timedelta(days=1)
        prev_day_end = _cycle_start_of_day(prev_day) + timedelta(hours=13, minutes=30)  # 02:30 + 13:30 = 16:00
        total_minutes = int((prev_day_end - day_start).total_seconds() // 60)  # 780 min
        ninety_cycles = total_minutes // NINETY_MIN_CYCLE_MINUTES  # 13
        return ninety_cycles - 1, (ninety_cycles - 1) * 3 + 2

    offset = int((ny_time - day_start).total_seconds() // 60)
    ninety_cycle_index = offset // NINETY_MIN_CYCLE_MINUTES
    thirty_cycle_index = offset // THIRTY_MIN_CYCLE_MINUTES
    return ninety_cycle_index, thirty_cycle_index


def get_90m_cycle_window(ny_time: datetime) -> Tuple[datetime, datetime]:
    """Return (start, end) of the 90-minute cycle containing ny_time."""
    day_start = _cycle_start_of_day(ny_time.date())
    ninety_idx, _ = _compute_cycle_indices(ny_time)
    cycle_start = day_start + timedelta(minutes=ninety_idx * NINETY_MIN_CYCLE_MINUTES)
    cycle_end = cycle_start + timedelta(minutes=NINETY_MIN_CYCLE_MINUTES)
    return cycle_start, cycle_end


def get_30m_cycle_window(ny_time: datetime) -> Tuple[datetime, datetime]:
    """Return (start, end) of the 30-minute cycle containing ny_time."""
    day_start = _cycle_start_of_day(ny_time.date())
    _, thirty_idx = _compute_cycle_indices(ny_time)
    cycle_start = day_start + timedelta(minutes=thirty_idx * THIRTY_MIN_CYCLE_MINUTES)
    cycle_end = cycle_start + timedelta(minutes=THIRTY_MIN_CYCLE_MINUTES)
    return cycle_start, cycle_end



# ---------------------------------------------------------------------------
# Cycle State Tracking
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CycleData:
    """OHLC + Equilibrium data for a completed 90m or 30m cycle."""
    cycle_type: str
    cycle_index: int
    start_time: datetime
    end_time: datetime
    high: float
    low: float
    equilibrium: float
    close: float
    delivery_direction: Optional[str] = None


@dataclass
class CycleTracker:
    """
    Tracks completed 90m and 30m cycles with their High, Low, and Equilibrium.

    The Market Analysis Engine uses this to enforce:
      - 90-Minute Delivery Law: previous 90m cycle -> new 90m cycle.
      - 30-Minute Delivery Law: previous 30m cycle -> new 30m cycle.
    """

    def __init__(self) -> None:
        # Keyed by (cycle_type, cycle_index) -> CycleData
        self._completed_cycles: Dict[Tuple[str, int], CycleData] = {}
        self._lock = threading.Lock()

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------
    def _equilibrium(self, high: float, low: float) -> float:
        return (high + low) / 2.0

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------
    def record_cycle(
        self,
        cycle_type: str,  # "90m" or "30m"
        cycle_index: int,
        start_time: datetime,
        end_time: datetime,
        high: float,
        low: float,
        close: float,
        delivery_direction: Optional[str] = None,
    ) -> CycleData:
        """Record a completed cycle's High/Low/Equilibrium."""
        eq = self._equilibrium(high, low)
        data = CycleData(
            cycle_type=cycle_type,
            cycle_index=cycle_index,
            start_time=start_time,
            end_time=end_time,
            high=high,
            low=low,
            equilibrium=eq,
            close=close,
            delivery_direction=delivery_direction,
        )
        key = (cycle_type, cycle_index)
        with self._lock:
            self._completed_cycles[key] = data
        return data

    def get_previous_90m(self, current_index: int) -> Optional[CycleData]:
        """Get the immediately preceding 90m cycle (index - 1)."""
        with self._lock:
            return self._completed_cycles.get(("90m", current_index - 1))

    def get_previous_30m(self, current_index: int) -> Optional[CycleData]:
        """Get the immediately preceding 30m cycle (index - 1)."""
        with self._lock:
            return self._completed_cycles.get(("30m", current_index - 1))

    def get_cycle(self, cycle_type: str, cycle_index: int) -> Optional[CycleData]:
        with self._lock:
            return self._completed_cycles.get((cycle_type, cycle_index))

    def all_cycles(self) -> List[CycleData]:
        with self._lock:
            return list(self._completed_cycles.values())


@dataclass(frozen=True)
class CycleStateSnapshot:
    """Snapshot returned by get_current_cycle_state()."""
    current_time_ny: datetime
    session: SessionName
    ninety_min_cycle_index: int
    thirty_min_cycle_index: int
    ninety_min_window: Tuple[datetime, datetime]
    thirty_min_window: Tuple[datetime, datetime]
    previous_90m_cycle: Optional[CycleData]
    previous_30m_cycle: Optional[CycleData]
    # Forecast: what the delivery laws predict for the current cycle
    forecast_90m_direction: Optional[str] = None
    forecast_30m_direction: Optional[str] = None



# ---------------------------------------------------------------------------
# Public Helper: get_current_cycle_state
# ---------------------------------------------------------------------------


_cycle_tracker = CycleTracker()


def get_current_cycle_state(current_time: datetime) -> CycleStateSnapshot:
    """
    Return the current session, 90m cycle, and 30m cycle for a given time,
    while fetching the High/Low/Equilibrium of the previous 90m and 30m cycles
    to feed the delivery logic.

    Args:
        current_time: Any aware datetime (converted to NY time internally).

    Returns:
        CycleStateSnapshot with session, cycle indices, windows, and previous
        cycle data for delivery forecasting.
    """
    ny_time = _to_ny(current_time)
    session = get_session(ny_time)
    ninety_idx, thirty_idx = _compute_cycle_indices(ny_time)
    ninety_window = get_90m_cycle_window(ny_time)
    thirty_window = get_30m_cycle_window(ny_time)

    prev_90m = _cycle_tracker.get_previous_90m(ninety_idx)
    prev_30m = _cycle_tracker.get_previous_30m(thirty_idx)

    # Delivery Law forecasting
    forecast_90m = None
    if prev_90m is not None:
        forecast_90m = prev_90m.delivery_direction or _infer_direction(prev_90m)

    forecast_30m = None
    if prev_30m is not None:
        forecast_30m = prev_30m.delivery_direction or _infer_direction(prev_30m)

    return CycleStateSnapshot(
        current_time_ny=ny_time,
        session=session,
        ninety_min_cycle_index=ninety_idx,
        thirty_min_cycle_index=thirty_idx,
        ninety_min_window=ninety_window,
        thirty_min_window=thirty_window,
        previous_90m_cycle=prev_90m,
        previous_30m_cycle=prev_30m,
        forecast_90m_direction=forecast_90m,
        forecast_30m_direction=forecast_30m,
    )


def _infer_direction(cycle: CycleData) -> Optional[str]:
    """Infer delivery direction from cycle close vs equilibrium."""
    if cycle.close > cycle.equilibrium:
        return "bullish"
    if cycle.close < cycle.equilibrium:
        return "bearish"
    return "neutral"


def record_candle_for_cycles(
    instrument: str,
    timestamp: datetime,
    high: float,
    low: float,
    close: float,
    cycle_type: str,  # "90m" or "30m"
) -> None:
    """
    Convenience hook for the Data Analysis / Live agents to feed completed
    cycle aggregates into the CycleTracker. In production, this is called when
    a 90m or 30m cycle bar completes.
    """
    ny_time = _to_ny(timestamp)
    ninety_idx, thirty_idx = _compute_cycle_indices(ny_time)
    cycle_index = ninety_idx if cycle_type == "90m" else thirty_idx
    start_w, end_w = (
        get_90m_cycle_window(ny_time) if cycle_type == "90m" else get_30m_cycle_window(ny_time)
    )
    _cycle_tracker.record_cycle(
        cycle_type=cycle_type,
        cycle_index=cycle_index,
        start_time=start_w,
        end_time=end_w,
        high=high,
        low=low,
        close=close,
    )


# ---------------------------------------------------------------------------
# Liquidity Urgency Hierarchy Helpers
# ---------------------------------------------------------------------------


def urgency_of_level(level_name: str) -> CycleUrgency:
    """Return the urgency tier for a given liquidity level name."""
    highest = {
        "PWH", "PWL", "PDH", "PDL",
        "ASIA_HIGH", "ASIA_LOW",
        "LONDON_HIGH", "LONDON_LOW",
        "NY_AM_HIGH", "NY_AM_LOW",
        "NY_PM_HIGH", "NY_PM_LOW",
    }
    secondary = {"NINETY_MIN_HIGH", "NINETY_MIN_LOW", "90M_HIGH", "90M_LOW"}
    if level_name in highest:
        return CycleUrgency.HIGHEST
    if level_name in secondary:
        return CycleUrgency.SECONDARY
    return CycleUrgency.TERTIARY


def is_tertiary_30m_valid(
    imbalance_swept_higher_urgency: bool,
    imbalance_at_90m_equilibrium: bool,
) -> bool:
    """
    Tertiary (30m) urgency is only valid if:
      - the imbalance took out a higher-urgency key level, OR
      - the imbalance originates exactly at the 50% equilibrium of a previous 90m cycle.
    """
    return imbalance_swept_higher_urgency or imbalance_at_90m_equilibrium


# ---------------------------------------------------------------------------
# CashMoney Session & 90-Minute Cycle Level Computation
# ---------------------------------------------------------------------------


def compute_session_levels(candles: List[Any]) -> Dict[str, Optional[float]]:
    """Compute High/Low for Asia (18:00-02:29 continuous block), London, NY AM, and NY PM.

    Asia is NEVER split into 90m cycles — it is tracked as ONE continuous block.
    """
    levels: Dict[str, Optional[float]] = {
        "asia_high": None,
        "asia_low": None,
        "london_high": None,
        "london_low": None,
        "ny_am_high": None,
        "ny_am_low": None,
        "ny_pm_high": None,
        "ny_pm_low": None,
    }
    for c in candles:
        ny_ts = _to_ny(c.timestamp)
        sess = get_session(ny_ts)
        prefix = sess.value
        hk = f"{prefix}_high"
        lk = f"{prefix}_low"
        cur_h = levels[hk]
        cur_l = levels[lk]
        levels[hk] = c.high if cur_h is None else max(cur_h, c.high)
        levels[lk] = c.low if cur_l is None else min(cur_l, c.low)
    return levels


def compute_90m_cycle_levels(candles: List[Any]) -> List[Dict[str, Any]]:
    """Compute 90-minute cycle High/Low levels during London, NY AM, and NY PM (02:30-16:00 NY).

    Explicitly skips Asia (18:00-02:29 NY) because Asia is tracked as ONE continuous block.
    """
    buckets: Dict[Tuple[str, int], Dict[str, Any]] = {}
    for c in candles:
        ny_ts = _to_ny(c.timestamp)
        sess = get_session(ny_ts)
        if sess == SessionName.ASIA:
            continue
        ninety_idx, _ = _compute_cycle_indices(ny_ts)
        win_start, win_end = get_90m_cycle_window(ny_ts)
        key = (ny_ts.date().isoformat(), ninety_idx)
        if key not in buckets:
            buckets[key] = {
                "date": ny_ts.date().isoformat(),
                "session": sess.value,
                "cycle_index": ninety_idx,
                "session_cycle": (ninety_idx % 3) + 1,
                "start_ny": win_start.isoformat(),
                "end_ny": win_end.isoformat(),
                "high": c.high,
                "low": c.low,
                "close": c.close,
                "high_ny": ny_ts.isoformat(),
                "low_ny": ny_ts.isoformat(),
            }
        else:
            b = buckets[key]
            if c.high > b["high"]:
                b["high"] = c.high
                b["high_ny"] = ny_ts.isoformat()
            if c.low < b["low"]:
                b["low"] = c.low
                b["low_ny"] = ny_ts.isoformat()
            b["close"] = c.close
    return sorted(buckets.values(), key=lambda x: x["start_ny"])

