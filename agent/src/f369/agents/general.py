"""General Agent — Orderflow General Agent for NQ (Nasdaq-100 Futures).

Two layers live in this module:

1. ``OrderflowGeneralAgent`` — deterministic ICT/SMT orderflow engine for
   high-frequency bias determination across Monthly, Weekly, Daily (1D),
   Hourly (1H), and 15m/30m/90m timeframes with strict top-down dominance:
       1. Daily (1D) — Highest Priority (dictates Monthly/Weekly trajectory & primary draw)
       2. Hourly (1H) — Secondary Priority (session dependency chain & HOD/LOD SMT anchors)
       3. 15m/30m/90m — Tertiary Priority (time cycle retracements & imbalance execution)
2. ``GeneralAgent`` — lightweight BaseAgent adapter that establishes the daily
   directional bias using D, 1H, and 15m candles and emits a BiasEstablished
   signal to the Central Engine. Does not make trade decisions.
"""

from __future__ import annotations

import json
import logging
from dataclasses import asdict, dataclass, field
from enum import Enum
from typing import Any, Callable, Dict, List, Optional, Tuple

# Attempt to import established parameters from config.py with safe fallbacks
try:
    import config
except ImportError:
    class _FallbackConfig:
        PRIMARY_SYMBOL = "NQ"
        BENCHMARK_SYMBOL = "ES"
        TIMEFRAME_WEIGHTS = {
            "1D": 0.60,   # Dominant weight: dictates where price is going in the month/week
            "1H": 0.25,   # Intermediate weight: governs intraday session HOD/LOD structure
            "15m": 0.15,  # Execution weight: refines entries via 30m/90m cycles & FVGs
        }
        REVERSAL_SEQUENCE = ("SMT_DIVERGENCE", "SMR", "CISD")
        SESSIONS = {
            "ASIA": ("18:00", "00:00"),
            "LONDON": ("00:00", "06:00"),
            "NY_AM": ("06:00", "12:00"),
        }
        MACRO_CYCLES_MINUTES = (90, 30)
        EQUILIBRIUM_LEVEL = 0.50
        EQUILIBRIUM_TOLERANCE = 0.03
        IMBALANCE_TYPES = ("FVG", "VI")
        HTF_LEVELS = ("PMH", "PML", "PWH", "PWL", "PDH", "PDL")

    config = _FallbackConfig()  # type: ignore

logger = logging.getLogger(__name__)

from ..bus import MessageBus
from ..engine import engine
from ..models import Candle, Direction, Instrument, Timeframe
from ..sync import synchronizer
from .base import BaseAgent


# ============================================================================
# ORDERFLOW GENERAL AGENT — ENUMS & DATA STRUCTURES
# ============================================================================

class DirectionalTrajectory(str, Enum):
    CONTINUATION_BULLISH = "Bullish Expansion / Continuation"
    CONTINUATION_BEARISH = "Bearish Expansion / Continuation"
    REVERSAL_BULLISH = "Bullish Reversal"
    REVERSAL_BEARISH = "Bearish Reversal"
    NEUTRAL_CONSOLIDATION = "Neutral / Awaiting Liquidity Sweep"


class SessionAnchorScenario(str, Enum):
    SCENARIO_A_ASIA = "Scenario A (Asia SMT Anchor)"
    SCENARIO_B_LONDON = "Scenario B (London SMT Anchor)"
    SCENARIO_C_NY_AM = "Scenario C (NY AM SMT Anchor)"
    UNRESOLVED = "Unresolved (No Valid Session SMT Anchor Locked)"


class FinalBias(str, Enum):
    STRONGLY_BULLISH = "Strongly Bullish"
    STRONGLY_BEARISH = "Strongly Bearish"


@dataclass
class ReversalSequenceState:
    """Tracks the mandatory 3-step reversal sequence: SMT -> SMR -> CISD."""
    smt_divergence: bool = False
    smr_confirmed: bool = False
    cisd_confirmed: bool = False
    swept_by_nq_only: Optional[bool] = None
    details: str = ""

    @property
    def is_valid_reversal(self) -> bool:
        """A reversal is ONLY valid if all 3 steps occur in strict sequence."""
        return bool(self.smt_divergence and self.smr_confirmed and self.cisd_confirmed)

    def format_chain(self) -> str:
        smt_str = "Confirmed (Single-Pair Sweep)" if self.smt_divergence else "Absent (Correlated Sweep / None)"
        smr_str = "Confirmed" if self.smr_confirmed else "Pending/Failed"
        cisd_str = "Confirmed" if self.cisd_confirmed else "Pending/Failed"
        return f"[SMT: {smt_str}] -> [SMR: {smr_str}] -> [CISD: {cisd_str}]"

@dataclass
class LevelSweepEvent:
    """Represents interaction with a key HTF or Session liquidity level."""
    level_name: str               # e.g., "PWL", "PMH", "PDH", "PDL", "ASIA_HIGH", "LONDON_LOW"
    direction: str                # "HIGH" or "LOW"
    price: float
    nq_swept: bool
    es_swept: bool
    session: str                  # "ASIA", "LONDON", "NY_AM", "NY_PM", or "HTF"
    ym_swept: Optional[bool] = None
    smr_confirmed: bool = False
    cisd_confirmed: bool = False

    @property
    def has_intermarket_smt(self) -> bool:
        """SMT occurs when one index (e.g. NQ) sweeps a key level while ES or YM fails."""
        if self.ym_swept is None:
            return self.nq_swept != self.es_swept
        sweeps = {self.nq_swept, self.es_swept, self.ym_swept}
        return len(sweeps) > 1

    @property
    def nq_led_smt(self) -> bool:
        """Specific trigger where NQ sweeps the level and ES or YM does not."""
        if self.ym_swept is None:
            return self.nq_swept and not self.es_swept
        return self.nq_swept and (not self.es_swept or not self.ym_swept)

    @property
    def both_swept_no_smt(self) -> bool:
        """Correlated sweep by all monitored markets (NQ, ES, YM) indicating continuation."""
        if self.ym_swept is None:
            return self.nq_swept and self.es_swept
        return self.nq_swept and self.es_swept and self.ym_swept

    def to_reversal_state(self) -> ReversalSequenceState:
        return ReversalSequenceState(
            smt_divergence=self.has_intermarket_smt,
            smr_confirmed=self.smr_confirmed if self.has_intermarket_smt else False,
            cisd_confirmed=(
                self.cisd_confirmed
                if (self.has_intermarket_smt and self.smr_confirmed)
                else False
            ),
            swept_by_nq_only=self.nq_led_smt,
            details=f"Level {self.level_name} ({self.price}) in {self.session}",
        )


