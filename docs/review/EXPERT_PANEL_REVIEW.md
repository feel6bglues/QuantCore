# QuantCore 专家团评审报告

> 评审对象：`QuantCore` v3.0.1（7 包、64 个 Python 模块（57 个非 `__init__`）、约 11.1k LOC 源码、约 4.0k LOC 测试、`data_lake/` 真实数据湖、Stage C 影子盘脚本、CI 与自评报告）
> 评审日期：2026-12-03 ｜ 基准提交：`02e2e15`（`main`）
> 评审方式：首席量化架构师 × 首席算法工程师 × 顶级交易员 × 首席 Python 工程师，另设独立“评审仲裁人”；评审工作流经 W0→W3 四轮迭代后执行。
> 证据原则：**没有可复现证据的结论不进入缺陷表**。静态代码只算线索，必须用单测、进程内复现、真实数据探针或 CI 命令闭环。
> 复现脚本：`docs/review/verify_findings.py`（只读数据、不写仓库文件）

---

## 0. 执行摘要

### 0.1 一句话结论

**QuantCore 是一个“内核过硬、接线未完成”的量化研究工具包，而不是一个可端到端运行的量化生产平台。** 分层架构、PIT 因果纪律、复权数学、Purged WFO/CPCV/DSR、原子 IO 与 KillSwitch 达到了很高的工程水准；但**最新交易日的 ML 信号为空、Stage C 缺少信号生成器、风控/合规/仲裁/公司行为没有接入唯一执行链、A 股交易规则仍有漏洞、CI 实际只跑 107/147 个测试**。这些不是“注释级”问题，而是会直接改变实盘/影子盘行为的问题。

### 0.2 双轨裁决

| 对象 | 结论 | 评分（10 分制） | 说明 |
|---|---|---:|---|
| 作为**研究 + 因子/统计工具箱** | **通过（强）** | **7.5** | 因果隔离、PIT、复权、DSR/PBO/Placebo 是同类项目中少见的扎实实现 |
| 作为**Stage C 影子盘** | **有条件不通过** | **5.0** | 能跑“给定权重→下单→对账”，但权重来源缺失，风控/合规未接入，SLA 日期不校验，公司行为未接入 |
| 作为**真实资金生产平台** | **不通过** | **4.5** | 无券商适配器、无信号生成、无回测/容量验证、无监控告警；A 股规则仍有缺口 |
| **综合工程分** | **有条件通过** | **6.5** | 架构与算法强，验证与运维弱；自评报告中的 P0/P1 多数未闭环 |

**缺陷分布**：2 个 P0、16 个 P1、17 个 P2（权威表见 §5）；其中 8 项来自仓库内自评报告但**仍未闭环**（见 §6）。

### 0.3 最高优先级风险（按爆炸半径排序）

1. **P0：最新 10 个交易日 ML 输出全为 `NaN`**。`PurgedMLAlphaEngine` 的 WFO 循环上界停在 `t - horizon_days`，任何“今天要信号”的调用都拿不到最新预测；`OrthogonalDualTrackEngine` 会静默退化为只剩 QAR。证据：`ml_last_day_finite=0`、`t-11=30`。
2. **P0：Stage C 没有信号生成器**。`run_daily_shadow_eod.py` 强制要求 `--signals-json`，而仓库没有 `signals/`，也没有 `generate_daily_signals.py`；部署手册却已把该文件写进 cron。Stage C 无法闭环。
3. **P1：A 股规则在 L0 与 L4 之间冲突**。科创板/北交所卖出 1 股步长被 `validate_order_shares` 硬编码的 `% 100` 拒绝；`ShadowTradingSession` 自建了一套只认 `688` 的舍入逻辑，北交所 250 股买入被舍成 200 股。
4. **P1：ST 涨跌停与价格笼子存在绕过**。`PaperBrokerGateway` 不接收 `name`/PIT ST 标记，ST 股票 109 元（相对 100 元）被当作普通主板 10% 涨停接受；主板 2%、北交所 5% 的价格笼子完全未实现。
5. **P1：风控/合规/仲裁/公司行为没有接入执行链**。唯一可运行路径 `ShadowTradingSession.run_trading_day()` 直接按外部权重下单；`PreTradeComplianceEngine`、`DynamicRiskController`、`UnifiedSignalArbitrator`、`PITIntervalStore`、`apply_corporate_action` 均未在生产脚本中被调用。
6. **P1：验证门禁失真**。本地 `pytest` 147 个测试全过、覆盖率 89%；CI 用 `unittest discover` 实际只跑 **107** 个（40 个 pytest 风格测试被静默跳过），且 `ruff check packages tests scripts` 仍有 **4 个错误**（含 `B017`），CI 的“绿色”不可信。
7. **P1：PIT 财务没有 vintage/restatement 历史**。Table A 对 `(symbol, report_period)` 做了 `keep last`，257,190 行 = 257,190 个唯一 `(symbol, report_period)`，桥接层的“restatement 保留”能力在数据层被抹掉。
8. **P1：参考数据缺口**。没有 PIT 行业、ST 历史、指数成分股成员表；`PITIntervalStore` 只有定义没有调用；这让“行业中性”“ST 排除”“CSI300/A500 验证”无法按声称方式复现。
9. **P1：仅有因子 IC，没有 A 股现实回测**。`AlphaScorer` 是 top-quantile 组合 scorer，缺少 T+1、涨跌停锁死、停牌、冲击成本、容量、指数成员 survivorship；`EVOLUTION_FINAL_REPORT` 的收益/夏普无法由仓库内脚本复现。
10. **P1：数据契约不一致**。指数 `volume` 实际是“手”，股票是“股”；`indices.parquet` 的 `amount/volume ≈ 1744` 而指数点位 3667，说明 volume 未按股归一。任何跨资产成交量/容量/ VWAP 使用都会 100 倍失真。

### 0.4 必须保留的优点

- **DAG 守卫 + Zero-IO + mypy**：`python3 scripts/check_dag_boundaries.py packages` PASS；`mypy packages` Success；`ruff check packages` All checks passed。
- **复权数学可信**：`CorporateActionAdjuster` 的 QFQ 复权在 600519.SH 上满足 `adj_close * adj_volume == close * volume`，最大相对误差 `2.9e-16`。
- **PIT 主链路可信**：Table A 的 YTD→单季转换正确（600519.SH 2026Q3 `revenue_q=40.267bn` = YTD Q3 130.971bn − H1 90.703bn）；`ann_date` 缺失不回退业绩预告。
- **过拟合防线完整**：Purged WFO + CPCV/PBO + Placebo + DSR + Nyholt + LORD++ 的组合，在同类项目中属于上游水平。
- **失败关闭（Fail-Closed）不是口号**：KillSwitch 损坏文件默认 killed；SLA 缺失/非 GREEN 抛错；路径穿越被阻断；SQLite 参数化；无 `eval/exec/pickle`。
- **测试质量高于平均**：147 个用例、89% 覆盖率，P0 安全路径覆盖较好（但仍需修 CI 收集方式）。

---

## 1. 评审对象与事实基线

### 1.1 项目结构

