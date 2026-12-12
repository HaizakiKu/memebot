# memebot

Solana 新币监控 + 筛选 + 模拟交易系统。目标是用数据回答一个问题：
**扣掉所有成本、考虑比专业机器人慢几秒之后，这套筛选规则到底赚不赚钱？**

> ⚠️ 本项目**只做模拟交易（paper）**，不包含任何真实下单功能，不读取、不存储任何钱包私钥或助记词。
> 报告中的"盈利"只是模拟结果，不构成任何投资建议。

当前进度：**阶段 2（筛选检查 + 流水线 + 决策记录）已完成**，等待确认后进入阶段 3（策略、风控、模拟成交）。
完整的运行说明会在阶段 4 补全。
需求原文见 [docs/SPEC.md](docs/SPEC.md)，已确认的决策见 [docs/DECISIONS.md](docs/DECISIONS.md)，
筛选的设计说明见 [docs/DESIGN.md](docs/DESIGN.md)，
外部接口的核实记录（官方出处 + 真实数据验证）见 [docs/VERIFICATION.md](docs/VERIFICATION.md)。

## 安装

需要 Python 3.11 或更高版本。

```bash
git clone <仓库地址> memebot
cd memebot
python3 -m venv .venv
source .venv/bin/activate          # Windows：.venv\Scripts\activate
pip install -e ".[dev]"
```

## 配置

1. **密钥**：复制 `.env.example` 为 `.env`，填入你的 QuickNode 端点地址。
   `.env` 已被 `.gitignore` 忽略，不会被提交；程序在日志和报错里只会显示域名。

   ```bash
   cp .env.example .env
   # 然后编辑 .env：
   # QN_HTTP_URL=https://<你的端点>/<密钥>/
   # QN_WSS_URL=wss://<你的端点>/<密钥>/
   ```

2. **参数**：复制示例配置并按需修改（`config.yaml` 也不会被提交）。

   ```bash
   cp config.example.yaml config.yaml
   memebot check-config config.yaml
   ```

## 命令

| 命令 | 作用 | 状态 |
|---|---|---|
| `memebot check-config config.yaml` | 校验配置文件和环境变量 | ✅ 可用 |
| `memebot stop` | 急停：创建 `data/STOP`，系统立即停止开新仓；删除该文件即可恢复 | ✅ 可用 |
| `memebot run --config config.yaml` | 实时运行 | 发现新币 + 筛选 + 模拟交易（paper）+ 结果跟踪 |
| `memebot replay [data/journal] [--db 文件]` | 用事件日志重放（目录，或单个 `.jsonl` 文件），不联网 | 重放发现、筛选、模拟交易，可改阈值后重判 |
| `memebot report [--csv out.csv]` | 输出分析报告 | 阶段 4 |

### 阶段 1 怎么跑（在你自己的电脑或 VPS 上）

```bash
cp .env.example .env                  # 填入 QN_HTTP_URL / QN_WSS_URL
cp config.example.yaml config.yaml
memebot check-config config.yaml
memebot run --config config.yaml --duration 3600     # 跑 1 小时；随时可按 Ctrl+C 正常停止
memebot replay data/journal                            # 用刚才的事件日志重放，结果应与实时一致
```

运行时每 60 秒打印一次状态（已发现多少新币、HTTP / WebSocket 各用了多少额度、是否已降级），
结束时打印汇总。产生的文件都在 `data/` 下：

- `data/journal/YYYY-MM-DD.jsonl`：事件日志，收到的原始数据**先写这里再处理**，重放就读它；
- `data/memebot.db`：SQLite 数据库，`tokens` 表是发现的新币，`budget_usage` 是每天的额度用量，
  `rate_limit_events` 是被限流的记录。

额度说明：只订阅建币交易，估算 WebSocket 每天约 4 万额度（详见 docs/VERIFICATION.md）。
默认每日预算：HTTP 筛选 14 万、HTTP 价格跟踪 10 万、WebSocket 6 万，用到 80% 降级、用完当天停止该类请求；
另有试用期总上限（默认 1000 万，留 10% 余量）。

### 阶段 2：筛选怎么跑、怎么看

命令和阶段 1 一样（`memebot run`），只要 `config.yaml` 里的 `checks` 有启用的检查，发现的新币就会自动送检。
检查的顺序、每条规则的含义和阈值都写在 `config.example.yaml` 的 `checks` 段里。
⚠️ 这些阈值都是**示例默认值，未经验证**。

```bash
memebot run --config config.yaml --duration 3600
memebot replay data/journal --db data/replay.db        # 重放：结果应与实时完全一致（不联网）
# 改了 config.yaml 里的阈值后再重放，看结论怎么变（数据仍来自事件日志）：
memebot replay data/journal --config config.yaml --db data/replay2.db
```

