"""Standalone PyInstaller entry for the stdlib-only Memory Hub hook bridge."""

from memory_hub.integrations.hooks import cli_main

if __name__ == '__main__':
    raise SystemExit(cli_main())
