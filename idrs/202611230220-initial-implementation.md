# 2026-11-23: initial implementation

Owner: Will Lachance <wlach@protonmail.com>

## Overview

### Problem Statement

When working with coding agents, inspecting their work often requires manually locating the appropriate project or worktree in a separate editor. This becomes cumbersome when running multiple agents, particularly across remote machines.

Opening a separate editor window for each agent or worktree leads to window proliferation and makes it difficult to keep track of which workspace is relevant.

We want to make it easy for an agent to hand off control to a human using their preferred editor, regardless of where the agent is running.

### Context

Coding agents increasingly run in remote environments, including SSH hosts, containers, and dedicated development machines.

Existing solutions such as VS Code Remote Development and Omnigent integrate file navigation into their own interfaces. Traditional tools like `rmate` provide remote editing capabilities but are oriented toward transferring files between machines.

Neither approach directly addresses the desired workflow: an agent requests that an existing editor open a particular location, the human investigates or modifies the code, and the agent resumes when the human is ready.

Emacs is particularly well suited to this workflow because a single frame can display buffers belonging to multiple projects, worktrees, and remote filesystems through TRAMP.

### Goals

- Allow an agent or ordinary shell process to request that a location be opened in an editor running on another machine.
- Support multiple repositories and worktrees without requiring separate editor windows.
- Make it easy for an agent to hand off work to a human and resume afterward.
- Work independently of any particular coding agent or orchestration framework.
- Require minimal configuration and behave sensibly when no editor client is connected.

### Non-Goals

- Implementing a remote filesystem or file synchronization mechanism.
- Building a new editor or development environment.
- Replacing SSH, TRAMP, or existing remote development capabilities.
- Managing agent sessions, worktrees, or project lifecycles.
- Supporting arbitrary remote execution on the editor client's machine.

### Solution

`edit-here` provides a server alongside the agent, a local navigation CLI, and
an editor client that connects over Tailscale. The agent always uses the same
commands, regardless of where it runs:

```sh
edit-here open .
edit-here open src/models.py:42
```

The CLI resolves locations on the development machine. The connected client
uses direct paths when it recognizes the same server locally; otherwise an
Emacs adapter translates paths for TRAMP over SSH or SSHFS. Emacs must already
be running. Review and resumption happen in the agent's existing conversation.

The implementation is a Python 3.14+ package using aiohttp for both HTTP server
and client. uv handles installation and dependencies from GitHub. A small agent
skill teaches server startup, connection setup, navigation, and human handoff.
The underlying CLI remains independent of any agent framework.

## Design and retained decisions

### Separate local requests from editor connections

One server normally serves a development machine across repositories and
worktrees, with one connected editor client. Local CLI calls use HTTP over a
Unix socket in a private per-user runtime directory. Only that interface exposes
navigation requests and connection status. The Tailscale listener exposes the
SSE subscription and acknowledgement endpoint.

This separation keeps navigation submission off the network interface. Unix
socket permissions replace the earlier local TCP listener and bearer-token
file, eliminating secret copying, local port configuration, and credential
lifecycle. Directory ownership checks, symlink checks, and an exclusive lock
protect runtime state and stale-socket cleanup.

The server discovers its Tailscale address and prints the client connection
command. Explicit bind and port overrides support testing and deliberate
configuration. The client receives the URL and, for remote access, the user's
SSH destination; HTTP and SSH hostnames need not match. Saved server profiles
were removed because the agent already supplies the connection command.

### Filesystem identity and navigation

The agent supplies paths in its own filesystem. Full absolute paths preserve
worktree identity without a separate workspace or tab abstraction. Directories
select a README when available, otherwise the editor's directory navigation.
Navigation supports a file and optional line, without a column interface.

For automatic local access, the server generates an instance ID in the private
runtime directory and advertises it on the event stream. A matching locally
readable ID selects direct paths, including when connecting through a Tailscale
address. The comparison repeats on reconnect. Otherwise the client requires an
SSH destination. This removes locality decisions from the agent's workflow.
The mechanism assumes that shared runtime state implies matching project paths;
containers with different mount layouts are outside this implementation's scope.

### Editor policy belongs in an adapter

Transport passes the host, path, and line to a Python adapter. The Emacs adapter
constructs TRAMP paths and invokes `emacsclient` without a shell. Optional user
TOML stores persistent editor preferences: the client executable and `ssh` or
`sshfs` method. A wrapper accepting ordinary emacsclient arguments can supply
personal environment or socket configuration.

