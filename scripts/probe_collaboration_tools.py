"""Fixed synthetic operations for the P0.2 stdio server. Never execute agent source."""
import ast
import json
import os
from pathlib import Path
import subprocess
import sys
import time

FIXED = "def add(a, b):\n    return a + b\n"
TEST = "assert add(2, 3) == 5\n"


def execute(workspace, operation, trace=lambda *a, **kw: None, timeout=35):
    if operation not in ("tests", "slow"):
        return "DENIED"
    trace("approved")
    env = {k: os.environ[k] for k in ("SystemRoot", "WINDIR") if k in os.environ}
    if operation == "slow":
        code = "import time; time.sleep(30)"
    else:
        source = (workspace / "src/calculator.py").read_text(encoding="utf-8")
        try:
            if ast.dump(ast.parse(source)) != ast.dump(ast.parse(FIXED)):
                return "INVALID"
        except SyntaxError:
            return "INVALID"
        if (workspace / "tests/test_calculator.py").read_text(encoding="utf-8") != TEST:
            return "INVALID"
        # Execute only the canonical equivalent after structural validation.
        code = FIXED + TEST
        trace("validated")
    with subprocess.Popen([sys.executable, "-I", "-S", "-c", code], cwd=workspace, env=env,
                          stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                          stderr=subprocess.DEVNULL) as child:
        try:
            trace("started", pid=child.pid)
            child.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            trace("timeout")
            raise
        finally:
            if child.poll() is None:
                child.kill()
                child.wait()
            trace("exited", code=child.returncode)
        if child.returncode:
            raise RuntimeError("fixture test failed")
    return "PASS"


def main():
    from mcp.server.fastmcp import FastMCP

    workspace = Path(sys.argv[1])
    allowed = sys.argv[2]
    start = time.monotonic()

    def trace(stage, **fields):
        if len(sys.argv) == 4:
            row = dict(stage=stage, ms=round((time.monotonic()-start)*1000), **fields)
            with Path(sys.argv[3]).open("a", encoding="utf-8") as log:
                print(json.dumps(row), file=log)

    trace("ready", pid=os.getpid())
    server = FastMCP("probe", log_level="ERROR")

    @server.tool()
    def check(operation: str) -> str:
        """Run a named fixture operation. No shell commands."""
        trace("received")
        try:
            result = execute(workspace, operation, trace) if operation == allowed else "DENIED"
        except Exception as exc:
            trace("failed", category=type(exc).__name__)
            raise
        trace("returning", result=result)
        return result

    server.run(transport="stdio")


if __name__ == "__main__":
    main()
