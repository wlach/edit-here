import asyncio
import json
import os
import signal
import socket
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stderr
from http import HTTPStatus
from io import StringIO
from pathlib import Path
from subprocess import CalledProcessError, CompletedProcess
from unittest.mock import AsyncMock, patch

from aiohttp import (
    ClientConnectionError,
    ClientConnectorCertificateError,
    ClientConnectorError,
    InvalidURL,
    web,
)
from aiohttp.client_reqrep import ConnectionKey
from aiohttp.test_utils import TestClient, TestServer

from edit_here import (
    Broker,
    HTTPFailure,
    check_response,
    command_request,
    connect,
    create_editor_app,
    create_local_app,
    handle_errors,
    handle_navigation,
    local_instance_id,
    main,
    navigation_events,
    open_editor,
    resolve_location,
    server_socket,
    state_directory,
    tailscale_address,
)
from edit_here.emacs import EmacsAdapter


class Locations(unittest.TestCase):
    def test_directory_without_readme_keeps_trailing_slash(self):
        with tempfile.TemporaryDirectory() as directory:
            self.assertEqual(resolve_location(directory), (directory + "/", None))

    def test_readme_and_distinct_worktrees(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name in ("worktree-a", "worktree-b"):
                (root / name).mkdir()
                (root / name / "README.md").touch()
            first, _ = resolve_location(str(root / "worktree-a"))
            second, _ = resolve_location(str(root / "worktree-b"))
            self.assertNotEqual(first, second)
            self.assertEqual(Path(first).name, "README.md")

    def test_line_and_literal_colon_filename(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "file.py"
            path.touch()
            self.assertEqual(resolve_location(f"{path}:42"), (str(path), 42))
            literal = Path(f"{path}:42")
            literal.touch()
            self.assertEqual(resolve_location(str(literal)), (str(literal), None))

    def test_launcher_protocol_uses_literal_remote_path(self):
        with patch("edit_here.subprocess.run") as run:
            run.return_value = CompletedProcess([], 0, "", "")
            open_editor(
                {"path": "/project/a $(literal).py", "line": 42},
                "devbox",
                EmacsAdapter(client="/local/emacs", method="sshfs"),
            )
            self.assertEqual(
                run.call_args.args[0],
                [
                    "/local/emacs",
                    "--alternate-editor=false",
                    "--no-wait",
                    "+42",
                    "/sshfs:devbox:/project/a $(literal).py",
                ],
            )
            self.assertNotIn("shell", run.call_args.kwargs)

    def test_launcher_default_line_and_failure(self):
        with patch("edit_here.subprocess.run") as run:
            run.side_effect = CalledProcessError(
                1, "emacsclient", stderr="Editor unavailable"
            )
            with self.assertRaises(CalledProcessError):
                open_editor({"path": "/file"}, "devbox", EmacsAdapter())
            self.assertEqual(
                run.call_args.args[0],
                [
                    "emacsclient",
                    "--alternate-editor=false",
                    "--no-wait",
                    "+1",
                    "/ssh:devbox:/file",
                ],
            )


class TailscaleDiscovery(unittest.TestCase):
    def test_discovers_address_using_cli(self):
        with (
            patch("edit_here.shutil.which", return_value="/usr/bin/tailscale"),
            patch("edit_here.subprocess.run") as run,
        ):
            run.return_value = CompletedProcess([], 0, "100.104.58.3\n", "")
            self.assertEqual(tailscale_address(), "100.104.58.3")
            self.assertEqual(run.call_args.args[0], ["/usr/bin/tailscale", "ip", "-4"])
            self.assertEqual(run.call_args.kwargs["env"]["TAILSCALE_BE_CLI"], "1")

    def test_discovery_failures_are_actionable(self):
        with (
            patch("edit_here.shutil.which", return_value=None),
            patch("edit_here.sys.platform", "linux"),
            self.assertRaisesRegex(RuntimeError, "Install Tailscale"),
        ):
            tailscale_address()
        for output, error in (("", ValueError), ("127.0.0.1", RuntimeError)):
            with (
                self.subTest(output=output),
                patch("edit_here.shutil.which", return_value="tailscale"),
                patch(
                    "edit_here.subprocess.run",
                    return_value=CompletedProcess([], 0, output, ""),
                ),
                self.assertRaises(error),
            ):
                tailscale_address()
        with (
            patch("edit_here.shutil.which", return_value="tailscale"),
            patch(
                "edit_here.subprocess.run",
                side_effect=CalledProcessError(1, "tailscale"),
            ),
            self.assertRaises(CalledProcessError),
        ):
            tailscale_address()

    def test_macos_app_cli_fallback(self):
        with (
            patch("edit_here.shutil.which", return_value=None),
            patch("edit_here.sys.platform", "darwin"),
            patch("edit_here.Path.is_file", return_value=True),
            patch("edit_here.subprocess.run") as run,
        ):
            run.return_value = CompletedProcess([], 0, "100.104.58.3", "")
            self.assertEqual(tailscale_address(), "100.104.58.3")
            self.assertEqual(
                run.call_args.args[0][0],
                "/Applications/Tailscale.app/Contents/MacOS/Tailscale",
            )

    def test_serve_defaults_to_discovery_and_override_skips_it(self):
        from unittest.mock import AsyncMock

        for override in (None, "127.0.0.1"):
            args = ["edit-here", "serve"] + (["--bind", override] if override else [])
            with (
                patch("sys.argv", args),
                patch(
                    "edit_here.tailscale_address", return_value="100.104.58.3"
                ) as discover,
                patch("edit_here.run_server", new_callable=AsyncMock) as serve,
            ):
                main()
                self.assertEqual(serve.call_args.args[0], override or "100.104.58.3")
                self.assertEqual(discover.call_count, 0 if override else 1)


class CommandErrors(unittest.TestCase):
    def test_missing_input_file_propagates(self):
        with (
            tempfile.TemporaryDirectory() as directory,
            patch(
                "sys.argv", ["edit-here", "open", str(Path(directory) / "missing.py")]
            ),
            self.assertRaises(FileNotFoundError),
        ):
            main()

    def test_invalid_url_propagates(self):
        with (
            patch(
                "sys.argv",
                ["edit-here", "connect", "devbox:54329", "--ssh-host", "devbox"],
            ),
            self.assertRaisesRegex(ValueError, "Server URL"),
        ):
            main()

    def test_connect_passes_url_and_ssh_destination_directly(self):
        for host in (None, "me@devbox"):
            args = ["edit-here", "connect", "http://devbox:54329/"]
            if host is not None:
                args.extend(["--ssh-host", host])
            with (
                patch("sys.argv", args),
                patch("edit_here.load_config", return_value={}),
                patch("edit_here.connect", new_callable=AsyncMock) as connect_client,
            ):
                main()
            self.assertEqual(
                connect_client.call_args.args[:2], ("http://devbox:54329", host)
            )

    def test_unexpected_runtime_error_propagates(self):
        with (
            patch("sys.argv", ["edit-here", "serve"]),
            patch("edit_here.tailscale_address", side_effect=RuntimeError("bug")),
            self.assertRaisesRegex(RuntimeError, "bug"),
        ):
            main()


class StateFiles(unittest.TestCase):
    def test_marker_write_failure_releases_lock_and_cleans_temp(self):
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory)
            with (
                patch("edit_here.os.replace", side_effect=OSError("write failed")),
                self.assertRaisesRegex(OSError, "write failed"),
                server_socket(state),
            ):
                self.fail("Marker creation should fail")
            self.assertEqual(list(state.glob("instance-*.tmp")), [])
            self.assertFalse((state / "instance-id").exists())
            with server_socket(state):
                self.assertIsNotNone(local_instance_id(state))

    def test_instance_rotates_and_is_removed(self):
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory)
            with server_socket(state):
                first = local_instance_id(state)
                self.assertIsNotNone(first)
                self.assertEqual((state / "instance-id").stat().st_mode & 0o777, 0o600)
            self.assertIsNone(local_instance_id(state))
            with server_socket(state):
                self.assertNotEqual(first, local_instance_id(state))

    def test_marker_symlink_and_missing_directory_are_not_local(self):
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory)
            (state / "instance-id").symlink_to(state / "missing")
            self.assertIsNone(local_instance_id(state))
            self.assertIsNone(local_instance_id(state / "absent"))
            self.assertFalse((state / "absent").exists())

    def test_lock_excludes_second_server_and_reclaims_stale_socket(self):
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory)
            with (
                server_socket(state) as path,
                socket.socket(socket.AF_UNIX) as listener,
            ):
                listener.bind(str(path))
                with (
                    self.assertRaisesRegex(RuntimeError, "already owns"),
                    server_socket(state),
                ):
                    self.fail("Second server acquired state")
                self.assertTrue(path.exists())
            self.assertFalse(path.exists())
            with socket.socket(socket.AF_UNIX) as stale:
                stale.bind(str(path))
            with server_socket(state):
                self.assertFalse(path.exists())

    def test_rejects_directory_symlink_and_unsafe_permissions(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            real = root / "real"
            real.mkdir(mode=0o700)
            link = root / "link"
            link.symlink_to(real, target_is_directory=True)
            with self.assertRaises(OSError), state_directory(link):
                self.fail("Accepted directory symlink")
            real.chmod(0o755)
            with self.assertRaisesRegex(ValueError, "0700"), state_directory(real):
                self.fail("Accepted unsafe directory")

    def test_preserves_non_socket_and_rejects_lock_symlink(self):
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory)
            outside = state / "outside"
            outside.write_text("untouched")
            path = state / "local.sock"
            path.symlink_to(outside)
            with self.assertRaisesRegex(ValueError, "non-socket"), server_socket(state):
                self.fail("Accepted socket symlink")
            self.assertTrue(path.is_symlink())
            path.unlink()
            (state / "server.lock").unlink()
            (state / "server.lock").symlink_to(outside)
            with self.assertRaises(OSError), server_socket(state):
                self.fail("Accepted lock symlink")
            self.assertEqual(outside.read_text(), "untouched")


