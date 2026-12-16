# Third-party software · 第三方组件

The [MIT license](LICENSE) covers original Memory Hub code. Dependencies and bundled assets retain their respective notices. See the [web bundle notices](src/memory_hub/web_dist/THIRD_PARTY_NOTICES.txt) for React, React DOM and Scheduler. The frontend build copies that notice from the public directory.

## Source and release scope

The inventory below covers the Python lock, a local Windows desktop build environment and the npm lock including optional platform packages. Different versions on the same line of development may reflect independent environments. This is a metadata inventory, not a manifest of a particular installer.

- Python packages are installed separately for source use. Check the exact installer contents before distributing a frozen application. Preserve license texts for included code, embedded native libraries, the Python runtime, dictionaries and platform resources.
- For Windows, review pystray (LGPLv3), include the applicable licenses and corresponding source, and verify users can replace or relink the library. Check the PyInstaller bootloader exception separately. Do not ship a binary solely on the strength of this source inventory.
- For MPL-2.0 components such as certifi, keep the applicable notices and provide the source location for the exact covered files when distributing them. Review changes to covered files separately. Optional npm platform binaries are listed even when absent from the browser bundle.
- Check macOS-specific dependencies from an actual macOS build before publishing it. No macOS installer was inspected in this audit.

源码使用者通过包管理器安装依赖。发布桌面安装包时需另行核对实际附带的运行库、词典、原生组件及其许可证。此清单不代表安装包已经通过发布审查。

## Python

