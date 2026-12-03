# UniQuant 数据湖与财务数据迁移分析报告

> 版本：v1.2 ｜ 日期：2026-12-02 ｜ 适用范围：QuantCore 3.0.1 ← UniQuant 数据湖
> v1.2 修订（实现落地 + 一手复核）：① 导入层 `UniQuantImporter` **已实现并通过端到端实测**（下文 §2–§4 字段映射均已跑通），状态由"尚未实现"改为"已实现"；② **北交所 caveat**：GBBQ 基线含北交（338 只/2336 事件），但 **UniQuant 静态湖无北交日线**（`.BJ`=0），北交端到端复权需经实时通道回填（AkShare/TDX 均已验证可取北交日线）；③ **PIT 日历 caveat**：导入器默认用"跳周末"回退，节假日附近生效日不精确（实测 3/41 期偏移），应注入权威交易日历 `load_trade_calendar()`；④ 新增 mootdx 财务下载通道说明（§7）。
> v1.1 修订：① GBBQ `market` 映射更正为 0=深/1=沪/2=北交（初版沪深标反且漏北交）；② 北交所复权覆盖已确认（关闭开放问题 #5）；③ 金融机构豁免条件补全为"毛利率与应收同时为零"；④ 宽表 A/B 区分硬必填与可选字段；⑤ 实测数字校正（占位列 182、数据集最新 2026-11-20、示例股改用活跃股）。
> 目标：将 `/home/james/Documents/Project/UniQuant/data/lake`（日线/指数/财务/分红）与 `data/fq/gbbq.parquet`（复权基线）接入 QuantCore 的 `qcore-data` / `qcore-factors`，使 `LakeStorageManager`、`CorporateActionAdjuster`、`PITFinancialBridge`、`build_pit_cnmm_qar_panel` 可直接消费。
> 状态：**已实现**（`packages/qcore-data/src/qcore_data/uniquant_importer.py`，见 §7 mootdx 通道与 caveats）。

---

## 0. 摘要

UniQuant 数据湖共 **3.3 GB**，包含 5,522 只 A 股日线、556 只指数、5,211 只财务宽表、5,123 只分红，以及一份含分红/送转/配股全要素的 GBBQ 复权基线。

经逐字段实证核查，得出三层兼容性结论：

| 数据集 | 兼容性 | 所需工作量 |
|---|---|---|
| **A 股日线** `quotes/daily/*.parquet` | **直接兼容（零迁移）** | 无 |
| **指数** `quotes/index/*.parquet` | **直接兼容** | 无 |
| **GBBQ 复权基线** `fq/gbbq.parquet` | 近直接（一行字段映射） | 极小 |
| **财务** `financial/*.parquet` | **需映射层**（中文→英文、单位、PIT 对齐） | 中等 |

**关键结论**：日线/指数/GBBQ 可近乎零改造接入；财务需一个约 11~24 字段的中英映射 + 单位归一 + PIT 对齐层，即可完整驱动 QuantCore 的 PE/PB、Z_CNMM、TTM、Ohlson 与 CNMM-QAR 财务因子链路。

---

## 1. UniQuant 数据湖画像

| 数据集 | 路径 | 规模 | Schema（关键列） | 单位/口径 | 新鲜度 |
|---|---|---|---|---|---|
| A 股日线 | `data/lake/quotes/daily/*.parquet` | 5,522 只 | `date(timestamp), open, high, low, close, amount, volume, reserved, code` | **raw 未复权**；`volume=股`，`amount=CNY` | 活跃股至 **2026-11-20**（已退市个股止于各自末日，历史回溯至 1993） |
| 指数 | `data/lake/quotes/index/*.parquet` | 556 只（含 `000300.SH` 沪深300） | 同上 | 同 | 至 2026-11-20 |
| 财务 | `data/lake/financial/*.parquet` | 5,211 只 | **577 列中文名**（含 **182** 个 `colNNN` 占位列） | 混合（元/股/%/万元） | 至 2026 一季报 |
| 分红 | `data/lake/dividend/*.parquet` | 5,123 只 | `code, year, ex_date, dps` | 仅现金分红 | — |
| **GBBQ 复权基线** | `data/fq/gbbq.parquet` | **195,120 行** | `code(裸6位无后缀), market(0=深/1=沪/2=北交), date(YYYYMMDD), category, cash_div, split_ratio, rights_ratio, rights_price` | 通达信口径（分红/送转/配股） | 2026-11 更新 |

各数据集体积：日线 674 MB、指数 118 MB、财务 2.4 GB、分红 21 MB。

