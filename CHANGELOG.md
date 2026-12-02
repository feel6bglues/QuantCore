# Changelog

## v2.0.0 (Sprint 3 — Full-Market High-Performance Research Engine & Multimodal AI Loop)
- Added `qcore_data.pit_metadata.PITIntervalStore` (PIT Shenwan industry, historical ST intervals, dynamic total shares).
- Upgraded `qcore_analytics.indicators.calc_market_entropy` to true $O(T)$ lookup-table incremental algorithm (3.31 ms for $T=2500$, 4.8× faster).
- Added `qcore_factors.cross_section.CrossSectionNormalizer.normalize_panel_fwl` ($O(T \cdot N)$ FWL panel neutralization, 0.85 ms/day for 5,000 stocks × 31 industries, 13.8× faster).
- Upgraded `qcore_factors.validation.CPCVPBOAnalyzer` to sufficient-statistics $O(S \cdot M)$ computation (0.24 s for $S=12, M=1000$, 70.8× faster) and added cross-sectional `PlaceboAuditor.audit_panel`.
- Added `qcore_factors.panel_builder` (`PITPanelBuilder`, `FactorWhitelistPublisher`).
- Added `qcore_ai.visual_renderer.MultimodalChartRenderer` and `qcore_ai.tool_schemas.export_tool_json_schemas`.
- Added `qcore_execution.cli.run_pre_market_cli` (Fail-Closed exit code 2 on RED SLA / active KillSwitch).

## v1.2.0 (Sprint 2 — Live Data, Paper Broker & Reconciliation Loop)
- Added `BrokerExecutionProtocol`, `AShareTradeCalendar` (2025–2026 statutory holidays), `DualSourceMarketAdapter` (`TdxTcpAdapter` → `AkShareLiveAdapter`), `HotLakeManager`, `FreshnessValidator`, `SQLiteOrderLedger` (WAL), `PaperBrokerGateway`, `EODReconciler` (auto-KillSwitch on mismatch), and `TailPhaseOrchestrator`.

## v1.1.0 (Sprint 1 — 5-Expert Red-Blue P0 Hardening)
- Closed all 12 P0 findings from the 5-expert red-blue audit: re-entrant cross-process lock + Windows `msvcrt`, Fail-Closed corrupt `KillSwitch` wired into execution, recursive `MappingProxyType` immutability, `EvidenceCache` path-traversal guard, 5-vector `HallucinationGuard` hardening, Mode B `n_boot=2000` + multiprocessing LORD++ ledger, DSR/Nyholt/ERC/WFO/CPCV math fixes, BSE `(100, 1)` + odd-lot sell + ChiNext/STAR ±2% price cage, `gates.py` guards, hardened 3-layer AST guard, unified Python `>=3.11` workspace.

## v1.0.0 (Milestones M1–M4 — Greenfield 7-Package Core)
- Established strict 7-package acyclic DAG via white-list cherry-picking from `UniQuant` and `Wyckoff (WSH-Core 2.0)`.
