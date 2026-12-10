"""Live Agent — Manual Trade Assistant & Readiness Brief across NAS100, US500, US30.

Monitors NQ (NAS100), ES (US500), and YM (US30) using deterministic Python
detection (SMT at Strategy Points -> 1m SMR body-close + BISI/SIBI -> 1m CISD
body-close -> FVG/iFVG entry). Never guesses patterns or makes trade decisions.

Provides on-demand pre-session / intraday bias checks (Daily -> 1H -> 15m),
session liquidity maps, and manual trade checklists for manual execution.
"""

from __future__ import annotations

from datetime import datetime
import time
from typing import Any, Dict, List, Optional

from ..bus import MessageBus
from ..config import SESSION_TZ, TRADINGVIEW_CHART_URL
from ..cycle_delivery import (
    compute_90m_cycle_levels,
    compute_session_levels,
    get_current_cycle_state,
)
from ..detection import (
    check_dol_partial_hit,
    detect_cisd,
    detect_fvg,
    detect_no_smt_continuation,
    detect_smr,
    detect_smt,
)
from ..engine import engine
from ..models import Candle, ConfirmationStatus, Instrument, PatternType, Timeframe
from ..sync import synchronizer
from .base import BaseAgent


class LiveAgent(BaseAgent):
    def __init__(self, bus: Optional[MessageBus] = None) -> None:
        super().__init__("live_agent", bus)
        self._nq_window: List[Candle] = []
        self._es_window: List[Candle] = []
        self._ym_window: List[Candle] = []
        self._active_setup_id: Optional[str] = None
        self._last_brief_fetch_ts: float = 0.0

    async def tick(self) -> None:
        self.refresh_context()
        await self._process_latest_candles()

    async def _process_latest_candles(self) -> None:
        nq_list = synchronizer.nq_candles.get(Timeframe.M1, [])
        es_list = synchronizer.es_candles.get(Timeframe.M1, [])
        ym_list = synchronizer.ym_candles.get(Timeframe.M1, [])
        if not nq_list or not es_list:
            return

        latest_nq = nq_list[-1]
        latest_es = es_list[-1]
        latest_ym = ym_list[-1] if ym_list else None

        self._nq_window.append(latest_nq)
        self._es_window.append(latest_es)
        if latest_ym is not None:
            self._ym_window.append(latest_ym)

        if len(self._nq_window) > 200:
            self._nq_window = self._nq_window[-200:]
        if len(self._es_window) > 200:
            self._es_window = self._es_window[-200:]
        if len(self._ym_window) > 200:
            self._ym_window = self._ym_window[-200:]

        setup = self._ensure_setup()

        # --- SMT across NQ, ES, YM ---
        smt = detect_smt(self._nq_window, self._es_window, self._ym_window or None)
        if smt.status in {ConfirmationStatus.CONFIRMED, ConfirmationStatus.REJECTED}:
            await self.publish(
                "pattern.detected",
                {
                    "setup_id": setup.setup_id,
                    "pattern_type": PatternType.SMT.value,
                    "instrument": Instrument.NQ.value,
                    "timeframe": Timeframe.M1.value,
                    "timestamp": latest_nq.timestamp.isoformat(),
                    "price_levels": {
                        "nq_level": smt.nq_level,
                        "es_level": smt.es_level,
                        "ym_level": smt.ym_level,
                    },
                    "detection_criteria": smt.criteria,
                    "confirmation_status": smt.status.value,
                    "metadata": {
                        "direction": smt.direction,
                        "strategy_point": smt.strategy_point,
                        "took_liquidity": smt.instrument_took_liquidity.value if smt.instrument_took_liquidity else None,
                        "failed_liquidity": smt.instrument_failed.value if smt.instrument_failed else None,
                    },
                },
            )

        # --- SMR (1-minute body-close + BISI/SIBI) ---
        smr = detect_smr(self._nq_window, self._es_window)
        if smr.confirmed:
            await self.publish(
                "pattern.detected",
                {
                    "setup_id": setup.setup_id,
                    "pattern_type": PatternType.SMR.value,
                    "instrument": Instrument.NQ.value,
                    "timeframe": Timeframe.M1.value,
                    "timestamp": latest_nq.timestamp.isoformat(),
                    "price_levels": {
                        "nq_swing_high": smr.nq_swing_high,
                        "nq_swing_low": smr.nq_swing_low,
                        "es_swing_high": smr.es_swing_high,
                        "es_swing_low": smr.es_swing_low,
                    },
                    "detection_criteria": smr.criteria,
                    "confirmation_status": smr.status.value,
                    "metadata": {"divergence": smr.divergence},
                },
            )

        # --- CISD (1m body-close only) ---
        cisd = self._detect_cisd_from_window()
        if cisd and cisd.confirmed:
            await self.publish(
                "pattern.detected",
                {
                    "setup_id": setup.setup_id,
                    "pattern_type": PatternType.CISD.value,
                    "instrument": Instrument.NQ.value,
                    "timeframe": Timeframe.M1.value,
                    "timestamp": latest_nq.timestamp.isoformat(),
                    "price_levels": {
                        "break_level": cisd.break_level,
                        "break_price": cisd.break_price,
                    },
                    "detection_criteria": cisd.criteria,
                    "confirmation_status": cisd.status.value,
                    "metadata": {},
                },
            )

        # --- FVG / iFVG ---
        fvg = detect_fvg(self._nq_window)
        if fvg.confirmed:
            pattern_type = PatternType.iFVG if fvg.mitigation_status == "inverted" else PatternType.FVG
            await self.publish(
                "pattern.detected",
                {
                    "setup_id": setup.setup_id,
                    "pattern_type": pattern_type.value,
                    "instrument": Instrument.NQ.value,
                    "timeframe": Timeframe.M1.value,
                    "timestamp": latest_nq.timestamp.isoformat(),
                    "price_levels": {"top": fvg.top, "bottom": fvg.bottom},
                    "detection_criteria": fvg.criteria,
                    "confirmation_status": fvg.status.value,
                    "metadata": {
                        "fvg_type": fvg.fvg_type,
                        "mitigation_status": fvg.mitigation_status,
                    },
                },
            )

    def _ensure_live_candles(self, force: bool = False) -> None:
        """Populate or refresh synchronizer with live yfinance D1/H1/M15 candles."""
        from ..run_f369 import fetch_candles  # lazy import avoids circular dependency

        stale = force or (time.time() - self._last_brief_fetch_ts) > 30
        inst_map = (
            ("NQ=F", synchronizer.nq_candles),
            ("ES=F", synchronizer.es_candles),
            ("YM=F", synchronizer.ym_candles),
        )
        any_fetched = False
        for yf_sym, store in inst_map:
            for tf in (Timeframe.D1, Timeframe.H1, Timeframe.M15):
                if stale or not store.get(tf):
                    try:
                        fetched = fetch_candles(yf_sym, tf)
                        if fetched:
                            store[tf] = fetched
                            any_fetched = True
                    except Exception:
                        pass
        if any_fetched or stale:
            self._last_brief_fetch_ts = time.time()

    def get_readiness_brief(
        self,
        now_utc: Optional[datetime] = None,
        symbol: str = "NQ=F",
        force_refresh: bool = False,
    ) -> Dict[str, Any]:
        """Generate an on-demand, deterministic CashMoney readiness brief:
        - Daily -> 1H -> 15m bias (body-close + HTF levels + 1H No-SMT Continuation rule)
        - PDH / PDL sweep status across NAS100 (NQ=F), US500 (ES=F), US30 (YM=F)
        - Session liquidity map & 90m cycle levels
        - Manual execution checklist
        """
        self._ensure_live_candles(force=force_refresh)

        now = now_utc or datetime.now(SESSION_TZ)
        ny_now = now.astimezone(SESSION_TZ)
        cycle_state = get_current_cycle_state(ny_now)

        sym_u = (symbol or "NQ=F").upper().strip()
        if sym_u not in ("NQ=F", "ES=F", "YM=F"):
            sym_u = "NQ=F"

        store_by_sym = {
            "NQ=F": synchronizer.nq_candles,
            "ES=F": synchronizer.es_candles,
            "YM=F": synchronizer.ym_candles,
        }
        label_by_sym = {
            "NQ=F": "NAS100 (NQ)",
            "ES=F": "US500 (ES)",
            "YM=F": "US30 (YM)",
        }

        primary_store = store_by_sym[sym_u]
        p_1d = primary_store.get(Timeframe.D1, [])
        p_1h = primary_store.get(Timeframe.H1, [])
        p_15m = primary_store.get(Timeframe.M15, [])

        session_map = compute_session_levels(p_15m) if p_15m else {}
        cycles_90m = compute_90m_cycle_levels(p_15m) if p_15m else []

        def _pdh_pdl_for_store(store: Dict[Timeframe, List[Candle]]) -> Dict[str, Any]:
            d1 = store.get(Timeframe.D1, [])
            m15 = store.get(Timeframe.M15, [])
            h1 = store.get(Timeframe.H1, [])
            intraday = m15 or h1

            by_day: Dict[Any, List[Candle]] = {}
            for c in intraday:
                by_day.setdefault(c.ny_timestamp().date(), []).append(c)
            days = sorted(by_day.keys())

            pdh_val: Optional[float] = None
            pdl_val: Optional[float] = None
            cur_bars: List[Candle] = []

            if len(days) >= 2:
                prev_bars = by_day[days[-2]]
                cur_bars = by_day[days[-1]]
                pdh_val = max(c.high for c in prev_bars)
                pdl_val = min(c.low for c in prev_bars)
            elif len(d1) >= 2:
                pdh_val = d1[-2].high
                pdl_val = d1[-2].low
                cur_bars = [d1[-1]]

            cur_high = max((c.high for c in cur_bars), default=None)
            cur_low = min((c.low for c in cur_bars), default=None)
            cur_price = cur_bars[-1].close if cur_bars else (d1[-1].close if d1 else None)

            taken_pdh = bool(pdh_val is not None and cur_high is not None and cur_high > pdh_val)
            taken_pdl = bool(pdl_val is not None and cur_low is not None and cur_low < pdl_val)

            pdh_time = None
            pdl_time = None
            if taken_pdh and pdh_val is not None:
                for c in cur_bars:
                    if c.high > pdh_val:
                        pdh_time = c.ny_timestamp().strftime("%H:%M NY")
                        break
            if taken_pdl and pdl_val is not None:
                for c in cur_bars:
                    if c.low < pdl_val:
                        pdl_time = c.ny_timestamp().strftime("%H:%M NY")
                        break

            return {
                "pdh": round(pdh_val, 2) if pdh_val is not None else None,
                "pdl": round(pdl_val, 2) if pdl_val is not None else None,
                "current_high": round(cur_high, 2) if cur_high is not None else None,
                "current_low": round(cur_low, 2) if cur_low is not None else None,
                "current_price": round(cur_price, 2) if cur_price is not None else None,
                "taken_pdh": taken_pdh,
                "taken_pdl": taken_pdl,
                "pdh_taken_at": pdh_time,
                "pdl_taken_at": pdl_time,
            }

        sweep_by_sym = {
            s: {
                "symbol": s,
                "label": label_by_sym[s],
                **_pdh_pdl_for_store(store_by_sym[s]),
            }
            for s in ("NQ=F", "ES=F", "YM=F")
        }

        pdh_takers = [v["label"] for v in sweep_by_sym.values() if v["taken_pdh"]]
        pdl_takers = [v["label"] for v in sweep_by_sym.values() if v["taken_pdl"]]
        pdh_not_taken = [v["label"] for v in sweep_by_sym.values() if not v["taken_pdh"]]
        pdl_not_taken = [v["label"] for v in sweep_by_sym.values() if not v["taken_pdl"]]

        pdh_smt = 0 < len(pdh_takers) < 3
        pdl_smt = 0 < len(pdl_takers) < 3

        if pdh_takers and pdl_takers:
            sweep_verdict = (
                f"Both sides swept — PDH taken by {', '.join(pdh_takers)}; "
                f"PDL taken by {', '.join(pdl_takers)}."
            )
        elif pdh_takers:
            if pdh_smt:
                sweep_verdict = (
                    f"PDH TAKEN by {', '.join(pdh_takers)} while {', '.join(pdh_not_taken)} failed "
                    f"→ Bearish PDH SMT active."
                )
            else:
                sweep_verdict = (
                    f"PDH TAKEN by all 3 ({', '.join(pdh_takers)}) with NO SMT "
                    f"→ 1H No-SMT Continuation."
                )
        elif pdl_takers:
            if pdl_smt:
                sweep_verdict = (
                    f"PDL TAKEN by {', '.join(pdl_takers)} while {', '.join(pdl_not_taken)} failed "
                    f"→ Bullish PDL SMT active."
                )
            else:
                sweep_verdict = (
                    f"PDL TAKEN by all 3 ({', '.join(pdl_takers)}) with NO SMT "
                    f"→ 1H No-SMT Continuation."
                )
        else:
            sweep_verdict = "Neither PDH nor PDL has been taken yet on NAS100, US500, or US30."

        primary_sweep = sweep_by_sym[sym_u]
        pdh = primary_sweep["pdh"]
        pdl = primary_sweep["pdl"]

        def _body_dir(candles: List[Candle], idx: int = -1) -> str:
            if not candles:
                return "unknown"
            c = candles[idx]
            return "bullish" if c.close >= c.open else "bearish"

        # 1) Daily Bias (60% weight — supreme authority)
        daily_ref_idx = -2 if len(p_1d) >= 2 else -1
        daily_body = _body_dir(p_1d, daily_ref_idx)
        if pdl_smt and not pdh_smt:
            daily_bias = "bullish"
            daily_reason = f"PDL swept with SMT ({', '.join(pdl_takers)} swept; {', '.join(pdl_not_taken)} held) → drawing toward PDH"
        elif pdh_smt and not pdl_smt:
            daily_bias = "bearish"
            daily_reason = f"PDH swept with SMT ({', '.join(pdh_takers)} swept; {', '.join(pdh_not_taken)} held) → drawing toward PDL"
        elif len(pdl_takers) == 3 and not pdh_takers:
            daily_bias = "bearish"
            daily_reason = (
                f"PDL swept by all 3 ({', '.join(pdl_takers)}) with no key-low SMT "
                f"→ bearish Daily orderflow"
            )
        elif len(pdh_takers) == 3 and not pdl_takers:
            daily_bias = "bullish"
            daily_reason = (
                f"PDH swept by all 3 ({', '.join(pdh_takers)}) with no key-high SMT "
                f"→ bullish Daily orderflow"
            )
        elif p_1d:
            ref_c = p_1d[daily_ref_idx]
            daily_bias = daily_body
            daily_reason = (
                f"Prior completed Daily body closed {'above' if daily_body == 'bullish' else 'below'} open "
                f"({ref_c.open:,.2f} → {ref_c.close:,.2f})"
            )
        else:
            daily_bias = "unknown"
            daily_reason = "No Daily candles available"

        # 2) 1H Bias (25% weight — structure + 1H No-SMT Continuation rule)
        nq_1h = synchronizer.nq_candles.get(Timeframe.H1, [])
        es_1h = synchronizer.es_candles.get(Timeframe.H1, [])
        ym_1h = synchronizer.ym_candles.get(Timeframe.H1, [])
        h1_ref_idx = -2 if len(p_1h) >= 2 else -1
        h1_body = _body_dir(p_1h, h1_ref_idx)
        no_smt_note = "3-index 1H structure aligned with Daily"

        pdh_by_inst = {
            inst: sweep_by_sym[yf_s]["pdh"]
            for inst, yf_s in (("NQ", "NQ=F"), ("ES", "ES=F"), ("YM", "YM=F"))
            if sweep_by_sym[yf_s]["pdh"] is not None
        }
        pdl_by_inst = {
            inst: sweep_by_sym[yf_s]["pdl"]
            for inst, yf_s in (("NQ", "NQ=F"), ("ES", "ES=F"), ("YM", "YM=F"))
            if sweep_by_sym[yf_s]["pdl"] is not None
        }

        if nq_1h and es_1h and "NQ" in pdh_by_inst:
            cont = detect_no_smt_continuation(
                daily_bias=daily_bias,
                nq_candle=nq_1h[-1],
                es_candle=es_1h[-1],
                ym_candle=ym_1h[-1] if ym_1h else None,
                pdh_by_inst=pdh_by_inst,
                pdl_by_inst=pdl_by_inst,
            )
            no_smt_note = str(cont["reason"])
            if cont.get("continuation_shift"):
                h1_bias = "bullish" if cont["intraday_bias"] == "short_term_bullish" else "bearish"
                h1_reason = f"1H No-SMT Continuation override: {no_smt_note}"
            elif p_1h:
                ref_h1 = p_1h[h1_ref_idx]
                h1_bias = h1_body
                h1_reason = (
                    f"1H body closed {'above' if h1_body == 'bullish' else 'below'} open "
                    f"({ref_h1.open:,.2f} → {ref_h1.close:,.2f}); no 3-index No-SMT override"
                )
            else:
                h1_bias = "unknown"
                h1_reason = "No 1H candles available"
        elif p_1h:
            ref_h1 = p_1h[h1_ref_idx]
            h1_bias = h1_body
            h1_reason = f"1H body closed {ref_h1.open:,.2f} → {ref_h1.close:,.2f}"
        else:
            h1_bias = "unknown"
            h1_reason = "No 1H candles available"

        # 3) 15m Bias (15% weight — session liquidity + body delivery)
        m15_ref_idx = -2 if len(p_15m) >= 2 else -1
        m15_body = _body_dir(p_15m, m15_ref_idx)
        if p_15m:
            ref_15 = p_15m[m15_ref_idx]
            m15_bias = m15_body
            m15_reason = (
                f"15m body closed {'above' if m15_body == 'bullish' else 'below'} open "
                f"({ref_15.open:,.2f} → {ref_15.close:,.2f})"
            )
        else:
            m15_bias = "unknown"
            m15_reason = "No 15m candles available"

        checklist = [
            f"1. Daily ({daily_bias.upper()}) → 1H ({h1_bias.upper()}) → 15m ({m15_bias.upper()}) — {no_smt_note}",
            "2. Confirm SMT at valid Strategy Point (PWH/L, PDH/L, Session H/L, or 90m Cycle H/L) across NAS100, US500, US30",
            "3. Wait for 1m SMR (body close beyond swing creating swept extreme + BISI/SIBI)",
            "4. Confirm 1m CISD (full candle body close — ignore wicks)",
            f"5. Execute manually on TradingView ({TRADINGVIEW_CHART_URL}); take partial if any 1 index hits DOL first",
        ]

        return {
            "symbol": sym_u,
            "symbol_label": label_by_sym[sym_u],
            "timestamp_ny": ny_now.isoformat(),
            "session": cycle_state.session.value,
            "ninety_min_window": [
                cycle_state.ninety_min_window[0].strftime("%H:%M"),
                cycle_state.ninety_min_window[1].strftime("%H:%M"),
            ],
            "bias_stack": {
                "daily": daily_bias,
                "1h": h1_bias,
                "15m": m15_bias,
            },
            "bias_details": {
                "daily": {"bias": daily_bias, "reason": daily_reason},
                "1h": {"bias": h1_bias, "reason": h1_reason},
                "15m": {"bias": m15_bias, "reason": m15_reason},
            },
            "pdh": pdh,
            "pdl": pdl,
            "pdh_pdl_sweeps": {
                "verdict": sweep_verdict,
                "pdh_taken_by": pdh_takers,
                "pdl_taken_by": pdl_takers,
                "pdh_smt": pdh_smt,
                "pdl_smt": pdl_smt,
                "markets": list(sweep_by_sym.values()),
            },
            "session_liquidity_map": session_map,
            "ninety_min_cycles": cycles_90m,
            "manual_checklist": checklist,
            "tradingview_url": TRADINGVIEW_CHART_URL,
        }

    def _ensure_setup(self):
        ctx = self.context
        if ctx and ctx.active_setups():
            return ctx.active_setups()[-1]
        setup = engine.create_setup(Instrument.NQ)
        self._active_setup_id = setup.setup_id
        return setup

    def _detect_cisd_from_window(self):
        if len(self._nq_window) < 2:
            return None
        opposing = self._nq_window[-2]
        break_candle = self._nq_window[-1]
        return detect_cisd(self._nq_window, opposing, break_candle)

    def describe(self) -> Dict[str, Any]:
        return {
            "agent_id": self.agent_id,
            "name": "Live Agent",
            "role": "live_monitoring",
            "responsibility": (
                "Manual Trade Assistant & Readiness Brief: monitor NAS100 (NQ), US500 (ES), "
                "and US30 (YM); provide Daily->1H->15m bias checks, session liquidity maps, "
                "and deterministic SMT/SMR/CISD/FVG signals."
            ),
            "output": "PatternDetected signals & Readiness Brief -> Central Engine",
            "enabled": self.enabled,
        }
