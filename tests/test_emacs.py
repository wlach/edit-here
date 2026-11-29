import tempfile
import unittest
from pathlib import Path
from subprocess import CalledProcessError

from edit_here.emacs import EmacsAdapter as Adapter
from edit_here.emacs import editor_args


class EmacsAdapter(unittest.TestCase):
    def test_methods_and_client_wrapper(self):
        for method in ("ssh", "sshfs"):
            self.assertEqual(
                editor_args(
                    "/project/a file.py", 42, "user@host", "doom-emacsclient", method
                ),
                [
                    "doom-emacsclient",
                    "--alternate-editor=false",
                    "--no-wait",
                    "+42",
                    f"/{method}:user@host:/project/a file.py",
                ],
            )

    def test_invalid_navigation_and_configuration(self):
        for path, line, host, method in (
            ("relative", 1, "host", "ssh"),
            ("/file", 0, "host", "ssh"),
            ("/file", 1, "", "ssh"),
            ("/file", 1, "host", "invalid"),
        ):
            with (
                self.subTest(path=path, host=host, method=method),
                self.assertRaises(ValueError),
            ):
                editor_args(path, line, host, "emacsclient", method)

    def test_adapter_reports_client_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            client = Path(directory) / "fake-client"
            client.write_text("#!/bin/sh\nprintf '%s\\n' \"$@\" >&2\nexit 7\n")
            client.chmod(0o755)
            with self.assertRaises(CalledProcessError) as error:
                Adapter(client=str(client), method="sshfs").open(
                    "devbox", "/project/file.py", 12
                )
            self.assertIn("/sshfs:devbox:/project/file.py", error.exception.stderr)

    def test_local_paths_bypass_tramp(self):
        args = editor_args("/project/a file.py", 42, None, "doom-emacsclient", "sshfs")
        self.assertEqual(args[-1], "/project/a file.py")
        self.assertEqual(args[-2], "+42")
