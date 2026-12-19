"""Native macOS onedir bundle. Run on the target architecture, never cross-OS."""
from importlib.metadata import version
from pathlib import Path
import platform

from PyInstaller.utils.hooks import collect_data_files, copy_metadata

root = Path(SPECPATH).resolve().parents[1]
app_version = version('local-memory-hub')
datas = [
    (str(root / 'src/memory_hub/web_dist'), 'memory_hub/web_dist'),
    *collect_data_files('jieba'),
    *collect_data_files('webview', excludes=['lib/**']),
    *copy_metadata('mcp'),
    *copy_metadata('pywebview'),
]
a = Analysis(
    [str(root / 'packaging/macos/desktop_entry.py')],
    pathex=[str(root / 'src')], binaries=[], datas=datas,
    hiddenimports=[
        'webview.platforms.cocoa', 'AppKit', 'Foundation', 'WebKit', 'Quartz', 'Security',
        'UniformTypeIdentifiers', 'objc', 'uvicorn.logging', 'uvicorn.loops.asyncio',
        'uvicorn.protocols.http.h11_impl', 'uvicorn.lifespan.on', 'zstandard',
    ],
    excludes=[
        'PyQt5', 'PyQt6', 'PySide2', 'PySide6', 'gi', 'tkinter', 'pystray',
        'webview.platforms.qt', 'webview.platforms.gtk', 'webview.platforms.winforms',
        'webview.platforms.edgechromium', 'webview.platforms.cef', 'pytest', 'ruff',
    ], noarchive=False,
)
pyz = PYZ(a.pure)
exe = EXE(
    pyz, a.scripts, [], exclude_binaries=True, name='MemoryHub', debug=False,
    strip=False, upx=False, console=False, argv_emulation=False,
    target_arch=platform.machine(), codesign_identity=None, entitlements_file=None,
)
hook_a = Analysis(
    [str(root / 'packaging/hook_entry.py')],
    pathex=[str(root / 'src')], binaries=[], datas=[], hiddenimports=[],
    excludes=[
        'webview', 'AppKit', 'Foundation', 'WebKit', 'Quartz', 'uvicorn', 'starlette',
        'mcp', 'jieba', 'httpx', 'watchfiles', 'PIL', 'pytest', 'ruff', 'tkinter',
    ], noarchive=False,
)
hook_pyz = PYZ(hook_a.pure)
hook_exe = EXE(
    hook_pyz, hook_a.scripts, [], exclude_binaries=True, name='memory-hub-hook', debug=False,
    strip=False, upx=False, console=True, argv_emulation=False,
    target_arch=platform.machine(), codesign_identity=None, entitlements_file=None,
)
coll = COLLECT(
    exe, a.binaries, a.datas, hook_exe, hook_a.binaries, hook_a.datas,
    strip=False, upx=False, name='MemoryHub-macos',
)
app = BUNDLE(
    coll, name='Memory Hub.app', icon=str(root / 'packaging/macos/memory-hub.icns'),
    bundle_identifier='io.memoryhub.desktop', version=app_version,
    info_plist={
        'CFBundleName': 'Memory Hub', 'CFBundleDisplayName': 'Memory Hub',
        'CFBundleShortVersionString': app_version, 'CFBundleVersion': app_version,
        'LSUIElement': False, 'LSMinimumSystemVersion': '15.0',
        'NSHighResolutionCapable': True, 'NSSupportsAutomaticTermination': False,
        'NSSupportsSuddenTermination': False,
    },
)
