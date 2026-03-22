# OKX AI + 情绪 + 行情混合机器人

这是一个 **BTC/USDT 现货** 的最小可用版本：

- 行情：直接读 OKX 市场数据
- 情绪：读 Alternative.me Fear & Greed Index
- 全网信息：用 OpenAI Responses API 的 `web_search` 工具抓最新公开网页信息
- 决策：AI 综合市场快照 + 情绪 + 新闻上下文，输出 `buy / sell / hold`
- 执行：通过 OKX API 下市价单

> 默认是 **安全模式**：`ENABLE_EXECUTION=false` 且 `DRY_RUN=true`

---

## 这个版本做了什么

每轮循环：

1. 拉取 OKX `BTC-USDT` 最新 ticker
2. 拉取最近 K 线并计算：
   - SMA20 / SMA50
   - RSI14
   - ATR14
   - 1 / 6 / 24 根 K 线涨跌幅
3. 拉取 Fear & Greed Index
4. 每隔 `NEWS_REFRESH_SECONDS` 做一次全网搜索，得到新闻/宏观/监管/风险摘要
5. AI 结合：
   - 行情结构
   - 情绪值
   - 新闻偏多偏空
   - 当前账户 BTC / USDT 可用余额
6. 输出交易决策
7. 通过过滤器二次风控：
   - 最低置信度
   - 冷却时间
   - 最小买卖金额/数量
   - 高 RSI 禁止追高
8. 如开启执行，则下单；否则只打印日志

---

## 本地运行

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
# 手动导出变量，或者把 .env 的值填到你自己的运行环境里
python main.py
```

---

## Railway 部署

最简单流程：

1. 把这些文件放进一个 GitHub 仓库
2. 在 Railway 新建项目并连接这个仓库
3. 在 Railway 的 Variables 里填入环境变量
4. Start Command 设为：

```bash
python main.py
```

5. 第一次一定保持：

```text
ENABLE_EXECUTION=false
DRY_RUN=true
OKX_SIMULATED=1
```

确认日志正常后，再切换到：

```text
ENABLE_EXECUTION=true
DRY_RUN=false
OKX_SIMULATED=0
```

> 强烈建议先用 OKX 模拟盘跑几天。

---

## 最关键的环境变量

```text
OPENAI_API_KEY=...
OKX_API_KEY=...
OKX_SECRET_KEY=...
OKX_PASSPHRASE=...

ENABLE_EXECUTION=false
DRY_RUN=true
OKX_SIMULATED=1

BUY_BUDGET_USDT=50
MIN_CONVICTION=0.68
LOOP_SECONDS=300
NEWS_REFRESH_SECONDS=900
```

---

## 交易行为说明

### 买入
- 只做现货 BTC-USDT
- 使用 OKX 市价单
- 买入时按 `quote_ccy` 提交，也就是直接按 USDT 金额买

### 卖出
- 市价卖出 BTC
- 卖出时按 `base_ccy` 提交，也就是按 BTC 数量卖

---

## 你应该先检查什么

1. OKX API 是否只开了 `Read` + `Trade`
2. **绝对不要开 Withdraw**
3. 是否启用了 IP 白名单
4. 是否先用模拟盘
5. 是否先保持 `DRY_RUN=true`

---

## 这不是“稳赚系统”

这个项目只是一个 **可运行的混合决策框架**，不是利润保证器。AI 可能会看错新闻，也可能在震荡行情里来回打脸。

更稳的下一步通常是：

- 加 Telegram 通知
- 加止损/止盈 algo 单
- 改成多币种
- 加数据库记录每次决策
- 做回测
- 加“单日最大亏损停止交易”

---

## 常见问题

### 1) 为什么不开仓？
通常是：
- 冷却中
- 置信度不够
- 余额不足
- RSI 太高
- 你还在 `DRY_RUN=true`

### 2) Railway 重启后状态会不会丢？
这个版本把简单状态写进 `state.json`。对于更稳的生产环境，建议把状态迁移到 Redis / Postgres。

### 3) 能不能做合约？
能，但这个版本**故意不做**。你现在要的是“能跑”，不是先把风险开到最大。
