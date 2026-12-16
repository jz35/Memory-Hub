import asyncio
from contextlib import closing
import os
from pathlib import Path
import subprocess
import sys

import pytest

from memory_hub.collaboration_models import ExecutionPolicy, LeadRef, ReviewDecision, RunResult, TaskSpec
from memory_hub.config import HubConfig, InstanceLock
from memory_hub.integrations.collaboration_policy import digest, rules_digest
from memory_hub.integrations.collaboration_loop import CollaborationLoop
from memory_hub.integrations.collaboration_worker import CollaborationWorker
from memory_hub.integrations.notifications import NotificationService
from memory_hub.integrations.process_control import process_identity
from memory_hub.integrations.task_workspace import TaskWorkspaceManager
from memory_hub.integrations.worker_runner import RunnerRegistry
from memory_hub.integrations.workspace_integration import WorkspaceIntegration
from memory_hub.integrations.workspace_recovery import WorkspaceRecovery
from memory_hub.storage.store import HubStore
from tests.integrations.test_task_workspace import git
from tests.storage.test_collaboration import approved, grant

INTERRUPTED = 37
ORIGINAL = b"value = 1\n"
REVIEWED = b"value = 2\n"
FILES = ("source.py", "second.py")
VALIDATION = "语法检查通过"
FEEDBACK = "结果已核对"
INTEGRATION_BOUNDARIES = {
    "integration-plan": "planned",
    "integration-partial": "written",
    "integration": "applied",
}


class FileReceiver:
    def __init__(self, path, phase):
        self.path = path
        self.phase = phase

    def deliver(self, target, marker, message):
        assert target["id"] == "fixture-thread"
        if self.phase == "delivery-before-send":
            interrupt()
        with self.path.open("a", encoding="utf-8") as stream:
            stream.write(marker + "\n")
            stream.flush()
            os.fsync(stream.fileno())
        if self.phase == "delivery":
            interrupt()
        return "acknowledged"


def interrupt():
    os._exit(INTERRUPTED)


def record_run(tasks, project, key, epoch, code_digest):
    attempt = tasks.start_attempt(project, key, "initial", 1, epoch)
    result = RunResult(0, False, "success", code_digest, 1, True)
    return tasks.finish_attempt(project, attempt["id"], result, 1)


def review_decision(task, verdict):
    return ReviewDecision(
        task["attempt_id"],
        task["revision"],
        task["code_digest"],
        verdict,
        "已核对验证记录",
        (task["evidence_refs"]["test"],),
        "fixture-review",
    )


def prepare_review(worker, workspace, project, key):
    code_digest = "fixture-result"
    if workspace is not None:
        for name in FILES:
            (workspace.path / name).write_bytes(REVIEWED)
        code_digest = worker.manager.collect_task_diff(workspace).code_digest
    tasks = worker.c
    task = record_run(tasks, project, key, worker.epoch, code_digest)
    tasks.artifact(project, key, task["attempt_id"], "test", VALIDATION)
    return tasks.task_detail(project, key)


def interrupt_in_feedback(worker, project, key, task, phase):
    loop = CollaborationLoop(worker)
    with worker.c.store.transaction():
        completed = loop._confirm(
            project, key, None, task["code_digest"], FEEDBACK, task["state_version"], None
        )
        assert completed["state"] == "completed"
        if phase == "feedback-uncommitted":
            interrupt()
    interrupt()


async def restart(worker, notifications):
    await worker.start()
    try:
        await worker.tick()
        await worker.drain()
        notifications.scan()
    finally:
        await worker.stop()


