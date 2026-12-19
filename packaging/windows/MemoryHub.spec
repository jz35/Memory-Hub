# Run with PyInstaller on Windows; this is an onedir build, not a cross-compile.
from pathlib import Path

from PyInstaller.utils.hooks import collect_data_files, collect_dynamic_libs, copy_metadata

root = Path(SPECPATH).resolve().parents[1]
datas = [
    (str(root / 'packaging/windows/memory-hub.ico'), 'icons'),
    (str(root / 'src/memory_hub/web_dist'), 'memory_hub/web_dist'),
    *collect_data_files('jieba'),
    *collect_data_files('webview'),
    *copy_metadata('mcp'),
    *copy_metadata('pywebview'),
]

a = Analysis(
    [str(root / 'packaging/windows/desktop_entry.py')],
    pathex=[str(root / 'src')],
    binaries=collect_dynamic_libs('webview'),
    datas=datas,
    hiddenimports=[
        'webview.platforms.winforms', 'webview.platforms.edgechromium',
        'pystray._win32', 'PIL.IcoImagePlugin', 'PIL.PngImagePlugin',
        'uvicorn.logging', 'uvicorn.loops.asyncio',
        'uvicorn.protocols.http.h11_impl', 'uvicorn.lifespan.on', 'zstandard',
    ],
    excludes=['PyQt5', 'PyQt6', 'PySide2', 'PySide6', 'gi', 'tkinter',
              'webview.platforms.qt', 'webview.platforms.gtk', 'webview.platforms.cocoa',
              'webview.platforms.cef', 'pytest', 'ruff'],
    noarchive=False,
)
pyz = PYZ(a.pure)
exe = EXE(
    pyz, a.scripts, [], exclude_binaries=True, name='MemoryHub', debug=False,
    strip=False, upx=False, console=False,
    icon=str(root / 'packaging/windows/memory-hub.ico'),
)
hook_a = Analysis(
    [str(root / 'packaging/hook_entry.py')],
    pathex=[str(root / 'src')], binaries=[], datas=[], hiddenimports=[],
    excludes=[
        'webview', 'pystray', 'PIL', 'uvicorn', 'starlette', 'mcp', 'jieba',
        'httpx', 'watchfiles', 'pytest', 'ruff', 'tkinter',
    ], noarchive=False,
)
hook_pyz = PYZ(hook_a.pure)
hook_exe = EXE(
    hook_pyz, hook_a.scripts, [], exclude_binaries=True, name='memory-hub-hook', debug=False,
    strip=False, upx=False, console=True,
    icon=str(root / 'packaging/windows/memory-hub.ico'),
)
coll = COLLECT(
    exe, a.binaries, a.datas, hook_exe, hook_a.binaries, hook_a.datas,
    strip=False, upx=False, name='MemoryHub',
)
