# QuantCore v3.0.1 端到端（E2E）与算法正确性全栈审计报告

> 审计日期：2026-12-03 ｜ 基准提交：`0343fa4`（`main`）
> 审计范围：`packages/` 全部 7 个包（L0 `qcore-contracts` $\rightarrow$ L0.5 `qcore-infra` $\rightarrow$ L1 `qcore-data` $\rightarrow$ L2 `qcore-analytics` $\rightarrow$ L3 `qcore-factors` $\rightarrow$ L4 `qcore-execution` / `qcore-ai`）、`scripts/` 编排脚本及 `data_lake/` 真实数据湖。

---

## 1. 审计范围与验证边界声明

### 已实测验证项
1. **4 层 AST 架构边界守卫**：`python3 scripts/check_dag_boundaries.py packages`。
2. **全量单元测试与覆盖率门控**：`uv run pytest --cov=packages --cov-fail-under=80 -q`。
3. **真实数据湖全量复权与 PIT 校验**：对 `data_lake/` 下 `tier2_smallmain.parquet`（4,605 股）、`tier3_star.parquet`（620 股）、`tier4_beijing.parquet`（357 股）、`delisted.parquet`（326 股）共 **5,908 只股票** 运行 `CorporateActionAdjuster(..., adjust_type="qfq")`，并核查 `pit_fundamentals.parquet` / `pit_cnmm_qar.parquet`（257,190 行）日期因果约束。
4. **7 包联合 E2E 闭环测试**：基于 `data_lake` 流动性前 60 股，串联 `MarketLakeReader` / `HotLakeManager` $\rightarrow$ `ContiguousPanelTensor` + 20 维 2D 特征 $\rightarrow$ `build_pit_cnmm_qar_panel` $\rightarrow$ `PurgedMLAlphaEngine` $\rightarrow$ `OrthogonalDualTrackEngine` $\rightarrow$ `HysteresisRebalancer` $\rightarrow$ `PreTradeComplianceEngine` $\rightarrow$ `ShadowTradingSession` $\rightarrow$ `DeterministicGatePipeline` + `HallucinationGuard`。
5. **独立算法与 AI 组件烟雾实测**：`ZCNMMCalculator`、`RollingOhlsonModel`、`MultiTierRiskParityAllocator`、`DynamicRiskController`、`CFFEXFuturesEngine`、`ReadOnlyToolHarness`、`MultimodalChartRenderer`、`MultimodalReportPipeline`。
6. **现存 E2E 脚本与冲突复现**：完整运行 `scripts/e2e_factor_analysis.py`，并构建最小复现用例验证除权前后收益率差异与科创板减仓拒单问题。

### 未执行实测项（仅源码静态审计）
- 连接外网实时 TDX TCP 7709 / AkShare / mootdx 服务器的增量拉取脚本（`scripts/sync_a_share_5200_tdxdata.py`、`scripts/run_daily_data_sync.sh`）。
- 依赖本地外部原始通达信二进制目录（`day/`、`fin/`、`gpsj/`）及 sibling `UniQuant` 目录的离线构建脚本（`build_delisted_from_day.py`、`build_financials_from_fin.py`、`build_chip_margin_from_gpsj.py`、`import_uniquant_base.py`）。
- 真实第三方实盘券商接口（QMT / PTrade）适配器。

---

## 2. 总体验证基线

| 检查项 | 执行命令 / 范围 | 实测结果 | 状态 |
|---|---|---|---|
| **DAG 架构守卫** | `python3 scripts/check_dag_boundaries.py packages` | 0 违规（严格 4 层无环 DAG、L0/L2 Zero-IO、`pyproject.toml` 一致） | ✅ 通过 |
| **单元测试与覆盖率** | `uv run pytest --cov=packages --cov-fail-under=80 -q` | **147** 测试全部通过，总覆盖率 **89.21%**（6,282 语句，678 未覆盖） | ✅ 通过 |
| **全市场 QFQ 复权** | `data_lake/` 全量 5,908 股（2004–2026） | 5,908 股 **0 报错**；代表标的 `adj_close * adj_volume == close * volume` 误差 $\le 3.81\times 10^{-6}$ | ✅ 通过 |
| **PIT 财务因果约束** | `pit_fundamentals.parquet` / `pit_cnmm_qar.parquet`（257,190 行） | 0 条 `ann_date < report_period`；0 条空 `ann_date`；0 条 `pit_effective_date <= ann_date` | ✅ 通过 |
| **7 包联合 E2E** | `data_lake` 流动性前 60 股闭环 | QAR 覆盖 `0.9953`；融合 OOS 290 天 `mean_rank_ic=0.04515`；影子盘 12 笔全成交、`cash_diff_cny=0.0`、`reconciled=True`；AI 护栏 `PASSED` | ⚠️ 发现最新 10 天 ML 输出全 `NaN`（见缺陷 #1） |
| **其余模块烟雾实测** | `ZCNMM`、`Ohlson`、`RiskParity`、`DynamicRisk`、`CFFEX`、`AI Harness/Chart/Report` | `600519.SH` `ZCNMM=-1.0978 (OK)`；`CFFEX SHORT_CLOSE_TODAY` 10x 平今费 `282.9` 元；图表 `39,718` 字节；报告 `PASSED` | ✅ 通过 |
| **现存 E2E 脚本** | `uv run python scripts/e2e_factor_analysis.py` | 约 38s 退出 0（PE Mode A Rank-IC `-0.01726`，20d 动量 Rank-IC `0.00234`） | ⚠️ 存在未复权失真与 31s 面板构建瓶颈（见缺陷 #2） |

