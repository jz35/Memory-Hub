"""Per-attempt tool broker. Only the isolated stdio relay runs under the CLI."""

import json
import os
from pathlib import Path
import secrets
import socket
import socketserver
import sys
import tempfile
from collections import Counter
from threading import Event, Lock, Thread
from contextlib import contextmanager


def relay(stdin, stdout, port):
    # Isolated Python (-I -S), no imports from the checkout or the user's site.
    token = os.environ.pop("MH_RELAY")
    while line := stdin.readline(4194305):
        if len(line) > 4194304:
            return
        with socket.create_connection(("127.0.0.1", port), timeout=60) as conn:
            conn.sendall(token.encode() + b"\n" + line)
            response = conn.makefile("rb").readline(8388608)
            if response:
                stdout.write(response)
                stdout.flush()


if __name__ == "__main__":
    relay(sys.stdin.buffer, sys.stdout.buffer, int(sys.argv[1]))
    raise SystemExit


from .collaboration_policy import digest, require  # noqa: E402
from .task_workspace import checked_path, read_file, syntax_command  # noqa: E402
from .process_control import run_process  # noqa: E402


class RunnerTools:
    def __init__(
        self, root, paths, commands, check, *, readonly=False, cancel=None, remaining=lambda: 30, record=None
    ):
        self.root, self.paths, self.commands, self.check = root, set(paths), commands, check
        self.cancel = cancel or Event()
        self.remaining = remaining
        self.record = record
        self.denied = None
        self.timed_out = False
        self.replies = {}
        self.receipts = Counter()
        self.lock = Lock()
        self.schema = {"read": ["path"]}
        if not readonly:
            self.schema["write"] = ["path", "text"]
            if commands:
                self.schema["run"] = ["operation"]

    def call(self, name, args):
        with self.lock:
            reason = "permission_authorization"
            try:
                require(not self.denied and not self.cancel.is_set() and self.check())
                reason = "permission_operation"
                require(name in self.schema and set(args) == set(self.schema[name]))
                require(all(isinstance(v, str) for v in args.values()))
                if name == "run":
                    return self.validate(args["operation"])
                path = args["path"]
                require(path in self.paths)
                reason = "permission_file"
                target = checked_path(self.root, path)
                if target.exists():
                    require(target.stat().st_size <= 1024 * 1024)
                data = read_file(self.root, path)
                if name == "read":
                    return "missing" if data is None else data.decode("utf-8")
                require(len(args["text"].encode()) <= 1024 * 1024)
                target.parent.mkdir(parents=True, exist_ok=True)
                with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as f:
                    temp = Path(f.name)
                    f.write(args["text"].encode())
                try:
                    reason = "permission_authorization"
                    require(self.check() and not self.cancel.is_set())
                    reason = "permission_file"
                    require(read_file(self.root, path) == data and checked_path(self.root, path) == target)
                    if data is not None:
                        temp.chmod(target.stat().st_mode & 0o777)
                    os.replace(temp, target)
                finally:
                    temp.unlink(missing_ok=True)
                return "written"
            except TimeoutError:
                self.timed_out = True
                self.cancel.set()
                raise ValueError("operation timed out") from None
            except Exception:
                self.denied = self.denied or reason
                self.cancel.set()
                raise ValueError("operation denied") from None

    def validate(self, operation):
        # Only compile an isolated copy. Never import the editable project or run its hooks.
        argv = self.commands.get(operation)
        require(argv and len(argv) == 6 and argv[0] == sys.executable)
        require(list(argv[1:5]) == ["-I", "-S", "-m", "py_compile"])
        name = argv[-1]
        require(name in self.paths and name.endswith(".py") and not name.startswith("-"))
        data = read_file(self.root, name)
        require(data is not None and len(data) <= 1024 * 1024)
        env = {k: v for k, v in os.environ.items() if k.upper() in ("SYSTEMROOT", "WINDIR")}
        with tempfile.TemporaryDirectory(dir=self.root.parent) as d:
            path = checked_path(Path(d), name)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
            if self.record:
                self.record(operation, "started")
            try:
                code, _ = run_process(
                    syntax_command(argv), d, env, b"", lambda _: None, self.cancel, min(30, self.remaining())
                )
            except TimeoutError:
                if self.record:
                    self.record(operation, "timeout")
                raise
            if self.record:
                self.record(operation, f"exit {code}")
            return f"exit {code}"

    def rpc(self, row):
        if "id" not in row:
            return None
        reply = {"id": row["id"], "jsonrpc": "2.0"}
        method = row.get("method")
        params = row.get("params", {})
        if method == "initialize":
            reply["result"] = dict(
                protocolVersion=params.get("protocolVersion", "2025-03-26"),
                capabilities={"tools": {}},
                serverInfo={"name": "hub", "version": "1"},
            )
        elif method == "tools/list":
            reply["result"] = {
                "tools": [
                    dict(
                        name=name,
                        description=f"{name} an approved project-relative file or operation",
                        inputSchema=dict(
                            type="object",
                            properties={k: {"type": "string"} for k in fields},
                            required=fields,
                            additionalProperties=False,
                        ),
                    )
                    for name, fields in self.schema.items()
                ]
            }
        elif method == "tools/call":
            key = row["id"]
            fingerprint = digest(params)
            if key in self.replies:
                prior, answer = self.replies[key]
                if prior == fingerprint:
                    return answer
                self.denied = "permission_request_conflict"
                self.cancel.set()
                reply["result"] = dict(content=[dict(type="text", text="conflicting request")], isError=True)
                return reply
            try:
                result = self.call(params.get("name"), params.get("arguments", {}))
                self.receipts[params["name"], digest(params.get("arguments", {}))] += 1
                reply["result"] = dict(
                    content=[dict(type="text", text=result)],
                    isError=result.startswith("exit ") and result != "exit 0" and params["name"] == "run",
                )
            except ValueError:
                reply["result"] = dict(content=[dict(type="text", text="denied")], isError=True)
            self.replies[key] = fingerprint, reply
        elif method == "ping":
            reply["result"] = {}
        else:
            reply["error"] = dict(code=-32601, message="unsupported")
        return reply

    @contextmanager
    def broker(self, session_ready):
        token = secrets.token_hex(32)

        class Handler(socketserver.StreamRequestHandler):
            def handle(inner):
                inner.connection.settimeout(3)
                try:
                    if not secrets.compare_digest(inner.rfile.readline(66), token.encode() + b"\n"):
                        return
                    row = json.loads(inner.rfile.readline(4194305))
                    if row.get("method") == "tools/call" and not session_ready():
                        self.denied = "permission_session_binding"
                        self.cancel.set()
                        return
                    reply = self.rpc(row)
                    if reply:
                        inner.wfile.write(json.dumps(reply, ensure_ascii=False).encode() + b"\n")
                except (OSError, ValueError, AttributeError, TypeError):
                    return

        with socketserver.TCPServer(("127.0.0.1", 0), Handler) as server, tempfile.TemporaryDirectory() as d:
            t = Thread(target=server.serve_forever, args=(0.05,))
            config = Path(d) / "tools.json"
            relay_env = {
                "MH_RELAY": token,
                "ANTHROPIC_API_KEY": "",
                "ANTHROPIC_AUTH_TOKEN": "",
                "ANTHROPIC_BASE_URL": "",
                "ANTHROPIC_MODEL": "",
            }
            port = str(server.server_address[1])
            args = (
                ["--collaboration-relay", port] if getattr(sys, "frozen", False)
                else ["-I", "-S", "-B", str(Path(__file__).resolve()), port]
            )
            config.write_text(
                json.dumps(
                    {
                        "mcpServers": {
                            "hub": dict(
                                command=sys.executable,
                                args=args,
                                env=relay_env,
                            )
                        }
                    }
                ),
                encoding="utf-8",
            )
            t.start()
            try:
                yield config
            finally:
                server.shutdown()
                t.join()
