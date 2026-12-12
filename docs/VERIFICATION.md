# 外部接口核实记录（阶段 1–3）

本文记录本项目用到的每一项外部事实：**结论、官方出处、以及是否用真实录制数据验证过**。
凡是没有官方出处、也没有用真实数据验证的，标为 `TODO(需核实)`。

- 核实日期：2026-12-06
- 真实数据：`tests/fixtures/pump/`，2026-12-06 用官方公共 RPC 录制（UTC 05:33–06:23 的建币签名，
  06:22–06:24 录制交易与账户），详见 `manifest.json`。只含公开链上数据和公开 API 返回，
  DexScreener 返回里的第三方网址已替换为占位符。录制脚本：`tools/record_fixtures.py`。
- 本次录制共发出公共 RPC 请求 52 个（另有调试阶段约 57 个），DexScreener 3 个；全部经过同一个限流器
  （每秒 1 个、并发 1）。公共 RPC 对 `getTransaction` 偶尔返回 429，限流器按 10 秒退避后成功。
- 录制**没有使用任何 QN_* 环境变量**（脚本里只允许 `api.mainnet-beta.solana.com` 和 `api.dexscreener.com`，
  其他地址直接拒绝）。

---

## 1. 能否"只订阅建币事件"——可以（有证据）

### 订阅方式

```json
{"jsonrpc":"2.0","id":1,"method":"logsSubscribe",
 "params":[{"mentions":["TSLvdd1pWpHVjahSpsvCXUbgwsL3JAcvokwaKt1eokM"]},{"commitment":"confirmed"}]}
```

`TSLvdd1p...` 是 pump 程序的 `mint_authority` PDA（种子 `["mint-authority"]`）。

### 为什么这样只会收到建币交易