结束时打印**筛选漏斗**：送检多少个币，每条规则拦掉多少，最终通过多少；
"无数据"（例如 DexScreener 一直没收录）、"额度降级"、"重放缺少录制数据"都单独列出；
Mayhem 币打了 `mayhem` 标记，单独统计。数据库里：

- `check_results` 表：**每一项检查的结果**（包括不通过的）、原因、用到的数据、逻辑时间；
- `decisions` 表：每个币的筛选结论（放行 / 拒绝 + 原因）；
- `snapshots` 表：查到的 DexScreener 行情快照。

额度：链上检查（阶段 C）最花额度，放在最后，并批量查询。粗略估算每天约 900 个币能做完整的链上检查，
阶段 A、B 需要拦掉约 97% 的新币，详见 [docs/DESIGN.md](docs/DESIGN.md) 第 4 节。
额度降级后不再做链上检查，这些币以"额度降级"拒绝并单独计数。

### 阶段 3：模拟交易怎么跑、怎么看

仍然是 `memebot run`。只要配置了 `checks`，并且 `trading.enabled: true`（默认），通过筛选的币就会：

1. 交给策略 `simple_entry_exit` 买入固定金额（默认 0.1 SOL），经过风控批准后，由模拟券商在
   "筛选结论 + 2 秒"按链上联合曲线公式精确成交，扣平台费、网络费、优先费、代币账户押金；
2. 买入后每 5 秒读一次 DexScreener 价格（免费）、每 120 秒读一次链上价格，任一退出规则触发就全部卖出；
3. 同时做"结果跟踪"：假设发现后 90 秒买入、持有 1 分钟 / 5 分钟 / 30 分钟 / 60 分钟 / 24 小时再卖出的净收益。

```bash
memebot run --config config.yaml --duration 3600
memebot stop                                           # 急停：不再开新仓（已有持仓照常监控和卖出）
memebot replay data/journal --db data/replay.db        # 重放：成交、持仓、盈亏应与实时完全一致
```

结束时打印**模拟交易汇总**：成交/失败笔数、已实现盈亏、每笔平均和中位数、胜率、最大回撤、平仓原因，
以及成本假设和样本量（少于 30 笔已平仓时注明"样本不足"）；还有结果跟踪各检查点的平均/中位数净收益。
⚠️ 这只是模拟结果，所有阈值都是示例值，**不构成任何建议**。数据库里：

- `signals`（交易意图）、`orders`（风控批准的订单）、`fills`（模拟成交，含费用和租金）、`positions`（持仓）；
- `decisions` 表里 `layer = 'risk'` 的行是风控的每一次批准/拒绝和原因；
- `outcomes`：结果跟踪的每个检查点。

额度：价格跟踪的链上读取单独记在 `http_track`（每天 10 万），与筛选（`http`，14 万）分开；
多个币、多种用途的读价会合并成一次请求。详见 [docs/DESIGN.md](docs/DESIGN.md) 第 9–13 节。

## 开发

```bash
pytest          # 运行全部测试（测试中禁止访问外部网络）
ruff check .    # 代码检查
ruff format .   # 代码格式化
```

## 目录结构

```
src/memebot/
  core/        核心类型、插件注册表、时钟（含严格虚拟时间）、日志脱敏、限流器、额度预算
  app/         配置加载、命令行、运行器（发现、筛选、模拟交易）
  chain/       链上数据解析：base58、PDA、IDL 解码、pump 事件、联合曲线公式、SPL Token/Token-2022（idl_data/ 是官方 IDL 子集）
  storage/     SQLite 存储（schema.sql 含版本迁移）、事件日志、快照库（防未来数据）
  sources/     新币来源：rpc_logs（WebSocket 只订阅建币）、dexscreener_poll、replay
  providers/   数据提供者：solana_rpc（只读 RPC）、dexscreener、jupiter（仅报价，sell_route 用）
  checks/      筛选：检查框架（外部数据录制/重放、批量）、阶段 A/B/C 检查插件、流水线
  strategy/    策略与退出规则
  risk/        风控（唯一能批准订单的模块）与风控规则插件
  execution/   模拟券商、成交定价、成交模型；实盘接口只有骨架（全部 NotImplementedError）
  tracking/    读价服务（批量、录制/重放）、持仓监控、结果跟踪
  analytics/   推送量/额度估算；报告（阶段 4）
tools/         录制真实数据、提取 IDL 子集的脚本（只用官方公共 RPC）
tests/         测试（fixtures/pump/ 是录制的真实公开数据）
docs/          需求原文、已确认决策、设计说明、外部接口核实记录
```