> 注：日线数据集整体最新日期实测为 **2026-11-20**；个别退市股（如 `002450.SZ`，数据止于 2021-05-31）更早。演示/验证请选用活跃股（如 `600519.SH`）。

---

## 2. 数据湖迁移（日线 / 指数 / GBBQ）

### 2.1 日线与指数：直接兼容，零迁移

QuantCore `LakeStorageManager`（`packages/qcore-data/src/qcore_data/storage.py`）读取路径为：

```
<data_dir>/lake/quotes/daily/<canonical_symbol>.parquet
```

与 UniQuant 布局**逐字一致**（`lake/quotes/daily/002450.SZ.parquet`）。已实证验证：

- **symbol 规范**：`to_canonical_symbol()` 接受全部 UniQuant 代码且原样通过（`002450.SZ`、`000300.SH`、`000001.SZ`、`920001.BJ`、`000002.SZ`）。
- **schema**：`date, open, high, low, close, amount, volume` 与 QuantCore README 声明的口径（`adj_type=raw`、`volume=shares`、`amount=CNY`）完全一致；多余列 `reserved`/`code` 无害。
- **消费方式**：`LakeStorageManager("/home/james/Documents/Project/UniQuant/data")` 即可，**参考而非复制**（避免 674MB+2.4GB 拷贝）。

> ⚠️ 指数 `amount/volume` 口径与个股不同（指数 volume 非股），仅建议用 `close` 计算收益/基准。

### 2.2 GBBQ 复权基线：近直接兼容（一行字段映射）

QuantCore `CorporateActionAdjuster`（`packages/qcore-data/src/qcore_data/adjuster.py`）构造时要求 `gbbq_df` 含列：`symbol`（规范，必填）、`date`、可选 `cash/split/rights/r_price`（缺省补 0）。

UniQuant `gbbq.parquet` 提供 `code, market, date, category, cash_div, split_ratio, rights_ratio, rights_price`。映射：

| QuantCore 列 | UniQuant 列 | 说明 |
|---|---|---|
| `symbol` | `code` + `market` | `market` **0→`.SZ`、1→`.SH`、2→`.BJ`**（拼接规范代码；`code` 为裸 6 位数字，无交易所后缀，必须靠 `market` 消歧） |
| `date` | `date` | int64 YYYYMMDD → date |
| `cash` | `cash_div` | 每股现金分红 |
| `split` | `split_ratio` | 送转股比例 |
| `rights` | `rights_ratio` | 配股比例 |
| `r_price` | `rights_price` | 配股价 |

> ✅ **实证修订（v1.1）**：`market` 实测有**三个**取值（非报告初版的 0/1）。对全部 195,120 行按代码前缀分桶，**零例外**：`market=0` → 002/300/000/301/001（深市，117,131 行）；`market=1` → 600/603/688/601/605（沪市，69,686 行）；`market=2` → 920（**北交所**，8,303 行）。初版"0→SH、1→SZ"**沪深标反**且漏北交，已更正为 `0→SZ、1→SH、2→BJ`。
>
> 落地映射代码：
> ```python
> MKT = {0: ".SZ", 1: ".SH", 2: ".BJ"}
> df["symbol"] = df["code"].astype(str).str.zfill(6) + df["market"].map(MKT)
> df["date"]   = pd.to_datetime(df["date"].astype(str), format="%Y%m%d")
> gbbq = df.rename(columns={"cash_div": "cash", "split_ratio": "split",
>                           "rights_ratio": "rights", "rights_price": "r_price"})
> # CorporateActionAdjuster 会自动补齐缺失的 cash/split/rights/r_price 列
> ```

该基线含分红/送转/配股**全要素**，故 QuantCore 可完整支持 qfq/hfq（**非仅现金分红**），优于仅用 `dividend/*.parquet`（`dps` 现金口径）。

> ✅ **北交所覆盖已确认（v1.1）**：`market=2`（920 段，8,303 行）即北交所，GBBQ 基线**已覆盖**北交所，故 qfq/hfq 对北交所同样可用。（该条关闭初版开放问题 #5。）

---

## 3. 财务迁移（需要映射层）

### 3.1 财务因子分析所需的两套宽表

QuantCore 财务因子链路仅由两个模块消费财务字段（`cross_section` 与全部 ML 特征模块均为纯价格量，不引用财务字段）。因此存在**两套宽表**：

#### 宽表 A：PIT 财报宽表（消费方 `pit_fundamentals.PITFinancialBridge`）

