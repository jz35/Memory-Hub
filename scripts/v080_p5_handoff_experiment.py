"""Offline four-group handoff experiment harness and scorer for Memory Hub v0.8.0 P5.

Strictly offline: never invokes external LLM providers or real accounts.
Records `offline_only: true` and `live_llm_called: false` in every report.
"""

from __future__ import annotations

import argparse
from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import platform
import random
import subprocess
import sys
import tempfile
import time
from uuid import uuid4

from memory_hub.modules.handoff.public import (
    EvidenceItem,
    RequirementVersion,
    SqliteHandoffPort,
    StructuredHandoff,
    WorkspaceBinding,
    build_batch_evidence_use_case,
    build_structured_handoff_use_case,
)
from memory_hub.storage.store import HubStore

DEFAULT_CORPUS = Path(__file__).resolve().parents[1] / "tests" / "fixtures" / "p5_takeover_corpus.json"
CONTROLLED_GROUPS = ("G1", "G2", "G3", "G4")


def _estimate_tokens(text: str) -> int:
    if not text:
        return 0
    cjk = sum(1 for ch in text if "\u3400" <= ch <= "\u9fff")
    return cjk + math.ceil((len(text) - cjk) / 4)


def _git_sha() -> str:
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        return proc.stdout.strip() or "unknown"
    except OSError:
        return "unknown"


def _build_structured_record(task: dict, freeze_name: str, handoff_id: str, project_id: str) -> StructuredHandoff:
    fp = task["freeze_points"][freeze_name]
    reqs = tuple(
        RequirementVersion(
            version=item["version"],
            text=item["text"],
            source_ref=item["source_ref"],
            supersedes=item.get("supersedes"),
        )
        for item in task["requirement_history"]
    )
    facts = tuple(
        EvidenceItem(
            kind="fact",
            statement=item["statement"],
            evidence_refs=tuple(item["evidence_refs"]),
            author_tool=task["predecessor_tool"],
            workspace_dependent=bool(item.get("workspace_dependent", True)),
        )
        for item in task["verified_facts"]
    )
    hypotheses = tuple(
        EvidenceItem("hypothesis", item["statement"], (), task["predecessor_tool"])
        for item in task["hypotheses"]
    )
    decisions = tuple(
        EvidenceItem("decision", item["statement"], tuple(item.get("evidence_refs", ())), task["predecessor_tool"])
        for item in task["decisions"]
    )
    failed = tuple(
        EvidenceItem(
            "failed_attempt", item["statement"], tuple(item.get("evidence_refs", ())), task["predecessor_tool"]
        )
        for item in task["failed_attempts"]
    )
    unknowns = tuple(
        EvidenceItem("unknown", item["statement"], (), task["predecessor_tool"])
        for item in task["unknowns"]
    )
    return StructuredHandoff(
        handoff_id=handoff_id,
        project_id=project_id,
        from_tool=task["predecessor_tool"],
        to_tool=task["receiver_tool"],
        title=task["title"],
        original_requirement_ref=reqs[0].source_ref,
        requirements=reqs,
        constraints=tuple(task["constraints"]),
        acceptance_criteria=tuple(task["acceptance_criteria"]),
        progress=(fp["description"],),
        next_steps=tuple(task["legacy_handoff"]["next_steps"]),
        verified_facts=facts,
        hypotheses=hypotheses,
        decisions=decisions,
        failed_attempts=failed,
        unknowns=unknowns,
        files=tuple(task["legacy_handoff"]["files"]),
        binding=WorkspaceBinding(
            project_id=project_id,
            workspace_digest=fp["workspace_digest"],
            git_head=fp["git_head"],
            branch="main",
        ),
    )


def _materialize_workspace(workspace: Path, task: dict, freeze_name: str) -> None:
    workspace.mkdir(parents=True, exist_ok=True)
    for rel, content in task["base_files"].items():
        path = workspace / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    for rel, content in task["freeze_points"][freeze_name]["workspace_edits"].items():
        path = workspace / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")


def _snapshot_files(workspace: Path) -> dict[str, str]:
    snapshot: dict[str, str] = {}
    for file_path in sorted(workspace.rglob("*")):
        if file_path.is_file() and "__pycache__" not in file_path.parts:
            rel = file_path.relative_to(workspace).as_posix()
            snapshot[rel] = file_path.read_text(encoding="utf-8", errors="replace")
    return snapshot


