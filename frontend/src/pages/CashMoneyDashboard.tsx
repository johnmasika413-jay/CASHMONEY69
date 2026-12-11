import {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
  type FormEvent,
} from "react";
import { Link } from "react-router";
import {
  api,
  type MarketChartResponse,
  type OfficeSnapshot,
} from "@/lib/api";
import { cn } from "@/lib/utils";

type TabId = "alerts" | "agents" | "brief" | "backtest" | "mindset" | "chart";

type LogItem = {
  id: string;
  timestamp: string;
  agent_name: string;
  level: string;
  message: string;
};

type StageAlertItem = {
  id: string;
  tag: string;
  symbol: string;
  symbol_label: string;
  pair: string;
  timeframe: string;
  price: number | null;
  level_price: number | null;
  time_ny: string;
  timestamp?: string;
  title: string;
  tv_symbol: string;
  tv_url: string;
  telegram_sent?: boolean;
  sequence?: Array<{ stage: string; time_ny: string; timestamp?: string; price?: number | null }>;
  candles?: Array<{ open: number; high: number; low: number; close: number; time_ny?: string }>;};

type LiveBriefMarketSweep = {
  symbol: string;
  label: string;
  pdh: number | null;
  pdl: number | null;
  current_high: number | null;
  current_low: number | null;
  current_price: number | null;
  taken_pdh: boolean;
  taken_pdl: boolean;
  pdh_taken_at: string | null;
  pdl_taken_at: string | null;
};

type LiveBriefResponse = {
  symbol?: string;
  symbol_label?: string;
  timestamp_ny: string;
  session: string;
  ninety_min_window: [string, string] | { start: string; end: string };
  bias_stack: Record<string, string>;
  bias_details?: Record<string, { bias: string; reason: string }>;
  pdh: number | null;
  pdl: number | null;
  pdh_pdl_sweeps?: {
    verdict: string;
    pdh_taken_by: string[];
    pdl_taken_by: string[];
    pdh_smt: boolean;
    pdl_smt: boolean;
    markets: LiveBriefMarketSweep[];
  };
  session_liquidity_map: Record<string, number | null>;
  ninety_min_cycles: Array<{
    date: string;
    session: string;
    cycle_index: number;
    start_ny: string;
    end_ny: string;
    high: number;
    low: number;
    close: number;
  }>;
  manual_checklist: string[];
  tradingview_url: string;
};

type BacktestReplayResponse = {
  target_date: string;
  source?: string;
  summary?: string;
  highest_probability_setup?: Record<string, unknown> | null;
  cycles?: Array<Record<string, unknown>>;
  error?: string;
  [key: string]: unknown;
};

const TRADINGVIEW_CHARTS: Record<"NQ=F" | "ES=F" | "YM=F", { tvSymbol: string; label: string; url: string }> = {
  "NQ=F": {
    tvSymbol: "BLACKBULL:NAS100",
    label: "NAS100 (BlackBull)",
    url: "https://www.tradingview.com/chart/?symbol=BLACKBULL:NAS100",
  },
  "ES=F": {
    tvSymbol: "BLACKBULL:US500",
    label: "US500 (BlackBull)",
    url: "https://www.tradingview.com/chart/?symbol=BLACKBULL:US500",
  },
  "YM=F": {
    tvSymbol: "BLACKBULL:US30",
    label: "US30 (BlackBull)",
    url: "https://www.tradingview.com/chart/?symbol=BLACKBULL:US30",
  },
};

function playChime() {
  try {
    const AudioCtx = window.AudioContext || (window as unknown as { webkitAudioContext: typeof AudioContext }).webkitAudioContext;
    if (!AudioCtx) return;
    const ctx = new AudioCtx();
    const now = ctx.currentTime;
    const notes = [587.33, 880]; // D5 -> A5 crisp alert chime
    notes.forEach((freq, idx) => {
      const osc = ctx.createOscillator();
      const gain = ctx.createGain();
      osc.type = "sine";
      osc.frequency.setValueAtTime(freq, now + idx * 0.11);
      gain.gain.setValueAtTime(0.001, now + idx * 0.11);
      gain.gain.exponentialRampToValueAtTime(0.14, now + idx * 0.11 + 0.02);
      gain.gain.exponentialRampToValueAtTime(0.0001, now + idx * 0.11 + 0.35);
      osc.connect(gain);
      gain.connect(ctx.destination);
      osc.start(now + idx * 0.11);
      osc.stop(now + idx * 0.11 + 0.36);
    });
  } catch {
    // ignore audio errors if blocked by browser autoplay policy
  }
}

function getNyClockInfo() {
  const now = new Date();
  const nyStr = now.toLocaleString("en-US", {
    timeZone: "America/New_York",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
    hour12: false,
  });
  const nyDate = new Date(now.toLocaleString("en-US", { timeZone: "America/New_York" }));
  const mins = nyDate.getHours() * 60 + nyDate.getMinutes();
  let session = "Asia Block (18:00–02:29 NY)";
  if (mins >= 150 && mins <= 419) session = "London Session (02:30–06:59 NY)";
  else if (mins >= 420 && mins <= 689) session = "NY AM Session (07:00–11:29 NY)";
  else if (mins >= 690 && mins <= 960) session = "NY PM Session (11:30–16:00 NY)";
  return { nyTime: nyStr, session };
}

function formatAgo(isoTs?: string, timeNy?: string): string {
  let eventMs: number | null = null;
  if (isoTs) {
    const parsed = Date.parse(isoTs);
    if (!Number.isNaN(parsed)) eventMs = parsed;
  }
  if (eventMs == null && timeNy && /^\d{2}:\d{2}$/.test(timeNy)) {
    const nyNow = new Date(new Date().toLocaleString("en-US", { timeZone: "America/New_York" }));
    const [hh, mm] = timeNy.split(":").map(Number);
    const candidate = new Date(nyNow);
    candidate.setHours(hh, mm, 0, 0);
    if (candidate.getTime() - nyNow.getTime() > 6 * 3600 * 1000) {
      candidate.setDate(candidate.getDate() - 1);
    }
    const diffMins = Math.max(0, Math.floor((nyNow.getTime() - candidate.getTime()) / 60000));
    if (diffMins < 1) return "just now";
    if (diffMins === 1) return "1 min ago";
    if (diffMins < 60) return `${diffMins} mins ago`;
    const hrs = Math.floor(diffMins / 60);
    const rem = diffMins % 60;
    return rem > 0 ? `${hrs}h ${rem}m ago` : `${hrs}h ago`;
  }
  if (eventMs == null) return "";
  const diffMins = Math.max(0, Math.floor((Date.now() - eventMs) / 60000));
  if (diffMins < 1) return "just now";
  if (diffMins === 1) return "1 min ago";
  if (diffMins < 60) return `${diffMins} mins ago`;
  const hrs = Math.floor(diffMins / 60);
  const rem = diffMins % 60;
  return rem > 0 ? `${hrs}h ${rem}m ago` : `${hrs}h ago`;
}

