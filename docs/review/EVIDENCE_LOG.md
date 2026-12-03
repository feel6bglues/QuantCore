# QuantCore 评审证据日志

> 配套文件：`docs/review/EXPERT_PANEL_REVIEW.md`（主报告）
> 评审日期：2026-12-03 ｜ 基准提交：`02e2e15`（`main`）
> 本地环境：Python 3.12.3；CI 目标 Python 3.11
> 原则：每条 P0/P1 必须有命令、进程内复现或真实数据探针；本日志只记录可复跑的证据。

---

## 1. 基线命令与实测

### 1.1 测试收集与执行

```bash
python -m pytest --collect-only -q
# 收集总数：147（脚本按文件聚合，汇总为 147）
python -m pytest -q
# 退出码 0；pytest 9.x 在该配置下未打印 summary 行，但测试点全部通过
python -m unittest discover -s tests -p 'test_*.py'
# Ran 107 tests in 5.458s
# OK
```

**结论**：本地 `pytest` 收集并执行 147 个用例；CI 使用的 `unittest discover` 只执行 107 个。  
**原因**：`tests/test_ea82734_fixes.py` 与 `tests/test_mootdx_financial_channel.py` 是 pytest 模块级函数，`unittest discover` 不收集。  
**影响**：40 个数据/日历/财务通道回归测试在 CI 中未执行。

### 1.2 覆盖率

```bash
python -m coverage run -m pytest -q
python -m coverage report
# TOTAL 6243 674 89%

python -m coverage run -m unittest discover -s tests -p 'test_*.py'
python -m coverage report
# TOTAL 6243 812 87%
```

**结论**：两种运行方式都过 `fail_under=80`，但覆盖率差异证明 CI 与本地不是同一套测试。

### 1.3 架构、类型、Lint

```bash
python3 scripts/check_dag_boundaries.py packages
# PASSED: All packages under 'packages' satisfy hardened 4-layer DAG,
# Zero-IO, pyproject, and 3rd-party dependency rules.

mypy packages
# Success: no issues found in 64 source files

ruff check packages
# All checks passed!

ruff check packages tests scripts
# Found 4 errors.
# F401/F841: scripts/e2e_factor_analysis.py（未跟踪文件）
# B017: tests/test_v301_uniquant_and_hardening.py:77
```

**结论**：包级 lint/类型/DAG 是干净的；CI 的 `ruff check packages tests scripts` 在已提交树至少会因 `B017` 失败。

### 1.4 Git 状态

```bash
git status --short
# ?? docs/
# ?? scripts/e2e_factor_analysis.py
```

**结论**：仓库内自评报告引用的 E2E 脚本仍未入库；本次评审新增 `docs/review/` 评审产物（未提交）。

---

## 2. 对抗复现（统一脚本）

运行：

```bash
python docs/review/verify_findings.py
```

完整原始输出：`docs/review/evidence_harness_output.txt`。关键 JSON：

```json
{
  "ml_last_day_finite": 0,
  "ml_t_minus_11_finite": 30,
  "ml_oos_dates": 158,
  "rebalancer_n_holdings": 5,
  "rebalancer_sum_weights": 1.0,
  "rebalancer_max_weight": 0.2,
  "rebalancer_cap_is_0.10": false,
  "star_sell_298_to_235_allowed": false,
  "star_sell_full_odd_allowed": true,
  "star_buy_237_allowed": true,
  "shadow_round_buy_BSE_250": 200,
  "contract_round_buy_BSE_250": 250,
  "shadow_round_sell_STAR689": 200,
  "stale_sla_accepted": true,
  "cleaner_filled_open_1202": 10.0,
  "cleaner_expected_open_1201": 8.0,
  "survival_mask_on_all_nan_amount": true,
  "st_limit_status_109_of_100": true,
  "non_st_limit_status_109_of_100": false,
  "gateway_st_order_status": "FILLED",
  "zcnmm_positive_ocf_z": -0.1715,
  "zcnmm_negative_ocf_z": 0.2434,
  "zcnmm_positive_ocf_lower_risk_than_negative": true,
  "index_implied_avg_price_amount_over_volume": 1744.92,
  "index_close": 3667.76,
  "pit_a_rows": 257190,
  "pit_a_unique_symbol_period": 257190,
  "pit_a_rows_per_symbol": 46.1
}
```

