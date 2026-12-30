import unittest
from unittest.mock import patch

from edit_here.config import editor_adapter
from edit_here.vscode import VSCodeAdapter


class VSCode(unittest.TestCase):
    def test_local_remote_and_directory_launches(self):
        for host, path, expected in (
            (None, "/a file", ["code", "--goto", "/a file:42"]),
            (
                "devbox",
                "/a file",
                ["code", "--remote", "ssh-remote+devbox", "--goto", "/a file:42"],
            ),
            (
                "devbox",
                "/folder.with.dot/",
                ["code", "--remote", "ssh-remote+devbox", "/folder.with.dot/"],
            ),
        ):
            with (
                self.subTest(host=host, path=path),
                patch("edit_here.vscode.subprocess.run") as run,
            ):
                VSCodeAdapter().open(host, path, 42)
                self.assertEqual(run.call_args.args[0], expected)
                self.assertTrue(run.call_args.kwargs["check"])

    def test_configuration_and_override(self):
        config = {
            "editor": {"adapter": "vscode"},
            "vscode": {"client": "code-insiders"},
        }
        self.assertEqual(editor_adapter(config).client, "code-insiders")
        self.assertIsInstance(editor_adapter({}, "vscode"), VSCodeAdapter)
        for settings in ({"client": 12}, {"typo": True}):
            with self.subTest(settings=settings), self.assertRaises(ValueError):
                editor_adapter({"vscode": settings}, "vscode")

    def test_invalid_navigation(self):
        for host, path, line in (
            ("bad host", "/file", 1),
            (None, "relative", 1),
            (None, "/file", 0),
        ):
            with self.subTest(host=host, path=path), self.assertRaises(ValueError):
                VSCodeAdapter().open(host, path, line)