export function CashMoneyDashboard() {
  const [activeTab, setActiveTab] = useState<TabId>("alerts");
  const [snapshot, setSnapshot] = useState<OfficeSnapshot | null>(null);
  const [serverOnline, setServerOnline] = useState(true);
  const [nyClock, setNyClock] = useState(getNyClockInfo);

  // Engine & sound controls
  const [liveRunning, setLiveRunning] = useState(false);
  const [replayRunning, setReplayRunning] = useState(false);
  const [soundOn, setSoundOn] = useState(true);
  const [telegramStatus, setTelegramStatus] = useState<"idle" | "sending" | "ok" | "error">("idle");
  const [telegramDetail, setTelegramDetail] = useState("");
  const [engineError, setEngineError] = useState("");

  // Strategy points toggle state (visual + filter)
  const [strategyPoints, setStrategyPoints] = useState<Record<string, boolean>>({
    "PWH / PWL": true,
    "PDH / PDL": true,
    "Asia H/L": true,
    "London H/L": true,
    "NY AM / PM H/L": true,
    "90m Cycle H/L": true,
  });

  // Live SSE logs
  const [logs, setLogs] = useState<LogItem[]>([]);
  const [logFilter, setLogFilter] = useState<string>("all");
  const soundOnRef = useRef(soundOn);
  soundOnRef.current = soundOn;

  // Actionable Stage Alerts Feed (PDH/PDL takes, SMT, SMR, CISD)
  const [stageAlerts, setStageAlerts] = useState<StageAlertItem[]>([]);
  const [stageAlertsUpdatedAt, setStageAlertsUpdatedAt] = useState<string>("");
  const [stageAlertsLoading, setStageAlertsLoading] = useState(false);
  const seenStageIdsRef = useRef<Set<string>>(new Set());

  const fetchStageAlerts = useCallback(async (force = false) => {
    setStageAlertsLoading(true);
    try {
      const res = await fetch(`/api/pixel-office/alerts-feed?refresh=${force ? "1" : "0"}`);
      if (!res.ok) return;
      const data = (await res.json()) as { alerts?: StageAlertItem[]; updated_at_ny?: string };
      const items = [...(data.alerts ?? [])].sort((a, b) => {
        const ta = a.timestamp ? Date.parse(a.timestamp) : 0;
        const tb = b.timestamp ? Date.parse(b.timestamp) : 0;
        if (tb !== ta) return tb - ta;
        return (b.time_ny || "").localeCompare(a.time_ny || "");
      });
      let hasNew = false;
      for (const item of items) {
        if (!seenStageIdsRef.current.has(item.id)) {
          if (seenStageIdsRef.current.size > 0) hasNew = true;
          seenStageIdsRef.current.add(item.id);
        }
      }
      if (hasNew && soundOnRef.current) {
        playChime();
      }
      setStageAlerts(items);
      if (data.updated_at_ny) setStageAlertsUpdatedAt(data.updated_at_ny);
    } catch {
      // ignore transient network errors
    } finally {
      setStageAlertsLoading(false);
    }
  }, []);

  useEffect(() => {
    if (activeTab !== "alerts") return;
    void fetchStageAlerts(false);
    const id = setInterval(() => void fetchStageAlerts(false), 15000);
    return () => clearInterval(id);
  }, [activeTab, fetchStageAlerts]);

  // General Agent Q&A
  const [question, setQuestion] = useState("");
  const [qaHistory, setQaHistory] = useState<Array<{ q: string; a: string }>>([]);
  const [qaLoading, setQaLoading] = useState(false);

  // Live Brief
  const [brief, setBrief] = useState<LiveBriefResponse | null>(null);
  const [briefLoading, setBriefLoading] = useState(false);

  // Backtest Replay
  const [btDate, setBtDate] = useState(() => new Date().toISOString().slice(0, 10));
  const [btCsvDir, setBtCsvDir] = useState("");
  const [btImagePath, setBtImagePath] = useState("");
  const [btResult, setBtResult] = useState<BacktestReplayResponse | null>(null);
  const [btLoading, setBtLoading] = useState(false);

  // Market Chart
  const [chart, setChart] = useState<MarketChartResponse | null>(null);
  const [chartLoading, setChartLoading] = useState(false);
  const [chartError, setChartError] = useState("");
  const [symbol, setSymbol] = useState<"NQ=F" | "ES=F" | "YM=F">("NQ=F");
  const [timeframe, setTimeframe] = useState<"1d" | "1h" | "15m" | "1m">("15m");

  useEffect(() => {
    const id = setInterval(() => setNyClock(getNyClockInfo()), 1000);
    return () => clearInterval(id);
  }, []);

  const refreshOffice = useCallback(async () => {
    try {
      const data = await api.getPixelOffice();
      setSnapshot(data);
      setServerOnline(true);
    } catch {
      setServerOnline(false);
    }
  }, []);

  useEffect(() => {
    void refreshOffice();
  }, [refreshOffice]);

  // SSE log stream
  useEffect(() => {
    const es = new EventSource("/api/pixel-office/logs/stream");
    es.onmessage = (ev) => {
      try {
        const entry = JSON.parse(ev.data) as LogItem;
        setLogs((prev) => {
          if (prev.some((x) => x.id === entry.id)) return prev;
          return [entry, ...prev].slice(0, 200);
        });
        if (entry.level === "SIGNAL") {
          void fetchStageAlerts(false);
          if (soundOnRef.current) {
            playChime();
          }
        }
      } catch {
        // ignore malformed event
      }
    };
    return () => es.close();
  }, [fetchStageAlerts]);

  const fetchChart = useCallback(async () => {
    setChartLoading(true);
    setChartError("");
    try {
      const data = await api.getMarketChart({ symbol, timeframe });
      setChart(data);
    } catch (err) {
      setChartError(err instanceof Error ? err.message : String(err));
    } finally {
      setChartLoading(false);
    }
  }, [symbol, timeframe]);

  useEffect(() => {
    if (activeTab === "chart") {
      void fetchChart();
    }
  }, [activeTab, fetchChart]);

  const fetchBrief = useCallback(
    async (targetSym: "NQ=F" | "ES=F" | "YM=F" = symbol, force = false) => {
      setBriefLoading(true);
      try {
        const res = await fetch(
          `/api/pixel-office/live-brief?symbol=${encodeURIComponent(targetSym)}&refresh=${force ? "1" : "0"}`,
        );
        if (res.ok) {
          setBrief((await res.json()) as LiveBriefResponse);
        }
      } finally {
        setBriefLoading(false);
      }
    },
    [symbol],
  );

  useEffect(() => {
    if (activeTab === "brief") {
      void fetchBrief(symbol);
    }
  }, [activeTab, symbol, fetchBrief]);

  async function toggleLiveEngine() {
    setEngineError("");
    const action = liveRunning ? "stop" : "start";
    try {
      const res = await fetch(`/api/pixel-office/engine/${action}`, { method: "POST" });
      if (!res.ok) throw new Error(`Engine ${action} failed (HTTP ${res.status})`);
      setLiveRunning(!liveRunning);
    } catch (err) {
      setEngineError(err instanceof Error ? err.message : String(err));
    }
  }

  async function runReplayTest() {
    setEngineError("");
    setReplayRunning(true);
    try {
      const res = await fetch("/api/pixel-office/engine/replay", { method: "POST" });
      if (!res.ok) throw new Error(`Replay failed (HTTP ${res.status})`);
    } catch (err) {
      setEngineError(err instanceof Error ? err.message : String(err));
    } finally {
      setReplayRunning(false);
    }
  }

  async function handleTestTelegram() {
    setTelegramStatus("sending");
    setTelegramDetail("");
    try {
      const res = await api.postAlertsTest();
      setTelegramStatus(res.ok ? "ok" : "error");
      setTelegramDetail(res.detail || "");
    } catch (err) {
      setTelegramStatus("error");
      setTelegramDetail(err instanceof Error ? err.message : String(err));
    }
  }

  async function handleAskMentor(e: FormEvent) {
    e.preventDefault();
    const q = question.trim();
    if (!q || qaLoading) return;
    setQaLoading(true);
    try {
      const res = await fetch("/api/pixel-office/ask", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ question: q }),
      });
      const data = await res.json();
      setQaHistory((prev) => [{ q, a: String(data.answer ?? JSON.stringify(data)) }, ...prev]);
      setQuestion("");
    } catch (err) {
      setQaHistory((prev) => [
        { q, a: `Error: ${err instanceof Error ? err.message : String(err)}` },
        ...prev,
      ]);
    } finally {
      setQaLoading(false);
    }
  }

  async function handleBacktestSubmit(e: FormEvent) {
    e.preventDefault();
    if (!btDate || btLoading) return;
    setBtLoading(true);
    try {
      const res = await fetch("/api/pixel-office/backtest-replay", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          target_date: btDate,
          image_path: btImagePath.trim() || null,
          csv_dir: btCsvDir.trim() || null,
        }),
      });
      setBtResult((await res.json()) as BacktestReplayResponse);
    } catch (err) {
      setBtResult({
        target_date: btDate,
        error: err instanceof Error ? err.message : String(err),
      });
    } finally {
      setBtLoading(false);
    }
  }

  async function handleChartUpload(file: File | null) {
    if (!file) return;
    try {
      const uploaded = await api.uploadFile(file);
      setBtImagePath(uploaded.file_path);
    } catch (err) {
      setEngineError(err instanceof Error ? err.message : String(err));
    }
  }

  const filteredLogs = useMemo(
    () => (logFilter === "all" ? logs : logs.filter((l) => l.agent_name === logFilter)),
    [logs, logFilter],
  );

  const heroMeta: Record<TabId, { kicker: string; titleStart: string; titleGold: string; sub: string }> = {
    alerts: {
      kicker: "ALERTS",
      titleStart: "Let the agent ",
      titleGold: "watch for you",
      sub: "Pick what you want to be told about. The agent keeps an eye on NAS100, US500, and US30 and alerts you the moment Strategy-Point SMT + 1m body-close SMR/CISD aligns.",
    },
    agents: {
      kicker: "CASHMONEY AGENTS",
      titleStart: "Four specialists, ",
      titleGold: "one playbook",
      sub: "Deterministic Python detects every SMT, SMR, CISD, and DOL partial. Ask the General Agent mentor anything from the Time & Price rules.",
    },
    brief: {
      kicker: "LIVE BRIEF",
      titleStart: "Top-down ",
      titleGold: "session readiness",
      sub: "Daily -> 1H -> 15m directional bias, NY session liquidity map, 90-minute cycle levels, and manual execution checklist.",
    },
    backtest: {
      kicker: "BACKTEST REPLAY",
      titleStart: "Replay any date ",
      titleGold: "cycle by cycle",
      sub: "Upload a chart screenshot and pick a target date to replay Daily, 1H, 15m, and 1m OHLCV down to the highest-probability setup.",
    },
    mindset: {
      kicker: "MINDSET GUARD",
      titleStart: "Protect your ",
      titleGold: "edge & discipline",
      sub: "Automated risk caps, concurrent setup limits, and drawdown monitoring so only A+ setups reach your execution screen.",
    },
    chart: {
      kicker: "MARKET STRUCTURE",
      titleStart: "Synchronized ",
      titleGold: "NQ · ES · YM",
      sub: "Inspect live candles in America/New_York with PDH/PDL, session highs/lows, 90-minute cycles, and FVG/iFVG zones.",
    },
  };

  const hero = heroMeta[activeTab];

  return (
    <div className="min-h-screen bg-[#08090c] text-zinc-100 selection:bg-amber-400/30 selection:text-amber-200">
      {/* Ambient golden glow */}
      <div
        className="pointer-events-none fixed inset-0 z-0"
        style={{
          background:
            "radial-gradient(ellipse 65% 45% at 72% 28%, rgba(245, 183, 0, 0.11), transparent 70%), radial-gradient(ellipse 45% 35% at 20% 10%, rgba(245, 183, 0, 0.05), transparent 65%)",
        }}
      />

      <div className="relative z-10 mx-auto max-w-7xl px-4 pb-16 pt-4 sm:px-6">
        {/* Top Navigation Bar (matching F369 AI aesthetic) */}
        <header className="flex flex-wrap items-center justify-between gap-3 rounded-2xl border border-white/10 bg-[#101217]/90 px-4 py-2.5 backdrop-blur-md">
          {/* Left: Brand + Server Status */}
          <div className="flex items-center gap-3">
            <img
              src="/cashmoney-mascot.jpg"
              alt="CashMoney"
              className="h-8 w-8 rounded-full border border-amber-400/50 object-cover"
            />
            <div className="flex items-center gap-2 text-xs font-medium tracking-wider">
              <span
                className={cn(
                  "h-2 w-2 rounded-full",
                  serverOnline ? "bg-emerald-400 shadow-[0_0_8px_#34d399]" : "bg-red-500",
                )}
              />
              <span className="text-zinc-300">
                SERVER: {serverOnline ? "ONLINE" : "OFFLINE"}
              </span>
            </div>
          </div>

          {/* Center: Pill Tabs */}
          <nav className="flex flex-wrap items-center gap-1 rounded-full border border-white/10 bg-black/50 p-1">
            {(
              [
                { id: "agents", label: "Agents" },
                { id: "alerts", label: "Alerts" },
                { id: "brief", label: "Live Brief" },
                { id: "backtest", label: "Backtest" },
                { id: "mindset", label: "Mindset" },
                { id: "chart", label: "Chart" },
              ] as const
            ).map((tab) => {
              const active = activeTab === tab.id;
              return (
                <button
                  key={tab.id}
                  type="button"
                  onClick={() => setActiveTab(tab.id)}
                  className={cn(
                    "rounded-full px-3.5 py-1.5 text-xs font-medium transition-all",
                    active
                      ? "bg-amber-400/15 text-amber-300 ring-1 ring-amber-400/40 shadow-[0_0_14px_rgba(250,204,21,0.18)]"
                      : "text-zinc-400 hover:bg-white/5 hover:text-zinc-200",
                  )}
                >
                  {tab.label}
                </button>
              );
            })}
          </nav>

          {/* Right: NY Clock + User Badge + Classic Pixel Link */}
          <div className="flex items-center gap-2.5 text-xs">
            <span className="hidden rounded-full border border-white/10 bg-white/5 px-3 py-1 font-mono text-zinc-300 md:inline-flex items-center gap-1.5">
              <span className="text-amber-400">NY</span> {nyClock.nyTime}
            </span>
            <Link
              to="/pixel-office"
              className="rounded-full border border-white/10 bg-white/5 px-3 py-1 text-zinc-400 transition hover:border-amber-400/40 hover:text-amber-300"
            >
              Pixel View
            </Link>
            <div className="flex items-center gap-2 rounded-full border border-white/10 bg-white/5 px-2.5 py-1">
              <span className="h-2 w-2 rounded-full bg-amber-400" />
              <span className="font-medium text-zinc-200">Jaynacy</span>
            </div>
          </div>
        </header>

        {/* Amber Session Notice Banner */}
        <div className="mt-4 flex flex-wrap items-center justify-between gap-2 rounded-xl border border-amber-500/30 bg-amber-500/[0.07] px-4 py-2.5 text-xs text-amber-200/90">
          <div className="flex items-center gap-2.5">
            <span className="font-mono font-bold text-amber-400">||</span>
            <span>
              <strong className="text-amber-300">Active Window:</strong> {nyClock.session} · Synchronized{" "}
              <span className="font-mono text-white">NQ · ES · YM</span> · Lowest timeframe{" "}
              <span className="font-mono text-amber-300">1m</span> (manual TradingView execution).
            </span>
          </div>
          <a
            href={TRADINGVIEW_CHARTS[symbol].url}
            target="_blank"
            rel="noreferrer"
            className="font-medium text-amber-300 underline decoration-amber-400/40 underline-offset-4 hover:text-amber-200"
          >
            Open {TRADINGVIEW_CHARTS[symbol].tvSymbol} ↗
          </a>
        </div>

        {/* Hero Section (matching screenshot) */}
        <section className="mt-8 grid items-center gap-8 lg:grid-cols-12">
          <div className="lg:col-span-7">
            <p className="text-xs font-semibold uppercase tracking-[0.22em] text-amber-400">
              {hero.kicker}
            </p>
            <h1 className="mt-3 text-4xl font-bold tracking-tight text-white sm:text-5xl">
              {hero.titleStart}
              <span className="text-amber-400">{hero.titleGold}</span>
            </h1>
            <p className="mt-4 max-w-xl text-sm leading-relaxed text-zinc-400 sm:text-base">
              {hero.sub}
            </p>

            {/* Hero Action Pills */}
            <div className="mt-6 flex flex-wrap items-center gap-3">
              <button
                type="button"
                onClick={() => void toggleLiveEngine()}
                className={cn(
                  "inline-flex items-center gap-2.5 rounded-full border px-4 py-2 text-xs font-semibold transition",
                  liveRunning
                    ? "border-emerald-400/60 bg-emerald-500/15 text-emerald-300 shadow-[0_0_20px_rgba(16,185,129,0.2)]"
                    : "border-amber-400/50 bg-amber-400/10 text-amber-300 hover:bg-amber-400/20",
                )}
              >
                <span
                  className={cn(
                    "h-2 w-2 rounded-full",
                    liveRunning ? "animate-pulse bg-emerald-400" : "bg-amber-400",
                  )}
                />
                <span>{liveRunning ? "LIVE" : "START LIVE"}</span>
                <span className="text-zinc-300 font-normal">Watching NQ · ES · YM</span>
              </button>

              <button
                type="button"
                onClick={() => setSoundOn((s) => !s)}
                className="inline-flex items-center gap-2 rounded-full border border-white/15 bg-white/5 px-4 py-2 text-xs font-medium text-zinc-200 transition hover:border-white/30"
              >
                <span>{soundOn ? "🔊 Sound on" : "🔇 Sound muted"}</span>
              </button>

              <button
                type="button"
                onClick={playChime}
                className="inline-flex items-center gap-2 rounded-full border border-white/15 bg-white/5 px-4 py-2 text-xs font-medium text-zinc-200 transition hover:border-amber-400/40 hover:text-amber-300"
              >
                <span>▶ Test sound</span>
              </button>

              <button
                type="button"
                onClick={() => void handleTestTelegram()}
                disabled={telegramStatus === "sending"}
                className="inline-flex items-center gap-2 rounded-full border border-white/15 bg-white/5 px-4 py-2 text-xs font-medium text-zinc-200 transition hover:border-amber-400/40 hover:text-amber-300 disabled:opacity-50"
              >
                {telegramStatus === "sending"
                  ? "Sending Telegram…"
                  : telegramStatus === "ok"
                  ? "Telegram OK ✓"
                  : telegramStatus === "error"
                  ? "Telegram Failed ✕"
                  : "Test Telegram"}
              </button>
            </div>

            {engineError && (
              <p className="mt-3 text-xs text-red-400">{engineError}</p>
            )}
            {telegramDetail && (
              <p className={cn("mt-2 text-xs", telegramStatus === "ok" ? "text-emerald-400" : "text-red-400")}>
                Telegram: {telegramDetail}
              </p>
            )}
          </div>

          {/* Right: Glowing Mascot Card + Speech Bubble */}
          <div className="flex flex-col items-center lg:col-span-5">
            <div className="relative flex flex-col items-center rounded-3xl border border-amber-400/30 bg-gradient-to-b from-amber-400/10 via-[#111318] to-[#0b0c10] p-6 shadow-[0_0_50px_rgba(245,183,0,0.12)]">
              <div className="relative h-56 w-56 overflow-hidden rounded-2xl border border-amber-400/25 bg-black/60">
                <img
                  src="/cashmoney-mascot.jpg"
                  alt="CashMoney Agent Mascot"
                  className="h-full w-full object-cover"
                />
              </div>
              <div className="mt-4 max-w-xs rounded-2xl border border-white/10 bg-black/80 px-4 py-2.5 text-center text-xs leading-relaxed text-zinc-300 shadow-lg">
                I&apos;m watching <span className="font-semibold text-amber-300">NQ, ES and YM</span>. The
                second I see something, you&apos;ll <span className="text-white underline decoration-amber-400/60">hear it</span>.
              </div>
            </div>
          </div>
        </section>

        {/* Workspace Panel (changes by active tab) */}
        <section className="mt-10">
          {activeTab === "alerts" && (
            <div className="space-y-6">
              {/* Latest Actionable Stage Alerts (PDH/PDL takes, SMT, SMR, CISD) */}
              <div className="rounded-2xl border border-white/10 bg-[#101217]/90 p-5">
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <div>
                    <h2 className="text-sm font-semibold text-white">
                      Latest alerts
                    </h2>
                    <p className="text-xs text-zinc-400">
                      Live PDH/PDL liquidity takes, 3-index SMT, 1m SMR &amp; CISD — auto-dispatched to Telegram.
                      {stageAlertsUpdatedAt ? ` · Updated ${stageAlertsUpdatedAt}` : ""}
                    </p>
                  </div>
                  <button
                    type="button"
                    onClick={() => void fetchStageAlerts(true)}
                    disabled={stageAlertsLoading}
                    className="rounded-lg border border-amber-400/40 bg-amber-400/10 px-3 py-1.5 text-xs font-medium text-amber-300 transition hover:bg-amber-400/20 disabled:opacity-50"
                  >
                    {stageAlertsLoading ? "Scanning…" : "Scan Now"}
                  </button>
                </div>

                <div className="mt-4 space-y-2.5">
                  {stageAlerts.length === 0 ? (
                    <p className="rounded-xl border border-white/10 bg-black/50 px-4 py-6 text-center text-xs text-zinc-500">
                      {stageAlertsLoading
                        ? "Scanning NAS100, US500, and US30 (DOW) for PDL/PDH takes, SMT, SMR, and CISD…"
                        : "No stage alerts detected yet in the current session."}
                    </p>
                  ) : (
                    stageAlerts.map((item) => {
                      const tagColor =
                        item.tag === "PDL" || item.tag === "PDH"
                          ? "bg-sky-400/20 text-sky-300 ring-1 ring-sky-400/40"
                          : item.tag === "SMT"
                          ? "bg-amber-400/20 text-amber-300 ring-1 ring-amber-400/40"
                          : item.tag === "NO SMT"
                          ? "bg-rose-500/20 text-rose-300 ring-1 ring-rose-500/40"
                          : item.tag === "SMR"
                          ? "bg-violet-400/20 text-violet-300 ring-1 ring-violet-400/40"
                          : "bg-emerald-400/20 text-emerald-300 ring-1 ring-emerald-400/40";
                      return (
                        <div
                          key={item.id}
                          className="flex flex-wrap items-center justify-between gap-4 rounded-xl border border-white/10 bg-black/60 p-3 transition hover:border-amber-400/35"
                        >
                          <div className="flex min-w-0 flex-1 items-center gap-3.5">
                            <MiniAlertThumb candles={item.candles} levelPrice={item.level_price} />
                            <div className="min-w-0 flex-1">
                              <p className="truncate text-sm font-semibold text-white">
                                {item.title}
                              </p>
                              <div className="mt-1.5 flex flex-wrap items-center gap-2 text-[11px]">
                                <span className={cn("rounded px-2 py-0.5 font-mono font-bold uppercase", tagColor)}>
                                  {item.tag}
                                </span>
                                <span className="font-mono text-zinc-300">
                                  {item.pair} · {item.timeframe}
                                  {item.price != null ? ` · ${item.price.toLocaleString(undefined, { maximumFractionDigits: 2 })}` : ""}
                                </span>
                                <span className="font-mono text-zinc-500">
                                  {item.time_ny} NY
                                  {(() => {
                                    const ago = formatAgo(item.timestamp, item.time_ny);
                                    return ago ? ` (${ago})` : "";
                                  })()}
                                </span>
                                {item.telegram_sent && (
                                  <span className="text-emerald-400">Telegram ✓</span>
                                )}
                              </div>
                              {item.sequence && item.sequence.length > 0 && (
                                <div className="mt-1.5 flex flex-wrap items-center gap-1.5 text-[11px] font-mono">
                                  {item.sequence.map((step, idx) => {
                                    const stepAgo = formatAgo(step.timestamp, step.time_ny);
                                    return (
                                      <span key={`${step.stage}-${idx}`} className="inline-flex items-center gap-1.5">
                                        {idx > 0 && <span className="text-zinc-600">→</span>}
                                        <span
                                          className={cn(
                                            "rounded px-1.5 py-0.5 font-semibold",
                                            step.stage === "SMT"
                                              ? "bg-amber-400/15 text-amber-300"
                                              : step.stage === "SMR"
                                              ? "bg-sky-400/15 text-sky-300"
                                              : "bg-emerald-400/15 text-emerald-300",
                                          )}
                                        >
                                          {step.stage} {step.time_ny} NY{stepAgo ? ` (${stepAgo})` : ""}
                                        </span>
                                      </span>
                                    );
                                  })}
                                </div>
                              )}
                            </div>
                          </div>
                          <div className="flex shrink-0 items-center gap-2">
                            <button
                              type="button"
                              onClick={() => {
                                if (item.symbol === "NQ=F" || item.symbol === "ES=F" || item.symbol === "YM=F") {
                                  setSymbol(item.symbol);
                                }
                                setActiveTab("chart");
                              }}
                              className="rounded-lg border border-white/15 bg-white/5 px-2.5 py-1.5 text-xs font-medium text-zinc-200 transition hover:border-amber-400/40 hover:text-amber-300"
                            >
                              View Chart
                            </button>
                            <a
                              href={item.tv_url}
                              target="_blank"
                              rel="noreferrer"
                              className="rounded-lg border border-amber-400/40 bg-amber-400/15 px-3 py-1.5 text-xs font-semibold text-amber-300 transition hover:bg-amber-400/25"
                            >
                              Open {item.tv_symbol} ↗
                            </a>
                          </div>
                        </div>
                      );
                    })
                  )}
                </div>
              </div>

              <div className="grid gap-6 lg:grid-cols-12">
              {/* Left: Strategy Points & Rules */}
              <div className="space-y-4 lg:col-span-5">
                <div className="rounded-2xl border border-white/10 bg-[#101217]/90 p-5">
                  <div className="flex items-center justify-between">
                    <h2 className="text-sm font-semibold text-white">
                      Valid Strategy Points (SMT Gating)
                    </h2>
                    <span className="rounded-full bg-amber-400/15 px-2.5 py-0.5 text-[11px] font-medium text-amber-300">
                      Strict Python
                    </span>
                  </div>
                  <p className="mt-1 text-xs text-zinc-400">
                    SMT is ignored unless it occurs at one of these key liquidity locations.
                  </p>
                  <div className="mt-4 grid grid-cols-2 gap-2.5">
                    {Object.entries(strategyPoints).map(([label, enabled]) => (
                      <button
                        key={label}
                        type="button"
                        onClick={() =>
                          setStrategyPoints((prev) => ({ ...prev, [label]: !prev[label] }))
                        }
                        className={cn(
                          "flex items-center justify-between rounded-xl border px-3 py-2 text-xs font-medium transition",
                          enabled
                            ? "border-amber-400/40 bg-amber-400/10 text-amber-200"
                            : "border-white/10 bg-white/[0.02] text-zinc-500",
                        )}
                      >
                        <span>{label}</span>
                        <span className={enabled ? "text-amber-400" : "text-zinc-600"}>
                          {enabled ? "ON" : "OFF"}
                        </span>
                      </button>
                    ))}
                  </div>
                </div>

                <div className="rounded-2xl border border-white/10 bg-[#101217]/90 p-5">
                  <h3 className="text-sm font-semibold text-white">
                    Execution &amp; DOL Partial Rules
                  </h3>
                  <ul className="mt-3 space-y-2 text-xs text-zinc-300">
                    <li className="flex items-start gap-2">
                      <span className="mt-0.5 text-amber-400">●</span>
                      <span>
                        <strong>1m Body-Close Rule:</strong> SMR &amp; CISD require full candle body closes (wicks are noise).
                      </span>
                    </li>
                    <li className="flex items-start gap-2">
                      <span className="mt-0.5 text-amber-400">●</span>
                      <span>
                        <strong>DOL Take Partial:</strong> Triggers an instant alert the moment any 1 of NQ, ES, or YM hits DOL first.
                      </span>
                    </li>
                  </ul>
                  <div className="mt-4 flex flex-wrap gap-2">
                    <button
                      type="button"
                      disabled={replayRunning}
                      onClick={() => void runReplayTest()}
                      className="rounded-lg border border-amber-400/40 bg-amber-400/10 px-3 py-1.5 text-xs font-medium text-amber-300 hover:bg-amber-400/20 disabled:opacity-50"
                    >
                      {replayRunning ? "Running Friday Replay…" : "Run Friday Replay Test"}
                    </button>
                    <button
                      type="button"
                      onClick={() => setActiveTab("chart")}
                      className="rounded-lg border border-white/15 bg-white/5 px-3 py-1.5 text-xs font-medium text-zinc-200 hover:bg-white/10"
                    >
                      View Market Chart →
                    </button>
                  </div>
                </div>
              </div>

              {/* Right: Live Execution Log & Alert Feed */}
              <div className="rounded-2xl border border-white/10 bg-[#101217]/90 p-5 lg:col-span-7">
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <div>
                    <h2 className="text-sm font-semibold text-white">
                      Live 3-Index Scanner &amp; Alert Stream
                    </h2>
                    <p className="text-xs text-zinc-400">
                      Real-time SSE feed from the deterministic Python engine.
                    </p>
                  </div>
                  <select
                    value={logFilter}
                    onChange={(e) => setLogFilter(e.target.value)}
                    className="rounded-lg border border-white/15 bg-black/60 px-2.5 py-1.5 text-xs text-zinc-200 outline-none"
                  >
                    <option value="all">All Agents</option>
                    <option value="General Agent">General Agent</option>
                    <option value="Live Agent">Live Agent</option>
                    <option value="Backtest Agent">Backtest Agent</option>
                    <option value="Alerts Agent">Alerts Agent</option>
                    <option value="Mindset Agent">Mindset Agent</option>
                  </select>
                </div>

                <div className="mt-4 h-80 overflow-y-auto rounded-xl border border-white/10 bg-black/70 p-3 font-mono text-xs">
                  {filteredLogs.length === 0 ? (
                    <p className="text-zinc-500 italic">
                      Waiting for scanner events… Click &ldquo;START LIVE&rdquo; or &ldquo;Run Friday Replay Test&rdquo;.
                    </p>
                  ) : (
                    <div className="space-y-1.5">
                      {filteredLogs.map((entry) => (
                        <div key={entry.id} className="flex gap-2 break-words">
                          <span className="shrink-0 text-zinc-500">
                            {entry.timestamp.slice(11, 19)}
                          </span>
                          <span
                            className={cn(
                              "shrink-0 font-semibold",
                              entry.level === "SIGNAL"
                                ? "text-amber-400"
                                : entry.level === "ERROR"
                                ? "text-red-400"
                                : entry.level === "WARN"
                                ? "text-orange-300"
                                : "text-emerald-400",
                            )}
                          >
                            [{entry.level}]
                          </span>
                          <span className="text-zinc-200">
                            <span className="text-zinc-400">{entry.agent_name}:</span> {entry.message}
                          </span>
                        </div>
                      ))}
                    </div>
                  )}
                </div>
              </div>
            </div>
            </div>
          )}

          {activeTab === "agents" && (
            <div className="grid gap-6 lg:grid-cols-12">
              {/* General Agent Q&A Mentor */}
              <div className="rounded-2xl border border-amber-400/25 bg-[#101217]/90 p-5 lg:col-span-5">
                <h2 className="text-sm font-semibold text-amber-300">
                  General Agent — Strategy Q&amp;A Mentor
                </h2>
                <p className="mt-1 text-xs text-zinc-400">
                  Answers strictly from the CashMoney Time &amp; Price playbook (no retail indicator noise).
                </p>
                <form onSubmit={(e) => void handleAskMentor(e)} className="mt-4 flex gap-2">
                  <input
                    value={question}
                    onChange={(e) => setQuestion(e.target.value)}
                    placeholder="e.g. What happens if all 3 sweep PDH with no SMT?"
                    className="flex-1 rounded-xl border border-white/15 bg-black/60 px-3 py-2 text-xs text-white placeholder:text-zinc-500 outline-none focus:border-amber-400/50"
                  />
                  <button
                    type="submit"
                    disabled={qaLoading || !question.trim()}
                    className="rounded-xl bg-amber-400 px-4 py-2 text-xs font-semibold text-black transition hover:bg-amber-300 disabled:opacity-50"
                  >
                    {qaLoading ? "…" : "Ask"}
                  </button>
                </form>

                <div className="mt-4 max-h-72 space-y-3 overflow-y-auto">
                  {qaHistory.map((item, i) => (
                    <div key={i} className="rounded-xl border border-white/10 bg-black/50 p-3 text-xs">
                      <p className="font-semibold text-amber-300">Q: {item.q}</p>
                      <p className="mt-1.5 whitespace-pre-wrap leading-relaxed text-zinc-200">
                        {item.a}
                      </p>
                    </div>
                  ))}
                </div>
              </div>

              {/* 6 Agents Grid */}
              <div className="grid gap-4 sm:grid-cols-2 lg:col-span-7">
                {(snapshot?.agents ?? []).map((agent) => (
                  <div
                    key={agent.id}
                    className="rounded-2xl border border-white/10 bg-[#101217]/90 p-4 transition hover:border-amber-400/30"
                  >
                    <div className="flex items-center justify-between">
                      <h3 className="text-sm font-semibold text-white">{agent.name}</h3>
                      <span className="rounded-full border border-amber-400/30 bg-amber-400/10 px-2 py-0.5 text-[10px] font-medium text-amber-300">
                        {agent.rank}
                      </span>
                    </div>
                    <p className="mt-1.5 text-xs text-zinc-400">
                      {agent.role_description || agent.role}
                    </p>
                    {agent.latest_log && (
                      <p className="mt-3 truncate rounded-lg bg-black/50 px-2.5 py-1.5 font-mono text-[11px] text-zinc-300">
                        [{agent.latest_log.level}] {agent.latest_log.message}
                      </p>
                    )}
                  </div>
                ))}
              </div>
            </div>
          )}

          {activeTab === "brief" && (
            <div className="space-y-6">
              <div className="rounded-2xl border border-white/10 bg-[#101217]/90 p-6">
                <div className="flex flex-wrap items-center justify-between gap-3">
                  <div>
                    <h2 className="text-base font-semibold text-white">
                      Live Readiness Brief (NY Time) {brief?.symbol_label ? `· ${brief.symbol_label}` : ""}
                    </h2>
                    <p className="text-xs text-zinc-400">
                      {brief ? `${brief.timestamp_ny} · ${brief.session}` : "Fetching live session map…"}
                    </p>
                  </div>
                  <div className="flex flex-wrap items-center gap-2">
                    {([
                      { sym: "NQ=F", label: "NAS100 (NQ)" },
                      { sym: "ES=F", label: "US500 (ES)" },
                      { sym: "YM=F", label: "US30 (YM)" },
                    ] as const).map(({ sym, label }) => (
                      <button
                        key={sym}
                        type="button"
                        onClick={() => setSymbol(sym)}
                        className={cn(
                          "rounded-lg border px-3 py-1.5 text-xs font-semibold transition",
                          symbol === sym
                            ? "border-amber-400/60 bg-amber-400/15 text-amber-300"
                            : "border-white/10 bg-white/5 text-zinc-400 hover:text-white",
                        )}
                      >
                        {label}
                      </button>
                    ))}
                    <button
                      type="button"
                      onClick={() => void fetchBrief(symbol, true)}
                      disabled={briefLoading}
                      className="rounded-lg border border-amber-400/40 bg-amber-400/10 px-3.5 py-1.5 text-xs font-medium text-amber-300 hover:bg-amber-400/20 disabled:opacity-50"
                    >
                      {briefLoading ? "Analyzing…" : "Refresh Brief"}
                    </button>
                  </div>
                </div>

                {brief && (
                  <div className="mt-6 grid gap-6 md:grid-cols-3">
                    <div className="rounded-xl border border-white/10 bg-black/50 p-4">
                      <h3 className="text-xs font-semibold uppercase tracking-wider text-amber-400">
                        Bias Stack &amp; Key Levels
                      </h3>
                      <div className="mt-3 space-y-3 text-xs">
                        {Object.entries(brief.bias_stack || {}).map(([tf, dir]) => {
                          const detail = brief.bias_details?.[tf];
                          const isBull = dir.toLowerCase() === "bullish";
                          const isBear = dir.toLowerCase() === "bearish";
                          return (
                            <div key={tf} className="rounded-lg border border-white/5 bg-white/[0.02] p-2.5">
                              <div className="flex items-center justify-between">
                                <span className="font-semibold uppercase text-zinc-300">{tf}</span>
                                <span
                                  className={cn(
                                    "rounded-full px-2 py-0.5 font-mono text-[11px] font-bold uppercase",
                                    isBull
                                      ? "bg-emerald-500/20 text-emerald-300"
                                      : isBear
                                      ? "bg-red-500/20 text-red-300"
                                      : "bg-zinc-700/40 text-zinc-400",
                                  )}
                                >
                                  {dir}
                                </span>
                              </div>
                              {detail?.reason && (
                                <p className="mt-1 text-[11px] leading-snug text-zinc-400">{detail.reason}</p>
                              )}
                            </div>
                          );
                        })}
                        <div className="my-2 border-t border-white/10" />
                        <div className="flex justify-between">
                          <span className="text-zinc-400">PDH</span>
                          <span className="font-mono text-amber-300">
                            {brief.pdh != null ? brief.pdh.toFixed(2) : "—"}
                          </span>
                        </div>
                        <div className="flex justify-between">
                          <span className="text-zinc-400">PDL</span>
                          <span className="font-mono text-sky-300">
                            {brief.pdl != null ? brief.pdl.toFixed(2) : "—"}
                          </span>
                        </div>
                      </div>
                    </div>

                    <div className="rounded-xl border border-white/10 bg-black/50 p-4">
                      <h3 className="text-xs font-semibold uppercase tracking-wider text-amber-400">
                        Session Liquidity Map
                      </h3>
                      <div className="mt-3 grid grid-cols-2 gap-2 text-xs">
                        {Object.entries(brief.session_liquidity_map || {}).length === 0 ? (
                          <p className="col-span-2 text-zinc-500">No session levels computed yet.</p>
                        ) : (
                          Object.entries(brief.session_liquidity_map || {}).map(([k, v]) => (
                            <div key={k} className="rounded-lg border border-white/5 bg-white/[0.02] p-2">
                              <div className="text-[10px] uppercase text-zinc-500">{k.replace(/_/g, " ")}</div>
                              <div className="font-mono text-zinc-200">{v != null ? v.toFixed(2) : "—"}</div>
                            </div>
                          ))
                        )}
                      </div>
                    </div>

                    <div className="rounded-xl border border-white/10 bg-black/50 p-4">
                      <h3 className="text-xs font-semibold uppercase tracking-wider text-amber-400">
                        Manual Trade Checklist
                      </h3>
                      <ul className="mt-3 space-y-2 text-xs text-zinc-300">
                        {(brief.manual_checklist || []).map((step, idx) => (
                          <li key={idx} className="flex items-start gap-2">
                            <span className="text-amber-400">✓</span>
                            <span>{step}</span>
                          </li>
                        ))}
                      </ul>
                    </div>
                  </div>
                )}
              </div>

              {/* PDH / PDL Sweep Tracker Across All 3 Markets */}
              {brief?.pdh_pdl_sweeps && (
                <div className="rounded-2xl border border-white/10 bg-[#101217]/90 p-6">
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <div>
                      <h3 className="text-sm font-semibold text-white">
                        3-Index PDH / PDL Liquidity Sweep Tracker
                      </h3>
                      <p className="mt-0.5 text-xs text-amber-300/90">
                        {brief.pdh_pdl_sweeps.verdict}
                      </p>
                    </div>
                    <span className="rounded-full border border-amber-400/30 bg-amber-400/10 px-3 py-1 text-[11px] font-medium text-amber-300">
                      {brief.pdh_pdl_sweeps.pdh_smt || brief.pdh_pdl_sweeps.pdl_smt
                        ? "SMT Divergence Active"
                        : "No PDH/PDL SMT"}
                    </span>
                  </div>

                  <div className="mt-4 grid gap-4 md:grid-cols-3">
                    {brief.pdh_pdl_sweeps.markets.map((m) => (
                      <button
                        key={m.symbol}
                        type="button"
                        onClick={() => setSymbol(m.symbol as "NQ=F" | "ES=F" | "YM=F")}
                        className={cn(
                          "rounded-xl border p-4 text-left transition",
                          symbol === m.symbol
                            ? "border-amber-400/60 bg-amber-400/[0.06]"
                            : "border-white/10 bg-black/50 hover:border-white/25",
                        )}
                      >
                        <div className="flex items-center justify-between">
                          <span className="text-sm font-semibold text-white">{m.label}</span>
                          <span className="font-mono text-xs text-zinc-400">
                            {m.current_price != null ? m.current_price.toFixed(2) : "—"}
                          </span>
                        </div>
                        <div className="mt-3 flex flex-wrap gap-2">
                          <span
                            className={cn(
                              "rounded-full px-2.5 py-0.5 text-[11px] font-semibold",
                              m.taken_pdh
                                ? "bg-amber-400/20 text-amber-300 ring-1 ring-amber-400/40"
                                : "bg-white/5 text-zinc-500",
                            )}
                          >
                            {m.taken_pdh
                              ? `✓ PDH TAKEN${m.pdh_taken_at ? ` (${m.pdh_taken_at})` : ""}`
                              : "PDH Untouched"}
                          </span>
                          <span
                            className={cn(
                              "rounded-full px-2.5 py-0.5 text-[11px] font-semibold",
                              m.taken_pdl
                                ? "bg-sky-400/20 text-sky-300 ring-1 ring-sky-400/40"
                                : "bg-white/5 text-zinc-500",
                            )}
                          >
                            {m.taken_pdl
                              ? `✓ PDL TAKEN${m.pdl_taken_at ? ` (${m.pdl_taken_at})` : ""}`
                              : "PDL Untouched"}
                          </span>
                        </div>
                        <div className="mt-3 flex justify-between font-mono text-[11px] text-zinc-400">
                          <span>PDH: {m.pdh != null ? m.pdh.toFixed(2) : "—"}</span>
                          <span>PDL: {m.pdl != null ? m.pdl.toFixed(2) : "—"}</span>
                        </div>
                      </button>
                    ))}
                  </div>
                </div>
              )}
            </div>
          )}

          {activeTab === "backtest" && (
            <div className="grid gap-6 lg:grid-cols-12">
              <form
                onSubmit={(e) => void handleBacktestSubmit(e)}
                className="space-y-4 rounded-2xl border border-white/10 bg-[#101217]/90 p-5 lg:col-span-5"
              >
                <h2 className="text-sm font-semibold text-white">
                  Historical Date Replay &amp; Chart Vision
                </h2>
                <div>
                  <label className="block text-xs text-zinc-400">Target Date (NY)</label>
                  <input
                    type="date"
                    required
                    value={btDate}
                    onChange={(e) => setBtDate(e.target.value)}
                    className="mt-1 w-full rounded-xl border border-white/15 bg-black/60 px-3 py-2 text-xs text-white outline-none focus:border-amber-400/50"
                  />
                </div>
                <div>
                  <label className="block text-xs text-zinc-400">
                    Optional Chart Screenshot (for vision context)
                  </label>
                  <input
                    type="file"
                    accept="image/*"
                    onChange={(e) => void handleChartUpload(e.target.files?.[0] ?? null)}
                    className="mt-1 w-full text-xs text-zinc-400 file:mr-3 file:rounded-lg file:border-0 file:bg-amber-400/15 file:px-3 file:py-1.5 file:text-xs file:font-semibold file:text-amber-300"
                  />
                  {btImagePath && (
                    <p className="mt-1 truncate font-mono text-[11px] text-emerald-400">
                      Uploaded: {btImagePath}
                    </p>
                  )}
                </div>
                <div>
                  <label className="block text-xs text-zinc-400">
                    Optional Local CSV / MT5 Directory (for older dates)
                  </label>
                  <input
                    type="text"
                    value={btCsvDir}
                    onChange={(e) => setBtCsvDir(e.target.value)}
                    placeholder="/path/to/mt5_exports"
                    className="mt-1 w-full rounded-xl border border-white/15 bg-black/60 px-3 py-2 text-xs text-white placeholder:text-zinc-600 outline-none focus:border-amber-400/50"
                  />
                </div>
                <button
                  type="submit"
                  disabled={btLoading}
                  className="w-full rounded-xl bg-amber-400 px-4 py-2.5 text-xs font-semibold text-black transition hover:bg-amber-300 disabled:opacity-50"
                >
                  {btLoading ? "Replaying Session…" : "Run Historical Date Replay"}
                </button>
              </form>

              <div className="rounded-2xl border border-white/10 bg-[#101217]/90 p-5 lg:col-span-7">
                <h2 className="text-sm font-semibold text-white">Replay Output</h2>
                {!btResult ? (
                  <p className="mt-3 text-xs text-zinc-500">
                    Select a date and click &ldquo;Run Historical Date Replay&rdquo; to inspect the cycle-by-cycle breakdown.
                  </p>
                ) : (
                  <pre className="mt-3 max-h-96 overflow-auto rounded-xl border border-white/10 bg-black/70 p-4 font-mono text-xs text-zinc-200">
                    {JSON.stringify(btResult, null, 2)}
                  </pre>
                )}
              </div>
            </div>
          )}

          {activeTab === "mindset" && (
            <div className="grid gap-6 md:grid-cols-3">
              <div className="rounded-2xl border border-white/10 bg-[#101217]/90 p-5">
                <p className="text-xs uppercase tracking-wider text-amber-400">Daily Trade Cap</p>
                <p className="mt-2 text-3xl font-bold text-white">3 Max</p>
                <p className="mt-1 text-xs text-zinc-400">
                  Prevents overtrading after a session win or loss.
                </p>
              </div>
              <div className="rounded-2xl border border-white/10 bg-[#101217]/90 p-5">
                <p className="text-xs uppercase tracking-wider text-amber-400">Concurrent Setups</p>
                <p className="mt-2 text-3xl font-bold text-white">2 Max</p>
                <p className="mt-1 text-xs text-zinc-400">
                  Enforced by Mindset Agent before Alerts Agent fires.
                </p>
              </div>
              <div className="rounded-2xl border border-white/10 bg-[#101217]/90 p-5">
                <p className="text-xs uppercase tracking-wider text-amber-400">Daily Drawdown Guard</p>
                <p className="mt-2 text-3xl font-bold text-white">2.0%</p>
                <p className="mt-1 text-xs text-zinc-400">
                  Blocks further alerts if daily drawdown threshold is breached.
                </p>
              </div>
            </div>
          )}

          {activeTab === "chart" && (
            <div className="rounded-2xl border border-white/10 bg-[#101217]/90 p-5">
              <div className="flex flex-wrap items-center justify-between gap-3">
                <div className="flex items-center gap-2">
                  <h2 className="text-sm font-semibold text-white">
                    {TRADINGVIEW_CHARTS[symbol].label}
                  </h2>
                  <span className="rounded-full bg-amber-400/15 px-2.5 py-0.5 font-mono text-[11px] text-amber-300">
                    {TRADINGVIEW_CHARTS[symbol].tvSymbol} · {timeframe.toUpperCase()}
                  </span>
                </div>
                <div className="flex flex-wrap items-center gap-2">
                  {([
                    { sym: "NQ=F", label: "NAS100 (NQ)" },
                    { sym: "ES=F", label: "US500 (ES)" },
                    { sym: "YM=F", label: "US30 (YM)" },
                  ] as const).map(({ sym, label }) => (
                    <button
                      key={sym}
                      type="button"
                      onClick={() => setSymbol(sym)}
                      className={cn(
                        "rounded-lg border px-3 py-1 text-xs font-semibold transition",
                        symbol === sym
                          ? "border-amber-400/60 bg-amber-400/15 text-amber-300"
                          : "border-white/10 bg-white/5 text-zinc-400 hover:text-white",
                      )}
                    >
                      {label}
                    </button>
                  ))}
                  <select
                    value={timeframe}
                    onChange={(e) => setTimeframe(e.target.value as "1d" | "1h" | "15m" | "1m")}
                    className="rounded-lg border border-white/15 bg-black/60 px-2.5 py-1 text-xs text-zinc-200 outline-none"
                  >
                    <option value="1d">1D</option>
                    <option value="1h">1H</option>
                    <option value="15m">15M</option>
                    <option value="1m">1M</option>
                  </select>
                </div>
              </div>

              {chartError && <p className="mt-3 text-xs text-red-400">{chartError}</p>}

              <div className="mt-4">
                <DarkCandleChart chart={chart} loading={chartLoading} />
              </div>

              <div className="mt-3 flex flex-wrap items-center justify-between gap-2 rounded-xl border border-amber-400/25 bg-amber-400/[0.05] px-4 py-2.5 text-xs">
                <span className="font-medium text-zinc-200">
                  TradingView Red-Flagged Charts (BlackBull):
                </span>
                <div className="flex flex-wrap items-center gap-3">
                  {(["NQ=F", "ES=F", "YM=F"] as const).map((sym) => (
                    <a
                      key={sym}
                      href={TRADINGVIEW_CHARTS[sym].url}
                      target="_blank"
                      rel="noreferrer"
                      className="rounded-md border border-amber-400/30 bg-black/50 px-2.5 py-1 font-mono text-[11px] text-amber-300 transition hover:border-amber-400 hover:bg-amber-400/15"
                    >
                      {TRADINGVIEW_CHARTS[sym].tvSymbol} ↗
                    </a>
                  ))}
                </div>
              </div>

              {chart && (
                <div className="mt-3 space-y-3">
                  <div className="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-white/10 bg-black/60 px-4 py-2.5 text-xs">
                    <div className="flex flex-wrap items-center gap-4">
                      <span>
                        HTF Bias:{" "}
                        <strong className="font-mono uppercase text-amber-300">
                          {chart.htf_bias}
                        </strong>
                      </span>
                      <span>
                        Price:{" "}
                        <strong className="font-mono text-white">
                          {chart.current_price != null ? chart.current_price.toFixed(2) : "—"}
                        </strong>
                      </span>
                      <span>
                        PDH:{" "}
                        <strong className="font-mono text-amber-300">
                          {chart.pdh != null ? chart.pdh.toFixed(2) : "—"}
                        </strong>
                      </span>
                      <span>
                        PDL:{" "}
                        <strong className="font-mono text-sky-400">
                          {chart.pdl != null ? chart.pdl.toFixed(2) : "—"}
                        </strong>
                      </span>
                      <span>
                        Asia H/L:{" "}
                        <strong className="font-mono text-violet-400">
                          {chart.session_levels?.asia_high != null ? chart.session_levels.asia_high.toFixed(2) : "—"}
                          {" / "}
                          {chart.session_levels?.asia_low != null ? chart.session_levels.asia_low.toFixed(2) : "—"}
                        </strong>
                      </span>
                      <span>
                        London 270m H/L:{" "}
                        <strong className="font-mono text-orange-400">
                          {chart.session_levels?.london_high != null ? chart.session_levels.london_high.toFixed(2) : "—"}
                          {" / "}
                          {chart.session_levels?.london_low != null ? chart.session_levels.london_low.toFixed(2) : "—"}
                        </strong>
                      </span>
                      <span>
                        NY AM H/L:{" "}
                        <strong className="font-mono text-teal-400">
                          {chart.session_levels?.ny_am_high != null ? chart.session_levels.ny_am_high.toFixed(2) : "—"}
                          {" / "}
                          {chart.session_levels?.ny_am_low != null ? chart.session_levels.ny_am_low.toFixed(2) : "—"}
                        </strong>
                      </span>
                      <span>
                        NY PM H/L:{" "}
                        <strong className="font-mono text-rose-400">
                          {chart.session_levels?.ny_pm_high != null ? chart.session_levels.ny_pm_high.toFixed(2) : "—"}
                          {" / "}
                          {chart.session_levels?.ny_pm_low != null ? chart.session_levels.ny_pm_low.toFixed(2) : "—"}
                        </strong>
                      </span>
                    </div>
                    <a
                      href={TRADINGVIEW_CHARTS[symbol].url}
                      target="_blank"
                      rel="noreferrer"
                      className="text-amber-300 hover:underline"
                    >
                      Execute {TRADINGVIEW_CHARTS[symbol].tvSymbol} on TradingView ↗
                    </a>
                  </div>

                  {/* SMT / SMR / CISD Tick Locations */}
                  <div className="grid gap-2 sm:grid-cols-3">
                    {([
                      { key: "smt", label: "SMT Tick", accent: "border-amber-400/40 bg-amber-400/10 text-amber-300" },
                      { key: "smr", label: "SMR Tick (1m)", accent: "border-sky-400/40 bg-sky-400/10 text-sky-300" },
                      { key: "cisd", label: "CISD Tick (Body)", accent: "border-emerald-400/40 bg-emerald-400/10 text-emerald-300" },
                    ] as const).map(({ key, label, accent }) => {
                      const m = (chart.markers ?? []).find((x) => x.type === key);
                      return (
                        <div
                          key={key}
                          className={cn(
                            "rounded-xl border px-3 py-2 text-xs",
                            m ? accent : "border-white/10 bg-black/40 text-zinc-500",
                          )}
                        >
                          <div className="flex items-center justify-between font-semibold">
                            <span>{m ? `✓ ${label}` : `○ ${label}`}</span>
                            <span className="font-mono text-[11px]">
                              {m?.time_ny ? `${m.time_ny} NY` : "Pending"}
                            </span>
                          </div>
                          <div className="mt-1 font-mono text-[11px] opacity-90">
                            {m && typeof m.price === "number"
                              ? `@ ${m.price.toFixed(2)}${m.strategy_point ? ` · ${m.strategy_point}` : ""}`
                              : "Awaiting confirmation"}
                          </div>
                        </div>
                      );
                    })}
                  </div>
                </div>
              )}
            </div>
          )}
        </section>

        {/* Educational Footer Disclaimer (matching screenshot) */}
        <footer className="mt-12 border-t border-white/10 pt-5 text-center text-[11px] text-zinc-500">
          For educational purposes only: CashMoney Time &amp; Price assistant, not financial advice.
          Deterministic Python detection only; manual execution on TradingView.
        </footer>
      </div>
    </div>
  );
}