def run_process(phase, data, project, key, process_id):
    config = HubConfig.load(data)
    history = data / "received.txt"
    notices = data / "local-notices.txt"

    def record_local_notice(message):
        with notices.open("a", encoding="utf-8") as stream:
            stream.write(message + "\n")

    def at_boundary(point):
        if point == INTEGRATION_BOUNDARIES.get(phase) or (phase, point) == ("capture", "captured"):
            interrupt()

    with InstanceLock(data), closing(HubStore(config.db_path)) as hub:
        tasks = hub.collaboration
        manager = TaskWorkspaceManager(tasks, data / "worktrees", fault=at_boundary)
        worker = CollaborationWorker(hub, manager, RunnerRegistry())
        receiver = FileReceiver(history, phase)
        notifications = NotificationService(tasks, send=record_local_notice, delivery=receiver)
        if phase == "restart":
            asyncio.run(restart(worker, notifications))
            return

        row = tasks.get_task(project, key)
        if phase == "queue":
            assert row["state"] in {"proposed", "authorized"}
            interrupt()
        assert worker._claim(row) is not None
        if phase == "claim":
            os._exit(INTERRUPTED)
        if phase == "execution":
            workspace = manager.create_workspace(project, key)
            attempt = tasks.begin_execution(project, key, worker.epoch, 1, workspace.id)
            identity = process_identity(process_id)
            assert identity is not None
            tasks.record_process(project, key, attempt["id"], process_id, identity)
            tasks.heartbeat(attempt["id"], 3)
            interrupt()
        if phase in {"delivery", "delivery-before-send", "delivery-acknowledged"}:
            record_run(tasks, project, key, worker.epoch, "fixture-result")
            notifications.scan()
            if phase == "delivery-acknowledged":
                interrupt()
            raise AssertionError("delivery receiver did not interrupt the process")

        workspace = None if row["readonly"] else manager.create_workspace(project, key)
        if phase == "workspace":
            interrupt()
        assert phase != "capture", "capture did not reach the interruption point"
        task = prepare_review(worker, workspace, project, key)
        if phase == "review-pending":
            interrupt()
        verdict = "changes_requested" if phase == "review-rework" else "approved"
        reviewed = tasks.record_review(project, key, review_decision(task, verdict), task["state_version"])
        if phase in {"review-approved", "review-rework"}:
            interrupt()
        if phase in {"feedback-uncommitted", "feedback-committed"}:
            interrupt_in_feedback(worker, project, key, reviewed, phase)
        assert phase in INTEGRATION_BOUNDARIES and workspace is not None
        WorkspaceIntegration(manager).apply_integration(workspace, ["syntax"])
        raise AssertionError("integration did not reach the interruption point")


@pytest.fixture
def environment(tmp_path):
    root = tmp_path / "checkout"
    root.mkdir()
    git(root, "init", "-q", "-b", "main")
    for name in FILES:
        (root / name).write_bytes(ORIGINAL)
    git(root, "add", *FILES)
    git(root, "commit", "-qm", "fixture")
    return HubConfig.initialize(tmp_path / "hub"), root


def prepare_task(config, root, readonly, *, authorize=True):
    paths = FILES
    commands = () if readonly else ("syntax",)
    argv = () if readonly else (("syntax", (sys.executable, "-I", "-S", "-m", "py_compile", "source.py")),)
    policy = ExecutionPolicy(
        str(root),
        ("fixture",),
        "local",
        "offline",
        paths,
        commands,
        rules_digest(root, paths),
        command_argv=argv,
    )
    spec = TaskSpec(
        "fixture",
        "fixture",
        "fixture",
        paths,
        commands,
        LeadRef("codex", "fixture-host", "fixture-thread"),
        1,
        readonly=readonly,
    )
    with closing(HubStore(config.db_path)) as hub:
        tasks = hub.collaboration
        project = hub.create_project("fixture", [str(root)])
        tasks.configure_project(project, policy, grant(project, "configure", 0, digest(policy)), 0)
        task = approved(tasks, project, spec) if authorize else tasks.create_task(project, spec, "proposal")
        return project, task["id"]


def run(phase, config, project, key, expected, process_id=0):
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "tests.integrations.test_collaboration_recovery",
            phase,
            str(config.data_dir),
            project,
            key,
            str(process_id),
        ],
        cwd=Path(__file__).resolve().parents[2],
        capture_output=True,
        timeout=60,
    )
    assert result.returncode == expected, result.stderr.decode("utf-8", errors="replace")


def events(tasks, project, key):
    return [item["kind"] for item in tasks.list_events(project, key)["items"]]


