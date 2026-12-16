"""Prepare synthetic sources only. Does not edit any AI client configuration."""

import argparse
from pathlib import Path

from memory_hub.models import Source
from memory_hub.config import HubConfig, InstanceLock
from memory_hub.storage.store import HubStore


parser = argparse.ArgumentParser()
parser.add_argument("--data-dir", default=".memory-hub-demo")
args = parser.parse_args()
root = Path(args.data_dir).resolve()
if root.exists():
    parser.error("demo directory already exists; choose a new --data-dir")
config = HubConfig.initialize(root)
with InstanceLock(root):
    store = HubStore(config.db_path)
    pid = store.create_project("Memory Hub 演示", [])
    store.create_topic(pid, "登录功能", ["验证码"])
    store.close()
    examples = Path(__file__).resolve().parents[1] / "examples/demo"
    config.sources = [Source(tool, str(examples / (tool + ".jsonl")), pid) for tool in ("codex", "cursor")]
    config.save()
print(f"Synthetic demo ready: {root}")
print(f"Project ID: {pid}")
print(f'memory-hub --data-dir "{root}" serve')