| 论据 | 出处 |
|---|---|
| `mint_authority` 账户只出现在 `create` 和 `create_v2` 两条指令里（其他指令的账户列表都没有它） | 官方 IDL：[pump-public-docs @ e244b35 / idl/pump.json](https://github.com/pump-fun/pump-public-docs/blob/e244b35ba70864c029411e81ed1bbd4dee4d2926/idl/pump.json)；`docs/instructions/COIN_CREATION.md` 第 2 个账户 |
| `mentions` 只接受**一个**地址，订阅"账户列表中出现该地址的交易"的日志 | Solana 官方文档 [logsSubscribe](https://solana.com/docs/rpc/websocket/logssubscribe)；QuickNode [logsSubscribe](https://www.quicknode.com/docs/solana/logsSubscribe) |
| 节点的判断口径：交易的 `account_keys()`（含地址查找表加载的账户）里出现该地址即推送；**执行失败的交易也会推送** | Agave 源码 `runtime/src/bank.rs` 的 `collect_transaction_logs`（[anza-xyz/agave @ 1e809a7](https://github.com/anza-xyz/agave/blob/1e809a7adad6b413f70c3e2171ab7a89b4fa9e87/runtime/src/bank.rs)，约 4413–4458 行）；`rpc/src/rpc_pubsub.rs` 中 mentions 只允许 1 个地址（[agave v4.3.2 #L485](https://github.com/anza-xyz/agave/blob/v4.3.2/rpc/src/rpc_pubsub.rs#L485)） |

### 用真实数据验证（`tests/test_chain_pump.py`）

- 33 笔建币交易（含 3 笔失败的）**全部**在账户列表里含 `mint_authority`。
- 10 笔普通买卖交易**都不含** `mint_authority`，所以买卖不会被推送。
- 建币事件 `CreateEvent` **出现在日志的 `Program data:` 行里**，所以 `logsSubscribe` 推送的日志本身就够用，
  **不需要再花 HTTP 额度调用 `getTransaction`**。
- pump 同时还用 Anchor 的 `emit_cpi!` 把同样的事件写进内部指令（自调用）；真实数据中两边内容完全一致。
- ⚠️ **失败的建币交易也会被推送，而且日志里可能已经有 `CreateEvent`**（建币指令成功、后面的买入指令失败，
  整笔交易回滚，这个币并不存在）。真实样本里就有这种情况。数据源必须按推送里的 `err` 字段丢弃这些交易。

### 推送量与额度估算（`src/memebot/analytics/subscription_estimate.py`，测试会用录制数据重算）

| 项目 | 只订阅建币（mentions=mint_authority） | 订阅全部 pump 程序日志（对比） |
|---|---|---|
| 样本 | 最近 1000 笔建币，跨度 2980 秒 | 最近 1000 笔涉及 pump 程序的交易，跨度约 2 秒（区块时间精度 1 秒，只能看数量级） |
| 推送频率 | **约 0.34 笔/秒 ≈ 2.9 万笔/天**（其中 6.6% 是失败交易） | 约 500 笔/秒 ≈ 4300 万笔/天（62% 是失败交易） |
| 每条推送大小 | 平均 **约 9.1 KB**（中位 9.8 KB，95% 分位 12.6 KB，最大 15.6 KB；33 笔样本） | 用 10 笔买卖交易估：平均约 3.0 KB |
| 每天数据量 | 约 264 MB | 约 131 GB |
| 每天 QuickNode 额度 | **约 4.0 万** | 约 **1970 万**（超过整个试用期 1000 万额度的两倍，一天就用完） |

计算方法：每条推送按 `logsNotification` 的结构（官方文档示例）用录制交易的日志还原成紧凑 JSON，
加 4 字节 WebSocket 帧头。额度按 QuickNode 的"未压缩数据量"计费：**0.1 MB = 15 额度**，
官方示例"约 100 字节 ≈ 0.015 额度"说明按 100,000 字节/0.1 MB 计
（[QuickNode Solana WebSocket Billing](https://www.quicknode.com/docs/solana/websocket-billing)，2026-10-21 更新）。

结论：只订阅建币每天约 4 万额度，在 `config.example.yaml` 给 WSS 的每日 10 万预算之内；订阅全量日志不可行。
这些数字只代表录制当时约 50 分钟的市场热度，热度变化时会成比例变化——运行时会按实际字节数记账并降级。

### ⚠️ 一个重要的推论（需要在阶段 2/3 决定）

建币约 2.9 万个/天，而 QuickNode 每个 HTTP 方法调用 30 额度（见第 5 节）。**如果对每个新币都做哪怕一次
HTTP 查询，每天就要约 87 万额度**，远超每日 HTTP 预算（20 万）。所以：
- 先用推送里已有的免费信息（建币事件字段：是否 SOL 报价、mayhem、初始买入量、创建者等）做第一层过滤；
- 必须查链时尽量用 `getMultipleAccounts` 批量（一次最多 100 个账户，仍只算 30 额度）；
- t+d 时刻的价格：可以批量读联合曲线账户，或者对少量候选币单独 `logsSubscribe` 其联合曲线地址，
  从 `TradeEvent` 里直接拿到成交后的储备量（每条约 3 KB ≈ 0.45 额度）。

这属于阶段 2/3 的设计选择，届时给出具体方案和额度估算请你确认。

> 阶段 2 的做法（负责人已确认，见 DECISIONS 第 9 节）：免费检查在前、批量查询、额度闸门。估算见 [DESIGN.md](DESIGN.md) 第 4 节。

---

## 2. 程序地址（写在 `config.example.yaml` 的 `chain.pump`，代码里不硬编码）

| 名称 | 地址 | 出处 / 验证 |
|---|---|---|
| pump 程序 | `6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P` | 官方 IDL `address` 字段；真实交易中确认 |
| pump_fees 程序 | `pfeeUxB6jkeY1Hxd7CsFCAjcbHA9rWtchMGdZ6VojVZ` | 官方 `idl/pump_fees.json` `address` 字段；真实交易中确认 |
| Global | `4wTV1YmiEkRvAtNtsSGPtUrqRYQMe5SKy2uB4Jjaxnjf` | 官方 `docs/PUMP_PROGRAM_README.md`；我们的 PDA 推导结果与之一致（测试） |
| mint_authority | `TSLvdd1pWpHVjahSpsvCXUbgwsL3JAcvokwaKt1eokM` | PDA `["mint-authority"]`（官方 COIN_CREATION.md）；出现在全部真实建币交易中 |
| event_authority | `Ce6TQqeHC9p8KetsN6JsjHK7UTZk7nasjjnr7XxXp9F1` | PDA `["__event_authority"]`（Anchor `#[event_cpi]`，官方 COIN_CREATION.md 第 15 项） |
| FeeConfig | `8Wf5TiAheLUqBrKXeYg2JtAFFMWtKdG2BSFgqUcPVwTt` | pump_fees 程序下 PDA `["fee_config", pump 程序]`（官方 BUY.md 第 23 项）；真实账户可按 IDL 解码 |
| SPL Token 程序 | `TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA` | 官方 IDL `create` 指令 `token_program` 账户的固定地址 |
| Token-2022 程序 | `TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb` | 官方 IDL `create_v2` 指令；真实样本 30 个新币全部用它 |
| 关联代币账户程序 | `ATokenGPvbdGVxr1b2hvZbsiqW5xWH25efTNsLJA8knL` | 官方 IDL；用它推导的联合曲线 ATA 在每笔真实建币交易里都出现（测试） |
| Mayhem 程序 | `MAyhSmzXzV1pTf7LsNkrNwkWKTo4ougAJ1PPg47MD4e` | 官方 COIN_CREATION.md 第 10 项 |

加载配置时，`mint_authority / global_account / event_authority / fee_config` 会用 PDA 算法从程序地址重新推导并比对，
抄错会直接报错。

PDA 算法：对 bump 从 255 往下试，`sha256(种子… + [bump] + 程序地址 + "ProgramDerivedAddress")` 不在 ed25519 曲线上即为结果。
正确性用官方给出的 Global 地址和 30 个真实联合曲线地址验证。

---

## 3. 事件与账户结构（以官方 IDL 为准）

- 来源：[pump-fun/pump-public-docs](https://github.com/pump-fun/pump-public-docs) 提交
  `e244b35ba70864c029411e81ed1bbd4dee4d2926` 的 `idl/pump.json`（sha256 `a6c28543…a09c7`）与
  `idl/pump_fees.json`（sha256 `6b9fa3ec…02b29`）。
- 该仓库**没有 LICENSE 文件**，所以不把整份 IDL 放进本仓库；`tools/extract_idl_subset.py` 只提取用到的部分，
  写入 `src/memebot/chain/idl_data/*_subset.json`，并在文件里记录出处、提交号和校验和。程序升级后重新运行该工具即可。
- 解码器 `src/memebot/chain/idl.py` 按 IDL 动态解码，**不手写字段**。

| 结构 | 鉴别码（8 字节） | 真实数据验证 |
|---|---|---|
| `CreateEvent` | `[27,114,169,77,222,235,99,118]` | 32 条（含 2 笔失败交易日志里的）全部按 IDL 精确解码（不缺字段、不多字节） |
| `TradeEvent` | `[189,219,127,211,78,230,97,238]` | 41 条全部精确解码 |
| `CompleteEvent` | `[95,114,97,156,212,46,152,8]` | 样本中未出现（毕业事件），`TODO(需核实)`：待录到毕业交易时验证 |
| `BondingCurve` 账户 | `[23,183,248,55,96,216,172,96]` | 30 个真实账户解码成功 |
| `Global` 账户 | `[167,232,232,177,200,108,114,127]` | 解码成功，长度与 IDL 完全一致 |
| `FeeConfig` 账户 | `[143,52,146,187,219,123,76,155]` | 解码成功；账户末尾 3920 字节为预留的 0 填充 |

`CreateEvent` 字段：name, symbol, uri, mint, bonding_curve, user, creator, timestamp, virtual_token_reserves,
virtual_sol_reserves, real_token_reserves, token_total_supply, token_program, is_mayhem_mode, is_cashback_enabled,
quote_mint, virtual_quote_reserves, creator_fee_bps, is_holder_reward, depth。

**旧数据兼容**：官方 README 说明，程序升级只在结构末尾追加字段，旧账户缺少的尾部字段按 `0 / false / Pubkey::default()` 读取。
解码器照此处理并在结果中标记 `missing_fields`；如果数据在某个字段中间被截断则报错。

**Anchor 事件的两种发出方式**：`emit!` 写日志 `Program data: <base64>`；`emit_cpi!` 写自调用内部指令，
数据前缀 `EVENT_IX_TAG = 0x1d9acb512ea545e4`（小端存放）——出处 Anchor 源码
[lang/src/event.rs](https://github.com/solana-foundation/anchor/blob/master/lang/src/event.rs)，并在真实内部指令中确认。

### 真实样本里看到的情况（影响后续检查）

30 个成功建币的新币中：
- **5 个不是 SOL 报价**（1 个 USDC、2 个 `pumpCm…`、2 个以其他 pump 币报价）。本项目的成交计算只支持 SOL 报价，阶段 2 需要过滤掉它们。
- **14 个是 mayhem 模式**（由 Mayhem 程序的代理账户自动交易；代理的交易**手续费为 0、成交规则也不同**）。
- 5 个是 holder rewards 币（创作者费分给持有人，对买家费率没有影响）。
- 全部用 `create_v2`（Token-2022）。

---

## 4. 联合曲线公式与手续费

### 出处

- 官方 TypeScript SDK [`@pump-fun/pump-sdk`](https://www.npmjs.com/package/@pump-fun/pump-sdk) 4.3.1（MIT 许可）：
  `src/bondingCurve.ts`（getBuyTokenAmountFromSolAmount、getBuySolAmountFromTokenAmount、getSellSolAmountFromTokenAmount、bondingCurveMarketCap）
  和 `src/fees.ts`（computeFeesBps、calculateFeeTier、ceilDiv）。
- 官方文档：`docs/PUMP_PROGRAM_README.md`、`docs/FEE_PROGRAM_README.md`、`docs/BLOCK0_TAX.md`、`docs/instructions/BUY.md`、`SELL.md`。

### 公式（整数运算，与链上一致；实现：`src/memebot/chain/curve.py`）

设成交前虚拟储备为 vSOL、vTok，q 为进入/离开曲线的 SOL（lamports，不含手续费）：

| 操作 | 公式 | 真实数据核对 |
|---|---|---|
| 按代币数量买（`buy`） | q = 代币 × vSOL / (vTok − 代币) + 1 | 20/20 完全一致 |
| 按 SOL 金额买（`buy_exact_sol_in` 等） | 代币 = (q − 1) × vTok / (vSOL + q − 1) | 9/9 完全一致 |
| 卖（`sell`） | q = 代币 × vSOL / (vTok + 代币) | 2/2 完全一致 |
| 协议费、创作者费 | 各自 = ceil(q × 费率 / 10000) | 36/36 完全一致 |
| 买家付出 / 卖家到手 | 买：q + 两项费用；卖：q − 两项费用 | 一致 |
| 建币后第一笔买入的成交前储备 | = Global 的初始储备 | 23/23 一致 |

说明：
- "按 SOL 金额买"的取整，链上实际是用 `q − 1` 计算代币数；SDK 的写法与此差 1 个 lamport。我们以链上实际行为为准。
- 买到曲线尽头时，代币数不超过 `real_token_reserves`。
- 曲线已毕业（`complete` 或虚拟代币储备为 0）时不能在曲线上交易，之后用 DexScreener 价格并标"低精度"（已确认的决策）。
- Mayhem 代理（Mayhem 程序的 `sol-vault` PDA）的交易手续费为 0、成交价也不按上述公式；核对时已排除，模拟时我们按普通用户付费。

### 费率：必须读链上实时值（真实数据与官方文档不一致！）

| 项目 | 官方文档写的 | **录制时链上实际值** |
|---|---|---|
| `Global.fee_basis_points` | README：100 | **95** |
| `Global.creator_fee_basis_points` | — | 5 |
| FeeConfig 档位 | 按市值分档 | 当前只有 1 档：阈值 0，**协议费 95 bps + 创作者费 30 bps，合计 1.25%** |
| `Global.block0_tax_bps` | BLOCK0_TAX.md："目前为 0，直到另行通知" | **100**（真实交易里确实收了） |

- 选档规则（SDK `calculateFeeTier`）：市值低于第一档阈值用第一档，否则取阈值 ≤ 市值的最高档；
  市值 = vSOL × 总量 / vTok（非 mayhem 币总量按 10 亿枚计）。
- 买入时的其他拆分（回购份额 `buyback_fee`、持有人奖励 `holder_rewards`）是**从上述费用中划分**的，不额外收取
  （真实数据：buyback_fee = 协议费 × 50%，holder_rewards = 创作者费）。
- **block0 税**：在建币的同一个槽位内交易（且不是创建者本人）时，协议费率再加 `block0_tax_bps`。真实样本里有 3 笔这样的买入，
  费率 195 bps。我们的模拟入场比建币晚若干秒，不会落在建币槽位里；阶段 3 的成交模型会读取链上的 `created_at_slot`，
  若模拟成交落在建币槽位内则加税。
- 每笔模拟成交还要另算**网络费和优先费**，以及新钱包第一次买某币时的**账户租金**（关联代币账户约 0.002 SOL，
  卖完关闭可退回；用户交易量账户首次 0.0018444 SOL；旧曲线扩容约 0.00028 SOL，见官方 BUY.md 与 BLOCK0_TAX.md）。
  具体数值在阶段 3 写进成本假设并在报告中展示。

---

## 5. RPC 与 API 规则

### Solana JSON-RPC（只用只读方法）

| 事实 | 出处 |
|---|---|
| `getMultipleAccounts` 一次最多 100 个地址 | [官方文档](https://solana.com/docs/rpc/http/getmultipleaccounts) |
| `getSignaturesForAddress` 的 `limit` 为 1–1000，支持 before/until 翻页 | [官方文档](https://solana.com/docs/rpc/http/getsignaturesforaddress) |
| `getTransaction` 的 `maxSupportedTransactionVersion` 可取 0 或 1；设 0 时遇到 v1 交易报错 -32015 | [官方文档](https://solana.com/docs/rpc/http/gettransaction)；录制时实际遇到 v1 交易（43 笔样本中 v1 有 24 笔、v0 15 笔、legacy 4 笔），所以默认取 1 |
| `getTokenLargestAccounts` 返回余额最多的 **20 个**代币账户；结果为 `{context:{slot}, value:[{address, amount(字符串), decimals, uiAmount, uiAmountString}]}`；可带 `{commitment}` 配置 | [QuickNode 文档](https://www.quicknode.com/docs/solana/getTokenLargestAccounts)（原文 "Returns the 20 largest accounts of a particular SPL Token type"）；Solana 官方文档页抓取时返回 429，未能读到原文 |
| 官方公共 RPC 对 `getTokenLargestAccounts` **单独限流**：2026-12-06 带退避重试 5 次、20 秒后换一个 mint 再试，全部返回 429 `Too many requests for a specific RPC call` | 实测。因此测试数据里没有真实的该方法返回，返回格式按上面的文档构造；持仓计算用真实代币账户数据验证 |
| 官方公共 RPC `https://api.mainnet-beta.solana.com` 限制：每 IP 每 10 秒 100 个请求；单个方法每 10 秒 40 个；并发连接 40；每 30 秒 100 MB | [Clusters 文档](https://solana.com/docs/references/clusters)。仅用于录制测试数据，不用于运行 |

### QuickNode（免费试用档）

| 事实 | 出处 |
|---|---|
| Solana 所有 HTTP 方法 30 额度/次；少数方法 2 倍（`getAsset` 等）；4 倍名单里写的是 `getlargestaccounts`、`getsupply`（即查 SOL 大户的 `getLargestAccounts` 和 `getSupply`），**没有点名 `getTokenLargestAccounts`** | [API Credits – Solana](https://www.quicknode.com/api-credits/sol) |
| `getTokenLargestAccounts`（阶段 2 的持仓检查要用）按上面的规则应是 30 额度，但官方没有明确列出。`TODO(需核实)`；本项目**按 4 倍即 120 额度保守记账**（`providers.solana_rpc.params.method_credits`） | 同上；[getTokenLargestAccounts 文档](https://www.quicknode.com/docs/solana/getTokenLargestAccounts) 页面没有写额度 |
| WebSocket 自 2026-07-01 起按未压缩数据量计费：0.1 MB = 15 额度；logsSubscribe 自 2026-05-01 起按此计费 | [WebSocket Billing](https://www.quicknode.com/docs/solana/websocket-billing)、[logsSubscribe](https://www.quicknode.com/docs/solana/logsSubscribe) |
| 试用档：1 个月、1000 万额度、约 15 次/秒、1 个端点 | 用户提供；`TODO(需核实)`：试用条款页面为动态渲染，未能抓到原文 |
| 被 429 的请求是否计费 | `TODO(需核实)`：官方未说明。本项目按"每次尝试都计费"的保守口径记账 |

### DexScreener

| 事实 | 出处 / 验证 |
|---|---|
| `GET /tokens/v1/{chainId}/{逗号分隔的地址，最多 30 个}`，300 次/分钟，返回交易对数组 | [官方 API 文档](https://docs.dexscreener.com/api/reference)；真实调用成功 |
| `GET /token-profiles/latest/v1`，60 次/分钟 | 同上；真实调用成功（30 条，28 条为 Solana） |
| 需求文档里写的 `/latest/dex/tokens/{地址}` **不在当前官方文档中**，但真实调用仍可用（返回 `{"schemaVersion":"1.0.0","pairs":[...]}`） | 默认改用 `/tokens/v1`，路径可配置，两种返回格式都能解析 |
| 返回的价格可能是 `"0"`（录制数据里 1 个币 `priceNative` 为 0）；非 SOL 报价的交易对可能没有 `priceUsd`（5 个里 4 个没有） | 真实数据；代码把 0 价格当作"没有数据" |
| 对 SOL 报价的交易对，`priceUsd ÷ priceNative` 就是 SOL 的美元价：24 个交易对算出的值在 58.58–58.64 之间，相互一致 | 真实数据；因此大多数批次不需要额外请求 SOL 价格 |
| 录到的 30 个新币，录制后约 1–2 分钟查询时**全部已被收录**；`dexId` 为 `pumpfun`，`pairAddress` 就是联合曲线地址；**没有 `liquidity` 字段**；`pairCreatedAt` 等于链上建币的区块时间（所以它不能用来估算 DexScreener 的收录延迟） | 真实数据 |

### Jupiter 报价接口（只给可选检查 `sell_route` 用，默认关闭）

2026-12-06 查阅官方文档（`dev.jup.ag` 已 301 跳转到 `developers.jup.ag`）。

| 事实 | 出处 |
|---|---|
| `GET https://api.jup.ag/swap/v1/quote`；必填 `inputMint`、`outputMint`、`amount`（**最小单位的整数**，"before decimals"）；`slippageBps` 默认 50；`restrictIntermediateTokens` 默认 true | [Get Quote 指南](https://developers.jup.ag/docs/swap-api/get-quote)、[Quote API 参考](https://developers.jup.ag/docs/api-reference/swap/quote) |
| 返回 `inAmount`、`outAmount`（字符串）、`priceImpactPct`（字符串）、`routePlan[{swapInfo{ammKey, label, …}, percent}]` | 同上 |
| **v1 报价接口已标注 "Metis Swap API is no longer actively maintained and has been superseded by Swap V2"**，没有写停用日期 | 同上两页的提示框 |
| 免 key 访问 0.5 次/秒（每分钟 30 次，60 秒滑动窗口）；有 key 时放在 `x-api-key` 请求头；限额按组织计算；超过返回 429 | [API Rate Limit](https://developers.jup.ag/docs/api-rate-limit)、[Plans](https://developers.jup.ag/docs/portal/plans) |
| 文档的账户数说明里列出了 "Pumpfun Bonding Curve" 和 "Pumpfun AMM" 两种 DEX；**没有说明刚创建的联合曲线币能否被路由** | Get Quote 指南 |
| **查不到路由时返回什么，官方没有写明**（参考文档只列了 200 响应）。`TODO(需核实)`；代码把非 200 或空路由都当作"拿不到卖出报价" | 同上 |

### 价格交叉验证：联合曲线 vs DexScreener

两个独立来源对同一批币的价格（录制数据：录制脚本先读链上账户，随后再查 DexScreener，两次查询之间有时间差）：

| 结果 | 数量（24 个 SOL 报价、价格非 0 的币） |
|---|---|
| 完全一致（差异 < 0.5%） | 14 |
| 差异 < 2% | 18 |
| 差异很大（DexScreener 价格是链上的约 1.8–12 倍） | 6 |

一致的部分说明价格公式（虚拟 SOL 储备 ÷ 虚拟代币储备，按 9 位 / 6 位小数换算）与 DexScreener 相同；
差异大的是两次查询之间价格剧烈变化的币（新币前几分钟很常见），这也说明 DexScreener 价格只能作"低精度"参考。
测试 `test_price_agrees_with_dexscreener_for_most_coins` 固定了这个结论。

---

## 6. SPL Token / Token-2022 账户结构（阶段 2，实现：`src/memebot/chain/spl_token.py`）

全部按官方源码逐字段核实（2026-12-06），并用真实录制数据验证。

| 事实 | 出处 / 验证 |
|---|---|
| Mint 基础布局 82 字节：`mint_authority COption<Pubkey>`(36) \| `supply u64` \| `decimals u8` \| `is_initialized bool` \| `freeze_authority COption<Pubkey>`(36)；`COption` 的标签是 4 字节小端 u32（0=无，1=有） | [token interface/src/state.rs](https://raw.githubusercontent.com/solana-program/token/main/interface/src/state.rs) |
| 代币账户基础布局 165 字节：`mint`(32) \| `owner`(32) \| `amount u64` \| `delegate COption`(36) \| `state u8`（0 未初始化 / 1 正常 / 2 冻结） \| `is_native COption<u64>`(12) \| `delegated_amount u64` \| `close_authority COption`(36)；多签账户 355 字节 | 同上 |
| Token-2022 扩展：基础数据之后补 0 到 165 字节，第 165 字节是账户类型（1=Mint，2=Account），第 166 字节起是 TLV（类型 u16 小端 + 长度 u16 小端 + 数据），类型 0 表示结束 | [token-2022 interface/src/extension/mod.rs](https://raw.githubusercontent.com/solana-program/token-2022/main/interface/src/extension/mod.rs) |
| 扩展类型编号（`#[repr(u16)]`，按声明顺序）：1 TransferFeeConfig、6 DefaultAccountState、7 ImmutableOwner、9 NonTransferable、12 PermanentDelegate、14 TransferHook、18 MetadataPointer、19 TokenMetadata、26 Pausable、27 PausableAccount、28 PermissionedBurn 等（完整列表见代码 `ExtensionType`） | 同上 |
| 各扩展的数据布局：TransferFeeConfig = 2 个地址 + `withheld u64` + 新旧两组 `TransferFee{epoch u64, maximum_fee u64, basis_points u16}`（共 108 字节）；TransferHook = `authority`(32) + `program_id`(32)；PermanentDelegate = 32 字节地址；DefaultAccountState = 1 字节状态；Pausable = `authority`(32) + `paused`(1)；NonTransferable 无数据 | [token-2022 interface/src/extension/](https://github.com/solana-program/token-2022/tree/main/interface/src/extension) 下各扩展的源码 |
| 扩展里的可选地址（`OptionalNonZeroPubkey` / `MaybeNull`）是 32 字节，全 0 表示"没有" | 同上；真实数据里的 MetadataPointer 验证过 |
| ATA 地址 = PDA(`[钱包, 代币程序, mint]`, ATA 程序 `ATokenGPvbdGVxr1b2hvZbsiqW5xWH25efTNsLJA8knL`) | [associated-token-account interface/src/address.rs](https://raw.githubusercontent.com/solana-program/associated-token-account/main/interface/src/address.rs)；真实数据：每笔建币交易里都有用它推导的联合曲线 ATA（测试） |

### 真实数据里看到的情况（`tests/test_chain_spl_token.py`）

- 录到的 30 个 pump 新币**全部**是 Token-2022，只有 MetadataPointer + TokenMetadata 两个扩展；增发权限、冻结权限**全部已撤销**；
  小数位 6；供应量：普通币 10 亿枚（16 个），Mayhem 币 20 亿枚（14 个）。
  所以"权限已撤销""没有危险扩展"这几项检查对当前 pump 新币基本都会通过，它们主要是防止以后规则变化或其他来源的币。
- 补录的 16 个 ATA（8 个币的创建者 ATA 和联合曲线 ATA，`tools/record_holders.py`，1 次请求）：
  联合曲线 ATA 8 个全部存在；创建者 ATA 只有 2 个存在且余额都是 0（创建者没买或已卖出并关闭账户）。
  Token-2022 的 ATA 是 170 字节，自带 ImmutableOwner 扩展（持有人不可更改）。

---

## 8. 交易成本（阶段 3，模拟成交用）

solana.com 的文档页抓取时全部返回 429，以下改用 Anza（Solana 验证者客户端）的文档和源码核实（2026-12-12）。

| 事实 | 出处 |
|---|---|
| 基础网络费：每个签名 5000 lamports（`DEFAULT_TARGET_LAMPORTS_PER_SIGNATURE`/`lamports_per_signature`） | [anza-xyz/solana-sdk fee-structure/src/lib.rs](https://github.com/anza-xyz/solana-sdk/blob/master/fee-structure/src/lib.rs) |
| 优先费 = 计算单元上限 × 计算单元价格（micro-lamports）；失败的交易同样收费 | [Anza 文档：Transaction Fees](https://docs.anza.xyz/implemented-proposals/transaction-fees) |
| 免租押金 = (128 + 账户字节数) × 6960 lamports（`ACCOUNT_STORAGE_OVERHEAD = 128`、`DEFAULT_LAMPORTS_PER_BYTE = 6960`，SIMD-0194 后阈值为 1） | [anza-xyz/solana-sdk rent/src/lib.rs](https://github.com/anza-xyz/solana-sdk/blob/master/rent/src/lib.rs) |
| pump 新币是 Token-2022，代币账户（含扩展）170 字节 → 押金 (128 + 170) × 6960 = 2,074,080 lamports；关闭账户时退回 | 上式；170 字节来自录制的真实代币账户（`tests/fixtures/pump/holders.json`） |
| 优先费的实际水平没有官方固定值，默认 0.001 SOL/笔是示例值；抢新币的机器人常常出更高的价 | `TODO(需核实)`：实时运行时可以从建币交易附近的成交里统计 |

## 7. 待核实清单（TODO）

1. `CompleteEvent`（毕业）尚未在真实数据中出现，待录到后验证解码。
2. QuickNode 对 429 请求是否计费；试用条款原文。
3. DexScreener 对新币的收录延迟（需要在运行时测量：从我们发现新币到 DexScreener 能查到的时间）。
4. 本文的推送量估算来自约 50 分钟的样本。负责人可以用 `memebot run --duration 3600` 在自己的机器上跑 1 小时，
   结束时的汇总会给出真实的推送字节数和额度消耗，用来校正估算。
5. 链上和 DexScreener 价格差异大的 6 个币，是否全部是"两次查询之间价格变化"所致，需要用同时刻的数据再验证
   （阶段 3 记录快照时会同时保存两个来源，可以直接对比）。
6. QuickNode 对 `getTokenLargestAccounts` 的额度（官方未明确列出；暂按 120 记账），以及它在 QuickNode 上的真实返回
   （公共 RPC 对它单独限流，没能录到）。第一次实时运行后可以从 `memebot run` 结束时的额度汇总核对。
7. Jupiter 报价接口查不到路由时的返回格式，以及它对刚创建的联合曲线币的覆盖情况（`sell_route` 默认关闭）。
8. 持仓样本（`tests/fixtures/pump/holders.json`）是建币几小时后录的，不是建币后几秒的状态；
   建币后几秒内的持币分布要等实时运行积累数据后再看。
9. 默认阈值（`config.example.yaml` 的 `checks`、`exits`、`risk_rules`）全部未经验证。
10. 毕业后（PumpSwap）的手续费：暂按 125 bps 记（`trading.paper.post_migration_fee_bps`）。
11. 典型的优先费水平（默认 0.001 SOL/笔是示例值）。
12. `getSignaturesForAddress`、`getTransaction` 在 QuickNode 上的额度和返回字段（第二步的历史重建要用；
    抓官方文档时 429，没能重新核实）。
13. 第 8 节"交易成本"中销毁比例等细节没有核实（不影响模拟：我们只关心付出的总额）。
