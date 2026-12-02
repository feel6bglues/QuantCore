# QuantCore 实现质量评估报告

> 方法：麦肯锡结构化拆解工具箱（MECE 议题树 / Issue Tree / So-What 链 / 金字塔原理 / 假设导向验证）
> 版本：v1.1 ｜ 日期：2026-12-02 ｜ 评估对象：QuantCore 2.9.2（`packages/` 7 包、58 源模块、7,935 LOC、70 测试）
> 证据来源：4 条并行勘察线（架构 / 测试与 CI / 代码质量与技术债 / 文档与量化正确性），全部结论附 file:line 或实测数字。
>
> **v1.1 修订 — 一手复核升级**：原 v1.0 中标记为"转述级"（子代理实跑）的机器可验证结论，已由本报告作者**亲手复跑/复算**，数字逐一对上、无一出入，全部升级为 🟢 一手证据（详见 §5）。仅 PIT `pit_fundamentals.py` 与数值安全的"SOUND"仍为 🟡 源码阅读级（逐行核对公式，未做端到端财务面板数值回归）。

---

## 0. 执行摘要（金字塔顶）

**核心判断**：QuantCore 是一个**工程纪律显著高于典型量化研究代码**的项目——它的分层架构、PIT 前视偏差防护、fail-closed 设计都达到生产系统的水准，且有机械化的守卫强制执行。**但项目存在一个贯穿性的"声明≠现实"落差**：README 与包元数据把系统描述为端到端可用的 production-grade 引擎，而实际的数据接线、质量门禁、依赖声明三处都与描述不符。

| 维度（MECE） | 评分 /10 | 一句话 So-What |
|---|---|---|
| 架构与模块化 | **9.0** | 分层 DAG 干净且被 AST 守卫强制；唯一盲点是守卫不查"未使用的声明依赖" |
| 量化正确性（复权/PIT/数值） | **8.5** | 复权、PIT、数值安全三块 SOUND，常见前视漏洞均被堵住；少数数据契约风险 |
| fail-closed 与防御性设计 | **9.0** | 非口号，写进代码与装饰器；0 个裸 except，仅 1 处有界吞咽 |
| 测试与覆盖率 | **7.5** | 88% 覆盖、70 测试 7s 全绿、安全路径测试优秀；但 12/16 文件仅 happy-path、纯 unittest |
| 工程规范（类型/安全卫生） | **8.0** | 100% 返回注解、0 提交密钥、0 硬编码路径；mypy 未开 strict |
| **门禁一致性（关键缺口）** | **5.0** | 声明为门禁的 ruff(413 错)/mypy(16 错) **实际是红的**，门禁名存实亡 |
| 文档与可上手性 | **6.0** | 顶层 README 偏薄、无架构文档/分包 README/API 文档；docstring 仅 17% |
| Git 与可维护性信号 | **5.0** | 仅 4 次提交/1 作者，churn/blame 信号被抹平 |

**综合**：**7.4 / 10**（带不确定区间：内核 8.5–9.0 高置信 / 工程自洽性 5.0–7.0 取决于远端 CI 真实状态 / 策略有效性未评）。这是一个"内核过硬、接线未完成、门禁未闭环"的项目。质量风险主要不在算法正确性，而在**工程自洽性**（gate 真实性、README 诚实度、依赖声明真实性）。

> 评分口径说明：8 个 MECE 维度采用**等权**合成出 7.4，这是为可读性选择的简化口径，非唯一正解；不同权重（如提高"门禁一致性"权重）会得到不同综合分。范围边界：本报告评估的是**工程实现质量**，刻意**不包含**"因子是否有预测力 / 策略是否赚钱"的策略经济学有效性（见 §5.4）。

---

## 1. MECE 议题树与证据

### 1.1 架构与模块化 — 9.0

**证据**：`uv` workspace monorepo，`src/`-layout，7 包严格分层。

实测依赖边（grep `qcore_*` import）：
```
contracts → (无)          # 0 运行时依赖，纯契约基石
infra      → contracts
data       → contracts(11), infra(3)
analytics  → contracts(1)
factors    → contracts(2), infra(2)
ai         → contracts(3), infra(1)
execution  → contracts(6), infra(5), data(2)
```
无环、无上行/横向边。两条路径确认：手工 grep + 仓库自带 4 层 AST 守卫（`scripts/check_dag_boundaries.py`，实跑 **PASSED**）。

