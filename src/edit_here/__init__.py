"""Open remote paths in an existing local Emacs session."""

import argparse
import asyncio
import fcntl
import ipaddress
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import time
from collections.abc import AsyncIterable, AsyncIterator, Awaitable, Callable, Generator
from contextlib import ExitStack, contextmanager, suppress
from http import HTTPStatus
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

import aiohttp
from aiohttp import web

from .config import EditorAdapter, editor_adapter, load_config
from .emacs import EmacsAdapter

DEFAULT_PORT = 54329
ACK_TIMEOUT = 45
API_TIMEOUT = 50
HEARTBEAT_INTERVAL = 5
RETRY_INTERVAL = 2


class InvalidRequest(ValueError):
    """Malformed navigation input, safe to report as an HTTP client error."""


class Broker:
    def __init__(self) -> None:
        self.client: asyncio.Queue[dict[str, object]] | None = None
        self.pending: dict[str, asyncio.Future[str | None]] = {}
        self.instance_id: str | None = None
        self.connection_command: str | None = None

    def disconnect(self) -> None:
        self.client = None
        for pending in self.pending.values():
            if not pending.done():
                pending.set_result("Editor client disconnected; delivery is uncertain")

    async def status(self, request: web.Request) -> web.Response:
        status: dict[str, object] = {"connected": self.client is not None}
        if self.connection_command is not None:
            status["connection_command"] = self.connection_command
        return web.json_response(status)

    async def events(self, request: web.Request) -> web.StreamResponse:
        if self.client is not None:
            return web.json_response(
                {"error": "An editor client is already connected"},
                status=HTTPStatus.CONFLICT,
            )
        events: asyncio.Queue[dict[str, object]] = asyncio.Queue(maxsize=32)
        self.client = events
        response = web.StreamResponse(
            headers={
                "Content-Type": "text/event-stream",
                "Cache-Control": "no-cache",
            }
        )
        if self.instance_id is not None:
            response.headers["X-Edit-Here-Instance"] = self.instance_id
        try:
            await response.prepare(request)
            while True:
                try:
                    event = await asyncio.wait_for(
                        events.get(), timeout=HEARTBEAT_INTERVAL
                    )
                    pending = self.pending.get(str(event["id"]))
                    if pending is None or pending.done():
                        continue
                    data = f"data: {json.dumps(event)}\n\n".encode()
                except TimeoutError:
                    data = b": heartbeat\n\n"
                await response.write(data)
        except ConnectionError, asyncio.QueueShutDown:
            pass
        finally:
            self.disconnect()
        return response

    async def open_location(self, request: web.Request) -> web.Response:
        body = await json_body(request)
        path, line = body.get("path"), body.get("line")
        validate_location(path, line)
        if self.client is None:
            return web.json_response(
                {"error": "No editor connected. Run edit-here connect on your laptop."},
                status=HTTPStatus.CONFLICT,
            )
        request_id = uuid4().hex
        pending: asyncio.Future[str | None] = asyncio.get_running_loop().create_future()
        self.pending[request_id] = pending
        try:
            self.client.put_nowait(
                {
                    "id": request_id,
                    "path": path,
                    "line": line,
                    "expires_at": time.time() + ACK_TIMEOUT,
                }
            )
            error = await asyncio.wait_for(pending, timeout=ACK_TIMEOUT)
            if error:
                return web.json_response(
                    {"error": error}, status=HTTPStatus.BAD_GATEWAY
                )
            return web.json_response({"delivered": True})
        except asyncio.QueueFull:
            return web.json_response(
                {"error": "Editor request queue is full"},
                status=HTTPStatus.SERVICE_UNAVAILABLE,
            )
        except TimeoutError:
            return web.json_response(
                {"error": "Editor acknowledgement timed out; delivery is uncertain"},
                status=HTTPStatus.GATEWAY_TIMEOUT,
            )
        finally:
            self.pending.pop(request_id, None)

    async def acknowledge(self, request: web.Request) -> web.Response:
        body = await json_body(request)
        request_id, error = body.get("id"), body.get("error")
        if not isinstance(request_id, str) or (
            error is not None and not isinstance(error, str)
        ):
            raise InvalidRequest("Invalid acknowledgement")
        pending = self.pending.get(request_id)
        if pending is None or pending.done():
            return web.json_response(
                {"error": "Request expired"}, status=HTTPStatus.NOT_FOUND
            )
        pending.set_result(error)
        return web.json_response({"acknowledged": True})

    async def shutdown(self, app: web.Application) -> None:
        events = self.client
        self.disconnect()
        if events is not None:
            events.shutdown(immediate=True)


