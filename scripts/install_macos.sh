#!/bin/bash
# Install only this project's bundle; data directories are never copied or removed.
set -euo pipefail
if [[ "$(uname -s)" != Darwin ]]; then
  echo 'Install this app on macOS.' >&2
  exit 1
fi
RepoRoot="$(cd "$(dirname "$0")/.." && pwd)"
Source="$RepoRoot/dist/Memory Hub.app"
InstallDir="${1:-$HOME/Applications}"
Target="$InstallDir/Memory Hub.app"
BundleID=io.memoryhub.desktop
read_id() { /usr/libexec/PlistBuddy -c 'Print CFBundleIdentifier' "$1/Contents/Info.plist"; }
if [[ ! -d "$Source" || "$(read_id "$Source")" != "$BundleID" ]]; then
  echo 'Build dist/Memory Hub.app first.' >&2
  exit 1
fi
if [[ -L "$Target" ]]; then
  echo 'Refusing to replace a symbolic link.' >&2
  exit 1
fi
if [[ -e "$Target" && (! -d "$Target" || "$(read_id "$Target" 2>/dev/null || true)" != "$BundleID") ]]; then
  echo 'Refusing to replace an unrelated file or application.' >&2
  exit 1
fi
if /usr/bin/pgrep -x MemoryHub >/dev/null; then
  echo 'Quit Memory Hub before installing or updating.' >&2
  exit 1
fi
mkdir -p "$InstallDir"
Stage="$(mktemp -d "$InstallDir/.memory-hub-install.XXXXXX")"
cleanup() {
  if [[ -d "$Stage/previous.app" && ! -e "$Target" ]]; then
    mv "$Stage/previous.app" "$Target"
  fi
  rm -rf "$Stage"
}
trap cleanup EXIT
/usr/bin/ditto "$Source" "$Stage/Memory Hub.app"
/usr/bin/codesign --verify --deep --strict "$Stage/Memory Hub.app"
if [[ -d "$Target" ]]; then mv "$Target" "$Stage/previous.app"; fi
mv "$Stage/Memory Hub.app" "$Target"
echo "Installed: $Target"
echo 'Open it in Finder, then choose Dock > Options > Keep in Dock.'
