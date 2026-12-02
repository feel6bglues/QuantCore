# QuantCore v2.0.0

7-package acyclic A-share quantitative research, execution, and multimodal AI platform built via white-list extraction from `UniQuant` and `Wyckoff (WSH-Core 2.0)` with full P0 remediation, Sprint 1–3 hardening, and live A-share verification.

## 7-Package Strict Acyclic DAG (Enforced by 3-Layer AST Guard)

| Layer | Package | Core Responsibilities |
|---|---|---|
| **L0** *(Zero-IO)* | `qcore-contracts` | Canonical symbols (`600519.SH`/`000001.SZ`/`920001.BJ`), A-share board/ST/limit/fee/BSE/price-cage rules, `@runtime_checkable` protocols (`BrokerExecutionProtocol`, etc.), recursively immutable `GateEvidencePacket` with SHA-256. |
| **L0.5** | `qcore-infra` | Cross-process/thread re-entrant locks (POSIX `fcntl` + Windows `msvcrt`), atomic JSON/bytes I/O, Fail-Closed `KillSwitch`, structured error handling. |
| **L1** | `qcore-data` | PIT Parquet lake (`volume=shares`, `amount=CNY`, `adj_type=raw`), GBBQ exact adjustment baseline, A-share statutory trade calendar (2025–2026), `DualSourceMarketAdapter` (`TdxTcpAdapter` → `AkShareLiveAdapter`), `HotLakeManager` (`hot_eod_300d.parquet`), `FreshnessValidator` (`pre_market_sla.json`), `PITIntervalStore` (SW industry / ST / dynamic total shares). |
| **L2** *(Zero-IO)* | `qcore-analytics` | Fast-track indicators (`wilder_atr`, limit-up `CLV`, $O(T)$ LUT incremental `calc_market_entropy`, $O(1)$ incremental state), `UnifiedStructureDetector`, NaN-safe `HistoricalSimulationRisk`, 4-stage deterministic gate pipeline (`L1–L4`). |
| **L3** | `qcore-factors` | `ann_date+1` PIT financial bridge, real market-cap PE/PB, TTM `Z_CNMM` + industry MAD, causal `RollingOhlsonModel`, $O(T \cdot N)$ FWL panel neutralizer (`normalize_panel_fwl`), Mode A (Rank-IC + Newey-West HAC), Within-Event Mode B (Daily Block Bootstrap `n_boot=2000`), Purged/Embargoed WFO, sufficient-statistics $O(S \cdot M)$ `CPCVPBOAnalyzer`, full-OHLCV & cross-sectional `PlaceboAuditor`, non-annualized Bartlett $T_{\text{eff}}$ DSR, Nyholt $M_{\text{eff}}$, multiprocessing-safe LORD++ online FDR ledger, `PITPanelBuilder` & `FactorWhitelistPublisher`. |
| **L4** *(Contracts+Infra only)* | `qcore-ai` | Zero-tolerance free-text + Markdown table + Chinese/unit/forensics `HallucinationGuard`, path-safe `EvidenceCache`, 3 read-only Pull Tools + OpenAI/MCP JSON schemas (`export_tool_json_schemas`), `MultimodalChartRenderer` (PNG K-line + MA20 + Creek/Ice/HardStop), Push-mode EOD pipeline. |
| **L4** | `qcore-execution` | Absolute sell-priority `UnifiedSignalArbitrator`, circuit-breaker-capped `PositionSizer`, SPD-regularized ERC `PortfolioOptimizer`, dual-profile `PreTradeComplianceEngine`, CFFEX 10× close-today engine, physically separated buy/sell `ExecutionWatchdog`, atomic 14:50 `AtomicTailAllocator`, T+1 `DailyClearingHouse`, WAL `SQLiteOrderLedger`, async `PaperBrokerGateway`, `EODReconciler` (auto-KillSwitch on mismatch), `TailPhaseOrchestrator`, Fail-Closed `run_pre_market_cli`. |

## Quick Start & Verification

```bash
# 1. Verify hardened 3-layer AST architecture boundaries (0 violations required)
python3 scripts/check_dag_boundaries.py packages

# 2. Run full 50-test suite (M1-M4 + Sprint 1 + Sprint 2 + Sprint 3)
PYTHONPATH=packages/qcore-contracts/src:packages/qcore-infra/src:packages/qcore-data/src:packages/qcore-analytics/src:packages/qcore-factors/src:packages/qcore-ai/src:packages/qcore-execution/src \
  python3 -m unittest discover -s tests -p "test_*.py" -v

# 3. Editable install (uv or pip, Python >= 3.11)
uv sync
# or: pip install -e packages/qcore-contracts -e packages/qcore-infra -e packages/qcore-data -e packages/qcore-analytics -e packages/qcore-factors -e packages/qcore-ai -e packages/qcore-execution
```

See `ACCEPTANCE_REPORT.md` for full source-repository traceability, P0 remediation closure, live benchmarks, and real-broker integration boundaries.
