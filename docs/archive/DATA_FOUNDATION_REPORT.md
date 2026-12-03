# QuantCore L1 数据基座建设与验收总结报告

> 生成时间：2026-12-02  
> 适用范围：`packages/qcore-data`、`data_lake/` 资产布局、消费管道与自动化同步运维体系

---

## 1. 数据基座资产总览（`data_lake/`，总计 634 MB）

所有运行时资产以规范代码（`600519.SH` / `000001.SZ` / `688981.SH` / `920001.BJ`）、未复权原价、`volume`（股）、`amount`（元）和 PyArrow ZSTD/Snappy 列式存储落盘于 `data_lake/`（已通过 `.gitignore` 隔离入库）：

| 数据文件 | 体积 | 行数 | 标的数量 / 时间跨度 | 数据源与口径说明 |
| :--- | ---: | ---: | :--- | :--- |
| `tier2_smallmain.parquet` | 281.51 MB | 14,596,592 | 4,605 只（`2004-01-01 ~ 2026-12-02`） | TDX TCP 7709 多进程并发拉取 + AkShare 兜底，沪深主板/创业板在轨日线 |
| `tier3_star.parquet` | 14.37 MB | 758,847 | 620 只（`2004-01-01 ~ 2026-12-02`） | 科创板（`688`/`689`）在轨日线 |
| `tier4_beijing.parquet` | 5.25 MB | 286,050 | 357 只（`2004-01-01 ~ 2026-12-02`） | 北交所（`43`/`83`/`87`/`88`/`920`）在轨日线 |
| `delisted.parquet` | 18.20 MB | 914,469 | 326 只（`2004-01-02 ~ 2026-11-12`） | **已弃用 UniQuant 失真源**，改由通达信原始 `*.day` 二进制全量重建 |
| `hot_eod_300d.parquet` | 31.23 MB | 1,646,471 | 5,582 只近 300 交易日 | 冷热双湖滚动热数据，支持盘中合成与 `pre_market_sla.json` 门禁 |
| `indices.parquet` | 77.78 MB | 2,395,186 | 548 只指数 | 全历史基准指数，日常由 `_sync_core_indices` 增量更新 6 只核心指数 |
| `gbbq.parquet` | 0.35 MB | 64,180 | `cat=1` 每股除权除息表 | 10 股换算为每股（`cash`, `split`, `rights`, `r_price`），支持 `--sync-gbbq` 增量同步 |
| `gbbq_raw.parquet` | 3.52 MB | 195,120 | 6,027 只全类别股本变动原始表 | 无损保留全类别字段，供增量无损归并（禁止行数缩水覆盖） |
| `financials_raw_core.parquet` | 25.28 MB | 294,828 | 5,582 只（`1991-12-31 ~ 2026-09-30`） | 保留 24 列核心原始中文财报字段，作为在线增量 YTD 差分底座 |
| `pit_fundamentals.parquet` | 12.83 MB | 257,190 | 5,582 只（`1991-12-31 ~ 2026-09-30`） | Table A：单季度 `revenue_q`/`net_profit_q`/`ocf_q` + 资产负债表与 `total_shares` |
| `pit_cnmm_qar.parquet` | 10.21 MB | 257,190 | 5,582 只（最新公告日 `2026-11-13`） | Table B：13 项 CNMM-QAR 质量特征 + 严格因果 `pit_effective_date`（`ann_date + 1` 交易日） |
| `pit_chip_margin.parquet` | 152.62 MB | 10,360,354 | 5,880 只（`1996-12-31 ~ 2026-12-02`） | 从通达信 `gpsj/gp*.dat`（约 1.6 GB）ZSTD-9 压缩提取（股东户数、两融、北向、质押、日市值） |
| 辅助清单与元数据 | — | — | — | `trade_calendar.csv`、`universe_symbols.json`、`pre_market_sla.json`（`GREEN` 5582/5582）及各类 `*_manifest.json` |

> 注：`data_lake/lake/quotes/daily` 空目录由 `MarketLakeReader` 初始化 `LakeStorageManager` 自动创建，作为单标落盘与降级读取预留目录；生产环境以分层大 Parquet 读写为主。

---

## 2. 建设过程关键工程要点与核心发现

1. **高速高可用 TDX 协议与连接池**（`packages/qcore-data/src/qcore_data/tdxdata_adapter.py`）：
   - 默认合并 `~/.local/share/tdxcfv/drive_c/tc/connect.cfg`（客户端实时测速覆盖层）、`/opt/apps/com.tdx.tdxcfv/files/tc/connect.cfg`、`wyckoff/connect.cfg` 与内置 20 个高速兜底 IP（`DEFAULT_TDX_NODES`）。
   - 解析域名并按 `(ip, port)` 去重后，通过 `HAConnectionPool.probe_all(verify_tdx=True)` 执行完整 `C02 + build_auth + 600519 1-bar` 协议级握手验活（实测 55 个去重节点 `55/55` 存活，最低延迟 `16.87ms`）。
   - 默认 `--workers = max(1, os.cpu_count() - 4)`，采用 `ProcessUniversePool` 多进程 work-stealing + 内存分片写盘 + 线程池并行落盘分层 Parquet 与热湖。

