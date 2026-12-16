"""Synthetic local benchmark. Writes only a new directory, never real conversations."""

import argparse
import asyncio
import json
import os
from pathlib import Path
import platform
import socket
import statistics
import subprocess
import sys
import time

import httpx
import psutil
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from memory_hub.config import HubConfig
from memory_hub.storage.store import HubStore


def service_rss(pid):
    root = psutil.Process(pid)
    return sum(p.memory_info().rss for p in [root, *root.children(recursive=True)]) / 2**20


async def measure(config, project, process):
    url = f"http://127.0.0.1:{config.port}"
    async with httpx.AsyncClient(trust_env=False) as http:
        for _ in range(100):
            if process.poll() is not None:
                raise RuntimeError("benchmark service exited")
            try:
                if (await http.get(url + "/health", timeout=0.3)).status_code == 200:
                    break
            except httpx.TransportError:
                pass
            await asyncio.sleep(0.1)
        else:
            raise RuntimeError("benchmark service did not start")
    metrics = {"idle_service_rss_mib": service_rss(process.pid)}
    times = []
    async with httpx.AsyncClient(
        headers={"Authorization": "Bearer " + config.read_token}, trust_env=False
    ) as http:
        async with streamable_http_client(url + "/mcp", http_client=http) as (read, write, _):
            async with ClientSession(read, write) as session:
                await session.initialize()
                for i in range(105):
                    start = time.perf_counter()
                    result = await session.call_tool(
                        "search_context",
                        {
                            "project_id": project,
                            "query": ["验证码", "auth_timeout", "部署", "benchmark_id"][i % 4],
                        },
                    )
                    if result.isError:
                        raise RuntimeError("MCP benchmark query failed")
                    if i >= 5:
                        times.append((time.perf_counter() - start) * 1000)
    metrics.update(
        warm_mcp_queries=100,
        search_p50_ms=statistics.median(times),
        search_p95_ms=sorted(times)[94],
        warm_service_rss_mib=service_rss(process.pid),
    )
    return metrics


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--directory", required=True)
    parser.add_argument("--messages", type=int, default=50000)
    args = parser.parse_args()
    root = Path(args.directory).resolve()
    root.mkdir(parents=True, exist_ok=False)
    config = HubConfig.initialize(root)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        config.port = sock.getsockname()[1]
    config.save()
    store = HubStore(config.db_path)
    project = store.create_project("synthetic-benchmark", [])
    start = time.perf_counter()
    peak = 0
    with store.transaction():
        for i in range(args.messages):
            store.add_message(
                project,
                "load",
                "codex",
                str(i),
                "user",
                f"项目讨论 benchmark_id {i}。验证码有效期5分钟，auth_timeout配置；部署前核对用户修改，尚未运行测试。"
                * 2,
                source="synthetic",
                position=i,
            )
            if i % 1000 == 0:
                peak = max(peak, psutil.Process().memory_info().rss / 2**20)
            if (i + 1) % 10000 == 0:
                print(f"Indexed {i + 1} synthetic messages", flush=True)
    load_seconds = time.perf_counter() - start
    text_range = list(
        store.db.execute("SELECT min(length(text)), max(length(text)) FROM messages").fetchone()
    )
    store.close()
    env = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src")}
    proc = subprocess.Popen(
        [sys.executable, "-m", "memory_hub", "--data-dir", str(root), "serve"],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        result = asyncio.run(measure(config, project, proc))
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)
    result.update(
        messages=args.messages,
        text_chars_range=text_range,
        synthetic=True,
        load_seconds=load_seconds,
        sampled_ingest_process_peak_rss_mib=peak,
        sqlite_mib=config.db_path.stat().st_size / 2**20,
        python=platform.python_version(),
        os=platform.platform(),
        cpu=platform.processor(),
        external_model=False,
    )
    output = root / "metrics.json"
    output.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
