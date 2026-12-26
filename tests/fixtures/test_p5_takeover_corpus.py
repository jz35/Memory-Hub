"""Validate the P5 5-task x 2-freeze-point frozen takeover corpus."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

CORPUS_PATH = Path(__file__).resolve().parent / "p5_takeover_corpus.json"


def _load_corpus() -> dict:
    return json.loads(CORPUS_PATH.read_text(encoding="utf-8"))


def _run_hidden_test(workspace: Path, eval_dir: Path, test_spec: dict) -> int:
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
    )
    return proc.returncode


def test_corpus_structure_and_archetype_coverage():
    corpus = _load_corpus()
    assert corpus["synthetic"] is True
    assert corpus["offline_only"] is True
    tasks = corpus["tasks"]
    assert len(tasks) == 5
    archetypes = {t["repo_archetype"] for t in tasks}
    assert len(archetypes) >= 2
    assert any(t["external_project_inspired"] for t in tasks)
    for task in tasks:
        assert set(task["freeze_points"].keys()) == {"localized", "partial_impl"}
        assert task["allowed_files"]
        assert task["hidden_acceptance_test"]["path"] not in task["base_files"]


@pytest.mark.parametrize("task_index", range(5))
def test_every_task_fails_both_freeze_points_and_passes_reference_patch(tmp_path, task_index):
    task = _load_corpus()["tasks"][task_index]
    hidden = task["hidden_acceptance_test"]

    for freeze_name in ("localized", "partial_impl"):
        ws = tmp_path / f"{task['id']}_{freeze_name}_ws"
        ev = tmp_path / f"{task['id']}_{freeze_name}_eval"
        ws.mkdir(parents=True)
        for rel, content in task["base_files"].items():
            target = ws / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
        for rel, content in task["freeze_points"][freeze_name]["workspace_edits"].items():
            target = ws / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")

        # Hidden acceptance test and reference patch must never reside in receiver workspace.
        assert not (ws / hidden["path"]).exists()
        assert not (ws / "tests_hidden").exists()
        assert _run_hidden_test(ws, ev, hidden) != 0

    # Applying reference_patch must pass hidden acceptance tests.
    ref_ws = tmp_path / f"{task['id']}_ref_ws"
    ref_ev = tmp_path / f"{task['id']}_ref_eval"
    ref_ws.mkdir(parents=True)
    for rel, content in task["base_files"].items():
        target = ref_ws / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    for rel, content in task["reference_patch"].items():
        target = ref_ws / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    assert _run_hidden_test(ref_ws, ref_ev, hidden) == 0