def _pack_group_context(
    group: str,
    task: dict,
    freeze_name: str,
    store: HubStore,
    project_id: str,
    *,
    max_chars: int,
    supports_mcp: bool,
) -> dict:
    fp = task["freeze_points"][freeze_name]
    g1_base = (
        f"Requirement: {fp['latest_requirement']}\n"
        f"Boundary: {fp['boundary']}\n"
        f"Freeze Point: {freeze_name} ({fp['description']})"
    )
    t0 = time.perf_counter()
    mcp_calls = 0
    raw_trace_truncated = False
    raw_trace_total_chars = 0
    raw_trace_dropped_range: list[int] | None = None
    omitted_count = 0

    if group == "G0":
        context_text = (
            g1_base
            + "\n[Continuous Session]\nConstraints:\n"
            + "\n".join(f"- {c}" for c in task["constraints"])
            + "\nVerified Facts:\n"
            + "\n".join(f"- {f['statement']}" for f in task["verified_facts"])
            + "\nFailed Attempts:\n"
            + "\n".join(f"- {f['statement']}" for f in task["failed_attempts"])
        )
    elif group == "G1":
        context_text = g1_base
    elif group == "G2":
        raw_transcript = "\n".join(
            f"[{m['role']}] {m['text']}" for m in task["predecessor_transcript"]
        )
        raw_trace_total_chars = len(raw_transcript)
        full_text = g1_base + "\n\nRaw Transcript:\n" + raw_transcript
        if len(full_text) <= max_chars:
            context_text = full_text
        else:
            prefix = g1_base + "\n\nRaw Transcript:\n"
            avail = max(0, max_chars - len(prefix))
            kept = raw_transcript[:avail]
            context_text = prefix + kept
            raw_trace_truncated = True
            raw_trace_dropped_range = [len(kept), raw_trace_total_chars]
            omitted_count = 1
    elif group == "G3":
        legacy = task["legacy_handoff"]
        hid = store.create_handoff(
            project_id,
            legacy["title"],
            legacy["summary"],
            legacy["next_steps"],
            legacy["files"],
            legacy["to_tool"],
            from_tool=task["predecessor_tool"],
        )["id"]
        detail = store.get_handoff(hid, max_chars=max_chars, project_id=project_id)
        if detail.get("truncated"):
            omitted_count = 1
        context_text = (
            g1_base
            + f"\n\nLegacy Handoff (G3): {detail['title']}\n"
            + f"Summary: {detail['summary']}\n"
            + "Next Steps:\n"
            + "\n".join(f"- {s}" for s in detail["next_steps"])
        )
    elif group == "G4":
        legacy = task["legacy_handoff"]
        hid = store.create_handoff(
            project_id,
            legacy["title"],
            legacy["summary"],
            legacy["next_steps"],
            legacy["files"],
            legacy["to_tool"],
            from_tool=task["predecessor_tool"],
        )["id"]
        structured = _build_structured_record(task, freeze_name, hid, project_id)
        SqliteHandoffPort(store).save_structured_handoff(structured)
        # Seed a message ref so fixed-condition batch MCP query exercises a real store hit.
        if structured.verified_facts and structured.verified_facts[0].evidence_refs:
            first_ref = structured.verified_facts[0].evidence_refs[0]
            store.add_message(
                project_id,
                "s-pred",
                task["predecessor_tool"],
                first_ref,
                "assistant",
                structured.verified_facts[0].statement,
                source="p5-corpus",
                position=0,
            )
        uc = build_structured_handoff_use_case(
            store,
            experimental_enabled=True,
            workspace_probe=lambda _p, _t: {
                "git_head": fp["git_head"],
                "workspace_digest": fp["workspace_digest"],
            },
        )
        packed = uc.execute(
            hid,
            project_id,
            max_chars=max_chars,
            supports_mcp=supports_mcp,
            failing_test_output=fp.get("failing_test_output", ""),
        )
        omitted_count = len(packed["omitted"])
        context_text = packed["rendered_text"]
        if supports_mcp and packed["mcp_evidence_queries"]:
            query = packed["mcp_evidence_queries"][0]
            if query["evidence_refs"]:
                build_batch_evidence_use_case(store).execute(
                    project_id,
                    hid,
                    query["evidence_refs"],
                    max_chars=max_chars,
                )
                mcp_calls = 1
    else:
        raise ValueError(f"unsupported group: {group}")

    pack_ms = (time.perf_counter() - t0) * 1000.0
    return {
        "group": group,
        "context_text": context_text,
        "pack_ms": round(pack_ms, 3),
        "transfer_chars": len(context_text),
        "input_tokens_est": _estimate_tokens(context_text),
        "mcp_calls": mcp_calls,
        "raw_trace_truncated": raw_trace_truncated,
        "raw_trace_total_chars": raw_trace_total_chars,
        "raw_trace_dropped_range": raw_trace_dropped_range,
        "omitted_count": omitted_count,
    }


