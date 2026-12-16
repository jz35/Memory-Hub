"""One fixed proposal over loopback MCP with a separate human approval channel."""
import asyncio
from contextlib import asynccontextmanager
from http.cookies import SimpleCookie
import hashlib
import json
from pathlib import Path
import secrets
import socket
import time
from types import SimpleNamespace
from typing import Any

from mcp.server.fastmcp import FastMCP
from starlette.applications import Starlette
from starlette.responses import HTMLResponse, JSONResponse, Response
from starlette.routing import Mount, Route
import uvicorn

from memory_hub.api.auth import LocalAuth
from memory_hub.api.web import BrowserSessions

GOAL = "Fix add in src/calculator.py and run the fixed tests"
PAGE = Path(__file__).with_name("probe_collaboration_approval.html")


class ProbeBrowser(BrowserSessions):
    def authenticate(self, scope, headers):
        # All loopback ports share cookies. Never use the installed Hub's cookie.
        cookies = SimpleCookie(headers.get("cookie", ""))
        value = cookies.get("p03_session")
        scoped = "mh_session=" + value.value if value else ""
        return super().authenticate(scope, dict(headers, cookie=scoped))


class Probe:
    def __init__(self, directory, worker, notify):
        self.directory = directory
        self.worker, self.notify = worker, notify
        self.id = secrets.token_hex(8)
        self.config = SimpleNamespace(port=0, read_token=secrets.token_urlsafe(), admin_token=secrets.token_urlsafe())
        self.browser = ProbeBrowser(self.config)
        self.state = "new"
        self.starts = 0
        self.finished = asyncio.Event()
        self.decision = asyncio.Event()
        self.evidence = self.verdict = self.job = None
        self.notification = "none"
        self.start = time.monotonic()

    def record(self, event, **data):
        row = dict(event=event, seconds=round(time.monotonic()-self.start, 3), **data)
        with (self.directory / "events.jsonl").open("a", encoding="utf-8") as log:
            print(json.dumps(row), file=log)

    def status(self):
        return dict(task_id=self.id, state=self.state, starts=self.starts,
                    notification=self.notification, verdict=self.verdict)

    def require(self, task_id):
        if task_id != self.id or self.state == "new":
            raise ValueError("Unknown task")

    async def execute(self):
        try:
            evidence = await self.worker()
            digest = hashlib.sha256(json.dumps(evidence, sort_keys=True).encode()).hexdigest()
            self.evidence = dict(evidence, digest=digest)
            (self.directory / "result.json").write_text(json.dumps(self.evidence, indent=2), encoding="utf-8")
            self.state = "review" if evidence["passed"] else "failed"
            self.record("worker_returned", state=self.state)
            if self.state == "review":
                try:
                    self.notification = await self.notify()
                except Exception:
                    self.notification = "failed"
                self.record("notification", status=self.notification)
        except Exception as exc:
            self.state = "failed"
            self.record("worker_exception", category=type(exc).__name__)
        finally:
            self.finished.set()

    async def session(self, request):
        ticket = (await request.json()).get("ticket")
        pair = self.browser.exchange(ticket) if isinstance(ticket, str) else None
        if not pair:
            return JSONResponse({}, 401)
        token, session = pair
        response = JSONResponse({"csrf": session["csrf"]})
        response.set_cookie("p03_session", token, httponly=True, samesite="strict", path="/api/ui/p03/", max_age=900)
        return response

    async def decide(self, request):
        action = request.path_params["action"]
        if action not in ("approve", "reject"):
            return JSONResponse({}, 404)
        if self.state != "proposed":
            same = (self.starts == 1 if action == "approve" else self.state == "rejected")
            return JSONResponse(self.status(), 200 if same else 409)
        # No await between checking the proposal and acquiring the only execution slot.
        if action == "approve":
            self.state = "running"
            self.starts += 1
            self.record("browser_approved")
            self.job = asyncio.create_task(self.execute())
        else:
            self.state = "rejected"
            self.record("browser_rejected")
            self.finished.set()
        self.decision.set()
        return JSONResponse(self.status())

    def app(self):
        hub = self
        mcp = FastMCP("P03", stateless_http=True, json_response=True, log_level="ERROR")

        @mcp.tool()
        async def start_task(request_id: str, goal: str, approved: bool = False) -> dict[str, Any]:
            """Propose the single fixture. Client-supplied approval carries no authority."""
            if request_id != "probe-1" or goal != GOAL:
                raise ValueError("Only the fixed task is supported")
            if hub.state == "new":
                hub.state = "proposed"
                hub.record("proposed")
            return hub.status()

        @mcp.tool()
        async def get_task(task_id: str) -> dict[str, Any]:
            hub.require(task_id)
            return hub.status()

        @mcp.tool()
        async def wait_task(task_id: str, timeout_s: float) -> dict[str, Any]:
            hub.require(task_id)
            if not 0 < timeout_s <= 10:
                raise ValueError("Wait outside limits")
            try:
                await asyncio.wait_for(hub.finished.wait(), timeout_s)
                return dict(hub.status(), timeout=False)
            except TimeoutError:
                hub.record("wait_timeout", state=hub.state)
                return dict(hub.status(), timeout=True)

        @mcp.tool()
        async def read_task_evidence(task_id: str) -> dict[str, Any]:
            hub.require(task_id)
            if not hub.evidence:
                raise ValueError("No evidence")
            return hub.evidence

        @mcp.tool()
        async def submit_review(task_id: str, digest: str, verdict: str) -> dict[str, Any]:
            hub.require(task_id)
            if (hub.state not in ("review", "reviewed") or digest != hub.evidence["digest"]
                    or verdict not in ("approved", "changes_requested") or hub.verdict not in (None, verdict)):
                raise ValueError("Review mismatch")
            if not hub.verdict:
                hub.verdict = verdict
                hub.state = "reviewed"
                hub.record("review", verdict=verdict, digest=digest)
            return hub.status()

        @asynccontextmanager
        async def lifespan(app):
            async with mcp.session_manager.run():
                yield

        async def page(request):
            # The single-file fixture is served as separate resources under the existing CSP.
            html = PAGE.read_text(encoding="utf-8")
            for tag, ext, mime, replacement in (
                ("style", "css", "text/css", '<link rel="stylesheet" href="/ui/page.css">'),
                ("script", "js", "text/javascript", '<script src="/ui/page.js"></script>'),
            ):
                start, body = html.split("<" + tag + ">", 1)
                data, end = body.split("</" + tag + ">", 1)
                if request.url.path == "/ui/page." + ext:
                    return Response(data, media_type=mime)
                html = start + replacement + end
            return HTMLResponse(html)

        async def status(request):
            return JSONResponse(hub.status())

        routes = [Route("/ui/{asset:path}", page),
                  Route("/api/ui/session", self.session, methods=["POST"]),
                  Route("/api/ui/p03/status", status),
                  Route("/api/ui/p03/{action}", self.decide, methods=["POST"]),
                  Mount("/", app=mcp.streamable_http_app())]
        return LocalAuth(Starlette(routes=routes, lifespan=lifespan), self.config, self.browser)


@asynccontextmanager
async def serve(hub):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        hub.config.port = sock.getsockname()[1]
        hub.base = f"http://127.0.0.1:{hub.config.port}"
        server = uvicorn.Server(uvicorn.Config(hub.app(), log_level="error", access_log=False,
                                               proxy_headers=False, ws="none"))
        running = asyncio.create_task(server.serve(sockets=[sock]))
        try:
            async with asyncio.timeout(10):
                while not server.started:
                    if running.done():
                        raise RuntimeError("Server unavailable")
                    await asyncio.sleep(0.02)
            yield
        finally:
            if hub.job:
                await hub.job
            server.should_exit = True
            await running