def restart_twice(config, project, key):
    for _ in range(2):
        run("restart", config, project, key, 0)


@pytest.mark.parametrize("phase", ["capture", "workspace"])
def test_restart_during_workspace_preparation(environment, phase):
    config, root = environment
    project, key = prepare_task(config, root, readonly=False)
    head = git(root, "rev-parse", "HEAD")
    index = (root / ".git" / "index").read_bytes()
    run(phase, config, project, key, INTERRUPTED)
    worktrees = git(root, "worktree", "list", "--porcelain")
    with closing(HubStore(config.db_path)) as hub:
        tasks = hub.collaboration
        assert tasks.get_task(project, key)["execution_state"] == "claimed"
        saved = tasks.workspace_record(project, key) if phase == "workspace" else None
        assert tasks.has_workspace(key) == (saved is not None)
    restart_twice(config, project, key)
    with closing(HubStore(config.db_path)) as hub:
        tasks = hub.collaboration
        task = tasks.get_task(project, key)
        assert task["wait_reason"] == "execution_error" and task["attempt_id"] is None
        assert events(tasks, project, key).count("preparation_stopped") == 1
        if saved is not None:
            assert tasks.workspace_record(project, key) == saved
            assert (Path(saved["path"]) / "source.py").read_bytes() == ORIGINAL
        else:
            assert not tasks.has_workspace(key)
    assert worktrees.count(b"worktree ") == (2 if saved is not None else 1)
    assert git(root, "worktree", "list", "--porcelain") == worktrees
    assert git(root, "rev-parse", "HEAD") == head
    assert (root / ".git" / "index").read_bytes() == index
    assert (root / "source.py").read_bytes() == ORIGINAL


@pytest.mark.parametrize("authorized", [False, True], ids=["proposed", "approved"])
def test_restart_requires_fresh_queue_authorization(environment, authorized):
    config, root = environment
    project, key = prepare_task(config, root, readonly=False, authorize=authorized)
    run("queue", config, project, key, INTERRUPTED)
    with closing(HubStore(config.db_path)) as hub:
        before = hub.collaboration.get_task(project, key)
        assert before["state"] == ("authorized" if authorized else "proposed")
    restart_twice(config, project, key)
    with closing(HubStore(config.db_path)) as hub:
        tasks = hub.collaboration
        task = tasks.get_task(project, key)
        assert task["state"] == "proposed"
        assert task["wait_reason"] == ("approval" if authorized else before["wait_reason"])
        assert task["grant_id"] is None and task["attempt_id"] is None
        assert events(tasks, project, key).count("queue_recovered") == int(authorized)
        assert not tasks.runnable() and not tasks.has_workspace(key)


def test_restart_after_claim_does_not_launch_an_attempt(environment):
    config, root = environment
    project, key = prepare_task(config, root, readonly=False)
    run("claim", config, project, key, INTERRUPTED)
    with closing(HubStore(config.db_path)) as hub:
        [interrupted] = hub.collaboration.interrupted("verification")
        assert interrupted["id"] == key and interrupted["execution_state"] == "claimed"

    restart_twice(config, project, key)
    with closing(HubStore(config.db_path)) as hub:
        tasks = hub.collaboration
        task = tasks.get_task(project, key)
        kinds = events(tasks, project, key)
        assert task["execution_state"] == "error" and task["wait_reason"] == "execution_error"
        assert task["attempt_id"] is None and not tasks.interrupted("verification")
        assert kinds.count("claimed") == kinds.count("preparation_stopped") == 1
        assert not tasks.runnable() and not tasks.has_workspace(key)
    assert (root / "source.py").read_bytes() == ORIGINAL