2. **通达信离线日线交叉核验 & 修复 UniQuant 退市股失真**（`packages/qcore-data/src/qcore_data/tdx_day_reader.py`、`scripts/build_delisted_from_day.py`）：
   - 抽样核验 `tier3_star`（80/80）、`tier4_beijing`（80/80）、`tier2_smallmain`（2010+ 150/150；2004–2009 仅 4 只 3–6 根微差）及指数（仅 float32 `0.01` 点舍入微差）全部达标。
   - **关键排雷**：抽样对比 `delisted.parquet` 时发现原 UniQuant 退市股数据 74/80 失真（存在前复权/异常缩放且伪造了 `amount = close * volume`，如 `300186.SZ` 失真为 `15.23`、真实原价应为 `45.72`；`000022.SZ`/`000043.SZ` 失真至 `0.63`/`0.11`）。
   - **根治措施**：新增向量化 `.day` 32 字节（`<IIIIIfII`）解析器 `tdx_day_reader.py`（兼容字面量反斜杠文件名），由本地 `day/*.day` 重建 `delisted.parquet`（326 只 / 914,469 行），重建后 **326/326 全量精确对齐（0 mismatch）**，同时已在 `scripts/import_uniquant_base.py` 默认开启 `--skip-delisted` 防误覆盖保护。

3. **PIT 财务解析关键 Bug 修复与在线增量闭环**（`uniquant_importer.py`、`mootdx_financial.py`）：
   - **修复 YTD 营业收入错配**：`mootdx` 解析 `gpcw*.dat` 去重保留首列时，`营业收入` 为单季值而 `其中：营业收入` 才是与净利润、现金流同口径的 YTD 累计值；已在 `build_table_a_pit_fundamentals(..., is_ytd_cumulative=True)` 强制优先映射 `其中：营业收入`。
   - **修复财报季缓存哈希过期 Bug**：`download_gpcw_zip()` 在文件已缓存但官方 `entry["hash"]` 变化时自动清除旧包重下并重新 MD5 校验，确保季报发布窗口期每日新增公司能实时拉全。
   - **在线增量合库闭环**：`incremental_update_financial_lake()` 将线上拉取的最新 `latest=2` 期核心字段合并回 `financials_raw_core.parquet`（保持同年 Q1–Q4 上下文做正确单季差分，并在无变更时返回 `NO_OP_UNCHANGED` 零写盘跳过），并原子重建 `pit_fundamentals.parquet` 与 `pit_cnmm_qar.parquet`。

4. **通达信 `gpsj` 筹码/两融/北向/每日历史市值扩展提取**（`packages/qcore-data/src/qcore_data/tdx_gpsj_reader.py`、`scripts/build_chip_margin_from_gpsj.py`）：
   - 向量化解析 13 字节小端 `<BIff` 记录，将 1.6 GB 原始 `.dat` 文件提取压缩为 `152.62 MB` ZSTD-9 `pit_chip_margin.parquet`（14 项已验证正交特征）。

5. **全自动每日盘后定时更新管线**（`scripts/run_daily_data_sync.sh`、`scripts/sync_a_share_5200_tdxdata.py`）：
   - 已部署用户 `crontab`：**`20 15 * * 1-5`**（工作日 `15:20 CST`），通过 `flock` 单例防并发锁调用 `sync_a_share_5200_tdxdata.py --mode daily --skip-non-trading --sync-gbbq --sync-financials --financials-latest 2`。
   - 内置 `AShareTradeCalendar` 非交易日零拉取跳过、`hot_eod_300d.parquet` 三日重叠收窄增量拉取、以及在线财务 MD5 缓存幂等跳过。

---

## 3. 按架构设计提供的消费管道与接口对齐矩阵

遵循 4 层 DAG 架构边界（`check_dag_boundaries.py` 通过）：

| 消费方（下游层） | 数据湖输入 | 核心消费接口 / 类 | 主要职责与契约保证 |
| :--- | :--- | :--- | :--- |
| `qcore-factors` / 回测引擎 | `tier2..4`、`delisted`、`gbbq` | `MarketLakeReader.load_bars(..., adjust="qfq"\|"hfq"\|"none")`、`load_close_panel()` | 按标的/日期下推过滤，自动合并前/后复权因子（防幸存者偏差与分红断层） |
| `qcore-factors`（估值 & 质量） | `pit_fundamentals.parquet`、`pit_cnmm_qar.parquet` | `MarketLakeReader.load_pit_fundamentals()` / `load_pit_cnmm_qar()` -> `PITFinancialBridge` / `build_pit_cnmm_qar_panel` | 严格因果 `pit_effective_date = next_trading_day(ann_date)`，内置银行/券商豁免 |
| `qcore-factors`（筹码/资金面） | `pit_chip_margin.parquet` | `MarketLakeReader.load_pit_chip_margin(symbols, start_date, end_date)` | 提取股东户数、融资融券、北向持股、股权质押与历史每日总市值 |
| 盘中合成与基准对比 | `indices.parquet`、`hot_eod_300d.parquet` | `MarketLakeReader.load_index_bars()`、`HotLakeManager.merge_live_quotes()` | 低延迟实时合流与未登记除权 `>0.5%` 跳空预警 |
| `qcore-execution`（L4 风控执行） | `pre_market_sla.json` | `FreshnessValidator.assert_sla_green()`、`run_pre_market_cli()`、`run_daily_shadow_eod.py` | Fail-Closed 门禁：非 `GREEN` 覆盖率（`<95%`）或 KillSwitch 触发即返回退出码 `2` 阻断下单 |