async def json_body(request: web.Request) -> dict[str, object]:
    try:
        body = await request.json()
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise InvalidRequest("Expected valid JSON") from exc
    if not isinstance(body, dict):
        raise InvalidRequest("Expected a JSON object")
    return body


def validate_location(path: object, line: object) -> tuple[str, int | None]:
    if not isinstance(path, str) or not path.startswith("/") or "\x00" in path:
        raise InvalidRequest("Expected an absolute filesystem path")
    if line is not None and (type(line) is not int or line < 1):
        raise InvalidRequest("Line must be a positive integer")
    return path, line


@web.middleware
async def handle_errors(
    request: web.Request,
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
) -> web.StreamResponse:
    try:
        return await handler(request)
    except InvalidRequest as exc:
        return web.json_response({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)


def create_local_app(broker: Broker) -> web.Application:
    app = web.Application(middlewares=[handle_errors], client_max_size=16384)
    app.add_routes(
        [web.get("/status", broker.status), web.post("/open", broker.open_location)]
    )
    return app


def create_editor_app(broker: Broker) -> web.Application:
    app = web.Application(middlewares=[handle_errors], client_max_size=16384)
    app.add_routes(
        [web.get("/events", broker.events), web.post("/ack", broker.acknowledge)]
    )
    app.on_shutdown.append(broker.shutdown)
    return app


def default_state_dir() -> Path:
    # Deliberately independent of TMPDIR/XDG_RUNTIME_DIR across shells and OSes.
    return Path("/tmp") / f"edit-here-{os.getuid()}"


@contextmanager
def state_directory(path: Path) -> Generator[int]:
    path.mkdir(mode=0o700, parents=False, exist_ok=True)
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
            raise ValueError("State directory must be owned by you with mode 0700")
        yield fd
    finally:
        os.close(fd)


def check_private_file(fd: int) -> None:
    info = os.fstat(fd)
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_uid != os.getuid()
        or stat.S_IMODE(info.st_mode) != 0o600
    ):
        raise ValueError(
            "State files must be regular files owned by you with mode 0600"
        )


def remove_socket(directory: int) -> None:
    try:
        info = os.stat("local.sock", dir_fd=directory, follow_symlinks=False)
    except FileNotFoundError:
        return
    if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid():
        raise ValueError("Refusing to replace a non-socket or foreign local.sock")
    os.unlink("local.sock", dir_fd=directory)


@contextmanager
def server_lock(directory: int) -> Generator[None]:
    fd = os.open(
        "server.lock",
        os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK,
        0o600,
        dir_fd=directory,
    )
    with os.fdopen(fd, "rb") as lock:
        check_private_file(lock.fileno())
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError("A server already owns this state directory") from exc
        yield


def unlink_if_present(directory: int, name: str) -> None:
    with suppress(FileNotFoundError):
        os.unlink(name, dir_fd=directory)


@contextmanager
def instance_marker(directory: int) -> Generator[None]:
    with ExitStack() as cleanup:
        temporary = f"instance-{uuid4().hex}.tmp"
        fd = os.open(
            temporary,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
            0o600,
            dir_fd=directory,
        )
        cleanup.callback(unlink_if_present, directory, temporary)
        with os.fdopen(fd, "w", encoding="utf-8") as output:
            output.write(uuid4().hex)
        os.replace(temporary, "instance-id", src_dir_fd=directory, dst_dir_fd=directory)
        cleanup.callback(unlink_if_present, directory, "instance-id")
        yield


@contextmanager
def server_socket(path: Path) -> Generator[Path]:
    with ExitStack() as cleanup:
        directory = cleanup.enter_context(state_directory(path))
        cleanup.enter_context(server_lock(directory))
        remove_socket(directory)
        cleanup.callback(remove_socket, directory)
        cleanup.enter_context(instance_marker(directory))
        yield path / "local.sock"


