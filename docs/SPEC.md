# 任务：构建模块化的 Solana 新币监控 + 筛选 + 模拟交易系统（项目名 memebot）

## 0. 工作方式（先读这一节）

- 你是资深 Python 工程师。请用**中文**和我交流，代码标识符用英文，代码注释用中文，解释要通俗，我是初学者。
- 先读完本文件，**先输出实施计划**（分阶段、每阶段的产出和测试），等我确认后再动手写代码。
- 每完成一个模块：跑测试 → 用几句话告诉我改了什么 → 再继续。小步 `git commit`。
- 凡是外部接口的细节（程序地址、事件格式、API 字段、限流规则），**必须联网查官方文档核实，不要凭记忆**。查不到的写成 `TODO(需核实)` 并在总结里告诉我。
- 新增第三方依赖前先说明理由，优先使用标准库。
- 遇到需求冲突或不确定，停下来问我，不要自行猜测。

## 1. 目标

构建一套可插拔的流水线：

1. **发现**：实时发现 Solana 上新发行的 meme 币（pump.fun 为首个来源，其余平台后续接入）。
2. **筛选**：用一组可配置的检查规则过滤明显的骗局和低质量币。
3. **模拟交易**：对通过筛选的币，按真实价格、滑点、手续费和**延迟**做模拟买卖，完整记录结果。
4. **分析**：输出报告，回答一个核心问题：**扣掉所有成本、考虑我比专业机器人慢几秒之后，这套规则到底赚不赚钱？**

系统必须**为日后实盘预留清晰的接口**，但**当前阶段不实现任何实盘功能**。

## 2. 硬性约束（不可违反）

1. **不实现任何真实下单**。不得编写、调用任何会发送链上交易的代码。`LiveBroker` 只留接口骨架，方法体 `raise NotImplementedError`。
2. **不请求、不读取、不存储任何钱包私钥或助记词**。项目里不应出现私钥相关的变量赋值。
3. 只使用**只读**的 RPC 方法和 WebSocket 订阅。
4. **密钥与端点地址**（QuickNode 的 HTTP/WSS 地址里带有密钥）只从环境变量或 `.env` 读取：`QN_HTTP_URL`、`QN_WSS_URL`。`.env` 必须在 `.gitignore` 中；日志、报错、测试输出里**不得打印完整地址**，需脱敏（只显示域名）。
5. 默认运行模式是 `paper`。任何会让系统进入实盘模式的开关，当前阶段都不要实现。
6. 测试**不得访问真实网络**，全部用假数据和录制数据。
7. 只在 `paper` 模式下报告“盈利”，且必须同时展示样本量和成本假设，禁止输出任何“推荐买入”类结论。

## 3. 技术栈

Python 3.11+；`asyncio`；`websockets`；`httpx`；`pydantic` v2（或 dataclass，由你权衡后告诉我）；`PyYAML`；标准库 `sqlite3`；`argparse`；`pytest` + `pytest-asyncio`；`ruff`。目录用 `src/` 布局，`pyproject.toml` 管理依赖。

## 4. 目录结构

```
memebot/
  pyproject.toml
  README.md                 # 中文，怎么安装、配置、运行
  DESIGN.md                 # 中文，架构说明 + “如何新增一个插件”的步骤
  config.example.yaml
  .env.example              # 只写变量名，不写值
  .gitignore
  src/memebot/
    core/        types.py  registry.py  ratelimit.py  clock.py  logging.py
    sources/     base.py  rpc_logs.py  dexscreener_poll.py  replay.py
    providers/   base.py  dexscreener.py  solana_rpc.py
    checks/      base.py  pipeline.py  ...各个检查插件
    strategy/    base.py  simple.py  exits.py
    risk/        base.py  manager.py  rules.py
    execution/   base.py  paper.py  fill_models.py  live_stub.py
    storage/     base.py  sqlite.py  schema.sql  journal.py
    analytics/   report.py  metrics.py
    app/         config.py  runner.py  cli.py
  tests/
```

## 5. 核心设计：一切皆插件

- 所有可替换的部分都定义为 `Protocol` / 抽象基类，用**注册表**加载：

  ```python
  @register("check", "mint_authority")
  class MintAuthorityCheck: ...
  ```

- 启用哪些插件、顺序、参数，**全部写在 `config.yaml`**。新增或移除一个检查规则，只改配置或新增一个文件，不改主流程。
- 模块之间只通过 `core/types.py` 里的数据类型通信，**禁止跨层直接调用**（例如策略不能直接调用 broker）。
- 所有时间通过 `clock.py` 的 `Clock` 接口获取，测试里可注入假时钟。

### 5.1 核心数据类型（core/types.py）

`TokenEvent`（mint、symbol、来源、检测时间、原始数据）、`Snapshot`（时间戳、价格、流动性、成交量、买卖笔数、市值）、`CheckResult`（name、passed、reason、data、cost）、`OrderIntent`（mint、方向、金额、理由）、`ApprovedOrder`（由风控产生）、`Fill`、`Position`、`Decision`（记录每个币为什么被放行或拒绝）。