| 层 | 包 | 核心内容 | 评审结论 |
|---|---|---|---|
| L0 | `qcore-contracts` | 符号、A 股规则、不可变契约、协议 | 规则正确性较高；不可变契约有浅冻结漏洞；ST/笼子不完整 |
| L0.5 | `qcore-infra` | 锁、原子 IO、KillSwitch、配置 | 工程质量高；SQLite 连接/事务在 L4；配置解析器未被使用 |
| L1 | `qcore-data` | Parquet 湖、GBBQ、TDX/AkShare、PIT 财务、日历 | 复权与 YTD 正确；单位/日历/restatement/参考数据有缺口 |
| L2 | `qcore-analytics` | 指标、结构、空间法则、面板张量、尾部风险 | 数值与因果设计好；未接入生产链路 |
| L3 | `qcore-factors` | PIT 财务、Z_CNMM、WFO/CPCV、融合、中性化 | 统计防线强；ML 最新日 NaN、Z_CNMM 符号、PIT vintage 问题 |
| L4 | `qcore-ai` | 幻觉守卫、证据缓存、Pull Tools、图表 | 设计好；未接入任何生产脚本；守卫可被未知指标绕过 |
| L4 | `qcore-execution` | 仲裁、再平衡、动态风险、合规、CFFEX、PaperBroker | 规则/风控有硬伤；影子盘是唯一可运行链但缺信号与风控接线 |

### 1.2 可复现基线（命令与实测）

| 检查 | 命令 | 实测 | 结论 |
|---|---|---|---|
| 本地 pytest | `python -m pytest -q` | **147 passed**，20 warnings，8.10s | 通过 |
| CI 等价 unittest | `python -m unittest discover -s tests -p 'test_*.py'` | **Ran 107 tests**，OK | **少 40 个** |
| pytest 覆盖率 | `coverage run -m pytest`; `coverage report` | **89%**（6243 语句 / 674 未覆盖） | 通过 80 门槛 |
| CI 等价覆盖率 | `coverage run -m unittest ...`; `coverage report` | **87%** | 通过 80 门槛 |
| DAG 守卫 | `python scripts/check_dag_boundaries.py packages` | `PASSED` | 通过 |
| mypy | `mypy packages` | `Success: no issues found in 64 source files` | 通过 |
| ruff（包） | `ruff check packages` | `All checks passed!` | 通过 |
| ruff（全仓） | `ruff check packages tests scripts` | **Found 4 errors**（3 在未跟踪的 `scripts/e2e_factor_analysis.py`，1 为 `tests/test_v301_...:77 B017`） | **CI 红** |
| Git 卫生 | `git status --short` | `?? scripts/e2e_factor_analysis.py` | E2E 脚本未入库 |

> 说明：本地为 Python 3.12.3；CI 固定 Python 3.11。差异不是本次主因，但应在 CI 矩阵中显式覆盖 3.11/3.12。另：CI 步骤名写 “Coverage Gate (>=70%)”，`pyproject.toml:59` 实际 `fail_under = 80`；生效门槛是 80，不是 70，文档与门禁不一致。

### 1.3 数据湖事实

- `data_lake/` 约 673 MB（`du -sh`）；股票约 5,582 只、指数 548 只、退市 326 只；日线覆盖 2004–2026。
- `pit_fundamentals.parquet` / `pit_cnmm_qar.parquet` 各 257,190 行、5,582 只；`ann_date < report_period` 为 0，`pit_effective_date < ann_date` 为 0。
- `gbbq.parquet` 64,180 条 cat=1 事件，已按 10 股→每股归一；600519.SH 2024-06-19 每股现金分红 30.876 元，与真实分红量级一致。
- **指数 volume 单位异常**：`000001.SH` 2026-12-02 `amount/volume=1744.92`，指数收盘 3667.76；若 volume 为“股”，隐含均价 1744 元不可能；按“手”解释则均价 17.45 元，符合 A 股成分股平均价格。说明指数 volume 仍是“手”，未按 README/数据报告声称的“股”归一。
- **实际 SLA 已过期但仍 GREEN**：`data_lake/pre_market_sla.json` 的 `expected_trade_date=2026-12-02`，评审日 2026-12-03；`FreshnessValidator.assert_sla_green()` 仍返回 GREEN。

---

## 2. 评审工作流：制定、迭代到顶尖方案

### 2.1 W0：通用角色清单（被否决）

最初版本是“四个角色各列 10 个通用问题”：架构看分层、算法看公式、交易员看风控、Python 看风格。**问题**：与通用代码审查无异；无法发现 QuantCore 特有的项目风险（A 股规则、PIT vintage、Stage C 接线、CI 收集方式）；没有证据门槛，容易产出“看起来专业但不可验证”的结论。**决策：否决。**

### 2.2 W1：MECE + 证据门槛（第一次可用）

把评审拆成 9 个轴：架构边界、数据契约/PIT、数值与统计、交易规则/执行、风险/组合、Python 工程、验证/CI、运维/可观测、文档/声明一致性。每个结论必须带 `file:line` 或命令输出；P0/P1 至少要有进程内复现或真实数据探针。

**W1 试点 A（L0 + L4）**：发现 `validate_order_shares` 对科创板/北交所卖出硬编码 `%100`，以及 `HysteresisRebalancer` 在 5 只持仓、`max_weight=0.10` 时输出 0.20。由此加入“边界注入”检查（非法/极端参数、板块矩阵、现金不足）。

**W1 残留弱点**：仍然相信“pytest 147 全绿 = 验证通过”；没有检查 CI 实际跑了什么；没有检查“模块存在但未接线”；也没有对自评报告做闭环。

### 2.3 W2：对抗式 + 严重度×置信度 + 声明审计（第二次迭代）

新增三类对抗 pass：

- **架构师**：“哪些能力是声明的、哪些是接线的？” → 扫描 `PITIntervalStore`、`PreTradeComplianceEngine`、`DynamicRiskController`、`UnifiedSignalArbitrator`、`apply_corporate_action` 的调用点。
- **算法工程师**：“因果上正确、符号/尺度上是否也正确？” → 复现 ML 最新日 NaN、Z_CNMM 负利润+正 OCF 的符号反转、两种 drawdown 正负号约定。
- **Python 工程师**：“CI 到底执行了什么？” → 对照 `pytest` 147 与 `unittest` 107；跑全仓 ruff；检查 `MappingProxyType` 深冻结。

**W2 试点 B（L1 + L3 + CI）**：发现 40 个测试被 CI 静默跳过、指数 volume 单位、PIT restatement 丢失、实际 SLA 过期仍通过、`DataCleaner` 未排序先 `ffill`。

**W2 残留弱点**：缺陷没有按“爆炸半径”排序；角色之间冲突没有仲裁；没有“评审本身是否漏项”的元评审。

### 2.4 W3：顶尖评审方案（最终执行版）

W3 在 W2 上增加 5 个机制，形成最终方案：

1. **证据分层 E0–E4**：
   - E0 静态代码/规则阅读；
   - E1 单测；
   - E2 进程内对抗复现；
   - E3 真实数据湖探针；
   - E4 CI/命令/覆盖率/静态检查。
   P0/P1 必须至少 E2；数据类问题必须 E3；门禁类必须 E4。
2. **双轨评审**：先评“被评对象”，再评“评审过程本身”（覆盖矩阵、盲点、未验证假设）。
3. **跨角色冲突仲裁**：同一问题按 `严重度 × 置信度 × 爆炸半径` 取最高，不由“模块是否被调用”单方面降级；但会明确标注“当前是否已接线”。
4. **先前审计闭环**：把仓库内 `E2E_AND_ALGORITHM_AUDIT_REPORT.md` 的 P0/P1 逐条复核，未闭环的进入本次缺陷表。
5. **定量停止条件**：完成一整轮后，若 (a) 9 个轴均有结论，(b) 所有 P0/P1 都有可复现证据，(c) 先前审计 P0/P1 已逐条判定，(d) 没有“核心路径未知”，则停止；否则继续下一轮。

**W3 试点 C（契约 + AI + 评审自身）**：发现 `MappingProxyType` 浅冻结可被嵌套 dict 绕过；`HallucinationGuard` 对未知指标（如“毛利率 95%”）完全放行；先前审计的 P0/P1 全部仍未关闭。**因此本轮不是“重复自评”，而是“对自评的复核”。**

### 2.5 工作流迭代记录

