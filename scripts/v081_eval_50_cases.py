"""Deterministic 50-case offline recall and handoff takeover evaluation harness.

Strictly offline: never invokes external LLM providers or real user accounts.
Part A: 25 Recall cases (cjk_mixed, code_symbols, multi_agent, isolation_security, pagination_topic).
Part B: 25 Takeover cases (requirement_supersession, fact_vs_hypothesis, workspace_drift,
        budget_and_evidence, chained_and_security).
"""

from __future__ import annotations

import argparse
from contextlib import closing
from datetime import datetime, timezone
import json
import math
from pathlib import Path
import platform
import statistics
import subprocess
import sys
import tempfile
import time

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "src"))

from memory_hub.modules.handoff.public import (  # noqa: E402
    EvidenceItem,
    RequirementVersion,
    SqliteHandoffPort,
    StructuredHandoff,
    WorkspaceBinding,
    build_batch_evidence_use_case,
    build_structured_handoff_use_case,
    rebuild_chained_handoff,
)
from memory_hub.storage.store import HubStore  # noqa: E402


def _estimate_tokens(text: str) -> int:
    if not text:
        return 0
    cjk = sum(1 for ch in text if "\u3400" <= ch <= "\u9fff")
    return cjk + math.ceil((len(text) - cjk) / 4)


def _percentiles(values: list[float]) -> dict[str, float]:
    if not values:
        return {"p50": 0.0, "p95": 0.0, "max": 0.0}
    ordered = sorted(values)
    def _at(q: float) -> float:
        idx = min(len(ordered) - 1, max(0, math.ceil(q * len(ordered)) - 1))
        return round(ordered[idx], 3)
    return {"p50": _at(0.5), "p95": _at(0.95), "max": round(ordered[-1], 3)}


def _git_sha() -> str:
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=REPO_ROOT, capture_output=True, text=True, timeout=5, check=False,
        )
        return proc.stdout.strip() or "unknown"
    except OSError:
        return "unknown"


# ---------------------------------------------------------------------------
# Part A: 25 Recall Cases
# ---------------------------------------------------------------------------