def test_restart_during_execution_waits_for_original_process(environment):
    config, root = environment
    project, key = prepare_task(config, root, readonly=False)
    with subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"]) as process:
        try:
            run("execution", config, project, key, INTERRUPTED, process.pid)
            with closing(HubStore(config.db_path)) as hub:
                tasks = hub.collaboration
                [attempt] = tasks.interrupted("verification")
                assert attempt["pid"] == process.pid and attempt["created"] == process_identity(process.pid)
                workspace = tasks.workspace_record(project, key)
            restart_twice(config, project, key)
            assert process.poll() is None
            with closing(HubStore(config.db_path)) as hub:
                tasks = hub.collaboration
                task = tasks.get_task(project, key)
                assert task["execution_state"] == "running" and task["occupied"]
                assert task["attempt_id"] == attempt["attempt_id"]
                assert task["wait_reason"] == "process_unconfirmed"
                assert events(tasks, project, key).count("process_unconfirmed") == 1
        finally:
            if process.poll() is None:
                process.terminate()
            process.wait(timeout=10)

    restart_twice(config, project, key)
    with closing(HubStore(config.db_path)) as hub:
        tasks = hub.collaboration
        task = tasks.get_task(project, key)
        assert task["execution_state"] == "error" and task["wait_reason"] == "execution_error"
        assert task["execution_seconds"] == 3 and task["attempt_id"] == attempt["attempt_id"]
        kinds = events(tasks, project, key)
        assert kinds.count("claimed") == kinds.count("finished") == 1
        assert not tasks.runnable()
        assert tasks.workspace_record(project, key) == workspace


@pytest.mark.parametrize(
    ("phase", "received", "receipt"),
    [
        ("delivery-before-send", False, "unknown"),
        ("delivery", True, "unknown"),
        ("delivery-acknowledged", True, "acknowledged"),
    ],
)
def test_restart_at_delivery_boundary_does_not_send_again(environment, phase, received, receipt):
    config, root = environment
    project, key = prepare_task(config, root, readonly=True)
    run(phase, config, project, key, INTERRUPTED)
    receiver = config.data_dir / "received.txt"
    with closing(HubStore(config.db_path)) as hub:
        task = hub.collaboration.get_task(project, key)
        marker = f"{key}:{task['state_version']}"

    assert receiver.exists() == received
    if received:
        assert receiver.read_text(encoding="utf-8").splitlines() == [marker]
    restart_twice(config, project, key)
    assert receiver.exists() == received
    if received:
        assert receiver.read_text(encoding="utf-8").splitlines() == [marker]
    with closing(HubStore(config.db_path)) as hub:
        tasks = hub.collaboration
        assert tasks.get_task(project, key)["review_state"] == "pending"
        assert not tasks.notice_candidates()
        assert events(tasks, project, key).count("notice") == int(receipt == "acknowledged")
        row = hub.db.execute(
            "SELECT state FROM collaboration_notices WHERE task_id=? AND marker=?", (key, marker)
        ).fetchone()
        assert row["state"] == receipt


@pytest.mark.parametrize(
    ("phase", "review_state", "state", "review_count"),
    [
        ("review-pending", "pending", "active", 0),
        ("review-approved", "approved", "active", 1),
        ("review-rework", "changes_requested", "proposed", 1),
    ],
)
def test_restart_at_review_boundary_preserves_result(environment, phase, review_state, state, review_count):
    config, root = environment
    project, key = prepare_task(config, root, readonly=False)
    run(phase, config, project, key, INTERRUPTED)
    with closing(HubStore(config.db_path)) as hub:
        before = hub.collaboration.task_detail(project, key)
    restart_twice(config, project, key)
    with closing(HubStore(config.db_path)) as hub:
        tasks = hub.collaboration
        task = tasks.task_detail(project, key)
        assert task["state"] == state and task["review_state"] == review_state
        assert task["integration_state"] == "none" and task["integration_id"] is None
        assert task["attempt_id"] == before["attempt_id"] and task["revision"] == before["revision"]
        assert task["code_digest"] == before["code_digest"]
        evidence = tasks.read_evidence(project, key, task["evidence_refs"]["test"])
        assert evidence["text"] == VALIDATION
        if review_count:
            worker = CollaborationWorker(
                hub, TaskWorkspaceManager(tasks, config.data_dir / "worktrees"), RunnerRegistry()
            )
            loop = CollaborationLoop(worker)
            reply = asyncio.run(
                loop.review(project, key, review_decision(before, review_state), before["state_version"] - 1)
            )
            assert reply["state_version"] == task["state_version"]
        kinds = events(tasks, project, key)
        assert kinds.count("review") == review_count
        assert kinds.count("claimed") == kinds.count("finished") == 1
        assert not tasks.runnable()
    assert all((root / name).read_bytes() == ORIGINAL for name in FILES)