---

## 3. 真实数据探针

### 3.1 QFQ 复权恒等式

```text
600519.SH: adj_close * adj_volume == close * volume
最大相对误差 = 2.9238699158678795e-16
```

**结论**：`CorporateActionAdjuster` 的 QFQ 价格/成交量同步缩放数学正确。

### 3.2 除权对原始收益的失真

```text
000001.SZ 2026-06-12（现金分红 0.36 元/股）
h=1  raw=-0.0212  qfq=+0.0110  diff=+0.0322
h=5  raw=-0.0301  qfq=+0.0019  diff=+0.0319
h=10 raw=-0.0631  qfq=-0.0323  diff=+0.0308
```

**结论**：用 raw `hot_eod` 计算收益/IC 会在除权日产生约 3.2 个百分点的系统性偏差。`scripts/e2e_factor_analysis.py:26` 仍然读 raw `hot_eod`。

### 3.3 指数 volume 单位

```text
000001.SH 2026-12-02
close            = 3667.76
amount/volume    = 1744.92
若 volume=股     → 隐含均价 1744.92 元（不可能）
若 volume=手     → 隐含均价 17.45 元（合理）
```

**结论**：指数 volume 仍是“手”，股票 volume 是“股”；与 README/数据报告声称的“volume 股”不一致，跨资产量/VWAP/容量使用会 100 倍失真。

### 3.4 PIT 财务与日期

```text
pit_fundamentals.parquet: 257,190 行
唯一 (symbol, report_period): 257,190
平均每个 symbol 46.1 期
ann_date < report_period: 0
pit_effective_date < ann_date: 0
```

**结论**：PIT 日期主约束正确；但每个 `(symbol, report_period)` 只有一条，restatement/vintage 历史被 `keep last` 抹掉。

### 3.5 实际 SLA 过期仍 GREEN

```text
data_lake/pre_market_sla.json:
  status = GREEN
  expected_trade_date = 2026-12-02
评审日 = 2026-12-03
FreshnessValidator.assert_sla_green(...) → 返回 GREEN（未报错）
```

**结论**：SLA 只校验 `status=="GREEN"`，不校验日期；昨天的 SLA 可以放行今天的交易。

### 3.6 交易日历越界

```bash
timeout 3 python - <<'PY'
from datetime import date
from qcore_data.trade_calendar import AShareTradeCalendar
cal = AShareTradeCalendar(trade_dates=[date(2026,12,1), date(2026,12,2)])
print(cal.next_trading_day(date(2026,12,2)))
PY
# OverflowError: date value out of range
# exit_code: 1
```

**结论**：有限 `trade_dates` 集合在最大日期之后没有显式边界；`data_lake/trade_calendar.csv` 最晚 2026-12-31，离线模式 28 天后可能失败。

### 3.7 600519.SH YTD→单季校验

```text
2026Q3 其中：营业收入（YTD） = 130,970,746,880
2026H1 其中：营业收入（YTD） =  90,703,257,600
差分                        =  40,267,489,280
pit_fundamentals revenue_q  =  40,267,481,088
```

**结论**：YTD 差分逻辑正确；Table A 的 `revenue_q` 未被 double-count。

---

## 4. 缺陷 → 复现入口映射

