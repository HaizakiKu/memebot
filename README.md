# memebot

Solana 新币监控 + 筛选 + 模拟交易系统。目标是用数据回答一个问题：
**扣掉所有成本、考虑比专业机器人慢几秒之后，这套筛选规则到底赚不赚钱？**

> ⚠️ 本项目**只做模拟交易（paper）**，不包含任何真实下单功能，不读取、不存储任何钱包私钥或助记词。
> 报告中的"盈利"只是模拟结果，不构成任何投资建议。

当前进度：**阶段 1（数据来源、数据提供者、事件日志）已完成**，等待确认后进入阶段 2（筛选）。
完整的运行说明会在阶段 4 补全。
需求原文见 [docs/SPEC.md](docs/SPEC.md)，已确认的决策见 [docs/DECISIONS.md](docs/DECISIONS.md)，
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
| `memebot run --config config.yaml` | 实时运行 | 阶段 1：只发现并记录新币；筛选和模拟交易在阶段 2、3 加入 |
| `memebot replay [data/journal]` | 用事件日志重放（目录，或单个 `.jsonl` 文件） | 阶段 1：重放"发现"过程 |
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
默认每日预算 HTTP 20 万、WebSocket 10 万，用到 80% 降级、用完当天停止该类请求。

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
  app/         配置加载、命令行、发现运行器
  chain/       链上数据解析：base58、PDA、IDL 解码、pump 事件、联合曲线公式（idl_data/ 是官方 IDL 子集）
  storage/     SQLite 存储（schema.sql 含版本迁移）、事件日志、快照库（防未来数据）
  sources/     新币来源：rpc_logs（WebSocket 只订阅建币）、dexscreener_poll、replay
  providers/   数据提供者：solana_rpc（读联合曲线）、dexscreener
  checks/      筛选检查插件（阶段 2）
  strategy/    策略与退出规则（阶段 3）
  risk/        风控（阶段 3）
  execution/   模拟券商、成交模型、实盘接口骨架（阶段 3）
  analytics/   推送量/额度估算；报告（阶段 4）
tools/         录制真实数据、提取 IDL 子集的脚本（只用官方公共 RPC）
tests/         测试（fixtures/pump/ 是录制的真实公开数据）
docs/          需求原文、已确认决策、外部接口核实记录
```