---

## 3. 分层模块与核心算法核查

### 3.1 L0 `qcore-contracts` & L0.5 `qcore-infra`
- **交易规则 (`packages/qcore-contracts/src/qcore_contracts/market_rules.py`)**：
  - 实现板块优先于 ST 判断（科创板/创业板 ST 仍为 $\pm 20\%$，仅主板 ST 为 $\pm 5\%$）、`Decimal(..., ROUND_HALF_UP)` 精确到分涨跌停、2023-08-28 印花税减半切换、`check_price_cage` $\pm 2\%$ 笼子。
  - **存在缺陷**：`validate_order_shares` 卖出分支对所有板块硬编码 `% 100` 检查，未兼容科创板/北交所 1 股步长卖出（见缺陷 #3）。
- **不可变契约 (`contracts.py`)**：`GateEvidencePacket` 递归使用 `MappingProxyType` 与 `tuple` 冻结，规范化 JSON 时拒收 `NaN`/`Inf` 与 `-0.0`，SHA-256 确定性稳定。
- **并发与故障保护 (`locks.py`, `atomic_io.py`, `kill_switch.py`, `error_handling.py`)**：
  - `process_thread_lock` 组合进程内 `RLock` 与 OS 级 `flock`/`msvcrt`，且禁止 unlink `.lock` 文件避免 inode 失效。
  - `PersistentKillSwitch` 对损坏/非法 JSON 状态文件自动 Fail-Closed（`is_killed == True`），`trigger()` / `reset()` 不读取旧文件直接原子覆写，保证紧急熔断永远可用。

### 3.2 L1 `qcore-data`
- **清洗与复权 (`cleaner.py`, `adjuster.py`)**：
  - `DataCleaner` 仅允许因果前向 `ffill`，严禁 `bfill` 未来泄露，禁止用 `close * volume` 合成 `amount`。
  - `CorporateActionAdjuster` 按 `(exch, code6)` 双键索引，严格执行交易所标准除权价公式：
    $$\text{ex\_price} = \frac{\text{prev\_close} - \text{cash} + \text{rights} \cdot r\_\text{price}}{1 + \text{split} + \text{rights}}$$
    并同步计算 `adj_volume = volume / ratio`，保证 QFQ 模式下 `adj_close * adj_volume == close * volume`。
- **数据导入与财务通道 (`uniquant_importer.py`, `mootdx_financial.py`)**：
  - `UniQuantImporter` 在消费侧过滤 `category == 1`，在存储侧通过 `merge_gbbq_lossless` 无损保留全部分红/股本类别（含 `category == 5`）；`ytd_to_single_quarter` 按 `(symbol, year)` 严格执行相邻季度差分（缺前季置 `NaN` 不跨季错减）；`build_table_b_cnmm_qar` 正确将 `ocf_to_np` 从 `%` 缩放到比值以对齐 `pit_cnmm_qar.py` 的 `[-5.0, 5.0]` 截断。
- **交易日历 (`trade_calendar.py`)**：`load_trade_calendar()` 在当前联网环境实测耗时 `0.73s`（拉取 8,797 个交易日），但 `AShareTradeCalendar.next_trading_day` / `prev_trading_day` 在有限 `trade_dates` 边界外缺少越界保护（见缺陷 #5.3）。

