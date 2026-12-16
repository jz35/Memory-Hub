"""Capture the selected handoff evidence before launching a delegated agent."""

import hashlib
import json
import os
import subprocess
from pathlib import Path


_BUDGET = 80_000


def _git(root, *args, missing=(), non_repository=False):
    env = {key: value for key, value in os.environ.items() if not key.upper().startswith("GIT_")}
    env["GIT_OPTIONAL_LOCKS"] = "0"
    env["GIT_NO_LAZY_FETCH"] = "1"
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["LC_ALL"] = "C"
    try:
        result = subprocess.run(
            ["git", "--literal-pathspecs", "-C", str(root), *args],
            capture_output=True, timeout=10, env=env,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ValueError("could not inspect Git for this delegation") from exc
    if (result.returncode in missing
            or (non_repository and result.returncode == 128 and b"not a git repository" in result.stderr)):
        return None
    if result.returncode:
        raise ValueError(f"Git could not capture delegation context ({args[0]})")
    return result.stdout


def _checkout(root):
    top = _git(root, "rev-parse", "--show-toplevel", non_repository=True)
    if top is None:
        return None
    prefix = root.relative_to(Path(os.fsdecode(top.rstrip(b"\r\n"))).resolve()).as_posix()
    head = _git(root, "rev-parse", "--verify", "HEAD", missing=(128,))
    branch = _git(root, "symbolic-ref", "--quiet", "--short", "HEAD", missing=(1,))
    return {
        "project_prefix": "" if prefix == "." else prefix,
        "head": head.decode("ascii").strip() if head else None,
        "branch": os.fsdecode(branch.rstrip(b"\r\n")) if branch else None,
    }


def _paths(handoff, root):
    files = {}
    for name in handoff["files"]:
        candidate = Path(os.path.abspath(root / name))
        if (not candidate.is_relative_to(root) or candidate.resolve() != candidate or candidate == root
                or any(part.casefold() == ".git" for part in candidate.relative_to(root).parts)):
            raise ValueError("handoff files must be inside the selected project and cannot be links or Git metadata")
        key = candidate.relative_to(root).as_posix()
        parts = candidate.relative_to(root).parts
        if parts[0] in {".agents", ".cursor", ".claude"} and len(parts) == 4 and parts[1] == "skills" and parts[3] == "SKILL.md":
            files[key] = "skill"
        elif candidate.name in {"AGENTS.md", "CLAUDE.md"} or parts[:2] == (".cursor", "rules"):
            files[key] = "rule"
        else:
            files[key] = "evidence"
    return files


def _git_entries(root, checkout, name):
    if checkout is None:
        return None, None
    index = _git(root, "ls-files", "--stage", "-z", "--", name)
    head = b""
    if checkout["head"]:
        path = "/".join(filter(None, (checkout["project_prefix"], name)))
        head = _git(root, "ls-tree", "-z", "--full-tree", checkout["head"], "--", path)
    entries = []
    for version, is_head in ((head, True), (index, False)):
        records = version.rstrip(b"\0").split(b"\0") if version else []
        if len(records) > 1:
            raise ValueError(f"cannot capture a conflicted or non-file Git path: {name}")
        if not records:
            entries.append(None)
            continue
        metadata, _ = records[0].split(b"\t", 1)
        mode, second, third = metadata.decode("ascii").split()
        if not is_head and third != "0":
            raise ValueError(f"cannot capture a conflicted Git path: {name}")
        if mode not in {"100644", "100755"}:
            raise ValueError(f"cannot capture a non-regular Git file: {name}")
        entries.append({"mode": mode, "oid": third if is_head else second})
    return tuple(entries)


def _digest(data):
    return hashlib.sha256(data).hexdigest()


def _capture(root, handoff):
    checkout = _checkout(root)
    files = _paths(handoff, root)
    blobs = {}
    remaining = _BUDGET

    def save(data, name):
        nonlocal remaining
        key = _digest(data)
        if key not in blobs:
            if len(data) > remaining:
                raise ValueError("selected source, Git versions and rules exceed the 80 KB delegation limit")
            if b"\0" in data:
                raise ValueError(f"delegation requires UTF-8 text: {name}")
            try:
                blobs[key] = data.decode("utf-8-sig")
            except UnicodeError as exc:
                raise ValueError(f"delegation requires UTF-8 text: {name}") from exc
            remaining -= len(data)
        return key

    versions = {}
    git_blobs = {}
    for name, kind in sorted(files.items()):
        path = root / name
        head, index = _git_entries(root, checkout, name)
        worktree = None
        if path.is_file():
            with path.open("rb") as stream:
                worktree = save(stream.read(_BUDGET + 1), name)
        elif path.exists() or (kind != "evidence" or not (head or index)):
            raise ValueError(f"selected {kind} file is unavailable: {name}")
        for entry in (head, index):
            if entry is not None:
                oid = entry["oid"]
                if oid not in git_blobs:
                    if int(_git(root, "cat-file", "-s", oid)) > _BUDGET:
                        raise ValueError(f"Git version exceeds the 80 KB delegation limit: {name}")
                    git_blobs[oid] = save(_git(root, "cat-file", "blob", oid), name)
                entry["content"] = git_blobs[oid]
        if kind == "skill":
            # This runner supplies instructions and text. It does not install skill dependencies.
            lines = blobs[worktree].splitlines()
            if lines[:1] == ["---"]:
                end = next((i for i, line in enumerate(lines[1:], 1) if line == "---"), 0)
                declarations = {line.partition(":")[0].strip() for line in lines[1:end]}
                if declarations & {"allowed-tools", "required-tools"}:
                    raise ValueError(f"delegated CLI has no configured tools for skill: {name}")
        versions[name] = {"kind": kind, "head": head, "index": index, "worktree": worktree}
    return {"git": checkout, "files": versions, "contents": blobs}


def _identifier(snapshot):
    return _digest(json.dumps(snapshot, ensure_ascii=True, sort_keys=True).encode("ascii"))


def capture_task_context(handoff, root):
    snapshot = _capture(root, handoff)
    identifier = _identifier(snapshot)
    if _identifier(_capture(root, handoff)) != identifier:
        raise ValueError("selected project files or Git state changed during capture; retry the handoff")
    return {
        "snapshot_id": identifier,
        "snapshot": snapshot,
        "handoff": {key: handoff.get(key) for key in (
            "id", "project_id", "title", "summary", "next_steps", "topic_id", "source_session_id",
        )},
    }


def snapshot_matches(handoff, root, identifier):
    try:
        return _identifier(_capture(root, handoff)) == identifier
    except (OSError, ValueError):
        return None
