"""Human-only controls. LocalAuth checks the session, Origin and CSRF before dispatch."""

import sqlite3
import sys
from dataclasses import replace
from hashlib import sha256
from pathlib import Path

from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse, Response

from ..collaboration_models import ExecutionPolicy
from ..common import canonical
from ..integrations.collaboration_policy import (
    digest,
    encode,
    require,
    resolve_rules,
    rules_digest,
    validate_policy,
    verify_local_grant,
)
from ..integrations.runners.claude import ClaudeCodeRunner, local_profile
from ..integrations.task_workspace import checked_path
from ..runtime import ServiceUnavailable, require_runtime
from .collaboration import CollaborationAPI


def preview(api, p, body):
    root = body["root"]
    paths = body["paths"]
    checks = body["checks"]
    require(
        isinstance(paths, list)
        and paths
        and all(isinstance(v, str) for v in paths)
        and len(set(paths)) == len(paths)
    )
    require(isinstance(checks, list) and set(checks) <= set(paths) and len(set(checks)) == len(checks))
    with api.runtime.store.lock:
        require(
            canonical(root) in api.runtime.store.projects.mapped_paths(p)
            and api.runtime.store.projects.resolve(root) == p
        )
    require(Path(root).is_absolute() and Path(root).resolve() == Path(root))
    for path in paths:
        checked_path(Path(root), path)
    require(all(path.endswith(".py") and not path.startswith("-") for path in checks))
    try:
        runners = body.get("runners", [body.get("runner", "claude")])
        agent_registry = getattr(api.runtime, "agent_registry", None)
        known_runners = (
            set(agent_registry.list_execute_ids()) | {"claude", "codex", "cursor"}
            if agent_registry is not None
            else {"claude", "codex", "cursor"}
        )
        require(isinstance(runners, list) and 0 < len(runners) <= 3
                and len(runners) == len(set(runners)) and set(runners) <= known_runners)
        profile = local_profile() if "claude" in runners else {"runners": runners}
        model = profile["ANTHROPIC_MODEL"] if "claude" in runners else "cli-default"
        commands = tuple(
            (f"syntax-{i + 1}", (sys.executable, "-I", "-S", "-m", "py_compile", name))
            for i, name in enumerate(checks)
        )
        mode = body.get("mode", "manual")
        require(mode in ("manual", "semi", "autonomous"))
        lead_digest = ""
        if mode != "manual":
            with api.runtime.store.lock:
                lead_digest = api.tasks._one(
                    "SELECT token_digest FROM collaboration_leads WHERE project_id=? AND id=? AND revoked_at IS NULL",
                    p, body["lead_id"],
                )["token_digest"]
        policy = ExecutionPolicy(
            root,
            tuple(runners),
            digest(profile),
            model,
            tuple(paths),
            tuple(dict(commands)),
            rules_digest(root, paths),
            command_argv=commands,
            mode=mode, preapproved=bool(lead_digest), approved_lead_digest=lead_digest,
            expires_at=body.get("expires_at", 0), auto_accept=body.get("auto_accept", False),
            reviewer=body.get("reviewer", ""),
            codex_auto_review=body.get("codex_auto_review", False),
        )
        validate_policy(policy)
        if "claude" in runners:
            ClaudeCodeRunner(profile=lambda: profile).environment(policy)
        for name in set(runners) - {"claude"}:
            if agent_registry is not None and agent_registry.has_execute(name):
                agent_registry.get_execute(name).probe(policy)
            else:
                api.runtime.collaboration_worker.registry.resolve(name).probe(policy)
    except (KeyError, TypeError, ValueError, OSError, RuntimeError) as exc:
        raise ValueError("请检查所选执行器的安装、模型配置、授权有效期和项目规则。") from exc
    return policy, dict(
        digest=digest(policy), mode=mode, auto_accept=policy.auto_accept,
        lead_id=body.get("lead_id") if lead_digest else None, expires_at=policy.expires_at,
        root=root,
        runner=runners[0], runners=runners,
        model=model,
        paths=paths,
        rules=list(resolve_rules(root, paths)),
        checks=dict(zip(policy.allowed_commands, checks, strict=True)),
        reviewer=policy.reviewer,
        codex_auto_review=policy.codex_auto_review,
        attempt_seconds=policy.attempt_seconds,
        total_seconds=policy.total_seconds,
        rework_limit=policy.rework_limit,
    )


def capability(enabled):
    if not enabled:
        return {"status": "disabled", "reason": "未启用协作策略"}
    return {"status": "ready", "reason": "已启用本机审批"}


def read_routes(slot):
    fields = {
        "tasks": {"view", "query", "cursor", "limit"},
        "task": {"task_id", "revision"},
        "events": {"task_id", "after_seq", "limit"},
        "evidence": {"task_id", "evidence_id", "cursor", "max_chars"},
    }

    def read(kind, q):
        runtime = require_runtime(slot)
        api = CollaborationAPI(runtime, None)
        require(len(q.multi_items()) == len(q) and set(q) <= fields[kind] | {"project_id"})
        p = q["project_id"]
        if kind == "tasks":
            return api.list_tasks(
                p,
                view=q.get("view", "board"),
                query_text=q.get("query", "").strip(),
                cursor=q.get("cursor"),
                limit=int(q.get("limit", 50)),
            )
        key = q["task_id"]
        if kind == "events":
            return api.events(p, key, after_seq=int(q.get("after_seq", 0)), limit=int(q.get("limit", 50)))
        if kind == "evidence":
            return api.evidence(
                p,
                key,
                q["evidence_id"],
                cursor=q.get("cursor"),
                max_chars=int(q.get("max_chars", 12000)),
            )
        with runtime.store.lock:
            if "revision" in q:
                revision = int(q["revision"])
                return api.revision(p, key, revision)
            task = runtime.collaboration_loop.detail(p, key)
            return dict(task, **api.tasks.board_context(p, key, task["revision"]))

    def route(kind):
        def get(request):
            try:
                result = read(kind, request.query_params)
                require(len(encode(result)) <= 200000)
                return JSONResponse(result)
            except ServiceUnavailable:
                return JSONResponse({"error": "本机服务正在启动"}, status_code=503)
            except (ValueError, KeyError, TypeError, OverflowError, RecursionError):
                return JSONResponse({"error": "项目、任务或分页参数不可用，请刷新后重试。"}, status_code=400)
            except (sqlite3.Error, OSError):
                return JSONResponse({"error": "暂时无法读取本机协作记录。"}, status_code=503)

        return ("collaboration-" + kind, get, ["GET"])

    return [route(kind) for kind in fields]