| 版本 | 核心改动 | 试点发现 | 残留问题 | 决策 |
|---|---|---|---|---|
| W0 | 四角色通用清单 | 无项目特异性 | 不可验证、易漏项 | 否决 |
| W1 | 9 轴 MECE + file:line 证据 | 科创板卖出、再平衡超限 | 相信 CI 绿色；未查接线 | 保留为骨架 |
| W2 | 对抗 pass + 严重度/置信度 + 声明审计 | ML 最新日 NaN、CI 107/147、指数单位、SLA 过期 | 缺仲裁、缺元评审、缺闭环 | 保留为方法 |
| **W3** | 证据 E0–E4、双轨评审、冲突仲裁、先前审计闭环、停止条件 | 浅冻结、AI 守卫绕过、自评 P0/P1 未闭环 | 外部交易所费率/笼子需合规复核 | **最终执行** |

### 2.6 最终评审工作流（可复用）

**角色与关注点**

| 角色 | 核心问题 | 典型证据 |
|---|---|---|
| 首席量化架构师 | 边界、SSOT、数据血缘、端到端接线、部署/可观测 | DAG、调用图、manifest、wiring matrix |
| 首席算法工程师 | 前视、purge/embargo、符号/尺度、统计显著性、数值稳定 | 因果复现、IC/DSR/CPCV、property test |
| 顶级交易员 | A 股微观结构、T+1、涨跌停/笼子、费用、容量、公司行为、风控 | 规则矩阵、订单状态机、回测/压力测试 |
| 首席 Python 工程师 | 类型、不可变、资源、并发、异常、CI、依赖、安全 | mypy/ruff、收集数、fd/事务、模糊测试 |
| 评审仲裁人 | 冲突裁决、严重度、最终 Go/No-Go | 评分表、闭环表、路线图 |

**严重度**

- **P0**：会使最新信号为空/错误，或使资金/订单发生不可接受错误；下一次运行前必须修。
- **P1**：材料级正确性/运营风险；扩大影子盘或真实资金前必须修。
- **P2**：健壮性/可维护性/文档；排期修。
- **P3**： polish；可合并到常规迭代。

**停止条件**：9 轴覆盖 + P0/P1 可复现 + 先前审计逐条闭环 + 核心路径无未知。本轮已达到。

### 2.7 元评审：方案是否达到“顶尖”标准

| 检查 | 结果 | 证据 |
|---|---|---|
| 模块覆盖 | **64/64** 个 Python 模块（57 非 `__init__`）静态/定向阅读 | §9.4 |
| 轴覆盖 | **9/9**（架构、数据/PIT、算法、交易、风险、Python、CI、运维、文档） | §1–§5 |
| P0/P1 证据门槛 | **2/2 P0 + 16/16 P1** 均有 E2/E3/E4 证据 | §5.1–5.2 |
| 先前审计闭环 | **8/8** 条逐条判定（多数未关闭） | §6 |
| 真实数据探针 | 股票/指数/PIT/GBBQ/财务均取真实数据 | §9.3 |
| 可复现性 | `docs/review/verify_findings.py` 可重跑；命令可复跑 | §9 |
| 角色冲突仲裁 | 见下 | 本节 |
| 停止条件 | 已满足 | 9 轴 + 证据 + 闭环 |

**冲突仲裁示例**

| 议题 | 冲突 | 仲裁 | 理由 |
|---|---|---|---|
| 再平衡超限 | 架构师：模块未接线，P2；交易员：任何接入都会突破单票上限，P1 | **P1** | 爆炸半径是“真实资金集中度”，不能因“暂未接线”降级；但标注“接入后立即触发” |
| 日历越界 | Python：边界 Edge Case，P3；运维：CSV 最晚 2026-12-31，28 天后可能停摆，P1 | **P2（运营 P1 条件）** | 在线刷新可缓解；离线/刷新失败时升级为 P1 |
| CFFEX 平今 10x | 交易员：应为 15x，P1；证据：未取得中金所现行公告 | **P2 / Open** | 无官方原文不升 P1；列入“合规复核”而非“已确认缺陷” |
| 指数 volume 单位 | 架构师：当前核心路径未用，P2；交易员：容量/ VWAP 一用就错 100 倍 | **P2（使用即 P1）** | 当前不阻塞；任何跨资产量特征/容量分析前必须修 |

**W3 相对 W2 的增量**：W2 会得出“pytest 全绿 + 组件齐全 = 基本可用”；W3 通过“CI 实际收集数”“声明 vs 接线”“先前审计闭环”“真实数据单位”四个 meta-check，把结论修正为“研究强、生产未闭环”。这就是本轮工作流迭代的实际价值。

---

## 3. 项目画像：组件很强，但“生产链”没有闭合

### 3.1 声明 vs 接线矩阵

| 能力 | 有实现 | 有测试 | 接入生产脚本 | 结论 |
|---|---|---|---|---|
| 全市场日线/指数/GBBQ 同步 | 是 | 是（部分被 CI 跳过） | `run_daily_data_sync.sh` → `sync_a_share_5200_tdxdata.py` | 可用 |
| PIT 财务 Table A/B | 是 | 是 | 同步脚本增量更新 | 可用（无 vintage） |
| 技术指标/结构/4 段 Gate | 是 | 是 | **否**（仅测试/E2E 脚本） | 未接线 |
| 因子/ML/Purged WFO | 是 | 是 | **否** | 未接线 |
| 组合构建/再平衡 | 是 | 是 | **否** | 未接线 |
| 动态风险/风险平价 | 是 | 是 | **否** | 未接线 |
| 预交易合规 | 是 | 是 | **否** | 未接线 |
| 信号仲裁 | 是 | 是 | **否** | 未接线 |
| 每日信号 JSON | **否** | — | **否** | **缺失** |
| 影子盘下单/对账 | 是 | 是 | `run_daily_shadow_eod.py`（需外部 signals JSON） | 半闭环 |
| 公司行为结算 | 是（PaperBroker） | 是（仅测试） | **否**（无 GBBQ→broker 调用） | 未接线 |
| AI 报告/幻觉守卫 | 是 | 是 | **否** | 未接线 |
| 回测/容量/冲击成本 | **否**（仅 AlphaScorer） | — | **否** | **缺失** |
| PIT 行业/ST/指数成员 | 仅 `PITIntervalStore` 定义 | 是 | **否** | **数据也缺失** |

### 3.2 关键事实

- `DeterministicGatePipeline`、`PurgedMLAlphaEngine`、`OrthogonalDualTrackEngine`、`HysteresisRebalancer`、`PreTradeComplianceEngine`、`DynamicRiskController`、`UnifiedSignalArbitrator` 在 `packages/` 与 `scripts/` 中**没有生产调用点**（仅测试/导出）。
- `PITIntervalStore` 只有定义与导出，没有任何调用点；`qcore-data` 也没有行业/ST/指数成员数据文件。
- `apply_corporate_action` 只在 `tests/test_sprint2_live_loop.py` 中被调用；`ShadowTradingSession` 从不调用它。
- `HallucinationGuard` / `ReadOnlyToolHarness` / `MultimodalReportPipeline` 只在测试中使用。
- `config.py` 的 `resolve_data_dir` / `resolve_tdx_path` 没有任何调用点；同时 `tdxdata_adapter.py` 仍硬编码 `/home/james/.../wyckoff/connect.cfg`。

**结论**：这是一个“模块级优秀”的库，不是一个“端到端可运行”的平台。Stage C 的脚本只负责“给定权重后的执行与对账”，权重从哪来、风险怎么控、合规怎么过、公司行为怎么结算，均未闭环。

---

## 4. 四专家视角评审

### 4.1 首席量化架构师视角

**做得好的地方**

