# 50-Case Recall & Takeover Evaluation Report · 50 条用例召回与接管评测报告

Date: 2026-12-29 · Baseline commit: `e0cf917` (branch `feat/v081-hardening-and-eval`) · Scope: **Strictly offline** (`offline_only=true`, `live_llm_called=false`)

## 1. Environment & Reproduction · 环境与复现

- **Platform**: `Windows-11-10.0.26300-SP0` / Python `3.13.1` / SQLite FTS5 + `jieba`
- **Command**:
  ```powershell
  python scripts/v081_eval_50_cases.py --out eval-50-results.json
  ```
- **Regression Gate**: [test_v081_eval_suite.py](../../tests/acceptance/test_v081_eval_suite.py) (`1 passed in 2.69s`)
- **Dataset**: 50 deterministic synthetic cases across [v081_eval_50_cases.py](../../scripts/v081_eval_50_cases.py) — **25 Recall** cases + **25 Takeover / Handoff** cases. No real user profiles or external LLM APIs were accessed.

## 2. Part A — Recall Evaluation (25 Cases) · 召回评测结果

| Metric | Result |
| --- | ---: |
| Cases Passed | **24 / 25** (`96.0%`) |
| `Recall@1` | **0.92** |
| `Recall@3` | **0.96** |
| `Recall@5` | **0.96** |
| `MRR` | **0.94** |
| Cross-Project Leakage Rate | **0.0%** (0 leaks) |
| Noise Contamination Rate (`roles=user,assistant`) | **0.0%** (0 tool-role leaks) |
| Query Latency P50 / P95 / Max | **0.505 ms / 1.135 ms / 33.182 ms** |

> Note on Max latency (`33.182 ms`): the first query in `cjk_mixed` pays one-time warm-up inside SQLite/FTS5; steady-state buckets run at `0.45–1.14 ms` P95.

### Per-Bucket Breakdown

| Bucket | Count | Passed | Pass Rate | Latency P50 (ms) | Latency P95 (ms) |
| --- | ---: | ---: | ---: | ---: | ---: |
| `cjk_mixed` (中文与中英混合) | 5 | 5 | 100.0% | 0.745 | 33.182 |
| `code_symbols` (代码符号与路径) | 5 | 5 | 100.0% | 0.447 | 0.471 |
| `multi_agent` (Codex / Claude / Cursor / Antigravity) | 5 | 5 | 100.0% | 0.505 | 0.535 |
| `isolation_security` (同目录名隔离 / 暂停项目) | 5 | 4 | 80.0% | 0.472 | 0.669 |
| `pagination_topic` (角色过滤分页 / 话题 / 时效排序) | 5 | 5 | 100.0% | 0.720 | 1.135 |

### Edge Finding (`R18`)

- **Observed**: `R18` (`isolation_security`, `leak: false`, `latency: 0.626 ms`) expected an empty result in project `Alpha` when querying `"PAUSED-PROJ-303"` (the marker only exists in paused project `Gamma`).
- **Actual behavior**: **Zero data from paused `Gamma` leaked** (`cross_project_leakage_rate = 0.0%`). However, `Alpha`'s own synthetic note contained the English word `"paused"` (`"Active note in Alpha unrelated to paused workspace."`), so FTS5's tokenized match returned `Alpha`'s own benign note on the shared term `paused`.
- **Takeaway**: Project isolation and paused-project exclusion are **strictly enforced**; exact identifier queries with hyphens can surface benign in-project documents sharing sub-tokens unless phrase-quoted. We intentionally keep `R18` unedited in the suite as an honest lexical-matching observation.

## 3. Part B — Takeover / Handoff Evaluation (25 Cases) · 接管评测结果

Covers 5 archetypes (`memory-hub`, `external/django-style`, `external/fastapi-style`, `storage/sqlite`, `frontend/css`) across Codex, Claude Code, Cursor, and Antigravity. Compares legacy free-text `G3` against the newly promoted default `G4` (`structured_v1`, `structured_handoff_enabled = true`).

| Metric | Result |
| --- | ---: |
| `G3` (Legacy Free-Text) Pass Rate | **0.0%** (0 / 25) |
| `G4` (Structured v1 Default) Pass Rate | **100.0%** (25 / 25) |
| Paired `G4` vs `G3` | **25 wins / 0 ties / 0 losses** |
| Constraint Preservation Rate | **100.0%** |
| Fact vs. Hypothesis Separation Rate | **100.0%** |
| Stale Drift Detection Rate (`git_head` / digest move) | **100.0%** |
| Omission Transparency Rate (tight `max_chars=900`) | **100.0%** |
| Cross-Project Evidence Block Rate | **100.0%** |
| Avg Context Tokens (`G3` vs `G4`) | `74.3` vs `286.3` tokens |
| Packing Latency P50 / P95 / Max | **0.268 ms / 0.354 ms / 0.361 ms** |

### Per-Bucket Breakdown

| Bucket | Count | `G3` Passed | `G4` Passed | Latency P50 (ms) | Latency P95 (ms) |
| --- | ---: | ---: | ---: | ---: | ---: |
| `requirement_supersession` (需求版本替代) | 5 | 0 | 5 | 0.311 | 0.361 |
| `fact_vs_hypothesis` (事实与假设分离) | 5 | 0 | 5 | 0.232 | 0.354 |
| `workspace_drift` (工作区漂移 `[STALE]` 标记) | 5 | 0 | 5 | 0.288 | 0.302 |
| `budget_and_evidence` (紧预算遗漏提示与证据查询) | 5 | 0 | 5 | 0.235 | 0.298 |
| `chained_and_security` (链式重建与跨项目拒绝) | 5 | 0 | 5 | 0.245 | 0.275 |

## 4. Limitations & Honest Scope · 限制说明

- **Offline contract benchmark, not live LLM reasoning**: `G3` scored `0/25` because legacy free-text handoffs intentionally do not carry structured fields (`requirements`, `constraints`, `verified_facts`/`hypotheses` typing, `git_head` drift bindings, explicit `omitted` hints, or `chained_from_handoff_id`). These numbers prove **deterministic protocol and isolation fidelity** — they do **not** claim that a real LLM always succeeds 100% vs 0% during end-to-end coding.
- **Live model takeover runs** require explicit authorization (account, cost cap, data boundary) and are **not** included here.
- **Rollback**: Setting `structured_handoff_enabled = false` in `config.json` immediately restores legacy `G3` behavior on both `get_handoff` and `get_structured_handoff`.