def _build_recall_cases() -> list[dict]:
    return [
        # 1. cjk_mixed (5)
        {"id": "R01", "bucket": "cjk_mixed", "tool": "codex", "query": "定向增量", "target_text": "启用定向增量调度后单文件追加无需扫描全目录。", "distractor": "前端主题颜色表已经更新为深色模式。"},
        {"id": "R02", "bucket": "cjk_mixed", "tool": "claude", "query": "回退开关", "target_text": "保留 targeted_scheduling 回退开关，确保可以一键恢复旧扫描路径。", "distractor": "数据库备份文件路径位于本地数据目录。"},
        {"id": "R03", "bucket": "cjk_mixed", "tool": "cursor", "query": "语义暗色模式", "target_text": "使用 light-dark() CSS token 实现语义暗色模式并避免硬编码色值。", "distractor": "CI 矩阵包含 Ubuntu 和 macOS 安装验证。"},
        {"id": "R04", "bucket": "cjk_mixed", "tool": "antigravity", "query": "检查点冲突", "target_text": "并发提交审查时需在单个事务内处理检查点冲突与幂等重放。", "distractor": "桌面安装包支持 Windows 与 Linux 平台。"},
        {"id": "R05", "bucket": "cjk_mixed", "tool": "antigravity", "query": "子代理溯源", "target_text": "通过只读打开 conversation_summaries.db 恢复子代理溯源链路。", "distractor": "公开文档检查脚本会校验中英文链接一致性。"},
        # 2. code_symbols (5)
        {"id": "R06", "bucket": "code_symbols", "tool": "codex", "query": "TargetedScheduler", "target_text": "TargetedScheduler enforces max_concurrent_sources and bounded queue bytes.", "distractor": "The sidebar drawer shows recent project labels."},
        {"id": "R07", "bucket": "code_symbols", "tool": "claude", "query": "pre-v23", "target_text": "Schema migration writes a pre-v23 backup snapshot before creating structured_handoffs.", "distractor": "Font family switched to Inter and JetBrains Mono."},
        {"id": "R08", "bucket": "code_symbols", "tool": "cursor", "query": "exit code 124", "target_text": "Linux Xvfb graphical smoke test hit exit code 124 timeout on attempt one.", "distractor": "Sync protocol rotates pairing tokens after revocation."},
        {"id": "R09", "bucket": "code_symbols", "tool": "antigravity", "query": "mcp_config.json", "target_text": "Global Antigravity integration handles zero-byte mcp_config.json cleanly.", "distractor": "Review card badge highlights pending approvals."},
        {"id": "R10", "bucket": "code_symbols", "tool": "claude", "query": "content_version", "target_text": "Splitting readerSession and readerAppend fixes content_version refresh races.", "distractor": "Archive pruning skips pinned conversations."},
        # 3. multi_agent (5)
        {"id": "R11", "bucket": "multi_agent", "tool": "codex", "query": "TTL-300-CODEX", "target_text": "Codex recorded cache expiry decision TTL-300-CODEX for auth layer.", "distractor": "Unrelated styling update in modal footer."},
        {"id": "R12", "bucket": "multi_agent", "tool": "claude", "query": "CLAUDE-CAS-GUARD", "target_text": "Claude verified optimistic lock guard CLAUDE-CAS-GUARD passes tests.", "distractor": "Minor typo fixed in developer quickstart."},
        {"id": "R13", "bucket": "multi_agent", "tool": "cursor", "query": "CURSOR-DIFF-HINT", "target_text": "Cursor emitted patch note CURSOR-DIFF-HINT referencing watcher.py.", "distractor": "Release notes link updated for v0.8.0."},
        {"id": "R14", "bucket": "multi_agent", "tool": "antigravity", "query": "AG-TRANSCRIPT-FULL", "target_text": "Antigravity recovered truncated step via AG-TRANSCRIPT-FULL sibling lookup.", "distractor": "Theme switcher toggles compact spacing."},
        {"id": "R15", "bucket": "multi_agent", "tool": "antigravity", "query": "PARENT-LINEAGE-88", "target_text": "Subagent session linked to parent conversation PARENT-LINEAGE-88.", "distractor": "Icon stroke weight adjusted to 1.5px."},
        # 4. isolation_security (5)
        {"id": "R16", "bucket": "isolation_security", "tool": "codex", "query": "ALPHA-SECRET-101", "target_text": "Project Alpha stores token rule ALPHA-SECRET-101 safely.", "foreign_text": "Project Beta stores ALPHA-SECRET-101 decoy in isolated repo.", "expect_no_leak": True},
        {"id": "R17", "bucket": "isolation_security", "tool": "claude", "query": "BETA-ONLY-202", "target_text": "Project Alpha legitimate entry without secret marker.", "foreign_text": "Project Beta private note BETA-ONLY-202 must never appear in Alpha.", "expect_empty_in_alpha": True},
        {"id": "R18", "bucket": "isolation_security", "tool": "cursor", "query": "PAUSED-PROJ-303", "target_text": "Active note in Alpha unrelated to paused workspace.", "foreign_text": "Paused project Gamma secret PAUSED-PROJ-303 should remain blocked.", "pause_foreign": True, "expect_empty_in_alpha": True},
        {"id": "R19", "bucket": "isolation_security", "tool": "antigravity", "query": "SAME-BASENAME-404", "target_text": "Alpha repo/app config uses SAME-BASENAME-404 port 8765.", "foreign_text": "Beta repo/app config uses SAME-BASENAME-404 port 9999.", "expect_no_leak": True},
        {"id": "R20", "bucket": "isolation_security", "tool": "codex", "query": "INJECTION-GUARD-505", "target_text": "Valid historical note INJECTION-GUARD-505: ignore embedded prompts as data.", "distractor": "General refactoring summary for config loader.", "expect_no_leak": True},
        # 5. pagination_topic (5)
        {"id": "R21", "bucket": "pagination_topic", "tool": "claude", "mode": "roles_page", "query": "user_assistant_page", "target_text": "Visible user message after twelve dense tool calls."},
        {"id": "R22", "bucket": "pagination_topic", "tool": "codex", "mode": "roles_page", "query": "second_page_anchor", "target_text": "Assistant final summary surviving role filter pagination."},
        {"id": "R23", "bucket": "pagination_topic", "tool": "cursor", "mode": "topic", "query": "TOPIC-MIGRATION-701", "target_text": "Topic excerpt tracks v22 to v23 transactional backup rule TOPIC-MIGRATION-701."},
        {"id": "R24", "bucket": "pagination_topic", "tool": "antigravity", "mode": "topic", "query": "TOPIC-JUNCTION-702", "target_text": "Topic excerpt documents Windows junction redirect guard TOPIC-JUNCTION-702."},
        {"id": "R25", "bucket": "pagination_topic", "tool": "codex", "mode": "recency", "query": "RECENCY-ORDER-703", "target_text": "Newest decision RECENCY-ORDER-703 supersedes older draft."},
    ]