### 3.3 L2 `qcore-analytics`
- **指标与面板 (`indicators.py`, `panel_tensor.py`)**：
  - `wilder_atr`、`calc_macd` 与 `IncrementalIndicatorState` 初值及递推一致；`calc_market_entropy` 采用 $c \log_2 c$ 预计算查找表实现 $O(T + B)$ 滑窗香农熵，代数精确。
  - **口径差异提示**：`indicators.calc_clv` 输出值域为 `[0, 1]`，而 `panel_tensor.compute_panel_features_2d` 中 `clv` 输出值域为 `[-1, 1]`，跨模块混用时需注意。
- **结构与空间法则 (`structure.py`, `gates.py`, `risk_metrics.py`)**：
  - `UnifiedStructureDetector` 采用 `[t - lookback - 1 : t - 1]` 严格历史窗口（不含当根 K 线）确定 `Creek/T` 与 `Ice/L`；`evaluate_space_law` 的入场区间 $[P_{\min}, P_{\max}]$ 与阈值 $\theta = \frac{1 - w_{\min}}{1 + \lambda_{RR} w_{\min}}$ 闭式推导正确。

### 3.4 L3 `qcore-factors`
- **PIT 财务与质量评分 (`pit_fundamentals.py`, `pit_cnmm_qar.py`)**：
  - 严格以 `next_trading_day(ann_date)` 作为生效日，绝不回退到业绩预告日。
  - `pit_cnmm_qar` 结合 69 只金融机构代码白名单与截至 `pit_effective_date <= t` 的因果扩展窗口豁免（`gross_margin == 0` 且 `ar_days == 0` 占比 $> 80\%$）；实测 `000001.SZ` 被正确豁免而 `600519.SH`（虽 `ar_days=0` 但 `gross_margin ~ 89.7%`）不会被误豁免。
  - **结构性假设提示**：`pit_cnmm_qar.py:65-67` 使用 `diff(4)`/`shift(4)` 计算同比（假设 2002 年后季度序列连续无缺期），且财报季交替期（如 4 月）直接对 YTD `roe` 等累计指标做每日截面排序，会将部分已发 Q1 标的与尚未发 Q1 的去年年报标的同截面比较。
- **统计检验与防过拟合 (`evaluators.py`, `multiple_testing.py`, `validation.py`)**：
  - `newey_west_tstat`（Bartlett 核与自动滞后阶数）、`evaluate_mode_b_within_event`（同事件同日分层移动块 Bootstrap）、`deflated_sharpe_ratio`（非年化 SR + Bartlett $T_{\text{eff}}$ + Pearson 峰度可行域投影）、`nyholt_effective_trials`、`CPCVPBOAnalyzer`（前缀和 $O(T\cdot M)$ + 清洗带宽校验）及 `PlaceboAuditor` 均严谨无泄露。
- **截面标准化与自适应融合 (`cross_section.py`, `ml_alpha.py`, `ml_ensemble.py`, `dual_timescale_ml.py`, `orthogonal_fusion.py`)**：
  - `CrossSectionNormalizer.normalize_panel_fwl` 实现了 Frisch-Waugh-Lovell 定理的 $O(T\cdot N)$ 行业均值中心化 + 市值残差化（注意当特征矩阵与市值矩阵各自 `NaN` 掩码不完全一致时，行业均值与单日交集掩码 OLS 会略有差异）。
  - `OnlineICWeightedEnsemble`、`DualTimescaleMLAlphaEngine` 与 `OrthogonalDualTrackEngine` 均采用 `d - lag_days`（`lag >= horizon + embargo`）滞后已实现 IC 更新权重，严格因果无前视；但 `PurgedMLAlphaEngine` 存在最新 `horizon_days` 天截断问题（见缺陷 #1）。

### 3.5 L4 `qcore-execution` & `qcore-ai`
- **风控与组合 (`dynamic_risk.py`, `rebalancer.py`, `risk_and_sizing.py`, `cffex_engine.py`)**：
  - `MultiTierRiskParityAllocator` 严格仅用 `ret[t - win : t]` 计算波动率与 Sharpe 倾斜，水填充二分法投影到带上下界单纯形，交易日初扣减换手费、日末按真实收益自然漂移权重。
  - `PortfolioOptimizer.optimize_erc` 过滤零方差停牌资产并对协方差矩阵做特征值正定正则化；`CFFEXFuturesEngine` 显式区分 `FuturesSide` 枚举并正确施加 10 倍平今手续费。
