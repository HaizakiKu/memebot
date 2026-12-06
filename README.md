# memebot

Solana 新币监控 + 筛选 + 模拟交易系统。目标是用数据回答一个问题：
**扣掉所有成本、考虑比专业机器人慢几秒之后，这套筛选规则到底赚不赚钱？**

> ⚠️ 本项目**只做模拟交易（paper）**，不包含任何真实下单功能，不读取、不存储任何钱包私钥或助记词。
> 报告中的"盈利"只是模拟结果，不构成任何投资建议。

当前进度：**阶段 0（项目骨架）已完成**。完整的运行说明会在阶段 4 补全。
需求原文见 [docs/SPEC.md](docs/SPEC.md)，规划阶段确认的决策见 [docs/DECISIONS.md](docs/DECISIONS.md)。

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
| `memebot run --config config.yaml` | 实时：发现 → 筛选 → 模拟交易 | 阶段 3 |
| `memebot replay data/journal/xxx.jsonl` | 用历史事件重放 | 阶段 3 |
| `memebot report [--csv out.csv]` | 输出分析报告 | 阶段 4 |

## 开发

```bash
pytest          # 运行全部测试（测试中禁止访问外部网络）
ruff check .    # 代码检查
ruff format .   # 代码格式化
```

## 目录结构

```
src/memebot/
  core/        核心类型、插件注册表、时钟、日志脱敏、限流器、额度预算
  app/         配置加载、命令行
  storage/     SQLite 存储（schema.sql 含版本迁移）
  sources/     新币来源（阶段 1）
  providers/   行情与链上数据（阶段 1）
  checks/      筛选检查插件（阶段 2）
  strategy/    策略与退出规则（阶段 3）
  risk/        风控（阶段 3）
  execution/   模拟券商、成交模型、实盘接口骨架（阶段 3）
  analytics/   报告（阶段 4）
tests/         测试
docs/          需求原文与已确认决策
```