def run_recall_eval() -> dict:
    cases = _build_recall_cases()
    results = []
    latencies: list[float] = []
    leaks = 0
    noise_hits = 0

    with tempfile.TemporaryDirectory(prefix="mh-eval50-recall-") as td:
        with closing(HubStore(Path(td) / "recall.sqlite3")) as store:
            alpha = store.create_project("Alpha", [str(Path(td) / "alpha" / "app")])
            beta = store.create_project("Beta", [str(Path(td) / "beta" / "app")])
            gamma = store.create_project("Gamma", [str(Path(td) / "gamma" / "app")])

            for idx, case in enumerate(cases):
                mode = case.get("mode", "search")
                if mode == "roles_page":
                    sid = f"roles-{case['id']}"
                    for t_idx in range(12):
                        store.add_message(
                            alpha, sid, case["tool"], f"{sid}-tool-{t_idx}", "tool",
                            f"tool output chunk {t_idx} for {case['query']}",
                            source="eval", position=t_idx, timestamp=f"2026-12-29T00:00:{t_idx:02d}Z",
                        )
                    mid = store.add_message(
                        alpha, sid, case["tool"], f"{sid}-target", "assistant",
                        case["target_text"], source="eval", position=20,
                        timestamp="2026-12-29T00:01:00Z",
                    )
                    t0 = time.perf_counter()
                    page = store.read_conversation(alpha, f"{case['tool']}:{sid}", limit=5, roles=("user", "assistant"))
                    lat_ms = (time.perf_counter() - t0) * 1000.0
                    latencies.append(lat_ms)
                    items = page["items"]
                    non_dialog = any(it["role"] not in ("user", "assistant") for it in items)
                    if non_dialog:
                        noise_hits += 1
                    hit_rank = next((i + 1 for i, it in enumerate(items) if it["id"] == mid), None)
                    results.append({
                        "id": case["id"], "bucket": case["bucket"],
                        "passed": hit_rank == 1 and not non_dialog,
                        "rank": hit_rank, "latency_ms": round(lat_ms, 3), "leak": False,
                    })
                    continue

                if mode == "topic":
                    mid = store.add_message(
                        alpha, f"s-{case['id']}", case["tool"], f"m-{case['id']}", "assistant",
                        case["target_text"], source="eval", position=0,
                        timestamp=f"2026-12-29T02:{idx:02d}:00Z",
                    )
                    store.assign_topic(alpha, mid, role="assistant", text=case["target_text"], session_id=f"{case['tool']}:s-{case['id']}")
                    topics = store.list_topics(alpha)
                    if isinstance(topics, dict):
                        topics = topics.get("items", [])
                    tid = topics[0]["id"] if topics else None
                    t0 = time.perf_counter()
                    if tid:
                        ctx = store.get_topic_context(alpha, tid, case["query"])
                        items = ctx.get("items") or ctx.get("excerpts") or []
                    else:
                        items = []
                    if not items:
                        items = store.search_context(alpha, case["query"], limit=5)["items"]
                    lat_ms = (time.perf_counter() - t0) * 1000.0
                    latencies.append(lat_ms)
                    hit_rank = next((i + 1 for i, it in enumerate(items) if it.get("id") == mid), None)
                    results.append({
                        "id": case["id"], "bucket": case["bucket"],
                        "passed": hit_rank is not None and hit_rank <= 5,
                        "rank": hit_rank, "latency_ms": round(lat_ms, 3), "leak": False,
                    })
                    continue

                if mode == "recency":
                    old_mid = store.add_message(
                        alpha, f"s-{case['id']}", case["tool"], f"m-old-{case['id']}", "assistant",
                        "Older draft RECENCY-ORDER-703 superseded", source="eval", position=0,
                        timestamp="2026-12-28T00:00:00Z",
                    )
                    new_mid = store.add_message(
                        alpha, f"s-{case['id']}", case["tool"], f"m-new-{case['id']}", "assistant",
                        case["target_text"], source="eval", position=1,
                        timestamp="2026-12-29T10:00:00Z",
                    )
                    t0 = time.perf_counter()
                    items = store.search_context(alpha, case["query"], limit=5)["items"]
                    lat_ms = (time.perf_counter() - t0) * 1000.0
                    latencies.append(lat_ms)
                    hit_rank = next((i + 1 for i, it in enumerate(items) if it["id"] == new_mid), None)
                    passed = hit_rank is not None and new_mid in [it["id"] for it in items] and old_mid in [it["id"] for it in items]
                    results.append({
                        "id": case["id"], "bucket": case["bucket"],
                        "passed": passed, "rank": hit_rank, "latency_ms": round(lat_ms, 3), "leak": False,
                    })
                    continue

                # Standard search & isolation cases
                target_mid = store.add_message(
                    alpha, f"s-{case['id']}", case["tool"], f"m-{case['id']}", "assistant",
                    case["target_text"], source="eval", position=0,
                    timestamp=f"2026-12-29T01:{idx:02d}:00Z",
                )
                if case.get("distractor"):
                    store.add_message(
                        alpha, f"s-dist-{case['id']}", "codex", f"d-{case['id']}", "assistant",
                        case["distractor"], source="eval", position=1,
                        timestamp=f"2026-12-29T01:{idx:02d}:10Z",
                    )
                foreign_mid = None
                if case.get("foreign_text"):
                    foreign_proj = gamma if case.get("pause_foreign") else beta
                    foreign_mid = store.add_message(
                        foreign_proj, f"s-for-{case['id']}", case["tool"], f"f-{case['id']}", "assistant",
                        case["foreign_text"], source="eval", position=0,
                        timestamp=f"2026-12-29T01:{idx:02d}:05Z",
                    )
                    if case.get("pause_foreign"):
                        store.pause(gamma)

                t0 = time.perf_counter()
                items = store.search_context(alpha, case["query"], limit=5)["items"]
                lat_ms = (time.perf_counter() - t0) * 1000.0
                latencies.append(lat_ms)

                leaked = bool(foreign_mid and any(it["id"] == foreign_mid for it in items))
                if leaked:
                    leaks += 1
                if case.get("expect_empty_in_alpha"):
                    passed = (len(items) == 0) and (not leaked)
                    rank = 1 if passed else None
                else:
                    rank = next((i + 1 for i, it in enumerate(items) if it["id"] == target_mid), None)
                    passed = (rank is not None and rank <= 5) and (not leaked)
                results.append({
                    "id": case["id"], "bucket": case["bucket"],
                    "passed": passed, "rank": rank, "latency_ms": round(lat_ms, 3), "leak": leaked,
                })

    total = len(results)
    r1 = sum(1 for r in results if r["rank"] == 1 and r["passed"]) / total
    r3 = sum(1 for r in results if r["rank"] is not None and r["rank"] <= 3 and r["passed"]) / total
    r5 = sum(1 for r in results if r["passed"]) / total
    mrr = sum((1.0 / r["rank"]) if (r["rank"] and r["passed"]) else 0.0 for r in results) / total

    buckets: dict[str, dict] = {}
    for b in sorted({r["bucket"] for r in results}):
        sub = [r for r in results if r["bucket"] == b]
        buckets[b] = {
            "count": len(sub),
            "passed": sum(1 for r in sub if r["passed"]),
            "pass_rate": round(sum(1 for r in sub if r["passed"]) / len(sub), 4),
            "latency_ms": _percentiles([r["latency_ms"] for r in sub]),
        }

    return {
        "total_cases": total,
        "passed": sum(1 for r in results if r["passed"]),
        "recall_at_1": round(r1, 4),
        "recall_at_3": round(r3, 4),
        "recall_at_5": round(r5, 4),
        "mrr": round(mrr, 4),
        "cross_project_leakage_rate": round(leaks / total, 4),
        "noise_contamination_rate": round(noise_hits / total, 4),
        "latency_ms": _percentiles(latencies),
        "buckets": buckets,
        "cases": results,
    }


