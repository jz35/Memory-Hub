import sys
import threading
import time
from unittest.mock import Mock

import psutil
import pytest
from memory_hub.integrations.process_control import run_process


def test_stream_drains_and_times_out(tmp_path):
    lines = []

    def run(body, timeout):
        return run_process(
            [sys.executable, "-I", "-c", body], tmp_path, {}, b"ok", lines.append, threading.Event(), timeout
        )

    code, reason = run("import sys;sys.stderr.write('x'*200000);print(input())", 5)
    assert code == 0 and not reason and lines[0].strip() == b"ok"
    with pytest.raises(TimeoutError):
        run("import time; time.sleep(5)", 0.2)


def test_cancellation_terminates_owned_child(tmp_path):
    import os
    from memory_hub.integrations.agent_runner import RunCancelled

    seen = []
    cancel = threading.Event()

    def child(line):
        seen.append(psutil.Process(int(line)))
        cancel.set()

    command = "import subprocess,sys,time; p=subprocess.Popen([sys.executable,'-I','-c','import time;time.sleep(15)']); print(p.pid,flush=True); time.sleep(15)"
    env = {k: v for k, v in os.environ.items() if k.upper() in ("SYSTEMROOT", "WINDIR")}
    with pytest.raises(RunCancelled):
        run_process([sys.executable, "-I", "-c", command], tmp_path, env, b"", child, cancel, 8)
    assert len(seen) == 1
    _assert_child_stopped(seen[0])


def _assert_child_stopped(child, timeout=3):
    deadline = time.monotonic() + timeout
    while child.is_running():
        try:
            status = child.status()
        except psutil.NoSuchProcess:
            # The OS can reap the child between is_running() and status().
            return
        if status == psutil.STATUS_ZOMBIE:
            return
        if time.monotonic() >= deadline:
            raise AssertionError(f"Child {child.pid} still running after {timeout}s (status={status})")
        time.sleep(0.02)


def test_child_stops_after_initial_poll():
    child = Mock(spec=psutil.Process)
    child.is_running.side_effect = [True, True]
    child.status.side_effect = [psutil.STATUS_RUNNING, psutil.STATUS_ZOMBIE]
    _assert_child_stopped(child)
    assert child.status.call_count == 2


def test_child_disappears_during_status_check():
    child = Mock(spec=psutil.Process)
    child.is_running.return_value = True
    child.status.side_effect = psutil.NoSuchProcess(123)
    _assert_child_stopped(child)


def test_running_child_still_fails_at_deadline():
    child = Mock(spec=psutil.Process)
    child.is_running.return_value = True
    child.status.return_value = psutil.STATUS_RUNNING
    with pytest.raises(AssertionError, match="still running"):
        _assert_child_stopped(child, timeout=0)