- 7 包 DAG 清晰，AST 守卫真正执行：跨层 import、pyproject 依赖、Zero-IO 都被机械检查。
- `GateEvidencePacket` 设计成不可变、可哈希、可审计的“证据包”，方向正确。
- 原子 IO + 跨进程锁 + Fail-Closed KillSwitch + 路径穿越防护，是生产级基础设施。
- 数据湖分层（tier + delisted + indices + gbbq + PIT financial + chip/margin）覆盖面广。

**架构级问题**

| ID | 问题 | 证据 | 影响 |
|---|---|---|---|
| A-1 | 缺端到端编排器/信号生成器 | `scripts/run_daily_shadow_eod.py:30` 要求 `--signals-json`；仓库无 `signals/`；无 `generate_daily_signals.py`；`STAGE_C_DEPLOYMENT.md:37` 却已写入 cron | Stage C 无法按部署手册运行 |
| A-2 | 风控/合规/仲裁未接入执行链 | `ShadowTradingSession.run_trading_day()` (`shadow_runner.py:199-256`) 直接使用外部 `target_weights`；`PreTradeComplianceEngine`/`DynamicRiskController`/`UnifiedSignalArbitrator` 无生产调用 | “动态风险执行/预交易合规”是库能力，不是运行行为 |
| A-3 | 两条并行执行实现 | `execution_core.py`（OrderStore/Watchdog/ClearingHouse）与 `broker_gateway.py`（SQLite/PaperBroker）职责重叠；`tail_orchestrator` 与 `shadow_runner` 两条路径 | 语义漂移、测试/维护成本、对账口径不统一 |
| A-4 | 参考数据缺失 | `PITIntervalStore` 仅定义（`pit_metadata.py:18-64`）无调用；数据湖无行业/ST/指数成员文件 | 行业中性、ST 排除、CSI300/A500 验证无法按声称方式复现 |
| A-5 | 缺少可观测/告警/心跳 | 仅有日志与 KillSwitch；无 metrics、trace、run manifest、告警通道 | 生产运行“盲飞”，异常只能靠 EOD 对账事后发现 |
| A-6 | 配置/路径未统一 | `config.py` 未被使用；`tdxdata_adapter.py:52-55` 含个人开发路径 | 可移植性/隐私/部署一致性 |
| A-7 | PIT vintages 未建模 | `uniquant_importer.py:362` 对 `(symbol, report_period)` `keep last`；257,190 行 = 唯一 `(symbol, report_period)` | 无法回答“当时已知什么”，restatement 研究不可复现 |

**架构裁决**：分层与契约是 8.5/10；端到端接线是 4/10。**不要再用“7 包平台”描述它，除非补上 orchestrator + signal generator + reference data。**

### 4.2 首席算法工程师视角

**做得好的地方**

- `PurgedWalkForwardSplitter` 明确跟踪 `event_exit_date_idx`，purge 重叠标签、embargo、lookback buffer；`CPCVPBOAnalyzer` 用前缀和避免矩阵复制。
- `PlaceboAuditor` 多 cutoff + 全 OHLCV 扰动 + 200 次同掩码 block permutation，方向正确。
- `deflated_sharpe_ratio` 使用非年化 SR + Bartlett `T_eff` + Pearson 峰度投影；`nyholt_effective_trials` 用相关矩阵特征值；`LORDPlusPlusLedger` 原子持久化。
- `normalize_panel_fwl` 的 O(T·N) FWL 中性化，性能实测 250×5000 为 ~108 ms。
- `pit_fundamentals.py` 的 `ann_date + 1 trading day`、TTM 4 季、PE/PB 真实市值，主链路正确。

**算法级问题**

| ID | 问题 | 证据 | 影响 |
|---|---|---|---|
| B-1 | **P0：最新 `horizon_days` 天无 ML 预测** | `ml_alpha.py:130` 循环 `range(min_train_days+gap, t-horizon_days)`；复现 `ml_last_day_finite=0`，`t-11=30` | 最新交易日信号为空；融合链路退化为 QAR |
| B-2 | Z_CNMM 负利润 + 正 OCF 被当成“更安全” | `pit_fundamentals.py:276` `ocf/(abs(np)+1e-6)`，权重 -0.20；复现 `z(+OCF)=-0.1715` vs `z(-OCF)=+0.2434` | 亏损但现金流为正的公司被系统性低估风险 |
| B-3 | 再平衡 `max_weight` 在少持仓时被突破 | `rebalancer.py:90-98` 5 只持仓、`max_weight=0.10`，输出 0.20/只、sum=1.0 | 单票集中度翻倍；合规若接入会拒单 |
| B-4 | Drawdown 正负号契约冲突 | `DynamicRiskController` 期望 `portfolio_dd=-0.11`（`dynamic_risk.py:111`）；`PositionSizer` 期望 `+0.12`（`risk_and_sizing.py:53`）；`PaperBrokerGateway.query_account` 返回正 `drawdown`（`broker_gateway.py:305`） | 若将 broker 输出喂给动态风险，回撤刹车静默失效（实测 +0.11→0.9 仓位，-0.11→0.5） |
| B-5 | PIT 财务无 restatement/vintage | `uniquant_importer.py:362`；数据 257,190 行 = 唯一 `(symbol,report_period)` | 不能重建历史已知集；自评中的“restatement 保留”不可信 |
| B-6 | PIT 交易日历偏移 | `pit_fundamentals.py:71-77` 仅跳周末；3,605 个公告日中 119 个（3.3%）与权威日历的 `next_trading_day` 不一致 | 非交易日/审计语义偏差；注入权威日历可消除 |
| B-7 | AlphaScorer 初始建仓摩擦高估 | `cross_section.py:194-197`；首次 0→1 权重 one-way=0.5，friction=5.5bps，而实际买入仅 3bps | 净收益被系统性低估约 2.5bps/次建仓；成本优化信号被扭曲 |
| B-8 | CPCV purge 只从 IS 扣减 | `validation.py:196-210` 对 OOS 边界未同样扣减 | PBO 估计偏乐观（程度有限，但应一致性处理） |
| B-9 | `to_float32` 对 amount/价格精度 | `panel_tensor.py:60-72` 全部转 float32 | 大额 amount/高价股特征精度下降；应仅对收益/比率转 float32 |
| B-10 | `diff(4)`/`shift(4)` 假设季度连续 | `pit_cnmm_qar.py:65-67` | 早期年报-only 公司 `roe_yoy_delta`/`dsri` 错位 |

**算法裁决**：统计防线的“设计”是 8.5/10；但“最新信号可用性”和“符号/契约一致性”是 5/10。**修 B-1 之前，任何“今日 ML 选股”结论都不成立。**

### 4.3 顶级交易员视角

**做得好的地方**

- 主板/创业板/科创板/北交所的涨跌停、IPO 前 5 日/首日无限制、`(min_buy_shares, buy_step_shares)`、印花税 2023-08-28 切换、过户费、最低佣金，基本正确。
- `PaperBrokerGateway` 覆盖 T+1、冻结资金、部分成交、撤单幂等、公司行为（测试覆盖）、EOD 对账。
- KillSwitch 对 BUY 阻断、SELL 放行；Watchdog 永不取消 SELL/PROTECTIVE_EXIT，符合风险直觉。
- `compute_survival_mask` 用 ADV20 + 250 日回撤剔除“僵尸/崩盘”标的，方向正确。

**交易级问题**

