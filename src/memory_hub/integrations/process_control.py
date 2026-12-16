"""Bounded streaming with the existing Windows Job / POSIX group owner."""

import os
import subprocess
import time
from threading import Thread
from .agent_runner import _process_tree, RunCancelled


def process_identity(pid):
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes
        import _winapi

        k = ctypes.WinDLL("kernel32", use_last_error=True)
        k.OpenProcess.restype = wintypes.HANDLE
        query_limited_information = 0x1000
        handle = k.OpenProcess(query_limited_information | _winapi.SYNCHRONIZE, False, pid)
        if not handle:
            if ctypes.get_last_error() == 87:
                return None
            raise OSError("cannot inspect process")
        try:
            if _winapi.WaitForSingleObject(handle, 0) == _winapi.WAIT_OBJECT_0:
                return None
            times = [ctypes.c_ulonglong() for _ in range(4)]
            if not k.GetProcessTimes(wintypes.HANDLE(handle), *[ctypes.byref(t) for t in times]):
                raise OSError("cannot inspect creation time")
            return str(times[0].value)
        finally:
            k.CloseHandle(wintypes.HANDLE(handle))
    result = subprocess.run(["/bin/ps", "-p", str(pid), "-o", "lstart="], capture_output=True, timeout=3)
    return result.stdout.decode().strip() or None


def check_progress(now, deadline, started, last, first_timeout, idle_timeout):
    if now >= deadline:
        raise TimeoutError("total")
    if last is None and first_timeout and now-started >= first_timeout:
        raise TimeoutError("first_output")
    if last is not None and idle_timeout and now-last >= idle_timeout:
        raise TimeoutError("idle")


def run_process(argv, cwd, env, prompt, on_line, cancel, timeout, on_process=None, classify=None,
                *, startup_timeout=None, first_timeout=None, idle_timeout=None):
    if cancel.is_set():
        raise RunCancelled
    launch = time.monotonic()
    deadline = launch + timeout
    last = None
    if timeout <= 0:
        raise TimeoutError
    options = (
        {"creationflags": 4 | subprocess.CREATE_NO_WINDOW}
        if os.name == "nt" else {"start_new_session": True}
    )
    failures = []
    errors = []
    with subprocess.Popen(
        argv,
        cwd=cwd,
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        **options,
    ) as proc:

        def pump(pipe):
            nonlocal last
            while line := pipe.readline(4194305):
                if pipe is proc.stderr:
                    reason = classify(line.decode(errors="replace")) if classify else ""
                    if reason and not errors:
                        errors.append(reason)
                elif len(line) > 4194304:
                    raise ValueError("oversized stream record")
                else:
                    on_line(line)
                    last = time.monotonic()

        def send():
            try:
                proc.stdin.write(prompt)
            finally:
                proc.stdin.close()

        def guarded(fn, *args):
            try:
                fn(*args)
            except Exception as exc:
                failures.append(exc)

        threads = []
        try:
            started = time.monotonic()
            if startup_timeout and started-launch >= startup_timeout:
                raise TimeoutError("startup")
            if on_process:
                on_process(proc.pid, process_identity(proc.pid))
            with _process_tree(proc):
                for args in ((pump, proc.stdout), (pump, proc.stderr), (send,)):
                    thread = Thread(target=guarded, args=args)
                    thread.start()
                    threads.append(thread)
                while proc.poll() is None:
                    if failures:
                        raise failures[0]
                    if cancel.wait(0.04):
                        raise RunCancelled
                    check_progress(time.monotonic(),deadline,started,last,first_timeout,idle_timeout)
        finally:
            if proc.poll() is None:
                proc.kill()
            proc.wait()
            for thread in threads:
                thread.join()
        if failures:
            raise failures[0]
        return proc.returncode, errors[0] if errors else ""
