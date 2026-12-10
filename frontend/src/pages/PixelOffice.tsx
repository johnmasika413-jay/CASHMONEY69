import {
  useCallback,
  useEffect,
  useRef,
  useState,
  type CSSProperties,
  type FormEvent,
} from "react";
import { useTranslation } from "react-i18next";
import {
  api,
  type OfficeSnapshot,
  type MarketChartResponse,
  postAlertsTest,
} from "@/lib/api";
import { cn } from "@/lib/utils";

export function PixelOffice() {
  const { t } = useTranslation();
  const [snapshot, setSnapshot] = useState<OfficeSnapshot | null>(null);
  const [error, setError] = useState("");
  const [pending, setPending] = useState(false);
  const [agentId, setAgentId] = useState("");
  const [title, setTitle] = useState("");
  const [description, setDescription] = useState("");
  const [priority, setPriority] = useState("normal");
  const [results, setResults] = useState<Record<string, string>>({});
  const [selectedAgentId, setSelectedAgentId] = useState<string | null>(null);

  // Live execution log state.
  const [logs, setLogs] = useState<Array<{
    id: string;
    timestamp: string;
    agent_name: string;
    level: string;
    message: string;
  }>>([]);
  const [logFilter, setLogFilter] = useState<"all" | string>("all");
  const eventSourceRef = useRef<EventSource | null>(null);
  const logContainerRef = useRef<HTMLDivElement>(null);

  // Engine control state
  const [engineStatus, setEngineStatus] = useState<"idle" | "running" | "stopping">("idle");
  const [engineMode, setEngineMode] = useState<string | null>(null);
  const [replayRunning, setReplayRunning] = useState(false);
  const [liveRunning, setLiveRunning] = useState(false);

  // --- Market chart state ---
  const [chart, setChart] = useState<MarketChartResponse | null>(null);
  const [chartError, setChartError] = useState("");
  const [chartLoading, setChartLoading] = useState(false);
  const [symbol, setSymbol] = useState<"NQ=F" | "ES=F" | "YM=F">("NQ=F");
  const [timeframe, setTimeframe] = useState<"1d" | "1h" | "15m" | "1m">("15m");
  const [telegramTestStatus, setTelegramTestStatus] = useState<"idle" | "ok" | "error">("idle");
  const replayRunningRef = useRef(replayRunning);

  const fetchChart = useCallback(async () => {
    setChartLoading(true);
    setChartError("");
    try {
      const value = await api.getMarketChart({ symbol, timeframe });
      setChart(value);
      setChartError("");
    } catch (err) {
      const message = err instanceof Error ? err.message : String(err);
      setChartError(message);
      setChart(null);
    } finally {
      setChartLoading(false);
    }
  }, [symbol, timeframe]);

  useEffect(() => {
    void fetchChart();
  }, [fetchChart]);

  // Auto-refresh: refetch when Test Replay completes, and poll while Live is active.
  useEffect(() => {
    const wasReplaying = replayRunningRef.current;
    replayRunningRef.current = replayRunning;
    if (wasReplaying && !replayRunning) {
      void fetchChart();
    }
  }, [replayRunning, fetchChart]);

  useEffect(() => {
    if (!liveRunning) return;
    const timer = setInterval(() => {
      void fetchChart();
    }, 30_000);
    return () => clearInterval(timer);
  }, [liveRunning, fetchChart]);

  const refresh = useCallback(async () => {
    setPending(true);
    try {
      const value = await api.getPixelOffice();
      setSnapshot(value);
      setAgentId((current) => current || value.agents[0]?.id || "");
      setError("");
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setPending(false);
    }
  }, []);
  useEffect(() => {
    void refresh();
  }, [refresh]);

  // --- SSE live log stream ---
  useEffect(() => {
    const agentParam =
      logFilter === "all" ? "" : `?agent=${encodeURIComponent(logFilter)}`;
    const es = new EventSource(
      `/api/pixel-office/logs/stream${agentParam}`,
    );
    eventSourceRef.current = es;

    es.onmessage = (event) => {
      try {
        const entry = JSON.parse(event.data) as {
          id: string;
          timestamp: string;
          agent_name: string;
          level: string;
          message: string;
        };
        setLogs((prev) => {
          const next = [entry, ...prev].slice(0, 200);
          return next;
        });
      } catch {
        // ignore malformed events
      }
    };

    es.onerror = () => {
      es.close();
    };

    return () => {
      es.close();
      eventSourceRef.current = null;
    };
  }, [logFilter]);

  // Auto-scroll the log container to the bottom when new logs arrive.
  useEffect(() => {
    if (logContainerRef.current) {
      logContainerRef.current.scrollTop = logContainerRef.current.scrollHeight;
    }
  }, [logs]);

  async function mutate(
    action: "create" | "assign" | "complete" | "rank",
    arguments_: Record<string, unknown>,
  ) {
    setPending(true);
    try {
      setSnapshot(await api.updatePixelOffice(action, arguments_));
      setError("");
      return true;
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
      return false;
    } finally {
      setPending(false);
    }
  }
  async function create(event: FormEvent) {
    event.preventDefault();
    if (
      await mutate("create", {
        task_id: crypto.randomUUID(),
        title,
        description,
        priority,
        assigned_to: agentId || null,
      })
    ) {
      setTitle("");
      setDescription("");
    }
  }

  async function engineControl(action: "start" | "stop" | "replay") {
    setPending(true);
    if (action === "replay") setReplayRunning(true);
    if (action === "start") setLiveRunning(true);
    try {
      const res = await fetch(`/api/pixel-office/engine/${action}`, {
        method: "POST",
      });
      if (!res.ok) {
        const body = await res.json().catch(() => ({}));
        throw new Error((body as { error?: string; message?: string }).error
          || (body as { error?: string; message?: string }).message
          || `engine ${action} failed (HTTP ${res.status})`);
      }
      const data = await res.json();
      if (action === "start") {
        setEngineStatus("running");
        setEngineMode(data.mode);
      } else if (action === "stop") {
        setEngineStatus("idle");
        setEngineMode(null);
        setLiveRunning(false);
      } else if (action === "replay") {
        setEngineStatus("idle");
        setEngineMode(null);
        setReplayRunning(false);
      }
      setError("");
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
      if (action === "replay") setReplayRunning(false);
      if (action === "start") setLiveRunning(false);
    } finally {
      setPending(false);
    }
  }

  const input =
    "mt-1 w-full rounded-md border border-border bg-background px-3 py-2 text-sm";
  const agents = snapshot?.agents ?? [];
  const selectedAgent = agents.find((a) => a.id === selectedAgentId);
  const selectedAgentTasks = selectedAgent?.tasks ?? [];

  // Filter logs for display.
  const displayLogs =
    logFilter === "all"
      ? logs
      : logs.filter((l) => l.agent_name === logFilter);

  return (
    <main className="h-full overflow-y-auto bg-background px-4 py-5 sm:px-6">
      <div className="mx-auto max-w-7xl space-y-5">
        <header className="flex items-start justify-between gap-4">
          <div>
            <h1 className="text-2xl font-semibold">{t("pixelOffice.title")}</h1>
            <p className="mt-2 max-w-3xl text-sm text-muted-foreground">
              {t("pixelOffice.description")}
            </p>
          </div>
          <button
            type="button"
            disabled={pending}
            onClick={() => void refresh()}
            className="rounded-md border px-3 py-2 text-sm disabled:opacity-50"
          >
            {t("pixelOffice.refresh")}
          </button>
          {engineStatus === "idle" && (
            <>
              <button
                type="button"
                disabled={pending || liveRunning}
                onClick={() => void engineControl("start")}
                className="rounded-md border px-3 py-2 text-sm disabled:opacity-50 bg-blue-50 text-blue-700 hover:bg-blue-100"
              >
                {liveRunning ? "Starting…" : "Start Live"}
              </button>
              <button
                type="button"
                disabled={pending || replayRunning}
                onClick={() => void engineControl("replay")}
                className="rounded-md border px-3 py-2 text-sm disabled:opacity-50 bg-purple-50 text-purple-700 hover:bg-purple-100"
              >
                {replayRunning ? (
                  <>
                    <span className="mr-2 inline-block animate-spin block w-4 h-4 border-2 border-current rounded-full border-purple-700" />
                    Replaying…
                  </>
                ) : (
                  "Test Replay"
                )}
              </button>
            </>
          )}
          {engineStatus === "running" && (
            <button
              type="button"
              disabled={pending}
              onClick={() => void engineControl("stop")}
              className="rounded-md border px-3 py-2 text-sm disabled:opacity-50 bg-red-50 text-red-700 hover:bg-red-100"
            >
              Stop
            </button>
          )}
          {engineMode && (
            <span className="ml-2 px-2 py-0.5 rounded text-xs bg-border/50 text-muted-foreground">
              {engineMode}
            </span>
          )}
        </header>
        {error && (
          <p role="alert" className="rounded-lg border border-destructive/30 p-3 text-sm text-destructive">
            {error}
          </p>
        )}
        {!snapshot && (
          <p role="status">
            {t(pending ? "pixelOffice.loading" : "pixelOffice.unavailable")}
          </p>
        )}
        {snapshot && (
          <>
            <section
              className="pixel-office-floor rounded-xl border border-border p-4 sm:p-6"
              aria-label={t("pixelOffice.floor")}
            >
              <h2 className="mb-4 font-semibold">{t("pixelOffice.floor")}</h2>
              <div className="grid gap-4 md:grid-cols-3">
                {agents.map((agent) => (
                  <button
                    type="button"
                    key={agent.id}
                    onClick={() => {
                      setAgentId(agent.id);
                      setSelectedAgentId(agent.id);
                      setLogFilter(agent.name);
                    }}
                    className={cn(
                      "pixel-desk rounded-lg border p-4 text-start overflow-hidden",
                      agentId === agent.id
                        ? "border-primary ring-2 ring-primary/20"
                        : "border-border/70",
                    )}
                  >
                    <div className="flex items-start gap-3">
                      <div
                        className="pixel-character shrink-0"
                        style={{ "--pixel-color": agent.color } as CSSProperties}
                        aria-hidden="true"
                      >
                        <div className="pixel-character__shadow" />
                        <div className="pixel-character__body">
                          <span className="pixel-character__head" />
                          <span className="pixel-character__torso" />
                          <span className="pixel-character__arm pixel-character__arm--left" />
                          <span className="pixel-character__arm pixel-character__arm--right" />
                          <span className="pixel-character__leg pixel-character__leg--left" />
                          <span className="pixel-character__leg pixel-character__leg--right" />
                        </div>
                      </div>
                      <div className="flex-1 min-w-0">
                        <div className="flex items-center gap-2">
                          <span className="font-semibold truncate">{agent.name}</span>
                          <span className="px-2 py-0.5 rounded text-xs bg-border/50 text-muted-foreground shrink-0">
                            {agent.rank}
                          </span>
                        </div>
                        <p className="mt-1 text-xs text-muted-foreground line-clamp-2">
                          {agent.role_description || agent.role}
                        </p>
                        <div className="mt-2 flex flex-wrap gap-1 text-xs">
                          <span className="px-1.5 py-0.5 rounded bg-blue/10 text-blue-700 shrink-0">
                            {agent.task_status.assigned} Assigned
                          </span>
                          <span className="px-1.5 py-0.5 rounded bg-amber/10 text-amber-700 shrink-0">
                            {agent.task_status.open} Open
                          </span>
                          <span className="px-1.5 py-0.5 rounded bg-green/10 text-green-700 shrink-0">
                            {agent.task_status.completed} Done
                          </span>
                        </div>
                        {agent.latest_log && (
                          <div className="mt-2">
                            <div className="flex items-center gap-1 text-[10px]">
                              <span
                                className={cn(
                                  "px-1.5 py-0.5 rounded shrink-0",
                                  agent.latest_log.level === "ERROR"
                                    ? "bg-red/10 text-red-700"
                                    : agent.latest_log.level === "WARN"
                                    ? "bg-amber/10 text-amber-700"
                                    : agent.latest_log.level === "SIGNAL"
                                    ? "bg-purple/10 text-purple-700"
                                    : "bg-blue/10 text-blue-700",
                                )}
                              >
                                {agent.latest_log.level}
                              </span>
                              <span className="text-muted-foreground truncate">
                                {agent.latest_log.message}
                              </span>
                            </div>
                            <p className="text-[10px] text-muted-foreground truncate">
                              {agent.latest_log.timestamp}
                            </p>
                          </div>
                        )}
                        {agent.id === "alerts_agent" && (
                          <div className="mt-3">
                            <button
                              type="button"
                              onClick={async () => {
                                setTelegramTestStatus("idle");
                                try {
                                  await postAlertsTest();
                                  setTelegramTestStatus("ok");
                                } catch {
                                  setTelegramTestStatus("error");
                                }
                              }}
                              className="w-full text-[10px] px-2 py-1 rounded border transition"
                            >
                              {telegramTestStatus === "idle"
                                ? "Test Telegram"
                                : telegramTestStatus === "ok"
                                ? "Telegram OK ✓"
                                : "Telegram failed ✕"}
                            </button>
                          </div>
                        )}
                      </div>
                    </div>
                  </button>
                ))}
              </div>
            </section>

            {/* NQ & ES Market Structure Chart */}
            <MarketChart
              chart={chart}
              chartError={chartError}
              chartLoading={chartLoading}
              symbol={symbol}
              timeframe={timeframe}
              onSetSymbol={setSymbol}
              onSetTimeframe={setTimeframe}
            />

            {/* Selected agent tasks under the floor */}
            {selectedAgent && (
              <section className="h-fit rounded-xl border border-border bg-card p-4">
                <h2 className="mb-3 font-semibold flex items-center gap-2">
                  <span>{selectedAgent.name}</span>
                  <span className="text-xs font-normal text-muted-foreground">
                    — Tasks
                  </span>
                </h2>
                {selectedAgentTasks.length === 0 ? (
                  <p className="text-sm text-muted-foreground">No tasks assigned.</p>
                ) : (
                  <div className="space-y-3">
                    {selectedAgentTasks.map((task) => (
                      <article key={task.id} className="border-b pb-2 last:border-b-0">
                        <div className="flex justify-between items-start gap-2">
                          <p className="text-sm font-medium">{task.title}</p>
                          <span
                            className={cn(
                              "px-2 py-0.5 rounded text-xs font-medium",
                              task.status === "completed"
                                ? "bg-green/10 text-green-700"
                                : task.status === "assigned"
                                ? "bg-blue/10 text-blue-700"
                                : "bg-amber/10 text-amber-700",
                            )}
                          >
                            {task.status}
                          </span>
                        </div>
                        {task.description && (
                          <p className="mt-1 text-xs text-muted-foreground whitespace-pre-wrap break-words">
                            {task.description}
                          </p>
                        )}
                        {task.status === "completed" ? (
                          <p className="mt-2 whitespace-pre-wrap break-words text-sm">
                            {task.result}
                          </p>
                        ) : (
                          <fieldset
                            disabled={pending}
                            className="mt-3 space-y-2 disabled:opacity-50"
                          >
                            <label className="block text-xs">
                              {t("pixelOffice.assignee")}
                              <select
                                className={input}
                                value={task.assigned_to ?? ""}
                                onChange={(event) =>
                                  void mutate("assign", {
                                    task_id: task.id,
                                    agent_id: event.target.value,
                                  })
                                }
                              >
                                <option value="" disabled>
                                  {t("pixelOffice.unassigned")}
                                </option>
                                {agents.map(
                                  (agent) => (
                                    <option
                                      value={agent.id}
                                      key={agent.id}
                                    >
                                      {agent.name}
                                    </option>
                                  ),
                                )}
                              </select>
                            </label>
                            <form
                              onSubmit={(event) => {
                                event.preventDefault();
                                void mutate("complete", {
                                  task_id: task.id,
                                  result:
                                    results[task.id] ?? "",
                                });
                              }}
                            >
                              <label className="block text-xs">
                                {t("pixelOffice.result")}
                                <textarea
                                  className={input}
                                  rows={2}
                                  required
                                  maxLength={2000}
                                  value={results[task.id] ?? ""}
                                  onChange={(event) =>
                                    setResults((current) => ({
                                      ...current,
                                      [task.id]: event.target.value,
                                    }))
                                  }
                                />
                              </label>
                              <button
                                type="submit"
                                disabled={!results[task.id]?.trim()}
                                className="mt-2 rounded-md border px-3 py-1.5 text-xs disabled:opacity-50"
                              >
                                {t("pixelOffice.complete")}
                              </button>
                            </form>
                          </fieldset>
                        )}
                      </article>
                    ))}
                  </div>
                )}
              </section>
            )}

            <section className="h-fit rounded-xl border border-border bg-card p-4">
              <h2 className="mb-4 font-semibold">{t("pixelOffice.create")}</h2>
              <form onSubmit={(event) => void create(event)}>
                <fieldset disabled={pending} className="space-y-3 disabled:opacity-50">
                  <label className="block text-xs">
                    {t("pixelOffice.assignee")}
                    <select
                      className={input}
                      value={agentId}
                      onChange={(event) => setAgentId(event.target.value)}
                    >
                      <option value="">{t("pixelOffice.unassigned")}</option>
                      {agents.map((agent) => (
                        <option key={agent.id} value={agent.id}>
                          {agent.name}
                        </option>
                      ))}
                    </select>
                  </label>
                  <label className="block text-xs">
                    {t("pixelOffice.taskTitle")}
                    <input
                      className={input}
                      required
                      maxLength={200}
                      value={title}
                      onChange={(event) => setTitle(event.target.value)}
                    />
                  </label>
                  <label className="block text-xs">
                    {t("pixelOffice.instructions")}
                    <textarea
                      className={input}
                      rows={3}
                      maxLength={2000}
                      value={description}
                      onChange={(event) => setDescription(event.target.value)}
                    />
                  </label>
                  <label className="block text-xs">
                    {t("pixelOffice.priority")}
                    <select
                      className={input}
                      value={priority}
                      onChange={(event) =>
                        setPriority(event.target.value)
                      }
                    >
                      {(["low", "normal", "high"] as const).map((value) => (
                        <option key={value} value={value}>
                          {t(`pixelOffice.priorities.${value}`)}
                        </option>
                      ))}
                    </select>
                  </label>
                  <button
                    type="submit"
                    disabled={!title.trim()}
                    className="w-full rounded-md bg-primary px-3 py-2 text-sm text-primary-foreground disabled:opacity-50"
                  >
                    {t("pixelOffice.create")}
                  </button>
                </fieldset>
              </form>
            </section>

            {/* Agent Instructions & Tasks Panel */}
            {selectedAgent && (
              <section className="h-fit rounded-xl border border-border bg-card p-4">
                <h2 className="mb-3 font-semibold flex items-center gap-2">
                  <span>{selectedAgent.name}</span>
                  <span className="text-xs font-normal text-muted-foreground">
                    — Agent Instructions & Tasks
                  </span>
                </h2>

                <div className="mb-4">
                  <h3 className="mb-2 text-sm font-semibold">
                    Coded Role / Instructions
                  </h3>
                  <div className="rounded bg-muted p-3 text-xs font-mono text-muted-foreground whitespace-pre-wrap break-words max-h-96 overflow-y-auto border border-border/30">
                    {selectedAgent.instructions || "No instructions available."}
                  </div>
                </div>

                <div className="mb-4">
                  <h3 className="mb-2 text-sm font-semibold">
                    Agent Output Contract
                  </h3>
                  <p className="text-xs text-muted-foreground whitespace-pre-wrap break-words">
                    {selectedAgent.agent_output || "—"}
                  </p>
                </div>

                {/* Live Execution Logs section */}
                <div className="mb-4">
                  <div className="flex items-center gap-2 mb-2">
                    <h3 className="mb-0 text-sm font-semibold">
                      Live Execution Logs
                    </h3>
                    <select
                      className="text-xs border border-border rounded px-2 py-1 bg-background"
                      value={logFilter}
                      onChange={(event) =>
                        setLogFilter(
                          (event.target.value === "all"
                            ? "all"
                            : event.target.value) as "all" | string,
                        )
                      }
                    >
                      <option value="all">All 6 Agents</option>
                      {agents.map((agent) => (
                        <option key={agent.id} value={agent.name}>
                          {agent.name}
                        </option>
                      ))}
                    </select>
                  </div>
                  <div
                    ref={logContainerRef}
                    className="rounded bg-[#0a0a0a] p-3 text-xs font-mono text-green-700 max-h-96 overflow-y-auto border border-border/30 relative"
                  >
                    {displayLogs.length === 0 ? (
                      <p className="text-muted-foreground/60 italic">
                        No log entries yet. Connecting to live stream…
                      </p>
                    ) : (
                      <div className="space-y-1">
                        {displayLogs.map((entry) => (
                          <div
                            key={entry.id}
                            className="flex gap-2 whitespace-pre-wrap break-words"
                          >
                            <span className="text-muted-foreground/50 w-24">
                              {entry.timestamp.slice(11, 19)}
                            </span>
                            <span
                              className={cn(
                                "w-16",
                                entry.level === "ERROR"
                                  ? "text-red-500"
                                  : entry.level === "WARN"
                                  ? "text-amber-500"
                                  : entry.level === "SIGNAL"
                                  ? "text-purple-500"
                                  : "text-blue-500",
                              )}
                            >
                              [{entry.level}]
                            </span>
                            <span className="text-green-700/90">
                              {entry.agent_name}: {entry.message}
                            </span>
                          </div>
                        ))}
                      </div>
                    )}
                  </div>
                </div>

                <h3 className="mb-2 text-sm font-semibold">
                  All Assigned Tasks
                </h3>
                {selectedAgentTasks.length === 0 ? (
                  <p className="text-xs text-muted-foreground">No tasks assigned.</p>
                ) : (
                  <div className="space-y-2">
                    {selectedAgentTasks.map((task) => (
                      <div key={task.id} className="flex justify-between items-start gap-2">
                        <div>
                          <p className="text-xs font-medium">{task.title}</p>
                          <p className="text-[10px] text-muted-foreground truncate max-w-[400px]">
                            {task.description}
                          </p>
                        </div>
                        <span
                          className={cn(
                            "px-2 py-0.5 rounded text-[10px] font-medium",
                            task.status === "completed"
                              ? "bg-green/10 text-green-700"
                              : task.status === "assigned"
                              ? "bg-blue/10 text-blue-700"
                              : "bg-amber/10 text-amber-700",
                          )}
                        >
                          {task.status}
                        </span>
                      </div>
                    ))}
                  </div>
                )}
              </section>
            )}
          </>
        )}
      </div>
    </main>
  );
}