- ✅ **4 层 AST 守卫是 standout**（`scripts/check_dag_boundaries.py`，298 行）：L1 无环 DAG + L2 `contracts`/`analytics` Zero-IO（禁 `open`/`eval`/`exec`/`__import__`）+ L3 pyproject 依赖交叉校验 + L4 未声明三方 import 检查。CI 与 pre-commit 双跑。
- ✅ 无 god-module。最重文件（`multiple_testing.py` 388、`validation.py` 385、`pit_fundamentals.py` 382）大在算法密度而非混杂职责。`pit_fundamentals.py` 四个单元（PITFinancialBridge / compute_pit_pe_pb / ZCNMMCalculator / RollingOhlsonModel）单一关注点、内聚。
- ⚠️ **守卫盲点**：守卫只查"无禁止依赖"，不查"无未使用的声明依赖"。`qcore-factors` 声明了 `qcore-data`/`qcore-analytics` 但源码从不 import；`qcore-execution` 声明了 `qcore-factors`/`qcore-ai` 但 `grep -rn "qcore_factors\|qcore_ai" packages/qcore-execution/src` **返回空**。即 L4↔L3/AI 的"集成"**仅在元数据层面，源码未接线**。
- ⚠️ **无真正入口**：全仓无 `console_scripts`/`__main__`/打包 CLI。`execution/cli.py:main` 是孤儿函数，"怎么跑"只能靠测试回答；无 examples/notebook 上手坡道。
- ⚠️ `pit_cnmm_qar.py:20-33` 硬编码 ~46 个金融机构代码白名单（config-as-code），会漂移。

### 1.2 量化正确性（复权 / PIT / 数值）— 8.5

**复权 `adjuster.py` — SOUND**。除权公式 `(prev_close - cash + rights*r_price)/(1+split+rights)` 为交易所标准式（`:77-86`）；事件边界 `searchsorted(side="left")` 取除权日前最后一根**未复权** close，无 off-by-one（`:71-74`）；qfq 用 `factors/factors[-1]` 标准前复权（`:91`），无样本内前视；`adj_volume = volume/ratio` 保证 qfq 下 `adj_close*adj_volume == close*volume`（`:96-97`）。守护：`denom<=0`/非正因子 fail-closed（`:79-89`）。
- ⚠️ 轻微：hfq 下 `ratio=factors`（未归一），`close*volume` 不变量**不保证**成立，volume 处理仅在 qfq 下可证一致——建议加注释。

**PIT `pit_fundamentals.py` — SOUND**。生效日严格 `ann_date+1 交易日`（`:117`）且 `<= as_of_date` 门（`:124`）；**明确禁止回退 forecast_date/preview_date**（`:110-111`，A股 PIT 最常见泄漏点，已封死）；TTM 要求 `>=4` 季（`:145`）；重述处理按 `(symbol,report_period,effective_date,is_restated)` 排序 dedup `keep="last"`（`:128-133`），晚到的重述不会向后泄漏；PE/PB 用真实市值 `raw_close*total_shares`（`:172`）。
- ⚠️ TTM 假设**单季流量**直接求和（`:148-151`），若上游给累计 YTD 会算错——代码**不校验**该契约（迁移文档约定为单季）。
- ⚠️ PE 静默剔除亏损股（`net_profit_ttm>0`，`:176`）——合理但属隐式选择过滤。
- ⚠️ 未注入交易日历时仅跳周末（`:71-77`），生效日可能落在法定假日——仍 fail-safe（`>=ann_date+1`）但不精确。

**数值安全 — SOUND**。除零守护成体系（`pit_fundamentals.py:276` `abs(np_ttm)+1e-6`、`:294` `max(mad*1.4826,1e-6)`、`ml_alpha.py:55`、`evaluators.py:70` `max(lrv,1e-18)`）；`np.clip`/去极值系统化（`pit_cnmm_qar.py:156-163` 每个特征截断、`ml_alpha.py:49-51` ±3.5·MAD）；退化输入 fail-closed（`compute_pit_pe_pb` 要求 `raw_close>0 and total_shares>0`，`:163-164`；`ZCNMMCalculator` 缺行业 MAD 返回 `FAIL_CLOSED`，`:224`）。

