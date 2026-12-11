"""Authenticated routes for the shared manual task board."""

from __future__ import annotations

import asyncio
import hmac
import json
import os
import subprocess
import sys
import threading
import uuid
from collections import deque
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Literal

_AGENT_DIR = Path(__file__).resolve().parents[2]
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from src.pixel_agents.office import OfficeManager, office_action

# Import F369 agents for their describe() methods and system prompts.
from src.f369.agents.general import GeneralAgent
from src.f369.agents.live import LiveAgent
from src.f369.agents.backtest import BacktestAgent
from src.f369.agents.data_analysis import DataAnalysisAgent
from src.f369.agents.mindset import MindsetAgent
from src.f369.agents.alerts import AlertsAgent
from src.f369.config import CONFIG
from src.f369.models import Timeframe
from src.f369.capital_feed import get_capital_status, is_capital_configured
from src.f369.oanda_feed import get_oanda_status, is_oanda_configured
from src.f369.run_f369 import (
    get_market_chart_overlays,
    get_tradingview_feed_status,
    ingest_tradingview_tick,
    scan_stage_alerts,
)
from src.f369.telegram_alerts import send_test_alert
from src.f369.agents.general import GENERAL_AGENT_SYSTEM_PROMPT
from zoneinfo import ZoneInfo
SESSION_TZ = ZoneInfo("America/New_York")


class LogEntryIn(BaseModel):
    """Inbound log entry from an external/CLI process (e.g. run_f369.py)."""

    agent_name: str = Field(default="f369_engine")
    level: str = Field(default="INFO")
    message: str


class OfficeActionRequest(BaseModel):
    """Mutation payload for /api/pixel-office/actions."""

    action: Literal["create", "assign", "complete", "rank"]
    arguments: dict[str, Any] = Field(default_factory=dict)


class BacktestReplayRequest(BaseModel):
    """Payload for /api/pixel-office/backtest-replay."""

    target_date: str
    image_path: str | None = None
    csv_dir: str | None = None


class StrategyQuestionRequest(BaseModel):
    """Payload for /api/pixel-office/ask (General Agent Q&A)."""

    question: str


# Only the 6 core F369 trading agents should have their tasks and statuses
# reflected on the Pixel Office dashboard. The other 3 default agents exist
# in the codebase but are excluded from the dashboard view.
CORE_TRADING_AGENT_IDS = frozenset({
    "general_agent",
    "live_agent",
    "backtest_agent",
    "data_analysis_agent",
    "mindset_agent",
    "alerts_agent",
})

# Map agent_id -> instantiated agent for describe() / instructions.
_AGENT_INSTANCES: dict[str, Any] = {
    "general_agent": GeneralAgent(),
    "live_agent": LiveAgent(),
    "backtest_agent": BacktestAgent(),
    "data_analysis_agent": DataAnalysisAgent(),
    "mindset_agent": MindsetAgent(),
    "alerts_agent": AlertsAgent(),
}

