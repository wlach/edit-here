"""Open local or Remote SSH files through the VS Code CLI."""

import re
import subprocess
from dataclasses import dataclass


@dataclass(frozen=True)
class VSCodeAdapter:
    client: str = "code"

    def __post_init__(self) -> None:
        if not isinstance(self.client, str) or not self.client or "\x00" in self.client:
            raise ValueError("vscode.client must be a nonempty executable name or path")

    def open(self, host: str | None, path: str, line: int) -> None:
        if not path.startswith("/") or "\x00" in path:
            raise ValueError("Expected an absolute filesystem path")
        if line < 1:
            raise ValueError("Line must be a positive integer")
        if host is not None and not re.fullmatch(
            r"[A-Za-z0-9_.-]+(?:@[A-Za-z0-9_.-]+)?", host
        ):
            raise ValueError("SSH destination must be a hostname or alias")
        args = [self.client]
        if host is not None:
            args.extend(["--remote", f"ssh-remote+{host}"])
        # The server marks directories with a trailing slash, including remote ones.
        if path.endswith("/"):
            args.append(path)
        else:
            args.extend(["--goto", f"{path}:{line}"])
        subprocess.run(args, check=True, capture_output=True, text=True, timeout=40)
