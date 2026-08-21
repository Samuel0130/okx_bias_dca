# OKX 官方约束摘录（开发时以当前文档为准）

来源：OKX API V5 官方文档。

## 模拟盘

- 需要单独创建 Demo Trading API Key。
- 私有 REST 请求头：`x-simulated-trading: 1`
- Demo REST：`https://openapi.okx.com`
- Demo Public WS：`wss://wspap.okx.com:8443/ws/v5/public`
- Demo Private WS：`wss://wspap.okx.com:8443/ws/v5/private`
- Demo Business WS：`wss://wspap.okx.com:8443/ws/v5/business`

部分功能（提现、充值等）在模拟盘不可用。

## 行情

- `GET /api/v5/market/tickers?instType=SWAP`
- 24h 开盘价字段：`open24h`
- 最新价：`last`
- 24h 涨幅 = (last - open24h) / open24h
- 禁止用程序启动后的相对涨幅替代。

## 合约

- `GET /api/v5/public/instruments?instType=SWAP`
- 需要 `ctVal` `ctMult` `ctType` `lotSz` `minSz` `tickSz`
- 线性合约名义金额 ≈ `sz * ctVal * ctMult * price`
- 不得假设所有合约张面值相同。
- 参数变化通过 instruments WebSocket 频道接收。

## 杠杆

- `POST /api/v5/account/set-leverage`
- 逐仓 + 双向持仓的 SWAP 需要按合约和 `posSide` 设置，不能假设全账户设一次即可。

## 下单有效期

- 下单/改单可设 `expTime`，服务器时间超过后不再处理，用于避免延迟订单。

## 限频

- 不同接口限频不同；下单、撤单、改单可能独立计算。
- 遇到限频必须退避，禁止立即死循环。