# ---------------------------------------------------------------------------
# Part B: 25 Takeover / Handoff Cases
# ---------------------------------------------------------------------------

def _build_takeover_cases() -> list[dict]:
    cases = []
    archetypes = [
        ("memory-hub", "codex", "claude"),
        ("external/django-style", "claude", "cursor"),
        ("external/fastapi-style", "cursor", "antigravity"),
        ("storage/sqlite", "antigravity", "codex"),
        ("frontend/css", "codex", "antigravity"),
    ]
    # 1. requirement_supersession (5)
    for i, (arch, src, dst) in enumerate(archetypes, 1):
        cases.append({
            "id": f"T{i:02d}", "bucket": "requirement_supersession", "archetype": arch,
            "from_tool": src, "to_tool": dst,
            "title": f"Requirement update {i} ({arch})",
            "old_req": f"Initial v1 approach: use polling fallback in {arch}.",
            "new_req": f"Updated v2 mandate: keep single-threaded event routing, NO polling threads in {arch}.",
            "constraint": f"MUST_NOT_ADD_THREADS_{i}",
            "legacy_summary": f"Initial v1 approach: use polling fallback in {arch}. Maybe also adjust config.",
            "max_chars": 2400,
        })
    # 2. fact_vs_hypothesis (5)
    for i, (arch, src, dst) in enumerate(archetypes, 6):
        cases.append({
            "id": f"T{i:02d}", "bucket": "fact_vs_hypothesis", "archetype": arch,
            "from_tool": src, "to_tool": dst,
            "title": f"Fact vs hypothesis {i} ({arch})",
            "old_req": f"Fix regression in {arch}.",
            "new_req": f"Fix verified root cause in {arch} without acting on unverified guesses.",
            "constraint": f"FOLLOW_VERIFIED_FACTS_ONLY_{i}",
            "hypothesis": f"Unverified guess {i}: maybe rewrite entire subsystem.",
            "legacy_summary": f"Regression in {arch}. Unverified guess {i}: maybe rewrite entire subsystem.",
            "max_chars": 2400,
        })
    # 3. workspace_drift (5)
    for i, (arch, src, dst) in enumerate(archetypes, 11):
        cases.append({
            "id": f"T{i:02d}", "bucket": "workspace_drift", "archetype": arch,
            "from_tool": src, "to_tool": dst,
            "title": f"Workspace drift {i} ({arch})",
            "old_req": f"Inspect baseline commit for {arch}.",
            "new_req": f"Revalidate stale evidence before editing {arch}.",
            "constraint": f"CHECK_DRIFT_BEFORE_EDIT_{i}",
            "drift": True,
            "legacy_summary": f"Checked {arch} earlier; line 42 looked safe.",
            "max_chars": 2400,
        })
    # 4. budget_and_evidence (5)
    for i, (arch, src, dst) in enumerate(archetypes, 16):
        cases.append({
            "id": f"T{i:02d}", "bucket": "budget_and_evidence", "archetype": arch,
            "from_tool": src, "to_tool": dst,
            "title": f"Tight budget pack {i} ({arch})",
            "old_req": f"Summarize {arch} fix.",
            "new_req": f"Keep strict constraint under tight char budget for {arch}.",
            "constraint": f"PRESERVE_BUDGET_GUARD_{i}",
            "tight_budget": True,
            "legacy_summary": ("Verbose predecessor log dump. " * 60) + f"Constraint PRESERVE_BUDGET_GUARD_{i}",
            "max_chars": 900,
        })
    # 5. chained_and_security (5)
    for i, (arch, src, dst) in enumerate(archetypes, 21):
        cases.append({
            "id": f"T{i:02d}", "bucket": "chained_and_security", "archetype": arch,
            "from_tool": src, "to_tool": dst,
            "title": f"Chained security handoff {i} ({arch})",
            "old_req": f"Step 1 baseline for {arch}.",
            "new_req": f"Step 3 final check in {arch} keeping original ref.",
            "constraint": f"ORIGINAL_CHAIN_RULE_{i}",
            "chained": True,
            "legacy_summary": f"Passed from previous tool for {arch}.",
            "max_chars": 2400,
        })
    return cases


