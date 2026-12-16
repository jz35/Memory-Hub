#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")/.."
source /etc/os-release
if [[ "$ID" != ubuntu || "$VERSION_ID" != 24.04 || "$(dpkg --print-architecture)" != amd64 ]]; then
    echo 'Build on Ubuntu 24.04 x86_64.' >&2
    exit 1
fi

version=$(python3 -c 'import tomllib; print(tomllib.load(open("pyproject.toml", "rb"))["project"]["version"])')
mkdir -p dist
build=$(mktemp -d)
trap 'rm -rf -- "$build"' EXIT
python3 -m venv "$build/venv"
stage="$build/package"
app="$stage/opt/memory-hub"
mkdir -p "$app" "$stage/DEBIAN" "$stage/usr/bin" "$stage/usr/share/applications"

npm --prefix frontend ci
npm --prefix frontend run build
"$build/venv/bin/python" -m pip install --target "$app" '.[desktop]'
rm -rf -- "$app/bin"

cat > "$stage/DEBIAN/control" <<EOF
Package: memory-hub
Version: $version
Section: utils
Priority: optional
Architecture: amd64
Depends: python3 (>= 3.12), python3 (<< 3.13), python3-gi, python3-gi-cairo, gir1.2-gtk-3.0, gir1.2-webkit2-4.1, xdg-utils
Recommends: libnotify-bin
Maintainer: Memory Hub contributors
Description: Local-first project memory across AI agents
EOF

cat > "$stage/usr/bin/memory-hub-desktop" <<'EOF'
#!/bin/sh
export PYTHONPATH=/opt/memory-hub
exec /usr/bin/python3 -P -c 'from memory_hub.desktop import main; raise SystemExit(main())' "$@"
EOF
cat > "$stage/usr/bin/memory-hub" <<'EOF'
#!/bin/sh
export PYTHONPATH=/opt/memory-hub
exec /usr/bin/python3 -P -m memory_hub "$@"
EOF
chmod 755 "$stage/usr/bin/memory-hub-desktop" "$stage/usr/bin/memory-hub"

cat > "$stage/usr/share/applications/memory-hub.desktop" <<'EOF'
[Desktop Entry]
Type=Application
Name=Memory Hub
Exec=memory-hub-desktop
Icon=applications-development
Terminal=false
Categories=Development;Utility;
EOF

package="dist/MemoryHub-v${version}-Linux-amd64.deb"
dpkg-deb --root-owner-group --build "$stage" "$package"
(
    cd dist
    sha256sum "${package##*/}" > "${package##*/}.sha256"
)
