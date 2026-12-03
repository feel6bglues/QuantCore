# QuantCore 历史阶段报告归档

本目录保留项目演进过程中的阶段性验收、迁移、审计与评审报告，供历史脉络与审计追溯参考。当前代码库基线已演进至 **v3.1.1**，部分早期报告中记载的旧数据与已修复问题仅供历史对照。

| 报告文件 | 对应版本 / 日期 | 内容摘要 | 当前状态 |
|---|---|---|---|
| [ACCEPTANCE_REPORT.md](./ACCEPTANCE_REPORT.md) | v2.0.0 | V2.0 架构抽取与初始 50 测试验收报告 | 已归档（已被 v3.1.x 迭代覆盖） |
| [EVOLUTION_FINAL_REPORT.md](./EVOLUTION_FINAL_REPORT.md) | v2.0.0 → v2.3.0 | 沪深 300 三轮机器学习因子进化对比报告 | 已归档（历史基线对照） |
| [IMPLEMENTATION_QUALITY_REVIEW.md](./IMPLEMENTATION_QUALITY_REVIEW.md) | v2.9.2 / 2026-12-02 | 工程实现质量评估（ruff/mypy/覆盖率等现状） | 已归档（门禁与主要工程债已于 v3.0.1–v3.1.1 修复） |
| [UNIQUANT_IMPORT_ANALYSIS.md](./UNIQUANT_IMPORT_ANALYSIS.md) | v3.0.1 / 2026-12-02 | UniQuant 数据湖与 mootdx 财务通道迁移分析 | 已归档（`UniQuantImporter` 与财务通道已落地） |
| [DATA_FOUNDATION_REPORT.md](./DATA_FOUNDATION_REPORT.md) | v3.0.1 / 2026-12-02 | 全市场行情、PIT 财务与筹码融资数据底座报告 | 已归档（数据底座建设记录） |
| [E2E_AND_ALGORITHM_AUDIT_REPORT.md](./E2E_AND_ALGORITHM_AUDIT_REPORT.md) | v3.0.1 / 2026-12-03 | 全栈端到端与算法审计报告 | 已归档（报告所列 P0/P1/P2 已于 `d82c010` 修复） |

> 注：最新的专家团评审报告及可复现探针脚本位于 [docs/review/](../review/README.md)。
