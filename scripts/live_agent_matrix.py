"""Live isolated read-only collaboration probe. Requires real configured CLI workers."""

import json
from pathlib import Path
import secrets
import tempfile
import time
from contextlib import closing
import argparse
import logging
from threading import Event
from memory_hub.integrations.runners.proposal import ProposalRunner
from memory_hub.integrations.agent_runner import _result, _run_command
from memory_hub.integrations.runners.claude import ClaudeCodeRunner, local_profile
from memory_hub.integrations.collaboration_policy import digest
from types import SimpleNamespace

from starlette.testclient import TestClient
from memory_hub.api.app import create_app
from memory_hub.config import HubConfig
from memory_hub.storage.store import HubStore

BASE = "http://127.0.0.1:8765"


def measure(lead, worker, goal):
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp) / "sample"
        root.mkdir()
        expected = secrets.token_hex(8)
        path = root / "sample.txt"
        path.write_text(expected, encoding="utf8")
        cfg = HubConfig.initialize(Path(tmp) / "data")
        with closing(HubStore(cfg.db_path)) as hub:
            p = hub.create_project("Synthetic", [str(root)])
        app = create_app(cfg)
        with TestClient(app, base_url=BASE) as client:
            app.app.state.runtime.collaboration_loop.notifications.send = lambda *_: None
            ticket = client.post(
                "/admin/action",
                json={"action": "ui_ticket"},
                headers={"Authorization": "Bearer " + cfg.admin_token},
            ).json()["ticket"]
            csrf = client.post("/api/ui/session", json={"ticket": ticket}, headers={"Origin": BASE}).json()[
                "csrf"
            ]

            def local(op, **args):
                resp = client.post(
                    "/api/ui/collaboration",
                    headers={"Origin": BASE, "X-CSRF-Token": csrf},
                    json=dict(project_id=p, operation=op, **args),
                )
                if resp.status_code != 200:
                    raise ValueError(op, resp.status_code)
                return resp.json()

            policy = dict(root=str(root), paths=[path.name], checks=[], runners=[worker], mode="manual")
            preview = local("preview", **policy)
            rev = local("configure", expected_revision=0, preview_digest=preview["digest"], **policy)[
                "revision"
            ]
            token = local("issue_lead", label=lead)["token"]

            def call(name, **args):
                resp = client.post(
                    "/mcp",
                    headers={
                        "Authorization": "Bearer " + cfg.read_token,
                        "Accept": "application/json, text/event-stream",
                        "X-Memory-Hub-Lead": token,
                    },
                    json=dict(
                        jsonrpc="2.0",
                        id=1,
                        method="tools/call",
                        params=dict(name=name, arguments=dict(project_id=p, **args)),
                    ),
                )
                result = resp.json()["result"]
                if result.get("isError"):
                    raise ValueError(name)
                return json.loads(result["content"][0]["text"])

            start = time.perf_counter()
            task = call(
                "start_task",
                request_id="synthetic",
                spec=dict(
                    goal=goal,
                    acceptance="Report only the literal marker.",
                    worker_runner=worker,
                    allowed_paths=[path.name],
                    allowed_commands=[],
                    readonly=True,
                    policy_revision=rev,
                    lead_ref=dict(lead_tool=lead),
                ),
            )
            key = task["id"]
            local("approve", task_id=key, expected_version=task["state_version"])
            approved = time.perf_counter()
            deadline = start + 125
            while time.perf_counter() < deadline:
                t = call("wait_task", task_id=key, timeout_s=min(30, max(0, deadline - time.perf_counter())))
                if (
                    t["wait_reason"]
                    or t["review_state"] == "pending"
                    or t["state"] in ("failed", "cancelled")
                ):
                    break
            t = call("get_task_result", task_id=key)
            observed = time.perf_counter()
            row = dict(
                lead=lead,
                worker=worker,
                task_id=key,
                approval_s=round(approved - start, 3),
                execution_s=round(observed - approved, 3),
                wait=t["wait_reason"],
                state=t["state"],
                verified=False,
            )
            report = t.get("report") or {}
            if (
                report.get("text", "").strip() == expected
                and not report.get("truncated")
                and path.read_text() == expected
            ):
                approved_task = call(
                    "submit_review",
                    task_id=key,
                    expected_version=t["state_version"],
                    review_id="review",
                    revision=t["revision"],
                    attempt_id=t["attempt_id"],
                    code_digest=t["code_digest"],
                    verdict="approved",
                    findings="",
                    validation_refs=[t["evidence_refs"]["report"]],
                )
                end = call(
                    "confirm_task_complete",
                    task_id=key,
                    expected_version=approved_task["state_version"],
                    code_digest=t["code_digest"],
                    summary="Verified exact synthetic marker and unchanged input.",
                )
                row.update(verified=end["state"] == "completed", state=end["state"])
            else:
                row["report_present"] = bool(report)
                answer = report.get("text", "").strip()
                row["validation"] = dict(
                    chars=len(answer),
                    marker_position=answer.find(expected),
                    line_lengths=[len(line) for line in answer.splitlines()][:12],
                    punctuation="".join(c for c in answer[:120] if c in "{}[]:,<>_*/`#()-"),
                    contains_marker=expected in answer,
                    truncated=bool(report.get("truncated")),
                    mentions_tool="mcp" in answer.lower(),
                    mentions_file="sample.txt" in answer.lower(),
                    unchanged=path.read_text() == expected,
                )
                row["stage"] = "worker"
                row["timed_out"] = observed >= deadline
                if t["attempt_id"]:
                    store = app.app.state.runtime.store
                    with store.lock:
                        attempt = store.db.execute(
                            "SELECT result FROM collaboration_attempts WHERE id=?", (t["attempt_id"],)
                        ).fetchone()
                        if attempt and attempt[0]:
                            row["finish_reason"] = json.loads(attempt[0]).get("finish_reason")
                if t["state"] == "active":
                    cancelled = call("cancel_task", task_id=key, expected_version=t["state_version"])
                    row["cancelled"] = cancelled["state"] == "cancelled"
            row["total_s"] = round(time.perf_counter() - start, 3)
            return row


