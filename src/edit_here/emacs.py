"""Emacs adapter: translate remote locations and invoke an existing server."""

import re
import subprocess
from dataclasses import dataclass


def editor_args(
    path: str, line: int, host: str | None, client: str, method: str
) -> list[str]:
    if not path.startswith("/") or "\x00" in path:
        raise ValueError("Expected an absolute remote path")
    if line < 1:
        raise ValueError("Line must be a positive integer")
    if host is not None and not re.fullmatch(
        r"[A-Za-z0-9_.-]+(?:@[A-Za-z0-9_.-]+)?", host
    ):
        raise ValueError("SSH destination must be a hostname or alias")
    if method not in ("ssh", "sshfs"):
        raise ValueError("Emacs method must be ssh or sshfs")
    return [
        client,
        "--alternate-editor=false",
        "--no-wait",
        f"+{line}",
        f"/{method}:{host}:{path}" if host is not None else path,
    ]


@dataclass(frozen=True)
class EmacsAdapter:
    client: str = "emacsclient"
    method: str = "ssh"

    def __post_init__(self) -> None:
        if not isinstance(self.client, str) or not self.client or "\x00" in self.client:
            raise ValueError("emacs.client must be a nonempty executable name or path")
        if self.method not in ("ssh", "sshfs"):
            raise ValueError("emacs.method must be ssh or sshfs")

    def open(self, host: str | None, path: str, line: int) -> None:
        subprocess.run(
            editor_args(path, line, host, self.client, self.method),
            check=True,
            capture_output=True,
            text=True,
            timeout=40,
        )