用于 PE/PB、Z_CNMM 财务排雷、TTM、Ohlson。列：

> ✅ **必填级说明（v1.1）**：`PITFinancialBridge` 的 `REQUIRED_COLUMNS` 实测**仅 3 个**——`symbol`、`report_period`、`ann_date`（`pit_fundamentals.py:83`）。下列流字段与水平字段均为**可选**，缺失时降级为 NaN（功能退化但不报错）。导入时优先保证 3 个键完整。

- **键（硬必填）**：`symbol`、`report_period`、`ann_date`
  - `ann_date` 为正式公告日（PIT 生效 = `ann_date+1` 交易日），**缺失严格丢弃**。
- **流字段（TTM，须 ≥4 个季度）**：`revenue_q`、`net_profit_q`、`ocf_q` —— 单位 **元**（单季，`compute_ttm_flow` 取近 4 期求和）
- **水平字段（最新一期）**：`total_assets`、`total_liabilities`、`accounts_receivable`、`book_equity` —— 单位 **元**
- **外部参数**：`total_shares`（股）、`raw_close`（元）→ 真实市值 `raw_close × total_shares`

#### 宽表 B：CNMM-QAR 财务面板（消费方 `pit_cnmm_qar.build_pit_cnmm_qar_panel`）

用于财务排雷/结构质量因子 `pit_*` 与 `qar_quality_score`（再经 `OrthogonalDualTrackEngine` 与技术轨正交融合）。列：

> ✅ **必填级说明（v1.1）**：`build_pit_cnmm_qar_panel` **硬必填**仅 4 列——`symbol`、`report_period`、`pit_effective_date`、`roe`（缺 `roe` 会 KeyError，见 `pit_cnmm_qar.py:63`）。下列其余指标列均为**可选**，走 `if k in g.columns` 守卫后缺失降级为 NaN。

- **键（硬必填）**：`symbol`、`report_period`、`pit_effective_date`（**已 PIT 对齐的生效日**，由上游算出）
- **指标列（比率单位 %，除注明外）**：

| 列 | 含义 | 单位 |
|---|---|---|
| `roe` / `roe_deduct` | ROE / 扣非加权 ROE | % |
| `roa` | 总资产报酬率 | % |
| `gross_margin` | 毛利率（金融机构 0 填充走白名单豁免） | % |
| `ocf_to_rev` | 经营现金流/营收 | % |
| `ocf_to_np` | 经营现金流/净利 | % |
| `np_growth` / `rev_growth` | 净利/营收同比 | % |
| `debt_ratio` | 资产负债率 | % |
| `ar_days` | 应收账款周转天数 | 天 |
| `asset_turnover` | 总资产周转率 | 比率（如 0.6） |
| `goodwill` | 商誉 | 元 |
| `book_equity` | 归母净资产 | 元 |

**产出**：`pit_roe, pit_roa, pit_gross_margin, pit_ocf_to_rev, pit_cash_conv, pit_np_growth, pit_rev_growth, pit_roe_delta, pit_cnmm_safety` + `qar_quality_score`。

### 3.2 UniQuant → 宽表 B 字段映射（已实证验证）

实测 `300123.SZ`，宽表 B 的 13 个指标列 **13/13 命中** UniQuant 中文财务宽表：

| QuantCore 列 | UniQuant 源列（中文） | 单位 | 实测值 |
|---|---|---|---|
| `roe` | `净资产收益率` | % | -361.45 / -9.46 |
| `roe_deduct` | `加权净资产收益率(每股指标)`（备选：`净资产收益率`） | % | 见注① |
| `roa` | `总资产报酬率` | % | -27.50 / -0.81 |
| `gross_margin` | `销售毛利率(%)(非金融类指标)` | % | 5.05 / 13.57 |
| `ocf_to_rev` | `经营活动产生的现金流量净额/营业收入` | % | -6.28 / -33.80 |
| `ocf_to_np` | `经营活动现金净流量与净利润比率` | % | 3.98 / 125.71 |
| `np_growth` | `净利润增长率(%)` | % | -33.77 / -8.81 |
| `rev_growth` | `营业收入增长率(%)` | % | -17.63 / -59.87 |
| `debt_ratio` | `资产负债率(%)` | % | 86.60 / 86.70 |
| `ar_days` | `应收帐款周转天数(非金融类指标)` | 天 | 621 / 1059 |
| `goodwill` | `商誉` | 元 | 16,707,750 |
| `book_equity` | `归属于母公司股东权益(资产负债表)` | 元 | 339,941,408 |
| `asset_turnover` | `总资产周转率(非金融类指标)` | 比率 | 0.175 / 0.029 |