| ID | 问题 | 证据 | 影响 |
|---|---|---|---|
| C-1 | **ST 涨跌停绕过** | `broker_gateway.py:200-205` 调 `check_limit_status` 不传 `name`；复现 ST 109/100 被接受为 FILLED；带 `name="ST测试"` 时 `is_limit_up=True` | 实盘会被交易所拒单；影子盘会产生虚假成交 |
| C-2 | 主板/北交所价格笼子未实现 | `market_rules.py:149-159` 仅 GEM/STAR；复现主板 103/100、北交所 106/100 都返回 True | 限价单可能超出有效申报范围；需按现行交易所规则补 2%/5% 笼子（请合规复核） |
| C-3 | 板块卖出步长/SSOT 冲突 | `market_rules.py:134-146` 硬编码 `%100`；`shadow_runner.py:128-153` 自建只认 `688`；复现 688981 卖 235/298 被拒，BSE 买 250→200，689 卖 235→200 | 合法减仓被拒；北交所/689 下单数量错误 |
| C-4 | SLA 日期不校验 | `hot_lake.py:267-274` 只查 `status=="GREEN"`；实际 `pre_market_sla.json` 为 2026-12-02，评审日 2026-12-03 仍通过 | 用昨天的数据跑今天的盘；Fail-Closed 形同虚设 |
| C-5 | 流动性过滤对缺失值 Fail-Open | `dynamic_risk.py:372` `~isfinite(adv20)` or `adv20>=floor`；复现全 NaN amount → 全部 True | 停牌/无成交标的绕过流动性闸门 |
| C-6 | 公司行为未接入影子盘 | `broker_gateway.py:314` 有 `apply_corporate_action`，但 `shadow_runner.py` 从不调用；仅测试调用 | 分红/送转后 NAV、目标权重、持仓成本全部失真 |
| C-7 | 没有 A 股现实回测 | 仅有 `AlphaScorer` top-quantile；无 T+1、涨跌停锁死、停牌、冲击成本、容量、指数成员 survivorship | 自评收益/夏普不可复现；无法做容量/压力测试 |
| C-8 | CFFEX 平今费率待核 | `cffex_engine.py:42-44` 硬编码 `close_today_multiplier=10`；按历史 IF/IH/IC/IM 规则平今常为开仓 15 倍（需按中金所最新公告复核） | 若确认，平今费用低估 33% |
| C-9 | 开仓/部分成交生命周期不完整 | `broker_gateway.py` 中 `OPEN`/`PARTIALLY_FILLED` 无后续 fill/retry API；冻结资金不持久化到 `shadow_state.json` | 重启后冻结资金丢失；部分成交剩余腿无处理 |
| C-10 | 涨跌停/停牌在回测/组合中缺锁 | 仅 broker 拒单；`HysteresisRebalancer` 不知道涨跌停/停牌 | 回测会假设可买/可卖，产生虚假收益 |

**交易裁决**：规则“知识”是 7.5/10；执行“闭环”是 4.5/10。**在修 C-1~C-6 之前，影子盘 NAV 只能当玩具，不能当业绩。**

### 4.4 首席 Python 工程师视角

**做得好的地方**

- `from __future__ import annotations`、类型注解、`slots=True`、`MappingProxyType`、`StrEnum`、`Decimal`；mypy 全绿。
- 原子写（临时文件 + fsync + replace + 父目录 fsync）、跨进程锁、KillSwitch 损坏即 killed。
- 无 `eval/exec/pickle/subprocess`；SQLite 全参数化；EvidenceCache/LakeStorage 路径穿越防护。
- 测试数量与覆盖面高于多数研究项目；有 P0 红队用例。

**工程级问题**

| ID | 问题 | 证据 | 影响 |
|---|---|---|---|
| D-1 | **CI 静默跳过 40 个测试** | `ci.yml:27-28` 用 `unittest discover`；`test_ea82734_fixes.py` / `test_mootdx_financial_channel.py` 是 pytest 模块级函数；`pytest` 147 vs `unittest` 107 | 数据/日历/财务通道回归未在 CI 执行 |
| D-2 | **ruff 全仓红** | `ruff check packages tests scripts` 4 errors；`B017` 在 `tests/test_v301_uniquant_and_hardening.py:77` | CI 会失败；`pre-commit` 也会阻断提交 |
| D-3 | 不可变契约浅冻结 | `contracts.py:28-29` 对已是 `MappingProxyType` 的值直接返回；复现 `metadata["nested"]["x"]=999` 成功 | “递归不可变/证据哈希稳定”声明不成立（对预包装输入） |
| D-4 | `DataCleaner` 未排序先 `ffill` | `cleaner.py:31-36`；乱序数据复现 12-02 的 open 被填成 12-03 的 10.0（应为 12-01 的 8.0） | 乱序输入产生错误价格；数据修复不可复现 |
| D-5 | SQLite 连接未显式关闭 | `broker_gateway.py:67-71,95-118` `with self._connect() as conn` 只 commit，不 close | CPython 引用计数会兜底，但 PyPy/异常保留 traceback 时可能耗尽 fd；应 `contextlib.closing` 或持久连接 |
| D-6 | 现金/持仓/账本非事务 | `submit_order` 先改内存再写 ledger；写失败会不一致 | 账本与内存漂移；对账才发现 |
| D-7 | 宽泛 `except Exception` | `adapters.py:84,107`、`tdxdata_adapter.py` 多处 | 掩盖编程错误/数据错误；失败只记为“failed symbol” |
| D-8 | 文档/声明漂移 | `README.md:31` 称 117 tests/88.6%，实际 147/89%；`ACCEPTANCE_REPORT` 仍写 v2.0 50 tests；`DATA_FOUNDATION_REPORT` 称 volume 全是股 | 信任成本高；评审需反复复算 |
| D-9 | 依赖/CI 不可复现 + 门禁口径不一致 | `pyproject` 用 `>=`，CI 用 `pip install` 最新版，未用 `uv.lock`；`tdxdata` 被 monkey-patch；CI 步骤名 >=70% 而 `pyproject.toml:59` 为 80% | 上游协议/版本变化可静默破坏；门禁口径漂移 |
| D-10 | AI 守卫可被未知指标绕过 | `hallucination_guard.py:244-256` 只校验 truth 中存在的 key；复现 `毛利率=95%` 的表格与行内文本均 PASSED | “零容忍”声明过度；应维护封闭指标白名单/未知即拒绝 |
| D-11 | 数据校验不完整 | `validator.py:23-34` 不查 amount NaN、重复日期、排序、PIT | 脏数据可进入湖 |
| D-12 | LakeReader 回退不完整 | `lake_reader.py:99-112` 只有 `parts` 全空才回退 per-symbol；混合 tier/daily 时会漏标的 | 单标的/混合读取不完整 |

**工程裁决**：代码工艺是 8/10；验证与运行可靠性是 5/10。**“本地全绿”不等于“CI 全绿”，更不等于“生产可复现”。**

---

## 5. 缺陷汇总（权威表）

> 证据级别：E0 静态；E1 单测；E2 进程内复现；E3 真实数据；E4 CI/命令。  
> P0/P1 均至少有 E2；数据类有 E3；门禁类有 E4。

### 5.1 P0（下一次运行前必须修）

| ID | 缺陷 | 位置 | 证据 | 影响 | 修复 |
|---|---|---|---|---|---|
| P0-01 | WFO 最新 `horizon_days` 天无预测 | `qcore-factors/.../ml_alpha.py:130` | `ml_last_day_finite=0`；`t-11=30`（E2） | 最新日 ML 信号为空；融合退化 | 循环上界改 `t`；训练/评估用 `isfinite` 自动跳过未到期标签；加回归测试 |
| P0-02 | Stage C 无信号生成器 | `scripts/run_daily_shadow_eod.py:30`；`STAGE_C_DEPLOYMENT.md:37`；无 `generate_daily_signals.py`/`signals/` | `ls scripts`、`find signals`（E0/E4） | 部署手册的 cron 无法运行 | 新增 `scripts/generate_daily_signals.py`：PIT panel → 因子 → 组合 → 风险/合规 → 原子 JSON + run manifest |

### 5.2 P1（扩大影子盘/真实资金前必须修）