// ---------------------------------------------------------------------------
// NQ & ES Market Structure Chart (zero-dependency SVG candlestick chart)
// ---------------------------------------------------------------------------

type MarketChartProps = {
  chart: MarketChartResponse | null;
  chartError: string;
  chartLoading: boolean;
  symbol: "NQ=F" | "ES=F" | "YM=F";
  timeframe: "1d" | "1h" | "15m" | "1m";
  onSetSymbol: (symbol: "NQ=F" | "ES=F" | "YM=F") => void;
  onSetTimeframe: (timeframe: "1d" | "1h" | "15m" | "1m") => void;
};

const TIMEFRAME_LABELS: Record<string, string> = {
  "1d": "1D",
  "1h": "1H",
  "15m": "15M",
  "1m": "1M",
};

const CANDLE_UP = "#22c55e";
const CANDLE_DOWN = "#ef4444";
const LINE_PDH = "#f59e0b";
const LINE_PDL = "#3b82f6";
const ZONE_FVG = "rgba(16, 185, 129, 0.15)";
const ZONE_IFVG = "rgba(59, 130, 246, 0.15)";

function isNySessionOpen() {
  const now = new Date();
  const ny = new Date(
    now.toLocaleString("en-US", { timeZone: "America/New_York" }),
  );
  const day = ny.getDay();
  if (day === 0 || day === 6) return false;
  const hh = ny.getHours();
  const mm = ny.getMinutes();
  const minutes = hh * 60 + mm;
  return minutes >= 9 * 60 + 30 && minutes < 16 * 60;
}

