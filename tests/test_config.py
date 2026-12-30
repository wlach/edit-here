import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from edit_here.config import config_path, editor_adapter, load_config
from edit_here.emacs import EmacsAdapter


class Configuration(unittest.TestCase):
    def test_defaults_and_xdg_path(self):
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.dict("os.environ", {"XDG_CONFIG_HOME": directory}),
        ):
            self.assertEqual(config_path(), Path(directory) / "edit-here.toml")
            self.assertEqual(load_config(), {})
            self.assertEqual(editor_adapter({}).client, "emacsclient")

    def test_toml_adapter(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.toml"
            path.write_text("""
[editor]
adapter = "emacs"
[emacs]
client = "doom-emacsclient"
method = "sshfs"
""")
            config = load_config(path)
            adapter = editor_adapter(config)
            assert isinstance(adapter, EmacsAdapter)
            self.assertEqual(
                (adapter.client, adapter.method), ("doom-emacsclient", "sshfs")
            )

    def test_invalid_config_fails_before_connecting(self):
        for config in (
            {"editor": {"adapter": "unknown"}},
            {"emacs": {"client": 12}},
            {"emacs": {"method": "invalid"}},
            {"emacs": {"typo": True}},
        ):
            with self.subTest(config=config), self.assertRaises(ValueError):
                editor_adapter(config)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.toml"
            for contents in ("[emacs", 'editor = "emacs"'):
                path.write_text(contents)
                with self.assertRaises(ValueError):
                    load_config(path)