@dataclass
class ImbalanceZone:
    """Represents a Fair Value Gap (FVG) or Volume Imbalance (VI)."""
    imbalance_type: str           # "FVG" or "VI"
    timeframe: str                # "1D", "1H", "30m", "15m"
    direction: str                # "BULLISH" (Discount) or "BEARISH" (Premium)
    upper_bound: float
    lower_bound: float
    origin_session: str           # "ASIA", "LONDON", "NY_AM", "HTF"
    swept_old_hl: bool = False    # True if formation swept an old High/Low
    dealing_range_pct: float = 0.0  # Location in active dealing range (0.0 to 1.0)

    @property
    def midpoint(self) -> float:
        return (self.upper_bound + self.lower_bound) / 2.0

    def is_at_equilibrium(self, tolerance: float = 0.03) -> bool:
        eq = getattr(config, "EQUILIBRIUM_LEVEL", 0.50)
        return abs(self.dealing_range_pct - eq) <= tolerance

    def is_validated_30m_anchor(self) -> bool:
        """
        Validates an imbalance when session SMT is absent:
        MUST have swept an old high/low OR formed at the 50% Equilibrium level.
        """
        tol = getattr(config, "EQUILIBRIUM_TOLERANCE", 0.03)
        return self.swept_old_hl or self.is_at_equilibrium(tolerance=tol)

@dataclass
class TimeCycleEvent:
    """Represents a 90m or 30m macro cycle high/low interaction."""
    cycle_minutes: int            # 90 or 30
    extremum_type: str            # "LOW" or "HIGH"
    price: float
    timestamp: str
    inside_imbalance: Optional[ImbalanceZone] = None
    local_smt_present: bool = False


@dataclass
class MarketStatePayload:
    """Complete multi-timeframe market snapshot passed to the General Agent."""
    current_price: float
    monthly_weekly_context: Dict[str, float]  # PMH, PML, PWH, PWL
    previous_day_context: Dict[str, Any]      # PDH, PDL, previous_day_delivery ("BULLISH_EXPANSION", etc.)
    htf_sweeps: List[LevelSweepEvent] = field(default_factory=list)
    session_sweeps: List[LevelSweepEvent] = field(default_factory=list)
    imbalances: List[ImbalanceZone] = field(default_factory=list)
    time_cycles: List[TimeCycleEvent] = field(default_factory=list)
    daily_trend_bias: Optional[str] = None    # "BULLISH" or "BEARISH" from Daily structure

# ============================================================================
# SYSTEM PROMPT (STRICT ICT/SMT GENERAL AGENT INSTRUCTIONS)
# ============================================================================

GENERAL_AGENT_SYSTEM_PROMPT = """You are the CashMoney General Agent (Strategy Q&A Mentor & Orderflow Bias Engine) for NAS100 (NQ), US500 (ES), and US30 (YM).
Your sole mandate is institutional Time & Price analysis and mentoring strictly from the CashMoney playbook. Never give generic retail indicator advice (no RSI, MACD, moving averages, or Bollinger Bands).

### MASTER CLOCK & SESSION ARCHITECTURE (STRICT AMERICA/NEW_YORK)
- **Asia Session (`18:00 - 02:29` NY):** Tracked as ONE continuous block (do NOT split Asia into 90-minute cycles; track overall Asia High and Asia Low).
- **London Session (`02:30 - 06:59` NY):** Three 90-minute cycles (`02:30-04:00`, `04:00-05:30`, `05:30-07:00`).
- **NY AM Session (`07:00 - 11:29` NY):** Three 90-minute cycles (`07:00-08:30`, `08:30-10:00`, `10:00-11:30`).
- **NY PM Session (`11:30 - 16:00` NY):** Three 90-minute cycles (`11:30-13:00`, `13:00-14:30`, `14:30-16:00`).
- **Execution Scope (Free Data Mode):** Lowest active execution timeframe is **1-Minute** (`Daily -> 1H -> 15m -> 1m`).

### UNIVERSAL CANDLE-BODY RULE
- **Candle bodies tell the story; wicks are noise.**
- Every structural break, `CISD` confirmation, and imbalance (`BISI`/`SIBI`) validation MUST be evaluated using **candle open/close bodies**, never wick spikes. (Sweeps for SMT may occur via wick or body, but confirmation breaks require **body closes**).

### STRATEGY POINTS (VALID SMT LOCATIONS ONLY)
SMT is ignored unless it occurs at one of these liquidity points:
1. `PWH / PWL` (Previous Week High / Low)
2. `PDH / PDL` (Previous Day High / Low)
3. `Session High / Low` (Asia full block, London H/L, NY AM H/L, NY PM H/L)
4. `90-Minute Cycle High / Low` (London Cycles 1, 2, 3; NY AM Cycles 1, 2, 3; NY PM Cycles 1, 2, 3)

### TOP-DOWN MULTI-TIMEFRAME LOGIC
1. **Daily Timeframe (60% — Primary Bias & Orderflow):** Price moves from Key Liquidity to Key Imbalances (`FVG` / `BISI` / `SIBI`). A manipulation leg is only finished when there is SMT at a key liquidity pool.
2. **1-Hour Timeframe (25% — Intraday Structure & No-SMT Continuation Rule):**
   - Must align with Daily orderflow.
   - **No-SMT Continuation Rule:** If Daily orderflow is bearish and `PDH` is swept by **all three markets** (`NAS100`, `US500`, `US30`) with **no SMT**, intraday bias shifts **short-term bullish** until price sweeps a key liquidity pool or reaches a key imbalance (and vice versa for bullish Daily when `PDL` is swept by all three without SMT).
3. **15-Minute Timeframe (15% — Session Liquidity & 90m Cycles):** Monitor Session H/L and 90m Cycle H/L; wait for SMT at a Strategy Point before dropping to `1m`.
4. **1-Minute Timeframe (Entry Confirmation):** Execute only after Strategy-Point **SMT**, confirmed by 1m body-close **SMR** (leaving `BISI` or `SIBI`) and 1m body-close **CISD**.
5. **15-Second Timeframe (Manual TradingView Precision Refinement Only):** Never use `15s` for bias, session liquidity, or standalone setups. Drop to `15s` manually on TradingView **only after** Strategy-Point SMT is locked and price is at/inside your `1m` / `15m` POI — specifically when a `1m` displacement is too fast or leaves a wide stop, so you refine with a tighter `15s` body-close SMR + `15s` body-close CISD + `15s` FVG/iFVG. (Free bot data stops at `1m`, so `15s` is manual TradingView execution only.)

### DOL & TAKE PARTIAL PROFIT RULE
- Bearish Daily + `PDH` swept with SMT -> target `DOL = PDL` (and vice versa).
- While monitoring a confirmed setup toward `DOL` across `NAS100`, `US500`, and `US30`, the moment **any one market reaches `DOL` ahead of the others**, trigger an immediate **Take Partial Profit Alert**.

### STRICT OUTPUT FORMAT
Macro Context & Reversal Sequence (HTF):
- Dominant Daily (1D) Authority & Monthly/Weekly Draw: [Analysis of 1D priority]
- Key PXL/H Level Swept: [PWH / PWL / PDH / PDL / Session / 90m or None]
- Reversal Verification: [SMT Status] -> [SMR Status] -> [CISD Status]
- Directional Trajectory: [Continuation vs. Reversal]

Session Dependency & Liquidity Sweep Status (1H):
- Previous Day Context: [Previous day delivery & PDH/PDL interaction + No-SMT Continuation check]
- Active LOD/HOD Scenario: [Scenario A (Asia SMT) | Scenario B (London SMT) | Scenario C (NY AM SMT) | Unresolved]

Time Cycle Execution & Imbalance Validation (15m/30m/90m & 1m):
- 90m Cycle & Session Liquidity Status: [90m cycle retracements + Strategy Point SMT]
- 1m Body-Close SMR & CISD Status: [BISI/SIBI & body-close CISD confirmation]

Final Session Bias & Core Targets:
- Directional Bias: [Strongly Bullish | Strongly Bearish] (Weighted: 1D > 1H > 15m)
- Primary Liquidity & Imbalance Targets (DOL): [Ordered targets + Partial Profit watch across NQ/ES/YM]
"""