# Full coded instructions / system prompt per agent, sourced from the agent
# modules and config.py. No live execution log streaming is included.
AGENT_INSTRUCTIONS: dict[str, str] = {
    "general_agent": GENERAL_AGENT_SYSTEM_PROMPT,
    "live_agent": (
        "Live Agent — CashMoney Manual Trade Assistant & Readiness Brief (NAS100/NQ, US500/ES, US30/YM).\n"
        "Monitors NQ, ES, and YM synchronized to America/New_York with 1m as the lowest timeframe.\n"
        "Provides on-demand pre-session/intraday bias checks (Daily -> 1H -> 15m), session liquidity maps\n"
        "(Asia single block 18:00-02:29, London/NY AM/NY PM 90m cycles), and manual trade checklists.\n\n"
        "Detection pipeline (deterministic Python only — no LLM pattern guessing):\n"
        "1. SMT: Strategy-Point divergence across NQ, ES, and YM (PWH/L, PDH/L, Asia H/L, London H/L, NY AM H/L, NY PM H/L, and London/NY AM/NY PM 90m Cycles 1/2/3 H/L).\n"
        "2. SMR: 1m candle body-close reversal leaving BISI (bullish FVG) or SIBI (bearish FVG).\n"
        "3. CISD: 1m full candle body-close beyond delivery swing (wicks are noise).\n"
        "4. 15s Refinement (TradingView manual only): drop to 15s ONLY after Strategy-Point SMT + 1m/15m POI when 1m displacement is too fast or stop is too wide (15s body-close SMR + CISD + FVG).\n\n"
        f"SMT config: required_location={CONFIG.smt.required_location}, "
        f"max_sweep_offset_ticks={CONFIG.smt.max_sweep_offset_ticks}\n"
        f"SMR config: timeframe={CONFIG.smr.timeframe}, require_smt_first={CONFIG.smr.require_smt_first}\n"
        f"CISD config: structure_break_require_body_close={CONFIG.cisd.structure_break_require_body_close}\n"
        f"TradingView Link: {CONFIG.tradingview_chart_url}"
    ),
    "backtest_agent": (
        "Backtest Agent — Chart Vision + Historical Date Replay (NQ=F, ES=F, YM=F).\n"
        "Accepts a chart image upload + target date, loads historical Daily/1H/15m/1m OHLCV data\n"
        "from yfinance or local CSV/MT5 exports, and replays the session cycle-by-cycle down to\n"
        "1m SMT -> SMR -> CISD body-close confirmation to output the highest-probability setup.\n\n"
        f"Detection params: swing_lookback={CONFIG.detection.swing_lookback}, "
        f"swing_tolerance={CONFIG.detection.swing_tolerance}"
    ),
    "data_analysis_agent": (
        "Data Analysis Agent — processes historical performance and setup records.\n"
        "Reads shared context (read-only), computes real-time metrics, maintains setup\n"
        "records, and publishes PerformanceSnapshot to the Central Engine.\n\n"
        "Metrics tracked: setup_total, setup_alerted, setup_invalidated, setup_active, pattern_history_len"
    ),
    "mindset_agent": (
        "Mindset Agent — risk discipline guard.\n"
        "Monitors execution frequency, drawdown limits, and daily trade caps to prevent\n"
        "overtrading or revenge trading. Emits RiskVerdict (PASS/FAIL) to the Central Engine.\n"
    ),
    "alerts_agent": (
        "Alerts Agent — CashMoney 3-Index Scanner & DOL Partial Manager.\n"
        "Fires Telegram + Pixel Office alerts ONLY when Strategy-Point SMT (NQ/ES/YM) is\n"
        "followed by 1m body-close SMR and CISD, including the direct TradingView link and\n"
        "1m/15s refinement guidance (drop to 15s on TradingView only if 1m displacement is too fast or stop is too wide).\n"
        "Monitors active setups toward DOL and fires an immediate Take Partial Profit alert\n"
        "the moment any one of NAS100, US500, or US30 reaches DOL ahead of the others.\n\n"
        f"TradingView Link: {CONFIG.tradingview_chart_url}"
    ),
}


# ---------------------------------------------------------------------------
# Live Execution Log — Thread-safe ring buffer (latest 300 entries in memory)
# ---------------------------------------------------------------------------


class LogEntry(BaseModel):
    id: str
    timestamp: str
    agent_name: str
    level: str  # INFO, SIGNAL, WARN, ERROR
    message: str