@pytest.mark.parametrize(
    ("phase", "checkout_state", "changed", "recorded_writes"),
    [
        ("integration-plan", "before", 0, 0),
        ("integration-partial", "mixed", 1, 0),
        ("integration", "after", 2, 2),
    ],
)
def test_restart_at_git_boundary_preserves_checkout(
    environment, phase, checkout_state, changed, recorded_writes
):
    config, root = environment
    project, key = prepare_task(config, root, readonly=False)
    head = git(root, "rev-parse", "HEAD")
    index = (root / ".git" / "index").read_bytes()
    run(phase, config, project, key, INTERRUPTED)
    files = [root / name for name in FILES]
    contents = [path.read_bytes() for path in files]
    assert contents.count(REVIEWED) == changed
    assert contents.count(ORIGINAL) == len(FILES) - changed
    stamps = [path.stat().st_mtime_ns for path in files]

    with closing(HubStore(config.db_path)) as hub:
        journal = hub.collaboration.journal(project, key)
        assert journal["state"] == "planned" and journal["writes"] == recorded_writes
        assert journal["finished_at"] is None

    restart_twice(config, project, key)
    with closing(HubStore(config.db_path)) as hub:
        tasks = hub.collaboration
        task = tasks.get_task(project, key)
        assert task["integration_state"] == "planned" and task["wait_reason"] == "integration_unknown"
        assert tasks.journal(project, key) == journal
        assert events(tasks, project, key).count("integration_interrupted") == 1
        manager = TaskWorkspaceManager(tasks, config.data_dir / "worktrees")
        workspace = manager.load(project, key)
        assert WorkspaceRecovery(manager).reconcile_integration(workspace) == checkout_state
    assert [path.read_bytes() for path in files] == contents
    assert [path.stat().st_mtime_ns for path in files] == stamps
    assert git(root, "rev-parse", "HEAD") == head
    assert (root / ".git" / "index").read_bytes() == index


@pytest.mark.parametrize("committed", [False, True], ids=["before-commit", "after-commit"])
def test_restart_at_feedback_boundary_keeps_evidence_atomic(environment, committed):
    config, root = environment
    project, key = prepare_task(config, root, readonly=True)
    phase = "feedback-committed" if committed else "feedback-uncommitted"
    run(phase, config, project, key, INTERRUPTED)
    restart_twice(config, project, key)
    with closing(HubStore(config.db_path)) as hub:
        tasks = hub.collaboration
        task = tasks.task_detail(project, key)
        assert task["state"] == ("completed" if committed else "active")
        assert task["review_state"] == "approved"
        kinds = events(tasks, project, key)
        assert kinds.count("feedback") == kinds.count("feedback_complete") == int(committed)
        feedback = task["evidence_refs"].get("feedback")
        assert bool(feedback) == committed
        if committed:
            assert tasks.read_evidence(project, key, feedback)["text"] == FEEDBACK
            worker = CollaborationWorker(
                hub, TaskWorkspaceManager(tasks, config.data_dir / "worktrees"), RunnerRegistry()
            )
            loop = CollaborationLoop(worker)
            with pytest.raises(ValueError):
                asyncio.run(
                    loop.confirm(project, key, None, task["code_digest"], FEEDBACK, task["state_version"] - 1)
                )
            assert events(tasks, project, key) == kinds
        else:
            count = hub.db.execute(
                "SELECT count(*) FROM collaboration_evidence WHERE task_id=? AND kind='feedback'", (key,)
            ).fetchone()[0]
            assert count == 0


if __name__ == "__main__":
    run_process(sys.argv[1], Path(sys.argv[2]), sys.argv[3], sys.argv[4], int(sys.argv[5]))
