-- memebot 数据库结构（SQLite）
--
-- 版本迁移机制：
--   本文件由若干段组成，每段以 "-- @migration N" 开头（N 从 1 开始连续编号）。
--   数据库里用 PRAGMA user_version 记录"已经执行到第几段"。
--   程序启动时只执行编号大于 user_version 的段，每段在一个事务里执行：要么整段成功，要么整段回滚。
--   以后要改表结构：在文件末尾新增一段 "-- @migration N+1"，**不要修改已经发布的旧段**。
--
-- 幂等写入：
--   每张表都有由内容决定的主键（见 core/types.py 的 make_id）。同一条记录重复写入时，
--   主键冲突会被忽略（或按规则更新），所以程序中途退出后重跑不会产生重复数据。
--
-- run_id：
--   每次运行（实时或回放）有一个 run_id。筛选结果、决策、订单、成交、持仓都按 run_id 区分，
--   这样可以在同一批历史数据上用不同规则重跑并比较。
--   tokens（发现的币）和 snapshots（行情快照）是客观观测数据，不区分 run_id。

-- @migration 1

-- 每次运行的信息（报告开头的"诚实声明"会用到）
CREATE TABLE runs (
    run_id        TEXT PRIMARY KEY,
    kind          TEXT NOT NULL,          -- live / replay
    started_ts    REAL NOT NULL,
    finished_ts   REAL,
    commitment    TEXT,                   -- 使用的确认级别 processed / confirmed
    config_json   TEXT NOT NULL DEFAULT '{}',  -- 本次运行的配置（不含任何密钥）
    notes         TEXT NOT NULL DEFAULT ''
);

