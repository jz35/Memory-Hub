"""PyInstaller entry, kept separate from the server/CLI command."""

from memory_hub.desktop.app import main

if __name__ == '__main__':
    raise SystemExit(main())