def plan(lead, worker):
    delivery = (
        "The worker has mcp__hub__read to read the file."
        if worker == "claude"
        else "The file content is provided in the JSON files map under key sample.txt. No tools or disk access."
    )
    prompt = (
        f"You are the Lead. Delegate a read-only task to {worker}. Write one short English imperative "
        "instructing it to read sample.txt and report only its exact 16 hexadecimal digits without formatting. "
        f"{delivery} Mention only this delivery mechanism. "
        "Return only the task instruction. Never read any file or call tools yourself."
    )
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        if lead == "claude":
            runner = ClaudeCodeRunner()
            profile = local_profile()
            env = runner.environment(
                SimpleNamespace(provider_profile_ref=digest(profile), model=profile["ANTHROPIC_MODEL"])
            )
            cmd = [
                str(runner.cli),
                "-p",
                "--bare",
                "--tools",
                "",
                "--no-session-persistence",
                "--output-format",
                "json",
                "--strict-mcp-config",
                "--mcp-config",
                '{"mcpServers":{}}',
            ]
        else:
            cmd, env = ProposalRunner(lead).prepare(root)
            if lead == "cursor":
                cmd[-1] = prompt
                prompt = ""
        code, output, _ = _run_command(cmd, root, env, prompt, Event(), 150)
        if code:
            raise RuntimeError("lead_cli_failed")
        if lead == "claude":
            answer = json.loads(output)["result"]
        else:
            answer, _ = _result(lead, output)
        if not answer or "sample.txt" not in answer or len(answer) > 600:
            raise ValueError("lead_contract")
        return answer


def run_case(lead, worker, host_goal=None):
    started = time.perf_counter()
    stage = "lead"
    row = dict(lead=lead, worker=worker, verified=False, host=bool(host_goal))
    try:
        goal = host_goal or plan(lead, worker)
        row["lead_s"] = round(time.perf_counter() - started, 3)
        stage = "hub"
        row.update(measure(lead, worker, goal))
    except Exception as exc:
        row.update(stage=stage, error=type(exc).__name__)
    row["elapsed_s"] = round(time.perf_counter() - started, 3)
    return row


if __name__ == "__main__":
    logging.disable(logging.CRITICAL)
    parser = argparse.ArgumentParser()
    parser.add_argument("--worker", choices=["claude", "cursor", "codex"], required=True)
    parser.add_argument("--lead", choices=["claude", "cursor", "codex"], required=True)
    parser.add_argument("--goal", help="Instruction from the live Codex host instead of starting the CLI")
    args = parser.parse_args()
    if args.lead == args.worker or (args.goal and args.lead != "codex"):
        parser.error("use distinct agents and supply --goal only from the Codex host")
    Path("work").mkdir(exist_ok=True)
    row = run_case(args.lead, args.worker, args.goal)
    print(json.dumps(row), flush=True)
    raise SystemExit(0 if row["verified"] else 1)