- **影子盘、对账与 AI 护栏 (`broker_gateway.py`, `reconciler.py`, `shadow_runner.py`, `hallucination_guard.py`, `harness_bridge.py`)**：
  - `PaperBrokerGateway` + `SQLiteOrderLedger`（WAL）覆盖异步状态机、T+1 冻结/解锁、除权除息、`cancel_order` 防双倍退款，以及 `EODReconciler`（现金差 $>0.05$ 元或持仓不一致自动触发 `KillSwitch`）。
  - `HallucinationGuard` 检查 `announce_date < as_of_date`，拦截非 `BUY` 门控下的中文隐含看多措辞，解析任意列 Markdown 表格及中英文内联指标并做单位换算校验。

---

## 4. 已实证的缺陷与改进建议（按优先级排序）

### 【P0 / 高危】缺陷 #1：`PurgedMLAlphaEngine.fit_predict_wfo` 对最近 `horizon_days` 天全输出 `NaN`
- **位置**：`packages/qcore-factors/src/qcore_factors/ml_alpha.py:130`
- **实测证据**：
  - 源码循环为 `for day in range(self.min_train_days + gap, t - self.horizon_days):`。
  - 在 `data_lake` 60 股 E2E 测试中实测：`np.isfinite(sc_fast[-1]).sum() == 0`（最新 10 个交易日全为 `NaN`），而 `t - 11` 日为 `60`。
- **根因与影响**：训练切片终点为 `train_end = day - (purge_days + embargo_days)`，在 `day = t - 1` 时训练集已严格停在 `t - 1 - gap`，不会触碰未到期标签；提前在 `t - horizon_days` 截断导致任何直接调用 `fit_predict_wfo` 或 `DualTimescaleMLAlphaEngine.fit_predict_adaptive` 生成当日实盘选股信号的链路在最新一日均无 ML 输出（在 `OrthogonalDualTrackEngine` 中会退化为只剩低频 `z_qar`）。
- **修复建议**：将循环上界改为 `t`（`valid = np.isfinite(y_slice)` 已自动忽略训练集末端 `NaN` 目标，IC 评估第 223 行亦会自动跳过无未来收益的末端日期），并补充针对 `np.isfinite(preds[-1]).any()` 的单测回归。

### 【P0 / 高危】缺陷 #2：`scripts/e2e_factor_analysis.py` 未复权价格失真与面板构建性能瓶颈
- **位置**：`scripts/e2e_factor_analysis.py:43-52`、`scripts/e2e_factor_analysis.py:136`
- **实测证据**：
  1. **未复权除权失真**：脚本直接对未复权的 `hot_eod_300d.parquet` 计算 `momentum_factor` 与 `forward_return_panel`。实测 `000034.SZ` 在 2026-05-19 除权前后 5 日收益率在原始价上为 **`-0.2592`**，而在 QFQ 复权价上为 **`+0.0390`**（产生近 30% 虚假暴跌）。
  2. **面板构建耗时**：第 44 行 `frames = {s: eod[eod["symbol"] == s] for s in syms}` 对 165 万行表扫描 300 次，实测构建面板耗去 **31.1 秒**（脚本总耗时约 38 秒）。
  3. **日历依赖在线请求**：第 136 行 `load_trade_calendar()` 未显式指定 `csv_path="data_lake/trade_calendar.csv"`，在无外网环境将退化为仅包含 2025–2026 硬编码节假日的兜底日历。
- **修复建议**：
  - 保留原始收盘价计算 `PE_TTM` 真实市值，同时通过 `CorporateActionAdjuster(pd.read_parquet("data_lake/gbbq.parquet"))` 计算 QFQ 收盘价用于 `momentum_factor` 和 `forward_return_panel`。
  - 改用单次筛选后 `.pivot(index="date", columns="symbol", values=...)` 构建面板，并将 `load_trade_calendar` 显式指向 `data_lake/trade_calendar.csv`（`prefer_network=False`）。

### 【P1 / 中危】缺陷 #3：科创板/北交所卖出零股规则在 L0 契约与 L4 影子盘之间冲突
- **位置**：
  - `packages/qcore-contracts/src/qcore_contracts/market_rules.py:120-147`
  - `packages/qcore-execution/src/qcore_execution/shadow_runner.py:128-153`
- **实测复现**：
  - Day 1 通过 `ShadowTradingSession` 买入 `688981.SH` 298 股成交（`FILLED`）。
  - Day 2 减仓时 `ShadowTradingSession.round_sell_shares` 按科创板规则计划卖出 235 股，但 `PaperBrokerGateway.submit_order` 调用 `validate_order_shares("688981.SH", 235, "SELL", holding_shares=298)` 返回 **`REJECTED (INVALID_SHARE_LOT)`**。