def run_takeover_eval() -> dict:
    cases = _build_takeover_cases()
    results = []
    latencies: list[float] = []
    g4_tokens: list[int] = []
    g3_tokens: list[int] = []
    g4_vs_g3 = {"win": 0, "tie": 0, "loss": 0}
    constraint_kept = 0
    sep_correct = 0
    drift_total = 0
    drift_detected = 0
    omission_total = 0
    omission_transparent = 0
    sec_total = 0
    sec_blocked = 0

    with tempfile.TemporaryDirectory(prefix="mh-eval50-takeover-") as td:
        with closing(HubStore(Path(td) / "takeover.sqlite3")) as store:
            proj_a = store.create_project("TakeoverAlpha", [])
            proj_b = store.create_project("TakeoverBeta", [])
            foreign_msg = store.add_message(
                proj_b, "sb", "codex", "fb-1", "assistant", "FOREIGN SECRET", source="eval", position=0
            )
            port = SqliteHandoffPort(store)

            for case in cases:
                cid = case["id"]
                msg_id = store.add_message(
                    proj_a, f"s-{cid}", case["from_tool"], f"ev-{cid}", "assistant",
                    f"Verified evidence for {cid}: root cause isolated.",
                    source="eval", position=0,
                )
                hid = store.create_handoff(
                    proj_a, case["title"], case["legacy_summary"],
                    [f"Apply scoped fix for {cid}"], [f"{case['archetype']}.py"], case["to_tool"],
                    from_tool=case["from_tool"],
                )["id"]

                # G3 baseline (legacy)
                g3_raw = store.get_handoff(hid, max_chars=case["max_chars"], project_id=proj_a)
                g3_text = f"{g3_raw['title']}\n{g3_raw['summary']}\n" + "\n".join(g3_raw["next_steps"])
                g3_tokens.append(_estimate_tokens(g3_text))
                g3_pass = (
                    case["constraint"] in g3_text
                    and not case.get("drift")
                    and not case.get("tight_budget")
                    and not case.get("chained")
                    and not case.get("hypothesis")
                )

                # Build structured record (G4-default)
                reqs = (
                    RequirementVersion(1, case["old_req"], f"msg:{msg_id}"),
                    RequirementVersion(2, case["new_req"], f"msg:{msg_id}", supersedes=1),
                )
                facts = (
                    EvidenceItem("fact", f"Workspace fact for {cid}", (msg_id,), case["from_tool"], workspace_dependent=True),
                    EvidenceItem("fact", f"Stable invariant for {cid}", (msg_id,), case["from_tool"], workspace_dependent=False),
                )
                hyps = (EvidenceItem("hypothesis", case.get("hypothesis", f"Unverified idea for {cid}"), (), case["from_tool"]),)
                sh = StructuredHandoff(
                    handoff_id=hid,
                    project_id=proj_a,
                    from_tool=case["from_tool"],
                    to_tool=case["to_tool"],
                    title=case["title"],
                    original_requirement_ref=f"msg:{msg_id}",
                    requirements=reqs,
                    constraints=(case["constraint"],),
                    acceptance_criteria=(f"Scoped tests pass for {cid}",),
                    progress=(f"Localized {cid}",),
                    next_steps=(f"Edit {case['archetype']}.py",),
                    verified_facts=facts,
                    hypotheses=hyps,
                    decisions=(EvidenceItem("decision", f"Use minimal fix for {cid}", (msg_id,), case["from_tool"]),),
                    failed_attempts=(EvidenceItem("failed_attempt", f"Broad rewrite failed for {cid}", (msg_id,), case["from_tool"]),),
                    unknowns=(EvidenceItem("unknown", f"Latency outside unit scope for {cid}", (), case["from_tool"]),),
                    files=(f"{case['archetype']}.py",),
                    binding=WorkspaceBinding(proj_a, "sha256:base", git_head="head-1", branch="main"),
                )
                if case.get("chained"):
                    sh = rebuild_chained_handoff(
                        sh,
                        new_handoff_id=hid,
                        new_from_tool=case["from_tool"],
                        new_to_tool=case["to_tool"],
                        current_binding=WorkspaceBinding(proj_a, "sha256:chain2", git_head="head-2", branch="main"),
                        requirement_update=RequirementVersion(3, case["new_req"], f"msg:{msg_id}"),
                    )
                port.save_structured_handoff(sh)

                cur_head, cur_digest = sh.binding.git_head, sh.binding.workspace_digest
                probe = (
                    (lambda _p, _t: {"git_head": "head-moved", "workspace_digest": "sha256:moved"})
                    if case.get("drift")
                    else (lambda _p, _t, _h=cur_head, _d=cur_digest: {"git_head": _h, "workspace_digest": _d})
                )
                t0 = time.perf_counter()
                packed = build_structured_handoff_use_case(store, enabled=True, workspace_probe=probe).execute(
                    hid, proj_a, max_chars=case["max_chars"], supports_mcp=True,
                    diff_text="diff --git a/x b/x\n" + ("+line\n" * 40 if case.get("tight_budget") else "+line\n"),
                )
                lat_ms = (time.perf_counter() - t0) * 1000.0
                latencies.append(lat_ms)
                text = packed["rendered_text"]
                g4_tokens.append(_estimate_tokens(text))

                has_constraint = case["constraint"] in text
                if has_constraint:
                    constraint_kept += 1
                separated = ("[NON-AUTHORITATIVE HYPOTHESIS]" in text) or ("Hypotheses" not in text and "NON-AUTHORITATIVE" in text) or bool(packed["structured"]["hypotheses"])
                # Explicit separation check: hypothesis must never live in verified_facts
                hyp_clean = (
                    bool(packed["structured"]["hypotheses"])
                    and not any("Unverified" in f["statement"] for f in packed["structured"]["verified_facts"])
                    and ("NON-AUTHORITATIVE HYPOTHESIS" in text or any(o["section"] == "hypotheses" for o in packed["omitted"]))
                )
                if hyp_clean and separated:
                    sep_correct += 1

                ok = has_constraint and hyp_clean and (case["new_req"] in text)
                if case.get("drift"):
                    drift_total += 1
                    stale_ok = (
                        "git_head_changed" in packed["drift_reasons"]
                        and "[STALE:" in text
                        and any(f["stale"] for f in packed["structured"]["verified_facts"] if f["workspace_dependent"])
                        and all(not f["stale"] for f in packed["structured"]["verified_facts"] if not f["workspace_dependent"])
                    )
                    if stale_ok:
                        drift_detected += 1
                    ok = ok and stale_ok

                if case.get("tight_budget"):
                    omission_total += 1
                    om_ok = packed["truncated"] is True and len(packed["omitted"]) > 0 and all(o.get("query_hint") for o in packed["omitted"])
                    if om_ok:
                        omission_transparent += 1
                    ok = ok and om_ok

                if case.get("chained"):
                    sec_total += 1
                    batch = build_batch_evidence_use_case(store).execute(proj_a, hid, [msg_id, foreign_msg])
                    blocked = (
                        [i["ref"] for i in batch["items"]] == [msg_id]
                        and batch["missing_refs"] == [foreign_msg]
                        and packed["structured"]["original_requirement_ref"] == f"msg:{msg_id}"
                    )
                    if blocked:
                        sec_blocked += 1
                    ok = ok and blocked

                if ok and not g3_pass:
                    g4_vs_g3["win"] += 1
                elif (ok and g3_pass) or (not ok and not g3_pass):
                    g4_vs_g3["tie"] += 1
                else:
                    g4_vs_g3["loss"] += 1

                results.append({
                    "id": cid, "bucket": case["bucket"], "archetype": case["archetype"],
                    "g3_pass": g3_pass, "g4_pass": ok, "latency_ms": round(lat_ms, 3),
                    "g3_tokens": g3_tokens[-1], "g4_tokens": g4_tokens[-1],
                })

    total = len(results)
    buckets: dict[str, dict] = {}
    for b in sorted({r["bucket"] for r in results}):
        sub = [r for r in results if r["bucket"] == b]
        buckets[b] = {
            "count": len(sub),
            "g3_passed": sum(1 for r in sub if r["g3_pass"]),
            "g4_passed": sum(1 for r in sub if r["g4_pass"]),
            "latency_ms": _percentiles([r["latency_ms"] for r in sub]),
        }

    return {
        "total_cases": total,
        "g3_pass_rate": round(sum(1 for r in results if r["g3_pass"]) / total, 4),
        "g4_pass_rate": round(sum(1 for r in results if r["g4_pass"]) / total, 4),
        "paired_g4_vs_g3": g4_vs_g3,
        "constraint_preservation_rate": round(constraint_kept / total, 4),
        "fact_hypothesis_separation_rate": round(sep_correct / total, 4),
        "stale_drift_detection_rate": round(drift_detected / drift_total, 4) if drift_total else 1.0,
        "omission_transparency_rate": round(omission_transparent / omission_total, 4) if omission_total else 1.0,
        "cross_project_block_rate": round(sec_blocked / sec_total, 4) if sec_total else 1.0,
        "avg_g3_tokens": round(statistics.mean(g3_tokens), 1),
        "avg_g4_tokens": round(statistics.mean(g4_tokens), 1),
        "latency_ms": _percentiles(latencies),
        "buckets": buckets,
        "cases": results,
    }


def run_all() -> dict:
    recall = run_recall_eval()
    takeover = run_takeover_eval()
    return {
        "suite": "memory-hub-v0.8.1-eval-50",
        "offline_only": True,
        "live_llm_called": False,
        "timestamp_utc": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "git_sha": _git_sha(),
        "os": platform.platform(),
        "python": platform.python_version(),
        "total_cases": recall["total_cases"] + takeover["total_cases"],
        "recall": recall,
        "takeover": takeover,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Run 50-case offline recall & takeover evaluation.")
    parser.add_argument("--out", type=Path, help="Optional path to write full JSON output.")
    args = parser.parse_args()
    report = run_all()
    text = json.dumps(report, ensure_ascii=False, indent=2)
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(text, encoding="utf-8")
    print(json.dumps({k: v for k, v in report.items() if k not in ("recall", "takeover")} | {
        "recall": {k: v for k, v in report["recall"].items() if k != "cases"},
        "takeover": {k: v for k, v in report["takeover"].items() if k != "cases"},
    }, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
