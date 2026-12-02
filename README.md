# QuantCore v2.9.1

7-package strict acyclic A-share quantitative research, dynamic risk execution, and multimodal AI platform built via white-list extraction from `UniQuant` and `Wyckoff (WSH-Core 2.0)` with 22-year (2004–2026) multi-universe verification (`CSI 300` 300 stocks + unseen `A500 \ CSI 300` 262 stocks).

## 7-Package Strict Acyclic DAG (Enforced by 4-Layer AST Guard)

| Layer | Package | Core Responsibilities |
|---|---|---|
| **L0** *(Zero-IO)* | `qcore-contracts` | Canonical symbols (`600519.SH`/`000001.SZ`/`920001.BJ`), A-share rules (BSE `(100,1)`, ChiNext/STAR ±2% cage), Python 3.11+ protocols, recursively immutable `GateEvidencePacket`. |
| **L0.5** | `qcore-infra` | Cross-process/thread re-entrant locks (POSIX `fcntl` + Windows `msvcrt`), atomic JSON/bytes I/O, Fail-Closed `KillSwitch`, error handling. |
| **L1** | `qcore-data` | PIT Parquet lake, GBBQ adjuster, A-share statutory trade calendar, 3-tier failover `DualSourceMarketAdapter` (`TdxDataFastAdapter` + `HAConnectionPool` → `TdxTcpAdapter` → `AkShareLiveAdapter`), `HotLakeManager`, `FreshnessValidator`, `PITIntervalStore`. |
| **L2** *(Zero-IO)* | `qcore-analytics` | Fast-track indicators (`wilder_atr`, `CLV`, $O(T)$ LUT `calc_market_entropy`), C-contiguous 2D `ContiguousPanelTensor` + 20-feature extractor, `UnifiedStructureDetector`, `HistoricalSimulationRisk`, 4-stage hard gates. |
| **L3** | `qcore-factors` | `ann_date+1` PIT financial bridge, `Z_CNMM` + `pit_cnmm_qar` (46 financial-institution exemptions), `RollingOhlsonModel`, FWL panel neutralizer, Purged WFO `PurgedMLAlphaEngine`, `OrthogonalDualTrackEngine` (zero-floor QAR style gate), `CPCVPBOAnalyzer`, `PlaceboAuditor`, DSR/Nyholt/LORD++. |
| **L4** *(Contracts+Infra only)* | `qcore-ai` | Zero-tolerance Chinese/unit/table/forensics `HallucinationGuard`, path-safe `EvidenceCache`, 3 Pull Tools + OpenAI/MCP JSON schemas, `MultimodalChartRenderer`. |
| **L4** | `qcore-execution` | `UnifiedSignalArbitrator`, `HysteresisRebalancer`, `DynamicRiskController` (downside-vol target, daily DD brake, fast re-entry, correlation diversification, optional conditional bear IF hedge), `PreTradeComplianceEngine`, `CFFEX` engine, WAL `SQLiteOrderLedger`, `PaperBrokerGateway`, `EODReconciler`, Fail-Closed CLI. |

## Quick Start & Verification (Python >= 3.11)

```bash
# Option A: uv workspace (generate uv.lock locally via `uv lock`)
uv sync --all-extras

# Option B: standard pip
pip install -e ".[dev]" -e packages/qcore-contracts -e packages/qcore-infra \
  -e "packages/qcore-data[live]" -e packages/qcore-analytics -e packages/qcore-factors \
  -e "packages/qcore-ai[visual]" -e packages/qcore-execution

# 1. Verify 4-layer AST architecture & dependency boundaries (0 violations required)
python3 scripts/check_dag_boundaries.py packages

# 2. Run full test suite with coverage verification (Ran 68 tests in 3.593s, Coverage: 87.8%)
python3 -m coverage run -m unittest discover -s tests -p "test_*.py" -v
python3 -m coverage report
```

> **Production Scope Note**: QuantCore v2.9.1 is verified as a production-grade **research + dual/tri-source market data + paper-trading & EOD reconciliation engine**. Before routing live real-money capital, initialize your local Git repository, generate `uv.lock`, and inject a vendor-specific `BrokerExecutionProtocol` adapter (e.g. QMT / PTrade).
