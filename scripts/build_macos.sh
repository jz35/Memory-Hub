#!/bin/bash
# Build a personal-use app on macOS. No signing account or administrator required.
set -euo pipefail
if [[ "$(uname -s)" != Darwin ]]; then
  echo 'Build this app on macOS.' >&2
  exit 1
fi
RepoRoot="$(cd "$(dirname "$0")/.." && pwd)"
cd "$RepoRoot"
BuildPython="${MEMORY_HUB_BUILD_PYTHON:-python3.11}"
BuildVenv="$RepoRoot/.desktop-build-venv-macos"
Install=false
if [[ "${1:-}" == --install ]]; then
  Install=true
elif [[ $# -gt 0 ]]; then
  echo 'Usage: scripts/build_macos.sh [--install]' >&2
  exit 2
fi
if [[ ! -x "$BuildVenv/bin/python" ]]; then
  "$BuildPython" -m venv "$BuildVenv"
fi
Python="$BuildVenv/bin/python"
"$Python" -c 'import platform, sys; assert sys.version_info >= (3, 11); assert platform.machine() in ("arm64", "x86_64")'
"$Python" -m pip install -e '.[desktop,dev]' 'setuptools<81' 'pyinstaller>=6.16,<7'
(cd frontend && npm ci && npm run build)
mkdir -p work
"$Python" -m pytest -q
"$Python" -m ruff check src tests scripts packaging
"$Python" packaging/macos/make_icon.py
"$Python" -m PyInstaller --noconfirm --clean packaging/macos/MemoryHub.spec
App="$RepoRoot/dist/Memory Hub.app"
"$App/Contents/MacOS/MemoryHub" --self-test --report "$RepoRoot/dist/macos-self-test.json"
printf '{}' | "$App/Contents/MacOS/memory-hub-hook" --data-dir "$RepoRoot/work/hook-smoke" --tool codex
"$App/Contents/MacOS/memory-hub-hook" --status --data-dir "$RepoRoot/work/hook-smoke" | grep -q '"offline"'
/usr/bin/codesign --verify --deep --strict "$App"
/usr/bin/ditto -c -k --sequesterRsrc --keepParent "$App" "$RepoRoot/dist/MemoryHub-macOS-$(uname -m).zip"
echo "Built and self-tested: $App"
if $Install; then
  /bin/bash "$RepoRoot/scripts/install_macos.sh"
fi
