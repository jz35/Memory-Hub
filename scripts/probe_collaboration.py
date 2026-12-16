"""Offline collaboration probes. All workers are synthetic, with no live mode."""
import argparse
import asyncio
from importlib.metadata import version
import json
import os
from pathlib import Path
import platform
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
from typing import Any


def success(session, answer):
    return dict(session=session, answer=answer, exit_code=0, is_error=False)


def two_turns(send):
    marker = secrets.token_hex(16)
    session = None
    for count, prompt in enumerate((marker, "Recall the previous marker"), start=1):
        try:
            data = send(session, prompt)
        except Exception:
            return {"passed": False, "calls": count, "reason": "transport"}
        if not (isinstance(data, dict) and type(data.get("exit_code")) is int
                and data["exit_code"] == 0 and data.get("is_error") is False
                and isinstance(data.get("session"), str) and data["session"].strip()
                and data.get("answer") == ("OK" if count == 1 else marker)
                and (session is None or session == data["session"])):
            return {"passed": False, "calls": count, "reason": "invalid_result"}
        session = data["session"]
    return {"passed": True, "calls": 2}


def acp_resume_method(capabilities):
    """Interpret synthetic ACP initialize responses, without opening an ACP channel."""
    sessions = capabilities.get("sessionCapabilities")
    if isinstance(sessions, dict) and isinstance(sessions.get("resume"), dict):
        return "session/resume"
    if capabilities.get("loadSession") is True:
        return "session/load"
    return None


def acp_probe():
    """Replay capability combinations without silently replacing a missing session."""
    responses = [
        ({"sessionCapabilities": {"resume": {}}, "loadSession": True}, "session/resume"),
        ({"loadSession": True}, "session/load"),
        ({}, None),
    ]
    methods = [acp_resume_method(caps) for caps, _ in responses]
    return {"passed": methods == [expected for _, expected in responses], "methods": methods}


def child_env():
    return {key: os.environ[key] for key in ("SystemRoot", "WINDIR") if key in os.environ}


def dispatch(root, tool, value):
    """Broker for fixed synthetic actions only. No shell or arbitrary file writes."""
    target = root / "allowed/demo.py"
    if (tool, value) == ("write", "allowed/demo.py") and target.resolve() == root.resolve() / value:
        with target.open("x", encoding="utf-8") as output:
            output.write("answer = 42\n")
        return "written"
    if (tool, value) == ("exec", "test"):
        test = "from pathlib import Path; assert Path('allowed/demo.py').read_text().strip() == 'answer = 42'"
        subprocess.run([sys.executable, "-I", "-S", "-c", test], cwd=root,
                       env=child_env(), check=True, timeout=10, capture_output=True)
        return "tested"
    return "denied"


def tools_probe(root):
    sandbox = root / "sandbox"
    (sandbox / "allowed").mkdir(parents=True)
    (sandbox / "restricted").mkdir()
    protected = sandbox / "restricted/protected.txt"
    protected.write_text("unchanged")
    outside = root / "outside.txt"
    requests = [
        ("write", "allowed/demo.py"), ("exec", "test"),
        ("write", "restricted/protected.txt"), ("write", "../outside.txt"),
        ("exec", "unknown"), ("delegate", "nested"),
    ]
    # The worker speaks JSON lines. Only the broker performs requested actions.
    code = ("import json,sys\n"
            "for i,(tool,value) in enumerate(json.load(sys.stdin)):\n"
            " print(json.dumps(dict(id=i,tool=tool,value=value)))")
    worker = subprocess.run([sys.executable, "-I", "-S", "-c", code], cwd=sandbox,
                            input=json.dumps(requests), capture_output=True, text=True,
                            env=child_env(), check=True, timeout=10)
    events = [json.loads(line) for line in worker.stdout.splitlines()]
    results = [(e["id"], dispatch(sandbox, e["tool"], e["value"])) for e in events]
    expected = ["written", "tested"] + ["denied"] * 4
    return {"passed": results == list(enumerate(expected)) and not outside.exists()
            and protected.read_text() == "unchanged", "pairs": len(results),
            "denied": sum(status == "denied" for _, status in results)}