| ID | 缺陷 | 位置 | 证据 | 影响 | 修复 |
|---|---|---|---|---|---|
| P1-01 | 再平衡单票超限 | `qcore-execution/.../rebalancer.py:90-98` | 5 持仓、cap 0.10 → max 0.20（E2） | 集中度翻倍；合规拒单 | 若 `k*max_weight<1`，保留现金、不强制归一；或抛“不可行” |
| P1-02 | 板块步长/舍入 SSOT 冲突 | `market_rules.py:134-146`；`shadow_runner.py:128-153` | 688981 235/298 拒；BSE 250→200；689 235→200（E2） | 合法减仓被拒/下单错误 | L0 `validate_order_shares` 按 `get_board_rule` 分支；L4 复用 L0 舍入 |
| P1-03 | ST 涨跌停绕过 | `broker_gateway.py:200-205` | ST 109/100 FILLED；带 name 时 limit-up（E2） | 实盘拒单/影子假成交 | 传入 PIT ST 标记/name；`check_limit_status` 按板块+ST |
| P1-04 | 主板/BSE 价格笼子缺失（规则待合规复核） | `market_rules.py:149-159` | 主板 103/100、BSE 106/100 返回 True（E2） | 限价单越界；交易所拒单 | 按现行规则实现主板 2%、北交所 5%（合规复核后） |
| P1-05 | SLA 日期不校验 | `hot_lake.py:267-274` | 实际 2026-12-02 SLA 在 12-03 仍通过（E2/E3） | 用旧数据交易；Fail-Closed 失效 | `assert_sla_green(..., as_of_date)`；要求 `expected_trade_date==latest_trading_day` |
| P1-06 | 流动性缺失 Fail-Open | `dynamic_risk.py:372` | 全 NaN amount → mask 全 True（E2） | 停牌/僵尸标的绕过闸门 | 当期 amount>0 或明确首 20 日豁免；缺失即 fail-closed |
| P1-07 | Z_CNMM 负利润符号错误 | `pit_fundamentals.py:273-277` | 正 OCF z=-0.1715 < 负 OCF z=+0.2434（E2） | 亏损但现金流为正的公司风险被低估 | 用带符号 NP 或分“亏损/盈利”两套特征；加测试 |
| P1-08 | Drawdown 正负号契约冲突 | `dynamic_risk.py:111`；`risk_and_sizing.py:53`；`broker_gateway.py:305` | +0.11→0.9 仓位，-0.11→0.5（E2） | 回撤刹车静默失效 | 统一为“负回撤”或 `Drawdown` 值对象；全链路契约测试 |
| P1-09 | CI 少跑 40 测试 + ruff 红 | `ci.yml:24,27-28` | pytest 147 vs unittest 107；已提交树至少 `B017` 一错，本地全仓 4 errors（E4） | 验证门禁失真 | CI 改 `pytest`；加“收集数≥147”门槛；修 B017；锁定 lint 范围 |
| P1-10 | PIT 无 vintage/restatement | `uniquant_importer.py:362` | 257,190 行 = 257,190 唯一 `(symbol,period)`（E3） | 无法重建历史已知集 | 存 `(symbol,report_period,ann_date,is_restated)` 多版本；桥接选 `<= as_of` 最新 |
| P1-11 | 风控/合规/仲裁未接线 | `shadow_runner.py:199-256`；grep 无生产调用 | E0/E2 | “动态风险执行”仅是库 | 新增 orchestrator：数据→因子→组合→风险→合规→仲裁→执行 |
| P1-12 | 公司行为未接入影子盘 | `broker_gateway.py:314`；`shadow_runner.py` 无调用 | E0/E3（仅测试调用） | 分红/送转后 NAV/权重失真 | 每日从 GBBQ 取事件→`apply_corporate_action`；加回归 |
| P1-13 | 无 A 股现实回测 + 现有 E2E 未复权 | 仅 `cross_section.py` AlphaScorer；`scripts/e2e_factor_analysis.py:26` 读 raw `hot_eod` | 000001.SZ 2026-06-12 raw 5d -3.01% vs QFQ +0.19%（E3） | 收益/夏普不可复现；容量未知 | 事件驱动回测：T+1、涨跌停、停牌、费用、冲击、退市/成员；E2E 改 QFQ |
| P1-14 | 参考数据缺失 | `pit_metadata.py:18-64` 无调用；无行业/ST/成员文件 | E0/E3 | 行业中性/ST/CSI300 验证不可复现 | 建 PIT 行业、ST、指数成员表并接入 |
| P1-15 | 指数 volume 单位错误 | `import_uniquant_base.py:122-134`；`indices.parquet` | amount/volume=1744.92 vs close 3667.76（E3） | 跨资产量/VWAP/容量 100 倍失真 | 导入时统一为股；validator 按资产类型校验 |
| P1-16 | Cleaner 乱序 ffill | `cleaner.py:31-36` | 12-02 open 填成 10.0（应 8.0）（E2） | 脏数据/乱序输入产生错误价格 | 先排序/去重再 ffill；加乱序测试 |

### 5.3 P2（排期修）

| ID | 缺陷 | 位置 | 证据 | 影响 | 修复 |
|---|---|---|---|---|---|
| P2-01 | 有限交易日历越界 | `trade_calendar.py:59-69` | `next_trading_day(2026-12-02)` → `OverflowError`（E2） | 2026-12-31 后/离线模式失败 | 边界显式抛错或回退工作日；日志告警 |
| P2-02 | PIT 日历回退偏移 | `pit_fundamentals.py:71-77` | 3.3% 公告日与权威日历不一致（E3） | 审计/间隔语义偏差 | 强制注入 `load_trade_calendar`；离线用 CSV |
| P2-03 | AlphaScorer 建仓摩擦高估 | `cross_section.py:194-197` | 首次 5.5bps vs 实际 3bps（E2） | 净收益低估/成本优化偏差 | 区分“从现金买入”与“换仓”；单边计费 |
| P2-04 | 契约浅冻结 | `contracts.py:28-29` | 嵌套 dict 可变（E2） | 证据哈希/不可变声明不成立 | 对 `MappingProxyType` 也递归冻结；加测试 |
| P2-05 | AI 守卫未知指标放行 | `hallucination_guard.py:244-256` | “毛利率 95%”PASSED（E2） | 幻觉可绕过 | 封闭指标白名单；未知 key 即 violation |
| P2-06 | 订单生命周期/冻结资金持久化 | `broker_gateway.py`；`shadow_runner.py:101-125` | OPEN/PARTIAL 无后续 fill；`_frozen_cash` 不入 state | 重启丢冻结资金；剩余腿悬空 | 明确 fill/retry API；持久化 frozen cash；对账 |
| P2-07 | SQLite 关闭/耐久性 | `broker_gateway.py:67-71` | `with conn` 不 close；`synchronous=NORMAL` | fd/崩溃耐久性 | `closing()` 或连接池；订单账本用 `FULL` |
| P2-08 | float32 精度 | `panel_tensor.py:60-72` | amount/价格全转 float32 | 特征/成本精度 | 仅转收益/比率；大额字段保留 float64 |
| P2-09 | DataValidator 不完整 | `validator.py:23-34` | 不查 amount/重复/排序 | 脏数据入湖 | 增加 schema/重复/排序/PIT 检查 |
| P2-10 | LakeReader 回退不完整 | `lake_reader.py:99-112` | 混合 tier/daily 漏标的（E0） | 单标的读取缺失 | 逐标的回退/合并 |
| P2-11 | 个人路径/配置未用 | `tdxdata_adapter.py:52-55`；`config.py` 无调用 | E0 | 可移植性/隐私 | 移除个人路径；统一 `resolve_*` |
| P2-12 | 文档/声明漂移 | `README.md:31`；`DATA_FOUNDATION_REPORT`；`ACCEPTANCE_REPORT` | E0/E4 | 信任成本 | 用脚本生成 README 指标；删除过时报告/标注版本 |
| P2-13 | `ann_date` 缺失插补非 PIT 安全 | `uniquant_importer.py:330-346` | 年报 +120/中报 +60 可能早于真实公告 | 若启用会前视 | 生产禁用；或取法定披露截止日+1 |
| P2-14 | CFFEX 平今 10x 待核 | `cffex_engine.py:42-44` | 历史规则多为 15x | 费用低估 | 按中金所最新公告复核并参数化 |
| P2-15 | 无监控/告警/心跳 | 全局 | E0 | 运行盲飞 | metrics + structured log + alert + run manifest |
| P2-16 | AI/Gate/Report 未接线 | `qcore-ai`；`gates.py` | 无生产调用 | 能力闲置 | 在 orchestrator 中接入证据包/报告 |
| P2-17 | TDX day/gpsj 前缀表缺 302 | `tdx_day_reader.py:32-36` | E0 | 创业板 302 代码的 day/gpsj 文件被 `scan_*` 跳过 | 前缀表加入 302；加测试 |