**金融机构豁免 `pit_cnmm_qar.py` — 合理但脆弱**。双条件豁免正确（白名单 `:90` 或 非白名单 `gross_margin` 与 `ar_days` 同时 >80% 零 `:96-99`）；截断区间财务上合理。
- ⚠️ 静态全样本豁免掩码（`:92-99` 一次算定、`:88-91` 广播全期）——"是否金融股"的分类用了全样本，**非严格 PIT**，与模块"zero lookahead"框架（`:52`）略有张力（低危：分类而非收益泄漏）。

### 1.3 fail-closed 与防御性设计 — 9.0

- 裸 `except:` **0 个**；`except Exception` 共 9（多为清理后重抛：`atomic_io.py:40-42`、`storage.py:47-49` 失败 unlink 临时文件、`storage.py:64-65` 包装重抛）。
- **唯一吞咽**：`tdxdata_adapter.py:223-224` `except Exception: pass`（连接池循环内有界、最终 `raise ConnectionError`，但内层 `pass` 未记日志）。
- fail-closed 写进机制：`error_handling.py:22-26` 装饰器**禁止可变 default_return**；`kill_switch.py:19` 损坏状态→`is_killed=True`；`adjuster.py:28` 缺基线→`raise`。
- PIT 泄漏守护有代码内理由（`pit_fundamentals.py:110`、`cleaner.py:31` "Causal ffill ONLY (forbids bfill lookahead)"、`cleaner.py:64` 禁合成 amount、`validation.py:310` "NaN pattern mismatch also counts as lookahead leakage!"）。

### 1.4 测试与覆盖率 — 7.5

- **16 文件 / 70 测试函数**，`python -m unittest` **7.4s 全绿 OK**，实跑覆盖率 **88%**（4564 stmts / 555 missed），远超 70% 门禁。
- ✅ 安全关键路径的 fail-closed 测试是**真优势**：损坏状态→KillSwitch（`test_sprint1_p0_hardening.py:57-72`）、不可变合约+路径穿越（`:90-96`）、负/倒挂价格清洗（`test_v292_wave1_fixes.py:10-19`）。`assertRaises` 15 处。
- ⚠️ **纯 unittest，零 pytest**：`parametrize`/`fixture`/`pytest.raises` 均为 0，测试冗长、缺共享 fixture 与参数化边界矩阵。
- ⚠️ **12/16 测试文件仅 happy-path**（无 assertRaises/负例）；mock 仅 1 个文件用。
- ⚠️ 覆盖率门禁 70% 相对实际 88% **过松**，抓不住有意义的回退。最薄弱：`infra/config.py` 38%、`factors/panel_builder.py` 64%。

### 1.5 工程规范（类型 / 安全卫生 / 依赖）— 8.0

- **类型**：返回注解 **287/287 (100%)**，参数注解 649/847 (77%)。mypy 已配置并在 CI 跑，但**未开 strict**（`ignore_missing_imports=true`，无 `disallow_untyped_defs`）——100% 返回注解靠约定非强制。
- **安全卫生**：提交密钥 **0**（grep password/secret/api_key/AKIA/PRIVATE KEY 全空）；硬编码 `/home/` 开发路径 **0**（配置 env-var-first：`config.py:13-16`）；.gitignore 正确排除 `.venv`/`*.parquet`/`*.db`。
- **依赖**：`requires-python>=3.11`；下界约束 + **601KB `uv.lock` 已提交**（可复现安装）；可疑依赖 **0**（akshare/pytdx/matplotlib 隔离在 optional-extras，核心轻量）。
- 魔法数字：ML 模块内联（`ml_alpha.py:146` `>=200`、`:138` `0.5`、`:154` `logspace(0,5,16)`、`:129` `-999999`），而 `market_rules.py:23-26`、`multiple_testing.py:27` 有命名常量——不一致。

### 1.6 门禁一致性（关键缺口）— 5.0

**声明为门禁的四项，两项当前是红的**（本地实跑）：
- `ruff check packages tests scripts` → **413 错误**（306 可自动修）：UP006×144、UP045×106、UP035×90、**F401 未用 import×51**、E741×7 等，多为 pyupgrade 风格债 + 真实未用 import。
- `mypy packages` → **16 错误 / 9 文件**（5 arg-type、7 unused-ignore 等）。
- 测试+覆盖率门禁与 AST 守卫：**通过**。

