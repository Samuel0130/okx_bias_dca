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

const API = process.env.NEXT_PUBLIC_API_BASE || "http://localhost:8000";

type ProfileId = "ribbon" | "mid50" | "h2l2" | "mid50_all";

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

function fmtVol(value: unknown): string {
  const n = Number(value);
  if (!Number.isFinite(n)) return "--";
  if (n >= 1e8) return `${fmt(n / 1e8, 2)}亿`;
  if (n >= 1e4) return `${fmt(n / 1e4, 1)}万`;
  return fmt(n, 0);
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

const PROFILE_META: Record<ProfileId, { name: string; hint: string }> = {
  ribbon: { name: "ALMA趋势带", hint: "BTC/ETH · 2h · 双向 · 锁1R / 止盈2R" },
  mid50: { name: "50%限价", hint: "4币 · 2h · 只做多 · 3R / 1.5×止损" },
  h2l2: { name: "H2/L2", hint: "4币 · 2h · 只做多 · 1R / 2×止损" },
  mid50_all: { name: "50%限价六币", hint: "6币 · 2h · 双向 · 3R / 1.5×止损" },
};

const STRUCTURE_PROFILES = new Set<ProfileId>([
  "ribbon",
  "h2l2",
  "mid50",
  "mid50_all",
]);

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

const PROFILE_ORDER: ProfileId[] = ["ribbon"];

export default function Page() {
  const [data, setData] = useState<Dashboard | null>(null);
  const [fills, setFills] = useState<Fill[]>([]);
  const [equity, setEquity] = useState<Array<{ time: string; equity: string }>>([]);
  const [cycles, setCycles] = useState<Cycle[]>([]);
  const [error, setError] = useState<string | null>(null);
  const [profile, setProfile] = useState<ProfileId>("ribbon");
  const [closingInstIds, setClosingInstIds] = useState<string[]>([]);
  const [closeMessage, setCloseMessage] = useState<string | null>(null);
  const [bookTab, setBookTab] = useState<"open" | "closed" | "filled" | "fills">("open");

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

  const runtime = useMemo(() => {
    const start = parseUtc(data?.banner.startedAt);
    if (!start) return "未开始";
    const hours = (Date.now() - start.getTime()) / 3600000;
    if (!Number.isFinite(hours) || hours < 0) return "0.00h";
    return `${hours.toFixed(2)}h`;
  }, [data]);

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
  const chartColor = chartUp ? "#2ebd85" : "#f6465d";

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
        `${API}/api/v1/control/flatten/${encodeURIComponent(instId)}`,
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
  const isStructure = STRUCTURE_PROFILES.has(profile) || data?.banner.listMode === "universe";
  const limit = data?.banner.rankingLimit || 3;
  const holdLimit = data?.banner.rankingHoldLimit || 10;
  const activeMeta = profiles.find((p) => p.id === profile);
  const profileName = activeMeta?.label || PROFILE_META[profile].name;
  const profileHint = activeMeta?.subtitle || PROFILE_META[profile].hint;

  return (
    <main className="min-h-screen bg-ink">
      <header className="sticky top-0 z-20 border-b border-line bg-[#0b0e11]/95 backdrop-blur">
        <div className="flex h-12 items-center justify-between gap-4 px-4">
          <div className="flex min-w-0 items-center gap-3">
            <div className="flex h-6 w-6 items-center justify-center rounded-sm bg-warn text-[11px] font-semibold text-ink">
              OX
            </div>
            <div className="min-w-0">
              <div className="flex items-baseline gap-2">
                <span className="text-[15px] font-semibold tracking-wide">OKX</span>
                <span className="text-[13px] text-muted">{isStructure ? "结构策略" : "涨幅榜 DCA"}</span>
              </div>
            </div>
            <span className="hidden rounded-sm border border-warn/40 bg-warn/10 px-1.5 py-0.5 text-[11px] font-medium text-warn sm:inline">
              模拟盘
            </span>
            <span className="hidden text-[12px] text-muted lg:inline">
              {isStructure
                ? `${data?.banner.timeframe || "2h"} · ${limit || 6}个币 · ${data?.banner.leverage || 10}x`
                : `${data?.banner.timeframe || "15m"} · 前${limit}开仓 · 前${holdLimit}持仓 · ${data?.banner.leverage || 10}x`}
            </span>
          </div>
          <div className="flex items-center gap-2">
            <StatusDot on={Boolean(data?.banner.wsConnected)} label={data?.banner.wsConnected ? "WS 已连接" : "WS 断开"} />
            <StatusDot on={Boolean(data?.banner.strategyReady)} label={data?.banner.strategyReady ? "对账就绪" : "对账中"} />
            <span className="hidden text-[11px] text-muted md:inline">扫描 {clock(data?.banner.lastScanAt)}</span>
            <span className="hidden text-[11px] text-muted xl:inline">运行 {runtime}</span>
            <button
              className="h-7 rounded-sm border border-line bg-panel-2 px-2.5 text-[12px] text-text hover:border-muted"
              onClick={() =>
                postControl(
                  `/api/v1/control/stop-new-entries?enabled=${data?.control.stopNewEntries ? "false" : "true"}`,
                )
              }
            >
              {data?.control.stopNewEntries ? "恢复开仓" : "停止新增"}
            </button>
            <button
              className={`h-7 rounded-sm px-2.5 text-[12px] font-medium ${
                data?.control.pauseAll
                  ? "bg-up text-ink"
                  : "border border-down/50 bg-down/10 text-down"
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

      {error ? (
        <div className="mx-4 mt-3 border border-down/40 bg-down/10 px-3 py-2 text-[13px] text-down">{error}</div>
      ) : null}
      {data?.banner.lastError ? (
        <div className="mx-4 mt-3 border border-down/40 bg-down/10 px-3 py-2 text-[12px] text-down">{data.banner.lastError}</div>
      ) : null}
      {closeMessage ? (
        <div className="mx-4 mt-3 border border-warn/40 bg-warn/10 px-3 py-2 text-[12px] text-warn">{closeMessage}</div>
      ) : null}

      <div className="space-y-3 px-4 py-3">
        <nav className="flex gap-1 overflow-x-auto border-b border-line">
          {profiles.map((card) => {
            const id = card.id as ProfileId;
            const active = profile === id;
            return (
              <button
                key={card.id}
                type="button"
                onClick={() => setProfile(id)}
                className={`-mb-px flex min-w-[92px] flex-1 items-end justify-between gap-2 border-b-2 px-2 py-2 text-left transition ${
                  active ? "border-warn text-text" : "border-transparent text-muted hover:text-text"
                }`}
              >
                <div>
                  <div className="flex items-center gap-2">
                    <span className="text-[14px] font-medium">{card.label}</span>
                    {card.openPositions > 0 ? (
                      <span className="rounded-sm bg-up/15 px-1 text-[10px] text-up">{card.openPositions}</span>
                    ) : null}
                  </div>
                  <div className={`mt-0.5 font-mono text-[13px] ${pnlClass(card.pnlAmount)}`}>
                    {Number(card.pnlAmount) >= 0 ? "+" : ""}
                    {fmt(card.pnlAmount)} {fmtPct(card.pnlPct)}
                  </div>
                  <div className="mt-0.5 text-[11px] text-muted">
                    {card.closedCount
                      ? `胜率 ${fmt(Number(card.winRate) * 100, 1)}% · ${card.winCount}/${card.closedCount}`
                      : "胜率 --"}
                  </div>
                </div>
              </button>
            );
          })}
        </nav>

        {ledger ? (
          <section className="grid grid-cols-2 gap-px overflow-hidden border border-line bg-line sm:grid-cols-4 xl:grid-cols-8">
            <Kpi label="权益" value={`${fmt(ledger.currentEquity)}`} hint={`${fmt(data?.banner.ledgerInitial, 0)} 本金`} />
            <Kpi
              label="总盈亏"
              value={`${Number(ledger.pnlAmount) >= 0 ? "+" : ""}${fmt(ledger.pnlAmount)}`}
              hint={fmtPct(ledger.pnlPct)}
              tone={pnlTone(ledger.pnlAmount)}
            />
            <Kpi label="已实现" value={fmtMoney(ledger.realizedPnl)} tone={pnlTone(ledger.realizedPnl)} />
            <Kpi label="浮动盈亏" value={fmtMoney(ledger.unrealizedPnl)} tone={pnlTone(ledger.unrealizedPnl)} />
            <Kpi label="手续费" value={fmtCost(ledger.totalFee)} tone="down" />
            <Kpi label="资金费" value={fmt(ledger.funding)} tone={pnlTone(ledger.funding)} />
            <Kpi
              label="胜率"
              value={
                ledger.closedCount
                  ? `${fmt(Number(ledger.winRate) * 100, 1)}%`
                  : "--"
              }
              hint={
                ledger.closedCount
                  ? `成功开仓 ${ledger.winCount}/${ledger.closedCount}`
                  : "暂无成功开仓"
              }
            />
            <Kpi
              label="保证金"
              value={fmt(ledger.usedMargin)}
              hint={`名义 ${fmt(ledger.positionNotional, 0)} · 仓 ${ledger.openPositions}`}
            />
          </section>
        ) : (
          <section className="border border-line bg-panel px-4 py-6 text-[13px] text-muted">账本尚未创建，等待第一次扫描。</section>
        )}

        <p className="text-[11px] leading-5 text-muted">
          {isStructure ? (
            <>
              {profileHint}。按各策略配置的 2h 收盘信号确认，持仓不按时间强平；同一币反向信号先平再开。
            </>
          ) : (
            <>
              {profileHint}。只对前 {limit} 名开新仓，掉出前 {holdLimit} 市价收手；TEST 币不交易。
              相对均价回撤 {data?.banner.avgDrawdownPct || "3.00"}% 止损。
              {data?.banner.trailEnabled === false || (data?.banner.trailMinLevels && data.banner.trailMinLevels > 10)
                ? " 止盈即平，不做移动止损。"
                : ` 净利达标后移动止损 ${data?.banner.trailPct || "1.50"}%。`}
            </>
          )}
        </p>

        <section className="grid grid-cols-1 gap-3 xl:grid-cols-12">
          <Panel
            className="xl:col-span-7"
            title={`${profileName} · 收益曲线`}
            extra={
              <span className={`font-mono text-[15px] font-medium ${pnlClass(data?.ledger?.pnlAmount)}`}>
                {fmtMoney(data?.ledger?.pnlAmount)}
              </span>
            }
          >
            <div className="h-[280px]">
              <ResponsiveContainer width="100%" height="100%">
                <AreaChart data={chart} margin={{ top: 8, right: 8, left: 0, bottom: 0 }}>
                  <defs>
                    <linearGradient id="eqFill" x1="0" y1="0" x2="0" y2="1">
                      <stop offset="0%" stopColor={chartColor} stopOpacity={0.22} />
                      <stop offset="100%" stopColor={chartColor} stopOpacity={0} />
                    </linearGradient>
                  </defs>
                  <CartesianGrid stroke="#1e2329" vertical={false} />
                  <XAxis dataKey="time" tick={{ fill: "#848e9c", fontSize: 11 }} minTickGap={32} axisLine={false} tickLine={false} />
                  <YAxis
                    orientation="right"
                    tick={{ fill: "#848e9c", fontSize: 11 }}
                    tickFormatter={(v) => `${Number(v).toFixed(2)}%`}
                    width={54}
                    domain={["auto", "auto"]}
                    axisLine={false}
                    tickLine={false}
                  />
                  <Tooltip
                    contentStyle={{
                      background: "#12161c",
                      border: "1px solid #2b3139",
                      borderRadius: 2,
                      fontSize: 12,
                    }}
                    formatter={(value: number | string) => [`${fmt(value, 3)}%`, "收益率"]}
                  />
                  <Area type="monotone" dataKey="pct" stroke={chartColor} fill="url(#eqFill)" strokeWidth={1.6} name="收益率" />
                </AreaChart>
              </ResponsiveContainer>
            </div>
            <div className="border-t border-line px-3 py-1.5 text-[11px] text-muted">
              {chart.length
                ? `${chart[0].time} → ${chart[chart.length - 1].time} · 15m 采样 · ${chart.length} 点`
                : "等待本轮权益采样"}
            </div>
          </Panel>

          <Panel
            className="xl:col-span-5"
            title={isStructure ? "交易品种" : "24h 涨幅榜"}
            extra={
              <span className="text-[11px] text-muted">
                {isStructure ? `${limit || 6} 币固定池` : `绿=可开 · 前${limit}`}
              </span>
            }
          >
            <div className="max-h-[316px] overflow-auto">
              <table className="w-full text-[12px]">
                <thead className="sticky top-0 bg-panel text-[11px] text-muted">
                  <tr>
                    <th className="px-3 py-2 text-left font-normal">#</th>
                    <th className="py-2 text-left font-normal">合约</th>
                    <th className="py-2 text-right font-normal">最新价</th>
                    <th className="py-2 text-right font-normal">24h</th>
                    <th className="py-2 text-right font-normal">成交额</th>
                    <th className="px-3 py-2 text-right font-normal">状态</th>
                  </tr>
                </thead>
                <tbody>
                  {(data?.ranking || []).length === 0 ? (
                    <tr>
                      <td className="px-3 py-8 text-muted" colSpan={6}>
                        {isStructure ? "等待品种列表" : "等待扫描"}
                      </td>
                    </tr>
                  ) : (
                    (data?.ranking || []).map((row) => {
                      const blocked = Boolean(row.liquidated);
                      const entry = !blocked && (isStructure || row.selected === true);
                      const chg = num(row.change24h);
                      return (
                        <tr
                          key={row.instId}
                          className={`border-t border-line/70 hover:bg-panel-2 ${entry ? "" : "opacity-70"}`}
                        >
                          <td className="px-3 py-1.5 font-mono text-muted">{row.rank}</td>
                          <td className="py-1.5">
                            <div className="font-medium">{symbolOf(row.instId)}</div>
                            <div className="text-[10px] text-muted">USDT 永续</div>
                          </td>
                          <td className="py-1.5 text-right font-mono">{row.last ? fmt(row.last, 6) : "--"}</td>
                          <td className={`py-1.5 text-right font-mono ${row.change24h === "" ? "text-muted" : chg >= 0 ? "text-up" : "text-down"}`}>
                            {row.change24h === "" ? "--" : fmtPct(row.change24h)}
                          </td>
                          <td className="py-1.5 text-right font-mono text-muted">{row.quoteVolumeEst ? fmtVol(row.quoteVolumeEst) : "--"}</td>
                          <td className="px-3 py-1.5 text-right">
                            {blocked ? (
                              <Tag tone="down">已强平</Tag>
                            ) : entry ? (
                              <Tag tone="up">{row.hasPosition ? statusLabel(row.status) : "可开"}</Tag>
                            ) : row.hasPosition ? (
                              <Tag>{statusLabel(row.status)}</Tag>
                            ) : (
                              <span className="text-muted">观察</span>
                            )}
                          </td>
                        </tr>
                      );
                    })
                  )}
                </tbody>
              </table>
            </div>
          </Panel>
        </section>

        <Panel
          title="仓位与成交"
          extra={
            <div className="flex gap-1">
              {(
                [
                  ["open", `持仓 ${openCycles.length}`],
                  ["closed", `历史 ${closedCycles.length}`],
                  ["filled", `成功成交 ${successfulClosed.length}${
                    ledger?.closedCount
                      ? ` · 胜率 ${fmt(Number(ledger.winRate) * 100, 1)}%`
                      : ""
                  }`],
                  ["fills", `成交明细 ${fills.length}`],
                ] as const
              ).map(([id, label]) => (
                <button
                  key={id}
                  type="button"
                  onClick={() => setBookTab(id)}
                  className={`h-7 rounded-sm px-2.5 text-[12px] ${
                    bookTab === id ? "bg-panel-2 text-text" : "text-muted hover:text-text"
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
      </div>
    </main>
  );
}

function StatusDot({ on, label }: { on: boolean; label: string }) {
  return (
    <span className="inline-flex items-center gap-1.5 text-[11px] text-muted">
      <span className={`h-1.5 w-1.5 rounded-full ${on ? "bg-up" : "bg-down"}`} />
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
    <section className={`border border-line bg-panel ${className}`}>
      <div className="flex h-10 items-center justify-between border-b border-line px-3">
        <h2 className="text-[13px] font-medium">{title}</h2>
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
    <div className="bg-panel px-3 py-2.5">
      <div className="text-[11px] text-muted">{label}</div>
      <div className={`mt-0.5 font-mono text-[15px] font-medium ${color}`}>{value}</div>
      {hint ? <div className={`mt-0.5 text-[11px] ${color === "text-text" ? "text-muted" : color}`}>{hint}</div> : null}
    </div>
  );
}

function Tag({ children, tone }: { children: ReactNode; tone?: "up" | "down" }) {
  const cls =
    tone === "up"
      ? "bg-up/15 text-up"
      : tone === "down"
        ? "bg-down/15 text-down"
        : "bg-white/5 text-muted";
  return <span className={`inline-block rounded-sm px-1.5 py-0.5 text-[10px] ${cls}`}>{children}</span>;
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
      <div className="px-3 py-10 text-center text-[13px] text-muted">
        {emptyHint || (holding ? "暂无持仓" : "暂无平仓记录")}
      </div>
    );
  }
  return (
    <div className="overflow-x-auto">
      <table className="w-full text-[12px]">
        <thead className="text-[11px] text-muted">
          <tr>
            <th className="px-3 py-2 text-left font-normal">合约</th>
            <th className="py-2 text-left font-normal">开仓</th>
            <th className="py-2 text-right font-normal">均价</th>
            <th className="py-2 text-right font-normal">保证金</th>
            <th className="py-2 text-right font-normal">{holding ? "保护" : "平仓"}</th>
            <th className="px-3 py-2 text-right font-normal">{holding ? "浮动" : "已实现"}</th>
            {holding && onClose ? <th className="px-3 py-2 text-right font-normal">操作</th> : null}
          </tr>
        </thead>
        <tbody>
          {rows.map((row) => {
            const last = lastByInst.get(row.instId);
            const open = row.status !== "CLOSED";
            const pnl = open ? floatingUsdt(row, last) : num(row.realizedPnl);
            const closing = closingInstIds.includes(row.instId);
            return (
              <tr key={row.id} className="border-t border-line/70 hover:bg-panel-2">
                <td className="px-3 py-2">
                  <div className="font-medium">{symbolOf(row.instId)}</div>
                  <div className="text-[10px] text-muted">
                    {signalKindLabel(row.signalKind) || statusLabel(row.status)}
                    {row.currentLevel ? ` · ${row.currentLevel}档` : ""}
                  </div>
                </td>
                <td className="py-2 font-mono text-muted">{clock(row.startedAt)}</td>
                <td className="py-2 text-right font-mono">{row.averagePrice ? fmt(row.averagePrice, 6) : "--"}</td>
                <td className="py-2 text-right font-mono">{row.margin ? fmt(row.margin) : "--"}</td>
                <td className="py-2 text-right text-muted">
                  {open
                    ? row.trailArmed
                      ? `移动止损 ${row.trailStopPrice ? fmt(row.trailStopPrice, 6) : ""}`.trim()
                      : statusLabel(row.status)
                    : `${clock(row.closedAt)}${row.closeReason ? ` · ` : ""}`}
                  {!open && row.closeReason ? (
                    <span className={row.closeReason === "exchange_forced_close" ? "text-down" : ""}>
                      {closeReasonLabel(row.closeReason)}
                    </span>
                  ) : null}
                </td>
                <td className={`px-3 py-2 text-right font-mono ${pnlClass(pnl)}`}>
                  {open ? (pnl == null ? "--" : fmtMoney(pnl)) : fmtMoney(row.realizedPnl)}
                </td>
                {holding && onClose ? (
                  <td className="px-3 py-2 text-right">
                    <button
                      type="button"
                      disabled={closing || closeDisabled}
                      className={`h-7 rounded-sm px-2.5 text-[12px] font-medium ${
                        closing || closeDisabled
                          ? "cursor-wait bg-warn/20 text-warn"
                          : "border border-warn/60 bg-warn/10 text-warn hover:bg-warn/20"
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
  );
}

function FillTable({ rows }: { rows: Fill[] }) {
  if (rows.length === 0) {
    return <div className="px-3 py-10 text-center text-[13px] text-muted">暂无成交</div>;
  }
  return (
    <div className="overflow-x-auto">
      <table className="w-full text-[12px]">
        <thead className="text-[11px] text-muted">
          <tr>
            <th className="px-3 py-2 text-left font-normal">时间</th>
            <th className="py-2 text-left font-normal">合约</th>
            <th className="py-2 text-left font-normal">方向</th>
            <th className="py-2 text-right font-normal">价格</th>
            <th className="py-2 text-right font-normal">数量</th>
            <th className="px-3 py-2 text-right font-normal">手续费</th>
          </tr>
        </thead>
        <tbody>
          {rows.map((row) => (
            <tr key={row.fillId} className="border-t border-line/70 hover:bg-panel-2">
              <td className="px-3 py-1.5 font-mono text-muted">{clock(row.time)}</td>
              <td className="py-1.5 font-medium">{symbolOf(row.instId)}</td>
              <td className={row.side === "buy" ? "text-up" : "text-down"}>{row.side === "buy" ? "买入" : "卖出"}</td>
              <td className="py-1.5 text-right font-mono">{fmt(row.price, 6)}</td>
              <td className="py-1.5 text-right font-mono">{fmt(row.size, 4)}</td>
              <td className="px-3 py-1.5 text-right font-mono text-down">{fmt(row.fee, 4)}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}
