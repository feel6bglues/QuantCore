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

## 2. 全市场 5,500+ 股与扩展底座初始化（首次冷启动）
```bash
# 2.1 在线全量拉取活跃日线（2004-01-01 至今，默认 workers = cpu_count - 4）
.venv/bin/python scripts/sync_a_share_5200_tdxdata.py \
  --lake-dir ./data_lake \
  --mode full \
  --start-date 2004-01-01 \
  --sync-gbbq \
  --sync-financials

# 2.2 若有离线通达信包（day/、fin/、gpsj/），可按需独立重建/校验各历史底座：
.venv/bin/python scripts/build_delisted_from_day.py --day-dir ./day --lake-dir ./data_lake
.venv/bin/python scripts/build_financials_from_fin.py --fin-dir ./fin --lake-dir ./data_lake
.venv/bin/python scripts/build_chip_margin_from_gpsj.py --gpsj-dir ./gpsj --lake-dir ./data_lake
```
- `HAConnectionPool.probe_all(verify_tdx=True)` 自动合并本地 `~/.local/share/tdxcfv/drive_c/tc/connect.cfg`、`/opt/apps/com.tdx.tdxcfv/files/tc/connect.cfg`、`connect.cfg` 与内置 20 个高速节点去重探测；单节点或单标失败自动降级至 `AkShareLiveAdapter`。
- 输出分池冷热 Parquet 湖（`tier2_smallmain.parquet` / `tier3_star.parquet` / `tier4_beijing.parquet` / `delisted.parquet` / `hot_eod_300d.parquet`）、PIT 财务三表、`pit_chip_margin.parquet` 与 `pre_market_sla.json`。

## 3. 每日盘后定时任务（Linux cron — 工作日 15:20 & 15:30 CST）
```cron
# 15:20 CST 增量同步（内置 AShareTradeCalendar 非交易日跳过 + 日线 3 日安全回溯 + GBBQ + mootdx 在线财务 MD5 增量合库）
20 15 * * 1-5 /home/james/Documents/Project/QuantCore/scripts/run_daily_data_sync.sh >> /home/james/Documents/Project/QuantCore/logs/daily_sync.log 2>&1

# 15:30 CST 执行影子模拟盘（Fail-Closed 门控 + PaperBrokerGateway + SQLite WAL + EODReconciler）
30 15 * * 1-5 cd /home/james/Documents/Project/QuantCore && .venv/bin/python scripts/run_daily_shadow_eod.py --state-dir ./shadow_state --sla-path ./data_lake/pre_market_sla.json --signals-json ./signals/latest_signals.json >> ./logs/shadow.log 2>&1
```

## 4. 生产默认风控与配权参数（经 2,999 股 × 22 年四路消融验证）
- **三池静态锚权重**：`Tier1_LargeMid 58%` / `Tier2_SmallMain 32%` / `Tier3_STAR 10%`（`v2.9.5 A1` 方案，22 年 CAGR `+14.90%`，Sharpe `0.9751`，`POST_2010` Sharpe `0.6572`）。
- **右侧突破波动率保底**：`DynamicRiskController(target_vol_ann=0.20 [STAR=0.28], breakout_ret10_thresh=0.05, breakout_vol_floor=0.75, bull_vol_floor=0.70)`。
- **熔断与对账恢复**：若 `EODReconciler` 发现现金差额 `> 0.05 CNY` 或持仓股数不一致，将自动触发 `shadow_state/kill_switch.json` 并返回退出码 `2`。人工核查 `shadow_orders.sqlite` 与 `reports/shadow_report_*.json` 后，调用 `PersistentKillSwitch.reset()` 解除。
