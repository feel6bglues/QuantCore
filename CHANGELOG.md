# Changelog

## v2.9.1 (Production Governance & `tdxdata` Fast-Adapter Closure)
- Integrated Wyckoff's `tdxdata` 2026 fast-recv protocol adapter (`TdxDataFastAdapter`, `HAConnectionPool`, `[12:16] zip_len` zero-wait recv, index 4-byte tail parser, reverse-pagination) into `qcore-data` with 3-tier failover (`tdxdata` → `pytdx` → `akshare`).
- Fixed high-severity undeclared `scikit-learn` dependency in `qcore-factors/pyproject.toml` and declared `[project.optional-dependencies]` (`live` in `qcore-data`, `visual` in `qcore-ai`, `dev` in root).
- Upgraded `scripts/check_dag_boundaries.py` to a **4-Layer AST Guard** enforcing third-party import vs `pyproject.toml` declaration consistency across all 7 packages.
- Added `.github/workflows/ci.yml`, `.pre-commit-config.yaml`, `.gitignore`, and `[tool.ruff]`/`[tool.mypy]`/`[tool.pytest]`/`[tool.coverage]` (`fail_under = 70`).
- Modernized `qcore-contracts/protocols.py` to Python 3.11+ built-in generics and unified all versions/docs to `2.9.1`.
- Verified `Ran 68 tests in 3.593s` with measured line coverage **`87.8%`**.

## v2.7.0 – v2.9.0 (Expert-Team 3-Cycle Risk & Microstructure Evolution)
- Added `DynamicRiskController` (downside-vol target, daily drawdown circuit breaker, fast recovery re-entry, optional conditional bear IF hedge) and `diversify_weights_by_correlation`.
- Verified across 22-year (2004–2026) `CSI 300` (300 stocks) and unseen `A500 \ CSI 300` (262 stocks) including harsh `T+1` open + limit-up/down lock + 0.30% friction stress tests.

## v2.4.0 – v2.6.0 (CNMM-QAR PIT Financials & Zero-Floor Orthogonal Dual-Track)
- Added `pit_cnmm_qar.py` (statutory PIT alignment + 46 financial-institution exemptions) and `orthogonal_fusion.py` (zero-floor QAR style gate + proportional orthogonalization).

## v2.1.0 – v2.3.0 (2D Panel Tensor & Purged WFO Sparse ML)
- Added `ContiguousPanelTensor` (58× speedup), `PurgedMLAlphaEngine`, `HysteresisRebalancer`, and `MarketRegimeVolatilityGate`.

## v1.0.0 – v2.0.0 (M1–M4 Core + Sprint 1–3 Hardening)
- Established 7-package acyclic DAG, closed 12 P0 red-blue audit findings, added paper broker/reconciler and vectorized V2 research engine.