def read_instance_id(path: Path) -> str | None:
    with ExitStack() as cleanup:
        directory = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        cleanup.callback(os.close, directory)
        info = os.fstat(directory)
        if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
            return None
        fd = os.open(
            "instance-id", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory
        )
        with os.fdopen(fd, encoding="utf-8") as source:
            check_private_file(source.fileno())
            value = source.read(128)
        return value if re.fullmatch(r"[0-9a-f]{32}", value) else None


def local_instance_id(path: Path) -> str | None:
    """Missing, inaccessible or invalid private state cannot establish locality."""
    try:
        return read_instance_id(path)
    except OSError, ValueError:
        return None


def tailscale_address() -> str:
    executable = shutil.which("tailscale")
    if executable is None and sys.platform == "darwin":
        bundled = Path("/Applications/Tailscale.app/Contents/MacOS/Tailscale")
        if bundled.is_file():
            executable = str(bundled)
    if executable is None:
        raise RuntimeError(
            "Tailscale CLI not found. Install Tailscale and connect to your tailnet before running serve."
        )
    result = subprocess.run(
        [executable, "ip", "-4"],
        check=True,
        capture_output=True,
        text=True,
        timeout=10,
        env={**os.environ, "TAILSCALE_BE_CLI": "1"},
    )
    address = ipaddress.IPv4Address(result.stdout.strip())
    if address not in ipaddress.IPv4Network("100.64.0.0/10"):
        raise RuntimeError("Tailscale returned an unexpected IPv4 address")
    return str(address)


def print_connection_instructions(command: str) -> None:
    print(f"Run on your editor machine: {command}", flush=True)
    print("Use your SSH alias in --ssh-host if different.", flush=True)


async def run_server(bind: str, port: int, state_dir: Path) -> None:
    address = ipaddress.IPv4Address(bind)
    if not address.is_loopback and address not in ipaddress.IPv4Network(
        "100.64.0.0/10"
    ):
        raise ValueError("--bind must be a loopback or Tailscale IPv4 address")
    with server_socket(state_dir) as socket_path:
        broker = Broker()
        broker.instance_id = local_instance_id(state_dir)
        broker.connection_command = shlex.join(
            [
                "edit-here",
                "connect",
                f"http://{bind}:{port}",
                "--ssh-host",
                bind,
            ]
        )
        local = web.AppRunner(
            create_local_app(broker), access_log=None, handler_cancellation=True
        )
        editor = web.AppRunner(
            create_editor_app(broker), access_log=None, handler_cancellation=True
        )
        try:
            await local.setup()
            await editor.setup()
            await web.TCPSite(editor, bind, port).start()
            await web.UnixSite(local, str(socket_path)).start()
            print(f"Editor: http://{bind}:{port}; local CLI: {socket_path}", flush=True)
            print_connection_instructions(broker.connection_command)
            await asyncio.Future()
        finally:
            # The editor app owns broker shutdown and wakes outstanding requests.
            await editor.cleanup()
            await local.cleanup()


class HTTPFailure(RuntimeError):
    def __init__(self, status: int, message: str) -> None:
        self.status = status
        super().__init__(f"HTTP {status}: {message}")


async def check_response(response: aiohttp.ClientResponse) -> None:
    if response.status >= HTTPStatus.MULTIPLE_CHOICES:
        raise HTTPFailure(response.status, await response.text())


def client_session() -> aiohttp.ClientSession:
    return aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=API_TIMEOUT))


async def command_request(
    state_dir: Path, command: str, body: dict[str, object] | None
) -> dict[str, object]:
    with state_directory(state_dir):
        async with (
            aiohttp.ClientSession(
                connector=aiohttp.UnixConnector(path=str(state_dir / "local.sock")),
                timeout=aiohttp.ClientTimeout(total=API_TIMEOUT),
            ) as session,
            session.request(
                "POST" if body is not None else "GET",
                f"http://localhost/{command}",
                json=body,
                allow_redirects=False,
            ) as response,
        ):
            await check_response(response)
            return await response.json()