- **根因**：
  1. `qcore_contracts.validate_order_shares` 卖出分支对所有板块硬编码了 `shares % 100 != 0 and shares != holding_shares`，忽略了科创板（`STAR`：`>=200` 股 1 股递增，余额 `<200` 一次性全卖）与北交所（`BSE`：`>=100` 股 1 股递增，余额 `<100` 一次性全卖）的真实交易所规则。
  2. `ShadowTradingSession` 自建 `round_buy_shares`/`round_sell_shares` 仅匹配 `startswith("688")`，遗漏 `689xxx`（科创板）与 `.BJ`（北交所）。
- **修复建议**：在 `qcore_contracts.market_rules` 中统一按 `get_board_rule(symbol)` 校验并舍入买卖股数（同时修复 `STAR`/`BSE` 卖出 1 股步长校验），`ShadowTradingSession` 直接复用 L0 规则函数。

### 【P1 / 中危】缺陷 #4：Stage C 缺少每日信号文件生成器
- **位置**：`STAGE_C_DEPLOYMENT.md:37`、`scripts/run_daily_shadow_eod.py:30`
- **问题描述**：部署手册配置每日 15:30 执行 `run_daily_shadow_eod.py --signals-json ./signals/latest_signals.json`，但仓库 `scripts/` 内尚无将 `data_lake` 数据经因子模型、风控与组合优化导出为 `latest_signals.json` 的生产脚本，自动化链路尚缺此粘合环节。
- **修复建议**：新增 `scripts/generate_daily_signals.py`，完成日末信号计算、`PreTradeComplianceEngine` 校验与原子 JSON 落盘。

### 【P2 / 中低危】缺陷 #5：边界条件与数值健壮性清单
1. **`compute_survival_mask` 停牌无量穿透**（`packages/qcore-execution/src/qcore_execution/dynamic_risk.py:372`）：
   - `liq_ok = ~np.isfinite(adv20) | (adv20 >= float(min_adv20_cny))` 会使连续 20 日停牌无量（`amount == 0`/`NaN` 致有效天数 `< 5`、`adv20` 为 `NaN`）的标的绕过流动性过滤。建议区分冷启动期与停牌零成交日（要求当期 `amount > 0` 或仅首 20 个上市日豁免）。
2. **`PurgedMLAlphaEngine` Meta-Labeling 负向分数缩放失真**（`packages/qcore-factors/src/qcore_factors/ml_alpha.py:195-219`）：
   - `use_meta_labeling=True` 时以 `meta_y = (y_tr > 0.0)` 拟合逻辑回归并用 `preds * (0.5 + prob)` 缩放，会使看空端（`preds < 0`）在主模型看空失误（`prob` 高）时反而被放大负分数。应改为预测方向正确性 `meta_y = ((primary_pred * y_tr) > 0.0)`。
3. **`AShareTradeCalendar` 有界日历越界死循环**（`packages/qcore-data/src/qcore_data/trade_calendar.py:59-69`）：
   - 使用有限 `trade_dates` 集合（如 `data_lake/trade_calendar.csv` 截止 `2026-12-31`）时，在集合最大日期之后调用 `next_trading_day()`（或最小日期之前调用 `prev_trading_day()`）会进入无限 `while` 循环。建议增加边界判断（超出已知范围时抛显式错误或回退法定工作日推算）。
4. **`HysteresisRebalancer` 少持仓下 `max_weight` 越界**（`packages/qcore-execution/src/qcore_execution/rebalancer.py:90-97`）：
   - 当 `min_holdings=5`、`max_weight=0.10` 且有效标的不足 10 只时，循环末尾强制 `raw_w /= s` 会突破 `max_weight` 限制；应在可行域不足 1.0 时保留现金头寸而非突破单票上限。
5. **其他轻度优化项**：
   - `MarketLakeReader.load_bars([single_symbol], adjust="qfq")` 单标循环调用会重复读取 `gbbq.parquet` 并扫描全表，批量读取务必传全量 `symbols` 列表。
   - `tdxdata_adapter.py:55` `DEFAULT_CONNECT_CFG_PATHS` 含开发机个人路径 `Path("/home/james/Documents/Project/wyckoff/connect.cfg")`，建议移除或改为环境变量注入。
   - `pit_cnmm_qar.py:152-153` 与 `panel_tensor.py:219` 在全 `NaN` 起始行会触发 NumPy `RuntimeWarning`（不影响数值正确性，可通过前置有效性掩码消除告警）。