def endpoint(slot, browser):
    async def handle(request):
        runtime = require_runtime(slot)
        api = CollaborationAPI(runtime, browser)
        c = api.tasks
        loop = runtime.collaboration_loop
        b = await request.json()
        p = b["project_id"]
        op = b["operation"]
        version = b.get("expected_version")
        key = b.get("task_id")

        def grant(action, v, subject):
            return verify_local_grant(browser, request.scope, p, action, v, subject)

        if op == "status":
            with runtime.store.lock:
                policy = c.policy(p)
                current = policy["policy"] if policy else {}
                page = api.list_tasks(p, cursor=b.get("cursor"), limit=25)
                return JSONResponse(
                    dict(
                        revision=policy["revision"] if policy else 0,
                        enabled=current.get("enabled", False),
                        runners=current.get("allowed_runners", ["claude"]),
                        runner=current.get("allowed_runners", ["claude"])[0],
                        model=current.get("model", ""),
                        root=current.get("registered_root", ""),
                        paths=current.get("allowed_paths", []),
                        checks={name: argv[-1] for name, argv in current.get("command_argv", [])},
                        mode=current.get("mode", "legacy"), auto_accept=current.get("auto_accept", False),
                        expires_at=current.get("expires_at", 0),
                        lead_id=next((r["id"] for r in c._sql(
                            "SELECT id FROM collaboration_leads WHERE project_id=? AND token_digest=? AND revoked_at IS NULL",
                            p, current.get("approved_lead_digest", ""))), ""),
                        reviewer=current.get("reviewer", ""),
                        codex_auto_review=current.get("codex_auto_review", False),
                        leads=c.leads(p),
                        **page,
                    )
                )
        if op == "detail":
            return JSONResponse(loop.detail(p, key))
        if op in ("preview", "configure"):
            policy, info = await run_in_threadpool(preview, api, p, b)
            if op == "preview":
                return JSONResponse(info)
            require(info["digest"] == b["preview_digest"], "配置已变化，请重新预览。")
            row = api.configure(request.scope, p, policy, b["expected_revision"])
            return JSONResponse(dict(revision=row["revision"]))
        if op == "disable":
            policy = ExecutionPolicy(**c.policy(p)["policy"])
            row = api.configure(request.scope, p, replace(policy, enabled=False), b["expected_revision"])
            runtime.collaboration_worker.wake.set()
            return JSONResponse(dict(revision=row["revision"]))
        if op == "issue_lead":
            return JSONResponse(c.issue_lead(p, b["label"], grant(op, 0, digest(b["label"]))))
        if op == "revoke_lead":
            return JSONResponse(c.revoke_lead(p, b["lead_id"], grant(op, 0, b["lead_id"])))
        if op == "approve":
            result = api.approve(request.scope, p, key, version)
        elif op == "accept_changes":
            result = await loop._perform(loop.accept_changes, p, key, version, grant(op, version, key))
        elif op == "retry_review":
            result = c.retry_auto_review(p, key, version, grant(op, version, key))
        elif op in ("reject", "cancel"):
            if op == "reject":
                require(c.get_task(p, key)["state"] == "proposed")
            result = api.local_cancel(request.scope, p, key, version)
        elif op == "resume":
            with runtime.store.transaction():
                c._task(p, key, version)
                c._grant(grant(op, version, key), p, op, version, key)
                result = c.resume_task(p, key, version)
        elif op == "patch":
            path = await run_in_threadpool(loop.patch, p, key)
            data = await run_in_threadpool(path.read_bytes)
            require(
                len(data) <= 16 * 1024**2
                and sha256(data).hexdigest() == c.journal(p, key)["plan"]["patch_digest"]
            )
            return Response(
                data,
                media_type="application/octet-stream",
                headers={"Content-Disposition": "attachment; filename=changes.patch"},
            )
        elif op == "accept_patch":
            result = await loop.accept_patch(p, key, version, grant("patch", version, b["integration_id"]))
        else:
            raise ValueError("未知协作操作")
        runtime.collaboration_worker.wake.set()
        return JSONResponse(result)

    async def safe_handle(request):
        try:
            return await handle(request)
        except (
            ValueError,
            KeyError,
            TypeError,
            OverflowError,
            OSError,
            sqlite3.Error,
            RecursionError,
        ) as exc:
            if str(exc) in {
                "配置已变化，请重新预览。",
                "请检查所选执行器的安装、模型配置、授权有效期和项目规则。",
            }:
                return JSONResponse({"error": str(exc)}, status_code=400)
            if str(exc) == "stale state version":
                return JSONResponse({"error": "任务已更新，请刷新后重新核对。"}, status_code=400)
            return JSONResponse(
                {"error": "操作未完成，请核对任务状态、本机配置和执行范围。"}, status_code=400
            )

    return safe_handle