| 缺陷 | 复现方式 | 关键结果 |
|---|---|---|
| P0-01 ML 最新日 NaN | `python docs/review/verify_findings.py` | `ml_last_day_finite=0`，`t-11=30` |
| P0-02 无信号生成器 | `ls scripts`; `find . -name '*signals*'`; `STAGE_C_DEPLOYMENT.md:37` | 无 `signals/`、无 `generate_daily_signals.py` |
| P1-01 再平衡超限 | 同一脚本 | 5 持仓 max=0.2，cap=0.1 |
| P1-02 STAR/BSE 步长 | 同一脚本 | 235/298 拒；BSE 250→200；689 235→200 |
| P1-03 ST 涨跌停 | 同一脚本 | ST 109/100 → FILLED |
| P1-04 主板/BSE 笼子 | `check_price_cage(103,100,'600000.SH','BUY')`; `(106,100,'920001.BJ')` | 均返回 True（未拦截） |
| P1-05 SLA 过期 | 读取实际 SLA + `assert_sla_green` | 2026-12-02 在 12-03 仍 GREEN |
| P1-06 流动性 fail-open | 同一脚本 | 全 NaN amount → mask 全 True |
| P1-07 Z_CNMM 符号 | 同一脚本 | 正 OCF z=-0.1715 < 负 OCF z=+0.2434 |
| P1-08 drawdown 符号 | `DynamicRiskController.evaluate_day(portfolio_dd=+0.11/-0.11)` | +0.11→0.9 仓位；-0.11→0.5 |
| P1-09 CI 门禁 | `pytest` vs `unittest` vs `ruff` | 147 vs 107；4 errors |
| P1-10 PIT vintage | 同一脚本 + 数据探针 | 257,190 行 = 唯一 period |
| P1-11 风控/合规未接线 | `grep -r PreTradeComplianceEngine packages scripts`; `grep -r DynamicRiskController packages scripts`; `grep -r UnifiedSignalArbitrator packages scripts` | 无生产调用 |
| P1-12 公司行为未接线 | `grep -r "apply_corporate_action" .` | 仅测试调用 |
| P1-13 无现实回测/未复权 | 3.2 节 + `scripts/e2e_factor_analysis.py:26` | raw 5d -3.01% vs QFQ +0.19% |
| P1-14 参考数据缺失 | `grep -r "PITIntervalStore" packages scripts`; `find data_lake -name '*industry*'` | 仅定义/导出，无数据 |
| P1-15 指数单位 | 3.3 节 | 1744.92 vs 3667.76 |
| P1-16 Cleaner 乱序 | 同一脚本 | 12-02 open 填成 10.0（应 8.0） |
| P2-01 日历越界 | 3.6 节 | OverflowError |
| P2-04 浅冻结 | `TradingSignal(metadata=MappingProxyType({'nested':{'x':1}}))` 后修改嵌套 | 修改成功 |
| P2-05 AI 守卫 | `HallucinationGuard().audit(pkt, '毛利率=95%', 'HOLD')` | PASSED |
| P2-06 冻结资金持久化 | 检查 `shadow_state.json` 字段 + `_save_state` | 未持久化 `_frozen_cash` |
| P2-07 SQLite 关闭 | `broker_gateway.py:67-71` | `with conn` 不 close |
| P2-17 302 前缀 | `tdx_day_reader.py:32-36` | SZ 前缀缺 302 |

> 表中 `\|` 仅用于 Markdown 转义；实际命令见对应脚本文本。

---

## 5. 复现环境说明

- 依赖安装：`uv sync --all-extras` 或 `pip install -e ".[dev]" -e packages/...`。
- 数据：`data_lake/` 需存在；`verify_findings.py` 读取股票/指数/PIT 三类 parquet。
- 时间：`data_lake` 为 2026-12-03 快照；若数据更新，具体数值可能变化。
- 网络：未做 TDX/AkShare 实时长跑；仅本地数据/单测/mock。
- 外部规则：主板 2%/北交所 5% 价格笼子、CFFEX 平今费率需按交易所最新公告/合规复核；主报告已标注。

---

## 6. 证据强度分级

| 级别 | 含义 | 本报告使用 |
|---|---|---|
| E0 | 静态代码/规则阅读 | 所有缺陷的起点 |
| E1 | 单测 | 现有 147 个用例 |
| E2 | 进程内对抗复现 | `verify_findings.py`、日历/符号/守卫 one-liner |
| E3 | 真实数据探针 | QFQ 恒等式、除权失真、指数单位、PIT 行数、SLA |
| E4 | CI/命令/覆盖率/静态检查 | pytest/unittest/coverage/DAG/mypy/ruff |

**P0/P1 均至少 E2；数据类均 E3；门禁类均 E4。**
