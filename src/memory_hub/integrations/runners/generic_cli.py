"""Fixed argv, stdin/stdout text adapter for local setup checks only."""
from dataclasses import dataclass
import hashlib
import os
from pathlib import Path
import tempfile

from ..collaboration_policy import require
from ..process_control import run_process


@dataclass(frozen=True)
class GenericCLI:
    executable: Path
    args: tuple[str, ...]
    approved_sha256: str

    def echo(self, prompt, cancel, timeout):
        exe = self.executable
        require(exe.is_absolute() and exe.is_file() and exe.resolve() == exe)
        require(os.name != "nt" or exe.suffix.lower() == ".exe")
        require(isinstance(self.args, tuple) and all(isinstance(a, str) for a in self.args))
        with exe.open("rb") as stream:
            version = hashlib.file_digest(stream, "sha256").hexdigest()
        if version != self.approved_sha256:
            raise PermissionError
        output = bytearray()

        def collect(line):
            require(len(output) + len(line) <= 4096)
            output.extend(line)

        with tempfile.TemporaryDirectory() as tmp:
            env = {k: v for k, v in os.environ.items() if k.upper() in {"SYSTEMROOT", "WINDIR"}}
            env.update(HOME=tmp, USERPROFILE=tmp, TMP=tmp, TEMP=tmp, TMPDIR=tmp)
            code, _ = run_process([str(exe), *self.args], Path(tmp), env, prompt.encode(), collect, cancel, timeout)
        require(code == 0)
        return output.decode("utf8"), version