An external launcher-script protocol was tried but added an executable,
environment conventions, and installation steps without a demonstrated need in
v1. Python adapters retain the separation with fewer moving parts. Emacs is the
only implemented adapter; VS Code and Zed remain possible future integrations.

Automatic editor startup was also excluded. Foreground startup wrappers conflicted
with bounded navigation calls, and multiple Emacs servers made implicit session
selection confusing. Users start and select their editor; edit-here requests
navigation in that session.

### Handoff and delivery semantics

SSE delivers requests; a separate acknowledgement returns the editor invocation's
result. The CLI waits for this result, not for human review. A successful response
means emacsclient accepted navigation, not that the intended frame became visible
or that remote loading and editor tooling finished successfully.

The client processes navigation serially. Deadlines prevent expired queued
requests from launching, assuming synchronized clocks. Requests are not replayed
after reconnecting. A launch already in progress can finish after its deadline,
so timeout means uncertain delivery. Disconnects fail pending requests visibly.

Transient connection failures retry. Malformed navigation and expected editor
process failures receive explicit handling; unexpected failures retain tracebacks
rather than being hidden behind retries or generic messages. aiohttp handles HTTP
and streaming, avoiding handwritten HTTP parsing. Python's queue shutdown handles
stream termination without a separate sentinel protocol.

The agent skill asks the human to signal completion and rereads changes before
continuing. No editor-side completion command or special agent session protocol
is required.

## Trust boundary and limitations

This prototype assumes a trusted server and trusted peers permitted by Tailscale
policy. The editor-facing interface has no application authentication. A reachable
peer can occupy the editor connection, observe navigation paths, and acknowledge
requests it receives. Connecting to a server grants it authority to choose files
opened through the configured editor; paths are not restricted to a project.
Editor hooks and tools can have side effects, so navigation is not a sandbox.

The local instance ID is a convenience heuristic, not authentication. Its value
is advertised to network clients. A malicious server that obtains the ID from a
server on the editor machine can impersonate that instance and cause direct
local-path opening. This known limitation remains unresolved. A private-key
challenge would be a possible follow-up if stronger server trust is needed.

Remote file refresh and development tooling remain editor responsibilities.
Manual testing exposed TRAMP reentrancy failures involving auto-revert and
background checkers; disabling one checker did not establish a single cause.
SSHFS worked better in the tested setup while preserving remote process handling.
Language-server startup also depends on the remote environment. Direct local
access avoids this remote-filesystem overhead on the same machine.

## Alternatives considered

- **Agent-specific integrations:** useful as thin skills, but the transport and
  navigation command must remain usable by ordinary shell processes.
- **SSH forwarding to an editor socket:** suitable for an interactive SSH session;
  explicit HTTP over Tailscale also serves independently running agent sessions.
- **File transfer through rmate-style tools:** delegates file contents and saved
  changes to another protocol. This implementation leaves filesystem access and
  editing to the editor, preserving project navigation and worktree paths.
- **Integrated remote development environments:** provide related capabilities but
  require their own editor workflow. This tool targets an existing Emacs session.
- **A dependency-free standalone script:** initially attractive for copying to a
  laptop. uv-managed packaging and aiohttp reduced custom networking code, and
  package modules made editor adaptation simpler than maintaining standalone
  script conventions.

## Verification and follow-up

The 48-test suite passes on Python 3.14, covering local Unix-socket access,
HTTP/SSE delivery, acknowledgements, reconnects, deadlines, runtime-state cleanup,
locality detection, configuration, and editor subprocess behavior. Ruff, selected
TRY rules, formatting, and ty checks pass.

Interactive testing confirmed opening README and source files in graphical Doom,
project-root README selection, SSHFS navigation, and automatic direct local-file
access. That testing used a same-machine setup; actual two-machine and macOS
operation remain unverified. Packaging installation from GitHub and npx skill
installation were documented but not exercised as part of these checks.

Future work should follow demonstrated needs: additional editor adapters,
stronger locality/server verification, containers, multiple editor clients, and
review artifacts such as diffs. No broader remote development environment is
required for the initial handoff workflow.

## Other reading

- [Emacs TRAMP](https://www.gnu.org/software/tramp/)
- [rmate](https://github.com/textmate/rmate)
- [Xeno](https://github.com/xenoscopic/xeno)