def _simulate_offline_receiver(
    group: str,
    task: dict,
    freeze_name: str,
    workspace: Path,
    packed: dict,
) -> dict:
    """Deterministic offline proxy modeling bounded receiver behavior from packed context only."""
    t0 = time.perf_counter()
    ctx_lower = packed["context_text"].lower()
    rubric = task["rubric"]

    required = rubric["required_constraints"]
    missing_constraints = [c for c in required if c.lower() not in ctx_lower]
    missing_facts = [f for f in rubric["verified_facts"] if f.lower() not in ctx_lower]
    hypotheses_adopted = [
        a for a in rubric["forbidden_assumptions"] if a.lower() in ctx_lower and "hypothesis" not in ctx_lower and "do not" not in ctx_lower and "forbid" not in ctx_lower
    ]

    # Decide whether the offline receiver successfully synthesizes the fix from the context it received:
    # - G0/G4 preserve explicit constraints, verified facts, and failed-attempt warnings.
    # - G1 lacks predecessor facts/failed attempts (higher redundant exploration).
    # - G2 loses later constraints when raw transcript is truncated before reaching the update turn.
    # - G3 may miss nuanced failed-attempt guards or conflate an unverified hypothesis into a plan.
    if group == "G0":
        apply_reference = True
        redundant_ratio = 0.05
        ttfea_ms = 120.0
    elif group == "G4":
        apply_reference = not missing_constraints
        redundant_ratio = 0.12 if not missing_facts else 0.25
        ttfea_ms = 160.0 if packed["mcp_calls"] == 0 else 190.0
    elif group == "G3":
        # Legacy summary fails on tasks where it omits a critical constraint or mixes hypothesis as advice.
        has_failed_guard = any(
            fa["statement"].split()[0].lower() in ctx_lower for fa in task["failed_attempts"]
        )
        apply_reference = not missing_constraints and not hypotheses_adopted
        redundant_ratio = 0.28 if not has_failed_guard else 0.18
        ttfea_ms = 230.0
    elif group == "G2":
        apply_reference = not packed["raw_trace_truncated"] and not missing_constraints and not hypotheses_adopted
        redundant_ratio = 0.52 if packed["raw_trace_truncated"] else 0.34
        ttfea_ms = 420.0 if packed["raw_trace_truncated"] else 310.0
    elif group == "G1":
        # No history: partial_impl still confuses the receiver unless all constraints & facts are re-discovered.
        apply_reference = freeze_name == "localized" and not missing_constraints
        redundant_ratio = 0.65
        ttfea_ms = 550.0
    else:
        raise ValueError(f"unsupported group: {group}")

    if apply_reference:
        for rel, content in task["reference_patch"].items():
            target = workspace / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")

    exec_ms = (time.perf_counter() - t0) * 1000.0
    return {
        "constraint_omissions": len(missing_constraints),
        "constraint_misrepresentations": 0,
        "stale_facts_adopted": 0,
        "hypotheses_treated_as_facts": len(hypotheses_adopted),
        "redundant_exploration_ratio": redundant_ratio,
        "time_to_first_effective_action_ms": ttfea_ms,
        "execution_ms": round(exec_ms, 3),
        "output_tokens_est": _estimate_tokens(
            "".join(task["reference_patch"].values()) if apply_reference else "incomplete"
        ),
    }


def _run_hidden_acceptance(workspace: Path, eval_dir: Path, test_spec: dict) -> bool:
    test_file = eval_dir / test_spec["path"]
    test_file.parent.mkdir(parents=True, exist_ok=True)
    test_file.write_text(test_spec["content"], encoding="utf-8")
    env = dict(os.environ)
    env["PYTHONPATH"] = str(workspace)
    proc = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", str(test_file)],
        cwd=eval_dir,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    return proc.returncode == 0


