# 系统架构

```text
[OKX Public REST] --行情/合约--> [Market] --> [Ranking 15m 快照]
                                              |
                                              v
[StrategyEngine] <---- 同一套逻辑 ----> [Replay]
        |
        +-- signal_only / paper / demo_order
        v
[Ledger / Cycles / Levels / Fills / Events]
        |
        v
[FastAPI] --> [Next.js 监控页]
```

原则：

- 交易所客户端与策略解耦，策略文件不发 HTTP。
- 实时与回放共用 `StrategyEngine`。
- 金额一律 `Decimal`。
- 模拟盘物理隔离：`TRADING_ENV=demo`，请求头 `x-simulated-trading: 1`，WebSocket 只用 `wspap.okx.com`。
- 无前端实盘切换，无自动切实盘逻辑。

## 数据库

`strategy_configs` `strategy_ledgers` `ranking_snapshots` `ranking_items` `strategy_cycles` `wave_levels` `orders` `fills` `positions` `position_snapshots` `equity_snapshots` `account_snapshots` `instrument_metadata` `strategy_events` `system_events` `reconciliation_runs`

周期表保存完整 `config_snapshot_json`。改配置不得回溯历史周期。

## 里程碑

1. 骨架、配置隔离、单测 — 进行中
2. 行情与涨幅榜（阶段一：只记录信号）
3. 本地策略引擎 + 虚拟成交
4. 前端监控
5. OKX 模拟盘下单与对账
6. 与原策略截图校准参数
