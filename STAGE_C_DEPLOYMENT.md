# QuantCore v3.0.0 — Stage C 本地生产机部署与影子模拟盘手册

## 1. 环境初始化（含 `tdxdata` TCP 7709 高速拉取）
```bash
unzip QuantCore_Production_v3.0.0.zip
cd QuantCore_Production_v3.0.0
uv sync --extra live --extra visual
# 验证 4 层 AST 架构守卫 + 全部单元测试
python3 scripts/check_dag_boundaries.py packages
uv run pytest
```

## 2. 全市场 5,200 股历史回填（首次运行）
```bash
uv run python scripts/sync_a_share_5200_tdxdata.py \
  --lake-dir ./data_lake \
  --mode full \
  --start-date 2004-01-01 \
  --workers 12
```
- `HAConnectionPool.probe_all()` 自动测速 6 个通达信 TCP 7709 节点并按延迟排序；单节点或单标失败自动降级至 `AkShareAdapter`。
- 输出分池冷热 Parquet 湖（`tier1_largemid.parquet` / `tier2_smallmain.parquet` / `tier3_star.parquet`）与 `pre_market_sla.json`。

## 3. 每日盘后定时任务（Linux cron — 工作日 15:10 & 15:20 CST）
```cron
# 15:10 CST 增量拉取全市场日线并写入 SLA 门控（更新率 <95% 自动标 RED 熔断）
10 15 * * 1-5 cd /opt/QuantCore && uv run python scripts/sync_a_share_5200_tdxdata.py --lake-dir ./data_lake --mode daily --workers 16 >> ./logs/sync.log 2>&1

# 15:20 CST 执行影子模拟盘（Fail-Closed 门控 + PaperBrokerGateway + SQLite WAL + EODReconciler）
20 15 * * 1-5 cd /opt/QuantCore && uv run python scripts/run_daily_shadow_eod.py --state-dir ./shadow_state --sla-path ./data_lake/pre_market_sla.json --signals-json ./signals/latest_signals.json >> ./logs/shadow.log 2>&1
```

## 4. 生产默认风控与配权参数（经 2,999 股 × 22 年四路消融验证）
- **三池静态锚权重**：`Tier1_LargeMid 58%` / `Tier2_SmallMain 32%` / `Tier3_STAR 10%`（`v2.9.5 A1` 方案，22 年 CAGR `+14.90%`，Sharpe `0.9751`，`POST_2010` Sharpe `0.6572`）。
- **右侧突破波动率保底**：`DynamicRiskController(target_vol_ann=0.20 [STAR=0.28], breakout_ret10_thresh=0.05, breakout_vol_floor=0.75, bull_vol_floor=0.70)`。
- **熔断与对账恢复**：若 `EODReconciler` 发现现金差额 `> 0.05 CNY` 或持仓股数不一致，将自动触发 `shadow_state/kill_switch.json` 并返回退出码 `2`。人工核查 `shadow_orders.sqlite` 与 `reports/shadow_report_*.json` 后，调用 `PersistentKillSwitch.reset()` 解除。