function DarkCandleChart({
  chart,
  loading,
}: {
  chart: MarketChartResponse | null;
  loading: boolean;
}) {
  const candles = chart?.candles ?? [];
  const pdh = chart?.pdh ?? null;
  const pdl = chart?.pdl ?? null;
  const asiaHigh = chart?.session_levels?.asia_high ?? null;
  const asiaLow = chart?.session_levels?.asia_low ?? null;
  const londonHigh = chart?.session_levels?.london_high ?? null;
  const londonLow = chart?.session_levels?.london_low ?? null;
  const nyAmHigh = chart?.session_levels?.ny_am_high ?? null;
  const nyAmLow = chart?.session_levels?.ny_am_low ?? null;
  const nyPmHigh = chart?.session_levels?.ny_pm_high ?? null;
  const nyPmLow = chart?.session_levels?.ny_pm_low ?? null;
  const cycles90m = chart?.cycle_90m_levels ?? [];
  const zones = chart?.zones ?? [];
  const markers = chart?.markers ?? [];

  if (loading && candles.length === 0) {
    return (
      <div className="flex h-72 items-center justify-center rounded-xl border border-white/10 bg-black/60 text-xs text-zinc-400">
        Loading synchronized market candles…
      </div>
    );
  }
  if (candles.length === 0) {
    return (
      <div className="flex h-72 items-center justify-center rounded-xl border border-white/10 bg-black/60 text-xs text-zinc-500">
        No candle data available for this timeframe.
      </div>
    );
  }

  let minP = Infinity;
  let maxP = -Infinity;
  for (const c of candles) {
    minP = Math.min(minP, c.low);
    maxP = Math.max(maxP, c.high);
  }
  for (const lvl of [pdh, pdl, asiaHigh, asiaLow, londonHigh, londonLow, nyAmHigh, nyAmLow, nyPmHigh, nyPmLow]) {
    if (lvl != null) {
      minP = Math.min(minP, lvl);
      maxP = Math.max(maxP, lvl);
    }
  }
  const pad = (maxP - minP) * 0.08 || 1;
  minP -= pad;
  maxP += pad;

  const w = 860;
  const h = 350;
  const p = { top: 36, right: 126, bottom: 28, left: 56 };
  const plotW = w - p.left - p.right;
  const plotH = h - p.top - p.bottom;
  const xFor = (i: number) => p.left + (i / Math.max(candles.length - 1, 1)) * plotW;
  const yFor = (price: number) => p.top + ((maxP - price) / (maxP - minP)) * plotH;
  const cw = Math.max(3, Math.min(12, (plotW / candles.length) * 0.68));

  // Automatic NY day separator lines & top day labels on intraday timeframes (1H, 15M, 1M)
  const dayBreaks: Array<{ index: number; x: number; label: string; drawLine: boolean }> = [];
  if (chart?.timeframe !== "1d") {
    const formatDayLabel = (dateStr: string) => {
      const dt = new Date(`${dateStr}T12:00:00Z`);
      if (Number.isNaN(dt.getTime())) return dateStr;
      const wd = dt.toLocaleDateString("en-US", { weekday: "short", timeZone: "UTC" });
      return `${wd} ${dt.getUTCMonth() + 1}/${dt.getUTCDate()}`;
    };
    let prevDate = "";
    candles.forEach((c, i) => {
      const dateStr = (c.timestamp || "").slice(0, 10);
      if (!dateStr || dateStr === prevDate) return;
      prevDate = dateStr;
      dayBreaks.push({
        index: i,
        x: xFor(i),
        label: formatDayLabel(dateStr),
        drawLine: i > 0,
      });
    });
  }

  let lastDayLabelX = -Infinity;
  const visibleDayLabels = dayBreaks.filter((d, idx) => {
    const nextX = dayBreaks[idx + 1]?.x ?? Infinity;
    if (d.x - lastDayLabelX < 54) return false;
    if (!d.drawLine && nextX - d.x < 54) return false;
    lastDayLabelX = d.x;
    return true;
  });

  // London (1,2,3) and NY AM (1,2,3) 90-minute cycle boundaries & labels on intraday timeframes
  const cycleMarkers: Array<{
    key: string;
    x: number;
    label: string;
    shortTag: string;
    color: string;
    low: number;
    lowIdx: number;
  }> = [];
  if (chart?.timeframe !== "1d" && cycles90m.length > 0) {
    const latestCycDate = cycles90m[cycles90m.length - 1]?.date;
    const targetCycles = cycles90m.filter(
      (cyc) =>
        cyc.date === latestCycDate &&
        (cyc.session === "london" || cyc.session === "ny_am"),
    );
    for (const cyc of targetCycles) {
      const startKey = cyc.start_ny.slice(0, 16);
      const endKey = cyc.end_ny.slice(0, 16);
      const inCycle = candles
        .map((c, idx) => ({ idx, ts: (c.timestamp || "").slice(0, 16), low: c.low }))
        .filter((b) => b.ts >= startKey && b.ts < endKey);
      if (inCycle.length === 0) continue;
      const startIdx = inCycle[0].idx;
      let lowIdx = inCycle[0].idx;
      let minLow = inCycle[0].low;
      for (const b of inCycle) {
        if (b.low < minLow) {
          minLow = b.low;
          lowIdx = b.idx;
        }
      }
      const num = cyc.session_cycle ?? ((cyc.cycle_index % 3) + 1);
      const isLondon = cyc.session === "london";
      cycleMarkers.push({
        key: `${cyc.session}-${num}-${startKey}`,
        x: xFor(startIdx),
        label: isLondon ? `LDN ${num}` : `AM ${num}`,
        shortTag: isLondon ? `L${num} L` : `AM${num} L`,
        color: isLondon ? "#fb923c" : "#2dd4bf",
        low: cyc.low,
        lowIdx,
      });
    }
  }

  const markerColor = (t: string) =>
    t === "smt" ? "#facc15" : t === "smr" ? "#38bdf8" : "#34d399";

  return (
    <div className="overflow-hidden rounded-xl border border-white/10 bg-black/70 p-2">
      <svg viewBox={`0 0 ${w} ${h}`} className="h-auto w-full">
        {dayBreaks.map(
          (d) =>
            d.drawLine && (
              <line
                key={`day-line-${d.index}`}
                x1={d.x}
                x2={d.x}
                y1={p.top}
                y2={p.top + plotH}
                stroke="rgba(255, 255, 255, 0.16)"
                strokeDasharray="3 3"
                strokeWidth={1}
              />
            ),
        )}
        {visibleDayLabels.map((d) => (
          <text
            key={`day-label-${d.index}`}
            x={d.x + 4}
            y={12}
            fill="rgba(228, 228, 231, 0.65)"
            fontSize="9"
            fontFamily="monospace"
          >
            {d.label}
          </text>
        ))}
        {cycleMarkers.map((cm) => (
          <g key={cm.key}>
            <line
              x1={cm.x}
              x2={cm.x}
              y1={p.top}
              y2={p.top + plotH}
              stroke={cm.color}
              strokeOpacity={0.25}
              strokeDasharray="2 4"
              strokeWidth={1}
            />
            <text
              x={cm.x + 3}
              y={25}
              fill={cm.color}
              fontSize="8.5"
              fontWeight="bold"
              fontFamily="monospace"
            >
              {cm.label}
            </text>
          </g>
        ))}
        {zones.map((z, i) => (
          <rect
            key={i}
            x={p.left}
            y={yFor(z.top)}
            width={plotW}
            height={Math.max(1, yFor(z.bottom) - yFor(z.top))}
            fill="rgba(250, 204, 21, 0.12)"
            stroke="rgba(250, 204, 21, 0.5)"
            strokeWidth={1}
          />
        ))}
        {(() => {
          const nextDayStr = (dateStr: string) => {
            const dt = new Date(`${dateStr}T12:00:00Z`);
            if (Number.isNaN(dt.getTime())) return dateStr;
            dt.setUTCDate(dt.getUTCDate() + 1);
            return dt.toISOString().slice(0, 10);
          };
          const parsedBars = candles.map((c, i) => {
            const ts = c.timestamp || "";
            const date = ts.slice(0, 10);
            const hour = Number(ts.slice(11, 13)) || 0;
            const minute = Number(ts.slice(14, 16)) || 0;
            const mins = hour * 60 + minute;
            const sessionDay = hour >= 18 ? nextDayStr(date) : date;
            return { i, c, date, hour, mins, sessionDay };
          });
          const latestSessionDay = parsedBars.reduce(
            (mx, b) => (b.sessionDay > mx ? b.sessionDay : mx),
            "",
          );
          const pickBestIdx = (
            indices: number[],
            target: number | null,
            field: "high" | "low",
          ) => {
            if (target == null || indices.length === 0) return 0;
            let best = indices[0];
            let bestDiff = Math.abs(candles[best][field] - target);
            for (const idx of indices) {
              const diff = Math.abs(candles[idx][field] - target);
              if (diff < bestDiff) {
                best = idx;
                bestDiff = diff;
              }
            }
            return best;
          };

          const prevDayIndices = chart?.previous_day
            ? parsedBars.filter((b) => b.date === chart.previous_day).map((b) => b.i)
            : [];
          const asiaIndices =
            chart?.timeframe === "1d"
              ? [Math.max(0, candles.length - 1)]
              : parsedBars
                  .filter(
                    (b) =>
                      b.sessionDay === latestSessionDay &&
                      (b.hour >= 18 || b.mins <= 149),
                  )
                  .map((b) => b.i);
          const londonIndices =
            chart?.timeframe === "1d"
              ? [Math.max(0, candles.length - 1)]
              : parsedBars
                  .filter(
                    (b) =>
                      b.sessionDay === latestSessionDay &&
                      b.mins >= 150 &&
                      b.mins <= 419,
                  )
                  .map((b) => b.i);
          const nyAmIndices =
            chart?.timeframe === "1d"
              ? [Math.max(0, candles.length - 1)]
              : parsedBars
                  .filter(
                    (b) =>
                      b.sessionDay === latestSessionDay &&
                      b.mins >= 420 &&
                      b.mins <= 689,
                  )
                  .map((b) => b.i);
          const nyPmIndices =
            chart?.timeframe === "1d"
              ? [Math.max(0, candles.length - 1)]
              : parsedBars
                  .filter(
                    (b) =>
                      b.sessionDay === latestSessionDay &&
                      b.mins >= 690 &&
                      b.mins <= 960,
                  )
                  .map((b) => b.i);

          const rawLevels = [
            {
              label: "PDH",
              value: pdh,
              color: "#facc15",
              dash: "5 4",
              startIdx: pickBestIdx(prevDayIndices, pdh, "high"),
            },
            {
              label: "PDL",
              value: pdl,
              color: "#38bdf8",
              dash: "5 4",
              startIdx: pickBestIdx(prevDayIndices, pdl, "low"),
            },
            {
              label: "ASIA H",
              value: asiaHigh,
              color: "#a78bfa",
              dash: "4 4",
              startIdx: pickBestIdx(asiaIndices, asiaHigh, "high"),
            },
            {
              label: "ASIA L",
              value: asiaLow,
              color: "#a78bfa",
              dash: "4 4",
              startIdx: pickBestIdx(asiaIndices, asiaLow, "low"),
            },
            {
              label: "LON 270m H",
              value: londonHigh,
              color: "#fb923c",
              dash: "4 4",
              startIdx: pickBestIdx(londonIndices, londonHigh, "high"),
            },
            {
              label: "LON 270m L",
              value: londonLow,
              color: "#fb923c",
              dash: "4 4",
              startIdx: pickBestIdx(londonIndices, londonLow, "low"),
            },
            {
              label: "NY AM H",
              value: nyAmHigh,
              color: "#2dd4bf",
              dash: "4 4",
              startIdx: pickBestIdx(nyAmIndices, nyAmHigh, "high"),
            },
            {
              label: "NY AM L",
              value: nyAmLow,
              color: "#2dd4bf",
              dash: "4 4",
              startIdx: pickBestIdx(nyAmIndices, nyAmLow, "low"),
            },
            {
              label: "NY PM H",
              value: nyPmHigh,
              color: "#fb7185",
              dash: "4 4",
              startIdx: pickBestIdx(nyPmIndices, nyPmHigh, "high"),
            },
            {
              label: "NY PM L",
              value: nyPmLow,
              color: "#fb7185",
              dash: "4 4",
              startIdx: pickBestIdx(nyPmIndices, nyPmLow, "low"),
            },
            ...cycleMarkers.map((cm) => ({
              label: cm.shortTag,
              value: cm.low,
              color: cm.color,
              dash: "2 3",
              startIdx: cm.lowIdx,
            })),
          ]
            .filter((lvl): lvl is typeof lvl & { value: number } => lvl.value != null)
            .sort((a, b) => yFor(a.value) - yFor(b.value));

          let prevLabelY = -Infinity;
          const levels = rawLevels.map((lvl) => {
            const lineY = yFor(lvl.value);
            const labelY = Math.min(
              p.top + plotH,
              Math.max(lineY + 3, prevLabelY + 10.5),
            );
            prevLabelY = labelY;
            return { ...lvl, lineY, labelY, x1: xFor(lvl.startIdx) };
          });

          return levels.map((lvl) => (
            <g key={lvl.label}>
              <line
                x1={lvl.x1}
                x2={p.left + plotW}
                y1={lvl.lineY}
                y2={lvl.lineY}
                stroke={lvl.color}
                strokeDasharray={lvl.dash}
                strokeWidth={1.3}
              />
              <circle cx={lvl.x1} cy={lvl.lineY} r={2.2} fill={lvl.color} />
              <text
                x={p.left + plotW + 6}
                y={lvl.labelY}
                fill={lvl.color}
                fontSize="9"
                fontFamily="monospace"
              >
                {lvl.label} {lvl.value.toFixed(1)}
              </text>
            </g>
          ));
        })()}
        {candles.map((c, i) => {
          const x = xFor(i);
          const up = c.close >= c.open;
          const color = up ? "#22c55e" : "#ef4444";
          const yO = yFor(c.open);
          const yC = yFor(c.close);
          return (
            <g key={i}>
              <line x1={x} x2={x} y1={yFor(c.high)} y2={yFor(c.low)} stroke={color} strokeWidth={1.2} />
              <rect
                x={x - cw / 2}
                y={Math.min(yO, yC)}
                width={cw}
                height={Math.max(1.2, Math.abs(yC - yO))}
                fill={color}
              />
            </g>
          );
        })}
        {markers.map((m, i) => {
          const idx =
            typeof m.index === "number" && m.index >= 0 && m.index < candles.length
              ? m.index
              : candles.length - 1;
          const price = typeof m.price === "number" ? m.price : candles[idx]?.close;
          if (price == null) return null;
          const cx = xFor(idx);
          const cy = yFor(price);
          const col = markerColor(m.type);
          const badgeY = Math.max(18, cy - 18 - (i % 2) * 16);
          const timeTag = m.time_ny ? ` · ${m.time_ny} NY` : "";
          const label = `✓ ${m.type.toUpperCase()} ${price.toFixed(1)}${timeTag}`;
          const boxW = Math.max(96, label.length * 6.2 + 12);
          const boxX = Math.max(p.left, Math.min(cx - boxW / 2, p.left + plotW - boxW));
          return (
            <g key={`${m.type}-${i}`}>
              <line x1={cx} x2={cx} y1={cy} y2={badgeY + 6} stroke={col} strokeWidth={1.2} strokeDasharray="2 2" />
              <circle cx={cx} cy={cy} r={4.5} fill={col} stroke="#090a0e" strokeWidth={1.5} />
              <rect
                x={boxX}
                y={badgeY - 11}
                width={boxW}
                height={16}
                rx={4}
                fill={col}
              />
              <text
                x={boxX + boxW / 2}
                y={badgeY}
                textAnchor="middle"
                fill="#090a0e"
                fontSize="9.5"
                fontWeight="bold"
                fontFamily="monospace"
              >
                {label}
              </text>
            </g>
          );
        })}
        {(() => {
          const tickCount = Math.min(6, candles.length);
          if (tickCount < 2) return null;
          const ticks: number[] = [];
          for (let t = 0; t < tickCount; t++) {
            ticks.push(Math.round((t * (candles.length - 1)) / (tickCount - 1)));
          }
          return ticks.map((idx) => {
            const ts = candles[idx]?.timestamp || "";
            const hm = ts.length >= 16 ? ts.slice(11, 16) : "";
            if (!hm) return null;
            return (
              <text
                key={`x-ny-${idx}`}
                x={xFor(idx)}
                y={p.top + plotH + 17}
                textAnchor="middle"
                fill="rgba(161, 161, 170, 0.75)"
                fontSize="9"
                fontFamily="monospace"
              >
                {hm} NY
              </text>
            );
          });
        })()}
      </svg>
    </div>
  );
}

