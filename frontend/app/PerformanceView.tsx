"use client";

import { useEffect, useMemo, useState } from "react";
import {
  Area,
  AreaChart,
  Bar,
  BarChart,
  CartesianGrid,
  Cell,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from "recharts";

const API = process.env.NEXT_PUBLIC_API_BASE || "http://127.0.0.1:8010";

type Daily = { date: string; pnl: number; trades: number; wins: number; equity: number };
type ScoreKey = "winRate" | "maxDrawdown" | "consistency" | "profitFactor" | "payoff" | "recovery";

type Perf = {
  timezone: string;
  initialEquity: number;
  currentEquity: number;
  netPnl: number;
  netPnlPct: number;
  winRate: number | null;
  profitFactor: number | null;
  payoff: number | null;
  avgWin: number;
  avgLoss: number;
  winCount: number;
  closedCount: number;
  maxDdPct: number;
  maxDdUsdt: number;
  recoveryFactor: number | null;
  avgHoldSec: number;
  consistency: number | null;
  scores: Record<string, number>;
  vsPrevDay: {
    netPnlPct: number | null;
    winRatePct: number | null;
    profitFactorPct: number | null;
    payoffPct: number | null;
    lastTradeDay?: string;
    prevTradeDay?: string;
  };
  curve: Array<{ t: string; equity: number; pnl: number; drawdown: number; drawdownPct: number }>;
  daily: Daily[];
  weekly: Array<{ year: number; week: number; pnl: number; days: number; trades: number }>;
  weekday: Array<{ dow: number; name: string; pnl: number; trades: number; wins: number }>;
  duration: Array<{ label: string; count: number; avgPnl: number; winRate: number | null }>;
  instruments: Array<{ symbol: string; pnl: number; trades: number; wins: number }>;
  sides: Array<{ side: string; pnl: number; trades: number; wins: number }>;
  reasons: Array<{ reason: string; label: string; pnl: number; trades: number; wins: number }>;
  insights: {
    mostActive: { name: string; trades: number } | null;
    mostProfitable: { name: string; pnl: number } | null;
    leastProfitable: { name: string; pnl: number } | null;
    direction: string | null;
  };
  recent: Array<{
    symbol: string;
    direction: string | null;
    pnl: number;
    closedAt: string;
    holdSec: number;
    reason: string | null;
  }>;
};

const SCORE_LABEL: { key: ScoreKey; label: string }[] = [
  { key: "winRate", label: "胜率" },
  { key: "maxDrawdown", label: "回撤" },
  { key: "consistency", label: "稳定" },
  { key: "profitFactor", label: "利润因子" },
  { key: "payoff", label: "盈亏比" },
  { key: "recovery", label: "恢复" },
];

function n(v: unknown): number {
  const x = Number(v);
  return Number.isFinite(x) ? x : 0;
}

function money(v: unknown, digits = 2): string {
  const x = Number(v);
  if (!Number.isFinite(x)) return "--";
  const sign = x > 0 ? "+" : "";
  return `${sign}${x.toLocaleString("en-US", { minimumFractionDigits: digits, maximumFractionDigits: digits })}`;
}

function pct(v: unknown, digits = 1): string {
  const x = Number(v);
  if (!Number.isFinite(x)) return "--";
  return `${x.toFixed(digits)}%`;
}

function tone(v: unknown): string {
  const x = Number(v);
  if (!Number.isFinite(x) || x === 0) return "text-muted";
  return x > 0 ? "text-up" : "text-down";
}

function holdLabel(sec: number): string {
  if (!Number.isFinite(sec) || sec <= 0) return "--";
  if (sec < 3600) return `${Math.round(sec / 60)}分`;
  const h = Math.floor(sec / 3600);
  const m = Math.round((sec % 3600) / 60);
  return m ? `${h}时${m}分` : `${h}时`;
}

function deltaLine(v: number | null | undefined): string | null {
  if (v == null || !Number.isFinite(v)) return null;
  const abs = Math.abs(v).toFixed(1);
  return v >= 0 ? `${abs}% 高于上一交易日` : `${abs}% 低于上一交易日`;
}

function monthCells(year: number, month: number, daily: Daily[], weekends: boolean) {
  const first = new Date(year, month, 1);
  const startDow = (first.getDay() + 6) % 7;
  const daysIn = new Date(year, month + 1, 0).getDate();
  const map = new Map(daily.map((row) => [row.date, row]));
  const cells: Array<{ date: string | null; day: number | null; row: Daily | null }> = [];
  for (let i = 0; i < startDow; i += 1) cells.push({ date: null, day: null, row: null });
  for (let d = 1; d <= daysIn; d += 1) {
    const date = `${year}-${String(month + 1).padStart(2, "0")}-${String(d).padStart(2, "0")}`;
    const dow = new Date(year, month, d).getDay();
    if (!weekends && (dow === 0 || dow === 6)) {
      cells.push({ date, day: d, row: null });
      continue;
    }
    cells.push({ date, day: d, row: map.get(date) || null });
  }
  return cells;
}

export default function PerformanceView({ profile }: { profile: string }) {
  const [perf, setPerf] = useState<Perf | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [curveMode, setCurveMode] = useState<"cum" | "day">("cum");
  const [showWeekends, setShowWeekends] = useState(true);
  const [breakMode, setBreakMode] = useState<"inst" | "reason" | "side">("inst");
  const now = new Date();
  const [month, setMonth] = useState({ y: now.getFullYear(), m: now.getMonth() });

  useEffect(() => {
    let ignore = false;
    async function load() {
      try {
        const response = await fetch(`${API}/api/v1/performance?profile=${profile}`);
        const body = await response.json().catch(() => ({}));
        if (!response.ok) throw new Error(typeof body?.detail === "string" ? body.detail : "请求失败");
        if (!ignore) {
          setPerf(body as Perf);
          setError(null);
        }
      } catch {
        if (!ignore) setError("表现数据拉不到。确认 API 已更新。");
      }
    }
    load();
    const id = setInterval(load, 15000);
    return () => {
      ignore = true;
      clearInterval(id);
    };
  }, [profile]);

  const cells = useMemo(
    () => (perf ? monthCells(month.y, month.m, perf.daily, showWeekends) : []),
    [perf, month, showWeekends],
  );

  const monthWeeks = useMemo(() => {
    if (!perf) return [];
    const prefix = `${month.y}-${String(month.m + 1).padStart(2, "0")}`;
    const inMonth = perf.daily.filter((row) => row.date.startsWith(prefix));
    const buckets = new Map<number, { pnl: number; days: number }>();
    for (const row of inMonth) {
      const week = Math.ceil(Number(row.date.slice(8, 10)) / 7);
      const cur = buckets.get(week) || { pnl: 0, days: 0 };
      cur.pnl += row.pnl;
      cur.days += 1;
      buckets.set(week, cur);
    }
    return [1, 2, 3, 4, 5, 6].map((week) => ({
      week,
      pnl: buckets.get(week)?.pnl || 0,
      days: buckets.get(week)?.days || 0,
    }));
  }, [perf, month]);

  const dayChart = useMemo(
    () => (perf?.daily || []).map((row) => ({ ...row, label: row.date.slice(5) })),
    [perf],
  );

  const breakRows = useMemo(() => {
    if (!perf) return [];
    if (breakMode === "reason") {
      return perf.reasons.map((row) => ({ name: row.label, pnl: row.pnl, trades: row.trades }));
    }
    if (breakMode === "side") {
      return perf.sides.map((row) => ({
        name: row.side === "short" ? "空" : "多",
        pnl: row.pnl,
        trades: row.trades,
      }));
    }
    return perf.instruments.map((row) => ({ name: row.symbol, pnl: row.pnl, trades: row.trades }));
  }, [perf, breakMode]);

  if (error) {
    return <div className="rounded-2xl border border-down/30 bg-down/10 px-4 py-3 text-[13px] text-down">{error}</div>;
  }
  if (!perf) {
    return <div className="rounded-2xl border border-line bg-panel px-5 py-10 text-center text-[13px] text-muted">加载表现…</div>;
  }

  const wr = perf.winRate == null ? null : perf.winRate * 100;
  const overall = Math.round(perf.scores.overall || 0);

  return (
    <div className="space-y-5">
      <section className="rounded-2xl border border-line bg-panel p-5 sm:p-6">
        <div className="flex items-start justify-between gap-3">
          <div>
            <div className="text-[13px] text-muted">综合分 · 港时日历</div>
            <div className="mt-1 text-[11px] text-muted">{perf.closedCount} 笔成交计入</div>
          </div>
          <div className="text-right">
            <div className="text-[40px] font-semibold leading-none tabular-nums">{overall}</div>
            <div className="mt-1 text-[11px] text-muted">/ 100</div>
          </div>
        </div>
        <div className="mt-6 flex h-44 items-end justify-between gap-1 sm:h-52 sm:gap-3">
          {SCORE_LABEL.map((item) => {
            const value = n(perf.scores[item.key]);
            return (
              <div key={item.key} className="flex min-w-0 flex-1 flex-col items-center">
                <div className="mb-1 text-[11px] tabular-nums text-text">{Math.round(value)}</div>
                <div className="flex h-32 w-full items-end justify-center sm:h-40">
                  <div
                    className="w-[42%] max-w-10 rounded-t-md bg-gradient-to-t from-[#2f6dff] to-[#9ec4ff] shadow-[0_0_18px_rgba(80,140,255,0.35)]"
                    style={{ height: `${Math.max(4, value)}%` }}
                  />
                </div>
                <div className="mt-2 text-center text-[10px] leading-tight text-muted sm:text-[11px]">{item.label}</div>
              </div>
            );
          })}
        </div>
      </section>

      <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
        <StatCard
          label="净盈亏"
          value={money(perf.netPnl)}
          toneClass={tone(perf.netPnl)}
          hint={deltaLine(perf.vsPrevDay.netPnlPct)}
          hintUp={(perf.vsPrevDay.netPnlPct || 0) >= 0}
        />
        <StatCard
          label="胜率"
          value={wr == null ? "--" : pct(wr)}
          ring={wr}
          hint={deltaLine(perf.vsPrevDay.winRatePct)}
          hintUp={(perf.vsPrevDay.winRatePct || 0) >= 0}
        />
        <StatCard
          label="利润因子"
          value={perf.profitFactor == null ? "∞" : n(perf.profitFactor).toFixed(2)}
          hint={deltaLine(perf.vsPrevDay.profitFactorPct)}
          hintUp={(perf.vsPrevDay.profitFactorPct || 0) >= 0}
        />
        <StatCard
          label="盈亏比"
          value={perf.payoff == null ? "∞" : n(perf.payoff).toFixed(2)}
          hint={deltaLine(perf.vsPrevDay.payoffPct)}
          hintUp={(perf.vsPrevDay.payoffPct || 0) >= 0}
        />
      </div>

      <section className="overflow-hidden rounded-2xl border border-line bg-panel">
        <div className="flex items-center justify-between gap-2 px-4 py-3">
          <h2 className="text-[15px] font-semibold">盈亏曲线</h2>
          <div className="flex rounded-full bg-panel-2 p-1">
            <button
              type="button"
              className={`h-7 rounded-full px-3 text-[12px] ${curveMode === "cum" ? "bg-line text-text" : "text-muted"}`}
              onClick={() => setCurveMode("cum")}
            >
              累计
            </button>
            <button
              type="button"
              className={`h-7 rounded-full px-3 text-[12px] ${curveMode === "day" ? "bg-line text-text" : "text-muted"}`}
              onClick={() => setCurveMode("day")}
            >
              按日
            </button>
          </div>
        </div>
        <div className="h-[220px] px-1 sm:h-[280px]">
          {curveMode === "cum" ? (
            <ResponsiveContainer width="100%" height="100%">
              <AreaChart data={perf.curve} margin={{ top: 8, right: 12, left: 0, bottom: 0 }}>
                <defs>
                  <linearGradient id="pnlFill" x1="0" y1="0" x2="0" y2="1">
                    <stop offset="0%" stopColor="#27c46a" stopOpacity={0.28} />
                    <stop offset="100%" stopColor="#27c46a" stopOpacity={0} />
                  </linearGradient>
                </defs>
                <CartesianGrid stroke="#2a2a30" vertical={false} />
                <XAxis dataKey="t" hide />
                <YAxis
                  orientation="right"
                  tick={{ fill: "#8d8d97", fontSize: 11 }}
                  width={56}
                  axisLine={false}
                  tickLine={false}
                />
                <Tooltip
                  contentStyle={{ background: "#161618", border: "1px solid #2a2a30", borderRadius: 12, fontSize: 12 }}
                  formatter={(value: number | string) => [money(value), "累计盈亏"]}
                />
                <Area type="monotone" dataKey="pnl" stroke="#27c46a" fill="url(#pnlFill)" strokeWidth={2} />
              </AreaChart>
            </ResponsiveContainer>
          ) : (
            <ResponsiveContainer width="100%" height="100%">
              <BarChart data={dayChart} margin={{ top: 8, right: 12, left: 0, bottom: 0 }}>
                <CartesianGrid stroke="#2a2a30" vertical={false} />
                <XAxis dataKey="label" tick={{ fill: "#8d8d97", fontSize: 11 }} axisLine={false} tickLine={false} />
                <YAxis orientation="right" tick={{ fill: "#8d8d97", fontSize: 11 }} width={56} axisLine={false} tickLine={false} />
                <Tooltip
                  contentStyle={{ background: "#161618", border: "1px solid #2a2a30", borderRadius: 12, fontSize: 12 }}
                  formatter={(value: number | string) => [money(value), "当日"]}
                />
                <Bar dataKey="pnl" radius={[4, 4, 0, 0]}>
                  {dayChart.map((row) => (
                    <Cell key={row.date} fill={row.pnl >= 0 ? "#27c46a" : "#e85d75"} />
                  ))}
                </Bar>
              </BarChart>
            </ResponsiveContainer>
          )}
        </div>
      </section>

      <section className="overflow-hidden rounded-2xl border border-line bg-panel">
        <div className="flex flex-col gap-3 px-4 py-3 sm:flex-row sm:items-center sm:justify-between">
          <h2 className="text-[15px] font-semibold">日历</h2>
          <div className="flex flex-wrap items-center gap-2">
            <button
              type="button"
              className="h-8 rounded-full bg-panel-2 px-3 text-[12px]"
              onClick={() =>
                setMonth((cur) => (cur.m === 0 ? { y: cur.y - 1, m: 11 } : { y: cur.y, m: cur.m - 1 }))
              }
            >
              ‹
            </button>
            <div className="text-[13px] tabular-nums">
              {month.y}年{month.m + 1}月
            </div>
            <button
              type="button"
              className="h-8 rounded-full bg-panel-2 px-3 text-[12px]"
              onClick={() =>
                setMonth((cur) => (cur.m === 11 ? { y: cur.y + 1, m: 0 } : { y: cur.y, m: cur.m + 1 }))
              }
            >
              ›
            </button>
            <button
              type="button"
              className="h-8 rounded-full bg-line px-3 text-[12px]"
              onClick={() => setMonth({ y: now.getFullYear(), m: now.getMonth() })}
            >
              本月
            </button>
            <label className="ml-1 flex items-center gap-1.5 text-[12px] text-muted">
              <input
                type="checkbox"
                checked={showWeekends}
                onChange={(event) => setShowWeekends(event.target.checked)}
              />
              周末
            </label>
          </div>
        </div>
        <div className="grid grid-cols-7 gap-px border-t border-line bg-line px-px pb-px">
          {["一", "二", "三", "四", "五", "六", "日"].map((name) => (
            <div key={name} className="bg-panel px-1 py-2 text-center text-[11px] text-muted">
              {name}
            </div>
          ))}
          {cells.map((cell, idx) => {
            const active = cell.row && cell.row.trades > 0;
            return (
              <div
                key={`${cell.date || "e"}-${idx}`}
                className={`min-h-[72px] bg-panel p-1.5 sm:min-h-[88px] sm:p-2 ${
                  active ? "outline outline-1 -outline-offset-1 outline-up/40" : ""
                }`}
              >
                <div className="text-[11px] text-muted">{cell.day || ""}</div>
                {active && cell.row ? (
                  <>
                    <div className={`mt-1 text-[12px] font-semibold tabular-nums sm:text-[13px] ${tone(cell.row.pnl)}`}>
                      {money(cell.row.pnl, 0)}
                    </div>
                    <div className="text-[10px] text-muted">{cell.row.trades} 笔</div>
                  </>
                ) : null}
              </div>
            );
          })}
        </div>
      </section>

      <section className="rounded-2xl border border-line bg-panel p-4">
        <h2 className="px-1 text-[15px] font-semibold">本月按周</h2>
        <div className="mt-3 grid grid-cols-2 gap-2 sm:grid-cols-3">
          {monthWeeks.map((row) => (
            <div key={row.week} className="rounded-2xl bg-panel-2 px-3 py-3">
              <div className="text-[11px] text-muted">第{row.week}周</div>
              <div className={`mt-1 text-[16px] font-semibold tabular-nums ${tone(row.pnl)}`}>{money(row.pnl)}</div>
              <div className="text-[11px] text-muted">{row.days} 个交易日</div>
            </div>
          ))}
        </div>
      </section>

      <section className="rounded-2xl border border-line bg-panel p-4">
        <h2 className="px-1 text-[15px] font-semibold">交易洞察</h2>
        <div className="mt-3 grid grid-cols-2 gap-2">
          <Insight label="最活跃" value={perf.insights.mostActive?.name || "--"} hint={perf.insights.mostActive ? `${perf.insights.mostActive.trades} 笔` : undefined} />
          <Insight
            label="最赚钱"
            value={perf.insights.mostProfitable?.name || "--"}
            hint={perf.insights.mostProfitable ? money(perf.insights.mostProfitable.pnl) : undefined}
            valueClass={tone(perf.insights.mostProfitable?.pnl)}
          />
          <Insight
            label="最亏"
            value={perf.insights.leastProfitable?.name || "--"}
            hint={perf.insights.leastProfitable ? money(perf.insights.leastProfitable.pnl) : undefined}
            valueClass={tone(perf.insights.leastProfitable?.pnl)}
          />
          <Insight label="方向" value={perf.insights.direction === "long" ? "多" : perf.insights.direction === "short" ? "空" : "--"} />
        </div>
      </section>

      <section className="overflow-hidden rounded-2xl border border-line bg-panel">
        <div className="px-4 py-3 text-[15px] font-semibold">回撤曲线</div>
        <div className="h-[200px] px-1 sm:h-[240px]">
          <ResponsiveContainer width="100%" height="100%">
            <AreaChart data={perf.curve} margin={{ top: 8, right: 12, left: 0, bottom: 0 }}>
              <defs>
                <linearGradient id="ddFill" x1="0" y1="0" x2="0" y2="1">
                  <stop offset="0%" stopColor="#e85d75" stopOpacity={0.28} />
                  <stop offset="100%" stopColor="#e85d75" stopOpacity={0} />
                </linearGradient>
              </defs>
              <CartesianGrid stroke="#2a2a30" vertical={false} />
              <XAxis dataKey="t" hide />
              <YAxis orientation="right" tick={{ fill: "#8d8d97", fontSize: 11 }} width={56} axisLine={false} tickLine={false} />
              <Tooltip
                contentStyle={{ background: "#161618", border: "1px solid #2a2a30", borderRadius: 12, fontSize: 12 }}
                formatter={(value: number | string) => [money(value), "回撤"]}
              />
              <Area type="monotone" dataKey="drawdown" stroke="#e85d75" fill="url(#ddFill)" strokeWidth={2} />
            </AreaChart>
          </ResponsiveContainer>
        </div>
        <div className="grid grid-cols-3 gap-2 border-t border-line px-4 py-3 text-center">
          <div>
            <div className="text-[11px] text-muted">均盈</div>
            <div className="text-[14px] font-semibold tabular-nums text-up">{money(perf.avgWin)}</div>
          </div>
          <div>
            <div className="text-[11px] text-muted">均亏</div>
            <div className="text-[14px] font-semibold tabular-nums text-down">{money(-Math.abs(perf.avgLoss))}</div>
          </div>
          <div>
            <div className="text-[11px] text-muted">平均持仓</div>
            <div className="text-[14px] font-semibold tabular-nums">{holdLabel(perf.avgHoldSec)}</div>
          </div>
        </div>
      </section>

      <section className="overflow-hidden rounded-2xl border border-line bg-panel">
        <div className="px-4 py-3 text-[15px] font-semibold">持仓时长</div>
        <div className="space-y-2 px-4 pb-4">
          {perf.duration.map((row) => {
            const max = Math.max(1, ...perf.duration.map((item) => item.count));
            return (
              <div key={row.label} className="grid grid-cols-[72px_1fr_52px] items-center gap-2 text-[12px] sm:grid-cols-[88px_1fr_64px]">
                <div className="text-muted">{row.label}</div>
                <div className="h-2 overflow-hidden rounded-full bg-panel-2">
                  <div
                    className={`h-full rounded-full ${row.avgPnl >= 0 ? "bg-up" : "bg-down"}`}
                    style={{ width: `${(row.count / max) * 100}%` }}
                  />
                </div>
                <div className="text-right tabular-nums text-muted">{row.count}</div>
              </div>
            );
          })}
        </div>
      </section>

      <section className="overflow-hidden rounded-2xl border border-line bg-panel">
        <div className="flex items-center justify-between gap-2 px-4 py-3">
          <h2 className="text-[15px] font-semibold">盈亏拆分</h2>
          <div className="flex rounded-full bg-panel-2 p-1">
            {(
              [
                ["inst", "品种"],
                ["reason", "原因"],
                ["side", "方向"],
              ] as const
            ).map(([id, label]) => (
              <button
                key={id}
                type="button"
                className={`h-7 rounded-full px-3 text-[12px] ${breakMode === id ? "bg-line text-text" : "text-muted"}`}
                onClick={() => setBreakMode(id)}
              >
                {label}
              </button>
            ))}
          </div>
        </div>
        <div className="h-[240px] px-1 sm:h-[280px]">
          <ResponsiveContainer width="100%" height="100%">
            <BarChart data={breakRows} layout="vertical" margin={{ top: 8, right: 12, left: 8, bottom: 0 }}>
              <CartesianGrid stroke="#2a2a30" horizontal={false} />
              <XAxis type="number" tick={{ fill: "#8d8d97", fontSize: 11 }} axisLine={false} tickLine={false} />
              <YAxis type="category" dataKey="name" tick={{ fill: "#8d8d97", fontSize: 11 }} width={56} axisLine={false} tickLine={false} />
              <Tooltip
                contentStyle={{ background: "#161618", border: "1px solid #2a2a30", borderRadius: 12, fontSize: 12 }}
                formatter={(value: number | string) => [money(value), "盈亏"]}
              />
              <Bar dataKey="pnl" radius={[0, 4, 4, 0]}>
                {breakRows.map((row) => (
                  <Cell key={row.name} fill={row.pnl >= 0 ? "#27c46a" : "#e85d75"} />
                ))}
              </Bar>
            </BarChart>
          </ResponsiveContainer>
        </div>
      </section>

      <section className="overflow-hidden rounded-2xl border border-line bg-panel">
        <div className="px-4 py-3 text-[15px] font-semibold">最近成交</div>
        {perf.recent.length === 0 ? (
          <div className="px-4 pb-6 text-[13px] text-muted">暂无成交</div>
        ) : (
          <div className="divide-y divide-line/80">
            {perf.recent.slice(0, 20).map((row, idx) => (
              <div key={`${row.closedAt}-${idx}`} className="flex items-center justify-between gap-3 px-4 py-2.5">
                <div>
                  <div className="text-[13px] font-medium">
                    {row.symbol}
                    <span className="ml-2 text-[11px] text-muted">{row.direction === "long" ? "多" : "空"}</span>
                  </div>
                  <div className="text-[11px] text-muted">{holdLabel(row.holdSec)}</div>
                </div>
                <div className={`text-[13px] font-semibold tabular-nums ${tone(row.pnl)}`}>{money(row.pnl)}</div>
              </div>
            ))}
          </div>
        )}
      </section>
    </div>
  );
}

function StatCard({
  label,
  value,
  hint,
  hintUp,
  toneClass,
  ring,
}: {
  label: string;
  value: string;
  hint?: string | null;
  hintUp?: boolean;
  toneClass?: string;
  ring?: number | null;
}) {
  return (
    <div className="rounded-2xl border border-line bg-panel p-4">
      <div className="flex items-start justify-between">
        <div className="text-[13px] text-muted">{label}</div>
        {ring == null ? null : <Ring value={ring} />}
      </div>
      <div className={`mt-2 text-[28px] font-semibold leading-none tabular-nums ${toneClass || "text-text"}`}>{value}</div>
      {hint ? <div className={`mt-2 text-[12px] ${hintUp ? "text-up" : "text-down"}`}>{hint}</div> : null}
    </div>
  );
}

function Ring({ value }: { value: number }) {
  const r = 14;
  const c = 2 * Math.PI * r;
  const clamped = Math.max(0, Math.min(100, value));
  const dash = (clamped / 100) * c;
  return (
    <svg width="36" height="36" viewBox="0 0 36 36" aria-hidden>
      <circle cx="18" cy="18" r={r} fill="none" stroke="#2a2a30" strokeWidth="4" />
      <circle
        cx="18"
        cy="18"
        r={r}
        fill="none"
        stroke="#27c46a"
        strokeWidth="4"
        strokeDasharray={`${dash} ${c - dash}`}
        strokeLinecap="round"
        transform="rotate(-90 18 18)"
      />
    </svg>
  );
}

function Insight({
  label,
  value,
  hint,
  valueClass,
}: {
  label: string;
  value: string;
  hint?: string;
  valueClass?: string;
}) {
  return (
    <div className="rounded-2xl bg-panel-2 px-3 py-3">
      <div className="text-[11px] text-muted">{label}</div>
      <div className={`mt-1 text-[16px] font-semibold ${valueClass || "text-text"}`}>{value}</div>
      {hint ? <div className={`text-[12px] tabular-nums ${valueClass || "text-muted"}`}>{hint}</div> : null}
    </div>
  );
}