class LogBuffer:
    """Thread-safe ring buffer storing the latest 300 log entries in memory."""

    def __init__(self, max_entries: int = 300) -> None:
        self._max = max_entries
        self._buffer: deque[LogEntry] = deque(maxlen=max_entries)
        self._lock = threading.Lock()
        self._subscribers: list[asyncio.Queue] = []

    def add(
        self,
        agent_name: str,
        level: str,
        message: str,
    ) -> LogEntry:
        entry = LogEntry(
            id=str(uuid.uuid4()),
            timestamp=datetime.now(timezone.utc).isoformat(),
            agent_name=agent_name,
            level=level,
            message=message,
        )
        with self._lock:
            self._buffer.append(entry)
        # Notify SSE subscribers (non-blocking).
        for q in self._subscribers:
            try:
                q.put_nowait(entry)
            except Exception:
                pass
        return entry

    def get_recent(self, agent: str | None = None) -> list[LogEntry]:
        with self._lock:
            entries = list(self._buffer)
        if agent:
            entries = [e for e in entries if e.agent_name == agent]
        return entries

    def subscribe(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue()
        self._subscribers.append(q)
        return q

    def unsubscribe(self, q: asyncio.Queue) -> None:
        if q in self._subscribers:
            self._subscribers.remove(q)


# Global log buffer instance.
log_buffer = LogBuffer(max_entries=300)

# Agent display names for log entries.
AGENT_DISPLAY_NAMES: dict[str, str] = {
    "general_agent": "General Agent",
    "live_agent": "Live Agent",
    "backtest_agent": "Backtest Agent",
    "data_analysis_agent": "Data Analysis Agent",
    "mindset_agent": "Mindset Agent",
    "alerts_agent": "Alerts Agent",
}


def log_agent_event(
    agent_id: str,
    level: str,
    message: str,
) -> None:
    """Convenience helper to log an agent event. Safe to call from any thread."""
    display_name = AGENT_DISPLAY_NAMES.get(agent_id, agent_id)
    log_buffer.add(agent_name=display_name, level=level, message=message)


def _emit_init_logs() -> None:
    """Emit an initialization log entry for each of the 6 core agents."""
    init_messages: dict[str, str] = {
        "general_agent": "Initialized — HTF bias engine ready (Daily > 1H > 15m priority).",
        "live_agent": "Initialized — real-time NQ/ES monitoring active; deterministic detection engine armed.",
        "backtest_agent": "Initialized — historical detection validation ready; shares detection code path with live agent.",
        "data_analysis_agent": "Initialized — performance tracking and setup record maintenance active.",
        "mindset_agent": "Initialized — risk discipline guard monitoring drawdown and trade caps.",
        "alerts_agent": "Initialized — outbound notification channel armed; fires only after absolute validation.",
    }
    for agent_id, message in init_messages.items():
        log_agent_event(agent_id, "INFO", message)


# Emit initialization logs at module load time.
_emit_init_logs()


def _task_status_breakdown(tasks: list[dict[str, Any]]) -> dict[str, int]:
    """Count tasks by status."""
    return {
        "open": sum(1 for t in tasks if t.get("status") == "queued"),
        "assigned": sum(1 for t in tasks if t.get("status") == "assigned"),
        "completed": sum(1 for t in tasks if t.get("status") == "completed"),
    }


def _filter_to_core_agents(snapshot: dict[str, Any]) -> dict[str, Any]:
    all_agents = snapshot.get("agents", [])
    all_tasks = snapshot.get("tasks", [])

    # Build per-agent task lists.
    agent_tasks: dict[str, list[dict[str, Any]]] = {aid: [] for aid in CORE_TRADING_AGENT_IDS}
    for t in all_tasks:
        assigned_to = t.get("assigned_to")
        if assigned_to in CORE_TRADING_AGENT_IDS:
            agent_tasks.setdefault(assigned_to, []).append(t)
        # Tasks assigned to non-core agents are excluded from the dashboard.

    agents_out: list[dict[str, Any]] = []
    for a in all_agents:
        aid = a.get("id")
        if aid not in CORE_TRADING_AGENT_IDS:
            continue
        agent_task_list = agent_tasks.get(aid, [])
        status = _task_status_breakdown(agent_task_list)
        agent_desc = _AGENT_INSTANCES.get(aid)
        desc_dict = agent_desc.describe() if agent_desc else {}

        # Most recent log entry for this agent (for the compact status line).
        recent_logs = log_buffer.get_recent(AGENT_DISPLAY_NAMES.get(aid, aid))
        latest_log = recent_logs[-1] if recent_logs else None

        agents_out.append({
            **a,
            "instructions": AGENT_INSTRUCTIONS.get(aid, ""),
            "task_status": status,
            "tasks": agent_task_list,
            "role_description": desc_dict.get("responsibility", ""),
            "agent_output": desc_dict.get("output", ""),
            "latest_log": {
                "level": latest_log.level,
                "message": latest_log.message,
                "timestamp": latest_log.timestamp,
            } if latest_log else None,
        })

    core_tasks = [t for t in all_tasks if t.get("assigned_to") in CORE_TRADING_AGENT_IDS]
    return {
        "office_name": snapshot.get("office_name", "Pixel Trading Office"),
        "agents": agents_out,
        "tasks": core_tasks,
        "agent_count": len(agents_out),
        "task_count": len(core_tasks),
        "completed": sum(1 for t in core_tasks if t.get("status") == "completed"),
        "pending": sum(1 for t in core_tasks if t.get("status") != "completed"),
        "mode": snapshot.get("mode", "manual_planning"),
    }


_AUTO_SCANNER_LOCK = threading.Lock()
_AUTO_SCANNER_STARTED = False


def _start_auto_stage_scanner() -> None:
    """Start the always-on real-time 3-index stage scanner & Telegram dispatcher."""
    global _AUTO_SCANNER_STARTED
    if os.environ.get("F369_DISABLE_AUTO_SCANNER") == "1":
        return
    with _AUTO_SCANNER_LOCK:
        if _AUTO_SCANNER_STARTED:
            return
        _AUTO_SCANNER_STARTED = True

    def _loop() -> None:
        import time as _time

        _time.sleep(2.0)
        if is_capital_configured():
            env_label = get_capital_status().get("env", "demo").title()
            feed_desc = f"Capital.com {env_label} (5s)"
        elif is_oanda_configured():
            env_label = get_oanda_status().get("env", "practice").title()
            feed_desc = f"OANDA {env_label} (5s)"
        else:
            feed_desc = "yfinance (15s)"
        log_agent_event(
            "alerts_agent",
            "INFO",
            f"Auto-scanner active — watching NQ, ES, YM via {feed_desc} for real-time UI & Telegram alerts.",
        )
        while True:
            try:
                scan_stage_alerts(force_refresh=True)
            except Exception as exc:  # noqa: BLE001
                log_agent_event("alerts_agent", "WARN", f"Auto-scanner tick error: {exc}")
            _time.sleep(5.0 if (is_capital_configured() or is_oanda_configured()) else 15.0)

    threading.Thread(target=_loop, name="f369-auto-stage-scanner", daemon=True).start()


def register_pixel_office_routes(app: FastAPI, read_auth, write_auth) -> None:
    """Mount read and mutation routes with the normal local/settings guards."""
    _start_auto_stage_scanner()

    @app.get("/api/pixel-office", dependencies=[Depends(read_auth)])
    def dashboard():
        _seed_initial_tasks()
        return _filter_to_core_agents(OfficeManager().dashboard())

    @app.post("/api/pixel-office/actions", dependencies=[Depends(write_auth)])
    def update(payload: OfficeActionRequest):
        try:
            office_action(OfficeManager(), payload.action, payload.arguments)
            _seed_initial_tasks()
            # Log the mutation action.
            action_map = {
                "create": "INFO",
                "assign": "INFO",
                "complete": "INFO",
                "rank": "INFO",
            }
            level = action_map.get(payload.action, "INFO")
            log_agent_event(
                "general_agent",
                level,
                f"Office action '{payload.action}' performed with arguments: {payload.arguments}",
            )
            return _filter_to_core_agents(OfficeManager().dashboard())
        except (ValueError, TypeError) as exc:
            log_agent_event("general_agent", "ERROR", f"Office action failed: {exc}")
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/pixel-office/logs", dependencies=[Depends(read_auth)])
    def logs(agent: str | None = None):
        """Return recent log entries, optionally filtered by agent display name."""
        entries = log_buffer.get_recent(agent)
        return [e.model_dump() for e in entries]

    @app.post("/api/pixel-office/logs", dependencies=[Depends(write_auth)])
    def post_log(entry: LogEntryIn):
        """Accept an inbound log entry from an external/CLI process and push it
        into the shared Pixel Office log buffer so it appears in the UI."""
        log_agent_event(
            entry.agent_name,
            entry.level,
            entry.message,
        )
        return {"status": "ok"}

    @app.get("/api/pixel-office/logs/stream", dependencies=[Depends(read_auth)])
    async def logs_stream(agent: str | None = None):
        """Server-Sent Events stream of live log entries.

        Query param ``?agent=<name>`` filters to a specific agent's logs.
        Connect without ``agent`` to receive all 6 core agents' logs.
        """
        queue: asyncio.Queue = log_buffer.subscribe()

        async def event_generator():
            # Send recent history first so the client catches up.
            recent = log_buffer.get_recent(agent)
            for entry in recent:
                yield f"data: {entry.model_dump_json()}\n\n"

            try:
                while True:
                    entry = await queue.get()
                    # Filter by agent if requested.
                    if agent is not None and entry.agent_name != agent:
                        continue
                    yield f"data: {entry.model_dump_json()}\n\n"
            except asyncio.CancelledError:
                pass
            finally:
                log_buffer.unsubscribe(queue)

        return StreamingResponse(
            event_generator(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",
            },
        )

    @app.get("/api/pixel-office/market-chart", dependencies=[Depends(read_auth)])
    def market_chart(symbol: str = "NQ=F", timeframe: str = "15m"):
        """Return recent OHLC candles plus CashMoney market-structure overlays.

        Query params:
          - symbol: ``NQ=F``, ``ES=F``, or ``YM=F`` (default ``NQ=F``)
          - timeframe: ``1d``, ``1h``, ``15m`` or ``1m`` (default ``15m``)
        """
        symbol = (symbol or "NQ=F").upper().strip()
        if symbol not in ("NQ=F", "ES=F", "YM=F"):
            raise HTTPException(status_code=400, detail="symbol must be NQ=F, ES=F, or YM=F")

        try:
            tf = Timeframe(timeframe.lower())
        except ValueError:
            raise HTTPException(
                status_code=400,
                detail="timeframe must be one of 1d, 1h, 15m, 1m",
            )

        now_ny = datetime.now(SESSION_TZ)
        # Lookback window large enough to cover ~120 recent candles plus the
        # previous trading day for PDH/PDL, bounded by yfinance intraday limits.
        if tf == Timeframe.M1:
            start = now_ny - timedelta(days=5)
        elif tf == Timeframe.M15:
            start = now_ny - timedelta(days=60)
        elif tf == Timeframe.H1:
            start = now_ny - timedelta(days=180)
        else:  # D1
            start = now_ny - timedelta(days=400)

        # Convert to UTC for the fetch helper.
        start_utc = start.astimezone(timezone.utc)
        end_utc = now_ny.astimezone(timezone.utc)

        try:
            payload = get_market_chart_overlays(symbol, tf, start_utc, end_utc)
        except Exception as exc:  # noqa: BLE001 — never crash the UI on market data
            log_agent_event("general_agent", "WARN", f"market-chart: fetch failed for {symbol} {timeframe} ({exc})")
            raise HTTPException(
                status_code=502,
                detail=f"market data unavailable for {symbol} ({timeframe})",
            )

        log_agent_event(
            "general_agent",
            "INFO",
            f"Market chart served: {symbol} {timeframe} ({len(payload.get('candles', []))} candles, "
            f"HTF bias={payload.get('htf_bias')}, PDH={payload.get('pdh')}, PDL={payload.get('pdl')})",
        )
        return payload

    @app.get("/api/pixel-office/live-brief", dependencies=[Depends(read_auth)])
    def live_brief(symbol: str = "NQ=F", refresh: bool = False):
        """Return CashMoney on-demand pre-session/intraday readiness brief."""
        brief = _AGENT_INSTANCES["live_agent"].get_readiness_brief(
            symbol=symbol,
            force_refresh=refresh,
        )
        log_agent_event("live_agent", "INFO", f"Live readiness brief generated ({symbol}, refresh={refresh}).")
        return brief

    @app.post("/api/pixel-office/backtest-replay", dependencies=[Depends(write_auth)])
    def backtest_replay(payload: BacktestReplayRequest):
        """Replay a historical date (optionally with an uploaded chart image or CSV dir)."""
        result = _AGENT_INSTANCES["backtest_agent"].replay_date(
            target_date=payload.target_date,
            image_path=payload.image_path,
            csv_dir=payload.csv_dir,
        )
        log_agent_event("backtest_agent", "INFO", f"Backtest replay completed for {payload.target_date}.")
        return result

    @app.post("/api/pixel-office/ask", dependencies=[Depends(read_auth)])
    def ask_general_agent(payload: StrategyQuestionRequest):
        """Ask the CashMoney General Agent a strategy question."""
        result = _AGENT_INSTANCES["general_agent"].answer_strategy_question(payload.question)
        log_agent_event("general_agent", "INFO", f"Strategy Q&A answered: {payload.question[:80]}")
        return result

    @app.get("/api/pixel-office/alerts-feed", dependencies=[Depends(read_auth)])
    def alerts_feed(refresh: bool = False):
        """Return actionable stage alerts (PDH/PDL takes, SMT, SMR, CISD) across NQ, ES, YM."""
        return scan_stage_alerts(force_refresh=refresh)

    @app.get("/api/pixel-office/tradingview-status", dependencies=[Depends(read_auth)])
    def tradingview_status():
        """Return live TradingView webhook buffer status per symbol."""
        return get_tradingview_feed_status()

    @app.get("/api/pixel-office/feed-status", dependencies=[Depends(read_auth)])
    def feed_status():
        """Return active real-time market data feed status (Capital.com + OANDA + TradingView)."""
        return {
            "capital": get_capital_status(),
            "oanda": get_oanda_status(),
            "tradingview": get_tradingview_feed_status(),
        }

    @app.post("/api/pixel-office/tradingview-webhook")
    async def tradingview_webhook(request: Request, secret: str | None = None):
        """Receive real-time 1m/tick bars from TradingView (BLACKBULL:NAS100/US500/US30)."""
        raw_body = (await request.body()).decode("utf-8", errors="replace").strip()
        if not raw_body:
            raise HTTPException(status_code=400, detail="Empty webhook payload")
        try:
            payload = json.loads(raw_body)
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"Invalid JSON payload: {exc}") from exc
        if not isinstance(payload, dict):
            raise HTTPException(status_code=400, detail="Webhook payload must be a JSON object")

        expected_secret = os.environ.get("TV_WEBHOOK_SECRET", "").strip()
        if expected_secret:
            provided = str(secret or payload.get("secret") or "").strip()
            if not hmac.compare_digest(provided, expected_secret):
                raise HTTPException(status_code=401, detail="Invalid TradingView webhook secret")

        try:
            result = ingest_tradingview_tick(payload, trigger_scan=True)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        log_agent_event(
            "alerts_agent",
            "INFO",
            f"TV live bar ingested: {result['raw_symbol']} -> {result['symbol']} "
            f"({result['minute_ny']}) close={result['close']:.2f} (basis={result['basis_applied']:+.2f})",
        )
        return result

    @app.post("/api/pixel-office/alerts/test", dependencies=[Depends(read_auth)])
    def alerts_test():
        """Send a Telegram diagnostic ping to verify alert delivery."""
        result = send_test_alert()
        if result["ok"]:
            log_agent_event(
                "alerts_agent",
                "INFO",
                f"Alerts Agent: Telegram test alert delivered ({result['detail']})",
            )
        else:
            log_agent_event(
                "alerts_agent",
                "WARN",
                f"Alerts Agent: Telegram test alert failed — {result['detail']}",
            )
        return result

    # --- Engine control endpoints ---
    _engine_process: dict[str, Any] = {"proc": None, "mode": None}

    @app.post("/api/pixel-office/engine/start", dependencies=[Depends(write_auth)])
    def engine_start():
        """Start the F369 live market analysis loop in background."""
        if _engine_process["proc"] is not None and _engine_process["proc"].poll() is None:
            return {"status": "already_running", "mode": _engine_process["mode"]}
        proc = subprocess.Popen(
            [sys.executable, "-m", "src.f369.run_f369"],
            cwd=str(_AGENT_DIR),
            env={**os.environ, "PYTHONPATH": f"{_AGENT_DIR}:{_AGENT_DIR / 'src'}"},
        )
        _engine_process["proc"] = proc
        _engine_process["mode"] = "live"
        log_agent_event("general_agent", "INFO", "Live scanner started — CashMoney 3-index engine running in LIVE mode")
        return {"status": "started", "mode": "live", "pid": proc.pid}

    @app.post("/api/pixel-office/engine/stop", dependencies=[Depends(write_auth)])
    def engine_stop():
        """Stop the F369 engine process."""
        proc = _engine_process["proc"]
        if proc is None or proc.poll() is not None:
            _engine_process["proc"] = None
            _engine_process["mode"] = None
            return {"status": "not_running"}
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
        _engine_process["proc"] = None
        _engine_process["mode"] = None
        log_agent_event("general_agent", "WARN", "CashMoney engine stopped")
        return {"status": "stopped"}

    @app.post("/api/pixel-office/engine/replay", dependencies=[Depends(write_auth)])
    def engine_replay():
        """Run the F369 replay mode (most recent Friday NY session) and exit."""
        if _engine_process["proc"] is not None and _engine_process["proc"].poll() is None:
            return {"status": "busy", "mode": _engine_process["mode"], "error": "engine already running"}
        proc = subprocess.Popen(
            [sys.executable, "-m", "src.f369.run_f369", "--replay"],
            cwd=str(_AGENT_DIR),
            env={**os.environ, "PYTHONPATH": f"{_AGENT_DIR}:{_AGENT_DIR / 'src'}"},
        )
        _engine_process["proc"] = proc
        _engine_process["mode"] = "replay"
        log_agent_event("general_agent", "INFO", "Replay test started — CashMoney engine running in REPLAY mode")
        # Wait for replay to complete (it's a one-shot)
        try:
            proc.wait(timeout=300)
        except subprocess.TimeoutExpired:
            proc.kill()
            return {"status": "timeout", "error": "replay exceeded 5 minutes"}
        _engine_process["proc"] = None
        _engine_process["mode"] = None
        log_agent_event("general_agent", "INFO", "CashMoney replay completed")
        return {"status": "completed", "mode": "replay"}


