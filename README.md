# OKX 涨幅榜·波差 DCA 模拟盘

第一阶段只运行 **OKX Demo Trading**。禁止连接实盘，禁止提交真实订单。

## 已确认参数

- 15 分钟扫描
- 24h 涨幅前 10 名
- 10 倍杠杆
- 每账本 1000 USDT
- 波差 3.33%/档
- 最多 10 档

其余规则（首次开仓、仓位、止盈、掉榜处理等）全部是 **待验证规则**，写在配置的 `hypothesis` 中，前端会标注，不会伪装成原版策略参数。

## 本地启动

### 1. 准备环境变量

```bash
copy .env.example .env
```

在 OKX：交易 → 模拟交易 → 个人中心 → Demo Trading API 创建 **模拟盘 API Key**，填入 `.env`。阶段一 `EXECUTION_PHASE=signal_only` 可以先不填密钥（只拉公共行情）。

必须保持：

```text
TRADING_ENV=demo
OKX_SIMULATED_TRADING=1
ENABLE_LIVE_TRADING=false
```

### 2. 后端测试

```bash
cd backend
python -m venv .venv
.venv\Scripts\activate
pip install -e ".[dev]"
pytest
```

### 3. Docker

```bash
docker compose up --build
```

- 前端：http://localhost:3000
- 后端：http://localhost:8000/api/v1/health

### 4. 手动扫描一次榜单

```bash
cd backend
python -m app.scripts_scan_once
```

## 执行阶段

| EXECUTION_PHASE | 行为 |
| --- | --- |
| `signal_only` | 只记录信号与理论档位/成交，不调用私有下单接口 |
| `paper` | 本地虚拟成交 |
| `demo_order` | OKX 模拟盘下单。启动后先对账，再连私有 WebSocket；断线时暂停新单。API 成功不等于成交。 |

Worker 启动顺序：建表 → 对账 →（demo_order 时）私有 WS → 15m 榜单扫描 → 价格轮询。未完成对账不会下单。未知外部仓位会暂停该交易对，不会自动接管。

切换模拟盘下单（确认 `.env` 已填模拟盘 Key，且 `TRADING_ENV=demo`）后：

```text
EXECUTION_PHASE=demo_order
```

然后 `docker compose up --build`。不要改 WebSocket 地址，不要关闭 `x-simulated-trading`。

## 官方接口约束（当前文档）

- 模拟盘 REST：`https://openapi.okx.com`
- 模拟盘公共 WS：`wss://wspap.okx.com:8443/ws/v5/public`
- 模拟盘私有 WS：`wss://wspap.okx.com:8443/ws/v5/private`
- 私有 REST 请求头必须包含 `x-simulated-trading: 1`
- 模拟盘 API Key 必须单独创建
- 24h 涨幅使用 ticker 的 `last` 与 `open24h`
- 合约张数使用 `ctVal`、`ctMult`、`ctType`、`lotSz`、`minSz`
- 逐仓双向 SWAP 设置杠杆需要按合约和 `posSide` 设置

## 配置修改

修改 `config/strategy.demo.yaml` 后只影响 **新策略周期**。历史周期使用当时的 `config_snapshot_json`。