**防未来数据（lookahead）**：每个 `Snapshot` 都带时间戳，策略和检查在时刻 *t* 只能看到 ≤ *t* 的数据。为此写专门的测试。

### 5.2 各层接口

| 层 | 接口 | 说明 |
|---|---|---|
| sources | `async stream() -> AsyncIterator[TokenEvent]` | 发现新币。要处理断线重连、事件去重、重连后补漏 |
| providers | `async get_snapshot(mint) -> Snapshot` | 行情和链上数据。统一限流、重试、缓存 |
| checks | `async run(token, ctx) -> CheckResult` | 声明 `stage` 和 `cost`（预计 RPC 次数） |
| strategy | `on_token(...) -> list[OrderIntent]`；`on_position(...) -> list[OrderIntent]` | 只产生“意图”，不下单 |
| risk | `approve(intent, state) -> ApprovedOrder \| Rejection` | **唯一**能产生 `ApprovedOrder` 的地方 |
| execution | `async submit(order: ApprovedOrder) -> Fill`；`positions()`；`balance()` | `PaperBroker` 实现；`LiveBroker` 只留骨架 |
| storage | Repository 接口 | `sqlite` 为首个实现 |

## 6. 数据来源（sources）

1. `rpc_logs`：通过 QuickNode WSS 用 `logsSubscribe` 订阅 pump.fun 程序相关日志，解析出新币 mint。
   - **程序地址和事件结构请联网查官方 IDL 核实**，写进配置，不要硬编码。
   - 确认级别（`processed` / `confirmed`）做成配置项，并在报告里记录所用级别。
   - 必须处理：断线自动重连（指数退避）、重复事件去重、重连后用 HTTP 补抓错过的区块。
2. `dexscreener_poll`：兜底来源，轮询新币资料页。已核实的接口：`GET /token-profiles/latest/v1`（限 60 次/分钟）、`GET /latest/dex/tokens/{addr1,addr2,...}`（每次最多 30 个地址，限 300 次/分钟）。注意它**只覆盖有资料页的币，不是全部新币**，报告里要说明这一点。
3. `replay`：从本地事件日志（JSONL）重放，用于回测和调试，行为必须与实时来源一致。

**事件日志（journal）**：所有原始事件和每次行情快照都先写入 `data/journal/*.jsonl`，再处理。这样以后改规则可以在**同一批历史数据**上重跑比较。

## 7. 限流与稳健性（免费档很紧，这是重点）

- 实测免费档同时发 3 个请求就触发过 429，所以必须有统一的 `RateLimiter`（令牌桶，按提供商分别设置，默认值保守，如 5 次/秒，写进配置）。
- 收到 429：自动退避并重试，不得崩溃，不得丢事件；记录被限流次数，纳入报告。
- 检查按成本排序，**便宜的先跑，不通过就立即停止**（短路），避免浪费 RPC 请求。
- 一切对外调用都有超时。程序收到退出信号时，优雅关闭并落盘。

## 8. 筛选检查（checks）

分三个阶段，每个检查是独立插件，可在配置里开关和调参：

- **阶段 A（零 RPC 成本）**：
  - `age_window`：币龄在设定范围内。
  - `name_filter`：名称/符号黑名单（正则），防冒牌。
  - `creator_history`：同一创建者在本地数据库里已发过很多币则拒绝。
- **阶段 B（行情接口）**：
  - `liquidity_min`：最低流动性（美元）。
  - `volume_min`：最低成交量。
  - `has_real_sells`：是否出现过真实的卖出（只有买、没有卖是危险信号）。
  - `mcap_range`：市值范围。
- **阶段 C（链上 RPC，最贵）**：
  - `mint_authority_revoked`：增发权限已撤销。
  - `freeze_authority_revoked`：冻结权限已撤销。
  - `token_program`：识别是否为 Token-2022，并检测转账手续费、转账钩子、永久代理等扩展，默认遇到就拒绝。
  - `top_holders`：前 N 名持币占比，需**排除流动性池/联合曲线账户**（用配置或启发式识别，并在报告中标注该启发式的局限）。
  - `creator_share`：创建者持仓占比。
- **可选插件（默认关闭）**：`sell_route`，用报价接口确认存在卖出路径。必须在文档里注明：**路由存在不代表一定能卖出**，不能当作“不是貔貅盘”的证明。

**每一次检查的结果都要入库**（包括失败的），以便统计“哪条规则拦掉了多少币、被拦掉的币后来表现如何”。

## 9. 策略（strategy）

- `SimpleEntryExit`：通过全部检查后产生买入意图。参数：单笔金额、入场延迟。
- 退出规则做成插件（`exits.py`）：`StopLoss`、`TakeProfit`、`TrailingStop`、`TimeStop`、`LiquidityDrop`（流动性骤降立即退出）。
- 持仓监控按固定间隔重新取快照，间隔和 RPC 预算写进配置。

## 10. 风控（risk）

`RiskManager` 在策略和 broker 之间，**所有意图必须经过它**。规则也是插件：

