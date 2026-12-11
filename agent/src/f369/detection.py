"""Deterministic price-action detection engine for CashMoney (F369).

All detection is mathematical: actual OHLCV prices, timestamps, swing points,
and synchronized NQ (NAS100) / ES (US500) / YM (US30) correlation.
LLMs explain these results; they never guess whether a pattern exists.

Universal Rule — Candle Bodies Only:
  - Candle bodies tell the story; wicks are noise.
  - Every structural break, CISD confirmation, and imbalance (BISI/SIBI)
    validation MUST be evaluated using candle open/close bodies, never wicks.
  - Sweeps of key highs/lows for SMT may occur via wick or body, but
    confirmation breaks require body closes.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Dict, List, Optional, Tuple

from .config import CONFIG
from .models import (
    Candle,
    ConfirmationStatus,
    Instrument,
    PatternSignal,
    PatternType,
    Timeframe,
)


VALID_STRATEGY_POINTS = frozenset({
    "PWH", "PWL",
    "PDH", "PDL",
    "ASIA_HIGH", "ASIA_LOW",
    "LONDON_HIGH", "LONDON_LOW",
    "NY_AM_HIGH", "NY_AM_LOW",
    "NY_PM_HIGH", "NY_PM_LOW",
    "90M_HIGH", "90M_LOW",
})


def _require(candles: List[Candle], min_count: int, label: str) -> Optional[str]:
    if len(candles) < min_count:
        return f"INSUFFICIENT_DATA: {label} requires {min_count} candles, have {len(candles)}"
    return None


def _sorted(candles: List[Candle]) -> List[Candle]:
    return sorted(candles, key=lambda c: c.timestamp)


def _body_high(c: Candle) -> float:
    return max(c.open, c.close)


def _body_low(c: Candle) -> float:
    return min(c.open, c.close)


def find_swing_points(
    candles: List[Candle], lookback: int = 3
) -> Tuple[List[Candle], List[Candle]]:
    candles = _sorted(candles)
    n = len(candles)
    lb = CONFIG.detection.swing_lookback or lookback
    if n < 2 * lb + 1:
        return [], []

    swing_highs: List[Candle] = []
    swing_lows: List[Candle] = []
    tol = CONFIG.detection.swing_tolerance

    for i in range(lb, n - lb):
        window = candles[i - lb : i + lb + 1]
        center = candles[i]
        highs = [c.high for c in window]
        lows = [c.low for c in window]
        if center.high >= max(highs) - tol and all(center.high >= h - tol for h in highs):
            swing_highs.append(center)
        if center.low <= min(lows) + tol and all(center.low <= l + tol for l in lows):
            swing_lows.append(center)
    return swing_highs, swing_lows


def liquidity_levels_from_swings(
    swing_highs: List[Candle], swing_lows: List[Candle], buffer_ticks: Optional[float] = None
) -> dict:
    buf = buffer_ticks if buffer_ticks is not None else CONFIG.detection.liquidity_buffer_ticks
    return {
        "buy_side_liquidity": [c.high + buf for c in swing_highs],
        "sell_side_liquidity": [c.low - buf for c in swing_lows],
        "swing_highs": [c.high for c in swing_highs],
        "swing_lows": [c.low for c in swing_lows],
    }


@dataclass
class SMTResult:
    confirmed: bool
    status: ConfirmationStatus
    instrument_took_liquidity: Optional[Instrument]
    instrument_failed: Optional[Instrument]
    nq_level: Optional[float]
    es_level: Optional[float]
    criteria: str
    nq_candle: Optional[Candle] = None
    es_candle: Optional[Candle] = None
    ym_candle: Optional[Candle] = None
    ym_level: Optional[float] = None
    direction: Optional[str] = None  # "bullish" or "bearish"
    strategy_point: Optional[str] = None


def detect_smt(
    nq_candles: List[Candle],
    es_candles: List[Candle],
    ym_candles: Optional[List[Candle]] = None,
    strategy_point: Optional[str] = None,
    key_levels: Optional[Dict[str, Dict[str, float]]] = None,
) -> SMTResult:
    """Detect Bearish or Bullish SMT across NQ (NAS100), ES (US500), and optionally YM (US30).

    - Bearish SMT: NQ (or one index) sweeps a valid key high, while ES or YM fails.
    - Bullish SMT: NQ (or one index) sweeps a valid key low, while ES or YM fails.
    - If ``strategy_point`` is supplied, it must be in VALID_STRATEGY_POINTS; otherwise SMT is ignored.
    """
    if strategy_point is not None and strategy_point.upper() not in VALID_STRATEGY_POINTS:
        return SMTResult(
            confirmed=False,
            status=ConfirmationStatus.REJECTED,
            instrument_took_liquidity=None,
            instrument_failed=None,
            nq_level=None,
            es_level=None,
            criteria=f"SMT ignored: '{strategy_point}' is not a valid Strategy Point",
            strategy_point=strategy_point,
        )

    err = _require(nq_candles, 2, "SMT NQ") or _require(es_candles, 2, "SMT ES")
    if err:
        return SMTResult(
            confirmed=False,
            status=ConfirmationStatus.INSUFFICIENT_DATA,
            instrument_took_liquidity=None,
            instrument_failed=None,
            nq_level=None,
            es_level=None,
            criteria=err,
            strategy_point=strategy_point,
        )

    nq = _sorted(nq_candles)[-1]
    es = _sorted(es_candles)[-1]
    ym = _sorted(ym_candles)[-1] if ym_candles and len(ym_candles) >= 2 else None

    if abs((nq.timestamp - es.timestamp).total_seconds()) > 60:
        return SMTResult(
            confirmed=False,
            status=ConfirmationStatus.INSUFFICIENT_DATA,
            instrument_took_liquidity=None,
            instrument_failed=None,
            nq_level=None,
            es_level=None,
            criteria="NQ and ES candles are not timestamp-synchronized",
            nq_candle=nq,
            es_candle=es,
            ym_candle=ym,
            strategy_point=strategy_point,
        )

    if ym is not None and abs((nq.timestamp - ym.timestamp).total_seconds()) > 60:
        ym = None  # Ignore desynchronized YM bar rather than failing NQ/ES

    # Resolve reference buy-side (high) and sell-side (low) levels
    nq_high_ref: Optional[float] = None
    es_high_ref: Optional[float] = None
    ym_high_ref: Optional[float] = None
    nq_low_ref: Optional[float] = None
    es_low_ref: Optional[float] = None
    ym_low_ref: Optional[float] = None

    if key_levels:
        nq_high_ref = key_levels.get("NQ", {}).get("high")
        es_high_ref = key_levels.get("ES", {}).get("high")
        ym_high_ref = key_levels.get("YM", {}).get("high")
        nq_low_ref = key_levels.get("NQ", {}).get("low")
        es_low_ref = key_levels.get("ES", {}).get("low")
        ym_low_ref = key_levels.get("YM", {}).get("low")

    if nq_high_ref is None or es_high_ref is None or nq_low_ref is None or es_low_ref is None:
        nq_highs, nq_lows = find_swing_points(nq_candles)
        es_highs, es_lows = find_swing_points(es_candles)
        nq_lvls = liquidity_levels_from_swings(nq_highs, nq_lows)
        es_lvls = liquidity_levels_from_swings(es_highs, es_lows)
        if nq_high_ref is None and nq_lvls["buy_side_liquidity"]:
            nq_high_ref = nq_lvls["buy_side_liquidity"][-1]
        if es_high_ref is None and es_lvls["buy_side_liquidity"]:
            es_high_ref = es_lvls["buy_side_liquidity"][-1]
        if nq_low_ref is None and nq_lvls["sell_side_liquidity"]:
            nq_low_ref = nq_lvls["sell_side_liquidity"][-1]
        if es_low_ref is None and es_lvls["sell_side_liquidity"]:
            es_low_ref = es_lvls["sell_side_liquidity"][-1]
        if ym is not None and ym_candles is not None and (ym_high_ref is None or ym_low_ref is None):
            ym_highs, ym_lows = find_swing_points(ym_candles)
            ym_lvls = liquidity_levels_from_swings(ym_highs, ym_lows)
            if ym_high_ref is None and ym_lvls["buy_side_liquidity"]:
                ym_high_ref = ym_lvls["buy_side_liquidity"][-1]
            if ym_low_ref is None and ym_lvls["sell_side_liquidity"]:
                ym_low_ref = ym_lvls["sell_side_liquidity"][-1]

    # 1) Check Bearish SMT (key high swept by one index, while ES or YM fails)
    if nq_high_ref is not None and es_high_ref is not None:
        nq_took_h = nq.high > nq_high_ref
        es_took_h = es.high > es_high_ref
        ym_took_h = (ym.high > ym_high_ref) if (ym is not None and ym_high_ref is not None) else None

        sweeps_h = {"NQ": nq_took_h, "ES": es_took_h}
        if ym_took_h is not None:
            sweeps_h["YM"] = ym_took_h

        takers_h = [k for k, v in sweeps_h.items() if v]
        failers_h = [k for k, v in sweeps_h.items() if not v]
        if takers_h and failers_h:
            took_inst = Instrument(takers_h[0])
            fail_inst = Instrument(failers_h[0])
            sp_tag = f" at {strategy_point}" if strategy_point else ""
            if took_inst == Instrument.NQ and fail_inst == Instrument.ES:
                criteria = (
                    f"NQ pierced its liquidity {nq_high_ref:.2f} (took); "
                    f"ES did not pierce {es_high_ref:.2f} (failed){sp_tag}"
                )
            else:
                criteria = (
                    f"Bearish SMT{sp_tag}: {', '.join(takers_h)} swept high while "
                    f"{', '.join(failers_h)} failed to take its high"
                )
            return SMTResult(
                confirmed=True,
                status=ConfirmationStatus.CONFIRMED,
                instrument_took_liquidity=took_inst,
                instrument_failed=fail_inst,
                nq_level=nq_high_ref,
                es_level=es_high_ref,
                ym_level=ym_high_ref,
                criteria=criteria,
                nq_candle=nq,
                es_candle=es,
                ym_candle=ym,
                direction="bearish",
                strategy_point=strategy_point,
            )

    # 2) Check Bullish SMT (key low swept by one index, while ES or YM fails)
    if nq_low_ref is not None and es_low_ref is not None:
        nq_took_l = nq.low < nq_low_ref
        es_took_l = es.low < es_low_ref
        ym_took_l = (ym.low < ym_low_ref) if (ym is not None and ym_low_ref is not None) else None

        sweeps_l = {"NQ": nq_took_l, "ES": es_took_l}
        if ym_took_l is not None:
            sweeps_l["YM"] = ym_took_l

        takers_l = [k for k, v in sweeps_l.items() if v]
        failers_l = [k for k, v in sweeps_l.items() if not v]
        if takers_l and failers_l:
            took_inst = Instrument(takers_l[0])
            fail_inst = Instrument(failers_l[0])
            sp_tag = f" at {strategy_point}" if strategy_point else ""
            criteria = (
                f"Bullish SMT{sp_tag}: {', '.join(takers_l)} swept low while "
                f"{', '.join(failers_l)} failed to take its low"
            )
            return SMTResult(
                confirmed=True,
                status=ConfirmationStatus.CONFIRMED,
                instrument_took_liquidity=took_inst,
                instrument_failed=fail_inst,
                nq_level=nq_low_ref,
                es_level=es_low_ref,
                ym_level=ym_low_ref,
                criteria=criteria,
                nq_candle=nq,
                es_candle=es,
                ym_candle=ym,
                direction="bullish",
                strategy_point=strategy_point,
            )

    criteria = "All monitored markets aligned on liquidity — no SMT divergence"
    return SMTResult(
        confirmed=False,
        status=ConfirmationStatus.REJECTED,
        instrument_took_liquidity=None,
        instrument_failed=None,
        nq_level=nq_high_ref,
        es_level=es_high_ref,
        ym_level=ym_high_ref,
        criteria=criteria,
        nq_candle=nq,
        es_candle=es,
        ym_candle=ym,
        strategy_point=strategy_point,
    )


def detect_no_smt_continuation(
    daily_bias: str,
    nq_candle: Candle,
    es_candle: Candle,
    ym_candle: Optional[Candle],
    pdh_by_inst: Dict[str, float],
    pdl_by_inst: Dict[str, float],
) -> Dict[str, object]:
    """1H No-SMT Continuation Rule:
    If Daily orderflow is bearish and PDH is swept by ALL three markets (NAS100,
    US500, US30) with NO SMT, no reversal is signaled — intraday bias shifts
    short-term bullish until price sweeps a key liquidity pool or reaches a key
    imbalance. (Vice versa for bullish Daily orderflow when PDL is swept by all
    three markets without SMT.)
    """
    bias = (daily_bias or "neutral").lower()
    nq_pdh = pdh_by_inst.get("NQ")
    es_pdh = pdh_by_inst.get("ES")
    ym_pdh = pdh_by_inst.get("YM")

    nq_pdl = pdl_by_inst.get("NQ")
    es_pdl = pdl_by_inst.get("ES")
    ym_pdl = pdl_by_inst.get("YM")

    if bias == "bearish" and nq_pdh is not None and es_pdh is not None:
        all_swept_pdh = (
            nq_candle.high > nq_pdh
            and es_candle.high > es_pdh
            and (ym_candle is None or ym_pdh is None or ym_candle.high > ym_pdh)
        )
        if all_swept_pdh:
            return {
                "continuation_shift": True,
                "intraday_bias": "short_term_bullish",
                "reason": "Daily bearish, but PDH swept by all 3 markets (no SMT) -> short-term bullish continuation until key liquidity/imbalance",
            }

    if bias == "bullish" and nq_pdl is not None and es_pdl is not None:
        all_swept_pdl = (
            nq_candle.low < nq_pdl
            and es_candle.low < es_pdl
            and (ym_candle is None or ym_pdl is None or ym_candle.low < ym_pdl)
        )
        if all_swept_pdl:
            return {
                "continuation_shift": True,
                "intraday_bias": "short_term_bearish",
                "reason": "Daily bullish, but PDL swept by all 3 markets (no SMT) -> short-term bearish continuation until key liquidity/imbalance",
            }

    return {
        "continuation_shift": False,
        "intraday_bias": bias,
        "reason": "Aligned with Daily orderflow",
    }


@dataclass
class SMRResult:
    confirmed: bool
    status: ConfirmationStatus
    nq_swing_high: Optional[float]
    nq_swing_low: Optional[float]
    es_swing_high: Optional[float]
    es_swing_low: Optional[float]
    divergence: Optional[str]
    criteria: str
    nq_candle: Optional[Candle] = None
    es_candle: Optional[Candle] = None


def detect_smr(
    nq_candles: List[Candle], es_candles: List[Candle]
) -> SMRResult:
    """Detect 1m SMR (Smart Money Reversal).

    Supports both CashMoney 1m body-close SMR leaving BISI/SIBI and swing-divergence
    checks for backwards compatibility.
    """
    err = _require(nq_candles, 2, "SMR NQ") or _require(es_candles, 2, "SMR ES")
    if err:
        return SMRResult(
            confirmed=False,
            status=ConfirmationStatus.INSUFFICIENT_DATA,
            nq_swing_high=None,
            nq_swing_low=None,
            es_swing_high=None,
            es_swing_low=None,
            divergence=None,
            criteria=err,
        )

    nq = _sorted(nq_candles)
    es = _sorted(es_candles)

    if abs((nq[-1].timestamp - es[-1].timestamp).total_seconds()) > 60:
        return SMRResult(
            confirmed=False,
            status=ConfirmationStatus.INSUFFICIENT_DATA,
            nq_swing_high=None,
            nq_swing_low=None,
            es_swing_high=None,
            es_swing_low=None,
            divergence=None,
            criteria="NQ and ES 1m candles are not timestamp-synchronized",
            nq_candle=nq[-1],
            es_candle=es[-1],
        )

    nq_highs, nq_lows = find_swing_points(nq)
    es_highs, es_lows = find_swing_points(es)

    nq_sh = nq_highs[-1].high if nq_highs else None
    nq_sl = nq_lows[-1].low if nq_lows else None
    es_sh = es_highs[-1].high if es_highs else None
    es_sl = es_lows[-1].low if es_lows else None

    divergence = "none"
    criteria = ""
    confirmed = False

    # CashMoney 1m SMR body-close + BISI/SIBI check on recent candles
    fvg = detect_fvg(nq)
    latest = nq[-1]
    if fvg.confirmed and fvg.fvg_type == "bullish" and nq_sh is not None and latest.close > nq_sh:
        confirmed = True
        divergence = "bullish"
        criteria = (
            f"Bullish 1m SMR: candle body close {latest.close:.2f} > swing high {nq_sh:.2f} "
            f"leaving BISI [{fvg.bottom:.2f}, {fvg.top:.2f}]"
        )
    elif fvg.confirmed and fvg.fvg_type == "bearish" and nq_sl is not None and latest.close < nq_sl:
        confirmed = True
        divergence = "bearish"
        criteria = (
            f"Bearish 1m SMR: candle body close {latest.close:.2f} < swing low {nq_sl:.2f} "
            f"leaving SIBI [{fvg.bottom:.2f}, {fvg.top:.2f}]"
        )
    elif (
        nq_sh is not None
        and es_sh is not None
        and nq_sl is not None
        and es_sl is not None
        and len(nq_highs) >= 2
        and len(es_highs) >= 2
    ):
        nq_prev_sh = nq_highs[-2].high
        es_prev_sh = es_highs[-2].high
        nq_hh = nq_sh > nq_prev_sh
        nq_lh = nq_sh < nq_prev_sh
        es_hh = es_sh > es_prev_sh
        es_lh = es_sh < es_prev_sh

        if (nq_hh and es_lh) or (nq_lh and es_hh):
            confirmed = True
            if nq_hh and es_lh:
                divergence = "bearish"
                criteria = (
                    f"NQ higher high ({nq_sh:.2f}>{nq_prev_sh:.2f}) while ES lower high "
                    f"({es_sh:.2f}<{es_prev_sh:.2f}) — bearish SMR divergence"
                )
            else:
                divergence = "bullish"
                criteria = (
                    f"NQ lower high ({nq_sh:.2f}<{nq_prev_sh:.2f}) while ES higher high "
                    f"({es_sh:.2f}>{es_prev_sh:.2f}) — bullish SMR divergence"
                )
        else:
            criteria = "NQ and ES swing directions aligned — no SMR divergence"

    return SMRResult(
        confirmed=confirmed,
        status=ConfirmationStatus.CONFIRMED if confirmed else ConfirmationStatus.REJECTED,
        nq_swing_high=nq_sh,
        nq_swing_low=nq_sl,
        es_swing_high=es_sh,
        es_swing_low=es_sl,
        divergence=divergence,
        criteria=criteria,
        nq_candle=nq[-1],
        es_candle=es[-1],
    )


@dataclass
class CISDResult:
    confirmed: bool
    status: ConfirmationStatus
    opposing_candle: Optional[Candle]
    break_candle: Optional[Candle]
    break_level: Optional[float]
    break_price: Optional[float]
    criteria: str


def detect_cisd(
    candles: List[Candle],
    opposing_candle: Candle,
    break_candle: Candle,
) -> CISDResult:
    """Detect 1m CISD (Change in State of Delivery).

    Strict Body-Close Rule:
      - Bullish CISD: Full 1m candle body close ABOVE the high/delivery swing that formed the swept low.
      - Bearish CISD: Full 1m candle body close BELOW the low/delivery swing that formed the swept high.
      - Wicks are noise and NEVER confirm CISD.
    """
    require_body = CONFIG.cisd.structure_break_require_body_close

    if break_candle.is_bullish:
        break_level = opposing_candle.high
    else:
        break_level = opposing_candle.low

    if require_body:
        if break_candle.is_bullish:
            broke = break_candle.close > break_level
        else:
            broke = break_candle.close < break_level
        criteria = (
            f"CISD body-close rule: break_candle.close {break_candle.close:.2f} "
            f"{'>' if break_candle.is_bullish else '<'} break_level {break_level:.2f} -> {broke}"
        )
    else:
        if break_candle.is_bullish:
            broke = break_candle.high > break_level
        else:
            broke = break_candle.low < break_level
        extreme = break_candle.high if break_candle.is_bullish else break_candle.low
        criteria = (
            f"CISD wick rule: break_candle extreme {extreme:.2f} "
            f"{'>' if break_candle.is_bullish else '<'} break_level {break_level:.2f} -> {broke}"
        )

    confirmed = bool(broke)
    return CISDResult(
        confirmed=confirmed,
        status=ConfirmationStatus.CONFIRMED if confirmed else ConfirmationStatus.REJECTED,
        opposing_candle=opposing_candle,
        break_candle=break_candle,
        break_level=break_level,
        break_price=(
            break_candle.close if require_body else
            (break_candle.high if break_candle.is_bullish else break_candle.low)
        ),
        criteria=criteria,
    )


@dataclass
class FVGResult:
    confirmed: bool
    status: ConfirmationStatus
    fvg_type: Optional[str]  # "bullish" (BISI) or "bearish" (SIBI)
    top: Optional[float]
    bottom: Optional[float]
    mitigation_status: str
    criteria: str
    candle1: Optional[Candle] = None
    candle2: Optional[Candle] = None
    candle3: Optional[Candle] = None


def detect_fvg(candles: List[Candle]) -> FVGResult:
    """Detect three-candle FVG (BISI for bullish, SIBI for bearish)."""
    err = _require(candles, 3, "FVG")
    if err:
        return FVGResult(
            confirmed=False,
            status=ConfirmationStatus.INSUFFICIENT_DATA,
            fvg_type=None,
            top=None,
            bottom=None,
            mitigation_status="unknown",
            criteria=err,
        )

    c1, c2, c3 = _sorted(candles)[-3:]

    fvg_type: Optional[str] = None
    top: Optional[float] = None
    bottom: Optional[float] = None
    criteria = ""

    if c3.low > c1.high:
        fvg_type = "bullish"
        bottom = c1.high
        top = c3.low
        criteria = f"Bullish FVG (BISI): c3.low {c3.low:.2f} > c1.high {c1.high:.2f}; gap [{bottom:.2f}, {top:.2f}]"
    elif c3.high < c1.low:
        fvg_type = "bearish"
        top = c1.low
        bottom = c3.high
        criteria = f"Bearish FVG (SIBI): c3.high {c3.high:.2f} < c1.low {c1.low:.2f}; gap [{bottom:.2f}, {top:.2f}]"
    else:
        criteria = "No three-candle imbalance — no FVG"

    confirmed = fvg_type is not None
    mitigation_status = "unmitigated" if confirmed else "none"

    return FVGResult(
        confirmed=confirmed,
        status=ConfirmationStatus.CONFIRMED if confirmed else ConfirmationStatus.REJECTED,
        fvg_type=fvg_type,
        top=top,
        bottom=bottom,
        mitigation_status=mitigation_status,
        criteria=criteria,
        candle1=c1,
        candle2=c2,
        candle3=c3,
    )


def detect_ifvg(
    candles: List[Candle], prior_fvg: FVGResult
) -> FVGResult:
    result = detect_fvg(candles)
    if result.confirmed:
        result.criteria = f"iFVG (inversion of prior {prior_fvg.fvg_type} FVG): " + result.criteria
    return result


def check_dol_partial_hit(
    direction: str,
    dol_by_instrument: Dict[str, Optional[float]],
    latest_candles: Dict[str, Optional[Candle]],
) -> Dict[str, object]:
    """Partial Alert Rule:
    While monitoring a confirmed setup toward DOL across NAS100 (NQ), US500 (ES),
    and US30 (YM), the moment ANY one market takes/reaches the DOL ahead of the
    others, trigger an immediate Take Partial Profit Alert.
    """
    dir_l = (direction or "").lower()
    hit_instruments: List[str] = []
    pending_instruments: List[str] = []

    for inst in ("NQ", "ES", "YM"):
        c = latest_candles.get(inst)
        dol = dol_by_instrument.get(inst)
        if c is None or dol is None:
            continue
        if dir_l in ("long", "bullish"):
            reached = c.high >= dol
        elif dir_l in ("short", "bearish"):
            reached = c.low <= dol
        else:
            reached = False
        if reached:
            hit_instruments.append(inst)
        else:
            pending_instruments.append(inst)

    if hit_instruments and pending_instruments:
        return {
            "take_partial": True,
            "hit_first": hit_instruments,
            "still_pending": pending_instruments,
            "reason": f"{', '.join(hit_instruments)} reached DOL ahead of {', '.join(pending_instruments)} — Take Partial Profit!",
        }
    return {
        "take_partial": False,
        "hit_first": hit_instruments,
        "still_pending": pending_instruments,
        "reason": "DOL not yet reached asymmetrically",
    }


def detect_post_smt_smr_and_cisd(
    bars_1m: List[Candle],
    smt_ts: datetime,
    smt_dir: str,
) -> Dict[str, object]:
    """CashMoney strict 1m SMR & CISD sequence after an SMT.

    - Bearish (key high taken + Bearish SMT):
      1. Identify the 1m low (and its candle body) that formed the swept high.
      2. SMR (occurs ONCE): First 3-candle bearish imbalance (SIBI: c3.high < c1.low)
         after that high whose displacement body breaks below the body of that 1m low.
      3. CISD (occurs ONCE, strictly at/after SMR): First full 1m candle body close
         below that 1m low (which now acts as resistance).

    - Bullish (key low taken + Bullish SMT):
      1. Identify the 1m high (and its candle body) that formed the swept low.
      2. SMR (occurs ONCE): First 3-candle bullish imbalance (BISI: c3.low > c1.high)
         after that low whose displacement body breaks above the body of that 1m high.
      3. CISD (occurs ONCE, strictly at/after SMR): First full 1m candle body close
         above that 1m high (which now acts as support).
    """
    bars = _sorted(bars_1m)
    if len(bars) < 6:
        return {"smr": None, "cisd": None}

    dir_l = (smt_dir or "").lower()
    if dir_l not in ("bullish", "bearish"):
        return {"smr": None, "cisd": None}

    # Find the 1m sweep window around smt_ts ([smt_ts - 15m, smt_ts + 15m])
    win_idxs = [
        i for i, c in enumerate(bars)
        if abs((c.timestamp - smt_ts).total_seconds()) <= 900
    ]
    if not win_idxs:
        post = [i for i, c in enumerate(bars) if c.timestamp >= smt_ts]
        if not post:
            return {"smr": None, "cisd": None}
        win_idxs = post[:15]

    if dir_l == "bearish":
        # 1. Swept 1m high and the 1m low that formed that high
        sweep_idx = max(win_idxs, key=lambda i: bars[i].high)
        look_start = max(0, sweep_idx - 15)
        origin_idx = min(range(look_start, sweep_idx + 1), key=lambda i: bars[i].low)
        origin_c = bars[origin_idx]
        origin_body = _body_low(origin_c)
        origin_level = origin_c.low

        smr_idx: Optional[int] = None
        smr_fvg: Optional[FVGResult] = None
        for idx in range(max(2, sweep_idx + 1), len(bars)):
            c1, c2, c3 = bars[idx - 2], bars[idx - 1], bars[idx]
            if c3.timestamp < smt_ts:
                continue
            if c3.high < c1.low and (c2.close < origin_body or c3.close < origin_body):
                smr_idx = idx
                smr_fvg = FVGResult(
                    confirmed=True,
                    status=ConfirmationStatus.CONFIRMED,
                    fvg_type="bearish",
                    top=c1.low,
                    bottom=c3.high,
                    mitigation_status="unmitigated",
                    criteria=(
                        f"Bearish 1m SMR: SIBI [{c3.high:.2f}, {c1.low:.2f}] took 1m low body "
                        f"{origin_body:.2f} (from {origin_c.ny_timestamp().strftime('%H:%M')} NY)"
                    ),
                    candle1=c1,
                    candle2=c2,
                    candle3=c3,
                )
                break

        cisd_idx: Optional[int] = None
        if smr_idx is not None:
            for idx in range(smr_idx, len(bars)):
                bc = bars[idx]
                if bc.close < bc.open and bc.close < origin_level:
                    cisd_idx = idx
                    break

        return {
            "smr": {
                "idx": smr_idx,
                "candle": bars[smr_idx],
                "level": origin_body,
                "fvg": smr_fvg,
                "criteria": smr_fvg.criteria if smr_fvg else "",
            } if smr_idx is not None else None,
            "cisd": {
                "idx": cisd_idx,
                "candle": bars[cisd_idx],
                "level": origin_level,
                "criteria": (
                    f"Bearish 1m CISD: body close {bars[cisd_idx].close:.2f} < 1m low "
                    f"{origin_level:.2f} (now resistance)"
                ),
            } if cisd_idx is not None else None,
        }

    # Bullish: key low taken -> 1m high that formed that low
    sweep_idx = min(win_idxs, key=lambda i: bars[i].low)
    look_start = max(0, sweep_idx - 15)
    origin_idx = max(range(look_start, sweep_idx + 1), key=lambda i: bars[i].high)
    origin_c = bars[origin_idx]
    origin_body = _body_high(origin_c)
    origin_level = origin_c.high

    smr_idx = None
    smr_fvg = None
    for idx in range(max(2, sweep_idx + 1), len(bars)):
        c1, c2, c3 = bars[idx - 2], bars[idx - 1], bars[idx]
        if c3.timestamp < smt_ts:
            continue
        if c3.low > c1.high and (c2.close > origin_body or c3.close > origin_body):
            smr_idx = idx
            smr_fvg = FVGResult(
                confirmed=True,
                status=ConfirmationStatus.CONFIRMED,
                fvg_type="bullish",
                top=c3.low,
                bottom=c1.high,
                mitigation_status="unmitigated",
                criteria=(
                    f"Bullish 1m SMR: BISI [{c1.high:.2f}, {c3.low:.2f}] took 1m high body "
                    f"{origin_body:.2f} (from {origin_c.ny_timestamp().strftime('%H:%M')} NY)"
                ),
                candle1=c1,
                candle2=c2,
                candle3=c3,
            )
            break

    cisd_idx = None
    if smr_idx is not None:
        for idx in range(smr_idx, len(bars)):
            bc = bars[idx]
            if bc.close > bc.open and bc.close > origin_level:
                cisd_idx = idx
                break

    return {
        "smr": {
            "idx": smr_idx,
            "candle": bars[smr_idx],
            "level": origin_body,
            "fvg": smr_fvg,
            "criteria": smr_fvg.criteria if smr_fvg else "",
        } if smr_idx is not None else None,
        "cisd": {
            "idx": cisd_idx,
            "candle": bars[cisd_idx],
            "level": origin_level,
            "criteria": (
                f"Bullish 1m CISD: body close {bars[cisd_idx].close:.2f} > 1m high "
                f"{origin_level:.2f} (now support)"
            ),
        } if cisd_idx is not None else None,
    }