---

## 4. 脚本对齐清单

- **日常在线增量**：[run_daily_data_sync.sh](scripts/run_daily_data_sync.sh) / [sync_a_share_5200_tdxdata.py](scripts/sync_a_share_5200_tdxdata.py)（含 `--skip-non-trading`、`--sync-gbbq`、`--sync-financials`、`--financials-only`）
- **离线底座建库（按需可复用）**：
  - [build_delisted_from_day.py](scripts/build_delisted_from_day.py)（由通达信 `*.day` 重建干净退市股日线）
  - [build_financials_from_fin.py](scripts/build_financials_from_fin.py)（由 `fin/gpcw*.dat` 构建 PIT 财务三表）
  - [build_chip_margin_from_gpsj.py](scripts/build_chip_margin_from_gpsj.py)（由 `gpsj/gp*.dat` 构建 `pit_chip_margin.parquet`）
- **历史辅助对齐与部署文档**：
  - [import_uniquant_base.py](scripts/import_uniquant_base.py)（已增加默认开启的 `--skip-delisted` 防护，避免误覆写通达信 `.day` 版 `delisted.parquet`）
  - [STAGE_C_DEPLOYMENT.md](STAGE_C_DEPLOYMENT.md)（已同步更新为当前全市场冷启动与 15:20 cron 方案）

---

## 5. 残余待办工作（不阻塞基座启用，按策略推进节奏接入）

1. **L2/L3 策略算分与交易信号生成串联脚本（高优先级，下一步核心）**
   - **现状**：L1 `MarketLakeReader`（供数）与 L4 [run_daily_shadow_eod.py](scripts/run_daily_shadow_eod.py)（接单对账）均已完成；中间层“每日读取 `data_lake/` → 运行威科夫结构/多因子融合/风控调仓计算 → 产出 `signals/latest_signals.json`”尚需按最终选定策略模型接入 `15:30` cron 之前。
2. **PIT 行业分类与历史 ST 状态区间表补齐（按策略需求可选）**
   - **现状**：`qcore_data.pit_metadata.PITIntervalStore`、`qcore_factors.cross_section` 行业中性化与 `qcore_execution` 单行业权重上限已预留契约接口，但离线数据包中不含申万/通达信历史行业归属及历史 ST 变更流水。
   - **后续做法**：若策略要求分行业中性化或精确过滤历史 `ST` 5% 涨跌停标的，可后续通过外部数据源（如 AkShare 申万行业/股票更名公告或本地通达信 `tdxhy.cfg`/`base.dbf`）单独落盘为 `pit_industry_st.parquet` 并在 `MarketLakeReader` 暴露读取接口。
3. **`pit_chip_margin`（股东户数 / 两融 / 质押）在线增量更新与行业映射联动（中长期优化）**
   - **现状**：`pit_chip_margin.parquet` 已通过本地全量 `gpsj` 覆盖至 `2026-12-02`（共 1,036 万行）。每日自动 `cron` 目前维护了**日线 + 指数 + GBBQ + PIT 季报财务**，尚未包含 `pit_chip_margin` 的每日两融/股东户数在线续传；后续可按需挂接两融与股东户数在线增量接口（如交易所两融公开数据或新版 `gpsj` 增量解析）。
4. **本地外部 `connect.cfg` 完全自包含清理（可选低优先级）**
   - **现状**：`DEFAULT_TDX_NODES` 已内置 20 个高可用 IP，且 `DEFAULT_CONNECT_CFG_PATHS` 会容错跳过不存在的路径；若未来迁移到完全无本地通达信客户端、无 `wyckoff` 目录的纯净容器环境，可在清理 `wyckoff/connect.cfg` 路径引用的同时把 55 个节点清单导出为项目内 `config/connect.cfg` 随库分发。

---

## 6. 最新质量门禁验证记录

- `ruff check`：全部通过（`All checks passed!`）
- `mypy`：`Success: no issues found in 17 source files`
- `scripts/check_dag_boundaries.py`：`PASSED`（全部 L0-L4 依赖隔离规则通过）
- `pytest --cov=qcore_data --cov-report=term-missing -q`：全部测试退出码 `0`（0 failures），`qcore_data` 总体语句覆盖率 **86.41%**（`1994` statements，`271` missed）。

