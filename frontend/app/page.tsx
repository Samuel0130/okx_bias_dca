"use client";

import { useEffect, useMemo, useState } from "react";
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

type Dashboard = {
  banner: {
    title: string;
    timeframe: string;
    rankingLimit: number;
    rankingHoldLimit?: number;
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
  control: { stopNewEntries: boolean; pauseAll: boolean };
  profiles?: Array<{
    id: string;
    label: string;
    title: string;
    subtitle: string;
    currentEquity: string;
    pnlAmount: string;
    pnlPct: string;
    openPositions: number;
  }>;
};

type Cycle = {
  id: string;
  shortId: string;
  instId: string;
  status: string;
  entryRank: number | null;
  anchorPrice: string;
  averagePrice: string | null;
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
};

function num(value: unknown): number {
  const n = Number(value);
  return Number.isFinite(n) ? n : 0;
}

function fmt(value: unknown, digits = 2): string {
  const n = Number(value);
  if (!Number.isFinite(n)) return "-";
  return n.toLocaleString("en-US", {
    minimumFractionDigits: digits,
    maximumFractionDigits: digits,
  });
}

function fmtPct(value: unknown, digits = 2): string {
  const n = Number(value);
  if (!Number.isFinite(n)) return "-";
  const sign = n > 0 ? "+" : "";
  return `${sign}${fmt(n, digits)}%`;
}

function symbolOf(instId: string): string {
  return instId.replace("-USDT-SWAP", "");
}

function closeReasonLabel(reason: string | null | undefined): string {
  if (!reason) return "";
  const map: Record<string, string> = {
    dropped_from_ranking: "掉出前十",
    trail_stop: "移动止损",
    stop_loss: "止损",
    time_stop: "时间止损",
    exchange_forced_close: "强平",
    exchange_rejected: "拒单",
    reconcile_qty: "对账平仓",
  };
  return map[reason] || reason;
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

function pnlClass(value: unknown): string {
  const n = Number(value);
  if (!Number.isFinite(n) || n === 0) return "text-slate-200";
  return n > 0 ? "text-accent" : "text-danger";
}

function fmtCost(value: unknown, digits = 2): string {
  const n = Number(value);
  if (!Number.isFinite(n)) return "-";
  if (n === 0) return fmt(0, digits);
  return fmt(-Math.abs(n), digits);
}

function costClass(value: unknown): string {
  const n = Number(value);
  if (!Number.isFinite(n) || n === 0) return "text-slate-200";
  return "text-danger";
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
  if (!d) return "-";
  const mm = String(d.getMonth() + 1).padStart(2, "0");
  const dd = String(d.getDate()).padStart(2, "0");
  const hh = String(d.getHours()).padStart(2, "0");
  const mi = String(d.getMinutes()).padStart(2, "0");
  return `${mm}-${dd} ${hh}:${mi}`;
}

export default function Page() {
  const [data, setData] = useState<Dashboard | null>(null);
  const [fills, setFills] = useState<any[]>([]);
  const [equity, setEquity] = useState<any[]>([]);
  const [cycles, setCycles] = useState<Cycle[]>([]);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [profile, setProfile] = useState<"short" | "wave" | "pullback">("short");

  async function reload() {
    try {
      const q = `profile=${profile}`;
      const [d, f, e, c] = await Promise.all([
        fetch(`${API}/api/v1/dashboard?${q}`).then((r) => r.json()),
        fetch(`${API}/api/v1/fills?${q}`).then((r) => r.json()),
        fetch(`${API}/api/v1/equity?${q}`).then((r) => r.json()),
        fetch(`${API}/api/v1/cycles?${q}`).then((r) => r.json()),
      ]);
      setData(d);
      setFills(f.items || []);
      setEquity(e.items || []);
      setCycles(c.items || []);
      setError(null);
    } catch {
      setError("无法连接后端。请确认模拟盘 API 服务已启动。");
    }
  }

  useEffect(() => {
    reload();
    const id = setInterval(reload, 5000);
    return () => clearInterval(id);
  }, [profile]);

  const runtime = useMemo(() => {
    const start = parseUtc(data?.banner.startedAt);
    if (!start) return "未开始";
    const hours = (Date.now() - start.getTime()) / 3600000;
    if (!Number.isFinite(hours) || hours < 0) return "运行中 · 0.00 小时";
    return `运行中 · ${hours.toFixed(2)} 小时`;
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

  const tradeRows = useMemo(() => {
    const open = cycles.filter((row) => row.status !== "CLOSED");
    const closed = cycles.filter((row) => row.status === "CLOSED").slice(0, 20);
    return [...open, ...closed];
  }, [cycles]);

  const lastByInst = useMemo(() => {
    const map = new Map<string, number>();
    for (const row of data?.ranking || []) map.set(row.instId, num(row.last));
    return map;
  }, [data]);

  async function postControl(path: string) {
    await fetch(`${API}${path}`, { method: "POST" });
    await reload();
  }

  const confirmed = data?.config.confirmed;
  const ledger = data?.ledger;

  return (
    <main className="min-h-screen px-5 py-4 space-y-4">
      <header className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <h1 className="text-2xl font-semibold tracking-wide">涨幅榜策略 · 收益跟踪</h1>
          <div className="mt-2 flex flex-wrap items-center gap-2 text-sm text-muted">
            <Badge>{data?.banner.timeframe || "15m"}</Badge>
            <Badge>前{data?.banner.rankingLimit || 3}名开仓</Badge>
            <Badge>前{data?.banner.rankingHoldLimit || 10}名持仓</Badge>
            <Badge>{data?.banner.leverage || 10}x</Badge>
            <Badge>每账本 {fmt(data?.banner.ledgerInitial || 1000, 0)}U</Badge>
            <Badge>波差{data?.banner.waveGapPct || "3.33"}%/档</Badge>
            <Badge>末档止损 {data?.banner.stopLossPct || "3.33"}%</Badge>
            <Badge>均价止损 {data?.banner.avgDrawdownPct || "7.00"}%</Badge>
            <Badge>
              {data?.banner.trailEnabled === false
                ? "止盈即平"
                : `移动止损 ${data?.banner.trailPct || "3.33"}%${
                    data?.banner.trailMinLevels && data.banner.trailMinLevels > 1
                      ? ` · ${data.banner.profileLabel || "波差"}满${data.banner.trailMinLevels}档`
                      : ""
                  }`}
            </Badge>
            <span className="text-accent font-medium">{runtime}</span>
          </div>
        </div>
        <div className="text-right">
          <div className="inline-flex items-center gap-2 rounded-full bg-accent/10 px-3 py-1 text-sm font-semibold text-accent">
            <span className={`h-2 w-2 rounded-full ${data?.banner.wsConnected ? "bg-accent" : "bg-danger"}`} />
            OKX 模拟盘
          </div>
          <div className="mt-2 text-xs text-muted">
            WS {data?.banner.wsConnected ? "已连接" : "未连接"} · 对账{" "}
            {data?.banner.strategyReady ? "就绪" : "未完成"} · 扫描 {clock(data?.banner.lastScanAt)}
          </div>
          {data?.banner.lastError ? (
            <div className="mt-1 max-w-md text-xs text-danger">{data.banner.lastError}</div>
          ) : null}
        </div>
      </header>

      {error ? <div className="rounded-xl border border-danger/30 bg-danger/10 px-4 py-3 text-danger">{error}</div> : null}

      <section className="rounded-2xl border border-line bg-panel p-4">
        <div className="grid grid-cols-2 md:grid-cols-4 xl:grid-cols-8 gap-3 items-end">
          <Field label="资金" value={fmt(confirmed?.ledger_initial_equity || 1000, 0)} />
          <Field label="杠杆" value={String(confirmed?.leverage || 10)} />
          <Field label="波差每档占权益 %" value={String(confirmed?.wave_gap_pct || "3.33")} />
          <Field label="短线每单占权益 %" value="2.00" />
          <button
            className="rounded-lg bg-accent/90 px-3 py-2 text-sm font-semibold text-ink hover:bg-accent"
            onClick={() => setNotice("参数只影响新周期。当前运行中的周期不会重开。")}
          >
            保存设置（不重开）
          </button>
          <button
            className="rounded-lg bg-panel-2 border border-line px-3 py-2 text-sm"
            onClick={() =>
              postControl(
                `/api/v1/control/stop-new-entries?enabled=${data?.control.stopNewEntries ? "false" : "true"}`,
              )
            }
          >
            {data?.control.stopNewEntries ? "恢复开仓" : "停止新增"}
          </button>
          <button
            className="rounded-lg bg-warn/15 text-warn px-3 py-2 text-sm"
            onClick={() =>
              postControl(`/api/v1/control/pause-all?enabled=${data?.control.pauseAll ? "false" : "true"}`)
            }
          >
            {data?.control.pauseAll ? "继续运行" : "暂停"}
          </button>
        </div>
          <p className="mt-3 text-xs leading-6 text-muted">
            点卡片切换短线 / 波差 / 回踩账本。三套策略共用涨幅榜：只对前 3 名开新仓，掉出前 10 市价收手；TEST 开头的模拟测试币不交易。短线入榜立刻开、每单 2%；回踩等价格相对入榜价跌 1% 再开；波差每档 3.33%、最多 4 档。打满档后再跌 3.33%，或相对均价回撤 7%，整周期市价止损。净利 0.50% 后改为移动止损，回撤 3.33%。
            {notice ? <span className="ml-2 text-accent">{notice}</span> : null}
          </p>
      </section>

      <section className="grid grid-cols-1 md:grid-cols-3 gap-3">
        {(data?.profiles || [
          { id: "short", label: "短线", title: "OKX · 短线", subtitle: "入榜立刻开，每单权益 2%，单档", currentEquity: "1000", pnlAmount: "0", pnlPct: "0", openPositions: 0 },
          { id: "wave", label: "波差", title: "OKX · 波差", subtitle: "每档权益 3.33%，最多 4 档", currentEquity: "1000", pnlAmount: "0", pnlPct: "0", openPositions: 0 },
          { id: "pullback", label: "回踩", title: "OKX · 回踩", subtitle: "入榜后回踩 1% 再开，每单 2%", currentEquity: "1000", pnlAmount: "0", pnlPct: "0", openPositions: 0 },
        ]).map((card) => {
          const active = profile === card.id;
          return (
            <button
              key={card.id}
              type="button"
              onClick={() => setProfile(card.id as "short" | "wave" | "pullback")}
              className={`rounded-2xl border p-4 text-left transition ${
                active ? "border-accent bg-accent/10" : "border-line bg-panel hover:border-accent/40"
              }`}
            >
              <div className="flex items-start justify-between gap-3">
                <div>
                  <div className="text-sm text-muted">{card.title}</div>
                  <div className={`mt-1 text-2xl font-semibold ${pnlClass(card.pnlAmount)}`}>
                    {Number(card.pnlAmount) >= 0 ? "+" : ""}
                    {fmt(card.pnlAmount)} USDT
                    <span className="ml-2 text-lg">{fmtPct(card.pnlPct)}</span>
                  </div>
                  <div className="mt-1 text-xs text-muted">{card.subtitle} · 持仓 {card.openPositions}</div>
                </div>
                {active ? <span className="rounded-full bg-accent/20 px-2 py-1 text-xs text-accent">当前</span> : null}
              </div>
            </button>
          );
        })}
      </section>

      <section className="rounded-2xl border border-line bg-panel p-5">
        {ledger ? (
          <div className="flex flex-wrap items-start justify-between gap-4">
            <div>
              <div className="text-sm text-muted">
                OKX · {profile === "wave" ? "波差统计套利 · 每档权益 3.33%" : profile === "pullback" ? "涨幅榜回踩 · 回踩 1% 再开" : "涨幅榜短线 · 入榜立刻开"}
              </div>
              <div className={`mt-1 text-3xl font-semibold ${pnlClass(ledger.pnlAmount)}`}>
                {Number(ledger.pnlAmount) >= 0 ? "+" : ""}
                {fmt(ledger.pnlAmount)} USDT
                <span className="ml-3 text-xl">{fmtPct(ledger.pnlPct)}</span>
              </div>
            </div>
            <div className="grid grid-cols-2 sm:grid-cols-4 lg:grid-cols-8 gap-x-6 gap-y-2 text-sm">
              <Stat k="本金" v={`${fmt(data?.banner.ledgerInitial, 0)}`} />
              <Stat k="权益" v={fmt(ledger.currentEquity)} />
              <Stat k="已实现" v={fmt(ledger.realizedPnl)} color={pnlClass(ledger.realizedPnl)} />
              <Stat k="浮动" v={fmt(ledger.unrealizedPnl)} color={pnlClass(ledger.unrealizedPnl)} />
              <Stat k="手续费" v={fmtCost(ledger.totalFee)} color={costClass(ledger.totalFee)} />
              <Stat k="资金费" v={fmt(ledger.funding)} color={pnlClass(ledger.funding)} />
              <Stat k="强平清算费" v={fmtCost(ledger.liquidationFee)} color={costClass(ledger.liquidationFee)} />
              <Stat
                k="胜率"
                v={
                  ledger.closedCount
                    ? `${fmt(Number(ledger.winRate) * 100)}% (${ledger.winCount}/${ledger.closedCount})`
                    : "-"
                }
              />
              <Stat k="持仓" v={String(ledger.openPositions)} />
              <Stat k="名义金额" v={fmt(ledger.positionNotional)} />
              <Stat k="占用保证金" v={fmt(ledger.usedMargin)} />
            </div>
          </div>
        ) : (
          <div className="text-muted">账本尚未创建，等待第一次扫描。</div>
        )}
      </section>

      <section className="rounded-2xl border border-line bg-panel p-5">
        <div className="mb-3 flex items-center justify-between">
          <h2 className="text-base font-medium">OKX · {profile === "wave" ? "波差" : profile === "pullback" ? "回踩" : "短线"} · 收益曲线</h2>
          <div className={`text-lg font-semibold ${pnlClass(lastPct)}`}>{fmtPct(lastPct)}</div>
        </div>
        <div className="h-72">
          <ResponsiveContainer width="100%" height="100%">
            <AreaChart data={chart}>
              <defs>
                <linearGradient id="eq" x1="0" y1="0" x2="0" y2="1">
                  <stop offset="0%" stopColor="#2ee6a6" stopOpacity={0.35} />
                  <stop offset="100%" stopColor="#2ee6a6" stopOpacity={0.02} />
                </linearGradient>
              </defs>
              <CartesianGrid stroke="#243044" vertical={false} />
              <XAxis dataKey="time" tick={{ fill: "#8ea0b8", fontSize: 11 }} minTickGap={28} />
              <YAxis
                orientation="right"
                tick={{ fill: "#8ea0b8", fontSize: 11 }}
                tickFormatter={(v) => `${Number(v).toFixed(2)}%`}
                width={58}
                domain={["auto", "auto"]}
              />
              <Tooltip
                contentStyle={{ background: "#121a2b", border: "1px solid #243044", borderRadius: 12 }}
                formatter={(value: any) => [`${fmt(value, 3)}%`, "收益率"]}
              />
              <Area type="monotone" dataKey="pct" stroke="#2ee6a6" fill="url(#eq)" strokeWidth={2} name="收益率" />
            </AreaChart>
          </ResponsiveContainer>
        </div>
        <div className="mt-2 text-xs text-muted">
          {chart.length
            ? `${chart[0].time} → ${chart[chart.length - 1].time}（UTC+8） · 15 分钟采样 · 共 ${chart.length} 个点 · 本轮从 0% 起算`
            : "等待本轮权益采样"}
        </div>
      </section>

      <section className="grid grid-cols-1 xl:grid-cols-2 gap-4">
        <Card title="成交记录（蓝=持仓中）">
          <div className="overflow-x-auto">
            <table className="w-full text-sm">
              <thead className="text-muted">
                <tr>
                  <th className="py-2 text-left">币种</th>
                  <th className="text-left">开仓</th>
                  <th className="text-right">开仓价</th>
                  <th className="text-right">保证金</th>
                  <th className="text-right">平仓</th>
                  <th className="text-right">盈亏</th>
                </tr>
              </thead>
              <tbody>
                {tradeRows.length === 0 ? (
                  <tr>
                    <td className="py-6 text-muted" colSpan={6}>
                      暂无记录
                    </td>
                  </tr>
                ) : (
                  tradeRows.map((row) => {
                    const last = lastByInst.get(row.instId);
                    const avg = num(row.averagePrice);
                    const holding = row.status !== "CLOSED";
                    const pnl = holding
                      ? avg && last
                        ? ((last - avg) / avg) * 100
                        : 0
                      : num(row.realizedPnl);
                    return (
                      <tr key={row.id} className="border-t border-line/80">
                        <td className={`py-2 font-medium ${holding ? "text-sky-300" : ""}`}>
                          {symbolOf(row.instId)}
                        </td>
                        <td className="text-muted">{clock(row.startedAt)}</td>
                        <td className="text-right">{row.averagePrice ? fmt(row.averagePrice, 6) : "-"}</td>
                        <td className="text-right">{row.margin ? `${fmt(row.margin)} U` : "-"}</td>
                        <td className={`text-right ${holding ? "text-sky-300" : "text-muted"}`}>
                          {holding
                            ? row.trailArmed
                              ? `移动止损 ${row.trailStopPrice ? fmt(row.trailStopPrice, 6) : ""}`.trim()
                              : "持仓中"
                            : `${clock(row.closedAt)}${row.closeReason ? ` · ${closeReasonLabel(row.closeReason)}` : ""}`}
                        </td>
                        <td className={`text-right ${pnlClass(pnl)}`}>
                          {holding ? (avg && last ? fmtPct(pnl) : "-") : `${fmt(row.realizedPnl)} U`}
                        </td>
                      </tr>
                    );
                  })
                )}
              </tbody>
            </table>
          </div>
        </Card>

        <Card title="当前涨幅榜 · 只做前3，掉出前10收手">
          <table className="w-full text-sm">
            <thead className="text-muted">
              <tr>
                <th className="py-2 text-left">#</th>
                <th className="text-left">币种</th>
                <th className="text-right">24h</th>
                <th className="text-right">最新价</th>
                <th className="text-right">档位</th>
                <th className="text-right">状态</th>
              </tr>
            </thead>
            <tbody>
              {(data?.ranking || []).map((row) => {
                const blocked = Boolean(row.liquidated);
                const entry = !blocked && row.selected !== false && row.rank <= (data?.banner.rankingLimit || 3);
                return (
                <tr key={row.instId} className={`border-t border-line/80 ${entry ? "" : "text-muted"}`}>
                  <td className="py-2 text-muted">{row.rank}</td>
                  <td className={entry ? "font-medium" : ""}>{symbolOf(row.instId)}</td>
                  <td className={`text-right ${entry ? "text-accent" : ""}`}>{fmtPct(row.change24h)}</td>
                  <td className="text-right">{fmt(row.last, 6)}</td>
                  <td className="text-right">{row.hasPosition ? row.currentLevel : "-"}</td>
                  <td className="text-right">
                    {blocked ? "已强平·不再开" : entry ? "开仓" : "观察"}
                    {row.hasPosition ? ` · ${statusLabel(row.status)}` : ""}
                  </td>
                </tr>
                );
              })}
            </tbody>
          </table>
        </Card>
      </section>

      <Card title="最近成交">
        <div className="overflow-x-auto">
          <table className="w-full text-sm">
            <thead className="text-muted">
              <tr>
                <th className="py-2 text-left">时间</th>
                <th className="text-left">币种</th>
                <th>方向</th>
                <th className="text-right">价格</th>
                <th className="text-right">数量</th>
                <th className="text-right">手续费</th>
                <th className="text-left">订单</th>
              </tr>
            </thead>
            <tbody>
              {fills.slice(0, 40).map((row) => (
                <tr key={row.fillId} className="border-t border-line/80">
                  <td className="py-2 text-muted">{clock(row.time)}</td>
                  <td>{symbolOf(row.instId)}</td>
                  <td className={row.side === "buy" ? "text-accent" : "text-danger"}>
                    {row.side === "buy" ? "买入" : "卖出"}
                  </td>
                  <td className="text-right">{fmt(row.price, 6)}</td>
                  <td className="text-right">{fmt(row.size, 4)}</td>
                  <td className="text-right">{fmt(row.fee, 4)}</td>
                  <td className="text-muted">{row.clientOrderId || row.fillId}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </Card>
    </main>
  );
}

function Badge({ children }: { children: React.ReactNode }) {
  return <span className="rounded-full bg-white/5 px-3 py-1 text-slate-200">{children}</span>;
}

function Card({ title, children }: { title: string; children: React.ReactNode }) {
  return (
    <section className="rounded-2xl border border-line bg-panel p-5">
      <h2 className="mb-3 text-base font-medium">{title}</h2>
      {children}
    </section>
  );
}

function Field({ label, value }: { label: string; value: string }) {
  return (
    <label className="block">
      <div className="mb-1 text-xs text-muted">{label}</div>
      <div className="rounded-lg border border-line bg-black/20 px-3 py-2 text-sm">{value}</div>
    </label>
  );
}

function Stat({ k, v, color }: { k: string; v: string; color?: string }) {
  return (
    <div>
      <div className="text-xs text-muted">{k}</div>
      <div className={`mt-0.5 font-medium ${color || ""}`}>{v}</div>
    </div>
  );
}
