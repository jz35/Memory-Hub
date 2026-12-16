"""Run real CLI pairs sequentially; skip the load phase unless all probes pass."""

import argparse
from concurrent.futures import ProcessPoolExecutor
from itertools import permutations
import json
import logging
from math import ceil
from pathlib import Path
from statistics import median


def summary(rows):
    result = {}
    for pair in sorted({(r["lead"], r["worker"]) for r in rows}):
        selected = [r for r in rows if (r["lead"], r["worker"]) == pair]
        passed = [r for r in selected if r["verified"] and r.get("state") == "completed"]
        stats = dict(attempts=len(selected), passed=len(passed), failed=len(selected) - len(passed))
        for field in ("lead_s", "execution_s", "total_s", "elapsed_s"):
            samples = sorted(r[field] for r in passed)
            if samples:
                stats[field] = dict(
                    p50=round(median(samples), 3),
                    p95=samples[ceil(0.95 * len(samples)) - 1] if len(samples) >= 20 else None,
                )
        result["->".join(pair)] = stats
    return result


def real_case(pair):
    from live_agent_matrix import run_case
    logging.disable(logging.CRITICAL)
    return run_case(*pair)


def run(pairs, repeats, invoke, save, pool=None):
    failures = dict.fromkeys(pairs, 0)
    for i in range(repeats + 1):
        order = pairs[i % len(pairs) :] + pairs[: i % len(pairs)]
        outputs = pool.map(real_case, order) if pool else (invoke(*pair) for pair in order)
        for pair, row in zip(order, outputs, strict=True):
            row.update(round=i, phase="probe" if not i else "sample")
            save(row)
            ok = row["verified"] and row.get("state") == "completed"
            failures[pair] = 0 if ok else failures[pair] + 1
        if max(failures.values()) >= 3:
            return False
        if not i and any(failures.values()):
            return False
    return True


if __name__ == "__main__":
    from live_agent_matrix import run_case

    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--agents", nargs="+", choices=["codex", "cursor", "claude"], default=["codex", "cursor", "claude"]
    )
    parser.add_argument("--rounds", type=int, default=30)
    parser.add_argument("--parallel", type=int, choices=range(1, 5), default=1)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if len(set(args.agents)) != len(args.agents) or len(args.agents) < 2 or args.rounds < 0:
        parser.error("Specify two or three distinct agents and a nonnegative round count")
    logging.disable(logging.CRITICAL)
    Path("work").mkdir(exist_ok=True)
    results = []
    with args.output.open("x", encoding="utf8") as output:

        def save(row):
            print(json.dumps(row), file=output, flush=True)
            if row["phase"] == "sample":
                results.append(row)

        with ProcessPoolExecutor(max_workers=args.parallel) as pool:
            complete = run(list(permutations(args.agents, 2)), args.rounds, run_case, save, pool)
    print(json.dumps(dict(complete=complete, results=summary(results))))
    raise SystemExit(0 if complete else 1)