**So-What**：要么 CI 是红的，要么 ruff/mypy 并未作为 blocking 强制。无论哪种，**"声明有门禁"与"门禁真实拦截"不一致**——这是最清晰、最可执行的工程缺口。

### 1.7 文档与可上手性 — 6.0

- 顶层 README 偏薄（7 包 DAG 表 + 安装验证块），**无独立架构文档、无分包 README、无 docs/、无生成式 API 文档**（仅 docstring）。
- docstring 纪律两极：模块级 **51/58** 有（强的），但函数级仅 **50/287 (17%)**；且定义公共接口契约的 `contracts/protocols.py`（`get_price`/`fetch_realtime_quotes` 等）**无 docstring**——接口层恰恰最该有。
- README 与现实落差：README（`README.md:36`）宣称 "production-grade research + paper-trading engine"，但 PIT-CNMM-QAR 数据接入被 `UNIQUANT_IMPORT_ANALYSIS.md:6` 自述为"**分析完成，尚未实现**"。数据约定（`adj_type=raw`/`volume=shares`/`amount=CNY`）在代码里被强制（`adapters.py:5`、`cleaner.py:64`）却未写进 README。

### 1.8 Git 与可维护性信号 — 5.0

- **仅 4 次提交 / 1 作者**（实为 squash/重导入），**churn hotspot 与 blame 信号被抹平**（`git shortlog -sn` 返回空）。历史层面无法做"哪些文件最常改、谁改的"这类可维护性归因。
- 提交信息约定不一致（2 条 Conventional Commits、2 条无 type 前缀），中英混排。

---

## 2. Issue Tree（按严重度）

```
实现质量
├── P0 工程自洽性（阻断"可信"）
│   ├── ruff 413 / mypy 16 实际为红，门禁未闭环        ← 最易修、最高性价比
│   └── README "production-grade" vs PIT 接入"尚未实现"
├── P1 量化正确性 / 数据契约
│   ├── TTM 假设单季流量但代码不校验（YTD 风险）
│   ├── 财务豁免：硬编码白名单 + 静态全样本掩码（非严格 PIT）
│   └── 声明未接线的依赖（factors/execution），L4↔L3 集成名不副实
├── P2 可维护性 / 可上手性
│   ├── docstring 仅 17%，接口层 protocols.py 缺失
│   ├── 11 个 >80 行函数、fit_predict_wfo 嵌套深度 8 + 内联魔法数字
│   ├── 无 CLI 入口 / 无 examples
│   └── 覆盖率门禁 70% 过松（实际 88%）
└── P3 卫生
    ├── tdxdata_adapter.py:223 未记日志的 except-pass
    ├── mypy 未开 strict（未锁定 100% 返回注解成果）
    └── git 历史被 squash，churn/blame 信号丢失
```

---

## 3. 建议行动（So-What → Now-What）

| 优先级 | 行动 | 理由 | 工作量 |
|---|---|---|---|
| **P0-前置** | **确认远端 CI 对 ruff/mypy 的真实门禁状态**（本地已实跑为红） | 它是下面 P0 第一条的地基：若远端本就拦截，问题降级为"本地未同步"；若远端也放行，才是门禁真失效 | 小 |
| **P0** | 修 ruff/mypy 到绿，并在 CI 确认为 blocking；或显式降级门禁声明 | 恢复"门禁可信"这一工程基本盘；306 错可自动修 | 小 |
| **P0** | README 措辞对齐现实：PIT-CNMM-QAR 标注"内核就绪、数据接入未实现" | 消除 production-ready 过度宣称 | 小 |
| **P1** | TTM 入口加单季 vs YTD 数据契约校验 | 防上游数据口径错配导致的静默错误 | 中 |
| **P1** | 财务豁免白名单外置为配置 + 掩码改为逐期 PIT | 消除漂移与非严格 PIT | 中 |
| **P1** | 清理 factors/execution 未使用的声明依赖（或补齐接线）；守卫增加"未用声明依赖"检查 | 让依赖图与源码一致 | 小 |
| **P2** | 补 `protocols.py` 与公共函数 docstring；mypy 开 strict | 锁定接口契约与类型成果 | 中 |
| **P2** | 拆分 `fit_predict_wfo`（dispatch dict 替代 model_type if/elif）、提取魔法数字为常量 | 降复杂度、提可读性 | 中 |
| **P2** | 覆盖率门禁提到 80%+；补边界/错误路径测试 | 让门禁有真实拦截力 | 中 |
| **P3** | `tdxdata_adapter.py:223` 加 debug 日志；规范 commit 前缀 | 卫生 | 小 |