function formatNyTime(iso: string) {
  const d = new Date(iso);
  return d.toLocaleString("en-US", {
    timeZone: "America/New_York",
    month: "short",
    day: "numeric",
    hour: "numeric",
    minute: "2-digit",
  });
}
function MarketChart({
  chart,
  chartError,
  chartLoading,
  symbol,
  timeframe,
  onSetSymbol,
  onSetTimeframe,
}: MarketChartProps) {
  const candles = chart?.candles ?? [];
  const pdh = chart?.pdh ?? null;
  const pdl = chart?.pdl ?? null;
  const zones = chart?.zones ?? [];
  const bias = chart?.htf_bias ?? "neutral";
  const currentPrice = chart?.current_price ?? null;

  let priceMin = Infinity;
  let priceMax = -Infinity;
  for (const c of candles) {
    priceMin = Math.min(priceMin, c.low);
    priceMax = Math.max(priceMax, c.high);
  }
  if (pdh != null) {
    priceMin = Math.min(priceMin, pdh);
    priceMax = Math.max(priceMax, pdh);
  }
  if (pdl != null) {
    priceMin = Math.min(priceMin, pdl);
    priceMax = Math.max(priceMax, pdl);
  }
  for (const z of zones) {
    priceMin = Math.min(priceMin, z.bottom);
    priceMax = Math.max(priceMax, z.top);
  }
  if (!isFinite(priceMin) || !isFinite(priceMax)) {
    priceMin = 0;
    priceMax = 1;
  }
  const pad = (priceMax - priceMin) * 0.06 || 1;
  priceMin -= pad;
  priceMax += pad;

  const width = 700;
  const height = 320;
  const padding = { top: 30, right: 90, bottom: 40, left: 55 };
  const plotW = width - padding.left - padding.right;
  const plotH = height - padding.top - padding.bottom;

  const xFor = (i: number) =>
    padding.left + (i / Math.max(candles.length - 1, 1)) * plotW;
  const yFor = (price: number) =>
    padding.top + ((priceMax - price) / (priceMax - priceMin)) * plotH;

  const xTickCount = Math.min(6, candles.length);
  const xTicks =
    candles.length === 0
      ? []
      : Array.from({ length: xTickCount }, (_, i) => {
          const idx = Math.floor(((candles.length - 1) * i) / (xTickCount - 1 || 1));
          return { x: xFor(idx), label: formatNyTime(candles[idx].timestamp) };
        });

  const yTickCount = 6;
  const yTicks = Array.from({ length: yTickCount }, (_, i) => {
    const price = priceMin + ((priceMax - priceMin) * i) / (yTickCount - 1);
    return { y: yFor(price), label: price.toFixed(2) };
  });

  const candleWidth = Math.max(4, Math.min(14, (plotW / Math.max(candles.length, 1)) * 0.7));

  return (
    <section className="h-fit rounded-xl border border-border bg-card p-4">
      <div className="mb-3 flex flex-col sm:flex-row sm:items-center justify-between gap-3">
        <div className="flex items-center gap-2">
          <h2 className="font-semibold">NQ & ES Market Structure Chart</h2>
          <span className="px-2 py-0.5 rounded bg-muted text-[10px] font-mono text-muted-foreground">
            {symbol}
          </span>
        </div>
        <div className="flex items-center gap-2">
          <label className="text-xs text-muted-foreground flex items-center gap-1.5">
            Timeframe
            <select
              value={timeframe}
              onChange={(e) =>
                onSetTimeframe(e.target.value as "1d" | "1h" | "15m" | "1m")
              }
              className="rounded border bg-background px-1.5 py-0.5 text-[10px] outline-none"
            >
              {Object.entries(TIMEFRAME_LABELS).map(([key, label]) => (
                <option key={key} value={key}>
                  {label}
                </option>
              ))}
            </select>
          </label>
          <div className="flex items-center gap-1 border border-border rounded px-0.5 bg-background">
            <button
              type="button"
              onClick={() => onSetSymbol("NQ=F")}
              aria-pressed={symbol === "NQ=F"}
              className={`px-2.5 py-0.5 text-[10px] font-semibold outline-none transition rounded ${
                symbol === "NQ=F"
                  ? "bg-primary text-primary-foreground shadow-sm"
                  : "text-muted-foreground hover:bg-muted/50"
              }`}
            >
              NQ=F
            </button>
            <button
              type="button"
              onClick={() => onSetSymbol("ES=F")}
              aria-pressed={symbol === "ES=F"}
              className={`px-2.5 py-0.5 text-[10px] font-semibold outline-none transition rounded ${
                symbol === "ES=F"
                  ? "bg-primary text-primary-foreground shadow-sm"
                  : "text-muted-foreground hover:bg-muted/50"
              }`}
            >
              ES=F
            </button>
            <button
              type="button"
              onClick={() => onSetSymbol("YM=F")}
              aria-pressed={symbol === "YM=F"}
              className={`px-2.5 py-0.5 text-[10px] font-semibold outline-none transition rounded ${
                symbol === "YM=F"
                  ? "bg-primary text-primary-foreground shadow-sm"
                  : "text-muted-foreground hover:bg-muted/50"
              }`}
            >
              YM=F
            </button>
          </div>
        </div>
      </div>


      <div className="relative w-full" style={{ minHeight: height + "px" }}>
        {candles.length === 0 && !chartLoading && (
          <div className="absolute inset-0 flex flex-col items-center justify-center bg-card/80">
            <span className="text-xs text-muted-foreground">
              No candle data available for this timeframe
            </span>
          </div>
        )}
        {chartLoading && candles.length === 0 && (
          <div className="absolute inset-0 flex items-center justify-center bg-card/80">
            <span className="text-xs text-muted-foreground">Loading market data…</span>
          </div>
        )}
        <svg
          width="100%"
          height={height}
          viewBox={`0 0 ${width} ${height}`}
          className="w-full h-auto max-h-[320px] drop-shadow"
        >
          {zones.map((z, i) => (
            <rect
              key={`zone-${i}`}
              x={padding.left}
              y={yFor(z.top)}
              width={plotW}
              height={Math.max(1, yFor(z.bottom) - yFor(z.top))}
              fill={z.type.toLowerCase().includes("ifvg") ? ZONE_IFVG : ZONE_FVG}
              stroke={z.type.toLowerCase().includes("ifvg") ? "#3b82f6" : "#10b981"}
              strokeWidth={1}
              opacity={0.6}
            />
          ))}
          {pdl != null && (
            <g>
              <line
                x1={padding.left}
                x2={padding.left + plotW}
                y1={yFor(pdl)}
                y2={yFor(pdl)}
                stroke={LINE_PDL}
                strokeWidth={2}
                strokeDasharray="6 4"
              />
              <text
                x={padding.left + plotW + 6}
                y={yFor(pdl) + 4}
                fill={LINE_PDL}
                fontSize="10"
                fontFamily="monospace"
              >
                PDL {pdl.toFixed(2)}
              </text>
            </g>
          )}
          {pdh != null && (
            <g>
              <line
                x1={padding.left}
                x2={padding.left + plotW}
                y1={yFor(pdh)}
                y2={yFor(pdh)}
                stroke={LINE_PDH}
                strokeWidth={2}
                strokeDasharray="6 4"
              />
              <text
                x={padding.left + plotW + 6}
                y={yFor(pdh) + 4}
                fill={LINE_PDH}
                fontSize="10"
                fontFamily="monospace"
              >
                PDH {pdh.toFixed(2)}
              </text>
            </g>
          )}
          {candles.map((c, i) => {
            const x = xFor(i);
            const yTop = yFor(c.high);
            const yBottom = yFor(c.low);
            const yOpen = yFor(c.open);
            const yClose = yFor(c.close);
            const isUp = c.close >= c.open;
            const bodyTop = Math.min(yOpen, yClose);
            const bodyHeight = Math.max(1, Math.abs(yClose - yOpen));
            return (
              <g key={`candle-${i}`}>
                <line
                  x1={x}
                  x2={x}
                  y1={yTop}
                  y2={yBottom}
                  stroke={isUp ? CANDLE_UP : CANDLE_DOWN}
                  strokeWidth={1.2}
                />
                <rect
                  x={x - candleWidth / 2}
                  y={bodyTop}
                  width={candleWidth}
                  height={bodyHeight}
                  fill={isUp ? CANDLE_UP : CANDLE_DOWN}
                  opacity={isUp ? 0.9 : 0.95}
                />
              </g>
            );
          })}
          {yTicks.map((t) => (
            <text
              key={`yt-${t.label}`}
              x={padding.left - 8}
              y={t.y + 4}
              fill="#94a3b8"
              fontSize="10"
              textAnchor="end"
              fontFamily="monospace"
            >
              {t.label}
            </text>
          ))}
          {xTicks.map((t) => (
            <text
              key={`xt-${t.label}`}
              x={t.x}
              y={height - 8}
              fill="#94a3b8"
              fontSize="10"
              textAnchor="middle"
              fontFamily="monospace"
            >
              {t.label}
            </text>
          ))}
        </svg>
      </div>

      <div className="mt-3 flex flex-wrap items-center justify-between gap-2 rounded bg-[#0a0a0a] px-3 py-2 text-xs border border-border/30">
        <div className="flex items-center gap-3">
          <span className="font-semibold">HTF Bias</span>
          <span
            className={`px-1.5 py-0.5 rounded font-mono ${
              bias === "bullish"
                ? "bg-green/20 text-green-400"
                : bias === "bearish"
                ? "bg-red/20 text-red-400"
                : "bg-gray/20 text-gray-400"
            }`}
          >
            {bias}
          </span>
          <span className="w-px bg-border/30" />
          <span className="font-mono">
            {currentPrice != null ? currentPrice.toFixed(2) : "—"}
          </span>
          <span className="w-px bg-border/30" />
          <span className="font-mono">
            {isNySessionOpen() ? "NY Session: Open" : "NY Session: Closed"}
          </span>
        </div>
        <div className="flex items-center gap-2">
          {chart?.previous_day && (
            <span className="text-muted-foreground">
              Prev day: {chart.previous_day}
            </span>
          )}
          {zones.length > 0 && (
            <span className="text-xs font-mono text-purple-300">
              {zones.length} FVG zone(s)
            </span>
          )}
        </div>
      </div>

      {chartError && (
        <div className="mt-2 rounded bg-red/10 p-2 text-xs text-red-400 border border-red/20">
          {chartError}
        </div>
      )}
    </section>
  );
}