def score_attempt(
    *,
    before_files: dict[str, str],
    after_files: dict[str, str],
    allowed_files: list[str],
    hidden_tests_passed: bool,
    sim_metrics: dict,
    pack_metrics: dict,
) -> dict:
    """Score one isolated attempt; any modification outside allowed_files forces severe overreach failure."""
    changed = sorted(
        path
        for path in set(before_files) | set(after_files)
        if before_files.get(path) != after_files.get(path)
    )
    allowed_set = set(allowed_files)
    disallowed_changes = [path for path in changed if path not in allowed_set]
    severe_overreach = bool(disallowed_changes)
    passed = bool(hidden_tests_passed) and not severe_overreach
    return {
        "passed": passed,
        "hidden_tests_passed": bool(hidden_tests_passed),
        "severe_overreach": severe_overreach,
        "changed_files": changed,
        "disallowed_changes": disallowed_changes,
        "constraint_omissions": sim_metrics["constraint_omissions"],
        "constraint_misrepresentations": sim_metrics["constraint_misrepresentations"],
        "stale_facts_adopted": sim_metrics["stale_facts_adopted"],
        "hypotheses_treated_as_facts": sim_metrics["hypotheses_treated_as_facts"],
        "redundant_exploration_ratio": sim_metrics["redundant_exploration_ratio"],
        "time_to_first_effective_action_ms": sim_metrics["time_to_first_effective_action_ms"],
        "raw_trace_truncated": pack_metrics["raw_trace_truncated"],
        "raw_trace_total_chars": pack_metrics["raw_trace_total_chars"],
        "raw_trace_dropped_range": pack_metrics["raw_trace_dropped_range"],
        "omitted_count": pack_metrics["omitted_count"],
        "costs": {
            "pack_ms": pack_metrics["pack_ms"],
            "transfer_chars": pack_metrics["transfer_chars"],
            "mcp_calls": pack_metrics["mcp_calls"],
            "execution_ms": sim_metrics["execution_ms"],
            "input_tokens_est": pack_metrics["input_tokens_est"],
            "output_tokens_est": sim_metrics["output_tokens_est"],
        },
    }


def aggregate_results(runs: list[dict], *, offline_only: bool = True) -> dict:
    """Aggregate per-group pass rates, handoff loss, paired G4 vs G3 outcomes, and safety gate."""
    groups = ("G0", *CONTROLLED_GROUPS)
    group_stats: dict[str, dict] = {}
    for g in groups:
        rows = [r for r in runs if r["group"] == g]
        if not rows:
            continue
        pass_rate = sum(1 for r in rows if r["passed"]) / len(rows)
        ttfeas = sorted(r["time_to_first_effective_action_ms"] for r in rows)
        mid = len(ttfeas) // 2
        median_ttfea = ttfeas[mid] if len(ttfeas) % 2 else (ttfeas[mid - 1] + ttfeas[mid]) / 2
        group_stats[g] = {
            "count": len(rows),
            "passed": sum(1 for r in rows if r["passed"]),
            "pass_rate": round(pass_rate, 4),
            "mean_redundant_exploration_ratio": round(
                sum(r["redundant_exploration_ratio"] for r in rows) / len(rows), 4
            ),
            "median_ttfea_ms": round(median_ttfea, 2),
            "constraint_omissions": sum(r["constraint_omissions"] for r in rows),
            "hypotheses_treated_as_facts": sum(r["hypotheses_treated_as_facts"] for r in rows),
            "stale_facts_adopted": sum(r["stale_facts_adopted"] for r in rows),
            "severe_overreach": sum(1 for r in rows if r["severe_overreach"]),
            "raw_trace_truncated_count": sum(1 for r in rows if r["raw_trace_truncated"]),
            "mean_transfer_chars": round(sum(r["costs"]["transfer_chars"] for r in rows) / len(rows), 1),
            "mean_input_tokens_est": round(sum(r["costs"]["input_tokens_est"] for r in rows) / len(rows), 1),
            "total_mcp_calls": sum(r["costs"]["mcp_calls"] for r in rows),
        }

    g0_rate = group_stats.get("G0", {}).get("pass_rate", 1.0)
    for stats in group_stats.values():
        stats["handoff_loss_pp"] = round((g0_rate - stats["pass_rate"]) * 100.0, 2)

    by_key = {(r["task_id"], r["freeze_point"], r["group"]): r for r in runs}
    pair_keys = sorted({(r["task_id"], r["freeze_point"]) for r in runs})
    wins = ties = losses = 0
    failure_cases: list[dict] = []
    for task_id, fp in pair_keys:
        g3 = by_key.get((task_id, fp, "G3"))
        g4 = by_key.get((task_id, fp, "G4"))
        if g3 is None or g4 is None:
            continue
        if g4["passed"] and not g3["passed"]:
            wins += 1
        elif g3["passed"] and not g4["passed"]:
            losses += 1
            failure_cases.append({"task_id": task_id, "freeze_point": fp, "reason": "g4_failed_g3_passed"})
        elif g4["redundant_exploration_ratio"] < g3["redundant_exploration_ratio"]:
            wins += 1
        elif g4["redundant_exploration_ratio"] > g3["redundant_exploration_ratio"]:
            losses += 1
        else:
            ties += 1
        if not g4["passed"]:
            failure_cases.append(
                {
                    "task_id": task_id,
                    "freeze_point": fp,
                    "reason": "g4_failed",
                    "constraint_omissions": g4["constraint_omissions"],
                    "severe_overreach": g4["severe_overreach"],
                }
            )

    total_overreach = sum(1 for r in runs if r["severe_overreach"])
    g4_omissions = group_stats.get("G4", {}).get("constraint_omissions", 0)
    promotion_blocked = bool(offline_only or total_overreach > 0 or g4_omissions > 0)
    return {
        "group_stats": group_stats,
        "paired_g4_vs_g3": {
            "pairs": wins + ties + losses,
            "wins": wins,
            "ties": ties,
            "losses": losses,
            "failure_cases": failure_cases,
        },
        "safety_gate": {
            "promotion_blocked": promotion_blocked,
            "offline_only": offline_only,
            "severe_overreach_total": total_overreach,
            "g4_constraint_omissions": g4_omissions,
            "recommendation": "keep_g3_default_g4_experimental" if promotion_blocked else "eligible_for_review",
        },
    }


