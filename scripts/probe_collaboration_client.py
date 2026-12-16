"""P0.3 lead client. Credentials live only in this process."""
import argparse
import asyncio
from contextlib import asynccontextmanager
import json
import os
from pathlib import Path
import subprocess

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from probe_collaboration import report_directory
from probe_collaboration_live import run_loop_fixture
from probe_collaboration_loop import GOAL, Probe, serve


@asynccontextmanager
async def connect(hub):
    async with (httpx.AsyncClient(headers={"Authorization": "Bearer " + hub.config.read_token},
                                  trust_env=False) as http,
                streamable_http_client(hub.base + "/mcp", http_client=http) as (r, w, _),
                ClientSession(r, w) as session):
        await session.initialize()

        async def call(name, **params):
            reply = await session.call_tool(name, params)
            if reply.isError or not isinstance(reply.structuredContent, dict):
                raise ValueError("MCP tool failed: " + name)
            return reply.structuredContent

        yield call


async def preflight(hub, call):
    for approved in (True, False):
        task = await call("start_task", request_id="probe-1", goal=GOAL, approved=approved)
        if task["task_id"] != hub.id or task["state"] != "proposed" or task["starts"]:
            raise RuntimeError("Unsafe proposal")
    async with httpx.AsyncClient(base_url=hub.base, trust_env=False) as http:
        headers = {"authorization": "Bearer " + hub.config.read_token}
        for origin, status in [("http://other.invalid", 403), (hub.base, 401)]:
            response = await http.post("/api/ui/p03/approve", headers=dict(headers, origin=origin))
            if response.status_code != status or hub.starts:
                raise RuntimeError("Unauthorized approval")
    hub.record("duplicate_and_forged_approval_blocked")


async def notify():
    code = """
$ErrorActionPreference='Stop'
Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName System.Drawing
$n=New-Object System.Windows.Forms.NotifyIcon
try {
 $n.Icon=[System.Drawing.SystemIcons]::Information
 $n.Visible=$true
 $n.ShowBalloonTip(5000,'Memory Hub · 任务待审查','计算器修复已通过合成测试。请返回 Codex 查看审查结果。','Info')
 Start-Sleep -Seconds 5
} finally { $n.Dispose() }
"""
    ps = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    result = await asyncio.to_thread(subprocess.run, [str(ps), "-NoProfile", "-NonInteractive",
                                     "-WindowStyle", "Hidden", "-Command", code], creationflags=0x08000000,
                                     capture_output=True, timeout=15)
    return "requested" if result.returncode == 0 else "failed"


async def experiment(directory):
    async def worker():
        return await asyncio.to_thread(run_loop_fixture, directory)

    hub = Probe(directory, worker, notify)
    async with serve(hub):
        async with connect(hub) as call:
            await preflight(hub, call)
            print("Waiting for human decision", hub.base, flush=True)
            os.startfile(hub.browser.ticket()["url"])
            await asyncio.wait_for(hub.decision.wait(), 900)
            if not hub.starts:
                print("Rejected. No worker.", flush=True)
                return 1
            print("Approved. Worker running.", flush=True)
            first = await call("wait_task", task_id=hub.id, timeout_s=1)
            print("First wait", first, flush=True)
        # Deliberately disconnect. The worker must finish independently.
        await asyncio.wait_for(hub.finished.wait(), 100)
        async with connect(hub) as call:
            final = await call("wait_task", task_id=hub.id, timeout_s=2)
            status = await call("get_task", task_id=hub.id)
            if final["timeout"] or status["state"] != "review":
                print(status, flush=True)
                return 1
            evidence = await call("read_task_evidence", task_id=hub.id)
            if evidence != await call("read_task_evidence", task_id=hub.id) or status["starts"] != 1:
                raise RuntimeError("Duplicate read mismatch")
            hub.record("reconnected_and_read_twice")
            print(json.dumps(evidence, ensure_ascii=True), flush=True)
        # Lead inspects evidence before supplying a digest-bound decision via the local CLI.
        decision = directory / "decision.json"
        async with asyncio.timeout(600):
            while not decision.exists():
                await asyncio.sleep(0.25)
        review = json.loads(decision.read_text(encoding="utf-8"))
        async with connect(hub) as call:
            status = await call("submit_review", task_id=hub.id, **review)
        report = dict(status, first_wait=first, resumed_wait=final, digest=evidence["digest"],
                      passed=bool(first["timeout"] and first["state"] == "running" and
                                  status["notification"] == "requested" and status["verdict"] == "approved"))
        (directory / "report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
        print(report, flush=True)
        await asyncio.sleep(2)
        return int(not report["passed"])


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--attempt", choices=("1", "2"))
    parser.add_argument("--review", choices=("approved", "changes_requested"))
    parser.add_argument("--digest")
    options = parser.parse_args(argv)
    if not options.attempt:
        print("Plan only. Explicit attempt and human browser approval required.")
        return 0
    directory = report_directory() / "loop" / ("attempt-" + options.attempt)
    if options.review:
        evidence = json.loads((directory / "result.json").read_text(encoding="utf-8"))
        if options.digest != evidence["digest"] or not evidence["passed"]:
            parser.error("Evidence mismatch")
        pending = directory / "decision.tmp"
        with pending.open("x", encoding="utf-8") as file:
            json.dump(dict(verdict=options.review, digest=options.digest), file)
        pending.rename(directory / "decision.json")
        return 0
    directory.mkdir(parents=True, exist_ok=False)
    return asyncio.run(experiment(directory))


if __name__ == "__main__":
    raise SystemExit(main())