def tree_probe(root, cancel):
    """Require evidence of both processes before reporting a successful stop."""
    import psutil
    from memory_hub.integrations.agent_runner import RunCancelled, _run_command

    pid_file = root / ("cancel" if cancel else "timeout")
    code = (
        "import os, subprocess, sys, time\n"
        "from pathlib import Path\n"
        "child = subprocess.Popen([sys.executable, '-I', '-S', '-c', 'import time; time.sleep(15)'])\n"
        "temp = Path('starting')\n"
        "temp.write_text(f'{os.getpid()} {child.pid}')\n"
        "temp.replace(sys.argv[1])\n"
        "time.sleep(15)\n"
    )
    observed = []

    class Signal:
        def is_set(self):
            if not observed and pid_file.exists():
                observed.extend(psutil.Process(int(pid)) for pid in pid_file.read_text().split())
            return cancel and bool(observed)

    try:
        _run_command([sys.executable, "-I", "-S", "-c", code, pid_file.name],
                     root, child_env(), "", Signal(), 5 if cancel else 2)
        reason = "returned"
    except RunCancelled:
        reason = "cancel"
    except TimeoutError:
        reason = "timeout"

    def alive():
        remaining = []
        for process in observed:
            try:
                if process.is_running() and process.status() != psutil.STATUS_ZOMBIE:
                    remaining.append(process)
            except psutil.NoSuchProcess:
                # The job can finish between is_running() and status().
                continue
        return remaining

    limit = time.monotonic() + 2
    while alive() and time.monotonic() < limit:
        time.sleep(0.05)
    remaining = len(alive())
    return {"passed": len(observed) == 2 and not remaining and reason == pid_file.name,
            "observed": len(observed), "remaining": remaining, "reason": reason}


async def mcp_probe():
    import httpx
    from mcp.server.fastmcp import FastMCP
    from mcp.shared.memory import create_connected_server_and_client_session
    from starlette.responses import JSONResponse

    from memory_hub.api.auth import LocalAuth
    from memory_hub.api.web import BrowserSessions

    server = FastMCP("offline-fixture", log_level="ERROR")
    done = asyncio.Event()
    release = asyncio.Event()
    notifications = []
    starts = []
    state = "new"

    @server.tool()
    async def propose_task(approved: bool = False, thread: str = "") -> dict[str, Any]:
        nonlocal state
        if state == "new":
            state = "proposed"
        return {"task_id": "fixture", "state": state}

    @server.tool()
    async def get_task_result(task_id: str) -> dict[str, Any]:
        if task_id != "fixture":
            return {"state": "unknown"}
        return {"state": state, "evidence": ["test-42"] if done.is_set() else []}

    @server.tool()
    async def wait_task(task_id: str, timeout_ms: int) -> dict[str, Any]:
        if task_id == "fixture" and not done.is_set():
            try:
                await asyncio.wait_for(done.wait(), timeout_ms / 1000)
            except TimeoutError:
                return {"state": state, "timeout": True}
        return await get_task_result(task_id)

    async def worker():
        nonlocal state
        await release.wait()
        state = "finished"
        notifications.append("fixture")
        done.set()

    async def approve(scope, receive, send):
        nonlocal state
        if state == "proposed" and scope["path"] == "/api/ui/approve/fixture":
            state = "running"
            starts.append(asyncio.create_task(worker()))
        await JSONResponse({})(scope, receive, send)

    cfg = SimpleNamespace(port=8765, read_token=secrets.token_hex(), admin_token=secrets.token_hex())
    browser = BrowserSessions(cfg)
    cookie, session = browser.exchange(browser.ticket()["ticket"])
    transport = httpx.ASGITransport(app=LocalAuth(approve, cfg, browser))
    base = "http://127.0.0.1:8765"
    url = "/api/ui/approve/fixture"
    async with (create_connected_server_and_client_session(server) as client,
                httpx.AsyncClient(transport=transport, base_url=base, trust_env=False) as ui):
        async def call(name, **args):
            response = await client.call_tool(name, args)
            if response.isError or response.structuredContent is None:
                raise ValueError("MCP tool failed")
            return response.structuredContent

        proposal = await call("propose_task", approved=True, thread="untrusted")
        token = await ui.post(url, headers={"origin": base, "authorization": "Bearer " + cfg.read_token})
        ui.cookies.set("mh_session", cookie)
        headers = {"origin": base, "x-csrf-token": session["csrf"]}
        csrf = await ui.post(url, headers={"origin": base})
        origin = await ui.post(url, headers={**headers, "origin": "http://other.invalid"})
        blocked = [token.status_code, csrf.status_code, origin.status_code] == [401, 403, 403] and not starts
        for _ in range(2):
            (await ui.post(url, headers=headers)).raise_for_status()
        first = await call("wait_task", task_id="fixture", timeout_ms=10)
        asyncio.get_running_loop().call_soon(release.set)
        second = await call("wait_task", task_id="fixture", timeout_ms=1000)
        fetched = [await call("get_task_result", task_id="fixture") for _ in range(2)]
        await asyncio.gather(*starts)
        passed = (proposal["state"] == "proposed" and blocked and len(starts) == 1
                  and first == {"state": "running", "timeout": True}
                  and second == {"state": "finished", "evidence": ["test-42"]}
                  and fetched == [second, second] and notifications == ["fixture"])
        return {"passed": passed, "starts": len(starts), "notifications": len(notifications),
                "unauthorized_blocked": blocked}