### 3.3 UniQuant → 宽表 A 字段映射

| QuantCore 列 | UniQuant 源列（中文） | 单位 |
|---|---|---|
| `report_period` | `report_date` | int64 YYYYMMDD → date |
| `ann_date`（PIT 必填） | `财报公告日期` | float YYYYMMDD → date |
| `revenue_q` | `营业收入` | 元 |
| `net_profit_q` | **`归属于母公司所有者的净利润`**（勿用 `净利润`，部分期为 0 填充） | 元 |
| `ocf_q` | `经营活动产生的现金流量净额` | 元 |
| `total_assets` | `资产总计` | 元 |
| `total_liabilities` | `负债合计` | 元 |
| `accounts_receivable` | `应收账款` | 元 |
| `book_equity` | `归属于母公司股东权益(资产负债表)` | 元 |
| `total_shares` | `总股本` | 股 |

### 3.4 财务迁移的关键注意事项

1. **`pit_effective_date` 不在 QuantCore 内计算**：宽表 B 要求该列已存在。须用 `PITFinancialBridge.filter_as_of()` 得到 `effective_date = ann_date + 1 交易日` 后回填。这是导入时必做的 PIT 对齐步骤。
2. **单位统一**：宽表 B 比率为 **%**（`pit_roe` 截断 [-50,80]、`pit_gross_margin` [-20,98] 佐证），UniQuant 已为 %，直接透传；`asset_turnover` 为比率（0.6），`goodwill/book_equity` 为元。唯独 `roe_deduct` 需用 `加权净资产收益率(每股指标)` 或回退 `净资产收益率`。
3. **金融机构豁免（v1.1 修正）**：豁免有**两条**独立路径（`pit_cnmm_qar.py:87-99`）——① 代码在 `KNOWN_FINANCIAL_CODES`（`:20-33`，银行/保险/券商）白名单内，直接豁免；② **非白名单**股票需 `gross_margin` **与** `ar_days` **同时** >80% 为零/NaN（`:98`：`gm_zero > 0.80 and ar_zero > 0.80`）才豁免。⚠️ 初版"毛利率 0 即触发"**不完整**——单看毛利率为零不够，还需应收周转天数同步为零。UniQuant 对银行的 `gross_margin`/`ar_days` 常同时为 0，**正好走路径②触发豁免——导入时保留 0 值即可，勿误清洗**。
4. **TTM 窗口**：`compute_ttm_flow` 要求 `len(valid) ≥ 4`，否则 PE/Z_CNMM 返回 None/FAIL_CLOSED——UniQuant 财务须有 ≥4 期连续季报。
5. **`净利润` 0 填充风险**：务必用 `归属于母公司所有者的净利润`，否则 TTM/PE 失真。
6. **勿全量加载**：财务宽表 577 列含约 200 个 `colNNN` 占位列，按上述白名单（约 24 字段）子集加载，避免 2.4GB 拖慢。

---

## 4. 导入策略（分阶段，低风险）

| 阶段 | 内容 | 改动 | 收益 |
|---|---|---|---|
| **Phase 1** | `LakeStorageManager(UniQuant/data)` 直连日线/指数 | 零改造 | 立即获得 5,522 只 × 2026-11-17 OHLCV |
| **Phase 2** | 构造 GBBQ 基线 DataFrame（§2.2 映射） | 一行映射函数 | 打通 `CorporateActionAdjuster` qfq/hfq |
| **Phase 3** | `import_financial_pit()`：读财务 → 中英映射 → 单位归一 → PIT 对齐 → 输出宽表 A/B | 新模块（`qcore-data` 或独立脚本） | 驱动 PE/PB、Z_CNMM、TTM、Ohlson、CNMM-QAR |
| **Phase 4** | 指数（`000300.SH`）接入超额收益/Regime | 零改造 | 基准与市场状态 |

**参考而非复制**：仅把转换后的宽表 A/B 与 GBBQ 基线物化进 QuantCore 自身 `lake/`；日线/指数只读引用 UniQuant 源，避免拷贝。

---

## 5. 验证方案

