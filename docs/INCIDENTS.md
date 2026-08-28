# 运维与事故记录

## 2026-08-27 LIT 预报价合约强平（pullback −527 U）

### 现象

- 回踩账本权益从约 1000 U 跌至 **480 U**（`realized_pnl ≈ −527`）。
- `close_reason = exchange_forced_close`，标的 **LIT-USDT-SWAP**，24h 涨幅约 +47%。
- CI 部署 `9bc492e` 曾因交易所仍有持仓被 `active_exchange_state` 闸门拦截（非测试失败）。

### 根因

1. **合约类型**：LIT 为 OKX `openType=pre_quote`（预上市/预报价），`ct_val=10`。
2. **成交价异常**：市价开仓时 `fillPx ≈ 25.643`，同期 `fillMarkPx ≈ 8`、`market_price ≈ 6–7`。
3. **仓位记账错误**：本地按 `fillPx` 记均价与止损线（约 24.8），真实标记价约 8，止损逻辑失效。
4. **名义暴增**：计划约 200 U 名义（2% 权益 × 10x），实际约 `3 张 × 10 × 25.643 ≈ 769 U`，逐仓保证金不足 → 交易所强平。

同一时段 scalp 账本 LIT 强平约 −20 U/套；short 账本同事件显示 +22 U（盈亏分摊/方向差异）。

### 修复（`9bc492e`）

| 措施 | 说明 |
|------|------|
| 过滤 `pre_quote` | `collect_candidates` / 榜单处理不再纳入预报价合约 |
| 成交价校验 | 开仓成交若 `\|fillPx − markPx\| / markPx > 5%`，**持仓记账用 mark/index**，避免止损线算错 |
| 测试 | `test_fill_sync.py`、`test_collect_skips_pre_quote_instruments` |

### 评注

- **不是回踩策略「正常强平」**，而是特殊合约 + 成交价与标记价脱节导致的工程事故。
- 线上 5% 入场闸门拦的是「相对触发价」，拦不住「成交回报价本身离谱」。
- 回测若用 K 线 last 价，**复现不了** pre_quote 的 fillPx 异常；OOS 用 0.1% 滑点仍为正，与此次亏损机制不同。
- 部署前须 **交易所空仓**（`deploy.sh`：`pendingOrders=0` 且 `activePositions=0`）。

### 复现与排查命令（服务器）

```bash
# 部署闸门状态（在 public-backend-1 内）
docker exec public-backend-1 python -c "
import asyncio, json
from decimal import Decimal
from app.core.settings import get_settings
from app.exchange.okx_demo import OkxDemoClient
c = OkxDemoClient(get_settings())
p = asyncio.run(c.get_pending_orders('SWAP'))
pos = asyncio.run(c.get_positions('SWAP'))
active = [r for r in pos if abs(Decimal(str(r.get('pos') or '0'))) > 0]
print(json.dumps({'pendingOrders': len(p), 'activePositions': len(active)}))
"

# 重跑 CI 部署（须先空仓）
gh workflow run "CI and deploy"
```

---

## 2026-08-27 CI 部署失败（非代码问题）

| 步骤 | 结果 |
|------|------|
| Backend tests | 通过 |
| Frontend build | 通过 |
| Deploy | 失败：`activePositions: 1`（当时为 SOL 空单，scalp 三套账本共用一个交易所仓位） |

---

## 当前账本快照（2026-08-28，部署前）

| 账本 | 权益约 | 备注 |
|------|--------|------|
| pullback | 483 | LIT 强平后主因 |
| short | 1029 | 多单 short 账本仍为正 |
| wave | 1005 | 基本持平 |
| scalp_a/b/c | 967–975 | 小亏，曾挂 SOL 空单 |

部署后应确认 `liquidated_inst_ids` 含 LIT，且榜单不再出现 `pre_quote` 币。