def _seed_initial_tasks() -> None:
    """Seed each agent's initial core directive as a task if it has 0 open tasks.

    The General Agent's existing "F369 AI Trading Bot — Architecture and Development
    Update" task is kept intact and not duplicated.
    """
    from src.pixel_agents.office import OfficeManager  # local import to avoid circular

    manager = OfficeManager()
    snapshot = manager.dashboard()

    # Build task counts per agent (only open/assigned, not completed).
    agent_task_counts: dict[str, int] = {aid: 0 for aid in CORE_TRADING_AGENT_IDS}
    for t in snapshot.get("tasks", []):
        aid = t.get("assigned_to")
        if aid in CORE_TRADING_AGENT_IDS and t.get("status") != "completed":
            agent_task_counts[aid] = agent_task_counts.get(aid, 0) + 1

    # Initial core directive for each agent.
    initial_directives: dict[str, tuple[str, str]] = {
        "general_agent": (
            "CashMoney Strategy Q&A & Daily -> 1H -> 15m bias",
            "Answer strategy questions strictly from CashMoney rules; evaluate Daily > 1H > 15m bias and 1H No-SMT Continuation across NQ, ES, YM.",
        ),
        "live_agent": (
            "Manual Trade Assistant & Readiness Brief (NQ, ES, YM)",
            "Monitor NQ, ES, YM in America/New_York (1m lowest TF); provide pre-session bias checks, session liquidity maps, and manual trade checklists.",
        ),
        "backtest_agent": (
            "Chart Vision + Historical Date Replay (NQ, ES, YM)",
            "Replay historical Daily/1H/15m/1m OHLCV (yfinance/CSV) cycle-by-cycle down to 1m SMT -> SMR -> CISD body-close confirmation.",
        ),
        "data_analysis_agent": (
            "Track setup performance and metrics",
            "Maintain setup records, compute win rates, publish PerformanceSnapshot to Central Engine.",
        ),
        "mindset_agent": (
            "Enforce risk discipline and trade caps",
            "Monitor drawdown, daily trade caps, concurrent setups. Publish RiskVerdict to Central Engine.",
        ),
        "alerts_agent": (
            "3-Index Scanner & DOL Take Partial Manager",
            "Fire Telegram + Pixel Office alerts only on Strategy-Point SMT + 1m body-close SMR/CISD with TradingView link; trigger Take Partial when 1st index hits DOL.",
        ),
    }

    for aid, (title, description) in initial_directives.items():
        if agent_task_counts.get(aid, 0) > 0:
            continue  # Already has open/assigned tasks; don't duplicate.
        # Skip if the General Agent already has its architecture task (it does).
        if aid == "general_agent" and any(
            t.get("assigned_to") == "general_agent" and "Architecture" in t.get("title", "")
            for t in snapshot.get("tasks", [])
        ):
            continue
        try:
            manager.create_task(
                task_id=f"{aid}-core-directive",
                title=title,
                description=description,
                workstream=aid.replace("_agent", ""),
                priority="normal",
                owner="system",
                assigned_to=aid,
            )
        except ValueError:
            # Task may already exist from a prior seed; ignore.
            pass