def resolve_location(location: str) -> tuple[str, int | None]:
    # Prefer literal existing filenames, even when they end in :digits.
    path = Path(location).expanduser()
    line = None
    if not path.exists():
        match = re.fullmatch(r"(.+):([1-9][0-9]*)", location)
        if match:
            path = Path(match[1]).expanduser()
            line = int(match[2])
    path = path.resolve(strict=True)
    if path.is_dir():
        for name in ("README.md", "README.rst", "README.txt", "README"):
            if (path / name).is_file():
                path /= name
                break
    return str(path) + ("/" if path.is_dir() and str(path) != "/" else ""), line


def open_editor(
    event: dict[str, object], ssh_host: str | None, adapter: EditorAdapter
) -> None:
    path, line = validate_location(event.get("path"), event.get("line"))
    adapter.open(ssh_host, path, line or 1)


def validate_server_url(url: str) -> None:
    parsed = urlsplit(url)
    if (
        parsed.scheme not in ("http", "https")
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("Server URL must be http://HOST[:PORT] or https://HOST[:PORT]")
    if parsed.port is not None and not 1 <= parsed.port <= 65535:
        raise ValueError("Invalid server port")


def parse_navigation(data: bytes) -> dict[str, object]:
    try:
        event = json.loads(data)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise InvalidRequest("Expected valid navigation JSON") from exc
    if (
        not isinstance(event, dict)
        or not isinstance(event.get("id"), str)
        or not event["id"]
    ):
        raise InvalidRequest("Missing navigation request ID")
    validate_location(event.get("path"), event.get("line"))
    expiry = event.get("expires_at")
    if expiry is not None and (
        type(expiry) not in (int, float) or not 0 < expiry < float("inf")
    ):
        raise InvalidRequest("Invalid navigation expiry")
    return event


async def navigation_events(
    content: AsyncIterable[bytes],
) -> AsyncIterator[dict[str, object]]:
    data: list[bytes] = []
    async for raw in content:
        if not raw.endswith(b"\n"):
            # EOF in the middle of a line: discard this incomplete frame.
            return
        line = raw.rstrip(b"\r\n")
        if not line:
            if data:
                try:
                    event = parse_navigation(b"\n".join(data))
                except InvalidRequest as exc:
                    print(f"Invalid navigation event: {exc}", file=sys.stderr)
                else:
                    yield event
                data.clear()
        elif line.startswith(b"data:"):
            data.append(line[5:].removeprefix(b" "))
    # EOF without a blank line does not complete an SSE event.


async def handle_navigation(
    session: aiohttp.ClientSession,
    url: str,
    event: dict[str, object],
    destination: str | None,
    adapter: EditorAdapter,
) -> None:
    expiry = event.get("expires_at")
    if isinstance(expiry, (int, float)) and expiry <= time.time():
        print("Skipping expired navigation request", file=sys.stderr)
        return
    error = None
    try:
        await asyncio.to_thread(open_editor, event, destination, adapter)
    except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
        error = (
            exc.stderr.strip()
            if isinstance(exc, subprocess.CalledProcessError) and exc.stderr
            else str(exc)
        )
        print(f"Editor error: {error}", file=sys.stderr)
    async with session.post(
        f"{url}/ack",
        json={"id": event["id"], "error": error},
        allow_redirects=False,
    ) as ack:
        if ack.status == HTTPStatus.NOT_FOUND:
            print(
                "Request expired before acknowledgement; delivery is uncertain",
                file=sys.stderr,
            )
        else:
            await check_response(ack)


async def consume_connection(
    session: aiohttp.ClientSession,
    url: str,
    ssh_host: str | None,
    adapter: EditorAdapter,
    state_dir: Path,
) -> None:
    timeout = aiohttp.ClientTimeout(total=None, sock_connect=10, sock_read=20)
    async with session.get(
        f"{url}/events", timeout=timeout, allow_redirects=False
    ) as response:
        await check_response(response)
        if response.content_type != "text/event-stream":
            raise RuntimeError("Server did not return an event stream")
        instance = response.headers.get("X-Edit-Here-Instance")
        local = instance is not None and instance == local_instance_id(state_dir)
        if not local and ssh_host is None:
            raise RuntimeError("Remote filesystem detected. Specify --ssh-host HOST.")
        destination = None if local else ssh_host
        print(
            f"Editor connected ({'local files' if local else 'SSH'}); waiting for navigation requests.",
            flush=True,
        )
        async for event in navigation_events(response.content):
            # Serialize launches; editor failures are acknowledged within the handler.
            await handle_navigation(session, url, event, destination, adapter)


async def connect(
    url: str,
    ssh_host: str | None,
    adapter: EditorAdapter | None = None,
    state_dir: Path | None = None,
) -> None:
    adapter = adapter if adapter is not None else EmacsAdapter()
    validate_server_url(url)
    if ssh_host is not None and not re.fullmatch(
        r"[A-Za-z0-9_.-]+(?:@[A-Za-z0-9_.-]+)?", ssh_host
    ):
        raise ValueError(
            "SSH host must be a hostname or user@hostname (SSH aliases supported)"
        )
    state_dir = state_dir if state_dir is not None else default_state_dir()
    async with client_session() as session:
        while True:
            try:
                await consume_connection(session, url, ssh_host, adapter, state_dir)
            except aiohttp.ClientSSLError:
                raise
            except HTTPFailure as exc:
                if exc.status not in (
                    HTTPStatus.BAD_GATEWAY,
                    HTTPStatus.SERVICE_UNAVAILABLE,
                    HTTPStatus.GATEWAY_TIMEOUT,
                ):
                    raise
                print(f"Connection interrupted: {exc}; retrying", file=sys.stderr)
            except (
                aiohttp.ClientConnectionError,
                aiohttp.ClientPayloadError,
                TimeoutError,
            ) as exc:
                print(f"Connection interrupted: {exc}; retrying", file=sys.stderr)
            await asyncio.sleep(RETRY_INTERVAL)


def port_number(value: str) -> int:
    port = int(value)
    if not 1 <= port <= 65535:
        raise argparse.ArgumentTypeError("Ports must be between 1 and 65535")
    return port


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, suggest_on_error=True)
    parser.add_argument(
        "--state-dir",
        type=Path,
        default=default_state_dir(),
        help="local server state directory (default: %(default)s)",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    serve = sub.add_parser("serve", help="start the server")
    serve.add_argument(
        "--bind",
        help="override automatic Tailscale discovery with a loopback or Tailscale IPv4 address",
    )
    serve.add_argument(
        "--port",
        default=DEFAULT_PORT,
        type=port_number,
        help="editor port (default: %(default)s)",
    )
    client = sub.add_parser("connect", help="connect this machine's editor to a server")
    client.add_argument("server", help=f"server URL, e.g. http://devbox:{DEFAULT_PORT}")
    client.add_argument(
        "--ssh-host", help="SSH hostname or alias for remote file access"
    )
    client.add_argument(
        "--adapter", choices=("emacs", "vscode"), help="editor adapter (default: emacs)"
    )
    opening = sub.add_parser(
        "open", help="open an existing path, optionally with :LINE"
    )
    opening.add_argument("location", nargs="?", default=".")
    sub.add_parser("status", help="check editor connectivity")
    args = parser.parse_args()
    try:
        if args.command == "serve":
            bind = args.bind if args.bind is not None else tailscale_address()
            asyncio.run(run_server(bind, args.port, args.state_dir))
        elif args.command == "connect":
            config = load_config()
            asyncio.run(
                connect(
                    args.server.rstrip("/"),
                    args.ssh_host,
                    editor_adapter(config, args.adapter),
                    args.state_dir,
                )
            )
        else:
            body: dict[str, object] | None = None
            if args.command == "open":
                path, line = resolve_location(args.location)
                body = {"path": path, "line": line}
            result = asyncio.run(command_request(args.state_dir, args.command, body))
            if args.command == "status":
                print(
                    "Editor connected."
                    if result["connected"]
                    else "No editor connected."
                )
                if command := result.get("connection_command"):
                    print_connection_instructions(str(command))
            else:
                print("Navigation accepted by editor.")
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