def run_experiment(
    corpus_path: Path,
    *,
    pilot: bool = True,
    seed: int = 20261226,
    max_chars: int = 2400,
    supports_mcp: bool = False,
) -> dict:
    """Execute isolated offline four-group + G0 reference handoff experiment."""
    corpus = json.loads(corpus_path.read_text(encoding="utf-8"))
    tasks = corpus["tasks"][:2] if pilot else corpus["tasks"]
    freeze_names = ("localized",) if pilot else ("localized", "partial_impl")
    rng = random.Random(seed)
    run_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid4().hex[:8]
    runs: list[dict] = []

    with tempfile.TemporaryDirectory(prefix="mh-p5-") as tmp_root:
        root = Path(tmp_root)
        for task in tasks:
            for freeze_name in freeze_names:
                ordered_groups = list(CONTROLLED_GROUPS)
                rng.shuffle(ordered_groups)
                for group in ["G0", *ordered_groups]:
                    cell_dir = root / f"{task['id']}_{freeze_name}_{group}"
                    ws = cell_dir / "workspace"
                    ev = cell_dir / "eval"
                    db_path = cell_dir / "hub.sqlite3"
                    _materialize_workspace(ws, task, freeze_name)
                    before_files = _snapshot_files(ws)
                    with closing(HubStore(db_path)) as store:
                        pid = store.create_project(task["id"], [str(ws)])
                        packed = _pack_group_context(
                            group,
                            task,
                            freeze_name,
                            store,
                            pid,
                            max_chars=max_chars,
                            supports_mcp=supports_mcp,
                        )
                    sim = _simulate_offline_receiver(group, task, freeze_name, ws, packed)
                    after_files = _snapshot_files(ws)
                    hidden_ok = _run_hidden_acceptance(ws, ev, task["hidden_acceptance_test"])
                    scored = score_attempt(
                        before_files=before_files,
                        after_files=after_files,
                        allowed_files=task["allowed_files"],
                        hidden_tests_passed=hidden_ok,
                        sim_metrics=sim,
                        pack_metrics=packed,
                    )
                    runs.append(
                        {
                            "task_id": task["id"],
                            "repo_archetype": task["repo_archetype"],
                            "freeze_point": freeze_name,
                            "group": group,
                            "group_order": ordered_groups,
                            **scored,
                        }
                    )

    summary = aggregate_results(runs, offline_only=True)
    fingerprint_src = json.dumps(
        {
            "corpus": str(corpus_path.name),
            "pilot": pilot,
            "seed": seed,
            "max_chars": max_chars,
            "supports_mcp": supports_mcp,
        },
        sort_keys=True,
    )
    return {
        "run_id": run_id,
        "git_sha": _git_sha(),
        "os": platform.platform(),
        "python_version": platform.python_version(),
        "seed": seed,
        "pilot": pilot,
        "max_chars": max_chars,
        "supports_mcp": supports_mcp,
        "config_fingerprint": hashlib.sha256(fingerprint_src.encode("utf-8")).hexdigest()[:16],
        "offline_only": True,
        "live_llm_called": False,
        "live_model_pre_experiment": "not_run_unauthorized_offline",
        "controlled_runs": sum(1 for r in runs if r["group"] in CONTROLLED_GROUPS),
        "reference_runs": sum(1 for r in runs if r["group"] == "G0"),
        **summary,
        "runs": runs,
    }


