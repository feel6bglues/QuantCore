# QuantCore 评审产物（docs/review）

> 本目录是 2026-12-03 对 QuantCore v3.0.1（基准提交 `02e2e15`）的专家团评审产物。
> 评审方法：首席量化架构师 × 首席算法工程师 × 顶级交易员 × 首席 Python 工程师 + 独立仲裁人；工作流 W0→W3 迭代后执行。

## 文件

| 文件 | 内容 |
|---|---|
| `EXPERT_PANEL_REVIEW.md` | **主报告**：执行摘要、评审工作流迭代、四专家视角、2 个 P0 / 16 个 P1 / 17 个 P2、评分与 Go/No-Go、修复路线图 |
| `EVIDENCE_LOG.md` | **详细证据日志**：命令输出、真实数据探针、缺陷→复现入口映射、证据分级 |
| `evidence_harness_output.txt` | `verify_findings.py` 的原始输出（JSON + 逐项结果） |
| `verify_findings.py` | 可复现证据脚本（只读数据、不写仓库文件；所有临时状态使用 `TemporaryDirectory`） |

## 快速复现

```bash
# 1. 基线
python -m pytest --collect-only -q          # 147 collected
python -m pytest -q                          # exit 0
python -m unittest discover -s tests -p 'test_*.py'   # Ran 107 tests
python3 scripts/check_dag_boundaries.py packages       # PASSED
mypy packages                                # Success
ruff check packages                          # All checks passed
ruff check packages tests scripts            # Found 4 errors（含 B017）

# 2. 覆盖率（两套口径）
python -m coverage run -m pytest -q && python -m coverage report        # 89%
python -m coverage run -m unittest discover -s tests -p 'test_*.py' && python -m coverage report  # 87%

# 3. 对抗复现
python docs/review/verify_findings.py
```

## 结论速览

- 研究/因子工具包：**7.5 / 10（强）**
- Stage C 影子盘：**5.0 / 10（有条件不通过）**
- 真实资金生产平台：**4.5 / 10（不通过）**
- 综合工程分：**6.5 / 10（有条件通过）**

**一句话**：量化内核与统计防线很强，但生产链未闭合；自评报告已识别的 P0/P1 多数仍未闭环。

> 注意：本目录是评审产物，不修改生产代码/测试；`docs/review/` 目前未提交到 git（`git status` 显示 `?? docs/`）。若需要纳入版本库，执行 `git add docs/review` 并提交。
