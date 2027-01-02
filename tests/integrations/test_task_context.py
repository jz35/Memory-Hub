"""Unit tests for delegation handoff context capture and snapshot drift detection."""

from __future__ import annotations

from pathlib import Path
import subprocess

import pytest

from memory_hub.integrations import task_context


def _git_cmd(cwd: Path, *args: str) -> None:
    subprocess.run(
        ["git", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        env={
            "PATH": subprocess.os.environ.get("PATH", ""),
            "SYSTEMROOT": subprocess.os.environ.get("SYSTEMROOT", ""),
            "HOME": str(cwd),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": subprocess.os.devnull,
        },
    )


def _init_repo(root: Path) -> None:
    _git_cmd(root, "init", "-b", "main")
    _git_cmd(root, "config", "user.name", "Tester")
    _git_cmd(root, "config", "user.email", "tester@example.invalid")


def _handoff(files: list[str]) -> dict:
    return {
        "id": "h-1",
        "project_id": "p-1",
        "title": "Demo handoff",
        "summary": "Verify context capture",
        "next_steps": ["Run tests"],
        "topic_id": "t-1",
        "source_session_id": "codex:s-1",
        "files": files,
        "extra_ignored": "secret",
    }


def test_capture_non_git_directory_and_snapshot_matches(tmp_path):
    root = tmp_path.resolve()
    (root / "notes.md").write_text("evidence note\n", encoding="utf-8")
    (root / "AGENTS.md").write_text("rule text\n", encoding="utf-8")
    skill_dir = root / ".agents" / "skills" / "demo"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text("---\nname: demo\ndescription: ok\n---\nbody\n", encoding="utf-8")

    handoff = _handoff(["notes.md", "AGENTS.md", ".agents/skills/demo/SKILL.md"])
    ctx = task_context.capture_task_context(handoff, root)

    assert ctx["snapshot"]["git"] is None
    assert set(ctx["snapshot"]["files"]) == {"notes.md", "AGENTS.md", ".agents/skills/demo/SKILL.md"}
    assert ctx["snapshot"]["files"]["notes.md"]["kind"] == "evidence"
    assert ctx["snapshot"]["files"]["AGENTS.md"]["kind"] == "rule"
    assert ctx["snapshot"]["files"][".agents/skills/demo/SKILL.md"]["kind"] == "skill"
    assert "extra_ignored" not in ctx["handoff"]
    assert ctx["handoff"]["id"] == "h-1"
    assert task_context.snapshot_matches(handoff, root, ctx["snapshot_id"]) is True

    (root / "notes.md").write_text("changed note\n", encoding="utf-8")
    assert task_context.snapshot_matches(handoff, root, ctx["snapshot_id"]) is False

    (root / "notes.md").unlink()
    assert task_context.snapshot_matches(handoff, root, ctx["snapshot_id"]) is None


def test_capture_git_repo_tracks_head_index_worktree_and_deleted_evidence(tmp_path):
    repo = (tmp_path / "repo").resolve()
    sub = repo / "pkg"
    sub.mkdir(parents=True)
    _init_repo(repo)
    (sub / "a.txt").write_text("v1\n", encoding="utf-8", newline="\n")
    (sub / "gone.txt").write_text("kept in git\n", encoding="utf-8", newline="\n")
    rule_dir = sub / ".cursor" / "rules"
    rule_dir.mkdir(parents=True)
    (rule_dir / "guide.md").write_text("cursor rule\n", encoding="utf-8", newline="\n")
    _git_cmd(repo, "add", ".")
    _git_cmd(repo, "commit", "-m", "init")

    (sub / "a.txt").write_text("v2\n", encoding="utf-8", newline="\n")
    _git_cmd(repo, "add", "pkg/a.txt")
    (sub / "a.txt").write_text("v3\n", encoding="utf-8", newline="\n")
    (sub / "gone.txt").unlink()

    handoff = _handoff(["a.txt", "gone.txt", ".cursor/rules/guide.md"])
    ctx = task_context.capture_task_context(handoff, sub)
    snap = ctx["snapshot"]
    assert snap["git"]["branch"] == "main"
    assert snap["git"]["project_prefix"] == "pkg"
    assert snap["git"]["head"]

    a_entry = snap["files"]["a.txt"]
    assert snap["contents"][a_entry["head"]["content"]] == "v1\n"
    assert snap["contents"][a_entry["index"]["content"]] == "v2\n"
    assert snap["contents"][a_entry["worktree"]] == "v3\n"
    assert snap["files"]["gone.txt"]["worktree"] is None
    assert snap["contents"][snap["files"]["gone.txt"]["head"]["content"]] == "kept in git\n"
    assert snap["files"][".cursor/rules/guide.md"]["kind"] == "rule"
    assert task_context.snapshot_matches(handoff, sub, ctx["snapshot_id"]) is True


def test_capture_rejects_escape_git_metadata_missing_binary_oversize_and_tool_skills(tmp_path, monkeypatch):
    root = tmp_path.resolve()
    (root / "ok.txt").write_text("ok\n", encoding="utf-8")

    with pytest.raises(ValueError, match="inside the selected project"):
        task_context.capture_task_context(_handoff(["../escape.txt"]), root)

    with pytest.raises(ValueError, match="inside the selected project"):
        task_context.capture_task_context(_handoff([".git/config"]), root)

    with pytest.raises(ValueError, match="unavailable"):
        task_context.capture_task_context(_handoff(["AGENTS.md"]), root)

    (root / "bin.dat").write_bytes(b"abc\x00def")
    with pytest.raises(ValueError, match="UTF-8"):
        task_context.capture_task_context(_handoff(["bin.dat"]), root)

    (root / "big.txt").write_text("x" * (task_context._BUDGET + 10), encoding="utf-8")
    with pytest.raises(ValueError, match="80 KB"):
        task_context.capture_task_context(_handoff(["big.txt"]), root)

    skill_dir = root / ".claude" / "skills" / "bad"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text("---\nname: bad\nallowed-tools: Bash\n---\nbody\n", encoding="utf-8")
    with pytest.raises(ValueError, match="no configured tools"):
        task_context.capture_task_context(_handoff([".claude/skills/bad/SKILL.md"]), root)

    calls = {"n": 0}
    real_capture = task_context._capture

    def _mutate(r, h):
        calls["n"] += 1
        snap = real_capture(r, h)
        if calls["n"] == 2:
            snap["contents"]["extra"] = "changed"
        return snap

    monkeypatch.setattr(task_context, "_capture", _mutate)
    with pytest.raises(ValueError, match="changed during capture"):
        task_context.capture_task_context(_handoff(["ok.txt"]), root)
