import argparse
import json
from pathlib import Path
import sqlite3
import sys
from urllib.request import Request
from urllib.error import HTTPError

import uvicorn

from .api.app import create_app
from .config import HubConfig, InstanceLock
from .storage.migrations import SCHEMA_VERSION


def output(value):
    print(json.dumps(value, ensure_ascii=False, indent=2))


def main(argv=None):
    parser = argparse.ArgumentParser(description="Local cross-tool Memory Hub")
    parser.add_argument("--data-dir", default=".memory-hub")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("init")
    sub.add_parser("serve")
    sub.add_parser("status")
    sub.add_parser("scan")
    sub.add_parser("client-config")
    open_ui = sub.add_parser('open', help='open the authenticated local management client')
    open_ui.add_argument('--no-browser', action='store_true', help='print the private short-lived launch URL')
    action = sub.add_parser("admin", help="send a JSON management action to the running local service")
    action.add_argument("--json", required=True)
    action.add_argument("--output", help="save response locally; .md exports readable conversation text")
    restore = sub.add_parser("restore", help="restore a backup while the service is stopped")
    restore.add_argument("--backup", required=True)
    args = parser.parse_args(argv)
    try:
        if args.command == "init":
            output(HubConfig.initialize(args.data_dir).public())
            return 0
        config = HubConfig.load(args.data_dir)
        if args.command == "serve":
            uvicorn.run(
                create_app(config), host="127.0.0.1", port=config.port, log_level="warning", access_log=False
            )
        elif args.command == "client-config":
            token = config.read_token
            url = f"http://127.0.0.1:{config.port}/mcp"
            output(
                {
                    "cursor": {
                        "mcpServers": {
                            "memory-hub": {"url": url, "headers": {"Authorization": "Bearer " + token}}
                        }
                    },
                    "codex": {"url": url, "bearer_token_env_var": "MEMORY_HUB_READ_TOKEN"},
                    "note": "Use read.token as MEMORY_HUB_READ_TOKEN in Codex process environment. "
                    "This command displays a read credential; do not publish output.",
                }
            )
        elif args.command == "restore":
            source = Path(args.backup).resolve()
            if not source.is_file() or source == config.db_path.resolve():
                raise ValueError("backup must be an existing separate SQLite file")
            with InstanceLock(config.data_dir):
                with sqlite3.connect(f"file:{source.as_posix()}?mode=ro", uri=True) as src:
                    if src.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                        raise ValueError("backup integrity check failed")
                    if src.execute("PRAGMA user_version").fetchone()[0] not in range(1, SCHEMA_VERSION + 1):
                        raise ValueError("unsupported backup schema")
                    with sqlite3.connect(config.db_path) as dst:
                        src.backup(dst)
            output(
                {
                    "status": "restored",
                    "note": "Backup may contain formerly deleted history; review before starting.",
                }
            )
        else:
            body = (json.loads(args.json) if args.command == "admin" else
                    {'action': 'ui_ticket'} if args.command == 'open' else {"action": "scan"})
            status = args.command == "status"
            url = f"http://127.0.0.1:{config.port}/admin/" + ("status" if status else "action")
            req = Request(
                url,
                data=None if status else json.dumps(body).encode(),
                headers={"Authorization": "Bearer " + config.admin_token, "Content-Type": "application/json"},
            )
            # Do not forward local credentials through configured HTTP proxies.
            from urllib.request import ProxyHandler, build_opener

            with build_opener(ProxyHandler({})).open(req, timeout=120) as response:
                result = json.load(response)
            if args.command == 'open':
                if args.no_browser:
                    output({'url': result['url'], 'note': 'Private one-use URL; expires in 60 seconds.'})
                else:
                    import webbrowser
                    webbrowser.open(result['url'])
                    output({'status': 'browser_opened', 'note': 'Launch ticket expires in 60 seconds.'})
            elif getattr(args, "output", None):
                path = Path(args.output)
                if path.exists():
                    raise ValueError("output exists; choose a new filename")
                if path.suffix == ".md" and "messages" in result:
                    text = f"# {result['project']['name']}\n\n" + "\n\n".join(
                        f"## {m['role']} · {m['timestamp']}\n\nSource: {m['source']} @ {m['position']}\n\n{m['text']}"
                        for m in result["messages"]
                    )
                else:
                    text = json.dumps(result, ensure_ascii=False, indent=2)
                path.write_text(text, encoding="utf-8")
                output({"saved": str(path.resolve())})
            else:
                output(result)
        return 0
    except HTTPError as exc:
        output({"error": exc.read().decode(errors="replace"), "http_status": exc.code})
        return 1
    except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
        output({"error": str(exc)})
        return 1


if __name__ == "__main__":
    sys.exit(main())