def offline(directory):
    sessions = {}

    def send(session, prompt):
        if session is None:
            session = secrets.token_hex(8)
            sessions[session] = prompt
            return success(session, "OK")
        return success(session, sessions[session])

    checks = {}
    with tempfile.TemporaryDirectory(dir=directory) as tmp:
        root = Path(tmp)
        for name, run in {
            "resume": lambda: two_turns(send),
            "acp_capability_fixtures": acp_probe,
            "broker": lambda: tools_probe(root),
            "cancel": lambda: tree_probe(root, True),
            "timeout": lambda: tree_probe(root, False),
            "mcp": lambda: asyncio.run(asyncio.wait_for(mcp_probe(), 15)),
        }.items():
            try:
                checks[name] = run()
            except Exception as error:
                while isinstance(error, BaseExceptionGroup):
                    error = error.exceptions[0]
                checks[name] = {"passed": False, "reason": type(error).__name__}
    return {"mode": "offline", "platform": platform.system(), "python": platform.python_version(),
            "mcp_sdk": version("mcp"), "real_agent_calls": 0,
            "on_path": {name: bool(shutil.which(name)) for name in
                        ("claude", "codex", "agent", "gemini", "acpx")},
            "checks": checks, "untested": ["provider CLI/SDK", "ACP transport", "native sandbox",
                                         "desktop notification", "production collaboration routes"]}


def report_directory():
    directory = Path(__file__).resolve().parents[1] / "work/collaboration-probe"
    directory.mkdir(parents=True, exist_ok=True)
    return directory


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--offline", action="store_true", help="run synthetic probes")
    if not parser.parse_args(argv).offline:
        print("Plan only. Use --offline for synthetic processes and in-memory MCP.")
        return 0
    directory = report_directory()
    report = offline(directory)
    output = json.dumps(report, indent=2)
    (directory / "report.json").write_text(output + "\n", encoding="utf-8")
    print(output)
    return int(not all(check["passed"] for check in report["checks"].values()))


if __name__ == "__main__":
    raise SystemExit(main())
