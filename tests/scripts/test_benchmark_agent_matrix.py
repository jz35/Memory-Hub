from scripts.benchmark_agent_matrix import run, summary


def test_gate_rejects_incomplete_workers():
    rows = []

    def invoke(a, b):
        return dict(lead=a, worker=b, verified=a == "a", state="completed")

    assert not run([("a", "b"), ("b", "a")], 30, invoke, rows.append)
    assert len(rows) == 2 and all(r["phase"] == "probe" for r in rows)


def test_quantiles_exclude_failed_and_interrupted_results():
    rows = [
        dict(
            lead="a",
            worker="b",
            verified=True,
            state="completed",
            lead_s=i,
            execution_s=i,
            total_s=i,
            elapsed_s=i,
        )
        for i in range(1, 21)
    ]
    assert summary(rows[:19])["a->b"]["elapsed_s"]["p95"] is None
    rows.append(dict(lead="a", worker="b", verified=False))
    result = summary(rows)["a->b"]
    assert result["elapsed_s"] == dict(p50=10.5, p95=19)
    assert (result["attempts"], result["passed"], result["failed"]) == (21, 20, 1)