- 单笔金额上限、最大同时持仓数、单币冷却期。
- **单日最大亏损**：达到后当日停止开新仓，并记录原因。
- 币种黑名单、全局开关。
- **Kill switch**：只要存在文件 `data/STOP`，立即停止开新仓。
- 每一次批准或拒绝都记录 `Decision`（含原因）。

**类型层面强制**：`Broker.submit` 只接受 `ApprovedOrder`，而 `ApprovedOrder` 只能由 `RiskManager` 构造，防止绕过风控。

## 11. 模拟交易（execution）

`PaperBroker` 必须尽量真实，**宁可悲观，不要乐观**：

- **延迟模拟**：入场价取“检测时刻 + 延迟”时的价格，不是检测当时的价格。配置里允许一个延迟列表（如 `[1, 3, 10, 30]` 秒）做**延迟敏感性扫描**：同一个信号按不同延迟各模拟一遍并分别记录。
- **滑点模型**做成可插拔的 `FillModel`：`ConstantBps`，以及 `LiquidityImpact`（按下单金额占流动性的比例估算冲击，参数可配）。
- **成本**：交易手续费、网络费、优先费，都按配置计入。
- **失败概率**：可配置的交易失败率和被抢跑概率。
- **结果追踪**：对每个入场的币，在 1 分钟、5 分钟、30 分钟、60 分钟、24 小时记录价格和流动性。判定“归零/跑路”的阈值可配置（默认：流动性下降超过 80% 或价格下跌超过 90%）。
- 同时记录“被筛选拒绝的币”后续的表现（只记录，不模拟买入），用来评估筛选规则是否过严或过松。

### 日后实盘的预留（现在只写接口和文档，不写实现）

- `execution/live_stub.py`：`LiveBroker` 的方法签名，包含 `quote()`、`simulate()`、`submit()`、`status()`，全部 `NotImplementedError`。
- 定义 `Signer` 接口（只声明，不实现），说明：密钥永远不进入策略层、不进入日志；将来用独立小额热钱包；每笔交易需有幂等标识、发送前先模拟、发送后对账。
- 在 `DESIGN.md` 里写一份“实盘前必须满足的清单”：模拟盘样本量要求、延迟敏感性结论、风控全部通过、人工逐行审阅 `LiveBroker` 实现等。**这份清单只是文档，不要据此开始实现实盘**。

## 12. 存储（storage）

SQLite，表至少包括：`tokens`、`check_results`、`decisions`、`signals`、`orders`、`fills`、`positions`、`snapshots`、`rate_limit_events`。提供 `schema.sql` 和简单的版本迁移机制。所有写入要幂等，程序中途退出不能留下脏数据。

## 13. 分析与报告（analytics）

命令 `memebot report` 输出（并可导出 CSV）：

- **漏斗**：发现多少币 → 每条规则拦掉多少 → 最终入场多少。
- **收益**：总盈亏、期望值（每笔平均）、**中位数**、胜率、最大回撤、**归零比例**。
- **延迟敏感性**：不同入场延迟下的结果对比。
- **规则贡献**：每条检查规则被拦掉的币后来的表现。
- **诚实声明**：每份报告开头必须列出样本量、时间范围、成本假设、使用的确认级别、被限流次数、数据覆盖局限；样本量不足时明确标注“不足以得出结论”。同时提示**幸存者偏差**和**未来数据泄漏**的风险。

## 14. 命令行

```
memebot run --config config.yaml           # 实时：发现 → 筛选 → 模拟交易
memebot replay data/journal/xxx.jsonl      # 用历史事件重放
memebot report [--csv out.csv]
memebot check-config config.yaml           # 校验配置
memebot stop                               # 创建 data/STOP
```

## 15. 测试要求

- 每个检查插件、风控规则、滑点模型都有单元测试。
- 针对性测试：事件去重；断线重连后补漏；429 退避；kill switch 生效；单日亏损达到上限后停止开仓；`Broker` 拒绝非 `ApprovedOrder`；**未来数据泄漏**（策略拿不到时刻 *t* 之后的快照）；日志和报错中不出现完整端点地址。
- 一个端到端集成测试：用录制好的事件文件重放，断言产生的 `Decision`、`Fill`、`Position` 完全可复现。
- `ruff` 和 `pytest` 必须全部通过。

## 16. 分阶段与验收

1. **阶段 0**：项目骨架、注册表、配置、日志、限流器、存储 + 测试。
2. **阶段 1**：数据来源（rpc_logs、dexscreener_poll、replay）、provider、事件日志。
3. **阶段 2**：全部检查插件 + 流水线 + 决策记录。
4. **阶段 3**：策略、风控、PaperBroker、延迟扫描。
5. **阶段 4**：分析报告、README、DESIGN。
6. **阶段 5（本次不做）**：实盘。除非我明确书面要求，否则不要开始。

每个阶段结束时给我：本阶段做了什么、如何运行、测试结果、已知局限。

## 17. 现在请开始

1. 先通读本文件，列出你**不确定、需要我确认**的问题（不超过 5 个）。
2. 输出分阶段实施计划。
3. 等我回复“确认”之后，再开始阶段 0。
