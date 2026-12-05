# OKX 涨幅榜·波差 DCA 模拟盘

> **第一阶段只运行 OKX Demo Trading。**
> 代码层面禁止连接实盘，禁止提交真实订单。

---

## 架构一览

```
backend/    Python 3.12  FastAPI + APScheduler（API + Worker）
frontend/   Next.js 15
config/     strategy.demo.yaml  策略参数
data/       SQLite 数据库（本地模式）
```

---

## 方式一：纯本地运行（不需要 Docker，最快）

### 前置要求

| 工具 | 最低版本 | 备注 |
|------|---------|------|
| Python | 3.12 | `python --version` 检查 |
| Node.js | 18 | `node --version` 检查 |
| Git | 任意 | |

不需要 PostgreSQL、Redis、Docker。

---

### 第一步：克隆并进入目录

```bash
git clone https://github.com/Samuel0130/okx_dca.git
cd okx_dca
```

---

### 第二步：配置 `.env`

```bash
# Windows
copy .env.example .env

# macOS / Linux
cp .env.example .env
```

打开 `.env`，确认以下三行保持原值（不要改）：

```
TRADING_ENV=demo
OKX_SIMULATED_TRADING=1
ENABLE_LIVE_TRADING=false
```

**填写 OKX 模拟盘 API Key**（只有 `EXECUTION_PHASE=demo_order` 时才必须，`signal_only` 可以跳过）：

1. 登录 OKX → 右上角头像 → **模拟交易** → 个人中心 → **Demo Trading API**
2. 创建 API Key，勾选「交易」权限
3. 把 `OKX_API_KEY` / `OKX_API_SECRET` / `OKX_API_PASSPHRASE` 填入 `.env`

**本地 SQLite 数据库路径**（`.env` 默认已正确，不用改）：

```
DATABASE_URL=sqlite+aiosqlite:///./data/okx_dca.sqlite
```

---

### 第三步：安装 Python 依赖

```bash
cd backend
python -m venv .venv

# Windows
.venv\Scripts\activate

# macOS / Linux
source .venv/bin/activate

pip install -e ".[dev]"
```

---

### 第四步：跑一遍测试，确认环境 OK

```bash
# 在 backend/ 目录下
pytest
```

全部通过才继续。

---

### 第五步：启动后端 API

```bash
# 在 backend/ 目录下，.venv 已激活
python -m uvicorn app.main:app --host 127.0.0.1 --port 8010
```

验证：浏览器打开 `http://127.0.0.1:8010/api/v1/health`，返回 `{"status":"ok"}` 就对了。本机 API 固定 8010，避开 strategy30 常用的 8000。

---

### 第六步：启动 Worker（另开一个终端）

```bash
cd backend
.venv\Scripts\activate        # Windows
# source .venv/bin/activate   # macOS / Linux

python -m app.worker
```

Worker 启动后会自动建表（首次）、对账、订阅 WebSocket，然后每 15 分钟扫一次榜单。

---

### 第七步：启动前端（再开一个终端）

```bash
cd frontend
npm install          # 第一次需要，之后可跳过
npm run dev
```

浏览器打开 `http://127.0.0.1:3000`

---

### 三个进程总结

| 终端 | 命令 | 地址 |
|------|------|------|
| API | `cd backend && python -m uvicorn app.main:app --host 127.0.0.1 --port 8010` | http://127.0.0.1:8010 |
| Worker | `cd backend && python -m app.worker` | — |
| 前端 | `cd frontend && npm run dev` | http://127.0.0.1:3000 |

---

### 停止服务 / 全平仓位

先平掉模拟盘所有仓位，再关服务：

```bash
# 在 backend/ 目录下
python scripts/flatten_demo.py
```

之后直接 `Ctrl+C` 关掉三个终端即可。

---

### 常见报错

**`ModuleNotFoundError: No module named 'app'`**
→ 确认在 `backend/` 目录下运行，且 `.venv` 已激活。

**`RuntimeError: 第一阶段禁止连接真实交易环境`**
→ `.env` 里 `TRADING_ENV` 不是 `demo`，或 `.env` 没被正确加载。

**`OkxApiError: 参数错误`（启动时 Worker 一直报）**
→ `EXECUTION_PHASE=demo_order` 但 `OKX_API_KEY` 是空的。改成 `signal_only` 或填上真实模拟盘 Key。

**前端白屏 / `无法连接后端`**
→ 确认 API 在 `127.0.0.1:8010` 跑着（不是 `localhost:8010`，两者在某些系统上不等价）。

---

## 方式二：Docker Compose

需要安装 Docker Desktop（含 Docker Compose）。

```bash
# 先完成第一步和第二步（克隆 + 配置 .env）
docker compose up --build
```

- 前端：http://localhost:3000
- 后端：http://localhost:8010/api/v1/health

停止：

```bash
docker compose down
```

> Docker 模式使用 PostgreSQL + Redis，数据存在 `postgres-data` 卷里，不是 `data/okx_dca.sqlite`。

---

## 执行阶段说明

在 `.env` 里控制 `EXECUTION_PHASE`：

| 值 | 行为 |
|----|------|
| `signal_only` | 只记录信号和理论档位，不下单，**不需要 API Key** |
| `demo_order` | OKX 模拟盘真实下单，**必须填 API Key** |

改完 `EXECUTION_PHASE` 后需要重启 Worker 才生效。

---

## 策略参数

`config/strategy.demo.yaml` 控制三套账本（短线 / 波差 / 回踩）的参数。

修改后只影响**新策略周期**，历史周期保留当时的快照。修改后必须重启 Worker。

---

## 运维记录

事故复盘、CI 部署闸门说明见 [`docs/INCIDENTS.md`](docs/INCIDENTS.md)。

生产部署要求交易所 **无挂单、无持仓**（`deploy/remote/deploy.sh` 会在部署前检查）。

---

## 目录结构

```
okx_dca/
├── backend/
│   ├── app/            FastAPI 应用 + Worker + 策略引擎
│   ├── scripts/        回测、调参、重置等工具脚本
│   └── tests/
├── frontend/           Next.js 看板
├── config/
│   └── strategy.demo.yaml   策略参数（提交入库）
├── data/               SQLite + 回测缓存（.gitignore 排除）
├── .env.example        环境变量模板
└── docker-compose.yml
```
