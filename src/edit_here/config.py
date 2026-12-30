"""Optional per-user TOML configuration."""

import os
import tomllib
from pathlib import Path

from .emacs import EmacsAdapter
from .vscode import VSCodeAdapter

EditorAdapter = EmacsAdapter | VSCodeAdapter


class ConfigurationError(ValueError):
    """Invalid user configuration."""


def config_path() -> Path:
    return (
        Path(os.environ.get("XDG_CONFIG_HOME", str(Path.home() / ".config")))
        / "edit-here.toml"
    )


def load_config(path: Path | None = None) -> dict:
    path = path if path is not None else config_path()
    try:
        with path.open("rb") as source:
            config = tomllib.load(source)
    except FileNotFoundError:
        return {}
    for name in ("editor", "emacs", "vscode"):
        if name in config and not isinstance(config[name], dict):
            raise ConfigurationError(f"{name} must be a TOML table")
    return config


def editor_adapter(config: dict, override: str | None = None) -> EditorAdapter:
    name = (
        override
        if override is not None
        else config.get("editor", {}).get("adapter", "emacs")
    )
    if name == "vscode":
        settings = config.get("vscode", {})
        unknown = settings.keys() - {"client"}
        if unknown:
            raise ConfigurationError(
                f"Unknown vscode setting: {', '.join(sorted(unknown))}"
            )
        return VSCodeAdapter(**settings)
    if name != "emacs":
        raise ConfigurationError(
            f"Unknown editor adapter: {name!r}; supported: emacs, vscode"
        )
    settings = config.get("emacs", {})
    unknown = settings.keys() - {"client", "method"}
    if unknown:
        raise ConfigurationError(f"Unknown emacs setting: {', '.join(sorted(unknown))}")
    return EmacsAdapter(**settings)