| Package | Version | Observed license | Inventory |
| --- | --- | --- | --- |
| [altgraph](https://pypi.org/project/altgraph/0.17.5/) | 0.17.5 | MIT | desktop |
| [annotated-types](https://pypi.org/project/annotated-types/0.8.0/) | 0.8.0 | MIT | lock, desktop |
| [anyio](https://pypi.org/project/anyio/4.15.1/) | 4.15.1 | MIT | lock, desktop |
| [attrs](https://pypi.org/project/attrs/26.1.0/) | 26.1.0 | MIT | lock, desktop |
| [bottle](https://pypi.org/project/bottle/0.13.4/) | 0.13.4 | MIT | desktop |
| [certifi](https://pypi.org/project/certifi/2026.10.19/) | 2026.10.19 | MPL-2.0 | lock |
| [certifi](https://pypi.org/project/certifi/2026.10.23/) | 2026.10.23 | MPL-2.0 | desktop |
| [cffi](https://pypi.org/project/cffi/2.1.1/) | 2.1.1 | MIT-0 | lock, desktop |
| [click](https://pypi.org/project/click/8.5.0/) | 8.5.0 | BSD-3-Clause | lock, desktop |
| [clr-loader](https://pypi.org/project/clr-loader/0.3.1/) | 0.3.1 | MIT | desktop |
| [colorama](https://pypi.org/project/colorama/0.4.6/) | 0.4.6 | BSD | lock, desktop |
| [cryptography](https://pypi.org/project/cryptography/50.0.2/) | 50.0.2 | Apache-2.0 OR BSD-3-Clause | lock, desktop |
| [h11](https://pypi.org/project/h11/0.16.0/) | 0.16.0 | MIT | lock, desktop |
| [httpcore](https://pypi.org/project/httpcore/1.0.9/) | 1.0.9 | BSD-3-Clause | lock, desktop |
| [httpx](https://pypi.org/project/httpx/0.28.1/) | 0.28.1 | BSD-3-Clause | lock, desktop |
| [httpx-sse](https://pypi.org/project/httpx-sse/0.4.3/) | 0.4.3 | MIT | lock, desktop |
| [idna](https://pypi.org/project/idna/3.20/) | 3.20 | BSD-3-Clause | lock, desktop |
| [iniconfig](https://pypi.org/project/iniconfig/2.3.1/) | 2.3.1 | MIT | lock, desktop |
| [jieba](https://pypi.org/project/jieba/0.42.1/) | 0.42.1 | MIT | lock, desktop |
| [jsonschema](https://pypi.org/project/jsonschema/4.26.0/) | 4.26.0 | MIT | lock, desktop |
| [jsonschema-specifications](https://pypi.org/project/jsonschema-specifications/2025.9.1/) | 2025.9.1 | MIT | lock, desktop |
| [mcp](https://pypi.org/project/mcp/1.26.0/) | 1.26.0 | MIT | lock, desktop |
| [packaging](https://pypi.org/project/packaging/26.3/) | 26.3 | Apache-2.0 OR BSD-2-Clause | lock, desktop |
| [pefile](https://pypi.org/project/pefile/2024.8.26/) | 2024.8.26 | MIT | desktop |
| [pillow](https://pypi.org/project/pillow/12.3.0/) | 12.3.0 | MIT-CMU | desktop |
| [pip](https://pypi.org/project/pip/24.3.1/) | 24.3.1 | MIT | desktop |
| [pluggy](https://pypi.org/project/pluggy/1.7.0/) | 1.7.0 | MIT | lock, desktop |
| [proxy-tools](https://pypi.org/project/proxy-tools/0.1.0/) | 0.1.0 | MIT | desktop |
| [psutil](https://pypi.org/project/psutil/7.2.2/) | 7.2.2 | BSD-3-Clause | lock, desktop |
| [pycparser](https://pypi.org/project/pycparser/3.11/) | 3.11 | BSD-3-Clause | lock |
| [pycparser](https://pypi.org/project/pycparser/3.12/) | 3.12 | BSD-3-Clause | desktop |
| [pydantic](https://pypi.org/project/pydantic/2.14.1/) | 2.14.1 | MIT | lock, desktop |
| [pydantic-core](https://pypi.org/project/pydantic-core/2.50.1/) | 2.50.1 | MIT | lock, desktop |
| [pydantic-settings](https://pypi.org/project/pydantic-settings/2.16.1/) | 2.16.1 | MIT | lock, desktop |
| [pygments](https://pypi.org/project/pygments/2.21.0/) | 2.21.0 | BSD-2-Clause | lock, desktop |
| [pyinstaller](https://pypi.org/project/pyinstaller/6.22.3/) | 6.22.3 | GPL with bootloader exception | desktop |
| [pyinstaller-hooks-contrib](https://pypi.org/project/pyinstaller-hooks-contrib/2026.9/) | 2026.9 | Apache-2.0 / GPL with exception (see individual hooks) | desktop |
| [pyjwt](https://pypi.org/project/pyjwt/2.15.1/) | 2.15.1 | MIT | lock, desktop |
| [pystray](https://pypi.org/project/pystray/0.19.5/) | 0.19.5 | LGPLv3 | desktop |
| [pytest](https://pypi.org/project/pytest/9.1.1/) | 9.1.1 | MIT | lock, desktop |
| [pytest-asyncio](https://pypi.org/project/pytest-asyncio/1.4.0/) | 1.4.0 | Apache-2.0 | lock |
| [pytest-asyncio](https://pypi.org/project/pytest-asyncio/1.4.1/) | 1.4.1 | Apache-2.0 | desktop |
| [python-dotenv](https://pypi.org/project/python-dotenv/1.2.4/) | 1.2.4 | BSD-3-Clause | lock, desktop |
| [python-multipart](https://pypi.org/project/python-multipart/0.0.32/) | 0.0.32 | Apache-2.0 | lock, desktop |
| [pythonnet](https://pypi.org/project/pythonnet/3.2.1/) | 3.2.1 | MIT | desktop |
| [pywebview](https://pypi.org/project/pywebview/6.2.1/) | 6.2.1 | BSD-3-Clause | desktop |
| [pywin32](https://pypi.org/project/pywin32/312/) | 312 | PSF | lock, desktop |
| [pywin32-ctypes](https://pypi.org/project/pywin32-ctypes/0.2.3/) | 0.2.3 | BSD-3-Clause | desktop |
| [referencing](https://pypi.org/project/referencing/0.37.0/) | 0.37.0 | MIT | lock, desktop |
| [rpds-py](https://pypi.org/project/rpds-py/2026.9.1/) | 2026.9.1 | MIT | lock, desktop |
| [ruff](https://pypi.org/project/ruff/0.17.1/) | 0.17.1 | MIT | lock |
| [ruff](https://pypi.org/project/ruff/0.17.2/) | 0.17.2 | MIT | desktop |
| [setuptools](https://pypi.org/project/setuptools/84.2.1/) | 84.2.1 | MIT | desktop |
| [six](https://pypi.org/project/six/1.17.0/) | 1.17.0 | MIT | desktop |
| [sse-starlette](https://pypi.org/project/sse-starlette/3.5.0/) | 3.5.0 | BSD-3-Clause | lock |
| [sse-starlette](https://pypi.org/project/sse-starlette/3.6.0/) | 3.6.0 | BSD-3-Clause | desktop |
| [starlette](https://pypi.org/project/starlette/1.10.0/) | 1.10.0 | BSD-3-Clause | desktop |
| [starlette](https://pypi.org/project/starlette/1.9.0/) | 1.9.0 | BSD-3-Clause | lock |
| [tomlkit](https://pypi.org/project/tomlkit/0.15.2/) | 0.15.2 | MIT | lock, desktop |
| [typing-extensions](https://pypi.org/project/typing-extensions/4.16.0/) | 4.16.0 | PSF-2.0 | lock, desktop |
| [typing-inspection](https://pypi.org/project/typing-inspection/0.4.4/) | 0.4.4 | MIT | lock, desktop |
| [uvicorn](https://pypi.org/project/uvicorn/0.54.0/) | 0.54.0 | BSD-3-Clause | lock, desktop |
| [watchfiles](https://pypi.org/project/watchfiles/1.3.0/) | 1.3.0 | MIT | lock, desktop |
| [zstandard](https://pypi.org/project/zstandard/0.26.0/) | 0.26.0 | BSD-3-Clause | desktop |

## npm

| Package | Version | License | Use |
| --- | --- | --- | --- |
| @oxc-project/types | 0.161.0 | MIT | build / development |
| @rolldown/binding-android-arm-eabi | 1.4.0 | MIT | build / development |
| @rolldown/binding-android-arm64 | 1.4.0 | MIT | build / development |
| @rolldown/binding-darwin-arm64 | 1.4.0 | MIT | build / development |
| @rolldown/binding-darwin-x64 | 1.4.0 | MIT | build / development |
| @rolldown/binding-freebsd-x64 | 1.4.0 | MIT | build / development |
| @rolldown/binding-linux-arm-gnueabihf | 1.4.0 | MIT | build / development |
| @rolldown/binding-linux-arm64-gnu | 1.4.0 | MIT | build / development |
| @rolldown/binding-linux-arm64-musl | 1.4.0 | MIT | build / development |
| @rolldown/binding-linux-ppc64-gnu | 1.4.0 | MIT | build / development |
| @rolldown/binding-linux-s390x-gnu | 1.4.0 | MIT | build / development |
| @rolldown/binding-linux-x64-gnu | 1.4.0 | MIT | build / development |
| @rolldown/binding-linux-x64-musl | 1.4.0 | MIT | build / development |
| @rolldown/binding-openharmony-arm64 | 1.4.0 | MIT | build / development |
| @rolldown/binding-wasm32-wasi | 1.4.0 | MIT | build / development |
| @rolldown/binding-win32-arm64-msvc | 1.4.0 | MIT | build / development |
| @rolldown/binding-win32-x64-msvc | 1.4.0 | MIT | build / development |
| @rolldown/pluginutils | 1.1.2 | MIT | build / development |
| @types/react | 19.3.3 | MIT | build / development |
| @types/react-dom | 19.3.0 | MIT | build / development |
| @typescript/typescript-aix-ppc64 | 7.0.2 | Apache-2.0 | build / development |
| @typescript/typescript-darwin-arm64 | 7.0.2 | Apache-2.0 | build / development |
| @typescript/typescript-darwin-x64 | 7.0.2 | Apache-2.0 | build / development |
| @typescript/typescript-freebsd-arm64 | 7.0.2 | Apache-2.0 | build / development |
| @typescript/typescript-freebsd-x64 | 7.0.2 | Apache-2.0 | build / development |
| @typescript/typescript-linux-arm | 7.0.2 | Apache-2.0 | build / development |
| @typescript/typescript-linux-arm64 | 7.0.2 | Apache-2.0 | build / development |
| @typescript/typescript-linux-loong64 | 7.0.2 | Apache-2.0 | build / development |
| @typescript/typescript-linux-mips64el | 7.0.2 | Apache-2.0 | build / development |
| @typescript/typescript-linux-ppc64 | 7.0.2 | Apache-2.0 | build / development |
| @typescript/typescript-linux-riscv64 | 7.0.2 | Apache-2.0 | build / development |
| @typescript/typescript-linux-s390x | 7.0.2 | Apache-2.0 | build / development |
| @typescript/typescript-linux-x64 | 7.0.2 | Apache-2.0 | build / development |
| @typescript/typescript-netbsd-arm64 | 7.0.2 | Apache-2.0 | build / development |
| @typescript/typescript-netbsd-x64 | 7.0.2 | Apache-2.0 | build / development |
| @typescript/typescript-openbsd-arm64 | 7.0.2 | Apache-2.0 | build / development |
| @typescript/typescript-openbsd-x64 | 7.0.2 | Apache-2.0 | build / development |
| @typescript/typescript-sunos-x64 | 7.0.2 | Apache-2.0 | build / development |
| @typescript/typescript-win32-arm64 | 7.0.2 | Apache-2.0 | build / development |
| @typescript/typescript-win32-x64 | 7.0.2 | Apache-2.0 | build / development |
| csstype | 3.2.3 | MIT | build / development |
| detect-libc | 2.1.2 | Apache-2.0 | build / development |
| fdir | 6.5.0 | MIT | build / development |
| fsevents | 2.3.3 | MIT | build / development |
| lightningcss | 1.33.0 | MPL-2.0 | build / development |
| lightningcss-android-arm64 | 1.33.0 | MPL-2.0 | build / development |
| lightningcss-darwin-arm64 | 1.33.0 | MPL-2.0 | build / development |
| lightningcss-darwin-x64 | 1.33.0 | MPL-2.0 | build / development |
| lightningcss-freebsd-x64 | 1.33.0 | MPL-2.0 | build / development |
| lightningcss-linux-arm-gnueabihf | 1.33.0 | MPL-2.0 | build / development |
| lightningcss-linux-arm64-gnu | 1.33.0 | MPL-2.0 | build / development |
| lightningcss-linux-arm64-musl | 1.33.0 | MPL-2.0 | build / development |
| lightningcss-linux-x64-gnu | 1.33.0 | MPL-2.0 | build / development |
| lightningcss-linux-x64-musl | 1.33.0 | MPL-2.0 | build / development |
| lightningcss-win32-arm64-msvc | 1.33.0 | MPL-2.0 | build / development |
| lightningcss-win32-x64-msvc | 1.33.0 | MPL-2.0 | build / development |
| nanoid | 3.3.20 | MIT | build / development |
| napi-windows-process-start-time | 0.1.0 | MIT | build / development |
| picocolors | 1.1.1 | ISC | build / development |
| picomatch | 4.0.7 | MIT | build / development |
| postcss | 8.5.35 | MIT | build / development |
| react | 19.3.1 | MIT | UI runtime |
| react-dom | 19.3.1 | MIT | UI runtime |
| rolldown | 1.4.0 | MIT | build / development |
| scheduler | 0.28.0 | MIT | UI runtime |
| source-map-js | 1.3.0 | BSD-3-Clause | build / development |
| tinyglobby | 0.2.17 | MIT | build / development |
| typescript | 7.0.2 | Apache-2.0 | build / development |
| vite | 8.4.2 | MIT | build / development |
