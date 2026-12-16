import os
from pathlib import Path
import re

from ..integrations.runner_tools import relay
from ..integrations.task_workspace import read_file


def pipe_stream(index, mode):
    if os.name != "nt":
        return os.fdopen(index, mode, closefd=False)
    import ctypes
    from ctypes import wintypes
    import msvcrt

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.GetStdHandle.argtypes = [wintypes.DWORD]
    kernel.GetStdHandle.restype = wintypes.HANDLE
    kernel.GetFileType.argtypes = [wintypes.HANDLE]
    handle = kernel.GetStdHandle(-10 - index)
    if not handle or kernel.GetFileType(handle) != 3:
        raise ValueError("redirected pipe required")
    flags = os.O_RDONLY if index == 0 else os.O_WRONLY
    return os.fdopen(msvcrt.open_osfhandle(handle, flags | os.O_BINARY), mode)


def main(argv):
    if len(argv) != 2:
        return 2
    operation, value = argv
    try:
        if operation == "--collaboration-relay":
            port = int(value)
            if not 1 <= port <= 65535 or not re.fullmatch(r"[a-f0-9]{64}", os.environ.get("MH_RELAY", "")):
                return 2
            with pipe_stream(0, "rb") as stdin, pipe_stream(1, "wb") as stdout:
                relay(stdin, stdout, port)
        else:
            if not value.endswith(".py"):
                return 2
            data = read_file(Path.cwd().resolve(), value)
            if data is None or len(data) > 1024 * 1024:
                return 1
            compile(data, value, "exec", dont_inherit=True)
    except (OSError, KeyError, ValueError, SyntaxError, RecursionError):
        return 1
    return 0