---

## 6. 先前审计闭环表（对自评的复核）

| 先前报告条目 | 原判定 | 本次复核 | 证据 |
|---|---|---|---|
| #1 `PurgedMLAlphaEngine` 最新 `horizon_days` 全 NaN | P0 | **仍未关闭** | `ml_last_day_finite=0`（E2） |
| #2 `e2e_factor_analysis.py` 未复权 + 31s 面板 | P0 | **仍未关闭**（脚本仍未入库，仍读 raw `hot_eod`） | `scripts/e2e_factor_analysis.py:26,44`；`git status` |
| #3 科创板/北交所卖出零股冲突 | P1 | **仍未关闭** | 688981 235/298 拒；BSE/689 舍入错（E2） |
| #4 Stage C 缺每日信号生成器 | P1 | **仍未关闭** | 无 `signals/`/`generate_daily_signals.py`（E0/E4） |
| #5.1 `compute_survival_mask` 停牌无量穿透 | P2 | **仍未关闭** | 全 NaN amount → 全 True（E2） |
| #5.2 Meta-labeling 负分缩放 | P2 | **仍未关闭**（代码未改） | `ml_alpha.py:195-219`（E0） |
| #5.3 日历越界死循环 | P2 | **仍未关闭**（实际为 OverflowError） | `timeout 3` → `OverflowError`（E2） |
| #5.4 `HysteresisRebalancer` 超限 | P2 | **仍未关闭** | 0.20 vs 0.10（E2） |
| #5 其他（个人路径/重复 GBBQ/NaN warning） | P2/P3 | 部分仍存在 | `tdxdata_adapter.py:55`；warnings 仍出现 |

**结论**：仓库内自评报告已经识别了多数问题，但**没有闭环**。本次评审不是重复造轮子，而是确认“自评发现的 P0/P1 仍然是 P0/P1”。

---

## 7. 评分与裁决

### 7.1 九维评分

| 维度 | 分数 | 依据 |
|---|---:|---|
| 架构与分层 | 8.0 | DAG/Zero-IO/契约强；缺 orchestrator/重复执行路径 |
| 数据与 PIT | 7.5 | 复权/YTD/ann_date+1 强；无 vintage/指数单位/参考数据 |
| 算法与统计 | 8.0 | Purged WFO/CPCV/DSR/Placebo 强；最新日 NaN/Z_CNMM 符号 |
| 交易规则与执行 | 5.5 | 基础规则好；ST/笼子/步长/SLA/公司行为有硬伤 |
| 风险与组合 | 6.0 | 模块丰富；未接线 + drawdown 符号冲突 + 再平衡超限 |
| Python 工程质量 | 8.0 | 类型/原子 IO/锁/路径安全强；浅冻结/SQLite/宽异常 |
| 验证与 CI | 5.0 | 147/89% 但 CI 107 + ruff 红 + 未入库 E2E |
| 运维与可观测 | 4.5 | 有 SLA/KillSwitch/manifest；无 metrics/alert/心跳 |
| 文档与声明一致性 | 5.5 | 文档多但漂移；“production-grade”过度 |
| **综合（等权）** | **6.5** | 研究强、生产弱 |

### 7.2 Go / No-Go

| 场景 | 裁决 | 条件 |
|---|---|---|
| 继续研究/因子实验 | **GO** | 修 P0-01；CI 改 pytest；保留当前 DAG/统计防线 |
| Stage C 影子盘 | **NO-GO（有条件）** | 必须完成 P0-01/02 + P1-01~P1-08 + P1-11/12/16；否则 NAV 不可信 |
| 真实资金 | **NO-GO** | 另需券商适配器、真实成交/滑点、合规、监控、容量、灾备 |
| 对外宣称“生产级平台” | **NOT SUPPORTED** | 改为“研究 + 数据 + 影子盘工具包”，或补齐全链路 |

### 7.3 如果只做五件事

1. **修 P0-01**：WFO 循环上界到 `t`，加“最新日必须有预测”的回归测试。
2. **补 P0-02**：实现 `generate_daily_signals.py`，把 PIT→因子→组合→风险→合规→JSON 串起来。
3. **修 P1-02/03/04/05**：L0 规则 SSOT + ST + 笼子 + SLA 日期校验；这是交易正确性的底线。
4. **接 P1-11/12/08**：orchestrator 接入风险/合规/仲裁/公司行为；统一 drawdown 符号。
5. **修 P1-09/01/06/07/16**：CI 真跑 147；再平衡保留现金；流动性 fail-closed；Z_CNMM 符号；Cleaner 排序。

---

## 8. 修复路线图

### 第 0–7 天（P0 + 验证门禁）

- [ ] `ml_alpha.py` 循环上界改 `t`；新增 `np.isfinite(preds[-1]).any()` 回归。
- [ ] 新增 `scripts/generate_daily_signals.py` + JSON schema + 原子写 + run manifest。
- [ ] CI 改 `pytest`；增加“收集数 ≥ 当前 147”门槛；修 `B017`；`ruff check packages tests scripts` 归零。
- [ ] `FreshnessValidator.assert_sla_green` 增加 `as_of_date` 校验；当前实际 SLA 应判 RED。
- [ ] 将 `scripts/e2e_factor_analysis.py` 入库或删除；若入库，改用 QFQ 收益。

### 第 1–3 周（交易/风控正确性）

- [ ] L0 `validate_order_shares` 按 `get_board_rule` 分支；L4 复用 L0 舍入；加主板/GEM/STAR/BSE/689 矩阵测试。
- [ ] `PaperBrokerGateway` 接收 PIT ST/name；实现主板 2%、BSE 5% 笼子（合规复核）。
- [ ] `HysteresisRebalancer` 在 `k*max_weight<1` 时保留现金；加 5 持仓 0.10 用例。
- [ ] `DynamicRiskController`/`PositionSizer`/broker 统一 drawdown 符号；加契约测试。
- [ ] `compute_survival_mask` 对缺失/零 amount fail-closed。
- [ ] `ZCNMMCalculator` 负利润符号修正；加亏损+正 OCF 用例。
- [ ] `DataCleaner` 先排序/去重再 ffill；加乱序用例。

### 第 3–8 周（数据/回测/运维）

- [ ] PIT vintage 表：`(symbol, report_period, ann_date, is_restated)` 多版本；桥接 `<= as_of` 选择。
- [ ] PIT 行业/ST/指数成员表；接入 `PITIntervalStore`。
- [ ] 指数 volume 统一为股；validator 按资产类型检查。
- [ ] 事件驱动回测：T+1、涨跌停、停牌、费用、冲击、退市/成员；复现 `EVOLUTION_FINAL_REPORT`。
- [ ] 公司行为接入影子盘：GBBQ→`apply_corporate_action`。
- [ ] 监控：run manifest、结构化日志、指标、告警、心跳。
- [ ] 订单生命周期/冻结资金持久化/事务化；SQLite `closing` + `FULL`。
- [ ] 契约深冻结；AI 守卫未知指标拒绝；文档指标自动生成。