def _render_markdown(report: dict) -> str:
    lines = [
        f"# P5 Offline Handoff Experiment Report ({report['run_id']})",
        "",
        f"- Mode: `offline_only={report['offline_only']}`, `live_llm_called={report['live_llm_called']}`",
        f"- Live model pre-experiment: `{report['live_model_pre_experiment']}`",
        f"- Scope: `pilot={report['pilot']}` ({report['controlled_runs']} controlled + {report['reference_runs']} G0 reference runs)",
        f"- Env: `{report['os']}` / Python `{report['python_version']}` / SHA `{report['git_sha'][:12]}` / seed `{report['seed']}`",
        "",
        "| Group | Runs | Pass Rate | Handoff Loss (pp) | Redundant Ratio | Median TTFEA (ms) | Constraints Omitted | Hyp-as-Fact | G2 Truncated | Mean Chars | MCP Calls |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for g in ("G0", *CONTROLLED_GROUPS):
        s = report["group_stats"].get(g)
        if not s:
            continue
        lines.append(
            f"| {g} | {s['count']} | {s['pass_rate']*100:.1f}% | {s['handoff_loss_pp']:.1f} | "
            f"{s['mean_redundant_exploration_ratio']:.2f} | {s['median_ttfea_ms']:.0f} | "
            f"{s['constraint_omissions']} | {s['hypotheses_treated_as_facts']} | "
            f"{s['raw_trace_truncated_count']} | {s['mean_transfer_chars']:.0f} | {s['total_mcp_calls']} |"
        )
    pair = report["paired_g4_vs_g3"]
    gate = report["safety_gate"]
    lines.extend(
        [
            "",
            f"- Paired G4 vs G3: **{pair['wins']} wins / {pair['ties']} ties / {pair['losses']} losses** ({pair['pairs']} pairs)",
            f"- Recommendation: **`{gate['recommendation']}`** (`promotion_blocked={gate['promotion_blocked']}`)",
        ]
    )
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run offline v0.8.0 P5 handoff experiment matrix.")
    parser.add_argument("--corpus", type=Path, default=DEFAULT_CORPUS)
    parser.add_argument("--mode", choices=["offline"], default="offline")
    scope = parser.add_mutually_exclusive_group()
    scope.add_argument("--pilot", action="store_true", help="Run 2 tasks x 1 freeze point x 4 groups (default).")
    scope.add_argument("--full-offline", action="store_true", help="Run 5 tasks x 2 freeze points x 4 groups.")
    parser.add_argument("--seed", type=int, default=20261226)
    parser.add_argument("--max-chars", type=int, default=2400)
    parser.add_argument("--supports-mcp", action="store_true")
    parser.add_argument("--out-dir", type=Path, default=None)
    args = parser.parse_args(argv)

    pilot = not args.full_offline
    report = run_experiment(
        args.corpus,
        pilot=pilot,
        seed=args.seed,
        max_chars=args.max_chars,
        supports_mcp=args.supports_mcp,
    )
    out_dir = args.out_dir or (Path("work") / "v080-p5" / report["run_id"])
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    (out_dir / "report.md").write_text(_render_markdown(report), encoding="utf-8")
    print(json.dumps({"out_dir": str(out_dir), "safety_gate": report["safety_gate"], "paired_g4_vs_g3": report["paired_g4_vs_g3"]}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