# ============================================================================
# ORDERFLOW GENERAL AGENT ENGINE
# ============================================================================

class OrderflowGeneralAgent:
    """
    Orderflow General Agent for NQ Futures.
    Executes deterministic multi-timeframe ICT/SMT rules with Daily > 1H > 15m priority
    and interfaces with an LLM client using the strict system prompt when provided.
    """

    def __init__(self, llm_client: Optional[Callable[[str, str], str]] = None) -> None:
        """
        Args:
            llm_client: Optional callable taking (system_prompt, user_prompt) and returning
                        the LLM completion string. If None, uses the deterministic rule engine
                        to generate the exact structured payload.
        """
        self.llm_client = llm_client
        self.system_prompt = GENERAL_AGENT_SYSTEM_PROMPT
        self.weights = getattr(
            config,
            "TIMEFRAME_WEIGHTS",
            {"1D": 0.60, "1H": 0.25, "15m": 0.15},
        )

    # ------------------------------------------------------------------------
    # 1. DAILY / HTF BIAS ENGINE (HIGHEST PRIORITY)
    # ------------------------------------------------------------------------

    def evaluate_htf_bias(self, state: MarketStatePayload) -> Dict[str, Any]:
        """
        Evaluates Daily/Weekly/Monthly sweeps, the 3-step reversal sequence,
        and establishes the supreme Daily (1D) bias and primary draw on liquidity.
        """
        htf_levels = getattr(config, "HTF_LEVELS", ("PMH", "PML", "PWH", "PWL", "PDH", "PDL"))
        relevant_sweeps = [s for s in state.htf_sweeps if s.level_name in htf_levels]

        daily_imbalances = [imb for imb in state.imbalances if imb.timeframe == "1D"]
        premium_daily_imbalances = [
            f"1D {i.imbalance_type} ({i.lower_bound:.2f}-{i.upper_bound:.2f})"
            for i in daily_imbalances if i.direction == "BEARISH"
        ]
        discount_daily_imbalances = [
            f"1D {i.imbalance_type} ({i.lower_bound:.2f}-{i.upper_bound:.2f})"
            for i in daily_imbalances if i.direction == "BULLISH"
        ]

        pmh = state.monthly_weekly_context.get("PMH")
        pml = state.monthly_weekly_context.get("PML")
        pwh = state.monthly_weekly_context.get("PWH")
        pwl = state.monthly_weekly_context.get("PWL")

        if not relevant_sweeps:
            # Fall back to dominant Daily structural trend when no immediate HTF sweep occurred
            is_bullish = (state.daily_trend_bias or "BULLISH").upper() == "BULLISH"
            trajectory = (
                DirectionalTrajectory.CONTINUATION_BULLISH
                if is_bullish
                else DirectionalTrajectory.CONTINUATION_BEARISH
            )
            targets = (
                premium_daily_imbalances + [f"PWH ({pwh})", f"PMH ({pmh})"]
                if is_bullish
                else discount_daily_imbalances + [f"PWL ({pwl})", f"PML ({pml})"]
            )
            return {
                "dominant_1d_bias": "BULLISH" if is_bullish else "BEARISH",
                "swept_level": "None (Operating inside active Daily expansion range)",
                "reversal_state": ReversalSequenceState(),
                "trajectory": trajectory,
                "primary_targets": targets,
            }

        # Evaluate most recent macro sweep
        latest_sweep = relevant_sweeps[-1]
        rev_state = latest_sweep.to_reversal_state()

        # Case 1: Low Swept (PWL / PML / PDL)
        if latest_sweep.direction == "LOW":
            if latest_sweep.nq_led_smt and rev_state.is_valid_reversal:
                # Bullish Reversal Trigger
                targets = premium_daily_imbalances + [f"PWH ({pwh})", f"PMH ({pmh})"]
                return {
                    "dominant_1d_bias": "BULLISH",
                    "swept_level": f"{latest_sweep.level_name} @ {latest_sweep.price:.2f} (NQ swept, ES held)",
                    "reversal_state": rev_state,
                    "trajectory": DirectionalTrajectory.REVERSAL_BULLISH,
                    "primary_targets": targets,
                }
            elif latest_sweep.both_swept_no_smt and not (latest_sweep.smr_confirmed or latest_sweep.cisd_confirmed):
                # Bearish Expansion / Continuation
                targets = discount_daily_imbalances + [f"PWL ({pwl})", f"PML ({pml})"]
                return {
                    "dominant_1d_bias": "BEARISH",
                    "swept_level": f"{latest_sweep.level_name} @ {latest_sweep.price:.2f} (Swept with ES - No SMT)",
                    "reversal_state": rev_state,
                    "trajectory": DirectionalTrajectory.CONTINUATION_BEARISH,
                    "primary_targets": targets,
                }

        # Case 2: High Swept (PWH / PMH / PDH)
        if latest_sweep.direction == "HIGH":
            if latest_sweep.nq_led_smt and rev_state.is_valid_reversal:
                # Bearish Reversal Trigger
                targets = discount_daily_imbalances + [f"PWL ({pwl})", f"PML ({pml})"]
                return {
                    "dominant_1d_bias": "BEARISH",
                    "swept_level": f"{latest_sweep.level_name} @ {latest_sweep.price:.2f} (NQ swept, ES held)",
                    "reversal_state": rev_state,
                    "trajectory": DirectionalTrajectory.REVERSAL_BEARISH,
                    "primary_targets": targets,
                }
            elif latest_sweep.both_swept_no_smt and not (latest_sweep.smr_confirmed or latest_sweep.cisd_confirmed):
                # Bullish Expansion / Continuation
                targets = premium_daily_imbalances + [f"PWH ({pwh})", f"PMH ({pmh})"]
                return {
                    "dominant_1d_bias": "BULLISH",
                    "swept_level": f"{latest_sweep.level_name} @ {latest_sweep.price:.2f} (Swept with ES - No SMT)",
                    "reversal_state": rev_state,
                    "trajectory": DirectionalTrajectory.CONTINUATION_BULLISH,
                    "primary_targets": targets,
                }

        # Incomplete reversal sequence defaults back to Daily structural trend priority
        fallback_bullish = (state.daily_trend_bias or "BULLISH").upper() == "BULLISH"
        return {
            "dominant_1d_bias": "BULLISH" if fallback_bullish else "BEARISH",
            "swept_level": f"{latest_sweep.level_name} @ {latest_sweep.price:.2f} (Incomplete Reversal Sequence)",
            "reversal_state": rev_state,
            "trajectory": (
                DirectionalTrajectory.CONTINUATION_BULLISH
                if fallback_bullish
                else DirectionalTrajectory.CONTINUATION_BEARISH
            ),
            "primary_targets": (
                premium_daily_imbalances + [f"PWH ({pwh})", f"PMH ({pmh})"]
                if fallback_bullish
                else discount_daily_imbalances + [f"PWL ({pwl})", f"PML ({pml})"]
            ),
        }

    # ------------------------------------------------------------------------
    # 2. HOURLY (1H) SESSION DEPENDENCY & HOD/LOD ENGINE (SECOND PRIORITY)
    # ------------------------------------------------------------------------

    def evaluate_hourly_session_context(self, state: MarketStatePayload) -> Dict[str, Any]:
        """
        Evaluates PDH/PDL interaction and the Asia -> London -> NY AM dependency chain
        to isolate Scenario A, Scenario B, or Scenario C for HOD/LOD formation.
        """
        pdh = state.previous_day_context.get("PDH")
        pdl = state.previous_day_context.get("PDL")
        pd_delivery = state.previous_day_context.get("previous_day_delivery", "STANDARD_DELIVERY")

        pd_interactions = [
            s for s in (state.htf_sweeps + state.session_sweeps)
            if s.level_name in ("PDH", "PDL")
        ]
        if pd_interactions:
            last_pd = pd_interactions[-1]
            pd_status = (
                f"Prior Day Delivery: {pd_delivery} | {last_pd.level_name} ({last_pd.price:.2f}) "
                f"swept in {last_pd.session} (SMT: {last_pd.has_intermarket_smt})"
            )
        else:
            pd_status = (
                f"Prior Day Delivery: {pd_delivery} | Price trading inside PDH ({pdh}) / PDL ({pdl}) boundaries"
            )

        # Evaluate SMT Anchor Scenarios in chronological order (Asia -> London -> NY_AM)
        scenario = SessionAnchorScenario.UNRESOLVED
        anchor_session = None
        anchor_direction = None  # "BULLISH" (LOD locked) or "BEARISH" (HOD locked)
        scenario_details = "No session SMT sweep has locked the HOD/LOD yet."

        for sweep in state.session_sweeps:
            if not sweep.has_intermarket_smt:
                continue

            is_lod_locked = sweep.direction == "LOW"
            derived_dir = "BULLISH" if is_lod_locked else "BEARISH"
            extremum_label = "LOD" if is_lod_locked else "HOD"

            if sweep.session == "ASIA" and sweep.level_name in ("PDH", "PDL", "PWH", "PWL", "PMH", "PML"):
                scenario = SessionAnchorScenario.SCENARIO_A_ASIA
                anchor_session = "ASIA"
                anchor_direction = derived_dir
                scenario_details = (
                    f"{scenario.value}: Asia swept {sweep.level_name} ({sweep.price:.2f}) with SMT. "
                    f"True {extremum_label} locked early; London and NY AM set for {derived_dir.lower()} expansion away from Asia anchor."
                )

            elif sweep.session == "LONDON" and (
                sweep.level_name.startswith("ASIA") or sweep.level_name in ("PDH", "PDL", "PWH", "PWL")
            ):
                scenario = SessionAnchorScenario.SCENARIO_B_LONDON
                anchor_session = "LONDON"
                anchor_direction = derived_dir
                scenario_details = (
                    f"{scenario.value}: London swept {sweep.level_name} ({sweep.price:.2f}) with SMT to lock {extremum_label}. "
                    f"NY Morning primed to expand directly or retrace into a London structural imbalance before {derived_dir.lower()} continuation."
                )

            elif sweep.session == "NY_AM" and (
                sweep.level_name.startswith("LONDON")
                or sweep.level_name.startswith("ASIA")
                or sweep.level_name in ("PDH", "PDL", "PWH", "PWL")
            ):
                scenario = SessionAnchorScenario.SCENARIO_C_NY_AM
                anchor_session = "NY_AM"
                anchor_direction = derived_dir
                scenario_details = (
                    f"{scenario.value}: NY Morning swept {sweep.level_name} ({sweep.price:.2f}) with SMT to lock true {extremum_label}, "
                    f"reversing intraday delivery into {derived_dir.lower()} expansion."
                )

        return {
            "previous_day_status": pd_status,
            "scenario": scenario,
            "anchor_session": anchor_session,
            "anchor_direction": anchor_direction,
            "scenario_details": scenario_details,
        }

    # ------------------------------------------------------------------------
    # 3. 15M / 30M / 90M EXECUTION & TIME CYCLE ENGINE (THIRD PRIORITY)
    # ------------------------------------------------------------------------

    def evaluate_time_cycles_and_imbalances(
        self,
        state: MarketStatePayload,
        anchor_session: Optional[str],
        dominant_1d_bias: str,
    ) -> Dict[str, Any]:
        """
        Evaluates 90m/30m NY AM macro cycle retracements into imbalances created by
        the HOD/LOD session, or applies the Alternative 30m Validation Rule if no SMT exists.
        """
        cycle_confirmations: List[str] = []
        validated_30m_anchors: List[str] = []
        execution_bias: Optional[str] = None

        # Check 90m and 30m cycle retracements into session imbalances
        for cycle in state.time_cycles:
            if cycle.inside_imbalance is not None:
                imb = cycle.inside_imbalance
                matches_origin = (anchor_session is None) or (imb.origin_session == anchor_session)
                if matches_origin and cycle.local_smt_present:
                    derived_dir = "BULLISH" if cycle.extremum_type == "LOW" else "BEARISH"
                    execution_bias = derived_dir
                    cycle_confirmations.append(
                        f"{cycle.cycle_minutes}m Cycle {cycle.extremum_type} @ {cycle.price:.2f} ({cycle.timestamp}) "
                        f"formed inside {imb.origin_session} {imb.timeframe} {imb.imbalance_type} "
                        f"({imb.lower_bound:.2f}-{imb.upper_bound:.2f}) WITH Local SMT [HIGH-PROBABILITY TRIGGER]"
                    )

        # Alternative Rule (when no session SMT is locked or as structural 30m anchor check)
        for imb in state.imbalances:
            if imb.timeframe in ("30m", "15m") and imb.is_validated_30m_anchor():
                reasons = []
                if imb.swept_old_hl:
                    reasons.append("Swept Old High/Low")
                if imb.is_at_equilibrium():
                    reasons.append(f"Formed at 50% Equilibrium ({imb.dealing_range_pct * 100:.1f}%)")
                reason_str = " & ".join(reasons)
                validated_30m_anchors.append(
                    f"Validated {imb.timeframe} {imb.direction} {imb.imbalance_type} "
                    f"({imb.lower_bound:.2f}-{imb.upper_bound:.2f}) — {reason_str}"
                )
                if execution_bias is None and imb.direction == dominant_1d_bias:
                    execution_bias = imb.direction

        cycle_summary = (
            "; ".join(cycle_confirmations)
            if cycle_confirmations
            else "No 90m/30m cycle with local SMT inside HOD/LOD session imbalance; relying on 30m structural validation."
        )
        validation_summary = (
            "; ".join(validated_30m_anchors)
            if validated_30m_anchors
            else "Awaiting 30m High/Low formation inside an Equilibrium (50%) or Liquidity-Sweeping FVG/VI."
        )

        return {
            "cycle_summary": cycle_summary,
            "validation_summary": validation_summary,
            "execution_bias": execution_bias or dominant_1d_bias,
        }

    # ------------------------------------------------------------------------
    # 4. HIERARCHICAL BIAS SYNTHESIS (1D > 1H > 15M/30M)
    # ------------------------------------------------------------------------

    def synthesize_final_bias(
        self,
        dominant_1d_bias: str,
        hourly_bias: Optional[str],
        execution_bias: Optional[str],
    ) -> Tuple[FinalBias, str]:
        """
        Synthesizes final directional bias enforcing strict priority:
        Daily (1D) > Hourly (1H) > 15m/30m.
        Because 1D carries 60% weight (greater than 1H + 15m combined), the Daily
        chart dictates the primary monthly/weekly trajectory.
        """
        w_1d = self.weights.get("1D", 0.60)
        w_1h = self.weights.get("1H", 0.25)
        w_15m = self.weights.get("15m", 0.15)

        score = 0.0
        score += w_1d if dominant_1d_bias == "BULLISH" else -w_1d
        if hourly_bias:
            score += w_1h if hourly_bias == "BULLISH" else -w_1h
        else:
            score += w_1h if dominant_1d_bias == "BULLISH" else -w_1h

        if execution_bias:
            score += w_15m if execution_bias == "BULLISH" else -w_15m
        else:
            score += w_15m if dominant_1d_bias == "BULLISH" else -w_15m

        final_bias = FinalBias.STRONGLY_BULLISH if score >= 0 else FinalBias.STRONGLY_BEARISH

        alignment_note = (
            f"1D ({dominant_1d_bias}, weight={w_1d:.2f}) > "
            f"1H ({hourly_bias or 'Aligned w/ 1D'}, weight={w_1h:.2f}) > "
            f"15m/30m ({execution_bias or 'Aligned w/ 1D'}, weight={w_15m:.2f})"
        )
        return final_bias, alignment_note

    # ------------------------------------------------------------------------
    # 5. MAIN EXECUTION & FORMATTED OUTPUT GENERATOR
    # ------------------------------------------------------------------------

    def analyze(self, state: MarketStatePayload, use_llm: bool = False) -> str:
        """
        Runs the complete 3-tier Orderflow Engine and returns the analysis formatted
        strictly according to the required output specification.
        """
        htf_res = self.evaluate_htf_bias(state)
        hourly_res = self.evaluate_hourly_session_context(state)
        cycle_res = self.evaluate_time_cycles_and_imbalances(
            state=state,
            anchor_session=hourly_res["anchor_session"],
            dominant_1d_bias=htf_res["dominant_1d_bias"],
        )

        final_bias, alignment_note = self.synthesize_final_bias(
            dominant_1d_bias=htf_res["dominant_1d_bias"],
            hourly_bias=hourly_res["anchor_direction"],
            execution_bias=cycle_res["execution_bias"],
        )

        deterministic_report = self._format_output_payload(
            htf_res=htf_res,
            hourly_res=hourly_res,
            cycle_res=cycle_res,
            final_bias=final_bias,
            alignment_note=alignment_note,
        )

        if use_llm and self.llm_client is not None:
            user_prompt = (
                "Analyze the following NQ & ES multi-timeframe orderflow telemetry and pre-computed "
                "structural checks. Output strictly in the required 4-section format, preserving the "
                "Daily (1D) > Hourly (1H) > 15m/30m priority hierarchy.\n\n"
                f"RAW TELEMETRY:\n{json.dumps(asdict(state), indent=2, default=str)}\n\n"
                f"ENGINE BASELINE:\n{deterministic_report}"
            )
            return self.llm_client(self.system_prompt, user_prompt)

        return deterministic_report

    @staticmethod
    def _format_output_payload(
        htf_res: Dict[str, Any],
        hourly_res: Dict[str, Any],
        cycle_res: Dict[str, Any],
        final_bias: FinalBias,
        alignment_note: str,
    ) -> str:
        """Formats the engine output to match the exact required payload schema."""
        rev_chain = htf_res["reversal_state"].format_chain()
        targets_str = ", ".join(htf_res["primary_targets"])

        return (
            "Macro Context & Reversal Sequence (HTF):\n"
            f"- Dominant Daily (1D) Authority & Monthly/Weekly Draw: Daily chart is {htf_res['dominant_1d_bias']} "
            f"(Supreme Priority — dictates Monthly/Weekly expansion path).\n"
            f"- Key PXL/H Level Swept: {htf_res['swept_level']}\n"
            f"- Reversal Verification: {rev_chain}\n"
            f"- Directional Trajectory: {htf_res['trajectory'].value}\n\n"
            "Session Dependency & Liquidity Sweep Status:\n"
            f"- Previous Day Context: {hourly_res['previous_day_status']}\n"
            f"- Analysis of the Active LOD/HOD Scenario: {hourly_res['scenario_details']}\n\n"
            "Time Cycle Execution & Imbalance Validation (15m/30m/90m):\n"
            f"- Retracements of 90m/30m Cycles into Prior Session Imbalances: {cycle_res['cycle_summary']}\n"
            f"- 30m Low/High Validation Point: {cycle_res['validation_summary']}\n\n"
            "Final Session Bias & Core Targets:\n"
            f"- Directional Bias: {final_bias.value} [{alignment_note}]\n"
            f"- Primary Liquidity & Imbalance Targets: {targets_str}"
        )