### 第 2–3 个月（真实资金准备）

- [ ] 券商适配器（QMT/PTrade）实现 `BrokerExecutionProtocol`；订单幂等、回报、撤改、对账。
- [ ] 容量/冲击/借券/对冲（CFFEX）联调；压力测试与灾备演练。
- [ ] 独立复现 alpha：不同 universe、不同年份、不同成本；报告 PBO/DSR/容量。
- [ ] 安全审计：密钥、权限、审计日志、依赖锁定（`uv.lock` + hash）。

---

## 9. 验证附录

### 9.1 命令结果

```text
$ python -m pytest -q
147 passed, 20 warnings in 8.10s

$ python -m unittest discover -s tests -p 'test_*.py'
Ran 107 tests in 5.458s
OK

$ python -m coverage run -m pytest -q && python -m coverage report
TOTAL  6243  674  89%

$ python -m coverage run -m unittest discover -s tests -p 'test_*.py' && python -m coverage report
TOTAL  6243  812  87%

$ python3 scripts/check_dag_boundaries.py packages
PASSED: All packages under 'packages' satisfy hardened 4-layer DAG, Zero-IO, pyproject, and 3rd-party dependency rules.

$ mypy packages
Success: no issues found in 64 source files

$ ruff check packages
All checks passed!

$ ruff check packages tests scripts
Found 4 errors.
# F401/F841 in untracked scripts/e2e_factor_analysis.py; B017 at tests/test_v301_uniquant_and_hardening.py:77

$ git status --short
?? scripts/e2e_factor_analysis.py
```

### 9.2 对抗复现（`docs/review/verify_findings.py` 节选）

```json
{
  "ml_last_day_finite": 0,
  "ml_t_minus_11_finite": 30,
  "rebalancer_n_holdings": 5,
  "rebalancer_sum_weights": 1.0,
  "rebalancer_max_weight": 0.2,
  "rebalancer_cap_is_0.10": false,
  "star_sell_298_to_235_allowed": false,
  "shadow_round_buy_BSE_250": 200,
  "contract_round_buy_BSE_250": 250,
  "shadow_round_sell_STAR689": 200,
  "stale_sla_accepted": true,
  "cleaner_filled_open_1202": 10.0,
  "cleaner_expected_open_1201": 8.0,
  "survival_mask_on_all_nan_amount": true,
  "st_limit_status_109_of_100": true,
  "gateway_st_order_status": "FILLED",
  "zcnmm_positive_ocf_z": -0.1715,
  "zcnmm_negative_ocf_z": 0.2434,
  "zcnmm_positive_ocf_lower_risk_than_negative": true,
  "index_implied_avg_price_amount_over_volume": 1744.92,
  "index_close": 3667.76,
  "pit_a_rows": 257190,
  "pit_a_unique_symbol_period": 257190
}
```

### 9.3 关键数据探针

- **复权恒等式**：600519.SH `adj_close*adj_volume == close*volume` 最大相对误差 `2.9e-16`（E3）。
- **YTD→单季**：600519.SH 2026Q3 `revenue_q=40.267bn`，YTD Q3 130.971bn − H1 90.703bn，正确（E3）。
- **除权失真**：000001.SZ 2026-06-12 现金分红 0.36 元；原始 5 日收益 `-3.01%`，QFQ `+0.19%`，差 3.2 个百分点（E3）。这说明任何用 raw close 的收益回测都会有系统性偏差。
- **实际 SLA**：`data_lake/pre_market_sla.json` 仍为 2026-12-02，但 `assert_sla_green()` 返回 GREEN（E2/E3）。
- **日历越界**：`AShareTradeCalendar(trade_dates=...).next_trading_day(2026-12-02)` 在 3 秒超时内抛出 `OverflowError`，不是显式业务错误（E2）。
- **AI 守卫**：`| 毛利率 | 95% |` 与 `毛利率 95%` 均 `passed=True`（E2）。

### 9.4 评审工作量

- 静态阅读/定向阅读：7 包 64 个模块；`tdxdata_adapter.py` 1,245 行重点阅读（连接/分页/解码/池）。
- 命令执行：pytest、unittest、两套 coverage、DAG、mypy、ruff、git、数据探针、 adversarial harness。
- 真实数据：`data_lake` 股票/指数/PIT/GBBQ/财务；覆盖 5,582 只股票、548 只指数。
- 先前审计：逐条复核 8 项 P0/P1/P2。

---

## 10. 局限与未验证项

1. **未连接外网实时 TDX/AkShare/mootdx 做长时间稳定性测试**；只做了静态/单测/mock 与本地数据湖。
2. **未接真实券商**（QMT/PTrade）；PaperBroker 的滑点/成交概率/拒单/回报时序未验证。
3. **未复现策略收益/夏普**；`EVOLUTION_FINAL_REPORT` 的数字无法由仓库内脚本端到端复现（脚本未入库/未复权）。
4. **未对全部 1,245 行 TDX 适配器做逐行审计**；重点在连接、分页、解码、池化路径。
5. **主板 2%/北交所 5% 价格笼子、CFFEX 平今 15x** 依赖交易所最新规则；本报告标注为“需合规复核”，未拿到官方页面原文（网络搜索不可用）。
6. **未评估 alpha 是否真的有预测力**；本报告只评“机器是否正确”，不评“策略是否赚钱”。

---

## 11. 最终结论

**QuantCore 的“量化内核”值得保留和继续投入**：分层 DAG、不可变证据包、PIT `ann_date+1`、QFQ 复权、Purged WFO/CPCV/Placebo/DSR、原子 IO/KillSwitch，这些是很多量化项目缺失的底层纪律。

**但“生产平台”的声明不成立**：
- 最新日 ML 信号为空（P0-01）；
- Stage C 没有信号生成器（P0-02）；
- 风控/合规/仲裁/公司行为没有接入执行链（P1-11/12）；
- A 股规则仍有 ST/笼子/步长漏洞（P1-02/03/04）；
- SLA 过期仍 GREEN（P1-05）；
- CI 少跑 40 个测试且 ruff 红（P1-09）；
- PIT 无 vintage、无行业/ST/成员、指数单位错（P1-10/14/15）；
- 无现实回测（P1-13）。

**建议的对外表述**：
> QuantCore v3.0.1 是一个工程纪律较强的 A 股研究、数据与影子盘工具包；其 Stage C 影子盘在补齐信号生成、风控/合规接线、公司行为与 A 股规则后，可用于纸面交易验证；在补齐券商适配、现实回测、容量/监控/灾备前，不应路由真实资金。

**下一次评审的入口条件**（满足后再评“生产就绪”）：
1. `pytest` 与 CI 收集数一致且 ≥147，ruff/mypy/DAG 全绿；
2. 最新交易日 `preds[-1]` 至少 1 个有限值，且有回归测试；
3. `generate_daily_signals.py` → `run_daily_shadow_eod.py` 在无人工干预下连续跑 20 个交易日；
4. 影子盘每日调用公司行为、合规、动态风险，且 drawdown 符号契约测试通过；
5. 回测脚本可复现 `EVOLUTION_FINAL_REPORT` 的核心数字（含 T+1/涨跌停/费用/退市）。

---

*本报告的所有 P0/P1 结论均可用 `docs/review/verify_findings.py` 与第 9 节命令复现。若代码在评审后被修改，请以修改后的 commit 重新跑该脚本再更新结论。*