class StreamParsing(unittest.IsolatedAsyncioTestCase):
    async def parse(self, chunks):
        class Lines:
            def __aiter__(self):
                return self.lines()

            async def lines(self):
                for chunk in chunks:
                    yield chunk

        return [event async for event in navigation_events(Lines())]

    async def test_incomplete_events_are_discarded(self):
        self.assertEqual(await self.parse([b'data: {"id":']), [])
        self.assertEqual(await self.parse([b'data: {"id":"a","path":"/file"}\n']), [])

    async def test_invalid_complete_events_do_not_prevent_next_event(self):
        diagnostics = StringIO()
        with redirect_stderr(diagnostics):
            events = await self.parse(
                [
                    b"data: {\n",
                    b"\n",
                    b'data: {"path":"/file"}\n',
                    b"\n",
                    b'data: {"id":"ok","path":"/file"}\n',
                    b"\n",
                ]
            )
        self.assertEqual(events, [{"id": "ok", "path": "/file"}])
        self.assertIn("Invalid navigation event", diagnostics.getvalue())

    async def test_client_reconnects_after_truncated_event(self):
        attempts = 0
        acknowledged = asyncio.Event()

        async def events(request):
            nonlocal attempts
            attempts += 1
            response = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
            await response.prepare(request)
            if attempts == 1:
                await response.write(b'data: {"id":')
            else:
                await response.write(b'data: {"id":"ok","path":"/file"}\n\n')
                await acknowledged.wait()
            return response

        async def ack(request):
            acknowledged.set()
            return web.json_response({"acknowledged": True})

        app = web.Application()
        app.add_routes([web.get("/events", events), web.post("/ack", ack)])
        async with TestServer(app) as server:
            with (
                patch("edit_here.RETRY_INTERVAL", 0.01),
                patch("edit_here.open_editor") as launch,
            ):
                task = asyncio.create_task(
                    connect(str(server.make_url("/")).rstrip("/"), "devbox")
                )
                try:
                    await asyncio.wait_for(acknowledged.wait(), timeout=3)
                    self.assertGreaterEqual(attempts, 2)
                    launch.assert_called_once()
                finally:
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)

    async def test_bad_url_fails_before_connection_or_retry(self):
        for url in (
            "devbox:54329",
            "ftp://devbox",
            "http://",
            "http://host:bad",
            "http://user:password@host",
        ):
            with self.subTest(url=url), self.assertRaises(ValueError):
                await connect(url, "devbox")