-- 发现的新币（第一个发现它的来源为准）
CREATE TABLE tokens (
    mint          TEXT PRIMARY KEY,
    source        TEXT NOT NULL,
    detected_ts   REAL NOT NULL,
    symbol        TEXT NOT NULL DEFAULT '',
    name          TEXT NOT NULL DEFAULT '',
    creator       TEXT,
    created_ts    REAL,
    signature     TEXT,
    slot          INTEGER,
    raw_json      TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX idx_tokens_creator ON tokens(creator);
CREATE INDEX idx_tokens_detected ON tokens(detected_ts);

-- 行情快照
CREATE TABLE snapshots (
    mint             TEXT NOT NULL,
    ts               REAL NOT NULL,
    source           TEXT NOT NULL,
    price_sol        REAL,
    price_usd        REAL,
    liquidity_usd    REAL,
    volume_usd       REAL,
    volume_window_s  INTEGER,
    buys             INTEGER,
    sells            INTEGER,
    market_cap_usd   REAL,
    quality          TEXT NOT NULL,
    extra_json       TEXT NOT NULL DEFAULT '{}',
    PRIMARY KEY (mint, ts, source)
);

-- 每一次检查的结果（包括不通过的）
CREATE TABLE check_results (
    run_id        TEXT NOT NULL,
    mint          TEXT NOT NULL,
    check_name    TEXT NOT NULL,
    ts            REAL NOT NULL,
    stage         INTEGER NOT NULL,
    status        TEXT NOT NULL,          -- pass / fail / no_data / error
    passed        INTEGER NOT NULL,       -- 1 通过，0 不通过
    reason        TEXT NOT NULL,
    data_json     TEXT NOT NULL DEFAULT '{}',
    cost          INTEGER NOT NULL DEFAULT 0,
    duration_s    REAL NOT NULL DEFAULT 0,
    PRIMARY KEY (run_id, mint, check_name, ts)
);
CREATE INDEX idx_check_results_mint ON check_results(mint);

-- 决策记录：为什么放行 / 拒绝
CREATE TABLE decisions (
    run_id        TEXT NOT NULL,
    decision_id   TEXT NOT NULL,
    mint          TEXT NOT NULL,
    layer         TEXT NOT NULL,          -- filter / strategy / risk
    outcome       TEXT NOT NULL,          -- accept / reject
    reason        TEXT NOT NULL,
    ts            REAL NOT NULL,
    account       TEXT NOT NULL DEFAULT '',
    details_json  TEXT NOT NULL DEFAULT '{}',
    PRIMARY KEY (run_id, decision_id)
);
CREATE INDEX idx_decisions_mint ON decisions(mint);

-- 策略产生的交易意图（信号）
CREATE TABLE signals (
    run_id         TEXT NOT NULL,
    intent_id      TEXT NOT NULL,
    mint           TEXT NOT NULL,
    account        TEXT NOT NULL,
    side           TEXT NOT NULL,
    buy_lamports   INTEGER NOT NULL DEFAULT 0,
    sell_fraction  REAL NOT NULL DEFAULT 0,
    reason         TEXT NOT NULL,
    created_ts     REAL NOT NULL,
    strategy       TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (run_id, intent_id)
);

-- 风控批准的订单
CREATE TABLE orders (
    run_id         TEXT NOT NULL,
    order_id       TEXT NOT NULL,
    mint           TEXT NOT NULL,
    account        TEXT NOT NULL,
    side           TEXT NOT NULL,
    buy_lamports   INTEGER NOT NULL DEFAULT 0,
    sell_fraction  REAL NOT NULL DEFAULT 0,
    approved_ts    REAL NOT NULL,
    decision_id    TEXT NOT NULL,
    PRIMARY KEY (run_id, order_id)
);

-- （模拟）成交
CREATE TABLE fills (
    run_id                 TEXT NOT NULL,
    order_id               TEXT NOT NULL,
    mint                   TEXT NOT NULL,
    side                   TEXT NOT NULL,
    account                TEXT NOT NULL,
    status                 TEXT NOT NULL,     -- filled / failed
    requested_ts           REAL NOT NULL,
    fill_ts                REAL NOT NULL,
    delay_s                REAL NOT NULL,
    price_sol              REAL,
    sol_lamports           INTEGER NOT NULL DEFAULT 0,
    token_amount           INTEGER NOT NULL DEFAULT 0,
    trade_fee_lamports     INTEGER NOT NULL DEFAULT 0,
    network_fee_lamports   INTEGER NOT NULL DEFAULT 0,
    priority_fee_lamports  INTEGER NOT NULL DEFAULT 0,
    slippage_bps           REAL NOT NULL DEFAULT 0,
    quality                TEXT NOT NULL,
    failure_reason         TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (run_id, order_id)
);

-- 持仓（会随时间更新：同一主键再次写入时覆盖为最新状态）
CREATE TABLE positions (
    run_id             TEXT NOT NULL,
    position_id        TEXT NOT NULL,
    account            TEXT NOT NULL,
    mint               TEXT NOT NULL,
    status             TEXT NOT NULL,         -- open / closed
    opened_ts          REAL NOT NULL,
    token_amount       INTEGER NOT NULL,
    cost_lamports      INTEGER NOT NULL,
    proceeds_lamports  INTEGER NOT NULL DEFAULT 0,
    entry_price_sol    REAL,
    peak_price_sol     REAL,
    closed_ts          REAL,
    exit_reason        TEXT NOT NULL DEFAULT '',
    updated_ts         REAL NOT NULL DEFAULT 0,
    PRIMARY KEY (run_id, position_id)
);

-- 被限流 / 超时 / 预算超限的记录
CREATE TABLE rate_limit_events (
    run_id       TEXT NOT NULL,
    event_id     TEXT NOT NULL,
    provider     TEXT NOT NULL,
    ts           REAL NOT NULL,
    kind         TEXT NOT NULL,
    attempt      INTEGER NOT NULL DEFAULT 0,
    wait_s       REAL NOT NULL DEFAULT 0,
    detail       TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (run_id, event_id)
);

-- 每日额度用量（按 UTC 日期、按类别；不区分 run_id，因为额度是账户级的）
CREATE TABLE budget_usage (
    day          TEXT NOT NULL,
    category     TEXT NOT NULL,
    credits      REAL NOT NULL DEFAULT 0,
    bytes        INTEGER NOT NULL DEFAULT 0,
    calls        INTEGER NOT NULL DEFAULT 0,
    updated_ts   REAL NOT NULL DEFAULT 0,
    PRIMARY KEY (day, category)
);

-- @migration 2
-- 阶段 3：成交记录增加"代币账户租金"；新增"结果跟踪"表

ALTER TABLE fills ADD COLUMN rent_lamports INTEGER NOT NULL DEFAULT 0;

-- 结果跟踪：对通过筛选的币（以及阶段 3 第二步的对照组），在固定币龄的"锚点"和之后的检查点记录价格，
-- 并按同一套成交模型算"假设在锚点买入、在该检查点卖出"的净收益
CREATE TABLE outcomes (
    run_id          TEXT NOT NULL,
    mint            TEXT NOT NULL,
    grp             TEXT NOT NULL,          -- passed（通过筛选）/ control（对照组）
    label           TEXT NOT NULL,          -- anchor / 1m / 5m / 30m / 60m / 24h
    planned_ts      REAL NOT NULL,
    read_ts         REAL,                   -- 实际读到的时刻（没读到为 NULL）
    price_sol       REAL,
    liquidity_sol   REAL,
    liquidity_usd   REAL,
    quality         TEXT NOT NULL DEFAULT '',
    source          TEXT NOT NULL DEFAULT '',
    migrated        INTEGER NOT NULL DEFAULT 0,
    net_return      REAL,                   -- 假设锚点买入、此刻卖出的净收益率（扣全部成本）
    rugged          INTEGER NOT NULL DEFAULT 0,  -- 是否达到"归零/跑路"判定
    note            TEXT NOT NULL DEFAULT '',
    details_json    TEXT NOT NULL DEFAULT '{}',
    PRIMARY KEY (run_id, mint, grp, label)
);
CREATE INDEX idx_outcomes_grp ON outcomes(grp, label);