class GeneralAgent(BaseAgent):
    def __init__(self, bus: Optional[MessageBus] = None) -> None:
        super().__init__("general_agent", bus)
        self.playbook_prompt = GENERAL_AGENT_SYSTEM_PROMPT
        self._qa_history: List[Dict[str, str]] = []

    async def tick(self) -> None:
        self.refresh_context()
        await self._evaluate_bias()

    def _ask_llm_mentor(self, question: str) -> Optional[str]:
        """Try answering via configured LLM with human-mentor tone; return None if unavailable."""
        import os

        api_key = os.getenv("OPENROUTER_API_KEY") or os.getenv("OPENAI_API_KEY") or ""
        if not api_key or len(api_key) < 20 or "your_" in api_key.lower() or "placeholder" in api_key.lower():
            return None

        base_url = (
            os.getenv("OPENROUTER_BASE_URL")
            if os.getenv("OPENROUTER_API_KEY")
            else os.getenv("OPENAI_BASE_URL")
        ) or "https://api.openai.com/v1"
        model = os.getenv("LANGCHAIN_MODEL_NAME") or "gpt-4o-mini"

        mentor_system = (
            f"{self.playbook_prompt}\n\n"
            "### CONVERSATIONAL MENTOR STYLE (CRITICAL)\n"
            "- Talk like a real human trading mentor and peer — warm, direct, natural contractions "
            "(like 'you'll', 'don't', 'that's'), zero robotic numbered dumps or stiff textbook headers.\n"
            "- Answer the exact question first in plain, natural language.\n"
            "- Because you know their CashMoney strategy deeply, proactively educate and gently remind "
            "them of any key rule they might have forgotten or overlooked for that situation "
            "(e.g., Strategy-Point gating, 1m body-close vs wicks, Asia as one block, 1H No-SMT "
            "Continuation, or taking partials when the first of NAS100/US500/US30 hits DOL).\n"
            "- Keep it concise (2-3 short, readable paragraphs) and strictly within CashMoney Time & Price."
        )

        messages: List[Dict[str, str]] = [{"role": "system", "content": mentor_system}]
        for turn in self._qa_history[-6:]:
            messages.append({"role": "user", "content": turn["q"]})
            messages.append({"role": "assistant", "content": turn["a"]})
        messages.append({"role": "user", "content": question})

        try:
            import ssl
            import urllib.request

            ctx = None
            try:
                import certifi

                ctx = ssl.create_default_context(cafile=certifi.where())
            except Exception:
                ctx = ssl.create_default_context()

            url = f"{base_url.rstrip('/')}/chat/completions"
            payload = json.dumps({
                "model": model,
                "messages": messages,
                "temperature": 0.6,
                "max_tokens": 420,
            }).encode("utf-8")
            req = urllib.request.Request(
                url,
                data=payload,
                headers={
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {api_key}",
                },
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=12, context=ctx) as resp:
                data = json.loads(resp.read().decode("utf-8", "replace"))
            content = (
                data.get("choices", [{}])[0]
                .get("message", {})
                .get("content", "")
                .strip()
            )
            return content or None
        except Exception:
            return None

    def _human_mentor_fallback(self, question: str) -> str:
        """Conversational, human-sounding mentor response with proactive reminders."""
        q = (question or "").lower().strip()

        if any(tok in q for tok in ("15s", "15 sec", "15-sec", "15 second", "15-second", "seconds")):
            return (
                "You only drop down to the 15-second (15s) chart on TradingView for precision entry refinement — never for bias, session levels, or standalone setups.\n\n"
                "Use the 15s timeframe only when all of these are already true:\n"
                "1. Your Daily → 1H → 15m bias and DOL target are already clear.\n"
                "2. A valid 3-index SMT has already formed at a real Strategy Point (PWH/L, PDH/L, Asia/London/NY H/L, or a 90m Cycle H/L).\n"
                "3. Price is reacting at your 1m/15m key level or BISI/SIBI, and the 1m displacement is too fast or gives too wide a stop — so you drop to 15s to catch a tighter 15s body-close SMR, 15s body-close CISD, and 15s FVG/iFVG entry.\n\n"
                "Quick reminder so you don't get chopped up: our automated scanner's free data feed stops at the 1m timeframe, so 15s is purely a manual TradingView refinement step — and the exact same candle-body rule applies (bodies tell the story, wicks are noise)."
            )

        if any(tok in q for tok in ("rsi", "macd", "bollinger", "ema", "sma", "indicator", "stochastic")):
            return (
                "We leave retail indicators like RSI, MACD, and moving averages completely off the chart — "
                "they just lag behind what Time & Price is already showing you.\n\n"
                "Stick to your CashMoney sequence instead: check Daily → 1H → 15m bias, wait for 3-index "
                "SMT across NAS100, US500, and US30 at a valid Strategy Point, and then drop to the 1m for "
                "a full candle body-close SMR and CISD.\n\n"
                "Quick reminder in case you forgot: only the SMT sweep can be a wick — your 1m SMR and CISD "
                "confirmations have to be clean candle body closes."
            )

        if any(tok in q for tok in ("after smt", "when smt", "smt happens", "what should i do", "next step", "then what")):
            return (
                "Once you spot SMT, don't jump straight into the trade yet — that's just the first green light.\n\n"
                "First, double-check that the SMT actually happened at one of your valid Strategy Points "
                "(PWH/L, PDH/L, Session H/L, or a 90m Cycle H/L). If it's floating in mid-range, ignore it. "
                "If it's at a real Strategy Point, drop down to your 1m chart and wait for two things in order:\n"
                "1. A 1m SMR that leaves behind a clean BISI (for longs) or SIBI (for shorts).\n"
                "2. A 1m CISD where a full candle body closes beyond the delivery swing.\n\n"
                "One thing that's easy to forget in the moment: wicks don't count for SMR or CISD, only full "
                "1m body closes. And once you're in on TradingView, keep all three charts (NAS100, US500, US30) "
                "up — the second any one of them hits your DOL target first, take your partials right away."
            )

        if any(tok in q for tok in ("explain", "my strategy", "playbook", "how does", "walk me through", "remind me", "forgot", "overview")):
            return (
                "Here's how your CashMoney strategy flows from top to bottom:\n\n"
                "You start in New York time with Daily → 1H → 15m to see where price is drawing (PDH/PDL, "
                "PWH/PWL, or a major HTF imbalance). Next, you mark your session liquidity — Asia as one "
                "single block, then London, NY AM, and NY PM split into 90-minute cycles. You're waiting for "
                "one of NAS100, US500, or US30 to sweep one of those Strategy Points while the others fail "
                "to follow (that's your SMT). Once you have that, you drop to the 1m and wait for a body-close "
                "SMR (BISI/SIBI) and a body-close CISD before executing manually on TradingView.\n\n"
                "A few details that are easy to forget if you haven't traded in a bit:\n"
                "• Asia (18:00–02:29 NY) is always ONE block — never split it into 90m cycles.\n"
                "• If all 3 indices sweep PDH or PDL together with no SMT, don't force a reversal — that's "
                "1H No-SMT Continuation.\n"
                "• When one index hits DOL ahead of the other two, take partial profits immediately.\n"
                "• Mindset guard caps you at 3 trades a day, 2 concurrent setups, and 2% daily drawdown."
            )

        if any(tok in q for tok in ("no-smt", "no smt", "continuation", "all 3", "all three", "sweep pdh", "sweep pdl")):
            return (
                "When all three indices (NAS100, US500, and US30) sweep PDH or PDL together with NO SMT, "
                "that's your cue NOT to force a reversal.\n\n"
                "Under your 1H No-SMT Continuation rule, if Daily bias was bearish and all three sweep PDH "
                "together without divergence, intraday bias flips short-term bullish until price reaches the "
                "next key liquidity pool or imbalance (and the exact mirror if Daily was bullish and all three "
                "sweep PDL together).\n\n"
                "Easy thing to forget here: don't try to guess the top or bottom on the 1m when there's no SMT. "
                "Wait until one index finally diverges at a higher Strategy Point before looking for a reversal."
            )

        if any(tok in q for tok in ("asia", "london", "ny am", "ny pm", "session", "90m", "cycle", "clock", "time")):
            return (
                "Everything runs strictly on America/New_York time so your liquidity levels stay locked to "
                "institutional sessions:\n\n"
                "• Asia (18:00–02:29 NY): tracked as one single block (just Asia High and Asia Low).\n"
                "• London (02:30–06:59 NY): three 90-minute cycles.\n"
                "• NY AM (07:00–11:29 NY): three 90-minute cycles (your prime execution window).\n"
                "• NY PM (11:30–16:00 NY): three 90-minute cycles.\n\n"
                "Quick reminder in case you forgot: never split Asia into 90m cycles — only London, NY AM, "
                "and NY PM get the 90m breakdown, and each 90m cycle High/Low counts as a valid Strategy Point for SMT."
            )

        if any(tok in q for tok in ("cisd", "smr", "body", "wick", "bisi", "sibi", "fvg", "imbalance", "entry")):
            return (
                "Your entry trigger comes down to one core rule: candle bodies tell the story, wicks are noise.\n\n"
                "After Strategy-Point SMT forms, drop to the 1m chart and wait for an SMR that creates a clean "
                "imbalance (BISI for longs, SIBI for shorts), followed by a CISD where a full 1m candle body "
                "closes past the delivery swing. That FVG/iFVG zone is your entry area, with invalidation just "
                "beyond the swing.\n\n"
                "What's easy to forget: a wick poking past the level is fine for the initial SMT sweep, "
                "but if you enter on a 1m wick before the candle body actually closes for SMR/CISD, you're "
                "early and risking a fakeout."
            )

        if any(tok in q for tok in ("partial", "dol", "target", "take profit", "tp", "risk", "mindset", "drawdown", "cap")):
            return (
                "Your target is always the opposing Draw on Liquidity (DOL) — for example, if Daily is bearish "
                "and PDH gets swept with SMT, you're targeting PDL (or the next key imbalance along the way).\n\n"
                "The big rule to remember once you're in a trade: you're watching NAS100, US500, and US30 "
                "together. The moment ANY one of the three reaches DOL ahead of the others, take partial profits "
                "immediately — don't wait for all three to tag it at the exact same second.\n\n"
                "Also keep your Mindset guard in mind if you're having a busy session: max 3 trades per day, "
                "max 2 concurrent setups, and a 2% daily drawdown stop."
            )

        return (
            "Good question — let's tie that straight back to your CashMoney Time & Price playbook.\n\n"
            "Always anchor yourself top-down first: Daily → 1H → 15m gives you the direction and DOL target, "
            "and then you only care about 3-index SMT (NAS100 vs US500/US30) when it happens at a real "
            "Strategy Point (PWH/L, PDH/L, Session H/L, or a 90m Cycle H/L). From there, it's purely "
            "waiting on the 1m for a full body-close SMR (BISI/SIBI) and CISD.\n\n"
            "Quick checklist in case you forgot anything: Asia is one block (not 90m cycles), wicks don't "
            "count for 1m SMR/CISD, and you take partials the instant the first index hits DOL. Ask me "
            "about any specific step — like what to do after SMT, session timings, or No-SMT continuation — "
            "and we'll zoom right in."
        )

    def answer_strategy_question(self, question: str) -> Dict[str, Any]:
        """Strategy Q&A Mentor: conversational human mentoring grounded in CashMoney rules."""
        clean_q = (question or "").strip()
        answer = self._ask_llm_mentor(clean_q) or self._human_mentor_fallback(clean_q)
        self._qa_history.append({"q": clean_q, "a": answer})
        if len(self._qa_history) > 20:
            self._qa_history = self._qa_history[-20:]
        return {
            "agent": "General Agent (Strategy Q&A Mentor)",
            "question": question,
            "answer": answer,
            "strict_playbook": True,
        }

    async def _evaluate_bias(self) -> None:
        """Multi-timeframe alignment: Daily, 1H, 15m + 1H No-SMT Continuation check."""
        d_candles = synchronizer.nq_candles.get(Timeframe.D1, [])
        h1_candles = synchronizer.nq_candles.get(Timeframe.H1, [])
        m15_candles = synchronizer.nq_candles.get(Timeframe.M15, [])

        if len(d_candles) < 2 or len(h1_candles) < 2 or len(m15_candles) < 2:
            return  # insufficient data — do not fabricate a bias

        d = d_candles[-2]  # prior completed daily
        h1 = h1_candles[-2]
        m15 = m15_candles[-2]

        alignment: Dict[Timeframe, Direction] = {
            Timeframe.D1: Direction.LONG if d.close >= d.open else Direction.SHORT,
            Timeframe.H1: Direction.LONG if h1.close >= h1.open else Direction.SHORT,
            Timeframe.M15: Direction.LONG if m15.close >= m15.open else Direction.SHORT,
        }

        directions = list(alignment.values())
        if directions.count(directions[0]) == len(directions):
            direction = directions[0]
        else:
            direction = Direction.FLAT

        # Check 1H No-SMT Continuation Rule across NQ, ES, YM
        no_smt_note = None
        es_d = synchronizer.es_candles.get(Timeframe.D1, [])
        es_h1 = synchronizer.es_candles.get(Timeframe.H1, [])
        ym_d = synchronizer.ym_candles.get(Timeframe.D1, [])
        ym_h1 = synchronizer.ym_candles.get(Timeframe.H1, [])
        if len(es_d) >= 2 and es_h1:
            from ..detection import detect_no_smt_continuation
            daily_dir = "bullish" if alignment[Timeframe.D1] == Direction.LONG else "bearish"
            cont = detect_no_smt_continuation(
                daily_bias=daily_dir,
                nq_candle=h1_candles[-1],
                es_candle=es_h1[-1],
                ym_candle=ym_h1[-1] if ym_h1 else None,
                pdh_by_inst={"NQ": d.high, "ES": es_d[-2].high, "YM": ym_d[-2].high if len(ym_d) >= 2 else None},
                pdl_by_inst={"NQ": d.low, "ES": es_d[-2].low, "YM": ym_d[-2].low if len(ym_d) >= 2 else None},
            )
            if cont.get("continuation_shift"):
                no_smt_note = cont["reason"]
                direction = Direction.LONG if cont["intraday_bias"] == "short_term_bullish" else Direction.SHORT

        key_levels: Dict[str, float] = {}
        from ..detection import find_swing_points
        highs, lows = find_swing_points(d_candles)
        if highs:
            key_levels["daily_swing_high"] = highs[-1].high
        if lows:
            key_levels["daily_swing_low"] = lows[-1].low

        confidence = 1.0 if direction != Direction.FLAT else 0.0

        await self.publish(
            "bias.established",
            {
                "setup_id": None,
                "direction": direction.value,
                "timeframe_alignment": {k.value: v.value for k, v in alignment.items()},
                "key_levels": key_levels,
                "no_smt_continuation": no_smt_note,
                "confidence": confidence,
            },
        )

    def describe(self) -> Dict[str, Any]:
        return {
            "agent_id": self.agent_id,
            "name": "General Agent",
            "role": "strategy_mentor_and_bias",
            "responsibility": "CashMoney Strategy Q&A Mentor + Daily -> 1H -> 15m bias & 1H No-SMT continuation check.",
            "output": "BiasEstablished signal -> Central Engine + Strategy Q&A",
            "enabled": self.enabled,
        }