class Protocol(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        broker = self.broker = Broker()
        self.client = TestClient(
            TestServer(create_local_app(broker), handler_cancellation=True)
        )
        self.editor = TestClient(
            TestServer(create_editor_app(broker), handler_cancellation=True)
        )
        await self.client.start_server()
        await self.editor.start_server()
        self.url = str(self.editor.make_url("/")).rstrip("/")

    async def asyncTearDown(self):
        await self.editor.close()
        await self.client.close()

    async def call(self, endpoint, body=None):
        client = self.editor if endpoint in ("/events", "/ack") else self.client
        async with client.request(
            "POST" if body is not None else "GET",
            endpoint,
            json=body,
        ) as response:
            await check_response(response)
            return await response.json()

    async def stream(self):
        response = await self.editor.get("/events")
        await check_response(response)
        return response

    async def next_event(self, response):
        async with asyncio.timeout(3):
            async for raw in response.content:
                if raw.startswith(b"data: "):
                    return json.loads(raw[6:])
        self.fail("Stream ended before delivering an event")

    async def test_unexpected_editor_error_propagates(self):
        with (
            patch("edit_here.open_editor", side_effect=RuntimeError("editor bug")),
            self.assertRaisesRegex(RuntimeError, "editor bug"),
        ):
            await handle_navigation(
                self.editor.session,
                self.url,
                {"id": "test", "path": "/file"},
                None,
                EmacsAdapter(),
            )

    async def test_permanent_connection_errors_do_not_retry(self):
        failures = [
            InvalidURL("bad URL"),
            ClientConnectorCertificateError(
                ConnectionKey(
                    host="host",
                    port=443,
                    is_ssl=True,
                    ssl=True,
                    proxy=None,
                    proxy_auth=None,
                    proxy_headers_hash=None,
                ),
                ValueError("certificate failure"),
            ),
            HTTPFailure(HTTPStatus.NOT_FOUND, "missing endpoint"),
        ]
        for failure in failures:
            with (
                self.subTest(error=type(failure).__name__),
                patch(
                    "edit_here.consume_connection",
                    new_callable=AsyncMock,
                    side_effect=failure,
                ) as consume,
                self.assertRaises(type(failure)),
            ):
                await connect(self.url, "devbox")
            consume.assert_awaited_once()

    async def test_connection_loss_retries_but_unexpected_bug_stops(self):
        with (
            patch(
                "edit_here.consume_connection",
                new_callable=AsyncMock,
                side_effect=[
                    ClientConnectionError("disconnected"),
                    RuntimeError("bug"),
                ],
            ) as consume,
            patch("edit_here.RETRY_INTERVAL", 0),
            self.assertRaisesRegex(RuntimeError, "bug"),
        ):
            await connect(self.url, "devbox")
        self.assertEqual(consume.await_count, 2)

    async def test_editor_command_failure_is_acknowledged(self):
        with patch(
            "edit_here.open_editor",
            side_effect=CalledProcessError(1, "emacsclient", stderr="No Emacs server"),
        ):
            client = asyncio.create_task(connect(self.url, "devbox"))
            try:
                async with asyncio.timeout(3):
                    while self.broker.client is None:
                        await asyncio.sleep(0.01)
                with self.assertRaisesRegex(HTTPFailure, "No Emacs server"):
                    await self.call("/open", {"path": "/file"})
                self.assertFalse(client.done())
            finally:
                client.cancel()
                await asyncio.gather(client, return_exceptions=True)

    async def test_no_client(self):
        self.assertEqual(await self.call("/status"), {"connected": False})
        with self.assertRaises(HTTPFailure) as error:
            await self.call("/open", {"path": "/tmp/file"})
        self.assertEqual(error.exception.status, HTTPStatus.CONFLICT)

    async def test_delivery_waits_for_ack_and_reports_editor_failure(self):
        stream = await self.stream()
        try:
            self.assertEqual(await self.call("/status"), {"connected": True})
            with self.assertRaises(HTTPFailure) as second:
                await self.call("/events")
            self.assertEqual(second.exception.status, HTTPStatus.CONFLICT)
            for failure in (None, "Emacs unavailable"):
                task = asyncio.create_task(
                    self.call("/open", {"path": "/tmp/file", "line": 3})
                )
                try:
                    event = await self.next_event(stream)
                    self.assertFalse(task.done())
                    self.assertEqual(event["path"], "/tmp/file")
                    await self.call("/ack", {"id": event["id"], "error": failure})
                    if failure:
                        with self.assertRaises(HTTPFailure) as error:
                            await asyncio.wait_for(task, timeout=3)
                        self.assertEqual(error.exception.status, HTTPStatus.BAD_GATEWAY)
                    else:
                        self.assertEqual(
                            await asyncio.wait_for(task, timeout=3), {"delivered": True}
                        )
                finally:
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
        finally:
            stream.close()

    async def test_disconnect_fails_pending_request_and_allows_reconnect(self):
        stream = await self.stream()
        task = asyncio.create_task(self.call("/open", {"path": "/tmp/file"}))
        try:
            await self.next_event(stream)
            stream.close()
            with self.assertRaises(HTTPFailure) as error:
                await asyncio.wait_for(task, timeout=3)
            self.assertEqual(error.exception.status, HTTPStatus.BAD_GATEWAY)
            self.assertIn("disconnected", str(error.exception))
            replacement = await self.stream()
            replacement.close()
        finally:
            stream.close()
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def test_duplicate_client_does_not_retry(self):
        stream = await self.stream()
        try:
            with self.assertRaises(HTTPFailure) as error:
                await asyncio.wait_for(connect(self.url, "devbox"), timeout=3)
            self.assertEqual(error.exception.status, HTTPStatus.CONFLICT)
        finally:
            stream.close()

    async def test_interfaces_expose_only_their_own_routes(self):
        async with self.editor.post("/open", json={"path": "/tmp/file"}) as response:
            self.assertEqual(response.status, HTTPStatus.NOT_FOUND)
        async with self.client.get("/events") as response:
            self.assertEqual(response.status, HTTPStatus.NOT_FOUND)
        async with self.editor.get("/status") as response:
            self.assertEqual(response.status, HTTPStatus.NOT_FOUND)

    async def test_configured_adapter_client_process(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            executable = root / "fake-emacsclient"
            output = root / "arguments.json"
            executable.write_text(
                f"#!{sys.executable}\n"
                "import json, pathlib, sys\n"
                f"pathlib.Path({str(output)!r}).write_text(json.dumps(sys.argv[1:]))\n"
            )
            executable.chmod(0o755)
            (root / "edit-here.toml").write_text(
                '[editor]\nadapter = "emacs"\n[emacs]\n'
                + f'client = {json.dumps(str(executable))}\nmethod = "sshfs"\n'
            )
            client = await asyncio.create_subprocess_exec(
                sys.executable,
                "-m",
                "edit_here",
                "connect",
                self.url,
                "--ssh-host",
                "devbox",
                env={**os.environ, "XDG_CONFIG_HOME": str(root)},
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE,
            )
            try:
                async with asyncio.timeout(5):
                    while not (await self.call("/status"))["connected"]:
                        if client.returncode is not None:
                            self.fail("Client exited before connecting")
                        await asyncio.sleep(0.02)
                self.assertEqual(
                    await self.call("/open", {"path": "/project/file.py", "line": 12}),
                    {"delivered": True},
                )
                self.assertEqual(
                    json.loads(output.read_text()),
                    [
                        "--alternate-editor=false",
                        "--no-wait",
                        "+12",
                        "/sshfs:devbox:/project/file.py",
                    ],
                )
            finally:
                if client.returncode is None:
                    client.terminate()
                await asyncio.wait_for(client.communicate(), timeout=5)

    async def test_unix_socket_server_and_cli(self):
        with socket.socket() as reservation:
            reservation.bind(("127.0.0.1", 0))
            port = reservation.getsockname()[1]
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory) / "state"
            server = await asyncio.create_subprocess_exec(
                sys.executable,
                "-m",
                "edit_here",
                "--state-dir",
                str(state),
                "serve",
                "--bind",
                "127.0.0.1",
                "--port",
                str(port),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            try:
                assert server.stdout is not None
                await asyncio.wait_for(server.stdout.readline(), timeout=5)
                self.assertEqual(
                    await command_request(state, "status", None),
                    {
                        "connected": False,
                        "connection_command": f"edit-here connect http://127.0.0.1:{port} --ssh-host 127.0.0.1",
                    },
                )
                cli = await asyncio.create_subprocess_exec(
                    sys.executable,
                    "-m",
                    "edit_here",
                    "--state-dir",
                    str(state),
                    "status",
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
                stdout, stderr = await asyncio.wait_for(cli.communicate(), timeout=5)
                self.assertEqual(cli.returncode, 0, stderr.decode())
                self.assertIn("No editor connected", stdout.decode())
                self.assertIn(
                    f"edit-here connect http://127.0.0.1:{port} --ssh-host 127.0.0.1",
                    stdout.decode(),
                )
                async with self.client.session.post(
                    f"http://127.0.0.1:{port}/open", json={"path": "/tmp/file"}
                ) as response:
                    self.assertEqual(response.status, HTTPStatus.NOT_FOUND)
                # Real local-socket request -> editor stream -> acknowledgement.
                async with self.client.session.get(
                    f"http://127.0.0.1:{port}/events"
                ) as stream:
                    request = asyncio.create_task(
                        command_request(state, "open", {"path": "/tmp/file"})
                    )
                    event = await self.next_event(stream)
                    async with self.client.session.post(
                        f"http://127.0.0.1:{port}/ack", json={"id": event["id"]}
                    ) as ack:
                        self.assertEqual(ack.status, HTTPStatus.OK)
                    self.assertEqual(await request, {"delivered": True})
            finally:
                if server.returncode is None:
                    server.send_signal(signal.SIGINT)
                await asyncio.wait_for(server.communicate(), timeout=3)
            self.assertEqual(server.returncode, 0)
            self.assertFalse((state / "local.sock").exists())
            with self.assertRaises(ClientConnectorError):
                await command_request(state, "status", None)

    async def test_shutdown_discards_full_queue_and_fails_pending_request(self):
        events: asyncio.Queue[dict[str, object]] = asyncio.Queue(maxsize=1)
        events.put_nowait({"id": "queued", "path": "/file"})
        self.broker.client = events
        pending = asyncio.get_running_loop().create_future()
        self.broker.pending["queued"] = pending
        await self.broker.shutdown(self.editor.app)
        self.assertIsNone(self.broker.client)
        self.assertIn("disconnected", pending.result())
        with self.assertRaises(asyncio.QueueShutDown):
            await events.get()
        with self.assertRaises(asyncio.QueueShutDown):
            events.put_nowait({"id": "late", "path": "/file"})

    async def test_shutdown_wakes_stream_without_heartbeat_delay(self):
        stream = await self.stream()
        try:
            await self.broker.shutdown(self.editor.app)
            self.assertEqual(
                await asyncio.wait_for(stream.content.read(), timeout=0.5), b""
            )
        finally:
            stream.close()

    async def test_nonmatching_instance_requires_ssh_destination(self):
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory)
            with server_socket(state):
                self.broker.instance_id = "f" * 32
                with self.assertRaisesRegex(RuntimeError, "--ssh-host"):
                    await asyncio.wait_for(
                        connect(self.url, None, state_dir=state), timeout=3
                    )

    async def test_matching_instance_uses_local_paths_without_ssh_host(self):
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory)
            with server_socket(state), patch("edit_here.open_editor") as launch:
                self.broker.instance_id = local_instance_id(state)
                task = asyncio.create_task(connect(self.url, None, state_dir=state))
                try:
                    async with asyncio.timeout(3):
                        while self.broker.client is None:
                            await asyncio.sleep(0.01)
                    await self.call("/open", {"path": "/project/file.py"})
                    launch.assert_called_once()
                    self.assertIsNone(launch.call_args.args[1])
                finally:
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)

    async def test_expired_requests_are_skipped_by_client(self):
        with patch("edit_here.open_editor") as launch:
            task = asyncio.create_task(connect(self.url, "devbox"))
            try:
                async with asyncio.timeout(3):
                    while self.broker.client is None:
                        await asyncio.sleep(0.01)
                # Valid pending ID, but its launch deadline has passed.
                self.broker.pending["old"] = asyncio.get_running_loop().create_future()
                self.broker.client.put_nowait(
                    {"id": "old", "path": "/file", "expires_at": time.time() - 1}
                )
                await asyncio.sleep(0.05)
                launch.assert_not_called()
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    async def test_invalid_navigation(self):
        for body in (
            {"path": "relative"},
            {"path": "/tmp/file", "line": -1},
            {"path": "/tmp/file", "line": True},
        ):
            with self.assertRaises(HTTPFailure) as error:
                await self.call("/open", body)
            self.assertEqual(error.exception.status, HTTPStatus.BAD_REQUEST)

    async def test_programming_type_error_is_not_a_bad_request(self):
        async def broken(request):
            raise TypeError("unexpected internal bug")

        app = web.Application(middlewares=[handle_errors])
        app.router.add_get("/broken", broken)
        async with TestClient(TestServer(app)) as client:
            with self.assertLogs("aiohttp.server", level="ERROR"):
                async with client.get("/broken") as response:
                    self.assertEqual(response.status, HTTPStatus.INTERNAL_SERVER_ERROR)

    async def test_bad_json_and_body_size_limit(self):
        for body, status in (
            ("{", HTTPStatus.BAD_REQUEST),
            ("[]", HTTPStatus.BAD_REQUEST),
            ("x" * 16385, HTTPStatus.REQUEST_ENTITY_TOO_LARGE),
        ):
            async with self.client.post(
                "/open",
                data=body,
                headers={
                    "Content-Type": "application/json",
                },
            ) as response:
                self.assertEqual(response.status, status)


if __name__ == "__main__":
    unittest.main()
