# edit-here

Running a coding agent, but want to edit or otherwise mess around with the things it creates?
`edit-here` is here to help.

Run a server on your local or remote machine (or get your agent to start one), run a small client helper, and connect and edit to your heart's content.

Ask your agent to open a file, inspect or edit it in Emacs, then tell the agent to continue.

Possibly also useful in cases that don't involve coding agents, I haven't thought enough
about it yet!

Requirements:

* [uv]
* [tailscale] + an SSH connection to the machine running the agent (for remote use cases)
* Emacs or VS Code on the editor machine. Remote VS Code access requires its
  Remote - SSH extension and a configured SSH host.

[uv]: https://docs.astral.sh/uv
[tailscale]: https://tailscale.com

## Installation

Install on both the agent machine and the editor machine (once if they are the
same machine):

```sh
uv tool install git+https://github.com/wlach/edit-here
```

If uv reports that its tools directory is missing from PATH, run
`uv tool update-shell` and restart your terminal.

## Agent skill

The [edit-here skill](skills/edit-here/SKILL.md) teaches an agent to start the
server, connect your editor, and hand off files for inspection or editing.
Install it on the agent machine with:

```sh
npx skills add wlach/edit-here --skill edit-here
```

The skill requires the edit-here tool to be installed separately.

## Try it

On the development machine:

```sh
edit-here serve
```

The server discovers its Tailscale address and prints a connection command.
Run `edit-here status` to see that command again.
Access trusts the machines and users allowed by your tailnet policy.

On your editor machine, start Emacs with its server enabled (`M-x server-start`),
then connect:

```sh
edit-here connect ... # parameters provided by the server
```

Use the address printed by your server and your SSH alias or `user@host`.
On the same machine, `--ssh-host` can be omitted.
Leave the client running. From the development machine:

```sh
edit-here open .
edit-here open src/edit_here/__init__.py:42
edit-here status
```

Directories open their README when present. Local connections open files directly;
remote connections use Emacs TRAMP over SSH.
VS Code uses its Remote - SSH connection instead.

## Configuration

Optional client settings live in `$XDG_CONFIG_HOME/edit-here.toml`, defaulting to
`~/.config/edit-here.toml`. Example:

```toml
[editor]
adapter = "emacs"

[emacs]
client = "emacsclient"  # command to run
method = "sshfs"
```

The default method is `ssh`. Using `sshfs` requires SSHFS installed on the editor
machine.

For VS Code, select the adapter in the same configuration file:

```toml
[editor]
adapter = "vscode"

[vscode]
client = "code"  # optional; e.g. code-insiders
```

Alternatively, use `edit-here connect ... --adapter vscode`. Ensure the `code`
command is on PATH (on macOS, run **Shell Command: Install 'code' command in PATH**
in VS Code).

## Development

```sh
uv sync
uv run ruff check .
uv run ruff format --check .
uv run ty check
uv run python -m unittest discover -s tests -v
```