1. **schema 一致性**：导入后抽查 `LakeStorageManager.read_daily("600519.SH")` 列集与数据范围。
2. **复权正确性**：对发生过送转/分红的**活跃**股票（如 `600519.SH`；勿用已退市的 `002450.SZ`，其数据止于 2021-05-31）比对 `CorporateActionAdjuster` qfq 结果与原始价格，验证 `adj_close × adj_volume == close × volume`。另需覆盖一只北交所股（`market=2`，如 `920xxx.BJ`）确认 `0/1/2` 三段映射均正确。
3. **PIT 对齐**：验证 `PITFinancialBridge.filter_as_of()` 严格使用 `财报公告日期 + 1 交易日`，且缺失 `ann_date` 被丢弃。
4. **财务因子端到端**：用导入数据跑 `build_pit_cnmm_qar_panel` 与 `ZCNMMCalculator`，检查 `coverage_ratio`、`forensic_safe_mask` 合理，金融机构豁免生效。
5. **回归**：复跑 4 层 AST 守卫 + 全量测试 + 覆盖率（≥70%）确认无破坏。

---

## 6. 风险与开放问题

| # | 风险 | 处置 |
|---|---|---|
| 1 | 财务 577 列含 **182** 个 `colNNN` 占位列（baostock 原始宽表） | 按白名单 ~24 字段子集加载 |
| 2 | 单位不一致（元/股/%/万元混杂） | 逐列归一（§3.4） |
| 3 | `净利润` 部分期 0 填充（**已实证**：`300123.SZ` 41 期中 21 期为 0） | 改用 `归属于母公司所有者的净利润` |
| 4 | `roe_deduct` 无同名列 | 用 `加权净资产收益率(每股指标)` 或回退 `roe`（`pit_cnmm_qar.py:63`） |
| 5 | ~~GBBQ 北交所覆盖待确认~~ **已关闭（v1.1）**：`market=2`（920 段，8,303 行）即北交所，已覆盖 | 无需处置；qfq/hfq 北交所可用 |
| 6 | 指数 volume 口径非股 | 指数仅用 `close` |
| 7 | `财报公告日期` 缺失/时滞 | PIT 对齐严格校验 `ann_date ≥ report_period` |
| 8 | **北交静态日线缺失**（v1.2 实测：`lake/quotes/daily` 中 `.BJ`=0，仅 SZ 3069 + SH 2453） | GBBQ 能复权北交，但无北交价格可复权；北交端到端需经实时通道回填（AkShare `920xxx.BJ` / TDX `market=2` 均已验证可取）。§5 第 2 步"覆盖北交股"对静态湖不可执行 |
| 9 | **PIT 默认"跳周末"回退不精确**（v1.2 实测：3/41 期生效日与权威日历不同） | 注入权威日历：`build_table_b_cnmm_qar(..., calendar=load_trade_calendar())`；`AShareTradeCalendar` 硬编码仅含 2025–26 节假日，历史回填务必用 `trade_calendar.csv`/AkShare |
| 10 | **mootdx 财务两个集成坑**（v1.2 实测） | ① `FinancialReader.to_data` 有 9 个重复列名，写 parquet 前须去重；② `财报公告日期` 为 YYMMDD（如 261024=2026-10-24），导入器已支持解析 |

---

## 7. mootdx 财务下载通道（v1.2 新增）

除读取 UniQuant 静态湖财务外，QuantCore 亦可经 **mootdx** 直接下载季度全量财务（与 UniQuant 同源、走 `tdxpy` 协议，不受 QuantCore `tdxdata` 日线通道影响）：

- **下载**：`mootdx.affair.Affair.files()` 取索引（实测 148 期，1988→2026），`Affair.fetch(downdir, filename)` 拉 `gpcw{YYYYMMDD}.zip`。注意最新一期常是**未来期占位**（仅 ~164 字节），须按 `filesize` 过滤取最近实质期。
- **解析**：`FinancialReader.to_data(zip 内 .dat)` → DataFrame（实测最新期 5,577 只 × 659 列，中文列名）。
- **接入**：去重列名后直接喂 `UniQuantImporter.build_table_a_pit_fundamentals` / `build_table_b_cnmm_qar`（导入器已支持 mootdx 的 YYMMDD 公告日）。关键列 `归属于母公司所有者的净利润`/`资产总计`/`财报公告日期`/`净资产收益率` 均命中。
- **与静态湖关系**：静态湖（§3）与 mootdx 通道二选一或互补；mootdx 自足、可回填，静态湖已由 UniQuant 维护。

---

*本报告基于对 UniQuant 数据湖与 QuantCore 源码的实证核查；所有字段映射均经实际文件采样验证。v1.1/v1.2 修订均已用一手数据/源码复核（GBBQ market 三值映射、财务豁免双条件、必填级、实测数字、北交日线缺口、PIT 日历偏移、mootdx 集成坑）。*