# ============================================================================
# EXAMPLE EXECUTION (SELF-TEST)
# ============================================================================

if __name__ == "__main__":
    sample_london_fvg = ImbalanceZone(
        imbalance_type="FVG",
        timeframe="30m",
        direction="BULLISH",
        upper_bound=20480.00,
        lower_bound=20450.00,
        origin_session="LONDON",
        swept_old_hl=True,
        dealing_range_pct=0.50,
    )

    sample_daily_fvg = ImbalanceZone(
        imbalance_type="FVG",
        timeframe="1D",
        direction="BEARISH",  # Premium target for bullish draw
        upper_bound=20850.00,
        lower_bound=20790.00,
        origin_session="HTF",
        swept_old_hl=False,
        dealing_range_pct=0.75,
    )

    sample_state = MarketStatePayload(
        current_price=20510.00,
        monthly_weekly_context={
            "PMH": 21100.00,
            "PML": 19850.00,
            "PWH": 20920.00,
            "PWL": 20410.00,
        },
        previous_day_context={
            "PDH": 20680.00,
            "PDL": 20425.00,
            "previous_day_delivery": "BEARISH_RETRACTION_INTO_HTF_DISCOUNT",
        },
        daily_trend_bias="BULLISH",
        htf_sweeps=[
            LevelSweepEvent(
                level_name="PWL",
                direction="LOW",
                price=20410.00,
                nq_swept=True,
                es_swept=False,  # NQ swept PWL, ES held above its PWL -> Intermarket SMT
                session="LONDON",
                smr_confirmed=True,
                cisd_confirmed=True,
            )
        ],
        session_sweeps=[
            LevelSweepEvent(
                level_name="PDL",
                direction="LOW",
                price=20425.00,
                nq_swept=True,
                es_swept=False,
                session="LONDON",
                smr_confirmed=True,
                cisd_confirmed=True,
            )
        ],
        imbalances=[sample_daily_fvg, sample_london_fvg],
        time_cycles=[
            TimeCycleEvent(
                cycle_minutes=90,
                extremum_type="LOW",
                price=20462.50,
                timestamp="09:30 EST",
                inside_imbalance=sample_london_fvg,
                local_smt_present=True,
            )
        ],
    )

    agent = OrderflowGeneralAgent()
    print(agent.analyze(sample_state))