---

## 4. 方法说明与不确定性

- 本报告为**静态审计 + 一次测试实跑**（非全量动态/性能/回测验证）。评分是**工程成熟度**判断，不等价于策略盈利能力或生产可靠性认证。
- "门禁一致性 5.0"基于**本地工作树**实跑 ruff/mypy 为红；**CI 在远端是否真红未直接验证**（可能 CI 环境或 lock 版本不同）。这是最该先确认的一条。
- Git 历史 4 次提交系 squash/重导入所致，churn/blame 类可维护性归因**证据缺失**，该项评分不确定性最高。
- 量化正确性结论（SOUND）基于源码阅读与公式核对，未做端到端数值回归测试。

---

## 5. 一手复核与证据置信度（v1.1）

### 5.1 机器可验证项 — 已全部升级为 🟢 一手证据

原 v1.0 中由子代理实跑、标记为"转述级"的结论，作者已**亲手复跑/复算**，结果逐一对上、无一出入：

| 报告结论 | 原状态 | 一手复核方式 | 一手结果 |
|---|---|---|---|
| AST 4 层守卫 PASSED | 🟡 转述 | 亲手跑 `scripts/check_dag_boundaries.py packages` | ✅ `PASSED` |
| ruff 413 错（306 可自动修） | 🟡 转述 | 亲手跑 `ruff check packages tests scripts` | ✅ 413，完全一致 |
| mypy 16 错 / 9 文件 | 🟡 转述 | 亲手跑 `.venv/bin/mypy packages` | ✅ `16 errors in 9 files (checked 58)`，一致 |
| 复权公式 SOUND | 🟡 转述 | 读 `adjuster.py` 全文 + 手工复算 + 真实 GBBQ 端到端跑 | ✅ 手算 `ex_price=9.5`/`step_ratio=1.052632` 与代码 `adj_factor=0.95` 严丝合缝 |
| 除权价非正 fail-closed | 🟡 转述 | 构造负除权价（分红 109.99 配股价 10） | ✅ `adjuster.py:83` 实抛 `Non-positive ex-rights price` |
| qfq 不变量 `adj_close×adj_volume==close×volume` | 🟡 转述 | 跨真实除权日端到端跑 | ✅ 除权后逐行不变量全为 1.0 |
| 70 测试 / 88% 覆盖 | 🟡 转述 | 独立 `grep def test_` 计数 + `coverage run` | ✅ 70 tests / 6.95s OK / 88%（4564 stmts, 555 missed） |

### 5.2 证据置信度分级（贯穿全文）

| 等级 | 含义 | 涉及结论 |
|---|---|---|
| 🟢 一手实跑 | 直接执行/复算，数字可信 | 上表全部项；LOC/文件数/依赖边 grep |
| 🟡 源码阅读 | 逐行读代码 + 公式核对，**无端到端数值验证** | PIT `pit_fundamentals.py` SOUND、数值安全 SOUND、豁免双条件、fail-closed 纪律、文档/命名/git 卫生观察 |
| 🔴 证据缺失 | 数据被抹平或未采集 | git churn/blame（被 squash）、策略因子预测力、远端 CI 真实状态 |

### 5.3 范围边界：不含策略经济学有效性

本报告评估的是**工程实现质量**，刻意不评"因子是否有预测力 / 策略是否赚钱"。`multiple_testing.py`（DSR/LORD++）、`validation.py`（CPCV/PBO/placebo audit）的存在说明项目**具备**多重检验与过拟合审计工具，但这些工具**是否被真正用于产出统计上显著的因子**不在本次范围内，故综合分**不构成对策略有效性的背书**。

### 5.4 补充解读："声明未用依赖"可能非缺陷

`qcore-factors`/`qcore-execution` 声明了源码未 import 的依赖，除"缺陷"外还有一个合理解释——**为规划中的 L4↔L3/AI 集成预留的前向声明**。故建议处置从"直接清理"改为"**确认意图**：是补齐接线（import/CLI）还是删除声明"，二选一，而非默认当技术债删除。
