"use client";

import { useEffect, useMemo, useState, type ReactNode } from "react";
import {
  Area,
  AreaChart,
  CartesianGrid,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from "recharts";
import PerformanceView from "./PerformanceView";

const API = process.env.NEXT_PUBLIC_API_BASE || "http://127.0.0.1:8010";

type ProfileId = "bias_cross";

type Dashboard = {
  banner: {
    title: string;
    timeframe: string;
    rankingLimit: number;
    rankingHoldLimit?: number;
    listMode?: "ranking" | "universe";
    leverage: string;
    ledgerInitial: string;
    waveGapPct: string;
    tradingEnvLabel: string;
    wsConnected: boolean;
    lastScanAt: string | null;
    executionPhase: string;
    startedAt: string | null;
    strategyReady?: boolean;
    lastError?: string | null;
    stopLossPct?: string;
    avgDrawdownPct?: string;
    trailPct?: string;
    trailEnabled?: boolean;
    trailMinLevels?: number;
    profileLabel?: string;
    marginMode?: string;
  };
  config: {
    confirmed: Record<string, string | number>;
    hypothesis: Record<string, string | number | boolean>;
  };
  ledger: Record<string, string | number | boolean | null> | null;
  ranking: Array<{
    rank: number;
    instId: string;
    change24h: string;
    last: string;
    quoteVolumeEst: string;
    selectedAt: string;
    selected?: boolean;
    hasPosition: boolean;
    currentLevel: number;
    status: string;
    liquidated?: boolean;
    biasPct?: string;
    sma?: string;
    signal?: string;
    signalReason?: string;
  }>;
  control: { stopNewEntries: boolean; pauseAll: boolean; flattening?: boolean };
  profiles?: Array<{
    id: string;
    label: string;
    title: string;
    subtitle: string;
    currentEquity: string;
    pnlAmount: string;
    pnlPct: string;
    openPositions: number;
    winRate?: string | null;
    winCount?: number;
    closedCount?: number;
  }>;
};

type Cycle = {
  id: string;
  shortId: string;
  instId: string;
  status: string;
  direction?: string;
  entryRank: number | null;
  anchorPrice: string;
  averagePrice: string | null;
  lastPrice?: string | null;
  unrealizedPnl?: string | null;
  takeProfitPrice: string | null;
  stopLossPrice?: string | null;
  liqPrice?: string | null;
  trailArmed?: boolean;
  trailHigh?: string | null;
  trailStopPrice?: string | null;
  currentLevel: number;
  positionContracts: string;
  margin?: string | null;
  notional?: string | null;
  realizedPnl: string;
  totalFee: string;
  startedAt: string;
  closedAt?: string | null;
  closeReason: string | null;
  signalKind?: string | null;
  signalReason?: string | null;
  maxLevels?: number;
  levels?: Array<{ level: number; targetPrice: string; status: string }>;
};

type Fill = {
  fillId: string;
  time: string;
  instId: string;
  side: string;
  price: string;
  size: string;
  fee: string;
  clientOrderId?: string;
};

function num(value: unknown): number {
  const n = Number(value);
  return Number.isFinite(n) ? n : 0;
}

function fmt(value: unknown, digits = 2): string {
  const n = Number(value);
  if (!Number.isFinite(n)) return "--";
  return n.toLocaleString("en-US", {
    minimumFractionDigits: digits,
    maximumFractionDigits: digits,
  });
}

function fmtMoney(value: unknown): string {
  const n = Number(value);
  if (!Number.isFinite(n)) return "--";
  const sign = n > 0 ? "+" : "";
  return `${sign}${fmt(n)} U`;
}

function floatingUsdt(row: Cycle, last: number | undefined): number | null {
  if (row.unrealizedPnl != null && row.unrealizedPnl !== "") {
    const marked = Number(row.unrealizedPnl);
    if (Number.isFinite(marked)) return marked;
  }
  const avg = num(row.averagePrice);
  const notion = num(row.notional);
  const px = last || num(row.lastPrice);
  if (!px || !avg || avg === 0 || !notion) return null;
  const move = (px - avg) / avg;
  const short = (row.direction || "long").toLowerCase().includes("short");
  return (short ? -move : move) * notion;
}

function fmtPct(value: unknown, digits = 2): string {
  const n = Number(value);
  if (!Number.isFinite(n)) return "--";
  const sign = n > 0 ? "+" : "";
  return `${sign}${fmt(n, digits)}%`;
}


function symbolOf(instId: string): string {
  return instId.replace("-USDT-SWAP", "");
}

/** 没真正开过仓就关掉的原因：观察超时、掉榜空关、切换阶段清理论单等。 */
const ABANDONED_CLOSE_REASONS = new Set([
  "pullback_timeout",
  "dropped_from_ranking_no_position",
  "switch_to_demo_order",
  "exchange_rejected",
]);

function closeReasonLabel(reason: string | null | undefined): string {
  if (!reason) return "";
  const map: Record<string, string> = {
    dropped_from_ranking: "掉出前十",
    dropped_from_ranking_no_position: "掉榜无仓",
    pullback_timeout: "反弹/回踩超时",
    switch_to_demo_order: "切换阶段",
    trail_stop: "移动止损",
    stop_loss: "止损",
    time_stop: "时间止损",
    max_hold: "持仓到期",
    take_profit: "止盈",
    exchange_forced_close: "强平",
    manual_flatten: "手动强平",
    exchange_rejected: "拒单",
    bias_persist: "极端持续",
    signal_reverse: "反向翻仓",
  };
  return map[reason] || reason;
}

function isSuccessfulClosedTrade(row: Cycle): boolean {
  if (row.status !== "CLOSED") return false;
  if (ABANDONED_CLOSE_REASONS.has(row.closeReason || "")) return false;
  // 真正进过场：有均价，或产生过手续费/盈亏
  return Boolean(row.averagePrice) || num(row.totalFee) !== 0 || num(row.realizedPnl) !== 0;
}

function signalKindLabel(kind: string | null | undefined): string {
  if (!kind) return "";
  const map: Record<string, string> = {
    h2: "H2",
    l2: "L2",
    discount_long: "折扣缺口",
    discount_short: "折扣缺口",
    mid50_long: "50%限价",
    mid50_short: "50%限价",
    ribbon_long: "ALMA多",
    ribbon_short: "ALMA空",
    bias_long: "BIAS多",
    bias_short: "BIAS空",
    fail_fail_long: "失败再失败",
    fail_fail_short: "失败再失败",
    inv1_long: "逆1失败",
    inv1_short: "逆1失败",
    third_fail_long: "第三根未遂",
    third_fail_short: "第三根未遂",
    ema_fill_long: "EMA回补",
    ema_fill_short: "EMA回补",
    trend_break_long: "顺势突破",
    trend_break_short: "顺势突破",
    range_long: "区间多",
    range_short: "区间空",
    wedge_long: "三推多",
    wedge_short: "三推空",
  };
  return map[kind] || kind;
}

function statusLabel(status: string): string {
  const map: Record<string, string> = {
    OPEN: "持仓中",
    ENTRY_PENDING: "待成交",
    DCA_PENDING: "补仓中",
    TAKE_PROFIT_PENDING: "止盈中",
    CLOSING: "平仓中",
    CLOSED: "已平仓",
    WATCHING: "观察中",
    PAUSED: "已暂停",
    ERROR: "异常",
  };
  return map[status] || status;
}

function pnlTone(value: unknown): "up" | "down" | "flat" {
  const n = Number(value);
  if (!Number.isFinite(n) || n === 0) return "flat";
  return n > 0 ? "up" : "down";
}

function pnlClass(value: unknown): string {
  const tone = pnlTone(value);
  if (tone === "up") return "text-up";
  if (tone === "down") return "text-down";
  return "text-muted";
}

function fmtCost(value: unknown, digits = 2): string {
  const n = Number(value);
  if (!Number.isFinite(n)) return "--";
  if (n === 0) return fmt(0, digits);
  return fmt(-Math.abs(n), digits);
}

function parseUtc(iso: string | null | undefined): Date | null {
  if (!iso) return null;
  const raw = iso.trim();
  const normalized = /Z$|[+-]\d{2}:\d{2}$/.test(raw) ? raw : `${raw.replace(" ", "T")}Z`;
  const d = new Date(normalized);
  return Number.isNaN(d.getTime()) ? null : d;
}

function clock(iso: string | null | undefined): string {
  const d = parseUtc(iso);
  if (!d) return "--";
  const mm = String(d.getMonth() + 1).padStart(2, "0");
  const dd = String(d.getDate()).padStart(2, "0");
  const hh = String(d.getHours()).padStart(2, "0");
  const mi = String(d.getMinutes()).padStart(2, "0");
  return `${mm}-${dd} ${hh}:${mi}`;
}

function formatRuntime(iso: string | null | undefined, nowMs = Date.now()): string {
  const start = parseUtc(iso);
  if (!start) return "未开始";
  const ms = nowMs - start.getTime();
  if (!Number.isFinite(ms) || ms < 0) return "0天0.00时";
  const totalHours = ms / 3600000;
  const days = Math.floor(totalHours / 24);
  const hours = totalHours - days * 24;
  return `${days}天${hours.toFixed(2)}时`;
}

const PROFILE_META: Record<ProfileId, { name: string; hint: string }> = {
  bias_cross: { name: "混合开仓", hint: "混合 cross · 5币 2h BIAS±2% · 7x · 5档1.5% · 止盈1.2%" },
};

const FALLBACK_PROFILES = (Object.keys(PROFILE_META) as ProfileId[]).map((id) => ({
  id,
  label: PROFILE_META[id].name,
  title: `OKX · ${PROFILE_META[id].name}`,
  subtitle: PROFILE_META[id].hint,
  currentEquity: "1000",
  pnlAmount: "0",
  pnlPct: "0",
  openPositions: 0,
  winRate: null as string | null,
  winCount: 0,
  closedCount: 0,
}));

const PROFILE_ORDER: ProfileId[] = ["bias_cross"];

const COIN_TONE: Record<string, string> = {
  ZEC: "bg-[#F4B728]",
  SOL: "bg-[#9945FF]",
  XRP: "bg-[#2B6CB0]",
  HYPE: "bg-[#1BA27A]",
  PEPE: "bg-[#3D9A46]",
  DOGE: "bg-[#C2A633]",
  NEAR: "bg-[#00C1DE]",
};

export default function Page() {
  const [data, setData] = useState<Dashboard | null>(null);
  const [fills, setFills] = useState<Fill[]>([]);
  const [equity, setEquity] = useState<Array<{ time: string; equity: string }>>([]);
  const [cycles, setCycles] = useState<Cycle[]>([]);
  const [error, setError] = useState<string | null>(null);
  const [profile, setProfile] = useState<ProfileId>("bias_cross");
  const [closingInstIds, setClosingInstIds] = useState<string[]>([]);
  const [closeMessage, setCloseMessage] = useState<string | null>(null);
  const [bookTab, setBookTab] = useState<"open" | "closed" | "filled" | "fills">("open");
  const [pageTab, setPageTab] = useState<"live" | "stats">("live");

  async function fetchJson<T>(url: string): Promise<T> {
    const response = await fetch(url);
    const body = await response.json().catch(() => ({}));
    if (!response.ok) {
      const detail = typeof body?.detail === "string" ? body.detail : "请求失败";
      throw new Error(detail);
    }
    return body as T;
  }

  async function reloadDashboard() {
    try {
      const q = `profile=${profile}`;
      const d = await fetchJson<Dashboard>(`${API}/api/v1/dashboard?${q}`);
      setData(d);
      setError(null);
    } catch {
      setError("无法连接后端。请确认模拟盘 API 服务已启动。");
    }
  }

  async function reloadDetails() {
    try {
      const q = `profile=${profile}`;
      const [f, e, c] = await Promise.all([
        fetchJson<{ items: Fill[] }>(`${API}/api/v1/fills?${q}`),
        fetchJson<{ items: Array<{ time: string; equity: string }> }>(`${API}/api/v1/equity?${q}`),
        fetchJson<{ items: Cycle[] }>(`${API}/api/v1/cycles?${q}`),
      ]);
      setFills(f.items || []);
      setEquity(e.items || []);
      setCycles(c.items || []);
      setError(null);
    } catch {
      setError("无法连接后端。请确认模拟盘 API 服务已启动。");
    }
  }

  async function reload() {
    await Promise.all([reloadDashboard(), reloadDetails()]);
  }

  useEffect(() => {
    reload();
    const dashId = setInterval(reloadDashboard, 5000);
    const detailId = setInterval(reloadDetails, 15000);
    return () => {
      clearInterval(dashId);
      clearInterval(detailId);
    };
  }, [profile]);

  const runtime = useMemo(() => formatRuntime(data?.banner.startedAt), [data]);

  const chart = useMemo(() => {
    const initial = num(data?.banner.ledgerInitial || 1000);
    const base = initial || 1000;
    const points = (equity || []).map((row) => {
      const eq = num(row.equity);
      return {
        stamp: parseUtc(row.time)?.getTime() || 0,
        time: clock(row.time),
        equity: eq,
        pct: ((eq - base) / base) * 100,
      };
    });
    const start = parseUtc(data?.banner.startedAt);
    if (start) {
      points.unshift({
        stamp: start.getTime(),
        time: clock(data?.banner.startedAt),
        equity: base,
        pct: 0,
      });
    }
    if (data?.ledger) {
      const eq = num(data.ledger.currentEquity);
      points.push({
        stamp: Date.now(),
        time: clock(new Date().toISOString()),
        equity: eq,
        pct: ((eq - base) / base) * 100,
      });
    }
    return points.sort((a, b) => a.stamp - b.stamp);
  }, [equity, data]);

  const lastPct = chart.length ? chart[chart.length - 1].pct : num(data?.ledger?.pnlPct);
  const chartUp = lastPct >= 0;
  const chartColor = chartUp ? "#27c46a" : "#e85d75";

  const lastByInst = useMemo(() => {
    const map = new Map<string, number>();
    for (const row of data?.ranking || []) map.set(row.instId, num(row.last));
    for (const row of cycles) {
      const px = num(row.lastPrice);
      if (px) map.set(row.instId, px);
    }
    return map;
  }, [data, cycles]);

  const openCycles = useMemo(
    () =>
      cycles.filter(
        (row) => row.status === "OPEN" && num(row.positionContracts) > 0,
      ),
    [cycles],
  );
  const closedCycles = useMemo(() => cycles.filter((row) => row.status === "CLOSED").slice(0, 30), [cycles]);
  const successfulClosed = useMemo(
    () => cycles.filter(isSuccessfulClosedTrade).slice(0, 50),
    [cycles],
  );

  async function postControl(path: string) {
    try {
      const response = await fetch(`${API}${path}`, { method: "POST" });
      if (!response.ok) {
        const body = await response.json().catch(() => ({}));
        throw new Error(typeof body?.detail === "string" ? body.detail : "控制操作失败");
      }
      await reload();
    } catch (exc) {
      setError(exc instanceof Error ? exc.message : "控制操作失败");
    }
  }

  async function resumeAll() {
    try {
      // 全平完成后后端会有意保持两个闸门开启；“继续运行”应一次性解除
      // 两个闸门，否则只关闭 pause_all 仍会被 stop_new_entries 拦住。
      for (const path of [
        "/api/v1/control/pause-all?enabled=false",
        "/api/v1/control/stop-new-entries?enabled=false",
      ]) {
        const response = await fetch(`${API}${path}`, { method: "POST" });
        if (!response.ok) {
          const body = await response.json().catch(() => ({}));
          throw new Error(typeof body?.detail === "string" ? body.detail : "恢复运行失败");
        }
      }
      await reload();
    } catch (exc) {
      setError(exc instanceof Error ? exc.message : "恢复运行失败");
    }
  }

  async function closeInstrument(instId: string) {
    if (!instId || closingInstIds.includes(instId) || data?.control?.flattening) return;
    const symbol = symbolOf(instId);
    setClosingInstIds((prev) => [...prev, instId]);
    setCloseMessage(`正在平仓 ${symbol}…`);
    setError(null);
    try {
      const response = await fetch(
        `${API}/api/v1/control/flatten/${encodeURIComponent(instId)}?profile=${profile}`,
        { method: "POST" },
      );
      const body = await response.json().catch(() => ({}));
      if (!response.ok) {
        const detail = body?.detail;
        const message = typeof detail === "string" ? detail : detail?.message || `平仓 ${symbol} 失败`;
        throw new Error(message);
      }
      setCloseMessage(`已平仓 ${symbol}`);
      await reload();
    } catch (exc) {
      setCloseMessage(null);
      setError(exc instanceof Error ? exc.message : `平仓 ${symbol} 失败；请检查后端对账状态`);
    } finally {
      setClosingInstIds((prev) => prev.filter((id) => id !== instId));
    }
  }

  const ledger = data?.ledger;
  const profiles = PROFILE_ORDER.map(
    (id) => data?.profiles?.find((card) => card.id === id) || FALLBACK_PROFILES.find((card) => card.id === id)!,
  );
  const isCross = profile === "bias_cross" || data?.banner.marginMode === "cross";
  const bookName = isCross ? "混合开仓" : "逐仓开仓";
  const limit = data?.banner.rankingLimit || 5;
  const profileHint = profiles.find((p) => p.id === profile)?.subtitle || PROFILE_META[profile].hint;

  const ranking = data?.ranking || [];

  return (
    <main className="min-h-screen bg-ink">
      <header className="sticky top-0 z-20 border-b border-line/80 bg-ink/80 backdrop-blur-xl">
        <div className="mx-auto flex max-w-[1200px] flex-col gap-3 px-4 py-3 sm:h-16 sm:flex-row sm:items-center sm:justify-between sm:gap-4 sm:py-0">
          <div className="flex min-w-0 items-center justify-between gap-3 sm:justify-start">
            <div className="flex min-w-0 items-center gap-3">
              <div className="flex h-8 w-8 shrink-0 items-center justify-center rounded-xl bg-up text-[13px] font-bold text-ink">
                B
              </div>
              <div className="min-w-0">
                <div className="flex items-center gap-2">
                  <span className="text-[15px] font-semibold tracking-tight">BIAS</span>
                  <span className="rounded-full bg-panel-2 px-2 py-0.5 text-[11px] text-muted">
                    {data?.banner.tradingEnvLabel || "Gate"}
                  </span>
                </div>
                <div className="mt-0.5 text-[11px] text-muted sm:hidden">{runtime}</div>
              </div>
              <span className="hidden text-[13px] text-muted lg:inline">
                {`${data?.banner.timeframe || "2h"} · ${limit} markets · ${data?.banner.leverage || 7}x · ${isCross ? "cross" : "isolated"}`}
              </span>
            </div>
            <div className="flex items-center gap-2 sm:hidden">
              <StatusDot on={Boolean(data?.banner.wsConnected)} label={data?.banner.wsConnected ? "Live" : "Off"} />
              <StatusDot on={Boolean(data?.banner.strategyReady)} label={data?.banner.strategyReady ? "Ready" : "Sync"} />
            </div>
          </div>
          <div className="flex items-center gap-2 overflow-x-auto [-ms-overflow-style:none] [scrollbar-width:none] [&::-webkit-scrollbar]:hidden">
            <span className="hidden sm:inline-flex">
              <StatusDot on={Boolean(data?.banner.wsConnected)} label={data?.banner.wsConnected ? "Live" : "Offline"} />
            </span>
            <span className="hidden sm:inline-flex">
              <StatusDot on={Boolean(data?.banner.strategyReady)} label={data?.banner.strategyReady ? "Ready" : "Syncing"} />
            </span>
            <div className="flex shrink-0 rounded-full bg-panel-2 p-1">
              <button
                type="button"
                className={`h-8 rounded-full px-3.5 text-[13px] sm:h-7 ${pageTab === "live" ? "bg-line text-text" : "text-muted"}`}
                onClick={() => setPageTab("live")}
              >
                看板
              </button>
              <button
                type="button"
                className={`h-8 rounded-full px-3.5 text-[13px] sm:h-7 ${pageTab === "stats" ? "bg-line text-text" : "text-muted"}`}
                onClick={() => setPageTab("stats")}
              >
                表现
              </button>
            </div>
            <span className="hidden shrink-0 text-[12px] text-muted md:inline">{clock(data?.banner.lastScanAt)}</span>
            <button
              className="h-10 shrink-0 rounded-full bg-panel-2 px-3.5 text-[13px] text-text hover:bg-line sm:h-8"
              onClick={() =>
                postControl(
                  `/api/v1/control/stop-new-entries?enabled=${data?.control.stopNewEntries ? "false" : "true"}`,
                )
              }
            >
              {data?.control.stopNewEntries ? "恢复开仓" : "停止新增"}
            </button>
            <button
              className={`h-10 shrink-0 rounded-full px-3.5 text-[13px] font-medium sm:h-8 ${
                data?.control.pauseAll ? "bg-up text-ink" : "bg-down/15 text-down hover:bg-down/25"
              }`}
              onClick={() =>
                data?.control.pauseAll
                  ? resumeAll()
                  : postControl("/api/v1/control/pause-all?enabled=true")
              }
            >
              {data?.control.pauseAll ? "继续运行" : "暂停"}
            </button>
          </div>
        </div>
      </header>

      <div className="mx-auto max-w-[1200px] space-y-5 px-4 py-5 sm:py-6">
        {error ? (
          <div className="rounded-2xl border border-down/30 bg-down/10 px-4 py-3 text-[13px] text-down">{error}</div>
        ) : null}
        {data?.banner.lastError ? (
          <div className="rounded-2xl border border-down/30 bg-down/10 px-4 py-3 text-[13px] text-down">{data.banner.lastError}</div>
        ) : null}
        {closeMessage ? (
          <div className="rounded-2xl border border-warn/30 bg-warn/10 px-4 py-3 text-[13px] text-warn">{closeMessage}</div>
        ) : null}

        {profiles.length > 1 ? (
          <nav className="flex gap-2 overflow-x-auto">
            {profiles.map((card) => {
              const id = card.id as ProfileId;
              const active = profile === id;
              return (
                <button
                  key={card.id}
                  type="button"
                  onClick={() => setProfile(id)}
                  className={`rounded-2xl border px-4 py-3 text-left transition ${
                    active ? "border-line bg-panel" : "border-transparent bg-transparent text-muted hover:text-text"
                  }`}
                >
                  <div className="flex items-center gap-2 text-[13px] font-medium">
                    {card.label}
                    {card.openPositions > 0 ? (
                      <span className="rounded-full bg-up/15 px-1.5 text-[10px] text-up">{card.openPositions}</span>
                    ) : null}
                  </div>
                  <div className={`mt-1 text-[15px] font-semibold tabular-nums ${pnlClass(card.pnlAmount)}`}>
                    {fmtMoney(card.pnlAmount)}
                  </div>
                </button>
              );
            })}
          </nav>
        ) : null}

        {pageTab === "stats" ? (
          <PerformanceView profile={profile} />
        ) : ledger ? (
          <section className="rounded-2xl border border-line bg-panel p-5 sm:p-6">
            <div className="text-[13px] text-muted">{bookName} · {runtime}</div>
            <div className="mt-2 flex flex-wrap items-end gap-x-4 gap-y-1">
              <div className="text-[32px] font-semibold leading-none tracking-tight tabular-nums sm:text-[40px]">
                ${fmt(ledger.currentEquity)}
              </div>
              <div className={`pb-0.5 text-[16px] font-medium tabular-nums sm:pb-1 sm:text-[18px] ${pnlClass(ledger.pnlAmount)}`}>
                {fmtMoney(ledger.pnlAmount)} ({fmtPct(ledger.pnlPct)})
              </div>
            </div>
            <div className="mt-5 grid grid-cols-2 gap-2 sm:flex sm:flex-wrap">
              <Kpi label="已实现" value={fmtMoney(ledger.realizedPnl)} tone={pnlTone(ledger.realizedPnl)} />
              <Kpi label="浮动" value={fmtMoney(ledger.unrealizedPnl)} tone={pnlTone(ledger.unrealizedPnl)} />
              <Kpi label="手续费" value={fmtCost(ledger.totalFee)} tone="down" />
              <Kpi label="资金费" value={fmt(ledger.funding)} tone={pnlTone(ledger.funding)} />
              <Kpi
                label="胜率"
                value={ledger.closedCount ? `${fmt(Number(ledger.winRate) * 100, 1)}%` : "--"}
                hint={ledger.closedCount ? `${ledger.winCount}/${ledger.closedCount}` : undefined}
              />
              <Kpi
                label="夏普"
                value={ledger.sharpeDaily == null || ledger.sharpeDaily === "" ? "--" : fmt(ledger.sharpeDaily, 2)}
                hint={ledger.sortinoDaily ? `Sortino ${fmt(ledger.sortinoDaily, 2)}` : undefined}
              />
              <Kpi
                label="利润因子"
                value={ledger.profitFactorInfinite ? "∞" : ledger.profitFactor == null || ledger.profitFactor === "" ? "--" : fmt(ledger.profitFactor, 2)}
              />
              <Kpi
                label="盈亏比"
                value={ledger.payoffInfinite ? "∞" : ledger.payoff == null || ledger.payoff === "" ? "--" : fmt(ledger.payoff, 2)}
                hint={
                  Number(ledger.avgWin) || Number(ledger.avgLoss)
                    ? `均盈 ${fmt(ledger.avgWin, 2)} / 均亏 ${fmt(ledger.avgLoss, 2)}`
                    : undefined
                }
              />
              <Kpi
                label="期望"
                value={ledger.expectancy == null || ledger.expectancy === "" ? "--" : fmtMoney(ledger.expectancy)}
              />
              <Kpi
                label="最大回撤"
                value={ledger.maxDdPct == null || ledger.maxDdPct === "" ? "--" : `${fmt(ledger.maxDdPct, 2)}%`}
              />
              <Kpi
                label="保证金"
                value={`$${fmt(ledger.usedMargin)}`}
                hint={`${ledger.openPositions} 仓`}
              />
            </div>
            <p className="mt-4 text-[12px] leading-5 text-muted">
              {profileHint}。2h |BIAS|≥2% 市价开仓，最多 5 档、档距 {data?.banner.waveGapPct || "1.50"}%，均价净利 1.20% 止盈。
            </p>
          </section>
        ) : (
          <section className="rounded-2xl border border-line bg-panel px-5 py-8 text-[13px] text-muted">账本尚未创建，等待第一次扫描。</section>
        )}

        {pageTab === "live" ? (
        <>
        <section>
          <div className="mb-3 flex items-end justify-between">
            <h2 className="text-[15px] font-semibold">Markets</h2>
            <span className="text-[12px] text-muted">2h SMA20 · {isCross ? "cross" : "isolated"}</span>
          </div>
          {ranking.length === 0 ? (
            <div className="rounded-2xl border border-line bg-panel px-5 py-10 text-center text-[13px] text-muted">
              等待 2h BIAS 扫描
            </div>
          ) : (
            <div className="grid grid-cols-1 gap-3 sm:grid-cols-2 xl:grid-cols-5">
              {ranking.map((row) => {
                const symbol = symbolOf(row.instId);
                const blocked = Boolean(row.liquidated);
                const bias = row.biasPct === "" || row.biasPct == null ? null : num(row.biasPct);
                const fill = bias == null ? 0 : Math.min(100, (Math.abs(bias) / 2) * 100);
                const long = row.signal === "long";
                const short = row.signal === "short";
                return (
                  <article
                    key={row.instId}
                    className="rounded-2xl border border-line bg-panel p-4 transition hover:border-muted/50"
                  >
                    <div className="flex items-start justify-between gap-2">
                      <div className="flex items-center gap-2.5">
                        <div
                          className={`flex h-9 w-9 items-center justify-center rounded-full text-[11px] font-semibold text-white ${
                            COIN_TONE[symbol] || "bg-panel-2"
                          }`}
                        >
                          {symbol.slice(0, 2)}
                        </div>
                        <div>
                          <div className="text-[15px] font-semibold leading-tight">{symbol}</div>
                          <div className="text-[11px] text-muted">{row.last ? fmt(row.last, 4) : "--"}</div>
                        </div>
                      </div>
                      {blocked ? (
                        <Tag tone="down">已强平</Tag>
                      ) : row.hasPosition ? (
                        <Tag tone="up">{statusLabel(row.status)}</Tag>
                      ) : long ? (
                        <Tag tone="up">Yes</Tag>
                      ) : short ? (
                        <Tag tone="down">No</Tag>
                      ) : (
                        <Tag>中性</Tag>
                      )}
                    </div>
                    <div className={`mt-4 text-[24px] font-semibold tracking-tight tabular-nums sm:text-[28px] ${
                      bias == null ? "text-muted" : bias >= 0 ? "text-up" : "text-down"
                    }`}>
                      {bias == null ? "--" : fmtPct(bias)}
                    </div>
                    <div className="mt-3 h-1.5 overflow-hidden rounded-full bg-panel-2">
                      <div
                        className={`h-full rounded-full ${bias != null && bias < 0 ? "bg-up" : "bg-down"}`}
                        style={{ width: `${fill}%` }}
                      />
                    </div>
                    <div className="mt-3 flex items-center justify-between text-[11px] text-muted">
                      <span>{long ? "超卖可多" : short ? "超买可空" : row.hasPosition ? `${row.currentLevel || 0} 档` : "观望"}</span>
                      <span>SMA {row.sma ? fmt(row.sma, 4) : "--"}</span>
                    </div>
                  </article>
                );
              })}
            </div>
          )}
        </section>

        <Panel
          title="收益曲线"
          extra={
            <span className={`text-[15px] font-semibold tabular-nums ${pnlClass(data?.ledger?.pnlAmount)}`}>
              {fmtMoney(data?.ledger?.pnlAmount)}
            </span>
          }
        >
          <div className="h-[200px] px-1 pt-2 sm:h-[280px] sm:px-2">
            <ResponsiveContainer width="100%" height="100%">
              <AreaChart data={chart} margin={{ top: 8, right: 8, left: 0, bottom: 0 }}>
                <defs>
                  <linearGradient id="eqFill" x1="0" y1="0" x2="0" y2="1">
                    <stop offset="0%" stopColor={chartColor} stopOpacity={0.28} />
                    <stop offset="100%" stopColor={chartColor} stopOpacity={0} />
                  </linearGradient>
                </defs>
                <CartesianGrid stroke="#2a2a30" vertical={false} strokeOpacity={0.7} />
                <XAxis dataKey="time" tick={{ fill: "#8d8d97", fontSize: 11 }} minTickGap={32} axisLine={false} tickLine={false} />
                <YAxis
                  orientation="right"
                  tick={{ fill: "#8d8d97", fontSize: 11 }}
                  tickFormatter={(v) => `${Number(v).toFixed(2)}%`}
                  width={48}
                  domain={["auto", "auto"]}
                  axisLine={false}
                  tickLine={false}
                />
                <Tooltip
                  contentStyle={{
                    background: "#161618",
                    border: "1px solid #2a2a30",
                    borderRadius: 12,
                    fontSize: 12,
                  }}
                  formatter={(value: number | string) => [`${fmt(value, 3)}%`, "收益率"]}
                />
                <Area type="monotone" dataKey="pct" stroke={chartColor} fill="url(#eqFill)" strokeWidth={2} name="收益率" />
              </AreaChart>
            </ResponsiveContainer>
          </div>
          <div className="border-t border-line px-4 py-2 text-[12px] text-muted">
            {chart.length
              ? `${chart[0].time} → ${chart[chart.length - 1].time} · 15m · ${chart.length} 点`
              : "等待本轮权益采样"}
          </div>
        </Panel>

        <Panel
          title="仓位"
          extra={
            <div className="flex max-w-full gap-1 overflow-x-auto rounded-full bg-panel-2 p-1 [-ms-overflow-style:none] [scrollbar-width:none] [&::-webkit-scrollbar]:hidden">
              {(
                [
                  ["open", `持仓 ${openCycles.length}`],
                  ["closed", `历史 ${closedCycles.length}`],
                  ["filled", `成交 ${successfulClosed.length}`],
                  ["fills", `明细 ${fills.length}`],
                ] as const
              ).map(([id, label]) => (
                <button
                  key={id}
                  type="button"
                  onClick={() => setBookTab(id)}
                  className={`h-8 shrink-0 rounded-full px-3 text-[12px] sm:h-7 ${
                    bookTab === id ? "bg-line text-text" : "text-muted hover:text-text"
                  }`}
                >
                  {label}
                </button>
              ))}
            </div>
          }
        >
          {bookTab === "fills" ? (
            <FillTable rows={fills.slice(0, 50)} />
          ) : (
            <CycleTable
              rows={
                bookTab === "open"
                  ? openCycles
                  : bookTab === "filled"
                    ? successfulClosed
                    : closedCycles
              }
              lastByInst={lastByInst}
              holding={bookTab === "open"}
              closingInstIds={closingInstIds}
              closeDisabled={Boolean(data?.control?.flattening)}
              onClose={bookTab === "open" ? closeInstrument : undefined}
              emptyHint={
                bookTab === "open"
                  ? "暂无持仓"
                  : bookTab === "filled"
                    ? "暂无成功成交（已过滤回踩超时/掉榜空关等）"
                    : "暂无平仓记录"
              }
            />
          )}
        </Panel>
        </>
        ) : null}
      </div>
    </main>
  );
}

function StatusDot({ on, label }: { on: boolean; label: string }) {
  return (
    <span className="inline-flex items-center gap-1.5 text-[12px] text-muted">
      <span className={`h-1.5 w-1.5 shrink-0 rounded-full ${on ? "bg-up" : "bg-down"}`} />
      {label}
    </span>
  );
}

function Panel({
  title,
  extra,
  children,
  className = "",
}: {
  title: string;
  extra?: ReactNode;
  children: ReactNode;
  className?: string;
}) {
  return (
    <section className={`overflow-hidden rounded-2xl border border-line bg-panel ${className}`}>
      <div className="flex min-h-12 flex-col items-start justify-between gap-2 px-4 py-3 sm:flex-row sm:items-center sm:gap-3">
        <h2 className="text-[15px] font-semibold">{title}</h2>
        {extra}
      </div>
      {children}
    </section>
  );
}

function Kpi({
  label,
  value,
  hint,
  tone = "flat",
}: {
  label: string;
  value: string;
  hint?: string;
  tone?: "up" | "down" | "flat";
}) {
  const color = tone === "up" ? "text-up" : tone === "down" ? "text-down" : "text-text";
  return (
    <div className="min-w-0 rounded-2xl bg-panel-2 px-3.5 py-2.5 sm:min-w-[108px]">
      <div className="text-[11px] text-muted">{label}</div>
      <div className={`mt-0.5 text-[15px] font-semibold tabular-nums ${color}`}>{value}</div>
      {hint ? <div className="mt-0.5 text-[11px] text-muted">{hint}</div> : null}
    </div>
  );
}

function Tag({ children, tone }: { children: ReactNode; tone?: "up" | "down" }) {
  const cls =
    tone === "up"
      ? "bg-up/15 text-up"
      : tone === "down"
        ? "bg-down/15 text-down"
        : "bg-panel-2 text-muted";
  return <span className={`inline-block rounded-full px-2 py-0.5 text-[11px] font-medium ${cls}`}>{children}</span>;
}

function tpLiqPct(row: Cycle, last: number | undefined): number | null {
  const avg = num(row.averagePrice);
  const tp = num(row.takeProfitPrice);
  const liq = num(row.liqPrice);
  const px = last || num(row.lastPrice);
  if (!avg || !px || !tp || !liq) return null;
  const short = row.direction === "short";
  if (short) {
    if (px <= avg) {
      const span = avg - tp;
      if (span <= 0) return 100;
      return Math.max(-100, Math.min(100, ((avg - px) / span) * 100));
    }
    const span = liq - avg;
    if (span <= 0) return -100;
    return Math.max(-100, Math.min(100, ((avg - px) / span) * 100));
  }
  if (px >= avg) {
    const span = tp - avg;
    if (span <= 0) return 100;
    return Math.max(-100, Math.min(100, ((px - avg) / span) * 100));
  }
  const span = avg - liq;
  if (span <= 0) return -100;
  return Math.max(-100, Math.min(100, ((px - avg) / span) * 100));
}

function TpLiqBar({ pct }: { pct: number }) {
  const marker = ((pct + 100) / 2).toFixed(2);
  const tone = pct >= 0 ? "text-up" : "text-down";
  const label = `${pct >= 0 ? "+" : ""}${pct.toFixed(0)}`;
  return (
    <div className="w-full max-w-[148px] text-left sm:w-[148px]">
      <div className="relative h-1.5 overflow-hidden rounded-full bg-panel-2">
        <div className="absolute inset-y-0 left-0 w-1/2 bg-down/30" />
        <div className="absolute inset-y-0 right-0 w-1/2 bg-up/30" />
        <div className="absolute inset-y-0 left-1/2 w-px bg-muted/80" />
        <div
          className="absolute top-1/2 h-3 w-1.5 -translate-x-1/2 -translate-y-1/2 rounded-full bg-text"
          style={{ left: `${marker}%` }}
        />
      </div>
      <div className="mt-1 flex items-center justify-between text-[10px] text-muted">
        <span>强平</span>
        <span className={`tabular-nums ${tone}`}>{label}</span>
        <span>止盈</span>
      </div>
    </div>
  );
}

function CycleTable({
  rows,
  lastByInst,
  holding,
  emptyHint,
  closingInstIds = [],
  closeDisabled = false,
  onClose,
}: {
  rows: Cycle[];
  lastByInst: Map<string, number>;
  holding: boolean;
  emptyHint?: string;
  closingInstIds?: string[];
  closeDisabled?: boolean;
  onClose?: (instId: string) => void;
}) {
  if (rows.length === 0) {
    return (
      <div className="px-4 py-12 text-center text-[13px] text-muted">
        {emptyHint || (holding ? "暂无持仓" : "暂无平仓记录")}
      </div>
    );
  }
  return (
    <>
    <div className="divide-y divide-line/80 md:hidden">
      {rows.map((row) => {
        const last = lastByInst.get(row.instId);
        const open = row.status !== "CLOSED";
        const pnl = open ? floatingUsdt(row, last) : num(row.realizedPnl);
        const closing = closingInstIds.includes(row.instId);
        const symbol = symbolOf(row.instId);
        const progress = open ? tpLiqPct(row, last) : null;
        return (
          <article key={row.id} className="px-4 py-3">
            <div className="flex items-start justify-between gap-3">
              <div className="flex min-w-0 items-center gap-2.5">
                <div
                  className={`flex h-8 w-8 shrink-0 items-center justify-center rounded-full text-[10px] font-semibold text-white ${
                    COIN_TONE[symbol] || "bg-panel-2"
                  }`}
                >
                  {symbol.slice(0, 2)}
                </div>
                <div className="min-w-0">
                  <div className="font-medium">{symbol}</div>
                  <div className="text-[11px] text-muted">
                    {signalKindLabel(row.signalKind) || statusLabel(row.status)}
                    {row.currentLevel
                      ? ` · ${row.currentLevel}/${row.maxLevels || row.levels?.length || "?"}档`
                      : ""}
                    {` · ${clock(row.startedAt)}`}
                  </div>
                </div>
              </div>
              <div className={`shrink-0 text-right text-[15px] font-semibold tabular-nums ${pnlClass(pnl)}`}>
                {open ? (pnl == null ? "--" : fmtMoney(pnl)) : fmtMoney(row.realizedPnl)}
              </div>
            </div>
            <div className="mt-2 grid grid-cols-2 gap-x-3 gap-y-1 text-[12px]">
              <div className="text-muted">
                均价 <span className="tabular-nums text-text">{row.averagePrice ? fmt(row.averagePrice, 6) : "--"}</span>
              </div>
              <div className="text-right text-muted">
                保证金 <span className="tabular-nums text-text">{row.margin ? fmt(row.margin) : "--"}</span>
              </div>
              {open ? (
                <>
                  <div className="text-down">
                    {row.trailArmed
                      ? `止损 ${row.trailStopPrice ? fmt(row.trailStopPrice, 6) : "--"}`
                      : `止损 ${row.stopLossPrice ? fmt(row.stopLossPrice, 6) : "--"}`}
                  </div>
                  <div className="text-right text-up">
                    {row.takeProfitPrice ? `止盈 ${fmt(row.takeProfitPrice, 6)}` : "止盈 --"}
                  </div>
                </>
              ) : (
                <div className="col-span-2 text-muted">
                  {clock(row.closedAt)}
                  {row.closeReason ? (
                    <span className={row.closeReason === "exchange_forced_close" ? " text-down" : ""}>
                      {` · ${closeReasonLabel(row.closeReason)}`}
                    </span>
                  ) : null}
                </div>
              )}
            </div>
            {holding && progress != null ? (
              <div className="mt-2">
                <TpLiqBar pct={progress} />
              </div>
            ) : null}
            {holding && onClose ? (
              <button
                type="button"
                disabled={closing || closeDisabled}
                className={`mt-3 h-10 w-full rounded-full text-[13px] font-medium ${
                  closing || closeDisabled
                    ? "cursor-wait bg-warn/20 text-warn"
                    : "bg-down/15 text-down"
                }`}
                onClick={() => onClose(row.instId)}
              >
                {closing ? "平仓中…" : "平仓"}
              </button>
            ) : null}
          </article>
        );
      })}
    </div>
    <div className="hidden overflow-x-auto md:block">
      <table className="w-full min-w-[720px] text-[13px]">
        <thead className="text-[11px] text-muted">
          <tr>
            <th className="px-4 py-2 text-left font-medium">合约</th>
            <th className="py-2 text-left font-medium">开仓</th>
            <th className="py-2 text-right font-medium">均价</th>
            <th className="py-2 text-right font-medium">保证金</th>
            <th className="py-2 text-right font-medium">{holding ? "保护" : "平仓"}</th>
            {holding ? <th className="py-2 text-left font-medium">进度</th> : null}
            <th className="px-4 py-2 text-right font-medium">{holding ? "浮动" : "已实现"}</th>
            {holding && onClose ? <th className="px-4 py-2 text-right font-medium">操作</th> : null}
          </tr>
        </thead>
        <tbody>
          {rows.map((row) => {
            const last = lastByInst.get(row.instId);
            const open = row.status !== "CLOSED";
            const pnl = open ? floatingUsdt(row, last) : num(row.realizedPnl);
            const closing = closingInstIds.includes(row.instId);
            const symbol = symbolOf(row.instId);
            const progress = open ? tpLiqPct(row, last) : null;
            return (
              <tr key={row.id} className="border-t border-line/80 hover:bg-panel-2/80">
                <td className="px-4 py-3">
                  <div className="flex items-center gap-2.5">
                    <div
                      className={`flex h-7 w-7 items-center justify-center rounded-full text-[10px] font-semibold text-white ${
                        COIN_TONE[symbol] || "bg-panel-2"
                      }`}
                    >
                      {symbol.slice(0, 2)}
                    </div>
                    <div>
                      <div className="font-medium">{symbol}</div>
                      <div className="text-[11px] text-muted">
                        {signalKindLabel(row.signalKind) || statusLabel(row.status)}
                        {row.currentLevel
                          ? ` · ${row.currentLevel}/${row.maxLevels || row.levels?.length || "?"}档`
                          : ""}
                      </div>
                    </div>
                  </div>
                </td>
                <td className="py-3 tabular-nums text-muted">{clock(row.startedAt)}</td>
                <td className="py-3 text-right tabular-nums">{row.averagePrice ? fmt(row.averagePrice, 6) : "--"}</td>
                <td className="py-3 text-right tabular-nums">{row.margin ? fmt(row.margin) : "--"}</td>
                <td className="py-3 text-right text-[12px] leading-5">
                  {open ? (
                    <div className="flex flex-col items-end">
                      <span className="text-down">
                        {row.trailArmed
                          ? `止损 ${row.trailStopPrice ? fmt(row.trailStopPrice, 6) : "--"}`
                          : `止损 ${row.stopLossPrice ? fmt(row.stopLossPrice, 6) : "--"}`}
                      </span>
                      <span className="text-up">
                        {row.takeProfitPrice ? `止盈 ${fmt(row.takeProfitPrice, 6)}` : "止盈 --"}
                      </span>
                    </div>
                  ) : (
                    <>
                      {`${clock(row.closedAt)}${row.closeReason ? " · " : ""}`}
                      {row.closeReason ? (
                        <span className={row.closeReason === "exchange_forced_close" ? "text-down" : ""}>
                          {closeReasonLabel(row.closeReason)}
                        </span>
                      ) : null}
                    </>
                  )}
                </td>
                {holding ? (
                  <td className="py-3 pr-3">
                    {progress == null ? <span className="text-[12px] text-muted">--</span> : <TpLiqBar pct={progress} />}
                  </td>
                ) : null}
                <td className={`px-4 py-3 text-right font-medium tabular-nums ${pnlClass(pnl)}`}>
                  {open ? (pnl == null ? "--" : fmtMoney(pnl)) : fmtMoney(row.realizedPnl)}
                </td>
                {holding && onClose ? (
                  <td className="px-4 py-3 text-right">
                    <button
                      type="button"
                      disabled={closing || closeDisabled}
                      className={`h-8 rounded-full px-3 text-[12px] font-medium ${
                        closing || closeDisabled
                          ? "cursor-wait bg-warn/20 text-warn"
                          : "bg-down/15 text-down hover:bg-down/25"
                      }`}
                      onClick={() => onClose(row.instId)}
                    >
                      {closing ? "平仓中…" : "平仓"}
                    </button>
                  </td>
                ) : null}
              </tr>
            );
          })}
        </tbody>
      </table>
    </div>
    </>
  );
}

function FillTable({ rows }: { rows: Fill[] }) {
  if (rows.length === 0) {
    return <div className="px-4 py-12 text-center text-[13px] text-muted">暂无成交</div>;
  }
  return (
    <>
    <div className="divide-y divide-line/80 md:hidden">
      {rows.map((row) => (
        <article key={row.fillId} className="flex items-start justify-between gap-3 px-4 py-3">
          <div>
            <div className="font-medium">{symbolOf(row.instId)}</div>
            <div className="text-[11px] text-muted">{clock(row.time)}</div>
          </div>
          <div className="text-right text-[12px]">
            <div className={row.side === "buy" ? "text-up" : "text-down"}>
              {row.side === "buy" ? "买入" : "卖出"} {fmt(row.size, 4)}
            </div>
            <div className="tabular-nums text-muted">{fmt(row.price, 6)}</div>
            <div className="tabular-nums text-down">费 {fmt(row.fee, 4)}</div>
          </div>
        </article>
      ))}
    </div>
    <div className="hidden overflow-x-auto md:block">
      <table className="w-full min-w-[560px] text-[13px]">
        <thead className="text-[11px] text-muted">
          <tr>
            <th className="px-4 py-2 text-left font-medium">时间</th>
            <th className="py-2 text-left font-medium">合约</th>
            <th className="py-2 text-left font-medium">方向</th>
            <th className="py-2 text-right font-medium">价格</th>
            <th className="py-2 text-right font-medium">数量</th>
            <th className="px-4 py-2 text-right font-medium">手续费</th>
          </tr>
        </thead>
        <tbody>
          {rows.map((row) => (
            <tr key={row.fillId} className="border-t border-line/80 hover:bg-panel-2/80">
              <td className="px-4 py-2.5 tabular-nums text-muted">{clock(row.time)}</td>
              <td className="py-2.5 font-medium">{symbolOf(row.instId)}</td>
              <td className={row.side === "buy" ? "text-up" : "text-down"}>{row.side === "buy" ? "买入" : "卖出"}</td>
              <td className="py-2.5 text-right tabular-nums">{fmt(row.price, 6)}</td>
              <td className="py-2.5 text-right tabular-nums">{fmt(row.size, 4)}</td>
              <td className="px-4 py-2.5 text-right tabular-nums text-down">{fmt(row.fee, 4)}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
    </>
  );
}