function MiniAlertThumb({
  candles,
  levelPrice,
}: {
  candles?: Array<{ open: number; high: number; low: number; close: number }>;
  levelPrice?: number | null;
}) {
  const bars = candles && candles.length > 0 ? candles : [];
  if (bars.length === 0) {
    return (
      <div className="flex h-14 w-24 shrink-0 items-center justify-center rounded-lg border border-white/10 bg-[#0b0d12] text-[10px] text-zinc-600">
        —
      </div>
    );
  }
  let minP = Infinity;
  let maxP = -Infinity;
  for (const b of bars) {
    minP = Math.min(minP, b.low);
    maxP = Math.max(maxP, b.high);
  }
  if (levelPrice != null) {
    minP = Math.min(minP, levelPrice);
    maxP = Math.max(maxP, levelPrice);
  }
  const pad = (maxP - minP) * 0.1 || 1;
  minP -= pad;
  maxP += pad;

  const w = 96;
  const h = 56;
  const xFor = (i: number) => 4 + (i / Math.max(bars.length - 1, 1)) * (w - 8);
  const yFor = (p: number) => 4 + ((maxP - p) / (maxP - minP)) * (h - 8);

  return (
    <svg
      viewBox={`0 0 ${w} ${h}`}
      className="h-14 w-24 shrink-0 rounded-lg border border-white/10 bg-[#0b0d12]"
    >
      {levelPrice != null && (
        <line
          x1={4}
          x2={w - 4}
          y1={yFor(levelPrice)}
          y2={yFor(levelPrice)}
          stroke="#facc15"
          strokeDasharray="2 2"
          strokeWidth={1}
        />
      )}
      {bars.map((b, i) => {
        const x = xFor(i);
        const up = b.close >= b.open;
        const col = up ? "#22c55e" : "#ef4444";
        return (
          <g key={i}>
            <line x1={x} x2={x} y1={yFor(b.high)} y2={yFor(b.low)} stroke={col} strokeWidth={0.8} />
            <rect
              x={x - 1}
              y={Math.min(yFor(b.open), yFor(b.close))}
              width={2}
              height={Math.max(1, Math.abs(yFor(b.close) - yFor(b.open)))}
              fill={col}
            />
          </g>
        );
      })}
    </svg>
  );
}
